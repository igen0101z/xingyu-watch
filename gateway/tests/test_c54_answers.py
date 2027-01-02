"""An answer belongs to its question, a half one is not taken for a whole one, and nothing waits for ever (C-54)."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from test_c13_one_conversation import Line, World, world  # noqa: F401
from test_e19_memory_extraction import _build_extractor, _make_history

from app import voice_session
from app.config import GatewaySettings
from app.context import AppContext
from app.engines import gemini_live_engine
from app.engines.base import EngineCallbacks
from app.engines.gemini_live_engine import GeminiLiveSession
from app.main import create_app
from app.memory_store import MemoryExtractor, MemoryStore
from app.voice_providers import get_voice_provider
from app.voice_providers.base import VoiceServiceConfig


# ---- memories ----


@pytest.mark.parametrize("cut", ['[{"scope": "shared", "kind": "core", "content": "對花生過敏", "impor', '```json\n[{"content": "對花', '{"memories": [{"content": "對', '[{"content": "對花生過敏"}', '[{"content": "對花生過敏"},', '[{"content": "對花生過敏"}, {"content": "怕貓"}', '記住了：[{"content": "對花生過敏"}', '[]\n更正：[{"content": "對花生過'])
def test_an_answer_that_was_cut_off_does_not_count_as_read(tmp_path, cut: str) -> None:
    history, answers = _make_history([("我對花生過敏，吃到會很不舒服", "好的，我記住了！")]), [cut, '[{"content": "對花生過敏"}]', "[]"]

    async def model(_prompt: str, mp=None) -> str:
        return answers.pop(0)

    store, extractor = _build_extractor(tmp_path, history, model)
    first = asyncio.run(extractor.extract_recent("testbot"))
    assert first["ok"] is False and first["error"] and store.list_memories() == []
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is True
    assert [m["content"] for m in store.list_memories()] == ["對花生過敏"]


@pytest.mark.parametrize("nothing", ["[]", "", "{}", "沒有值得記住的內容", "```json\n[]\n```", '{"memories": []}'])
def test_nothing_worth_remembering_is_an_answer_too(tmp_path, nothing: str) -> None:
    history, asked = _make_history([("今天天氣真好對吧", "是呀！")]), []

    async def model(prompt: str, mp=None) -> str:
        asked.append(prompt)
        return nothing

    _, extractor = _build_extractor(tmp_path, history, model)
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is True
    asyncio.run(extractor.extract_recent("testbot"))
    assert len(asked) == 1


@pytest.mark.parametrize("said", ['以下是[重點]：[{"content": "對花生過敏"}]', '{"memories": [{"content": "對花生過敏"}]}', '{"content": "對花生過敏", "tags": ["食物"]}', '```json\n[{"content": "對花生過敏"}]\n```\n以上[完]', '原本是 []，更正為：[{"content": "對花生過敏"}]', '```json\n[]\n```\n再看一次：\n```json\n[{"content": "對花生過敏"}]\n```', '[{"content": "對花生過敏"}]\n[]'])
def test_words_around_the_answer_do_no_harm(tmp_path, said: str) -> None:
    async def model(_prompt: str, mp=None) -> str:
        return said

    store, extractor = _build_extractor(tmp_path, _make_history([("我對花生過敏，吃到會很不舒服", "好的，我記住了！")]), model)
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is True
    assert [m["content"] for m in store.list_memories()] == ["對花生過敏"]


def test_what_was_cut_off_is_read_again_but_not_for_ever(tmp_path) -> None:
    """Two batches. The answer to the first one is cut off, the one to the second would be fine."""
    pairs = [("我對花生過敏，吃到會很不舒服", "好的，我記住了！"), *[(f"今天第{i}次說話，沒有什麼特別的", "是呀！") for i in range(3)], ("我養了一隻貓叫麻糬", "好可愛！"), ("牠今年三歲", "真好！")]
    asked: list[int] = []

    def reader(broken: int):
        async def model(prompt: str, mp=None) -> str:
            first = "我養了一隻貓" not in prompt
            asked.append(1 if first else 2)
            if first:
                broken_now = asked.count(1) <= broken
                return '[{"content": "對花生過敏"}' if broken_now else '[{"content": "對花生過敏"}]'
            return '[{"content": "養了一隻貓叫麻糬"}]'

        return model

    for name, broken in (("once", 1), ("always", 99)):
        asked.clear()
        (tmp_path / name).mkdir()
        store, extractor = _build_extractor(tmp_path / name, _make_history(pairs), reader(broken))
        assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is False and store.list_memories() == []
        for _ in range(4):
            asyncio.run(extractor.extract_recent("testbot"))
        found = {m["content"] for m in store.list_memories()}
        assert found == ({"對花生過敏", "養了一隻貓叫麻糬"} if name == "once" else {"養了一隻貓叫麻糬"})
        assert asked.count(1) <= 3 and asked.count(2) == 1


def many_turns(turns: int) -> list[dict]:
    return _make_history([(f"這是第{i}次說話，記得這件事", "好呀！") for i in range(turns)])


@pytest.mark.parametrize("cut", [1, 2, 3])
def test_batches_that_are_always_cut_off_do_not_hide_the_ones_after_them(tmp_path, cut: int) -> None:
    asked: list[int] = []

    async def model(prompt: str, mp=None) -> str:
        batch = next(b for b in range(cut, -1, -1) if f"第{b * 4 + 3}次" in prompt)
        asked.append(batch)
        return '[{"content": "只有一半' if batch < cut else '[{"content": "最後的約定"}]'

    store, extractor = _build_extractor(tmp_path, many_turns(4 * cut + 4), model)
    extractor._mark_read("testbot", "gone")  # everything is unread
    for _ in range(3 * cut + 1):
        asyncio.run(extractor.extract_recent("testbot"))
    assert [m["content"] for m in store.list_memories()] == ["最後的約定"]
    assert [asked.count(b) for b in range(cut + 1)] == [3] * cut + [1]


def test_one_that_is_refused_after_one_that_is_cut_off_does_not_hide_the_next(tmp_path) -> None:
    async def model(prompt: str, mp=None) -> str:
        if "第11次" in prompt:
            return '[{"content": "最後的約定"}]'
        if "第7次" in prompt:
            raise httpx.HTTPStatusError("no", request=httpx.Request("POST", "http://x"), response=httpx.Response(400))
        return '[{"content": "只有一半'

    store, extractor = _build_extractor(tmp_path, many_turns(12), model)
    extractor._mark_read("testbot", "gone")  # everything is unread
    for _ in range(3):
        asyncio.run(extractor.extract_recent("testbot"))
    assert [m["content"] for m in store.list_memories()] == ["最後的約定"]


def test_what_is_always_cut_off_is_not_asked_for_ever(tmp_path) -> None:
    history, asked, answer = many_turns(2), [], ['[{"content": "只有一半']

    async def model(prompt: str, mp=None) -> str:
        asked.append(prompt)
        return answer[0]

    store, extractor = _build_extractor(tmp_path, history, model)
    for _ in range(6):
        assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is False
    assert len(asked) == 3
    asyncio.run(extractor.extract_recent("testbot", force=True))  # somebody asked for it
    assert len(asked) == 4
    answer[0] = '[{"content": "記得這件事"}]'
    history += [{**m, "id": f"later-{i}"} for i, m in enumerate(many_turns(1))]  # something new to read
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is True
    assert "第0次" in asked[-1] and [m["content"] for m in store.list_memories()] == ["記得這件事"]


def says(kind: str, text: str, ends: str) -> dict[str, Any]:
    if kind == "anthropic":
        return {"content": [{"type": "text", "text": text}] if text else [], "stop_reason": ends}
    return {"choices": [{"message": {"content": text}, "finish_reason": ends}]}


@pytest.mark.parametrize("text, ends, read", [("", "length", False), ("", "no room", False), ("<think>想一想", "length", False), ("以下是值得記住的：", "length", False), ('[{"content": "對花生過敏"}] 這是因為', "length", True), ("", "stop", True), ("[]", "stop", True)])
@pytest.mark.parametrize("kind", ["omlx", "openai_compat", "anthropic", "gemini"])
def test_an_answer_without_room_is_not_nothing(tmp_path, monkeypatch: pytest.MonkeyPatch, kind: str, text: str, ends: str, read: bool) -> None:
    """Thinking can take all the room there is for the answer."""
    ends = {"anthropic": {"length": "max_tokens", "stop": "end_turn", "no room": "model_context_window_exceeded"}, "gemini": {"length": "incomplete", "stop": "completed", "no room": "incomplete"}}.get(kind, {"no room": "model_length"}).get(ends, ends)
    history = _make_history([("我對花生過敏，吃到會很不舒服", "好的，我記住了！")])
    extractor = with_service(tmp_path, monkeypatch, history, kind, text, ends)
    assert asyncio.run(extractor.extract_recent("testbot"))["ok"] is read


@pytest.mark.parametrize("kind, ends", [("omlx", "error"), ("openai_compat", "error"), ("openai_compat", "network_error"), ("openai_compat", "insufficient_system_resource"), ("gemini", "failed"), ("gemini", "cancelled")])
def test_an_answer_that_went_wrong_is_not_nothing(tmp_path, monkeypatch: pytest.MonkeyPatch, kind: str, ends: str) -> None:
    history = _make_history([("我對花生過敏，吃到會很不舒服", "好的，我記住了！")])
    assert asyncio.run(with_service(tmp_path, monkeypatch, history, kind, "", ends).extract_recent("testbot"))["ok"] is False


def with_service(tmp_path, monkeypatch: pytest.MonkeyPatch, history: list[dict], kind: str, text: str, ends: str) -> MemoryExtractor:
    from google import genai

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=says(kind, text, ends)))))
    step = SimpleNamespace(type="model_output", content=[SimpleNamespace(type="text", text=text)])
    monkeypatch.setattr(genai, "Client", lambda **_kw: SimpleNamespace(interactions=SimpleNamespace(create=lambda **_k: SimpleNamespace(status=ends, steps=[step]))))
    mp = SimpleNamespace(id="m", llm_provider=kind, llm_base_url="http://127.0.0.1:1/v1", llm_api_key="test", llm_model="m", llm_preset="custom")
    extractor = MemoryExtractor(
        store=MemoryStore(db_path=tmp_path / "memory.db"),
        get_settings=lambda: GatewaySettings(memory_enabled=True, memory_auto_extract=True),
        get_profile=lambda _pid: SimpleNamespace(id="testbot", name="測試角色", engine=kind),
        get_history=lambda _pid: list(history),
    )
    monkeypatch.setattr(extractor, "_resolve_extraction_target", lambda *_a, **_k: (kind, mp))
    return extractor


def test_what_is_between_the_two_does_not_become_known_to_everybody(tmp_path) -> None:
    said = [{"content": f"約定 {scope}", "scope": scope} for scope in ("千問", "只有我們", "shared")]

    async def model(_prompt: str, mp=None) -> str:
        return json.dumps(said)

    store, extractor = _build_extractor(tmp_path, _make_history([("這是我們兩個人的約定喔", "好！")]), model)
    asyncio.run(extractor.extract_recent("testbot"))
    assert {m["content"] for m in store.list_memories(scope="shared")} == {"約定 shared"}
    assert len(store.list_memories(scope="testbot")) == 2


def test_a_dot_between_digits_makes_a_difference(tmp_path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.db")
    for text in ("步行 3.5 公里", "步行 35 公里", "10:30 起床", "1030 起床", "喜歡 7~9 度", "喜歡 79 度"):
        assert store.add_memory(text)[1] is True, text
    for same in ("步行3.5公里。", "步行 35 公里！", "10:30起床"):
        assert store.add_memory(same)[1] is False, same
    assert len(store.list_memories()) == 6


def test_the_meaning_of_the_text_from_before_is_not_kept_with_the_new_one(monkeypatch: pytest.MonkeyPatch) -> None:
    slow = asyncio.Event

    async def run() -> None:
        ctx = AppContext()
        first, go_on = slow(), slow()
        mem = ctx.memory_store.add_memory("原本的")[0]["id"]

        async def embed(text: str, **_kw):
            if text == "第一次改":
                first.set()
                await go_on.wait()
            return (b"\0\0\x80\x3f" if text == "第一次改" else b"\0\0\0\x40"), "m"

        monkeypatch.setattr(ctx.embedding_client, "embed_one", embed)
        from app.routes.memories import MemoryUpdateRequest, build_memories_router

        ctx.config_mgr.settings.memory_embedding_provider = "omlx"
        patch = next(r.endpoint for r in build_memories_router(ctx).routes if "PATCH" in getattr(r, "methods", ()))
        late = asyncio.create_task(patch(mem, MemoryUpdateRequest(content="第一次改")))
        await first.wait()
        await patch(mem, MemoryUpdateRequest(content="第二次改"))
        go_on.set()
        await late
        blob = ctx.memory_store._run_db("look", lambda c: c.execute("SELECT content, embedding FROM memories WHERE id = ?", (mem,)).fetchone())
        assert (blob["content"], bytes(blob["embedding"])) == ("第二次改", b"\0\0\0\x40")

    asyncio.run(run())


def test_only_what_was_stored_counts_as_done(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(create_app()) as client:
        ctx: list[AppContext] = [c.cell_contents for r in client.app.routes for c in (getattr(getattr(r, "endpoint", None), "__closure__", None) or ()) if isinstance(c.cell_contents, AppContext)]
        store, embedder = ctx[0].memory_store, ctx[0].embedding_client
        for text in ("不變的", "改掉的", "刪掉的", "刪掉也沒有結果的", "沒有結果的"):
            store.add_memory(text)
        by = {m["content"]: m["id"] for m in store.list_memories()}
        ctx[0].config_mgr.settings.memory_embedding_provider = "omlx"
        monkeypatch.setattr(embedder, "active_model_key", lambda _s=None: "m")

        async def embed(texts: list[str], **_kw):
            store.update_memory(by["改掉的"], content="改過了")
            store.set_embedding(by["改掉的"], b"\0\0\x80\x3f", "m", of="改過了")
            store.delete_memory(by["刪掉的"])
            store.delete_memory(by["刪掉也沒有結果的"])
            return [None if t.endswith("沒有結果的") else b"\0\0\x80\x3f" for t in texts], "m"

        monkeypatch.setattr(embedder, "embed_batch", embed)
        answer = client.post("/api/memories/reindex", json={}).json()
        assert (answer["embedded_now"], answer["failed"], answer["error"]) == (1, 1, "模型回傳空向量")

        # All of them again, while the file cannot be written: the old numbers are no success
        async def again(texts: list[str], **_kw):
            return [b"\0\0\x80\x3f"] * len(texts), "m"

        monkeypatch.setattr(embedder, "embed_batch", again)
        with sqlite3.connect(store.db_path) as other:
            other.execute("BEGIN IMMEDIATE")
            monkeypatch.setattr(store, "rebuild_fts", lambda: 0)
            answer = client.post("/api/memories/reindex", json={"force_all": True}).json()
            other.rollback()
        assert (answer["ok"], answer["embedded_now"], answer["failed"]) == (False, 0, 3)
        assert answer["error"] == "長期記憶資料庫暫時無法存取"


@pytest.mark.parametrize("fails", ["refused", "late", 401, 404, "nothing", "soon"])
@pytest.mark.parametrize("language", ["zh-TW", "en"])
def test_rebuilding_the_index_says_why_it_failed(monkeypatch: pytest.MonkeyPatch, fails: str | int, language: str) -> None:
    """In the words of the button beside it, and how many: nothing at all came after 「操作失敗：」."""
    asked = 0

    async def answer(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += 1
        wanted = json.loads(request.content)["input"]
        if fails == "soon" and len(wanted) == 16:  # the first ones are done before it goes away
            return httpx.Response(200, json={"data": [{"index": i, "embedding": [1.0, 0.0]} for i in range(16)]})
        if fails == "late":
            raise httpx.ReadTimeout("", request=request)
        if fails in ("refused", "soon"):
            raise httpx.ConnectError("", request=request)
        return httpx.Response(200, json={"data": []}) if fails == "nothing" else httpx.Response(int(fails), request=request)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **{k: v for k, v in kw.items() if k != "transport"}))
    with TestClient(create_app(), headers={"Accept-Language": language}) as client:
        client.post("/api/config", json={"memory_embedding_provider": "openai_compat", "memory_embedding_base_url": "http://192.168.1.10:11434/v1", "memory_embedding_model": "m"})
        store = client.app.state.memory_store
        for n in range(20):
            store.add_memory(f"第 {n} 件完全不同的事")
        answered = client.post("/api/memories/reindex", json={}).json()
        tested = client.post("/api/memories/test-embedding").json()
        assert asked == 3  # two parts of twenty memories, and the test
        done = 16 if fails == "soon" else 0
        assert (answered["ok"], answered["embedded_now"], answered["failed"]) == (bool(done), done, 20 - done)
        assert answered["error"] == tested["error"] != ""
        for m in store.list_memories(limit=None):
            store.delete_memory(m["id"])
        nothing_left = client.post("/api/memories/reindex", json={}).json()
        assert (nothing_left["ok"], nothing_left["failed"], nothing_left["error"]) == (True, 0, "")


# ---- a turn ----


def test_what_was_heard_is_kept_when_the_model_does_not_answer(world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    async def silent(*_a, **_k):
        raise httpx.ReadTimeout("too late")

    monkeypatch.setattr(world.client.app.state.omlx_engine, "handle_text_turn", silent)
    with world.line("watch") as watch:
        for n in (1, 2):
            watch.speak()
            watch.until("error")
            watch.until("status:idle")
            assert world.said() == ["說的話"] * n


def test_a_recording_ends_by_itself(world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(voice_session, "MAX_RECORDING_SEC", 1, raising=False)
    heard: list[int] = []

    async def hear(pcm: bytes, **_kw) -> str:
        heard.append(len(pcm))
        return "很長的話"

    monkeypatch.setattr(world.client.app.state.voice_service, "transcribe", hear)
    with world.line("watch") as watch:
        watch.send("audio_start", sample_rate=16000)
        for _ in range(30):
            watch.ws.send_bytes(b"\x00\x20" * 1600)  # a tenth of a second
        watch.until("status:idle")
        watch.send("audio_end")
        watch.now()
    assert len(heard) == 1 and 32000 <= heard[0] < 36000 and world.said() == ["很長的話", "回答"]


def test_a_device_that_takes_nothing_does_not_hold_up_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import context

    monkeypatch.setattr(context, "SEND_TIMEOUT_SEC", 0.1, raising=False)
    monkeypatch.setattr(context, "SEND_AUDIO_TIMEOUT_SEC", 0.1, raising=False)

    class Stalled:
        async def send_json(self, _payload: dict) -> None:
            await asyncio.sleep(60)

        send_bytes = send_json

    async def run() -> None:
        ctx = AppContext()
        for ws in (Stalled(), Stalled()):
            session = voice_session.VoiceWebSocketSession(ctx, ws, is_watch=True)  # type: ignore[arg-type]
            session.active_task = asyncio.create_task(asyncio.sleep(60))
            ctx.sessions.add(session)
        async with ctx.turn_lock:
            await asyncio.wait_for(ctx.stop_turns(for_good=True), 3)
        await asyncio.wait_for(session._handle_control_message({"type": "audio_start"}), 3)
        ctx.hub._monitors.add(Stalled())  # type: ignore[arg-type]
        to = ctx.make_callbacks(Stalled(), True, is_watch=True)  # type: ignore[arg-type]
        for sent in (to.on_audio_start(24000), to.on_audio_cue("嗨"), to.on_audio_chunk(b"\0\0"), to.on_watch_fallback_subtitle("嗨"), to.on_audio_end()):
            await asyncio.wait_for(sent, 8)  # the console has three seconds

    asyncio.run(run())


@pytest.mark.parametrize("payload", [{"type": "status"}, b"\0\0"])
def test_a_turn_that_is_stopped_while_it_sends_something_does_stop(payload: Any) -> None:
    """With `asyncio.wait_for` of Python 3.11 it went on when the two came at the same time, and there were two answers."""
    from app import context

    async def run() -> list[str]:
        went_on: list[str] = []

        class Device:
            async def send_json(self, _payload: Any) -> None:
                await asyncio.sleep(0)
                turn.cancel()

            send_bytes = send_json

        async def answer() -> None:
            await context.send_in_time(Device(), payload)  # type: ignore[arg-type]
            await asyncio.sleep(0)
            went_on.append("the rest of the answer")

        turn = asyncio.create_task(answer())
        await asyncio.wait({turn})
        assert turn.cancelled()
        return went_on

    assert asyncio.run(run()) == []


@pytest.mark.new_installation
def test_the_watch_does_not_wait_for_an_answer_from_nobody() -> None:
    with TestClient(create_app()) as client, client.websocket_connect("/ws/watch") as ws:
        watch = Line(ws)
        watch.send("audio_start", sample_rate=16000)
        assert "error" in watch.until("status:idle")
        watch.send("audio_end")  # it shows that she is thinking as soon as the button is let go
        watch.until("status:idle")


def test_a_device_is_waited_for_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every piece of the sound waited again, for as long as the answer was."""
    from app import context

    monkeypatch.setattr(context, "SEND_TIMEOUT_SEC", 0.2)
    monkeypatch.setattr(context, "SEND_AUDIO_TIMEOUT_SEC", 0.2)

    class Stalled:
        def __init__(self) -> None:
            self.tried = self.closed = 0

        async def send_json(self, _payload: Any) -> None:
            self.tried += 1
            await asyncio.sleep(60)

        send_bytes = send_json

        async def close(self, **_kw: Any) -> None:
            self.closed += 1

    async def run() -> None:
        ctx = AppContext()
        watch, page = Stalled(), Stalled()
        ctx.hub._watches.add(watch)  # type: ignore[arg-type]
        ctx.hub._monitors.add(page)  # type: ignore[arg-type]
        to = ctx.make_callbacks(watch, True, is_watch=True)  # type: ignore[arg-type]
        begun = time.perf_counter()
        for _ in range(8):
            await to.on_audio_chunk(b"\0\0")
        await to.on_audio_end()
        assert time.perf_counter() - begun < 1
        await asyncio.sleep(0)
        for device in (watch, page):
            assert (device.tried, device.closed) == (1, 1)
        assert ctx.hub.watch_count == ctx.hub.monitor_count == 0

    asyncio.run(run())


