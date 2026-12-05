# -*- coding: utf-8 -*-
"""Measured audio evidence for an LLM clip scorer (standalone draft).

Drop this file into e.g. ``backend/services/studio/audio_signals.py`` and
call :func:`analyze_audio` once per source video, then pass the evidence
lines (:func:`format_evidence_lines`) and/or :func:`scorecard` output into
the existing step-3 scoring prompt. No models, no GPU: numpy + an ffmpeg
subprocess only. Every public entry point is failure-safe -- on any error
it returns empty evidence instead of raising into the caller.

Attribution / licence
---------------------
Part A (per-second loudness / spike / burst / noisiness series,
``rolling_median`` and the 50 ms-frame decode) is adapted from
ColinGPT9/clips-studio ``analysis/audio_features.py`` at commit
``fb6b257`` (2026-12-05; the Apache-2.0 relicensed snapshot pinned for
this draft -- no pre-switch AGPL snapshot was used), licensed under the
Apache License, Version 2.0. Copyright (c) the clips-studio contributors.
http://www.apache.org/licenses/LICENSE-2.0

Part B (trigger-phrase keyword hit, dialogue density, the measured-parts
scorecard shape and notes) is adapted from kleZ799/clipmint
``shorts_generator/signals.py`` and ``shorts_generator/scorecard.py``,
MIT-licensed. Copyright (c) 2024 Anil Chandra Naidu Matcha; Copyright
(c) 2026 Parth Bhadana. Permission is hereby granted, free of charge, to
any person obtaining a copy of this software to deal in it without
restriction (including use, copy, modification, merge, publish and
distribute), subject to including the above copyright and permission
notice in all copies or substantial portions of the software. The
software is provided "as is", without warranty of any kind.

Changes from the sources: no ``core.cancel``/``core.binaries`` or
``proc`` module couplings (plain ``subprocess``), failure-safe wrappers
that never raise, an evidence-derivation layer, a span scorer that omits
unmeasured components, and plain-list (JSON-friendly) series instead of
ndarrays at the public boundary.
"""

from __future__ import annotations

import re
import subprocess
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

# --------------------------------------------------------------------------
# Constants (thresholds lifted/adapted from the two sources; tune here)
# --------------------------------------------------------------------------

SAMPLE_RATE = 16000          # mono decode rate (clips-studio)
FRAME_MS = 50                # 50 ms analysis frames (clips-studio)
ROLLING_MEDIAN_WINDOW_S = 30  # spike baseline window, seconds (clips-studio)

SPIKE_EVIDENCE_MIN = 1.8     # spike >= this is worth reporting to the LLM
SUSTAINED_SPIKE_MIN = 1.5    # ... sustained for >= SUSTAINED_MIN_S seconds
SUSTAINED_MIN_S = 3
BURST_EVIDENCE_MIN = 4.0     # onsets per second (laughter/applause-like)
QUIET_FRACTION = 0.35        # loudness <= this * median-positive = "quiet"
MIN_OPENING_DENSITY = 1.2    # wps; clipmint's dead-air line
BRISK_WORDS_PER_SECOND = 2.5  # clipmint scorecard pace scale

# Phrases marking surprise/payoff, weighted (adapted from clipmint signals.py).
TRIGGER_PHRASES = {
    "what the": 1.0, "no way": 1.0, "oh my god": 1.0, "oh my gosh": 0.9,
    "are you kidding": 1.0, "you're kidding": 0.9, "holy": 0.95,
    "i can't believe": 1.0, "i cannot believe": 1.0, "what just happened": 1.0,
    "did that just": 1.0, "wait what": 1.0, "excuse me": 0.7,
    "watch this": 0.9, "wait for it": 1.0, "look at this": 0.8,
    "check this out": 0.8, "you have to see": 0.9,
    "nobody talks about": 0.9, "the secret is": 0.9, "here's the thing": 0.7,
    "i was wrong": 0.9, "turns out": 0.7, "plot twist": 0.9,
    "nobody tells you": 0.9, "the truth is": 0.7,
    "oh no": 0.85, "what happened": 0.8, "that's not": 0.6, "why is": 0.6,
    "how did": 0.7, "i'm dead": 0.8, "are you serious": 0.95,
    "you gotta be": 0.9, "bro": 0.5, "dude": 0.5, "shut up": 0.7,
    "stop it": 0.6, "let's go": 0.8, "oh my days": 0.8,
}
_EXCLAIM = re.compile(r"[!?]")


