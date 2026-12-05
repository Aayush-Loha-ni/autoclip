"""Self-tests for youtube_stats_draft + performance_draft (stdlib only).

Run:  python -m unittest test_drafts -v      (from this directory)
HTTP is mocked (unittest.mock); performance uses synthetic dicts.
"""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from backend.services import youtube_performance as perf
from backend.services import youtube_stats as yt

NOW = datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)


def fake_api(payloads_by_id):
    """http_get double: answers videos.list from a {id: statistics} mapping."""
    def _get(url, params, headers, timeout):
        assert url.endswith("/videos"), url
        assert params["part"] == "statistics"
        assert headers["Authorization"] == "Bearer tok-123"
        assert len(params["id"].split(",")) <= 50
        items = [{"id": vid, "statistics": payloads_by_id[vid]}
                 for vid in params["id"].split(",") if vid in payloads_by_id]
        return {"items": items}
    return _get


class TestFetchStatistics(unittest.TestCase):
    def test_chunks_at_50_and_parses_counts(self):
        ids = [f"v{i:03d}" for i in range(120)]
        payload = {i: {"viewCount": "1000", "likeCount": "12", "commentCount": "3"} for i in ids}
        http_get = Mock(side_effect=fake_api(payload))
        token = Mock(return_value="tok-123")
        out = yt.fetch_statistics(ids, token, http_get=http_get, now=NOW)
        self.assertEqual(len(out), 120)
        self.assertEqual([len(c.args[1]["id"].split(",")) for c in http_get.call_args_list],
                         [50, 50, 20])
        self.assertEqual(out["v000"], {"views": 1000, "likes": 12, "comments": 3,
                                       "fetched_at": "2026-06-10T12:00:00+00:00"})
        self.assertEqual(token.call_count, 3)  # once per chunk

    def test_missing_counts_default_zero_and_unknown_ids_absent(self):
        http_get = fake_api({"a": {"viewCount": "7"}})  # no like/comment counts
        out = yt.fetch_statistics(["a", "gone"], "tok-123",  # plain str token also works
                                  http_get=http_get, now=NOW)
        self.assertEqual(out, {"a": {"views": 7, "likes": 0, "comments": 0,
                                     "fetched_at": "2026-06-10T12:00:00+00:00"}})

    def test_failure_safe_per_chunk(self):
        ids = [f"v{i}" for i in range(60)]  # chunks: 50, 10
        good = fake_api({i: {"viewCount": "5", "likeCount": "1", "commentCount": "0"} for i in ids})
        calls = {"n": 0}

        def flaky(url, params, headers, timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("HTTP 500")
            return good(url, params, headers, timeout)

        out = yt.fetch_statistics(ids, lambda: "tok-123", http_get=flaky, now=NOW)
        self.assertEqual(sorted(out), sorted(ids[50:]))  # second chunk survived

    def test_empty_input_never_calls_http(self):
        http_get = Mock()
        self.assertEqual(yt.fetch_statistics([], lambda: "t", http_get=http_get), {})
        http_get.assert_not_called()

    def test_retention_expiry_30_days(self):
        fresh = {"fetched_at": (NOW - timedelta(days=29)).isoformat()}
        stale = {"fetched_at": (NOW - timedelta(days=31)).isoformat()}
        self.assertFalse(yt.is_expired(fresh, now=NOW))
        self.assertTrue(yt.is_expired(stale, now=NOW))
        self.assertTrue(yt.is_expired({"fetched_at": ""}, now=NOW))


def _stats(*vids):
    return {v: {"views": 100, "likes": 5, "comments": 1,
                "fetched_at": "2026-06-09T00:00:00+00:00"} for v in vids}


class TestAttachStats(unittest.TestCase):
    def test_stored_video_id_wins_no_listing_needed(self):
        clips = [{"title": "Anything", "video_id": "abc"}]
        out = yt.attach_stats(clips, _stats("abc"))
        self.assertEqual(out[0]["performance"]["matched"], "upload")
        self.assertEqual(out[0]["performance"]["views"], 100)
        self.assertEqual(out[0]["stats"], out[0]["performance"])
        self.assertNotIn("performance", clips[0])  # input untouched

    def test_title_fallback_within_tolerance(self):
        clips = [{"title": "My Clip! #shorts", "published_at": "2026-06-01T10:00:00Z"}]
        videos = [{"video_id": "xyz", "title": "my clip",
                   "published_at": "2026-06-01T18:00:00Z"}]
        out = yt.attach_stats(clips, _stats("xyz"), videos=videos)
        self.assertEqual(out[0]["performance"]["matched"], "title")
        self.assertEqual(out[0]["performance"]["video_id"], "xyz")
        self.assertEqual(out[0]["performance"]["published_at"], "2026-06-01T18:00:00Z")

    def test_title_match_outside_tolerance_rejected(self):
        clips = [{"title": "My Clip", "published_at": "2026-06-01T10:00:00Z"}]
        videos = [{"video_id": "old", "title": "my clip",
                   "published_at": "2026-05-20T10:00:00Z"}]  # 12 days away
        out = yt.attach_stats(clips, _stats("old"), videos=videos)
        self.assertNotIn("performance", out[0])

    def test_one_video_never_handed_to_two_clips(self):
        clips = [{"title": "Same", "published_at": "2026-06-01T10:00:00Z"},
                 {"title": "Same", "published_at": "2026-06-01T11:00:00Z"}]
        videos = [{"video_id": "one", "title": "same", "published_at": "2026-06-01T10:30:00Z"}]
        out = yt.attach_stats(clips, _stats("one"), videos=videos)
        matched = [c["performance"]["video_id"] for c in out if "performance" in c]
        self.assertEqual(matched, ["one"])


def make_clips(n=20, hook_corr=True, age_days=3):
    """Synthetic clips: views rise monotonically with hook_score (+ noise-free)."""
    clips = []
    for i in range(n):
        hook = float(i) if hook_corr else float(n - i)
        spike = float(10 * i) if hook_corr else float(10 * (n - i))
        clips.append({
            "score": 50.0 + (i if hook_corr else n - i),
            "hook_score": hook,
            "signals": {"audio_spike": spike, "motion": 1.0},
            "performance": {
                "views": 100 * (i + 1),
                "published_at": (NOW - timedelta(days=age_days)).isoformat(),
            },
        })
    return clips


class TestPerformance(unittest.TestCase):
    def test_spearman_known_values(self):
        self.assertAlmostEqual(perf.spearman([1, 2, 3], [10, 20, 30]), 1.0)
        self.assertAlmostEqual(perf.spearman([1, 2, 3], [30, 20, 10]), -1.0)
        self.assertAlmostEqual(perf.spearman([1, 1, 2], [5, 5, 9]), 1.0)  # ties share ranks
        self.assertEqual(perf.spearman([1], [1]), 0.0)

    def test_known_correlation_found_and_tuning_bounded(self):
        res = perf.analyse(make_clips(), now=NOW, permutations=500)
        self.assertEqual(res["clips"], 20)
        by_key = {f["key"]: f for f in res["findings"]}
        self.assertEqual(by_key["hook"]["verdict"], "real")
        self.assertGreater(by_key["hook"]["rho"], 0.9)
        self.assertLess(by_key["hook"]["p"], 0.05)
        self.assertIn(by_key["hook"]["text"], res["findings_text"])
        # energy (signals.audio_spike) is perfectly correlated too -> tunes.
        self.assertIn("audio_spike", res["tuning"])
        mult = res["tuning"]["audio_spike"]
        self.assertTrue(1.0 < mult <= 1.4)  # shrunk, capped, sign preserved
        adj = perf.suggested_weights({"audio_spike": 2.0, "motion": 1.0},
                                     res["findings"], res["clips"])
        self.assertTrue(2.0 < adj["audio_spike"] <= 2.8)
        self.assertEqual(adj["motion"], 1.0)

    def test_negative_correlation_tuning_never_flips_sign(self):
        res = perf.analyse(make_clips(hook_corr=False), now=NOW, permutations=500)
        self.assertIn("audio_spike", res["tuning"])
        self.assertTrue(0.6 <= res["tuning"]["audio_spike"] < 1.0)
        adj = perf.suggested_weights({"audio_spike": 2.0}, res["findings"], res["clips"])
        self.assertGreater(adj["audio_spike"], 0)  # positive stays positive
        self.assertGreaterEqual(adj["audio_spike"], 1.2)

    def test_too_young_clips_excluded(self):
        res = perf.analyse(make_clips(age_days=1), now=NOW, permutations=100)
        self.assertEqual(res["clips"], 0)
        self.assertEqual(res["findings"], [])
        self.assertEqual(res["waiting"], 20)

    def test_empty_and_insufficient_data(self):
        empty = perf.analyse([], now=NOW)
        self.assertEqual(empty["clips"], 0)
        self.assertEqual(empty["findings"], [])
        self.assertEqual(empty["tuning"], {})
        few = perf.analyse(make_clips(n=5), now=NOW, permutations=100)
        self.assertEqual(few["findings"], [])  # < MIN_CLIPS: conclude nothing
        self.assertIsNone(few["ranking"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
