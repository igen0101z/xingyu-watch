from __future__ import annotations

import logging
from typing import Any

import httpx

from ..lang import tr
from ..model_profiles import ModelProfileManager
from . import base as _base
from .base import (
    OPENAI_AUDIO_DEFAULT_ASR_MODEL,
    OPENAI_AUDIO_DEFAULT_TTS_MODEL,
    OPENAI_AUDIO_DEFAULT_TTS_VOICE,
    VoiceCapabilities,
    VoiceProvider,
    VoiceServiceConfig,
    VoiceSynthesisContext,
    bearer_headers,
    decode_openai_audio_response,
    is_openai_official_voice_url,
    normalize_openai_audio_base_url,
)

logger = logging.getLogger("watchbot.voice.openai_audio")


class OpenAIAudioVoiceProvider(VoiceProvider):
    """Standard OpenAI `/v1/audio/transcriptions` + `/v1/audio/speech` provider.

    Compatible with OpenAI official API, faster-qwen3-tts, faster-whisper / Speaches, Kokoro-FastAPI,
    Edge-TTS proxies, etc. Does NOT transmit ref_audio or VoiceDesign instructions; uses `openai_voice`,
    the one for the language that is spoken, instead.
    """

    id = "openai_audio"
    label = "OpenAI 相容語音服務"
    description = "支援 OpenAI / faster-qwen3-tts / Speaches / Kokoro 等標準 /v1/audio 服務（不傳參考音，改以聲音名稱選擇）"
    capabilities = VoiceCapabilities(
        voice_clone=False,
        voice_design=False,
        preset=True,
        streaming=False,
    )
    requires_separate_urls = True

    def resolve_asr_endpoint(self, cfg: VoiceServiceConfig) -> tuple[str, dict[str, str], str]:
        base = normalize_openai_audio_base_url(cfg.asr_base_url)
        model = (cfg.asr_model or "").strip()
        if not model:
            if is_openai_official_voice_url(cfg.asr_base_url):
                raise RuntimeError(tr("尚未選擇語音辨識模型，請前往「設定 → 語音」選擇"))
            model = OPENAI_AUDIO_DEFAULT_ASR_MODEL
        return base, bearer_headers(cfg.asr_api_key), model

    def resolve_tts_endpoint(self, cfg: VoiceServiceConfig) -> tuple[str, dict[str, str]]:
        asr_raw = (cfg.asr_base_url or "").strip()
        tts_raw = (cfg.tts_base_url or "").strip()
        asr_base = normalize_openai_audio_base_url(asr_raw)
        tts_base = normalize_openai_audio_base_url(tts_raw) if tts_raw else asr_base
        tts_key = (cfg.tts_api_key or "").strip()
        if not tts_key:
            same_origin = (not tts_raw) or (
                ModelProfileManager._url_origin_key(tts_base) == ModelProfileManager._url_origin_key(asr_base)
            )
            if same_origin:
                tts_key = (cfg.asr_api_key or "").strip()
        return tts_base, bearer_headers(tts_key)

    @staticmethod
    def resolve_voice_name(cfg: VoiceServiceConfig, ctx: VoiceSynthesisContext) -> str:
        """The voice chosen for the language, or else the default of the service."""
        if (ctx.openai_voice or "").strip():
            return ctx.openai_voice.strip()
        if (cfg.tts_voice or "").strip():
            return cfg.tts_voice.strip()
        return OPENAI_AUDIO_DEFAULT_TTS_VOICE

    async def synthesize(
        self,
        client: httpx.AsyncClient,
        cfg: VoiceServiceConfig,
        ctx: VoiceSynthesisContext,
    ) -> bytes:
        tts_base, headers = self.resolve_tts_endpoint(cfg)
        url = f"{tts_base}/audio/speech"
        eff_tts_raw = (cfg.tts_base_url or "").strip() or (cfg.asr_base_url or "").strip()
        tts_model = (cfg.tts_model or "").strip()
        if not tts_model:
            if is_openai_official_voice_url(eff_tts_raw):
                raise RuntimeError(tr("尚未選擇語音合成模型，請前往「設定 → 語音」選擇"))
            tts_model = OPENAI_AUDIO_DEFAULT_TTS_MODEL
        tts_voice = self.resolve_voice_name(cfg, ctx)
        payload: dict[str, Any] = {
            "model": tts_model,
            "input": ctx.tts_text,
            "voice": tts_voice,
            "response_format": "wav",
        }
        if ctx.speaks != "zh":
            # 「了解！」 alone could be Chinese. Our voice-cpu service reads this hint; other services ignore headers they do not know.
            headers = {**headers, "X-Voice-Language": ctx.speaks}
        resp = await client.post(
            url,
            headers={**headers, "Content-Type": "application/json"},
            json=payload,
            timeout=httpx.Timeout(45.0, connect=_base.VOICE_CONNECT_TIMEOUT_SEC),
        )
        if resp.status_code != 200:
            logger.warning("OpenAI-compatible TTS error (%s)", resp.status_code)
        resp.raise_for_status()
        return decode_openai_audio_response(resp.content, resp.headers.get("content-type", ""))
