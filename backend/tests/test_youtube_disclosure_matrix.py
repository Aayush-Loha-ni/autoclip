"""Mocked publish_clip disclosure matrix (direct YouTube + gateways).

Covers: auto AI-narration disclosure, explicit True on a studio variant,
explicit False must not suppress a narrated export, and the >60s Shorts
claim warning keying off youtube_shorts variants. No network/ffmpeg:
export_clip, load_clip_meta, build_metadata and upload_file are mocked.
"""
from backend.services import publish_export as pe
from backend.services.studio import publishing as studio_pub
from backend.services import upload_post_publisher as up
from backend.services import youtube_publisher as core
from backend.services import youtube_publish_service as svc
from backend.services import zernio_publisher as zernio

CLAIM_WARNING_FRAGMENT = "longer than 60s"


def _run_youtube(monkeypatch, tmp_path, *, narration_applied=False,
                 duration_sec=30, preset="shorts", contains=None,
                 variant_duration=None, synthetic_verified=None):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"x" * 16)
    clip = {
        "generated_title": "Hello title",
        "duration_sec": 30,
        "post": {"title": "Hello title", "description": "desc", "tags": []},
    }
    written, upload_kwargs, build_kwargs = [], {}, {}

    def fake_upload(data_dir, path, title, description, tags, **kw):
        upload_kwargs.update(kw)
        synthetic = bool(kw.get("contains_synthetic_media"))
        return {
            "video_id": "VID1",
            "url": "https://www.youtube.com/watch?v=VID1",
            "shorts_url": "https://www.youtube.com/shorts/VID1",
            "privacy": kw.get("privacy", "public"),
            "publish_at": "",
            "uploaded_at": "2026-01-01T00:00:00+00:00",
            "kept_private": False,
            "channel_title": "Chan",
            "contains_synthetic_media": synthetic,
            "synthetic_media_verified": synthetic if synthetic_verified is None else synthetic_verified,
        }

    def fake_build_metadata(**kw):
        build_kwargs.update(kw)
        return {"status": {}}

    monkeypatch.setattr(svc, "is_connected", lambda: True)
    monkeypatch.setattr(svc, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(svc, "_write_record", lambda pid, rec: written.append(rec))
    monkeypatch.setattr(core, "build_metadata", fake_build_metadata)
    monkeypatch.setattr(core, "upload_file", fake_upload)
    monkeypatch.setattr(pe, "load_clip_meta", lambda pid, cid: dict(clip))

    is_variant = variant_duration is not None
    if is_variant:
        variant = {
            "video_path": str(video),
            "strategy_id": "youtube_shorts",
            "warnings": [],
            "duration_sec": variant_duration,
            "post": {},
        }
        monkeypatch.setattr(studio_pub, "output_variant_meta",
                            lambda pid, vid: variant)

        def forbidden_export(_req):
            raise AssertionError("variant publish must not re-export")

        monkeypatch.setattr(pe, "export_clip", forbidden_export)
    else:
        monkeypatch.setattr(pe, "export_clip", lambda req: {
            "ok": True, "path": str(video), "preset": preset, "warnings": [],
            "narration_applied": narration_applied, "duration_sec": duration_sec,
        })

    req = svc.YoutubePublishRequest(
        project_id="p1", clip_id="c1", title="Hello title", description="desc",
        narration=False, preset=preset, contains_synthetic_media=contains,
        output_variant_id="var1" if is_variant else None,
    )
    result = svc.publish_clip(req)
    assert len(written) == 1
    return result, written[0], upload_kwargs, build_kwargs


def test_auto_narrated_export_discloses(monkeypatch, tmp_path):
    result, record, upload_kwargs, build_kwargs = _run_youtube(
        monkeypatch, tmp_path, narration_applied=True)
    assert upload_kwargs["contains_synthetic_media"] is True
    assert record["contains_synthetic_media"] is True
    assert record["synthetic_media_verified"] is True
    assert result["contains_synthetic_media"] is True
    # Pre-validation must not pass the (validation-irrelevant) flag.
    assert "contains_synthetic_media" not in build_kwargs


def test_explicit_true_variant_discloses(monkeypatch, tmp_path):
    _result, record, upload_kwargs, _build = _run_youtube(
        monkeypatch, tmp_path, contains=True, variant_duration=30)
    assert upload_kwargs["contains_synthetic_media"] is True
    assert record["contains_synthetic_media"] is True


def test_explicit_false_does_not_suppress_narrated_export(monkeypatch, tmp_path):
    _result, record, upload_kwargs, _build = _run_youtube(
        monkeypatch, tmp_path, narration_applied=True, contains=False)
    assert upload_kwargs["contains_synthetic_media"] is True
    assert record["contains_synthetic_media"] is True


def test_clean_export_without_explicit_flag_does_not_disclose(monkeypatch, tmp_path):
    _result, record, upload_kwargs, _build = _run_youtube(
        monkeypatch, tmp_path, narration_applied=False, contains=None)
    assert upload_kwargs["contains_synthetic_media"] is False
    assert record["contains_synthetic_media"] is False
    assert record["synthetic_media_verified"] is False


def test_unverified_synthetic_disclosure_warns_in_export_warnings(monkeypatch, tmp_path):
    result, record, _kw, _build = _run_youtube(
        monkeypatch, tmp_path, narration_applied=True, synthetic_verified=False)
    assert record["synthetic_media_verified"] is False
    assert any("could not be verified" in w and '"Altered content"' in w
               and "YouTube Studio" in w for w in result["export_warnings"])
    # Persisted on the record too (L2).
    assert any("could not be verified" in w for w in record["export_warnings"])


def test_verified_synthetic_disclosure_has_no_unverified_warning(monkeypatch, tmp_path):
    result, record, _kw, _build = _run_youtube(
        monkeypatch, tmp_path, narration_applied=True, synthetic_verified=True)
    assert not any("could not be verified" in w for w in result["export_warnings"])
    assert record["export_warnings"] == result["export_warnings"]


def test_variant_90s_youtube_shorts_warns(monkeypatch, tmp_path):
    result, _record, _kw, _build = _run_youtube(
        monkeypatch, tmp_path, variant_duration=90)
    assert any(CLAIM_WARNING_FRAGMENT in w for w in result["export_warnings"])


def test_fresh_30s_shorts_has_no_claim_warning(monkeypatch, tmp_path):
    result, _record, _kw, _build = _run_youtube(
        monkeypatch, tmp_path, duration_sec=30, preset="shorts")
    assert not any(CLAIM_WARNING_FRAGMENT in w for w in result["export_warnings"])


def test_fresh_90s_shorts_still_warns(monkeypatch, tmp_path):
    result, _record, _kw, _build = _run_youtube(
        monkeypatch, tmp_path, duration_sec=90, preset="shorts")
    assert any(CLAIM_WARNING_FRAGMENT in w for w in result["export_warnings"])


class _Resp:
    status_code = 200
    text = "{}"

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _mock_gateway_export(monkeypatch, tmp_path, *, narration_applied,
                         duration_sec=30, preset="shorts"):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"x" * 16)
    monkeypatch.setattr(pe, "load_clip_meta", lambda pid, cid: {"post": {}})
    monkeypatch.setattr(pe, "export_clip", lambda req: {
        "ok": True, "path": str(video), "preset": preset, "warnings": [],
        "narration_applied": narration_applied, "duration_sec": duration_sec,
    })
    return video


