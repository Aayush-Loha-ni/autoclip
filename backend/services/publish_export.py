"""
发布导出：按需把一条切片渲成可直接上传的成片。

默认流水线仍出 16:9 stream-copy 素材；用户点「发布导出」才重编码。
一个 ffmpeg 调用：帧精确裁切 + 画幅预设 + 烧字幕 + 标题卡。
方案见 docs/QUALITY_AND_PUBLISH_PLAN.md 线 2。
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from backend.pipeline.quality import to_seconds, to_srt_time, load_srt_chunks
from backend.services.platform_strategy import legacy_export_presets
from backend.utils.ffmpeg_utils import get_ffmpeg_path, get_ffprobe_path

logger = logging.getLogger(__name__)

# Kept for API/CLI callers. Platform semantics live in platform_strategy.py; 1080p60 is a
# delivery format (frame rate), not a platform, so it stays an export-only preset.
PRESETS: Dict[str, Dict[str, Any]] = {
    **legacy_export_presets(),
    "1080p60": {"label": "1080p60", "w": 1920, "h": 1080, "layout": "fit", "fps": 60, "max_sec": None},
}

_jobs: Dict[str, Dict[str, Any]] = {}
_jobs_lock = threading.Lock()


@dataclass
class ExportRequest:
    project_id: str
    clip_id: str
    preset: str = "douyin"
    subtitles: bool = True
    title_card: bool = True
    layout: Optional[str] = None  # 覆盖预设：blur / crop / fit / none
    brand_outro: bool = False
    narration: Optional[bool] = None  # None = output-narration.json default
    narration_engine: Optional[str] = None
    narration_voice: Optional[str] = None
    narration_tone: Optional[str] = None


# ---------------------------------------------------------------- resolve ---
def list_presets() -> List[Dict[str, Any]]:
    return [{"key": k, **v} for k, v in PRESETS.items()]


def find_source_video(project_id: str) -> Path:
    from backend.core.path_utils import get_project_directory
    raw = get_project_directory(project_id) / "raw"
    for p in [raw / "input.mp4", raw / "input.mov", raw / "input.mkv", raw / "input.webm"]:
        if p.is_file():
            return p
    # A downloaded video can disappear while its attached SRT or .part file remains.
    video_suffixes = {'.mp4', '.mov', '.mkv', '.webm', '.avi', '.m4v', '.flv', '.ts', '.mts', '.m2ts', '.mpg', '.mpeg', '.wmv', '.3gp', '.ogv', '.vob'}
    vids = sorted(p for p in raw.glob("input.*") if p.stem == 'input' and p.suffix.lower() in video_suffixes and p.is_file())
    if vids:
        return vids[0]
    raise FileNotFoundError(f"项目 {project_id} 没有源视频（raw/input.*）")


def find_source_srt(project_id: str) -> Optional[Path]:
    from backend.core.path_utils import get_project_directory
    project_dir = get_project_directory(project_id)
    for p in (project_dir / "raw" / "input.srt", project_dir / "metadata" / "input.srt"):
        if p.exists():
            return p
    found = list((project_dir / "metadata").glob("*.srt"))
    return found[0] if found else None


def load_clip_meta(project_id: str, clip_id: str) -> Dict[str, Any]:
    if clip_id.startswith('studio-'):
        from backend.services.studio.publishing import export_meta
        return export_meta(project_id, clip_id)
    from backend.core.path_utils import get_project_directory
    path = get_project_directory(project_id) / "metadata" / "clips_metadata.json"
    if path.exists():
        clips = json.loads(path.read_text(encoding="utf-8"))
        for c in clips:
            if str(c.get("id")) == str(clip_id):
                return c
    raise FileNotFoundError(f"项目 {project_id} 没有切片 {clip_id}")


def cjk_font_family(font: Path) -> str:
    """libass family for the file ``resolve_cjk_font`` actually found.

    A macOS name here is wrong on Windows: libass then misses PingFang and
    falls back to a different face than the preview.
    """
    stem = font.name.lower()
    families = (
        ('pingfang', 'PingFang SC'),
        # STHeiti Light/Medium.ttc install the family "Heiti SC"; "STHeiti" is only a
        # downloadable-font name, and CoreText blocks on that download in a headless render.
        ('stheiti', 'Heiti SC'),
        ('arial unicode', 'Arial Unicode MS'),
        ('notosanssc', 'Noto Sans SC Medium'),
        ('notosanscjk', 'Noto Sans CJK SC'),
        ('wqy', 'WenQuanYi Micro Hei'),
        ('droidsansfallback', 'Droid Sans Fallback'),
        ('msyh', 'Microsoft YaHei'),
        ('simhei', 'SimHei'),
        ('simsun', 'SimSun'),
    )
    for needle, family in families:
        if needle in stem:
            return family
    from backend.services.studio.packaging_render import FONT
    return FONT


def resolve_cjk_font() -> Optional[Path]:
    candidates = [
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path("/System/Library/Fonts/STHeiti Light.ttc"),
        Path("/Library/Fonts/Arial Unicode.ttf"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
        Path("/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf"),
        Path("C:/Windows/Fonts/msyh.ttc"),
        Path("C:/Windows/Fonts/msyh.ttf"),
    ]
    try:
        from backend.services.studio.packaging_render import FONT_DIR
        candidates.extend([
            FONT_DIR / "NotoSansSC-Medium.ttf",
            FONT_DIR / "NotoSansSC.ttf",
        ])
    except Exception:  # noqa: BLE001
        pass
    for p in candidates:
        if p.exists():
            return p
    return None


def _escape_filter_path(p: Path) -> str:
    # The filtergraph parser unquotes first, then the filter option parser handles colons and backslashes.
    option = p.resolve().as_posix().replace("\\", r"\\").replace(":", r"\:").replace("'", r"\'")
    return "'" + option.replace("'", r"'\''") + "'"


def slice_srt(entries: Sequence[Dict[str, Any]], start: float, end: float, line_limit: Optional[float] = None) -> str:
    """SRT for [start, end); with `line_limit`, long rows become consecutive screens of ≤ 2 lines."""
    lines: List[str] = []
    idx = 1
    for e in entries:
        try:
            s, t = to_seconds(e["start_time"]), to_seconds(e["end_time"])
        except (KeyError, ValueError):
            continue
        if t <= start or s >= end:
            continue
        if t <= s:
            continue
        text = str(e.get("text") or "").replace("\n", " ").strip()
        if not text:
            continue
        if line_limit:
            from backend.services.studio.caption_layout import timed_screens
            # Paginate on the source clock BEFORE clipping. A scene starting halfway through
            # a paragraph must not replay all of its earlier words in the remaining time.
            screens = [(a, b, screen.replace('\\N', '\n')) for a, b, screen, _ in timed_screens(text, s, t, line_limit)]
        else:
            screens = [(s, t, text)]
        for a, b, screen in screens:
            a, b = max(a, start) - start, min(b, end) - start
            if b <= a or round(b * 1000) <= round(a * 1000):
                continue
            lines.append(f"{idx}\n{to_srt_time(a)} --> {to_srt_time(b)}\n{screen}\n")
            idx += 1
    return "\n".join(lines)


def _load_srt_entries(project_id: str) -> List[Dict[str, Any]]:
    from backend.core.path_utils import get_project_directory
    from backend.utils.text_processor import TextProcessor
    project_dir = get_project_directory(project_id)
    chunks = load_srt_chunks(project_dir / "metadata")
    if chunks:
        return chunks
    srt = find_source_srt(project_id)
    if srt:
        return TextProcessor.parse_srt(srt)
    return []


# ---------------------------------------------------------------- ffmpeg ---
def blurred_backdrop(w: int, h: int) -> str:
    """Filter chain (no labels) turning the source into a dim, heavily blurred full-canvas backdrop.

    Blurring at 1/8 size is far cheaper than a full-resolution gblur and blurs harder; dimming to
    ~35% keeps text in the source (burned captions, lower thirds) from reading as a ghost copy.
    """
    sw, sh = max(2, w // 8 // 2 * 2), max(2, h // 8 // 2 * 2)
    return (f"scale={sw}:{sh}:force_original_aspect_ratio=increase,crop={sw}:{sh},gblur=sigma=6,"
            f"colorlevels=romax=0.35:gomax=0.35:bomax=0.35,scale={w}:{h}")


def _layout_filters(layout: str, w: Optional[int], h: Optional[int]) -> List[str]:
    if layout == "none" or not w or not h:
        return []
    if layout == "blur":
        return [
            f"[0:v]split=2[bg][fg]",
            f"[bg]{blurred_backdrop(w, h)}[bg2]",
            f"[fg]scale={w}:-2[fg2]",
            f"[bg2][fg2]overlay=(W-w)/2:(H-h)/2[base]",
        ]
    if layout == "crop":
        return [f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}[base]"]
    if layout == "fit":
        return [f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black[base]"]
    return []


# Whole-clip subtitle looks, expressed as libass force_style (colours are &HAABBGGRR).
SUBTITLE_STYLES: Dict[str, str] = {
    # White with a thin dark outline: reads on any footage.
    "clean": "Fontsize=16,Bold=0,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=0,MarginV=48,Alignment=2",
    # Large bold white with a heavy outline for phone screens.
    "bold": "Fontsize=22,Bold=1,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=3,Shadow=1,MarginV=56,Alignment=2",
    # White on a translucent dark card.
    "box": "Fontsize=17,Bold=0,PrimaryColour=&H00FFFFFF,BackColour=&H88000000,OutlineColour=&H88000000,BorderStyle=3,Outline=6,Shadow=0,MarginV=52,Alignment=2",
    # Bold yellow with a dark outline, the classic short-video caption.
    "accent": "Fontsize=20,Bold=1,PrimaryColour=&H0000E5FF,OutlineColour=&H00000000,BorderStyle=1,Outline=3,Shadow=0,MarginV=56,Alignment=2",
}


def subtitle_line_limit(w: int, h: int, subtitle_style: str = 'clean') -> int:
    """Two-line captions with a width budget for the selected frame and font size.

    SRT uses a 288 px-high libass canvas. Leave horizontal padding and cap density even on
    wide footage; Latin width is measured as 0.55 CJK units by caption_layout.
    """
    style = SUBTITLE_STYLES.get(subtitle_style, SUBTITLE_STYLES['clean'])
    size = float(re.search(r'Fontsize=([0-9.]+)', style).group(1))
    if h > w:
        size = round(size * 0.47, 1)
    return max(1, min(15 if h >= w else 24, int(w / h * 288 * 0.86 / size)))


def portrait_subtitle_style(style: str, factor: float = 0.47) -> str:
    """Scale a force_style for 9:16 output.

    libass lays SRT out on a 288 px-high virtual canvas, so the same Fontsize is ~1.8× larger on
    a 1920 px-high portrait frame than on 1080 px landscape (Fontsize 20 ≈ 133 px, five lines per
    sentence). Scale size, outline, shadow and margin so portrait captions match landscape.
    """
    def scale(match):
        return f"{match.group(1)}={float(match.group(2)) * factor:.1f}"
    return re.sub(r'\b(Fontsize|Outline|Shadow|MarginV)=([0-9.]+)', scale, style)


def _caption_frame(req: ExportRequest, spec: Dict[str, Any], video: Path) -> tuple[int, int]:
    """Size of the frame the captions are burned on.

    A preset without a size, or a layout that leaves the picture alone, outputs the source as
    ffmpeg decodes it: the display rotation is already applied, so a phone clip stored as
    1920x1080 with a 90 degree rotation is a 1080x1920 frame.
    """
    if _layout_filters(req.layout or spec["layout"], spec.get("w"), spec.get("h")):
        return spec["w"], spec["h"]
    info = _probe(video)
    width, height = info.get("width") or 1920, info.get("height") or 1080
    if info.get("rotation", 0) % 180 == 90:
        width, height = height, width
    return width, height


def _build_filter(req: ExportRequest, spec: Dict[str, Any], srt_path: Optional[Path],
                  title_path: Optional[Path], font: Optional[Path], subtitle_style: str = "clean",
                  frame: Optional[tuple[int, int]] = None) -> Optional[str]:
    layout = req.layout or spec["layout"]
    parts = _layout_filters(layout, spec.get("w"), spec.get("h"))
    last = "base" if parts else "0:v"
    if srt_path is not None:
        style = SUBTITLE_STYLES.get(subtitle_style, SUBTITLE_STYLES["clean"])
        width, height = frame or (spec.get("w"), spec.get("h"))
        if width and height and height > width:
            style = portrait_subtitle_style(style)
        if font:
            style = f"FontName={cjk_font_family(font)}," + style
        from backend.services.studio.packaging_render import FONT_DIR
        nxt = "sub"
        parts.append(
            f"[{last}]subtitles={_escape_filter_path(srt_path)}:fontsdir={_escape_filter_path(FONT_DIR)}:force_style='{style}'[{nxt}]"
        )
        last = nxt
    if title_path is not None and font is not None:
        nxt = "out"
        parts.append(
            f"[{last}]drawtext=fontfile={_escape_filter_path(font)}:textfile={_escape_filter_path(title_path)}"
            f":reload=0:x=(w-text_w)/2:y=h*0.08:fontsize=42:fontcolor=white:borderw=3:bordercolor=black"
            f":box=1:boxcolor=black@0.45:boxborderw=18:enable='lt(t\\,4)'[{nxt}]"
        )
        last = nxt
    if not parts:
        return None
    # 最后一条没有输出标签时 ffmpeg 也能用，但我们都打了标签：把最后标签接到默认输出
    # filter_complex 最后一个 [tag] 需要 map
    return ";".join(parts), last


def _measure_loudnorm(ffmpeg: str, path: Path) -> dict | None:
    try:
        measure = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostats", "-i", str(path), "-map", "0:a:0",
             "-af", "loudnorm=I=-14:TP=-2:LRA=11:print_format=json", "-f", "null", "-"],
            capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=600)
    except Exception:  # noqa: BLE001
        return None
    if measure.returncode != 0:
        return None
    stderr = measure.stderr or ""
    start_i, end_i = stderr.rfind("{"), stderr.rfind("}")
    if start_i < 0 or end_i <= start_i:
        return None
    try:
        measured = json.loads(stderr[start_i:end_i + 1])
        if not math.isfinite(float(measured["input_i"])) or float(measured["input_i"]) <= -60:
            return None
        if not math.isfinite(float(measured["input_tp"])):
            return None
    except Exception:  # noqa: BLE001
        return None
    return measured


def _apply_loudnorm(ffmpeg: str, path: Path, measured: dict) -> bool:
    filt = (f"loudnorm=I=-14:TP=-2:LRA=11:measured_I={measured['input_i']}:"
            f"measured_TP={measured['input_tp']}:measured_LRA={measured['input_lra']}:"
            f"measured_thresh={measured['input_thresh']}:offset={measured['target_offset']}:linear=true,"
            f"aresample=48000")
    tmp = path.with_name(path.stem + ".loudnorm.mp4")
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(path),
         "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy", "-af", filt,
         "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-y", str(tmp)],
        capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=600)
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        return False
    os.replace(tmp, path)
    return True


def _loudnorm_pass(ffmpeg: str, path: Path) -> bool:
    """Two-pass loudnorm to -14 LUFS / TP -2 (matches the studio path).

    Best-effort: returns False (file untouched) when there is no audio
    stream, the measurement is near-silence/non-finite, or applying fails.
    One re-measure/apply iteration corrects dynamic-mode undershoot.
    """
    try:
        for _attempt in range(2):
            measured = _measure_loudnorm(ffmpeg, path)
            if measured is None:
                return False
            if not _apply_loudnorm(ffmpeg, path, measured):
                return False
            after = _measure_loudnorm(ffmpeg, path)
            if after is None:
                return True  # applied once; a failed re-measure is not fatal
            if abs(float(after["input_i"]) - (-14.0)) <= 1.0:
                return True
        return True
    except Exception as exc:  # noqa: BLE001 - loudness is best-effort, never block export
        logger.warning(f"loudnorm pass skipped for {path}: {exc}")
        return False


def export_clip(req: ExportRequest) -> Dict[str, Any]:
    """同步导出一条切片。幂等：同参数已存在直接返回。"""
    if req.preset not in PRESETS:
        raise ValueError(f"未知预设: {req.preset}（可选 {', '.join(PRESETS)}）")
    spec = PRESETS[req.preset]
    if req.preset == '1080p60' and req.layout not in (None, 'fit'):
        raise ValueError("1080p60 使用固定横屏等比适配，不支持覆盖画幅")
    clip = load_clip_meta(req.project_id, req.clip_id)
    studio = clip.get('source_type') == 'studio'
    from backend.services import output_narration as _narr_cfg

    _ncfg = _narr_cfg.load_settings()
    narr_on = req.narration if req.narration is not None else _ncfg.enabled
    narr_engine = req.narration_engine or _ncfg.engine
    narr_voice = req.narration_voice or _ncfg.voice_id
    narr_tone = req.narration_tone or _ncfg.tone
    edge_voice_note: Optional[str] = None
    if narr_on:
        from backend.services.narration import (
            DEFAULT_EDGE_VOICE, EDGE_VOICES, KOKORO_VOICES, TONE_PRESETS, is_edge_voice_id,
        )
        if narr_engine not in ("kokoro", "qwen_clone", "edge"):
            raise ValueError(f"未知解说引擎: {narr_engine}（可选 kokoro, qwen_clone, edge）")
        if narr_tone not in TONE_PRESETS:
            raise ValueError(f"未知解说语气: {narr_tone}（可选 {', '.join(TONE_PRESETS)}）")
        if narr_engine == "kokoro" and narr_voice not in KOKORO_VOICES:
            raise ValueError(f"未知 Kokoro 配音: {narr_voice}（可选 {', '.join(KOKORO_VOICES)}）")
        if narr_engine == "edge" and narr_voice not in EDGE_VOICES and not is_edge_voice_id(narr_voice):
            # Voice saved under another engine (e.g. Kokoro af_heart): use the
            # Edge default instead of failing the whole export.
            edge_voice_note = f"Edge 配音 {narr_voice!r} 不可用，已改用默认配音 {DEFAULT_EDGE_VOICE}"
            narr_voice = DEFAULT_EDGE_VOICE
    if narr_on and studio:
        raise ValueError("Studio 成片暂不支持解说，请使用普通切片导出或关闭解说")
    if studio and req.preset != '1080p60' and not narr_on:
        duration = float(clip['duration_sec'])
        if spec.get('max_sec') and duration > spec['max_sec']:
            raise ValueError(f"成片超过 {req.preset} 的 {spec['max_sec']} 秒限制，请回编辑器调整后重新导出")
        return {'ok': True, 'path': clip['video_path'], 'cached': True, 'preset': 'studio',
                'clip_id': req.clip_id, 'title': clip['title'], 'duration_sec': duration,
                'studio_job_id': clip['studio_job_id'], 'revision': clip['revision'],
                'width': clip['width'], 'height': clip['height'],
                'warnings': [*clip['warnings'], '使用已导出的成片，保留原有画幅、文字和声音，不重复渲染']}
    video = Path(clip['video_path']) if studio else find_source_video(req.project_id)
    start = 0 if studio else to_seconds(clip["start_time"])
    end = float(clip['duration_sec']) if studio else to_seconds(clip["end_time"])
    duration = max(0.1, end - start)
    warnings: List[str] = []
    if edge_voice_note:
        warnings.append(edge_voice_note)
    if studio:
        warnings.append("Studio 成片按 1080p60 重编码，保留已渲染的文字与声音，不重复烧录字幕和标题卡")
    if spec.get("max_sec") and duration > spec["max_sec"]:
        duration = float(spec["max_sec"])
        warnings.append(f"按时长上限截到 {spec['max_sec']}s（{req.preset}）")

    title = str(clip.get("generated_title") or clip.get("title") or clip.get("outline") or f"切片{req.clip_id}")
    from backend.core.path_utils import get_project_directory
    out_dir = get_project_directory(req.project_id) / "output" / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = f"{req.clip_id}_{req.preset}"
    if not req.subtitles:
        slug += "_nosub"
    if not req.title_card:
        slug += "_notitle"
    if req.layout:
        slug += f"_{req.layout}"
    if req.subtitles and not studio:
        slug += '_captions-v3'
    if req.brand_outro:
        slug += "_autoclip-outro-v1"
    slug += "_loudnorm-v1"
    if narr_on:
        slug += (f"_narr-v2-{re.sub(r'[^A-Za-z0-9_-]+', '-', narr_engine)}"
                 f"-{re.sub(r'[^A-Za-z0-9_-]+', '-', narr_voice or 'default')}"
                 f"-{re.sub(r'[^A-Za-z0-9_-]+', '-', narr_tone or 'explainer')}"
                 f"-duck{_ncfg.duck_db:g}")
    out_path = out_dir / f"{slug}.mp4"
    meta_path = out_dir / f"{slug}.json"

    if out_path.exists() and out_path.stat().st_size > 0:
        info = _probe(out_path)
        result = {"ok": True, "path": str(out_path), "cached": True, "preset": req.preset,
                  "clip_id": req.clip_id, "title": title, "duration_sec": info.get('duration') or round(duration, 2),
                  "width": info.get('width'), "height": info.get('height'),
                  "fps": info.get('fps'), "video_codec": info.get('video_codec'), "warnings": warnings}
        return result

    font = resolve_cjk_font()
    if req.title_card and not studio and not font:
        warnings.append("没找到中文字体，已跳过标题卡")
    # Stage the render on the destination volume and keep cleanup best-effort.
    # A temporary file lock must not change the outcome of an already-finished export.
    with (
        tempfile.TemporaryDirectory(prefix="ac-export-", ignore_cleanup_errors=True) as scratch,
        tempfile.TemporaryDirectory(prefix=".ac-export-", dir=out_dir, ignore_cleanup_errors=True) as staged,
    ):
        tmpdir = Path(scratch)
        srt_file = None
        title_file = None
        frame = None
        narration_plan = None
        if narr_on:
            from backend.services import narration as narr_svc

            narration_plan = narr_svc.prepare_narration(
                entries=_load_srt_entries(req.project_id),
                clip_start=start, clip_end=start + duration,
                ffmpeg=get_ffmpeg_path(), workdir=tmpdir / "narration",
                engine_name=narr_engine, voice=narr_voice, tone=narr_tone,
                qwen_base_url=_ncfg.qwen_base_url)
            warnings.extend(narration_plan["warnings"])
            if req.subtitles:
                frame = _caption_frame(req, spec, video)
                narr_srt = tmpdir / "narration.srt"
                narr_lines = []
                for _i, _e in enumerate(narration_plan["caption_entries"], 1):
                    _s = to_seconds(_e["start_time"]) - start
                    _e2 = to_seconds(_e["end_time"]) - start
                    narr_lines.append(
                        f"{_i}\n{to_srt_time(max(0.0, _s))} --> {to_srt_time(max(0.0, _e2))}\n{_e['text']}\n")
                narr_srt.write_text("\n".join(narr_lines), encoding="utf-8")
                srt_file = narr_srt
        if narration_plan is None and req.subtitles and not studio:
            entries = _load_srt_entries(req.project_id)
            # The line budget and the font size must describe the same frame.
            frame = _caption_frame(req, spec, video)
            body = slice_srt(entries, start, start + duration, subtitle_line_limit(*frame))
            if body:
                srt_file = tmpdir / "clip.srt"
                srt_file.write_text(body, encoding="utf-8")
            else:
                warnings.append("没有可用字幕，成片不烧字")
        if req.title_card and not studio and font:
            title_file = tmpdir / "title.txt"
            title_file.write_text(title[:40], encoding="utf-8")

        built = _build_filter(req, spec, srt_file, title_file if req.title_card else None, font, frame=frame)
        ffmpeg = get_ffmpeg_path()
        temp_output = Path(staged) / 'content.mp4'
        from backend.services import render_limits
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", *render_limits.input_args(),
               "-ss", f"{start:.3f}", "-i", str(video), "-t", f"{duration:.3f}"]
        maps: List[str] = []
        if built:
            graph, last = built
            cmd += ["-filter_complex", graph, "-map", f"[{last}]"]
        else:
            cmd += ["-map", "0:v:0"]
        if spec.get('fps'):
            cmd += ["-r", str(spec['fps']), "-fps_mode", "cfr"]
        cmd += ["-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", *render_limits.output_args(),
                "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-y", str(temp_output)]
        logger.info("发布导出: %s", " ".join(cmd))
        cmd, priority = render_limits.low_priority(cmd)
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore", **priority)
        if proc.returncode != 0 or not temp_output.exists() or temp_output.stat().st_size == 0:
            raise RuntimeError((proc.stderr or proc.stdout or "ffmpeg 失败")[-800:])
        if narration_plan:
            from backend.services import narration as narr_svc

            if not narr_svc.mix_narration(ffmpeg, temp_output, narration_plan["timeline_wav"],
                                          duration, duck_db=_ncfg.duck_db):
                raise RuntimeError("解说混音失败（narration mix failed）")
        if not _loudnorm_pass(ffmpeg, temp_output):
            warnings.append("响度归一化跳过（无可用音轨或测量失败）")
        from backend.services.output_branding import append_outro
        info = _probe(temp_output)
        append_outro(temp_output, out_path, width=int(info.get('width') or 0), height=int(info.get('height') or 0), enabled=req.brand_outro)
        if not out_path.exists() or out_path.stat().st_size == 0:
            raise RuntimeError('最终成片文件为空')

        info = _probe(out_path)
        result = {
            "ok": True, "cached": False, "path": str(out_path), "preset": req.preset,
            "clip_id": req.clip_id, "project_id": req.project_id, "title": title,
            "duration_sec": info.get("duration") or round(duration, 2),
            "width": info.get("width"), "height": info.get("height"),
            "fps": info.get("fps"), "video_codec": info.get("video_codec"),
            "font": str(font) if font else None, "warnings": warnings,
        }
        meta_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return result


def _probe(path: Path) -> Dict[str, Any]:
    try:
        cmd = [get_ffprobe_path(), "-v", "error", "-select_streams", "v:0", "-show_entries",
               "stream=width,height,avg_frame_rate,codec_name,duration:stream_side_data=rotation:format=duration",
               "-of", "json", str(path)]
        raw = subprocess.check_output(cmd, text=True, encoding="utf-8", errors="ignore", timeout=20)
        data = json.loads(raw)
        stream = (data.get("streams") or [{}])[0]
        rate = str(stream.get('avg_frame_rate') or '0/1').split('/')
        fps = float(rate[0]) / float(rate[1]) if len(rate) == 2 and float(rate[1]) else 0
        out = {
            "width": stream.get("width"),
            "height": stream.get("height"),
            "rotation": next((side["rotation"] for side in stream.get("side_data_list", []) if "rotation" in side), 0),
            "fps": round(fps, 3), "video_codec": stream.get("codec_name"),
            "duration": round(float((data.get("format") or {}).get("duration") or 0), 2),
        }
        try:
            v_dur = float(stream.get("duration") or 0)
            if v_dur > 0:
                out["video_duration"] = round(v_dur, 2)
        except (TypeError, ValueError):
            pass
        return out
    except Exception as e:  # noqa: BLE001
        logger.debug(f"ffprobe 失败: {e}")
        return {}


# ---------------------------------------------------------------- jobs ---
def start_export(req: ExportRequest) -> Dict[str, Any]:
    job_id = str(uuid.uuid4())
    with _jobs_lock:
        _jobs[job_id] = {"job_id": job_id, "status": "queued", "percent": 0, "project_id": req.project_id, "clip_id": req.clip_id}
    t = threading.Thread(target=_run_job, args=(job_id, req), daemon=True, name=f"export-{job_id[:8]}")
    t.start()
    return {"ok": True, "job_id": job_id, "status": "queued"}


def _run_job(job_id: str, req: ExportRequest) -> None:
    with _jobs_lock:
        _jobs[job_id].update(status="running", percent=10)
    try:
        result = export_clip(req)
        with _jobs_lock:
            _jobs[job_id].update(status="completed", percent=100, result=result)
    except Exception as e:  # noqa: BLE001
        logger.exception("发布导出失败")
        with _jobs_lock:
            _jobs[job_id].update(status="failed", percent=100, error=str(e)[:500])


def get_export_job(job_id: str) -> Optional[Dict[str, Any]]:
    with _jobs_lock:
        job = _jobs.get(job_id)
        return dict(job) if job else None


def export_many(project_id: str, clip_ids: Sequence[str], preset: str,
                subtitles: bool = True, title_card: bool = True) -> List[Dict[str, Any]]:
    out = []
    for cid in clip_ids:
        try:
            out.append(export_clip(ExportRequest(project_id, cid, preset, subtitles, title_card)))
        except Exception as e:  # noqa: BLE001
            out.append({"ok": False, "clip_id": cid, "error": str(e)[:400]})
    return out