# ---- the services ----


@pytest.fixture
def model():
    """A model service that sends whatever a test wants."""
    lines: list[Any] = []

    class Service(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["content-length"]))
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            for line in lines:
                self.wfile.write(f"data: {line if isinstance(line, str) else json.dumps(line)}\n\n".encode())

        def log_message(self, *_: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Service)
    Thread(target=server.serve_forever, daemon=True).start()
    yield lines, f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()


def words(text: str, **more: Any) -> dict[str, Any]:
    return {"choices": [{"delta": {"content": text}}], **more}


@pytest.fixture(params=["omlx", "openai_compat"])
def chat(request: pytest.FixtureRequest, model, monkeypatch: pytest.MonkeyPatch):
    lines, url = model
    used: list[dict] = []
    monkeypatch.setattr("app.usage_billing.BillingBalanceService.record_usage", lambda self, mp_id, **kw: used.append(kw) or {})
    with TestClient(create_app()) as client:
        client.post("/api/config", json={"shared_voice_provider": "none", "memory_embedding_provider": "none", "memory_auto_extract": False})
        made = client.post("/api/model-profiles", json={"name": "m", "llm_provider": request.param, "llm_base_url": url, "llm_model": "m", "llm_api_key": "test"}).json()
        client.post("/api/profiles/qianwen", json={"model_profile_id": made["model_profile"]["id"]})
        yield client, lines, used


