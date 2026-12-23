"""AI narration for exported clips: local-LLM script + local TTS voice-over.

Pipeline (researched 2026-12): the transcript is split into 4-8s windows
(code owns the timestamps), the configured local LLM writes one narration
line per window under a word budget, a local TTS engine synthesizes each
segment, durations are measured and fit to their windows, and the segments
are assembled onto one timeline that publish_export duck-mixes under the
original audio (before the loudnorm pass).

Engines:
- ``kokoro`` (default): Kokoro-82M via kokoro-onnx, weights downloaded on
  first use to the data dir. Apache-2.0, CPU-only, native word timings.
- ``qwen_clone``: a local Qwen3-TTS clone server (the anime-pipeline voice
  server on 127.0.0.1:5003 by default). Personal/local use only — the
  server and voice are the user's own.
- ``edge``: Microsoft Edge TTS (the ``edge-tts`` package, free, no API key,
  needs internet). Hundreds of voices in many languages — the only engine
  here that narrates non-English scripts without a local clone server.
  Returns MP3 + word-boundary timings; prepare_narration transcodes to WAV.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TONE_PRESETS = {
    "explainer": {"wpm": 150, "zh_cps": 3.3, "style": "clear, steady explainer"},
    "recap": {"wpm": 160, "zh_cps": 3.5, "style": "lively recap"},
    "hype": {"wpm": 175, "zh_cps": 3.8, "style": "energetic, punchy"},
    "calm": {"wpm": 135, "zh_cps": 3.0, "style": "calm documentary"},
}

KOKORO_VOICES = [
    "af_heart", "af_bella", "af_sarah", "am_onyx", "am_adam",
    "bf_emma", "bm_george", "jf_alpha", "zf_xiaobei", "zm_yunjian",
]
KOKORO_FILES = {
    "kokoro-v1.0.fp16.onnx": (
        "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/kokoro-v1.0.fp16.onnx",
        163527961,
        "f3a290d384fbb27966d462905c71a46cef9e5fd00516b40df32a0b4afe77ac96",
    ),
    "voices-v1.0.bin": (
        "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/voices-v1.0.bin",
        28214398,
        "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
    ),
}
DEFAULT_QWEN_BASE_URL = "http://127.0.0.1:5003"
# Curated subset of the Edge voice catalog (canonical {locale}-{Name}Neural ids).
# The full live list is edge_tts.list_voices(); a static shortlist keeps the UI
# small and only names long-stable voices.
EDGE_VOICES = [
    "en-US-AriaNeural", "en-US-JennyNeural", "en-US-GuyNeural", "en-US-ChristopherNeural",
    "en-GB-SoniaNeural", "en-GB-RyanNeural", "en-AU-NatashaNeural",
    "es-ES-ElviraNeural", "es-MX-DaliaNeural",
    "de-DE-KatjaNeural", "fr-FR-DeniseNeural",
    "ja-JP-NanamiNeural", "zh-CN-XiaoxiaoNeural", "zh-CN-YunxiNeural", "ko-KR-SunHiNeural",
]
DEFAULT_EDGE_VOICE = "en-US-AriaNeural"
EDGE_VOICE_RE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z]{4})?-[A-Za-z]{2}-[A-Za-z0-9]+Neural$")
_EDGE_IDLE_TIMEOUT = 30.0    # s without any chunk before giving up an attempt
_EDGE_TOTAL_TIMEOUT = 600.0  # hard cap per attempt regardless of chunk flow
_EDGE_ATTEMPTS = 3


class _EdgeStepTimeout(RuntimeError):
    """Outer fut.result timeout: fatal, never retried (would cost 3x720s)."""
_KOKORO_DL_LOCK = threading.Lock()


# --------------------------------------------------------------------------
# Windows + budgets
# --------------------------------------------------------------------------

@dataclass
class NarrationWindow:
    win: int
    start: float
    end: float
    src: list[dict[str, Any]] = field(default_factory=list)


def _entry_times(entry: dict[str, Any]) -> tuple[float, float]:
    def conv(v):
        if isinstance(v, str):
            from backend.pipeline.quality import to_seconds

            return to_seconds(v)
        return float(v)

    start = entry.get("start_time", entry.get("start"))
    end = entry.get("end_time", entry.get("end"))
    return conv(start), conv(end)


def build_windows(entries, clip_start: float, clip_end: float,
                  target_dur: float = 6.0, min_dur: float = 3.0, max_dur: float = 12.0) -> list[NarrationWindow]:
    """Group transcript entries into contiguous narration windows.

    Breaks on long pauses (>=0.8s), at >=target_dur after a >=0.3s gap, or at
    max_dur. Windows are contiguous from the first entry to clip_end.
    """
    norm: list[tuple[float, float, str]] = []
    seen: set[tuple[float, float, str]] = set()
    for e in entries or []:
        try:
            s_raw, en_raw = _entry_times(e)
        except Exception:  # noqa: BLE001 - bad rows are skipped, not fatal
            continue
        text = str(e.get("text") or "").strip()
        if not text or en_raw <= s_raw:
            continue
        s, en = max(s_raw, clip_start), min(en_raw, clip_end)
        if en <= s:
            continue
        # Partially-outside entries: keep only the words inside the clip.
        if s > s_raw or en < en_raw:
            words = text.split()
            frac0 = (s - s_raw) / (en_raw - s_raw) if en_raw > s_raw else 0.0
            frac1 = (en - s_raw) / (en_raw - s_raw) if en_raw > s_raw else 1.0
            lo = int(round(frac0 * len(words)))
            hi = max(lo + 1, int(round(frac1 * len(words))))
            text = " ".join(words[lo:hi])
            if not text:
                continue
        # Split oversized single entries at word boundaries (proportional times).
        pieces = [(s, en, text)]
        if en - s > max_dur:
            words = text.split()
            per = max(1, int(len(words) / ((en - s) / max_dur)) or 1)
            pieces = []
            cursor = s
            for i in range(0, len(words), per):
                chunk = words[i:i + per]
                span = (en - s) * (len(chunk) / max(1, len(words)))
                pieces.append((cursor, cursor + span, " ".join(chunk)))
                cursor += span
        for ps, pe, pt in pieces:
            key = (round(ps, 3), round(pe, 3), pt)
            if key in seen:
                continue
            seen.add(key)
            norm.append((ps, pe, pt))
    if not norm:
        return []
    norm.sort()
    # De-overlap: clamp each start to the previous end (drop if crushed).
    cleaned: list[tuple[float, float, str]] = []
    prev_end = None
    for s, en, text in norm:
        if prev_end is not None and s < prev_end:
            s = prev_end
        if en <= s:
            continue
        cleaned.append((s, en, text))
        prev_end = en
    norm = cleaned
    if not norm:
        return []

    groups: list[list[tuple[float, float, str]]] = []
    current: list[tuple[float, float, str]] = []
    for item in norm:
        if current:
            gap = item[0] - current[-1][1]
            dur = current[-1][1] - current[0][0]
            if gap >= 0.8 or (dur >= target_dur and gap >= 0.3) or dur >= max_dur:
                groups.append(current)
                current = []
        current.append(item)
    if current:
        groups.append(current)

    # Merge tiny windows forward (never exceed max_dur by much).
    merged: list[list[tuple[float, float, str]]] = []
    for g in groups:
        if merged and (g[-1][1] - merged[-1][0][0]) <= max_dur and (merged[-1][-1][1] - merged[-1][0][0]) < min_dur:
            merged[-1].extend(g)
        else:
            merged.append(list(g))

    windows: list[NarrationWindow] = []
    first_start = merged[0][0][0]
    prev_end = first_start
    for i, g in enumerate(merged):
        start = prev_end
        end = merged[i + 1][0][0] if i + 1 < len(merged) else clip_end
        if end <= start:
            end = g[-1][1]
        windows.append(NarrationWindow(
            win=i, start=start, end=end,
            src=[{"id": j, "text": t} for j, (_s, _e, t) in enumerate(g)],
        ))
        prev_end = end
    return windows


def build_gap_windows(entries, clip_start: float, clip_end: float,
                      min_gap: float = 1.2, max_gap: float = 12.0,
                      context: int = 2) -> list[NarrationWindow]:
    """Narration windows = spans where nobody speaks, not the speech itself.

    The clip's transcript rows define the speech; the gaps between them (plus
    the lead-in/out) are where a recap line can play without talking over
    anyone. Each window carries the nearby transcript text as context for the
    script writer.
    """
    rows: list[tuple[float, float, str]] = []
    for e in entries or []:
        try:
            s, en = _entry_times(e)
        except Exception:  # noqa: BLE001 - bad rows are skipped, not fatal
            continue
        text = str(e.get("text") or "").strip()
        s, en = max(s, clip_start), min(en, clip_end)
        if text and en > s:
            rows.append((s, en, text))
    if not rows:
        return []
    rows.sort()
    speech: list[list[float]] = []
    for s, en, _t in rows:
        if speech and s <= speech[-1][1] + 1e-3:
            speech[-1][1] = max(speech[-1][1], en)
        else:
            speech.append([s, en])
    gaps: list[tuple[float, float]] = []
    prev_end = clip_start
    for s, en in speech:
        if s - prev_end >= min_gap:
            gaps.append((prev_end, s))
        prev_end = max(prev_end, en)
    if clip_end - prev_end >= min_gap:
        gaps.append((prev_end, clip_end))

    windows: list[NarrationWindow] = []
    for i, (gs, ge) in enumerate(gaps):
        before = [t for _s, _e, t in rows if _e <= gs][-context:]
        after = [t for _s, _e, t in rows if _s >= ge][:context]
        ctx = before or after
        windows.append(NarrationWindow(
            win=i, start=gs, end=min(ge, gs + max_gap),
            src=[{"id": j, "text": t} for j, t in enumerate(ctx)],
        ))
    return windows


def detect_language(windows: list[NarrationWindow]) -> str:
    total = cjk = kana = hangul = 0
    for w in windows:
        for s in w.src:
            for ch in s["text"]:
                if not ch.isspace():
                    total += 1
                    if "\u4e00" <= ch <= "\u9fff":
                        cjk += 1
                    elif "\u3040" <= ch <= "\u30ff":
                        kana += 1
                    elif "\uac00" <= ch <= "\ud7a3":
                        hangul += 1
    if not total:
        return "en"
    if kana / total > 0.1:
        return "ja"
    if hangul / total > 0.3:
        return "ko"
    return "zh" if cjk / total > 0.3 else "en"


def window_budget(window: NarrationWindow, tone: str, language: str) -> int:
    preset = TONE_PRESETS.get(tone, TONE_PRESETS["explainer"])
    dur = max(0.5, window.end - window.start)
    if language in ("zh", "ja", "ko"):
        return max(4, round(preset["zh_cps"] * dur * 0.88))
    return max(3, round(preset["wpm"] * dur / 60 * 0.88))


_MONTHS = {name: str(i + 1) for i, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}


def _numbers(text: str) -> set[str]:
    # Normalize reformats so "50 percent" == "50%", "100." == "100", "01" == "1",
    # and month names map to their number ("Jan 2, 2026" == "2026-01-02").
    text = re.sub(r"(\d[\d,]*)\s*(?:percent|per\s+cent)\b", r"\1%", text, flags=re.I)
    text = re.sub(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b",
                  lambda m: _MONTHS[m.group(1).lower()], text, flags=re.I)
    out: set[str] = set()
    for n in re.findall(r"\d[\d,./%]*", text):
        n = n.replace(",", "").rstrip(".")
        suffix = "%" if n.endswith("%") else ""
        core = n[:-1] if suffix else n
        if "." in core:
            core = core.lstrip("0") or "0"
            if core.startswith("."):
                core = "0" + core
        else:
            core = core.lstrip("0") or "0"
        if core:
            out.add(core + suffix)
    return out


def _fallback_text(window: NarrationWindow, budget: int, language: str) -> str:
    # Strip leading speaker tags like "[Alice]" so they are not spoken aloud.
    joined = " ".join(re.sub(r"^\[[^\]]{1,30}\]\s*", "", s["text"].strip()) for s in window.src).strip()
    if language in ("zh", "ja", "ko"):
        return joined[:budget]
    words = joined.split()
    return " ".join(words[:budget])


def _direct_llm_json(prompt: str, data: Any):
    """Fallback: call the configured analysis connection directly.

    text_json goes through llm_manager/settings.json; when that path is
    misconfigured (e.g. the local server now serves a different model id
    than settings expect), call the ai-model-settings analysis endpoint
    directly, resolving the model id against the server's /models list.
    """
    from backend.services import ai_model_settings as ams
    from backend.services.studio.intelligence import decode_json

    settings = ams.for_editing()
    assignment = ams.require_analysis(settings)
    connection = ams.connection_for(settings, assignment)
    endpoint = ams.chat_endpoint(connection, assignment.model)
    base = str(endpoint["base_url"]).rstrip("/")
    model = str(endpoint["model"])
    api_key = str(endpoint.get("api_key") or "EMPTY")
    # Connection http_headers (decrypted by load()) merge over the defaults
    # below; values are secrets and are never logged.
    extra_headers: dict[str, str] = {}
    if isinstance(getattr(connection, "http_headers", None), dict):
        extra_headers.update(
            {str(k): str(v) for k, v in connection.http_headers.items() if isinstance(v, str)}
        )
    # Prefer the saved ai-model-settings.json document verbatim: for_editing()
    # can synthesize a cloud default (dashscope) that is not what the user
    # configured locally, which 401s without a cloud key.
    try:
        candidates = [ams.path()]
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / "AutoClip" / "ai-model-settings.json")
        candidates.append(Path.home() / "AppData" / "Roaming" / "AutoClip" / "ai-model-settings.json")
        doc = None
        for candidate in candidates:
            try:
                doc = json.loads(candidate.read_text(encoding="utf-8"))
                break
            except (OSError, ValueError):
                continue
        if doc is None:
            raise ValueError("ai-model-settings.json not found in any known location")
        by_id = {c.get("id"): c for c in doc.get("connections") or [] if isinstance(c, dict)}
        file_assignment = doc.get("analysis") or {}
        file_conn = by_id.get(file_assignment.get("connection_id"))
        if file_conn and file_assignment.get("model"):
            base = str(file_conn.get("base_url") or base).rstrip("/")
            if base.endswith("/chat/completions"):
                base = base[: -len("/chat/completions")].rstrip("/")
            model = str(file_assignment["model"])
            from backend.core.secret_store import decrypt_secret

            api_key = decrypt_secret(str(file_conn.get("api_key") or ""), field="api_key") or "EMPTY"
            file_headers = file_conn.get("http_headers")
            if isinstance(file_headers, dict):
                extra_headers.update({
                    str(k): decrypt_secret(v, field=f"http_headers.{k}") if isinstance(v, str) else str(v)
                    for k, v in file_headers.items()
                })
    except Exception:  # noqa: BLE001 - fall through to the synthesized endpoint
        pass
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")].rstrip("/")
    try:
        models_req = urllib.request.Request(
            f"{base}/models", headers={"Authorization": f"Bearer {api_key}", **extra_headers})
        with urllib.request.urlopen(models_req, timeout=5) as resp:  # noqa: S310 - user-configured endpoint
            listed = json.loads(resp.read().decode("utf-8"))
        ids = [m.get("id") for m in (listed.get("data") or []) if isinstance(m, dict) and m.get("id")]
        if ids and model not in ids:
            chatty = [i for i in ids if not any(k in i.lower() for k in ("embed", "vision", "clip", "whisper", "rerank"))]
            model = (chatty or ids)[0]
    except Exception:  # noqa: BLE001 - keep configured model and let the call fail/succeed on its own
        pass
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ],
        "temperature": 0.3,
    }
    req = urllib.request.Request(
        f"{base}/chat/completions", data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}", **extra_headers})
    with urllib.request.urlopen(req, timeout=300) as resp:  # noqa: S310 - user-configured endpoint
        payload = json.loads(resp.read().decode("utf-8"))
    return decode_json(payload["choices"][0]["message"]["content"])


def generate_script(windows, tone: str = "explainer", language: str | None = None,
                    warnings: list[str] | None = None) -> list[dict[str, Any]]:
    """One narration text per window via the configured local LLM (text_json).

    The model returns window ids + text only; code owns all timestamps.
    Invalid batches get one repair retry, then per-window source fallback.
    """
    from backend.services.studio.intelligence import text_json

    language = language or detect_language(windows)
    preset = TONE_PRESETS.get(tone, TONE_PRESETS["explainer"])
    unit = "characters" if language in ("zh", "ja", "ko") else "words"
    segments: dict[int, str] = {}
    prev_text = ""

    for batch_start in range(0, len(windows), 4):
        batch = windows[batch_start:batch_start + 4]
        lookahead = windows[batch_start + 4] if batch_start + 4 < len(windows) else None

        def build_prompt(violation: str = "") -> tuple[str, dict[str, Any]]:
            data = {
                "target_language": language,
                "tone": preset["style"],
                "previous_narration": prev_text,
                "lookahead_do_not_narrate": (
                    {"win": lookahead.win, "src": [s["text"] for s in lookahead.src]} if lookahead else None
                ),
                "windows": [
                    {
                        "win": w.win,
                        "budget": window_budget(w, tone, language),
                        "unit": unit,
                        "src": w.src,
                    }
                    for w in batch
                ],
            }
            prompt = (
                "You write narration for a short explainer video. Rules:\n"
                "- Use ONLY the source segments given for each window. Add no facts, names, or numbers not in them.\n"
                "- Copy every name and number EXACTLY as written in the source.\n"
                "- Remove filler (um, uh, repetitions) and false starts. Write for the ear: one idea per segment.\n"
                f"- Narrate in language '{language}'. Tone: {preset['style']}.\n"
                "- Stay within each window's budget (counted in " + unit + ").\n"
                "- Do NOT narrate the lookahead window.\n"
                'Output JSON only, shape: {"segments":[{"win":<int>,"text":"..."}]}. Do not invent timestamps.'
            )
            if violation:
                prompt += f"\nPrevious attempt failed: {violation}. Fix it."
            return prompt, data

        accepted: dict[int, str] = {}
        violation = ""
        for _attempt in range(2):
            prompt, data = build_prompt(violation)
            try:
                result = text_json(prompt, data)
            except Exception as exc:  # noqa: BLE001 - try the direct endpoint before falling back
                try:
                    result = _direct_llm_json(prompt, data)
                    if warnings is not None:
                        warnings.append(f"narration via direct endpoint fallback ({exc.__class__.__name__})")
                except Exception as exc2:  # noqa: BLE001
                    violation = f"model call failed: {exc2}"
                    result = None
            parsed: dict[int, str] = {}
            if isinstance(result, dict):
                for item in result.get("segments") or []:
                    if isinstance(item, dict) and isinstance(item.get("win"), int) and str(item.get("text") or "").strip():
                        parsed[item["win"]] = str(item["text"]).strip()
            problems = []
            for w in batch:
                text = parsed.get(w.win, "")
                budget = window_budget(w, tone, language)
                if not text:
                    problems.append(f"win {w.win} missing or empty")
                    continue
                count = len(re.sub(r"\s", "", text)) if language in ("zh", "ja", "ko") else len(text.split())
                if count > budget * 1.3:
                    problems.append(f"win {w.win} over budget ({count}>{budget})")
                    continue
                src_numbers = _numbers(" ".join(s["text"] for s in w.src))
                extra = _numbers(text) - src_numbers
                if extra:
                    problems.append(f"win {w.win} invented numbers {sorted(extra)}")
                    continue
                if lookahead is not None:
                    def _norm(s: str) -> str:
                        return re.sub(r"[^0-9a-z]+", " ", s.lower()).strip()
                    norm_text = _norm(text)
                    src_norm = _norm(" ".join(s["text"] for s in w.src))
                    for s in lookahead.src:
                        frag = _norm(s["text"])
                        if len(frag) >= 20 and frag in norm_text and frag not in src_norm:
                            problems.append(f"win {w.win} narrates lookahead content")
                            break
                    if any(f"win {w.win} narrates" in p for p in problems):
                        continue
                accepted[w.win] = text
            if not problems and len(accepted) == len(batch):
                break
            violation = "; ".join(problems) or "incomplete output"
            if warnings is not None:
                warnings.append(f"narration script retry (batch @{batch[0].win}): {violation}")

        for w in batch:
            text = accepted.get(w.win)
            if not text:
                text = _fallback_text(w, window_budget(w, tone, language), language)
                if warnings is not None:
                    warnings.append(f"win {w.win}: using source transcript as narration")
            segments[w.win] = text
            prev_text = text

    return [
        {"win": w.win, "start": w.start, "end": w.end, "text": segments[w.win]}
        for w in windows
    ]


# --------------------------------------------------------------------------
# TTS engines
# --------------------------------------------------------------------------

def _wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        return wf.getnframes() / float(wf.getframerate() or 1)


def _pcm16_bytes(samples: Any, sample_rate: int) -> bytes:
    import array
    import io as _io

    if hasattr(samples, "tolist"):
        values = samples.tolist()
    else:
        values = list(samples)
    ints = array.array("h", [max(-32767, min(32767, int(float(x) * 32767))) for x in values])
    buf = _io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(ints.tobytes())
    return buf.getvalue()


class KokoroEngine:
    """Kokoro-82M via kokoro-onnx; weights downloaded on first use."""

    name = "kokoro"

    def __init__(self, model_dir: Path | None = None):
        self.model_dir = model_dir
        self._model = None

    def _dir(self) -> Path:
        if self.model_dir is None:
            from backend.core.path_utils import get_data_directory

            self.model_dir = Path(get_data_directory()) / "tts-models" / "kokoro"
        return Path(self.model_dir)

    def ensure_files(self) -> tuple[Path, Path]:
        directory = self._dir()
        directory.mkdir(parents=True, exist_ok=True)
        paths = {}
        for filename, (url, size, sha) in KOKORO_FILES.items():
            dest = directory / filename
            if dest.exists() and dest.stat().st_size == size and hashlib.sha256(dest.read_bytes()).hexdigest() == sha:
                paths[filename] = dest
                continue
            with _KOKORO_DL_LOCK:
                # Re-check inside the lock: a parallel export may have won the race.
                if dest.exists() and dest.stat().st_size == size and hashlib.sha256(dest.read_bytes()).hexdigest() == sha:
                    paths[filename] = dest
                    continue
                import shutil as _shutil

                free = _shutil.disk_usage(directory).free
                if free < int(size * 1.2):
                    raise RuntimeError(f"not enough disk space to download Kokoro model {filename}")
                tmp = dest.with_suffix(dest.suffix + f".{threading.get_ident()}.part")
                logger.info(f"downloading Kokoro model file {filename} from {url}")
                urllib.request.urlretrieve(url, tmp)  # noqa: S310 - fixed release URL above
                digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
                if digest != sha:
                    tmp.unlink(missing_ok=True)
                    raise RuntimeError(f"Kokoro download checksum mismatch for {filename}")
                tmp.replace(dest)
                paths[filename] = dest
        return paths["kokoro-v1.0.fp16.onnx"], paths["voices-v1.0.bin"]

    def _load(self):
        if self._model is None:
            from kokoro_onnx import Kokoro

            model_path, voices_path = self.ensure_files()
            self._model = Kokoro(str(model_path), str(voices_path))
        return self._model

    @staticmethod
    def lang_for_voice(voice: str) -> str:
        return {"a": "en-us", "b": "en-gb", "j": "ja", "z": "zh"}.get((voice or "a")[:1], "en-us")

    def synthesize(self, text: str, voice: str | None = None, speed: float = 1.0,
                   lang: str | None = None) -> tuple[bytes, list[tuple[str, float, float]]]:
        model = self._load()
        voice = voice or "af_heart"
        if (voice or "")[:1] in ("j", "z"):
            raise RuntimeError(
                f"Kokoro voice {voice!r} needs the Japanese/Chinese model bundle, "
                "which is not bundled (only the English v1.0 model downloads). "
                "Pick an English voice (af_*/am_*/bf_*/bm_*).")
        lang = lang or self.lang_for_voice(voice)
        timings: list[tuple[str, float, float]] = []
        samples = None
        sample_rate = 24000
        create_timed = getattr(model, "create_timed", None)
        if callable(create_timed):
            try:
                samples, sample_rate, phoneme_timings = create_timed(text, voice=voice, lang=lang, speed=speed)
                word, ws, we = "", None, 0.0
                for ph in phoneme_timings or []:
                    if isinstance(ph, dict):
                        ptext = str(ph.get("phoneme", ""))
                        ps = ph.get("start_ts", ph.get("start"))
                        pe = ph.get("end_ts", ph.get("end"))
                    elif hasattr(ph, "phoneme"):
                        # kokoro-onnx 0.6.1 Timing dataclass: phoneme/start/end
                        ptext = str(ph.phoneme)
                        ps = getattr(ph, "start", None)
                        if ps is None:
                            ps = getattr(ph, "start_ts", None)
                        pe = getattr(ph, "end", None)
                        if pe is None:
                            pe = getattr(ph, "end_ts", None)
                    else:
                        ptext, ps, pe = str(ph[0]), ph[1], ph[2]
                    if ps is None or pe is None:
                        continue
                    ps, pe = float(ps), float(pe)
                    if ws is None:
                        ws = ps
                    word += ptext
                    we = pe
                    if ptext.endswith(" ") or ptext == " ":
                        if word.strip():
                            timings.append((word.strip(), ws, we))
                        word, ws = "", None
                if word.strip() and ws is not None:
                    timings.append((word.strip(), ws, we))
            except Exception:  # noqa: BLE001 - fall back to untimed synthesis
                logger.debug("kokoro create_timed failed; falling back to create()", exc_info=True)
                samples = None
        if samples is None:
            samples, sample_rate = model.create(text, voice=voice, lang=lang, speed=speed)
        return _pcm16_bytes(samples, int(sample_rate)), timings


class QwenCloneEngine:
    """User's local Qwen3-TTS clone server (anime pipeline), HTTP WAV in/out."""

    name = "qwen_clone"

    def __init__(self, base_url: str = DEFAULT_QWEN_BASE_URL):
        self.base_url = (base_url or DEFAULT_QWEN_BASE_URL).rstrip("/")

    def health(self) -> dict[str, Any]:
        with urllib.request.urlopen(f"{self.base_url}/health", timeout=5) as resp:  # noqa: S310 - local server
            return json.loads(resp.read().decode("utf-8"))

    def synthesize(self, text: str, voice: str | None = None, speed: float = 1.0,
                   lang: str | None = None) -> tuple[bytes, list[tuple[str, float, float]]]:
        import requests

        try:
            resp = requests.post(f"{self.base_url}/cosy", json={"text": text, "speed": speed}, timeout=300)
        except requests.RequestException as exc:
            raise RuntimeError(
                f"local voice server unreachable at {self.base_url} ({exc}). "
                "Start your anime-pipeline TTS server (port 5003) or switch the narration engine to Kokoro."
            ) from exc
        if resp.status_code != 200:
            raise RuntimeError(
                f"local voice server error {resp.status_code}: {resp.text[:200]}")
        content = resp.content or b""
        if len(content) < 12 or content[:4] != b"RIFF" or content[8:12] != b"WAVE":
            raise RuntimeError(
                f"local voice server returned non-WAV audio ({len(content)} bytes) from {self.base_url}")
        return content, []


