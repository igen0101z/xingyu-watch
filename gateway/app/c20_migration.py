"""One-time C-20 startup migration: materialize pre-C-20 hidden cloud model defaults into existing configs.

Runs at most once per config file (guarded by `schema_version >= 2`), creates a `.pre-c20.bak` backup
before modifying any file, and never touches fresh installs or already-populated model names.
"""
from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .storage import atomic_write_json, is_there
from .voice_providers.base import is_openai_official_voice_url

if TYPE_CHECKING:
    from .config import GatewaySettings

logger = logging.getLogger("watchbot.migration.c20")

C20_SCHEMA_VERSION = 2

# Pre-C-20 hidden fallback defaults (frozen here solely for one-time migration of existing configs)
_LEGACY_GEMINI_TEXT_MODEL = "gemini-3.5-flash-lite"
_LEGACY_GEMINI_LIVE_MODEL = "gemini-3.8-live"
_LEGACY_ANTHROPIC_MODEL = "claude-haiku-4-5"
_LEGACY_OPENAI_ASR_MODEL = "whisper-1"
_LEGACY_OPENAI_TTS_MODEL = "tts-1"
_LEGACY_GEMINI_EMBED_MODEL = "text-embedding-004"
_LEGACY_OPENAI_COMPAT_EMBED_MODEL = "nomic-embed-text"


def _has_secret(value: Any) -> bool:
    s = str(value or "").strip()
    return bool(s and s != "not-needed")


def _read_unmigrated_dict(path: Path) -> dict[str, Any] | None:
    """Return parsed JSON dict only when `path` exists, is valid JSON, and has schema_version < 2."""
    if not is_there(path):
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        # Leave corrupt files untouched so normal load_json_safe quarantine handles them
        return None
    if not isinstance(raw, dict):
        return None
    try:
        ver = int(raw.get("schema_version") or 0)
    except (TypeError, ValueError):
        ver = 0
    if ver >= C20_SCHEMA_VERSION:
        return None
    return raw


def _backup_before_write(path: Path) -> Path:
    backup = path.with_name(f"{path.name}.pre-c20.bak")
    if not is_there(backup):
        shutil.copy2(path, backup)
    return backup


def _fill_openai_official_voice_fields(
    target: dict[str, Any],
    *,
    asr_url_key: str,
    asr_api_key: str,
    asr_model_key: str,
    tts_url_key: str,
    tts_api_key: str,
    tts_model_key: str,
) -> list[str]:
    filled: list[str] = []
    raw_asr_url = str(target.get(asr_url_key) or "").strip()
    raw_tts_url = str(target.get(tts_url_key) or "").strip()
    eff_tts_url = raw_tts_url or raw_asr_url

    asr_official = is_openai_official_voice_url(raw_asr_url)
    tts_official = is_openai_official_voice_url(eff_tts_url)

    has_asr_key = _has_secret(target.get(asr_api_key))
    # TTS inherits ASR key only when TTS URL is omitted or targets the same official OpenAI origin
    tts_can_inherit = (not raw_tts_url) or (asr_official and tts_official)
    has_tts_key = _has_secret(target.get(tts_api_key)) or (tts_can_inherit and has_asr_key)

    if asr_official and has_asr_key and not str(target.get(asr_model_key) or "").strip():
        target[asr_model_key] = _LEGACY_OPENAI_ASR_MODEL
        filled.append(f"{asr_model_key}={_LEGACY_OPENAI_ASR_MODEL}")
    if tts_official and has_tts_key and not str(target.get(tts_model_key) or "").strip():
        target[tts_model_key] = _LEGACY_OPENAI_TTS_MODEL
        filled.append(f"{tts_model_key}={_LEGACY_OPENAI_TTS_MODEL}")
    return filled