def test_upload_post_gateway_youtube_narrated_records_and_warns(monkeypatch, tmp_path):
    _mock_gateway_export(monkeypatch, tmp_path, narration_applied=True)
    written = []
    monkeypatch.setattr(up, "_write_record", lambda pid, rec: written.append(rec))

    class Session:
        def post(self, *args, **kw):
            return _Resp({"request_id": "r1", "job_id": "j1", "success": True})

    result = up.publish_clip(
        up.PublishRequest(project_id="p1", clip_id="c1", platforms=["youtube"],
                          user="prof", title="Hello", description="desc",
                          contains_synthetic_media=False),
        config=up.UploadPostConfig(api_key="k", user="prof"), session=Session())
    # Explicit False must not suppress a narrated export here either.
    assert written[0]["contains_synthetic_media"] is True
    assert result["contains_synthetic_media"] is True
    assert any("Altered-content" in w and "YouTube Studio" in w
               for w in result["export_warnings"])
    assert any("Altered-content" in w for w in result["warnings"])
    # Final warning list is persisted on the Upload-Post record (L2).
    assert any("Altered-content" in w for w in written[0]["export_warnings"])


def test_zernio_gateway_youtube_narrated_records_and_warns(monkeypatch, tmp_path):
    _mock_gateway_export(monkeypatch, tmp_path, narration_applied=True)
    written = []
    monkeypatch.setattr(zernio, "_write_record", lambda pid, rec: written.append(rec))
    monkeypatch.setattr(zernio, "_upload_presigned_video",
                        lambda http, cfg, path: "https://cdn.example/v.mp4")

    class Session:
        def get(self, *args, **kw):
            return _Resp({"accounts": [{"_id": "acc1", "platform": "youtube",
                                         "displayName": "Chan", "status": "active"}]})

        def post(self, *args, **kw):
            return _Resp({"post": {"_id": "post1", "status": "published"}})

    result = zernio.publish_clip(
        zernio.ZernioPublishRequest(project_id="p1", clip_id="c1",
                                    platforms=["youtube"], title="Hello",
                                    description="desc", visibility="public"),
        config=zernio.ZernioConfig(api_key="k"), session=Session())
    assert written[0]["contains_synthetic_media"] is True
    assert result["contains_synthetic_media"] is True
    assert "Altered-content" in result["warning"]
    assert any("Altered-content" in w for w in result["warnings"])
    # Zernio result carries export_warnings like Upload-Post (M7), and the
    # final list is persisted on the record (L2).
    assert any("Altered-content" in w for w in result["export_warnings"])
    assert any("Altered-content" in w for w in written[0]["export_warnings"])


