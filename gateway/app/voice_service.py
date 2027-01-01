from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
from dataclasses import dataclass, replace
import inspect
import json
import logging
import math
import re
import struct
import time
from typing import Any, Awaitable, Callable, Literal

import httpx

from .config import GatewaySettings, omlx_key_for
from .engines.base import strip_rp_artifacts, without_actions
from .host import connection_advice
from .lang import tr
from .languages import as_heard, language_of
from .model_profiles import (
    LLMHTTPError,
    ModelNotSelectedError,
    ModelProfile,
    ModelProfileManager,
    format_llm_http_error,
)
from .profiles import CharacterProfile, ProfileManager
from .protocol import WATCH_INPUT_SAMPLE_RATE, WATCH_OUTPUT_SAMPLE_RATE, pcm16_to_wav_bytes, wav_bytes_to_pcm16
from .spoken import is_chinese
from .storage import sanitize_error_message, what_failed
from .text_convert import converter
from .voice_profiles import (
    DEFAULT_PRESET_VOICES,
    QWEN3_TTS_PRESET_VOICES,
    SUPPORTED_VOICE_LANGUAGES,
    VoiceProfile,
    VoiceProfileManager,
)
from .voice_providers import base as _voice_base
from .voice_providers import (
    OPENAI_AUDIO_DEFAULT_ASR_MODEL,
    OPENAI_AUDIO_DEFAULT_BASE_URL,
    OPENAI_AUDIO_DEFAULT_TTS_MODEL,
    OPENAI_AUDIO_DEFAULT_TTS_VOICE,
    VOICE_CONNECT_TIMEOUT_SEC,
    VoiceCapabilities,
    VoiceProvider,
    VoiceProviderKind,
    VoiceServiceConfig,
    VoiceSynthesisContext,
    decode_openai_audio_response,
    get_voice_provider,
    is_openai_official_voice_url,
    list_voice_providers_public,
    normalize_openai_audio_base_url,
    normalize_service_base_url,
)
from .web_search import strip_urls_for_speech

logger = logging.getLogger("watchbot.voice")

SPEAKABLE_RE = re.compile(r"[0-9A-Za-z\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0000FE00-\U0000FE0F"
    "\u200d"
    "]+",
    flags=re.UNICODE,
)

VOICE_TEST_SENTENCES = {"zh": "你好，語音測試正常。", "ja": "こんにちは。音声テストは正常です。", "en": "Hello. The voice test is working."}
VOICE_PROBE_TIMEOUT_SEC = 3.0
VOICE_RECOVERY_INTERVAL_SEC = 30.0
FAILOVER_HTTP_STATUS_CODES: frozenset[int] = frozenset({502, 503, 504})

_TTS_TURN_STATE: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "watchbot_tts_turn_state",
    default=None,
)


@contextlib.contextmanager
def voice_turn_scope():
    """Keep one reply on a single TTS route so mid-reply recovery never changes voice mid-answer."""
    state: dict[str, Any] = {}
    token = _TTS_TURN_STATE.set(state)
    try:
        yield state
    finally:
        _TTS_TURN_STATE.reset(token)


class VoiceServiceNotConfiguredError(RuntimeError):
    """Raised when ASR is requested while no voice service is configured (text-only mode)."""


class VoiceServiceUnreachableError(RuntimeError):
    """Raised when a voice service cannot be reached and no working backup service is available."""


def is_voice_failover_error(exc: BaseException) -> bool:
    """Return True ONLY for connectivity/unreachable errors (timeout, connect, disconnect, HTTP 502/503/504).

    HTTP 400/401/403/404/422/500 indicate configuration or request issues and MUST NOT fail over.
    """
    if isinstance(exc, VoiceServiceUnreachableError):
        return True
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, httpx.ProxyError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        resp = getattr(exc, "response", None)
        return resp is not None and resp.status_code in FAILOVER_HTTP_STATUS_CODES
    return False


def missing_part(exc: BaseException) -> str:
    """`asr`, `zh` or `ja`, when our own voice-cpu answered that this was not installed with it."""
    return exc.response.headers.get("x-voice-missing", "") if isinstance(exc, httpx.HTTPStatusError) else ""


def _model_not_there(resp: httpx.Response | None) -> str:
    """The model that was asked for, when a 404 is about it and not about the address."""
    try:
        model = str(json.loads(resp.request.content)["model"]) if resp is not None else ""
        return sanitize_error_message(model, strip_urls=True) if model and model in resp.text else ""  # somebody can have put a key there
    except Exception:  # it was no JSON, or cannot be read any more
        return ""


def format_service_error(exc: BaseException, *, kind: Literal["voice", "llm", "service"] = "voice") -> str:
    """Format connectivity or HTTP errors into a short sentence in the language of the console (never blank)."""
    if isinstance(exc, (VoiceServiceNotConfiguredError, VoiceServiceUnreachableError, ModelNotSelectedError)):
        return str(exc) or tr("語音服務沒有回應")
    if isinstance(exc, LLMHTTPError):
        return format_llm_http_error(
            exc.status_code,
            exc.body,
            content_type=exc.content_type,
            model=exc.model,
        )
    if type(exc).__module__.startswith("google.genai") and isinstance(exc.__cause__, httpx.TransportError):
        exc = exc.__cause__  # its package only says "Connection error."
    label = {"voice": tr("語音服務"), "llm": tr("對話模型"), "service": tr("此服務")}[kind]

    def say(text: str, **values: object) -> str:
        said = tr(text, label=label, **values)
        return said[:1].upper() + said[1:]

    if isinstance(exc, (httpx.LocalProtocolError, httpx.UnsupportedProtocol, httpx.InvalidURL, UnicodeEncodeError)):
        return say("{label}的網址或金鑰格式錯誤")
    if isinstance(exc, httpx.ConnectTimeout):
        return say("{label}沒有回應")
    if isinstance(exc, httpx.ReadTimeout):
        return say("{label}回應逾時")
    if isinstance(exc, httpx.TimeoutException):
        return say("{label}沒有回應")
    if isinstance(exc, httpx.ConnectError):
        return say("無法連線到{label}")
    if isinstance(exc, (httpx.ProtocolError, httpx.NetworkError, httpx.ProxyError)):
        return say("{label}連線中斷")
    if isinstance(exc, httpx.HTTPStatusError):
        resp = getattr(exc, "response", None)
        code = resp.status_code if resp is not None else 0
        if kind == "llm":
            body = ""
            ctype = ""
            if resp is not None:
                try:
                    body = resp.text
                except Exception:
                    body = ""
                ctype = resp.headers.get("content-type", "")
            return format_llm_http_error(code, body, content_type=ctype)
        if part := missing_part(exc):
            return {"asr": tr("語音服務未安裝語音辨識"), "ja": tr("語音服務未安裝日語")}.get(part) or tr("語音服務未安裝中文")
        if code in (502, 503, 504):
            return say("{label}暫時無法使用（{code}）", code=code)
        if code in (401, 403):
            return say("{label}驗證失敗（{code}）", code=code)
        if code == 404 and (model := _model_not_there(resp)):
            return say("{label}找不到模型「{model}」", model=model)
        if code == 404:
            return say("找不到{label}（404）")
        if code in (400, 422):
            return say("{label}拒絕要求（{code}）", code=code)
        if code == 500:
            return say("{label}發生內部錯誤（500）")
        return say("{label}回應錯誤（{code}）", code=code) if code else say("{label}回應錯誤")
    if isinstance(exc, json.JSONDecodeError):
        return say("{label}傳回的格式錯誤")
    clean = sanitize_error_message(exc, strip_urls=True)
    return clean or say("{label}沒有回應")