def migrate_runtime_config_c20(path: Path, env_settings: GatewaySettings) -> bool:
    """Materialize pre-C-20 hidden cloud defaults in an existing `runtime_config.json` once."""
    raw = _read_unmigrated_dict(path)
    if raw is None:
        return False

    filled: list[str] = []

    # 1) Gemini global text/live defaults (only when Gemini key exists and env did not set a model)
    has_gemini_key = _has_secret(raw.get("gemini_api_key")) or _has_secret(env_settings.gemini_api_key)
    env_text_model = (env_settings.gemini_text_model or "").strip()
    env_live_model = (env_settings.gemini_live_model or "").strip()
    if has_gemini_key:
        if not str(raw.get("gemini_text_model") or "").strip() and not env_text_model:
            raw["gemini_text_model"] = _LEGACY_GEMINI_TEXT_MODEL
            filled.append(f"gemini_text_model={_LEGACY_GEMINI_TEXT_MODEL}")
        if not str(raw.get("gemini_live_model") or "").strip() and not env_live_model:
            raw["gemini_live_model"] = _LEGACY_GEMINI_LIVE_MODEL
            filled.append(f"gemini_live_model={_LEGACY_GEMINI_LIVE_MODEL}")

    # 2) Shared & backup OpenAI official voice defaults (self-hosted endpoints left untouched)
    if str(raw.get("shared_voice_provider") or "").strip().lower() == "openai_audio":
        filled.extend(
            _fill_openai_official_voice_fields(
                raw,
                asr_url_key="shared_voice_asr_base_url",
                asr_api_key="shared_voice_asr_api_key",
                asr_model_key="shared_voice_asr_model",
                tts_url_key="shared_voice_tts_base_url",
                tts_api_key="shared_voice_tts_api_key",
                tts_model_key="shared_voice_tts_model",
            )
        )
    if str(raw.get("backup_voice_provider") or "").strip().lower() == "openai_audio":
        filled.extend(
            _fill_openai_official_voice_fields(
                raw,
                asr_url_key="backup_voice_asr_base_url",
                asr_api_key="backup_voice_asr_api_key",
                asr_model_key="backup_voice_asr_model",
                tts_url_key="backup_voice_tts_base_url",
                tts_api_key="backup_voice_tts_api_key",
                tts_model_key="backup_voice_tts_model",
            )
        )

    # 3) Memory embedding defaults for cloud / openai_compat (omlx stays on config.py default)
    emb_prov = str(raw.get("memory_embedding_provider") or "").strip().lower()
    emb_model = str(raw.get("memory_embedding_model") or "").strip()
    if emb_prov == "gemini" and not emb_model:
        raw["memory_embedding_model"] = _LEGACY_GEMINI_EMBED_MODEL
        filled.append(f"memory_embedding_model={_LEGACY_GEMINI_EMBED_MODEL}")
    elif emb_prov == "openai_compat" and not emb_model:
        raw["memory_embedding_model"] = _LEGACY_OPENAI_COMPAT_EMBED_MODEL
        filled.append(f"memory_embedding_model={_LEGACY_OPENAI_COMPAT_EMBED_MODEL}")

    raw["schema_version"] = C20_SCHEMA_VERSION
    try:
        backup = _backup_before_write(path)
        atomic_write_json(path, raw)
    except OSError as exc:  # a full disk must not keep the Gateway from starting; it is tried again next time
        logger.error("C-20 migration of %s could not be saved: %s", path.name, exc)
        return False
    if filled:
        logger.info("C-20 migrated %s (backup=%s): %s", path.name, backup.name, ", ".join(filled))
    else:
        logger.info("C-20 stamped %s with schema_version=%d (backup=%s)", path.name, C20_SCHEMA_VERSION, backup.name)
    return True


def migrate_model_profiles_c20(path: Path, settings: GatewaySettings) -> bool:
    """Materialize pre-C-20 hidden cloud defaults in an existing `model_profiles.json` once."""
    raw = _read_unmigrated_dict(path)
    if raw is None:
        return False

    items = raw.get("model_profiles")
    if not isinstance(items, dict):
        items = {}

    # Shared Gemini key may live in settings or on the built-in `gemini` model profile
    builtin_gem = items.get("gemini") if isinstance(items.get("gemini"), dict) else {}
    shared_gemini_key = _has_secret(settings.gemini_api_key) or _has_secret(builtin_gem.get("llm_api_key"))
    fallback_gem_text = (settings.gemini_text_model or "").strip() or _LEGACY_GEMINI_TEXT_MODEL
    fallback_gem_live = (settings.gemini_live_model or "").strip() or _LEGACY_GEMINI_LIVE_MODEL

    filled: list[str] = []
    for mid, mp in items.items():
        if not isinstance(mp, dict):
            continue
        provider = str(mp.get("llm_provider") or "").strip().lower()

        if provider == "gemini":
            has_key = _has_secret(mp.get("llm_api_key")) or shared_gemini_key
            if has_key:
                if not str(mp.get("llm_model") or "").strip():
                    mp["llm_model"] = fallback_gem_text
                    filled.append(f"{mid}.llm_model={fallback_gem_text}")
                if not str(mp.get("gemini_live_model") or "").strip():
                    mp["gemini_live_model"] = fallback_gem_live
                    filled.append(f"{mid}.gemini_live_model={fallback_gem_live}")
        elif provider == "anthropic":
            if _has_secret(mp.get("llm_api_key")) and not str(mp.get("llm_model") or "").strip():
                mp["llm_model"] = _LEGACY_ANTHROPIC_MODEL
                filled.append(f"{mid}.llm_model={_LEGACY_ANTHROPIC_MODEL}")

        if str(mp.get("voice_pipeline") or "").strip().lower() == "openai_audio":
            voice_filled = _fill_openai_official_voice_fields(
                mp,
                asr_url_key="voice_base_url",
                asr_api_key="voice_api_key",
                asr_model_key="asr_model",
                tts_url_key="voice_tts_base_url",
                tts_api_key="voice_tts_api_key",
                tts_model_key="voice_tts_model",
            )
            filled.extend(f"{mid}.{entry}" for entry in voice_filled)

    raw["schema_version"] = C20_SCHEMA_VERSION
    try:
        backup = _backup_before_write(path)
        atomic_write_json(path, raw)
    except OSError as exc:  # a full disk must not keep the Gateway from starting; it is tried again next time
        logger.error("C-20 migration of %s could not be saved: %s", path.name, exc)
        return False
    if filled:
        logger.info("C-20 migrated %s (backup=%s): %s", path.name, backup.name, ", ".join(filled))
    else:
        logger.info("C-20 stamped %s with schema_version=%d (backup=%s)", path.name, C20_SCHEMA_VERSION, backup.name)
    return True
