"""Shared secret config persistence and background job store for platform publishers."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import threading
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Callable
import uuid
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from backend.core.secret_store import decrypt_fields, encrypt_fields

logger = logging.getLogger(__name__)

# Top-level JSON fields encrypted at rest (DPAPI on Windows) by read/write_secret_json.
SECRET_FIELDS = frozenset({
    "cookie", "app_password", "api_key", "client_secret", "refresh_token",
    "access_token", "accessJwt", "refreshJwt", "access_jwt", "refresh_jwt",
})


def validate_https_base_url(url: str, *, default: str = "", label: str = "API") -> str:
    """Strict https base URL (zernio-style): plaintext would send the API key in the clear."""
    cleaned = (url or default).strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"{label} 地址必须使用 HTTPS 协议，禁止明文传输密钥。")
    return cleaned

INTERRUPTED_JOB_ERROR = "发布进程已中断，请再发一次。"

# Job ids are uuid4 strings generated in PublishJobStore.start; the wider
# safe-segment shape (same as mcp_jobs.SAFE_ID) also covers ids tests and
# older records used, while excluding separators/dots that enable traversal.
SAFE_JOB_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


def is_valid_job_id(job_id: Any) -> bool:
    return isinstance(job_id, str) and SAFE_JOB_ID.fullmatch(job_id) is not None


def validate_safe_segment(value: Any, *, label: str = "id") -> str:
    """Strict mode for route-supplied ids: reject anything unsafe."""
    if not is_valid_job_id(value):
        raise ValueError(f"invalid {label}: {value!r}")
    return value


def safe_record_segment(value: Any, *, label: str = "id") -> str:
    """Mapping mode for server-supplied record ids: valid ids pass through;
    other strings (dotted, overlong, ...) map to a derived uuid5 so the
    record filename is safe while record content keeps the original id."""
    if is_valid_job_id(value):
        return value
    if not isinstance(value, str) or not value:
        raise ValueError(f"invalid {label}: {value!r}")
    return str(uuid.uuid5(uuid.NAMESPACE_OID, value))


def validate_record_lookup_id(value: Any, *, label: str = "id") -> str:
    """Route-entry guard for record lookups by server-supplied id.

    Dotted/overlong server ids are legitimate (they map to a safe filename
    via safe_record_segment), so only traversal-shaped ids are rejected
    here: path separators, NUL, ``%``/``?``/``#`` URL metachars, or a bare
    ``.``/``..`` segment. Remote
    calls always use the original id this returns unchanged.
    """
    if not isinstance(value, str) or not value:
        raise ValueError(f"invalid {label}: {value!r}")
    if "/" in value or "\\" in value or "\0" in value or any(c in value for c in "%?#") or value.strip() in {".", ".."}:
        raise ValueError(f"invalid {label}: {value!r}")
    return value


def _fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_json(path: Path, payload: Any, *, indent: int | None = None) -> None:
    """Temp file in same dir + fsync + os.replace (mirrors ai_model_settings)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=indent)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        _fsync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding=encoding) as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        _fsync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        _fsync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def publisher_user_agent() -> str:
    version = os.getenv("AUTOCLIP_APP_VERSION", "dev")
    return f"autoclip/{version} (+https://github.com/zhouxiaoka/autoclip)"


def read_secret_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        # Legacy plaintext accepted; dpapi:-prefixed values decrypted on read.
        return decrypt_fields(data, SECRET_FIELDS) if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        logger.warning("Failed reading %s: %s", path, exc)
        return {}


def write_secret_json(path: Path, payload: dict[str, Any]) -> None:
    atomic_write_json(path, encrypt_fields(payload, SECRET_FIELDS), indent=2)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def clear_secret_json(path: Path) -> None:
    if path.exists():
        path.unlink()


