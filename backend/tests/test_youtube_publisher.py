# -*- coding: utf-8 -*-
"""Tests for backend.services.youtube_publisher (mocked HTTP, no network)."""
from backend.services.youtube_publisher import *  # noqa: F401,F403
from backend.services.youtube_publisher import _HALTING, _access_token, _explain, _google_error, _resume_offset  # noqa: F401
import tempfile  # noqa: E402
import unittest  # noqa: E402
from unittest import mock  # noqa: E402
from urllib.parse import parse_qs, urlparse  # noqa: E402


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None, headers=None, text=""):
        self.status_code = status_code
        self._json = json_data or {}
        self.headers = headers or {}
        self.text = text or json.dumps(self._json)

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        return self._json


def _test_config(data_dir, **over):
    values = {
        "client_id": "123.apps.googleusercontent.com",
        "client_secret": "test-secret",
        "refresh_token": "refresh-1",
        "access_token": "cached-token",
        "expires_at": time.time() + 3600,
        "channel_id": "UCtest",
        "channel_title": "Test Channel",
        "channel_handle": "@test",
    }
    values.update(over)
    return save_config(data_dir, YoutubeConfig(**values))


class ParseClientTests(unittest.TestCase):
    def test_desktop_accepted_web_rejected(self):
        desktop = json.dumps({"installed": {
            "client_id": "123.apps.googleusercontent.com", "client_secret": "s"}})
        self.assertEqual(parse_client(desktop),
                         {"id": "123.apps.googleusercontent.com", "secret": "s"})
        web = json.dumps({"web": {
            "client_id": "123.apps.googleusercontent.com", "client_secret": "s"}})
        with self.assertRaises(ValueError):
            parse_client(web)


class BuildMetadataTests(unittest.TestCase):
    def test_valid_public(self):
        meta = build_metadata("Hello", "Desc", "a, b", "public", None, False, "22")
        self.assertEqual(meta["snippet"]["tags"], ["a", "b"])
        self.assertEqual(meta["status"]["privacyStatus"], "public")
        self.assertNotIn("publishAt", meta["status"])

    def test_synthetic_media_disclosure_only_when_true(self):
        plain = build_metadata("Hello", "Desc", [], "public", None, False, "22")
        self.assertNotIn("containsSyntheticMedia", plain["status"])
        disclosed = build_metadata("Hello", "Desc", [], "public", None, False, "22",
                                   contains_synthetic_media=True)
        self.assertTrue(disclosed["status"]["containsSyntheticMedia"])

    def test_scheduled_is_private_with_utc_publish_at(self):
        when = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        meta = build_metadata("Hello", "", [], "public", when, True, "20")
        self.assertEqual(meta["status"]["privacyStatus"], "private")
        self.assertTrue(meta["status"]["publishAt"].endswith("Z"))
        self.assertTrue(meta["status"]["selfDeclaredMadeForKids"])

    def test_rejections(self):
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        soon = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        naive = (datetime.now() + timedelta(hours=1)).replace(tzinfo=None).isoformat()
        cases = [
            ("x" * 101, "", [], "public", None, False, "22"),          # title > 100
            ("Bad <title>", "", [], "public", None, False, "22"),      # angle bracket
            ("Ok", "Ã©" * 3000, [], "public", None, False, "22"),       # desc 6000 bytes
            ("Ok", "has > angle", [], "public", None, False, "22"),    # angle bracket
            ("Ok", "", ["t" * 501], "public", None, False, "22"),      # tags > 500
            ("Ok", "", ["a<b"], "public", None, False, "22"),          # tag angle bracket
            ("Ok", "", [], "bogus", None, False, "22"),                # bad privacy
            ("Ok", "", [], "public", soon, False, "22"),               # < 10 min away
            ("Ok", "", [], "public", naive, False, "22"),              # no time zone
            ("Ok", "", [], "public", "not-a-date", False, "22"),       # unreadable
            ("Ok", "", [], "public", None, False, "999"),              # bad category
        ]
        for args in cases:
            with self.subTest(args=args[:2]):
                with self.assertRaises(ValueError):
                    build_metadata(*args)
        # sanity: the scheduled case itself is accepted
        build_metadata("Ok", "", [], "public", future, False, "22")