def test_upload_post_gateway_shorts_over_60s_warns(monkeypatch, tmp_path):
    _mock_gateway_export(monkeypatch, tmp_path, narration_applied=False, duration_sec=90)
    monkeypatch.setattr(up, "_write_record", lambda pid, rec: None)

    class Session:
        def post(self, *args, **kw):
            return _Resp({"request_id": "r1", "job_id": "j1", "success": True})

    result = up.publish_clip(
        up.PublishRequest(project_id="p1", clip_id="c1", platforms=["youtube"],
                          user="prof", title="Hello", description="desc"),
        config=up.UploadPostConfig(api_key="k", user="prof"), session=Session())
    assert any(CLAIM_WARNING_FRAGMENT in w for w in result["export_warnings"])


def test_upload_post_gateway_douyin_over_60s_no_claim_warning(monkeypatch, tmp_path):
    _mock_gateway_export(monkeypatch, tmp_path, narration_applied=False,
                         duration_sec=90, preset="douyin")
    monkeypatch.setattr(up, "_write_record", lambda pid, rec: None)

    class Session:
        def post(self, *args, **kw):
            return _Resp({"request_id": "r1", "job_id": "j1", "success": True})

    result = up.publish_clip(
        up.PublishRequest(project_id="p1", clip_id="c1",
                          platforms=["youtube", "tiktok"],
                          user="prof", title="Hello", description="desc"),
        config=up.UploadPostConfig(api_key="k", user="prof"), session=Session())
    assert not any(CLAIM_WARNING_FRAGMENT in w for w in result["export_warnings"])


def test_zernio_gateway_shorts_over_60s_warns(monkeypatch, tmp_path):
    _mock_gateway_export(monkeypatch, tmp_path, narration_applied=False, duration_sec=90)
    monkeypatch.setattr(zernio, "_write_record", lambda pid, rec: None)
    monkeypatch.setattr(zernio, "_upload_presigned_video",
                        lambda http, cfg, path: "https://cdn.example/v.mp4")

    class Session:
        def get(self, *args, **kw):
            return _Resp({"accounts": [{"_id": "acc1", "platform": "youtube",
                                          "displayName": "Chan", "status": "active"}]})

        def post(self, *args, **kw):
            return _Resp({"post": {"_id": "post1", "status": "published"}})

    result = zernio.publish_clip(
        zernio.ZernioPublishRequest(project_id="p1", clip_id="c1",
                                    platforms=["youtube"], title="Hello",
                                    description="desc", visibility="public"),
        config=zernio.ZernioConfig(api_key="k"), session=Session())
    assert any(CLAIM_WARNING_FRAGMENT in w for w in result["export_warnings"])


def _mock_gateway_variant(monkeypatch, tmp_path, *, strategy_id, duration_sec):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"x" * 16)
    variant = {
        "video_path": str(video),
        "strategy_id": strategy_id,
        "warnings": [],
        "duration_sec": duration_sec,
        "post": {"title": "Hello", "description": "desc", "tags": []},
    }
    monkeypatch.setattr(studio_pub, "output_variant_meta",
                        lambda pid, vid: variant)
    def forbidden_export(_req):
        raise AssertionError("variant publish must not re-export")

    monkeypatch.setattr(pe, "export_clip", forbidden_export)
    return video


def test_upload_post_gateway_variant_douyin_requested_shorts_over_60s_no_warning(monkeypatch, tmp_path):
    _mock_gateway_variant(monkeypatch, tmp_path, strategy_id="douyin", duration_sec=90)
    monkeypatch.setattr(up, "_write_record", lambda pid, rec: None)

    class Session:
        def post(self, *args, **kw):
            return _Resp({"request_id": "r1", "job_id": "j1", "success": True})

    result = up.publish_clip(
        up.PublishRequest(project_id="p1", clip_id="c1", platforms=["youtube"],
                          user="prof", title="Hello", description="desc",
                          preset="shorts", output_variant_id="v1"),
        config=up.UploadPostConfig(api_key="k", user="prof"), session=Session())
    assert not any(CLAIM_WARNING_FRAGMENT in w for w in result["export_warnings"])


