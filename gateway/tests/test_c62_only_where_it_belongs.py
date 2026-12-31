"""C-62: keys and recordings go only to the service they were given to, and only sound is played."""
from __future__ import annotations

import asyncio
from dataclasses import replace

import httpx
import pytest

from app.config import omlx_key_for
from app.context import AppContext
from app.model_profiles import ModelProfileUpdate
from app.protocol import pcm16_to_wav_bytes
from app.voice_providers import VoiceServiceConfig, get_voice_provider
from app.voice_providers.base import VoiceSynthesisContext

HOME, OTHER = "http://192.168.1.10:8000/v1", "http://192.168.1.20:8000/v1"


@pytest.fixture
def ctx() -> AppContext:
    ctx = AppContext()
    ctx.config_mgr.settings.omlx_base_url, ctx.config_mgr.settings.omlx_api_key = HOME, "of the mac"
    return ctx


@pytest.mark.parametrize("url, gets", [("", True), (HOME, True), ("http://192.168.1.10:8000", True), (OTHER, False), ("http://192.168.1.10:9000/v1", False)])
def test_the_shared_key_is_only_for_the_shared_mac(ctx: AppContext, monkeypatch: pytest.MonkeyPatch, url: str, gets: bool) -> None:
    key = "of the mac" if gets else ""
    assert omlx_key_for(ctx.config_mgr.settings, url) == key
    mp = ctx.model_mgr.update("qwen", ModelProfileUpdate(llm_provider="omlx", llm_base_url=url, llm_model="m", voice_pipeline="custom_omlx", voice_base_url=url))
    assert ctx.omlx_engine._resolve_llm_cfg(ctx.profile_mgr.get("qianwen"))[1] == {"Authorization": f"Bearer {key or 'not-needed'}"}
    assert ctx.voice_service.resolve_service_config(model_profile=mp).asr_api_key == key
    asked: list[str] = []

    async def found(**kw):
        asked.append(kw["api_key"])
        return {"ok": True, "models": []}

    from app import readiness  # it needs the context first

    monkeypatch.setattr(readiness, "discover_provider_models", found)
    asyncio.run(readiness.model_state(ctx, mp))
    assert asked == [key]


def test_the_shared_key_is_not_sent_with_what_is_remembered(ctx: AppContext, monkeypatch: pytest.MonkeyPatch) -> None:
    mp = ctx.model_mgr.update("qwen", ModelProfileUpdate(llm_provider="omlx", llm_base_url=OTHER, llm_model="m"))
    sent: list[httpx.Request] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "[]"}, "finish_reason": "stop"}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **{k: v for k, v in kw.items() if k != "transport"}))
    asyncio.run(ctx.memory_extractor._call_omlx_json("x", mp))
    assert sent and "of the mac" not in str(sent[0].headers.get("authorization"))


def spoken(ctx: AppContext) -> VoiceSynthesisContext:
    return VoiceSynthesisContext(
        tts_text="你好", language="Chinese", speaks="zh", tts_mode="voice_clone", safe_max_tokens=100, settings=ctx.config_mgr.settings,
        ref_audio_b64="aGVy", ref_audio_filename="her.wav", ref_text="這是她的聲音", instruct="calm",
    )  # fmt: skip


@pytest.mark.parametrize("provider", ["omlx", "vllm_omni", "sglang_omni"])
def test_the_backup_does_not_get_the_recording(ctx: AppContext, provider: str) -> None:
    cfg = VoiceServiceConfig(provider=provider, asr_base_url=OTHER, tts_base_url=OTHER)
    sent: list[str] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.content.decode())
        return httpx.Response(200, content=pcm16_to_wav_bytes(b"\1\0" * 2400, 24000), headers={"content-type": "audio/wav"})

    async def go() -> bytes:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await get_voice_provider(provider).synthesize(client, cfg, ctx.voice_service._build_backup_synthesis_context(spoken(ctx), None, cfg))

    assert asyncio.run(go())
    assert sent and "aGVy" not in sent[0] and "ref_text" not in sent[0]


@pytest.mark.parametrize("mode", ["voice_clone", "preset", "voice_design"])
def test_an_error_is_not_played(ctx: AppContext, mode: str) -> None:
    async def go() -> bytes:
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"error": "failed"}))) as client:
            return await get_voice_provider("omlx").synthesize(client, VoiceServiceConfig(provider="omlx", asr_base_url=HOME), replace(spoken(ctx), tts_mode=mode))

    with pytest.raises(RuntimeError):
        asyncio.run(go())