def explain_service_error(exc: BaseException, *, kind: Literal["voice", "llm", "service"] = "service") -> str:
    """The same, and what to look at. For the pages where an address is entered; a watch has no room for it."""
    said, advice = format_service_error(exc, kind=kind), connection_advice(exc)
    return tr("{said}。{advice}", said=said, advice=advice) if advice else said


@dataclass
class _OfflineEndpoint:
    role: Literal["asr", "tts"]
    base_url: str
    headers: dict[str, str]
    last_error: str
    backup: bool  # it matters only while the main service is away as well


_HAN_RE = re.compile("[\u3400-\u9fff]")


def _call_her(text: str, name: str, called: str, language: str) -> str:
    """Her name as it is said in this language, also where the model wrote the other one."""
    if not called or not name or name == called or (language == "zh" and _HAN_RE.search(name)):
        return text  # a name in Chinese can be read in Chinese: 大肥魚 calls herself 汐可, and still says 「我才不是大肥魚」
    return re.sub(rf"(?<![A-Za-z]){re.escape(name)}(?![A-Za-z])", lambda _: called, text)


def apply_ja_name_phonetics(text: str) -> str:
    """Keep character names sounding like their original Mandarin pronunciation in Japanese TTS."""
    return (
        text.replace("千問", "チェンウェン")
        .replace("千问", "チェンウェン")
        .replace("哈基米", "ハージーミー")
        .replace("ハジミ", "ハージーミー")
    )


def _clean_for_tts(text: str) -> str:
    cleaned = strip_rp_artifacts(text)
    cleaned = without_actions(strip_urls_for_speech(cleaned))
    cleaned = cleaned.replace("||", " ").replace("｜｜", " ")
    cleaned = EMOJI_RE.sub("", cleaned).strip()
    if not SPEAKABLE_RE.search(cleaned):
        return ""
    return cleaned


def _detect_tts_language(text: str) -> str | None:
    if re.search(r"[\u3040-\u30ff]", text):
        return "Japanese"
    if re.search(r"[\u4e00-\u9fff]", text):
        return "Chinese"
    if re.search(r"[A-Za-z]", text):
        return "English"
    return None


def _synthetic_ref_wav_b64() -> str:
    """A 1.5 s 440 Hz tone as base64, for testing a Base-only server without any recording.

    vLLM-Omni refuses reference audio shorter than one second.
    """
    rate = 24000
    n = int(rate * 1.5)
    samples = bytearray()
    for i in range(n):
        val = int(8000 * math.sin(2.0 * math.pi * 440.0 * i / rate))
        samples.extend(struct.pack("<h", val))
    wav_bytes = pcm16_to_wav_bytes(bytes(samples), sample_rate=rate)
    return base64.b64encode(wav_bytes).decode("ascii")


