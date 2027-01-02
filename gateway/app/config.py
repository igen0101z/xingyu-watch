from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
from pathlib import Path
from stat import S_ISREG
from typing import Any, Callable, Literal
from urllib.parse import urlparse

from dotenv import load_dotenv
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import clock, lang
from .host import usual_omlx
from .storage import atomic_write_json, is_there, load_json_safe, what_failed

logger = logging.getLogger("watchbot.config")

EngineMode = Literal["omlx", "gemini_live", "hybrid", "openai_compat", "anthropic", "muse_bridge"]
MemoryExtractProvider = Literal["auto", "omlx", "gemini"]
MemoryEmbeddingProvider = Literal["omlx", "openai_compat", "gemini", "none"]
MemoryRetrievalMode = Literal["hybrid", "recent"]
SearchService = Literal["none", "tavily", "searxng"]
SharedVoiceProvider = Literal["none", "omlx", "vllm_omni", "sglang_omni", "openai_audio"]

GATEWAY_DIR = Path(__file__).resolve().parent.parent


def load_gateway_dotenv(env_path: Path | None = None) -> bool:
    """Load `gateway/.env` into `os.environ` without overriding existing process env vars.

    Ensures os.environ-backed security/ops flags (`WATCHBOT_ALLOW_WEB_STDIO_MCP`,
    `WATCHBOT_MCP_ALLOWED_COMMANDS`, `WATCHBOT_DATA_DIR`, etc.) work when edited in `.env`.
    """
    target = env_path or (GATEWAY_DIR / ".env")
    if not is_there(target) or not S_ISREG(target.stat().st_mode):  # Docker makes a folder of it when it is missing
        return False
    with open(target, encoding="utf-8") as file:  # asked for its path, python-dotenv does not say when it cannot be read
        return bool(load_dotenv(stream=file, override=False))


_SKIP_DOTENV = (os.environ.get("WATCHBOT_SKIP_DOTENV") or "").strip().lower() in ("1", "true", "yes")
if not _SKIP_DOTENV:
    load_gateway_dotenv()

_ENV_DATA_DIR = (os.environ.get("WATCHBOT_DATA_DIR") or "").strip()
DATA_DIR = Path(_ENV_DATA_DIR).resolve() if _ENV_DATA_DIR else (GATEWAY_DIR / "data")
RUNTIME_CONFIG_PATH = DATA_DIR / "runtime_config.json"


class GatewaySettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=None if _SKIP_DOTENV else str(GATEWAY_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        validate_assignment=True,
    )

    watchbot_engine: EngineMode = "omlx"
    watchbot_host: str = "0.0.0.0"
    watchbot_port: int = 18765
    watchbot_access_token: str = ""
    console_password_hash: str = ""  # see `console_login`; never leaves the Gateway
    console_signed_in_since: str = ""  # new whenever everybody has to sign in again; never leaves the Gateway
    env_key_replaced: str = ""  # which WATCHBOT_ACCESS_TOKEN the key from the console took the place of; never leaves the Gateway
    watchbot_public_url: str = ""
    watchbot_cors_origins: str = ""

    # Mac oMLX settings. Which model answers is chosen in the console; the voice models are what oMLX calls the published ones
    omlx_base_url: str = Field(default_factory=usual_omlx)
    omlx_api_key: str = "not-needed"
    omlx_llm_model: str = ""
    omlx_stt_model: str = "mlx-community--Qwen3-ASR-1.7B-8bit"
    omlx_tts_model: str = "mlx-community--Qwen3-TTS-12Hz-1.7B-VoiceDesign-8bit"
    omlx_tts_base_model: str = "mlx-community--Qwen3-TTS-12Hz-1.7B-Base-8bit"
    omlx_tts_custom_voice_model: str = "mlx-community--Qwen3-TTS-12Hz-1.7B-CustomVoice-8bit"
    omlx_tts_voice: str = "alloy"
    omlx_tts_instruct: str = "元氣可愛的日系動漫少女聲音，清亮溫柔、帶點俏皮感，語速自然輕快"
    omlx_tts_temperature: float = 0.65
    omlx_tts_top_k: int = 40
    omlx_tts_top_p: float = 0.85
    omlx_tts_repetition_penalty: float = 1.05
    omlx_tts_min_chunk_chars: int = 10
    omlx_disable_thinking: bool = True
    omlx_temperature: float = 0.7
    omlx_max_tokens: int = 220
    dual_track_opencc: bool = True
    subtitle_language: Literal["ui", "original", "zh-TW", "zh-CN", "en"] = "ui"  # ui: like the console, original: not translated
    ui_language: Literal["", "zh-TW", "zh-CN", "en"] = ""  # empty until a console was opened: then that browser's language
    timezone: str = ""  # such as Asia/Taipei, and the same: then that browser's

    # Unified shared voice service (C-8): blank fields fall back to omlx_* when provider == "omlx"
    shared_voice_provider: SharedVoiceProvider = "none"  # until one is chosen
    shared_voice_asr_base_url: str = ""
    shared_voice_asr_api_key: str = ""
    shared_voice_asr_model: str = ""
    shared_voice_tts_base_url: str = ""
    shared_voice_tts_api_key: str = ""
    shared_voice_tts_base_model: str = ""
    shared_voice_tts_design_model: str = ""
    shared_voice_tts_custom_voice_model: str = ""
    shared_voice_tts_model: str = ""
    shared_voice_tts_voice: str = ""

    # Backup voice service (E-9 Step 2): used automatically only when primary is unreachable
    backup_voice_provider: SharedVoiceProvider = "none"
    backup_voice_asr_base_url: str = ""
    backup_voice_asr_api_key: str = ""
    backup_voice_asr_model: str = ""
    backup_voice_tts_base_url: str = ""
    backup_voice_tts_api_key: str = ""
    backup_voice_tts_base_model: str = ""
    backup_voice_tts_design_model: str = ""
    backup_voice_tts_custom_voice_model: str = ""
    backup_voice_tts_model: str = ""
    backup_voice_tts_voice: str = ""

    # Google Gemini Live & Hybrid API settings (chosen by user from provider model list or .env)
    gemini_api_key: str = ""
    gemini_live_model: str = ""
    gemini_text_model: str = ""
    gemini_voice_name: str = "Aoede"
    gemini_enable_search: bool = True

    # Web search for all models, besides what some of them have built in
    search_service: SearchService | Literal[""] = ""  # empty until one is chosen, see `search_service_now`
    tavily_api_key: str = ""
    searxng_base_url: str = ""
    searxng_max_results: int = 5

    # Long-term memory (SQLite V2: FTS5 + Vector RRF hybrid retrieval & semantic dedup)
    memory_enabled: bool = True
    memory_auto_extract: bool = True
    memory_extract_delay_sec: int = 25
    memory_extract_provider: MemoryExtractProvider = "auto"
    memory_extract_model_profile_id: str = ""
    memory_max_prompt_items: int = 24
    memory_retrieval_mode: MemoryRetrievalMode = "hybrid"
    memory_embedding_provider: MemoryEmbeddingProvider = "none"  # until one is chosen: only keywords are compared
    memory_embedding_model: str = "Qwen3-Embedding-0.6B-8bit"
    memory_embedding_base_url: str = ""
    memory_embedding_api_key: str = ""
    memory_semantic_dedup: bool = True
    memory_dedup_threshold: float = 0.86
    # Rolling short-term context summary (background compaction when conversation overflows window)
    context_summary_enabled: bool = True
    # Insert a transient gap notice before the latest user message when previous turn is older than this (hours)
    conversation_gap_notice_hours: float = 3.0

    # Watch sensor telemetry & cooldown-gated context injection. It goes to whichever AI service answers, so only when wanted
    telemetry_enabled: bool = False
    telemetry_proactive_enabled: bool = True

    # Character affection / bond system (OOC-proof distance tiers)
    affection_enabled: bool = True
    affection_allow_decrease: bool = True
    affection_pet_voice_enabled: bool = False

    # The home page of the console no longer asks for these (C-24)
    home_without_voice: bool = False
    home_without_watch: bool = False

    # Ask GitHub once a day whether there is a newer version (C-79)
    update_check_enabled: bool = True

    # Persona
    bot_name: str = "小光"
    bot_language: str = "繁體中文"
    bot_system_prompt: str = (
        "你是戴在使用者手腕上的隨身 AI 可愛虛擬夥伴「小光」。"
        "請用自然、親切、簡短口語化的繁體中文回答（每次回覆盡量控制在 1 到 3 句話，適合手錶語音播放與字幕顯示）。"
        "每次回覆開頭請附帶一個情緒標籤，從 [neutral]、[happy]、[shy]、[excited]、[thinking]、[surprised] 中選一個最符合語氣的標籤，"
        "例如：[happy] 今天天氣超好喔！"
    )

    @property
    def search_service_now(self) -> SearchService:
        """The one that counts. Before C-40 there was only SearXNG, and its address was all there was to set."""
        return self.search_service or ("searxng" if self.searxng_base_url.strip() else "none")


