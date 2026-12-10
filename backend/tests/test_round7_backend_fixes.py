"""Round-7 backend fixes: cover clip_id validation, safe_record_segment
lookups, CLI/MCP pipeline lock, bilibili chunk redirects, catalog fetch
hardening, DPAPI fail-closed, corrupt-manifest logging, dir fsync,
mask-preserve note, narration headers, registry scan-all-files, host edges."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.core import secret_store

DPAPI = secret_store.dpapi_available()
needs_dpapi = pytest.mark.skipif(not DPAPI, reason="DPAPI only on Windows")


def _data_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOCLIP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTOCLIP_APP_DIR", str(tmp_path))


# ------------------------------------------------------------------- M-A ---
def test_cover_dir_rejects_traversal_and_accepts_legit_ids(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import cover

    for evil in ("..\\evil", "../evil", "..%5cevil", "a/b", "..", ""):
        with pytest.raises(ValueError):
            cover.cover_dir("p1", evil)
    assert cover.cover_dir("p1", "1").is_dir()
    assert cover.cover_dir("p1", "studio-abc_123").is_dir()
    assert not (tmp_path / "projects" / "p1" / "output" / "evil").exists()


def test_cover_file_route_requires_clip_meta(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.v1 import publish as publish_api
    from backend.core.path_utils import get_project_directory
    from backend.services import cover

    pdir = get_project_directory("p1")
    (pdir / "metadata").mkdir(parents=True, exist_ok=True)
    (pdir / "metadata" / "clips_metadata.json").write_text(json.dumps([
        {"id": "1", "generated_title": "T", "start_time": "00:00:01,000", "end_time": "00:00:20,000"}]),
        encoding="utf-8")
    cover_file = cover.cover_path("p1", "1", "bilibili")
    cover_file.write_bytes(b"cover-bytes")
    # A traversal-named file outside the covers dir must never be served.
    (pdir / "output" / "evil.jpg").write_bytes(b"evil")

    app = FastAPI()
    app.include_router(publish_api.router, prefix="/api/v1")
    client = TestClient(app, raise_server_exceptions=False)

    ok = client.get("/api/v1/publish/covers/p1/clips/1/file")
    assert ok.status_code == 200 and ok.content == b"cover-bytes"
    trav = client.get("/api/v1/publish/covers/p1/clips/..%5cevil/file")
    assert trav.status_code in (400, 404), trav.text
    assert trav.content != b"evil"
    missing = client.get("/api/v1/publish/covers/p1/clips/nope/file")
    assert missing.status_code == 404


# ------------------------------------------------------------------- M-B ---
class _Resp:
    def __init__(self, payload=None, status_code=200, text=""):
        self._payload = payload or {}
        self.status_code = status_code
        self.text = text or json.dumps(self._payload)

    def json(self):
        return self._payload


class _RecordingSession:
    def __init__(self, post_payload=None, get_payload=None):
        self.post_payload = post_payload or {}
        self.get_payload = get_payload or {}
        self.posts: list = []
        self.gets: list = []
        self.deletes: list = []

    def post(self, url, **kw):
        self.posts.append((url, kw))
        return _Resp(self.post_payload)

    def get(self, url, **kw):
        self.gets.append((url, kw))
        return _Resp(self.get_payload)

    def delete(self, url, **kw):
        self.deletes.append((url, kw))
        return _Resp({"success": True})


def _publish_dotted(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.core.path_utils import get_project_directory
    from backend.services import upload_post_publisher as up

    pdir = get_project_directory("p1")
    (pdir / "metadata").mkdir(parents=True, exist_ok=True)
    (pdir / "metadata" / "clips_metadata.json").write_text(json.dumps([
        {"id": "2", "generated_title": "T", "start_time": "00:00:01,000", "end_time": "00:00:20,000"}]),
        encoding="utf-8")
    video = pdir / "output" / "exports" / "2.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"x" * 16)
    monkeypatch.setattr("backend.services.publish_export.export_clip",
                        lambda req: {"ok": True, "path": str(video), "preset": "shorts"})
    cfg = up.UploadPostConfig(api_key="k-1234567890", user="u", base_url="https://x.test")
    sess = _RecordingSession(post_payload={"success": True, "request_id": "srv.123.abc", "job_id": "j1"})
    result = up.publish_clip(
        up.PublishRequest("p1", "2", ["tiktok"], scheduled_date="2099-01-01T00:00:00Z"),
        config=cfg, session=sess)
    assert result["request_id"] == "srv.123.abc"
    return up, cfg, sess


def test_upload_post_dotted_id_cancel_and_status_roundtrip(tmp_path, monkeypatch):
    up, cfg, sess = _publish_dotted(tmp_path, monkeypatch)
    from backend.services.publish_common import safe_record_segment

    # get_status with the original dotted id: remote query uses the original,
    # the local mapped record is updated in place.
    sess.get_payload = {"success": True, "request_id": "srv.123.abc", "job_id": "j1",
                        "status": "completed", "results": [{"platform": "tiktok", "success": True, "url": "https://t.test/v"}]}
    out = up.get_status("srv.123.abc", config=cfg, session=sess, project_id="p1")
    assert out["request_id"] == "srv.123.abc" and out["status"] == "completed"
    assert sess.gets[-1][1]["params"] == {"request_id": "srv.123.abc"}
    mapped = up.records_dir("p1") / f"{safe_record_segment('srv.123.abc')}.json"
    record = json.loads(mapped.read_text(encoding="utf-8"))
    assert record["request_id"] == "srv.123.abc" and record["status"] == "completed"

    # cancel by original dotted id (make it scheduled again on disk).
    record["status"] = "scheduled"
    mapped.write_text(json.dumps(record), encoding="utf-8")
    cancelled = up.cancel_record("p1", "srv.123.abc", config=cfg, session=sess)
    assert cancelled["ok"] is True and cancelled["request_id"] == "srv.123.abc"
    assert "/schedule/j1" in sess.deletes[-1][0]
    assert json.loads(mapped.read_text(encoding="utf-8"))["status"] == "cancelled"

    # Traversal ids are still rejected everywhere, before any HTTP call.
    gets_before = len(sess.gets)
    with pytest.raises(ValueError):
        up.cancel_record("p1", "..\\..\\evil", config=cfg, session=sess)
    with pytest.raises(ValueError):
        up.get_status("..\\..\\evil", config=cfg, session=sess, project_id="p1")
    assert len(sess.gets) == gets_before


def test_zernio_dotted_post_id_status_and_cancel(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import upload_post_publisher as up
    from backend.services import zernio_publisher as zernio
    from backend.services.publish_common import safe_record_segment

    up._write_record("p1", {"request_id": "zernio_a.b-c", "provider": "zernio",
                            "post_id": "a.b-c", "status": "scheduled"})
    cfg = zernio.ZernioConfig(api_key="k-1234567890", base_url="https://x.test")
    sess = _RecordingSession(get_payload={"status": "published", "results": []})

    out = zernio.get_post_status("a.b-c", config=cfg, session=sess, project_id="p1")
    assert out["request_id"] == "zernio_a.b-c" and out["status"] == "completed"
    assert sess.gets[-1][0].endswith("/posts/a.b-c")
    mapped = up.records_dir("p1") / f"{safe_record_segment('zernio_a.b-c', label='request_id')}.json"
    assert json.loads(mapped.read_text(encoding="utf-8"))["status"] == "completed"

    cancelled = zernio.cancel_post("a.b-c", config=cfg, session=sess)
    assert cancelled["post_id"] == "a.b-c"
    assert sess.deletes[-1][0].endswith("/posts/a.b-c")

    with pytest.raises(ValueError):
        zernio.get_post_status("..\\..\\evil", config=cfg, session=sess)
    with pytest.raises(ValueError):
        zernio.cancel_post("../../evil", config=cfg, session=sess)


def test_bilibili_dotted_request_id_cancel_roundtrip(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import bilibili_publisher as bili
    from backend.services import upload_post_publisher as up
    from backend.services.publish_common import safe_record_segment

    bili._write_record("p1", {"request_id": "req.123.abc", "provider": "bilibili",
                              "status": "scheduled", "aid": "999"})
    monkeypatch.setattr(bili, "load_config", lambda: SimpleNamespace(
        configured=True, cookie="SESSDATA=sess; bili_jct=jct; DedeUserID=42"))
    sess = _RecordingSession(post_payload={"code": 0, "data": {}})

    result = bili.cancel_record("p1", "req.123.abc", session=sess)
    assert result["ok"] is True and result["request_id"] == "req.123.abc"
    assert sess.posts[-1][1]["data"]["aid"] == "999"
    mapped = up.records_dir("p1") / f"{safe_record_segment('req.123.abc')}.json"
    assert json.loads(mapped.read_text(encoding="utf-8"))["status"] == "cancelled"

    with pytest.raises(ValueError):
        bili.cancel_record("p1", "..\\..\\evil", session=sess)


# ------------------------------------------------------------------- M-C ---
def test_run_pipeline_lock_contention_skips_adapter(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.core import file_lock
    from backend.services import local_runner
    from backend.services.studio import store

    ran = []

    class FakeAdapter:
        def __init__(self, *args, **kwargs):
            ran.append("init")

        async def process_project_sync(self, video, srt, **kwargs):
            ran.append("run")
            return {"status": "succeeded"}

    monkeypatch.setattr("backend.services.simple_pipeline_adapter.SimplePipelineAdapter", FakeAdapter)
    req = local_runner.RunRequest(
        video=tmp_path / "v.mp4", project_id="p-lock-1", register_db=False)
    video_in_raw = tmp_path / "raw" / "input.mp4"

    handle = file_lock.acquire(store._pipeline_lock_path("p-lock-1"), timeout=0)
    try:
        result = local_runner.run_pipeline(req, video_in_raw)
        assert result["status"] == "failed"
        assert "already running" in result["error"]
        assert ran == []
    finally:
        file_lock.release(handle)

    result2 = local_runner.run_pipeline(req, video_in_raw)
    assert result2["status"] == "succeeded" and ran == ["init", "run"]
    # Lock is free again after the run.
    lock = store.pipeline_lock("p-lock-1")
    assert lock.acquire(blocking=False) is True
    lock.release()


# ------------------------------------------------------------------- L-1 ---
def test_bilibili_chunk_and_cover_disable_redirects(tmp_path):
    from backend.services.bilibili_publisher import BilibiliError, _upload_via_line, upload_cover

    class Session:
        def __init__(self, put_status=200):
            self.calls = []
            self.put_status = put_status

        def get(self, url, **kw):
            self.calls.append(("GET", kw))
            r = _Resp({"code": 0, "OK": 1, "auth": "a", "biz_id": 7, "chunk_size": 10,
                       "endpoint": "//up.bilivideo.com", "upos_uri": "upos://ugc/movie.mp4"})
            return r

        def post(self, url, **kw):
            self.calls.append(("POST", url, kw))
            if kw.get("params", {}).get("uploads") == "":
                return _Resp({"OK": 1, "upload_id": "u1"})
            if "/cover/up" in url:
                return _Resp({"code": 0, "data": {"url": "https://i0.hdslb.com/x.jpg"}})
            return _Resp({"OK": 1, "key": "upos://ugc/movie.mp4"})

        def put(self, url, **kw):
            self.calls.append(("PUT", kw))
            r = _Resp({})
            r.text = "MULTIPART_PUT_SUCCESS" if self.put_status == 200 else ""
            r.status_code = self.put_status
            return r

    video = tmp_path / "v.mp4"
    video.write_bytes(b"x" * 10)
    session = Session()
    name, biz = _upload_via_line(session, "cookie", video, 10, "bda2")
    assert name == "ugc/movie" and biz == 7
    posts = [kw for _m, _u, kw in [c if len(c) == 3 else (c[0], "", c[1]) for c in session.calls] if _m == "POST"]
    puts = [c[1] for c in session.calls if c[0] == "PUT"]
    assert puts and all(kw.get("allow_redirects") is False for kw in puts)
    assert posts and all(kw.get("allow_redirects") is False for kw in posts)

    with pytest.raises(BilibiliError):
        _upload_via_line(Session(put_status=302), "cookie", video, 10, "bda2")

    cookie = "SESSDATA=sess; bili_jct=jct; DedeUserID=42"
    cover_session = Session()
    assert upload_cover(cookie, b"jpeg-bytes", session=cover_session) == "https://i0.hdslb.com/x.jpg"
    cover_kw = [kw for _m, url, kw in cover_session.calls if "/cover/up" in url][-1]
    assert cover_kw.get("allow_redirects") is False


# ------------------------------------------------------------------- L-2 ---
def _public_dns(*_a, **_k):
    return [(2, 1, 6, "", ("93.184.216.34", 443))]


def test_catalog_http_get_blocks_private_dns_and_redirects(monkeypatch):
    from backend.services.studio.templates import catalog

    class ExplodingOpener:
        def open(self, *_a, **_k):
            raise AssertionError("opener must not be called")

    # Initial URL resolving to a private IP is blocked before connecting.
    monkeypatch.setattr(catalog.socket, "getaddrinfo",
                        lambda *a, **k: [(2, 1, 6, "", ("192.168.0.9", 443))])
    with pytest.raises(catalog.TemplateCatalogError):
        catalog._http_get("https://example.com/catalog.json", opener=ExplodingOpener())

    # Redirect hops to private targets are blocked by the redirect handler.
    monkeypatch.setattr(catalog.socket, "getaddrinfo", _public_dns)
    handler = catalog._LimitedRedirectHandler(max_redirects=3)
    assert handler.redirect_request(None, None, 302, "https://127.0.0.1/x.json", {}, "GET") is None
    assert handler.redirect_request(None, None, 302, "http://example.com/x.json", {}, "GET") is None

    # A normal public fetch still works through the opener seam.
    class FakeResp:
        status = 200
        headers = {"ETag": "abc"}

        def __init__(self):
            self._done = False

        def read(self, _n=-1):
            if self._done:
                return b""
            self._done = True
            return b'{"schema_version": 1}'

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    class FakeOpener:
        def open(self, _req, timeout=None):
            return FakeResp()

    status, body, headers = catalog._http_get(
        "https://example.com/catalog.json", opener=FakeOpener())
    assert status == 200 and body == b'{"schema_version": 1}' and headers.get("etag") == "abc"
    assert catalog._remote_media_suffix_type("https://e.com/a.avif") == "image/avif"


# ------------------------------------------------------------------- L-3 ---
@needs_dpapi
def test_dpapi_encrypt_failure_fails_closed(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services.publish_common import write_secret_json

    path = tmp_path / "secret.json"
    write_secret_json(path, {"api_key": "sk-orig-secret"})
    before = path.read_bytes()
    assert b"sk-orig-secret" not in before

    def boom(_data):
        raise RuntimeError("win_dpapi_protect_failed")

    monkeypatch.setattr(secret_store, "dpapi_protect", boom)
    with pytest.raises(RuntimeError):
        secret_store.encrypt_secret("sk-new-secret")
    with pytest.raises(RuntimeError):
        write_secret_json(path, {"api_key": "sk-new-secret"})
    assert path.read_bytes() == before


def test_dpapi_decrypt_garbage_warns_with_field(caplog, monkeypatch):
    monkeypatch.setattr(secret_store, "dpapi_protect", lambda data: data)
    with caplog.at_level(logging.WARNING, logger="backend.core.secret_store"):
        out = secret_store.decrypt_fields({"api_key": "dpapi:AAAA"}, ["api_key"])
    if DPAPI:
        assert out == {"api_key": ""}
    else:  # documented non-Windows pass-through, now with a warning
        assert out == {"api_key": "dpapi:AAAA"}
    assert "api_key" in caplog.text


# ------------------------------------------------------------------- L-4 ---
def test_corrupt_manifest_logs_warning_before_fallback(tmp_path, monkeypatch, caplog):
    _data_env(tmp_path, monkeypatch)
    from backend.services import publish_export as pe

    monkeypatch.setattr(pe, "load_srt_chunks",
                        lambda _p: (_ for _ in ()).throw(ValueError("corrupt manifest xyz")))
    src = tmp_path / "src.srt"
    src.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n", encoding="utf-8")
    monkeypatch.setattr(pe, "find_source_srt", lambda _pid: src)
    monkeypatch.setattr("backend.utils.text_processor.TextProcessor.parse_srt",
                        lambda _p: [{"text": "hello"}])
    with caplog.at_level(logging.WARNING, logger="backend.services.publish_export"):
        assert pe._load_srt_entries("p1") == [{"text": "hello"}]
    assert "corrupt manifest xyz" in caplog.text


# ------------------------------------------------------------------- L-5 ---
def test_durability_writers_roundtrip(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import ai_model_settings as ai
    from backend.services import youtube_publisher as yp
    from backend.services.studio import analysis_preferences as ap
    from backend.services.studio.templates import catalog

    target = tmp_path / "nested" / "settings.json"
    target.parent.mkdir()
    ai._atomic_write_json(target, {"a": 1})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1}
    ai._fsync_dir(target.parent)  # must silently no-op where unsupported

    ap.save(ap.AnalysisPreferences(analysis_mode="visual", allow_visual_screening=True))
    assert ap.load().analysis_mode == "visual"

    catalog._write_cached_catalog(catalog.CatalogManifest(schema_version=1), user_root=tmp_path)
    manifest, _meta = catalog.read_cached_catalog(user_root=tmp_path)
    assert manifest is not None and manifest.schema_version == 1

    yp_path = tmp_path / "youtube.json"
    yp._write_private(yp_path, {"client_id": "x"})
    assert json.loads(yp_path.read_text(encoding="utf-8"))["client_id"] == "x"
    assert not list(tmp_path.rglob("*.tmp"))


# ------------------------------------------------------------------ L-7b ---
def test_narration_direct_llm_sends_connection_headers(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import ai_model_settings as ai
    from backend.services import narration

    monkeypatch.setattr(ai, "migrate_legacy", lambda: ai.ModelSettings())
    ai.save(ai.ModelSettings(
        connections=[ai.Connection(
            id="one", name="A", provider="openai", base_url="https://one.example/v1",
            api_key="sk-narr-secret", http_headers={"X-Custom-Header": "hdr-secret-123"})],
        analysis=ai.Assignment(connection_id="one", model="m1"),
    ))

    seen = []

    class _Resp:
        def __init__(self, payload):
            self._payload = payload

        def read(self):
            return json.dumps(self._payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout=None):
        lowered = {k.lower(): v for k, v in req.headers.items()}
        seen.append((str(req.full_url), lowered.get("authorization"), lowered.get("x-custom-header")))
        if str(req.full_url).endswith("/models"):
            return _Resp({"data": [{"id": "m1"}]})
        return _Resp({"choices": [{"message": {"content": '{"ok": true}'}}]})

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    out = narration._direct_llm_json("prompt", {"x": 1})
    assert out == {"ok": True}
    assert len(seen) == 2
    assert all(auth == "Bearer sk-narr-secret" for _u, auth, _h in seen)
    assert all(hdr == "hdr-secret-123" for _u, _a, hdr in seen), seen


# ------------------------------------------------------------------- L-8 ---
def _minimal_template(folder: Path):
    folder.mkdir(parents=True)
    (folder / "index.html").write_text(
        '<link href="style.css"><script src="template.js"></script>', encoding="utf-8")
    (folder / "template.js").write_text(
        "window.setData=1;window.renderFrame=1;window.occupiedRects=1;", encoding="utf-8")
    (folder / "style.css").write_text("body{}", encoding="utf-8")
    return folder


def test_registry_scan_covers_extra_js_html_and_skips_shared(tmp_path):
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    folder = _minimal_template(tmp_path / "mytpl")
    (folder / "extra.js").write_text("window.x = 1;", encoding="utf-8")
    (folder / "sub").mkdir()
    (folder / "sub" / "page.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    shared = folder / "_shared"
    shared.mkdir()
    (shared / "evil.js").write_text('fetch("https://evil.example")', encoding="utf-8")
    _page_contract(folder)  # clean extra files pass; _shared is not scanned

    (folder / "extra.js").write_text('fetch("https://x.example")', encoding="utf-8")
    with pytest.raises(TemplateRegistryError) as excinfo:
        _page_contract(folder)
    assert "extra.js" in str(excinfo.value)

    (folder / "extra.js").unlink()
    (folder / "sub" / "page.html").write_text(
        '<script src="https://evil.example/x.js"></script>', encoding="utf-8")
    with pytest.raises(TemplateRegistryError) as excinfo:
        _page_contract(folder)
    assert "page.html" in str(excinfo.value)


# ------------------------------------------------------------------- L-9 ---
def test_host_guard_loopback_edges(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.core.local_origin_guard import LocalOriginGuard, should_enforce_local_host

    monkeypatch.setenv("AUTOCLIP_HOST", "localhost.")
    assert should_enforce_local_host("web") is True
    monkeypatch.setenv("AUTOCLIP_HOST", "127.0.0.2.")
    assert should_enforce_local_host("web") is True

    app = FastAPI()
    app.add_middleware(LocalOriginGuard, origins=[], enforce_local_host=True)

    @app.get("/settings")
    def read():
        return {"ok": True}

    client = TestClient(app, base_url="http://127.0.0.1:8000")
    for host in ("127.0.0.2:8000", "127.1:8000", "localhost.:8000", "localhost:8000", "[::1]:8000"):
        assert client.get("/settings", headers={"Host": host}).status_code == 200, host
    for host in ("attacker.example:8000", "192.168.1.5:8000", "10.0.0.1:8000"):
        assert client.get("/settings", headers={"Host": host}).status_code == 403, host