def _edge_rate(speed: float) -> str:
    """Speed multiplier -> edge-tts signed-percent rate (edge-tts rejects '0%')."""
    try:
        s = float(speed)
    except (TypeError, ValueError):
        s = 1.0
    if not math.isfinite(s) or s <= 0:
        s = 1.0
    pct = round((s - 1.0) * 100)
    return f"+{pct}%" if pct >= 0 else f"{pct}%"


def _strip_edge_gender(v: str) -> str:
    while True:
        stripped = re.sub(r"-(female|male)$", "", v, flags=re.I)
        if stripped == v:
            return v
        v = stripped


def is_edge_voice_id(v) -> bool:
    if not isinstance(v, str):
        return False
    return bool(EDGE_VOICE_RE.match(_strip_edge_gender(v.strip())))


def _edge_voice_id(voice: str | None) -> str:
    v = _strip_edge_gender((voice or "").strip())
    # Empty, a Kokoro voice saved under another engine, or any non-Edge id.
    if is_edge_voice_id(v):
        return v
    return DEFAULT_EDGE_VOICE


def _strip_emoji(text: str) -> str:
    # Edge reads emoji names aloud and emits spurious word boundaries for them.
    return re.sub(
        r"[\U0001F000-\U0001FAFF\u200D\u20E3\uFE0F\u2194-\u21AA\u231A-\u23FA"
        r"\u2600-\u26FF\u2700-\u27BF\u2B00-\u2BFF\u2934-\u2935\u3030\u303D\u3297\u3299]",
        "", text)