class GoogleErrorTests(unittest.TestCase):
    def test_malformed_error_shapes_do_not_raise(self):
        cases = [
            ({"error": {"errors": ["x"], "message": "m1"}}, "", "m1"),
            ({"error": {"errors": "oops", "message": "m2"}}, "", "m2"),
            ({"error": {"errors": [{"reason": ""}], "details": [None],
                        "message": "m3"}}, "", "m3"),
            ({"error": {"details": "oops", "message": "m4"}}, "", "m4"),
            ({"error": {"errors": [{"reason": "quotaExceeded"}],
                        "details": [None, "x"], "message": "m5"}},
             "quotaExceeded", "m5"),
        ]
        for payload, reason, message in cases:
            with self.subTest(payload=payload):
                err = _google_error(_FakeResponse(400, payload))
                self.assertEqual(err["reason"], reason)
                self.assertEqual(err["message"], message)

    def test_non_string_scalars_and_dict_errors_do_not_raise(self):
        cases = [
            # non-string (container) reason -> dropped, message kept
            ({"error": {"errors": [{"reason": {"x": 1}}], "message": "m"}},
             "", "m"),
            # errors as a dict: extract its reason/message
            ({"error": {"errors": {"reason": "quotaExceeded", "message": "m"}}},
             "quotaExceeded", "m"),
            # details with non-dict entries
            ({"error": {"details": [None, "x"], "message": "m"}},
             "", "m"),
            ({"error": {"details": [{"reason": {"x": 1}}], "message": "m"}},
             "", "m"),
            # non-string message -> stringified scalar
            ({"error": {"errors": [{"reason": "x"}], "message": 123}},
             "x", "123"),
            # non-string (scalar) reason -> stringified, still hashable
            ({"error": {"errors": [{"reason": 123}], "message": "m"}},
             "123", "m"),
            ({"error": {"errors": [{"reason": ["quotaExceeded"]}], "message": "m"}},
             "", "m"),
        ]
        for payload, reason, message in cases:
            with self.subTest(payload=payload):
                resp = _FakeResponse(400, payload)
                err = _google_error(resp)
                self.assertIsInstance(err["reason"], str)
                self.assertIsInstance(err["message"], str)
                self.assertEqual(err["reason"], reason)
                self.assertEqual(err["message"], message)
                # _explain must not raise (e.g. unhashable reason in known)
                self.assertIsInstance(_explain(resp), str)
                self.assertTrue(_explain(resp))

    def test_explain_uses_dict_shaped_errors_reason(self):
        resp = _FakeResponse(403, {"error": {"errors": {
            "reason": "quotaExceeded", "message": "m"}}})
        self.assertIn("used up", _explain(resp))


class TokenRefreshTests(unittest.TestCase):
    def test_refresh_then_cached(self):
        with tempfile.TemporaryDirectory() as d:
            _test_config(d, access_token="old", expires_at=0)
            fake = _FakeResponse(200, {"access_token": "new-token", "expires_in": 3600})
            with mock.patch.object(requests, "post", return_value=fake) as mpost:
                self.assertEqual(_access_token(d), "new-token")
                self.assertEqual(mpost.call_count, 1)
                self.assertEqual(mpost.call_args.kwargs["data"]["grant_type"],
                                 "refresh_token")
                # second call is served from the stored token, no new request
                self.assertEqual(_access_token(d), "new-token")
                self.assertEqual(mpost.call_count, 1)
            self.assertEqual(load_config(d).access_token, "new-token")
            self.assertGreater(load_config(d).expires_at, time.time())


