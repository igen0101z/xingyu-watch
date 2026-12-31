from __future__ import annotations

import logging
from typing import Any

import httpx

from ..lang import tr
from . import base as _base
from .base import (
    VoiceCapabilities,
    VoiceProvider,
    VoiceServiceConfig,
    VoiceSynthesisContext,
    bearer_headers,
    decode_openai_audio_response,
)

logger = logging.getLogger("watchbot.voice.omlx")


class OmlxVoiceProvider(VoiceProvider):
    """Mac oMLX voice provider (single endpoint, raw base64 ref_audio, max_tokens, Qwen3-TTS sampling params)."""

    id = "omlx"
    label = "oMLX"
    description = "單一位址包辦辨識與合成；參考音採純 base64，支援參考音複製與文字描述"
    capabilities = VoiceCapabilities(
        voice_clone=True,
        voice_design=True,
        preset=True,
        streaming=False,
    )
    requires_separate_urls = False

    def resolve_asr_endpoint(self, cfg: VoiceServiceConfig) -> tuple[str, dict[str, str], str]:
        base = (cfg.asr_base_url or "").strip().rstrip("/")
        if not base:
            raise RuntimeError(tr("oMLX 語音服務尚未設定伺服器位址"))
        headers = bearer_headers(cfg.asr_api_key, include_not_needed=True)
        model = (cfg.asr_model or "").strip()
        return base, headers, model

    def resolve_tts_endpoint(self, cfg: VoiceServiceConfig) -> tuple[str, dict[str, str]]:
        raw = (cfg.tts_base_url or cfg.asr_base_url or "").strip().rstrip("/")
        if not raw:
            raise RuntimeError(tr("oMLX 語音服務尚未設定伺服器位址"))
        # Respect R5 same-origin reuse when tts_base_url is set
        if (cfg.tts_base_url or "").strip() and (cfg.asr_base_url or "").strip():
            from ..model_profiles import ModelProfileManager

            same_origin = ModelProfileManager._url_origin_key(cfg.tts_base_url) == ModelProfileManager._url_origin_key(
                cfg.asr_base_url
            )
            key = (cfg.tts_api_key or "").strip() or ((cfg.asr_api_key or "").strip() if same_origin else "")
        else:
            key = (cfg.tts_api_key or "").strip() or (cfg.asr_api_key or "").strip()
        return raw, bearer_headers(key, include_not_needed=True)

    async def synthesize(
        self,
        client: httpx.AsyncClient,
        cfg: VoiceServiceConfig,
        ctx: VoiceSynthesisContext,
    ) -> bytes:
        s = ctx.settings
        tts_base, headers = self.resolve_tts_endpoint(cfg)
        url = f"{tts_base}/audio/speech"
        tts_base_model = (cfg.tts_base_model or "").strip() or s.omlx_tts_base_model
        tts_design_model = (cfg.tts_design_model or "").strip() or s.omlx_tts_model
        tts_custom_model = (cfg.tts_custom_voice_model or "").strip() or s.omlx_tts_custom_voice_model

        # 0) Qwen3-TTS-CustomVoice built-in preset speaker mode (C-10)
        if ctx.tts_mode == "preset":
            speaker = (ctx.preset_voice or "Serena").strip()
            payload: dict[str, Any] = {
                "model": tts_custom_model,
                "input": ctx.tts_text,
                "voice": speaker,
                "temperature": s.omlx_tts_temperature,
                "top_k": s.omlx_tts_top_k,
                "top_p": s.omlx_tts_top_p,
                "repetition_penalty": s.omlx_tts_repetition_penalty,
                "max_tokens": ctx.safe_max_tokens,
                "response_format": "wav",
            }
            if ctx.language:
                payload["language"] = ctx.language
            resp = await client.post(
                url,
                headers={**headers, "Content-Type": "application/json"},
                json=payload,
                timeout=httpx.Timeout(45.0, connect=_base.VOICE_CONNECT_TIMEOUT_SEC),
            )
            if resp.status_code != 200:
                logger.warning("Qwen3-TTS-CustomVoice error (%s)", resp.status_code)
            resp.raise_for_status()
            return decode_openai_audio_response(resp.content, resp.headers.get("content-type", ""))

        # 1) Qwen3-TTS-Base zero-shot voice cloning (raw base64 ref_audio, max_tokens)
        if ctx.tts_mode == "voice_clone":
            if ctx.ref_audio_b64 and ctx.ref_text:
                payload: dict[str, Any] = {
                    "model": tts_base_model,
                    "input": ctx.tts_text,
                    "ref_audio": ctx.ref_audio_b64,
                    "ref_text": ctx.ref_text,
                    "temperature": s.omlx_tts_temperature,
                    "top_k": s.omlx_tts_top_k,
                    "top_p": s.omlx_tts_top_p,
                    "repetition_penalty": s.omlx_tts_repetition_penalty,
                    "max_tokens": ctx.safe_max_tokens,
                    "response_format": "wav",
                }
                if ctx.language:
                    payload["language"] = ctx.language
                resp = await client.post(
                    url,
                    headers={**headers, "Content-Type": "application/json"},
                    json=payload,
                    timeout=httpx.Timeout(45.0, connect=_base.VOICE_CONNECT_TIMEOUT_SEC),
                )
                if resp.status_code != 200:
                    logger.warning("Qwen3-TTS-Base clone error (%s)", resp.status_code)
                resp.raise_for_status()
                return decode_openai_audio_response(resp.content, resp.headers.get("content-type", ""))
            logger.info(
                "Voice '%s' is set to voice_clone but missing ref_audio or ref_text; falling back to VoiceDesign.",
                ctx.voice_id,
            )

        # 2) Qwen3-TTS-VoiceDesign mode
        instruct = (ctx.instruct or "").strip()
        is_voice_design = "voicedesign" in tts_design_model.lower()

        cached_instruct_field = (ctx.state or {}).get("omlx_tts_instruct_field")
        if is_voice_design and instruct:
            candidate_fields = (
                [cached_instruct_field]
                if cached_instruct_field is not None
                else ["instructions", "instruct", "none"]
            )
        else:
            candidate_fields = ["none"]

        last_error: Exception | None = None
        for field_name in candidate_fields:
            payload = {
                "model": tts_design_model,
                "input": ctx.tts_text,
                "voice": s.omlx_tts_voice or "alloy",
                "temperature": s.omlx_tts_temperature,
                "top_k": s.omlx_tts_top_k,
                "top_p": s.omlx_tts_top_p,
                "repetition_penalty": s.omlx_tts_repetition_penalty,
                "max_tokens": ctx.safe_max_tokens,
                "response_format": "wav",
            }
            if ctx.language:
                payload["language"] = ctx.language
            if field_name in ("instructions", "instruct"):
                payload[field_name] = instruct

            resp = await client.post(
                url,
                headers={**headers, "Content-Type": "application/json"},
                json=payload,
                timeout=httpx.Timeout(45.0, connect=_base.VOICE_CONNECT_TIMEOUT_SEC),
            )
            if resp.status_code in (400, 422, 500) and len(candidate_fields) > 1:
                logger.warning("oMLX TTS rejected field '%s' (%s)", field_name, resp.status_code)
                last_error = RuntimeError(f"oMLX TTS {resp.status_code}: {resp.text[:200]}")
                continue
            resp.raise_for_status()
            if is_voice_design and ctx.state is not None:
                ctx.state["omlx_tts_instruct_field"] = field_name
            return decode_openai_audio_response(resp.content, resp.headers.get("content-type", ""))

        if last_error:
            raise last_error
        return b""