@pytest.mark.parametrize("error", [{"error": {"message": "server is overloaded", "code": 503}}, {"error": "something broke"}, {"error": {"message": "cut", "code": "stream_error"}, "choices": []}])
def test_half_an_answer_and_an_error_is_no_answer(chat, error: dict) -> None:
    client, lines, _ = chat
    lines[:] = [words("我覺得今天"), error, "[DONE]"]
    answer = client.post("/api/send-text", json={"text": "嗨"}).json()
    assert answer["ok"] is False and answer["error"]
    assert [m["text"] for m in client.get("/api/history").json()["messages"]] == ["嗨"]


def ends(kind: str) -> list:
    known = {"stop": [{"choices": [{"delta": {}, "finish_reason": "stop"}]}], "done": ["[DONE]"], "neither": []}
    return known[kind] if kind in known else [{"choices": [{"delta": {}, "finish_reason": kind}]}, "[DONE]"]


@pytest.mark.parametrize("kind", ["neither", "stop", "done", "error", "abort", "network_error"])
def test_an_answer_that_just_stops_is_no_answer(chat, kind: str) -> None:
    """Services say when they are done. A connection that is closed before, by a proxy for example, looks like the end."""
    client, lines, _ = chat
    lines[:] = [words("[happy] 我覺得今天"), *ends(kind)]
    answer = client.post("/api/send-text", json={"text": "嗨"}).json()
    whole = kind in ("stop", "done")
    assert answer["ok"] is whole and bool(answer.get("error")) is not whole
    assert len(client.get("/api/history").json()["messages"]) == (2 if whole else 1)


