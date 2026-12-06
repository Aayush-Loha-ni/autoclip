# MIT attribution header
# Adapted from kleZ799/clipmint, webapp/youtube_stats.py
# Source commit: 7888cceb20ac1cbdc77b641a90284daafbc196f4
#   (`git ls-remote https://github.com/kleZ799/clipmint.git HEAD`
#    -> 7888cceb20ac1cbdc77b641a90284daafbc196f4, and that tree's
#     webapp/youtube_stats.py + LICENSE were the sources for this draft.)
#
# MIT License
#
# Copyright (c) 2024 Anil Chandra Naidu Matcha
# Copyright (c) 2026 Parth Bhadana
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
"""Fetch YouTube statistics and attach them to local clip records (draft).

Adapted from ClipMint's webapp/youtube_stats.py (see header for the pinned
source commit). Differences from the original, by design for AutoClip graft #3:

  * No ClipMint imports, no ``requests`` dependency: stdlib ``urllib`` only,
    with an injectable ``http_get`` so tests (and AutoClip) can substitute the
    HTTP layer.
  * No token store: the caller supplies an access-token provider callable
    ``() -> str`` (a plain ``str`` is also accepted). This module never sees
    refresh tokens, client secrets, or where tokens are stored.
  * Plain dicts in / plain dicts out. No jobs/store objects, no threading,
    no files written.

30-day retention (important): YouTube Data API policies cap how long
statistics returned by the API may be kept without being refreshed at
30 days. Every entry returned here therefore carries ``fetched_at``.
Callers must refresh before ``fetched_at + 30 days`` or drop the numbers;
see :func:`is_expired`. (ClipMint drops expired numbers at startup and on
disconnect; the draft leaves storage policy to AutoClip.)

API
---
fetch_statistics(video_ids, token_provider, *, http_get=None, now=None,
                 timeout=10.0, chunk_size=50) -> {video_id: entry}
    entry = {"views": int, "likes": int, "comments": int,
             "fetched_at": "<ISO-8601 UTC>"}   # viewCount/likeCount/commentCount

attach_stats(clips, stats_by_id, *, videos=None, tolerance=timedelta(days=1))
    -> new list of clip dicts (inputs are not mutated). A matched clip gets
       "performance" (canonical, read by performance_draft) and an identical
       "stats" alias: {views, likes, comments, fetched_at, video_id,
       matched: "upload" | "title", published_at?: <str>}.
    Matching: stored video_id first (certain); otherwise title match
    (normalised, hashtags stripped) against ``videos`` within tolerance of
    the clip's published time, earliest candidate wins, and one video is
    never handed to two clips. ``videos`` items look like
    {"video_id"|"id": ..., "title": ..., "published_at"|"published": ...}
    (a channel-uploads listing). If ``videos`` is None, stats entries that
    themselves carry title/published_at are used as fallback candidates.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "API_URL",
    "RETENTION_DAYS",
    "DEFAULT_TOLERANCE",
    "fetch_statistics",
    "fetch_stats",
    "fetch_channel_uploads",
    "fetch_channel_uploads_with_meta",
    "attach_stats",
    "match_clip",
    "norm_title",
    "is_expired",
    "parse_time",
]

API_URL = "https://www.googleapis.com/youtube/v3"
# YouTube policy III.E.4: API-returned data may be kept at most 30 days
# without refreshing.
RETENTION_DAYS = 30
DEFAULT_TOLERANCE = timedelta(days=1)

HttpGet = Callable[[str, Dict[str, Any], Dict[str, str], float], Dict[str, Any]]


def _default_http_get(url: str, params: Dict[str, Any],
                      headers: Dict[str, str], timeout: float) -> Dict[str, Any]:
    """GET ``url?params`` with ``headers``; return parsed JSON or raise."""
    full = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(full, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed API host
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:500]
        except Exception:  # noqa: BLE001 - error body is best-effort only
            pass
        raise RuntimeError(f"YouTube API HTTP {e.code}: {body}") from e


def _token(token_provider) -> str:
    # Accept a plain string or a () -> str callable; anything else is a
    # programming error in the caller, not a per-chunk API failure.
    tok = token_provider() if callable(token_provider) else token_provider
    if not tok or not isinstance(tok, str):
        raise ValueError("token_provider must return a non-empty access token string")
    return tok


def _int_or_zero(v) -> int:
    try:
        return int(float(v)) if isinstance(v, str) and "." in v else int(v or 0)
    except (TypeError, ValueError):
        return 0


def _now_iso(now) -> str:
    if now is None:
        dt = datetime.now(timezone.utc)
    elif callable(now):
        dt = now()
    else:
        dt = now
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def fetch_statistics(video_ids: Iterable[str], token_provider,
                     *, http_get: Optional[HttpGet] = None,
                     now=None, timeout: float = 10.0,
                     chunk_size: int = 50) -> Dict[str, Dict[str, Any]]:
    """Statistics for ``video_ids`` via videos.list?part=statistics.

    Chunks at <=50 ids per request (``chunk_size`` is clamped to 1..50).
    Failure-safe per chunk: a chunk whose request (or token fetch) fails is
    skipped and the remaining chunks still run; ids with no successful
    response are simply absent from the result. Duplicate/empty ids are
    de-duplicated (order preserved). ``fetched_at`` is one timestamp for the
    whole call (injectable via ``now``: a datetime or a () -> datetime).
    """
    do_get = http_get or _default_http_get
    size = max(1, min(50, int(chunk_size)))
    ids: List[str] = []
    seen = set()
    for vid in video_ids or []:
        vid = str(vid).strip() if vid is not None else ""
        if vid and vid not in seen:
            seen.add(vid)
            ids.append(vid)
    if not ids:
        return {}
    fetched_at = _now_iso(now)
    out: Dict[str, Dict[str, Any]] = {}
    for i in range(0, len(ids), size):
        chunk = ids[i:i + size]
        try:
            token = _token(token_provider)
            data = do_get(
                f"{API_URL}/videos",
                {"part": "statistics", "id": ",".join(chunk)},
                {"Authorization": f"Bearer {token}", "Accept": "application/json"},
                timeout,
            )
        except Exception:  # noqa: BLE001 - per-chunk failure must not sink the rest
            continue
        for it in (data or {}).get("items") or []:
            vid = it.get("id")
            if not vid:
                continue
            s = it.get("statistics") or {}
            out[str(vid)] = {
                "views": _int_or_zero(s.get("viewCount")),
                "likes": _int_or_zero(s.get("likeCount")),
                "comments": _int_or_zero(s.get("commentCount")),
                "fetched_at": fetched_at,
            }
    return out


# Short alias, convenient at call sites.
fetch_stats = fetch_statistics


def parse_time(raw) -> Optional[datetime]:
    """ISO string / datetime / epoch seconds -> aware UTC datetime, or None."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            return datetime.fromtimestamp(raw, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        d = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def is_expired(entry: Optional[Mapping], now=None) -> bool:
    """True if a stats/performance entry is older than the 30-day retention."""
    if not entry:
        return False
    when = parse_time(entry.get("fetched_at"))
    if when is None:
        return True
    if now is None:
        current = datetime.now(timezone.utc)
    elif callable(now):
        current = now()
    else:
        current = now
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current - when > timedelta(days=RETENTION_DAYS)


