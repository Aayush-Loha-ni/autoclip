"""Upload a finished video file straight to the user's YouTube channel.

Adapted from kleZ799/clipmint ``webapp/youtube_upload.py``.

MIT License

Copyright (c) 2024 Anil Chandra Naidu Matcha
Copyright (c) 2026 Parth Bhadana

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, to permit persons to whom the Software is furnished to
do so, subject to the condition that the above copyright notice and this
permission notice are included in all copies or substantial portions of the
Software.

Standalone adaptation notes
---------------------------
* Single channel only. No accounts list, avatars, stats, or upload queue.
* No ClipMint package dependencies and no bundled/builtin
  Google OAuth client fallback: the user supplies their own Desktop-app
  client (``parse_client`` / ``set_client`` / ``save_config``). There are no
  credentials of any kind in this file.
* All storage goes through an explicit ``data_dir`` parameter and one JSON
  file, ``youtube.json``, inside it. See ``YoutubeConfig`` and
  ``load_config`` / ``save_config`` / ``clear_config``.
* Uploads are synchronous: ``upload_file(...)`` blocks and returns the
  result dict, reporting progress through the optional ``on_progress``
  callback. Call it from a worker thread/job if the caller needs to stay
  responsive.

How the pieces fit (kept from the original): PKCE sign-in through Google's
own consent page (the app never sees a password; it keeps a refresh token),
YouTube's official Data API resumable upload protocol (announce, then send
8 MiB chunks, resume via the ``Range`` header after failures), strict
pre-upload metadata validation, and a read-back check that plainly reports
when YouTube kept a video private despite the requested setting (for
example a channel default; Google no longer force-locks unverified apps).
"""

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Union
from urllib.parse import urlencode

import requests

from backend.core.secret_store import decrypt_fields, encrypt_fields

logger = logging.getLogger(__name__)

# --- constants (kept from the original) ------------------------------------

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
API_URL = "https://www.googleapis.com/youtube/v3"

# The least that does the job: upload, plus readonly so the app can say which
# channel is connected and read a finished upload back to see whether
# YouTube kept it private.
SCOPE_UPLOAD = "https://www.googleapis.com/auth/youtube.upload"
SCOPE_READ = "https://www.googleapis.com/auth/youtube.readonly"
SCOPES = [SCOPE_UPLOAD, SCOPE_READ]

PRIVACY = ("public", "unlisted", "private")

# YouTube categories that exist in every region, by API id.
CATEGORIES = {
    "20": "Gaming",
    "22": "People & Blogs",
    "24": "Entertainment",
    "23": "Comedy",
    "27": "Education",
    "26": "Howto & Style",
    "28": "Science & Technology",
    "17": "Sports",
    "10": "Music",
    "25": "News & Politics",
}

TITLE_LIMIT = 100
DESCRIPTION_BYTES = 5000
TAGS_TOTAL = 500

# 8 MiB. Resumable chunks must be a multiple of 256 KiB; this is big enough
# that a normal clip goes in a handful of requests but small enough that a
# failed one is cheap to resend.
CHUNK = 8 * 1024 * 1024
RETRIES = 8

HTTP_TIMEOUT = 60

CONFIG_FILE = "youtube.json"

_lock = threading.RLock()

_API_OFF = ("The YouTube Data API v3 isn't turned on in your Google Cloud project. Turn it on "
            "under APIs & Services, Library, wait a minute, and try again.")

class NotConnected(Exception):
    """No usable YouTube sign-in: never connected, withdrawn, or expired."""


