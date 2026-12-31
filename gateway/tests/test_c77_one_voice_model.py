"""vLLM-Omni and SGLang-Omni run one model on each server, so usually only one of the three is filled in (C-77)."""
from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

import app.main  # noqa: F401  first, or the other imports go in a circle

from app.config import GatewaySettings
from app.protocol import pcm16_to_wav_bytes
from app.voice_providers import get_voice_provider
from app.voice_providers.base import VoiceServiceConfig, VoiceSynthesisContext
from app.voice_profiles import VoiceLanguageConfig, VoiceProfile
from app.voice_service import VoiceService, format_service_error

BASE, DESIGN, CUSTOM = "test-Base", "test-VoiceDesign", "test-CustomVoice"
TASKS = {BASE: "Base", DESIGN: "VoiceDesign", CUSTOM: "CustomVoice"}


def ask(provider: str, models: list[str], source: str, *, recording: bool = False, model: str = "", ctx: VoiceSynthesisContext | None = None) -> tuple[dict[str, Any], BaseException | None]:
    """What the server is asked for. It has only the models that were filled in, as the real one."""
    asked: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content))
        name = asked[-1]["model"]
        if name not in models:
            return httpx.Response(404, json={"error": {"message": f"The model `{name}` does not exist.", "type": "NotFoundError", "code": 404}})
        return httpx.Response(200, content=pcm16_to_wav_bytes(b"\x01\x00" * 2400, sample_rate=24000), headers={"content-type": "audio/wav"})

    cfg = VoiceServiceConfig(
        provider=provider,
        tts_base_url="http://192.168.1.10:8091/v1",
        tts_base_model=BASE if BASE in models else "",
        tts_design_model=DESIGN if DESIGN in models else "",
        tts_custom_voice_model=model or (CUSTOM if CUSTOM in models else ""),
    )
    ctx = ctx or VoiceSynthesisContext(tts_text="你好", language="Chinese", speaks="zh", tts_mode=source, safe_max_tokens=120, settings=GatewaySettings(), instruct="溫柔的聲音")
    if recording:
        ctx.ref_audio_b64, ctx.ref_audio_filename, ctx.ref_text = "UklGRg==", "a.wav", "錄音的文字"

    async def go() -> BaseException | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            try:
                assert await get_voice_provider(provider).synthesize(client, cfg, ctx)
            except httpx.HTTPStatusError as exc:
                return exc
        return None

    failed = asyncio.run(go())
    return asked[-1], failed


@pytest.mark.parametrize("provider", ["vllm_omni", "sglang_omni"])
@pytest.mark.parametrize(
    ("models", "source", "recording", "used"),
    [
        ([CUSTOM], "voice_design", False, CUSTOM),  # as every character that comes with the app
        ([CUSTOM], "voice_clone", True, CUSTOM),
        ([CUSTOM], "voice_clone", False, CUSTOM),
        ([DESIGN], "preset", False, DESIGN),
        ([DESIGN], "voice_clone", True, DESIGN),
        ([BASE], "voice_design", True, BASE),
        ([BASE, CUSTOM], "voice_design", False, CUSTOM),
        ([BASE, DESIGN, CUSTOM], "voice_clone", True, BASE),
        ([BASE, DESIGN, CUSTOM], "voice_clone", False, DESIGN),
        ([BASE, DESIGN, CUSTOM], "voice_design", True, DESIGN),
        ([BASE, DESIGN, CUSTOM], "preset", True, CUSTOM),
    ],
)
def test_a_voice_is_spoken_by_the_model_that_is_there(provider: str, models: list[str], source: str, recording: bool, used: str) -> None:
    asked, failed = ask(provider, models, source, recording=recording)
    assert failed is None and (asked["model"], asked["task_type"]) == (used, TASKS[used])
    assert ("voice" in asked) == (used == CUSTOM) and ("ref_audio" in asked) == (used == BASE)
    assert asked.get("instructions", "") == ("溫柔的聲音" if used == DESIGN else "")


@pytest.mark.parametrize("provider", ["omlx", "vllm_omni", "sglang_omni", "openai_audio"])
@pytest.mark.parametrize("named", ["", "Serena"])
@pytest.mark.parametrize("models", [[BASE], [DESIGN], [CUSTOM], [BASE, DESIGN, CUSTOM]])
def test_a_recording_is_only_for_the_main_service(provider: str, named: str, models: list[str]) -> None:
    """With a name for the voice of the backup, the recording was kept, and a server with only the model for copies got it
    (GPT, 19th report)."""
    cfg = VoiceServiceConfig(provider=provider, tts_base_url="http://192.168.1.11:8091/v1")
    voice = VoiceProfile(id="v", name="v", languages={"zh": VoiceLanguageConfig(source="voice_clone", backup_voice=named)})
    ctx = VoiceSynthesisContext(tts_text="你好", language="Chinese", speaks="zh", tts_mode="voice_clone", safe_max_tokens=120, settings=GatewaySettings(), instruct="溫柔的聲音", ref_audio_b64="UklGRg==", ref_audio_filename="mine.wav", ref_text="錄音的文字")
    backup = VoiceService._build_backup_synthesis_context(ctx, voice, cfg)
    assert (backup.ref_audio_b64, backup.ref_audio_filename, backup.ref_text) == (None, "", "")
    if provider.endswith("omni"):
        asked, _ = ask(provider, models, backup.tts_mode, ctx=backup)
        assert "UklGRg==" not in json.dumps(asked) and "錄音的文字" not in json.dumps(asked, ensure_ascii=False)


@pytest.mark.parametrize("model", ["http://user:secret@192.168.1.10:8000/v1/some-model", "sk-" + "a1" * 12])
def test_a_key_in_the_field_for_the_model_is_not_repeated(model: str) -> None:
    _, failed = ask("vllm_omni", [], "preset", model=model)
    assert failed is not None and model not in format_service_error(failed) and "secret" not in format_service_error(failed)


def test_the_message_names_the_model_that_is_missing() -> None:
    asked, failed = ask("vllm_omni", [BASE], "voice_design")  # nothing to copy, and no other model
    assert failed is not None and format_service_error(failed, kind="voice") == f"語音服務找不到模型「{asked['model']}」"
    wrong_address = httpx.HTTPStatusError("", request=httpx.Request("POST", "http://192.168.1.10/audio/speech", json={"model": BASE}), response=httpx.Response(404, text="Not Found"))
    assert format_service_error(wrong_address, kind="voice") == "找不到語音服務（404）"
