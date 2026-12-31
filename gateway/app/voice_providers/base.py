from __future__ import annotations

import json
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel

from ..config import GatewaySettings
from ..lang import tr
from ..model_profiles import ModelProfileManager, is_local_endpoint
from ..protocol import WATCH_OUTPUT_SAMPLE_RATE, wav_bytes_to_pcm16
from ..storage import sanitize_error_message

logger = logging.getLogger("watchbot.voice")

VoiceProviderKind = Literal["none", "omlx", "vllm_omni", "sglang_omni", "openai_audio"]

OPENAI_AUDIO_DEFAULT_BASE_URL = "https://api.openai.com/v1"
OPENAI_AUDIO_DEFAULT_ASR_MODEL = "whisper-1"
OPENAI_AUDIO_DEFAULT_TTS_MODEL = "tts-1"
OPENAI_AUDIO_DEFAULT_TTS_VOICE = "alloy"
VOICE_CONNECT_TIMEOUT_SEC = 3.0

_AUDIO_MIME_BY_EXT: dict[str, str] = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
}


class VoiceCapabilities(BaseModel):
    """Capabilities declared by each voice provider module so the UI can show/disable matching options."""

    voice_clone: bool = False
    voice_design: bool = False
    preset: bool = False
    streaming: bool = False


class VoiceServiceConfig(BaseModel):
    """Unified voice service configuration shared by both the shared voice service and per-model overrides."""

    provider: VoiceProviderKind = "omlx"
    asr_base_url: str = ""
    asr_api_key: str = ""
    asr_model: str = ""
    tts_base_url: str = ""
    tts_api_key: str = ""
    tts_base_model: str = ""
    tts_design_model: str = ""
    tts_custom_voice_model: str = ""
    tts_model: str = ""
    tts_voice: str = ""


@dataclass
class VoiceSynthesisContext:
    """Resolved per-utterance synthesis inputs passed by VoiceService into a VoiceProvider."""

    tts_text: str
    language: str | None
    speaks: str  # zh, ja or en: the group of the voice that was used. `language` can be another one, for an English word in Chinese
    tts_mode: str
    safe_max_tokens: int
    settings: GatewaySettings
    ref_audio_b64: str | None = None
    ref_audio_filename: str = ""
    ref_text: str = ""
    instruct: str = ""
    openai_voice: str = ""
    preset_voice: str = "Serena"
    voice_id: str = "unknown"
    state: dict[str, Any] | None = None


def audio_mime_for_filename(filename: str) -> str:
    """Map reference audio filename extension to its standard MIME type."""
    ext = Path(filename or "").suffix.lower()
    return _AUDIO_MIME_BY_EXT.get(ext, "audio/wav")


def build_ref_audio_data_uri(b64_data: str, filename: str = "") -> str:
    """Wrap raw base64 reference audio as a `data:<mime>;base64,...` URI matching the file extension."""
    raw = (b64_data or "").strip()
    if raw.startswith("data:"):
        return raw
    mime = audio_mime_for_filename(filename)
    return f"data:{mime};base64,{raw}"


def decode_openai_audio_response(content: bytes, content_type: str = "") -> bytes:
    """Decode a `/v1/audio/speech` reply into PCM16, or raise.

    Some servers ignore `response_format=wav` and return MP3 or a JSON error with HTTP 200. Those bytes must
    never reach the speaker as raw PCM: they would play as loud noise.
    """
    ctype = (content_type or "").split(";")[0].strip().lower()
    if content[:4] == b"RIFF":
        pcm = wav_bytes_to_pcm16(content, target_rate=WATCH_OUTPUT_SAMPLE_RATE)
    elif ctype in ("audio/pcm", "audio/l16"):
        pcm = content
    else:
        raise RuntimeError(tr("語音服務傳回的格式不是 WAV（{what}），請確認服務支援 response_format=wav", what=ctype or tr('未註明格式')))
    if not pcm:
        raise RuntimeError(tr("語音服務傳回的音檔沒有內容"))
    return pcm


def normalize_service_base_url(raw_url: str, *, default_url: str = "") -> str:
    """Normalize an OpenAI-style audio base URL (local hosts default to http://, remote to https://)."""
    url = (raw_url or "").strip().rstrip("/")
    if not url:
        return default_url.rstrip("/")
    if not url.startswith(("http://", "https://")):
        url = f"{'http' if is_local_endpoint(url) else 'https'}://{url}"
    for suffix in ("/audio/transcriptions", "/audio/speech", "/models"):
        if url.endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
    if not re.search(r"/v\d+(?:beta|alpha)?(?:/.*)?$", url) and not url.endswith("/openai"):
        url = f"{url}/v1"
    return url


def normalize_openai_audio_base_url(raw_url: str) -> str:
    """Normalize an OpenAI-compatible audio base URL, defaulting to official OpenAI API when blank."""
    return normalize_service_base_url(raw_url, default_url=OPENAI_AUDIO_DEFAULT_BASE_URL)