class UploadError(Exception):
    """An upload (or token/channel call) YouTube refused, with a message a
    person can act on. ``reason`` is Google's machine-readable reason, e.g.
    ``quotaExceeded``."""

    def __init__(self, message: str, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason


# --- config store (standalone, data_dir based) ------------------------------

DataDir = Union[str, Path]


@dataclass
class YoutubeConfig:
    """Everything stored for the one connected channel, in ``youtube.json``."""

    client_id: str = ""
    client_secret: str = ""
    refresh_token: str = ""
    access_token: str = ""
    expires_at: float = 0.0
    channel_id: str = ""
    channel_title: str = ""
    channel_handle: str = ""


_CONFIG_FIELDS = {f.name for f in fields(YoutubeConfig)}
_SECRET_CONFIG_FIELDS = ("client_secret", "refresh_token", "access_token")


def _config_path(data_dir: DataDir) -> Path:
    return Path(data_dir).expanduser() / CONFIG_FILE


def _coerce_config(data: object) -> YoutubeConfig:
    if isinstance(data, YoutubeConfig):
        return data
    if not isinstance(data, dict):
        return YoutubeConfig()
    values = decrypt_fields({k: v for k, v in data.items() if k in _CONFIG_FIELDS}, _SECRET_CONFIG_FIELDS)
    try:
        values["expires_at"] = float(values.get("expires_at") or 0)
    except (TypeError, ValueError):
        values["expires_at"] = 0.0
    return YoutubeConfig(**values)


def _fsync_dir(directory: Path) -> None:
    """Best-effort directory fsync so the rename survives power loss (POSIX;
    Windows has no directory fsync and forbids opening dirs this way)."""
    if os.name == "nt":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except (AttributeError, OSError):
        return
    try:
        os.fsync(fd)
    except (AttributeError, OSError):
        pass
    finally:
        os.close(fd)


def _write_private(path: Path, data: object) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as stream:
            stream.write(json.dumps(data, indent=2))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(tmp, 0o600)       # it can upload to someone's channel
        except OSError:
            pass
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def load_config(data_dir: DataDir) -> YoutubeConfig:
    """The stored config for *data_dir*, or an empty one if there is none
    (or it does not parse). Never raises for a missing/corrupt file."""
    path = _config_path(data_dir)
    with _lock:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return YoutubeConfig()
    return _coerce_config(data)


def save_config(data_dir: DataDir, config: Union[YoutubeConfig, Dict, None] = None,
                **kwargs) -> YoutubeConfig:
    """Write the config for *data_dir* to ``youtube.json`` (mode 0o600 where
    the OS allows it), atomically via a temp file in the same directory.

    Accepts a ``YoutubeConfig``, a dict of its fields, or field keyword
    arguments (``save_config(dir, client_id=..., client_secret=...)``);
    keyword arguments override the passed config. Returns what was written.
    The directory is created if needed.
    """
    cfg = _coerce_config(config)
    for key, value in kwargs.items():
        if key not in _CONFIG_FIELDS:
            raise TypeError(f"Unknown YoutubeConfig field: {key}")
        setattr(cfg, key, value)
    path = _config_path(data_dir)
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_private(path, encrypt_fields(asdict(cfg), _SECRET_CONFIG_FIELDS))
    return cfg


def clear_config(data_dir: DataDir) -> None:
    """Forget everything for *data_dir*: deletes ``youtube.json`` if present."""
    with _lock:
        try:
            _config_path(data_dir).unlink()
        except OSError:
            pass


def _clear_signin(cfg: YoutubeConfig) -> YoutubeConfig:
    """Blank the sign-in/channel fields, keeping any client credentials."""
    cfg.refresh_token = ""
    cfg.access_token = ""
    cfg.expires_at = 0.0
    cfg.channel_id = ""
    cfg.channel_title = ""
    cfg.channel_handle = ""
    return cfg


# --- the Google client ------------------------------------------------------

def parse_client(text: str) -> Dict:
    """Read a client from the JSON Google hands out, pasted or as a path.

    Google's download is {"installed": {...}} for a Desktop app client. A Web
    application client looks almost the same and fails much later, at the
    redirect, with an error that names neither -- so it is caught here, where
    the fix can be spelled out. Desktop-app clients only.
    """
    raw = (text or "").strip().strip('"')
    if not raw:
        raise ValueError("Paste the client JSON, or the path to the file.")
    if not raw.startswith("{"):
        path = Path(raw).expanduser()
        if not path.is_file():
            raise ValueError(f"There's no file at {path}.")
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except OSError as e:
            raise ValueError(f"Couldn't read {path} ({e.strerror or e}).")
    try:
        data = json.loads(raw)
    except ValueError:
        raise ValueError("That isn't the JSON file Google gave you â€” it doesn't parse.")
    if not isinstance(data, dict):
        raise ValueError("That isn't the JSON file Google gave you.")
    if "web" in data and "installed" not in data:
        raise ValueError("That is a \"Web application\" client. A \"Desktop app\" "
                         "client is needed â€” create one in Google Cloud, under "
                         "APIs & Services, Credentials.")
    inner = data.get("installed", data)
    cid = str(inner.get("client_id") or "").strip()
    secret = str(inner.get("client_secret") or "").strip()
    if not cid.endswith(".apps.googleusercontent.com") or not secret:
        raise ValueError("That JSON has no Desktop app client ID and secret in it.")
    return {"id": cid, "secret": secret}


def _set_client_unlocked(data_dir: DataDir, text: str) -> Dict:
    """Save the user's own client from pasted JSON (or a path to its file),
    clearing the stored sign-in, or clear the client with an empty string.

    A sign-in belongs to the client that issued it. Swapping clients leaves a
    refresh token the new one cannot use, so the old sign-in goes with it.
    Returns ``status(data_dir)``.
    """
    if (text or "").strip():
        c = parse_client(text)
        cfg = load_config(data_dir)
        if cfg.client_id != c["id"]:
            cfg = _clear_signin(cfg)
        cfg.client_id = c["id"]
        cfg.client_secret = c["secret"]
        save_config(data_dir, cfg)
    else:
        clear_config(data_dir)
    return status(data_dir)


# --- errors from Google -----------------------------------------------------


def set_client(data_dir: DataDir, text: str) -> Dict:
    with _lock:
        return _set_client_unlocked(data_dir, text)

def _error_text(value) -> str:
    """Reason/message as text: scalars stringified, containers/None dropped."""
    if isinstance(value, str):
        return value
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return ""
    return str(value)


def _google_error(r: requests.Response) -> Dict:
    """The reason and message out of a Google error body, whichever shape it has."""
    try:
        body = r.json()
    except ValueError:
        return {"reason": "", "message": r.text[:300]}
    if not isinstance(body, dict):
        return {"reason": "", "message": (getattr(r, "text", "") or "")[:300]}
    err = body.get("error")
    if isinstance(err, str):            # the OAuth endpoints
        return {"reason": err, "message": _error_text(body.get("error_description")) or err}
    err = err or {}
    if not isinstance(err, dict):
        err = {}
    raw_items = err.get("errors")
    if isinstance(raw_items, dict):
        items = [raw_items]
    elif isinstance(raw_items, list):
        items = raw_items
    else:
        items = []
    first = items[0] if items else {}
    reason = _error_text(first.get("reason")) if isinstance(first, dict) else ""
    raw_details = err.get("details")
    if isinstance(raw_details, list):
        for d in raw_details:
            if isinstance(d, dict):
                reason = reason or _error_text(d.get("reason"))
    message = _error_text(err.get("message"))
    if not message and isinstance(first, dict):
        message = _error_text(first.get("message"))
    return {"reason": reason, "message": message}


def _explain(r: requests.Response) -> str:
    err = _google_error(r)
    reason = _error_text(err.get("reason")) if isinstance(err, dict) else ""
    message = _error_text(err.get("message")) if isinstance(err, dict) else ""
    known = {
        "quotaExceeded": "This Google project has used up today's YouTube allowance. It "
                         "resets at midnight Pacific time.",
        "rateLimitExceeded": "YouTube asked to slow down. Wait a minute and try again.",
        "uploadLimitExceeded": "YouTube says this channel has uploaded as much as it can for "
                               "today. Try again in 24 hours.",
        "youtubeSignupRequired": "That Google account has no YouTube channel. Create one at "
                                 "youtube.com first.",
        "invalidTitle": "YouTube didn't accept the title.",
        "invalidDescription": "YouTube didn't accept the description.",
        "invalidTags": "YouTube didn't accept the tags. Try fewer or shorter ones.",
        "invalidCategoryId": "YouTube didn't accept that category.",
        "invalidPublishAt": "YouTube didn't accept the schedule time.",
        "forbidden": "YouTube refused the upload for this account.",
        "insufficientPermissions": "Permission to upload wasn't granted. Disconnect "
                                   "and connect again, leaving the upload box ticked.",
        "accessNotConfigured": _API_OFF,
        "SERVICE_DISABLED": _API_OFF,
    }
    if reason in known:
        return known[reason]
    return f"YouTube refused the upload ({r.status_code}): {message or reason or 'no reason given'}"


def _headers(token: str) -> Dict:
    return {"Authorization": f"Bearer {token}", "User-Agent": "youtube_publisher/1.0"}


# --- token refresh ----------------------------------------------------------

def _access_token_unlocked(data_dir: DataDir, force: bool = False) -> str:
    """A live access token for the stored sign-in, refreshed when it is due."""
    cfg = load_config(data_dir)
    if not cfg.refresh_token:
        raise NotConnected("YouTube isn't connected. Connect it first "
                           "(begin_connect / finish_connect).")
    if not force and cfg.access_token and cfg.expires_at > time.time() + 90:
        return cfg.access_token

    if not cfg.client_id or not cfg.client_secret:
        # A sign-in is only usable with the client that issued it.
        save_config(data_dir, _clear_signin(cfg))
        raise NotConnected("The Google client changed since YouTube was connected. "
                           "Connect again.")
    try:
        r = requests.post(TOKEN_URL, data={
            "client_id": cfg.client_id,
            "client_secret": cfg.client_secret,
            "refresh_token": cfg.refresh_token,
            "grant_type": "refresh_token",
        }, timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        raise UploadError(f"Couldn't reach Google to renew the sign-in ({e}).")

    if r.status_code in (400, 401):
        err = _google_error(r)
        if err["reason"] in ("invalid_grant", "unauthorized_client", "invalid_client"):
            who = cfg.channel_title or "this channel"
            save_config(data_dir, _clear_signin(cfg))
            raise NotConnected(
                f"YouTube's permission for {who} was withdrawn or has expired. Connect again. "
                "If this keeps happening every week, your Google project is still in "
                "Testing â€” publish it to Production.")
        raise UploadError(f"Google refused to renew the sign-in: {err['message']}")
    if not r.ok:
        raise UploadError(f"Google refused to renew the sign-in ({r.status_code}).")

    try:
        data = r.json()
    except ValueError:
        raise UploadError("Google sent an unreadable reply while renewing the sign-in.")
    if not data.get("access_token"):
        raise UploadError("Google renewed the sign-in but sent no access token.")
    cfg.access_token = data["access_token"]
    cfg.expires_at = time.time() + int(data.get("expires_in", 3600))
    save_config(data_dir, cfg)
    return cfg.access_token


def _access_token(data_dir: DataDir, force: bool = False) -> str:
    """Thread-safe token access: the load->refresh->save sequence holds the
    module lock so parallel uploads/stats can't clobber a concurrent
    disconnect or resurrect a cleared sign-in. (_lock is an RLock; the
    config helpers re-acquire it.)"""
    with _lock:
        return _access_token_unlocked(data_dir, force=force)


# --- connecting (PKCE) --------------------------------------------------------

# Sign-ins that have been started and not yet come back, by their state value.
_pending: Dict[str, Dict] = {}


def begin_connect(data_dir: DataDir, redirect_uri: str) -> str:
    """Start a sign-in and return the Google page to send the user to.

    Requires a client saved first (``save_config`` / ``set_client``). PKCE,
    so a code intercepted on the way back to the loopback address is useless
    to anyone without the verifier held here; and a random state, so a
    callback this app did not ask for is thrown away.
    """
    cfg = load_config(data_dir)
    if not cfg.client_id or not cfg.client_secret:
        raise NotConnected("No Google client is set up yet. Save your own Desktop-app "
                           "client first (save_config / set_client).")
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)

    with _lock:
        now = time.time()
        for k in [k for k, v in _pending.items() if now - v["started"] > 900]:
            _pending.pop(k, None)
        _pending[state] = {"verifier": verifier, "redirect_uri": redirect_uri,
                           "client": {"id": cfg.client_id, "secret": cfg.client_secret},
                           "started": now}

    return AUTH_URL + "?" + urlencode({
        "client_id": cfg.client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        # offline + consent is what makes Google hand over a refresh token
        # every time, rather than only on the very first sign-in. And
        # select_account, so connecting asks which account rather than
        # quietly signing in to the one the browser already has.
        "access_type": "offline",
        "prompt": "select_account consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })


def finish_connect(data_dir: DataDir, state: str, code: str, error: str) -> Optional[str]:
    """Complete a sign-in from Google's redirect, saving it as the one stored
    sign-in for *data_dir*. Returns an error message, or None on success."""
    with _lock:
        pending = _pending.pop(state or "", None)
    if not pending:
        return "That sign-in link is stale. Click Connect again."
    if error:
        if error == "access_denied":
            return "Sign-in was cancelled, so nothing was connected."
        return f"Google stopped the sign-in: {error}."
    c = pending["client"]

    try:
        r = requests.post(TOKEN_URL, data={
            "code": code,
            "client_id": c["id"],
            "client_secret": c["secret"],
            "redirect_uri": pending["redirect_uri"],
            "grant_type": "authorization_code",
            "code_verifier": pending["verifier"],
        }, timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        return f"Couldn't reach Google to finish signing in ({e})."
    if not r.ok:
        return f"Google refused the sign-in: {_google_error(r)['message']}"
    try:
        data = r.json()
    except ValueError:
        return "Google sent an unreadable reply. Please try connecting again."

    granted = set((data.get("scope") or "").split())
    if SCOPE_UPLOAD not in granted:
        # Google's consent page lets people untick individual permissions.
        return ("Google was not given permission to upload videos. Connect "
                "again and leave the \"upload\" box ticked.")
    if not data.get("refresh_token"):
        return ("Google didn't hand over a lasting sign-in. Remove this app at "
                "myaccount.google.com/permissions, then connect again.")

    cfg = YoutubeConfig(
        client_id=c["id"],
        client_secret=c["secret"],
        refresh_token=data["refresh_token"],
        access_token=data.get("access_token", ""),
        expires_at=time.time() + int(data.get("expires_in", 3600)),
    )

    if SCOPE_READ in granted:
        try:
            channel = _fetch_channel(cfg.access_token)
        except UploadError as e:
            return str(e)
        except requests.RequestException:
            pass        # the name is a nicety; the sign-in itself worked
        else:
            for key in ("channel_id", "channel_title", "channel_handle"):
                if channel.get(key):
                    setattr(cfg, key, channel[key])

    save_config(data_dir, cfg)
    return None


def _fetch_channel(access_token: str) -> Dict:
    """The connected channel's id, name and handle."""
    r = requests.get(f"{API_URL}/channels", params={"part": "snippet", "mine": "true"},
                     headers=_headers(access_token), timeout=HTTP_TIMEOUT)
    if not r.ok:
        if _google_error(r)["reason"] in ("accessNotConfigured", "SERVICE_DISABLED"):
            raise UploadError(_API_OFF)
        return {}
    try:
        items = r.json().get("items") or []
    except ValueError:
        return {}
    if not items:
        raise UploadError("That Google account has no YouTube channel. Create one at "
                          "youtube.com, then connect again.")
    snippet = items[0].get("snippet") or {}
    return {"channel_id": items[0]["id"],
            "channel_title": snippet.get("title", ""),
            "channel_handle": snippet.get("customUrl", "")}


def _disconnect_unlocked(data_dir: DataDir) -> Dict:
    """Withdraw the stored sign-in at Google (revoke), then forget the
    sign-in/channel fields here. The saved client is kept so reconnecting
    is one click; use ``clear_config`` to forget that too.
    Returns ``status(data_dir)``."""
    cfg = load_config(data_dir)
    refresh = cfg.refresh_token
    _clear_signin(cfg)
    if cfg.client_id or cfg.client_secret:
        save_config(data_dir, cfg)
    else:
        clear_config(data_dir)
    revoke_ok = True
    if refresh:
        try:
            revoke_ok = requests.post(REVOKE_URL, data={"token": refresh}, timeout=15).ok
        except requests.RequestException:
            revoke_ok = False  # forgotten locally either way; Google expires unused ones
    result = status(data_dir)
    result["revoke_ok"] = revoke_ok
    return result



def disconnect(data_dir: DataDir) -> Dict:
    with _lock:
        return _disconnect_unlocked(data_dir)

def status(data_dir: DataDir) -> Dict:
    cfg = load_config(data_dir)
    return {
        "configured_client": bool(cfg.client_id and cfg.client_secret),
        "connected": bool(cfg.refresh_token),
        "channel_title": cfg.channel_title,
        "channel_handle": cfg.channel_handle,
        "channel_id": cfg.channel_id,
    }


# --- metadata -------------------------------------------------------------

def _check_angles(text: str, what: str) -> None:
    # YouTube rejects < and > anywhere in a title, description or tag, outright.
    if "<" in text or ">" in text:
        raise ValueError(f"YouTube doesn't allow < or > in a {what}. Take them out and "
                         f"try again.")


def build_metadata(title: str, description: str, tags: object,
                   privacy: str = "public", publish_at: Union[str, datetime, None] = None,
                   made_for_kids: bool = False, category: str = "22",
                   contains_synthetic_media: bool = False) -> Dict:
    """The body of a videos.insert call, held to YouTube's own limits.

    Everything YouTube would reject is refused here, with the reason, so a
    video does not upload for two minutes and then bounce. Nothing is
    trimmed or rewritten to make it fit (YouTube's policies, III.C.3: what
    the person typed is what gets sent) -- only whitespace around the ends,
    which nobody can see, is dropped.

    ``publish_at`` may be an ISO-8601 string (with time zone) or a
    timezone-aware ``datetime`` at least 10 minutes in the future; it
    schedules the video, which means ``privacyStatus="private"`` plus a
    UTC ``publishAt`` (YouTube flips it public at that time).
    ``tags`` may be a list/tuple or a comma-separated string.
    """
    title = str(title or "").strip()
    if not title:
        raise ValueError("A video needs a title.")
    if len(title) > TITLE_LIMIT:
        raise ValueError(f"YouTube titles are {TITLE_LIMIT} characters at most â€” "
                         f"that one is {len(title)}.")
    _check_angles(title, "title")

    desc = str(description or "").strip()
    size = len(desc.encode("utf-8"))
    if size > DESCRIPTION_BYTES:
        raise ValueError(f"The description is too long for YouTube: {size} bytes, and "
                         f"the limit is {DESCRIPTION_BYTES}.")
    _check_angles(desc, "description")

    # The tag box is comma-separated, so splitting on commas is reading it,
    # not changing it.
    items = tags if isinstance(tags, (list, tuple)) else str(tags or "").split(",")
    clean: List[str] = [str(t).strip() for t in items if str(t).strip()]
    for t in clean:
        _check_angles(t, "tag")
    # YouTube counts a tag with a space in it as if it were quoted, and the
    # commas between tags, against its 500.
    total = sum(len(t) + (2 if " " in t else 0) for t in clean) + max(0, len(clean) - 1)
    if total > TAGS_TOTAL:
        raise ValueError(f"The tags come to {total} characters the way YouTube counts "
                         f"them, and the limit is {TAGS_TOTAL}. Remove a few.")

    privacy = (privacy or "public").lower()
    status: Dict = {"selfDeclaredMadeForKids": bool(made_for_kids)}
    # Altered/synthetic disclosure (e.g. AI narration voice-over). Only sent
    # when true so existing metadata stays byte-identical otherwise.
    if contains_synthetic_media:
        status["containsSyntheticMedia"] = True
    if publish_at:
        text = publish_at.isoformat() if isinstance(publish_at, datetime) else str(publish_at)
        try:
            when = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("That schedule time can't be read.")
        if when.tzinfo is None:
            raise ValueError("The schedule time has no time zone.")
        now = datetime.now(timezone.utc)
        if when < now + timedelta(minutes=10):
            raise ValueError("Pick a time at least 10 minutes from now.")
        if when > now + timedelta(days=365 * 2):
            raise ValueError("That schedule time is too far away.")
        # YouTube only schedules a private video: it flips it public at the time.
        status["privacyStatus"] = "private"
        status["publishAt"] = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    else:
        if privacy not in PRIVACY:
            raise ValueError("Pick public, unlisted, private or a schedule.")
        status["privacyStatus"] = privacy

    category = str(category or "22")
    if category not in CATEGORIES:
        raise ValueError("Pick a category from the list.")

    return {
        "snippet": {"title": title, "description": desc, "tags": clean,
                    "categoryId": category},
        "status": status,
    }


# --- uploading (synchronous) ------------------------------------------------

def _resume_offset(data_dir: DataDir, session: str, size: int) -> Optional[int]:
    """Ask the upload session how much of the file it already has.
    Returns the next offset to send from, or None if already complete."""
    r = requests.put(session, headers={**_headers(_access_token(data_dir)),
                                       "Content-Length": "0",
                                       "Content-Range": f"bytes */{size}"},
                     timeout=HTTP_TIMEOUT)
    if r.status_code in (200, 201):
        return None                         # already complete
    if r.status_code == 308:
        rng = r.headers.get("Range", "")
        m = re.match(r"bytes=0-(\d+)", rng)
        return int(m.group(1)) + 1 if m else 0
    raise UploadError(_explain(r), _google_error(r)["reason"])


def upload_file(data_dir: DataDir, path: Union[str, Path], title: str,
                description: str, tags: object, privacy: str = "public",
                publish_at: Union[str, datetime, None] = None, category: str = "22",
                made_for_kids: bool = False, contains_synthetic_media: bool = False,
                on_progress: Optional[Callable[[int, int], None]] = None) -> Dict:
    """Upload *path* to the connected channel, synchronously, and return:

    ``{video_id, url, shorts_url, privacy, publish_at, kept_private,
    uploaded_at, channel_id, channel_title}``

    ``url`` is ``https://www.youtube.com/watch?v=<id>``; ``shorts_url`` is
    ``https://www.youtube.com/shorts/<id>``. ``privacy``/``publish_at`` echo
    what was asked for, except that ``privacy`` becomes ``"private"`` (and
    ``kept_private`` is True) when the read-back shows YouTube kept the
    video private anyway -- which happens for every upload from a Google
    project that has not passed YouTube's API audit.

    ``on_progress(sent, total)`` is called after each accepted chunk (and
    after a resume) with byte counts, for caller progress reporting.

    Raises ``NotConnected``, ``ValueError`` (metadata, from
    ``build_metadata``) or ``UploadError`` (whose ``.reason`` is Google's
    machine-readable reason).
    """
    meta = build_metadata(title, description, tags, privacy, publish_at,
                          made_for_kids, category, contains_synthetic_media)
    file_path = Path(path)
    try:
        size = file_path.stat().st_size
    except OSError as e:
        raise UploadError(f"Couldn't read the clip file ({e.strerror or e}).")

    def token(force: bool = False) -> str:
        return _access_token(data_dir, force=force)

    def notify(sent: int) -> None:
        if on_progress:
            on_progress(sent, size)

    mime = "video/mp4" if file_path.suffix.lower() in (".mp4", ".m4v") \
        else "application/octet-stream"
    init_headers = {"Content-Type": "application/json; charset=UTF-8",
                    "X-Upload-Content-Length": str(size),
                    "X-Upload-Content-Type": mime}
    params = {"uploadType": "resumable", "part": "snippet,status"}

    r = requests.post(UPLOAD_URL, params=params, json=meta,
                      headers={**_headers(token()), **init_headers},
                      timeout=HTTP_TIMEOUT)
    if r.status_code == 401:
        r = requests.post(UPLOAD_URL, params=params, json=meta,
                          headers={**_headers(token(force=True)), **init_headers},
                          timeout=HTTP_TIMEOUT)
    if not r.ok or "Location" not in r.headers:
        raise UploadError(_explain(r), _google_error(r)["reason"])
    session = r.headers["Location"]

    offset, failures, video = 0, 0, None
    stalls = 0
    last_offset = -1
    try:
        with open(file_path, "rb") as f:
            while video is None:
                f.seek(offset)
                chunk = f.read(CHUNK)
                if not chunk:
                    raise UploadError("The clip file is empty.")
                end = offset + len(chunk) - 1
                try:
                    r = requests.put(session, data=chunk, headers={
                        **_headers(token()),
                        "Content-Length": str(len(chunk)),
                        "Content-Range": f"bytes {offset}-{end}/{size}",
                    }, timeout=HTTP_TIMEOUT * 3)
                except requests.RequestException:
                    r = None

                if r is not None and r.status_code in (200, 201):
                    try:
                        video = r.json()
                    except ValueError:
                        raise UploadError("YouTube accepted the upload but sent an unreadable "
                                          "reply. Check YouTube Studio before uploading again.")
                    notify(size)
                    break
                if r is not None and r.status_code == 308:
                    m = re.match(r"bytes=0-(\d+)", r.headers.get("Range", ""))
                    offset = int(m.group(1)) + 1 if m else 0
                    failures = 0
                    if offset <= last_offset:
                        stalls += 1
                        if stalls > 3:
                            raise UploadError("The upload stalled (YouTube stopped accepting "
                                              "bytes). Start the upload again.")
                    else:
                        stalls = 0
                    last_offset = offset
                    notify(offset)
                    continue
                if r is not None and r.status_code == 401 and failures < 2:
                    failures += 1
                    token(force=True)
                    continue
                if r is not None and r.status_code == 404:
                    raise UploadError("YouTube dropped the upload session. "
                                      "Start the upload again.")
                if r is not None and r.status_code < 500:
                    raise UploadError(_explain(r), _google_error(r)["reason"])

                # A 5xx or a dropped connection: back off, then ask where to resume.
                failures += 1
                if failures > RETRIES:
                    raise UploadError("The connection to YouTube kept failing. Check your "
                                      "internet and try again.")
                time.sleep(min(60, 2 ** failures))
                try:
                    resumed = _resume_offset(data_dir, session, size)
                except requests.RequestException:
                    continue
                if resumed is None:
                    # Complete already; the response carrying the video was lost.
                    raise UploadError("The upload finished but YouTube's reply was lost. "
                                      "Check YouTube Studio before uploading again.")
                offset = resumed
                notify(offset)
    except OSError as e:
        raise UploadError(f"Couldn't read the clip file ({e.strerror or e}).")

    video_id = video.get("id") if isinstance(video, dict) else None
    if not video_id:
        raise UploadError("YouTube accepted the upload but sent back no video id.")

    # containsSyntheticMedia on insert does not always stick; re-send the
    # full status object from build_metadata via videos.update. A failed
    # follow-up never fails the upload (the video already exists): log it
    # and report synthetic_media_verified=False.
    synthetic_verified = False
    if contains_synthetic_media:
        try:
            update_body = {"id": video_id, "status": dict(meta.get("status") or {})}
            refreshed_401 = False
            for attempt in range(3):
                try:
                    ur = requests.put(
                        f"{API_URL}/videos", params={"part": "status"}, json=update_body,
                        headers={**_headers(token()), "Content-Type": "application/json"},
                        timeout=HTTP_TIMEOUT)
                except requests.RequestException as exc:
                    if attempt < 2:
                        time.sleep(0.5 * (attempt + 1))
                        continue
                    logger.warning("YouTube synthetic-media follow-up update failed for %s: %s",
                                   video_id, exc)
                    break
                if ur.ok:
                    # Verified only when YouTube echoes the flag back True;
                    # an absent/false field means it did not stick.
                    try:
                        body = ur.json()
                    except ValueError:
                        body = None
                    upd_status = body.get("status") if isinstance(body, dict) else None
                    if isinstance(upd_status, dict) and upd_status.get("containsSyntheticMedia") is True:
                        synthetic_verified = True
                    break
                if ur.status_code == 401 and not refreshed_401 and attempt < 2:
                    # Mirror the insert/chunk paths: refresh once, retry once.
                    refreshed_401 = True
                    token(force=True)
                    continue
                if (ur.status_code == 409 or ur.status_code >= 500) and attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                logger.warning("YouTube synthetic-media follow-up update failed for %s (%s): %s",
                               video_id, ur.status_code, _explain(ur))
                break
        except Exception as exc:  # noqa: BLE001 - follow-up must never fail an uploaded video
            logger.warning("YouTube synthetic-media follow-up update failed for %s: %s",
                           video_id, exc)

    cfg = load_config(data_dir)
    asked = meta["status"]
    result = {
        "video_id": video_id,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "shorts_url": f"https://www.youtube.com/shorts/{video_id}",
        "uploaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "privacy": asked.get("privacyStatus"),
        "publish_at": asked.get("publishAt", ""),
        "channel_title": (video.get("snippet") or {}).get("channelTitle", "")
                         or cfg.channel_title,
        "channel_id": (video.get("snippet") or {}).get("channelId", "")
                      or cfg.channel_id,
        "kept_private": False,
        "contains_synthetic_media": bool(contains_synthetic_media),
        "synthetic_media_verified": bool(synthetic_verified),
    }

    # Read the video back: if YouTube kept it private despite a public or
    # scheduled request, say so in the result instead of reporting success.
    wanted_public = asked.get("privacyStatus") != "private" or asked.get("publishAt")
    if wanted_public:
        got = (video.get("status") or {})
        try:
            vr = requests.get(f"{API_URL}/videos", params={"part": "status", "id": video_id},
                              headers=_headers(token()), timeout=HTTP_TIMEOUT)
            if vr.ok and vr.json().get("items"):
                got = vr.json()["items"][0].get("status") or got
        except (requests.RequestException, NotConnected, UploadError, ValueError):
            pass
        lost_schedule = bool(asked.get("publishAt")) and not got.get("publishAt")
        went_private = (asked.get("privacyStatus") != "private"
                        and got.get("privacyStatus") == "private")
        if lost_schedule or went_private:
            result["kept_private"] = True
            result["privacy"] = "private"

    return result