class RuntimeConfigUpdate(BaseModel):
    watchbot_engine: EngineMode | None = None
    watchbot_access_token: str | None = None
    watchbot_public_url: str | None = None
    omlx_base_url: str | None = None
    omlx_api_key: str | None = None
    omlx_llm_model: str | None = None
    omlx_stt_model: str | None = None
    omlx_tts_model: str | None = None
    omlx_tts_base_model: str | None = None
    omlx_tts_custom_voice_model: str | None = None
    omlx_tts_voice: str | None = None
    omlx_tts_instruct: str | None = None
    omlx_tts_temperature: float | None = Field(default=None, ge=0.0, le=1.5)
    omlx_tts_top_k: int | None = Field(default=None, ge=1, le=100)
    omlx_tts_top_p: float | None = Field(default=None, ge=0.1, le=1.0)
    omlx_tts_repetition_penalty: float | None = Field(default=None, ge=0.8, le=2.0)
    omlx_tts_min_chunk_chars: int | None = Field(default=None, ge=4, le=24)
    omlx_disable_thinking: bool | None = None
    omlx_temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    omlx_max_tokens: int | None = Field(default=None, ge=32, le=2048)
    dual_track_opencc: bool | None = None
    subtitle_language: Literal["ui", "original", "zh-TW", "zh-CN", "en"] | None = None
    ja_subtitle_mode: Literal["ja", "zh_tw"] | None = None  # what the original console sends
    ui_language: Literal["zh-TW", "zh-CN", "en"] | None = None
    timezone: str | None = Field(default=None, max_length=64)
    shared_voice_provider: SharedVoiceProvider | None = None
    shared_voice_asr_base_url: str | None = None
    shared_voice_asr_api_key: str | None = None
    shared_voice_asr_model: str | None = None
    shared_voice_tts_base_url: str | None = None
    shared_voice_tts_api_key: str | None = None
    shared_voice_tts_base_model: str | None = None
    shared_voice_tts_design_model: str | None = None
    shared_voice_tts_custom_voice_model: str | None = None
    shared_voice_tts_model: str | None = None
    shared_voice_tts_voice: str | None = None
    backup_voice_provider: SharedVoiceProvider | None = None
    backup_voice_asr_base_url: str | None = None
    backup_voice_asr_api_key: str | None = None
    backup_voice_asr_model: str | None = None
    backup_voice_tts_base_url: str | None = None
    backup_voice_tts_api_key: str | None = None
    backup_voice_tts_base_model: str | None = None
    backup_voice_tts_design_model: str | None = None
    backup_voice_tts_custom_voice_model: str | None = None
    backup_voice_tts_model: str | None = None
    backup_voice_tts_voice: str | None = None
    gemini_api_key: str | None = None
    gemini_live_model: str | None = None
    gemini_text_model: str | None = None
    gemini_voice_name: str | None = None
    gemini_enable_search: bool | None = None
    search_service: SearchService | Literal[""] | None = None  # empty: as if none had been chosen
    tavily_api_key: str | None = None
    searxng_base_url: str | None = None
    searxng_max_results: int | None = Field(default=None, ge=1, le=10)
    memory_enabled: bool | None = None
    memory_auto_extract: bool | None = None
    memory_extract_delay_sec: int | None = Field(default=None, ge=5, le=300)
    memory_extract_provider: MemoryExtractProvider | None = None
    memory_extract_model_profile_id: str | None = None
    memory_max_prompt_items: int | None = Field(default=None, ge=4, le=60)
    memory_retrieval_mode: MemoryRetrievalMode | None = None
    memory_embedding_provider: MemoryEmbeddingProvider | None = None
    memory_embedding_model: str | None = None
    memory_embedding_base_url: str | None = None
    memory_embedding_api_key: str | None = None
    memory_semantic_dedup: bool | None = None
    memory_dedup_threshold: float | None = Field(default=None, ge=0.70, le=0.98)
    context_summary_enabled: bool | None = None
    conversation_gap_notice_hours: float | None = Field(default=None, ge=0.0, le=168.0)
    telemetry_enabled: bool | None = None
    telemetry_proactive_enabled: bool | None = None
    affection_enabled: bool | None = None
    affection_allow_decrease: bool | None = None
    affection_pet_voice_enabled: bool | None = None
    update_check_enabled: bool | None = None
    home_without_voice: bool | None = None
    home_without_watch: bool | None = None
    bot_name: str | None = None
    bot_language: str | None = None
    bot_system_prompt: str | None = None


