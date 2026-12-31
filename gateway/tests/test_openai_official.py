"""OpenAI's current models refuse `max_tokens`, think unless told not to, and take tools here only while not thinking."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.config import GatewaySettings
from app.engines.openai_compat_engine import OpenAICompatEngine
from app.memory_store import EXTRACT_REPLY_LIMIT, MemoryExtractor, MemoryStore
from app.model_profiles import (
    THINKING_REPLY_LIMIT,
    ModelProfileCreate,
    ModelProfileManager,
    build_disable_thinking_fields,
)
from app.profiles import OPENAI_COMPAT_PRESETS, ProfileManager
from tests.test_reply_pipeline import _FakeOmlxTTS, _make_recorder, _openai_sse_bytes

OFFICIAL = "https://api.openai.com/v1"
OTHER = "https://llm.example.test/v1"


def _service(refuse: dict[str, str], seen: list[dict[str, Any]]):
    """A service that answers 400 as long as the request holds one of the fields (or `field=value`) in `refuse`."""

    def answer(req: httpx.Request) -> httpx.Response:
        payload = json.loads(req.content)
        seen.append({k: v for k, v in payload.items() if k != "messages"})
        for what, message in refuse.items():
            field, _, value = what.partition("=")
            if field in payload and (not value or str(payload[field]) == value):
                return httpx.Response(400, json={"error": {"message": message}})
        if payload.get("stream"):
            return httpx.Response(200, content=_openai_sse_bytes(["你好。"], finish_reason="stop"), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "[]"}}]})

    return answer


OLD_NAME = "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead."
TEMPERATURE = "Unsupported value: 'temperature' does not support 0.75 with this model. Only the default (1) value is supported."
NO_NONE = "Unsupported value: 'reasoning_effort' does not support 'none' with this model."
NEW_NAME = "max_completion_tokens: Extra inputs are not permitted"


def _chat(base_url: str, refuse: dict[str, str], **model: Any) -> tuple[str, list[dict[str, Any]]]:
    async def run() -> tuple[str, list[dict[str, Any]]]:
        settings = GatewaySettings(dual_track_opencc=False, searxng_base_url="")
        profiles = ProfileManager()
        models = ModelProfileManager(settings, profiles)
        mp = models.create(
            ModelProfileCreate(
                id="oai", name="OAI", llm_provider="openai_compat", llm_preset="custom", llm_base_url=base_url, llm_api_key="sk-test",
                llm_model="some-model", llm_search_mode="off", llm_enable_search=False, **model,
            )
        )
        profiles._profiles[profiles.active_id] = profiles.active_profile.model_copy(update={"model_profile_id": mp.id, "engine": "openai_compat"})
        engine = OpenAICompatEngine(lambda: settings, _FakeOmlxTTS(), profile_mgr=profiles, model_mgr=models)  # type: ignore[arg-type]
        seen: list[dict[str, Any]] = []
        engine._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_service(refuse, seen)))
        engine._http_loop = asyncio.get_running_loop()
        cbs, _ = _make_recorder()
        try:
            text, _emotion = await engine._stream_llm_and_tts([{"role": "user", "content": "你好"}], cbs)
        finally:
            await engine._http_client.aclose()
        return text, seen

    return asyncio.run(run())


def test_official_service_gets_the_right_fields_at_once() -> None:
    text, seen = _chat(OFFICIAL, {"max_tokens": OLD_NAME})
    assert "你好" in text
    assert len(seen) == 1
    assert seen[0]["max_completion_tokens"] == 320 and "max_tokens" not in seen[0]
    assert seen[0]["reasoning_effort"] == "none"


def test_refused_temperature_does_not_switch_thinking_back_on() -> None:
    text, seen = _chat(OFFICIAL, {"max_tokens": OLD_NAME, "temperature": TEMPERATURE})
    assert "你好" in text
    assert "temperature" not in seen[-1] and seen[-1]["reasoning_effort"] == "none"
    assert seen[-1]["max_completion_tokens"] == 320


def test_model_that_cannot_stop_thinking_gets_room_to_answer() -> None:
    text, seen = _chat(OFFICIAL, {"max_tokens": OLD_NAME, "reasoning_effort": NO_NONE})
    assert "你好" in text
    assert "reasoning_effort" not in seen[-1]
    assert seen[-1]["max_completion_tokens"] == THINKING_REPLY_LIMIT


def test_thinking_switched_on_by_the_user_gets_room_to_answer() -> None:
    _, seen = _chat(OFFICIAL, {}, llm_disable_thinking=False)
    assert "reasoning_effort" not in seen[0] and seen[0]["max_completion_tokens"] == THINKING_REPLY_LIMIT


def test_other_services_keep_the_old_name_until_they_refuse_it() -> None:
    _, seen = _chat(OTHER, {})
    assert seen[0]["max_tokens"] == 320 and "max_completion_tokens" not in seen[0] and "reasoning_effort" not in seen[0]
    text, seen = _chat(OTHER, {"max_tokens": OLD_NAME})
    assert "你好" in text and len(seen) == 2 and seen[1]["max_completion_tokens"] == 320


def test_a_limit_refused_under_both_names_ends_in_an_error() -> None:
    with pytest.raises(RuntimeError, match="HTTP 400"):
        _chat(OTHER, {"max_tokens": OLD_NAME, "max_completion_tokens": NEW_NAME})


@pytest.mark.parametrize(
    ("base", "refuse", "expected"),
    [
        (OFFICIAL, {"max_tokens": OLD_NAME}, {"max_completion_tokens": EXTRACT_REPLY_LIMIT, "reasoning_effort": "none", "temperature": 0.1}),
        (OFFICIAL, {"max_tokens": OLD_NAME, "temperature": TEMPERATURE}, {"max_completion_tokens": EXTRACT_REPLY_LIMIT, "reasoning_effort": "none"}),
        (OFFICIAL, {"max_tokens": OLD_NAME, "reasoning_effort": NO_NONE}, {"max_completion_tokens": THINKING_REPLY_LIMIT, "temperature": 0.1}),
        (OTHER, {"max_tokens": OLD_NAME}, {"max_completion_tokens": EXTRACT_REPLY_LIMIT, "temperature": 0.1}),
        (OTHER, {}, {"max_tokens": EXTRACT_REPLY_LIMIT, "temperature": 0.1}),
    ],
)
def test_memory_uses_the_same_rules(tmp_path, monkeypatch, base: str, refuse: dict[str, str], expected: dict[str, Any]) -> None:
    seen: list[dict[str, Any]] = []
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(_service(refuse, seen))))
    extractor = MemoryExtractor(MemoryStore(db_path=tmp_path / "memory.db"), GatewaySettings, lambda _pid: None, lambda _pid: [])
    mp = SimpleNamespace(llm_provider="openai_compat", llm_base_url=base, llm_api_key="sk-test", llm_model="some-model", llm_preset="custom")
    assert asyncio.run(extractor._call_openai_compat_json("整理", None, mp=mp)) == "[]"
    assert {k: v for k, v in seen[-1].items() if k not in ("model", "stream")} == expected


def test_only_openai_itself_counts_as_official() -> None:
    assert build_disable_thinking_fields("openai_compat", base_url=OFFICIAL) == {"reasoning_effort": "none"}
    assert build_disable_thinking_fields("openai_compat", base_url="https://openrouter.ai/api/v1", preset="openrouter") == {}
    assert build_disable_thinking_fields("openai_compat", base_url=OTHER, preset="openai") == {}


def test_cloud_presets_have_no_hardcoded_models() -> None:
    # C-20: cloud presets never hardcode default or suggested model names; users pick from the provider's live list
    preset = OPENAI_COMPAT_PRESETS["openai"]
    assert preset["default_model"] == ""
    assert preset["models"] == []