class PkceTests(unittest.TestCase):
    def test_begin_finish_and_disconnect(self):
        with tempfile.TemporaryDirectory() as d:
            save_config(d, client_id="123.apps.googleusercontent.com",
                        client_secret="test-secret")
            url = begin_connect(d, "http://localhost:8765/callback")
            qs = parse_qs(urlparse(url).query)
            self.assertEqual(qs["code_challenge_method"], ["S256"])
            self.assertTrue(qs["code_challenge"][0])
            state = qs["state"][0]

            token_resp = _FakeResponse(200, {
                "access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600,
                "scope": f"{SCOPE_UPLOAD} {SCOPE_READ}"})
            channel_resp = _FakeResponse(200, {"items": [{
                "id": "UC1", "snippet": {"title": "My Channel", "customUrl": "@mine"}}]})
            with mock.patch.object(requests, "post", return_value=token_resp) as mpost, \
                    mock.patch.object(requests, "get", return_value=channel_resp):
                self.assertIsNone(finish_connect(d, state, "code-1", ""))
                sent = mpost.call_args.kwargs["data"]
                self.assertEqual(sent["grant_type"], "authorization_code")
                self.assertTrue(sent["code_verifier"])  # PKCE verifier was used
            cfg = load_config(d)
            self.assertEqual(cfg.refresh_token, "rt-1")
            self.assertEqual(cfg.channel_title, "My Channel")
            st = status(d)
            self.assertTrue(st["connected"] and st["configured_client"])
            self.assertEqual(st["channel_handle"], "@mine")

            with mock.patch.object(requests, "post",
                                   return_value=_FakeResponse(200)) as mrevoke:
                st = disconnect(d)
            self.assertEqual(mrevoke.call_args.kwargs["data"], {"token": "rt-1"})
            self.assertFalse(st["connected"])
            self.assertTrue(st["configured_client"])  # client kept for reconnect
            self.assertEqual(load_config(d).refresh_token, "")

    def test_stale_state_and_error(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIn("stale", finish_connect(d, "nope", "code", ""))
            save_config(d, client_id="123.apps.googleusercontent.com", client_secret="s")
            url = begin_connect(d, "http://localhost/cb")
            state = parse_qs(urlparse(url).query)["state"][0]
            self.assertIn("cancelled", finish_connect(d, state, "", "access_denied"))


_VIDEO_JSON = {"id": "VID1",
               "snippet": {"channelId": "UC1", "channelTitle": "Chan"},
               "status": {"privacyStatus": "public"}}


class UploadTests(unittest.TestCase):
    def _run_upload(self, data_dir, put_effects, readback_privacy="public",
                    contains_synthetic_media=False, post_effects=None):
        _test_config(data_dir)
        clip = Path(data_dir) / "clip.mp4"
        clip.write_bytes(b"abcdefghij")  # 10 bytes, one chunk either way
        init = _FakeResponse(200, headers={"Location": "https://upload.example/s"})
        readback = _FakeResponse(200, {"items": [
            {"status": {"privacyStatus": readback_privacy}}]})
        progress = []
        post_patch = (mock.patch.object(requests, "post", side_effect=post_effects)
                      if post_effects is not None
                      else mock.patch.object(requests, "post", return_value=init))
        with post_patch as mpost, \
                mock.patch.object(requests, "put", side_effect=put_effects) as mput, \
                mock.patch.object(requests, "get", return_value=readback), \
                mock.patch.object(time, "sleep") as msleep:
            result = upload_file(
                data_dir, clip, "Title", "Desc", ["a", "b"], privacy="public",
                contains_synthetic_media=contains_synthetic_media,
                on_progress=lambda sent, total: progress.append((sent, total)))
        return result, progress, mpost, mput, msleep

    def test_init_one_chunk_done(self):
        with tempfile.TemporaryDirectory() as d:
            result, progress, mpost, mput, _ = self._run_upload(
                d, [_FakeResponse(200, _VIDEO_JSON)])
            self.assertEqual(mpost.call_args.args[0], UPLOAD_URL)
            self.assertEqual(mput.call_count, 1)
            self.assertEqual(mput.call_args.kwargs["headers"]["Content-Range"],
                             "bytes 0-9/10")
            self.assertEqual(progress, [(10, 10)])
            self.assertEqual(result["video_id"], "VID1")
            self.assertEqual(result["url"],
                             "https://www.youtube.com/watch?v=VID1")
            self.assertEqual(result["shorts_url"],
                             "https://www.youtube.com/shorts/VID1")
            self.assertFalse(result["kept_private"])
            self.assertEqual(result["privacy"], "public")

    def test_308_chunk_resume(self):
        with tempfile.TemporaryDirectory() as d:
            result, progress, _, mput, _ = self._run_upload(d, [
                _FakeResponse(308, headers={"Range": "bytes=0-3"}),
                _FakeResponse(200, _VIDEO_JSON),
            ])
            # second PUT resumes right after the range YouTube acknowledged
            second = mput.call_args_list[1]
            self.assertEqual(second.kwargs["headers"]["Content-Range"], "bytes 4-9/10")
            self.assertEqual(second.kwargs["data"], b"efghij")
            self.assertEqual(progress, [(4, 10), (10, 10)])
            self.assertEqual(result["video_id"], "VID1")

    def test_5xx_backoff_then_resume_offset(self):
        with tempfile.TemporaryDirectory() as d:
            result, _, _, mput, msleep = self._run_upload(d, [
                _FakeResponse(500, {"error": "boom"}),
                _FakeResponse(308, headers={"Range": "bytes=0-3"}),  # _resume_offset
                _FakeResponse(200, _VIDEO_JSON),
            ])
            msleep.assert_called_once_with(2)  # min(60, 2**1) backoff
            resume = mput.call_args_list[1]
            self.assertEqual(resume.kwargs["headers"]["Content-Range"], "bytes */10")
            self.assertEqual(result["video_id"], "VID1")

    def test_resume_offset_helper(self):
        with tempfile.TemporaryDirectory() as d:
            _test_config(d)
            with mock.patch.object(requests, "put",
                                   return_value=_FakeResponse(
                                       308, headers={"Range": "bytes=0-41"})):
                self.assertEqual(_resume_offset(d, "https://upload.example/s", 100), 42)
            with mock.patch.object(requests, "put", return_value=_FakeResponse(200)):
                self.assertIsNone(_resume_offset(d, "https://upload.example/s", 100))

    def test_kept_private_readback(self):
        with tempfile.TemporaryDirectory() as d:
            result, *_ = self._run_upload(d, [_FakeResponse(200, _VIDEO_JSON)],
                                          readback_privacy="private")
            self.assertTrue(result["kept_private"])
            self.assertEqual(result["privacy"], "private")

    def test_synthetic_followup_update_verified(self):
        with tempfile.TemporaryDirectory() as d:
            update_ok = _FakeResponse(200, {"id": "VID1", "status": {
                "privacyStatus": "public", "selfDeclaredMadeForKids": False,
                "containsSyntheticMedia": True}})
            result, _, _, mput, _ = self._run_upload(
                d, [_FakeResponse(200, _VIDEO_JSON), update_ok],
                contains_synthetic_media=True)
            self.assertTrue(result["contains_synthetic_media"])
            self.assertTrue(result["synthetic_media_verified"])
            # Second PUT is the videos.update re-sending the full status.
            upd = mput.call_args_list[1]
            self.assertEqual(upd.args[0], f"{API_URL}/videos")
            self.assertEqual(upd.kwargs["params"], {"part": "status"})
            body = upd.kwargs["json"]
            self.assertEqual(body["id"], "VID1")
            self.assertTrue(body["status"]["containsSyntheticMedia"])
            self.assertEqual(body["status"]["privacyStatus"], "public")
            self.assertIn("selfDeclaredMadeForKids", body["status"])

    def test_synthetic_followup_retries_5xx_then_verified(self):
        with tempfile.TemporaryDirectory() as d:
            update_ok = _FakeResponse(200, {"id": "VID1", "status": {
                "containsSyntheticMedia": True}})
            result, _, _, mput, msleep = self._run_upload(
                d, [_FakeResponse(200, _VIDEO_JSON),
                    _FakeResponse(500, {"error": "boom"}), update_ok],
                contains_synthetic_media=True)
            self.assertTrue(result["synthetic_media_verified"])
            self.assertEqual(mput.call_count, 3)
            msleep.assert_called_once()

    def test_synthetic_followup_401_force_refresh_retry_verified(self):
        with tempfile.TemporaryDirectory() as d:
            update_ok = _FakeResponse(200, {"id": "VID1", "status": {
                "containsSyntheticMedia": True}})
            init = _FakeResponse(200, headers={"Location": "https://upload.example/s"})
            token_resp = _FakeResponse(200, {"access_token": "fresh-token",
                                             "expires_in": 3600})
            result, _, mpost, mput, _ = self._run_upload(
                d, [_FakeResponse(200, _VIDEO_JSON),
                    _FakeResponse(401, {"error": {
                        "errors": [{"reason": "authError"}], "message": "expired"}}),
                    update_ok],
                contains_synthetic_media=True,
                post_effects=[init, token_resp])
            self.assertTrue(result["synthetic_media_verified"])
            self.assertEqual(mput.call_count, 3)  # chunk + 401 update + retry
            self.assertEqual(mput.call_args_list[2].kwargs["headers"]["Authorization"],
                             "Bearer fresh-token")
            self.assertEqual(mpost.call_count, 2)  # init + forced token refresh
            self.assertEqual(mpost.call_args_list[1].kwargs["data"]["grant_type"],
                             "refresh_token")

    def test_synthetic_followup_absent_field_unverified(self):
        with tempfile.TemporaryDirectory() as d:
            update_ok = _FakeResponse(200, {"id": "VID1", "status": {
                "privacyStatus": "public"}})
            result, *_ = self._run_upload(
                d, [_FakeResponse(200, _VIDEO_JSON), update_ok],
                contains_synthetic_media=True)
            self.assertTrue(result["contains_synthetic_media"])
            self.assertFalse(result["synthetic_media_verified"])

    def test_synthetic_followup_explicit_false_unverified(self):
        with tempfile.TemporaryDirectory() as d:
            update_ok = _FakeResponse(200, {"id": "VID1", "status": {
                "containsSyntheticMedia": False}})
            result, *_ = self._run_upload(
                d, [_FakeResponse(200, _VIDEO_JSON), update_ok],
                contains_synthetic_media=True)
            self.assertFalse(result["synthetic_media_verified"])

    def test_synthetic_followup_retries_request_exception_then_verified(self):
        with tempfile.TemporaryDirectory() as d:
            update_ok = _FakeResponse(200, {"id": "VID1", "status": {
                "containsSyntheticMedia": True}})
            result, _, _, mput, msleep = self._run_upload(
                d, [_FakeResponse(200, _VIDEO_JSON),
                    requests.exceptions.ConnectionError("boom"), update_ok],
                contains_synthetic_media=True)
            self.assertTrue(result["synthetic_media_verified"])
            self.assertEqual(mput.call_count, 3)
            msleep.assert_called_once_with(0.5)

    def test_synthetic_followup_malformed_json_unverified(self):
        with tempfile.TemporaryDirectory() as d:
            bad = _FakeResponse(200, {"id": "VID1"})

            def _raise():
                raise ValueError("not json")

            bad.json = _raise
            result, *_ = self._run_upload(
                d, [_FakeResponse(200, _VIDEO_JSON), bad],
                contains_synthetic_media=True)
            self.assertEqual(result["video_id"], "VID1")
            self.assertFalse(result["synthetic_media_verified"])
            # A non-dict JSON body must not crash either.
            result, *_ = self._run_upload(
                d, [_FakeResponse(200, _VIDEO_JSON),
                    _FakeResponse(200, ["not-a-dict"])],
                contains_synthetic_media=True)
            self.assertFalse(result["synthetic_media_verified"])

    def test_synthetic_followup_failure_does_not_fail_upload(self):
        with tempfile.TemporaryDirectory() as d:
            result, _, _, mput, _ = self._run_upload(
                d, [_FakeResponse(200, _VIDEO_JSON),
                    _FakeResponse(400, {"error": {"errors": [{"reason": "badRequest"}],
                                                  "message": "nope"}})],
                contains_synthetic_media=True)
            self.assertEqual(result["video_id"], "VID1")
            self.assertTrue(result["contains_synthetic_media"])
            self.assertFalse(result["synthetic_media_verified"])
            self.assertEqual(mput.call_count, 2)  # chunk + one update attempt

    def test_quota_reason_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            quota = _FakeResponse(403, {"error": {
                "errors": [{"reason": "quotaExceeded"}], "message": "quota"}})
            with self.assertRaises(UploadError) as cm:
                self._run_upload(d, [quota])
            self.assertEqual(cm.exception.reason, "quotaExceeded")
            self.assertIn("midnight Pacific", str(cm.exception))
            self.assertIn("quotaExceeded", _HALTING)