class PublishJobStore:
    """In-memory + disk-backed publish job state with process-restart detection."""

    def __init__(
        self,
        subdir: str = "publish_jobs",
        file_prefix: str = "",
        provider: str | None = None,
    ):
        self.subdir = subdir
        self.file_prefix = file_prefix
        self.provider = provider
        self.jobs: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()

    def jobs_dir(self) -> Path:
        from backend.core.path_utils import get_data_directory

        directory = get_data_directory() / self.subdir
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _job_path(self, job_id: str) -> Path:
        if not is_valid_job_id(job_id):
            raise ValueError(f"invalid publish job_id: {job_id!r}")
        return self.jobs_dir() / f"{self.file_prefix}{job_id}.json"

    def remember(
        self, job: dict[str, Any], *, suppress_disk_error: bool = False
    ) -> None:
        stored = dict(job)
        if not is_valid_job_id(stored.get("job_id")):
            raise ValueError(f"invalid publish job_id: {stored.get('job_id')!r}")
        with self.lock:
            self.jobs[stored["job_id"]] = stored
            try:
                atomic_write_json(self._job_path(stored["job_id"]), stored)
            except OSError:
                if not suppress_disk_error:
                    raise

    def read(self, job_id: str) -> dict[str, Any] | None:
        if not is_valid_job_id(job_id):
            return None
        with self.lock:
            cached = self.jobs.get(job_id)
            if cached is not None:
                return dict(cached)
        path = self._job_path(job_id)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def is_alive(self, job_id: str) -> bool:
        with self.lock:
            return job_id in self.jobs

    def start(
        self,
        req: Any,
        runner: Callable[[str, Any], None],
        remember_fn: Callable[..., None],
        thread_prefix: str,
    ) -> dict[str, Any]:
        job_id = str(uuid.uuid4())
        payload: dict[str, Any] = {
            "job_id": job_id,
            "status": "queued",
            "project_id": req.project_id,
            "clip_id": req.clip_id,
        }
        if self.provider:
            payload["provider"] = self.provider
        remember_fn(payload)
        threading.Thread(
            target=runner,
            args=(job_id, req),
            daemon=True,
            name=f"{thread_prefix}-{job_id[:8]}",
        ).start()
        return {"ok": True, "job_id": job_id, "status": "queued"}

    def get_with_restart_guard(
        self,
        job_id: str,
        read_fn: Callable[[str], dict[str, Any] | None],
        remember_fn: Callable[..., None],
        *,
        require_provider: bool = False,
        suppress_disk_error: bool = False,
    ) -> tuple[dict[str, Any] | None, bool]:
        job = read_fn(job_id)
        if not job or (
            require_provider and self.provider and job.get("provider") != self.provider
        ):
            return None, False
        if not self.is_alive(job_id) and job.get("status") in {"queued", "running"}:
            job["status"] = "failed"
            job["error"] = INTERRUPTED_JOB_ERROR
            if suppress_disk_error:
                remember_fn(job, suppress_disk_error=True)
            else:
                remember_fn(job)
            return job, True
        return job, False


# --- shared timezone / HTTP-response helpers for the platform publishers ---

_available_timezones_orig = available_timezones
UTC_ZONE_NAMES = frozenset({
    "utc", "etc/utc", "gmt", "etc/gmt", "universal", "etc/universal",
    "zulu", "etc/zulu", "gmt0",
})
GMT_OFFSET_RE = re.compile(r"^(?:etc/)?gmt([+-]?\d+)?$", re.IGNORECASE)


def tz_database_present(available_timezones_fn=None) -> bool:
    # Honor a monkeypatched available_timezones (module attr or zoneinfo's).
    if available_timezones_fn is not None and available_timezones_fn is not _available_timezones_orig:
        return bool(available_timezones_fn())
    import zoneinfo

    return bool(zoneinfo.available_timezones())


def resolve_schedule_zone(
    tz_name: str,
    *,
    make_error: Callable[[str], Exception],
    database_present: Callable[[], bool] | None = None,
) -> tzinfo:
    if tz_name.strip().lower() in UTC_ZONE_NAMES:
        return timezone.utc
    gmt_match = GMT_OFFSET_RE.match(tz_name.strip())
    if gmt_match:
        # POSIX sign inversion: Etc/GMT+5 is UTC-5, Etc/GMT-5 is UTC+5.
        gmt_hours = int(gmt_match.group(1) or 0)
        if gmt_hours == 0:
            return timezone.utc
        try:
            return timezone(timedelta(hours=-gmt_hours))
        except ValueError as exc:
            raise make_error(f"不认识的时区: {tz_name}") from exc
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        # Only fall back when the tz database is actually absent (bare
        # Windows, no tzdata): local-offset fallback. An unknown key with a
        # present database stays an error.
        present = database_present or tz_database_present
        if present():
            raise make_error(f"不认识的时区: {tz_name}") from exc
        try:
            return datetime.now().astimezone().tzinfo or timezone.utc
        except Exception as exc2:  # noqa: BLE001 - keep the clear error below
            raise make_error(f"不认识的时区: {tz_name}") from exc2
    except ValueError as exc:
        raise make_error(f"不认识的时区: {tz_name}") from exc


def http_url(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return value
    return None


def raise_for_response(
    resp: Any,
    what: str,
    *,
    error_cls: Callable[..., Exception],
    unauthorized_msg: str = "",
    extract_message: Callable[[Any], str | None] | None = None,
    raw_limit: int = 500,
    check_success: bool = True,
    wrap_non_dict: bool = False,
    non_2xx_is_error: bool = False,
) -> Any:
    try:
        payload = resp.json()
    except ValueError:
        payload = {"raw": (resp.text or "")[:raw_limit]}
    if resp.status_code >= 400 or (non_2xx_is_error and not 200 <= resp.status_code < 300):
        msg = extract_message(payload) if extract_message else None
        if resp.status_code == 401:
            msg = msg or unauthorized_msg
        raise error_cls(f"{what}失败（HTTP {resp.status_code}）: {msg or payload}", resp.status_code, payload)
    if check_success and isinstance(payload, dict) and payload.get("success") is False:
        msg = extract_message(payload) if extract_message else None
        raise error_cls(f"{what}失败: {msg or payload}", resp.status_code, payload)
    if wrap_non_dict:
        return payload if isinstance(payload, dict) else {"data": payload}
    return payload
