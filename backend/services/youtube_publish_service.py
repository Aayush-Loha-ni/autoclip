"""AutoClip glue around the standalone YouTube uploader core.

The core (`youtube_publisher`) knows OAuth + resumable upload but nothing
about AutoClip. This module supplies AutoClip's data directory, renders the
clip with the existing publish exporter, writes publish records in the same
shape as Upload-Post records, and runs uploads as background jobs like the
other publishers. Scheduling uses YouTube's own `publishAt` (the video is
uploaded private and flipped public by YouTube at the chosen time), so the
PC does not need to stay on.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from backend.services import youtube_publisher as core
from backend.services.publish_common import atomic_write_json

logger = logging.getLogger(__name__)


def _data_dir() -> Path:
    from backend.core.path_utils import get_data_directory

    return Path(get_data_directory())


# --- config / connect (thin wrappers so callers never pass data_dir) ----------

def load_status() -> dict[str, Any]:
    return core.status(_data_dir())


def save_client(text: str) -> dict[str, Any]:
    # JSON text only at the service layer: core.parse_client also accepts a
    # local file path, which would turn this endpoint into a file probe.
    if not (text or "").strip().startswith("{"):
        raise ValueError("Paste the Google client JSON text (Desktop app), not a file path.")
    return core.set_client(_data_dir(), text)


def clear_client() -> dict[str, Any]:
    core.clear_config(_data_dir())
    return load_status()


def begin_connect_url(redirect_uri: str) -> str:
    return core.begin_connect(_data_dir(), redirect_uri)


def finish_connect(state: str, code: str, error: str = "") -> str | None:
    return core.finish_connect(_data_dir(), state, code, error)


def disconnect_account() -> dict[str, Any]:
    return core.disconnect(_data_dir())


def get_access_token() -> str:
    """For stats fetching; refreshes the stored token when due."""
    return core._access_token(_data_dir())


def is_connected() -> bool:
    cfg = core.load_config(_data_dir())
    return bool(cfg.client_id and cfg.refresh_token)


# --- publish request / records / jobs ------------------------------------------

@dataclass
class YoutubePublishRequest:
    project_id: str
    clip_id: str
    title: str | None = None
    description: str | None = None
    subtitles: bool = True
    title_card: bool = True
    preset: str | None = None
    scheduled_date: str | None = None
    timezone: str | None = None
    visibility: str = "public"
    category: str = "22"
    narration: bool | None = None
    narration_engine: str | None = None
    narration_voice: str | None = None
    narration_tone: str | None = None
    # None = auto-detect (AI narration applied during export -> disclose).
    contains_synthetic_media: bool | None = None
    output_variant_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def records_dir(project_id: str) -> Path:
    from backend.core.path_utils import get_project_directory

    directory = Path(get_project_directory(project_id)) / "output" / "publish"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _write_record(project_id: str, record: dict[str, Any]) -> Path:
    path = records_dir(project_id) / f"{record['request_id']}.json"
    atomic_write_json(path, record, indent=2)
    return path


def list_records(project_id: str) -> list[dict[str, Any]]:
    out = []
    for path in records_dir(project_id).glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("provider") == "youtube":
            out.append(record)
    out.sort(key=lambda r: r.get("submitted_at") or "", reverse=True)
    return out


def all_records() -> list[dict[str, Any]]:
    """Every YouTube publish record across projects (for the stats loop)."""
    from backend.core.path_utils import get_data_directory

    projects = Path(get_data_directory()) / "projects"
    out: list[dict[str, Any]] = []
    if projects.is_dir():
        for record_path in projects.glob("*/output/publish/*.json"):
            try:
                record = json.loads(record_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(record, dict) and record.get("provider") == "youtube":
                out.append(record)
    out.sort(key=lambda r: r.get("submitted_at") or "", reverse=True)
    return out


def normalize_record_for_performance(record: dict[str, Any]) -> dict[str, Any]:
    """Adapt a publish_clip record to youtube_performance's reader shapes.

    Records store publish time as uploaded_at/submitted_at and ranking
    features nested under features/audio_scorecard; the performance readers
    expect published_at and top-level/subscores feature fields. Without this
    flattening every real record is excluded from analysis.
    """
    flat = dict(record)
    published = record.get("uploaded_at") or record.get("submitted_at")
    if published and not flat.get("published_at"):
        flat["published_at"] = published
    feats = record.get("features") or {}
    if isinstance(feats, dict):
        for key, value in feats.items():
            flat.setdefault(key, value)
        # Performance "length" reader accepts duration/duration_seconds/length.
        if flat.get("duration") is None and feats.get("duration_sec") is not None:
            flat["duration"] = feats["duration_sec"]
    if flat.get("score") is None and flat.get("final_score") is not None:
        flat["score"] = flat["final_score"]
    card = record.get("audio_scorecard") or {}
    subscores: dict[str, Any] = {}
    if isinstance(card, dict):
        for key in ("hook", "moment", "energy", "pace", "look"):
            if card.get(key) is not None:
                subscores[key] = card[key]
                flat.setdefault(key, card[key])
    for key in ("hook_score", "moment_score"):
        if feats.get(key) is not None:
            subscores.setdefault(key.rsplit("_score", 1)[0], feats[key])
    if subscores:
        merged = dict(subscores)
        existing = flat.get("subscores")
        if isinstance(existing, dict):
            merged.update(existing)
        flat["subscores"] = merged
    return flat


def list_published_links(*, include_channel: bool = False, include_stats: bool = False,
                         token_provider=None) -> dict[str, Any]:
    """All YouTube links for videos this app published, newest first.

    Sources: local publish records (always), optionally merged with the
    channel's current uploads playlist (``include_channel``), deduped by
    video_id. Future-scheduled records are excluded until their publish
    time — including from the channel merge, whose uploads playlist also
    contains those still-private videos. ``text`` is the copy-paste batch
    list (one URL per line, Shorts URL preferred). ``include_stats``
    attaches views/likes/comments. A channel-sync failure degrades to
    records-only with ``warning`` set instead of failing the whole list.
    """
    entries: dict[str, dict[str, Any]] = {}
    excluded_ids: set[str] = set()
    warning = ""
    truncated = False
    now = datetime.now(timezone.utc)
    for record in all_records():
        vid = str(record.get("video_id") or "").strip()
        if not vid or vid in entries or vid in excluded_ids:
            continue
        if record.get("status") == "scheduled":
            raw_pub = record.get("publish_at")
            try:
                if not raw_pub or _parse_publish_at(str(raw_pub), None) > now:
                    excluded_ids.add(vid)
                    continue
            except (ValueError, TypeError):
                excluded_ids.add(vid)
                continue
        entries[vid] = {
            "video_id": vid,
            "url": record.get("url") or f"https://www.youtube.com/watch?v={vid}",
            "shorts_url": record.get("shorts_url", ""),
            "title": record.get("title", ""),
            "published_at": record.get("uploaded_at") or record.get("submitted_at") or "",
            "status": "published" if record.get("status") == "scheduled" else record.get("status", "published"),
            "privacy": record.get("privacy", ""),
            "source": "autoclip",
            "channel_title": record.get("channel_title", ""),
        }

    if include_channel:
        from backend.services import youtube_stats as ystats

        try:
            channel_entries, truncated = ystats.fetch_channel_uploads_with_meta(
                token_provider or get_access_token)
        except Exception as exc:  # noqa: BLE001 - sync is optional enrichment
            warning = str(exc)[:300]
        else:
            for ch in channel_entries:
                vid = ch["video_id"]
                if vid in excluded_ids:
                    continue
                if vid in entries:
                    if not entries[vid].get("title") and ch.get("title"):
                        entries[vid]["title"] = ch["title"]
                    if not entries[vid].get("published_at") and ch.get("published_at"):
                        entries[vid]["published_at"] = ch["published_at"]
                    continue
                entries[vid] = {**ch, "status": "published", "privacy": "", "channel_title": ""}

    links = list(entries.values())
    if include_stats and links:
        from backend.services import youtube_stats as ystats

        stats = ystats.fetch_statistics([e["video_id"] for e in links], token_provider or get_access_token)
        for entry in links:
            found = stats.get(entry["video_id"])
            if found:
                entry.update(found)

    def _ts(value: Any) -> float:
        try:
            return _parse_publish_at(str(value), None).timestamp() if value else 0.0
        except (ValueError, TypeError):
            return 0.0

    links.sort(key=lambda e: _ts(e.get("published_at")), reverse=True)
    text = "\n".join(e.get("shorts_url") or e.get("url", "") for e in links)
    return {"count": len(links), "links": links, "text": text, "warning": warning, "truncated": truncated}

_jobs: dict[str, dict[str, Any]] = {}
_jobs_lock = threading.Lock()


def _jobs_dir() -> Path:
    directory = _data_dir() / "publish_jobs"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _remember_job(job: dict[str, Any]) -> None:
    stored = dict(job)
    with _jobs_lock:
        _jobs[stored["job_id"]] = stored
    path = _jobs_dir() / f"yt_{stored['job_id']}.json"
    tmp = path.with_name(f".yt_{stored['job_id']}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_job(job_id: str) -> dict[str, Any] | None:
    # Job ids are uuid4 hex-with-dashes generated above; anything else (e.g.
    # a %2F-encoded traversal attempt) must never reach the filesystem path.
    if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", job_id or ""):
        return None
    with _jobs_lock:
        if job_id in _jobs:
            return dict(_jobs[job_id])
    path = _jobs_dir() / f"yt_{job_id}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


_available_timezones_orig = available_timezones
_UTC_ZONE_NAMES = frozenset({
    "utc", "etc/utc", "gmt", "etc/gmt", "universal", "etc/universal",
    "zulu", "etc/zulu", "gmt0",
})
_GMT_OFFSET_RE = re.compile(r"^(?:etc/)?gmt([+-]?\d{1,2})?$", re.IGNORECASE)


def _tz_database_present() -> bool:
    # Honor a monkeypatched available_timezones (module attr or zoneinfo's).
    fn = globals().get("available_timezones")
    if fn is not None and fn is not _available_timezones_orig:
        return bool(fn())
    import zoneinfo

    return bool(zoneinfo.available_timezones())


def _parse_publish_at(scheduled_date: str, tz_name: str | None) -> datetime:
    raw = scheduled_date.strip()
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        tzinfo = None
        if tz_name:
            if tz_name.strip().lower() in _UTC_ZONE_NAMES:
                tzinfo = timezone.utc
            else:
                gmt_match = _GMT_OFFSET_RE.match(tz_name.strip())
                if gmt_match:
                    # POSIX sign inversion: Etc/GMT+5 is UTC-5, Etc/GMT-5 is UTC+5.
                    gmt_hours = int(gmt_match.group(1) or 0)
                    if gmt_hours == 0:
                        tzinfo = timezone.utc
                    else:
                        try:
                            tzinfo = timezone(timedelta(hours=-gmt_hours))
                        except ValueError as exc:
                            raise ValueError(f"不认识的时区: {tz_name}") from exc
                else:
                    try:
                        tzinfo = ZoneInfo(tz_name)
                    except ZoneInfoNotFoundError as exc:
                        # Only fall back when the tz database is actually absent
                        # (bare Windows, no tzdata): mirror the gateway publishers.
                        # An unknown key with a present database stays an error.
                        if _tz_database_present():
                            raise ValueError(f"不认识的时区: {tz_name}") from exc
                        tzinfo = None
                    except ValueError as exc:
                        raise ValueError(f"不认识的时区: {tz_name}") from exc
        dt = dt.replace(tzinfo=tzinfo or datetime.now().astimezone().tzinfo or timezone.utc)
    return dt


_FEATURE_KEYS = ("final_score", "score", "hook_score", "moment_score", "virality_score",
                 "words_per_minute", "duration_sec")


def publish_clip(req: YoutubePublishRequest,
                 on_progress: Callable[[int, int], None] | None = None) -> dict[str, Any]:
    """Render (cached) then upload synchronously. Run in the job thread."""
    if not is_connected():
        raise core.NotConnected(
            "YouTube isn't connected yet. Save your Google client JSON, then Connect YouTube.")
    from backend.services.publish_export import ExportRequest, export_clip, load_clip_meta

    clip = load_clip_meta(req.project_id, req.clip_id)
    # Validate schedule AND metadata BEFORE rendering: build_metadata rules
    # (>=10 min schedule, description/tag limits, angle brackets, category)
    # must fail fast, not after a full render inside the upload job.
    publish_at = _parse_publish_at(req.scheduled_date, req.timezone) if req.scheduled_date else None
    if publish_at is not None and publish_at < datetime.now(timezone.utc) + timedelta(minutes=10):
        raise ValueError("Pick a time at least 10 minutes from now.")

    # Resolve a studio output variant first (like the Upload-Post/Bilibili
    # publishers): its post copy, not the legacy clip's, describes the file
    # actually being uploaded. Landscape variants are allowed for YouTube on
    # main (only tiktok/instagram are vertical-only transports).
    variant = None
    if req.output_variant_id:
        from backend.services.studio.publishing import output_variant_meta

        from backend.services.output_narration import resolve_enabled as _narr_on
        if _narr_on(req.narration):
            raise ValueError("Studio variant narration is not supported yet; export the clip first")
        variant = output_variant_meta(req.project_id, req.output_variant_id)

    post = (variant if variant is not None else clip).get("post") or {}
    title = (req.title or post.get("title") or clip.get("generated_title")
             or clip.get("title") or clip.get("outline") or f"clip {req.clip_id}").strip()
    # YouTube titles cap at 100 chars; existing AutoClip YouTube flows truncate too.
    title = title[:100].rstrip()
    description = req.description
    if not description and post:
        from backend.services.studio.publish_kit import caption_text

        description = caption_text({"description": post.get("description", ""),
                                    "tags": post.get("tags", [])}) or None
    tags = [str(t).lstrip("#").strip() for t in (post.get("tags") or []) if str(t).strip()]
    privacy = str(req.extra.get("privacyStatus") or req.visibility or "public").lower()
    category = str(req.extra.get("categoryId") or req.category or "22")
    # Pre-validate without the disclosure flag: it has no validation effect.
    core.build_metadata(title=title, description=description or "", tags=tags,
                        privacy=privacy, publish_at=publish_at,
                        made_for_kids=False, category=category)

    if variant is not None:
        export = {"ok": True, "path": variant["video_path"], "preset": variant["strategy_id"],
                  "warnings": variant.get("warnings") or []}
    else:
        export = export_clip(ExportRequest(
            project_id=req.project_id, clip_id=req.clip_id,
            preset=req.preset or "shorts",
            subtitles=req.subtitles, title_card=req.title_card, narration=req.narration, narration_engine=req.narration_engine, narration_voice=req.narration_voice, narration_tone=req.narration_tone, 
        ))
    video_path = Path(export["path"])
    if not video_path.exists() or video_path.stat().st_size == 0:
        raise ValueError(f"成片不存在或为空: {video_path}")

    # Altered-content disclosure: an explicit request discloses, and AI
    # narration actually applied during a fresh export always discloses —
    # an explicit False must not suppress that. Studio variants never carry
    # narration (publish_clip rejects it above), so they only disclose when
    # explicitly requested.
    narration_applied = bool(export.get("narration_applied")) if variant is None else False
    synthetic = bool(req.contains_synthetic_media) or narration_applied

    # YouTube blocks Shorts over 60s worldwide while any copyright claim is
    # active. Warn (never block) so the choice stays visible before upload.
    # Key off actual Shorts eligibility: a youtube_shorts studio variant
    # counts even though its "preset" is the strategy id, not "shorts".
    export_warnings = list(export.get("warnings") or [])
    duration_sec = (export.get("duration_sec")
                    or (variant.get("duration_sec") if variant is not None else None)
                    or clip.get("duration_sec"))
    preset_used = str(export.get("preset") or req.preset or "shorts")
    is_shorts = (preset_used in ("shorts", "youtube_shorts")
                 or (variant is not None and variant.get("strategy_id") == "youtube_shorts"))
    try:
        over_60s = bool(duration_sec) and float(duration_sec) > 60
    except (TypeError, ValueError):
        over_60s = False
    if is_shorts and over_60s:
        export_warnings.append(
            "Shorts longer than 60s are blocked worldwide while a copyright "
            "claim is active — keep clips with unclear music/rights at 60s or "
            "shorter, or use cleared audio.")

    result = core.upload_file(
        _data_dir(), video_path, title, description or "", tags,
        privacy=privacy, publish_at=publish_at, category=category,
        contains_synthetic_media=synthetic,
        on_progress=on_progress,
    )
    if synthetic and not result.get("synthetic_media_verified"):
        export_warnings.append(
            "YouTube's altered-content disclosure could not be verified for "
            "this upload — please check and set \"Altered content\" in "
            "YouTube Studio if needed.")

    request_id = str(uuid.uuid4())
    record = {
        "request_id": request_id,
        "provider": "youtube",
        "project_id": req.project_id,
        "clip_id": req.clip_id,
        "video_id": result["video_id"],
        "url": result["url"],
        "shorts_url": result.get("shorts_url", ""),
        "title": title,
        "description": description or "",
        "tags": tags,
        "features": {k: clip.get(k) for k in _FEATURE_KEYS if clip.get(k) is not None},
        "audio_scorecard": clip.get("audio_scorecard"),
        "preset": export.get("preset", req.preset or "shorts"),
        "path": str(video_path),
        "privacy": result.get("privacy", privacy),
        "publish_at": "" if result.get("kept_private") else result.get("publish_at", ""),
        "scheduled_date": req.scheduled_date,
        "submitted_at": datetime.now(timezone.utc).isoformat(),
        "uploaded_at": result.get("uploaded_at", ""),
        "kept_private": bool(result.get("kept_private")),
        "contains_synthetic_media": synthetic,
        "synthetic_media_verified": bool(result.get("synthetic_media_verified")),
        "export_warnings": list(export_warnings),
        "channel_title": result.get("channel_title", ""),
        "status": "scheduled" if (publish_at and not result.get("kept_private")) else "published",
    }
    record_warning: str | None = None
    try:
        _write_record(req.project_id, record)
    except OSError as exc:
        logger.warning("YouTube 已上传（video_id=%s），但本地写入记录失败: %s", result.get("video_id"), exc)
        record_warning = f"YouTube 已上传（video_id={result.get('video_id')}），但本地写入记录失败：{exc}。请勿重复提交。"
    out = {"ok": True, **record, "export_warnings": export_warnings}
    if record_warning:
        out["warning"] = record_warning
    return out


def start_publish(req: YoutubePublishRequest) -> dict[str, Any]:
    job_id = str(uuid.uuid4())
    _remember_job({"job_id": job_id, "status": "queued",
                   "project_id": req.project_id, "clip_id": req.clip_id})
    threading.Thread(target=_run_job, args=(job_id, req), daemon=True,
                     name=f"youtube-publish-{job_id[:8]}").start()
    return {"ok": True, "job_id": job_id, "status": "queued"}


def _run_job(job_id: str, req: YoutubePublishRequest) -> None:
    job = _read_job(job_id) or {"job_id": job_id, "status": "queued",
                                "project_id": req.project_id, "clip_id": req.clip_id}
    job.update(status="running", stage="export")
    _remember_job(job)

    def _progress(sent: int, total: int) -> None:
        job.update(stage="upload",
                   progress=round(100 * sent / total, 1) if total else 0)
        _remember_job(job)

    try:
        result = publish_clip(req, on_progress=_progress)
        job.update(status="submitted", stage="done", result=result)
        if result.get("warning"):
            job["warning"] = result["warning"]
    except core.NotConnected as exc:
        job.update(status="failed", error=str(exc), reconnect=True)
    except Exception as exc:  # noqa: BLE001 - job file is the error channel
        logger.exception("YouTube publish failed")
        job.update(status="failed", error=str(exc)[:500])
    _remember_job(job)


def get_publish_job(job_id: str) -> dict[str, Any] | None:
    job = _read_job(job_id)
    if not job:
        return None
    with _jobs_lock:
        alive = job_id in _jobs
    if not alive and job.get("status") in {"queued", "running"}:
        job["status"] = "failed"
        job["error"] = "发布进程已中断，请再发一次。"
        _remember_job(job)
    return job
