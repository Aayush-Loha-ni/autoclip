"""Wave-1 audit regressions: job/project path traversal, atomic writes,
Upload-Post idempotency key stability, and after-accept record failures."""
import asyncio
import json
import uuid

import pytest
from fastapi import HTTPException


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    d = tmp_path / "data"
    monkeypatch.setenv("AUTOCLIP_DATA_DIR", str(d))
    monkeypatch.setenv("AUTOCLIP_APP_DIR", str(d))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{d / 'test.db'}")
    for name in ("UPLOAD_POST_API_KEY", "UPLOAD_POST_USER", "BILIBILI_COOKIE"):
        monkeypatch.delenv(name, raising=False)
    d.mkdir()
    return d


class _Resp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = ""

    def json(self):
        return self._payload


class _Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, **kw):
        self.calls.append(("POST", url, {k: v for k, v in kw.items() if k != "files"}))
        return self.responses.pop(0)


def _fake_clip(project_id="p1", clip_id="2"):
    from backend.core.path_utils import get_project_directory

    pdir = get_project_directory(project_id)
    (pdir / "metadata").mkdir(parents=True, exist_ok=True)
    (pdir / "metadata" / "clips_metadata.json").write_text(json.dumps([
        {"id": clip_id, "generated_title": "标题", "start_time": "00:00:01,000", "end_time": "00:00:20,000"}
    ], ensure_ascii=False), encoding="utf-8")
    exports = pdir / "output" / "exports"
    exports.mkdir(parents=True, exist_ok=True)
    out = exports / f"{clip_id}_shorts.mp4"
    out.write_bytes(b"\x00" * 1024)
    return out


TRAVERSAL_IDS = [r"..\youtube", "../settings", r"..\settings", "..%5cyoutube", "..%5csettings",
                 "a/b", r"a\b", "/abs/path", "..", ".", ""]


# ---------------------------------------------------------------- traversal ---
def test_job_store_rejects_traversal_all_configs(data_dir):
    from backend.services.publish_common import PublishJobStore

    (data_dir / "youtube.json").write_text(json.dumps({"refresh_token": "SECRET"}), encoding="utf-8")
    (data_dir / "settings.json").write_text(json.dumps({"api_key": "SECRET"}), encoding="utf-8")
    configs = [
        PublishJobStore(subdir="publish_jobs"),
        PublishJobStore(subdir="bilibili_jobs", provider="bilibili"),
        PublishJobStore(subdir="publish_jobs", file_prefix="zernio_", provider="zernio"),
        PublishJobStore(subdir="publish_jobs", file_prefix="bluesky_", provider="bluesky"),
    ]
    normal = str(uuid.uuid4())
    for store in configs:
        store.remember({"job_id": normal, "status": "submitted"})
        assert store.read(normal)["status"] == "submitted"
        # legacy synthetic ids used by older tests/records still work
        store.remember({"job_id": "job-dead", "status": "running"})
        assert store.read("job-dead")["status"] == "running"
        for bad in TRAVERSAL_IDS:
            assert store.read(bad) is None
            with pytest.raises(ValueError):
                store._job_path(bad)
            with pytest.raises(ValueError):
                store.remember({"job_id": bad, "status": "submitted"})
    assert json.loads((data_dir / "youtube.json").read_text(encoding="utf-8")) == {"refresh_token": "SECRET"}
    assert json.loads((data_dir / "settings.json").read_text(encoding="utf-8")) == {"api_key": "SECRET"}


def test_job_routes_404_on_traversal(data_dir):
    from backend.api.v1 import publish as api

    for fn in (api.get_upload_post_job, api.get_bilibili_job):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(fn(r"..\youtube"))
        assert exc.value.status_code == 404


def test_project_directory_rejects_traversal(data_dir):
    from backend.core.path_utils import get_project_directory

    for bad in TRAVERSAL_IDS + ["../evil", "a/../../b"]:
        with pytest.raises(ValueError):
            get_project_directory(bad)
    for ok in ("project-1", "web-project", "p1", "a" * 32, str(uuid.uuid4())):
        assert get_project_directory(ok) == data_dir / "projects" / ok


def test_records_route_400_on_traversal_project(data_dir):
    from backend.api.v1 import publish as api

    with pytest.raises(HTTPException) as exc:
        asyncio.run(api.list_upload_post_records(r"..\evil"))
    assert exc.value.status_code == 400


# ------------------------------------------------------------------ atomic ---
def test_llm_manager_save_failure_keeps_original(data_dir, monkeypatch):
    from backend.core.llm_manager import LLMManager

    target = data_dir / "settings.json"
    target.write_text(json.dumps({"keep": 1}), encoding="utf-8")
    manager = LLMManager.__new__(LLMManager)
    manager.settings_file = target
    manager.settings = {"keep": 2}

    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(json, "dump", boom)
    with pytest.raises(RuntimeError):
        manager._save_settings()
    assert json.loads(target.read_text(encoding="utf-8")) == {"keep": 1}
    assert not list(data_dir.glob(".*.tmp"))

    monkeypatch.undo()
    manager._save_settings()
    assert json.loads(target.read_text(encoding="utf-8")) == {"keep": 2}


def test_record_write_failure_keeps_original(data_dir, monkeypatch):
    from backend.services import upload_post_publisher as up

    up._write_record("p1", {"request_id": "req-atomic", "status": "v1"})
    path = up.records_dir("p1") / "req-atomic.json"

    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(json, "dump", boom)
    with pytest.raises(RuntimeError):
        up._write_record("p1", {"request_id": "req-atomic", "status": "v2"})
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "v1"


