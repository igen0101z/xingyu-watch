"""A deleted character takes along what is only hers (E-24)."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from art_source import put_drawing
from fastapi.testclient import TestClient
from test_c53_kept_safely import held

from app import storage
from app.context import AppContext
from app.main import create_app
from app.profiles import CharacterProfileCreate



@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):
    seen: list[AppContext] = []
    start = AppContext.__init__

    def init(self, *a, **kw) -> None:
        start(self, *a, **kw)
        seen.append(self)

    monkeypatch.setattr(AppContext, "__init__", init)
    app = create_app()
    with TestClient(app) as client:
        client.post("/api/config", json={"memory_embedding_provider": "none", "memory_auto_extract": False})
        yield client, seen[-1]


def add(client: TestClient, name: str, **more) -> str:
    return client.post("/api/profiles", json={"name": name, "model_profile_id": "qwen", **more}).json()["profile"]["id"]


def fill(client: TestClient, ctx: AppContext, pid: str, *, rig: bool = True) -> None:
    for role, text in (("user", "我的秘密"), ("assistant", "我會記得")):
        asyncio.run(ctx.hub.add_message(role, text, profile_id=pid))
    ctx.hub.set_session_summary(pid, "聊過秘密", summarized_up_to_id="x", added_count=2)
    client.post(f"/api/affection/{pid}", json={"score": 88})
    client.post("/api/memories", json={"content": f"只有{pid}知道", "scope": pid})
    ctx.memory_store.save_extract_progress(pid, "x")
    if rig:
        put_drawing(ctx.rig_mgr.folder, pid)


def traces(ctx: AppContext, pid: str) -> list[str]:
    """Everywhere in the data folder where the id still appears."""
    data = ctx.rig_mgr._dir.parent
    found = [str(p.relative_to(data)) for p in data.rglob("*") if pid in p.name]
    found += [p.name for p in data.glob("*.json") if f'"{pid}"' in p.read_text(encoding="utf-8")]
    for db in data.glob("*.db"):
        with sqlite3.connect(db) as conn:
            for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE '%_fts%'").fetchall():
                if any(pid in map(str, row) for row in conn.execute(f'SELECT * FROM "{table}"')):
                    found.append(f"{db.name}:{table}")
    return found


def left(ctx: AppContext, pid: str) -> list[str]:
    """The same without what is meant to stay: her voice and her drawing may carry her id."""
    return [t for t in traces(ctx, pid) if t not in ("voice_profiles.json", str(Path("rigs") / pid))]


def test_everything_that_is_hers_goes_and_nothing_else(world) -> None:
    client, ctx = world
    moon, star = add(client, "小月", id="moon"), add(client, "小星", id="star")
    fill(client, ctx, moon)
    fill(client, ctx, star)
    client.post("/api/memories", json={"content": "大家都知道", "scope": "shared"})
    voices, models = client.get("/api/voice-profiles").json(), client.get("/api/model-profiles").json()
    assert client.get("/api/profiles/moon/belongings").json() == {"messages": 2, "affection": 88, "memories": 1}
    assert client.get("/api/profiles/nobody/belongings").status_code == 404
    assert traces(ctx, moon)

    assert client.delete("/api/profiles/moon").status_code == 200
    assert left(ctx, moon) == []
    assert ctx.rig_mgr.get_rig(moon) is not None  # a drawing may be used by somebody else, and is not made again
    assert [m["content"] for m in client.post("/api/memories/search", json={"query": "只有", "by_meaning": False}).json()["memories"]] == ["只有star知道"]
    assert {m["content"] for m in client.get("/api/memories").json()["memories"]} == {"只有star知道", "大家都知道"}
    assert client.get("/api/profiles/star/belongings").json() == {"messages": 2, "affection": 88, "memories": 1}
    assert len(client.get("/api/model-profiles").json()["model_profiles"]) == len(models["model_profiles"])
    assert len(client.get("/api/voice-profiles").json()["voice_profiles"]) == len(voices["voice_profiles"])

    assert add(client, "小月", id="moon") == "moon"  # starts from nothing
    assert client.get("/api/history?profile_id=moon").json()["messages"] == []
    new = next(p for p in client.get("/api/profiles").json()["profiles"] if p["id"] == "moon")
    assert new["affection"]["score"] == 20


def test_a_tool_that_was_only_for_her_does_not_become_one_for_all(world) -> None:
    client, ctx = world
    moon = add(client, "小月", id="moon")
    for sid, who in (("only", ["moon"]), ("two", ["moon", "qianwen"]), ("all", [])):
        client.post("/api/mcp/servers", json={"id": sid, "name": sid, "transport": "http", "url": "http://x/mcp", "allowed_profiles": who})
    client.delete(f"/api/profiles/{moon}")
    assert {s.id: s.allowed_profiles for s in ctx.mcp_mgr._servers.values()} == {"only": ["__none__"], "two": ["qianwen"], "all": []}


PARTS = {
    "history_moon.json": "對話紀錄", "summary_moon.json": "對話紀錄", "affection.db": "好感度", "memory.db": "記憶",
    "mcp_servers.json": "工具的使用權限", "profiles.json": "角色清單",
}


@pytest.mark.parametrize("busy", PARTS)
def test_when_one_part_fails_everything_stays(world, monkeypatch: pytest.MonkeyPatch, busy: str) -> None:
    """Another program has one of the files open."""
    client, ctx = world
    folder = ctx.rig_mgr._dir.parent
    moon = add(client, "小月", id="moon")
    fill(client, ctx, moon)
    client.post("/api/mcp/servers", json={"id": "only", "name": "only", "transport": "http", "url": "http://x/mcp", "allowed_profiles": ["moon"]})
    client.post("/api/profiles/moon/activate")

    def now() -> tuple:
        pages = [client.get(p).json() for p in ("/api/profiles/moon/belongings", "/api/profiles", "/api/history?profile_id=moon", "/api/memories")]
        files = {p.name: p.read_bytes() for p in folder.glob("*.json")}
        return pages, ctx.hub.get_session_summary(moon)["summary"], ctx.memory_store.extract_progress(moon), ctx.mcp_mgr._servers["only"].allowed_profiles, files

    before = now()
    assert before[0][0] == {"messages": 2, "affection": 88, "memories": 1}
    with client.websocket_connect("/ws/monitor") as web:
        while web.receive_json()["type"] != "welcome":
            pass
        with monkeypatch.context() as m, closing(sqlite3.connect(folder / busy if busy.endswith(".db") else ":memory:")) as other:
            other.execute("BEGIN IMMEDIATE")
            held(m, busy)
            answer = client.delete("/api/profiles/moon")
        assert answer.status_code == 500 and answer.json()["detail"] == f"無法刪除{PARTS[busy]}，角色已保留，請再試一次"
        assert now() == before and not list(folder.glob(".*.tmp"))
        client.post("/api/config", json={"memory_auto_extract": False})
        told = []
        while not told or told[-1]["type"] != "config_updated":
            told.append(web.receive_json())
        assert "history_cleared" not in [msg["type"] for msg in told]  # it is still there
    assert client.delete("/api/profiles/moon").status_code == 200
    assert left(ctx, moon) == [] and client.delete("/api/profiles/moon").status_code == 404


def test_a_score_is_named_before_deleting_also_while_affection_is_switched_off(world) -> None:
    client, ctx = world
    fill(client, ctx, add(client, "小月", id="moon"))
    client.post("/api/config", json={"affection_enabled": False})
    assert client.get("/api/profiles/moon/belongings").json()["affection"] == 88


def test_work_in_the_background_writes_nothing_afterwards(world, monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctx = world
    moon = add(client, "小月", id="moon")
    fill(client, ctx, moon, rig=False)

    async def go() -> None:
        started, let_go = asyncio.Event(), asyncio.Event()

        async def slow(*a, **kw):
            started.set()
            await let_go.wait()
            return json.dumps([{"scope": "moon", "kind": "note", "content": "刪掉之後才寫的", "importance": 3}])

        for name in ("_call_omlx_json", "_call_openai_compat_json", "_call_gemini_json", "_call_anthropic_json"):
            monkeypatch.setattr(ctx.memory_extractor, name, slow)
        work = asyncio.create_task(ctx.memory_extractor.extract_recent("moon", force=True))
        await started.wait()
        ctx.forget_character("moon")
        let_go.set()
        await work

    asyncio.run(go())
    assert ctx.memory_store.count_private("moon") == 0
    assert left(ctx, moon) == []


def test_another_one_with_her_id_does_not_get_her_answer(world, monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctx = world
    fill(client, ctx, add(client, "小月", id="moon"), rig=False)
    asked: list[str] = []

    async def go() -> None:
        started, let_go = asyncio.Event(), asyncio.Event()

        async def slow(prompt: str, *a, **kw) -> str:
            asked.append(prompt)
            started.set()
            await let_go.wait()
            return json.dumps([{"scope": "moon", "kind": "note", "content": "主人搬到台中了" if "台中" in prompt else "主人的秘密", "importance": 3}], ensure_ascii=False)

        for name in ("_call_omlx_json", "_call_openai_compat_json", "_call_gemini_json", "_call_anthropic_json"):
            monkeypatch.setattr(ctx.memory_extractor, name, slow)
        old = asyncio.create_task(ctx.memory_extractor.extract_now("moon"))
        await started.wait()
        ctx.forget_character("moon")
        ctx.profile_mgr.create(CharacterProfileCreate(id="moon", name="新月", model_profile_id="qwen"))
        for role, text in (("user", "我搬到台中了"), ("assistant", "恭喜")):
            await ctx.hub.add_message(role, text, profile_id="moon")
        new = asyncio.create_task(ctx.memory_extractor.extract_now("moon"))
        await asyncio.sleep(0.05)
        let_go.set()
        assert (await old)["added"] == [] and [m["content"] for m in (await new)["added"]] == ["主人搬到台中了"]

    asyncio.run(go())
    assert len(asked) == 2 and ctx.memory_store.count_private("moon") == 1


def test_an_answer_that_comes_after_deleting_is_not_kept(world, monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctx = world
    moon = add(client, "小月", id="moon")
    client.post(f"/api/profiles/{moon}/activate")

    class Slow:
        name = "omlx"

        async def handle_text_turn(self, text, history, callbacks):
            gone = await asyncio.to_thread(client.delete, "/api/profiles/moon")  # a request of its own
            assert gone.status_code == 200
            return "太晚了", "happy"

    monkeypatch.setattr(ctx, "active_engine", Slow)
    assert client.post("/api/send-text", json={"text": "嗨"}).json() == {"ok": False, "error": "回答已中斷"}
    assert left(ctx, moon) == []


def test_a_question_that_was_just_asked_is_not_written_down_again(world, monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctx = world
    moon = add(client, "小月", id="moon")
    client.post(f"/api/profiles/{moon}/activate")

    async def look_up(*a, **kw):
        await asyncio.sleep(5)

    monkeypatch.setattr(ctx, "memory_block_for_async", look_up)
    with client.websocket_connect("/ws/monitor") as web:
        web.send_json({"type": "text", "text": "還沒寫進紀錄的"})
        time.sleep(0.2)
        assert client.delete("/api/profiles/moon").status_code == 200
        time.sleep(0.2)
    assert left(ctx, moon) == []


def test_ids_with_something_left_from_earlier_are_not_given_out(world) -> None:
    client, ctx = world
    fill(client, ctx, "qwen", rig=False)  # as a character without a Latin name got it, before deleting took everything along
    first = add(client, "小月")
    assert first == "qwen_2"
    assert add(client, "自己取的", id="qwen") == "qwen"  # whoever writes the id means it
    fill(client, ctx, "grok", rig=False)
    assert add(client, "格蘿絲", model_profile_id="qwen", id="grok") == "grok"


def test_what_she_said_aloud_is_something_left_from_earlier_too(world, isolate_gateway_data_dir: Path) -> None:
    client, _ = world
    (isolate_gateway_data_dir / "spoken_qwen.json").write_text("{}", encoding="utf-8")
    assert add(client, "小月") == "qwen_2"


def test_a_summary_alone_is_something_left_from_earlier_too(world) -> None:
    client, ctx = world
    ctx.hub.set_session_summary("qwen", "以前聊過的事", summarized_up_to_id="x", added_count=2)
    assert add(client, "小月") == "qwen_2"


def test_when_the_list_of_characters_cannot_be_written_she_stays_and_it_can_be_tried_again(world, monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctx = world
    moon = add(client, "小月", id="moon")
    order = [p["id"] for p in client.get("/api/profiles").json()["profiles"]]
    client.post(f"/api/profiles/{moon}/activate")
    write = storage.atomic_write_json

    def full_disk(path, payload) -> None:
        if path.name == "profiles.json":
            raise OSError("No space left on device")
        write(path, payload)

    monkeypatch.setattr(storage, "atomic_write_json", full_disk)
    r = client.delete("/api/profiles/moon")
    assert r.status_code == 500 and "無法刪除角色清單" in r.json()["detail"]
    monkeypatch.setattr(storage, "atomic_write_json", write)
    now = client.get("/api/profiles").json()
    assert [p["id"] for p in now["profiles"]] == order and now["active_id"] == moon
    assert client.delete("/api/profiles/moon").status_code == 200
    assert client.get("/api/profiles").json()["active_id"] == "qianwen"


def test_the_console_does_not_keep_listening_when_deleting_fails(world, monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctx = world
    moon = add(client, "小月", id="moon")
    client.post(f"/api/profiles/{moon}/activate")
    monkeypatch.setattr(ctx.memory_store, "forget", lambda *_a, **_k: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    with client.websocket_connect("/ws/monitor") as web, client.websocket_connect("/ws/watch") as watch:
        watch.send_json({"type": "audio_start", "sample_rate": 16000})
        states: list[str] = []
        while "listening" not in states:
            states += [e.get("state") for e in [web.receive_json()] if e["type"] == "status"]
        assert client.delete("/api/profiles/moon").status_code == 500
        web.send_json({"type": "ping"})
        while (ev := web.receive_json())["type"] != "pong":
            states += [ev["state"]] if ev["type"] == "status" else []
        assert states[-1] == "idle"
