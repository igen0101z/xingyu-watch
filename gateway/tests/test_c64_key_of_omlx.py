"""C-64: the key of oMLX can be entered in the console and gets to that Mac, and tools do not run on half of what was asked."""
from __future__ import annotations

import asyncio
import json
from dataclasses import fields
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import omlx_key_for
from app.engines.base import EngineCallbacks
from app.main import app
from app.mcp_manager import ResolvedMcpTool
from app.model_profiles import discover_provider_models

MAC, OTHER = "http://192.168.1.10:8000/v1", "http://192.168.1.20:8000/v1"


@pytest.fixture
def macs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Every Mac that is asked for its models: the address and the key it got."""
    asked: list[tuple[str, str]] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        asked.append((request.url.netloc.decode(), request.headers.get("authorization", "").removeprefix("Bearer ")))
        return httpx.Response(200, json={"data": [{"id": "a-model"}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **{k: v for k, v in kw.items() if k != "transport"}))
    return asked


def settings(base: str, key: str = "of the mac") -> SimpleNamespace:
    return SimpleNamespace(omlx_base_url=base, omlx_api_key=key)


@pytest.mark.parametrize("shared, own, gets", [
    ("http://localhost:8000/v1", "http://127.0.0.1:8000/v1", True),
    ("http://127.0.0.1:8000/v1", "localhost:8000", True),
    ("http://[::1]:8000/v1", "http://localhost:8000/v1", True),
    ("http://localhost:8000/v1", "http://127.0.0.1:9000/v1", False),
    ("http://localhost:8000/v1", "http://localhost.example.com:8000/v1", False),
    ("http://localhost:8000/v1", OTHER, False),
])
def test_this_computer_has_several_names(shared: str, own: str, gets: bool) -> None:
    assert omlx_key_for(settings(shared), own) == ("of the mac" if gets else "")


@pytest.mark.parametrize("own, gets", [("", True), (MAC, True), ("http://192.168.1.10:8000", True), ("http://192.168.1.10:8000/api/v1", True), (OTHER, False)])
def test_the_list_of_models_gets_the_same_key_as_a_conversation(macs: list, own: str, gets: bool) -> None:
    s = settings(MAC)
    assert asyncio.run(discover_provider_models(provider="omlx", settings=s, base_url=own))["ok"]
    assert macs[0][1] == (omlx_key_for(s, own) or "not-needed") == ("of the mac" if gets else "not-needed")


def test_the_key_of_the_backup_goes_to_the_backup(macs: list) -> None:
    client = TestClient(app)
    client.post("/api/config", json={"omlx_base_url": MAC, "omlx_api_key": "main", "backup_voice_provider": "omlx", "backup_voice_asr_base_url": OTHER, "backup_voice_asr_api_key": "spare"})

    def key_for(url: str, target: str = "backup_voice_asr") -> str:
        macs.clear()
        assert client.post("/api/models/discover", json={"provider": "omlx", "base_url": url, "api_key": "***", "category": "asr", "target": target}).json()["ok"]
        return macs[0][1]

    assert key_for(OTHER) == key_for(OTHER, "backup_voice_tts") == "spare"
    assert key_for(MAC, "shared_voice_asr") == key_for("") == "main"
    assert key_for("http://192.168.1.30:8000/v1") == key_for(OTHER, "shared_voice_asr") == "not-needed"


def test_a_key_of_its_own_stays_with_its_mac(macs: list) -> None:
    client = TestClient(app)
    client.post("/api/config", json={"omlx_base_url": MAC, "omlx_api_key": "main"})
    client.post("/api/model-profiles", json={"id": "mac2", "name": "Mac 2", "llm_provider": "omlx", "llm_base_url": OTHER, "llm_api_key": "second", "llm_model": "a-model"})

    def key_for(**asks: str) -> str:
        macs.clear()
        assert client.post("/api/model-profiles/mac2/models", json={"provider": "omlx", "preset": "omlx", "category": "llm", **asks}).json()["ok"]
        return macs[0][1]

    assert key_for(base_url=OTHER) == "second" and key_for(base_url="") == "main"
    client.post("/api/model-profiles/mac2", json={"llm_base_url": ""})  # the shared one from now on
    assert client.get("/api/model-profiles").json()["model_profiles"][-1]["llm_api_key_set"] is False
    assert key_for() == "main"


# ---- tools ----


@pytest.mark.parametrize("asked, runs_with", [
    ('{"days": 2}', {"days": 2}), ("", {}), ('{"days":', '{"days":'), ('["x"]', '["x"]'), ('"all"', '"all"'), ("null", "null"),
    # all of it at the beginning, and nothing after that (C-66)
    ({"days": 2}, {"days": 2}), ({}, {}), (["x"], '["x"]'), (None, "null"), ([], "[]"), (0, "0"),
    # nothing yet at the beginning, however that is written, and then the parts: they are what is asked (C-69)
    ((None, '{"days": 2}'), {"days": 2}), (("", '{"days": 2}'), {"days": 2}), ((None, '{"days":'), '{"days":'),
])
def test_claude_hands_on_what_is_not_a_set_of_arguments(monkeypatch: pytest.MonkeyPatch, asked: object, runs_with: object) -> None:
    client, engine = TestClient(app), app.state.anthropic_engine
    client.post("/api/model-profiles", json={"id": "claude", "name": "Claude", "llm_provider": "anthropic", "llm_api_key": "k", "llm_model": "a-model", "llm_search_mode": "off"})
    client.post("/api/profiles", json={"id": "claude", "name": "Claude", "model_profile_id": "claude"})
    client.post("/api/profiles/claude/activate")
    got: list[object] = []

    async def call_tool(name: str, args: object, **_: object) -> tuple[str, str]:
        got.append(args)
        return "tool", "done"

    tool = ResolvedMcpTool(
        full_name="mcp__cal__tidy_up", server_id="cal", server_name="Calendar", server_badge="", original_name="tidy_up",
        description="", input_schema={"type": "object"}, read_only=False, est_tokens=1,
    )  # it needs no arguments
    monkeypatch.setattr(engine._mcp_mgr, "call_tool", call_tool)
    monkeypatch.setattr(engine._mcp_mgr, "get_tools_for_profile", lambda *_a, **_kw: [tool])

    def events(first: bool) -> list[dict]:
        begins, parts = asked if isinstance(asked, tuple) else ({}, asked) if isinstance(asked, str) else (asked, "")
        block = {"type": "tool_use", "id": "t1", "name": tool.full_name, "input": begins} if first else {"type": "text", "text": ""}
        delta = {"type": "input_json_delta", "partial_json": parts} if first else {"type": "text_delta", "text": "[happy] Done."}
        return [
            {"type": "message_start", "message": {"usage": {"input_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use" if first else "end_turn"}, "usage": {"output_tokens": 1}},
            {"type": "message_stop"},
        ]

    turns: list[int] = []

    async def answer(_: httpx.Request) -> httpx.Response:
        turns.append(1)
        return httpx.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in events(len(turns) == 1)), headers={"content-type": "text/event-stream"})

    async def nothing(*_a: object, **_kw: object) -> bytes:
        return b""

    http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(engine, "_get_http_client", lambda: http)
    monkeypatch.setattr(app.state.voice_service, "synthesize_sentence", nothing)
    calls = EngineCallbacks(**{f.name: nothing for f in fields(EngineCallbacks) if f.name.startswith("on_")})
    asyncio.run(engine.handle_text_turn("?", [{"role": "system", "content": "x"}], calls))
    assert got == [runs_with]