def _clamp01(v: float) -> float:
    return 0.0 if v < 0 else (1.0 if v > 1 else float(v))


def _as_int_score(v: Any) -> Optional[int]:
    try:
        return max(0, min(100, int(round(float(v)))))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# Part A -- pure series math (testable without ffmpeg)
# --------------------------------------------------------------------------

def rolling_median(x: Sequence[float], window: int = ROLLING_MEDIAN_WINDOW_S) -> np.ndarray:
    """Median of a centered window at each position (edges shrink)."""
    arr = np.asarray(x, dtype=np.float64)
    if arr.size == 0:
        return arr
    half = max(0, window // 2)
    out = np.empty_like(arr)
    for i in range(arr.size):
        lo, hi = max(0, i - half), min(arr.size, i + half + 1)
        out[i] = np.median(arr[lo:hi])
    return out


def compute_spike(loudness: Sequence[float], window: int = ROLLING_MEDIAN_WINDOW_S) -> np.ndarray:
    """Per-second loudness vs. rolling-median baseline, clipped to [0, 5]."""
    arr = np.asarray(loudness, dtype=np.float64)
    if arr.size == 0:
        return arr
    spike = arr / np.maximum(rolling_median(arr, window), 1e-6)
    return np.clip(spike, 0.0, 5.0)


def analyze_pcm(pcm: np.ndarray, sample_rate: int = SAMPLE_RATE) -> Dict[str, Any]:
    """Pure PCM -> per-second series. ``pcm`` is float32 mono in [-1, 1].

    Returns JSON-friendly lists: loudness (= mean frame RMS, also aliased
    as ``rms``), spike, burst, noisiness, voicing_density, duration_s.
    """
    empty = {"loudness": [], "rms": [], "spike": [], "burst": [],
             "noisiness": [], "voicing_density": [], "duration_s": 0.0}
    frame = max(1, sample_rate * FRAME_MS // 1000)
    frames_per_sec = max(1, sample_rate // frame)
    pcm = np.asarray(pcm, dtype=np.float32).ravel()
    n_frames = pcm.size // frame
    n_secs = n_frames // frames_per_sec
    if n_secs == 0:
        return empty

    frames = pcm[: n_frames * frame].reshape(n_frames, frame)
    frame_rms = np.sqrt((frames ** 2).mean(axis=1))

    def per_sec(values: np.ndarray) -> np.ndarray:
        return values[: n_secs * frames_per_sec].reshape(n_secs, frames_per_sec)

    loudness = per_sec(frame_rms).mean(axis=1)
    spike = compute_spike(loudness)

    onsets = np.concatenate([[False], frame_rms[1:] > 2.0 * np.maximum(frame_rms[:-1], 1e-6)])
    burst = per_sec(onsets.astype(np.float32)).sum(axis=1)

    frame_zcr = (np.signbit(frames)[:, 1:] != np.signbit(frames)[:, :-1]).mean(axis=1)
    noisiness = per_sec(frame_zcr).mean(axis=1)
    audible = loudness > max(float(loudness.mean()) * 0.3, 1e-6)
    noisiness = noisiness * audible

    positives = frame_rms[frame_rms > 0]
    quiet = max(1e-6, float(np.median(positives)) * QUIET_FRACTION) if positives.size else np.inf
    voicing = per_sec((frame_rms > quiet).astype(np.float32)).mean(axis=1)

    loud_list = [float(v) for v in loudness]
    return {
        "loudness": loud_list,
        "rms": list(loud_list),
        "spike": [float(v) for v in spike],
        "burst": [float(v) for v in burst],
        "noisiness": [float(v) for v in noisiness],
        "voicing_density": [float(v) for v in voicing],
        "duration_s": float(n_secs),
    }


def _groups(mask: Sequence[bool]) -> List[Tuple[int, int]]:
    """Consecutive True runs as [start, end) index pairs."""
    out: List[Tuple[int, int]] = []
    start: Optional[int] = None
    for i, flag in enumerate(mask):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            out.append((start, i))
            start = None
    if start is not None:
        out.append((start, len(mask)))
    return out


def derive_evidence(
    loudness: Sequence[float],
    spike: Optional[Sequence[float]] = None,
    burst: Optional[Sequence[float]] = None,
    dialogue_density_wps: Optional[Sequence[float]] = None,
) -> List[Dict[str, Any]]:
    """Turn per-second series into timestamped moment evidence.

    Each item: ``{"start_s", "end_s", "kind", "label", "value"}`` with
    ``end_s`` exclusive, sorted chronologically. Labels are written to be
    pasted verbatim into a scorer prompt.
    """
    loud = [float(v) for v in loudness]
    if not loud:
        return []
    spk = [float(v) for v in spike] if spike is not None else [float(v) for v in compute_spike(loud)]
    positives = sorted(v for v in loud if v > 0)
    median_pos = positives[len(positives) // 2] if positives else 0.0
    quiet_max = median_pos * QUIET_FRACTION
    evidence: List[Dict[str, Any]] = []

    def add(start: int, end: int, kind: str, label: str, value: float) -> None:
        evidence.append({"start_s": float(start), "end_s": float(end),
                           "kind": kind, "label": label, "value": float(value)})

    # Loudness spikes vs. the rolling median.
    spike_groups = _groups([v >= SPIKE_EVIDENCE_MIN for v in spk])
    for s, e in spike_groups:
        peak = max(spk[s:e])
        add(s, e, "loudness_spike", f"loudness spike {peak:.1f}x rolling median", peak)

    # Silence-to-peak: a quiet beat (<=3s) immediately before a spike.
    for s, _e in spike_groups:
        if s == 0:
            continue
        prev = loud[max(0, s - 3):s]
        if prev and max(prev) <= 0.6 * loud[s] and (sum(prev) / len(prev)) <= 0.4 * loud[s]:
            ratio = loud[s] / max(sum(prev) / len(prev), 1e-6)
            add(s, s + 1, "silence_to_peak",
                f"silence-to-peak rise {ratio:.1f}x from the quiet beat before it", ratio)

    # Sustained raised voice: >=3s continuously well above baseline.
    for s, e in _groups([v >= SUSTAINED_SPIKE_MIN for v in spk]):
        if e - s >= SUSTAINED_MIN_S:
            add(s, e, "sustained_raised_voice",
                f"sustained raised voice for {e - s}s (peak {max(spk[s:e]):.1f}x rolling median)",
                max(spk[s:e]))

    # Onset-burst density (laughter/applause-like, measured as onsets/s).
    if burst is not None:
        bur = [float(v) for v in burst]
        for s, e in _groups([v >= BURST_EVIDENCE_MIN for v in bur[:len(loud)]]):
            add(s, e, "onset_burst",
                f"onset-burst density {max(bur[s:e]):.0f} onsets/s", max(bur[s:e]))

    # Near-silence runs (only meaningful against a real median level).
    if median_pos > 0:
        for s, e in _groups([v <= quiet_max for v in loud]):
            if e - s >= 3:
                add(s, e, "near_silence", f"near-silence for {e - s}s", float(e - s))

    # Dialogue density from the transcript, when one was supplied.
    if dialogue_density_wps:
        wps = [float(v) for v in dialogue_density_wps]
        for s, e in _groups([v < 0.5 for v in wps]):
            if e - s >= 2:
                add(s, e, "low_dialogue_density",
                    f"low dialogue density {min(wps[s:e]):.1f} wps (dead-air risk)",
                    min(wps[s:e]))
        for s, e in _groups([v >= 3.5 for v in wps]):
            if e - s >= 2:
                add(s, e, "dense_dialogue",
                    f"dense dialogue {min(wps[s:e]):.1f}+ wps", min(wps[s:e]))

    evidence.sort(key=lambda d: (d["start_s"], d["kind"]))
    return evidence


# --------------------------------------------------------------------------
# Part B -- transcript helpers + keyword trigger (clipmint signals.py)
# --------------------------------------------------------------------------

def _segments(transcript: Any) -> List[Dict[str, Any]]:
    """Normalise dict-with-segments / dict-with-transcript / bare list."""
    if transcript is None:
        return []
    raw: Any = transcript
    if isinstance(transcript, dict):
        raw = transcript.get("segments") or transcript.get("transcript") or []
    out: List[Dict[str, Any]] = []
    for seg in raw or []:
        if not isinstance(seg, dict):
            continue
        try:
            out.append({"start": float(seg["start"]), "end": float(seg["end"]),
                        "text": str(seg.get("text", "") or "")})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def words_in(transcript: Any, start: float, end: float) -> List[str]:
    out: List[str] = []
    for seg in _segments(transcript):
        if seg["end"] <= start or seg["start"] >= end:  # half-open [start, end)
            continue
        out.extend(seg["text"].split())
    return out


def text_in(transcript: Any, start: float, end: float) -> str:
    return " ".join(words_in(transcript, start, end))


def dialogue_density(transcript: Any, start: float, end: float) -> float:
    """Words per second across a span (clipmint signals.dialogue_density)."""
    return len(words_in(transcript, start, end)) / max(0.001, end - start)


def per_second_dialogue_density(transcript: Any, duration_s: float) -> List[float]:
    """Words/sec per second; each segment's words land on its midpoint second.

    shortcut: midpoint assignment blurs word timing inside long segments;
    upgrade to proportional overlap splitting only if callers need precision.
    """
    n = int(duration_s)
    counts = [0] * n
    for seg in _segments(transcript):
        idx = int((seg["start"] + seg["end"]) / 2.0)
        if 0 <= idx < n:
            counts[idx] += len(seg["text"].split())
    return [float(c) for c in counts]


def keyword_hit(text: str) -> float:
    """0-1: how strongly speech reads as a reaction (clipmint signals.py)."""
    low = f" {str(text).lower()} "
    hits = [w for phrase, w in TRIGGER_PHRASES.items() if phrase in low]
    if not hits:
        return 0.25 if _EXCLAIM.search(str(text)) else 0.0
    return _clamp01(max(hits) + min(0.2, 0.05 * (len(hits) - 1)))


# --------------------------------------------------------------------------
# Span measurement + scorecard (adapted from clipmint scorecard.py shape)
# --------------------------------------------------------------------------

def measure_span(
    signals: Optional[Dict[str, Any]],
    start_s: Optional[float] = None,
    end_s: Optional[float] = None,
    transcript: Any = None,
) -> Dict[str, Any]:
    """Measured sub-signals for one span. Values are None when unmeasurable.

    ``signals`` is an analyze_audio() result (per-second loudness lists).
    energy normalisation follows clipmint AudioTrack.spike: the span's
    peak against the whole video's p95 loudness (positive seconds only).
    """
    out: Dict[str, Any] = {"peak_loudness": None, "peak_time_s": None,
                           "spike_vs_p95": None, "max_spike_vs_median": None,
                           "max_burst": None, "silence_to_peak": None,
                           "opening_density_wps": None, "keyword": None}
    loud = [float(v) for v in (signals or {}).get("loudness") or []]
    if loud:
        lo = 0 if start_s is None else max(0, int(start_s))
        hi = len(loud) if end_s is None else max(lo + 1, min(len(loud), int(end_s) + 1))
        window = loud[lo:hi]
        if window:
            peak_i = lo + window.index(max(window))
            out["peak_loudness"] = float(loud[peak_i])
            out["peak_time_s"] = float(peak_i)
            positives = sorted(v for v in loud if v > 0)
            if positives:
                p95 = positives[min(len(positives) - 1, int(round(0.95 * (len(positives) - 1))))]
                if p95 > 0:
                    out["spike_vs_p95"] = _clamp01(loud[peak_i] / p95)
                median_pos = positives[len(positives) // 2]
                quiet_max = median_pos * QUIET_FRACTION
                prev = loud[max(0, peak_i - 3):peak_i]
                if prev:
                    out["silence_to_peak"] = _clamp01(
                        sum(1 for v in prev if v <= quiet_max) / len(prev))
        spk = (signals or {}).get("spike") or []
        if spk and window:
            out["max_spike_vs_median"] = float(max(float(v) for v in spk[lo:hi]))
        bur = (signals or {}).get("burst") or []
        if bur and window:
            out["max_burst"] = float(max(float(v) for v in bur[lo:hi]))
    if transcript is not None and start_s is not None:
        out["opening_density_wps"] = dialogue_density(
            transcript, float(start_s), float(start_s) + 2.0)
        end = float(end_s) if end_s is not None else float(start_s) + 2.0
        out["keyword"] = keyword_hit(text_in(transcript, float(start_s), end))
    return out


def scorecard(
    signals: Optional[Dict[str, Any]] = None,
    transcript: Any = None,
    *,
    start_s: Optional[float] = None,
    end_s: Optional[float] = None,
    hook_score: Any = None,
    moment_score: Any = None,
    look_score: Any = None,
    opening_density_wps: Any = None,
    clip: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Measured-parts scorecard: only components actually supplied/measured.

    Returns a flat dict with any of ``hook, moment, look, energy, pace``
    (0-100 ints), a one-line ``reason`` string, and ``notes``. Components
    that cannot be measured from audio/transcript alone -- hook (model),
    moment (model), look (vision judge) -- are included only when the
    caller passes pre-measured values (or a ``clip`` dict carrying
    ``hook_score`` / ``viral_score``|``model_score`` / ``judge`` as in
    clipmint); otherwise they are omitted, never invented.

    ``energy`` = span peak loudness vs. whole-video p95 (or a precomputed
    ``signals["audio_spike"]`` in 0-1 when no series/span is available).
    ``pace`` = opening (first 2s) dialogue density / 2.5 wps, clamped.
    """
    clip = clip or {}
    signals = signals if signals is not None else clip.get("signals")
    transcript = transcript if transcript is not None else clip.get("transcript")
    if start_s is None:
        start_s = clip.get("start_time", clip.get("start_s"))
    if end_s is None:
        end_s = clip.get("end_time", clip.get("end_s"))
    if hook_score is None:
        hook_score = clip.get("hook_score")
    if moment_score is None:
        moment_score = clip.get("viral_score", clip.get("model_score", clip.get("moment_score")))
    judge = clip.get("judge") or {}
    if look_score is None and judge:
        seen = [_as_int_score(judge.get(k)) for k in ("first_second", "payoff_visible", "standalone")]
        seen = [v for v in seen if v is not None]
        if seen:
            look_score = sum(seen) / len(seen)

    measured = measure_span(signals, start_s, end_s, transcript)
    if opening_density_wps is None:
        opening_density_wps = measured.get("opening_density_wps")
        if opening_density_wps is None and isinstance(signals, dict):
            opening_density_wps = signals.get("opening_density", signals.get("density"))
        if opening_density_wps is None:
            opening_density_wps = clip.get("opening_density_wps", clip.get("opening_density"))

    parts: Dict[str, int] = {}
    for key, raw in (("hook", hook_score), ("moment", moment_score), ("look", look_score)):
        val = _as_int_score(raw)
        if val is not None:
            parts[key] = val

    energy: Optional[int] = None
    if measured.get("spike_vs_p95") is not None and start_s is not None:
        energy = _as_int_score(100 * float(measured["spike_vs_p95"]))
    elif isinstance(signals, dict) and signals.get("audio_spike") is not None:
        try:
            raw_spike = float(signals["audio_spike"])
            energy = _as_int_score(100 * raw_spike if raw_spike <= 1.0 else raw_spike)
        except (TypeError, ValueError):
            energy = None
    if energy is not None:
        parts["energy"] = energy

    pace: Optional[int] = None
    if opening_density_wps is not None:
        try:
            pace = _as_int_score(100 * _clamp01(float(opening_density_wps) / BRISK_WORDS_PER_SECOND))
        except (TypeError, ValueError):
            pace = None
    if pace is not None:
        parts["pace"] = pace

    notes: List[str] = []
    if energy is not None and energy >= 90:
        notes.append("One of the loudest moments in the video")
    if (measured.get("keyword") or 0) >= 0.6:
        notes.append("Says something people react to")
    if (measured.get("silence_to_peak") or 0) >= 0.5:
        notes.append("A quiet beat before the payoff")
    if parts.get("hook") is not None and parts["hook"] >= 80:
        notes.append("Opens on a line that stops the scroll")
    elif parts.get("hook") is not None and parts["hook"] < 45:
        notes.append("The first line is weak, so the payoff has to carry it")
    if opening_density_wps is not None:
        try:
            if float(opening_density_wps) < MIN_OPENING_DENSITY:
                notes.append("Slow first seconds cost it points")
        except (TypeError, ValueError):
            pass

    if not parts:
        reason = "No measured scorecard components available (no audio span, transcript density, or model/vision scores supplied)."
    else:
        bits = []
        if "energy" in parts:
            bits.append(f"energy {parts['energy']}")
        if "pace" in parts:
            bits.append(f"pace {parts['pace']} ({float(opening_density_wps):.1f} wps opening)")
        for key in ("hook", "moment", "look"):
            if key in parts:
                bits.append(f"{key} {parts[key]}")
        reason = "; ".join(bits) + (f" -- {notes[0].lower()}" if notes else "")
    reason = " ".join(reason.split())  # guarantee one line

    return {**parts, "reason": reason, "notes": notes[:3]}


# --------------------------------------------------------------------------
# Evidence formatting for prompts
# --------------------------------------------------------------------------

def format_evidence_lines(
    source: Any = None,
    *,
    start_s: Optional[float] = None,
    end_s: Optional[float] = None,
    max_lines: int = 12,
) -> List[str]:
    """LLM-readable lines, safe to paste verbatim into a scorer prompt.

    ``source`` is an analyze_audio() result dict, an evidence list, or a
    signals dict carrying ``evidence``. Lines are chronological and capped
    at ``max_lines``; the span filter keeps only overlapping ranges.
    """
    evidence: List[Any] = []
    failed = False
    if isinstance(source, dict):
        evidence = list(source.get("evidence") or source.get("moment_evidence") or [])
        failed = source.get("ok") is False
    elif isinstance(source, (list, tuple)):
        evidence = list(source)

    lines: List[str] = []
    for item in evidence:
        if isinstance(item, str):
            lines.append(item)
            continue
        if not isinstance(item, dict):
            continue
        s, e = float(item.get("start_s", 0) or 0), float(item.get("end_s", 0) or 0)
        if start_s is not None and e <= float(start_s):
            continue
        if end_s is not None and s >= float(end_s):
            continue
        label = str(item.get("label") or item.get("kind") or "audio evidence")
        lines.append(f"[{s:.1f}-{e:.1f}s] {label}")

    if not lines:
        if failed:
            return ["[audio] no measured audio evidence available (ffmpeg/decode failed or no audio track)"]
        return ["[audio] no audio moment above the evidence thresholds in this range"]
    return lines[:max(0, int(max_lines))]


# --------------------------------------------------------------------------
# ffmpeg decode + top-level entry point (never raises)
# --------------------------------------------------------------------------

def _empty_result(error: Optional[str]) -> Dict[str, Any]:
    return {"ok": error is None, "error": error, "duration_s": 0.0,
            "loudness": [], "rms": [], "spike": [], "burst": [],
            "noisiness": [], "voicing_density": [], "dialogue_density_wps": [],
            "evidence": []}


def _decode_mono_pcm(path: Any, ffmpeg_bin: str, sample_rate: int,
                     timeout_s: Optional[float]) -> np.ndarray:
    cmd = [ffmpeg_bin, "-v", "error", "-i", str(path),
           "-vn", "-ac", "1", "-ar", str(sample_rate), "-f", "s16le", "-"]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=timeout_s, check=False)
    if result.returncode != 0:
        raise RuntimeError("ffmpeg audio decode failed: "
                           + result.stderr[-1000:].decode(errors="replace"))
    return np.frombuffer(result.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def analyze_audio(
    path: Any,
    transcript: Any = None,
    *,
    ffmpeg_bin: str = "ffmpeg",
    sample_rate: int = SAMPLE_RATE,
    timeout_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Per-second audio evidence for one media file. Never raises.

    Returns ``{ok, error, duration_s, loudness, rms, spike, burst,
    noisiness, voicing_density, dialogue_density_wps, evidence}`` where
    series are per-second lists and ``evidence`` is the derived moment
    list (see :func:`derive_evidence`). On any failure (missing file,
    missing ffmpeg, no audio stream, decode error) ``ok`` is False,
    ``error`` explains, series are empty and ``evidence`` is ``[]`` --
    callers can always proceed on the transcript alone, exactly as
    clipmint's ``analyse_audio`` promises.

    ``dialogue_density_wps`` is filled only when a transcript (segments
    dict/list) is supplied; ``voicing_density`` is the audio-only proxy
    (fraction of audible 50 ms frames per second) and is not word rate.
    """
    try:
        pcm = _decode_mono_pcm(path, ffmpeg_bin, sample_rate, timeout_s)
        series = analyze_pcm(pcm, sample_rate=sample_rate)
        if not series["loudness"]:
            return _empty_result(f"no decodable audio <1s in {path!r}")
        density = (per_second_dialogue_density(transcript, series["duration_s"])
                   if transcript is not None else [])
        series["dialogue_density_wps"] = density
        series["evidence"] = derive_evidence(
            series["loudness"], series["spike"], series["burst"],
            dialogue_density_wps=density or None)
        return {"ok": True, "error": None, **series}
    except Exception as exc:  # failure-safe by contract: never raise to caller
        return _empty_result(str(exc)[:300])
