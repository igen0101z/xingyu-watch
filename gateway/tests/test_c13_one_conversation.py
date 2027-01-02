"""One character, one conversation: the watch and every open console share it (C-13, review of stages 1 and 2)."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.context import AppContext
from app.main import create_app
from app.mcp_manager import McpManager, McpServerCreate, McpServerUpdate
from app.storage import StoreUnavailableError


class Line:
    """One open connection. `until` reads on until an event arrives; `now` reads what has arrived so far."""

    def __init__(self, ws) -> None:
        self.ws = ws
        for _ in range(5):  # what goes on meanwhile is told to everybody, and can come first
            if (first := ws.receive_json()["type"]) == "welcome":
                break
        assert first == "welcome"

    def send(self, type_: str, **more: Any) -> None:
        self.ws.send_json({"type": type_, **more})

    def until(self, wanted: str) -> list[str]:
        late: list[bool] = []

        def too_late() -> None:  # `receive` would wait for ever; the answer to this ends it
            late.append(True)
            self.send("ping")

        timer = threading.Timer(6, too_late)
        timer.start()
        try:
            return self._read(wanted, late)
        finally:
            timer.cancel()

    def _read(self, wanted: str, late: list[bool]) -> list[str]:
        seen: list[str] = []
        for _ in range(60):
            msg = self.ws.receive()
            if msg.get("bytes") is not None:
                seen.append("sound")
            else:
                ev = json.loads(msg["text"])
                extra = ev.get("state") or (ev.get("message") or {}).get("text") if ev["type"] in ("status", "chat_message") else ev.get("text") if ev["type"] == "subtitle" else None
                seen.append(f"{ev['type']}:{extra}" if extra else ev["type"])
            if seen[-1] == wanted:
                return seen
            if seen[-1] == "pong" and late:
                break
        raise AssertionError(f"{wanted} did not come: {seen}")

    def now(self) -> list[str]:
        time.sleep(0.15)
        self.send("ping")
        return self.until("pong")[:-1]

    def speak(self) -> None:
        self.send("audio_start", sample_rate=16000)
        self.ws.send_bytes(b"\x00\x20" * 8000)
        self.send("audio_end")


class World:
    def __init__(self, client: TestClient, turns: dict[str, Any]) -> None:
        self.client = client
        self.turns = turns

    @contextmanager
    def line(self, kind: str = "monitor"):
        with self.client.websocket_connect(f"/ws/{kind}") as ws:
            yield Line(ws)

    def said(self, who: str = "a") -> list[str]:
        return [m["text"] for m in self.client.get(f"/api/history?profile_id={who}").json()["messages"]]

    def wait_until_said(self, count: int) -> list[str]:
        """An answer is written down only after "idle". The next question would end that as well."""
        for _ in range(300):
            if len(self.said()) >= count:
                break
            time.sleep(0.02)
        return self.said()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):
    """A model that thinks until it is let go, and answers "A" plus the question."""
    app = create_app()
    turns: dict[str, Any] = {"think": 0.0, "look_up": 0.0, "let_go": 0.0, "seconds": 0.02, "asked": [], "running": 0, "most": 0, "until_stopped": ()}

    async def reply(text: str, history, callbacks):
        turns["asked"].append((text, [m["content"] for m in history if m["role"] != "system"]))
        turns["running"] += 1
        turns["most"] = max(turns["most"], turns["running"])
        try:
            await callbacks.on_status("thinking")
            await asyncio.sleep(4 if text.split("\n")[0] in turns["until_stopped"] else turns["think"])
            await callbacks.on_subtitle("回答", False, True)
            await callbacks.on_audio_start(24000)
            await callbacks.on_audio_chunk(b"\x01\x00" * int(24000 * turns["seconds"]))
            await callbacks.on_audio_end()
            await callbacks.on_status("idle")
            return "回答", "happy"
        except asyncio.CancelledError:
            await asyncio.sleep(turns["let_go"])
            raise
        finally:
            turns["running"] -= 1

    async def hear(pcm: bytes, *, convert_display: bool = True, profile=None) -> str:
        return "說的話"

    monkeypatch.setattr(app.state.omlx_engine, "handle_text_turn", reply)
    monkeypatch.setattr(app.state.voice_service, "transcribe", hear)
    slow = AppContext.memory_block_for_async

    async def look_up(self, *args, **kw):
        await asyncio.sleep(turns["look_up"])
        return await slow(self, *args, **kw)

    monkeypatch.setattr(AppContext, "memory_block_for_async", look_up)
    with TestClient(app) as client:
        client.post("/api/config", json={"memory_embedding_provider": "none", "memory_auto_extract": False, "affection_enabled": False})
        for pid in ("a", "b"):
            client.post("/api/profiles", json={"id": pid, "name": pid, "model_profile_id": "qwen"})
        client.post("/api/profiles/a/activate")
        yield World(client, turns)


def test_two_sentences_in_a_row_are_both_kept(world: World) -> None:
    world.turns["look_up"] = 0.3
    with world.line() as web:
        web.send("text", text="第一句")
        time.sleep(0.05)
        web.send("text", text="第二句")
        seen = web.until("chat_message:回答")
        assert seen.index("chat_message:第一句") < seen.index("chat_message:第二句")
        assert world.said() == ["第一句", "第二句", "回答"]
        assert [text.split("\n")[0] for text, _ in world.turns["asked"]] == ["第二句"]
        assert any("第一句" in m for m in world.turns["asked"][0][1])  # and she knows about it
        web.send("text", text="甲")  # both already wait in the same moment
        web.send("text", text="乙")
        web.until("chat_message:回答")
        assert world.said()[3:] == ["甲", "乙", "回答"]


def test_what_was_said_aloud_is_kept_when_she_is_interrupted(world: World) -> None:
    world.turns["think"] = 5
    with world.line("watch") as watch:
        watch.speak()
        watch.until("status:thinking")
        time.sleep(0.2)
        world.turns["think"] = 0
        watch.speak()
        watch.until("status:listening")
        watch.until("status:idle")
        time.sleep(0.1)
        assert world.said() == ["說的話", "說的話", "回答"]


@pytest.mark.parametrize("asking", ["monitor", "watch"])
@pytest.mark.parametrize("way", ["page", "other window"])
def test_another_character_does_not_finish_the_answer_of_the_first(world: World, asking: str, way: str) -> None:
    world.turns["think"] = 0.6
    with world.line(asking) as here, world.line() as window:
        here.send("text", text="問千問")
        window.until("status:thinking")
        if way == "page":
            assert world.client.post("/api/profiles/b/activate").status_code == 200
        else:
            window.send("set_profile", profile_id="b")
        seen = window.until("status:idle")
        assert "clear_audio" in seen
        time.sleep(0.7)
        for line in (here, window):
            late = line.now()
            assert not any(e.startswith(("subtitle", "audio_start", "sound", "chat_message:回答")) for e in late)
        assert world.said("a") == ["問千問"] and world.said("b") == []
        window.send("text", text="問哈基米")
        window.until("chat_message:回答")
        assert world.said("b") == ["問哈基米", "回答"]


def test_opening_the_conversation_with_the_same_character_stops_nothing(world: World) -> None:
    world.turns["think"] = 0.3
    with world.line() as web:
        web.send("text", text="問題")
        web.until("status:thinking")
        world.client.post("/api/profiles/a/activate")
        web.until("chat_message:回答")
        assert world.said() == ["問題", "回答"]


@pytest.mark.parametrize("way", ["clear", "reset the character", "remove the character"])
def test_a_cleared_conversation_stays_empty(world: World, way: str) -> None:
    world.turns["think"] = 0.5
    with world.line() as web:
        web.send("text", text="問題")
        web.until("status:thinking")
        if way == "clear":
            world.client.post("/api/history/clear?profile_id=b")  # that of somebody else changes nothing here
            assert "clear_audio" not in web.now()
            world.client.post("/api/history/clear?profile_id=a")
        elif way == "reset the character":
            world.client.post("/api/profiles/a/reset-prompt")
        else:
            world.client.delete("/api/profiles/a")
        seen = web.until("status:idle")
        assert "clear_audio" in seen
        time.sleep(0.6)
        assert not any(e.startswith(("subtitle", "sound", "chat_message")) for e in web.now())
        if way != "remove the character":
            assert world.said() == []


@pytest.mark.parametrize("way", ["clear", "/reset", "remove the character"])
def test_the_watch_stops_what_it_is_still_saying(world: World, way: str) -> None:
    """Speech is sent faster than it is spoken: the answer is long finished here, but not on the wrist."""
    world.turns["seconds"] = 20.0
    with world.line("watch") as watch, world.line() as web:
        watch.send("text", text="問題")
        watch.until("sound")
        watch.until("status:idle")
        world.client.post("/api/history/clear?profile_id=b")  # that of somebody else changes nothing here
        assert "clear_audio" not in watch.now()
        if way == "clear":
            world.client.post("/api/history/clear?profile_id=a")
        elif way == "/reset":
            web.send("text", text="/reset")
        else:
            world.client.delete("/api/profiles/a")
        watch.until("clear_audio")
        watch.now()
        world.client.post("/api/history/clear")
        assert "clear_audio" not in watch.now()  # there is nothing left to stop


@pytest.mark.parametrize("speaker", ["watch", "monitor"])
@pytest.mark.parametrize("way", ["at the same place", "at another page", "aloud, at the watch", "by HTTP"])
def test_the_next_question_ends_what_is_still_heard_of_the_last_answer(world: World, speaker: str, way: str) -> None:
    """The next answer would only be heard after all of the last one, or together with it (C-76)."""
    world.turns["seconds"] = 20.0
    with world.line(speaker) as first, world.line("watch" if "aloud" in way else "monitor") as other:
        first.send("text", text="第一題")
        first.until("sound")
        first.until("status:idle")
        assert world.wait_until_said(2) == ["第一題", "回答"]
        world.turns["seconds"] = 0.02
        if way == "by HTTP":
            assert world.client.post("/api/send-text", json={"text": "第二題"}).json()["ok"]
        elif "aloud" in way:
            other.speak()
        else:
            (first if "same" in way else other).send("text", text="第二題")
        assert "audio_start" not in first.until("clear_audio")  # or it would cut off the new answer
        assert len(world.wait_until_said(4)) == 4 and world.said()[-1] == "回答"
        later = first.now()
        assert "clear_audio" not in later[later.index("audio_start") if "audio_start" in later else 0:]


def test_a_shake_ends_only_what_is_said_at_the_watch(world: World) -> None:
    world.turns["seconds"] = 20.0
    with world.line("watch") as watch, world.line() as web:
        web.send("text", text="問題")
        web.until("sound")
        web.until("status:idle")
        watch.now()
        for again in (False, True):
            watch.send("shake", voice_reply=True)
            seen = watch.until("status:idle")
            assert ("clear_audio" in seen) == again  # the second time the watch itself is still speaking
            if again:
                assert seen.index("clear_audio") < seen.index("audio_start")
            assert "clear_audio" not in web.now()  # also not the second time (GPT, 19th report)
        world.turns["think"] = 5.0
        watch.send("shake", voice_reply=True)
        watch.until("status:thinking")
        world.turns["think"] = 0.0
        watch.send("shake", voice_reply=True)  # before she has said anything to the first one
        watch.until("audio_start")
        assert "clear_audio" not in web.now()


def test_the_watch_is_told_whether_its_conversation_was_cleared(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """It asked for it, and says nothing by itself before it is done (C-56)."""
    with world.line("watch") as watch:
        watch.send("text", text="問題")
        watch.until("status:idle")
        watch.send("text", text="/reset")
        while (told := json.loads(watch.ws.receive()["text"]))["type"] != "subtitle":
            pass
        assert (told["text"], told.get("system")) == ("已清空對話", True)  # the watch cannot tell by the words that these are not hers
        assert world.said() == []

        async def full_disk(self, profile_id):
            raise StoreUnavailableError("無法清空對話")

        monkeypatch.setattr(AppContext, "clear_conversation", full_disk)
        watch.send("text", text="/reset")
        assert "subtitle:已清空對話" not in watch.until("error") + watch.now()


def test_two_windows_do_not_talk_at_the_same_time(world: World) -> None:
    world.turns["think"] = 0.3
    with world.line() as one, world.line() as two, world.line("watch") as watch:
        one.send("text", text="一")
        time.sleep(0.05)
        two.send("text", text="二")
        seen = one.until("chat_message:回答")
        assert seen.count("subtitle:回答") == 1
        assert world.said() == ["一", "二", "回答"]
        assert world.turns["most"] == 1
        for line in (one, two):  # in the very same moment
            line.send("text", text="又")
        time.sleep(1)
        assert world.turns["most"] == 1 and world.said()[3:] == ["又", "又", "回答"]
        # The watch is told as well: nobody else says "idle" to it
        watch.now()
        watch.send("text", text="手錶問的")
        watch.until("status:thinking")
        one.send("text", text="網頁問的")
        assert watch.until("status:idle") == ["clear_audio", "status:idle"]
        time.sleep(0.5)
        assert world.said()[6:] == ["手錶問的", "網頁問的", "回答"]
        # A pat or a shake does not push in
        one.send("text", text="問題")
        one.until("status:thinking")
        watch.send("shake")
        two.send("pet")
        time.sleep(0.6)
        assert world.said()[-2:] == ["問題", "回答"]
        assert not any("搖" in text or "摸" in text for text, _ in world.turns["asked"][-1:])


def test_changing_the_language_lets_her_finish(world: World) -> None:
    world.turns["think"] = 0.4
    with world.line() as web, world.line() as other:
        web.send("text", text="問題")
        web.until("status:thinking")
        web.send("set_language", language="ja")
        seen = web.until("chat_message:回答")
        assert seen.count("status:idle") == 1 and seen.index("subtitle:回答") < seen.index("status:idle")
        web.send("text", text="問題")
        other.until("chat_message:回答")
        other.until("status:thinking")
        other.send("set_language", language="zh")
        assert other.until("chat_message:回答").count("status:idle") == 1
        web.now()
        web.send("set_language", language="ja")  # nothing is being said
        web.until("status:idle")


def test_writing_ends_a_recording(world: World) -> None:
    with world.line() as web:
        web.send("audio_start", sample_rate=16000)
        web.ws.send_bytes(b"\x00\x20" * 8000)
        web.send("text", text="打字")
        web.until("chat_message:回答")
        web.send("audio_end")
        web.until("status:idle")
        time.sleep(0.2)
        assert world.said() == ["打字", "回答"]


@pytest.mark.parametrize("way", ["page", "other window", "clear"])
@pytest.mark.parametrize("speaking", ["watch", "monitor"])
def test_a_recording_ends_with_the_conversation_it_belongs_to(world: World, speaking: str, way: str) -> None:
    with world.line(speaking) as here, world.line() as window:
        here.send("audio_start", sample_rate=16000)
        window.until("status:listening")
        here.ws.send_bytes(b"\x00\x20" * 8000)
        if way == "page":
            world.client.post("/api/profiles/b/activate")
        elif way == "clear":
            world.client.post("/api/history/clear?profile_id=a")
        else:
            window.send("set_profile", profile_id="b")
        window.until("status:idle")  # nobody goes on showing that somebody speaks
        here.until("status:idle")
        here.ws.send_bytes(b"\x00\x20" * 8000)
        here.send("audio_end")
        assert [e for e in here.until("status:idle") if e.startswith("status")] == ["status:idle"]  # a watch shows 思考中 by itself when the finger is lifted
        time.sleep(0.2)
        assert world.turns["asked"] == [] and world.said("a") == world.said("b") == []


def test_a_recording_that_is_given_up_does_not_end_the_answer_at_the_computer(world: World) -> None:
    world.turns["think"] = 0.6
    for give_up in ("interrupt", "too short", "gone"):
        with world.line() as web:
            with world.line("watch") as watch:
                watch.send("audio_start", sample_rate=16000)
                watch.until("status:listening")
                web.send("text", text=give_up)
                web.until("status:thinking")
                if give_up != "gone":
                    watch.now()
                    watch.send("interrupt" if give_up == "interrupt" else "audio_end")
                    assert watch.until("status:idle")[-1] == "status:idle"
            seen = web.until("chat_message:回答")
            assert "clear_audio" not in seen and seen.count("status:idle") == 1 and seen.index("subtitle:回答") < seen.index("status:idle")


def test_a_shake_does_not_push_into_a_recording(world: World) -> None:
    with world.line() as web, world.line("watch") as watch:
        web.send("audio_start", sample_rate=16000)
        web.until("status:listening")
        web.ws.send_bytes(b"\x00\x20" * 8000)
        watch.send("shake")
        watch.send("pet")
        assert not any(e.startswith("status") for e in web.now())
        web.send("audio_end")
        web.until("chat_message:回答")
        assert world.said() == ["說的話", "回答"] and len(world.turns["asked"]) == 1


@pytest.mark.parametrize("way", ["page", "other window"])
def test_a_question_that_waits_is_not_put_to_another_character(world: World, way: str) -> None:
    world.turns.update(think=5, let_go=0.4)  # the answer before it takes a while to stop
    with world.line() as web, world.line() as window:
        web.send("text", text="一")
        web.until("status:thinking")
        web.send("text", text="給 A 的第二句")
        time.sleep(0.1)
        world.turns.update(think=0, let_go=0)
        if way == "page":
            world.client.post("/api/profiles/b/activate")
        else:
            window.send("set_profile", profile_id="b")
        web.until("profile_changed")
        time.sleep(0.4)
        assert world.said("b") == []
        assert world.said("a")[:2] == ["一", "給 A 的第二句"]
        web.send("text", text="給 B 的")
        web.until("chat_message:回答")
        assert world.said("b") == ["給 B 的", "回答"]


@pytest.fixture
def stopping(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Set as soon as somebody has the turn and waits for an answer to stop; whoever comes now has to wait."""
    now, stop = threading.Event(), AppContext.stop_turns

    async def stop_turns(self, *args, **kw):
        now.set()
        return await stop(self, *args, **kw)

    monkeypatch.setattr(AppContext, "stop_turns", stop_turns)
    return now