@pytest.mark.parametrize("ends, whole", [("", False), ("completed", True), ("failed", False), ("cancelled", False)])
@pytest.mark.parametrize("service", ["anthropic", "xai", "gemini"])
def test_the_same_for_the_others(model, monkeypatch: pytest.MonkeyPatch, service: str, ends: str, whole: bool) -> None:
    lines, url = model
    if service == "anthropic":
        lines[:] = [{"type": "message_start", "message": {}}, {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "我覺得今天"}}]
        lines += [{"type": "message_delta", "delta": {"stop_reason": "end_turn"}}, {"type": "message_stop"}] if whole else []
        kind = {"llm_provider": "anthropic"}
    elif service == "gemini":
        from google import genai

        async def stream(**_kw: Any):
            async def events():
                yield SimpleNamespace(event_type="step.delta", index=0, delta=SimpleNamespace(type="text", text="我覺得今天"))
                if ends:
                    yield SimpleNamespace(event_type="interaction.completed", interaction=SimpleNamespace(status=ends, usage=None, steps=[]))

            return events()

        monkeypatch.setattr(genai, "Client", lambda **_kw: SimpleNamespace(aio=SimpleNamespace(interactions=SimpleNamespace(create=stream))))
        kind = {"llm_provider": "gemini"}
    else:
        lines[:] = [{"type": "response.output_text.delta", "delta": "我覺得今天"}]
        lines += [{"type": "response.completed", "response": {"status": ends}}] if ends else []
        kind = {"llm_provider": "openai_compat", "llm_preset": "xai", "llm_search_mode": "native", "llm_enable_search": True}
        monkeypatch.setattr("app.engines.openai_compat_engine.is_xai_endpoint", lambda *_a: True)
        monkeypatch.setattr("app.model_profiles.supports_native_search", lambda *_a: True)
    with TestClient(create_app()) as client:
        client.post("/api/config", json={"shared_voice_provider": "none", "memory_embedding_provider": "none", "memory_auto_extract": False})
        made = client.post("/api/model-profiles", json={"name": "m", "llm_base_url": url, "llm_model": "m", "llm_api_key": "test", **kind}).json()
        client.post("/api/profiles/qianwen", json={"model_profile_id": made["model_profile"]["id"]})
        answer = client.post("/api/send-text", json={"text": "嗨"}).json()
        assert answer["ok"] is whole, answer
        assert len(client.get("/api/history").json()["messages"]) == (2 if whole else 1)