class EdgeTTSEngine:
    """Microsoft Edge TTS via edge-tts: MP3 bytes + word-boundary timings."""

    name = "edge"

    def __init__(self):
        self._loop = None
        self._thread = None
        self._loop_lock = threading.Lock()
        self.fut_timeout: float | None = None  # None -> _EDGE_TOTAL_TIMEOUT + 120 at call time

    def _ensure_loop(self):
        with self._loop_lock:
            if self._loop is None or self._loop.is_closed():
                loop = asyncio.new_event_loop()

                def runner() -> None:
                    asyncio.set_event_loop(loop)
                    loop.run_forever()

                thread = threading.Thread(target=runner, daemon=True, name="edge-tts-loop")
                thread.start()
                self._loop, self._thread = loop, thread
            return self._loop

    def close(self) -> None:
        loop, thread = self._loop, self._thread
        if loop is None:
            return
        self._loop = None
        self._thread = None
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass
        if thread is not None:
            thread.join(timeout=10)
            if thread.is_alive():
                logger.warning("edge-tts loop thread did not stop within 10s; loop thread leaked")
        if not loop.is_running() and not loop.is_closed():
            loop.close()

    async def _collect(self, edge_tts_mod, text: str, voice_id: str, rate: str):
        kwargs: dict[str, Any] = {"rate": rate}
        # boundary= exists in edge-tts >= 7; older versions reject the kwarg.
        if "boundary" in inspect.signature(edge_tts_mod.Communicate.__init__).parameters:
            kwargs["boundary"] = "WordBoundary"
        communicate = edge_tts_mod.Communicate(text, voice=voice_id, **kwargs)
        audio = bytearray()
        timings: list[tuple[str, float, float]] = []
        stream = communicate.stream().__aiter__()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _EDGE_TOTAL_TIMEOUT
        try:
            while True:
                # Idle timeout resets on every chunk; the total cap never resets.
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise RuntimeError(
                        f"edge-tts exceeded the total timeout ({_EDGE_TOTAL_TIMEOUT:.0f}s cap) "
                        "for this synthesis attempt")
                timeout = min(_EDGE_IDLE_TIMEOUT, remaining)
                try:
                    chunk = await asyncio.wait_for(stream.__anext__(), timeout=timeout)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError as exc:
                    if loop.time() >= deadline:
                        raise RuntimeError(
                            f"edge-tts exceeded the total timeout ({_EDGE_TOTAL_TIMEOUT:.0f}s cap) "
                            "for this synthesis attempt") from exc
                    raise RuntimeError(
                        "edge-tts stalled (no audio/boundary data within "
                        f"{_EDGE_IDLE_TIMEOUT:.0f}s); the Microsoft endpoint may be "
                        "throttling, offline, or the voice may not exist") from exc
                if chunk.get("type") == "audio":
                    audio.extend(chunk.get("data") or b"")
                elif chunk.get("type") == "WordBoundary":
                    word = str(chunk.get("text") or "").strip()
                    start = int(chunk.get("offset") or 0) / 1e7  # ticks are 100ns units
                    if word:
                        timings.append((word, start, start + int(chunk.get("duration") or 0) / 1e7))
        finally:
            aclose = getattr(stream, "aclose", None)
            if callable(aclose):
                try:
                    await asyncio.wait_for(aclose(), 5)
                except Exception:  # noqa: BLE001 - closing the stream is best-effort (incl. TimeoutError)
                    pass
        if not audio:
            raise RuntimeError("edge-tts returned no audio")
        return bytes(audio), timings

    def synthesize(self, text: str, voice: str | None = None, speed: float = 1.0,
                   lang: str | None = None) -> tuple[bytes, list[tuple[str, float, float]]]:
        try:
            import edge_tts
        except ImportError as exc:
            raise RuntimeError(
                "edge-tts is not installed (pip install edge-tts), or switch "
                "the narration engine to Kokoro (Kokoro may also be absent "
                "outside desktop installs, e.g. Docker)") from exc
        # Deterministic edge-tts failures (bad voice / rejected response) must
        # not retry. Resolve the classes defensively so test fakes can supply
        # them via an ``exceptions`` attribute/submodule too.
        fatal: tuple[type[BaseException], ...] = ()
        try:
            from edge_tts.exceptions import NoAudioReceived, UnexpectedResponse

            fatal = (NoAudioReceived, UnexpectedResponse)
        except Exception:  # noqa: BLE001 - fall through to the getattr chain below
            exc_mod = getattr(edge_tts, "exceptions", None)
            fatal = tuple(
                cls for cls in (
                    getattr(exc_mod, "NoAudioReceived", None),
                    getattr(exc_mod, "UnexpectedResponse", None),
                )
                if isinstance(cls, type) and issubclass(cls, BaseException))
        clean = _strip_emoji(text).strip() or text
        voice_id = _edge_voice_id(voice)
        rate = _edge_rate(speed)
        loop = self._ensure_loop()
        fut_timeout = self.fut_timeout if self.fut_timeout is not None else _EDGE_TOTAL_TIMEOUT + 120
        last: Exception | None = None
        for attempt in range(_EDGE_ATTEMPTS):
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    self._collect(edge_tts, clean, voice_id, rate), loop)
                try:
                    return fut.result(timeout=fut_timeout)
                except TimeoutError as exc:
                    fut.cancel()
                    raise _EdgeStepTimeout(
                        f"edge-tts timed out after {fut_timeout:.0f}s "
                        f"(voice={voice_id!r})") from exc
            except _EdgeStepTimeout:
                raise
            except fatal as exc:
                raise RuntimeError(
                    f"edge-tts rejected this synthesis (voice may not exist): {exc} "
                    f"(voice={voice_id!r})") from exc
            except Exception as exc:  # noqa: BLE001 - retry, then surface the last failure
                last = exc
                logger.warning(f"edge-tts attempt {attempt + 1}/{_EDGE_ATTEMPTS} failed "
                               f"(voice={voice_id!r}): {exc}")
                if attempt + 1 < _EDGE_ATTEMPTS:
                    time.sleep(float(attempt + 1))
        raise RuntimeError(
            f"edge-tts failed after {_EDGE_ATTEMPTS} attempts (voice {voice_id!r}): {last}. "
            "Check the network connection and voice name, or switch to Kokoro.") from last