@pytest.mark.parametrize("way", ["page", "other window"])
def test_a_character_that_is_deleted_meanwhile_is_not_switched_to(world: World, stopping: threading.Event, way: str) -> None:
    world.client.post("/api/profiles/b/activate")
    world.turns.update(think=20, let_go=1.5)  # deleting waits until her answer has stopped, and whoever comes next waits too
    with world.line() as web, world.line() as window:
        web.send("text", text="一")
        web.until("status:thinking")
        stopping.clear()
        gone: list[int] = []
        deleting = threading.Thread(target=lambda: gone.append(world.client.delete("/api/profiles/b").status_code))
        deleting.start()
        assert stopping.wait(5)
        if way == "page":
            assert world.client.post("/api/profiles/b/activate").status_code == 404
        else:
            window.send("set_profile", profile_id="b")
        deleting.join()
        assert gone == [200]
        window.now()  # still connected
        web.now()
        assert world.client.get("/api/profiles").json()["active_id"] == "qianwen"


def test_deleting_the_character_that_was_just_switched_to_tells_everybody(world: World, stopping: threading.Event) -> None:
    world.turns.update(think=20, let_go=1.5)
    with world.line() as web:
        web.send("text", text="一")
        web.until("status:thinking")
        stopping.clear()
        switching = threading.Thread(target=lambda: world.client.post("/api/profiles/b/activate"))
        switching.start()
        assert stopping.wait(5)  # it waits for the answer to stop; until then somebody else is active
        assert world.client.delete("/api/profiles/b").status_code == 200
        switching.join()
        seen: list[str] = []
        web.send("ping")
        while (ev := json.loads(web.ws.receive().get("text") or "{}")).get("type") != "pong":
            seen += [ev["active_id"]] if ev.get("type") == "profile_changed" else []
        assert seen[-1] == world.client.get("/api/profiles").json()["active_id"] != "b"