def test_upload_post_gateway_variant_youtube_shorts_90s_warns(monkeypatch, tmp_path):
    _mock_gateway_variant(monkeypatch, tmp_path, strategy_id="youtube_shorts", duration_sec=90)
    monkeypatch.setattr(up, "_write_record", lambda pid, rec: None)

    class Session:
        def post(self, *args, **kw):
            return _Resp({"request_id": "r1", "job_id": "j1", "success": True})

    result = up.publish_clip(
        up.PublishRequest(project_id="p1", clip_id="c1", platforms=["youtube"],
                          user="prof", title="Hello", description="desc",
                          preset="douyin", output_variant_id="v1"),
        config=up.UploadPostConfig(api_key="k", user="prof"), session=Session())
    assert any(CLAIM_WARNING_FRAGMENT in w for w in result["export_warnings"])


def test_zernio_gateway_variant_douyin_requested_shorts_over_60s_no_warning(monkeypatch, tmp_path):
    _mock_gateway_variant(monkeypatch, tmp_path, strategy_id="douyin", duration_sec=90)
    monkeypatch.setattr(zernio, "_write_record", lambda pid, rec: None)
    monkeypatch.setattr(zernio, "_upload_presigned_video",
                        lambda http, cfg, path: "https://cdn.example/v.mp4")

    class Session:
        def get(self, *args, **kw):
            return _Resp({"accounts": [{"_id": "acc1", "platform": "youtube",
                                          "displayName": "Chan", "status": "active"}]})

        def post(self, *args, **kw):
            return _Resp({"post": {"_id": "post1", "status": "published"}})

    result = zernio.publish_clip(
        zernio.ZernioPublishRequest(project_id="p1", clip_id="c1",
                                    platforms=["youtube"], title="Hello",
                                    description="desc", visibility="public",
                                    preset="shorts", output_variant_id="v1"),
        config=zernio.ZernioConfig(api_key="k"), session=Session())
    assert not any(CLAIM_WARNING_FRAGMENT in w for w in result["export_warnings"])


def test_zernio_gateway_variant_youtube_shorts_90s_warns(monkeypatch, tmp_path):
    _mock_gateway_variant(monkeypatch, tmp_path, strategy_id="youtube_shorts", duration_sec=90)
    monkeypatch.setattr(zernio, "_write_record", lambda pid, rec: None)
    monkeypatch.setattr(zernio, "_upload_presigned_video",
                        lambda http, cfg, path: "https://cdn.example/v.mp4")

    class Session:
        def get(self, *args, **kw):
            return _Resp({"accounts": [{"_id": "acc1", "platform": "youtube",
                                          "displayName": "Chan", "status": "active"}]})

        def post(self, *args, **kw):
            return _Resp({"post": {"_id": "post1", "status": "published"}})

    result = zernio.publish_clip(
        zernio.ZernioPublishRequest(project_id="p1", clip_id="c1",
                                    platforms=["youtube"], title="Hello",
                                    description="desc", visibility="public",
                                    preset="douyin", output_variant_id="v1"),
        config=zernio.ZernioConfig(api_key="k"), session=Session())
    assert any(CLAIM_WARNING_FRAGMENT in w for w in result["export_warnings"])


def test_youtube_publish_body_inherits_base_with_youtube_defaults():
    from backend.api.v1.publish import (
        BasePublishBody, BilibiliPublishBody, BlueskyPublishBody, PublishBody,
        YoutubePublishBody, ZernioPublishBody,
    )

    assert issubclass(YoutubePublishBody, BasePublishBody)
    body = YoutubePublishBody()
    assert body.contains_synthetic_media is None
    assert body.preset is None
    assert body.visibility == "public"
    assert body.category == "22"
    assert body.subtitles is True and body.title_card is True
    assert body.extra == {}
    flagged = YoutubePublishBody(contains_synthetic_media=True, title="t", narration=True)
    assert flagged.contains_synthetic_media is True
    assert flagged.title == "t" and flagged.narration is True
    # Disclosure is scoped to the YouTube-capable bodies only (L3): the
    # Upload-Post/Zernio gateway bodies and direct YouTube carry it;
    # the shared base (and therefore Bilibili/Bluesky) does not.
    assert PublishBody(platforms=["youtube"],
                       contains_synthetic_media=True).contains_synthetic_media is True
    assert ZernioPublishBody(platforms=["youtube"],
                             contains_synthetic_media=False).contains_synthetic_media is False
    assert "contains_synthetic_media" not in BasePublishBody.model_fields
    assert "contains_synthetic_media" not in BilibiliPublishBody.model_fields
    assert "contains_synthetic_media" not in BlueskyPublishBody.model_fields
