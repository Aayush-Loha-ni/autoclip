"""Integration test: publish_clip record shape -> stats -> performance findings.

Regression test for the quality-pass H3 finding: real records store
uploaded_at/submitted_at and nested features/audio_scorecard, which the
performance readers did not recognise, so analyse() judged zero clips.
"""
import unittest
from datetime import datetime, timedelta, timezone

from backend.services import youtube_performance as perf
from backend.services import youtube_publish_service as svc
from backend.services import youtube_stats as ystats

# Real-now-relative so "future scheduled" fixtures stay in the future
# whenever the suite runs (a fixed date becomes a past date-bomb).
NOW = datetime.now(timezone.utc)


def make_record(i):
    views = 1000 + i * 900
    return {
        "request_id": f"req-{i}",
        "provider": "youtube",
        "project_id": "p1",
        "clip_id": f"c{i}",
        "video_id": f"vid{i}",
        "title": f"clip {i}",
        "submitted_at": (NOW - timedelta(days=3)).isoformat(),
        "uploaded_at": (NOW - timedelta(days=3)).isoformat(),
        "features": {
            "final_score": round(i / 11, 3),
            "hook_score": i * 8,
            "moment_score": i * 7,
            "duration_sec": 30,
        },
        "audio_scorecard": {"energy": i * 8, "pace": 50, "moment": i * 7},
        "performance": {"views": views},
    }


class RecordShapeTests(unittest.TestCase):
    def test_normalise_then_analyse_finds_hook_signal(self):
        records = [make_record(i) for i in range(12)]
        stats = {
            f"vid{i}": {"views": 1000 + i * 900, "likes": i * 10, "comments": i,
                        "fetched_at": NOW.isoformat()}
            for i in range(12)
        }
        attached = ystats.attach_stats(records, stats)
        normalized = [svc.normalize_record_for_performance(r) for r in attached]
        for r in normalized:
            self.assertTrue(r.get("published_at"), "published_at must be derived from uploaded_at")
        result = perf.analyse(normalized, now=NOW)
        self.assertGreaterEqual(result["clips"], 12)
        self.assertTrue(result["findings"], f"expected findings, got: {result}")
        self.assertTrue(any(f.get("key") == "hook" for f in result["findings"]),
                        f"hook finding expected: {result['findings']}")