def test_what_was_used_is_counted_once(chat) -> None:
    client, lines, used = chat
    lines[:] = [words("你", usage={"prompt_tokens": 100, "completion_tokens": 1}), words("好", usage={"prompt_tokens": 100, "completion_tokens": 2}),
                words("。", usage={"prompt_tokens": 100, "completion_tokens": 3}), {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 3}}, "[DONE]"]
    assert client.post("/api/send-text", json={"text": "嗨"}).json()["ok"] is True
    assert [(u["input_tokens"], u["output_tokens"]) for u in used] == [(100, 3)]


@pytest.mark.parametrize("ctype, body, want", [
    ("application/json", '{"text": " 你好 "}', "你好"),
    ("application/json", '{"text": ""}', ""),
    ("application/json", '{"text": null}', ""),
    ("application/json", '{"text": {"detail": "not ready"}}', None),
    ("application/json", '{"text": ["not ready"]}', None),
    ("text/plain; charset=utf-8", "你好\n", "你好"),
    ("text/plain", '{"text": "你好"}', "你好"),
    ("text/html", "<!DOCTYPE html><title>Sign in</title>", None),
    ("text/plain", "  <html><body>502 Bad Gateway</body></html>", None),
    ("application/json", '{"error": {"message": "model not loaded"}}', None),
    ("application/json", '{"detail": "no"}', None),
    ("application/json", '["你好"]', None),
    ("application/json", "not json", None),
])
def test_only_words_count_as_words(ctype: str, body: str, want: str | None) -> None:
    async def run() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=body.encode(), headers={"content-type": ctype}))) as client:
            return await get_voice_provider("openai_audio").transcribe(client, VoiceServiceConfig(provider="openai_audio", asr_base_url="http://10.0.0.9/v1", asr_model="w"), b"RIFF")

    if want is None:
        with pytest.raises(RuntimeError):
            asyncio.run(run())
    else:
        assert asyncio.run(run()) == want