def get_engine(name: str | None, *, model_dir: Path | None = None,
               qwen_base_url: str | None = None):
    key = (name or "kokoro").strip().lower()
    if key in ("qwen_clone", "qwen", "clone", "local"):
        return QwenCloneEngine(qwen_base_url or DEFAULT_QWEN_BASE_URL)
    if key in ("edge", "edge_tts", "azure"):
        return EdgeTTSEngine()
    if key == "kokoro":
        return KokoroEngine(model_dir=model_dir)
    raise ValueError(f"unknown narration engine: {name!r} (expected 'kokoro', 'qwen_clone' or 'edge')")


# --------------------------------------------------------------------------
# Prepare narration timeline + mixing
# --------------------------------------------------------------------------

def _atempo_chain(tempo: float) -> str:
    parts = []
    remaining = float(tempo)
    while remaining > 2.0:
        parts.append("atempo=2.0")
        remaining /= 2.0
    while remaining < 0.5:
        parts.append("atempo=0.5")
        remaining /= 0.5
    parts.append(f"atempo={remaining:.4f}")
    return ",".join(parts)


def _transcode_to_wav(ffmpeg: str, path: Path) -> None:
    """Engines may return non-WAV audio (Edge TTS returns MP3); convert in place
    so the wave-based probing/fitting below works for every engine."""
    with path.open("rb") as fh:
        if fh.read(4) == b"RIFF":
            return
    conv = path.with_suffix(".conv.wav")
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(path),
             "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le", str(conv)],
            capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=600)
    except FileNotFoundError as exc:
        raise RuntimeError(f"ffmpeg not found ({ffmpeg!r}): cannot transcode narration audio to WAV") from exc
    if proc.returncode != 0 or not conv.exists():
        conv.unlink(missing_ok=True)
        raise RuntimeError(f"narration audio transcode to WAV failed: {(proc.stderr or '')[-300:]}")
    conv.replace(path)