class VoiceService:
    """Unified multi-provider ASR & TTS service (oMLX, vLLM-Omni, SGLang-Omni, OpenAI Audio)."""

    def __init__(
        self,
        get_settings: Callable[[], GatewaySettings],
        profile_mgr: ProfileManager | None = None,
        model_mgr: ModelProfileManager | None = None,
        voice_mgr: VoiceProfileManager | None = None,
        *,
        get_http_client: Callable[[], httpx.AsyncClient] | None = None,
        has_connected_clients: Callable[[], bool] | None = None,
        on_status_change: Callable[[dict[str, Any], dict[str, Any]], Awaitable[None] | None] | None = None,
        probe_interval_sec: float = VOICE_RECOVERY_INTERVAL_SEC,
        probe_timeout_sec: float = VOICE_PROBE_TIMEOUT_SEC,
    ) -> None:
        self._get_settings = get_settings
        self._profile_mgr = profile_mgr
        self._model_mgr = model_mgr
        self._voice_mgr = voice_mgr
        self._external_get_http_client = get_http_client
        self._has_connected_clients_cb = has_connected_clients
        self._on_status_change = on_status_change
        self._probe_interval_sec = float(probe_interval_sec)
        self._probe_timeout_sec = float(probe_timeout_sec)
        self._provider_state: dict[str, Any] = {}
        self._http_client: httpx.AsyncClient | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None
        self._offline_endpoints: dict[tuple[str, str], _OfflineEndpoint] = {}
        self._probe_task: asyncio.Task[None] | None = None
        self._probe_lock: asyncio.Lock | None = None
        self._probe_lock_loop: asyncio.AbstractEventLoop | None = None
        self._last_emitted_status: dict[str, Any] | None = None

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._external_get_http_client is not None:
            return self._external_get_http_client()
        loop = asyncio.get_running_loop()
        if self._http_client is None or self._http_client.is_closed or self._http_loop is not loop:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(120.0, connect=_voice_base.VOICE_CONNECT_TIMEOUT_SEC),
                limits=httpx.Limits(max_keepalive_connections=6, max_connections=12),
            )
            self._http_loop = loop
        return self._http_client

    def _has_connected_clients(self) -> bool:
        if self._has_connected_clients_cb is None:
            return False
        try:
            return bool(self._has_connected_clients_cb())
        except Exception:
            return False

    def _get_probe_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._probe_lock is None or self._probe_lock_loop is not loop:
            self._probe_lock = asyncio.Lock()
            self._probe_lock_loop = loop
        return self._probe_lock

    async def aclose(self) -> None:
        self._stop_probe_loop()
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
        self._http_client = None
        self._http_loop = None

    @property
    def settings(self) -> GatewaySettings:
        return self._get_settings()

    def _active_profile(self, override: CharacterProfile | None = None) -> CharacterProfile | None:
        if override is not None:
            return override
        return self._profile_mgr.active_profile if self._profile_mgr is not None else None

    def _active_model_profile(self, profile: CharacterProfile | None = None) -> ModelProfile | None:
        if self._model_mgr is None:
            return None
        return self._model_mgr.resolve_for_character(self._active_profile(profile))

    def _active_voice_profile(
        self,
        profile: CharacterProfile | None = None,
        voice_profile: VoiceProfile | None = None,
    ) -> VoiceProfile | None:
        if voice_profile is not None:
            return voice_profile
        if self._voice_mgr is None:
            return None
        return self._voice_mgr.resolve_for_character(self._active_profile(profile))

    def _as_heard(self, text: str) -> str:
        return as_heard(self.settings, text)

    def _to_tts_input(self, text: str, lang: str | None) -> str:
        if self.settings.dual_track_opencc and lang == "Chinese":
            return converter.to_simplified(text)
        return text

    # ---- Unified VoiceServiceConfig resolution (Shared + Per-Model use the exact same structure) ----

    def resolve_shared_config(self, settings: GatewaySettings | None = None) -> VoiceServiceConfig:
        """Build the shared `VoiceServiceConfig`.

        oMLX uses only the `omlx_*` settings. The console keeps the `shared_voice_*` fields of the other services
        when the user goes back to the Mac, so reading them here would keep talking to the previous server.
        """
        s = settings if settings is not None else self.settings
        prov: VoiceProviderKind = s.shared_voice_provider or "omlx"
        if prov == "none":
            return VoiceServiceConfig(provider="none")
        if prov == "omlx":
            return VoiceServiceConfig(
                provider="omlx",
                asr_base_url=s.omlx_base_url,
                asr_api_key=s.omlx_api_key,
                asr_model=s.omlx_stt_model,
                tts_base_model=s.omlx_tts_base_model,
                tts_design_model=s.omlx_tts_model,
                tts_custom_voice_model=s.omlx_tts_custom_voice_model,
                tts_voice=s.omlx_tts_voice,
            )
        return VoiceServiceConfig(
            provider=prov,
            asr_base_url=(s.shared_voice_asr_base_url or "").strip(),
            asr_api_key=(s.shared_voice_asr_api_key or "").strip(),
            asr_model=(s.shared_voice_asr_model or "").strip(),
            tts_base_url=(s.shared_voice_tts_base_url or "").strip(),
            tts_api_key=(s.shared_voice_tts_api_key or "").strip(),
            tts_base_model=(s.shared_voice_tts_base_model or "").strip(),
            tts_design_model=(s.shared_voice_tts_design_model or "").strip(),
            tts_custom_voice_model=(s.shared_voice_tts_custom_voice_model or "").strip(),
            tts_model=(s.shared_voice_tts_model or "").strip(),
            tts_voice=(s.shared_voice_tts_voice or "").strip(),
        )

    def resolve_backup_config(self, settings: GatewaySettings | None = None) -> VoiceServiceConfig:
        """Build the backup `VoiceServiceConfig` (returns `provider="none"` when no backup is configured)."""
        s = settings if settings is not None else self.settings
        prov: VoiceProviderKind = s.backup_voice_provider or "none"
        if prov == "none":
            return VoiceServiceConfig(provider="none")
        if prov == "omlx":
            # One address serves both ASR and TTS; `backup_voice_tts_*` may be left over from another service.
            return VoiceServiceConfig(
                provider="omlx",
                asr_base_url=(s.backup_voice_asr_base_url or "").strip(),
                asr_api_key=(s.backup_voice_asr_api_key or "").strip(),
                asr_model=(s.backup_voice_asr_model or "").strip() or s.omlx_stt_model,
                tts_base_model=(s.backup_voice_tts_base_model or "").strip() or s.omlx_tts_base_model,
                tts_design_model=(s.backup_voice_tts_design_model or "").strip() or s.omlx_tts_model,
                tts_custom_voice_model=(s.backup_voice_tts_custom_voice_model or "").strip() or s.omlx_tts_custom_voice_model,
                tts_voice=(s.backup_voice_tts_voice or "").strip() or s.omlx_tts_voice,
            )
        return VoiceServiceConfig(
            provider=prov,
            asr_base_url=(s.backup_voice_asr_base_url or "").strip(),
            asr_api_key=(s.backup_voice_asr_api_key or "").strip(),
            asr_model=(s.backup_voice_asr_model or "").strip(),
            tts_base_url=(s.backup_voice_tts_base_url or "").strip(),
            tts_api_key=(s.backup_voice_tts_api_key or "").strip(),
            tts_base_model=(s.backup_voice_tts_base_model or "").strip(),
            tts_design_model=(s.backup_voice_tts_design_model or "").strip(),
            tts_custom_voice_model=(s.backup_voice_tts_custom_voice_model or "").strip(),
            tts_model=(s.backup_voice_tts_model or "").strip(),
            tts_voice=(s.backup_voice_tts_voice or "").strip(),
        )

    def resolve_service_config(
        self,
        profile: CharacterProfile | None = None,
        *,
        model_profile: ModelProfile | None = None,
    ) -> VoiceServiceConfig:
        """Resolve the effective `VoiceServiceConfig` for a character or ModelProfile."""
        s = self.settings
        mp = model_profile if model_profile is not None else self._active_model_profile(profile)
        if mp is None or mp.voice_pipeline in ("shared_omlx", "gemini_live"):
            return self.resolve_shared_config(s)
        if mp.voice_pipeline == "custom_omlx":
            # One address serves both ASR and TTS; `voice_tts_*` may be left over from another service.
            return VoiceServiceConfig(
                provider="omlx",
                asr_base_url=(mp.voice_base_url or "").strip() or s.omlx_base_url,
                asr_api_key=(mp.voice_api_key or "").strip() or omlx_key_for(s, mp.voice_base_url),
                asr_model=(mp.asr_model or "").strip() or s.omlx_stt_model,
                tts_base_model=(mp.tts_base_model or "").strip() or s.omlx_tts_base_model,
                tts_design_model=(mp.tts_design_model or "").strip() or s.omlx_tts_model,
                tts_custom_voice_model=(mp.tts_custom_voice_model or "").strip() or s.omlx_tts_custom_voice_model,
                tts_voice=s.omlx_tts_voice,
            )
        if mp.voice_pipeline in ("vllm_omni", "sglang_omni"):
            return VoiceServiceConfig(
                provider=mp.voice_pipeline,
                asr_base_url=(mp.voice_base_url or "").strip(),
                asr_api_key=(mp.voice_api_key or "").strip(),
                asr_model=(mp.asr_model or "").strip(),
                tts_base_url=(mp.voice_tts_base_url or "").strip(),
                tts_api_key=(mp.voice_tts_api_key or "").strip(),
                tts_base_model=(mp.tts_base_model or "").strip(),
                tts_design_model=(mp.tts_design_model or "").strip(),
                tts_custom_voice_model=(mp.tts_custom_voice_model or "").strip(),
                tts_model=(mp.voice_tts_model or "").strip(),
                tts_voice=(mp.voice_tts_voice or "").strip(),
            )
        if mp.voice_pipeline == "openai_audio":
            return VoiceServiceConfig(
                provider="openai_audio",
                asr_base_url=(mp.voice_base_url or "").strip(),
                asr_api_key=(mp.voice_api_key or "").strip(),
                asr_model=(mp.asr_model or "").strip(),
                tts_base_url=(mp.voice_tts_base_url or "").strip(),
                tts_api_key=(mp.voice_tts_api_key or "").strip(),
                tts_model=(mp.voice_tts_model or "").strip(),
                tts_voice=(mp.voice_tts_voice or "").strip(),
            )
        return self.resolve_shared_config(s)

    def get_provider(
        self,
        profile: CharacterProfile | None = None,
        *,
        model_profile: ModelProfile | None = None,
    ) -> VoiceProvider:
        cfg = self.resolve_service_config(profile, model_profile=model_profile)
        return get_voice_provider(cfg.provider)

    # ---- Backward-compatible helpers kept for legacy unit tests ----

    def _resolve_voice_cfg(self, profile: CharacterProfile | None = None) -> tuple[str, dict[str, str], str, str, str]:
        cfg = self.resolve_service_config(profile)
        prov = get_voice_provider(cfg.provider)
        base, headers, asr_model = prov.resolve_asr_endpoint(cfg)
        return base, headers, asr_model, cfg.tts_base_model, cfg.tts_design_model

    def _is_openai_audio_pipeline(self, profile: CharacterProfile | None = None) -> bool:
        return self.resolve_service_config(profile).provider == "openai_audio"

    @staticmethod
    def _openai_audio_headers(api_key: str) -> dict[str, str]:
        key = (api_key or "").strip()
        if key and key != "not-needed":
            return {"Authorization": f"Bearer {key}"}
        return {}

    def _resolve_openai_audio_asr_cfg(
        self,
        profile: CharacterProfile | None = None,
        *,
        model_profile: ModelProfile | None = None,
    ) -> tuple[str, dict[str, str], str]:
        cfg = self.resolve_service_config(profile, model_profile=model_profile)
        prov = get_voice_provider("openai_audio")
        return prov.resolve_asr_endpoint(cfg)

    def _resolve_openai_audio_tts_cfg(
        self,
        profile: CharacterProfile | None = None,
        *,
        model_profile: ModelProfile | None = None,
        voice_profile: VoiceProfile | None = None,
    ) -> tuple[str, dict[str, str], str, str]:
        cfg = self.resolve_service_config(profile, model_profile=model_profile)
        vp = (
            voice_profile
            if voice_profile is not None
            else (self._active_voice_profile(profile) if model_profile is None else None)
        )
        prov = get_voice_provider("openai_audio")
        tts_base, headers = prov.resolve_tts_endpoint(cfg)
        eff_tts_raw = (cfg.tts_base_url or "").strip() or (cfg.asr_base_url or "").strip()
        model = (cfg.tts_model or "").strip()
        if not model:
            if is_openai_official_voice_url(eff_tts_raw):
                raise RuntimeError(tr("尚未選擇語音合成模型，請前往「設定 → 語音」選擇"))
            model = OPENAI_AUDIO_DEFAULT_TTS_MODEL
        vp_voice = (vp.openai_voice or "").strip() if vp is not None else ""
        voice = vp_voice or (cfg.tts_voice or "").strip() or OPENAI_AUDIO_DEFAULT_TTS_VOICE
        return tts_base, headers, model, voice

    @staticmethod
    def is_asr_configured(cfg: VoiceServiceConfig) -> bool:
        """Return True when `cfg` has enough endpoint/credential info to call ASR."""
        if cfg.provider == "none":
            return False
        if cfg.provider == "openai_audio":
            key = (cfg.asr_api_key or "").strip()
            has_key = bool(key and key != "not-needed")
            return bool((cfg.asr_base_url or "").strip() or has_key)
        return bool((cfg.asr_base_url or "").strip())

    @staticmethod
    def is_tts_configured(cfg: VoiceServiceConfig) -> bool:
        """Return True when `cfg` has enough endpoint/credential info to call TTS."""
        if cfg.provider == "none":
            return False
        if cfg.provider == "openai_audio":
            asr_key = (cfg.asr_api_key or "").strip()
            tts_key = (cfg.tts_api_key or "").strip()
            has_key = any(k and k != "not-needed" for k in (asr_key, tts_key))
            return bool((cfg.tts_base_url or "").strip() or (cfg.asr_base_url or "").strip() or has_key)
        return bool((cfg.tts_base_url or cfg.asr_base_url or "").strip())

    # ---- Per-Endpoint Offline Cache, Status Reporting, and Recovery Probing (E-9 Step 2) ----

    @staticmethod
    def _resolve_endpoint_info(
        cfg: VoiceServiceConfig,
        role: Literal["asr", "tts"],
    ) -> tuple[str, dict[str, str]] | None:
        if cfg.provider == "none":
            return None
        prov = get_voice_provider(cfg.provider)
        try:
            if role == "asr":
                base, headers, _ = prov.resolve_asr_endpoint(cfg)
            else:
                base, headers = prov.resolve_tts_endpoint(cfg)
            return base.rstrip("/"), headers
        except Exception:
            return None

    def is_endpoint_offline(self, role: Literal["asr", "tts"], base_url: str) -> bool:
        return (role, base_url.rstrip("/")) in self._offline_endpoints

    def _offline(self, cfg: VoiceServiceConfig, role: Literal["asr", "tts"]) -> _OfflineEndpoint | None:
        """What is known about this service while it is away."""
        info = self._resolve_endpoint_info(cfg, role)
        return self._offline_endpoints.get((role, info[0])) if info is not None else None

    def _mark_offline(
        self,
        cfg: VoiceServiceConfig,
        role: Literal["asr", "tts"],
        exc: Exception,
        *,
        backup: bool = False,
    ) -> str:
        """Remember that this service is away, so that nothing waits for it again. Returns what to tell the user."""
        error = format_service_error(exc, kind="voice")
        info = self._resolve_endpoint_info(cfg, role)
        if info is not None:
            base_url, headers = info
            self._offline_endpoints[(role, base_url)] = _OfflineEndpoint(role, base_url, headers, error, backup)
            logger.warning("%s voice %s unreachable (%s): %s", "Backup" if backup else "Primary", role.upper(), base_url, what_failed(exc))
            self._ensure_probe_loop()
        return error

    def status_dict(self, profile: CharacterProfile | None = None) -> dict[str, Any]:
        """Current effective ASR and TTS routing state (`main`, `backup`, `offline`, or `none`)."""
        cfg = self.resolve_service_config(profile)
        backup_cfg = self.resolve_backup_config()

        def route(role: Literal["asr", "tts"], configured: Callable[[VoiceServiceConfig], bool]) -> str:
            if not configured(cfg):
                return "none"
            if self._offline(cfg, role) is None:
                return "main"
            return "backup" if configured(backup_cfg) and self._offline(backup_cfg, role) is None else "offline"

        return {
            "asr": route("asr", self.is_asr_configured),
            "tts": route("tts", self.is_tts_configured),
            "backup_configured": self.is_asr_configured(backup_cfg) or self.is_tts_configured(backup_cfg),
            "backup_provider": backup_cfg.provider,
        }

    async def ask_now(self, profile: CharacterProfile | None = None) -> tuple[str, str, str]:
        """The states of listening and speaking after asking the service whether it is there, and why it is not.

        Without this a service counts as there until somebody needed it in vain. One that was away may be back; apart from
        that nothing changes: who takes over is decided when it is needed."""
        await self.probe_offline_endpoints()
        cfg, status = self.resolve_service_config(profile), self.status_dict(profile)
        backup_cfg, roles, error = self.resolve_backup_config(), ("asr", "tts"), ""
        ready = {"asr": self.is_asr_configured, "tts": self.is_tts_configured}
        known = {role: self._resolve_endpoint_info(cfg, role) for role in roles if status[role] != "none"}
        places = {info[0]: info[1] for role, info in known.items() if info and status[role] == "main"}
        answers = dict(zip(places, await asyncio.gather(*(self._why_away(url, headers) for url, headers in places.items()))))
        # Whoever would stand in is asked as well: both can be away
        stand_ins = {}
        for role, info in known.items():
            away = self._offline(cfg, role)
            why = away.last_error if away else answers.get(info[0], "") if info else ""
            if why:
                status[role], error = "offline", error or why
                if ready[role](backup_cfg) and self._offline(backup_cfg, role) is None:
                    stand_ins[role] = self._resolve_endpoint_info(backup_cfg, role)
        places = {info[0]: info[1] for info in stand_ins.values() if info}
        answers = dict(zip(places, await asyncio.gather(*(self._why_away(url, headers) for url, headers in places.items()))))
        for role, info in stand_ins.items():
            if not info or not answers[info[0]]:
                status[role] = "backup"
        return status["asr"], status["tts"], error

    async def _why_away(self, base_url: str, headers: dict[str, str]) -> str:
        """Asks for the list of models, which costs nothing. Empty when the service is there and knows the key."""
        try:
            timeout = httpx.Timeout(self._probe_timeout_sec, connect=self._probe_timeout_sec)
            resp = await self._get_http_client().get(f"{base_url.rstrip('/')}/models", headers=headers, timeout=timeout)
            if resp.status_code in (401, 403, *FAILOVER_HTTP_STATUS_CODES):
                resp.raise_for_status()
        except Exception as exc:
            return format_service_error(exc, kind="voice")
        return ""

    async def _emit_status_if_changed(
        self,
        prev_status: dict[str, Any],
        *,
        profile: CharacterProfile | None = None,
    ) -> None:
        """`prev_status` counts until something was told. After a change of the settings or of the character it is empty: how it
        was before can no longer be asked, and an open page may show something else (C-74)."""
        curr_status = self.status_dict(profile)
        compare_prev = self._last_emitted_status if self._last_emitted_status is not None else prev_status
        if curr_status == compare_prev:
            return
        self._last_emitted_status = dict(curr_status)
        if self._on_status_change is None:
            return
        try:
            res = self._on_status_change(dict(curr_status), dict(compare_prev))
            if inspect.isawaitable(res):
                await res
        except Exception as exc:
            logger.debug("Voice status callback skipped: %s", exc)

    def _stop_probe_loop(self) -> None:
        task, self._probe_task = self._probe_task, None
        if task is None or task.done():
            return
        try:
            if task is asyncio.current_task():
                return
        except RuntimeError:
            pass
        task.cancel()

    def _ensure_probe_loop(self) -> None:
        if not self._offline_endpoints or not self._has_connected_clients():
            return
        if self._probe_task is not None and not self._probe_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._probe_task = loop.create_task(self._recovery_probe_loop())

    async def _recovery_probe_loop(self) -> None:
        try:
            while self._offline_endpoints and self._has_connected_clients():
                await asyncio.sleep(self._probe_interval_sec)
                if not self._offline_endpoints or not self._has_connected_clients():
                    break
                await self.probe_offline_endpoints()
        except asyncio.CancelledError:
            pass
        finally:
            cur_task = asyncio.current_task()
            if self._probe_task is cur_task:
                self._probe_task = None

    async def probe_endpoint(self, base_url: str, headers: dict[str, str] | None = None) -> bool:
        """Probe `GET <base_url>/models` (3s timeout); any HTTP response except 502/503/504 counts as recovered."""
        url = f"{base_url.rstrip('/')}/models"
        client = self._get_http_client()
        try:
            resp = await client.get(
                url,
                headers=headers or {},
                timeout=httpx.Timeout(self._probe_timeout_sec, connect=self._probe_timeout_sec),
            )
            return resp.status_code not in FAILOVER_HTTP_STATUS_CODES
        except Exception:
            return False

    async def probe_offline_endpoints(self) -> list[tuple[str, str]]:
        """Check every currently offline endpoint once; return list of `(role, base_url)` keys that recovered."""
        if not self._offline_endpoints:
            return []
        async with self._get_probe_lock():
            if not self._offline_endpoints:
                return []
            # Deduplicate probes per unique base_url when ASR & TTS share a single server
            by_url: dict[str, list[_OfflineEndpoint]] = {}
            for ep in self._offline_endpoints.values():
                by_url.setdefault(ep.base_url, []).append(ep)

            urls = list(by_url.keys())
            results = await asyncio.gather(
                *(self.probe_endpoint(u, by_url[u][0].headers) for u in urls),
                return_exceptions=True,
            )
            prev_status = self.status_dict()
            recovered: list[tuple[str, str]] = []
            for url, ok in zip(urls, results):
                if ok is True:
                    for ep in by_url[url]:
                        key = (ep.role, ep.base_url)
                        if key in self._offline_endpoints:
                            self._offline_endpoints.pop(key, None)
                            recovered.append(key)
                            logger.info("Voice %s endpoint recovered: %s", ep.role.upper(), ep.base_url)
            if all(ep.backup for ep in self._offline_endpoints.values()):
                self._offline_endpoints.clear()  # the main service is back, so nobody needs to wait for the backup
            if recovered:
                await self._emit_status_if_changed(prev_status)
            if not self._offline_endpoints:
                self._stop_probe_loop()
            return recovered

    async def on_client_connected(self) -> None:
        """A watch or a console has connected: look at once whether a service is back, then every 30 seconds."""
        if self._offline_endpoints:
            self._ensure_probe_loop()
            await self.probe_offline_endpoints()

    def on_client_disconnected(self) -> None:
        """Called when a watch or monitor WebSocket disconnects; stops 30s loop when 0 clients remain."""
        if not self._has_connected_clients():
            self._stop_probe_loop()

    async def on_config_changed(self) -> None:
        """Reconcile offline cache after voice or model config edits without leaving stale URLs cached."""
        active_urls: set[tuple[str, str]] = set()
        shared_cfg = self.resolve_shared_config()
        for role in ("asr", "tts"):
            info = self._resolve_endpoint_info(shared_cfg, role)  # type: ignore[arg-type]
            if info is not None:
                active_urls.add((role, info[0]))
        if self._model_mgr is not None:
            for mp in self._model_mgr._models.values():
                m_cfg = self.resolve_service_config(model_profile=mp)
                for role in ("asr", "tts"):
                    info = self._resolve_endpoint_info(m_cfg, role)  # type: ignore[arg-type]
                    if info is not None:
                        active_urls.add((role, info[0]))
        for key, ep in list(self._offline_endpoints.items()):
            if ep.backup or key not in active_urls:
                self._offline_endpoints.pop(key, None)
        if not self._offline_endpoints:
            self._stop_probe_loop()
        await self._emit_status_if_changed({})

    async def sync_status_for_active_profile(self) -> None:
        """Broadcast updated `voice_service_status` if switching character changed the active voice status."""
        await self._emit_status_if_changed({})

    @staticmethod
    def _build_backup_synthesis_context(
        ctx: VoiceSynthesisContext,
        vp: VoiceProfile | None,
        backup_cfg: VoiceServiceConfig,
    ) -> VoiceSynthesisContext:
        """Build backup TTS context using `vp.languages[lang].backup_voice`, never inheriting Chinese or primary `openai_voice`."""
        slot = vp.languages.get(ctx.speaks) if vp is not None else None
        backup_voice = (
            ((slot.backup_voice if slot is not None else "") or "").strip()
            if vp is not None
            else ""
        )
        # The recording of her voice was for the main service, and nobody has asked for it to go to another one (C-62)
        mode = "voice_design" if ctx.tts_mode == "voice_clone" else ctx.tts_mode
        ctx = replace(ctx, tts_mode=mode, ref_audio_b64=None, ref_audio_filename="", ref_text="")
        if backup_cfg.provider == "openai_audio":
            return replace(ctx, openai_voice=backup_voice)
        if backup_voice:
            return replace(
                ctx,
                tts_mode="preset",
                openai_voice=backup_voice,
                preset_voice=backup_voice,
            )
        return replace(ctx, openai_voice="")

    # ---- Core ASR & TTS operations ----

    async def transcribe(
        self,
        pcm16_16k: bytes,
        *,
        convert_display: bool = True,
        profile: CharacterProfile | None = None,
        service_config: VoiceServiceConfig | None = None,
        allow_backup: bool = True,
    ) -> str:
        """Send 16kHz PCM16 audio wrapped as WAV to the configured voice provider's ASR endpoint."""
        if len(pcm16_16k) < 1600:
            return ""
        cfg = service_config if service_config is not None else self.resolve_service_config(profile)
        if not self.is_asr_configured(cfg):
            raise VoiceServiceNotConfiguredError(tr("尚未設定語音服務，目前僅支援文字對話"))
        provider = get_voice_provider(cfg.provider)
        wav_bytes = pcm16_to_wav_bytes(pcm16_16k, sample_rate=WATCH_INPUT_SAMPLE_RATE)
        client = self._get_http_client()

        def shown(raw_text: str) -> str:
            return self._as_heard(raw_text) if convert_display else raw_text

        if not allow_backup:
            return shown(await provider.transcribe(client, cfg, wav_bytes))

        prev_status = self.status_dict(profile)
        away = self._offline(cfg, "asr")
        if away is None:
            try:
                return shown(await provider.transcribe(client, cfg, wav_bytes))
            except Exception as exc:
                if not is_voice_failover_error(exc):
                    raise
                error = self._mark_offline(cfg, "asr", exc)
        else:
            error = away.last_error
        try:
            backup_cfg = self.resolve_backup_config()
            if self.is_asr_configured(backup_cfg) and self._offline(backup_cfg, "asr") is None:
                try:
                    return shown(await get_voice_provider(backup_cfg.provider).transcribe(client, backup_cfg, wav_bytes))
                except Exception as exc:
                    if not is_voice_failover_error(exc):
                        raise
                    error = self._mark_offline(backup_cfg, "asr", exc, backup=True)
            raise VoiceServiceUnreachableError(error)
        finally:
            await self._emit_status_if_changed(prev_status, profile=profile)

    def _build_synthesis_context(
        self,
        text: str,
        *,
        profile: CharacterProfile | None = None,
        language_override: str | None = None,
        voice_profile: VoiceProfile | None = None,
    ) -> VoiceSynthesisContext | None:
        cleaned = _clean_for_tts(text)
        if not cleaned:
            return None

        s = self.settings
        prof = self._active_profile(profile)
        vp = self._active_voice_profile(prof, voice_profile=voice_profile)
        lang_mode = language_override or (prof.language_mode if prof is not None else "zh")
        speaks = lang_mode if lang_mode in SUPPORTED_VOICE_LANGUAGES else "zh"
        if speaks == "ja" and is_chinese(cleaned):
            speaks = "zh"
        elif speaks == "en" and language_of(cleaned) in ("zh", "ja"):  # it slipped back: better said right than in English
            speaks = language_of(cleaned)
        is_ja_mode = speaks == "ja"
        lang = {"ja": "Japanese", "en": "English"}.get(speaks) or _detect_tts_language(cleaned)
        said = _call_her(cleaned, prof.name, prof.called.get(speaks, ""), speaks) if prof is not None else cleaned
        tts_text = apply_ja_name_phonetics(said) if is_ja_mode else self._to_tts_input(said, lang)
        # Hard cap tokens for 12Hz Qwen3-TTS (~12 tokens/sec) to prevent infinite-loop OOM!
        safe_max_tokens = min(300, max(120, len(tts_text) * 8))

        if vp is not None and self._voice_mgr is not None:
            resolved = self._voice_mgr.resolve_for_language(
                vp,
                speaks,
                global_default_instruct=s.omlx_tts_instruct,
            )
            ref_text_tts = ""
            if resolved.tts_mode == "voice_clone" and resolved.ref_audio_b64 and resolved.ref_text_raw:
                ref_lang = {"ja": "Japanese", "en": "English"}.get(resolved.used_lang) or _detect_tts_language(resolved.ref_text_raw)
                ref_text_tts = (
                    resolved.ref_text_raw
                    if ref_lang in ("Japanese", "English")
                    else self._to_tts_input(resolved.ref_text_raw, ref_lang)
                )
            return VoiceSynthesisContext(
                tts_text=tts_text,
                language=lang,
                speaks=speaks,
                tts_mode=resolved.tts_mode,
                safe_max_tokens=safe_max_tokens,
                settings=s,
                ref_audio_b64=resolved.ref_audio_b64,
                ref_audio_filename=resolved.ref_audio_filename,
                ref_text=ref_text_tts,
                instruct=resolved.instruct,
                openai_voice=resolved.openai_voice,
                preset_voice=resolved.preset_voice,
                voice_id=vp.id,
                state=self._provider_state,
            )

        # Fallback path when no VoiceProfileManager is attached (legacy CharacterProfile-only tests)
        eff_tts_mode = prof.tts_mode if prof is not None else "voice_design"
        ref_b64: str | None = None
        ref_filename = ""
        ref_text_tts = ""
        if eff_tts_mode == "voice_clone" and prof is not None and self._profile_mgr is not None:
            ref_text_raw = ""
            used_ja_ref = False
            if is_ja_mode:
                ja_b64 = self._profile_mgr.get_ref_audio_base64(prof, lang="ja")
                ja_txt = (prof.ref_text_ja or "").strip()
                if ja_b64 and ja_txt:
                    ref_b64 = ja_b64
                    ref_filename = (prof.ref_audio_file_ja or "").strip()
                    ref_text_raw = ja_txt
                    used_ja_ref = True
            if not (ref_b64 and ref_text_raw):
                ref_b64 = self._profile_mgr.get_ref_audio_base64(prof, lang="zh")
                ref_filename = (prof.ref_audio_file or "").strip()
                ref_text_raw = (prof.ref_text or "").strip()

            if ref_b64 and ref_text_raw:
                ref_lang = "Japanese" if used_ja_ref else _detect_tts_language(ref_text_raw)
                ref_text_tts = ref_text_raw if ref_lang == "Japanese" else self._to_tts_input(ref_text_raw, ref_lang)
            else:
                ref_b64 = None
                ref_filename = ""
                ref_text_tts = ""

        raw_instruct_ja = (prof.tts_instruct_ja if prof is not None else "").strip()
        raw_instruct_zh = (prof.tts_instruct if prof is not None else "").strip()
        if is_ja_mode and raw_instruct_ja:
            instruct = raw_instruct_ja
        else:
            instruct = (raw_instruct_zh if raw_instruct_zh else s.omlx_tts_instruct).strip()

        return VoiceSynthesisContext(
            tts_text=tts_text,
            language=lang,
            speaks=speaks,
            tts_mode=eff_tts_mode,
            safe_max_tokens=safe_max_tokens,
            settings=s,
            ref_audio_b64=ref_b64,
            ref_audio_filename=ref_filename,
            ref_text=ref_text_tts,
            instruct=instruct,
            openai_voice="",
            preset_voice=DEFAULT_PRESET_VOICES[speaks],
            voice_id=prof.id if prof is not None else "unknown",
            state=self._provider_state,
        )

    async def synthesize_sentence(
        self,
        text: str,
        profile: CharacterProfile | None = None,
        language_override: str | None = None,
        *,
        voice_profile: VoiceProfile | None = None,
        service_config: VoiceServiceConfig | None = None,
        allow_backup: bool = True,
        for_backup: bool = False,
    ) -> bytes:
        """Synthesize a single sentence through the configured voice provider and return 24kHz PCM16."""
        ctx = self._build_synthesis_context(
            text,
            profile=profile,
            language_override=language_override,
            voice_profile=voice_profile,
        )
        if ctx is None:
            return b""
        prof = self._active_profile(profile)
        vp = self._active_voice_profile(prof, voice_profile=voice_profile)
        cfg = service_config if service_config is not None else self.resolve_service_config(profile)
        if not self.is_tts_configured(cfg):
            return b""
        provider = get_voice_provider(cfg.provider)
        client = self._get_http_client()

        if for_backup:
            backup_ctx = self._build_backup_synthesis_context(ctx, vp, cfg)
            return await provider.synthesize(client, cfg, backup_ctx)

        if not allow_backup:
            return await provider.synthesize(client, cfg, ctx)

        turn = _TTS_TURN_STATE.get()
        turn = {} if turn is None else turn
        route = turn.get("route")
        if route == "skip":
            return b""
        prev_status = self.status_dict(profile)
        error = ""
        if route != "backup" and self._offline(cfg, "tts") is None:
            try:
                pcm = await provider.synthesize(client, cfg, ctx)
                turn["route"] = "main"
                return pcm
            except Exception as exc:
                if not is_voice_failover_error(exc):
                    raise
                error = self._mark_offline(cfg, "tts", exc)
        try:
            backup_cfg = self.resolve_backup_config()
            if self.is_tts_configured(backup_cfg) and self._offline(backup_cfg, "tts") is None:
                turn["route"] = "backup"
                backup_ctx = self._build_backup_synthesis_context(ctx, vp, backup_cfg)
                try:
                    return await get_voice_provider(backup_cfg.provider).synthesize(client, backup_cfg, backup_ctx)
                except Exception as exc:
                    if not is_voice_failover_error(exc):
                        raise
                    error = self._mark_offline(backup_cfg, "tts", exc, backup=True)
            turn["route"] = "skip"
            if not error:
                return b""  # known before this answer: only the words, and nobody is told again
            raise VoiceServiceUnreachableError(error)
        finally:
            await self._emit_status_if_changed(prev_status, profile=profile)

    # ---- Real TTS -> ASR Round-Trip Probe & Switch Impact Warning ----

    async def test_voice_roundtrip(
        self,
        cfg: VoiceServiceConfig | None = None,
        *,
        profile: CharacterProfile | None = None,
        for_backup: bool = False,
    ) -> dict[str, Any]:
        """Actually synthesize one short sentence and transcribe it back, reporting per-stage timings and errors.

        In the language of the character: the service may have only that one. Without a character any language will do."""
        eff_cfg = cfg if cfg is not None else (self.resolve_backup_config() if for_backup else self.resolve_shared_config())
        if not self.is_tts_configured(eff_cfg) and not self.is_asr_configured(eff_cfg):
            unconf_msg = tr("尚未設定備用語音服務") if for_backup else tr("尚未設定語音服務（目前為純文字模式）")
            return {
                "ok": False,
                "unconfigured": True,
                "stage": "config",
                "provider": eff_cfg.provider,
                "provider_label": tr("沒有語音（純文字）") if eff_cfg.provider == "none" else tr(get_voice_provider(eff_cfg.provider).label),
                "sample_text": "",
                "error": unconf_msg,
                "tts": {"ok": False, "skipped": True},
                "asr": {"ok": False, "skipped": True},
            }
        provider = get_voice_provider(eff_cfg.provider)
        prof = self._active_profile(profile)
        vp = self._active_voice_profile(prof)

        client = self._get_http_client()

        async def say(language: str) -> bytes:
            ctx = self._build_synthesis_context(VOICE_TEST_SENTENCES[language], profile=prof, language_override=language, voice_profile=vp)
            assert ctx is not None
            if for_backup:
                ctx = self._build_backup_synthesis_context(ctx, vp, eff_cfg)
            if provider.capabilities.voice_clone:
                # For vLLM-Omni / SGLang-Omni when user only configured a Base model and has no ref clip yet,
                # supply a tiny synthetic WAV so the Base-only server can still be round-trip verified.
                if ctx.tts_mode == "voice_clone" and not (ctx.ref_audio_b64 and ctx.ref_text):
                    if (eff_cfg.tts_base_model or "").strip() and not (eff_cfg.tts_design_model or "").strip():
                        ctx.ref_audio_b64 = _synthetic_ref_wav_b64()
                        ctx.ref_audio_filename = "probe_ref.wav"
                        ctx.ref_text = "你好"
                elif (
                    eff_cfg.provider in ("vllm_omni", "sglang_omni")
                    and (eff_cfg.tts_base_model or "").strip()
                    and not (eff_cfg.tts_design_model or "").strip()
                ):
                    ctx.tts_mode = "voice_clone"
                    if not (ctx.ref_audio_b64 and ctx.ref_text):
                        ctx.ref_audio_b64 = _synthetic_ref_wav_b64()
                        ctx.ref_audio_filename = "probe_ref.wav"
                        ctx.ref_text = "你好"
            return await provider.synthesize(client, eff_cfg, ctx)

        here = prof.language_mode if prof is not None and prof.id else ""
        languages = [here] if here in VOICE_TEST_SENTENCES else ["en", "zh", "ja"] if self.settings.ui_language == "en" else ["zh", "ja", "en"]

        # Stage 1: TTS synthesis
        t_tts = time.perf_counter()
        try:
            for sample_language in languages:
                sample_text = VOICE_TEST_SENTENCES[sample_language]
                try:
                    pcm24 = await say(sample_language)
                    break
                except httpx.HTTPStatusError as exc:
                    if sample_language == languages[-1] or not missing_part(exc):
                        raise
            tts_ms = round((time.perf_counter() - t_tts) * 1000.0, 1)
            if not pcm24:
                raise RuntimeError(tr("TTS 回傳空白音訊"))
        except Exception as exc:
            tts_ms = round((time.perf_counter() - t_tts) * 1000.0, 1)
            err_msg = explain_service_error(exc, kind="voice")
            return {
                "ok": False,
                "stage": "tts",
                "provider": eff_cfg.provider,
                "provider_label": tr(provider.label),
                "sample_text": sample_text,
                "error": tr("語音合成（TTS）失敗：{err_msg}", err_msg=err_msg),
                "tts": {"ok": False, "latency_ms": tts_ms, "error": err_msg},
                "asr": {"ok": False, "skipped": True},
            }

        # Resample 24kHz TTS output to 16kHz PCM16 for ASR round-trip
        wav24 = pcm16_to_wav_bytes(pcm24, sample_rate=WATCH_OUTPUT_SAMPLE_RATE)
        pcm16 = wav_bytes_to_pcm16(wav24, target_rate=WATCH_INPUT_SAMPLE_RATE)
        if len(pcm16) < 1600:
            # Pad short synthetic probe audio to >= 0.05s so transcribe does not skip it
            pcm16 = pcm16 + b"\x00" * (1600 - len(pcm16))
        wav16 = pcm16_to_wav_bytes(pcm16, sample_rate=WATCH_INPUT_SAMPLE_RATE)

        # Stage 2: ASR transcription
        t_asr = time.perf_counter()
        try:
            raw_transcript = await provider.transcribe(client, eff_cfg, wav16)
            asr_ms = round((time.perf_counter() - t_asr) * 1000.0, 1)
            transcript = self._as_heard(raw_transcript)
            if not transcript.strip():
                raise RuntimeError(tr("ASR 回傳空白辨識結果"))
        except Exception as exc:
            asr_ms = round((time.perf_counter() - t_asr) * 1000.0, 1)
            err_msg = explain_service_error(exc, kind="voice")
            return {
                "ok": False,
                "stage": "asr",
                "provider": eff_cfg.provider,
                "provider_label": tr(provider.label),
                "sample_text": sample_text,
                "error": tr("語音辨識（ASR）失敗：{err_msg}", err_msg=err_msg),
                "tts": {"ok": True, "latency_ms": tts_ms, "audio_bytes": len(pcm24)},
                "asr": {"ok": False, "latency_ms": asr_ms, "error": err_msg},
            }

        return {
            "ok": True,
            "provider": eff_cfg.provider,
            "provider_label": tr(provider.label),
            "sample_text": sample_text,
            "transcript": transcript,
            "tts": {"ok": True, "latency_ms": tts_ms, "audio_bytes": len(pcm24)},
            "asr": {"ok": True, "latency_ms": asr_ms, "text": transcript},
            "total_latency_ms": round(tts_ms + asr_ms, 1),
        }

    async def test_openai_audio_connection(self, mp: ModelProfile) -> dict[str, Any]:
        """Test a ModelProfile's OpenAI audio voice pipeline via real round-trip TTS -> ASR."""
        cfg = self.resolve_service_config(model_profile=mp)
        res = await self.test_voice_roundtrip(cfg)
        return {**res, "pipeline": mp.voice_pipeline}

    def check_switch_impact(
        self,
        target_provider: str,
        *,
        scope: str = "shared",
        model_profile_id: str = "",
    ) -> dict[str, Any]:
        """List characters whose voice will change when switching to a provider without reference-audio cloning."""
        if (target_provider or "").strip().lower() == "none":
            return {
                "provider": "none",
                "provider_label": tr("沒有語音（純文字）"),
                "capabilities": VoiceCapabilities().model_dump(),
                "will_affect": False,
                "affected_characters": [],
            }
        prov = get_voice_provider(target_provider)
        caps = prov.capabilities
        if caps.voice_clone or self._profile_mgr is None:
            return {
                "provider": prov.id,
                "provider_label": tr(prov.label),
                "capabilities": caps.model_dump(),
                "will_affect": False,
                "affected_characters": [],
            }

        affected: list[dict[str, Any]] = []
        for prof in self._profile_mgr._profiles.values():
            mp = self._model_mgr.resolve_for_character(prof) if self._model_mgr is not None else None
            if scope == "shared":
                if mp is not None and mp.voice_pipeline != "shared_omlx":
                    continue
            elif scope == "model_profile":
                if not model_profile_id or (mp is None or mp.id != model_profile_id):
                    continue
            speaks_herself = mp is not None and mp.voice_pipeline == "gemini_live"
            if not speaks_herself and not self.is_tts_configured(self.resolve_service_config(prof, model_profile=mp)):
                continue  # no voice yet that could change: without a main service the backup is not used either
            vp = self._voice_mgr.resolve_for_character(prof) if self._voice_mgr is not None else None
            if vp is None or not self._voice_mgr.resolve_for_language(vp, prof.language_mode).openai_voice:
                affected.append(
                    {
                        "profile_id": prof.id,
                        "profile_name": prof.name,
                        "badge": prof.badge,
                        "voice_id": vp.id if vp is not None else "",
                        "voice_name": vp.name if vp is not None else prof.name,
                        "tts_mode": vp.tts_mode if vp is not None else prof.tts_mode,
                        "reason": tr("尚未選擇 OpenAI 相容服務的聲音，將使用服務的預設聲音"),
                    }
                )
        return {
            "provider": prov.id,
            "provider_label": tr(prov.label),
            "capabilities": caps.model_dump(),
            "will_affect": bool(affected),
            "affected_characters": affected,
        }


