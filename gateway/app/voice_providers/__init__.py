from __future__ import annotations

from typing import Any

from .base import (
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
    audio_mime_for_filename,
    build_ref_audio_data_uri,
    decode_openai_audio_response,
    is_openai_official_voice_url,
    normalize_openai_audio_base_url,
    normalize_service_base_url,
)
from .omlx_provider import OmlxVoiceProvider
from .omni_provider import OmniVoiceProvider, SglangOmniVoiceProvider, VllmOmniVoiceProvider
from .openai_audio_provider import OpenAIAudioVoiceProvider

# Single registration table: adding a new voice service only requires one new module + one line here.
VOICE_PROVIDERS: dict[str, VoiceProvider] = {
    "omlx": OmlxVoiceProvider(),
    "vllm_omni": VllmOmniVoiceProvider(),
    "sglang_omni": SglangOmniVoiceProvider(),
    "openai_audio": OpenAIAudioVoiceProvider(),
}


def get_voice_provider(kind: str | None) -> VoiceProvider:
    key = (kind or "omlx").strip().lower()
    if key in VOICE_PROVIDERS:
        return VOICE_PROVIDERS[key]
    return VOICE_PROVIDERS["omlx"]


def list_voice_providers_public() -> list[dict[str, Any]]:
    return [prov.metadata_dict() for prov in VOICE_PROVIDERS.values()]


__all__ = [
    "OPENAI_AUDIO_DEFAULT_ASR_MODEL",
    "OPENAI_AUDIO_DEFAULT_BASE_URL",
    "OPENAI_AUDIO_DEFAULT_TTS_MODEL",
    "OPENAI_AUDIO_DEFAULT_TTS_VOICE",
    "VOICE_CONNECT_TIMEOUT_SEC",
    "VOICE_PROVIDERS",
    "OmlxVoiceProvider",
    "OmniVoiceProvider",
    "OpenAIAudioVoiceProvider",
    "SglangOmniVoiceProvider",
    "VllmOmniVoiceProvider",
    "VoiceCapabilities",
    "VoiceProvider",
    "VoiceProviderKind",
    "VoiceServiceConfig",
    "VoiceSynthesisContext",
    "audio_mime_for_filename",
    "build_ref_audio_data_uri",
    "decode_openai_audio_response",
    "get_voice_provider",
    "is_openai_official_voice_url",
    "list_voice_providers_public",
    "normalize_openai_audio_base_url",
    "normalize_service_base_url",
]