def is_openai_official_voice_url(raw_url: str) -> bool:
    """True when an `openai_audio` URL targets official OpenAI (blank or host == api.openai.com)."""
    s = (raw_url or "").strip()
    if not s:
        return True
    probe = s if "://" in s else f"https://{s}"
    host = (urlparse(probe).hostname or "").strip().lower()
    return host == "api.openai.com"


def bearer_headers(api_key: str, *, include_not_needed: bool = False) -> dict[str, str]:
    key = (api_key or "").strip()
    if include_not_needed:
        return {"Authorization": f"Bearer {key or 'not-needed'}"}
    if key and key != "not-needed":
        return {"Authorization": f"Bearer {key}"}
    return {}


def words_in(resp: httpx.Response) -> str:
    """What was understood. A page to sign in, or an error that comes with 200, is not something the user has said."""
    ctype, text = resp.headers.get("content-type", "").lower(), resp.text.strip()
    if "json" in ctype or text.startswith("{"):
        try:
            body = json.loads(text)
        except ValueError:
            body = None
        if isinstance(body, dict) and isinstance(body.get("text", False), str | None) and not body.get("error"):
            return (body["text"] or "").strip()
        error = (body.get("error") or body.get("detail") or body.get("message")) if isinstance(body, dict) else ""
        why = str(error.get("message") or "") if isinstance(error, dict) else str(error or "")
        raise RuntimeError(tr("語音辨識（ASR）失敗：{err_msg}", err_msg=sanitize_error_message(why)[:120]) if why else tr("無法讀取語音辨識服務的回應"))
    if "html" in ctype or text[:15].lower().startswith(("<!doctype", "<html")):
        raise RuntimeError(tr("無法讀取語音辨識服務的回應"))
    return text


class VoiceProvider(ABC):
    """Base contract for pluggable ASR/TTS voice service providers."""

    id: VoiceProviderKind
    label: str
    description: str
    capabilities: VoiceCapabilities
    requires_separate_urls: bool = False

    def metadata_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": tr(self.label),
            "description": self.description,
            "requires_separate_urls": self.requires_separate_urls,
            "capabilities": self.capabilities.model_dump(),
        }

    def resolve_asr_endpoint(self, cfg: VoiceServiceConfig) -> tuple[str, dict[str, str], str]:
        """Return `(base_url, headers, asr_model)` for `/audio/transcriptions`."""
        base = normalize_service_base_url(cfg.asr_base_url)
        if not base:
            raise RuntimeError(tr("{label} 尚未設定語音辨識（ASR）伺服器位址", label=tr(self.label)))
        model = (cfg.asr_model or "").strip()
        return base, bearer_headers(cfg.asr_api_key), model

    def resolve_tts_endpoint(self, cfg: VoiceServiceConfig) -> tuple[str, dict[str, str]]:
        """Return `(base_url, headers)` for `/audio/speech`, respecting R5 same-origin key reuse."""
        asr_raw = (cfg.asr_base_url or "").strip()
        tts_raw = (cfg.tts_base_url or "").strip()
        asr_base = normalize_service_base_url(asr_raw) if asr_raw else ""
        tts_base = normalize_service_base_url(tts_raw) if tts_raw else asr_base
        if not tts_base:
            raise RuntimeError(tr("{label} 尚未設定語音合成（TTS）伺服器位址", label=tr(self.label)))
        tts_key = (cfg.tts_api_key or "").strip()
        if not tts_key:
            # R5: Never send ASR key to a different TTS origin!
            same_origin = (not tts_raw) or (
                bool(asr_base)
                and ModelProfileManager._url_origin_key(tts_base) == ModelProfileManager._url_origin_key(asr_base)
            )
            if same_origin:
                tts_key = (cfg.asr_api_key or "").strip()
        return tts_base, bearer_headers(tts_key)

    async def transcribe(
        self,
        client: httpx.AsyncClient,
        cfg: VoiceServiceConfig,
        wav_bytes: bytes,
    ) -> str:
        """Send 16kHz WAV audio to `/audio/transcriptions` and return raw transcript."""
        base, headers, asr_model = self.resolve_asr_endpoint(cfg)
        url = f"{base}/audio/transcriptions"
        files = {"file": ("watch_audio.wav", wav_bytes, "audio/wav")}
        data: dict[str, str] = {"model": asr_model} if asr_model else {}
        resp = await client.post(
            url,
            headers=headers,
            files=files,
            data=data,
            timeout=httpx.Timeout(60.0, connect=VOICE_CONNECT_TIMEOUT_SEC),
        )
        resp.raise_for_status()
        return words_in(resp)

    @abstractmethod
    async def synthesize(
        self,
        client: httpx.AsyncClient,
        cfg: VoiceServiceConfig,
        ctx: VoiceSynthesisContext,
    ) -> bytes:
        """Synthesize `ctx.tts_text` and return mono 24kHz PCM16 bytes."""
