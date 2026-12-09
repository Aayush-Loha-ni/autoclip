"""DPAPI secrets at rest: round-trip, legacy plaintext compat, encrypted-on-disk."""
import json

import pytest

from backend.core import secret_store
from backend.core.secret_store import PREFIX, decrypt_secret, encrypt_secret


@pytest.fixture(scope="module", autouse=True)
def _require_dpapi():
    if not secret_store.dpapi_available():
        pytest.skip("DPAPI only on Windows")


def test_encrypt_decrypt_round_trip_and_idempotent():
    enc = encrypt_secret("sk-secret-value-123")
    assert enc.startswith(PREFIX)
    assert "sk-secret-value-123" not in enc
    assert decrypt_secret(enc) == "sk-secret-value-123"
    assert encrypt_secret(enc) == enc
    assert encrypt_secret("") == ""


def test_legacy_plaintext_accepted():
    assert decrypt_secret("plain-key-123") == "plain-key-123"


def test_publish_common_secret_json_encrypted_on_disk(tmp_path):
    from backend.services.publish_common import read_secret_json, write_secret_json

    path = tmp_path / "zernio.json"
    write_secret_json(path, {"api_key": "sk-live-secret", "base_url": "https://zernio.com/api/v1"})
    raw = path.read_text(encoding="utf-8")
    assert "sk-live-secret" not in raw
    assert PREFIX in raw
    assert read_secret_json(path)["api_key"] == "sk-live-secret"
    # Legacy plaintext file reads back unchanged.
    path.write_text(json.dumps({"api_key": "legacy-plain"}), encoding="utf-8")
    assert read_secret_json(path)["api_key"] == "legacy-plain"


def test_youtube_config_encrypted_on_disk(tmp_path):
    from backend.services import youtube_publisher as yt

    yt.save_config(tmp_path, client_id="cid.apps.googleusercontent.com", client_secret="gocspx-secret", refresh_token="rt-secret")
    raw = (tmp_path / "youtube.json").read_text(encoding="utf-8")
    assert "gocspx-secret" not in raw and "rt-secret" not in raw
    cfg = yt.load_config(tmp_path)
    assert cfg.client_secret == "gocspx-secret"
    assert cfg.refresh_token == "rt-secret"


def test_ai_model_settings_provider_key_encrypted_on_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOCLIP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTOCLIP_APP_DIR", str(tmp_path))
    from backend.services import ai_model_settings as ai

    monkeypatch.setattr(ai, "migrate_legacy", lambda: ai.ModelSettings())
    ai.save(ai.ModelSettings(connections=[
        ai.Connection(id="c1", name="c1", provider="openai", base_url="https://one.example/v1", api_key="sk-provider-secret"),
    ]))
    raw = ai.path().read_text(encoding="utf-8")
    assert "sk-provider-secret" not in raw
    loaded = ai.load()
    assert loaded.connections[0].api_key == "sk-provider-secret"