def test_listening_is_not_announced_after_the_recording_has_ended(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    make, begun = AppContext.make_callbacks, threading.Event()

    def slow(self, *args, **kw):
        callbacks = make(self, *args, **kw)
        clear = callbacks.on_clear_audio

        async def on_clear_audio() -> None:
            begun.set()
            await asyncio.sleep(0.5)  # a slow connection
            await clear()

        callbacks.on_clear_audio = on_clear_audio
        return callbacks

    monkeypatch.setattr(AppContext, "make_callbacks", slow)
    with world.line() as web, world.line("watch") as watch:
        watch.send("audio_start", sample_rate=16000)
        assert begun.wait(5)
        world.client.post("/api/profiles/b/activate")
        time.sleep(0.8)
        assert [e for e in web.now() if e.startswith("status")][-1] == "status:idle"


# ---------------- the keys of a tool source ----------------
def test_the_key_of_a_tool_source_stays_with_its_address(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr("app.mcp_manager._resolve_mcp_servers_path", lambda: tmp_path / "mcp.json")
    mgr = McpManager()
    mgr.create(McpServerCreate(id="home", name="home", transport="http", url="http://a:8123/mcp", headers={"Authorization": "Bearer s", "X-My-Cred": "s2", "Accept": "text/plain"}))
    shown = mgr.list_public()[0]["headers"]
    assert shown == {"Authorization": "***", "X-My-Cred": "***", "Accept": "text/plain"}

    def change(**patch) -> dict[str, str]:
        return asyncio.run(mgr.update("home", McpServerUpdate(**patch))).headers

    whole = {"Authorization": "Bearer s", "X-My-Cred": "s2", "Accept": "text/plain"}
    assert change(url="http://a:8123/other", headers=shown) == whole  # the same place
    assert change(name="other", headers=shown) == whole
    for patch in ({"url": "http://b:8123/mcp", "headers": shown}, {"url": "http://b:8123/mcp"}, {"url": "https://a:8123/mcp", "headers": shown}):
        with pytest.raises(ValueError, match="Authorization"):
            change(**patch)
    assert mgr.get("home").url == "http://a:8123/other"  # nothing was saved
    assert change(url="http://b:8123/mcp", headers={"Authorization": "Bearer new", "Accept": "text/plain"}) == {"Authorization": "Bearer new", "Accept": "text/plain"}
    # By way of the other kind of source
    change(transport="stdio", command="python", args=["-m", "app.mcp_ical_server"])
    with pytest.raises(ValueError, match="Authorization"):
        change(transport="http", url="http://c/mcp", headers={"Authorization": "***"})


# ---- a question by HTTP is one of them (C-53) ----


def by_http(world: World, text: str) -> tuple[threading.Thread, list[dict]]:
    got: list[dict] = []
    t = threading.Thread(target=lambda: got.append(world.client.post("/api/send-text", json={"text": text}).json()))
    t.start()
    until = time.monotonic() + 5
    while not any(text in world.said(who) for who in ("a", "b")) and time.monotonic() < until:  # not a fixed time: a busy computer needs longer
        time.sleep(0.01)
    return t, got


def test_another_character_does_not_answer_what_was_asked_by_http(world: World) -> None:
    world.turns["look_up"] = 1.0
    asking, got = by_http(world, "只跟 a 說的")
    assert world.client.post("/api/profiles/b/activate").status_code == 200
    asking.join(5)
    assert got == [{"ok": False, "error": "回答已中斷"}]
    assert world.turns["asked"] == [] and world.said("a") == ["只跟 a 說的"] and world.said("b") == []


def test_an_answer_by_http_does_not_come_back_after_clearing(world: World) -> None:
    world.turns["think"] = 1.0
    asking, got = by_http(world, "清空之前")
    assert world.client.post("/api/history/clear").status_code == 200
    asking.join(5)
    time.sleep(0.9)
    assert got[0]["ok"] is False and world.said() == []


def test_by_http_or_not_only_one_answer_is_made_at_a_time(world: World) -> None:
    world.turns["until_stopped"] = ("先問的", "第三句")  # 0.6 s were not enough on a busy computer: the next question came after the answer
    with world.line() as web, world.line("watch") as watch:
        asking, got = by_http(world, "先問的")
        web.send("text", text="後問的")
        assert "clear_audio" in watch.until("status:idle")
        web.until("chat_message:回答")
        asking.join(5)
        assert got[0]["ok"] is False and world.turns["most"] == 1 and world.said() == ["先問的", "後問的", "回答"]
        web.send("text", text="第三句")
        world.wait_until_said(4)
        asking, got = by_http(world, "第四句")
        asking.join(5)
        assert got[0]["ok"] is True and world.turns["most"] == 1 and world.said()[3:] == ["第三句", "第四句", "回答"]