class PublishedLinksTests(unittest.TestCase):
    def test_records_dedup_and_future_scheduled_excluded(self):
        from unittest.mock import patch

        future = (NOW + timedelta(days=1)).isoformat().replace("+00:00", "Z")
        records = [
            {"video_id": "vid1", "url": "https://www.youtube.com/watch?v=vid1",
             "shorts_url": "https://www.youtube.com/shorts/vid1", "title": "newer",
             "uploaded_at": NOW.isoformat(), "submitted_at": NOW.isoformat(),
             "status": "published", "privacy": "public", "provider": "youtube"},
            {"video_id": "vid1", "url": "https://www.youtube.com/watch?v=vid1",
             "title": "older duplicate", "submitted_at": (NOW - timedelta(days=9)).isoformat(),
             "status": "published", "provider": "youtube"},
            {"video_id": "vidFuture", "url": "https://www.youtube.com/watch?v=vidFuture",
             "title": "scheduled", "submitted_at": NOW.isoformat(),
             "status": "scheduled", "publish_at": future, "provider": "youtube"},
        ]
        with patch.object(svc, "all_records", return_value=records):
            out = svc.list_published_links()
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["links"][0]["title"], "newer")
        self.assertEqual(out["text"], "https://www.youtube.com/shorts/vid1")

    def test_fetch_channel_uploads_paginates(self):
        from backend.services import youtube_stats as ystats

        calls = []

        def fake_get(url, params, headers, timeout):
            calls.append((url, dict(params)))
            self.assertEqual(headers["Authorization"], "Bearer tok")
            if url.endswith("/channels"):
                return {"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "UU123"}}}]}
            if params.get("pageToken") == "PAGE2":
                return {"items": [{"snippet": {"title": "two", "publishedAt": "2026-01-02T00:00:00Z",
                                                 "resourceId": {"videoId": "vid2"}}}]}
            return {"items": [{"snippet": {"title": "one", "publishedAt": "2026-01-03T00:00:00Z",
                                            "resourceId": {"videoId": "vid1"}}}],
                    "nextPageToken": "PAGE2"}

        entries = ystats.fetch_channel_uploads("tok", http_get=fake_get)
        self.assertEqual([e["video_id"] for e in entries], ["vid1", "vid2"])
        self.assertEqual(entries[0]["url"], "https://www.youtube.com/watch?v=vid1")
        self.assertEqual(calls[2][1]["pageToken"], "PAGE2")

    def test_merge_channel_fills_and_adds(self):
        from unittest.mock import patch

        from backend.services import youtube_stats as ystats

        records = [{"video_id": "vid1", "url": "https://www.youtube.com/watch?v=vid1",
                    "title": "", "uploaded_at": NOW.isoformat(),
                    "status": "published", "provider": "youtube"}]
        channel = [
            {"video_id": "vid1", "title": "from channel", "published_at": NOW.isoformat(),
             "url": "https://www.youtube.com/watch?v=vid1", "shorts_url": "", "source": "channel"},
            {"video_id": "vid9", "title": "only channel", "published_at": NOW.isoformat(),
             "url": "https://www.youtube.com/watch?v=vid9", "shorts_url": "", "source": "channel"},
        ]
        with patch.object(svc, "all_records", return_value=records), \
                patch.object(ystats, "fetch_channel_uploads_with_meta", return_value=(channel, False)):
            out = svc.list_published_links(include_channel=True)
        self.assertEqual(out["count"], 2)
        by_id = {e["video_id"]: e for e in out["links"]}
        self.assertEqual(by_id["vid1"]["title"], "from channel")
        self.assertEqual(by_id["vid9"]["source"], "channel")
    def test_merge_channel_skips_future_scheduled(self):
        from unittest.mock import patch

        from backend.services import youtube_stats as ystats

        future = (NOW + timedelta(days=1)).isoformat()
        records = [{"video_id": "vidF", "url": "https://www.youtube.com/watch?v=vidF",
                    "title": "scheduled", "submitted_at": NOW.isoformat(),
                    "status": "scheduled", "publish_at": future, "provider": "youtube"}]
        channel = [{"video_id": "vidF", "title": "scheduled via channel",
                    "published_at": NOW.isoformat(),
                    "url": "https://www.youtube.com/watch?v=vidF", "shorts_url": "", "source": "channel"}]
        with patch.object(svc, "all_records", return_value=records), \
                patch.object(ystats, "fetch_channel_uploads_with_meta", return_value=(channel, False)):
            out = svc.list_published_links(include_channel=True)
        self.assertEqual(out["count"], 0)
        self.assertNotIn("vidF", out["text"])

    def test_channel_failure_degrades_to_records_with_warning(self):
        from unittest.mock import patch

        from backend.services import youtube_stats as ystats

        records = [{"video_id": "vid1", "url": "https://www.youtube.com/watch?v=vid1",
                    "title": "kept", "submitted_at": NOW.isoformat(),
                    "status": "published", "provider": "youtube"}]
        with patch.object(svc, "all_records", return_value=records), \
                patch.object(ystats, "fetch_channel_uploads_with_meta", side_effect=RuntimeError("quota!")):
            out = svc.list_published_links(include_channel=True)
        self.assertEqual(out["count"], 1)
        self.assertIn("quota!", out["warning"])

    def test_channel_uploads_skips_private_and_deleted(self):
        from backend.services import youtube_stats as ystats

        def fake_get(url, params, headers, timeout):
            if url.endswith("/channels"):
                return {"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]}
            self.assertIn("status", params["part"])
            return {"items": [
                {"snippet": {"title": "Deleted video", "publishedAt": "2026-01-01T00:00:00Z",
                             "resourceId": {"videoId": "vidDel"}},
                 "status": {"privacyStatus": "public"}},
                {"snippet": {"title": "secret", "publishedAt": "2026-01-01T00:00:00Z",
                             "resourceId": {"videoId": "vidPriv"}},
                 "status": {"privacyStatus": "private"}},
                {"snippet": {"title": "ok", "publishedAt": "2026-01-01T00:00:00Z",
                             "resourceId": {"videoId": "vidOk"}},
                 "status": {"privacyStatus": "public"}},
            ]}

        entries, truncated = ystats.fetch_channel_uploads_with_meta("tok", http_get=fake_get)
        self.assertEqual([e["video_id"] for e in entries], ["vidOk"])
        self.assertFalse(truncated)

    def test_channel_uploads_truncated_flag(self):
        from backend.services import youtube_stats as ystats

        def fake_get(url, params, headers, timeout):
            if url.endswith("/channels"):
                return {"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]}
            return {"items": [{"snippet": {"title": "x", "publishedAt": "2026-01-01T00:00:00Z",
                                            "resourceId": {"videoId": "vidX"}},
                               "status": {"privacyStatus": "public"}}],
                    "nextPageToken": "MORE"}

        entries, truncated = ystats.fetch_channel_uploads_with_meta("tok", http_get=fake_get, max_pages=1)
        self.assertEqual(len(entries), 1)
        self.assertTrue(truncated)


class ParsePublishAtZoneTests(unittest.TestCase):
    def test_bogus_zone_raises_when_tz_database_present(self):
        from unittest.mock import patch

        import zoneinfo

        with patch.object(svc, "available_timezones", lambda: {"America/New_York"}), \
                patch.object(zoneinfo, "available_timezones", lambda: {"America/New_York"}):
            with self.assertRaises(ValueError):
                svc._parse_publish_at("2099-01-01T00:00:00", "Bogus/Zone")

    def test_bogus_zone_falls_back_to_local_when_no_tz_database(self):
        from unittest.mock import patch

        import zoneinfo

        local = datetime.now().astimezone().tzinfo
        with patch.object(svc, "available_timezones", lambda: set()), \
                patch.object(zoneinfo, "available_timezones", lambda: set()):
            parsed = svc._parse_publish_at("2099-01-01T00:00:00", "Bogus/Zone")
        self.assertEqual(parsed.utcoffset(), datetime.now(local).utcoffset())

    def test_gmt_offset_zones_use_posix_inverted_fixed_offset(self):
        # Fixed-offset GMT names resolve without any tz database (round-4
        # parity with the gateway publishers): POSIX sign inversion.
        cases = {
            "Etc/GMT+5": timedelta(hours=-5),
            "GMT-5": timedelta(hours=5),
            "Etc/GMT0": timedelta(0),
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                parsed = svc._parse_publish_at("2099-01-01T00:00:00", name)
                self.assertEqual(parsed.utcoffset(), expected)

    def test_gmt_offset_at_or_beyond_24h_raises(self):
        for name in ("GMT+24", "Etc/GMT-99"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    svc._parse_publish_at("2099-01-01T00:00:00", name)

    def test_traversal_zone_keys_rejected(self):
        for name in ("../escape", "/etc/passwd"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    svc._parse_publish_at("2099-01-01T00:00:00", name)

    def test_valid_zone_works_when_tz_database_present(self):
        # Skip-if-absent: on a tzdata-less interpreter ZoneInfo cannot
        # resolve the (valid) zone, so this case only runs with a real DB.
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            expected = ZoneInfo("America/New_York")
        except ZoneInfoNotFoundError:
            self.skipTest("no tz database in this test environment")
        parsed = svc._parse_publish_at("2099-01-01T00:00:00", "America/New_York")
        want = datetime(2099, 1, 1, tzinfo=expected).utcoffset()
        self.assertEqual(parsed.utcoffset(), want)


if __name__ == "__main__":
    unittest.main()
