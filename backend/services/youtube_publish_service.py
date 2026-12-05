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
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from backend.services import youtube_publisher as core

logger = logging.getLogger(__name__)


def _data_dir() -> Path:
    from backend.core.path_utils import get_data_directory

    return Path(get_data_directory())


# --- config / connect (thin wrappers so callers never pass data_dir) ----------

def load_status() -> dict[str, Any]:
    return core.status(_data_dir())


def save_client(text: str) -> dict[str, Any]:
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
    extra: dict[str, Any] = field(default_factory=dict)


def records_dir(project_id: str) -> Path:
    from backend.core.path_utils import get_project_directory

    directory = Path(get_project_directory(project_id)) / "output" / "publish"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _write_record(project_id: str, record: dict[str, Any]) -> Path:
    path = records_dir(project_id) / f"{record['request_id']}.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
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
    (_jobs_dir() / f"yt_{stored['job_id']}.json").write_text(
        json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_job(job_id: str) -> dict[str, Any] | None:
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


def _parse_publish_at(scheduled_date: str, tz_name: str | None) -> datetime:
    raw = scheduled_date.strip()
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        tzinfo = None
        if tz_name:
            try:
                from zoneinfo import ZoneInfo

                tzinfo = ZoneInfo(tz_name)
            except Exception:  # noqa: BLE001 - no tzdata on this Windows install
                tzinfo = None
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
    export = export_clip(ExportRequest(
        project_id=req.project_id, clip_id=req.clip_id,
        preset=req.preset or "shorts",
        subtitles=req.subtitles, title_card=req.title_card,
    ))
    video_path = Path(export["path"])
    if not video_path.exists() or video_path.stat().st_size == 0:
        raise ValueError(f"成片不存在或为空: {video_path}")

    post = clip.get("post") or {}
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
    publish_at = _parse_publish_at(req.scheduled_date, req.timezone) if req.scheduled_date else None
    category = str(req.extra.get("categoryId") or req.category or "22")

    result = core.upload_file(
        _data_dir(), video_path, title, description or "", tags,
        privacy=privacy, publish_at=publish_at, category=category,
        on_progress=on_progress,
    )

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
        "publish_at": result.get("publish_at", ""),
        "scheduled_date": req.scheduled_date,
        "submitted_at": datetime.now(timezone.utc).isoformat(),
        "uploaded_at": result.get("uploaded_at", ""),
        "kept_private": bool(result.get("kept_private")),
        "channel_title": result.get("channel_title", ""),
        "status": "scheduled" if publish_at else "published",
    }
    _write_record(req.project_id, record)
    return {"ok": True, **record, "export_warnings": export.get("warnings") or []}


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
