from __future__ import annotations

import logging
from typing import Any

import httpx

from . import base as _base
from .base import (
    VoiceCapabilities,
    VoiceProvider,
    VoiceServiceConfig,
    VoiceSynthesisContext,
    build_ref_audio_data_uri,
    decode_openai_audio_response,
)

logger = logging.getLogger("watchbot.voice.omni")

DEFAULT_OMNI_TTS_BASE_MODEL = "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
DEFAULT_OMNI_TTS_DESIGN_MODEL = "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"
DEFAULT_OMNI_TTS_CUSTOM_VOICE_MODEL = "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"


class OmniVoiceProvider(VoiceProvider):
    """Shared Qwen3-TTS `/v1/audio/speech` implementation for vLLM-Omni and SGLang-Omni.

    Key differences from oMLX (verified against upstream docs):
    - `ref_audio` MUST be a `data:<mime>;base64,...` URI (plain base64 is rejected by vLLM-Omni).
    - Length cap field is `max_new_tokens` (NOT `max_tokens`, which is silently ignored).
    - Do NOT send top-level `top_k`, `top_p`, or `repetition_penalty`.
    - Explicit `task_type`: `"Base"` for voice cloning, `"VoiceDesign"` for text description.
    - ASR and TTS run as separate server instances, so URLs are configured separately.
    """

    requires_separate_urls = True
    capabilities = VoiceCapabilities(
        voice_clone=True,
        voice_design=True,
        preset=True,
        streaming=False,
    )

    @staticmethod
    def _source(cfg: VoiceServiceConfig, ctx: VoiceSynthesisContext) -> str:
        """Each server runs one model, so usually only one of the three is filled in. A voice that was made for another
        one is spoken by the model that is there: the characters that come with the app are all described in words, and
        would be silent on a server that has only the built-in voices."""
        copied = bool(ctx.ref_audio_b64 and ctx.ref_text)
        wanted = ctx.tts_mode if copied or ctx.tts_mode != "voice_clone" else "voice_design"
        here = {
            "voice_design": (cfg.tts_design_model or "").strip(),
            "preset": (cfg.tts_custom_voice_model or "").strip(),
            "voice_clone": (cfg.tts_base_model or "").strip() if copied else "",
        }
        return wanted if here.get(wanted) else next((source for source, model in here.items() if model), wanted)

    async def synthesize(
        self,
        client: httpx.AsyncClient,
        cfg: VoiceServiceConfig,
        ctx: VoiceSynthesisContext,
    ) -> bytes:
        tts_base, headers = self.resolve_tts_endpoint(cfg)
        url = f"{tts_base}/audio/speech"
        source = self._source(cfg, ctx)
        if source != ctx.tts_mode:
            logger.info("Voice '%s' is set to %s; %s speaks it as %s.", ctx.voice_id, ctx.tts_mode, self.label, source)

        # 0) Built-in preset speaker (`task_type: "CustomVoice"`, C-10)
        if source == "preset":
            model = (cfg.tts_custom_voice_model or "").strip() or DEFAULT_OMNI_TTS_CUSTOM_VOICE_MODEL
            speaker = (ctx.preset_voice or "Serena").strip()
            payload: dict[str, Any] = {
                "model": model,
                "input": ctx.tts_text,
                "task_type": "CustomVoice",
                "voice": speaker,
                "max_new_tokens": ctx.safe_max_tokens,
                "response_format": "wav",
            }
            if ctx.language:
                payload["language"] = ctx.language
            resp = await client.post(
                url,
                headers={**headers, "Content-Type": "application/json"},
                json=payload,
                timeout=httpx.Timeout(60.0, connect=_base.VOICE_CONNECT_TIMEOUT_SEC),
            )
            if resp.status_code != 200:
                logger.warning("%s CustomVoice error (%s)", self.label, resp.status_code)
            resp.raise_for_status()
            return decode_openai_audio_response(resp.content, resp.headers.get("content-type", ""))

        # 1) Zero-shot voice cloning (`task_type: "Base"`)
        if source == "voice_clone":
            model = (cfg.tts_base_model or "").strip() or DEFAULT_OMNI_TTS_BASE_MODEL
            payload: dict[str, Any] = {
                "model": model,
                "input": ctx.tts_text,
                "task_type": "Base",
                "ref_audio": build_ref_audio_data_uri(ctx.ref_audio_b64, ctx.ref_audio_filename),
                "ref_text": ctx.ref_text,
                "max_new_tokens": ctx.safe_max_tokens,
                "response_format": "wav",
            }
            if ctx.language:
                payload["language"] = ctx.language
            resp = await client.post(
                url,
                headers={**headers, "Content-Type": "application/json"},
                json=payload,
                timeout=httpx.Timeout(60.0, connect=_base.VOICE_CONNECT_TIMEOUT_SEC),
            )
            if resp.status_code != 200:
                logger.warning("%s Base clone error (%s)", self.label, resp.status_code)
            resp.raise_for_status()
            return decode_openai_audio_response(resp.content, resp.headers.get("content-type", ""))

        # 2) Natural-language VoiceDesign (`task_type: "VoiceDesign"`)
        model = (cfg.tts_design_model or "").strip() or DEFAULT_OMNI_TTS_DESIGN_MODEL
        payload = {
            "model": model,
            "input": ctx.tts_text,
            "task_type": "VoiceDesign",
            "max_new_tokens": ctx.safe_max_tokens,
            "response_format": "wav",
        }
        instruct = (ctx.instruct or "").strip()
        if instruct:
            payload["instructions"] = instruct
        if ctx.language:
            payload["language"] = ctx.language

        resp = await client.post(
            url,
            headers={**headers, "Content-Type": "application/json"},
            json=payload,
            timeout=httpx.Timeout(60.0, connect=_base.VOICE_CONNECT_TIMEOUT_SEC),
        )
        if resp.status_code != 200:
            logger.warning("%s VoiceDesign error (%s)", self.label, resp.status_code)
        resp.raise_for_status()
        return decode_openai_audio_response(resp.content, resp.headers.get("content-type", ""))


class VllmOmniVoiceProvider(OmniVoiceProvider):
    id = "vllm_omni"
    label = "vLLM-Omni（NVIDIA 顯卡）"
    description = "Linux / Docker NVIDIA 顯卡語音服務；ASR 與 TTS 分開位址，參考音以 data URI 傳送（建議 8 GB 以上顯存）"


class SglangOmniVoiceProvider(OmniVoiceProvider):
    id = "sglang_omni"
    label = "SGLang-Omni（NVIDIA 顯卡）"
    description = "Linux / Docker NVIDIA 顯卡語音服務；ASR 與 TTS 分開位址，支援參考音複製、文字描述與內建聲音"
