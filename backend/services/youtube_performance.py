# MIT attribution header
# Adapted from kleZ799/clipmint, shorts_generator/performance.py
# Source commit: 7888cceb20ac1cbdc77b641a90284daafbc196f4
#   (`git ls-remote https://github.com/kleZ799/clipmint.git HEAD`
#    -> 7888cceb20ac1cbdc77b641a90284daafbc196f4, and that tree's
#     shorts_generator/performance.py + LICENSE were the sources for
#     this draft.)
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
"""Learn from posted clips' view counts: which ranking features worked.

Adapted from ClipMint's shorts_generator/performance.py (see header for the
pinned source commit). AutoClip graft #3, stripped to plain dicts in/out:

  * Pure stdlib. No ClipMint imports remain (signals.BASE_WEIGHTS, profiles,
    webapp, ... are gone). Features are read from wherever a clip dict
    carries them: top level (``hook_score``), ``subscores``/``features``
    dicts, or ClipMint-shaped ``signals``/``judge`` dicts.
  * Views are expected at ``clip["performance"]["views"]`` (what
    youtube_stats_draft.attach_stats writes) — ``stats.views`` and a bare
    top-level ``views``/``view_count`` are also accepted. Publish time at
    ``performance.published_at``, else top-level ``published_at``/``published``.
  * For each candidate feature (score/hook/moment/look/energy/words/motion/
    buildup/chat/pace/length/title): Spearman rank correlation vs views,
    a two-sided permutation p-value, median views above/below the median,
    and a plain-language finding string.
  * Only clips >= 2 days old count, and nothing is concluded below
    MIN_CLIPS clips.
  * ``tuning()`` suggests *bounded, shrunk* weight multipliers for the
    measured signals only: only on a "real" finding (p < 0.05), only with
    >= TUNE_MIN_CLIPS clips, evidence shrunk by n/(n+PRIOR_CLIPS), delta
    capped at +/-0.4. Multipliers therefore stay in [0.6, 1.4] — positive,
    so applying one can never flip a weight's sign, let alone wildly.

Nothing here touches the network or stores anything; conclusions expire
with the (30-day-maximum) view counts they came from.
"""

from __future__ import annotations

import math
import random
import statistics
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "MIN_AGE", "MIN_CLIPS", "REAL_P", "HINT_P", "TUNE_MIN_CLIPS",
    "PRIOR_CLIPS", "TUNE_MAX", "PERMUTATIONS", "FEATURES",
    "published", "views", "judged", "spearman", "analyse", "tuning",
    "suggested_weights", "describe_tuning",
]

# A clip younger than this has not had its views yet.
MIN_AGE = timedelta(days=2)
# Fewer clips than this and nothing is concluded at all.
MIN_CLIPS = 6
# A finding is reported as real below this chance of being noise...
REAL_P = 0.05
# ...and as a hint worth watching below this.
HINT_P = 0.15
# The ranking only moves on this many clips or more, and only on a finding at
# REAL_P. Shrinkage: n / (n + PRIOR_CLIPS) of the evidence is believed.
TUNE_MIN_CLIPS = 12
PRIOR_CLIPS = 20
# How far a signal's weight multiplier may move either way.
TUNE_MAX = 0.4
PERMUTATIONS = 4000


def _get(clip, *path):
    cur = clip
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _first_num(clip: Dict, *paths) -> Optional[float]:
    """First numeric value found at any of the given key paths."""
    for path in paths:
        v = _num(_get(clip, *path))
        if v is not None:
            return v
    return None


def _title_written(clip: Dict) -> Optional[float]:
    if isinstance(clip.get("title_written"), bool):
        return 1.0 if clip["title_written"] else 0.0
    seo = clip.get("seo")
    if not isinstance(seo, dict) or not seo:
        return None
    if seo.get("_fallback_for") or seo.get("generated") is False:
        return 0.0
    return 1.0