# ---- Gemini Live ----


class Google:
    """The other end of a live connection. `say` is what comes from it, `got` what was sent to it."""

    def __init__(self) -> None:
        self.events: asyncio.Queue = asyncio.Queue()
        self.got: list[str] = []

    def say(self, text: str = "", *, sound: bytes = b"", **server_content: Any) -> None:
        if text:
            server_content["output_transcription"] = SimpleNamespace(text=text)
        if sound:
            server_content["model_turn"] = SimpleNamespace(parts=[SimpleNamespace(inline_data=SimpleNamespace(data=sound))])
        self.events.put_nowait(SimpleNamespace(server_content=SimpleNamespace(**server_content)))

    async def receive(self):
        while True:
            event = await self.events.get()
            yield event
            if getattr(getattr(event, "server_content", None), "turn_complete", False):
                return

    async def send_client_content(self, *, turns, turn_complete: bool) -> None:
        self.got.append(turns.parts[0].text)

    async def send_realtime_input(self, *, activity_start=None, activity_end=None, audio=None) -> None:
        self.got.append("start" if activity_start else "end" if activity_end else f"sound {audio.data[0]}")


class Live:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, model_name: str = "gemini-live") -> None:
        self.lines: list[Google] = []
        self.seen: list[tuple] = []
        self.turns: list[tuple[str, str]] = []
        self.connecting = 0.0
        real = gemini_live_engine._import_genai()[1]

        class Connection:
            async def __aenter__(_self) -> Google:
                await asyncio.sleep(self.connecting)
                self.lines.append(Google())
                return self.lines[-1]

            async def __aexit__(_self, *_a) -> None:
                pass

        client = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=lambda **_kw: Connection())))
        monkeypatch.setattr(gemini_live_engine, "_import_genai", lambda: (SimpleNamespace(Client=lambda **_kw: client), real))
        monkeypatch.setattr(gemini_live_engine, "gemini_model_of", lambda *_a, **_kw: model_name)

    async def session(self) -> GeminiLiveSession:
        def note(name: str):
            async def on(*args: Any) -> None:
                self.seen.append((name, *args))

            return on

        async def finished(user: str, answer: str, _emotion: str) -> None:
            self.turns.append((user, answer))

        callbacks = EngineCallbacks(**{n: note(n) for n in EngineCallbacks.__dataclass_fields__ if n.startswith("on_")})
        settings = GatewaySettings(gemini_api_key="test", gemini_live_model="gemini-live", dual_track_opencc=False)
        session = GeminiLiveSession(lambda: settings, None, callbacks, finished)
        await session.connect()
        return session

    def subtitles(self) -> list[str]:
        return [e[1] for e in self.seen if e[0] == "on_subtitle"]