def _first_audible_seconds(path: Path, threshold: float = 0.01) -> float:
    """Seconds from file start to the first sample above threshold (head trim)."""
    try:
        import array

        with wave.open(str(path), "rb") as wf:
            sr = wf.getframerate() or 1
            ch = max(1, wf.getnchannels())
            if wf.getsampwidth() != 2:
                return 0.0
            data = wf.readframes(wf.getnframes())
        arr = array.array("h")
        arr.frombytes(data[: len(data) // 2 * 2])
        limit = int(32767 * threshold)
        for i in range(0, len(arr), ch):
            if abs(arr[i]) > limit:
                return (i // ch) / float(sr)
    except Exception:  # noqa: BLE001 - timing estimate only
        return 0.0
    return 0.0


def _last_audible_seconds(path: Path, threshold: float = 0.01) -> float:
    """Seconds from file start to the last sample above threshold (audible end)."""
    try:
        import array

        with wave.open(str(path), "rb") as wf:
            sr = wf.getframerate() or 1
            ch = max(1, wf.getnchannels())
            if wf.getsampwidth() != 2:
                return 0.0
            data = wf.readframes(wf.getnframes())
        arr = array.array("h")
        arr.frombytes(data[: len(data) // 2 * 2])
        limit = int(32767 * threshold)
        for i in range((len(arr) // ch - 1) * ch, -1, -ch):
            if abs(arr[i]) > limit:
                return (i // ch) / float(sr)
    except Exception:  # noqa: BLE001 - timing estimate only
        return 0.0
    return 0.0


_DECIDE_PROMPT = (
    "You decide whether adding AI voice-over narration (ducked under the original "
    "audio) would improve this short clip. Narration helps when the clip is mostly "
    "visual, sparse or confusing without context, has dead air, or needs setup. "
    "It hurts when the value is fast banter, punchlines, timing, or dense dialogue "
    "talking over it would destroy. Judge from transcript density and content. "
    'Output JSON only: {"use_narration": true/false, "reason": "<=10 words>"}'
)


def narration_suits(entries, clip_start: float, clip_end: float) -> tuple[bool, str]:
    """Local-AI decision (+ heuristic fallback): should this clip be narrated?

    Returns (use_narration, reason). The reason is export metadata, phrased for
    the manifest/QA trail rather than end viewers.
    """
    lines: list[str] = []
    words = 0
    speech = 0.0
    for e in entries or []:
        try:
            s, t = _entry_times(e)
        except Exception:  # noqa: BLE001 - bad rows are skipped
            continue
        if t <= clip_start or s >= clip_end:
            continue
        text = str(e.get("text") or "").strip()
        if not text:
            continue
        lines.append(text)
        words += len(text.split())
        speech += min(t, clip_end) - max(s, clip_start)
    dur = max(0.1, clip_end - clip_start)
    if not lines:
        return False, "auto-narration: no dialogue in clip"
    wps = words / dur
    coverage = min(1.0, speech / dur)
    data = {
        "duration_sec": round(dur, 1),
        "words": words,
        "words_per_sec": round(wps, 2),
        "speech_coverage": round(coverage, 2),
        "transcript": lines[:40],
    }
    try:
        from backend.services.studio.intelligence import text_json
        try:
            result = text_json(_DECIDE_PROMPT, data)
        except Exception:  # noqa: BLE001 - direct endpoint, same as generate_script
            result = _direct_llm_json(_DECIDE_PROMPT, data)
        if isinstance(result, dict) and "use_narration" in result:
            raw = result["use_narration"]
            use = raw if isinstance(raw, bool) else (
                str(raw).strip().lower() in ("true", "yes", "1")
                if isinstance(raw, str) else bool(raw))
            reason = str(result.get("reason") or "")[:80]
            return use, f"auto-narration {'yes' if use else 'no'}: {reason}".rstrip(": ")
    except Exception:  # noqa: BLE001 - heuristic fallback below
        pass
    use = wps < 2.4 or coverage < 0.55
    return use, (f"auto-narration heuristic {'yes' if use else 'no'} "
                 f"({wps:.1f} wps, coverage {coverage:.0%})")


def prepare_narration(*, entries, clip_start: float, clip_end: float, ffmpeg: str,
                      workdir: Path, engine=None, engine_name: str | None = None,
                      voice: str | None = None, tone: str = "explainer",
                      language: str | None = None, qwen_base_url: str | None = None,
                      mode: str = "full") -> dict[str, Any]:
    """Script + TTS + fit per window; returns timeline wav path + caption entries.

    Caption entries use source-clock string times (same shape as SRT rows) so
    publish_export's slice_srt can consume them unchanged.
    """
    from backend.pipeline.quality import to_srt_time

    windows = (build_gap_windows(entries, clip_start, clip_end) if mode == "gaps"
               else build_windows(entries, clip_start, clip_end))
    if not windows and mode == "gaps":
        raise ValueError("没有可解说的说话间隙（no silent gaps to narrate in this clip）")
    if not windows:
        raise ValueError("没有可用的字幕文本来生成解说（no transcript lines in clip range）")
    language = language or detect_language(windows)
    warnings: list[str] = []
    expected_locale = {"en": "en", "zh": "zh", "ja": "ja", "ko": "ko"}.get(language)
    if expected_locale and voice and is_edge_voice_id(voice):
        if str(voice).split("-", 1)[0].lower() != expected_locale:
            warnings.append(f"voice {voice!r} locale does not match narration language {language!r}")
    segments = generate_script(windows, tone=tone, language=language, warnings=warnings)
    eng = engine or get_engine(engine_name, qwen_base_url=qwen_base_url)
    health_fn = getattr(eng, "health", None)
    if callable(health_fn):
        try:
            h = health_fn()
            if isinstance(h, dict) and h.get("stale"):
                warnings.append("voice server reference changed on disk; restart it to pick up the new voice")
        except Exception as exc:  # noqa: BLE001 - synthesize() will surface the real failure
            warnings.append(f"voice server health check failed: {exc}")
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    fit_paths: list[Path] = []
    caption_entries: list[dict[str, Any]] = []
    warned_no_timings = False
    # Pad each segment up to the next window so non-contiguous gap windows still
    # assemble onto the clip's full timeline. Full-mode windows are contiguous,
    # so there this is exactly the window duration.
    pad_by_win: dict[int, float] = {}
    for i, w in enumerate(windows):
        next_start = windows[i + 1].start if i + 1 < len(windows) else clip_end
        pad_by_win[w.win] = max(w.end - w.start, next_start - w.start)
    try:
        for seg in segments:
            window_dur = max(0.2, seg["end"] - seg["start"])
            pad_dur = pad_by_win.get(seg["win"], window_dur)
            wav_bytes, timings = eng.synthesize(seg["text"], voice=voice, speed=1.0)
            raw_path = workdir / f"seg{seg['win']}.wav"
            raw_path.write_bytes(wav_bytes)
            _transcode_to_wav(ffmpeg, raw_path)
            dur = _wav_duration(raw_path)
            head_trim = _first_audible_seconds(raw_path)
            last_audible = _last_audible_seconds(raw_path)
            # Silent/degenerate file: no audible sample found, fall back to total span.
            audible_dur = max(0.1, last_audible - head_trim) if last_audible > 0 else max(0.1, dur - head_trim)
            ratio = audible_dur / window_dur if window_dur else 1.0
            if ratio > 1.07:
                speed = min(ratio, 1.25)
                wav_bytes, timings = eng.synthesize(seg["text"], voice=voice, speed=speed)
                raw_path.write_bytes(wav_bytes)
                _transcode_to_wav(ffmpeg, raw_path)
                dur = _wav_duration(raw_path)  # already at the re-synthesized speed
                head_trim = _first_audible_seconds(raw_path)
                last_audible = _last_audible_seconds(raw_path)
                audible_dur = max(0.1, last_audible - head_trim) if last_audible > 0 else max(0.1, dur - head_trim)
                ratio = audible_dur / window_dur if window_dur else 1.0
            atempo = min(ratio, 1.6) if ratio > 1.03 else 1.0
            speech_dur = min(window_dur, max(0.1, audible_dur / atempo))
            if audible_dur / atempo > window_dur * 1.02:
                warnings.append(f"win {seg['win']}: narration too long, tail trimmed to fit window")
            if seg["text"].strip() and not timings and not warned_no_timings:
                warnings.append("engine returned no word timings; captions are estimated")
                warned_no_timings = True
            # Fit file: trim head/tail silence, tempo-fit, pad/trim to the window.
            fit_path = workdir / f"fit{seg['win']}.wav"
            trim = ("silenceremove=start_periods=1:start_silence=0.1:start_threshold=-40dB:detection=peak,"
                    "areverse,silenceremove=start_periods=1:start_silence=0.1:start_threshold=-40dB:detection=peak,"
                    "areverse")
            filt = trim + (f",{_atempo_chain(atempo)}" if atempo != 1.0 else "")
            filt += f",aresample=48000,apad=whole_dur={pad_dur:.3f},atrim=end={pad_dur:.3f}"
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(raw_path),
                 "-af", filt, str(fit_path)],
                capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=600)
            if proc.returncode != 0 or not fit_path.exists():
                raise RuntimeError(f"narration segment {seg['win']} fit failed: {(proc.stderr or '')[-300:]}")
            fit_paths.append(fit_path)

            # Caption words: engine timings if present (scale out the atempo
            # applied after synthesis), else proportional by characters.
            words: list[tuple[str, float, float]] = []
            # The fit filter keeps 0.1s of head silence; match captions to it.
            eff_head = max(0.0, head_trim - 0.1)
            if timings:
                for wtext, ws, we in timings:
                    words.append((wtext,
                                  seg["start"] + max(0.0, (ws - eff_head) / atempo),
                                  seg["start"] + max(0.0, (we - eff_head) / atempo)))
            else:
                tokens = seg["text"].split()
                weights = [len(t) + 1 for t in tokens]
                total_w = sum(weights) or 1
                # Fit filter keeps first min(head_trim, 0.1)s of silence (pre-atempo), so onset is offset by that.
                cursor = seg["start"] + min(head_trim, 0.1) / atempo
                for tok, weight in zip(tokens, weights):
                    span = speech_dur * weight / total_w
                    words.append((tok, cursor, cursor + span))
                    cursor += span
            # Group into cues of <=3 words / <=24 chars.
            joiner = "" if language in ("ja", "zh") else " "
            cue: list[tuple[str, float, float]] = []
            for word in words:
                if word[1] >= seg["end"]:
                    continue
                if cue and (len(cue) >= 3 or sum(len(w[0]) + 1 for w in cue) + len(word[0]) > 24):
                    caption_entries.append({
                        "start_time": to_srt_time(cue[0][1]),
                        "end_time": to_srt_time(min(cue[-1][2], seg["end"])),
                        "text": joiner.join(w[0] for w in cue),
                    })
                    cue = []
                cue.append(word)
            if cue:
                caption_entries.append({
                    "start_time": to_srt_time(cue[0][1]),
                    "end_time": to_srt_time(min(cue[-1][2], seg["end"])),
                    "text": joiner.join(w[0] for w in cue),
                })
    finally:
        close_engine = getattr(eng, "close", None)
        if callable(close_engine):
            close_engine()

    timeline = workdir / "narration_timeline.wav"
    initial_pad = max(0.0, windows[0].start - clip_start)
    inputs: list[str] = []
    filters: list[str] = []
    labels: list[str] = []
    input_idx = 0
    if initial_pad > 0.05:
        inputs += ["-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate=48000:d={initial_pad:.3f}"]
        labels.append("[0:a]")
        input_idx = 1
    for i, fp in enumerate(fit_paths):
        inputs += ["-i", str(fp)]
        filters.append(f"[{input_idx + i}:a]aformat=sample_rates=48000:channel_layouts=stereo[p{i}]")
        labels.append(f"[p{i}]")
    graph = ";".join(filters + ["".join(labels) + f"concat=n={len(labels)}:v=0:a=1[out]"])
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *inputs,
         "-filter_complex", graph, "-map", "[out]", str(timeline)],
        capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=600)
    if proc.returncode != 0 or not timeline.exists():
        raise RuntimeError(f"narration timeline assembly failed: {(proc.stderr or '')[-300:]}")

    if mode == "gaps":
        # The speakers keep their own burned captions; the sparse recap is
        # extra context, not a replacement transcript.
        caption_entries = []
    return {
        "timeline_wav": timeline,
        "caption_entries": caption_entries,
        "warnings": warnings,
        "segments": segments,
        "language": language,
    }


def mix_narration(ffmpeg: str, video_path: Path, timeline_wav: Path, duration: float,
                  duck_db: float = -12.0, duck_only: bool = False) -> bool:
    """Duck original audio under narration (constant pre-cut + sidechain), video copied.

    ``duck_only`` leaves the bed at full level and lets the sidechain duck it
    only while narration actually plays (gap mode: the speakers stay untouched).
    """
    tmp = video_path.with_name(video_path.stem + ".narrated.mp4")
    bed_gain = "0dB" if duck_only else f"{duck_db}dB"
    graph = (
        f"[0:a]aformat=sample_rates=48000:channel_layouts=stereo,aresample=48000,volume={bed_gain}[bed];"
        "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,aresample=48000,asplit=2[narr][key];"
        "[bed][key]sidechaincompress=threshold=0.04:ratio=5:attack=12:release=500:"
        "detection=rms:makeup=1[ducked];"
        f"[narr][ducked]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
        f"atrim=end={duration:.3f},asetpts=PTS-STARTPTS[aout]"
    )
    def _run(g: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(video_path), "-i", str(timeline_wav),
             "-filter_complex", g, "-map", "0:v", "-map", "[aout]",
             "-c:v", "copy", "-c:a", "aac", "-b:a", "256k", "-ar", "48000",
             "-movflags", "+faststart", str(tmp)],
            capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=900)

    proc = _run(graph)
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        # No original audio track: narration alone becomes the audio track.
        tmp.unlink(missing_ok=True)
        graph2 = (
            "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,aresample=48000,"
            f"atrim=end={duration:.3f},asetpts=PTS-STARTPTS[aout]"
        )
        proc = _run(graph2)
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        logger.warning(f"narration mix failed: {(proc.stderr or '')[-300:]}")
        return False
    tmp.replace(video_path)
    return True
