"""Default AI-narration settings (engine/voice/tone/ducking), stored like
the caption/branding switches in the data directory."""
from __future__ import annotations

import logging
import os
import uuid
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

logger = logging.getLogger(__name__)
_unreadable_logged = False


class NarrationSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')

    enabled: StrictBool = False
    engine: Literal['kokoro', 'qwen_clone', 'edge'] = 'kokoro'
    voice_id: str = 'af_heart'
    tone: Literal['explainer', 'recap', 'hype', 'calm'] = 'explainer'
    duck_db: float = Field(default=-12.0, ge=-30.0, le=0.0)
    qwen_base_url: str = 'http://127.0.0.1:5003'


def settings_path() -> Path:
    from backend.core.path_utils import get_data_directory

    return get_data_directory() / 'output-narration.json'


def resolve_enabled(value: bool | None) -> bool:
    """Explicit on/off wins; None falls back to the saved default."""
    return bool(value) if value is not None else load_settings().enabled


def load_settings() -> NarrationSettings:
    path = settings_path()
    if not path.exists():
        return NarrationSettings()
    try:
        return NarrationSettings.model_validate_json(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        _warn_unreadable()
        return NarrationSettings()


def _warn_unreadable() -> None:
    global _unreadable_logged
    if _unreadable_logged:
        return
    _unreadable_logged = True
    logger.warning('output-narration.json is unreadable; narration defaults restored')


def save_settings(settings: NarrationSettings) -> NarrationSettings:
    settings = NarrationSettings.model_validate(settings.model_dump())
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f'.{uuid.uuid4().hex}.tmp')
    try:
        temporary.write_text(settings.model_dump_json(), encoding='utf-8')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return settings