def norm_title(t) -> str:
    """A title reduced to its words (#hashtags dropped), for matching."""
    t = re.sub(r"#\w+", " ", str(t or "").lower())
    return re.sub(r"[^\w]+", " ", t).strip()


def _dig(d, *path):
    cur = d
    for key in path:
        if not isinstance(cur, Mapping):
            return None
        cur = cur.get(key)
    return cur


def _stored_video_id(clip: Mapping) -> Optional[str]:
    for path in (("video_id",), ("youtube", "video_id"),
                 ("performance", "video_id"), ("published", "video_id"),
                 ("publish", "video_id")):
        v = _dig(clip, *path)
        if v:
            return str(v)
    return None


def _clip_titles(clip: Mapping) -> List[str]:
    names = [_dig(clip, "seo", "title"), clip.get("title")]
    f = clip.get("file")
    if f:
        names.append(os.path.splitext(os.path.basename(str(f)))[0])
    return [n for n in dict.fromkeys(norm_title(x) for x in names if x) if n]


def _clip_ref_time(clip: Mapping):
    """(datetime, is_explicit_publish_time) for tolerance matching."""
    for key in ("published_at", "published"):
        t = parse_time(clip.get(key))
        if t is not None:
            return t, True
    t = parse_time(_dig(clip, "youtube", "published_at"))
    if t is not None:
        return t, True
    for key in ("created_at", "created"):
        t = parse_time(clip.get(key))
        if t is not None:
            return t, False
    return None, False