async def settle() -> None:
    await asyncio.sleep(0.02)


@pytest.mark.parametrize("ends", ["interrupted", "it was finished already"])
def test_the_second_question_does_not_get_the_first_answer(monkeypatch: pytest.MonkeyPatch, ends: str) -> None:
    live = Live(monkeypatch)

    async def run() -> None:
        session = await live.session()
        google = live.lines[0]
        await session.send_text("第一題")
        google.say("第一題的開頭", sound=b"\1\0")
        await settle()
        await session.send_text("第二題")
        google.say("第一題的後面", sound=b"\2\0")  # was on its way already
        if ends == "interrupted":
            google.say(interrupted=True)
        google.say(turn_complete=True)
        google.say("第二題的", sound=b"\3\0")
        google.say("答案", sound=b"\4\0")
        google.say(turn_complete=True)
        await settle()
        await session.close()

    asyncio.run(run())
    assert live.turns == [("第一題", "第一題的開頭"), ("第二題", "第二題的答案")]
    assert "第一題的後面" not in "".join(live.subtitles())
    assert [e[1] for e in live.seen if e[0] == "on_audio_chunk"] == [b"\1\0", b"\3\0", b"\4\0"]
    assert live.seen[-1] == ("on_status", "idle") or ("on_status", "idle") in live.seen[-4:]


