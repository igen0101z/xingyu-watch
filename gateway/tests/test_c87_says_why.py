"""Nothing was heard, or the model gave no answer: then somebody has to say so (C-87)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from test_c13_one_conversation import Line, World, world  # noqa: F401
from test_c54_answers import model  # noqa: F401
from test_reply_pipeline import TOO_LONG, TOO_LONG_TO_FINISH, _make_recorder

from app import voice_session
from app.config import GatewaySettings
from app.engines.muse_engine import MuseBridgeEngine
from app.main import create_app

SHORT, QUIET, UNCLEAR = "錄音太短，請再說一次", "沒有收到聲音，請檢查麥克風", "無法辨識語音內容，請再說一次"
EMPTY, NOT_ALLOWED, CUT = "模型沒有回答，請再試一次", "因內容限制，模型沒有回答", "因內容限制，模型的回答不完整"
ONLY_THOUGHT = "模型將輸出額度全部用於思考，沒有產生回答。請關閉深度思考，或提高回答長度上限。"


def errors(line: Line) -> list[str]:
    """What it was told until it is idle again."""
    told: list[str] = []
    for _ in range(60):
        msg = line.ws.receive()
        if msg.get("bytes") is not None:
            continue
        ev = json.loads(msg["text"])
        if ev["type"] == "error":
            told.append(ev["message"])
        if ev["type"] == "status" and ev["state"] == "idle":
            return told
    raise AssertionError("it never became idle")


def record(line: Line, sound: bytes) -> None:
    line.send("audio_start", sample_rate=16000)
    line.ws.send_bytes(sound)
    line.send("audio_end")


LOUD = b"\x00\x20"


@pytest.mark.parametrize("who", ["monitor", "watch"])
@pytest.mark.parametrize("sound, why", [(LOUD * 3200, SHORT), (b"\0\0" * 16000, QUIET), (LOUD * 16000, UNCLEAR)])
def test_a_recording_with_nothing_in_it(world: World, monkeypatch: pytest.MonkeyPatch, who: str, sound: bytes, why: str) -> None:  # noqa: F811
    async def nothing(_pcm: bytes, **_kw: Any) -> str:
        return " "

    monkeypatch.setattr(world.client.app.state.voice_service, "transcribe", nothing)
    with world.line(who) as line, world.line() as other:
        record(line, sound)
        assert errors(line) == [why]
        assert "error" not in other.now()  # it is no news to whoever did not speak
    assert world.said() == []


def test_nothing_is_said_when_it_was_stopped_on_purpose(world: World) -> None:  # noqa: F811
    with world.line("watch") as line:
        line.send("audio_start", sample_rate=16000)
        line.send("interrupt")
        line.send("audio_end")
        assert "error" not in line.now()


@pytest.mark.parametrize("sound", [LOUD, b"\0\0"])
@pytest.mark.parametrize("who", ["monitor", "watch"])
def test_a_page_hears_that_its_recording_was_long_enough(world: World, monkeypatch: pytest.MonkeyPatch, who: str, sound: bytes) -> None:  # noqa: F811
    """It went on recording, and the microphone stayed on. The watch ends by itself ten seconds before that, and a version
    that did not would put away the answer, or show this instead of it. So it is told nothing."""
    monkeypatch.setattr(voice_session, "MAX_RECORDING_SEC", 120)
    with world.line(who) as line, world.line() as other:
        line.send("audio_start", sample_rate=16000)
        for _ in range(5):
            line.ws.send_bytes(sound * 16000 * 30)  # 30 seconds. The last one comes too late
        seen: list[dict[str, Any]] = []
        while not seen or (seen[-1]["type"], seen[-1].get("state")) != ("status", "idle"):
            if (msg := line.ws.receive()).get("bytes") is None:
                seen.append(json.loads(msg["text"]))
        full = [ev for ev in seen if ev["type"] == "recording_full"]
        assert full == ([{"type": "recording_full", "message": "錄音已達 2 分鐘上限，已自動送出"}] if who == "monitor" else [])
        assert "recording_dropped" not in {ev["type"] for ev in seen}
        assert [ev["message"] for ev in seen if ev["type"] == "error"] == ([] if sound == LOUD else [QUIET])
        assert world.wait_until_said(2) == (["說的話", "回答"] if sound == LOUD else [])
        assert not {"recording_full", "error"} & set(other.now())
        record(line, LOUD * 16000)  # and it can speak again
        assert errors(line) == []


# ---- the model ----


def openai(text: str, ends: str) -> list[Any]:
    return [{"choices": [{"delta": {"content": text}}]}, {"choices": [{"delta": {}, "finish_reason": ends}]}, "[DONE]"]


def anthropic(text: str, ends: str) -> list[Any]:
    thought, _, text = text.rpartition("</think>")  # it has a place of its own there
    said: list[Any] = [{"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}, {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": thought}}] if thought else []
    if thought == "<redacted>":
        said = [{"type": "content_block_start", "index": 0, "content_block": {"type": "redacted_thinking", "data": "EmwKAhgB"}}, {"type": "content_block_stop", "index": 0}]
    said += [{"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}] if text else []
    return [{"type": "message_start", "message": {}}, *said, {"type": "message_delta", "delta": {"stop_reason": ends}}, {"type": "message_stop"}]


def responses(text: str, ends: str) -> list[Any]:
    whole = ends == "completed"
    end = {"status": ends} if whole else {"status": "incomplete", "incomplete_details": {"reason": ends}}
    return [{"type": "response.output_text.delta", "delta": text}, {"type": "response.completed" if whole else "response.incomplete", "response": end}]


CASES = [
    ("omlx", "", "stop", EMPTY), ("omlx", "[happy]", "stop", EMPTY), ("omlx", "好呀。", "stop", None),
    ("openai_compat", "", "stop", EMPTY), ("openai_compat", "", "content_filter", NOT_ALLOWED), ("openai_compat", "", "content_filter: SAFETY", NOT_ALLOWED),
    ("openai_compat", "", "sensitive", NOT_ALLOWED), ("openai_compat", "好呀。然後", "content_filter", CUT), ("openai_compat", "好呀。", "stop", None),
    ("openai_compat", "<think>不可以說</think>", "content_filter", NOT_ALLOWED),  # not that it used up its output for thinking
    ("anthropic", "", "end_turn", EMPTY), ("anthropic", "", "refusal", NOT_ALLOWED), ("anthropic", "好呀。然後", "refusal", CUT), ("anthropic", "好呀。", "end_turn", None),
    ("xai", "", "completed", EMPTY), ("xai", "", "content_filter", NOT_ALLOWED), ("xai", "好呀。", "completed", None),
    ("gemini", "", "completed", EMPTY), ("gemini", "好呀。", "completed", None),
    ("gemini", "", "error: safety", NOT_ALLOWED), ("gemini", "好呀。然後", "error: prohibited_content", CUT), ("gemini", "", "400: jailbreak", NOT_ALLOWED),
    ("gemini", "好呀。然後", "error: recitation", CUT),
    ("gemini", "", "400: invalid_request", "對話模型拒絕要求（400）：it says why"), ("gemini", "", "error: internal", "對話模型發生內部錯誤（500）"),
    ("openai_compat", "[happy] *smile* ", "stop", EMPTY), ("openai_compat", "\u3000", "stop", EMPTY), ("anthropic", "[happy] *smile* ", "end_turn", EMPTY),
    ("omlx", "然後有一天", "length", TOO_LONG), ("openai_compat", "", "length", TOO_LONG), ("openai_compat", "好呀。然後", "length", TOO_LONG_TO_FINISH), ("openai_compat", "好呀。", "length", None),
    ("anthropic", "然後有一天", "max_tokens", TOO_LONG), ("xai", "好呀。然後", "max_output_tokens", TOO_LONG_TO_FINISH), ("gemini", "然後有一天", "incomplete", TOO_LONG), ("gemini", "好呀。然後", "incomplete", TOO_LONG_TO_FINISH),
    *((service, "<think>嗯", ends, ONLY_THOUGHT) for service, ends in (("omlx", "length"), ("openai_compat", "length"))),  # it did not come to an end of that
    *((service, "<think>嗯</think>", ends, ONLY_THOUGHT) for service, ends in (("anthropic", "max_tokens"), ("gemini", "incomplete"), ("anthropic", "end_turn"), ("gemini", "completed"))),
    ("anthropic", "<redacted></think>", "end_turn", ONLY_THOUGHT), ("anthropic", "<redacted></think>", "max_tokens", ONLY_THOUGHT), ("anthropic", "<redacted></think>好呀。", "end_turn", None),
    ("anthropic", "<think>嗯</think>", "refusal", NOT_ALLOWED), ("gemini", "<think>嗯</think>", "error: safety", NOT_ALLOWED),
    ("anthropic", "<think>嗯</think>好呀。", "end_turn", None), ("gemini", "<think>嗯</think>好呀。", "completed", None), ("gemini", "<think>嗯</think>好呀。然後", "incomplete", TOO_LONG_TO_FINISH),
    *((service, "<think>嗯</think>明天早上八點", ends, TOO_LONG) for service, ends in (("omlx", "length"), ("openai_compat", "length"), ("anthropic", "max_tokens"), ("gemini", "incomplete"))),  # it had begun to answer
    # the conversation has no room left: another limit for the answer would not help
    *((service, text, ends, TOO_LONG_TO_FINISH) for service, ends in (("openai_compat", "model_length"), ("anthropic", "model_context_window_exceeded")) for text in ("好呀。然後", "然後有一天", "", "<think>嗯</think>")),
]  # fmt: skip


@pytest.mark.parametrize("subtitles", ["same", "translated"])
@pytest.mark.parametrize("service, text, ends, why", CASES)
def test_an_answer_with_nothing_in_it(model, monkeypatch: pytest.MonkeyPatch, service: str, text: str, ends: str, why: str | None, subtitles: str) -> None:  # noqa: F811
    lines, url = model
    kind: dict[str, Any] = {"llm_provider": service}
    if service == "gemini":
        from google import genai
        from google.genai._interactions_errors import APIError

        how, _, code = ends.partition(": ")
        said = {"code": code, "message": "it says why"}

        async def stream(**_kw: Any):
            if how == "400":  # made by the package itself, so that it is what really comes
                answer = httpx.Response(400, json={"error": said}, request=httpx.Request("POST", "https://example.com"))
                raise APIError.generate(400, answer.json(), None, answer)

            async def events():
                thought, _, words = text.rpartition("</think>")
                if thought:
                    yield SimpleNamespace(event_type="step.start", index=0, step=SimpleNamespace(type="thought"))
                yield SimpleNamespace(event_type="step.delta", index=1, delta=SimpleNamespace(type="text", text=words))
                if how == "error":
                    yield SimpleNamespace(event_type="error", error=SimpleNamespace(**said))
                yield SimpleNamespace(event_type="interaction.completed", interaction=SimpleNamespace(status=ends, usage=None, steps=[]))

            return events()

        monkeypatch.setattr(genai, "Client", lambda **_kw: SimpleNamespace(aio=SimpleNamespace(interactions=SimpleNamespace(create=stream))))
    elif service == "xai":
        kind = {"llm_provider": "openai_compat", "llm_preset": "xai", "llm_search_mode": "native", "llm_enable_search": True}
        monkeypatch.setattr("app.engines.openai_compat_engine.is_xai_endpoint", lambda *_a: True)
        monkeypatch.setattr("app.model_profiles.supports_native_search", lambda *_a: True)
    lines[:] = {"anthropic": anthropic, "xai": responses}.get(service, openai)(text, ends)
    with TestClient(create_app()) as client:
        client.post("/api/config", json={"shared_voice_provider": "none", "memory_embedding_provider": "none", "memory_auto_extract": False})
        made = client.post("/api/model-profiles", json={"name": "m", "llm_base_url": url, "llm_model": "m", "llm_api_key": "test", **kind}).json()
        client.post("/api/profiles/qianwen", json={"model_profile_id": made["model_profile"]["id"], "language_mode": "zh" if subtitles == "same" else "ja"})
        with client.websocket_connect("/ws/monitor") as ws:
            line = Line(ws)
            line.send("text", text="嗨")
            told = [m for m in errors(line) if not m.startswith("語音合成失敗")]  # no speech service in this test
            assert told == ([why] if why else [])
        answers = [m["text"] for m in client.get("/api/history").json()["messages"] if m["role"] == "assistant"]
        assert bool(answers) is text.rpartition("</think>")[2].startswith("好呀")
        by_http = client.post("/api/send-text", json={"text": "嗨"}).json()
        assert by_http["ok"] is bool(answers) and by_http.get("error") == (None if answers else why)
        used = client.get(f"/api/model-profiles/{made['model_profile']['id']}/billing").json()["usage"]["today"]["requests"]
        assert (used == 0) is ends.startswith(("400", "error: internal"))  # refused before it began: no use of the model is made up


def test_the_watch_is_told_only_once(model) -> None:  # noqa: F811
    """It would keep the second one as what she says, behind the message (A-M18)."""
    lines, url = model
    lines[:] = openai("<think>想了很久</think>", "length")
    with TestClient(create_app()) as client:
        client.post("/api/config", json={"shared_voice_provider": "none", "memory_embedding_provider": "none", "memory_auto_extract": False})
        made = client.post("/api/model-profiles", json={"name": "m", "llm_provider": "openai_compat", "llm_base_url": url, "llm_model": "m", "llm_api_key": "test"}).json()
        client.post("/api/profiles/qianwen", json={"model_profile_id": made["model_profile"]["id"]})
        with client.websocket_connect("/ws/watch") as ws:
            line = Line(ws)
            line.send("text", text="嗨")
            told: list[tuple[str, str]] = []
            while ("status", "idle") not in told:
                msg = json.loads(ws.receive()["text"])
                told += [(msg["type"], msg.get("message") or msg.get("text") or msg.get("state") or "")]
    assert [kind for kind, words in told if "輸出額度" in words] == ["error"]


@pytest.mark.parametrize("touch", ["shake", "pet"])
@pytest.mark.parametrize("service, text, ends, why", [
    ("openai_compat", "[surprised]", "stop", None), ("openai_compat", "", "stop", None), ("openai_compat", "[happy] *purrs* ", "stop", None), ("omlx", "[shy]", "stop", None),
    ("anthropic", "[surprised]", "end_turn", None), ("openai_compat", "<think>要怎麼回應呢</think>[surprised]", "stop", None),
    ("anthropic", "<think>要怎麼回應呢</think>[surprised]", "end_turn", None),
    ("openai_compat", "然後有一天", "length", None), ("openai_compat", "好呀。然後", "length", None),
    ("openai_compat", "<think>要怎麼回應", "length", ONLY_THOUGHT), ("omlx", "<think>要怎麼回應", "length", ONLY_THOUGHT), ("anthropic", "<think>要怎麼回應</think>", "max_tokens", ONLY_THOUGHT),  # every touch would end like this
    ("openai_compat", "", "content_filter", NOT_ALLOWED), ("openai_compat", "", "", "模型的回答中斷，請再試一次"),  # these are no answer to a touch either
])  # fmt: skip
def test_a_touch_can_be_answered_without_words(model, touch: str, service: str, text: str, ends: str, why: str | None) -> None:  # noqa: F811
    """Nobody asked anything, so nobody waits for words."""
    lines, url = model
    lines[:] = {"anthropic": anthropic}.get(service, openai)(text, ends)
    if not ends:
        lines[:] = lines[:1]
    with TestClient(create_app()) as client:
        client.post("/api/config", json={"shared_voice_provider": "none", "memory_embedding_provider": "none", "memory_auto_extract": False, "affection_pet_voice_enabled": True})
        made = client.post("/api/model-profiles", json={"name": "m", "llm_provider": service, "llm_base_url": url, "llm_model": "m", "llm_api_key": "test"}).json()
        client.post("/api/profiles/qianwen", json={"model_profile_id": made["model_profile"]["id"]})
        with client.websocket_connect("/ws/watch") as ws, client.websocket_connect("/ws/monitor") as page:
            watch, page = Line(ws), Line(page)
            watch.send(touch)
            assert errors(watch) == ([why] if why else [])
            assert errors(page) == ([why] if why else [])
            assert client.get("/api/history").json()["messages"] == []
            watch.send("text", text="嗨")  # after a question there is a reason to say it
            assert errors(page)


@pytest.mark.parametrize("answer", ["", "早安。"])
def test_muse_says_nothing(answer: str) -> None:
    class Muse:
        def status_dict(self) -> dict[str, str]:
            return {}

        async def stream_chat_turn(self, _text: str, *, on_delta: Any = None, **_: Any) -> str:
            await on_delta(answer)
            return answer

    class Voice:
        async def synthesize_sentence(self, _text: str, **_: Any) -> bytes:
            return b"\x01\x00" * 160

    engine = MuseBridgeEngine(lambda: GatewaySettings(), Voice(), Muse())  # type: ignore[arg-type]
    callbacks, events = _make_recorder()
    said, _ = asyncio.run(engine.handle_text_turn("早安", [], callbacks))
    assert said == answer and [e[1] for e in events if e[0] == "error"] == ([] if answer else [EMPTY])
