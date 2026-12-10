"""Round-5 backend fixes: request_id validation, secret stores, masked
preserve, Bluesky PDS rejection, project-id 400, remote-media proxy,
loopback binds, GMT+100."""
from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

from backend.core import secret_store

DPAPI = secret_store.dpapi_available()
needs_dpapi = pytest.mark.skipif(not DPAPI, reason="DPAPI only on Windows")


def _data_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOCLIP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTOCLIP_APP_DIR", str(tmp_path))


# --------------------------------------------------------------- H2 traversal ---
def test_upload_post_cancel_record_rejects_traversal(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import upload_post_publisher as up

    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps({"api_key": "SECRET"}), encoding="utf-8")
    with pytest.raises(ValueError):
        up.cancel_record("p1", "..\\..\\secret")
    assert secret.read_text(encoding="utf-8") == '{"api_key": "SECRET"}'


def test_bilibili_cancel_record_rejects_traversal(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import bilibili_publisher as bili

    with pytest.raises(ValueError):
        bili.cancel_record("p1", "../../secret")


def test_upload_post_get_status_rejects_traversal_before_http(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import upload_post_publisher as up

    class ExplodingSession:
        def get(self, *_a, **_k):
            raise AssertionError("session must not be called")

    cfg = up.UploadPostConfig(api_key="k", user="u")
    with pytest.raises(ValueError):
        up.get_status("..\\evil", config=cfg, session=ExplodingSession(), project_id="p1")


def test_zernio_get_post_status_rejects_traversal(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import zernio_publisher as zernio

    with pytest.raises(ValueError):
        zernio.get_post_status("../../secret")


def test_write_record_refuses_server_traversal_request_id(tmp_path, monkeypatch):
    # Round 6: server-supplied ids are mapped to a derived safe filename
    # (record content keeps the original) instead of raising after accept.
    _data_env(tmp_path, monkeypatch)
    from backend.services import upload_post_publisher as up
    from backend.services.publish_common import safe_record_segment

    evil = "..\\..\\evil"
    path = up._write_record("p1", {"request_id": evil, "status": "submitted"})
    assert path.exists()
    assert path.name == f"{safe_record_segment(evil)}.json"
    assert not (tmp_path / "evil.json").exists()
    assert json.loads(path.read_text(encoding="utf-8"))["request_id"] == evil
    # Normal ids still work unchanged.
    path = up._write_record("p1", {"request_id": "req-123_ABC", "status": "submitted"})
    assert path.exists() and path.name == "req-123_ABC.json"


# --------------------------------------------------------------- H3 cover store ---
def test_cover_read_job_rejects_traversal(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import cover

    assert cover._read_job("..\\settings") is None
    with pytest.raises(ValueError):
        cover.cancel_job("..\\settings")


def test_cover_remember_job_write_failure_leaves_prior_file(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import cover

    job_id = str(uuid.uuid4())
    cover._remember_job({"job_id": job_id, "status": "queued"})
    path = cover._jobs_dir() / f"{job_id}.json"
    before = path.read_text(encoding="utf-8")

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(cover, "atomic_write_json", boom)
    with pytest.raises(OSError):
        cover._remember_job({"job_id": job_id, "status": "running"})
    assert path.read_text(encoding="utf-8") == before


@needs_dpapi
def test_cover_config_encrypted_and_legacy_plaintext(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services import cover

    cover.save_config(enabled=True, provider="openai", model="img-1",
                      api_key="sk-cover-secret-123", base_url="https://img.example/v1")
    raw = cover.config_path().read_text(encoding="utf-8")
    assert "sk-cover-secret-123" not in raw
    assert cover.load_config().api_key == "sk-cover-secret-123"
    # Legacy plaintext fixture remains readable.
    cover.config_path().write_text(json.dumps({
        "enabled": True, "provider": "openai", "model": "img-1",
        "api_key": "legacy-plain-key", "base_url": "https://img.example/v1",
    }), encoding="utf-8")
    assert cover.load_config().api_key == "legacy-plain-key"


# --------------------------------------------------------------- M2 secret stores ---
@needs_dpapi
def test_settings_payload_round_trip_and_legacy(tmp_path):
    nested = {"api": {"api_keys": {"openai": "sk-nested-secret", "dashscope": ""}}}
    flat = {"openai_api_key": "sk-flat-secret", "dashscope_api_key": "plain-dash"}
    enc_nested = secret_store.encrypt_settings_payload(nested)
    enc_flat = secret_store.encrypt_settings_payload(flat)
    assert "sk-nested-secret" not in json.dumps(enc_nested)
    assert "sk-flat-secret" not in json.dumps(enc_flat)
    assert secret_store.decrypt_settings_payload(enc_nested) == nested
    assert secret_store.decrypt_settings_payload(enc_flat) == flat
    assert secret_store.decrypt_settings_payload(nested) == nested


@needs_dpapi
def test_settings_backup_encrypts_legacy_plaintext(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services.config_sync_service import ConfigSyncService

    svc = ConfigSyncService()
    svc.client_config_path.write_text(json.dumps(
        {"api": {"api_keys": {"openai": "sk-backup-secret"}}}), encoding="utf-8")
    assert svc.sync_from_client() is True
    raw = svc.backup_config_path.read_text(encoding="utf-8")
    assert "sk-backup-secret" not in raw
    restored = secret_store.decrypt_settings_payload(json.loads(raw))
    assert restored["api"]["api_keys"]["openai"] == "sk-backup-secret"


@needs_dpapi
def test_vision_settings_encrypted_and_legacy(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.services.studio import vision_settings as vs

    vs.save(vs.VisionSettingsInput(
        mode="custom", base_url="https://vision.example/v1", model="vis-1",
        api_key="sk-vision-secret", http_headers={"X-Key": "header-secret"},
    ))
    raw = vs._path().read_text(encoding="utf-8")
    assert "sk-vision-secret" not in raw and "header-secret" not in raw
    saved = vs._saved()
    assert saved["api_key"] == "sk-vision-secret"
    assert saved["http_headers"]["X-Key"] == "header-secret"
    vs._path().write_text(json.dumps({
        "mode": "custom", "base_url": "https://vision.example/v1",
        "model": "vis-1", "api_key": "legacy-vision-key",
    }), encoding="utf-8")
    assert vs._saved()["api_key"] == "legacy-vision-key"


@needs_dpapi
def test_cli_settings_encrypted(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.core import llm_manager as manager_module
    from backend.services import local_runner

    base = SimpleNamespace(settings={
        "llm_provider": "openai", "openai_api_key": "sk-base-secret",
        "openai_base_url": "", "model_name": "base-model",
    })
    fake_manager = SimpleNamespace(
        get_current_provider_info=lambda: {"available": True, "provider": "openai", "model": "m"})
    monkeypatch.setattr(manager_module, "get_llm_manager", lambda: base)
    monkeypatch.setattr(manager_module, "initialize_llm_manager", lambda _p: fake_manager)

    info = local_runner.configure_llm(
        local_runner.LLMOverride(provider="openai", api_key="sk-cli-secret", model="m1"))
    assert info["available"] is True
    path = tmp_path / "cli-settings.json"
    raw = path.read_text(encoding="utf-8")
    assert "sk-cli-secret" not in raw
    restored = secret_store.decrypt_settings_payload(json.loads(raw))
    assert restored["openai_api_key"] == "sk-cli-secret"


# --------------------------------------------------------------- M4 masked preserve ---
def _settings_payload(settings_api, openai_key, model="m1"):
    return settings_api.DesktopSettings(api=settings_api.ApiSettings(
        api_keys={"openai": openai_key}, api_provider="openai", api_model=model,
        api_base_url="https://api.example/v1",
    ))


def test_settings_put_encrypts_and_preserves_masked(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.api.v1 import settings as settings_api
    from backend.core.desktop_config import DesktopPaths
    from backend.services import ai_model_settings as ai_models

    config = settings_api.get_desktop_config()
    monkeypatch.setattr(config, "paths", DesktopPaths(
        data_dir=tmp_path, cache_dir=tmp_path / "cache", temp_dir=tmp_path / "temp",
        database_url=f"sqlite:///{tmp_path / 'autoclip.db'}"))
    monkeypatch.setattr(
        "backend.core.llm_manager.get_llm_manager",
        lambda: (_ for _ in ()).throw(RuntimeError("no manager in test")),
    )

    asyncio.run(settings_api.update_settings(_settings_payload(settings_api, "sk-real-secret-123456")))
    masked = asyncio.run(settings_api.get_settings()).api.api_keys.openai
    assert masked == ai_models.mask_secret("sk-real-secret-123456")
    # Echo the masked GET back with an unrelated change: secret must survive.
    asyncio.run(settings_api.update_settings(_settings_payload(settings_api, masked, model="m2")))
    raw = asyncio.run(settings_api._load_desktop_settings())
    assert raw.api.api_keys.openai == "sk-real-secret-123456"
    assert raw.api.api_model == "m2"
    if DPAPI:
        assert "sk-real-secret-123456" not in (tmp_path / "settings.json").read_text(encoding="utf-8")


# --------------------------------------------------------------- M5 Bluesky PDS ---
def _diddoc(endpoint):
    return {"service": [{"id": "#atproto_pds", "type": "AtprotoPersonalDataServer",
                          "serviceEndpoint": endpoint}]}


def test_bluesky_untrusted_diddoc_host_raises():
    from backend.services.bluesky_publisher import BlueskyError, _extract_pds_from_diddoc

    with pytest.raises(BlueskyError, match="evil\\.example"):
        _extract_pds_from_diddoc(_diddoc("https://evil.example"), "https://bsky.social")


def test_bluesky_trusted_diddoc_hosts_adopted_and_absent_fallback():
    from backend.services.bluesky_publisher import _extract_pds_from_diddoc

    assert _extract_pds_from_diddoc(
        _diddoc("https://custom.example"), "https://custom.example") == "https://custom.example"
    assert _extract_pds_from_diddoc(
        _diddoc("https://user1.bsky.network"), "https://bsky.social") == "https://user1.bsky.network"
    assert _extract_pds_from_diddoc({}, "https://bsky.social") == "https://bsky.social"
    assert _extract_pds_from_diddoc(None, "https://bsky.social") == "https://bsky.social"


# --------------------------------------------------------------- M8 project id 400 ---
def test_get_project_directory_raises_project_id_error(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from backend.core.path_utils import ProjectIdError, get_project_directory

    with pytest.raises(ProjectIdError):
        get_project_directory("bad.id")
    with pytest.raises(ValueError):  # subclass: existing ValueError callers unaffected
        get_project_directory("bad.id")
    assert get_project_directory("good-id_1").is_dir()


def test_project_id_route_returns_400(tmp_path, monkeypatch):
    _data_env(tmp_path, monkeypatch)
    from fastapi.testclient import TestClient

    from backend.app_factory import create_app

    app = create_app("web")
    from backend.core.path_utils import ProjectIdError
    assert ProjectIdError in app.exception_handlers
    client = TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False)
    resp = client.get("/api/v1/publish/upload-post/bad.id/records")
    assert resp.status_code == 400, resp.text
    assert "invalid project_id" in resp.text


# --------------------------------------------------------------- M9 remote media ---
def _catalog_manifest():
    from backend.services.studio.templates import catalog

    return catalog.CatalogManifest(schema_version=1, templates=[catalog.CatalogEntry(
        id="t1", version="1.0.0", name={"zh": "模板", "en": "Template"},
        sha256="a" * 64, download_url="https://example.com/t1-1.0.0.zip",
        poster_url="https://example.com/poster.webp",
        preview_mp4_url="https://example.com/preview.mp4",
    )])


def test_remote_media_proxy_allowlist_and_errors(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.v1.studio_routes.templates import router
    from backend.services.studio.templates import catalog

    manifest = _catalog_manifest()
    monkeypatch.setattr(catalog, "read_cached_catalog", lambda **_k: (manifest, {}))
    monkeypatch.setattr(
        catalog, "fetch_remote_media",
        lambda url: (b"poster-bytes", "image/webp") if url.endswith(".webp")
        else (_ for _ in ()).throw(catalog.TemplateCatalogError("远端模板媒体超过体积上限")),
    )
    app = FastAPI()
    app.include_router(router, prefix="/studio")
    client = TestClient(app, raise_server_exceptions=False)

    ok = client.get("/studio/templates/remote-media", params={"url": "https://example.com/poster.webp"})
    assert ok.status_code == 200 and ok.content == b"poster-bytes"
    assert ok.headers["content-type"].startswith("image/webp")
    missing = client.get("/studio/templates/remote-media", params={"url": "https://example.com/other.webp"})
    assert missing.status_code == 404
    plain = client.get("/studio/templates/remote-media", params={"url": "http://127.0.0.1/poster.webp"})
    assert plain.status_code == 400
    big = client.get("/studio/templates/remote-media", params={"url": "https://example.com/preview.mp4"})
    assert big.status_code == 413


def test_fetch_remote_media_enforces_size_cap(monkeypatch):
    from backend.services.studio.templates import catalog

    monkeypatch.setattr(catalog.socket, "getaddrinfo",
                        lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))])

    class FakeResp:
        headers = {"Content-Type": "video/mp4"}

        def read(self, _n=-1):
            return b"x" * 10

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    class FakeOpener:
        def open(self, _req, timeout=None):
            return FakeResp()

    with pytest.raises(catalog.TemplateCatalogError, match="超过体积上限"):
        catalog.fetch_remote_media("https://example.com/preview.mp4", max_bytes=8, opener=FakeOpener())


# --------------------------------------------------------------- L-6 / GMT+100 ---
def test_loopback_binds_cover_127_slash_8(monkeypatch):
    from backend.core.local_origin_guard import should_enforce_local_host

    monkeypatch.setenv("AUTOCLIP_HOST", "127.0.0.2")
    assert should_enforce_local_host("web") is True
    monkeypatch.setenv("AUTOCLIP_HOST", "0.0.0.0")
    assert should_enforce_local_host("web") is False
    monkeypatch.setenv("AUTOCLIP_HOST", "192.168.1.20")
    assert should_enforce_local_host("web") is False


def test_gmt_plus_100_raises_unknown_timezone():
    from backend.services.publish_common import resolve_schedule_zone

    with pytest.raises(ValueError, match="不认识的时区"):
        resolve_schedule_zone("Etc/GMT+100", make_error=ValueError)
    # In-range offset still resolves (POSIX sign inversion handled by helper).
    assert resolve_schedule_zone("Etc/GMT+5", make_error=ValueError) is not None