# Every feature a clip can be judged on: key, plain-language label, reader,
# and (for measured signals only) the weight name tuning() may adjust.
# Readers check ClipMint-shaped locations first, then generic AutoClip ones
# (subscores/features dicts, video_id-era top-level names).
FEATURES: List[Tuple[str, str, Callable[[Dict], object], Optional[str]]] = [
    ("score", "the overall score",
     lambda c: _first_num(c, ("score",), ("ranking_score",),
                          ("subscores", "score"), ("subscores", "overall"),
                          ("features", "score")), None),
    ("hook", "the hook score (how hard the first line stops a scroll)",
     lambda c: _first_num(c, ("hook_score",), ("subscores", "hook"),
                          ("features", "hook")), None),
    ("moment", "the moment score",
     lambda c: _first_num(c, ("moment_score",), ("viral_score",),
                          ("model_score",), ("subscores", "moment"),
                          ("subscores", "viral"), ("features", "moment")), None),
    ("look", "the Look score (how the frames came across)",
     lambda c: _first_num(c, ("judge", "first_second"), ("subscores", "look"),
                          ("features", "look")), None),
    ("energy", "how loud its peak was",
     lambda c: _first_num(c, ("signals", "audio_spike"), ("audio_spike",),
                          ("subscores", "energy"), ("features", "energy")),
     "audio_spike"),
    ("words", 'reaction words in it ("no way", "wait for it")',
     lambda c: _first_num(c, ("signals", "keyword"), ("keyword",),
                          ("subscores", "words"), ("subscores", "keyword"),
                          ("features", "words")), "keyword"),
    ("motion", "how much the picture moved",
     lambda c: _first_num(c, ("signals", "motion"), ("motion",),
                          ("subscores", "motion"), ("features", "motion")),
     "motion"),
    ("buildup", "a quiet beat before the payoff",
     lambda c: _first_num(c, ("signals", "silence_to_peak"), ("silence_to_peak",),
                          ("subscores", "buildup"), ("features", "buildup")),
     "silence_to_peak"),
    ("chat", "how hard the stream's chat reacted",
     lambda c: _first_num(c, ("signals", "chat_velocity"), ("chat_velocity",),
                          ("subscores", "chat"), ("subscores", "chat_velocity"),
                          ("features", "chat")), "chat_velocity"),
    ("pace", "how fast the talking starts",
     lambda c: _first_num(c, ("signals", "density"), ("density",), ("pace",),
                          ("subscores", "pace"), ("subscores", "density"),
                          ("features", "pace")), None),
    ("length", "its length",
     lambda c: _first_num(c, ("duration",), ("duration_seconds",), ("length",)), None),
    ("title", "a title the AI actually wrote", _title_written, None),
]


def _parse_time(raw) -> Optional[datetime]:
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
        when = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def published(clip: Dict) -> Optional[datetime]:
    """When the clip went up: performance.published_at, else top-level."""
    raw = (_get(clip, "performance", "published_at") or _get(clip, "stats", "published_at")
           or clip.get("published_at") or clip.get("published")
           or _get(clip, "youtube", "published_at"))
    return _parse_time(raw)


def views(clip: Dict) -> Optional[int]:
    v = _get(clip, "performance", "views")
    if v is None:
        v = _get(clip, "stats", "views")
    if v is None:
        v = clip.get("views", clip.get("view_count"))
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def judged(clips: Sequence[Dict], now: Optional[datetime] = None) -> List[Dict]:
    """The clips with views old enough (>= MIN_AGE) to mean something."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    out = []
    for c in clips or []:
        when = published(c)
        if views(c) is None or when is None or now - when < MIN_AGE:
            continue
        out.append(c)
    return out


def _ranks(xs: Sequence[float]) -> List[float]:
    """Average ranks, ties sharing theirs."""
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    r = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            r[order[k]] = (i + j) / 2.0
        i = j + 1
    return r


def _corr(a: Sequence[float], b: Sequence[float]) -> float:
    ma, mb = sum(a) / len(a), sum(b) / len(b)
    num = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    den = math.sqrt(sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b))
    return num / den if den else 0.0


def spearman(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Spearman rank correlation (average ranks for ties); 0.0 if degenerate."""
    if len(xs) != len(ys) or len(xs) < 2:
        return 0.0
    return _corr(_ranks(xs), _ranks(ys))