def _normalise_videos(videos, stats_by_id) -> List[Dict[str, Any]]:
    """Candidate uploads as {id, title, published(datetime|None), published_raw}."""
    raw: List[Mapping] = list(videos) if videos is not None else []
    if videos is None and stats_by_id:
        # No uploads listing supplied: any stats entry carrying a title and
        # a publish time can still serve as a fallback candidate.
        raw = [{"video_id": vid, **entry} for vid, entry in stats_by_id.items()
               if isinstance(entry, Mapping) and (entry.get("title") or entry.get("published_at"))]
    out = []
    for v in raw:
        if not isinstance(v, Mapping):
            continue
        vid = v.get("video_id") or v.get("id")
        if not vid:
            continue
        pub_raw = v.get("published_at") or v.get("published") or ""
        out.append({
            "id": str(vid),
            "title": v.get("title") or "",
            "published": parse_time(pub_raw),
            "published_raw": pub_raw,
        })
    return out


def match_clip(clip: Mapping, videos: Sequence[Mapping], taken=frozenset(),
               tolerance: timedelta = DEFAULT_TOLERANCE) -> Optional[Dict[str, Any]]:
    """Best fallback (title+time) match for one clip, or None.

    Stored video_id is *not* handled here (see attach_stats). Candidates are
    limited to ids not in ``taken``. With an explicit clip publish time the
    video must fall within +/- tolerance of it; with only a created-at time
    the video must have been published after created_at - tolerance (the
    ClipMint rule: an older same-title video is never mistaken for it) and
    the earliest such video wins; with no time at all, title alone decides
    (earliest published first).
    """
    ref, explicit = _clip_ref_time(clip)
    titles = set(_clip_titles(clip))
    if not titles:
        return None
    candidates = []
    for v in videos:
        vid = str((v.get("video_id") or v.get("id") or ""))
        if not vid or vid in taken or norm_title(v.get("title")) not in titles:
            continue
        pub_raw_in = v.get("published_raw") or v.get("published_at") or v.get("published") or ""
        pub = parse_time(pub_raw_in)
        if isinstance(pub_raw_in, datetime):
            pub_raw_in = pub_raw_in.isoformat().replace("+00:00", "Z")
        if ref is not None and pub is not None:
            if explicit and abs(pub - ref) > tolerance:
                continue
            if not explicit and pub < ref - tolerance:
                continue
        elif ref is not None and pub is None and explicit:
            continue  # cannot prove it is within tolerance of a known publish time
        candidates.append({"video_id": vid, "published": pub,
                           "published_raw": pub_raw_in})
    if not candidates:
        return None
    # Earliest upload wins (a later re-upload is the copy seen least).
    candidates.sort(key=lambda c: (c["published"] is not None, c["published"] or datetime.min.replace(tzinfo=timezone.utc)))
    return candidates[0]