@pytest.mark.parametrize("first_ends", [True, False])
def test_two_questions_before_any_answer(monkeypatch: pytest.MonkeyPatch, first_ends: bool) -> None:
    live = Live(monkeypatch)

    async def run() -> None:
        session = await live.session()
        await session.send_text("第一題")
        await session.send_text("第二題")
        if first_ends:
            live.lines[0].say(interrupted=True)
            live.lines[0].say(turn_complete=True)
        live.lines[0].say("兩題一起的答案")
        live.lines[0].say(turn_complete=True)
        await settle()
        await session.close()

    asyncio.run(run())
    assert live.turns == [("第一題", ""), ("第二題", "兩題一起的答案")]


@pytest.mark.parametrize("asked", ["text", "voice"])
@pytest.mark.parametrize("stops", ["before", "after"])
def test_an_answer_that_never_comes_ends(monkeypatch: pytest.MonkeyPatch, asked: str, stops: str) -> None:
    monkeypatch.setattr(gemini_live_engine, "REPLY_TIMEOUT_SEC", 0.1, raising=False)
    live = Live(monkeypatch)

    async def run() -> None:
        session = await live.session()
        google = live.lines[0]
        if asked == "text":
            await session.send_text("在嗎")
        else:
            await session.send_audio_chunk(b"\1\0")
            await session.end_audio_stream()
            google.say(input_transcription=SimpleNamespace(text="在嗎"))
        if stops == "after":
            google.say("我在", sound=b"\1\0")
        await asyncio.sleep(0.4)
        assert ("on_status", "idle") == live.seen[-1] and [e[0] for e in live.seen].count("on_error") == 1
        google.say("現在才說")  # nobody waits for it any more
        google.say(turn_complete=True)
        await session.send_text("還在嗎")
        live.lines[-1].say("在的")
        live.lines[-1].say(turn_complete=True)
        await settle()
        await session.close()

    asyncio.run(run())
    assert live.turns == [("在嗎", "我在" if stops == "after" else ""), ("還在嗎", "在的")]


def test_the_model_that_was_connected_says_when_a_turn_is_over(monkeypatch: pytest.MonkeyPatch) -> None:
    live = Live(monkeypatch, "gemini-extended-thinking")  # of the character; in the settings there is another one

    async def run() -> None:
        session = await live.session()
        await session.send_text("想清楚再說")
        live.lines[0].say("先等等", turn_complete=True)
        live.lines[0].say("想好了")
        live.lines[0].events.put_nowait(SimpleNamespace(interaction_status="IDLE"))
        await settle()
        await session.close()

    asyncio.run(run())
    assert live.turns == [("想清楚再說", "先等等想好了")]


@pytest.fixture
def on_the_wrist(monkeypatch: pytest.MonkeyPatch):
    live = Live(monkeypatch)
    with TestClient(create_app()) as client:
        client.post("/api/config", json={"gemini_api_key": "test", "gemini_live_model": "gemini-live", "memory_embedding_provider": "none", "memory_auto_extract": False})
        made = client.post("/api/model-profiles", json={"name": "g", "llm_provider": "gemini", "llm_model": "g", "gemini_live_model": "gemini-live", "llm_api_key": "test"}).json()
        client.post("/api/profiles/qianwen", json={"model_profile_id": made["model_profile"]["id"]})
        client.post("/api/profiles/qianwen", json={"engine": "gemini_live"})
        assert client.get("/api/profiles").json()["profiles"][0]["engine"] == "gemini_live"
        yield client, live


def test_what_was_said_before_stopping_is_not_part_of_the_next_question(on_the_wrist) -> None:
    client, live = on_the_wrist
    with client.websocket_connect("/ws/watch") as ws:
        watch = Line(ws)
        watch.send("audio_start", sample_rate=16000)
        ws.send_bytes(b"\x00\x20" * 8000)
        watch.now()
        watch.send("interrupt")
        watch.until("status:idle")
        watch.send("audio_start", sample_rate=16000)
        ws.send_bytes(b"\x00\x20" * 8000)
        watch.send("audio_end")
        watch.until("status:thinking")
        end = time.monotonic() + 5
        while len(live.lines[-1].got) < 3 and time.monotonic() < end:  # the service is told after the watch
            time.sleep(0.02)
        assert [s.split()[0] for s in live.lines[-1].got] == ["start", "sound", "end"]


def test_only_one_connection_is_made(on_the_wrist) -> None:
    client, live = on_the_wrist
    live.connecting = 0.2  # the watch has just come on, and somebody already speaks
    with client.websocket_connect("/ws/watch") as ws:
        watch = Line(ws)
        watch.send("audio_start", sample_rate=16000)
        time.sleep(0.5)
        watch.now()
    assert len(live.lines) == 1