def _p_value(stat: Callable[[Sequence[float]], float], ys: Sequence[float],
             seed: int, permutations: int) -> float:
    """Two-sided permutation p: how often shuffled views look this strong."""
    observed = abs(stat(ys))
    rng = random.Random(seed)
    pool = list(ys)
    hits = 0
    for _ in range(permutations):
        rng.shuffle(pool)
        if abs(stat(pool)) >= observed - 1e-12:
            hits += 1
    return (hits + 1) / (permutations + 1)


def _fmt_views(v: float) -> str:
    v = float(v)
    if v >= 10000:
        return f"{v / 1000:.0f}K"
    if v >= 1000:
        return f"{v / 1000:.1f}K"
    return f"{v:.0f}" if v == int(v) else f"{v:.1f}"


def _times(hi: float, lo: float) -> str:
    """"5x", "1.4x" -- how many times more, with +1 so zero views compare."""
    ratio = (hi + 1) / (lo + 1)
    return f"{ratio:.0f}x" if ratio >= 3 else f"{ratio:.1f}x"


def _judge(key: str, label: str, xs: List[float], ys: List[float],
           seed: int, permutations: int) -> Optional[Dict]:
    n = len(xs)
    binary = set(xs) <= {0.0, 1.0}
    if binary:
        hi = [y for x, y in zip(xs, ys) if x == 1.0]
        lo = [y for x, y in zip(xs, ys) if x == 0.0]
        if len(hi) < 2 or len(lo) < 2:
            return None
    else:
        cut = statistics.median(xs)
        hi = [y for x, y in zip(xs, ys) if x > cut]
        lo = [y for x, y in zip(xs, ys) if x <= cut]
        if len(hi) < 2 or len(lo) < 2:
            return None
    rx = _ranks(xs)
    rho = _corr(rx, _ranks(ys))
    p = _p_value(lambda perm: _corr(rx, _ranks(perm)), ys, seed, permutations)
    med_hi, med_lo = statistics.median(hi), statistics.median(lo)
    better = rho > 0
    verdict = "real" if p < REAL_P else ("hint" if p < HINT_P else "none")

    if binary:
        what = (f"Clips with {label} got a median of {_fmt_views(med_hi)} views; "
                f"clips without got {_fmt_views(med_lo)}")
    else:
        what = (f"Clips higher on {label} got a median of {_fmt_views(med_hi)} views; "
                f"lower ones got {_fmt_views(med_lo)}")
    if verdict == "none":
        text = f"No clear link between {label} and views yet."
    else:
        big, small = (med_hi, med_lo) if better else (med_lo, med_hi)
        text = f"{what} ({_times(big, small)} {'more' if better else 'fewer'})."
    return {
        "key": key, "label": label, "text": text, "verdict": verdict,
        "rho": round(rho, 3), "p": round(p, 4), "n": n,
        "groups": [len(hi), len(lo)],
        "median_high": med_hi, "median_low": med_lo,
    }


