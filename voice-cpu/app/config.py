from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .catalog import VALID_KOKORO_VARIANTS, usual_variant

SERVICE_ROOT = Path(__file__).resolve().parent.parent


def _env_int(name: str, default: int, *, minimum: int = 1, maximum: int = 64) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(minimum, min(maximum, val))


@dataclass(frozen=True)
class VoiceCpuSettings:
    """Environment-driven settings for the standalone `voice-cpu` service."""

    host: str = "127.0.0.1"
    port: int = 18766
    models_dir: Path = SERVICE_ROOT / "models"
    cpu_threads: int = 4
    kokoro_variant: str = "fp16"  # "fp16" (~164 MB/lang) or "fp32" (~326 MB/lang)
    default_voice_zh: str = "zf_001"
    default_voice_ja: str = "jf_alpha"
    default_voice_en: str = "af_heart"
    api_key: str = ""

    @classmethod
    def from_env(cls) -> VoiceCpuSettings:
        raw_models = (os.environ.get("VOICE_CPU_MODELS_DIR") or "").strip()
        models_dir = Path(raw_models).expanduser().resolve() if raw_models else (SERVICE_ROOT / "models")
        variant = (os.environ.get("VOICE_CPU_KOKORO_VARIANT") or "").strip().lower()
        if variant not in VALID_KOKORO_VARIANTS:
            variant = usual_variant()
        default_threads = min(4, max(1, os.cpu_count() or 2))
        return cls(
            host=(os.environ.get("VOICE_CPU_HOST") or "127.0.0.1").strip() or "127.0.0.1",
            port=_env_int("VOICE_CPU_PORT", 18766, minimum=1, maximum=65535),
            models_dir=models_dir,
            cpu_threads=_env_int("VOICE_CPU_THREADS", default_threads, minimum=1, maximum=32),
            kokoro_variant=variant,
            default_voice_zh=(os.environ.get("VOICE_CPU_DEFAULT_VOICE_ZH") or "zf_001").strip() or "zf_001",
            default_voice_ja=(os.environ.get("VOICE_CPU_DEFAULT_VOICE_JA") or "jf_alpha").strip() or "jf_alpha",
            default_voice_en=(os.environ.get("VOICE_CPU_DEFAULT_VOICE_EN") or "af_heart").strip() or "af_heart",
            api_key=(os.environ.get("VOICE_CPU_API_KEY") or "").strip(),
        )