def _url_origin_key(raw_url: str) -> str:
    s = (raw_url or "").strip()
    if not s:
        return ""
    if not s.startswith(("http://", "https://")):
        # Keep local/private hosts on http:// so origin comparisons stay accurate
        from .model_profiles import is_local_endpoint

        s = f"{'http' if is_local_endpoint(s) else 'https'}://{s}"
    p = urlparse(s)
    scheme = (p.scheme or "https").lower()
    host = (p.hostname or "").lower()
    port = p.port or (443 if scheme == "https" else 80)
    return f"{scheme}://{host}:{port}" if host else ""


def max_pinned_memories(max_items: int) -> int:
    """How many of the pinned memories go along with a conversation, when `max_items` is the setting for all of them together.
    Whoever has set that lower than it comes wants short requests."""
    return max_items if max_items < GatewaySettings.model_fields["memory_max_prompt_items"].default else max(40, min(max_items, 60))


def omlx_key_for(settings: GatewaySettings, url: str) -> str:
    """The shared key belongs to the shared oMLX: a model or a voice at another address does not get it (C-62)."""

    def computer(raw_url: str) -> str:  # this one has several names (C-64)
        return re.sub(r"//(?:localhost|127\.0\.0\.1|::1):", "//localhost:", _url_origin_key(raw_url))

    return settings.omlx_api_key.strip() if not (url or "").strip() or computer(url) == computer(settings.omlx_base_url) else ""


def _shared_voice_origins(provider: str, asr_url: str, tts_url: str, fallback_omlx_url: str) -> tuple[str, str]:
    if provider == "none":
        return "", ""
    eff_asr = (asr_url or "").strip()
    if not eff_asr:
        if provider == "openai_audio":
            eff_asr = "https://api.openai.com"
        elif provider == "omlx":
            eff_asr = (fallback_omlx_url or "").strip()
    asr_origin = _url_origin_key(eff_asr)
    tts_origin = _url_origin_key(tts_url) or asr_origin
    return asr_origin, tts_origin


def _backup_voice_origins(provider: str, asr_url: str, tts_url: str) -> tuple[str, str]:
    if provider == "none":
        return "", ""
    eff_asr = (asr_url or "").strip()
    if not eff_asr and provider == "openai_audio":
        eff_asr = "https://api.openai.com"
    asr_origin = _url_origin_key(eff_asr)
    tts_origin = _url_origin_key(tts_url) or asr_origin
    return asr_origin, tts_origin