def fetch_channel_uploads_with_meta(token_provider, *, http_get: Optional[HttpGet] = None,
                                    timeout: float = 10.0, max_pages: int = 20
                                    ) -> tuple[List[Dict[str, Any]], bool]:
    """(entries, truncated) for the channel's current uploads playlist.

    Resolves the uploads playlist via channels.list?mine=true, then pages
    playlistItems (50/page, capped at ``max_pages``; ``truncated`` is True when
    more pages existed beyond the cap). Items that are not public (deleted /
    private placeholders, non-public privacyStatus) are skipped. Token is
    fetched per request so a long pagination survives token expiry.
    """
    do_get = http_get or _default_http_get

    def _headers() -> Dict[str, str]:
        return {"Authorization": f"Bearer {_token(token_provider)}"}

    channels = do_get(f"{API_URL}/channels",
                      {"part": "contentDetails", "mine": "true"}, _headers(), timeout)
    if not isinstance(channels, dict):
        return [], False
    items = channels.get("items") or []
    if not items or not isinstance(items[0], dict):
        return [], False
    uploads_id = ((items[0].get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")
    if not uploads_id:
        return [], False
    out: List[Dict[str, Any]] = []
    page_token = None
    truncated = False
    for _ in range(max(1, int(max_pages))):
        params: Dict[str, Any] = {"part": "snippet,status", "playlistId": uploads_id, "maxResults": 50}
        if page_token:
            params["pageToken"] = page_token
        data = do_get(f"{API_URL}/playlistItems", params, _headers(), timeout)
        if not isinstance(data, dict):
            break
        for item in data.get("items") or []:
            if not isinstance(item, dict):
                continue
            snippet = item.get("snippet") or {}
            if not isinstance(snippet, dict):
                continue
            title = snippet.get("title", "")
            if title in ("Deleted video", "Private video"):
                continue
            privacy = ((item.get("status") or {}).get("privacyStatus") or "")
            if privacy and privacy != "public":
                continue
            vid = ((snippet.get("resourceId") or {}).get("videoId") or "")
            if not isinstance(vid, str) or not vid.strip():
                continue
            out.append({
                "video_id": vid.strip(),
                "title": title,
                "published_at": snippet.get("publishedAt", ""),
                "url": f"https://www.youtube.com/watch?v={vid.strip()}",
                "shorts_url": "",
                "source": "channel",
            })
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    else:
        truncated = bool(page_token)
    return out, truncated


def fetch_channel_uploads(token_provider, *, http_get: Optional[HttpGet] = None,
                          timeout: float = 10.0, max_pages: int = 20) -> List[Dict[str, Any]]:
    """All currently public videos on the signed-in channel (uploads playlist).

    Thin wrapper over :func:`fetch_channel_uploads_with_meta` returning only
    the entries. Raises on API failure (callers treat the channel sync as
    optional enrichment over local records).
    """
    entries, _truncated = fetch_channel_uploads_with_meta(
        token_provider, http_get=http_get, timeout=timeout, max_pages=max_pages)
    return entries


def attach_stats(clips: Sequence[Mapping], stats_by_id: Mapping[str, Mapping],
                 *, videos=None, tolerance: timedelta = DEFAULT_TOLERANCE) -> List[Dict[str, Any]]:
    """Attach stats to local clip records; returns new dicts, inputs untouched.

    Resolution order (ClipMint's, kept): (1) the clip's stored video_id —
    certain, takes it even if no uploads listing is supplied; (2) title +
    published-time fallback via :func:`match_clip`. A video already assigned
    to an earlier clip is never reused. Unmatched clips pass through
    unchanged (as copies). Matched clips gain "performance" and an identical
    "stats" alias, including "matched": "upload" | "title".
    """
    stats_by_id = stats_by_id or {}
    candidates = _normalise_videos(videos, stats_by_id)
    taken = set()
    out: List[Dict[str, Any]] = []
    for clip in clips or []:
        new_clip = dict(clip)
        vid = _stored_video_id(clip)
        how = "upload" if vid and vid in stats_by_id else None
        pub_raw = clip.get("published_at") or clip.get("published") or ""
        if vid and vid in stats_by_id:
            taken.add(vid)
        elif vid:
            # Stored id with no stats yet: reserve it so a title fallback
            # cannot hand this video to a different clip either.
            taken.add(vid)
            m = match_clip(clip, candidates, taken, tolerance)
            if m and m["video_id"] in stats_by_id:
                vid, how, pub_raw = m["video_id"], "title", m["published_raw"] or pub_raw
                taken.add(vid)
        else:
            m = match_clip(clip, candidates, taken, tolerance)
            if m and m["video_id"] in stats_by_id:
                vid, how, pub_raw = m["video_id"], "title", m["published_raw"] or pub_raw
                taken.add(vid)
        if how and vid in stats_by_id:
            entry = dict(stats_by_id[vid])
            perf: Dict[str, Any] = {
                "views": _int_or_zero(entry.get("views")),
                "likes": _int_or_zero(entry.get("likes")),
                "comments": _int_or_zero(entry.get("comments")),
                "fetched_at": entry.get("fetched_at", ""),
                "video_id": vid,
                "matched": how,
            }
            known_pub = pub_raw or entry.get("published_at") or ""
            if known_pub:
                perf["published_at"] = known_pub
            new_clip["performance"] = perf
            new_clip["stats"] = dict(perf)
        out.append(new_clip)
    return out