__all__ = [
    "EMOJI_RE",
    "FAILOVER_HTTP_STATUS_CODES",
    "OPENAI_AUDIO_DEFAULT_ASR_MODEL",
    "OPENAI_AUDIO_DEFAULT_BASE_URL",
    "OPENAI_AUDIO_DEFAULT_TTS_MODEL",
    "OPENAI_AUDIO_DEFAULT_TTS_VOICE",
    "SPEAKABLE_RE",
    "VOICE_CONNECT_TIMEOUT_SEC",
    "VOICE_PROBE_TIMEOUT_SEC",
    "VOICE_RECOVERY_INTERVAL_SEC",
    "VOICE_TEST_SENTENCES",
    "VoiceCapabilities",
    "VoiceProvider",
    "VoiceProviderKind",
    "VoiceService",
    "VoiceServiceConfig",
    "VoiceServiceNotConfiguredError",
    "VoiceServiceUnreachableError",
    "VoiceSynthesisContext",
    "_clean_for_tts",
    "_detect_tts_language",
    "apply_ja_name_phonetics",
    "decode_openai_audio_response",
    "explain_service_error",
    "format_service_error",
    "get_voice_provider",
    "is_voice_failover_error",
    "list_voice_providers_public",
    "normalize_openai_audio_base_url",
    "normalize_service_base_url",
    "voice_turn_scope",
]