def analyse(clips: Sequence[Dict], now: Optional[datetime] = None,
            *, permutations: Optional[int] = None) -> Dict:
    """Everything the channel's numbers say, ready to show and to rank with.

    Returns {"clips": judged count, "waiting": viewed-but-too-young count,
    "median_views", "findings": [finding dicts sorted by p then |rho|],
    "findings_text": [plain-language strings, same order],
    "ranking": the "score" finding or None, "tuning": {weight: multiplier}}.
    Below MIN_CLIPS judged clips, findings/tuning are empty — saying "not
    enough data yet" is the correct answer, not a caveat.
    """
    perms = PERMUTATIONS if permutations is None else max(10, int(permutations))
    rows = judged(clips, now)
    all_views = [views(c) for c in rows]
    out: Dict = {
        "clips": len(rows),
        "waiting": sum(1 for c in (clips or []) if views(c) is not None) - len(rows),
        "median_views": statistics.median(all_views) if all_views else None,
        "findings": [],
        "findings_text": [],
        "ranking": None,
        "tuning": {},
    }
    if len(rows) < MIN_CLIPS:
        return out

    for n_feat, (key, label, read, weight) in enumerate(FEATURES):
        pairs = [(read(c), views(c)) for c in rows]
        pairs = [(x, y) for x, y in pairs if x is not None]
        if len(pairs) < MIN_CLIPS:
            continue
        xs = [float(x) for x, _ in pairs]
        ys = [float(y) for _, y in pairs]
        if len(set(xs)) < 2:
            continue
        finding = _judge(key, label, xs, ys, seed=1000 + n_feat, permutations=perms)
        if finding is None:
            continue
        finding["weight"] = weight
        out["findings"].append(finding)
        if key == "score":
            out["ranking"] = finding

    out["findings"].sort(key=lambda f: (f["p"], -abs(f["rho"])))
    out["findings_text"] = [f["text"] for f in out["findings"]]
    out["tuning"] = tuning(out["findings"], len(rows))
    return out


def tuning(findings: Sequence[Dict], n: int) -> Dict[str, float]:
    """Weight multipliers from findings: 1.0 is unchanged.

    Only a measured signal with a "real" finding moves, only once there are
    >= TUNE_MIN_CLIPS clips, and by rho shrunk toward 0 by n/(n+PRIOR_CLIPS),
    capped at +/-TUNE_MAX. Multipliers therefore stay within [0.6, 1.4]:
    always positive, so a base weight's sign can never flip.
    """
    if n < TUNE_MIN_CLIPS:
        return {}
    believe = n / (n + PRIOR_CLIPS)
    out: Dict[str, float] = {}
    for f in findings or []:
        weight = f.get("weight")
        if not weight or f.get("verdict") != "real":
            continue
        shift = max(-TUNE_MAX, min(TUNE_MAX, f.get("rho", 0.0) * believe))
        if abs(shift) >= 0.05:
            out[weight] = round(1.0 + shift, 3)
    return out


def suggested_weights(base_weights: Dict[str, float], findings: Sequence[Dict],
                      n: int) -> Dict[str, float]:
    """Apply tuning() multipliers to a base weight dict, sign-preservingly.

    Each adjusted weight is base * multiplier with the multiplier clamped to
    [1-TUNE_MAX, 1+TUNE_MAX] and the result clamped to the same relative
    band, so no weight crosses zero (unless it already was zero) and no
    weight moves by more than TUNE_MAX relative — however strong or weird
    the evidence looks. Weights not in tuning() pass through unchanged.
    """
    tune = tuning(findings, n)
    out: Dict[str, float] = {}
    for name, base in (base_weights or {}).items():
        b = _num(base)
        if b is None:
            continue
        mult = tune.get(name, 1.0)
        mult = max(1.0 - TUNE_MAX, min(1.0 + TUNE_MAX, mult))
        adjusted = b * mult
        if b > 0:
            adjusted = max(b * (1.0 - TUNE_MAX), min(b * (1.0 + TUNE_MAX), adjusted))
            adjusted = max(0.0, adjusted)
        elif b < 0:  # preserve (negative) sign too; never flip through zero
            adjusted = min(b * (1.0 - TUNE_MAX), max(b * (1.0 + TUNE_MAX), adjusted))
        out[name] = round(adjusted, 6)
    return out


def describe_tuning(tune: Dict[str, float]) -> str:
    """One line for a run's log."""
    names = {"audio_spike": "loudness", "keyword": "reaction words", "motion": "motion",
             "silence_to_peak": "build-up", "chat_velocity": "chat"}
    return ", ".join(f"{names.get(k, k)} x{v:.2f}" for k, v in sorted((tune or {}).items()))
