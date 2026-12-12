"""Round-6 backend fixes: DPAPI mirror/narration, record-id mapping,
remote-media proxy, corrupt manifest, GET key leak, template egress,
bilibili redirects, zernio cancel, bump_version encoding, AUTOCLIP_HOST."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.core import secret_store

DPAPI = secret_store.dpapi_available()
needs_dpapi = pytest.mark.skipif(not DPAPI, reason="DPAPI only on Windows")
ROOT = Path(__file__).resolve().parents[2]


def _data_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOCLIP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTOCLIP_APP_DIR", str(tmp_path))


# ------------------------------------------------------------------- H1 ---
@needs_dpapi
def test_analysis_preferences_mirror_keeps_dpapi(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import ai_model_settings as ai
    from backend.services.studio import analysis_preferences as ap

    monkeypatch.setattr(ai, "migrate_legacy", lambda: ai.ModelSettings())
    ai.save(ai.ModelSettings(
        connections=[ai.Connection(id="one", name="A", provider="openai",
                                   base_url="https://one.example/v1", api_key="sk-mirror-secret")],
        analysis=ai.Assignment(connection_id="one", model="m1"),
    ))
    assert "dpapi:" in ai.path().read_text(encoding="utf-8")
    ap.save(ap.AnalysisPreferences(analysis_mode="visual", allow_visual_screening=True))
    raw = ai.path().read_text(encoding="utf-8")
    assert "dpapi:" in raw
    assert "sk-mirror-secret" not in raw
    loaded = ai.load()
    assert loaded.connections[0].api_key == "sk-mirror-secret"
    assert loaded.analysis_mode == "visual"


# ------------------------------------------------------------------- H2 ---
@needs_dpapi
def test_narration_direct_llm_decrypts_file_key(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import ai_model_settings as ai
    from backend.services import narration

    monkeypatch.setattr(ai, "migrate_legacy", lambda: ai.ModelSettings())
    ai.save(ai.ModelSettings(
        connections=[ai.Connection(id="one", name="A", provider="openai",
                                   base_url="https://one.example/v1", api_key="sk-narr-secret")],
        analysis=ai.Assignment(connection_id="one", model="m1"),
    ))
    assert "dpapi:" in ai.path().read_text(encoding="utf-8")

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
        seen.append(req.get_header("Authorization"))
        if str(req.full_url).endswith("/models"):
            return _Resp({"data": [{"id": "m1"}]})
        return _Resp({"choices": [{"message": {"content": '{"ok": true}'}}]})

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    out = narration._direct_llm_json("prompt", {"x": 1})
    assert out == {"ok": True}
    assert seen and all(h == "Bearer sk-narr-secret" for h in seen)


# ------------------------------------------------------------------- H3 ---
class _Resp200:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload
        self.text = ""

    def json(self):
        return self._payload


class _PostSession:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def post(self, url, **kw):
        self.calls.append((url, kw))
        return _Resp200(self.payload)


def test_dotted_server_request_id_maps_record_and_warns(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.core.path_utils import get_project_directory
    from backend.services import upload_post_publisher as up
    from backend.services.publish_common import safe_record_segment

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
    result = up.publish_clip(
        up.PublishRequest("p1", "2", ["tiktok"]), config=cfg,
        session=_PostSession({"success": True, "request_id": "srv.123.abc", "job_id": "j1"}))
    assert result["ok"] is True and result["request_id"] == "srv.123.abc"
    assert "warning" in result and "请勿重复提交" in result["warning"]
    record_path = up.records_dir("p1") / f"{safe_record_segment('srv.123.abc')}.json"
    assert record_path.exists()
    assert json.loads(record_path.read_text(encoding="utf-8"))["request_id"] == "srv.123.abc"
    # Route-supplied traversal ids still rejected strictly.
    with pytest.raises(ValueError):
        up.cancel_record("p1", "..\\..\\evil")


def test_publish_record_valueerror_after_accept_warns(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import upload_post_publisher as up

    monkeypatch.setattr(up, "_write_record",
                        lambda *_a: (_ for _ in ()).throw(ValueError("bad id")))
    # Reuse the dotted-id publish path but force the writer to raise.
    from backend.core.path_utils import get_project_directory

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
    result = up.publish_clip(up.PublishRequest("p1", "2", ["tiktok"]), config=cfg,
                             session=_PostSession({"success": True, "request_id": "srv-9"}))
    assert result["ok"] is True
    assert "本地写入记录失败" in result["warning"]


# ------------------------------------------------------------------- H4 ---
def test_store_facade_exports_pipeline_locks():
    from backend.services.studio import store
    from backend.services.studio.store_parts import locking

    assert store._pipeline_lock_path is locking._pipeline_lock_path
    assert store._pipeline_locks is locking._pipeline_locks
    assert store._pipeline_locks_guard is locking._pipeline_locks_guard
    assert store.pipeline_lock is locking.pipeline_lock


# ------------------------------------------------------------------- M1 ---
def _public_dns(*_a, **_k):
    return [(2, 1, 6, "", ("93.184.216.34", 443))]


def test_remote_media_blocks_private_literal_hosts(monkeypatch):
    from backend.services.studio.templates import catalog

    monkeypatch.setattr(catalog.socket, "getaddrinfo", _public_dns)
    for url in ("https://127.0.0.1/poster.webp", "https://192.168.1.5/poster.webp",
                "https://169.254.169.254/poster.webp", "https://localhost/poster.webp",
                "https://sub.localhost/poster.webp", "https://10.0.0.1/poster.webp"):
        assert catalog._allowed_url(url) is False
        with pytest.raises(catalog.TemplateCatalogError):
            catalog.fetch_remote_media(url)
    # Hostname resolving to a private IP is blocked too.
    monkeypatch.setattr(catalog.socket, "getaddrinfo",
                        lambda *a, **k: [(2, 1, 6, "", ("192.168.0.9", 443))])
    with pytest.raises(catalog.TemplateCatalogError):
        catalog.fetch_remote_media("https://example.com/poster.webp")
    # CatalogEntry validation rejects private poster urls.
    with pytest.raises(Exception):
        catalog.CatalogEntry(
            id="t1", version="1.0.0", name={"zh": "t", "en": "t"}, sha256="a" * 64,
            download_url="https://example.com/t.zip", poster_url="https://127.0.0.1/p.webp")


def test_remote_media_redirect_to_private_blocked(monkeypatch):
    from backend.services.studio.templates import catalog

    monkeypatch.setattr(catalog.socket, "getaddrinfo", _public_dns)
    handler = catalog._LimitedRedirectHandler()
    # Stdlib order: (req, fp, code, msg, headers, newurl).
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://192.168.1.1/x.webp") is None
    assert handler.redirect_request(None, None, 302, "Found", {}, "http://example.com/x.webp") is None
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://127.0.0.1/x.webp") is None


def test_remote_media_suffix_type_and_proxy_headers(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.v1.studio_routes.templates import router
    from backend.services.studio.templates import catalog

    monkeypatch.setattr(catalog.socket, "getaddrinfo", _public_dns)
    assert catalog._remote_media_suffix_type("https://e.com/a.gif") == "image/gif"
    assert catalog._remote_media_suffix_type("https://e.com/a.mov") == "video/quicktime"
    assert catalog._remote_media_suffix_type("https://e.com/a.png") == "image/png"

    class FakeResp:
        headers = {"Content-Type": "text/html"}

        def read(self, _n=-1):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    class FakeOpener:
        def open(self, _req, timeout=None):
            resp = FakeResp()
            resp.read = lambda _n=-1: b"poster" if not getattr(resp, "_done", False) else b""
            orig = resp.read

            def _read(n=-1, _orig=orig, _r=resp):
                if getattr(_r, "_done", False):
                    return b""
                _r._done = True
                return b"poster"

            resp.read = _read
            return resp

    body, ctype = catalog.fetch_remote_media(
        "https://example.com/poster.webp", opener=FakeOpener())
    assert body == b"poster" and ctype == "image/webp"


def test_remote_media_route_security_headers(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.v1.studio_routes.templates import router
    from backend.services.studio.templates import catalog

    manifest = catalog.CatalogManifest(schema_version=1, templates=[catalog.CatalogEntry(
        id="t1", version="1.0.0", name={"zh": "t", "en": "t"}, sha256="a" * 64,
        download_url="https://example.com/t.zip", poster_url="https://example.com/poster.webp")])
    monkeypatch.setattr(catalog, "read_cached_catalog", lambda **_k: (manifest, {}))
    monkeypatch.setattr(catalog, "fetch_remote_media", lambda url: (b"bytes", "image/webp"))
    app = FastAPI()
    app.include_router(router, prefix="/studio")
    resp = TestClient(app, raise_server_exceptions=False).get(
        "/studio/templates/remote-media", params={"url": "https://example.com/poster.webp"})
    assert resp.status_code == 200
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-security-policy"] == "sandbox"


# ------------------------------------------------------------------- M2 ---
def test_corrupt_manifest_falls_back_to_source_srt(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import publish_export as pe

    monkeypatch.setattr(pe, "load_srt_chunks",
                        lambda _p: (_ for _ in ()).throw(ValueError("corrupt manifest")))
    src = tmp_path / "src.srt"
    monkeypatch.setattr(pe, "find_source_srt", lambda _pid: src)
    monkeypatch.setattr("backend.utils.text_processor.TextProcessor.parse_srt",
                        lambda _p: [{"text": "hello"}])
    assert pe._load_srt_entries("p1") == [{"text": "hello"}]


# ------------------------------------------------------------------- M3 ---
def test_workflow_release_create_targets_staging_sha():
    text = (ROOT / ".github" / "workflows" / "fork-upstream-sync.yml").read_text(encoding="utf-8")
    assert '--target "$STAGING_SHA"' in text
    assert 'gh release upload "$TAG" "${ASSETS[@]}" --clobber' in text


def test_workflow_sync_cadence_and_ff_lease_wiring_are_pinned():
    # Static pins (same style as above): a future edit reverting the 12-hour
    # cadence or the base_sha/lease FF wiring must fail here, not as a
    # post-publish failure email.
    text = (ROOT / ".github" / "workflows" / "fork-upstream-sync.yml").read_text(encoding="utf-8")
    worker_toml = (ROOT / "fork-sync-worker" / "wrangler.toml").read_text(encoding="utf-8")
    assert 'crons = ["17 */12 * * *"]' in worker_toml
    # No in-fork schedule trigger: parsed-YAML check catches block/flow/quoted
    # key forms alike (cadence lives in the worker only). PyYAML is guaranteed
    # in CI (uvicorn[standard] dependency) and in the bundled desktop Python.
    import yaml

    # Duplicate top-level on: (quoted, space-colon, or file-start forms) would
    # let a safe_load last-wins/first-wins collapse hide a schedule trigger.
    import re

    assert len(re.findall(r'(?im)^(?:&\S+\s+)?["\']?on["\']?\s*:', text)) == 1, "exactly one top-level on: key"
    # Syntactic duplicate check covering forms the regex misses (tags !!bool,
    # anchors, explicit ? keys; tagged/explicit single spellings fail closed
    # at the regex count above, a single anchored &a on: passes by design,
    # duplicates of any of them are caught here): exactly one top-level
    # key resolving to YAML-1.1 bool-true/"on", no top-level merge key, and no
    # duplicate keys or merge keys anywhere in the on: subtree.
    root_node = yaml.compose(text)
    assert isinstance(root_node, yaml.MappingNode), "workflow must be a top-level mapping"
    true_keys = [
        k for k, _v in root_node.value
        if isinstance(k, yaml.ScalarNode)
        and ((k.tag == "tag:yaml.org,2002:bool" and k.value.lower() in ("true", "on", "yes", "y"))
             or (k.tag == "tag:yaml.org,2002:str" and k.value == "on"))
    ]
    assert len(true_keys) == 1, "exactly one top-level on key (compose)"
    assert all(k.value != "<<" for k, _v in root_node.value), "no top-level merge key"

    _seen: set[int] = set()
    _stack: set[int] = set()

    def _walk(node):
        # Compose resolves aliases to the same node object. An ancestor-stack
        # check catches true alias cycles (node reachable from itself) with a
        # clean assertion; the visited-set stops alias-DAG blowup while dup
        # detection is preserved (each distinct node validated once).
        if id(node) in _stack:
            raise AssertionError("cyclic alias in on: subtree")
        if id(node) in _seen:
            return
        _seen.add(id(node))
        _stack.add(id(node))
        try:
            if isinstance(node, yaml.MappingNode):
                assert all(isinstance(k, yaml.ScalarNode) for k, _v in node.value), "keys in on: subtree must be scalars"
                assert all(k.tag == "tag:yaml.org,2002:str" for k, _v in node.value), "non-string key tag in on: subtree"
                sigs = [(k.tag, k.value if isinstance(k, yaml.ScalarNode) else repr(k)) for k, _v in node.value]
                assert len(sigs) == len(set(sigs)), "duplicate key in on: subtree"
                assert all(sig[1] != "<<" for sig in sigs), "merge key in on: subtree"
                for _k, v in node.value:
                    _walk(_k)
                    _walk(v)
            elif isinstance(node, yaml.SequenceNode):
                for item in node.value:
                    _walk(item)
        finally:
            _stack.discard(id(node))

    on_node = next((v for k, v in root_node.value if k in true_keys), None)
    if on_node is not None:
        _walk(on_node)

    # safe_load runs after the compose walk so cyclic keys fail with the
    # clean cyclic-alias assertion above instead of a ConstructorError.
    # Collection nodes as top-level keys are never valid workflow keys;
    # reject them here with a clear message instead of at safe_load.
    assert all(isinstance(k, yaml.ScalarNode) for k, _v in root_node.value), "top-level workflow keys must be scalars"
    # Tag allowlist: binary/int/custom-tagged keys construct to non-str values
    # and would evade the (tag, value) sig dedupe; only str keys are valid
    # workflow keys, plus the bool-tagged YAML-1.1 `on:` key itself.
    def _key_tag_ok(k, *, allow_bool):
        if k.tag == "tag:yaml.org,2002:str":
            return True
        return bool(allow_bool and k.tag == "tag:yaml.org,2002:bool"
                    and k.value.lower() in ("true", "on", "yes", "y"))

    assert all(_key_tag_ok(k, allow_bool=True) for k, _v in root_node.value), "exotic top-level key tag"
    _top_sigs = [(k.tag, k.value) for k, _v in root_node.value]
    assert len(_top_sigs) == len(set(_top_sigs)), "duplicate top-level workflow keys"
    doc = yaml.safe_load(text)

    def _on_keys(value):
        if value is None:
            return set()
        if isinstance(value, str):
            return {value}
        if isinstance(value, list):
            return set(value)
        if isinstance(value, dict):
            return set(value.keys())
        return {value}  # int/bool scalar: fail the keys assert, don't crash

    # Union over both the YAML-1.1 boolean True key and the quoted "on" key.
    assert _on_keys(doc.get(True)) | _on_keys(doc.get("on")) == {"workflow_dispatch"}, "trigger keys must be exactly {workflow_dispatch}"
    # Shape pin: scalar/list/null trigger forms pass the keys assert while
    # silently dropping inputs.force_release (manual force-release no-ops).
    trig = doc.get(True) or doc.get("on")
    assert isinstance(trig, dict), "on trigger must be a mapping"
    wd = trig.get("workflow_dispatch")
    if wd is None:
        wd = {}
    assert isinstance(wd, dict), "workflow_dispatch trigger must be a mapping"
    inputs = wd.get("inputs")
    if inputs is None:
        inputs = {}
    assert isinstance(inputs, dict), "workflow_dispatch inputs must be a mapping"
    fr = inputs.get("force_release")
    if fr is None:
        fr = {}
    assert isinstance(fr, dict) and fr.get("type") == "boolean" and fr.get("default") is False, "inputs.force_release must be boolean default false"
    assert "\n  schedule:" not in text, "no schedule trigger (block form)"
    assert "schedule: [" not in text and "{schedule:" not in text, "no schedule trigger (flow form)"
    assert "base_sha: ${{ steps.decide.outputs.base_sha }}" in text
    assert 'echo "base_sha=$(cat "$RUNNER_TEMP/fork-sync/base-sha")" >> "$GITHUB_OUTPUT"' in text
    assert "BASE_SHA: ${{ needs.sync.outputs.base_sha }}" in text
    # Guard must run before the fetch/compare, lease push after it — search
    # only within the FF step, and require each pinned string exactly once
    # there so an in-step comment quoting one cannot mask a reorder.
    ff_start = text.index("- name: Fast-forward youtube-graft-main to the built SHA")
    ff_end = text.find("\n      - name:", ff_start)
    ff_step = text[ff_start:ff_end if ff_end != -1 else len(text)]
    guard_at = ff_step.index('[ -z "$BASE_SHA" ]')
    fetch_at = ff_step.index("git fetch --depth=1 origin youtube-graft-main")
    lease_at = ff_step.index("--force-with-lease=youtube-graft-main:$BASE_SHA")
    assert ff_step.count('[ -z "$BASE_SHA" ]') == 1
    assert ff_step.count("git fetch --depth=1 origin youtube-graft-main") == 1
    assert ff_step.count("--force-with-lease=youtube-graft-main:$BASE_SHA") == 1
    assert guard_at < fetch_at < lease_at
    i18n = (ROOT / ".github" / "workflows" / "i18n-sync.yml").read_text(encoding="utf-8")
    assert "if: github.repository == 'zhouxiaoka/autoclip'" in i18n


# ------------------------------------------------------------------- M4 ---
def _fake_request(origin="", host="testserver"):
    headers = {}
    if origin:
        headers["origin"] = origin
    if host:
        headers["host"] = host
    return SimpleNamespace(headers=headers)


def test_available_models_saved_key_same_origin_only(monkeypatch):
    from backend.api.v1 import settings as settings_api
    from backend.core import model_catalog

    seen = {}

    class _Result:
        catalog = {"openai": ["m1"]}

        def as_dict(self):
            return {"models": ["m1"]}

    async def fake_list(**kwargs):
        seen.update(kwargs)
        return _Result()

    monkeypatch.setattr(model_catalog, "list_available_models", fake_list)

    async def fake_load():
        return settings_api.DesktopSettings(api=settings_api.ApiSettings(
            api_keys={"openai": "sk-saved-secret"}, api_provider="openai", api_model="m1"))

    monkeypatch.setattr(settings_api, "_load_desktop_settings", fake_load)
    # Cross-origin: saved key must not be sent.
    asyncio.run(settings_api.get_available_models(
        provider="openai", base_url="https://caller.example/v1", request=_fake_request("https://evil.example")))
    assert seen["api_key"] == ""
    # No origin: also none.
    asyncio.run(settings_api.get_available_models(
        provider="openai", base_url="https://caller.example/v1", request=_fake_request("")))
    assert seen["api_key"] == ""
    # Same-origin: saved key used.
    asyncio.run(settings_api.get_available_models(
        provider="openai", base_url="https://caller.example/v1", request=_fake_request("http://testserver")))
    assert seen["api_key"] == "sk-saved-secret"


def test_compatible_models_get_rejects_query_key_and_no_origin(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.v1.settings import router
    from backend.core.provider_model_fetch import AccountModelList

    seen = []

    def fake_list(**kwargs):
        seen.append(kwargs)
        return AccountModelList(ok=True, models=["m"], source="live", base_url_host="example.com")

    async def fake_pool(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr("backend.core.provider_model_fetch.list_account_models", fake_list)
    monkeypatch.setattr("starlette.concurrency.run_in_threadpool", fake_pool)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app, raise_server_exceptions=False)
    # Query key rejected, never reaches upstream fetch.
    resp = client.get("/settings/compatible-models", params={
        "base_url": "https://example.com/v1", "api_key": "sk-query-secret"})
    assert resp.status_code == 400 and "POST" in resp.text
    assert seen == []
    # No-origin GET without key also rejected.
    resp2 = client.get("/settings/compatible-models", params={"base_url": "https://example.com/v1"})
    assert resp2.status_code == 400 and "POST" in resp2.text
    assert seen == []


# ------------------------------------------------------------------- M5 ---
def test_template_file_outside_root_aborted_and_inline_fetch_rejected(tmp_path):
    from backend.services.studio import packaging_html as html
    from backend.services.studio.templates.registry import TemplateRegistryError, _page_contract

    shared = tmp_path / "_shared"
    shared.mkdir()
    tpl = tmp_path / "tpl"
    tpl.mkdir()
    (tpl / "index.html").write_bytes(b"<html>")
    handler = html._make_route_handler(shared, tpl)

    class _Route:
        def __init__(self, url):
            self.request = SimpleNamespace(url=url)
            self.action = None

        async def continue_(self):
            self.action = "continue"

        async def abort(self):
            self.action = "abort"

        async def fulfill(self, body=None, content_type=None):
            self.action = "fulfill"

    route = _Route((tmp_path / "outside.txt").as_uri())
    asyncio.run(handler(route))
    assert route.action == "abort"
    route2 = _Route((tpl / "index.html").as_uri())
    asyncio.run(handler(route2))
    assert route2.action == "continue"

    folder = tmp_path / "mytpl"
    folder.mkdir()
    (folder / "index.html").write_text(
        '<link href="style.css"><script src="template.js"></script><script>fetch("https://x")</script>',
        encoding="utf-8")
    (folder / "template.js").write_text(
        "window.setData=1;window.renderFrame=1;window.occupiedRects=1;", encoding="utf-8")
    (folder / "style.css").write_text("body{}", encoding="utf-8")
    with pytest.raises(TemplateRegistryError, match="fetch"):
        _page_contract(folder)


# ------------------------------------------------------------------- L1 ---
def test_bilibili_upload_posts_disable_redirects(tmp_path):
    from backend.services.bilibili_publisher import BilibiliError, _json_body, _upload_via_line

    class Resp:
        def __init__(self, payload, status=200):
            self._payload = payload
            self.status_code = status
            self.text = json.dumps(payload) if payload else ""

        def json(self):
            return self._payload

    class Session:
        def __init__(self):
            self.calls = []

        def get(self, url, **kw):
            self.calls.append(("GET", kw))
            return Resp({"code": 0, "OK": 1, "auth": "a", "biz_id": 7, "chunk_size": 10,
                         "endpoint": "//up.bilivideo.com", "upos_uri": "upos://ugc/movie.mp4"})

        def post(self, url, **kw):
            self.calls.append(("POST", kw))
            if kw.get("params", {}).get("uploads") == "":
                return Resp({"OK": 1, "upload_id": "u1"})
            return Resp({"OK": 1, "key": "upos://ugc/movie.mp4"})

        def put(self, url, **kw):
            self.calls.append(("PUT", kw))
            r = Resp({})
            r.text = "MULTIPART_PUT_SUCCESS"
            return r

    video = tmp_path / "v.mp4"
    video.write_bytes(b"x" * 10)
    session = Session()
    name, biz = _upload_via_line(session, "cookie", video, 10, "bda2")
    assert name == "ugc/movie" and biz == 7
    posts = [kw for method, kw in session.calls if method == "POST"]
    assert posts and all(kw.get("allow_redirects") is False for kw in posts)
    with pytest.raises(BilibiliError):
        _json_body(Resp({}, status=302), "合并分片")


# ------------------------------------------------------------------- L2 ---
def test_zernio_cancel_post_rejects_traversal(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import zernio_publisher as zernio

    class Exploding:
        def delete(self, *_a, **_k):
            raise AssertionError("session must not be called")

    cfg = zernio.ZernioConfig(api_key="k-1234567890", base_url="https://x.test")
    with pytest.raises(ValueError):
        zernio.cancel_post("../../evil", config=cfg, session=Exploding())


# ------------------------------------------------------------------- L3 ---
def test_bump_version_check_cp1252():
    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
    proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "bump_version.py"), "--check"],
                          capture_output=True, env=env, cwd=str(ROOT), timeout=60)
    assert proc.returncode == 0, proc.stdout.decode("cp1252", "replace") + proc.stderr.decode("cp1252", "replace")


# ------------------------------------------------------------------- L4 ---
def test_bluesky_invalid_pds_named(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import bluesky_publisher as bsky

    monkeypatch.setenv("BLUESKY_HANDLE", "alice.example")
    monkeypatch.setenv("BLUESKY_APP_PASSWORD", "pw")
    monkeypatch.setenv("BLUESKY_PDS_URL", "http://bad-host.example")
    with pytest.raises(bsky.BlueskyError, match="bad-host\\.example"):
        bsky.load_config()
    monkeypatch.delenv("BLUESKY_PDS_URL")
    cfg = bsky.load_config()
    assert cfg.pds_url == bsky.DEFAULT_PDS_URL


# ------------------------------------------------------------------- L5 ---
def test_host_shorthand_and_main_normalization(monkeypatch):
    from backend.core.local_origin_guard import should_enforce_local_host
    from backend.main import normalize_bind_host

    monkeypatch.setenv("AUTOCLIP_HOST", "127.1")
    assert should_enforce_local_host("web") is True
    monkeypatch.setenv("AUTOCLIP_HOST", "0.0.0.0")
    assert should_enforce_local_host("web") is False
    assert normalize_bind_host("") == "127.0.0.1"
    assert normalize_bind_host("  ") == "127.0.0.1"
    assert normalize_bind_host(" 0.0.0.0 ") == "0.0.0.0"
    assert normalize_bind_host(None) == "127.0.0.1"


# ------------------------------------------------------------------- L6 ---
def test_youtube_service_record_and_job_validation(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import youtube_publish_service as svc

    with pytest.raises(ValueError):
        svc._write_record("p1", {"request_id": "..\\evil"})
    with pytest.raises(ValueError):
        svc._remember_job({"job_id": "../evil", "status": "running"})
    assert svc._read_job("..\\evil") is None
    svc._remember_job({"job_id": "job-1", "status": "queued"})
    assert svc._read_job("job-1")["status"] == "queued"


# ------------------------------------------------------------------- L7 ---
def test_atomic_write_text_roundtrip(tmp_path):
    from backend.services.publish_common import atomic_write_text

    target = tmp_path / "sub" / "a.srt"
    atomic_write_text(target, "1\nhello\n")
    assert target.read_text(encoding="utf-8") == "1\nhello\n"
    assert not list(target.parent.glob(".*.tmp"))


def test_step6_none_is_legacy_glob_fallback():
    from backend.pipeline.step6_video import VideoGenerator

    assert "legacy glob fallback" in (VideoGenerator.generate_collections.__doc__ or "")
