"""An answer that was shown stays, a question that was refused is not asked again with the next one, and in Docker the key is only
replaced (C-61)."""
from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from console_page import ConsolePage
from fastapi.testclient import TestClient
from google.genai._interactions_errors import APIConnectionError
from test_c13_one_conversation import Line
from test_c54_answers import with_service
from test_c87_says_why import EMPTY, ONLY_THOUGHT, anthropic, openai, responses
from test_e19_memory_extraction import _build_extractor
from test_reply_pipeline import TOO_LONG, TOO_LONG_TO_FINISH, TOOL_NOT_RUN, _make_recorder

from app.config import GatewaySettings
from app.context import AppContext, Exchange
from app.engines.muse_engine import MuseBridgeEngine
from app.main import create_app
from app.mcp_manager import ResolvedMcpTool
from app.memory_store import _answer
from app.model_profiles import LLMHTTPError, error_in_stream, nothing_left
from app.session_store import SessionHub
from app.storage import key_in_use, sanitize_error_message
from app.voice_service import format_service_error

ANSWER = "第一句說完了。第二句也說完了。第三句還沒有唸。"
NOT_ALLOWED, CUT = "因內容限制，模型沒有回答", "因內容限制，模型的回答不完整"


class Service:
    """A model service. `says` gets the last question and gives the status and what is sent: a body, or the events of a stream."""

    def __init__(self) -> None:
        self.asked: list[list[str]] = []  # what was sent to it each time, without the instructions
        self.offered: list[bool] = []  # whether there were tools with it
        self.says: Callable[[str], tuple[int, Any]] = lambda _q: (200, openai(ANSWER, "stop"))
        self.go_on = threading.Event()  # a stream waits at "wait" until this is set
        me = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                sent = json.loads(self.rfile.read(int(self.headers["content-length"])))
                said = [m for m in sent.get("messages") or sent["input"] if m.get("role", "system") != "system"]  # xAI: what a tool found has none
                texts = [m["content"] if isinstance(m["content"], str) else "".join(c.get("text", "") for c in m["content"] or []) for m in said]
                me.asked.append(texts)
                me.offered.append(bool(sent.get("tools")))
                status, what = me.says(texts[-1])
                self.send_response(status)
                self.send_header("content-type", "text/event-stream" if status == 200 else "application/json")
                self.end_headers()
                if status != 200:
                    self.wfile.write((what if isinstance(what, str) else json.dumps(what)).encode())
                    return
                for line in what:
                    if line == "wait":
                        self.wfile.flush()
                        me.go_on.wait(10)
                        continue
                    try:
                        self.wfile.write(f"data: {line if isinstance(line, str) else json.dumps(line)}\n\n".encode())
                    except OSError:  # nobody listens any more
                        return

            def log_message(self, *_: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"


class Talk:
    def __init__(self, service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
        self.service, self.monkeypatch, self.speaking, self.deaf = service, monkeypatch, 0.0, False
        self.asking: list[threading.Thread] = []

    @contextlib.contextmanager
    def start(self) -> Iterator[TestClient]:
        app = create_app()

        async def speak(_text: str, **_kw: Any) -> bytes:
            await asyncio.sleep(self.speaking)
            return b"\1\0" * 2400

        async def hear(_pcm: bytes, **_kw: Any) -> str:
            if self.deaf:
                raise RuntimeError("no speech recognition here")
            return "說的話"

        self.monkeypatch.setattr(app.state.voice_service, "synthesize_sentence", speak)
        self.monkeypatch.setattr(app.state.voice_service, "transcribe", hear)
        with TestClient(app) as self.client:
            try:
                yield self.client
            finally:
                for asking in self.asking:  # or the client is taken down while its answer still arrives, and both wait for ever
                    asking.join(10)

    def choose(self, provider: str = "openai_compat", **more: Any) -> None:
        self.client.post("/api/config", json={"memory_embedding_provider": "none", "memory_auto_extract": False, "context_summary_enabled": False})
        made = self.client.post("/api/model-profiles", json={"name": "m", "llm_provider": provider, "llm_base_url": self.service.url, "llm_model": "m", "llm_api_key": "test", **more}).json()
        self.client.post("/api/profiles/qianwen", json={"model_profile_id": made["model_profile"]["id"], "language_mode": "zh"})
        self.client.post("/api/profiles/qianwen/activate")

    def kept(self, who: str = "qianwen") -> list[dict[str, Any]]:
        return self.client.get(f"/api/history?profile_id={who}").json()["messages"]

    def said(self, who: str = "qianwen") -> list[str]:
        return [m["text"] for m in self.kept(who)]

    def ask(self, how: str, here: Line, text: str = "第一題") -> str:
        """Asks in one of the ways there are, and gives what stands in the conversation then."""
        if how == "http":
            self.asking.append(threading.Thread(target=lambda: self.client.post("/api/send-text", json={"text": text}), daemon=True))
            self.asking[-1].start()
        elif how == "aloud":
            here.speak()
            return "說的話"
        else:
            here.send("text", text=text)
        return text

    def wait(self, count: int) -> list[str]:
        until = time.monotonic() + 8
        while len(self.said()) < count and time.monotonic() < until:
            time.sleep(0.02)
        return self.said()


@pytest.fixture
def service() -> Iterator[Service]:
    made = Service()
    yield made
    made.go_on.set()
    made.server.shutdown()


@pytest.fixture
def talk(service: Service, monkeypatch: pytest.MonkeyPatch) -> Iterator[Talk]:
    made = Talk(service, monkeypatch)
    with made.start():
        made.choose()
        yield made


def read(line: Line, enough: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
    """Every event until then. `receive` would wait for ever: after 6 seconds the answer to a question of its own ends it."""
    seen: list[dict[str, Any]] = []
    timer = threading.Timer(6, lambda: line.send("ping"))
    timer.start()
    try:
        while not (seen and enough(seen[-1])):
            msg = line.ws.receive()
            if msg.get("bytes") is None:
                seen.append(json.loads(msg["text"]))
                assert seen[-1]["type"] != "pong", f"it did not come: {seen}"
    finally:
        timer.cancel()
    return seen


def until_shown(line: Line, text: str = ANSWER) -> None:
    """All of the answer is on the page. It is not spoken yet."""
    assert read(line, lambda ev: ev["type"] == "subtitle" and ev["final"])[-1]["text"] == text


def without_time(sent: list[str]) -> list[str]:
    return [t.split("\n")[0] for t in sent]


# ---- 1. an answer that was shown stays ----


@pytest.mark.parametrize("asked", ["page", "watch", "aloud", "http"])
@pytest.mark.parametrize("ends", ["the next question", "speaking", "stop", "by http", "another character"])
def test_an_answer_that_was_shown_stays_when_it_is_not_spoken_to_the_end(talk: Talk, asked: str, ends: str) -> None:
    talk.speaking = 5.0
    question = "說的話" if asked == "aloud" else "第一題"
    with talk.client.websocket_connect("/ws/monitor") as page, talk.client.websocket_connect("/ws/watch") as watch:
        page, watch = Line(page), Line(watch)
        here = watch if asked in ("watch", "aloud") else page
        by_http = threading.Thread(target=lambda: talk.client.post("/api/send-text", json={"text": question}))
        if asked == "http":
            by_http.start()
        elif asked == "aloud":
            here.speak()
        else:
            here.send("text", text=question)
        until_shown(page)
        talk.speaking = 0.0
        if ends == "the next question":
            here.send("text", text="第二題")
        elif ends == "speaking":
            here.send("audio_start", sample_rate=16000)
        elif ends == "stop":
            here.send("interrupt")
        elif ends == "by http":
            talk.client.post("/api/send-text", json={"text": "第二題"})
        else:
            page.send("set_profile", profile_id="gemini")
        if asked == "http" and ends == "stop":  # that button ends what goes on at its own place only
            talk.client.post("/api/send-text", json={"text": "第二題"})
        assert talk.wait(2)[:2] == [question, ANSWER]
        if len(talk.service.asked) > 1 or ends in ("the next question", "by http"):
            assert talk.wait(4) == [question, ANSWER, "第二題", ANSWER]
            assert [t.split("\n")[0] for t in talk.service.asked[1]][:2] == [question, ANSWER]  # and she knows what she said
        if asked == "http":
            by_http.join(5)


def test_an_answer_that_was_not_finished_does_not_stay(talk: Talk) -> None:
    talk.service.says = lambda q: (200, [{"choices": [{"delta": {"content": "第一句說完了。第二"}}]}, "wait", "[DONE]"] if "第一題" in q else openai("好。", "stop"))
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        page.send("text", text="第一題")
        page.until("subtitle:第一句說完了。第二")
        page.send("text", text="第二題")
        assert talk.wait(3) == ["第一題", "第二題", "好。"]


@pytest.mark.parametrize("ends", ["it is over", "the next question"])
def test_what_is_said_to_a_shake_is_never_written_down(talk: Talk, ends: str) -> None:
    talk.speaking = 5.0 if ends == "the next question" else 0.0
    with talk.client.websocket_connect("/ws/watch") as watch, talk.client.websocket_connect("/ws/monitor") as page:
        watch, page = Line(watch), Line(page)
        watch.send("shake")
        until_shown(page)
        if ends == "it is over":
            page.until("status:idle")
            assert talk.said() == []
            return
        talk.speaking = 0.0
        watch.send("text", text="第一題")
        assert talk.wait(2) == ["第一題", ANSWER]


@pytest.mark.parametrize("asked", ["page", "aloud", "http"])
@pytest.mark.parametrize("ends", ["it is over", "it is ended"])
def test_what_follows_from_an_answer_also_follows_when_it_was_not_spoken(talk: Talk, monkeypatch: pytest.MonkeyPatch, asked: str, ends: str) -> None:
    seen: list[str] = []
    monkeypatch.setattr("app.memory_store.MemoryExtractor.schedule", lambda _s, pid: seen.append(f"memories of {pid}"))
    monkeypatch.setattr("app.memory_store.ContextSummarizer.maybe_schedule", lambda _s, pid, keep_turns: seen.append(f"summary of {pid} but {keep_turns}"))
    monkeypatch.setattr("app.affection_store.AffectionStore.record_chat_turn", lambda _s, pid, text, **_kw: seen.append(f"{pid} was told {text}") or {"delta": 0, "state": {}})
    monkeypatch.setattr("app.usage_billing.BillingBalanceService.record_usage", lambda _s, _id, **_kw: seen.append("used") or {})
    talk.choose(llm_context_turns=7)
    talk.service.says = lambda _q: (200, openai("[shy]" + ANSWER, "stop"))
    talk.speaking = 5.0 if ends == "it is ended" else 0.0
    with talk.client.websocket_connect("/ws/monitor") as page, talk.client.websocket_connect("/ws/watch") as watch:
        page, watch = Line(page), Line(watch)
        question = talk.ask(asked, watch if asked == "aloud" else page)
        until_shown(page)
        if ends == "it is ended":
            (watch if asked == "aloud" else page).send("audio_start", sample_rate=16000)  # Stop would not end what came by HTTP
        assert talk.wait(2) == [question, ANSWER]
        time.sleep(0.1)
    assert sorted(seen) == sorted(["used", "memories of qianwen", "summary of qianwen but 7", f"qianwen was told {question}"])
    source = {"page": "web", "aloud": "watch", "http": "web"}[asked]
    assert [(m["source"], m["engine"]) for m in talk.kept()] == [(source, "openai_compat")] * 2 and talk.kept()[1]["emotion"] == "shy"


def test_who_asked_by_http_gets_what_was_shown(talk: Talk) -> None:
    talk.speaking = 5.0
    told: list[dict[str, Any]] = []
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        asks = threading.Thread(target=lambda: told.append(talk.client.post("/api/send-text", json={"text": "第一題"}).json()))
        asks.start()
        until_shown(page)
        page.send("audio_start", sample_rate=16000)
        asks.join(6)
    assert told == [{"ok": True, "reply": ANSWER, "emotion": talk.kept()[1]["emotion"], "engine": "openai_compat", "profile_id": "qianwen"}]


@pytest.mark.parametrize("leaves", ["stop", "the line is lost"])
@pytest.mark.parametrize("then", ["clear", "the next question"])
def test_whoever_comes_next_waits_until_it_is_written_down(talk: Talk, monkeypatch: pytest.MonkeyPatch, leaves: str, then: str) -> None:
    """The watch is slow. Or the answer comes into a conversation that was just cleared, or behind the next question."""
    from app import context

    fast, shown, ending = context.send_in_time, threading.Event(), threading.Event()

    async def slow(ws: Any, payload: Any, hub: Any = None) -> bool:
        if shown.is_set() and isinstance(payload, dict) and payload["type"] == "clear_audio" and not ending.is_set():
            ending.set()
            await asyncio.sleep(0.5)
        return await fast(ws, payload, hub)

    monkeypatch.setattr(context, "send_in_time", slow)
    talk.speaking = 5.0
    with talk.client.websocket_connect("/ws/monitor") as page:
        page = Line(page)
        with talk.client.websocket_connect("/ws/watch") as watch:
            watch = Line(watch)
            watch.speak()
            until_shown(page)
            talk.speaking = 0.0
            shown.set()
            if leaves == "stop":
                watch.send("interrupt")
            else:
                watch.ws.close()  # leaving the block would also stop the Gateway in the middle of what it does then
            assert ending.wait(5)
            if then == "clear":
                assert talk.client.post("/api/history/clear").status_code == 200
                time.sleep(0.7)
                assert talk.said() == []
            else:
                assert talk.client.post("/api/send-text", json={"text": "第二題"}).json()["ok"] is True
                assert talk.said() == ["說的話", ANSWER, "第二題", ANSWER]
                assert without_time(talk.service.asked[1]) == ["說的話", ANSWER, "第二題"]


@pytest.mark.parametrize("engine", ["openai_compat", "muse_bridge"])
def test_a_page_that_does_not_read_does_not_take_the_answer_away(talk: Talk, monkeypatch: pytest.MonkeyPatch, engine: str) -> None:
    from app.session_store import SessionHub as Hub

    async def stream(_self: Any, _text: str, *, on_delta: Callable[[str], Any], **_kw: Any) -> str:
        await on_delta(ANSWER)
        return ANSWER

    used: list[str] = []
    monkeypatch.setattr("app.usage_billing.BillingBalanceService.record_usage", lambda _s, _id, **_kw: used.append("used") or {})
    if engine == "muse_bridge":
        monkeypatch.setattr(type(talk.client.app.state.muse_client), "stream_chat_turn", stream)
        talk.choose(engine)
    tell = Hub.broadcast_monitors

    async def held_up(self: Hub, payload: dict[str, Any], **kw: Any) -> None:
        if payload["type"] == "subtitle" and payload["final"]:
            await asyncio.sleep(3)
        await tell(self, payload, **kw)

    monkeypatch.setattr(Hub, "broadcast_monitors", held_up)
    with talk.client.websocket_connect("/ws/monitor") as page, talk.client.websocket_connect("/ws/watch") as watch:
        page, watch = Line(page), Line(watch)
        watch.send("text", text="第一題")
        read(page, lambda ev: ev["type"] == "subtitle" and ANSWER.startswith(ev["text"]))
        time.sleep(0.4)
        watch.send("interrupt")
        assert talk.wait(2) == ["第一題", ANSWER]
        assert used == ["used"]


@pytest.mark.parametrize("asked", ["page", "http"])
def test_what_is_ended_while_it_is_written_down_is_written_only_once(talk: Talk, monkeypatch: pytest.MonkeyPatch, asked: str) -> None:
    from app.session_store import SessionHub as Hub

    tell, writing = Hub.broadcast_monitors, threading.Event()

    async def held_up(self: Hub, payload: dict[str, Any], **kw: Any) -> None:
        if payload["type"] == "chat_message" and payload["message"]["role"] == "assistant" and not writing.is_set():
            writing.set()
            await asyncio.sleep(3)
        await tell(self, payload, **kw)

    followed: list[str] = []
    monkeypatch.setattr("app.memory_store.MemoryExtractor.schedule", lambda _s, _pid: followed.append("memories"))
    monkeypatch.setattr("app.memory_store.ContextSummarizer.maybe_schedule", lambda _s, _pid, **_kw: followed.append("a summary"))
    monkeypatch.setattr("app.affection_store.AffectionStore.record_chat_turn", lambda _s, _pid, text, **_kw: followed.append(text) or {"delta": 0, "state": {}})
    monkeypatch.setattr(Hub, "broadcast_monitors", held_up)
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        talk.ask(asked, page)
        assert writing.wait(5)
        page.send("text", text="第二題")
        assert talk.wait(4) == ["第一題", ANSWER, "第二題", ANSWER]
        time.sleep(0.2)
        assert len(talk.said()) == 4
        assert followed == ["memories", "a summary", "第一題", "memories", "a summary", "第二題"]  # and what follows from it is not lost


@pytest.mark.parametrize("step", range(8))
def test_every_page_hears_of_what_is_ended_while_it_is_written_down(isolate_gateway_data_dir, step: int) -> None:
    """Or it is missing there until the page is loaded again. And a page that does not read holds nobody up."""

    class Page:
        def __init__(self, *, reads: bool = True) -> None:
            self.heard: list[str] = []
            self.reads = reads

        async def send_json(self, event: dict[str, Any]) -> None:
            await asyncio.sleep(0 if self.reads else 60)
            self.heard.append(event["message"]["text"])

    async def talked() -> tuple[list[list[str]], float]:
        hub, pages, asleep = SessionHub(initial_profile_id="qianwen"), [Page(), Page()], Page(reads=False)
        hub._monitors.update([*pages, asleep])
        turn = asyncio.create_task(hub.add_message("user", "第一題", profile_id="qianwen"))
        while not hub.get_history("qianwen"):
            await asyncio.sleep(0)
        for _ in range(step):
            await asyncio.sleep(0)
        began = time.monotonic()
        turn.cancel()
        await asyncio.wait({turn})
        took = time.monotonic() - began
        hub._monitors.discard(asleep)
        await hub.add_message("user", "第二題", profile_id="qianwen")
        return [page.heard for page in pages], took

    heard, took = asyncio.run(talked())
    assert heard == [["第一題", "第二題"]] * 2
    assert took < 1


@pytest.mark.parametrize("step", range(6))
def test_every_page_hears_how_much_she_likes_it_when_the_turn_is_ended(monkeypatch: pytest.MonkeyPatch, step: int) -> None:
    ctx, heard = AppContext(), []
    monkeypatch.setattr("app.context.has_affection", lambda _prof: True)

    def says(name: str):
        async def broadcast(event: dict[str, Any]) -> None:
            await asyncio.sleep(0)
            heard.append((name, event["affection"]["score"]))
        return broadcast

    monkeypatch.setattr(ctx.hub, "broadcast_monitors", says("pages"))
    monkeypatch.setattr(ctx.hub, "broadcast_watches", says("watch"))

    async def talked() -> None:
        turn = asyncio.create_task(ctx.emit_affection_event("qianwen", {"delta": 1, "state": {"score": 12}}))
        for _ in range(1 + step):
            await asyncio.sleep(0)
        turn.cancel()
        await asyncio.wait({turn})
        for _ in range(6):
            await asyncio.sleep(0)

    asyncio.run(talked())
    assert heard == [("pages", 12), ("watch", 12)]


@pytest.mark.parametrize("asked", ["page", "aloud", "http"])
@pytest.mark.parametrize("ends", ["it is over", "it is ended"])
def test_what_meta_muse_said_stays_as_well(talk: Talk, monkeypatch: pytest.MonkeyPatch, asked: str, ends: str) -> None:
    async def stream(_self: Any, _text: str, *, on_delta: Callable[[str], Any], **_kw: Any) -> str:
        await on_delta(ANSWER)
        return ANSWER

    made: list[str] = []
    monkeypatch.setattr(type(talk.client.app.state.muse_client), "stream_chat_turn", stream)
    monkeypatch.setattr("app.memory_store.MemoryExtractor.schedule", lambda _s, _pid: made.append("memories"))
    monkeypatch.setattr("app.memory_store.ContextSummarizer.maybe_schedule", lambda _s, _pid, **_kw: made.append("a summary"))
    talk.choose("muse_bridge")
    talk.speaking = 5.0 if ends == "it is ended" else 0.0
    with talk.client.websocket_connect("/ws/monitor") as page, talk.client.websocket_connect("/ws/watch") as watch:
        page, watch = Line(page), Line(watch)
        question = talk.ask(asked, watch if asked == "aloud" else page)
        until_shown(page)
        if ends == "it is ended":
            page.send("audio_start", sample_rate=16000)
        assert talk.wait(2) == [question, ANSWER]
    assert {m["engine"] for m in talk.kept()} == {"muse_bridge"} and made == []


IN_TWO = ["今日はとてもいい天気ですね。||今天天氣很好呢。\n", "一緒に出かけましょう。||一起出門吧。\n"]


@pytest.mark.parametrize("whole", [True, False])
def test_an_answer_with_subtitles_in_another_language(talk: Talk, whole: bool) -> None:
    talk.client.post("/api/profiles/qianwen", json={"language_mode": "ja"})
    talk.client.post("/api/config", json={"subtitle_language": "ui"})
    part = [{"choices": [{"delta": {"content": IN_TWO[0]}}]}, "wait", "[DONE]"]
    talk.service.says = lambda _q: (200, openai("".join(IN_TWO), "stop") if whole else part)
    talk.speaking = 5.0
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        page.send("text", text="第一題")
        read(page, lambda ev: ev["type"] == "subtitle" and (ev["final"] if whole else "天氣" in ev["text"]))
        page.send("interrupt")
        talk.wait(2 if whole else 1)
        time.sleep(0.2)
    kept = talk.kept()
    assert [m["role"] for m in kept] == ["user", *(["assistant"] if whole else [])]
    if whole:
        assert all(part in kept[1]["text"] for part in ("今日はとてもいい天気ですね。", "今天天氣很好呢。", "一起出門吧。"))
        assert len(kept[1]["lines"]) == 2


def test_a_recording_that_goes_to_gemini_itself(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    gemini(monkeypatch, lambda _asked: (ANSWER, ""))
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose("gemini")
        talk.deaf, talk.speaking = True, 5.0
        with talk.client.websocket_connect("/ws/monitor") as page, talk.client.websocket_connect("/ws/watch") as watch:
            page, watch = Line(page), Line(watch)
            watch.speak()
            until_shown(page)
            watch.send("interrupt")
            assert talk.wait(2) == ["（語音訊息）", ANSWER]


def test_gemini_live_writes_down_what_it_was_asked_by_itself(talk: Talk, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = threading.Event()

    class Live:
        _bound_profile_id = "qianwen"

        async def send_text(self, _text: str) -> None:
            asked.set()
            await asyncio.sleep(5)

        def __getattr__(self, _name: str) -> Any:
            async def nothing(*_a: Any, **_kw: Any) -> None:
                return None

            return nothing

    async def live(_self: Any) -> Live:
        return Live()

    monkeypatch.setattr("app.voice_session.VoiceWebSocketSession._ensure_live_session", live)
    app = talk.client.app
    her = app.state.profile_mgr
    her._profiles["qianwen"] = her.get("qianwen").model_copy(update={"engine": "gemini_live"})
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        page.send("text", text="第一題")
        assert asked.wait(5)
        page.send("interrupt")
        page.now()
        assert talk.said() == []


@pytest.mark.parametrize("way", ["clear", "remove the character"])
def test_what_was_kept_goes_with_the_conversation(talk: Talk, way: str) -> None:
    talk.speaking = 5.0
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        page.send("text", text="第一題")
        until_shown(page)
        if way == "clear":
            assert talk.client.post("/api/history/clear").status_code == 200
        else:
            assert talk.client.delete("/api/profiles/qianwen").status_code == 200
        time.sleep(0.2)
    assert SessionHub(initial_profile_id="qianwen").get_history("qianwen") == []


def test_the_answer_of_meta_muse_is_known_before_it_is_spoken() -> None:
    seen: list[str] = []

    async def speak(_text: str, **_kw: Any) -> bytes:
        seen.append("speaks")
        await asyncio.sleep(0.05)
        seen.append("has spoken")
        return b"\1\0" * 100

    async def stream(_text: str, *, on_delta: Callable[[str], Any], **_kw: Any) -> str:
        await on_delta("你好呀，今天過得好嗎。")
        return "你好呀，今天過得好嗎。"

    async def run() -> tuple[str, str]:
        callbacks, _ = _make_recorder()

        async def on_answer(text: str, _emotion: str) -> None:
            seen.append(text)

        callbacks.on_answer = on_answer
        muse = SimpleNamespace(stream_chat_turn=stream, status_dict=lambda: {})
        engine = MuseBridgeEngine(lambda: GatewaySettings(), SimpleNamespace(synthesize_sentence=speak), muse)  # type: ignore[arg-type]
        return await engine.handle_text_turn("嗨", [], callbacks)

    answer, _ = asyncio.run(run())
    assert answer == "你好呀，今天過得好嗎。" and seen.count(answer) == 1
    assert seen.index(answer) < seen.index("has spoken")


# ---- 2. what was refused is not sent again ----


def error(message: str, **more: Any) -> dict[str, Any]:
    return {"error": {"message": message, **more}}


def gemini(monkeypatch: pytest.MonkeyPatch, says: Callable[[list[str]], tuple[str, str]], why: str = "it says why") -> list[list[str]]:
    """In place of the service. `says` gets what was sent, and gives the answer and how it ends."""
    from google import genai
    from google.genai._interactions_errors import APIError

    asked: list[list[str]] = []

    async def create(**sent: Any) -> Any:
        steps = sent["input"] if isinstance(sent["input"], list) else [{"content": [{"text": sent["input"]}]}]
        asked.append(["".join(c.get("text") or "" for c in s.get("content") or s.get("result") or [] if isinstance(c, dict)) for s in steps])
        text, ends = says(asked[-1])
        how, _, code = ends.partition(": ")
        error = {"code": code, "message": why}
        if how.isdigit():  # made by the package itself, so that it is what really comes
            answer = httpx.Response(int(how), json={"error": error}, request=httpx.Request("POST", "https://example.com"))
            raise APIError.generate(int(how), answer.json(), None, answer)

        async def events() -> Any:
            if text or not how.startswith("tool"):
                yield SimpleNamespace(event_type="step.delta", index=0, delta=SimpleNamespace(type="text", text=text))
            if how.startswith("tool"):
                yield SimpleNamespace(event_type="step.start", index=1, step=SimpleNamespace(type="function_call", id="f1", name="web_search", arguments={"query": "新聞"}))
            if how.endswith("error"):
                yield SimpleNamespace(event_type="error", error=SimpleNamespace(**error))
            status = {"tool": "requires_action", "tool, incomplete": "incomplete"}.get(how, "completed")
            yield SimpleNamespace(event_type="interaction.completed", interaction=SimpleNamespace(status=status, usage=None, steps=[]))

        return events()

    def at_once(**sent: Any) -> Any:  # the memory asks in this way
        _, ends = says([str(sent["input"])])
        answer = httpx.Response(int(ends.partition(": ")[0]), json={"error": {"code": ends.partition(": ")[2], "message": why}}, request=httpx.Request("POST", "https://example.com"))
        raise APIError.generate(answer.status_code, answer.json(), None, answer)

    monkeypatch.setattr(genai, "Client", lambda **_kw: SimpleNamespace(aio=SimpleNamespace(interactions=SimpleNamespace(create=create)), interactions=SimpleNamespace(create=at_once)))
    return asked


# They name a field that is in the request. That is no reason to ask again without it
PROMPT_FLAGGED = "Invalid prompt: your prompt was flagged as potentially violating our usage policy. temperature: see https://example.com/docs"
BIOLOGY = "Invalid prompt: we've limited access to this content for safety reasons. This type of information may be used to benefit or to harm people."


def handed_on(body: Any) -> Any:
    """What OpenRouter makes of the error of the service behind it."""
    return error("Provider returned error", code=400, metadata={"raw": body if isinstance(body, dict) else json.dumps(body[0]), "provider_name": "p"})


REFUSALS: dict[str, tuple[str, int, Any]] = {
    "Claude, after some words": ("anthropic", 200, anthropic("好呀。然後", "refusal")),
    "Claude, at once": ("anthropic", 200, anthropic("", "refusal")),
    "Claude, as an error": ("anthropic", 400, {"type": "error", **error("temperature: Output blocked by content filtering policy", type="invalid_request_error")}),
    "Claude, as an error in the middle": ("anthropic", 200, [{"type": "content_block_delta", "delta": {"type": "text_delta", "text": "好呀。然後"}}, {"type": "error", **error("Output blocked by content filtering policy", type="invalid_request_error")}]),
    "OpenAI": ("openai_compat", 400, error(PROMPT_FLAGGED, type="invalid_request_error", param=None, code="invalid_prompt")),
    "OpenAI, about biology": ("openai_compat", 400, error(BIOLOGY, type="invalid_request_error", param=None, code="invalid_prompt")),
    "OpenAI, the model itself": ("openai_compat", 200, [{"choices": [{"delta": {"content": None, "refusal": "I'm sorry,"}}]}, {"choices": [{"delta": {"refusal": " I can't."}}]}, {"choices": [{"delta": {}, "finish_reason": "stop"}]}, "[DONE]"]),
    "OpenAI, the newer code": ("openai_compat", 400, error("no", type="invalid_request_error", code="content_policy_violation")),
    "Azure": ("openai_compat", 400, error("The response was filtered", type=None, param="prompt", code="content_filter", status=400)),
    "DeepSeek": ("openai_compat", 400, error("Content Exists Risk", type="invalid_request_error", param=None, code="invalid_request_error")),
    "Kimi": ("openai_compat", 400, error("The request was rejected because it was considered high risk", type="content_filter")),
    "at the address of oMLX": ("omlx", 400, error("no: this function is filtered", code="content_filter")),
    "at the address of oMLX, in the middle": ("omlx", 200, [{"choices": [{"delta": {"content": "好呀。然後"}}]}, error("no", code="content_filter"), "[DONE]"]),
    "Z.ai": ("openai_compat", 400, error("System detected potentially unsafe or sensitive content in input or generation.", code="1301")),
    "Z.ai, as a number": ("openai_compat", 400, error("no", code=1301)),
    "Alibaba": ("openai_compat", 400, error("Input data may contain inappropriate content.", type="data_inspection_failed", code="data_inspection_failed")),
    "Alibaba, in the middle": ("openai_compat", 200, [{"choices": [{"delta": {"content": "好呀。然後"}}]}, error("Output data may contain inappropriate content.", code="data_inspection_failed"), "[DONE]"]),
    "Alibaba, without `error`": ("openai_compat", 400, {"code": "DataInspectionFailed", "message": "Input data may contain inappropriate content."}),
    "OpenRouter": ("openai_compat", 403, error("Your chosen model requires moderation and your input was flagged", code=403, metadata={"reasons": ["violence"], "flagged_input": "…"})),
    "OpenRouter, for DeepSeek": ("openai_compat", 400, handed_on([error("Content Exists Risk", type="invalid_request_error")])),
    "OpenRouter, for Alibaba": ("openai_compat", 400, handed_on(error("no", code="data_inspection_failed"))),
    "OpenRouter, in the middle": ("openai_compat", 200, [{"choices": [{"delta": {"content": "好呀。然後"}}]}, {**error("no", code=403, metadata={"error_type": "content_policy_violation"}), "choices": [{"delta": {"content": ""}, "finish_reason": "error"}]}, "[DONE]"]),
    "OpenRouter, its own filter": ("openai_compat", 403, error("Request blocked: prompt injection patterns detected", code=403, metadata={"patterns": ["ignore all previous instructions"]})),
    "OpenRouter, its own filter for personal data": ("openai_compat", 403, error("Request blocked by content filter: Email address", code=403)),
    "OpenRouter, like Claude": ("anthropic", 403, {"type": "error", **error("no", type="invalid_request_error", error_type="content_policy_violation"), "request_id": "gen-1"}),
    "OpenRouter, like Claude, in the middle": ("anthropic", 200, [{"type": "content_block_delta", "delta": {"type": "text_delta", "text": "好呀。然後"}}, {"type": "error", **error("no", type="invalid_request_error", error_type="refusal")}]),
    "OpenRouter, like Claude, its own filter": ("anthropic", 403, {"type": "error", **error("Request blocked: prompt injection patterns detected", type="permission_error"), "request_id": None}),
    "xAI": ("xai", 403, {"code": "The caller does not have permission to execute the specified operation", "error": "Content violates usage guidelines."}),
    "xAI, with another number": ("xai", 400, {"code": "no", "error": "temperature: Content violates usage guidelines."}),
    "xAI, in the middle, without a box": ("xai", 200, [{"type": "response.output_text.delta", "delta": "好呀。然後"}, {"type": "error", "code": "no", "message": "Content violates usage guidelines.", "param": None}]),
    "xAI, in the middle": ("xai", 200, [{"type": "response.output_text.delta", "delta": "好呀。然後"}, {"type": "error", **error("Content violates usage guidelines.")}]),
    "xAI, at the end": ("xai", 200, responses("好呀。然後", "content_filter")),
    "a filter, after some words": ("openai_compat", 200, openai("好呀。然後", "content_filter")),
    "a filter, at once": ("openai_compat", 200, openai("", "content_filter")),
    "Z.ai, at the end": ("openai_compat", 200, openai("好呀。然後", "sensitive")),
}  # fmt: skip


@pytest.mark.parametrize("name", REFUSALS)
def test_what_was_refused_stays_on_the_page_and_is_not_sent_again(service: Service, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    provider, status, what = REFUSALS[name]
    model = {"name": "m", "llm_temperature": 0.7}
    fine = {"anthropic": anthropic("好。", "end_turn"), "xai": responses("好。", "completed")}.get(provider, openai("好。", "stop"))
    service.says = lambda q: (status, what) if "不行" in q else (200, fine)
    used: list[dict[str, Any]] = []
    monkeypatch.setattr("app.usage_billing.BillingBalanceService.record_usage", lambda _s, _id, **kw: used.append(kw) or {})
    talk, more = Talk(service, monkeypatch), model
    if provider == "xai":
        provider, more = "openai_compat", {**model, "llm_preset": "xai", "llm_search_mode": "native", "llm_enable_search": True}
        monkeypatch.setattr("app.engines.openai_compat_engine.is_xai_endpoint", lambda *_a: True)
        monkeypatch.setattr("app.model_profiles.supports_native_search", lambda *_a: True)
    some_words = status == 200 and "好呀" in json.dumps(what, ensure_ascii=False)
    on_page = ["之前", "好。", "這個不行", *(["好呀。然後"] if some_words else [])]
    with talk.start():
        talk.choose(provider, **more)
        with talk.client.websocket_connect("/ws/monitor") as ws:
            page = Line(ws)
            page.send("text", text="之前")
            page.until("chat_message:好。")
            used.clear()
            before = len(service.asked)
            page.send("text", text="這個不行")
            seen = read(page, lambda ev: ev["type"] == "status" and ev["state"] == "idle")
            assert [ev["message"] for ev in seen if ev["type"] == "error"] == [CUT if some_words else NOT_ALLOWED]
            assert len(service.asked) == before + 1  # asking again would change nothing
            assert talk.wait(len(on_page)) == on_page
            assert service.asked[-1][-1].startswith("這個不行") and len(used) == (1 if some_words or status == 200 else 0)
            page.send("text", text="別的話")
            assert talk.wait(len(on_page) + 2) == [*on_page, "別的話", "好。"]
        assert without_time(service.asked[-1]) == ["之前", "好。", "別的話"]
        kept = next(m for m in talk.client.get("/api/model-profiles").json()["model_profiles"] if m["name"] == "m")
        assert kept.get("llm_supports_temperature") is not False
    with talk.start():  # it is known after the next start as well
        with talk.client.websocket_connect("/ws/monitor") as ws:
            Line(ws).send("text", text="後來")
            assert talk.wait(len(on_page) + 4)[-2:] == ["後來", "好。"]
    assert without_time(service.asked[-1]) == ["之前", "好。", "別的話", "好。", "後來"]


def test_it_is_written_down_at_once(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    service.says = lambda q: (400, error("Content Exists Risk")) if "不行" in q else (200, openai("好。", "stop"))
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose()
        assert talk.client.post("/api/send-text", json={"text": "這個不行"}).json()["ok"] is False
    with talk.start():
        assert talk.client.post("/api/send-text", json={"text": "別的話"}).json()["ok"] is True
    assert without_time(service.asked[-1]) == ["別的話"]


@pytest.mark.parametrize("asked", ["page", "aloud", "http"])
@pytest.mark.parametrize("ends", ["the next question", "speaking"])
def test_it_is_known_before_it_is_spoken(talk: Talk, asked: str, ends: str) -> None:
    talk.service.says = lambda _q: (200, openai("好呀。然後", "content_filter") if len(talk.service.asked) == 1 else openai("好。", "stop"))
    talk.speaking = 30.0  # longer than `read` waits
    with talk.client.websocket_connect("/ws/monitor") as page, talk.client.websocket_connect("/ws/watch") as watch:
        page, watch = Line(page), Line(watch)
        question = talk.ask(asked, watch if asked == "aloud" else page)
        until_shown(page, "好呀。然後")
        assert read(page, lambda ev: ev["type"] == "error")[-1]["message"] == CUT
        talk.speaking = 0.0
        if ends == "speaking":
            page.send("audio_start", sample_rate=16000)
            page.send("interrupt")
        page.send("text", text="別的話")
        assert talk.wait(4) == [question, "好呀。然後", "別的話", "好。"]
    assert [m["refused"] for m in talk.kept()] == [True, True, False, False]
    assert without_time(talk.service.asked[-1]) == ["別的話"]


@pytest.mark.parametrize("asked", ["page", "http"])
@pytest.mark.parametrize("begins", ["before it is refused", "while it is spoken"])
def test_no_memory_is_made_of_it_while_the_answer_is_spoken(talk: Talk, monkeypatch: pytest.MonkeyPatch, asked: str, begins: str) -> None:
    """What there is of the answer can be spoken for longer than it takes to make memories."""
    reads, known, sent = threading.Event(), threading.Event(), []

    async def model(_self: Any, prompt: str, *_a: Any, **_kw: Any) -> str:
        sent.append("這個不行" in prompt)
        reads.set()
        await asyncio.to_thread(known.wait, 5)
        return json.dumps([{"content": "主人說了一件事", "importance": 4}]) if sent[-1] else "[]"

    monkeypatch.setattr("app.memory_store.MemoryExtractor._call_openai_compat_json", model)
    cut = [{"choices": [{"delta": {"content": "好呀。然後"}}]}, "wait", *openai("", "content_filter")]
    talk.service.says = lambda q: (200, cut if "不行" in q else openai("好。", "stop"))
    makes = threading.Thread(target=lambda: talk.client.post("/api/memories/extract-now", json={}))
    with talk.client.websocket_connect("/ws/monitor") as ws:
        page = Line(ws)
        page.send("text", text="之前")
        assert talk.wait(2) == ["之前", "好。"]
        talk.speaking = 30.0  # longer than `read` waits
        talk.ask(asked, page, "這個不行")
        assert talk.wait(3)[-1] == "這個不行"
        if begins == "before it is refused":
            makes.start()
            assert reads.wait(5)
        talk.service.go_on.set()
        read(page, lambda ev: ev["type"] == "error" and ev["message"] == CUT)
        if begins == "while it is spoken":
            makes.start()
        known.set()
        makes.join(6)
        made = talk.client.get("/api/memories").json()["memories"]
        talk.speaking = 0.0
        page.send("text", text="別的話")  # it also ends the speaking, or what fails below would wait for that
        assert talk.wait(6) == ["之前", "好。", "這個不行", "好呀。然後", "別的話", "好。"]
    assert sent == [begins == "before it is refused"] and made == []
    assert [m["refused"] for m in talk.kept()] == [False, False, True, True, False, False]


@pytest.mark.parametrize("ends", ["the next question", "stop", "speaking", "the line is lost"])
@pytest.mark.parametrize("then", ["page", "aloud", "http"])
def test_a_question_that_is_ended_before_it_is_refused(talk: Talk, ends: str, then: str) -> None:
    """Nobody hears of that refusal. The next question is refused because of it, and then both are left out."""
    begun = threading.Event()

    def says(_q: str) -> tuple[int, Any]:
        if not any("不行" in t for t in talk.service.asked[-1]):
            return 200, openai("好。", "stop")
        if len(talk.service.asked) == 2:
            begun.set()
            talk.service.go_on.wait(5)
        return 400, error("Content Exists Risk")

    talk.service.says = says
    with talk.client.websocket_connect("/ws/monitor") as page:
        page = Line(page)
        page.send("text", text="之前")
        page.until("chat_message:好。")
        with talk.client.websocket_connect("/ws/watch") as other, talk.client.websocket_connect("/ws/watch") as watch:
            other, watch = Line(other), Line(watch)
            watch.send("text", text="這個不行")
            assert begun.wait(5)
            if ends == "stop":
                watch.send("interrupt")
            elif ends == "speaking":
                watch.send("audio_start", sample_rate=16000)
                watch.send("interrupt")
            elif ends == "the line is lost":
                watch.ws.close()
            if ends != "the next question":
                assert talk.wait(3) == ["之前", "好。", "這個不行"]
            talk.ask(then, other if then == "aloud" else page)
            for _ in range(200):  # by then the first one is over
                if len(talk.service.asked) > 2:
                    break
                time.sleep(0.02)
            talk.service.go_on.set()
            read(page, lambda ev: ev["type"] == "error" and ev["message"] == NOT_ALLOWED)
            page.until("status:idle")
        assert talk.client.post("/api/send-text", json={"text": "第二題"}).json()["ok"] is True
    assert without_time(talk.service.asked[-1]) == ["之前", "好。", "第二題"]
    assert [m["refused"] for m in talk.kept()] == [False, False, True, True, False, False]


SEARCHES: dict[str, list[Any]] = {
    "openai_compat": [{"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "web_search", "arguments": '{"query": "新聞"}'}}]}, "finish_reason": "tool_calls"}]}, "[DONE]"],
    "anthropic": [
        {"type": "message_start", "message": {}}, {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "t1", "name": "web_search", "input": {}}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"query": "新聞"}'}}, {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}}, {"type": "message_stop"},
    ],
}  # fmt: skip
AFTER_IT: dict[str, tuple[str, tuple[int, Any]]] = {
    "as an error": ("openai_compat", (400, error("Content Exists Risk"))),
    "after some words": ("openai_compat", (200, openai("好呀。然後", "content_filter"))),
    "Claude": ("anthropic", (200, anthropic("好呀。然後", "refusal"))),
    "Claude, as an error": ("anthropic", (400, error("Output blocked by content filtering policy"))),
    "oMLX": ("omlx", (200, openai("好呀。然後", "content_filter"))),
    "oMLX, as an error": ("omlx", (400, error("Content Exists Risk"))),
}


@pytest.mark.parametrize("how", ["http", "aloud"])  # what was said aloud is written down only when it was understood
@pytest.mark.parametrize("name", [*AFTER_IT, "Gemini", "Gemini, as an error"])
def test_what_a_tool_found_is_not_the_fault_of_the_question(service: Service, monkeypatch: pytest.MonkeyPatch, name: str, how: str) -> None:
    """The service had taken the question. What was found is not sent again anyway."""

    found = {"ok": True, "count": 1, "results": [{"title": "這一則不行"}], "formatted": "這一則不行"}
    monkeypatch.setattr("app.web_search.WebSearch.search", lambda *_a, **_kw: asyncio.sleep(0, found))
    used: list[dict[str, Any]] = []
    monkeypatch.setattr("app.usage_billing.BillingBalanceService.record_usage", lambda _s, _id, **kw: used.append(kw) or {})
    talk = Talk(service, monkeypatch)
    if name.startswith("Gemini"):
        provider, asked = "gemini", gemini(monkeypatch, lambda sent: ("好。", "") if len(asked) > 2 else ("", "tool") if len(asked) == 1 else ("好呀。然後", "error: safety") if name == "Gemini" else ("", "400: safety"))
        some_words = name == "Gemini"
    else:
        provider, refused = AFTER_IT[name]
        fine = (200, anthropic("好。", "end_turn") if provider == "anthropic" else openai("好。", "stop"))
        asked, some_words = service.asked, refused[0] == 200
        service.says = lambda _q: fine if len(asked) > 2 else (200, SEARCHES["anthropic" if provider == "anthropic" else "openai_compat"]) if len(asked) == 1 else refused
    with talk.start():
        talk.choose(provider, llm_enable_search=True, llm_search_mode="searxng", llm_searxng_base_url="http://10.0.0.5:8080")
        talk.client.post("/api/config", json={"searxng_base_url": "http://10.0.0.5:8080"})
        if how == "aloud":
            question = "說的話"
            with talk.client.websocket_connect("/ws/watch") as ws:
                watch = Line(ws)
                watch.speak()
                watch.until("status:idle")
        else:
            question = "有什麼新聞"
            first = talk.client.post("/api/send-text", json={"text": question}).json()
            assert first == ({"ok": True, "reply": "好呀。然後"} | {k: first[k] for k in first if k not in ("ok", "reply")} if some_words else {"ok": False, "error": NOT_ALLOWED})
        assert len(asked) == 2
        assert len(used) == 1  # the model was used before that
        assert talk.client.post("/api/send-text", json={"text": "那體育呢"}).json()["ok"] is True
        kept = talk.kept()
    assert [q for q in (question, "好呀。然後", "不行", "那體育呢") if q in "".join(asked[-1])] == [question, "那體育呢"]
    assert [(m["text"], m["refused"]) for m in kept] == [(question, False), *([("好呀。然後", True)] if some_words else []), ("那體育呢", False), ("好。", False)]


@pytest.mark.parametrize("words", [True, False])
@pytest.mark.parametrize("starts_again", [True, False])
def test_what_was_asked_since_the_last_answer_goes_with_a_refused_question(words: bool, starts_again: bool) -> None:
    """Any of it can be the reason. So can a question that was taken, when something a tool had found for it was refused."""

    async def run() -> list[tuple[str, bool]]:
        hub = SessionHub(initial_profile_id="qianwen")
        for who, text in (("user", "之前"), ("assistant", "好。"), ("user", "沒有人回答"), ("user", "有什麼新聞")):
            await hub.add_message(who, text)
        if words:
            await hub.add_message("assistant", "好呀。然後", refused=True)
        assert [m["refused"] for m in hub.get_history("qianwen")] == [False] * 4 + [True] * words
        hub = SessionHub(initial_profile_id="qianwen") if starts_again else hub
        await hub.add_message("user", "這個不行", refused=True)
        assert hub.get_history("qianwen") == SessionHub(initial_profile_id="qianwen").get_history("qianwen")
        return [(m["text"], m["refused"]) for m in hub.get_history("qianwen")]

    some = [("好呀。然後", True)] if words else []
    assert asyncio.run(run()) == [("之前", False), ("好。", False), ("沒有人回答", True), ("有什麼新聞", True), *some, ("這個不行", True)]


@pytest.mark.parametrize("ends, why", [("content_filter", CUT), ("length", TOO_LONG_TO_FINISH)])
@pytest.mark.parametrize("asked", ["watch", "aloud"])
def test_the_watch_shows_what_there_is_of_an_answer_and_the_page_says_why(talk: Talk, asked: str, ends: str, why: str) -> None:
    """The message would take the place of her words there."""
    talk.service.says = lambda _q: (200, openai("好呀。然後", ends))
    with talk.client.websocket_connect("/ws/monitor") as page, talk.client.websocket_connect("/ws/watch") as watch:
        page, watch = Line(page), Line(watch)
        talk.ask(asked, watch)
        seen = [read(line, lambda ev: ev["type"] == "status" and ev["state"] == "idle") for line in (watch, page)]
    assert [[ev["message"] for ev in evs if ev["type"] == "error"] for evs in seen] == [[], [why]]
    assert [ev["text"] for ev in seen[0] if ev["type"] == "audio_cue"] == ["好呀。" if ends == "length" else "好呀。然後"]


def wants_a_tool(provider: str, ends: str) -> list[Any]:
    """The tool is asked for as a whole, and only then comes how it ends."""
    if provider == "anthropic":
        return [*SEARCHES[provider][:-2], *anthropic("", ends)[1:]]
    if provider == "xai":
        call = {"type": "function_call", "call_id": "f1", "name": "web_search", "arguments": '{"query": "新聞"}'}
        return [{"type": "response.output_item.done", "item": call}, *responses("", ends)[1:]]
    return [{"choices": [{"delta": SEARCHES["openai_compat"][0]["choices"][0]["delta"]}]}, *openai("", ends)[1:]]


@pytest.mark.parametrize("provider, ends", [("openai_compat", "content_filter"), ("omlx", "content_filter"), ("xai", "content_filter"), ("anthropic", "refusal"), ("gemini", "tool, error: safety")])
def test_no_tool_is_run_for_an_answer_that_was_refused(service: Service, monkeypatch: pytest.MonkeyPatch, provider: str, ends: str) -> None:
    """It would do what nobody may see, and the answer to what it found would hide that the question was refused."""
    ran: list[Any] = []

    async def call_tool(_self: Any, name: str, what: Any, **_kw: Any) -> tuple[str, str]:
        ran.append((name, what))
        return "工具", "找到了"

    tool = ResolvedMcpTool(full_name="web_search", server_id="s", server_name="工具", server_badge="", original_name="web_search", description="", input_schema={"type": "object"}, read_only=False, est_tokens=1)
    monkeypatch.setattr("app.mcp_manager.McpManager.get_tools_for_profile", lambda *_a, **_kw: [tool])
    monkeypatch.setattr("app.mcp_manager.McpManager.call_tool", call_tool)
    fine = {"anthropic": anthropic("好。", "end_turn"), "xai": responses("好。", "completed")}.get(provider, openai("好。", "stop"))
    service.says = lambda _q: (200, wants_a_tool(provider, ends) if len(service.asked) == 1 else fine)
    asked, more = service.asked, {}
    if provider == "gemini":
        asked = gemini(monkeypatch, lambda _sent: ("", ends) if len(asked) == 1 else ("好。", ""))
    elif provider == "xai":
        more = {"llm_preset": "xai", "llm_search_mode": "native", "llm_enable_search": True}
        monkeypatch.setattr("app.engines.openai_compat_engine.is_xai_endpoint", lambda *_a: True)
        monkeypatch.setattr("app.model_profiles.supports_native_search", lambda *_a: True)
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose("openai_compat" if provider == "xai" else provider, **more)
        assert talk.client.post("/api/send-text", json={"text": "這個不行"}).json() == {"ok": False, "error": NOT_ALLOWED}
        assert ran == [] and len(asked) == 1
        assert talk.client.post("/api/send-text", json={"text": "別的話"}).json()["ok"] is True
        assert [(m["text"], m["refused"]) for m in talk.kept()] == [("這個不行", True), ("別的話", False), ("好。", False)]
    assert without_time(asked[-1]) == ["別的話"]


@pytest.mark.parametrize("before, used_one", [("", False), ("<think>嗯</think>", True), ("好的，我先查一下今天的新聞。請等我一下", False), ("好的，我先查一下今天的新聞。請等我一下", True)])  # or it was another call before that
@pytest.mark.parametrize("provider, fine, ends", [
    ("openai_compat", "tool_calls", "length"), ("openai_compat", "tool_calls", "model_length"), ("omlx", "tool_calls", "length"), ("xai", "completed", "max_output_tokens"),
    ("anthropic", "tool_use", "max_tokens"), ("anthropic", "tool_use", "model_context_window_exceeded"), ("gemini", "tool", "tool, incomplete"),
])  # fmt: skip
def test_no_tool_is_run_when_there_was_no_room_for_all_of_its_call(service: Service, monkeypatch: pytest.MonkeyPatch, provider: str, fine: str, ends: str, used_one: bool, before: str) -> None:
    """What was asked of it can be incomplete, even when it can be read. What came before it is whole."""
    ran: list[str] = []

    async def call_tool(_self: Any, name: str, _what: Any, **_kw: Any) -> tuple[str, str]:
        ran.append(name)
        return "工具", "找到了"

    tool = ResolvedMcpTool(full_name="web_search", server_id="s", server_name="工具", server_badge="", original_name="web_search", description="", input_schema={"type": "object"}, read_only=False, est_tokens=1)
    monkeypatch.setattr("app.mcp_manager.McpManager.get_tools_for_profile", lambda *_a, **_kw: [tool])
    monkeypatch.setattr("app.mcp_manager.McpManager.call_tool", call_tool)
    kind, last = {"anthropic": (anthropic, "end_turn"), "xai": (responses, "completed")}.get(provider, (openai, "stop"))
    at = int(used_one)
    asked, more = service.asked, {}

    def says(_q: Any) -> tuple[int, Any]:
        if len(asked) > at + 1:
            return 200, kind("好。", last)
        words = kind(before, last)
        return 200, [*(words[1:-2] if provider == "anthropic" else words[:1]), *wants_a_tool(provider, fine if len(asked) <= at else ends)]

    service.says = says
    if provider == "gemini":
        before = before.rpartition("</think>")[2]
        asked = gemini(monkeypatch, lambda _sent: ("好。", "") if len(asked) > at + 1 else (before, fine if len(asked) <= at else ends))
    elif provider == "xai":
        more = {"llm_preset": "xai", "llm_search_mode": "native", "llm_enable_search": True}
        monkeypatch.setattr("app.engines.openai_compat_engine.is_xai_endpoint", lambda *_a: True)
        monkeypatch.setattr("app.model_profiles.supports_native_search", lambda *_a: True)
    talk = Talk(service, monkeypatch)
    said = before.rpartition("</think>")[2]
    why = TOOL_NOT_RUN if said else TOO_LONG_TO_FINISH if ends.startswith("model") else TOO_LONG
    with talk.start():
        talk.choose("openai_compat" if provider == "xai" else provider, **more)
        with talk.client.websocket_connect("/ws/monitor") as page, talk.client.websocket_connect("/ws/watch") as watch:
            page, watch = Line(page), Line(watch)
            watch.send("text", text="有什麼新聞")
            seen = [read(line, lambda ev: ev["type"] == "status" and ev["state"] == "idle") for line in (watch, page)]
        assert ran == ["web_search"] * at and len(asked) == at + 1
        assert [[ev["message"] for ev in evs if ev["type"] == "error"] for evs in seen] == [[why], [why]]
        heard = "".join(ev["text"] for ev in seen[0] if ev["type"] == "audio_cue")
        assert heard.endswith(said) if used_one else heard == said
        assert used_one or "clear_audio" not in [ev["type"] for ev in seen[0]], "it began again from the first sentence"
        kinds = [ev["type"] for ev in seen[0]]
        assert not said or kinds.index("error") < kinds.index("audio_end")  # whoever interrupts her knows it too
        assert [ev["text"] for ev in seen[1] if ev["type"] == "subtitle" and ev["final"]] == [said]
        assert talk.said() == ["有什麼新聞", *([said] if said else [])]
        assert talk.client.post("/api/send-text", json={"text": "那體育呢"}).json()["reply"] == "好。"
    assert ("我先查一下" in "".join(asked[-1])) is bool(said) and "有什麼新聞" in "".join(asked[-1])


@pytest.mark.parametrize("then, mode", [("", "zh"), ("<think>嗯</think>", "ja"), ("nothing", "zh")])
@pytest.mark.parametrize("provider, uses, ends", [("openai_compat", "tool_calls", "length"), ("openai_compat", "tool_calls", "model_length"), ("omlx", "tool_calls", "length"), ("anthropic", "tool_use", "max_tokens"), ("anthropic", "tool_use", "model_context_window_exceeded")])
def test_when_only_half_a_sentence_follows_a_tool_what_was_said_before_it_is_the_answer(service: Service, monkeypatch: pytest.MonkeyPatch, provider: str, uses: str, ends: str, then: str, mode: str) -> None:
    """Without an answer nobody could see that it was done, and the next question would have it done again."""
    ran: list[str] = []

    async def call_tool(_self: Any, name: str, _what: Any, **_kw: Any) -> tuple[str, str]:
        ran.append(name)
        return "日曆", "已新增"

    tool = ResolvedMcpTool(full_name="web_search", server_id="s", server_name="日曆", server_badge="", original_name="web_search", description="", input_schema={"type": "object"}, read_only=False, est_tokens=1)
    monkeypatch.setattr("app.mcp_manager.McpManager.get_tools_for_profile", lambda *_a, **_kw: [tool])
    monkeypatch.setattr("app.mcp_manager.McpManager.call_tool", call_tool)
    kind, last = (anthropic, "end_turn") if provider == "anthropic" else (openai, "stop")
    before, half = ("好的，我幫你記下明天十點看牙醫。", "明天早上八點") if mode == "zh" else ("はい、メモしますね。||好的，我幫你記下。\n", "明日の朝は")
    then, half = ("", "") if then == "nothing" else (then, half)
    words = kind(before, last)
    first = [*(words[1:-2] if provider == "anthropic" else words[:1]), *wants_a_tool(provider, uses)]
    service.says = lambda _q: (200, first if len(service.asked) == 1 else kind(then + half, ends) if len(service.asked) == 2 else kind("好。", last))
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose(provider)
        talk.client.post("/api/profiles/qianwen", json={"language_mode": mode})
        talk.client.post("/api/config", json={"subtitle_language": "ui"})
        with talk.client.websocket_connect("/ws/monitor") as page, talk.client.websocket_connect("/ws/watch") as watch:
            page, watch = Line(page), Line(watch)
            watch.send("text", text="幫我記下來")
            seen = [read(line, lambda ev: ev["type"] == "status" and ev["state"] == "idle") for line in (watch, page)]
        assert ran == ["web_search"]
        assert [[ev["message"] for ev in evs if ev["type"] == "error"] for evs in seen] == [[TOO_LONG_TO_FINISH]] * 2  # or it waits for more
        assert talk.said()[-1].startswith(before.partition("||")[0]) and (not half or half not in talk.said()[-1])


@pytest.mark.parametrize("then", ["", "[shy]"])
@pytest.mark.parametrize("provider, ends", [("openai_compat", "tool_calls"), ("omlx", "tool_calls"), ("xai", "completed"), ("anthropic", "tool_use"), ("gemini", "tool")])
def test_when_nothing_follows_a_tool_what_was_said_before_it_is_the_answer(service: Service, monkeypatch: pytest.MonkeyPatch, provider: str, ends: str, then: str) -> None:
    """It was called no answer, and whoever asked again had the same written down twice."""
    ran: list[str] = []

    async def call_tool(_self: Any, name: str, _what: Any, **_kw: Any) -> tuple[str, str]:
        ran.append(name)
        return "日曆", "已新增"

    tool = ResolvedMcpTool(full_name="web_search", server_id="s", server_name="日曆", server_badge="", original_name="web_search", description="", input_schema={"type": "object"}, read_only=False, est_tokens=1)
    monkeypatch.setattr("app.mcp_manager.McpManager.get_tools_for_profile", lambda *_a, **_kw: [tool])
    monkeypatch.setattr("app.mcp_manager.McpManager.call_tool", call_tool)
    said = "好的，我幫你記下明天十點看牙醫。"
    kind = {"anthropic": anthropic, "xai": responses}.get(provider, openai)
    last = {"anthropic": "end_turn", "xai": "completed"}.get(provider, "stop")
    words = kind("[happy]" + said, last)[1 if provider == "anthropic" else 0]
    service.says = lambda _q: (200, [words, *wants_a_tool(provider, ends)] if len(service.asked) == 1 else kind(then if len(service.asked) == 2 else "好。", last))
    asked, more = service.asked, {}
    if provider == "gemini":
        asked = gemini(monkeypatch, lambda _sent: ("[happy]" + said, ends) if len(asked) == 1 else (then if len(asked) == 2 else "好。", ""))
    elif provider == "xai":
        more = {"llm_preset": "xai", "llm_search_mode": "native", "llm_enable_search": True}
        monkeypatch.setattr("app.engines.openai_compat_engine.is_xai_endpoint", lambda *_a: True)
        monkeypatch.setattr("app.model_profiles.supports_native_search", lambda *_a: True)
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose("openai_compat" if provider == "xai" else provider, **more)
        with talk.client.websocket_connect("/ws/watch") as ws:
            watch = Line(ws)
            watch.send("text", text="明天十點看牙醫，幫我記下來")
            seen = read(watch, lambda ev: ev["type"] == "status" and ev["state"] == "idle")
        assert ran == ["web_search"] and len(asked) == 2
        assert not [ev for ev in seen if ev["type"] == "error"]
        assert "".join(ev["text"] for ev in seen if ev["type"] == "audio_cue").endswith(said) and seen[-2]["type"] == "audio_end"
        assert [(m["text"], m.get("emotion")) for m in talk.kept()][1:] == [(said, "shy" if then else "happy")]
        assert talk.client.post("/api/send-text", json={"text": "謝謝"}).json()["reply"] == "好。"
    assert without_time(asked[-1]) == ["明天十點看牙醫，幫我記下來", said, "謝謝"]


@pytest.mark.parametrize("status, what", [(401, error("no", code="invalid_api_key")), (429, error("no", code="insufficient_quota")), (500, error("something broke"))])
def test_another_error_does_not_say_that_a_question_is_allowed(talk: Talk, monkeypatch: pytest.MonkeyPatch, status: int, what: Any) -> None:
    """Nobody had looked at it. If it was sent again with every question from now on, all of them would be refused."""
    monkeypatch.setattr("app.engines.openai_compat_engine.TRANSIENT_OVERLOAD_BACKOFFS", ())
    talk.service.says = lambda _q: (status, what) if len(talk.service.asked) == 1 else (400, error("Content Exists Risk")) if any("不行" in t for t in talk.service.asked[-1]) else (200, openai("好。", "stop"))
    assert [talk.client.post("/api/send-text", json={"text": t}).json()["ok"] for t in ("這個不行", "第二題", "第三題", "第四題")] == [False, False, True, True]
    assert without_time(talk.service.asked[-1]) == ["第三題", "好。", "第四題"]


@pytest.mark.parametrize("ends", ["400: jailbreak", "error: safety", "error: recitation", "400: spii", "error: content_blocked"])
def test_gemini_does_not_get_it_again_either(service: Service, monkeypatch: pytest.MonkeyPatch, ends: str) -> None:
    asked = gemini(monkeypatch, lambda sent: ("", ends) if any("不行" in t for t in sent) else ("好。", ""))
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose("gemini")
        assert talk.client.post("/api/send-text", json={"text": "這個不行"}).json() == {"ok": False, "error": NOT_ALLOWED}
        assert talk.client.post("/api/send-text", json={"text": "別的話"}).json()["ok"] is True
    assert without_time(asked[-1]) == ["別的話"]


@pytest.mark.parametrize("asked", ["aloud", "http"])
def test_it_does_not_matter_how_the_question_came(talk: Talk, asked: str) -> None:
    talk.service.says = lambda q: (200, openai("", "content_filter") if len(talk.service.asked) == 1 else openai("好。", "stop"))
    if asked == "http":
        assert talk.client.post("/api/send-text", json={"text": "說的話"}).json() == {"ok": False, "error": NOT_ALLOWED}
    else:
        with talk.client.websocket_connect("/ws/watch") as ws:
            watch = Line(ws)
            watch.speak()
            watch.until("status:idle")
            talk.wait(1)
    assert talk.said() == ["說的話"]
    assert talk.client.post("/api/send-text", json={"text": "別的話"}).json()["ok"] is True
    assert without_time(talk.service.asked[-1]) == ["別的話"]


@pytest.mark.parametrize("status, what", [
    (400, error("max_tokens is too large", code="invalid_request_error")), (400, error("Invalid prompt: messages must not be empty", code="invalid_prompt")),
    (403, error("this key may not use this model", code="permission_denied")), (403, error("This model is not available in your region.", code=403)),
    (403, error("Budget limit exceeded (weekly limit). $52.00 of $50.00 used", code=403, metadata={"limit_source": "openrouter_guardrail_budget", "scope": "member"})), (429, error("the inspection is too busy", code="throttling.data_inspection")),
    (500, error("something broke")), (502, error("no", code="internal_error.data_inspection")),
])  # fmt: skip
def test_any_other_error_changes_nothing(talk: Talk, monkeypatch: pytest.MonkeyPatch, status: int, what: Any) -> None:
    monkeypatch.setattr("app.engines.openai_compat_engine.TRANSIENT_OVERLOAD_BACKOFFS", ())
    talk.service.says = lambda q: (status, what) if "這個" in q else (200, openai("好。", "stop"))
    told = talk.client.post("/api/send-text", json={"text": "這個"}).json()
    assert told["ok"] is False and "內容限制" not in told["error"]
    talk.client.post("/api/send-text", json={"text": "別的話"})
    assert without_time(talk.service.asked[-1]) == ["這個", "別的話"]


@pytest.mark.parametrize("provider", ["openai_compat", "xai", "omlx", "anthropic", "gemini"])
@pytest.mark.parametrize("status, says", [(502, "對話模型暫時無法使用（502）"), (503, "對話模型暫時無法使用（503）"), (529, "對話模型暫時無法使用（529）"), (429, "對話模型已達用量上限或請求過於頻繁（429）")])
def test_a_busy_service_is_explained_after_the_last_try(service: Service, monkeypatch: pytest.MonkeyPatch, provider: str, status: int, says: str) -> None:
    """It may answer with a page of its own, and the words that explain it can stand far behind."""
    monkeypatch.setattr("app.engines.openai_compat_engine.TRANSIENT_OVERLOAD_BACKOFFS", (0, 0))
    page = "<html><head><title>502 Bad Gateway</title></head></html>"
    service.says = lambda _q: (status, page if status == 502 else error("it says why" + " x" * 150, code="1305"))
    asked, more = service.asked, {}
    if provider == "gemini":
        asked = gemini(monkeypatch, lambda _sent: ("", f"{status}: unavailable"))
    elif provider == "xai":
        more = {"llm_preset": "xai", "llm_search_mode": "native", "llm_enable_search": True}
        monkeypatch.setattr("app.engines.openai_compat_engine.is_xai_endpoint", lambda *_a: True)
        monkeypatch.setattr("app.model_profiles.supports_native_search", lambda *_a: True)
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose("openai_compat" if provider == "xai" else provider, **more)
        told = talk.client.post("/api/send-text", json={"text": "第一題"}).json()["error"]
        assert talk.said() == ["第一題"]
    explained = "" if status in (502, 503, 529) or provider == "omlx" else "：it says why"  # oMLX: its answer is not read then
    assert told.startswith(says + explained) and not any(mark in told for mark in "{<") and len(told) < 200
    assert len(asked) == (3 if provider in ("openai_compat", "xai") else 1)


@pytest.mark.parametrize("code, left", [("1113", False), (1308, False), ("1309", False), ("1310", False), ("1302", True), ("1303", True), ("1305", True)])
def test_a_used_up_quota_is_not_asked_for_again(talk: Talk, monkeypatch: pytest.MonkeyPatch, code: str | int, left: bool) -> None:
    """The codes of Z.ai. When it is only busy, another try can help."""
    monkeypatch.setattr("app.engines.openai_compat_engine.TRANSIENT_OVERLOAD_BACKOFFS", (0, 0))
    what = {"request_id": "20270101111300"} | error("Your limit will reset at 18:00" + " x" * 150, code=code)  # the first one is no code
    talk.service.says = lambda _q: (429, what)
    told = talk.client.post("/api/send-text", json={"text": "第一題"}).json()["error"]
    assert told.startswith(("對話模型已達用量上限或請求過於頻繁（429）" if left else "對話模型的額度已用完或方案已到期（429）") + "：Your limit will reset at 18:00")
    assert len(talk.service.asked) == (3 if left else 1)
    assert format_service_error(error_in_stream(what)) == told


@pytest.mark.parametrize("provider", ["openai_compat", "xai", "omlx", "anthropic", "gemini"])
@pytest.mark.parametrize("status, how", [(429, {"code": "rate_limit_exceeded", "type": "requests"}), (429, {"code": "RESOURCE_EXHAUSTED"}), (529, {"type": "overloaded_error"}), (400, {"code": "context_length_exceeded"})])
def test_an_error_in_the_middle_is_explained_like_any_other(service: Service, monkeypatch: pytest.MonkeyPatch, provider: str, status: int, how: dict[str, str]) -> None:
    what, more = error("it says why", **how), {}
    service.says = lambda _q: (200, [what | {"type": "error"}])
    if provider == "gemini":
        gemini(monkeypatch, lambda _sent: ("", f"error: {next(iter(how.values()))}"))
    elif provider == "xai":
        service.says = lambda _q: (200, [{"type": "response.failed", "response": what}])
        more = {"llm_preset": "xai", "llm_search_mode": "native", "llm_enable_search": True}
        monkeypatch.setattr("app.engines.openai_compat_engine.is_xai_endpoint", lambda *_a: True)
        monkeypatch.setattr("app.model_profiles.supports_native_search", lambda *_a: True)
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose("openai_compat" if provider == "xai" else provider, **more)
        told = talk.client.post("/api/send-text", json={"text": "第一題"}).json()["error"]
    assert told == format_service_error(LLMHTTPError(status, json.dumps(what))) and ("it says why" in told) is (status != 529)
    assert provider == "gemini" or len(service.asked) == 1  # as before, it is not asked again once it has begun


@pytest.mark.parametrize("error, status", [
    ({"type": "rate_limit_error"}, 429), ({"status": "RESOURCE_EXHAUSTED", "code": 8}, 429), ({"code": "insufficient_quota"}, 429), ({"code": None, "type": "insufficient_quota"}, 429),
    ({"code": "503"}, 503), ({"code": "server_error", "status": 429}, 429), ({"status": "UNAVAILABLE"}, 503), ({"type": "server_error"}, 500), ({"code": "1234"}, 0), ("something broke", 0),
    ({"code": "too_many_requests"}, 429), ({"code": "service_unavailable"}, 503), ({"type": "timeout_error"}, 504), ({"type": "invalid_request_error"}, 400),
    ({"type": "authentication_error"}, 401), ({"type": "billing_error"}, 402), ({"type": "permission_error"}, 403), ({"type": "request_too_large"}, 413),
])  # fmt: skip
def test_the_words_for_a_status(error: Any, status: int) -> None:
    assert error_in_stream({"error": error}).status_code == status


@pytest.mark.parametrize("provider", ["openai_compat", "xai", "omlx", "anthropic"])
@pytest.mark.parametrize("what, says", [({"message": "Your plan is on hold", "type": "a_new_one"}, "對話模型回應錯誤：Your plan is on hold"), ({"type": "a_new_one"}, "對話模型回應錯誤：a_new_one"), ({"message": "Invalid API key provided"}, "對話模型驗證失敗"), ({}, "模型的回答中斷，請再試一次")])
def test_an_error_that_nothing_is_known_about(service: Service, monkeypatch: pytest.MonkeyPatch, provider: str, what: dict[str, str], says: str) -> None:
    more = {}
    service.says = lambda _q: (200, [{"type": "error", "error": what}])
    if provider == "xai":
        service.says = lambda _q: (200, [{"type": "response.failed", "response": {"error": what}}])
        more = {"llm_preset": "xai", "llm_search_mode": "native", "llm_enable_search": True}
        monkeypatch.setattr("app.engines.openai_compat_engine.is_xai_endpoint", lambda *_a: True)
        monkeypatch.setattr("app.model_profiles.supports_native_search", lambda *_a: True)
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose("openai_compat" if provider == "xai" else provider, **more)
        assert talk.client.post("/api/send-text", json={"text": "第一題"}).json()["error"] == says


LEFT = {"code": "1113", "message": "余额不足或无可用资源包,请充值。"}


@pytest.mark.parametrize("what, used_up", [
    (LEFT, True), ([{"error": LEFT}], True), ({"error": {"code": 429, "message": "Provider returned error", "metadata": {"raw": json.dumps({"error": LEFT})}}}, True),
    ({"error": {"code": "429", "message": f"litellm.RateLimitError: ZaiException - {{'code': '1113', 'message': '{LEFT['message']}'}}"}}, True), ({"error": "code 1113: 余额不足"}, True),
    ({"error": {"code": 429, "message": "Busy. Request 1113 of model-1308"}}, False), ({"error": {"code": 429, "message": "Busy", "metadata": {"raw": "upstream 1305"}}}, False), ([], False), ("1113", False),
])  # fmt: skip
def test_a_used_up_quota_behind_another_service(what: Any, used_up: bool) -> None:
    assert nothing_left(json.dumps(what)) is used_up


@pytest.mark.parametrize("searches", [[False], [True], [False, True]])
@pytest.mark.parametrize("answer, ends", [("", "end_turn"), ("", "max_tokens"), ("我記得是三點。", "end_turn")])
def test_claude_when_its_search_fails(service: Service, monkeypatch: pytest.MonkeyPatch, answer: str, ends: str, searches: list[bool]) -> None:
    """Without an answer it is not because of all the thinking about it. With one there is nothing to say."""
    found = searches[-1]
    results = [[{"type": "web_search_result", "title": "t", "url": "https://example.com"}] if ok else {"type": "web_search_tool_result_error", "error_code": "too_many_requests"} for ok in searches]
    search = [block for result in results for block in ({"type": "server_tool_use", "name": "web_search"}, {"type": "web_search_tool_result", "content": result})]
    service.says = lambda _q: (200, [{"type": "content_block_start", "index": i, "content_block": b} for i, b in enumerate(search)] + anthropic("<think>嗯</think>" + answer, ends))
    talk = Talk(service, monkeypatch)
    with talk.start():
        talk.choose("anthropic", llm_search_mode="native", llm_enable_search=True)
        told = talk.client.post("/api/send-text", json={"text": "第一題"}).json()
    if answer:
        assert told["ok"] and told["reply"] == answer and "error" not in told
    else:
        assert told["error"] == (ONLY_THOUGHT if found else TOO_LONG if ends == "max_tokens" else EMPTY)


@pytest.mark.parametrize("key", ["ours/with.no-known:form", "hunter2"])
@pytest.mark.parametrize("provider", ["openai_compat", "omlx", "anthropic", "gemini"])
@pytest.mark.parametrize("status", [400, 429, 529])
def test_what_a_service_repeats_is_not_shown(service: Service, monkeypatch: pytest.MonkeyPatch, status: int, provider: str, key: str) -> None:
    """It shows the page who pays for it, and which limit it was. It does not show the key, or where something runs."""
    monkeypatch.setattr("app.engines.openai_compat_engine.TRANSIENT_OVERLOAD_BACKOFFS", ())
    why = f"Limit 5 of m: 10.0.0.7:9900 got {{'Authorization': 'Bearer {key}'}} and 金鑰{key}，not Bearer another-1, at [2001:db8::7]:9900, localhost:9900 or http://10.0.0.7:9900/v1?key={key}"
    answer = httpx.MockTransport(lambda _sent: httpx.Response(status, json=error(why)))
    gemini(monkeypatch, lambda _sent: ("", f"{status}: unavailable"), why)  # first: Google's package makes its own kind of AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", functools.partial(httpx.AsyncClient, transport=answer))
    talk = Talk(service, monkeypatch)
    with talk.start() as client:
        talk.choose(provider, llm_api_key=key)
        mine = next(m["id"] for m in client.get("/api/model-profiles").json()["model_profiles"] if m["name"] == "m")
        told = [client.post("/api/send-text", json={"text": t}).json()["error"] for t in ("第一題", "第二題")][-1]
        tested = client.post(f"/api/model-profiles/{mine}/test").json()["error"]
        at_home = client.get("/api/ready").json()["model"]["error"]
        remembering = client.post("/api/memories/extract-now", json={"profile_id": "qianwen"}).json()["error"]
    if status == 529:
        assert told == tested == "對話模型暫時無法使用（529）"
    elif provider != "omlx":  # its answer is not read in a conversation
        assert told == tested and "Limit 5 of m: <url> got" in told
    for shown in (told, tested, at_home, remembering):
        assert shown and not any(part in shown for part in (key, "another-1", "9900")), shown


@pytest.mark.parametrize("key, said, shown", [
    ("sk-abcdefghijklmnop.and-more", "金鑰sk-abcdefghijklmnop.and-more無效", "金鑰***無效"), ("", "金鑰sk-abcdefghijklmnop無效", "金鑰***無效"),
    ("test", "testing with test", "testing with ***"), ("", "a bearer token is missing", "a bearer token is missing"),
    ("", "連線到10.0.0.7:9900/v1失敗，[2001:db8::1]:80 and my-mac.local. too", "連線到<url>失敗，<url> and <url>. too"),
    ("", "qwen3.5.1.2 takes max_tokens: 4096, not 1.5 or v1.2.3.4", "qwen3.5.1.2 takes max_tokens: 4096, not 1.5 or v1.2.3.4"),
    ("", "vLLM 1.8.5.1: try again after [15:33:41]", "vLLM 1.8.5.1: try again after [15:33:41]"),
    ("", "ask 192.168.1.7, 172.20.1.3 or 198.51.100.7:80, then host.docker.internal:8000 or router.lan/v1", "ask <url>, <url> or <url>, then <url> or <url>"),
])  # fmt: skip
def test_only_such_parts_are_taken_out(key: str, said: str, shown: str) -> None:
    before = key_in_use.set(key)
    assert sanitize_error_message(said, strip_urls=True) == shown
    key_in_use.reset(before)


def test_a_long_error_does_not_take_long() -> None:
    """Everything stood still meanwhile."""
    for part in ("-", "a-", "a.", "1.", "[", "10."):
        begun = time.perf_counter()
        sanitize_error_message(part * 60_000, strip_urls=True)
        assert time.perf_counter() - begun < 1.5, part


def test_gemini_says_why_it_was_not_reached(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "not-known-as-one.7"

    async def create(**_sent: Any) -> Any:
        raise APIConnectionError(message="All connection attempts failed", request=httpx.Request("POST", f"https://example.com/v1?key={key}")) from httpx.ConnectError("All connection attempts failed")

    def connect(**_sent: Any) -> Any:
        raise RuntimeError(f"cannot reach wss://example.com/live with {key}")

    monkeypatch.setattr("google.genai.Client", lambda **_kw: SimpleNamespace(aio=SimpleNamespace(interactions=SimpleNamespace(create=create), live=SimpleNamespace(connect=connect))))
    talk = Talk(service, monkeypatch)
    with talk.start() as client:
        talk.choose("gemini", llm_api_key=key)
        mine = next(m["id"] for m in client.get("/api/model-profiles").json()["model_profiles"] if m["name"] == "m")
        told = client.post("/api/send-text", json={"text": "第一題"}).json()["error"]
        assert told == "無法連線到對話模型" == client.post(f"/api/model-profiles/{mine}/test").json()["error"]  # no address was typed that could be wrong
        client.post(f"/api/model-profiles/{mine}", json={"voice_pipeline": "gemini_live", "gemini_live_model": "m"})
        assert client.post(f"/api/model-profiles/{mine}/test").json()["error"] == "cannot reach <url> with ***"


CODES = ["content_filter", "content_policy_violation", "refusal", "1301", "data_inspection_failed", "DataInspectionFailed", "IPInfringementSuspect", "custom_role_blocked", "CustomRoleBlocked", "faq_rule_blocked", "FaqRuleBlocked"]


@pytest.mark.parametrize("code", CODES)
@pytest.mark.parametrize("where", ["code", "type", "error_type"])
def test_the_codes_for_a_refusal(code: str, where: str) -> None:
    how = {"metadata": {"error_type": code}} if where == "error_type" else {where: code}
    assert LLMHTTPError(400, json.dumps(error("no", **how))).refused is True


@pytest.mark.parametrize("code", ["throttling.data_inspection", "internal_error.data_inspection", "13010", "invalid_prompt", "refusal_check_failed"])
def test_part_of_a_code_is_no_refusal(code: str) -> None:
    assert LLMHTTPError(400, json.dumps(error("no", code=code))).refused is False
    assert LLMHTTPError(400, json.dumps(handed_on(error("no", code=code)))).refused is False


def test_what_was_refused_still_takes_its_place(isolate_gateway_data_dir) -> None:
    """When something older is the reason, every question is refused until that has moved out of what is sent. Another model had
    answered it, so nobody can say that this is the reason."""

    async def run() -> list[str]:
        hub = SessionHub(initial_profile_id="qianwen")
        await hub.add_message("user", "真正的原因", profile_id="qianwen")
        await hub.add_message("assistant", "好。", profile_id="qianwen")
        for i in range(8):
            await hub.add_message("user", f"第{i}題", profile_id="qianwen", refused=True)
        return [m["content"] for m in hub.get_openai_messages("", max_turns=4, profile_id="qianwen")[1:]]

    assert asyncio.run(run()) == []


def test_a_summary_is_made_without_what_was_refused(isolate_gateway_data_dir) -> None:
    async def run() -> tuple[list[str], list[str]]:
        hub = SessionHub(initial_profile_id="qianwen")
        for i in range(12):
            await hub.add_message("assistant" if i % 2 == 0 else "user", f"第{i}題", profile_id="qianwen", refused=i in (1, 3))
        first, _ = hub.get_overflow_for_summary("qianwen", keep_turns=4)
        hub.set_session_summary("qianwen", "大意", summarized_up_to_id=first[-1]["id"])
        await hub.add_message("user", "第12題", profile_id="qianwen")
        return [m["text"] for m in first], [m["text"] for m in hub.get_overflow_for_summary("qianwen", keep_turns=4)[0]]

    assert asyncio.run(run()) == (["第0題", "第2題"], ["第4題"])


def test_memories_are_made_without_what_was_refused(tmp_path) -> None:
    said = [{"id": str(i), "role": "user", "text": f"這是第{i}次說話，記得這件事", "timestamp": time.time() + i, "refused": i in (1, 3)} for i in range(4)]
    asked: list[str] = []

    async def model(prompt: str, mp: Any = None) -> str:
        asked.append(prompt)
        return "[]"

    _, extractor = _build_extractor(tmp_path, said, model)
    asyncio.run(extractor.extract_recent("testbot"))
    assert len(asked) == 1 and [i for i in range(4) if f"第{i}次" in asked[0]] == [0, 2]

    # the last one that was read is refused after that: what comes before it is not read again
    said[2]["refused"] = True
    said.append({"id": "4", "role": "user", "text": "這是第4次說話，記得這件事", "timestamp": time.time() + 9})
    asyncio.run(extractor.extract_recent("testbot"))
    assert len(asked) == 2 and "第4次" in asked[1] and "第2次" not in asked[1]
    assert "第0次" not in asked[1].split("【最新對話", 1)[1]


def test_an_answer_that_comes_back_late_is_not_written_again(isolate_gateway_data_dir) -> None:
    """Whoever ends a turn waits for it one second only."""

    counted: list[str] = []

    async def run() -> list[str]:
        hub, one = SessionHub(initial_profile_id="qianwen"), SimpleNamespace(id="qianwen")
        nothing = SimpleNamespace(schedule=lambda *_a: None, maybe_schedule=lambda *_a, **_kw: None)

        async def count_talk(_one: Any, question: str) -> None:
            counted.append(question)

        ctx = SimpleNamespace(hub=hub, profile_mgr=SimpleNamespace(get=lambda _id: one), memory_extractor=nothing, context_summarizer=nothing, context_turns_for=lambda _p: 12, count_talk=count_talk)
        exchange = Exchange(ctx, one, "omlx", "web", "第一題")
        exchange.answered(ANSWER, "shy")
        await exchange.keep()
        exchange.answered(ANSWER, "shy")
        await exchange.keep()
        return [m["text"] for m in hub.get_history("qianwen")]

    assert asyncio.run(run()) == ["第一題", ANSWER] and counted == ["第一題"]


@pytest.mark.parametrize("count", [4, 12])
def test_what_is_refused_while_memories_are_made(tmp_path, count: int) -> None:
    """The last question waits for its answer meanwhile. It is in the first part that is read, or in the second."""
    said = [{"id": str(i), "role": "user", "text": f"這是第{i}次說話，記得這件事", "timestamp": time.time() + i} for i in range(count)]
    asked: list[str] = []

    async def model(prompt: str, mp: Any = None) -> str:
        asked.append(prompt)
        said[-1] = {**said[-1], "refused": True}
        return json.dumps([{"content": f"第{len(asked)}件要記得的事", "importance": 4}])

    store, extractor = _build_extractor(tmp_path, said, model)
    asyncio.run(extractor.extract_recent("testbot"))
    assert len(asked) == 1 and store.list_memories() == []
    asyncio.run(extractor.extract_recent("testbot"))  # the next time, everything but that
    rest = "".join(asked[1:])
    assert all(f"第{i}次" in rest for i in range(count - 1)) and f"第{count - 1}次" not in rest
    assert store.list_memories()


def test_what_is_refused_while_the_consoles_hear_of_a_memory(tmp_path) -> None:
    """The first part is kept. The second one, which it is in, is not sent."""
    said = [{"id": str(i), "role": "user", "text": f"這是第{i}次說話，記得這件事", "timestamp": time.time() + i} for i in range(12)]
    asked: list[str] = []

    async def model(prompt: str, mp: Any = None) -> str:
        asked.append(prompt)
        return json.dumps([{"content": f"第{len(asked)}件要記得的事", "importance": 4}])

    def told(_what: Any) -> None:
        said[-1] = {**said[-1], "refused": True}

    store, extractor = _build_extractor(tmp_path, said, model, notifications=SimpleNamespace(append=told))
    asyncio.run(extractor.extract_recent("testbot"))
    assert len(asked) == 1 and len(store.list_memories()) == 1
    asyncio.run(extractor.extract_recent("testbot"))
    assert len(asked) == 2 and "第10次" in asked[1] and "第11次" not in asked[1]


@pytest.mark.parametrize("status, body, left_out", [
    (403, error("flagged", code=403, metadata={"flagged_input": "…"}), True), (403, {"code": "no", "error": "Content violates usage guidelines."}, True),
    (400, error("no"), True), (403, error("this key may not use this model"), False), (401, error("no"), False),
])  # fmt: skip
def test_memories_go_on_behind_what_their_own_model_refuses(tmp_path, status: int, body: Any, left_out: bool) -> None:
    said = [{"id": str(i), "role": "user", "text": f"這是第{i}次說話，記得這件事", "timestamp": time.time() + i} for i in range(16)]
    asked: list[str] = []

    async def model(prompt: str, mp: Any = None) -> str:
        asked.append(prompt)
        if "第3次" in prompt:
            answer = httpx.Response(status, json=body, request=httpx.Request("POST", "https://example.com"))
            raise httpx.HTTPStatusError("no", request=answer.request, response=answer)
        return "[]"

    _, extractor = _build_extractor(tmp_path, said, model)
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is left_out
    assert ("第12次" in asked[-1]) is left_out


@pytest.mark.parametrize("text", ["", '[{"content": "說到一半的事"}]', '[{"content": "說到一半'])
@pytest.mark.parametrize("kind, ends", [("omlx", "content_filter"), ("openai_compat", "content_filter: SAFETY"), ("openai_compat", "sensitive"), ("anthropic", "refusal")])
def test_nothing_is_remembered_from_an_answer_that_was_stopped(tmp_path, monkeypatch: pytest.MonkeyPatch, kind: str, ends: str, text: str) -> None:
    said = [{"id": "0", "role": "user", "text": "記得這件事"}, {"id": "1", "role": "assistant", "text": "好呀！"}]
    extractor = with_service(tmp_path, monkeypatch, said, kind, text, ends)
    extractor._describe_error = lambda exc: format_service_error(exc, kind="llm")
    done = asyncio.run(extractor.extract_recent("testbot"))
    assert (done["ok"], done["error"]) == (False, NOT_ALLOWED) and extractor._store.list_memories() == []


@pytest.mark.parametrize("kind", ["omlx", "openai_compat", "anthropic"])
def test_what_is_refused_is_not_sent_again_at_once(tmp_path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """They try it without a field the service may not know. The words name one here, and that is not the reason."""
    asked: list[Any] = []

    def refuses(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content))
        return httpx.Response(400, json=error("temperature, max_tokens, thinking: Content Exists Risk"))

    real, said = httpx.AsyncClient, [{"id": "0", "role": "user", "text": "記得這件事"}, {"id": "1", "role": "assistant", "text": "好呀！"}]
    extractor = with_service(tmp_path, monkeypatch, said, kind, "", "stop")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(refuses)))
    mp = SimpleNamespace(id="m", llm_provider=kind, llm_base_url="http://127.0.0.1:1/v1", llm_api_key="test", llm_model="m", llm_preset="deepseek")
    monkeypatch.setattr(extractor, "_resolve_extraction_target", lambda *_a, **_k: (kind, mp))
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is False and len(asked) == 1


def safety() -> Exception:
    """As it comes from Google's package."""
    from google.genai._interactions_errors import APIError

    answer = httpx.Response(400, json=error("no", code="safety"), request=httpx.Request("POST", "https://example.com"))
    return APIError.generate(400, answer.json(), None, answer)


BY_ITS_RULES: dict[str, Callable[[int], Any]] = {
    "DeepSeek": lambda _n: LLMHTTPError(400, json.dumps(error("Content Exists Risk"))), "Gemini": lambda _n: safety(),
    "once without a reason": lambda n: LLMHTTPError(400, json.dumps(error("no" if n == 2 else "Content Exists Risk"))),
    "at the end of an answer": lambda _n: _answer('[{"content": "說到一半的事"}]', "content_filter"),
}  # fmt: skip


@pytest.mark.parametrize("name", BY_ITS_RULES)
def test_many_parts_in_a_row_can_be_refused(tmp_path, name: str) -> None:
    """Three of them, and what comes after them is read. As long as nothing is, it can also be a memory that is sent along: then
    nothing is left out."""
    said = [{"id": str(i), "role": "user", "text": f"這是第{i}次說話，記得這件事", "timestamp": time.time() + 1 + i} for i in range(24)]
    asked: list[str] = []

    async def model(prompt: str, mp: Any = None) -> str:
        asked.append(prompt)
        if "第24次" in prompt:
            return "[]"
        raise BY_ITS_RULES[name](len(asked))

    store, extractor = _build_extractor(tmp_path, said, model)
    for _ in range(2):
        asked.clear()
        assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is False
        assert len(asked) == 3 and "第7次" in asked[0] and "第23次" in asked[2]
    asked.clear()
    said.append({"id": "24", "role": "user", "text": "這是第24次說話，記得這件事", "timestamp": time.time() + 25})
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is True
    assert "第23次" not in asked[-1] and store.list_memories() == []
    asked.clear()
    asyncio.run(extractor.extract_recent("testbot"))
    assert asked == []


@pytest.mark.parametrize("fails", [LLMHTTPError(400, json.dumps(error("no"))), httpx.ConnectError("no")])
@pytest.mark.parametrize("restart", [False, True])
def test_only_what_was_not_read_is_read_again(tmp_path, fails: Exception, restart: bool) -> None:
    """The first part was read, and after that nothing works. Two refusals in a row that say nothing are the settings, not the text."""
    said = [{"id": str(i), "role": "user", "text": f"這是第{i}次說話，記得這件事", "timestamp": time.time() + 1 + i} for i in range(40)]
    asked: list[str] = []

    async def model(prompt: str, mp: Any = None) -> str:
        asked.append(prompt.split("【最新對話", 1)[1])
        if len(asked) in (2, 3):
            raise fails
        return "[]"

    _, extractor = _build_extractor(tmp_path, said, model)
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is False
    assert len(asked) == (2 if isinstance(fails, httpx.ConnectError) else 3)
    asked[:] = [""] * 3
    if restart:
        _, extractor = _build_extractor(tmp_path, said, model)
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is True
    assert [i for i in range(40) if f"第{i}次" in "".join(asked)] == list(range(8, 40))


@pytest.mark.parametrize("first", [0, 2])
def test_what_could_not_be_read_is_read_after_the_next_start(tmp_path, first: int) -> None:
    """Also when nothing was ever read before. A conversation that nobody tried to read stays as it is (E-19)."""
    said = [{"id": str(i), "role": "user", "text": f"這是第{i}次說話，記得這件事", "timestamp": time.time() - 100 + i} for i in range(20)]
    asked: list[str] = []

    async def model(prompt: str, mp: Any = None) -> str:
        asked.append(prompt)
        if len(asked) == 1:
            raise httpx.ConnectError("no")
        return "[]"

    _, extractor = _build_extractor(tmp_path, said, model)
    extractor._started_at = said[first]["timestamp"]
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is False
    _, extractor = _build_extractor(tmp_path, said, model)
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is True
    read = "".join(p.split("【最新對話", 1)[1] for p in asked[1:])
    assert [i for i in range(20) if f"第{i}次" in read] == list(range(first, 20))


def test_an_older_file_and_a_strange_one_are_read_as_before(isolate_gateway_data_dir) -> None:
    kept = [{"id": "a", "role": "user", "text": "以前的"}, {"id": "b", "role": "user", "text": "奇怪的", "refused": "no"}, {"id": "c", "role": "user", "text": "不行", "refused": True}]
    (isolate_gateway_data_dir / "history_qianwen.json").write_text(json.dumps(kept), encoding="utf-8")
    hub = SessionHub(initial_profile_id="qianwen")
    assert [m["content"] for m in hub.get_openai_messages("", profile_id="qianwen")[1:]] == ["以前的", "奇怪的"]
    assert [m["text"] for m in hub.history_for_pages("qianwen")] == ["以前的", "奇怪的", "不行"]


@pytest.mark.parametrize("body", ["", "no", "[]", "null", '"no"', "<html>content exists risk</html>", '{"error": null}', '{"error": [1]}', '{"error": {"code": ["content_filter"], "metadata": "no"}}'])
def test_an_error_nobody_understands_is_no_refusal(body: str) -> None:
    assert LLMHTTPError(400, body).refused is False


# ---- 3. the key in Docker ----


@pytest.fixture
def key(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("WATCHBOT_IN_CONTAINER", "1")
    monkeypatch.setenv("WATCHBOT_MAKE_FIRST_KEY", "1")
    monkeypatch.delenv("WATCHBOT_ACCESS_TOKEN", raising=False)
    return "a-key-that-is-long-enough"


def test_in_docker_the_key_is_replaced_but_never_removed(key: str) -> None:
    app = create_app()
    page = ConsolePage(app, client=("192.168.1.20", 40000), base_url="http://localhost:18765")  # the browser of the host, seen from inside
    first = app.state.config_mgr.settings.watchbot_access_token
    assert page.post("/api/auth/login", json={"token": first}).status_code == 200
    for empty in ("", "  "):
        no = page.post("/api/config", json={"watchbot_access_token": empty, "watchbot_public_url": "https://bot.example.com"})
        assert (no.status_code, no.json()["detail"]) == (400, "在 Docker 中無法清除存取金鑰，請改為產生新的金鑰")
    settings = app.state.config_mgr.settings
    assert settings.watchbot_access_token == first and settings.watchbot_public_url == ""  # all of it or nothing
    assert page.get("/api/profiles").status_code == 200

    assert page.post("/api/config", json={"watchbot_access_token": key}).status_code == 200
    new = page.post("/api/auth/generate-token").json()["token"]
    assert new not in (first, key) and page.get("/api/profiles").status_code == 200
    assert page.post("/api/config", json={"watchbot_access_token": "***"}).status_code == 200  # what the page sends when it was not changed
    assert app.state.config_mgr.settings.watchbot_access_token == new


def test_outside_docker_it_can_still_be_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WATCHBOT_IN_CONTAINER", raising=False)
    client = ConsolePage(create_app())
    client.post("/api/auth/generate-token")
    assert client.post("/api/config", json={"watchbot_access_token": ""}).status_code == 200
    assert client.app.state.config_mgr.settings.watchbot_access_token == "" and client.get("/api/profiles").status_code == 200
