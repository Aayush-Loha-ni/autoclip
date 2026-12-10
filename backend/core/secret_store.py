"""Secret fields at rest: Windows DPAPI encryption, plaintext no-op elsewhere.

Generalized from chatgpt_siwc._WindowsDpapiStore. Encrypted values carry the
``dpapi:`` prefix + base64 ciphertext; readers accept legacy plaintext
unchanged (it upgrades to ciphertext on the next write). On non-Windows
encrypt/decrypt are no-ops, matching the old store's dev behavior.
"""
from __future__ import annotations

import base64
import ctypes
import logging
import sys
from collections.abc import Iterable
from typing import Any

logger = logging.getLogger(__name__)

_warned_nonwindows_pass_through = False

PREFIX = "dpapi:"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class SecretEncryptionError(RuntimeError):
    """DPAPI encrypt failure (fail-closed). RuntimeError subclass so existing
    route catches in publish.py/settings.py keep working unchanged."""


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def dpapi_protect(data: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), buf)
    blob_out = _DataBlob()
    if not crypt32.CryptProtectData(
        ctypes.byref(blob_in), None, None, None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out)
    ):
        raise RuntimeError("win_dpapi_protect_failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def dpapi_unprotect(data: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), buf)
    blob_out = _DataBlob()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out)
    ):
        raise RuntimeError("win_dpapi_unprotect_failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def dpapi_available() -> bool:
    return (
        sys.platform == "win32"
        and hasattr(ctypes, "windll")
        and hasattr(ctypes.windll, "crypt32")  # type: ignore[attr-defined]
    )


def is_encrypted(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt_secret(value: str) -> str:
    if not value or is_encrypted(value) or not dpapi_available():
        return value
    try:
        return PREFIX + base64.b64encode(dpapi_protect(value.encode("utf-8"))).decode("ascii")
    except Exception as exc:  # noqa: BLE001 - fail closed on Windows: never store fallback plaintext
        raise SecretEncryptionError("DPAPI encrypt failed; refusing to store secret plaintext") from exc


def decrypt_secret(value: str, *, field: str | None = None) -> str:
    global _warned_nonwindows_pass_through
    if not value or not is_encrypted(value):
        return value or ""
    if not dpapi_available():
        # Dev pass-through on non-Windows (documented behavior): the stored
        # ciphertext is returned as-is, so warn instead of silently using it.
        # Once per process: a load with many fields must not spam per field.
        if not _warned_nonwindows_pass_through:
            _warned_nonwindows_pass_through = True
            logger.warning(
                "DPAPI ciphertext cannot be decrypted on this platform (field=%s); returning ciphertext as-is",
                field or "unknown",
            )
        return value
    try:
        return dpapi_unprotect(base64.b64decode(value[len(PREFIX):])).decode("utf-8")
    except Exception:  # noqa: BLE001
        logger.warning("DPAPI decrypt failed (field=%s); treating secret as empty", field or "unknown")
        return ""


def encrypt_fields(payload: dict[str, Any], fields: Iterable[str]) -> dict[str, Any]:
    out = dict(payload)
    for field in fields:
        value = out.get(field)
        if isinstance(value, str) and value:
            out[field] = encrypt_secret(value)
    return out


def decrypt_fields(payload: dict[str, Any], fields: Iterable[str]) -> dict[str, Any]:
    out = dict(payload)
    for field in fields:
        value = out.get(field)
        if isinstance(value, str) and value:
            out[field] = decrypt_secret(value, field=field)
    return out


# settings.json shapes: nested DesktopSettings ``api.api_keys.<provider>`` and
# the flat llm_manager/shared_config ``<provider>_api_key`` spellings.
API_KEY_FIELDS = (
    "dashscope", "openai", "gemini", "siliconflow", "deepseek", "kimi", "glm",
    "grok", "infistar", "api88", "apimart", "cometapi", "novita", "poyo",
    "seed", "jimeng_access", "jimeng_secret",
)
FLAT_API_KEY_FIELDS = (
    "dashscope_api_key", "openai_api_key", "gemini_api_key", "siliconflow_api_key",
    "deepseek_api_key", "kimi_api_key", "glm_api_key", "grok_api_key",
    "infistar_api_key", "api88_api_key", "apimart_api_key", "cometapi_api_key",
    "novita_api_key", "poyo_api_key", "seed_api_key",
)


def _transform_settings_payload(payload: dict[str, Any], fn) -> dict[str, Any]:
    out = dict(payload)
    api = out.get("api")
    if isinstance(api, dict):
        api = dict(api)
        keys = api.get("api_keys")
        if isinstance(keys, dict):
            api["api_keys"] = fn(keys, API_KEY_FIELDS)
        out["api"] = api
    return fn(out, FLAT_API_KEY_FIELDS)


def encrypt_settings_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return _transform_settings_payload(payload, encrypt_fields)


def decrypt_settings_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return _transform_settings_payload(payload, decrypt_fields)
