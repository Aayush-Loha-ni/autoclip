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
    preupload_gets = [c[1] for c in session.calls if c[0] == "GET"]
    assert preupload_gets and all(kw.get("allow_redirects") is False for kw in preupload_gets)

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
    # Stdlib order: (req, fp, code, msg, headers, newurl).
    monkeypatch.setattr(catalog.socket, "getaddrinfo", _public_dns)
    handler = catalog._LimitedRedirectHandler(max_redirects=3)
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://127.0.0.1/x.json") is None
    assert handler.redirect_request(None, None, 302, "Found", {}, "http://example.com/x.json") is None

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
    monkeypatch.setattr(secret_store, "_warned_nonwindows_pass_through", False)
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


# ------------------------------------------------------------- Round 8 ---
def test_redirect_handler_stdlib_order_validates_location(monkeypatch):
    import urllib.request

    from backend.services.studio.templates import catalog

    monkeypatch.setattr(catalog.socket, "getaddrinfo", _public_dns)

    def make_req():
        return urllib.request.Request("https://example.com/start.json")

    # Swap-catcher: stdlib order is (req, fp, code, msg, headers, newurl).
    # msg="Found" + public newurl passes (the old wrong-order code validated
    # the reason phrase "Found" and blocked legit redirects).
    ok = catalog._LimitedRedirectHandler(max_redirects=3).redirect_request(
        make_req(), None, 302, "Found", {}, "https://example.com/final.json")
    assert ok is not None and ok.full_url == "https://example.com/final.json"
    # msg="Found" + private/loopback/http newurl blocks (old code never saw it).
    for bad in ("https://127.0.0.1/x", "https://192.168.0.9/x", "https://10.0.0.1/x",
                "https://[::1]/x", "https://2130706433/x", "http://example.com/x"):
        assert catalog._LimitedRedirectHandler(max_redirects=3).redirect_request(
            make_req(), None, 302, "Found", {}, bad) is None, bad
    # Count cap: the (max+1)-th hop is blocked.
    handler = catalog._LimitedRedirectHandler(max_redirects=2)
    assert handler.redirect_request(make_req(), None, 302, "Found", {}, "https://example.com/a") is not None
    assert handler.redirect_request(make_req(), None, 302, "Found", {}, "https://example.com/b") is not None
    assert handler.redirect_request(make_req(), None, 302, "Found", {}, "https://example.com/c") is None


@pytest.mark.parametrize("host", ["2130706433", "0x7f000001", "0177.0.0.1", "127.1", "0x7f.1"])
def test_catalog_shorthand_ip_hosts_blocked(host):
    from backend.services.studio.templates import catalog

    assert catalog._host_literal_blocked(host) is True
    assert catalog._allowed_url(f"https://{host}/x.json") is False


def test_catalog_public_and_named_hosts_not_literal_blocked():
    from backend.services.studio.templates import catalog

    assert catalog._host_literal_blocked("example.com") is False
    assert catalog._host_literal_blocked("1572395042") is False  # decimal 93.184.216.34
    assert catalog._allowed_url("https://example.com/x.json") is True


def test_host_guard_empty_and_bare_ipv6_edges():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.core.local_origin_guard import LocalOriginGuard, _is_loopback_host

    assert _is_loopback_host("") is False
    assert _is_loopback_host(".") is False
    assert _is_loopback_host("..") is False
    assert _is_loopback_host("::1") is True
    assert _is_loopback_host("[::1]") is True
    assert _is_loopback_host("[::1]:8000") is True
    assert _is_loopback_host("localhost.") is True
    assert _is_loopback_host("localhost.:8000") is True

    app = FastAPI()
    app.add_middleware(LocalOriginGuard, origins=[], enforce_local_host=True)

    @app.get("/settings")
    def read():
        return {"ok": True}

    client = TestClient(app, base_url="http://127.0.0.1:8000")
    for host in ("::1", "[::1]", "[::1]:8000", "localhost.:8000"):
        assert client.get("/settings", headers={"Host": host}).status_code == 200, host
    for host in (".", "..", "attacker.example:8000"):
        assert client.get("/settings", headers={"Host": host}).status_code == 403, host