# -------------------------------------------------------------- idempotency ---
def test_upload_post_request_id_stable_for_same_job(data_dir, monkeypatch):
    from backend.services import upload_post_publisher as up

    exported = _fake_clip()
    monkeypatch.setattr("backend.services.publish_export.export_clip",
                        lambda req: {"ok": True, "path": str(exported)})
    cfg = up.UploadPostConfig(api_key="k-1234567890", user="u", base_url="https://x.test")
    job_id = str(uuid.uuid4())
    expected = str(uuid.uuid5(uuid.NAMESPACE_OID, job_id))
    session = _Session([_Resp(200, {"success": True, "request_id": "srv-1"}),
                        _Resp(200, {"success": True, "request_id": "srv-1"})])
    req = up.PublishRequest("p1", "2", ["tiktok"])
    up.publish_clip(req, config=cfg, session=session, job_id=job_id)
    up.publish_clip(req, config=cfg, session=session, job_id=job_id)
    keys = [c[2]["headers"]["Idempotency-Key"] for c in session.calls]
    assert keys == [expected, expected]
    assert all(c[2]["data"]["request_id"] == expected for c in session.calls)


def test_run_job_persists_request_id_before_submit(data_dir, monkeypatch):
    from backend.services import upload_post_publisher as up

    seen = {}

    def fake_publish(req):
        job = up._read_job(req.job_id)
        seen["persisted"] = job.get("request_id") if job else None
        return {"ok": True, "request_id": seen["persisted"], "preset": "shorts"}

    monkeypatch.setattr(up, "publish_clip", fake_publish)
    job_id = str(uuid.uuid4())
    up._run_job(job_id, up.PublishRequest("p1", "2", ["tiktok"], user="main"))
    assert seen["persisted"] == str(uuid.uuid5(uuid.NAMESPACE_OID, job_id))
    job = up._read_job(job_id)
    assert job["status"] == "submitted" and job["request_id"] == seen["persisted"]


# ------------------------------------------------------------ after-accept ---
def test_upload_post_record_failure_after_accept_warns(data_dir, monkeypatch):
    from backend.services import upload_post_publisher as up

    exported = _fake_clip()
    monkeypatch.setattr("backend.services.publish_export.export_clip",
                        lambda req: {"ok": True, "path": str(exported)})
    monkeypatch.setattr(up, "_write_record", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
    cfg = up.UploadPostConfig(api_key="k-1234567890", user="u", base_url="https://x.test")
    session = _Session([_Resp(200, {"success": True, "request_id": "srv-9"})])
    result = up.publish_clip(up.PublishRequest("p1", "2", ["tiktok"]), config=cfg, session=session)
    assert result["ok"] and result["request_id"] == "srv-9"
    assert "本地写入记录失败" in result["warning"] and "请勿重复提交" in result["warning"]


def test_bilibili_record_failure_after_accept_warns(data_dir, monkeypatch, tmp_path):
    from backend.services import bilibili_publisher as bili

    bili.save_config("SESSDATA=sess; bili_jct=jct; DedeUserID=42", "UP", "42")
    video = tmp_path / "out.mp4"
    video.write_bytes(b"mp4")
    monkeypatch.setattr("backend.services.publish_export.export_clip",
                        lambda req: {"path": str(video), "warnings": []})
    monkeypatch.setattr("backend.services.publish_export.load_clip_meta",
                        lambda _p, _c: {"generated_title": "标题"})
    monkeypatch.setattr(bili, "upload_video", lambda *a, **k: {
        "bvid": "BV1ok", "aid": 9, "url": "https://www.bilibili.com/video/BV1ok", "line": "bda2", "tid": 21})
    monkeypatch.setattr(bili, "_write_record", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
    record = bili.publish_clip(bili.BilibiliPublishRequest(project_id="p1", clip_id="2", visibility="private"))
    assert record["bvid"] == "BV1ok" and record["status"] == "completed"
    assert "本地写入记录失败" in record["warning"]


def test_youtube_record_failure_after_accept_warns(data_dir, monkeypatch, tmp_path):
    from backend.services import youtube_publish_service as svc
    from backend.services import youtube_publisher as core
    from backend.services import publish_export as pe

    video = tmp_path / "clip.mp4"
    video.write_bytes(b"x" * 16)
    monkeypatch.setattr(svc, "is_connected", lambda: True)
    monkeypatch.setattr(svc, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(svc, "_write_record", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(core, "build_metadata", lambda **kw: {"status": {}})
    monkeypatch.setattr(core, "upload_file", lambda *a, **kw: {
        "video_id": "VID1", "url": "https://www.youtube.com/watch?v=VID1", "shorts_url": "",
        "privacy": "public", "publish_at": "", "uploaded_at": "", "kept_private": False,
        "channel_title": "Chan", "synthetic_media_verified": False})
    monkeypatch.setattr(pe, "load_clip_meta", lambda _p, _c: {
        "generated_title": "Hello", "post": {"title": "Hello", "description": "d", "tags": []}})
    monkeypatch.setattr(pe, "export_clip", lambda req: {"ok": True, "path": str(video), "preset": "shorts", "warnings": []})
    result = svc.publish_clip(svc.YoutubePublishRequest(
        project_id="p1", clip_id="c1", title="Hello", narration=False))
    assert result["ok"] and result["video_id"] == "VID1"
    assert "本地写入记录失败" in result["warning"] and "请勿重复提交" in result["warning"]