def _fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class ConfigManager:
    """Manages env defaults + persisted runtime overrides edited from the Web UI or Watch."""

    def __init__(self) -> None:
        self.settings = GatewaySettings()
        self._env_access_token = (os.environ.get("WATCHBOT_ACCESS_TOKEN") or self.settings.watchbot_access_token or "").strip()
        self._corrupt_detected = False
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        from .c20_migration import migrate_runtime_config_c20

        migrate_runtime_config_c20(RUNTIME_CONFIG_PATH, self.settings)
        self._load_overrides()
        lang.use(self.settings.ui_language)
        clock.use(self.settings.timezone)

    def _load_overrides(self) -> None:
        if not is_there(RUNTIME_CONFIG_PATH):
            return
        raw, was_corrupt = load_json_safe(RUNTIME_CONFIG_PATH, kind=dict, log=logger)
        if was_corrupt:
            self._corrupt_detected = True
            # Fail closed: never allow a corrupted runtime_config.json to silently disable auth!
            if self._env_access_token:
                self.settings.watchbot_access_token = self._env_access_token
            elif not (self.settings.watchbot_access_token or "").strip():
                ephemeral = secrets.token_urlsafe(24)
                self.settings.watchbot_access_token = ephemeral
                logger.error(
                    "runtime_config.json at %s was corrupt and WATCHBOT_ACCESS_TOKEN is unset; "
                    "fail-closed ephemeral access token activated. Recovery: (1) set WATCHBOT_ACCESS_TOKEN=<token> "
                    "in gateway/.env or systemd and restart, or (2) repair %s from the preserved .corrupt-* backup.",
                    RUNTIME_CONFIG_PATH,
                    RUNTIME_CONFIG_PATH,
                )
            return
        if raw.get("ja_subtitle_mode") == "ja":  # before C-33 part 2 there were subtitles for Japanese only
            raw.setdefault("subtitle_language", "original")
        if "shared_voice_provider" not in self.settings.model_fields_set:  # saved before C-8: the voice was always that of the Mac
            raw.setdefault("shared_voice_provider", "omlx")
        for key, value in raw.items():
            if hasattr(self.settings, key) and value is not None:
                try:
                    setattr(self.settings, key, value)
                except Exception as exc:
                    logger.warning("Ignoring invalid runtime_config key %s: %s", key, what_failed(exc))
        # WATCHBOT_ACCESS_TOKEN comes first, unless the console has changed the key since: then the one in .env is an old one,
        # and the next start must not let it in again (C-51). Another key in .env counts again.
        env_override = (os.environ.get("WATCHBOT_ACCESS_TOKEN") or "").strip()
        if env_override and self.settings.env_key_replaced != _fingerprint(env_override):
            self.settings.watchbot_access_token = env_override
            self.settings.env_key_replaced = ""

    @property
    def language(self) -> str:
        """Of the console and of what the Gateway says."""
        return self.settings.ui_language or lang.LANGUAGES[0]

    def update(self, patch: RuntimeConfigUpdate) -> GatewaySettings:
        key_before, before = self.settings.watchbot_access_token, self.settings.model_copy()
        for key, value in self._resolve_updates(patch).items():
            setattr(self.settings, key, value)
        if not self.settings.watchbot_access_token.strip():
            self.settings.console_password_hash = ""  # without a key only this computer gets in, and it needs no password
        if self.settings.watchbot_access_token != key_before:
            self.settings.console_signed_in_since = secrets.token_hex(8)
            self.settings.env_key_replaced = _fingerprint(self._env_access_token) if self._env_access_token else ""
        self._save_or_undo(before)
        lang.use(self.settings.ui_language)
        clock.use(self.settings.timezone)
        return self.settings

    def set_console_password(self, password_hash: str) -> None:
        before = self.settings.model_copy()
        self.settings.console_password_hash = password_hash
        self.settings.console_signed_in_since = secrets.token_hex(8)
        self._save_or_undo(before)

    def preview(self, patch: RuntimeConfigUpdate) -> GatewaySettings:
        """The settings as they would be after saving `patch`, without saving them (for test buttons)."""
        return self.settings.model_copy(update=self._resolve_updates(patch))

    def _resolve_updates(self, patch: RuntimeConfigUpdate) -> dict[str, Any]:
        """Turn a patch into final values: masked keys stay as stored, keys are dropped when their server changes."""
        updates = patch.model_dump(exclude_none=True)
        if old := updates.pop("ja_subtitle_mode", None):
            updates.setdefault("subtitle_language", "original" if old == "ja" else "ui")

        def settle_key(name: str, before: str, now: str, none: str = "") -> None:
            """R5: a stored key stays only with the server it was meant for. One that is entered needs a server as well: kept
            without, it would go to whichever address is entered next (C-66). So would one that was kept before that (C-69)."""
            entered = updates.get(name, "***") != "***"
            if (entered and not now) or (not entered and before != now):
                updates[name] = none

        for url, name, none in (("omlx_base_url", "omlx_api_key", "not-needed"), ("memory_embedding_base_url", "memory_embedding_api_key", "")):
            before = getattr(self.settings, url)
            settle_key(name, _url_origin_key(before), _url_origin_key(updates.get(url, before)), none)
        old_sv_asr, old_sv_tts = _shared_voice_origins(
            self.settings.shared_voice_provider,
            self.settings.shared_voice_asr_base_url,
            self.settings.shared_voice_tts_base_url,
            self.settings.omlx_base_url,
        )
        new_sv_asr, new_sv_tts = _shared_voice_origins(
            updates.get("shared_voice_provider", self.settings.shared_voice_provider),
            updates.get("shared_voice_asr_base_url", self.settings.shared_voice_asr_base_url),
            updates.get("shared_voice_tts_base_url", self.settings.shared_voice_tts_base_url),
            updates.get("omlx_base_url", self.settings.omlx_base_url),
        )
        settle_key("shared_voice_asr_api_key", old_sv_asr, new_sv_asr)
        settle_key("shared_voice_tts_api_key", old_sv_tts, new_sv_tts)
        old_bv_asr, old_bv_tts = _backup_voice_origins(
            self.settings.backup_voice_provider,
            self.settings.backup_voice_asr_base_url,
            self.settings.backup_voice_tts_base_url,
        )
        new_bv_asr, new_bv_tts = _backup_voice_origins(
            updates.get("backup_voice_provider", self.settings.backup_voice_provider),
            updates.get("backup_voice_asr_base_url", self.settings.backup_voice_asr_base_url),
            updates.get("backup_voice_tts_base_url", self.settings.backup_voice_tts_base_url),
        )
        settle_key("backup_voice_asr_api_key", old_bv_asr, new_bv_asr)
        settle_key("backup_voice_tts_api_key", old_bv_tts, new_bv_tts)
        if "memory_extract_model_profile_id" in updates:
            mp_val = str(updates["memory_extract_model_profile_id"] or "").strip()
            updates["memory_extract_model_profile_id"] = "" if mp_val == "auto" else mp_val
            if "memory_extract_provider" not in updates:
                if mp_val == "qwen":
                    updates["memory_extract_provider"] = "omlx"
                elif mp_val == "gemini":
                    updates["memory_extract_provider"] = "gemini"
                else:
                    updates["memory_extract_provider"] = "auto"
        elif "memory_extract_provider" in updates:
            legacy_prov = str(updates["memory_extract_provider"] or "auto").strip().lower()
            if legacy_prov == "omlx":
                updates["memory_extract_model_profile_id"] = "qwen"
            elif legacy_prov == "gemini":
                updates["memory_extract_model_profile_id"] = "gemini"
            else:
                updates["memory_extract_model_profile_id"] = ""
        secret_keys = (
            "gemini_api_key",
            "tavily_api_key",
            "watchbot_access_token",
            "omlx_api_key",
            "memory_embedding_api_key",
            "shared_voice_asr_api_key",
            "shared_voice_tts_api_key",
            "backup_voice_asr_api_key",
            "backup_voice_tts_api_key",
        )
        return {
            key: value
            for key, value in updates.items()
            if hasattr(self.settings, key) and not (key in secret_keys and value == "***")
        }

    def _file(self) -> Path:
        return RUNTIME_CONFIG_PATH

    def as_it_is(self) -> Callable[[], None]:
        """Remembers the settings of now. The function that it returns puts them back (`all_or_nothing`)."""
        before = self.settings.model_copy()
        return lambda: self._put_back(before)

    def _put_back(self, before: GatewaySettings) -> None:
        for key in type(before).model_fields:  # the same object as before: everybody holds on to it
            setattr(self.settings, key, getattr(before, key))

    def _save_or_undo(self, before: GatewaySettings) -> None:
        try:
            self._save_overrides()
        except Exception:
            self._put_back(before)
            raise

    def _save_overrides(self) -> None:
        from .c20_migration import C20_SCHEMA_VERSION

        payload = self.settings.model_dump()
        payload["schema_version"] = C20_SCHEMA_VERSION
        atomic_write_json(RUNTIME_CONFIG_PATH, payload)

    def public_dict(self) -> dict:
        data = self.settings.model_dump()
        data["memory_max_pinned"] = max_pinned_memories(self.settings.memory_max_prompt_items)  # for the page of the memories
        data["ja_subtitle_mode"] = "ja" if self.settings.subtitle_language == "original" else "zh_tw"  # for the original console
        has_key = bool(data.get("gemini_api_key"))
        data["gemini_api_key_set"] = has_key
        data["gemini_api_key"] = "***" if has_key else ""
        data["search_service_now"] = self.settings.search_service_now
        data["tavily_api_key_set"] = bool(self.settings.tavily_api_key.strip())
        data["tavily_api_key"] = "***" if data["tavily_api_key_set"] else ""
        omlx_key = (data.get("omlx_api_key") or "").strip()
        has_omlx_key = bool(omlx_key and omlx_key != "not-needed")
        data["omlx_api_key_set"] = has_omlx_key
        data["omlx_api_key"] = "***" if has_omlx_key else ""
        emb_key = (data.get("memory_embedding_api_key") or "").strip()
        has_emb_key = bool(emb_key and emb_key != "not-needed")
        data["memory_embedding_api_key_set"] = has_emb_key
        data["memory_embedding_api_key"] = "***" if has_emb_key else ""
        sv_asr_key = (data.get("shared_voice_asr_api_key") or "").strip()
        has_sv_asr_key = bool(sv_asr_key and sv_asr_key != "not-needed")
        data["shared_voice_asr_api_key_set"] = has_sv_asr_key
        data["shared_voice_asr_api_key"] = "***" if has_sv_asr_key else ""
        sv_tts_key = (data.get("shared_voice_tts_api_key") or "").strip()
        has_sv_tts_key = bool(sv_tts_key and sv_tts_key != "not-needed")
        data["shared_voice_tts_api_key_set"] = has_sv_tts_key
        data["shared_voice_tts_api_key"] = "***" if has_sv_tts_key else ""
        bv_asr_key = (data.get("backup_voice_asr_api_key") or "").strip()
        has_bv_asr_key = bool(bv_asr_key and bv_asr_key != "not-needed")
        data["backup_voice_asr_api_key_set"] = has_bv_asr_key
        data["backup_voice_asr_api_key"] = "***" if has_bv_asr_key else ""
        bv_tts_key = (data.get("backup_voice_tts_api_key") or "").strip()
        has_bv_tts_key = bool(bv_tts_key and bv_tts_key != "not-needed")
        data["backup_voice_tts_api_key_set"] = has_bv_tts_key
        data["backup_voice_tts_api_key"] = "***" if has_bv_tts_key else ""
        has_token = bool((data.get("watchbot_access_token") or "").strip())
        data["access_token_enabled"] = has_token
        data["console_password_set"] = bool(data.pop("console_password_hash", ""))
        data.pop("console_signed_in_since", None)
        data.pop("env_key_replaced", None)
        data["watchbot_access_token"] = "***" if has_token else ""
        sv_prov = (self.settings.shared_voice_provider or "omlx").strip().lower()
        if sv_prov == "none":
            data["voice_service_configured"] = False
        elif sv_prov == "omlx":
            data["voice_service_configured"] = bool((self.settings.omlx_base_url or "").strip())
        elif sv_prov == "openai_audio":
            data["voice_service_configured"] = bool(
                (self.settings.shared_voice_asr_base_url or "").strip()
                or (self.settings.shared_voice_tts_base_url or "").strip()
                or has_sv_asr_key
                or has_sv_tts_key
            )
        else:
            data["voice_service_configured"] = bool(
                (self.settings.shared_voice_asr_base_url or "").strip()
                or (self.settings.shared_voice_tts_base_url or "").strip()
            )
        bv_prov = (self.settings.backup_voice_provider or "none").strip().lower()
        if bv_prov == "none":
            data["backup_voice_configured"] = False
        elif bv_prov == "openai_audio":
            data["backup_voice_configured"] = bool(
                (self.settings.backup_voice_asr_base_url or "").strip()
                or (self.settings.backup_voice_tts_base_url or "").strip()
                or has_bv_asr_key
                or has_bv_tts_key
            )
        else:
            data["backup_voice_configured"] = bool(
                (self.settings.backup_voice_asr_base_url or "").strip()
                or (self.settings.backup_voice_tts_base_url or "").strip()
            )
        return data