def test_run_pipeline_contention_register_db_never_touches_status(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.core import file_lock
    from backend.services import local_runner
    from backend.services.studio import store

    ran = []
    status_calls = []

    class FakeAdapter:
        def __init__(self, *args, **kwargs):
            ran.append("init")

        async def process_project_sync(self, video, srt, **kwargs):
            ran.append("run")
            return {"status": "succeeded"}

    monkeypatch.setattr("backend.services.simple_pipeline_adapter.SimplePipelineAdapter", FakeAdapter)
    monkeypatch.setattr(local_runner, "_set_project_status",
                        lambda *a, **k: status_calls.append((a, k)))
    req = local_runner.RunRequest(
        video=tmp_path / "v.mp4", project_id="p-lock-db-1", register_db=True)
    handle = file_lock.acquire(store._pipeline_lock_path("p-lock-db-1"), timeout=0)
    try:
        result = local_runner.run_pipeline(req, tmp_path / "raw" / "input.mp4")
        assert result["status"] == "failed" and "already running" in result["error"]
        # run_pipeline itself neither ran the adapter nor mutated DB status;
        # any pre-created shell came from the caller's prepare_project.
        assert ran == [] and status_calls == []
    finally:
        file_lock.release(handle)


def test_dpapi_nonwindows_passthrough_warns_once_per_process(caplog, monkeypatch):
    monkeypatch.setattr(secret_store, "dpapi_available", lambda: False)
    monkeypatch.setattr(secret_store, "_warned_nonwindows_pass_through", False)
    with caplog.at_level(logging.WARNING, logger="backend.core.secret_store"):
        assert secret_store.decrypt_secret("dpapi:AAAA", field="api_key") == "dpapi:AAAA"
        assert secret_store.decrypt_secret("dpapi:BBBB", field="other_key") == "dpapi:BBBB"
        out = secret_store.decrypt_fields({"a": "dpapi:CCC", "b": "dpapi:DDD"}, ["a", "b"])
        assert out == {"a": "dpapi:CCC", "b": "dpapi:DDD"}
    warns = [r for r in caplog.records if "cannot be decrypted on this platform" in r.getMessage()]
    assert len(warns) == 1 and "api_key" in warns[0].getMessage()


def test_put_ai_models_dpapi_runtime_error_is_safe_500(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.v1 import settings as settings_api
    from backend.core.secret_store import SecretEncryptionError

    def boom(*_a, **_k):
        raise SecretEncryptionError("DPAPI encrypt failed secret-value-123")

    monkeypatch.setattr(settings_api.ai_models, "save", boom)
    app = FastAPI()
    app.include_router(settings_api.router)
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.put("/settings/ai-models", json={})
    assert resp.status_code == 500
    assert "密钥加密失败" in resp.text
    assert "secret-value-123" not in resp.text

    # A plain RuntimeError is NOT mislabelled as DPAPI: generic 500, no detail.
    def plain_boom(*_a, **_k):
        raise RuntimeError("plain boom secret-value-123")

    monkeypatch.setattr(settings_api.ai_models, "save", plain_boom)
    resp = client.put("/settings/ai-models", json={})
    assert resp.status_code == 500
    assert "密钥加密失败" not in resp.text and "secret-value-123" not in resp.text


def test_put_cover_and_bilibili_config_dpapi_runtime_error_is_safe_500(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.v1 import publish as publish_api
    from backend.core.secret_store import SecretEncryptionError

    def boom(*_a, **_k):
        raise SecretEncryptionError("DPAPI encrypt failed secret-value-123")

    monkeypatch.setattr(publish_api.cover_svc, "save_config", boom)
    monkeypatch.setattr(publish_api.bili, "verify_cookie",
                        lambda _c: {"cookie": "c", "nickname": "n", "uid": "1"})
    monkeypatch.setattr(publish_api.bili, "save_config", boom)
    app = FastAPI()
    app.include_router(publish_api.router, prefix="/api/v1")
    client = TestClient(app, raise_server_exceptions=False)

    cover_resp = client.put("/api/v1/publish/covers/config", json={"api_key": "sk-should-not-leak"})
    assert cover_resp.status_code == 500
    assert "密钥加密失败" in cover_resp.text and "sk-should-not-leak" not in cover_resp.text
    assert "secret-value-123" not in cover_resp.text

    bili_resp = client.put("/api/v1/publish/bilibili/config", json={"cookie": "SESSDATA=x"})
    assert bili_resp.status_code == 500
    assert "密钥加密失败" in bili_resp.text and "secret-value-123" not in bili_resp.text


def test_registry_scan_mjs_css_nested_shared_and_html_handlers(tmp_path):
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    folder = _minimal_template(tmp_path / "mytpl8")
    (folder / "extra.css").write_text('@import url("local.css"); body{}', encoding="utf-8")
    (folder / "sub").mkdir(exist_ok=True)
    (folder / "sub" / "_shared").mkdir(parents=True, exist_ok=True)
    _page_contract(folder)  # clean extra files (incl. relative @import) pass

    (folder / "evil.mjs").write_text('await fetch("https://x.example")', encoding="utf-8")
    with pytest.raises(TemplateRegistryError) as excinfo:
        _page_contract(folder)
    assert "evil.mjs" in str(excinfo.value)
    (folder / "evil.mjs").unlink()

    (folder / "extra.css").write_text('@import url(http://evil.example/x.css);', encoding="utf-8")
    with pytest.raises(TemplateRegistryError) as excinfo:
        _page_contract(folder)
    assert "extra.css" in str(excinfo.value)
    (folder / "extra.css").unlink()

    # Nested _shared is scanned (only the root-level _shared is skipped).
    (folder / "sub" / "_shared" / "evil.js").write_text('fetch("https://evil.example")', encoding="utf-8")
    with pytest.raises(TemplateRegistryError) as excinfo:
        _page_contract(folder)
    assert "_shared/evil.js" in str(excinfo.value)
    (folder / "sub" / "_shared" / "evil.js").unlink()

    shared = folder / "_shared"
    shared.mkdir(exist_ok=True)
    (shared / "evil.js").write_text('fetch("https://evil.example")', encoding="utf-8")
    _page_contract(folder)  # root-level _shared still skipped

    page = folder / "sub" / "page.html"
    page.write_text('<button onClick="steal()">x</button>', encoding="utf-8")
    with pytest.raises(TemplateRegistryError) as excinfo:
        _page_contract(folder)
    assert "page.html" in str(excinfo.value)
    page.write_text('<a href="javascript:alert(1)">x</a>', encoding="utf-8")
    with pytest.raises(TemplateRegistryError):
        _page_contract(folder)
    page.write_text("<html><body>ok</body></html>", encoding="utf-8")
    _page_contract(folder)


def test_block_websockets_registers_on_context_like_target():
    import asyncio

    from backend.services.studio import packaging_html as html

    class FakeWS:
        closed = False

        async def close(self):
            self.closed = True

    class FakeTarget:
        def __init__(self):
            self.calls = []

        async def route_web_socket(self, pattern, handler):
            self.calls.append((pattern, handler))

    target = FakeTarget()
    assert asyncio.run(html._block_websockets(target)) is True
    pattern, handler = target.calls[0]
    assert pattern == "**/*"
    ws = FakeWS()
    asyncio.run(handler(ws))
    assert ws.closed
    assert asyncio.run(html._block_websockets(object())) is False


def test_bilibili_submit_and_cancel_disable_redirects(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import bilibili_publisher as bili

    class Sess:
        def __init__(self):
            self.calls = []

        def get(self, url, **kw):
            self.calls.append(("GET", url, kw))
            return _Resp({"OK": 1, "auth": "a", "biz_id": 7, "chunk_size": 10,
                          "endpoint": "//up.bilivideo.com", "upos_uri": "upos://ugc/movie.mp4"})

        def post(self, url, **kw):
            self.calls.append(("POST", url, kw))
            if kw.get("params", {}).get("uploads") == "":
                return _Resp({"OK": 1, "upload_id": "u1"})
            if "/cover/up" in url:
                return _Resp({"code": 0, "data": {"url": "https://i0.hdslb.com/x.jpg"}})
            if "web/add/v3" in url:
                return _Resp({"code": 0, "data": {"bvid": "BV1x", "aid": 5}})
            return _Resp({"OK": 1, "key": "upos://ugc/movie.mp4"})

        def put(self, url, **kw):
            self.calls.append(("PUT", url, kw))
            r = _Resp({})
            r.text = "MULTIPART_PUT_SUCCESS"
            return r

    monkeypatch.setattr(bili, "extract_cover_jpeg", lambda *_a, **_k: b"jpeg")
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x" * 10)
    sess = Sess()
    uploaded = bili.upload_video(
        "SESSDATA=sess; bili_jct=jct; DedeUserID=42", video,
        title="t", description="d", private=True, dtime=None, session=sess)
    assert uploaded["bvid"] == "BV1x"
    preupload = [kw for m, url, kw in sess.calls if m == "GET" and "preupload" in url]
    submit = [kw for m, url, kw in sess.calls if "web/add/v3" in url]
    assert preupload and all(kw.get("allow_redirects") is False for kw in preupload)
    assert submit and all(kw.get("allow_redirects") is False for kw in submit)

    bili._write_record("p1", {"request_id": "req.1.2", "provider": "bilibili",
                              "status": "scheduled", "aid": "999"})
    monkeypatch.setattr(bili, "load_config", lambda: SimpleNamespace(
        configured=True, cookie="SESSDATA=sess; bili_jct=jct; DedeUserID=42"))
    cancel_sess = _RecordingSession(post_payload={"code": 0, "data": {}})
    assert bili.cancel_record("p1", "req.1.2", session=cancel_sess)["ok"] is True
    assert cancel_sess.posts[-1][1].get("allow_redirects") is False


def test_cover_start_generate_traversal_writes_no_job_file(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import cover

    jobs_dir = cover._jobs_dir()
    before_files = {p.name for p in jobs_dir.glob("*.json")}
    before_jobs = set(cover._jobs)
    with pytest.raises(ValueError):
        cover.start_generate(project_id="p1", clip_id="../evil", platform="bilibili")
    assert {p.name for p in jobs_dir.glob("*.json")} == before_files
    assert set(cover._jobs) == before_jobs


def test_remote_media_error_responses_carry_safety_headers(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.v1.studio_routes import templates as tpl_routes
    from backend.services.studio.templates import catalog

    url = "https://example.com/p.webp"
    manifest = catalog.CatalogManifest(schema_version=1, templates=[catalog.CatalogEntry(
        id="demo1", version="1.0.0", name={"zh": "x", "en": "x"}, sha256="0" * 64,
        download_url="https://example.com/a.zip", poster_url=url)])
    monkeypatch.setattr(catalog, "read_cached_catalog", lambda **_k: (manifest, {}))
    app = FastAPI()
    app.include_router(tpl_routes.router)
    client = TestClient(app, raise_server_exceptions=False)

    def assert_headers(resp):
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("content-security-policy") == "sandbox"

    resp400 = client.get("/templates/remote-media", params={"url": "http://example.com/p.webp"})
    assert resp400.status_code == 400
    assert_headers(resp400)
    resp404 = client.get("/templates/remote-media", params={"url": "https://example.com/other.webp"})
    assert resp404.status_code == 404
    assert_headers(resp404)

    def raise_size(_u):
        raise catalog.TemplateCatalogError("远端模板媒体超过体积上限")

    def raise_conn(_u):
        raise catalog.TemplateCatalogError("无法连接远端模板媒体，请稍后重试")

    monkeypatch.setattr(catalog, "fetch_remote_media", raise_size)
    resp413 = client.get("/templates/remote-media", params={"url": url})
    assert resp413.status_code == 413
    assert_headers(resp413)
    monkeypatch.setattr(catalog, "fetch_remote_media", raise_conn)
    resp502 = client.get("/templates/remote-media", params={"url": url})
    assert resp502.status_code == 502
    assert_headers(resp502)
    monkeypatch.setattr(catalog, "fetch_remote_media", lambda _u: (b"img-bytes", "image/webp"))
    resp_ok = client.get("/templates/remote-media", params={"url": url})
    assert resp_ok.status_code == 200 and resp_ok.content == b"img-bytes"
    assert_headers(resp_ok)


def test_write_cached_catalog_fsyncs_temp_file(tmp_path, monkeypatch):
    from backend.services.studio.templates import catalog

    events = []
    monkeypatch.setattr(catalog.os, "fsync", lambda fd: events.append("fsync"))
    orig_replace = Path.replace

    def recording_replace(self, target):
        events.append("replace")
        return orig_replace(self, target)

    monkeypatch.setattr(Path, "replace", recording_replace)
    catalog._write_cached_catalog(catalog.CatalogManifest(schema_version=1), user_root=tmp_path)
    assert "fsync" in events and "replace" in events
    assert events.index("fsync") < events.index("replace")  # temp fsynced before replace
    manifest, _meta = catalog.read_cached_catalog(user_root=tmp_path)
    assert manifest is not None and manifest.schema_version == 1


# ------------------------------------------------------------- Round 9 ---
def test_context_route_and_websockets_registered_cover_workers(tmp_path, monkeypatch):
    import asyncio

    from backend.services.studio import packaging_html as html
    from backend.services.studio.templates import registry as reg

    tpl = tmp_path / "tpl"
    tpl.mkdir()
    (tpl / "index.html").write_text("<html>", encoding="utf-8")

    class FakePage:
        def __init__(self):
            self.route_calls = []
            self.ws_calls = []

        async def route(self, pattern, handler):
            self.route_calls.append((pattern, handler))

        async def route_web_socket(self, pattern, handler):
            self.ws_calls.append((pattern, handler))

        async def goto(self, _url):
            pass

        async def evaluate(self, *_a, **_k):
            return {}

        async def screenshot(self, **_k):
            return b"png"

    class FakeContext:
        def __init__(self):
            self.route_calls = []
            self.ws_calls = []
            self.page = FakePage()

        async def route(self, pattern, handler):
            self.route_calls.append((pattern, handler))

        async def route_web_socket(self, pattern, handler):
            self.ws_calls.append((pattern, handler))

        async def new_page(self):
            return self.page

    context = FakeContext()

    class FakeBrowser:
        async def new_context(self, **_k):
            return context

        async def new_page(self):
            raise AssertionError("context path must not use browser.new_page")

        async def close(self):
            pass

    class FakeChromium:
        async def launch(self, **_k):
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    async def fake_capture(_n, _fps, _render, _shoot, out_dir=None):
        return []

    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: FakePlaywright())
    monkeypatch.setattr("backend.services.packaging_runtime.launch_kwargs", lambda: {})
    monkeypatch.setattr(reg, "get", lambda _tid: SimpleNamespace(
        canvas=SimpleNamespace(overlay_px=(8, 8)), variables=None))
    monkeypatch.setattr(reg, "resolve_dir", lambda _tid: tpl)
    monkeypatch.setattr(html, "capture_changed", fake_capture)

    assert asyncio.run(html._playwright_frames("demo", {}, 1, 30)) == []
    # Context-level route + websockets registered; page route skipped so a
    # request is never handled twice (context routing covers pages+workers).
    assert [p for p, _h in context.route_calls] == ["**/*"]
    assert [p for p, _h in context.ws_calls] == ["**/*"]
    assert context.page.route_calls == []
    assert context.page.ws_calls == []  # page ws skipped when context ws registered
    handler = context.route_calls[0][1]

    class _Route:
        def __init__(self, url, fail=False):
            self.request = SimpleNamespace(url=url)
            self.action = None
            self._fail = fail

        async def _act(self, name):
            if self._fail:
                raise RuntimeError("already handled")
            self.action = name

        async def continue_(self):
            await self._act("continue")

        async def abort(self):
            await self._act("abort")

        async def fulfill(self, **_k):
            await self._act("fulfill")

    # A worker-origin https fetch hits the same abort; blob/data continue.
    route = _Route("https://example.com/worker-fetch")
    asyncio.run(handler(route))
    assert route.action == "abort"
    route = _Route("blob:https://example.com/1234")
    asyncio.run(handler(route))
    assert route.action == "continue"
    # Already-handled routes do not raise out of the handler.
    asyncio.run(handler(_Route("https://example.com/x", fail=True)))


def test_round9_dpapi_runtime_error_routes_are_safe_500(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.v1 import publish as publish_api
    from backend.core.secret_store import SecretEncryptionError

    def boom(*_a, **_k):
        raise SecretEncryptionError("DPAPI encrypt failed secret-value-123")

    def plain_boom(*_a, **_k):
        raise RuntimeError("DPAPI encrypt failed secret-value-123")

    app = FastAPI()
    app.include_router(publish_api.router, prefix="/api/v1")
    client = TestClient(app, raise_server_exceptions=False)

    def assert_safe_500(resp, secret):
        assert resp.status_code == 500, resp.text
        assert "密钥加密失败" in resp.text
        assert "secret-value-123" not in resp.text and secret not in resp.text

    # PUT /publish/youtube/config
    monkeypatch.setattr(publish_api.yt, "save_client", boom)
    assert_safe_500(
        client.put("/api/v1/publish/youtube/config",
                   json={"client_json": '{"client_secret":"sk-should-not-leak"}'}),
        "sk-should-not-leak")

    # GET /publish/youtube/callback (HTML error page, same shape as failures)
    monkeypatch.setattr(publish_api.yt, "finish_connect", boom)
    resp = client.get("/api/v1/publish/youtube/callback", params={"state": "s", "code": "c"})
    assert_safe_500(resp, "secret-value-123")
    assert "text/html" in resp.headers.get("content-type", "")
    monkeypatch.setattr(publish_api.yt, "finish_connect", lambda *_a, **_k: None)
    resp = client.get("/api/v1/publish/youtube/callback", params={"state": "s", "code": "c"})
    assert resp.status_code == 200 and "已连接" in resp.text

    # GET /publish/bilibili/qr-login/{id} poll: SecretEncryptionError ->
    # safe DPAPI 500, while BilibiliError keeps its own mapping and a
    # plain RuntimeError propagates without the DPAPI detail.
    monkeypatch.setattr(publish_api.bili, "poll_qr_login", boom)
    assert_safe_500(client.get("/api/v1/publish/bilibili/qr-login/abc123"), "secret-value-123")
    monkeypatch.setattr(publish_api.bili, "poll_qr_login", plain_boom)
    resp = client.get("/api/v1/publish/bilibili/qr-login/abc123")
    assert resp.status_code == 500, resp.text
    assert "密钥加密失败" not in resp.text and "secret-value-123" not in resp.text

    def bili_boom(_sid):
        raise publish_api.bili.BilibiliError("登录状态已过期", 401)

    monkeypatch.setattr(publish_api.bili, "poll_qr_login", bili_boom)
    assert client.get("/api/v1/publish/bilibili/qr-login/abc123").status_code == 401

    # Remaining publisher config PUTs (round-8 covered ai-models/covers/bilibili).
    monkeypatch.setattr(publish_api.up, "verify_api_key", lambda _cfg: {"ok": True})
    monkeypatch.setattr(publish_api.up, "save_config", boom)
    assert_safe_500(
        client.put("/api/v1/publish/upload-post/config", json={"api_key": "sk-should-not-leak"}),
        "sk-should-not-leak")

    monkeypatch.setattr(publish_api.zernio, "verify_api_key",
                        lambda *_a, **_k: {"accounts": [], "connected_platforms": [], "reconnect_platforms": []})
    monkeypatch.setattr(publish_api.zernio, "load_config", lambda: SimpleNamespace(base_url="https://x.test"))
    monkeypatch.setattr(publish_api.zernio, "save_config", boom)
    assert_safe_500(
        client.put("/api/v1/publish/zernio/config", json={"api_key": "sk-should-not-leak"}),
        "sk-should-not-leak")

    monkeypatch.setattr(publish_api.bsky, "verify_credentials",
                        lambda *_a, **_k: {"handle": "h.bsky.social", "did": "did:plc:x",
                                           "pds_url": "https://bsky.social"})
    # Bluesky PUT: SecretEncryptionError -> DPAPI 500 (BlueskyError first);
    # plain RuntimeError propagates without the DPAPI detail.
    monkeypatch.setattr(publish_api.bsky, "save_config", boom)
    assert_safe_500(
        client.put("/api/v1/publish/bluesky/config",
                   json={"handle": "h.bsky.social", "app_password": "pw-should-not-leak"}),
        "pw-should-not-leak")
    monkeypatch.setattr(publish_api.bsky, "save_config", plain_boom)
    resp = client.put("/api/v1/publish/bluesky/config",
                      json={"handle": "h.bsky.social", "app_password": "pw-should-not-leak"})
    assert resp.status_code == 500, resp.text
    assert "密钥加密失败" not in resp.text and "secret-value-123" not in resp.text


def test_round9_vision_settings_dpapi_runtime_error_is_safe_500(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.v1 import studio as studio_api
    from backend.core.secret_store import SecretEncryptionError
    from backend.services.studio import vision_settings as vision

    def boom(*_a, **_k):
        raise SecretEncryptionError("DPAPI encrypt failed secret-value-123")

    monkeypatch.setattr(vision, "save", boom)
    app = FastAPI()
    app.include_router(studio_api.router, prefix="/studio")
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.put("/studio/vision-settings", json={
        "mode": "custom", "base_url": "https://x.test/v1", "model": "m",
        "api_key": "sk-should-not-leak"})
    assert resp.status_code == 500
    assert "密钥加密失败" in resp.text
    assert "secret-value-123" not in resp.text and "sk-should-not-leak" not in resp.text


def test_bilibili_qr_and_verify_disable_redirects_and_3xx_errors(tmp_path, monkeypatch):
    import time as _time

    _data_env(tmp_path, monkeypatch)
    from backend.services import bilibili_publisher as bili

    class Sess:
        def __init__(self, payload, status=200):
            self.payload = payload
            self.status_code = status
            self.gets = []

        def get(self, url, **kw):
            self.gets.append((url, kw))
            return _Resp(self.payload, status_code=self.status_code)

    monkeypatch.setattr(bili, "make_qr_data_url", lambda _u: "data:image/png;base64,x")
    qr_payload = {"code": 0, "data": {"url": "https://passport.bilibili.com/login/scan?x=1",
                                       "qrcode_key": "k1"}}
    sess = Sess(qr_payload)
    assert bili.start_qr_login(session=sess)["session_id"]
    assert sess.gets[0][1].get("allow_redirects") is False
    with pytest.raises(bili.BilibiliError):
        bili.start_qr_login(session=Sess(qr_payload, status=302))

    sid = "round9poll1"
    bili._qr_sessions[sid] = {"qrcode_key": "k1", "created_at": _time.monotonic()}
    try:
        sess = Sess({"code": 0, "data": {"code": 86101}})
        assert bili.poll_qr_login(sid, session=sess)["status"] == "pending"
        assert sess.gets[0][1].get("allow_redirects") is False
        with pytest.raises(bili.BilibiliError):
            bili.poll_qr_login(sid, session=Sess({"code": 0, "data": {}}, status=302))
    finally:
        bili._qr_sessions.pop(sid, None)

    cookie = "SESSDATA=sess; bili_jct=jct; DedeUserID=42"
    nav_payload = {"code": 0, "data": {"isLogin": True, "uname": "N", "mid": 42}}
    sess = Sess(nav_payload)
    assert bili.verify_cookie(cookie, session=sess)["nickname"] == "N"
    assert sess.gets[0][1].get("allow_redirects") is False
    with pytest.raises(bili.BilibiliError):
        bili.verify_cookie(cookie, session=Sess(nav_payload, status=302))


def test_redirect_dispatch_through_http_error_302(monkeypatch):
    import email.message
    import urllib.request

    from backend.services.studio.templates import catalog

    monkeypatch.setattr(catalog.socket, "getaddrinfo", _public_dns)

    class FakeFP:
        def read(self):
            return b""

        def close(self):
            pass

    class FakeParent:
        def __init__(self):
            self.opened = []

        def open(self, req, timeout=None):
            self.opened.append(req.full_url)
            return "resp"

    def drive(handler, location, base="https://example.com/dir/start.json"):
        req = urllib.request.Request(base)
        req.timeout = 5
        headers = email.message.Message()
        headers["Location"] = location
        return handler.http_error_302(req, FakeFP(), 302, "Found", headers)

    handler = catalog._LimitedRedirectHandler(max_redirects=3)
    handler.parent = FakeParent()
    # Relative locations urljoin to the public base and pass.
    assert drive(handler, "/final.json") == "resp"
    assert handler.parent.opened[-1] == "https://example.com/final.json"
    assert drive(handler, "final.json") == "resp"
    assert handler.parent.opened[-1] == "https://example.com/dir/final.json"

    # Blocked hops never reach the parent opener.
    for bad in ("//127.0.0.1/x.json", "http://example.com/x.json",
                "https://2130706433/x.json", "ftp://example.com/x.json"):
        before = list(handler.parent.opened)
        assert drive(handler, bad) is None, bad
        assert handler.parent.opened == before, bad

    # Cap: hop max+1 is blocked.
    capped = catalog._LimitedRedirectHandler(max_redirects=2)
    capped.parent = FakeParent()
    assert drive(capped, "https://example.com/a.json") == "resp"
    assert drive(capped, "https://example.com/b.json") == "resp"
    assert drive(capped, "https://example.com/c.json") is None
    assert len(capped.parent.opened) == 2


def test_registry_main_style_and_index_handlers_scanned(tmp_path):
    from backend.services.studio.templates.registry import (
        TemplateRegistryError, _page_contract, load_shipping,
    )
    from backend.services.studio.templates.spec import HTML_TEMPLATE_IDS

    folder = _minimal_template(tmp_path / "mytpl9")
    _page_contract(folder)  # clean main files pass

    for style in ('@import url(//evil.example/x.css); body{}',
                  '@import "http://evil.example/x.css"; body{}',
                  'body{background:url(//evil.example/x.png)}',
                  '@import url(http://evil.example/x.css); body{}'):
        (folder / "style.css").write_text(style, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), style

    # Relative @import / url() stay allowed.
    (folder / "style.css").write_text(
        '@import "foo.css"; body{background:url(bar.png)}', encoding="utf-8")
    _page_contract(folder)

    (folder / "style.css").write_text("body{}", encoding="utf-8")
    (folder / "index.html").write_text(
        '<link href="style.css"><script src="template.js"></script>'
        '<button onclick="steal()">x</button>', encoding="utf-8")
    with pytest.raises(TemplateRegistryError) as excinfo:
        _page_contract(folder)
    assert "index.html" in str(excinfo.value)
    (folder / "index.html").write_text(
        '<link href="style.css"><script src="template.js"></script>'
        '<a href="javascript:alert(1)">x</a>', encoding="utf-8")
    with pytest.raises(TemplateRegistryError):
        _page_contract(folder)
    (folder / "index.html").write_text(
        '<link href="style.css"><script src="template.js"></script>', encoding="utf-8")
    _page_contract(folder)

    # The full built-in catalog and the shipped templates-catalog still
    # load under the widened scan.
    assert set(load_shipping()) == set(HTML_TEMPLATE_IDS)
    from backend.services.studio.templates.registry import load_directory

    catalog_root = Path(__file__).resolve().parents[2] / "templates-catalog"
    if catalog_root.is_dir():
        assert len(load_directory(catalog_root)) >= 30


def test_run_pipeline_lock_failure_fails_closed_without_adapter(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import local_runner

    ran = []

    class FakeAdapter:
        def __init__(self, *args, **kwargs):
            ran.append("init")

        async def process_project_sync(self, video, srt, **kwargs):
            ran.append("run")
            return {"status": "succeeded"}

    def boom_lock(_project_id):
        raise RuntimeError("lock path cannot be sanitized")

    monkeypatch.setattr("backend.services.simple_pipeline_adapter.SimplePipelineAdapter", FakeAdapter)
    monkeypatch.setattr("backend.services.studio.store.pipeline_lock", boom_lock)
    req = local_runner.RunRequest(
        video=tmp_path / "v.mp4", project_id="p-lock-fail-1", register_db=False)
    result = local_runner.run_pipeline(req, tmp_path / "raw" / "input.mp4")
    assert result["status"] == "failed"
    assert "lock unavailable" in result["error"]
    assert result["project_id"] == "p-lock-fail-1"
    assert ran == []


def test_cover_load_config_decrypts_with_field_label(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import ai_model_settings as ai
    from backend.services import cover

    calls = []

    def fake_decrypt(value, field=None):
        calls.append((value, field))
        return " decrypted-key "

    monkeypatch.setattr(ai, "load", lambda: None)
    monkeypatch.setattr(cover, "decrypt_secret", fake_decrypt)
    monkeypatch.setattr(cover, "text_model_image_service", lambda: None)
    cover.load_config()
    assert calls and calls[0][1] == "api_key"


# ------------------------------------------------------------- Round 10 --
def test_studio_call_scopes_secret_encryption_error(monkeypatch):
    from fastapi import HTTPException

    from backend.api.v1.studio import call as studio_call
    from backend.core.secret_store import SecretEncryptionError

    assert issubclass(SecretEncryptionError, RuntimeError)  # publisher/settings catches keep working

    def plain():
        raise RuntimeError("render boom")

    with pytest.raises(RuntimeError):
        studio_call(plain)  # not mislabelled as a DPAPI failure

    def secret():
        raise SecretEncryptionError("DPAPI encrypt failed secret-123")

    with pytest.raises(HTTPException) as excinfo:
        studio_call(secret)
    assert excinfo.value.status_code == 500
    assert "密钥加密失败" in str(excinfo.value.detail) and "secret-123" not in str(excinfo.value.detail)

    monkeypatch.setattr(secret_store, "dpapi_available", lambda: True)
    monkeypatch.setattr(secret_store, "dpapi_protect",
                        lambda _d: (_ for _ in ()).throw(RuntimeError("win_dpapi_protect_failed")))
    with pytest.raises(SecretEncryptionError):
        secret_store.encrypt_secret("sk-x")


def test_interview_zh_single_keeps_original_non_interview_single_suppresses():
    from backend.services.studio import packaging_render
    from backend.services.studio.models import Packaging, PackagingCue, Scene

    scenes = [Scene(id='s1', start=0.0, end=4.0)]
    zh_pkg = Packaging(
        template='interview_zh', audience_language='zh', source_language='en',
        cues=[PackagingCue(start=0.5, end=3.5, text='我们上线了双语字幕。',
                           source_text='We shipped bilingual captions.')])
    single_ass = packaging_render.scene_ass(zh_pkg, scenes, 0, subtitle_mode='single')
    assert ',Original,,0,0,0,,' in single_ass
    assert 'We shipped bilingual captions.' in single_ass

    en_pkg = Packaging(
        template='podcast_en', audience_language='en', source_language='zh', style='pop',
        cues=[PackagingCue(start=0.5, end=3.5, text='Ship fast and iterate',
                           source_text='快速发布并持续迭代')])
    pod_single = packaging_render.scene_ass(en_pkg, scenes, 0, subtitle_mode='single')
    assert ',Secondary,,0,0,0,,' not in pod_single
    assert '快速发布并持续迭代' not in pod_single


def test_registry_extra_css_protocol_relative_url_rejected_data_url_passes(tmp_path):
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    folder = _minimal_template(tmp_path / "mytpl10")
    (folder / "extra.css").write_text('body{background:url(data:image/png;base64,AAA)}', encoding="utf-8")
    _page_contract(folder)  # data: URLs pass
    (folder / "extra.css").write_text('body{background:url(//evil.example/x.png)}', encoding="utf-8")
    with pytest.raises(TemplateRegistryError) as excinfo:
        _page_contract(folder)
    assert "extra.css" in str(excinfo.value)


def test_host_guard_missing_empty_host_rejected_at_middleware_level():
    import asyncio

    from backend.core.local_origin_guard import LocalOriginGuard

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    guard = LocalOriginGuard(inner, origins=[], enforce_local_host=True)

    def run(headers):
        sent = []

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "GET", "path": "/settings", "headers": headers}
        asyncio.run(guard(scope, receive, send))
        return sent[0]["status"]

    assert run([]) == 403
    assert run([(b"host", b"")]) == 403
    assert run([(b"host", b".")]) == 403
    assert run([(b"host", b"..")]) == 403
    assert run([(b"host", b"127.0.0.1:8000")]) == 200
    assert run([(b"host", b"localhost:8000")]) == 200


def test_normalize_bind_host_rejects_dot_and_hex_bind_is_loopback(monkeypatch):
    from backend.core.local_origin_guard import _is_loopback_bind, should_enforce_local_host
    from backend.main import normalize_bind_host

    for bad in (".", ".."):
        with pytest.raises(ValueError, match="AUTOCLIP_HOST"):
            normalize_bind_host(bad)
    assert normalize_bind_host("") == "127.0.0.1"
    assert _is_loopback_bind("0x7f000001") is True
    monkeypatch.setenv("AUTOCLIP_HOST", "0x7f000001")
    assert should_enforce_local_host("web") is True
    monkeypatch.setenv("AUTOCLIP_HOST", "0x5db8d822")  # 93.184.216.34, not loopback
    assert should_enforce_local_host("web") is False


def test_cover_begin_failure_writes_no_job(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import cover

    jobs_dir = cover._jobs_dir()
    before_files = {p.name for p in jobs_dir.glob("*.json")}
    before_jobs = set(cover._jobs)

    def boom_begin(_key):
        raise OSError("disk boom")

    monkeypatch.setattr(cover.cb, "begin", boom_begin)
    with pytest.raises(OSError):
        cover.start_generate(project_id="p1", clip_id="1", platform="bilibili")
    assert {p.name for p in jobs_dir.glob("*.json")} == before_files
    assert set(cover._jobs) == before_jobs


def test_bluesky_put_bluesky_error_precedence_over_dpapi(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.v1 import publish as publish_api

    app = FastAPI()
    app.include_router(publish_api.router, prefix="/api/v1")
    client = TestClient(app, raise_server_exceptions=False)

    # Invalid pds_url: real save_config raises BlueskyError -> domain 400, not DPAPI 500.
    monkeypatch.setattr(publish_api.bsky, "verify_credentials",
                        lambda *_a: {"handle": "h.bsky.social", "did": "did:plc:x",
                                     "pds_url": "http://not-https.example"})
    resp = client.put("/api/v1/publish/bluesky/config",
                      json={"handle": "h.bsky.social", "app_password": "pw-test"})
    assert resp.status_code == 400, resp.text
    assert "PDS" in resp.text and "密钥加密失败" not in resp.text

    from backend.core.secret_store import SecretEncryptionError

    def boom(*_a, **_k):
        raise SecretEncryptionError("DPAPI encrypt failed secret-value-123")

    monkeypatch.setattr(publish_api.bsky, "verify_credentials",
                        lambda *_a: {"handle": "h.bsky.social", "did": "did:plc:x",
                                     "pds_url": "https://bsky.social"})
    monkeypatch.setattr(publish_api.bsky, "save_config", boom)
    resp = client.put("/api/v1/publish/bluesky/config",
                      json={"handle": "h.bsky.social", "app_password": "pw-test"})
    assert resp.status_code == 500, resp.text
    assert "密钥加密失败" in resp.text and "secret-value-123" not in resp.text

    # Plain RuntimeError is NOT mislabelled as a DPAPI failure.
    def plain_boom(*_a, **_k):
        raise RuntimeError("DPAPI encrypt failed secret-value-123")

    monkeypatch.setattr(publish_api.bsky, "save_config", plain_boom)
    resp = client.put("/api/v1/publish/bluesky/config",
                      json={"handle": "h.bsky.social", "app_password": "pw-test"})
    assert resp.status_code == 500, resp.text
    assert "密钥加密失败" not in resp.text and "secret-value-123" not in resp.text


def test_packaging_html_no_context_fallback_registers_page_ws(tmp_path, monkeypatch):
    import asyncio

    from backend.services.studio import packaging_html as html
    from backend.services.studio.templates import registry as reg

    tpl = tmp_path / "tpl"
    tpl.mkdir()
    (tpl / "index.html").write_text("<html>", encoding="utf-8")

    class FakePage:
        def __init__(self):
            self.route_calls = []
            self.ws_calls = []

        async def route(self, pattern, handler):
            self.route_calls.append((pattern, handler))

        async def route_web_socket(self, pattern, handler):
            self.ws_calls.append((pattern, handler))

        async def goto(self, _url):
            pass

        async def evaluate(self, *_a, **_k):
            return {}

        async def screenshot(self, **_k):
            return b"png"

    page = FakePage()

    class FakeBrowser:  # no new_context attribute: no-context fallback path
        async def new_page(self, **_k):
            return page

        async def close(self):
            pass

    class FakeChromium:
        async def launch(self, **_k):
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    async def fake_capture(_n, _fps, _render, _shoot, out_dir=None):
        return []

    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: FakePlaywright())
    monkeypatch.setattr("backend.services.packaging_runtime.launch_kwargs", lambda: {})
    monkeypatch.setattr(reg, "get", lambda _tid: SimpleNamespace(
        canvas=SimpleNamespace(overlay_px=(8, 8)), variables=None))
    monkeypatch.setattr(reg, "resolve_dir", lambda _tid: tpl)
    monkeypatch.setattr(html, "capture_changed", fake_capture)

    assert asyncio.run(html._playwright_frames("demo", {}, 1, 30)) == []
    assert [p for p, _h in page.route_calls] == ["**/*"]
    assert [p for p, _h in page.ws_calls] == ["**/*"]


def test_proofread_no_llm_atomic_write_preserves_original_on_replace_failure(tmp_path, monkeypatch):
    import backend.services.publish_common as pc
    from backend.services.studio.automotion._asr_helpers import clean_srt_stutter, proofread_srt_in_place

    srt = tmp_path / "in.srt"
    original = "1\n00:00:00,000 --> 00:00:01,000\nhello the the world\n\n"
    srt.write_text(original, encoding="utf-8")

    def boom_replace(_src, _dst):
        raise OSError("replace boom")

    monkeypatch.setattr(pc.os, "replace", boom_replace)
    with pytest.raises(OSError):
        proofread_srt_in_place(srt, enable_llm=False)
    assert srt.read_text(encoding="utf-8") == original
    with pytest.raises(OSError):
        clean_srt_stutter(srt)
    assert srt.read_text(encoding="utf-8") == original


def test_route_handler_generic_fulfill_error_logs_and_aborts(tmp_path, monkeypatch, caplog):
    import asyncio
    import logging

    from backend.services.studio import packaging_html as html

    shared = tmp_path / "_shared"
    shared.mkdir()
    (shared / "style.css").write_text("body{}", encoding="utf-8")
    handler = html._make_route_handler(shared, tmp_path)

    class Route:
        def __init__(self, url, exc=None):
            self.request = SimpleNamespace(url=url)
            self._exc = exc
            self.abort_calls = 0
            self.fulfilled = False

        async def fulfill(self, **_k):
            if self._exc:
                raise self._exc
            self.fulfilled = True

        async def abort(self):
            self.abort_calls += 1

        async def continue_(self):
            pass

    # Generic fulfill error: logged, best-effort abort attempted, no raise.
    route = Route("https://x.example/_shared/style.css", exc=RuntimeError("boom fulfill"))
    with caplog.at_level(logging.WARNING, logger="backend.services.studio.packaging_html"):
        asyncio.run(handler(route))
    assert route.abort_calls == 1
    assert "boom fulfill" in caplog.text
    caplog.clear()

    # Already-handled errors: no abort attempt, logged at debug (not silent).
    route2 = Route("https://x.example/_shared/style.css", exc=RuntimeError("Route is already handled!"))
    with caplog.at_level(logging.DEBUG, logger="backend.services.studio.packaging_html"):
        asyncio.run(handler(route2))
    assert route2.abort_calls == 0
    assert "already handled" in caplog.text

    class TargetClosedError(Exception):
        pass

    route3 = Route("https://x.example/_shared/style.css", exc=TargetClosedError("closed"))
    asyncio.run(handler(route3))
    assert route3.abort_calls == 0

    # read_bytes inside the protected region: failure -> abort path, no raise.
    orig_read = Path.read_bytes

    def boom_read(self):
        if self.name == "style.css":
            raise OSError("read boom")
        return orig_read(self)

    monkeypatch.setattr(Path, "read_bytes", boom_read)
    route4 = Route("https://x.example/_shared/style.css")
    asyncio.run(handler(route4))
    assert route4.abort_calls == 1 and not route4.fulfilled


# ------------------------------------------------- Final QA (round 10) --
def test_validate_record_lookup_id_rejects_url_metachars_keeps_dotted():
    from backend.services.publish_common import validate_record_lookup_id

    for bad in ("a%2fb", "a?x=1", "a#frag", "a%b", "%2f", "../x", "a/b", "a\\b", ".", ".."):
        with pytest.raises(ValueError):
            validate_record_lookup_id(bad, label="post_id")
    assert validate_record_lookup_id("abc.def-123_~", label="post_id") == "abc.def-123_~"


def test_zernio_and_upload_post_quote_path_ids():
    from backend.services import zernio_publisher as zernio
    from backend.services import upload_post_publisher as up

    seen = {}

    class Resp:
        def __init__(self, status_code=200):
            self.status_code = status_code
            self.text = ""

        def json(self):
            return {}

    class Sess:
        def get(self, url, **kw):
            seen["get"] = url
            return Resp(404)

        def delete(self, url, **kw):
            seen["delete"] = url
            return Resp(200)

    # Ids reaching the URL passed validate_record_lookup_id; characters
    # still needing quoting (space, +, =) must be percent-encoded.
    zcfg = zernio.ZernioConfig(api_key="k", base_url="https://z.test")
    zernio.get_post_status("a.b c+d=e", config=zcfg, session=Sess())
    assert seen["get"] == "https://z.test/posts/a.b%20c%2Bd%3De"
    zernio.cancel_post("a.b c+d=e", config=zcfg, session=Sess())
    assert seen["delete"] == "https://z.test/posts/a.b%20c%2Bd%3De"

    ucfg = up.UploadPostConfig(api_key="k", base_url="https://u.test")
    up.cancel_scheduled("job 1+x", config=ucfg, session=Sess())
    assert seen["delete"] == "https://u.test/api/uploadposts/schedule/job%201%2Bx"


def test_cover_path_platform_chokepoint(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import cover

    assert cover.cover_path("p1", "clip1", "Bilibili") == cover.cover_path("p1", "clip1", "bilibili")
    assert cover.meta_path("p1", "clip1", " BILIBILI ") == cover.meta_path("p1", "clip1", "bilibili")
    assert cover.cover_path("p1", "clip1", "youtube").name == "douyin.jpg"
    assert cover.cover_path("p1", "clip1", "") == cover.cover_path("p1", "clip1", "bilibili")
    for bad in ("../evil", "..\\evil", "a/b"):
        with pytest.raises(ValueError):
            cover.cover_path("p1", "clip1", bad)
        with pytest.raises(ValueError):
            cover.meta_path("p1", "clip1", bad)


def test_catalog_proxy_fallback_http_error_no_retry(tmp_path, monkeypatch):
    import urllib.error
    import urllib.request as _ureq

    from backend.services.studio.templates import catalog

    monkeypatch.setattr(catalog.urllib.request, "getproxies", lambda: {"https": "http://127.0.0.1:7890"})
    opens = []

    class FakeOpener:
        def __init__(self, *a):
            pass

        def open(self, req, timeout=None):
            opens.append(req.full_url)
            if len(opens) == 1 and getattr(self, "_first", True):
                raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)
            raise AssertionError("HTTPError must not trigger a direct retry")

    monkeypatch.setattr(catalog.urllib.request, "build_opener", lambda *a: FakeOpener())
    req = _ureq.Request("https://example.com/catalog.json")
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        catalog._open_with_proxy_fallback(req, timeout=1.0)
    assert excinfo.value.code == 404
    assert len(opens) == 1

    # Connection-class failure still retries direct.
    opens.clear()
    calls = {"n": 0}

    class FlakyOpener:
        def open(self, req, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.URLError("proxy dead")
            return "direct-ok"

    monkeypatch.setattr(catalog.urllib.request, "build_opener", lambda *a: FlakyOpener())
    assert catalog._open_with_proxy_fallback(_ureq.Request("https://example.com/x"), timeout=1.0) == "direct-ok"
    assert calls["n"] == 2


def test_desktop_config_host_normalizes(monkeypatch):
    from backend.core.desktop_config import get_desktop_config

    cfg = get_desktop_config()
    monkeypatch.setenv("AUTOCLIP_HOST", " 127.0.0.1 ")
    assert cfg.host == "127.0.0.1"
    monkeypatch.setenv("AUTOCLIP_HOST", "")
    assert cfg.host == "127.0.0.1"
    monkeypatch.setenv("AUTOCLIP_HOST", "   ")
    assert cfg.host == "127.0.0.1"
    monkeypatch.setenv("AUTOCLIP_HOST", " 0.0.0.0 ")
    assert cfg.host == "0.0.0.0"
    for bad in (".", "..", "..."):
        monkeypatch.setenv("AUTOCLIP_HOST", bad)
        with pytest.raises(ValueError, match="AUTOCLIP_HOST"):
            _ = cfg.host


def test_legacy_put_settings_secret_encryption_error_safe_500(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    import asyncio as _asyncio

    from backend.api.v1 import settings as settings_api
    from backend.core.secret_store import SecretEncryptionError

    def boom(*_a, **_k):
        raise SecretEncryptionError("DPAPI encrypt failed secret-value-123")

    from backend.core.desktop_config import DesktopPaths

    config = settings_api.get_desktop_config()
    monkeypatch.setattr(config, "paths", DesktopPaths(
        data_dir=tmp_path, cache_dir=tmp_path / "cache", temp_dir=tmp_path / "temp",
        database_url=f"sqlite:///{tmp_path / 'autoclip.db'}"))
    monkeypatch.setenv("AUTOCLIP_HOST", "127.0.0.1")
    payload = settings_api.DesktopSettings(
        api=settings_api.ApiSettings(api_keys=settings_api.ApiKeys(dashscope="sk-real-secret-123456")))
    monkeypatch.setattr(settings_api.ai_models, "_atomic_write_json", boom)
    with pytest.raises(settings_api.HTTPException) as excinfo:
        _asyncio.run(settings_api.update_settings(payload))
    assert excinfo.value.status_code == 500
    assert "密钥加密失败" in str(excinfo.value.detail)
    assert "secret-value-123" not in str(excinfo.value.detail)


# --------------------------------------------------------- Round 11 --
def test_desktop_config_host_setter_normalizes(monkeypatch):
    import os

    from backend.core.desktop_config import get_desktop_config

    cfg = get_desktop_config()
    monkeypatch.setenv("AUTOCLIP_HOST", "127.0.0.1")
    cfg.host = " 127.0.0.1 "
    assert cfg.host == "127.0.0.1" and os.environ["AUTOCLIP_HOST"] == "127.0.0.1"
    cfg.host = ""
    assert cfg.host == "127.0.0.1" and os.environ["AUTOCLIP_HOST"] == "127.0.0.1"
    cfg.host = "   "
    assert cfg.host == "127.0.0.1"
    cfg.host = " 0.0.0.0 "
    assert cfg.host == "0.0.0.0"
    for bad in (".", "..", "...", " . "):
        with pytest.raises(ValueError, match="AUTOCLIP_HOST"):
            cfg.host = bad
        # A rejected set leaves the previous env value untouched.
        assert os.environ["AUTOCLIP_HOST"] == "0.0.0.0"


def _legacy_settings_client(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.v1 import settings as settings_api
    from backend.core.desktop_config import DesktopPaths

    config = settings_api.get_desktop_config()
    monkeypatch.setattr(config, "paths", DesktopPaths(
        data_dir=tmp_path, cache_dir=tmp_path / "cache", temp_dir=tmp_path / "temp",
        database_url=f"sqlite:///{tmp_path / 'autoclip.db'}"))
    monkeypatch.setenv("AUTOCLIP_HOST", "127.0.0.1")
    app = FastAPI()
    app.include_router(settings_api.router, prefix="/api/v1")
    return settings_api, config, TestClient(app, raise_server_exceptions=False)


def test_legacy_put_settings_host_dot_rejected_400_file_unchanged(tmp_path, monkeypatch):
    settings_api, config, client = _legacy_settings_client(tmp_path, monkeypatch)

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps(settings_api.DesktopSettings().model_dump()), encoding="utf-8")
    before = settings_file.read_bytes()

    def put_payload(host, debug_mode=False):
        payload = settings_api.DesktopSettings(
            basic=settings_api.BasicSettings(debug_mode=debug_mode),
            service=settings_api.ServiceSettings(host=host)).model_dump()
        return client.put("/api/v1/settings/", json=payload)

    # The rejected PUT also carries a distinctive sibling field (debug_mode
    # flipped on): neither it nor host may be applied in memory or on disk.
    config.debug_mode = False
    resp = put_payload(".", debug_mode=True)
    assert resp.status_code == 400, resp.text
    assert settings_file.read_bytes() == before
    assert config.host == "127.0.0.1"
    assert config.debug_mode is False
    assert client.get("/api/v1/settings/").json()["basic"]["debug_mode"] is False
    resp = client.get("/api/v1/settings/")
    assert resp.status_code == 200 and resp.json()["service"]["host"] == "127.0.0.1"

    resp = put_payload(" 127.0.0.1 ")
    assert resp.status_code == 200, resp.text
    assert client.get("/api/v1/settings/").json()["service"]["host"] == "127.0.0.1"

    resp = put_payload("")
    assert resp.status_code == 200, resp.text
    assert client.get("/api/v1/settings/").json()["service"]["host"] == "127.0.0.1"


def test_legacy_put_settings_generic_error_no_echo(tmp_path, monkeypatch, caplog):
    settings_api, _config, client = _legacy_settings_client(tmp_path, monkeypatch)

    def boom(*_a, **_k):
        raise RuntimeError("unexpected boom secret-value-123")

    monkeypatch.setattr(settings_api.ai_models, "_atomic_write_json", boom)
    payload = settings_api.DesktopSettings(
        api=settings_api.ApiSettings(api_keys=settings_api.ApiKeys(dashscope="sk-real-secret-123456"))).model_dump()
    with caplog.at_level(logging.WARNING, logger="backend.api.v1.settings"):
        resp = client.put("/api/v1/settings/", json=payload)
    assert resp.status_code == 500, resp.text
    assert "更新设置失败" in resp.text
    assert "secret-value-123" not in resp.text and "unexpected boom" not in resp.text
    # The log line carries the exception type only — never its message/secret.
    assert "RuntimeError" in caplog.text
    assert "secret-value-123" not in caplog.text and "sk-real-secret-123456" not in caplog.text
    assert "unexpected boom" not in caplog.text


def test_cover_whitespace_platform_defaults_bilibili(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import cover

    assert cover._safe_platform("   ") == "bilibili"
    assert cover._safe_platform("") == "bilibili"
    assert cover._safe_platform(None) == "bilibili"
    assert cover._safe_platform(" Bilibili ") == "bilibili"
    # Existing normalize_platform mapping for non-empty inputs is preserved.
    assert cover._safe_platform(" YouTube ") == "douyin"
    assert cover.cover_path("p1", "clip1", "   ") == cover.cover_path("p1", "clip1", "bilibili")
    assert cover.meta_path("p1", "clip1", " Bilibili ") == cover.meta_path("p1", "clip1", "bilibili")
    for bad in ("../evil", "..\\evil", "a/b"):
        with pytest.raises(ValueError):
            cover._safe_platform(bad)
        with pytest.raises(ValueError):
            cover.cover_path("p1", "clip1", bad)


def test_registry_css_string_import_and_protocol_relative_html(tmp_path):
    from backend.services.studio.templates.registry import (
        TemplateRegistryError, _page_contract, load_directory, load_shipping,
    )
    from backend.services.studio.templates.spec import HTML_TEMPLATE_IDS

    folder = _minimal_template(tmp_path / "mytpl11")

    # Main style.css: string-form absolute + protocol-relative @import.
    for style in ('@import "/abs.css"; body{}',
                  "@import '//evil.example/x.css'; body{}",
                  '@import "//evil.example/x.css"; body{}'):
        (folder / "style.css").write_text(style, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), style
    # Relative @import and data: url() stay allowed in main style.
    (folder / "style.css").write_text(
        '@import "foo.css"; body{background:url(data:image/png;base64,AAA)}', encoding="utf-8")
    _page_contract(folder)
    (folder / "style.css").write_text("body{}", encoding="utf-8")

    # Extra css gets the same string-form checks.
    for style in ('@import "/abs.css"; body{}', "@import '//evil.example/x.css'; body{}"):
        (folder / "extra.css").write_text(style, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.css" in str(excinfo.value), style
    (folder / "extra.css").write_text(
        '@import "foo.css"; body{background:url(data:image/png;base64,AAA)}', encoding="utf-8")
    _page_contract(folder)

    # Extra html: protocol-relative src=/href= (either quote style).
    for html_doc in ('<script src="//evil.example/x.js"></script>',
                     "<a href='//evil.example/x'>x</a>"):
        (folder / "extra.html").write_text(html_doc, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.html" in str(excinfo.value), html_doc
    (folder / "extra.html").write_text('<a href="foo.html">x</a>', encoding="utf-8")
    _page_contract(folder)
    (folder / "extra.html").unlink()

    # Main index.html protocol-relative refs are flagged too.
    (folder / "index.html").write_text(
        '<link href="style.css"><script src="template.js"></script>'
        '<img src="//evil.example/x.png">', encoding="utf-8")
    with pytest.raises(TemplateRegistryError) as excinfo:
        _page_contract(folder)
    assert "index.html" in str(excinfo.value)
    (folder / "index.html").write_text(
        '<link href="style.css"><script src="template.js"></script>', encoding="utf-8")
    _page_contract(folder)

    # Shipped templates still load under the widened scan.
    assert set(load_shipping()) == set(HTML_TEMPLATE_IDS)
    catalog_root = Path(__file__).resolve().parents[2] / "templates-catalog"
    if catalog_root.is_dir():
        assert len(load_directory(catalog_root)) >= 30


def test_cancel_scheduled_rejects_traversal_ids():
    from backend.services import upload_post_publisher as up

    seen = []

    class Resp:
        status_code = 200
        text = ""

        def json(self):
            return {}

    class Sess:
        def delete(self, url, **kw):
            seen.append(url)
            return Resp()

    cfg = up.UploadPostConfig(api_key="k", base_url="https://u.test")
    for bad in ("../evil", "a/b", "a\\b", ".", "..", "a%2fb", "a?x=1", "a#frag"):
        with pytest.raises(ValueError):
            up.cancel_scheduled(bad, config=cfg, session=Sess())
    assert seen == []
    # Space/plus ids are allowed by design (quote() encodes them).
    up.cancel_scheduled("job 1+x", config=cfg, session=Sess())
    assert seen == ["https://u.test/api/uploadposts/schedule/job%201%2Bx"]


def test_fetch_remote_media_http_error_no_retry(monkeypatch):
    import urllib.error

    from backend.services.studio.templates import catalog

    monkeypatch.setattr(catalog.socket, "getaddrinfo", _public_dns)
    calls = []

    class FakeOpener:
        def open(self, req, timeout=None):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)

    with pytest.raises(catalog.TemplateCatalogError, match="HTTP 404"):
        catalog.fetch_remote_media("https://example.com/poster.webp", opener=FakeOpener())
    assert len(calls) == 1


def test_packaging_html_fonts_probe_uses_allsettled_source_level():
    # Source-level shape checks; the verbatim snippet is additionally executed
    # under Node with a stubbed document.fonts (FontFaceSet) in the next test.
    from backend.services.studio import packaging_html as html

    source = Path(html.__file__).read_text(encoding="utf-8")
    assert "await Promise.allSettled(specs.map(async ([spec, text]) => {" in source
    assert "try { await document.fonts.load(spec, text); } catch (e)" in source
    assert "try { await document.fonts.ready; } catch (e)" in source


def test_packaging_html_fonts_probe_executes_and_resolves_when_a_font_rejects():
    # QoL-b: execute the verbatim evaluate snippet under Node with a stubbed
    # document.fonts whose load() rejects for one family (happy-dom would
    # need the same stub - FontFaceSet.load is not implemented there).
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable: cannot execute the fonts probe snippet")

    from backend.services.studio import packaging_html as html

    source = Path(html.__file__).read_text(encoding="utf-8")
    marker = source.index("if (!document.fonts) return;")
    start = source.rindex("async () => {", 0, marker)
    end = source.index("}''')", start) + 1
    snippet = source[start:end]
    script = (
        "globalThis.__loads = [];\n"
        "globalThis.document = { fonts: {\n"
        "  load: async (spec) => { globalThis.__loads.push(spec); "
        "if (spec.includes('Anton')) throw new Error('missing font'); },\n"
        "  ready: Promise.resolve(),\n"
        "}};\n"
        f"const probe = {snippet};\n"
        "probe().then(() => { console.log('probe-ok'); "
        "console.log('anton-loads=' + globalThis.__loads.filter((s) => s.includes('Anton')).length); })"
        ".catch((e) => { console.error(e); process.exit(1); });\n"
    )
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "probe-ok" in proc.stdout
    assert "anton-loads=1" in proc.stdout, proc.stdout

    # document.fonts.ready rejecting must also degrade to probe-ok (L3).
    ready_script = (
        "globalThis.document = { fonts: {\n"
        "  load: async (spec) => {},\n"
        "  get ready() { return Promise.reject(new Error('ready fail')); },\n"
        "}};\n"
        f"const probe = {snippet};\n"
        "probe().then(() => console.log('probe-ok'))"
        ".catch((e) => { console.error(e); process.exit(1); });\n"
    )
    proc = subprocess.run([node, "-e", ready_script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "probe-ok" in proc.stdout


def test_template_faceready_throwing_fonts_check_degrades_to_ready():
    # L2: faceReady's fallback check() call sits inside try/catch in both
    # shipping templates; a throwing fonts.check must degrade to ready=true,
    # never propagate. Executes the verbatim function under Node.
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable: cannot execute faceReady")

    root = Path(__file__).resolve().parents[2]
    for rel in ("backend/assets/templates/street/template.js",
                "backend/assets/templates/editorial/template.js"):
        text = (root / rel).read_text(encoding="utf-8")
        start = text.index("function faceReady(node, face) {")
        end = text.index("\n  }\n", start) + len("\n  }\n")
        snippet = text[start:end]
        script = (
            "globalThis.document = { fonts: { check: () => { throw new Error('check boom'); } } };\n"
            f"{snippet}\n"
            "const node = { textContent: 'Hello' };\n"
            "const r1 = faceReady(node, '16px Anton');\n"
            "document.fonts.check = () => false;\n"
            "const r2 = faceReady(node, '16px Anton');\n"
            "document.fonts = undefined;\n"
            "const r3 = faceReady(node, '16px Anton');\n"
            "console.log([r1, r2, r3].join(' '));\n"
        )
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, (rel, proc.stderr)
        assert proc.stdout.strip() == "true false true", (rel, proc.stdout)


def test_motion_pipeline_egress_guard_is_context_level_with_ws_block():
    # Source-level pin (same precedent as the fonts-probe source test):
    # motion_pipeline must register its abort guard + websocket block on the
    # BrowserContext (covers Web Workers), never page-level routing.
    from backend.services.studio import motion_pipeline as mp

    source = Path(mp.__file__).read_text(encoding="utf-8")
    assert "browser.new_context(viewport={'width': W, 'height': H}, device_scale_factor=1)" in source
    assert "context.route(" in source
    assert "context.route_web_socket(" in source
    assert "page = context.new_page()" in source
    assert "browser.new_page(" not in source
    assert "page.route(" not in source
    # Handler semantics: local schemes continue, everything else aborts.
    assert "startswith(('file://', 'data:', 'about:'))" in source
    assert "else route.abort()" in source


def test_html_overlay_egress_guard_and_script_json_escapes_are_pinned():
    # Same source-level pin pattern for the v11 html_overlay renderer:
    # context-level abort guard + websocket close, no page-level routing, and
    # every <script> JSON dump escapes "</" so embedded text cannot break out.
    from backend.services.studio.automotion.v11 import html_overlay as ho

    source = Path(ho.__file__).read_text(encoding="utf-8")
    assert "browser.new_context(viewport=" in source
    assert "context.route(" in source
    assert "context.route_web_socket(" in source
    assert "page = context.new_page()" in source
    assert "browser.new_page(" not in source
    assert 'startswith(("file://", "data:", "about:"))' in source
    assert "else route.abort()" in source
    # Every script-JSON dump except CUES (cue text is HTML-escaped markup by
    # construction via _highlight_text, pinned by the style-kit tests) goes
    # through _script_json (escapes "<", stronger than the old "</" replace)
    # — bound per dump name so swapping which dumps are escaped fails.
    # SUB_BOTTOM_PX is a plain int() interpolation, not JSON: not in the list.
    lines = source.splitlines()
    for name in ("DEFAULT_SIDE", "IS_VERTICAL", "SUB_COLLISION_MODE", "PLACEMENTS",
                 "BROLL_WINDOWS", "NATIVE_GRAPHIC_WINDOWS", "SPLIT_WINDOWS",
                 "SPLIT_SUB_TOP", "BEATS"):
        const_lines = [l for l in lines if l.startswith(f"const {name} =")]
        assert const_lines and all("_script_json(" in l for l in const_lines), name
    assert "websocket egress not blocked in html_overlay render" in source


def test_composer_and_stage5_websocket_guards_are_pinned():
    # Parity pin: the offline contexts in composer/stage5 must also close
    # websockets explicitly, not rely on offline emulation alone.
    from backend.services.studio.automotion import stage5_gate
    from backend.services.studio.automotion.composer import renderer as composer_renderer

    composer_source = Path(composer_renderer.__file__).read_text(encoding="utf-8")
    assert 'ctx.route_web_socket("**/*", lambda ws: ws.close())' in composer_source
    assert "websocket egress relies on offline emulation in composer render" in composer_source

    stage5_source = Path(stage5_gate.__file__).read_text(encoding="utf-8")
    assert 'ctx.route_web_socket("**/*", lambda ws: ws.close())' in stage5_source
    assert "websocket egress relies on offline emulation in stage5 probe" in stage5_source

    # Packaging warns (once) if neither context nor page can block websockets.
    from backend.services.studio import packaging_html as ph

    packaging_source = Path(ph.__file__).read_text(encoding="utf-8")
    assert "websocket egress not blocked in packaging render" in packaging_source


def test_packaging_warns_once_when_no_websocket_blocking_available(tmp_path, monkeypatch, caplog):
    # Executed warn-once semantics: a Playwright without route_web_socket on
    # context or page must warn exactly once per render, not per page.
    import asyncio
    import logging

    from backend.services.studio import packaging_html as html
    from backend.services.studio.templates import registry as reg

    tpl = tmp_path / "tpl"
    tpl.mkdir()
    (tpl / "index.html").write_text("<html>", encoding="utf-8")

    class FakePage:  # deliberately NO route_web_socket
        async def goto(self, _url):
            pass

        async def evaluate(self, *_a, **_k):
            return {}

        async def screenshot(self, **_k):
            return b"png"

        async def add_style_tag(self, **_k):
            pass

    pages = []

    class FakeContext:  # deliberately NO route_web_socket
        def __init__(self):
            self.new_page_calls = 0

        async def route(self, pattern, handler):
            pass

        async def new_page(self):
            self.new_page_calls += 1
            page = FakePage()
            pages.append(page)
            return page

    context = FakeContext()

    class FakeBrowser:
        async def new_context(self, **_k):
            return context

        async def new_page(self):
            raise AssertionError("context path must not use browser.new_page")

        async def close(self):
            pass

    class FakeChromium:
        async def launch(self, **_k):
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    async def fake_capture(_n, _fps, _render, _shoot, out_dir=None):
        return []

    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: FakePlaywright())
    monkeypatch.setattr("backend.services.packaging_runtime.launch_kwargs", lambda: {})
    monkeypatch.setattr(reg, "get", lambda _tid: SimpleNamespace(
        canvas=SimpleNamespace(overlay_px=(8, 8)), variables=None))
    monkeypatch.setattr(reg, "resolve_dir", lambda _tid: tpl)
    monkeypatch.setattr(html, "capture_changed", fake_capture)

    with caplog.at_level(logging.WARNING, logger=html.logger.name):
        # frame_count=2 -> two pages render; warning fires exactly once.
        assert asyncio.run(html._playwright_frames("demo", {}, 2, 30)) == []
    assert context.new_page_calls == 2
    assert len(pages) == 2 and len({id(p) for p in pages}) == 2
    warnings = [
        r for r in caplog.records
        if "websocket egress not blocked in packaging render" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING


def test_packaging_no_websocket_warning_when_page_registers_ws(tmp_path, monkeypatch, caplog):
    # Zero-warning counterpart: context lacks route_web_socket but each page
    # registers it, so websocket egress IS blocked and nothing may warn.
    import asyncio
    import logging

    from backend.services.studio import packaging_html as html
    from backend.services.studio.templates import registry as reg

    tpl = tmp_path / "tpl"
    tpl.mkdir()
    (tpl / "index.html").write_text("<html>", encoding="utf-8")

    pages = []

    class FakePage:
        def __init__(self):
            self.ws_calls = []

        async def route_web_socket(self, pattern, handler):
            self.ws_calls.append((pattern, handler))

        async def goto(self, _url):
            pass

        async def evaluate(self, *_a, **_k):
            return {}

        async def screenshot(self, **_k):
            return b"png"

        async def add_style_tag(self, **_k):
            pass

    class FakeContext:  # deliberately NO route_web_socket
        def __init__(self):
            self.new_page_calls = 0

        async def route(self, pattern, handler):
            pass

        async def new_page(self):
            self.new_page_calls += 1
            page = FakePage()
            pages.append(page)
            return page

    context = FakeContext()

    class FakeBrowser:
        async def new_context(self, **_k):
            return context

        async def new_page(self):
            raise AssertionError("context path must not use browser.new_page")

        async def close(self):
            pass

    class FakeChromium:
        async def launch(self, **_k):
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    async def fake_capture(_n, _fps, _render, _shoot, out_dir=None):
        return []

    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: FakePlaywright())
    monkeypatch.setattr("backend.services.packaging_runtime.launch_kwargs", lambda: {})
    monkeypatch.setattr(reg, "get", lambda _tid: SimpleNamespace(
        canvas=SimpleNamespace(overlay_px=(8, 8)), variables=None))
    monkeypatch.setattr(reg, "resolve_dir", lambda _tid: tpl)
    monkeypatch.setattr(html, "capture_changed", fake_capture)

    with caplog.at_level(logging.WARNING, logger=html.logger.name):
        assert asyncio.run(html._playwright_frames("demo", {}, 2, 30)) == []
    assert context.new_page_calls == 2
    assert len(pages) == 2 and len({id(p) for p in pages}) == 2
    assert all([pat for pat, _h in page.ws_calls] == ["**/*"] for page in pages)
    warnings = [
        r for r in caplog.records
        if "websocket egress not blocked in packaging render" in r.getMessage()
    ]
    assert warnings == []


# --------------------------------------------------------- Round 12 --
def test_registry_root_relative_import_url_and_no_space_imports(tmp_path):
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    folder = _minimal_template(tmp_path / "mytpl12")

    # L1: root-relative @import url(/...) rejected in main style.css too
    # (extra .css already rejected it).
    for style in ('@import url(/x.css); body{}', '@import url("/x.css"); body{}'):
        (folder / "style.css").write_text(style, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), style
    # Relative parent + data: refs stay allowed in main style.
    (folder / "style.css").write_text(
        '@import url(../fonts/x.css); body{background:url(data:image/png;base64,AAA)}', encoding="utf-8")
    _page_contract(folder)
    (folder / "style.css").write_text("body{}", encoding="utf-8")

    # L2: no-space @import forms (browsers tokenize them as valid imports).
    for style in ('@import"/x.css"; body{}', "@import'//evil.example/x.css'; body{}"):
        (folder / "style.css").write_text(style, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), style
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        (folder / "extra.css").write_text(style, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.css" in str(excinfo.value), style
    (folder / "extra.css").unlink()
    _page_contract(folder)


def test_registry_srcset_poster_and_other_attrs_protocol_relative(tmp_path):
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    folder = _minimal_template(tmp_path / "mytpl13")
    base = '<link href="style.css"><script src="template.js"></script>'

    # L3 main index.html: srcset / poster protocol-relative refs flagged.
    for snippet in ('<img srcset="//evil.example/x.png 1x">',
                    '<video poster="//evil.example/x.png"></video>'):
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), snippet
    # Root-relative srcset stays allowed; https:// srcset is caught by the
    # external-url scan with the same message (single report, no double).
    (folder / "index.html").write_text(base + '<img srcset="/local.png 1x">', encoding="utf-8")
    _page_contract(folder)
    (folder / "index.html").write_text(
        base + '<img srcset="https://evil.example/x.png 1x">', encoding="utf-8")
    with pytest.raises(TemplateRegistryError) as excinfo:
        _page_contract(folder)
    assert "index.html" in str(excinfo.value) and "不能引用外部网络资源" in str(excinfo.value)
    (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)

    # Extra HTML gets the same widened attr scan (incl. action= / data=).
    for snippet in ('<img srcset="//evil.example/x.png 1x">',
                    '<video poster="//evil.example/x.png"></video>',
                    '<form action="//evil.example/x"></form>',
                    '<object data="//evil.example/x"></object>'):
        (folder / "extra.html").write_text(snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.html" in str(excinfo.value), snippet
    (folder / "extra.html").write_text('<img srcset="/local.png 1x">', encoding="utf-8")
    _page_contract(folder)


_LEGACY_PUT_CONFIG_ATTRS = (
    "debug_mode", "host", "port", "max_memory_usage", "dashscope_api_key",
    "openai_api_key", "gemini_api_key", "siliconflow_api_key", "default_model",
    "max_tokens", "timeout", "chunk_size", "min_score_threshold",
    "max_clips_per_collection", "max_retries", "log_level",
)


def _legacy_put_payload(settings_api):
    payload_obj = settings_api.DesktopSettings(
        basic=settings_api.BasicSettings(debug_mode=True),
        service=settings_api.ServiceSettings(host="0.0.0.0", port=8765),
        api=settings_api.ApiSettings(
            api_keys=settings_api.ApiKeys(dashscope="sk-new-secret-123456"),
            api_model="other-model", api_max_tokens=1234, api_timeout=17),
        processing=settings_api.ProcessingSettings(processing_chunk_size=6000),
        logs=settings_api.LogSettings(log_level="DEBUG"),
    )
    return payload_obj.model_dump()


def test_legacy_put_settings_write_failure_leaves_in_memory_config_unchanged(tmp_path, monkeypatch):
    settings_api, config, client = _legacy_settings_client(tmp_path, monkeypatch)
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps(settings_api.DesktopSettings().model_dump()), encoding="utf-8")
    before_bytes = settings_file.read_bytes()
    before = {attr: getattr(config, attr) for attr in _LEGACY_PUT_CONFIG_ATTRS}

    def boom(*_a, **_k):
        raise RuntimeError("disk full secret-value-123")

    monkeypatch.setattr(settings_api.ai_models, "_atomic_write_json", boom)
    resp = client.put("/api/v1/settings/", json=_legacy_put_payload(settings_api))
    assert resp.status_code == 500, resp.text
    assert "更新设置失败，请重试" in resp.text
    assert "secret-value-123" not in resp.text
    assert settings_file.read_bytes() == before_bytes
    assert {attr: getattr(config, attr) for attr in _LEGACY_PUT_CONFIG_ATTRS} == before


def test_legacy_put_settings_success_applies_in_memory_after_write(tmp_path, monkeypatch):
    settings_api, config, client = _legacy_settings_client(tmp_path, monkeypatch)
    before = {attr: getattr(config, attr) for attr in _LEGACY_PUT_CONFIG_ATTRS}
    try:
        resp = client.put("/api/v1/settings/", json=_legacy_put_payload(settings_api))
        assert resp.status_code == 200, resp.text
        assert config.debug_mode is True
        assert config.host == "0.0.0.0" and config.port == 8765
        assert config.dashscope_api_key == "sk-new-secret-123456"
        assert config.default_model == "other-model"
        assert config.max_tokens == 1234 and config.timeout == 17
        assert config.chunk_size == 6000 and config.log_level == "DEBUG"
        assert (tmp_path / "settings.json").is_file()
        saved = client.get("/api/v1/settings/").json()
        assert saved["basic"]["debug_mode"] is True and saved["service"]["host"] == "0.0.0.0"
    finally:
        for attr, value in before.items():
            setattr(config, attr, value)


def test_cancel_record_route_rejects_traversal_request_id(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.v1 import publish as publish_api

    app = FastAPI()
    app.include_router(publish_api.router, prefix="/api/v1")
    client = TestClient(app, raise_server_exceptions=False)
    for suffix in ("..%5cevil", "%2e%2e%5cevil", "..%5C..%5cevil"):
        resp = client.delete(f"/api/v1/publish/upload-post/p1/records/{suffix}")
        assert resp.status_code == 400, (suffix, resp.text)


# --------------------------------------------------------- Round 13 --
def test_registry_protocol_relative_bypasses_srcset_style_meta(tmp_path):
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    folder = _minimal_template(tmp_path / "mytpl13x")
    base = '<link href="style.css"><script src="template.js"></script>'
    blocked = (
        '<img srcset="/a.png 1x, //evil.example/y.png 2x">',
        '<link rel="preload" imagesrcset="//evil.example/x.png">',
        '<link rel="preload" imagesrcset="/a.png 1x, //evil.example/y.png 2x">',
        '<meta http-equiv="refresh" content="0;url=//evil.example/x">',
        '<style>@import "//evil.example/x.css";</style>',
        '<style>body{background:url(//evil.example/x.png)}</style>',
        '<div style="background:url(//evil.example/x.png)"></div>',
    )
    for snippet in blocked:
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), snippet
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "extra.html").write_text(snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.html" in str(excinfo.value), snippet
    (folder / "extra.html").unlink()
    # Relative / root-relative / data: refs stay allowed.
    for snippet in ('<img srcset="/a.png 1x, /b.png 2x">',
                    '<style>body{background:url(/local.png)}</style>',
                    '<div style="background:url(data:image/png;base64,AAA)"></div>',
                    '<div style="background:url(/local.png)"></div>'):
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        _page_contract(folder)
    (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)


def test_registry_import_comment_between_import_and_string(tmp_path):
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    folder = _minimal_template(tmp_path / "mytpl13c")
    for style in ('@import/*c*/"/x.css"; body{}', "@import/*c*/'//evil.example/x.css'; body{}"):
        (folder / "style.css").write_text(style, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), style
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        (folder / "extra.css").write_text(style, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.css" in str(excinfo.value), style
    (folder / "extra.css").unlink()


def test_registry_data_on_attr_allowed_onclick_blocked(tmp_path):
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    folder = _minimal_template(tmp_path / "mytpl13h")
    base = '<link href="style.css"><script src="template.js"></script>'
    (folder / "index.html").write_text(base + '<div data-on="x"></div>', encoding="utf-8")
    _page_contract(folder)
    (folder / "index.html").write_text(base + '<div onclick="x()"></div>', encoding="utf-8")
    with pytest.raises(TemplateRegistryError):
        _page_contract(folder)


def test_registry_shipped_templates_still_load():
    from backend.services.studio.templates.registry import load_directory, load_shipping

    # Exact-count pins: adding a template intentionally requires updating
    # these numbers (4 builtins; 31 templates-catalog dirs, excl. _shared).
    assert len(load_shipping()) == 4
    catalog_root = Path(__file__).resolve().parents[2] / "templates-catalog"
    assert len(load_directory(catalog_root)) == 31


def test_legacy_put_settings_save_desktop_config_false_rolls_back_memory(tmp_path, monkeypatch):
    settings_api, config, client = _legacy_settings_client(tmp_path, monkeypatch)
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps(settings_api.DesktopSettings().model_dump()), encoding="utf-8")
    prior_bytes = settings_file.read_bytes()
    before = {attr: getattr(config, attr) for attr in _LEGACY_PUT_CONFIG_ATTRS}
    try:
        from backend.core import desktop_config as desktop_config_mod

        monkeypatch.setattr(desktop_config_mod, "save_desktop_config", lambda _cfg: False)
        resp = client.put("/api/v1/settings/", json=_legacy_put_payload(settings_api))
        assert resp.status_code == 500, resp.text
        assert {attr: getattr(config, attr) for attr in _LEGACY_PUT_CONFIG_ATTRS} == before
        # L3: settings.json is restored to its prior bytes, so GET (which
        # reads the file) shows the OLD values, not the rejected payload.
        assert settings_file.read_bytes() == prior_bytes
        saved = client.get("/api/v1/settings/").json()
        assert saved["basic"]["debug_mode"] is False
        assert saved["service"]["host"] == "127.0.0.1" and saved["service"]["port"] == 8000
    finally:
        for attr, value in before.items():
            setattr(config, attr, value)


def test_legacy_put_settings_setattr_failure_rolls_back_memory(tmp_path, monkeypatch):
    settings_api, config, client = _legacy_settings_client(tmp_path, monkeypatch)
    from backend.core.desktop_config import DesktopConfig

    before = {attr: getattr(config, attr) for attr in _LEGACY_PUT_CONFIG_ATTRS}
    orig_port = DesktopConfig.port

    def failing_port_setter(self, value):
        if value == 8765:
            raise RuntimeError("port setter boom")
        orig_port.fset(self, value)

    monkeypatch.setattr(DesktopConfig, "port", property(orig_port.fget, failing_port_setter))
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps(settings_api.DesktopSettings().model_dump()), encoding="utf-8")
    prior_bytes = settings_file.read_bytes()
    try:
        resp = client.put("/api/v1/settings/", json=_legacy_put_payload(settings_api))
        assert resp.status_code == 500, resp.text
        assert {attr: getattr(config, attr) for attr in _LEGACY_PUT_CONFIG_ATTRS} == before
        # L3: the setattr-failure path also restores settings.json bytes.
        assert settings_file.read_bytes() == prior_bytes
        saved = client.get("/api/v1/settings/").json()
        assert saved["basic"]["debug_mode"] is False
        assert saved["service"]["host"] == "127.0.0.1" and saved["service"]["port"] == 8000
    finally:
        restore_errors = []
        for attr, value in before.items():
            try:
                setattr(config, attr, value)
            except Exception as exc:  # collect, then assert below (loud)
                restore_errors.append((attr, exc))
        assert not restore_errors, restore_errors


# --------------------------------------------------------- Round 14 --
def test_registry_unquoted_entity_meta_quote_bypasses(tmp_path):
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    folder = _minimal_template(tmp_path / "mytpl14")
    base = '<link href="style.css"><script src="template.js"></script>'
    blocked = (
        # (a) unquoted style attribute.
        '<div style=background:url(//evil.example/x.png)>',
        # (b) unquoted srcset, later candidate protocol-relative.
        '<img srcset=/a.png,//evil.example/x.png>',
        # (c) meta refresh with quoted inner URL (both quote styles).
        '<meta content="0;url=\'//evil.example/x\'">',
        "<meta content='0;url=\"//evil.example/x\"'>",
        # (d) HTML-entity-encoded slashes decoded by browsers before parsing.
        '<div style="background:url(&#47;&#47;evil.example/x.png)"></div>',
        '<meta content="0;url=&#47;&#47;evil.example/x">',
        # Existing meta-refresh forms keep being flagged (QoL-a anchoring).
        '<meta http-equiv="refresh" content="0;url=//evil.example/x">',
        '<meta content=0;url=//evil.example/x>',
    )
    for snippet in blocked:
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), snippet
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "extra.html").write_text(snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.html" in str(excinfo.value), snippet
    (folder / "extra.html").unlink()
    # Legit refs stay allowed: unquoted/root-relative style + srcset, and
    # (QoL-a) url=// inside a non-<meta> content= attribute is not a refresh.
    for snippet in ('<div style=background:url(/local.png)>',
                    '<div style=background:url(local.png)>',
                    '<div style="background:url(/local.png)"></div>',
                    '<img srcset=/a.png,/b.png>',
                    '<div content="0;url=//evil.example/x"></div>',
                    '<div data-content="0;url=//evil.example/x"></div>',
                    '<div xcontent="0;url=//evil.example/x"></div>',
                    '<meta content="0;url=/local">'):
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        _page_contract(folder)
    (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)


def test_legacy_put_settings_false_branch_rollback_setter_failure_continues(tmp_path, monkeypatch, caplog):
    settings_api, config, client = _legacy_settings_client(tmp_path, monkeypatch)
    from backend.core import desktop_config as desktop_config_mod
    from backend.core.desktop_config import DesktopConfig

    settings_file = tmp_path / "settings.json"
    assert not settings_file.exists()
    orig_port = DesktopConfig.port
    orig_port.fset(config, 8000)
    before = {attr: getattr(config, attr) for attr in _LEGACY_PUT_CONFIG_ATTRS}
    old_port = before["port"]

    def failing_port_setter(self, value):
        # Allows the apply (8765) but raises on rollback restore (old port).
        if value == old_port:
            raise RuntimeError("port rollback boom")
        orig_port.fset(self, value)

    monkeypatch.setattr(DesktopConfig, "port", property(orig_port.fget, failing_port_setter))
    monkeypatch.setattr(desktop_config_mod, "save_desktop_config", lambda _cfg: False)
    try:
        with caplog.at_level(logging.WARNING, logger="backend.api.v1.settings"):
            resp = client.put("/api/v1/settings/", json=_legacy_put_payload(settings_api))
        # L2: rollback setter failure is logged (exception type only, no message).
        assert "settings rollback field failed" in caplog.text
        assert "RuntimeError" in caplog.text
        assert "port rollback boom" not in caplog.text
        # The save-failure 500, not the rollback setter exception.
        assert resp.status_code == 500, resp.text
        assert "保存主配置文件失败" in resp.text
        assert "port rollback boom" not in resp.text
        # Port keeps its applied value (its setter raised); all other
        # fields are still restored despite the mid-rollback failure.
        assert config.port == 8765
        for attr, value in before.items():
            if attr != "port":
                assert getattr(config, attr) == value, attr
        # L3 absent-prior branch: the just-written file is deleted again.
        assert not settings_file.exists()
        # QoL-c: with the file deleted, GET builds settings from the
        # (rolled-back) in-memory config, not the rejected payload. Port
        # keeps its applied value because its rollback setter raised.
        saved = client.get("/api/v1/settings/").json()
        assert saved["basic"]["debug_mode"] == before["debug_mode"]
        assert saved["service"]["host"] == before["host"]
        assert saved["service"]["port"] == config.port == 8765
    finally:
        # Bypass the still-monkeypatched port property; failures propagate.
        for attr, value in before.items():
            if attr == "port":
                orig_port.fset(config, value)
            else:
                setattr(config, attr, value)


# --------------------------------------------------------- Round 15 --
def test_registry_entity_encoded_https_blocked_main_and_extra(tmp_path):
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    folder = _minimal_template(tmp_path / "mytpl15https")
    base = '<link href="style.css"><script src="template.js"></script>'
    blocked = (
        '<img src="&#104;ttps://evil.example/x.png">',
        '<img src="https&#58;//evil.example/x.png">',
        '<script src="&#104;ttps://evil.example/x.js"></script>',
        '<meta content="0;url=&#104;ttps://evil.example/x">',
        # Entity-encoded https in a style attr was already caught via the
        # unescaped CSS scan; keep it pinned.
        '<div style="background:url(&#104;ttps://evil.example/x.png)"></div>',
    )
    for snippet in blocked:
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), snippet
        assert "不能引用外部网络资源" in str(excinfo.value), snippet
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "extra.html").write_text(snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.html" in str(excinfo.value), snippet
        assert "不能引用外部网络资源" in str(excinfo.value), snippet
    (folder / "extra.html").unlink()
    for snippet in ('<img src="/local.png">', '<img src="&#47;local.png">', '<a href="/local">x</a>'):
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        _page_contract(folder)
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "extra.html").write_text(snippet, encoding="utf-8")
        _page_contract(folder)
    (folder / "extra.html").unlink()
    (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)


def test_registry_meta_tag_quote_aware_and_refresh_anchor(tmp_path):
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    folder = _minimal_template(tmp_path / "mytpl15meta")
    base = '<link href="style.css"><script src="template.js"></script>'
    blocked = (
        '<meta data-x=">" content="0;url=//evil.example/x">',
        "<meta data-x='>' content=\"0;url=//evil.example/x\">",
        '<meta content=">;url=//evil.example/x">',
        # Normal meta refresh still flagged.
        '<meta http-equiv="refresh" content="0;url=//evil.example/x">',
    )
    for snippet in blocked:
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), snippet
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "extra.html").write_text(snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.html" in str(excinfo.value), snippet
    (folder / "extra.html").unlink()
    # QoL-a: only a real content= anchors a refresh; legit meta tags pass.
    allowed = (
        '<meta data-content="0;url=//evil.example/x">',
        '<meta xcontent="0;url=//evil.example/x">',
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="x" content="a>b">',
        '<meta content="0;url=/local">',
    )
    for snippet in allowed:
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        _page_contract(folder)
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "extra.html").write_text(snippet, encoding="utf-8")
        _page_contract(folder)
    (folder / "extra.html").unlink()
    (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)


def test_registry_entity_and_tab_split_javascript_blocked(tmp_path):
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    folder = _minimal_template(tmp_path / "mytpl15js")
    base = '<link href="style.css"><script src="template.js"></script>'
    blocked = (
        '<a href="java&#115;cript:alert(1)">x</a>',
        '<a href="java\tscript:alert(1)">x</a>',
        '<a href="java\nscript:alert(1)">x</a>',
        '<a href="java\rscript:alert(1)">x</a>',
        '<form action="java&#115;cript:alert(1)"><button>x</button></form>',
    )
    for snippet in blocked:
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), snippet
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "extra.html").write_text(snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.html" in str(excinfo.value), snippet
    (folder / "extra.html").unlink()
    for snippet in ('<a href="/local">x</a>', '<a href="local.html">x</a>',
                    '<a href="#top">x</a>', '<p>javascript is a language</p>'):
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        _page_contract(folder)
    (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)


def test_atomic_write_bytes_roundtrip_no_temp_leftovers(tmp_path):
    import os

    from backend.services.publish_common import atomic_write_bytes

    target = tmp_path / "sub" / "data.bin"
    atomic_write_bytes(target, b"\x00prior\xff")
    assert target.read_bytes() == b"\x00prior\xff"
    atomic_write_bytes(target, b"new")
    assert target.read_bytes() == b"new"
    assert [p.name for p in target.parent.iterdir()] == ["data.bin"]
    if os.name != "nt":
        assert target.stat().st_mode & 0o777 == 0o600


def test_legacy_put_settings_rollback_restores_prior_bytes_via_atomic_bytes(tmp_path, monkeypatch):
    settings_api, config, client = _legacy_settings_client(tmp_path, monkeypatch)
    from backend.core import desktop_config as desktop_config_mod
    from backend.services import publish_common

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps(settings_api.DesktopSettings().model_dump()), encoding="utf-8")
    prior_bytes = settings_file.read_bytes()
    before = {attr: getattr(config, attr) for attr in _LEGACY_PUT_CONFIG_ATTRS}
    real_write = publish_common.atomic_write_bytes
    calls = []

    def spy(path, payload):
        calls.append((path, payload))
        return real_write(path, payload)

    monkeypatch.setattr(publish_common, "atomic_write_bytes", spy)
    try:
        monkeypatch.setattr(desktop_config_mod, "save_desktop_config", lambda _cfg: False)
        resp = client.put("/api/v1/settings/", json=_legacy_put_payload(settings_api))
        assert resp.status_code == 500, resp.text
        # Rollback restore goes through the atomic bytes writer exactly once.
        assert calls == [(settings_file, prior_bytes)]
        assert settings_file.read_bytes() == prior_bytes
        assert all(not p.name.endswith(".tmp") for p in tmp_path.iterdir())
        assert {attr: getattr(config, attr) for attr in _LEGACY_PUT_CONFIG_ATTRS} == before
        saved = client.get("/api/v1/settings/").json()
        assert saved["basic"]["debug_mode"] is False
        assert saved["service"]["host"] == "127.0.0.1" and saved["service"]["port"] == 8000
    finally:
        for attr, value in before.items():
            setattr(config, attr, value)


# --------------------------------------------------------- Round 16 --
def test_registry_css_escapes_blocked_main_extra_inline_and_style(tmp_path):
    from backend.services.studio.templates.registry import (
        TemplateRegistryError, _css_unescape, _page_contract,
    )

    # _css_unescape pins: \/ -> /, hex + one consumed space, guards.
    assert _css_unescape(r"\/") == "/"
    assert _css_unescape(r"\2f x.css") == "/x.css"
    assert _css_unescape(r"\6c ocal.png") == "local.png"
    # Round 23: 0/surrogate/out-of-range codepoints decode to U+FFFD.
    assert _css_unescape(r"\d800 x") == "\ufffdx"
    assert _css_unescape(r"\110000 x") == "\ufffdx"

    folder = _minimal_template(tmp_path / "mytpl16css")
    base = '<link href="style.css"><script src="template.js"></script>'
    css_forms = (
        r'@import"\/x.css";',
        r'@import"\2f x.css";',
        r'body{background:url(\2f\2fevil/x.png)}',
    )
    for form in css_forms:
        # Main style.css.
        (folder / "style.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), form
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        # Extra .css shipped beside the page files.
        (folder / "extra.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.css" in str(excinfo.value), form
        (folder / "extra.css").unlink()
        # <style> body in index.html.
        (folder / "index.html").write_text(base + f"<style>{form}</style>", encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), form
        (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)

    inline_forms = (
        "<div style='@import\"\\/x.css\";'></div>",
        "<div style='@import\"\\2f x.css\";'></div>",
        r'<div style="background:url(\2f\2fevil/x.png)"></div>',
    )
    for snippet in inline_forms:
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), snippet
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "extra.html").write_text(snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.html" in str(excinfo.value), snippet
    (folder / "extra.html").unlink()
    (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)

    # Legit escapes decode to harmless relative refs and stay allowed.
    for form in (r'body{background:url(\6c ocal.png)}',
                 r'body{background:url(data:image/png;base64,\2f\2f)}',
                 r'@import"local.css";',
                 r'body{background:url(local.png)}'):
        (folder / "style.css").write_text(form, encoding="utf-8")
        _page_contract(folder)
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        (folder / "extra.css").write_text(form, encoding="utf-8")
        _page_contract(folder)
    (folder / "extra.css").unlink()
    for snippet in (r'<div style="background:url(\6c ocal.png)"></div>',
                    r'<div style="background:url(data:image/png;base64,\2f\2f)"></div>'):
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        _page_contract(folder)
    (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)


def test_legacy_put_settings_snapshot_failure_never_writes_settings_file(tmp_path, monkeypatch):
    settings_api, config, client = _legacy_settings_client(tmp_path, monkeypatch)
    from backend.core.desktop_config import DesktopConfig

    settings_file = tmp_path / "settings.json"
    orig_port = DesktopConfig.port
    orig_port.fset(config, 8000)
    before = {attr: getattr(config, attr) for attr in _LEGACY_PUT_CONFIG_ATTRS}
    settings_file.write_text(
        json.dumps(settings_api.DesktopSettings().model_dump()), encoding="utf-8")
    prior_bytes = settings_file.read_bytes()

    def raising_port_getter(self):
        raise RuntimeError("port snapshot boom secret-snapshot-123")

    # Snapshot (getattr) raises before the settings.json write below it, so
    # the write must never happen: existing bytes stay, absent stays absent.
    monkeypatch.setattr(DesktopConfig, "port", property(raising_port_getter, orig_port.fset))
    try:
        resp = client.put("/api/v1/settings/", json=_legacy_put_payload(settings_api))
        assert resp.status_code == 500, resp.text
        assert "更新设置失败，请重试" in resp.text
        assert "secret-snapshot-123" not in resp.text
        assert settings_file.read_bytes() == prior_bytes
        assert orig_port.fget(config) == before["port"]
        for attr, value in before.items():
            if attr != "port":
                assert getattr(config, attr) == value, attr
        settings_file.unlink()
        resp = client.put("/api/v1/settings/", json=_legacy_put_payload(settings_api))
        assert resp.status_code == 500, resp.text
        assert "更新设置失败，请重试" in resp.text
        assert "secret-snapshot-123" not in resp.text
        assert not settings_file.exists()
    finally:
        for attr, value in before.items():
            if attr == "port":
                orig_port.fset(config, value)
            else:
                setattr(config, attr, value)


def test_legacy_put_settings_exception_branch_rollback_setter_failure_continues(tmp_path, monkeypatch, caplog):
    settings_api, config, client = _legacy_settings_client(tmp_path, monkeypatch)
    from backend.core.desktop_config import DesktopConfig

    settings_file = tmp_path / "settings.json"
    assert not settings_file.exists()
    orig_port = DesktopConfig.port
    orig_debug = DesktopConfig.debug_mode
    orig_log = DesktopConfig.log_level
    orig_port.fset(config, 8000)
    orig_debug.fset(config, False)
    orig_log.fset(config, "INFO")
    before = {attr: getattr(config, attr) for attr in _LEGACY_PUT_CONFIG_ATTRS}
    old_debug, old_log = before["debug_mode"], before["log_level"]

    def port_setter(self, value):
        # Mid-apply failure (after debug_mode/host were already applied).
        if value == 8765:
            raise RuntimeError("port apply boom secret-apply-123")
        orig_port.fset(self, value)

    def debug_setter(self, value):
        # Allows the apply (True) but raises on rollback restore (old value).
        if value == old_debug:
            raise RuntimeError("debug rollback boom secret-rollback-456")
        orig_debug.fset(self, value)

    def log_setter(self, value):
        # Later field: allowed-if-applied, raises on rollback restore.
        if value == old_log:
            raise RuntimeError("log rollback boom secret-rollback-789")
        orig_log.fset(self, value)

    monkeypatch.setattr(DesktopConfig, "port", property(orig_port.fget, port_setter))
    monkeypatch.setattr(DesktopConfig, "debug_mode", property(orig_debug.fget, debug_setter))
    monkeypatch.setattr(DesktopConfig, "log_level", property(orig_log.fget, log_setter))
    try:
        with caplog.at_level(logging.WARNING, logger="backend.api.v1.settings"):
            resp = client.put("/api/v1/settings/", json=_legacy_put_payload(settings_api))
        # Exception branch: generic 500, not the save-failure detail and not
        # any setter exception message.
        assert resp.status_code == 500, resp.text
        assert "更新设置失败，请重试" in resp.text
        assert "保存主配置文件失败" not in resp.text
        for marker in ("secret-apply-123", "secret-rollback-456", "secret-rollback-789"):
            assert marker not in resp.text and marker not in caplog.text, marker
        # L2: both rollback setter failures warned with exception type only.
        warns = [r for r in caplog.records if "settings rollback field failed" in r.getMessage()]
        assert len(warns) == 2
        assert all("RuntimeError" in r.getMessage() for r in warns)
        # Round-17 QoL: warnings also name the field that failed to roll back.
        assert any("debug_mode" in r.getMessage() for r in warns)
        assert any("log_level" in r.getMessage() for r in warns)
        # debug_mode rollback raised -> keeps its applied value; every other
        # field is restored/unchanged despite the mid-rollback failures
        # (host, applied before the port failure, is restored after the
        # debug_mode rollback failure).
        assert config.debug_mode == True  # noqa: E712 - applied payload value
        for attr, value in before.items():
            if attr != "debug_mode":
                assert getattr(config, attr) == value, attr
        # Absent-prior branch: the just-written file is deleted again.
        assert not settings_file.exists()
        # GET reads the restored prior file, not partial in-memory state
        # (debug_mode stays applied-True in memory after its rollback
        # setter raised): seed a prior file, reset the fields whose
        # rollback setters raised, fail again via the port setter, then
        # GET must show the pre-PUT values and the file its prior bytes.
        orig_debug.fset(config, before["debug_mode"])
        orig_log.fset(config, before["log_level"])
        settings_file.write_text(
            json.dumps(settings_api.DesktopSettings().model_dump()), encoding="utf-8")
        prior_bytes = settings_file.read_bytes()
        resp = client.put("/api/v1/settings/", json=_legacy_put_payload(settings_api))
        assert resp.status_code == 500, resp.text
        assert "更新设置失败，请重试" in resp.text
        assert settings_file.read_bytes() == prior_bytes
        saved = client.get("/api/v1/settings/").json()
        assert saved["basic"]["debug_mode"] == before["debug_mode"]
        assert saved["service"]["host"] == before["host"]
        assert saved["service"]["port"] == before["port"]
    finally:
        orig_port.fset(config, before["port"])
        orig_debug.fset(config, before["debug_mode"])
        orig_log.fset(config, before["log_level"])
        for attr, value in before.items():
            if attr not in ("port", "debug_mode", "log_level"):
                setattr(config, attr, value)


def test_legacy_put_settings_file_restore_failure_warns_type_only(tmp_path, monkeypatch, caplog):
    settings_api, config, client = _legacy_settings_client(tmp_path, monkeypatch)
    from backend.core import desktop_config as desktop_config_mod
    from backend.services import publish_common

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps(settings_api.DesktopSettings().model_dump()), encoding="utf-8")
    before = {attr: getattr(config, attr) for attr in _LEGACY_PUT_CONFIG_ATTRS}

    def failing_restore(_path, _payload):
        raise RuntimeError("restore boom secret-restore-123")

    monkeypatch.setattr(publish_common, "atomic_write_bytes", failing_restore)
    monkeypatch.setattr(desktop_config_mod, "save_desktop_config", lambda _cfg: False)
    try:
        with caplog.at_level(logging.WARNING, logger="backend.api.v1.settings"):
            resp = client.put("/api/v1/settings/", json=_legacy_put_payload(settings_api))
        # File-restore failure must not mask the original save-failure 500.
        assert resp.status_code == 500, resp.text
        assert "保存主配置文件失败" in resp.text
        assert "settings rollback file restore failed" in caplog.text
        assert "settings rollback file restore failed: settings_file (RuntimeError)" in caplog.text
        assert "RuntimeError" in caplog.text
        assert "secret-restore-123" not in caplog.text and "secret-restore-123" not in resp.text
        assert {attr: getattr(config, attr) for attr in _LEGACY_PUT_CONFIG_ATTRS} == before
    finally:
        for attr, value in before.items():
            setattr(config, attr, value)


def test_atomic_write_bytes_fsyncs_temp_before_replace(tmp_path, monkeypatch):
    from backend.services import publish_common

    events = []
    monkeypatch.setattr(publish_common.os, "fsync", lambda fd: events.append("fsync"))
    orig_replace = publish_common.os.replace

    def recording_replace(src, dst):
        events.append("replace")
        return orig_replace(src, dst)

    monkeypatch.setattr(publish_common.os, "replace", recording_replace)
    target = tmp_path / "sub" / "data.bin"
    publish_common.atomic_write_bytes(target, b"\x00new\xff")
    assert "fsync" in events and "replace" in events
    assert events.index("fsync") < events.index("replace")  # temp fsynced before replace
    assert target.read_bytes() == b"\x00new\xff"
    assert [p.name for p in target.parent.iterdir()] == ["data.bin"]


# --------------------------------------------------------- Round 17 --
def test_registry_css_line_continuation_blocked_and_legit(tmp_path):
    from backend.services.studio.templates.registry import (
        _CSS_SHORT_ESCAPE_RE, TemplateRegistryError, _css_external_ref,
        _css_unescape, _page_contract, _sub_css_escapes,
    )

    # CSS line continuation: backslash + newline (CRLF as one) vanishes in
    # both the spec pass and the <=2-hex strict pass.
    assert _css_unescape("/\\\n/evil") == "//evil"
    assert _css_unescape("/\\\r\n/evil") == "//evil"
    assert _css_unescape("/\\\r/evil") == "//evil"
    assert _css_unescape("/\\\f/evil") == "//evil"
    assert _sub_css_escapes("/\\\r\n/evil", _CSS_SHORT_ESCAPE_RE) == "//evil"
    assert _css_unescape("../foo\\\nbar.png") == "../foobar.png"
    assert _css_unescape("../foo\\\r\nbar.png") == "../foobar.png"

    folder = _minimal_template(tmp_path / "mytpl17cont")
    base = '<link href="style.css"><script src="template.js"></script>'
    blocked = (
        'body{background:url("/\\\n/evil.example/x.png")}',
        'body{background:url("/\\\r\n/evil.example/x.png")}',
        'body{background:url(/\\\n/evil.example/x.png)}',
        'body{background:url(/\\\r\n/evil.example/x.png)}',
        '@import "/\\\n/evil.example/x.css";',
        'body{background:url("/\\\r/evil.example/x.png")}',
        'body{background:url("/\\\f/evil.example/x.png")}',
    )
    for form in blocked:
        assert _css_external_ref(form), form
        (folder / "style.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), form
        (folder / "style.css").write_text("body{}", encoding="utf-8")
    # Inline style attr leg: each continuation form must flag on its own.
    for continuation in ("\n", "\r\n", "\r", "\f"):
        snippet = ('<div style="background:url(/\\' + continuation
                   + '/evil.example/x.png)"></div>')
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), repr(continuation)
        (folder / "index.html").write_text(base, encoding="utf-8")
    for form in ('body{background:url(../foo\\\nbar.png)}',
                 'body{background:url(../foo\\\r\nbar.png)}'):
        (folder / "style.css").write_text(form, encoding="utf-8")
        _page_contract(folder)
        (folder / "style.css").write_text("body{}", encoding="utf-8")
    _page_contract(folder)


def test_registry_url_normalization_blocked_and_legit(tmp_path):
    from backend.services.studio.templates.registry import (
        TemplateRegistryError, _css_external_ref, _page_contract,
    )

    folder = _minimal_template(tmp_path / "mytpl17norm")
    base = '<link href="style.css"><script src="template.js"></script>'
    blocked = (
        'body{background:url("ht\ttps://evil.example/x.png")}',
        'body{background:url("/\t/evil.example/x.png")}',
        '@import"ht\ttps://evil.example/x.css";',
        'body{background:url("\x01//evil.example/x.png")}',
        '@import" \x02 https://evil.example/x.css";',
        'body{background:url( \x02https://evil.example/x.png)}',
        'body{background:url("\x01\x02//evil.example/x.png")}',
        'body{background:url(\t"https://evil.example/x.png")}',
        '@import \x01"/abs.css";',
    )
    for form in blocked:
        assert _css_external_ref(form), repr(form)
        (folder / "style.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), repr(form)
        (folder / "style.css").write_text("body{}", encoding="utf-8")
    # One inline-style form of the same bypasses.
    (folder / "index.html").write_text(
        base + "<div style='background:url(\"ht\ttps://evil.example/x.png\")'></div>",
        encoding="utf-8")
    with pytest.raises(TemplateRegistryError) as excinfo:
        _page_contract(folder)
    assert "index.html" in str(excinfo.value)
    (folder / "index.html").write_text(base, encoding="utf-8")
    # Controls: tab inside a relative path strips to a relative ref, quoted
    # root-relative and data: refs stay allowed.
    for form in ('body{background:url("../foo\tbar.png")}',
                 'body{background:url("/local.png")}',
                 'body{background:url(data:image/png;base64,xx)}'):
        assert not _css_external_ref(form), repr(form)
        (folder / "style.css").write_text(form, encoding="utf-8")
        _page_contract(folder)
        (folder / "style.css").write_text("body{}", encoding="utf-8")
    _page_contract(folder)


# --------------------------------------------------------- Round 18 --
def test_registry_html_attr_url_normalization_blocked_and_legit(tmp_path):
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    folder = _minimal_template(tmp_path / "mytpl18attr")
    base = '<link href="style.css"><script src="template.js"></script>'
    blocked = (
        '<link href="ht\ttps://evil.example/x.css">',
        '<link href="/\t/evil.example/x.css">',
        '<img src="/\t/evil.example/x.png">',
        '<script src="ht\ttps://evil.example/x.js"></script>',
        '<script src="/\t/evil.example/x.js"></script>',
        '<img srcset="/a.png 1x, /\t/evil.example/y.png 2x">',
        '<meta http-equiv="refresh" content="0;url=/\t/evil.example/x">',
        '<meta http-equiv="refresh" content="0;u\trl=//evil.example/x">',
    )
    for snippet in blocked:
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), repr(snippet)
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "extra.html").write_text(snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.html" in str(excinfo.value), repr(snippet)
    (folder / "extra.html").unlink()
    for snippet in ('<link href="/local/path">',
                    '<img src="&#47;local.png">',
                    '<a href="#anchor">x</a>',
                    '<img src="data:image/png;base64,AAA">',
                    '<img srcset="/local.png 1x">',
                    '<img srcset="local.png 1x, /b.png 2x">'):
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        _page_contract(folder)
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "extra.html").write_text(snippet, encoding="utf-8")
        _page_contract(folder)
        (folder / "extra.html").unlink()
    (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)


# --------------------------------------------------------- Round 19 --
def test_registry_backslash_and_slashless_attr_blocked_main_and_extra(tmp_path):
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    folder = _minimal_template(tmp_path / "mytpl19attr")
    base = '<link href="style.css"><script src="template.js"></script>'
    blocked = (
        r'<a href="/\evil.example/x">x</a>',
        r'<img src="/\evil.example/x.png">',
        r'<link href="/\evil.example/x.css">',
        r'<img srcset="/a.png 1x, /\evil.example/y.png 2x">',
        r'<img srcset="/a.png,//\evil.example/y.png">',
        r'<meta http-equiv="refresh" content="0;url=/\evil.example/x">',
        r'<meta http-equiv="refresh" content="0;url=\\evil.example/x">',
        '<a href="https:evil.example/x">x</a>',
        "<a href='https:evil.example/x'>x</a>",
        r'<a href="https:\\evil.example/x">x</a>',
        r'<a href="https:/\evil.example/x">x</a>',
        '<img src="https:evil.example/x.png">',
        '<form action="https:evil.example/x"><button>x</button></form>',
        # QoL-a pins: slash-less seats across attrs, unquoted / uppercase /
        # spaced-= forms.
        '<video poster="https:evil.example/x.jpg"></video>',
        '<object data="https:evil.example/x.swf"></object>',
        '<img imagesrcset="https:evil.example/y.png 2x">',
        '<meta content="https:evil.example/x">',
        '<a href=https:evil.example/x>x</a>',
        '<A HREF="HTTPS:EVIL.EXAMPLE/X">x</A>',
        '<a href = "https:evil.example/x">x</a>',
        # Single-slash https:/... resolves to https://... (WHATWG).
        '<a href="https:/evil.example/x">x</a>',
        '<link href="https:/evil.example/x.css">',
        '<object data="https:/evil.example/x.swf"></object>',
        '<video poster="https:/evil.example/x.jpg"></video>',
        '<form action="https:/evil.example/x"><button>x</button></form>',
        '<img srcset="https:/evil.example/x.png 1x">',
        '<img imagesrcset="https:/evil.example/y.png 2x">',
        '<a href="https:/\tevil.example/x">x</a>',
        # QoL-b round 21: tab right after the colon, stripped by
        # _url_normalized before the slash-less scan.
        '<a href="https:\tevil.example/x">x</a>',
        '<a href="https://evil.example/x">x</a>',
        # Later srcset/imagesrcset candidates and meta refresh,
        # slash-less and single-slash (backslash via the copies).
        '<img srcset="/a.png 1x, https:evil.example/y.png 2x">',
        '<img srcset="/a.png 1x, https:/evil.example/y.png 2x">',
        '<img imagesrcset="/a.png 1x, https:evil.example/y.png 2x">',
        '<img imagesrcset="/a.png 1x, https:/evil.example/y.png 2x">',
        r'<meta http-equiv="refresh" content="0;url=https:\evil.example/x">',
        '<meta http-equiv="refresh" content="0;url=https:evil.example/x">',
        '<meta http-equiv="refresh" content="0;url=https:/evil.example/x">',
        # L1: C0 right after '=' in an unquoted attr value.
        '<a href=\x01https:evil.example/x>x</a>',
        '<a href=\x01//evil.example/x>x</a>',
        '<a href=\x01https:/evil.example/x>x</a>',
        # HTML attr seats are not CSS-decoded: "\/" is backslash+slash
        # and still resolves as "//" (the collapse is CSS-only).
        r'<a href="\/evil.example/x">x</a>',
        # QoL-b pin: unquoted srcset, no space after the comma.
        '<img srcset=/a.png,//evil.example/x.png>',
    )
    for snippet in blocked:
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), repr(snippet)
        assert "不能引用外部网络资源" in str(excinfo.value), repr(snippet)
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "extra.html").write_text(snippet, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.html" in str(excinfo.value), repr(snippet)
        assert "不能引用外部网络资源" in str(excinfo.value), repr(snippet)
    (folder / "extra.html").unlink()
    # Controls: root-relative and Windows-style relative refs stay allowed,
    # and slash-less https: in prose (not an attr value) does not flag.
    for snippet in ('<a href="/local/path">x</a>',
                    '<link href="/local/path">',
                    r'<img src="images\foo.png">',
                    r'<link href="..\fonts\faces.css">',
                    r'<img srcset="images\foo.png 1x, /b.png 2x">',
                    '<p>Read https:foo in prose</p>',
                    '<!-- https:foo in a comment -->'):
        (folder / "index.html").write_text(base + snippet, encoding="utf-8")
        _page_contract(folder)
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "extra.html").write_text(snippet, encoding="utf-8")
        _page_contract(folder)
        (folder / "extra.html").unlink()
    (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)


def test_registry_backslash_css_blocked_main_extra_inline_and_style(tmp_path):
    from backend.services.studio.templates.registry import (
        TemplateRegistryError, _css_external_ref, _page_contract,
    )

    folder = _minimal_template(tmp_path / "mytpl19css")
    base = '<link href="style.css"><script src="template.js"></script>'
    # Round 21 decode-first: url("\\evil...") forms moved to the allowed
    # controls below (decoded "\evil" is root-relative/local); the
    # double-backslash @import forms stay blocked (root-relative import).
    css_forms = (
        r'@import "\\evil.example/x.css";',
        r'@import url("\\evil.example/x.css");',
        r'body{background:url("https:\\evil.example/x.png")}',
        r'body{background:url(https:\\evil.example/x.png)}',
        'body{background:url(https:evil.example/x.png)}',
        'body{background:url(https:/evil.example/x.png)}',
        r'body{background:url(https:\evil.example/x.png)}',
        'body{background:url("https:/evil.example/x.png")}',
        '@import "https:evil.example/x.css";',
        '@import "https:/evil.example/x.css";',
        '@import url(https:evil.example/x.css);',
        '@import url(https:/evil.example/x.css);',
        r'body{background:url("https\3a evil.example/x.png")}',
    )
    for form in css_forms:
        assert _css_external_ref(form), repr(form)
        (folder / "style.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), repr(form)
        assert "不能引用外部网络资源" in str(excinfo.value), repr(form)
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        (folder / "extra.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.css" in str(excinfo.value), repr(form)
        (folder / "extra.css").unlink()
        (folder / "index.html").write_text(base + f"<style>{form}</style>", encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), repr(form)
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "index.html").write_text(
            base + f"<div style='{form}'></div>", encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), repr(form)
        (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)
    # Round 21 flips (decode-first bn copies, browser-true): CSS source
    # "\\evil" decodes to "\evil" -> root-relative "/evil" for url()
    # (local file, not external), and "\evil" in an @import string
    # decodes via the \e hex escape to a relative ref. Both were
    # blocked only by the dropped bn(raw) copy.
    for form in ('body{background:url(/local.png)}',
                 r'body{background:url("\/local.png")}',
                 r'body{background:url(\/local.png)}',
                 r'body{background:url("\\evil.example/x.png")}',
                 r'body{background:url(\\evil.example/x.png)}',
                 r'@import "\evil.example/x.css";',
                 r'body{background:url(images\foo.png)}',
                 r'body{background:url(../fonts\faces.css)}',
                 r'@import "local.css";',
                 r'@import/*c*/"local.css";'):
        assert not _css_external_ref(form), repr(form)
        (folder / "style.css").write_text(form, encoding="utf-8")
        _page_contract(folder)
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        (folder / "extra.css").write_text(form, encoding="utf-8")
        _page_contract(folder)
        (folder / "extra.css").unlink()
        (folder / "index.html").write_text(base + f"<style>{form}</style>", encoding="utf-8")
        _page_contract(folder)
        (folder / "index.html").write_text(
            base + f"<div style='{form}'></div>", encoding="utf-8")
        _page_contract(folder)
        (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)


def test_registry_import_comment_then_c0_blocked(tmp_path):
    from backend.services.studio.templates.registry import (
        TemplateRegistryError, _css_external_ref, _page_contract,
    )

    folder = _minimal_template(tmp_path / "mytpl19c0")
    blocked = (
        '@import/*c*/\x01"/abs.css";',
        '@import/*c*/\x01\x02"//evil.example/x.css";',
        '@import /*c*/ \x01"/abs.css";',
    )
    for form in blocked:
        assert _css_external_ref(form), repr(form)
        (folder / "style.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), repr(form)
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        (folder / "extra.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.css" in str(excinfo.value), repr(form)
        (folder / "extra.css").unlink()
    assert not _css_external_ref('@import/*c*/"local.css";')
    (folder / "style.css").write_text('@import/*c*/"local.css";', encoding="utf-8")
    _page_contract(folder)
    (folder / "style.css").write_text("body{}", encoding="utf-8")
    _page_contract(folder)


# --------------------------------------------------------- Round 20 --
def test_registry_css_escaped_slash_legit_and_blocked_evil(tmp_path):
    from backend.services.studio.templates.registry import (
        TemplateRegistryError, _css_external_ref, _page_contract,
    )

    folder = _minimal_template(tmp_path / "mytpl20css")
    base = '<link href="style.css"><script src="template.js"></script>'
    # CSS-escaped "\/" decodes to a single slash: a root-relative
    # url("/local.png") through the escape stays allowed everywhere.
    # Round 21: CSS source "\\evil" decodes to "\evil" -> "/evil"
    # root-relative for url() (local, allowed; was blocked only by the
    # dropped bn(raw) copy -- see the round-21 test for "\\/evil").
    for form in (r'body{background:url("\/local.png")}',
                 r'body{background:url(\/local.png)}',
                 r'body{background:url("\\evil.example/x.png")}'):
        assert not _css_external_ref(form), repr(form)
        (folder / "style.css").write_text(form, encoding="utf-8")
        _page_contract(folder)
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        (folder / "index.html").write_text(
            base + f"<div style='{form}'></div>", encoding="utf-8")
        _page_contract(folder)
        (folder / "index.html").write_text(base + f"<style>{form}</style>", encoding="utf-8")
        _page_contract(folder)
        (folder / "index.html").write_text(base, encoding="utf-8")
    # An escaped-slash absolute @import stays blocked ("/abs.css"
    # semantics unchanged). (Round 21: url("\\evil...") moved to the
    # allowed loop above -- decode-first bn copies.)
    for form in (r'@import "\/abs.css";',
                 r'@import url(\/abs.css);'):
        assert _css_external_ref(form), repr(form)
        (folder / "style.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), repr(form)
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        (folder / "index.html").write_text(
            base + f"<div style='{form}'></div>", encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), repr(form)
        (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)


# --------------------------------------------------------- Round 21 --
def test_registry_css_double_backslash_slash_collapse_blocked_all_seats(tmp_path):
    from backend.services.studio.templates.registry import (
        TemplateRegistryError, _css_external_ref, _page_contract,
    )

    folder = _minimal_template(tmp_path / "mytpl21css")
    base = '<link href="style.css"><script src="template.js"></script>'
    # L1 pins: CSS source "\\/..." decodes to "\/...", which URL-parses
    # (backslash as slash for special schemes) to "//host" -- blocked in
    # ALL FOUR CSS seats. "\\/local.png" is likewise "//local.png".
    for form in (r'body{background:url("\\/evil.example/x.png")}',
                 r'body{background:url("\\/local.png")}'):
        assert _css_external_ref(form), repr(form)
        (folder / "style.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), repr(form)
        assert "不能引用外部网络资源" in str(excinfo.value), repr(form)
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        (folder / "extra.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.css" in str(excinfo.value), repr(form)
        (folder / "extra.css").unlink()
        (folder / "index.html").write_text(base + f"<style>{form}</style>", encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), repr(form)
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "index.html").write_text(
            base + f"<div style='{form}'></div>", encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), repr(form)
        (folder / "index.html").write_text(base, encoding="utf-8")
    _page_contract(folder)
    # Decode-first pins that stay blocked: double-backslash @import
    # decodes to "\evil..." -> bn "/evil..." root-relative @import;
    # url(https:\\evil) decodes to "https:\evil" -> bn "https:/evil"
    # single-slash slash-less scheme.
    for form in (r'@import "\\evil.example/x.css";',
                 r'body{background:url(https:\\evil.example/x.png)}'):
        assert _css_external_ref(form), repr(form)
        (folder / "style.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), repr(form)
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        # Round 23 QoL-c: extra.css seat for this second (decode-first) loop.
        (folder / "extra.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.css" in str(excinfo.value), repr(form)
        (folder / "extra.css").unlink()
        (folder / "index.html").write_text(base + f"<style>{form}</style>", encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), repr(form)
        (folder / "index.html").write_text(base, encoding="utf-8")
        (folder / "index.html").write_text(
            base + f"<div style='{form}'></div>", encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), repr(form)
        (folder / "index.html").write_text(base, encoding="utf-8")
    # L2: literal NUL probe passes the contract (browsers map NUL to
    # U+FFFD, a relative ref); a backslash elsewhere in the sheet must
    # not turn the NUL into "/" via the bn placeholder.
    nul_probe = ('a{background:url(images\\foo.png)} '
                 'b{background:url(\x00/evil.example/x.png)}')
    assert not _css_external_ref(nul_probe), repr(nul_probe)
    (folder / "style.css").write_text(nul_probe, encoding="utf-8")
    _page_contract(folder)
    (folder / "style.css").write_text("body{}", encoding="utf-8")
    (folder / "extra.css").write_text(nul_probe, encoding="utf-8")
    _page_contract(folder)
    (folder / "extra.css").unlink()
    _page_contract(folder)


# --------------------------------------------------------- Round 22 --
def test_registry_nul_fffd_normalized_copy_passes_and_controls_blocked(tmp_path):
    from backend.services.studio.templates.registry import (
        TemplateRegistryError, _css_external_ref, _page_contract,
    )

    folder = _minimal_template(tmp_path / "mytpl22nul")
    base = '<link href="style.css"><script src="template.js"></script>'
    # NUL -> U+FFFD preprocessing in _url_normalized: both refs are
    # relative in browsers, so neither the raw nor normalized copy flags.
    nul_import = '@import "\x00/evil.css";'
    nul_url = 'body{background:url("\x00//evil.example/x.png")}'
    assert not _css_external_ref(nul_import), repr(nul_import)
    assert not _css_external_ref(nul_url), repr(nul_url)
    (folder / "style.css").write_text(nul_import, encoding="utf-8")
    _page_contract(folder)
    (folder / "style.css").write_text("body{}", encoding="utf-8")
    (folder / "extra.css").write_text(nul_import, encoding="utf-8")
    _page_contract(folder)
    (folder / "extra.css").unlink()
    (folder / "style.css").write_text(nul_url, encoding="utf-8")
    _page_contract(folder)
    (folder / "style.css").write_text("body{}", encoding="utf-8")
    (folder / "index.html").write_text(
        base + f"<div style='{nul_url}'></div>", encoding="utf-8")
    _page_contract(folder)
    (folder / "index.html").write_text(base, encoding="utf-8")
    # Controls still blocked: plain //, C0-stripped // (\x01 is not
    # NUL, so the [\x00-\x20] strip still flags it), root-relative import.
    for form in ('body{background:url("//evil.example/x.png")}',
                 'body{background:url("\x01//evil.example/x.png")}',
                 '@import "/abs.css";'):
        assert _css_external_ref(form), repr(form)
        (folder / "style.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), repr(form)
        assert "不能引用外部网络资源" in str(excinfo.value), repr(form)
        (folder / "style.css").write_text("body{}", encoding="utf-8")
    _page_contract(folder)


# --------------------------------------------------------- Round 23 --
def test_registry_css_nul_backslash_and_hex_fffd_pass_controls_blocked(tmp_path):
    from backend.services.studio.templates.registry import (
        _CSS_SHORT_ESCAPE_RE, TemplateRegistryError, _css_external_ref,
        _css_unescape, _page_contract, _sub_css_escapes,
    )

    # L2 pins: 0 decodes to U+FFFD in both passes (short pass asserted);
    # surrogate/out-of-range are spec-pass only (impossible in ≤2 digits).
    assert _css_unescape(r"\0/evil.css") == "\ufffd/evil.css"
    assert _sub_css_escapes(r"\0/evil.css", _CSS_SHORT_ESCAPE_RE) == "\ufffd/evil.css"
    assert _css_unescape(r"\d800 x") == "\ufffdx"
    assert _css_unescape(r"\110000 x") == "\ufffdx"

    folder = _minimal_template(tmp_path / "mytpl23css")
    # L1: a backslash elsewhere must not turn a literal NUL into "//" in the
    # bn copy (NUL -> U+FFFD relative); same for a NUL-led @import.
    allowed = (
        'a{background:url(images\\foo.png)} '
        'b{background:url("\x00//evil.example/x.png")}',
        'a{background:url(images\\foo.png)} @import "\x00/evil.css";',
        # Bare NUL forms (no backslash elsewhere in the sheet).
        '@import "\x00/evil.css";',
        'body{background:url("\x00//evil.example/x.png")}',
        # L2: hex escapes to 0/surrogate decode to U+FFFD-relative refs.
        r'@import "\0/evil.css";',
        r'body{background:url("\0//evil.example/x.png")}',
        r'body{background:url("\d800/evil.example/x.png")}',
        r'body{background:url("\110000/evil.example/x.png")}',
        r'@import "\110000/evil.css";',
    )
    for form in allowed:
        assert not _css_external_ref(form), repr(form)
        (folder / "style.css").write_text(form, encoding="utf-8")
        _page_contract(folder)
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        (folder / "extra.css").write_text(form, encoding="utf-8")
        _page_contract(folder)
        (folder / "extra.css").unlink()
        _page_contract(folder)
        (folder / "index.html").write_text(
            '<link href="style.css"><script src="template.js"></script>'
            f"<style>{form}</style>", encoding="utf-8")
        _page_contract(folder)
        (folder / "index.html").write_text(
            '<link href="style.css"><script src="template.js"></script>'
            f"<div style='{form}'></div>", encoding="utf-8")
        _page_contract(folder)
        (folder / "index.html").write_text(
            '<link href="style.css"><script src="template.js"></script>',
            encoding="utf-8")
        _page_contract(folder)
    # Round-21 decoded-first semantics unchanged: url("\\evil") decodes to
    # root-relative "/evil" (local, allowed); @import "\\evil" stays blocked.
    assert not _css_external_ref(r'body{background:url("\\evil.example/x.png")}')
    assert _css_external_ref(r'@import "\\evil.example/x.css";')
    # Controls still blocked, incl. the C0-strip path with a backslash
    # elsewhere, and QoL-c colon-tab pin (https:<TAB>evil...) at style.css.
    for form in ('body{background:url("//evil.example/x.png")}',
                 'body{background:url("\x01//evil.example/x.png")}',
                 'a{background:url(images\\foo.png)} '
                 'b{background:url("\x01//evil.example/x.png")}',
                 'body{background:url(https:\tevil.example/x.png)}'):
        assert _css_external_ref(form), repr(form)
        (folder / "style.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "style.css" in str(excinfo.value), repr(form)
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        (folder / "extra.css").write_text(form, encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "extra.css" in str(excinfo.value), repr(form)
        (folder / "extra.css").unlink()
        _page_contract(folder)
        (folder / "index.html").write_text(
            '<link href="style.css"><script src="template.js"></script>'
            f"<style>{form}</style>", encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), repr(form)
        (folder / "index.html").write_text(
            '<link href="style.css"><script src="template.js"></script>'
            f"<div style='{form}'></div>", encoding="utf-8")
        with pytest.raises(TemplateRegistryError) as excinfo:
            _page_contract(folder)
        assert "index.html" in str(excinfo.value), repr(form)
        (folder / "index.html").write_text(
            '<link href="style.css"><script src="template.js"></script>',
            encoding="utf-8")
        _page_contract(folder)
    _page_contract(folder)
