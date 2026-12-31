"""What was said is neither lost nor passed on, also when something goes wrong in the middle (C-60)."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from test_c53_kept_safely import held, talked, world  # noqa: F401
from test_e24_delete_character import add, fill

from app import storage
from app.context import AppContext
from app.memory_store import MemoryStore, parse_extracted_memories
from app.profiles import CharacterProfileCreate
from app.storage import StoreUnavailableError

LOCAL, CLOUD = "http://192.168.1.20:8000/v1", "https://api.example.com/v1"


@pytest.fixture
def store(tmp_path: Path) -> MemoryStore:
    return MemoryStore(tmp_path / "memory.db")


def contents(store: MemoryStore) -> list[str]:
    return sorted(m["content"] for m in store.list_memories())


# ---- which model reads what was said ----


@pytest.mark.parametrize("url", [LOCAL, CLOUD])
def test_deleting_the_model_that_reads_conversations_does_not_send_them_to_a_company(world, url: str) -> None:  # noqa: F811
    client, ctx = world
    client.post("/api/model-profiles", json={"id": "mine", "name": "Mine", "llm_provider": "openai_compat", "llm_base_url": LOCAL, "llm_model": "m"})
    client.post("/api/config", json={"memory_extract_model_profile_id": "mine"})
    client.post("/api/model-profiles/qwen", json={"llm_provider": "openai_compat", "llm_base_url": url, "llm_model": "big", "llm_api_key": "test"})
    assert client.delete("/api/model-profiles/mine").status_code == 200
    assert client.get("/api/config").json()["memory_extract_model_profile_id"] == "none"
    assert ctx.memory_extractor._resolve_extraction_target(ctx.profile_mgr.get("qianwen")) == ("skip", None)


@pytest.mark.parametrize("url, used", [(LOCAL, True), (CLOUD, False)])
def test_a_model_that_cannot_be_used_is_not_replaced_by_one_of_a_company(world, url: str, used: bool) -> None:  # noqa: F811
    """The one that was chosen has no address, or belongs to Muse. The one that comes with it was set up for the cloud."""
    client, ctx = world
    client.post("/api/model-profiles", json={"id": "mine", "name": "Mine", "llm_provider": "openai_compat", "llm_model": "m"})
    ctx.model_mgr.get("mine").llm_base_url = ""
    client.post("/api/config", json={"memory_extract_model_profile_id": "mine"})
    client.post("/api/model-profiles/qwen", json={"llm_provider": "openai_compat", "llm_base_url": url, "llm_model": "big", "llm_api_key": "test"})
    provider, _ = ctx.memory_extractor._resolve_extraction_target(ctx.profile_mgr.get("qianwen"))
    assert provider == ("openai_compat" if used else "skip")


@pytest.mark.parametrize("when", ["while waiting", "while a model reads it"])
@pytest.mark.parametrize("off", ["memory_auto_extract", "memory_enabled"])
def test_switched_off_means_off(world, monkeypatch: pytest.MonkeyPatch, when: str, off: str) -> None:  # noqa: F811
    client, ctx = world
    assert client.post("/api/config", json={"memory_enabled": True, "memory_auto_extract": True}).status_code == 200
    asyncio.run(ctx.hub.add_message("user", "我下個月要搬到台中", profile_id="qianwen"))
    asyncio.run(ctx.hub.add_message("assistant", "我會記得", profile_id="qianwen"))
    asked: list[str] = []

    async def go() -> None:
        started, let_go = asyncio.Event(), asyncio.Event()

        async def answer(prompt: str, *_a, **_kw) -> str:
            asked.append(prompt)
            started.set()
            await let_go.wait()
            return json.dumps([{"scope": "shared", "content": "主人的秘密"}], ensure_ascii=False)

        monkeypatch.setattr(ctx.memory_extractor, "_resolve_extraction_target", lambda *_a, **_kw: ("omlx", None))
        monkeypatch.setattr(ctx.memory_extractor, "_call_omlx_json", answer)
        work = asyncio.create_task(ctx.memory_extractor._debounced_run("qianwen", 0))
        if when == "while a model reads it":
            await asyncio.wait_for(started.wait(), 5)
        setattr(ctx.config_mgr.settings, off, False)
        let_go.set()
        await work

    asyncio.run(go())
    assert len(asked) == (1 if when == "while a model reads it" else 0) and ctx.memory_store.list_memories() == []
    assert ctx.memory_store.extract_progress("qianwen") == ""  # it is still unread


# ---- who may know it ----


@pytest.mark.parametrize("item", ["他的秘密", {"content": "他的秘密"}, {"content": "他的秘密", "scope": None}, {"content": "他的秘密", "scope": ""}])
def test_without_a_word_about_it_only_she_knows(item) -> None:
    assert [m["scope"] for m in parse_extracted_memories(json.dumps([item]), "moon")] == ["moon"]


@pytest.mark.parametrize("first, second", [("shared", "moon"), ("moon", "shared")])
def test_said_twice_the_private_one_counts(first: str, second: str) -> None:
    raw = json.dumps([{"content": "他的秘密", "scope": first}, {"content": "他的秘密。", "scope": second}])
    assert [m["scope"] for m in parse_extracted_memories(raw, "moon")] == ["moon"]


# ---- what somebody wrote stays as it was written ----


def test_what_was_written_by_hand_is_not_changed_by_a_conversation(store: MemoryStore) -> None:
    mine, _ = store.add_memory("我喜歡喝咖啡。", importance=2, embedding=b"\0\0\x80\x3f" * 4, embedding_model="m")
    for text in ("我喜歡喝咖啡", "我最喜歡喝咖啡了"):
        store.add_memory(text, source="auto", importance=5, embedding=b"\0\0\x80\x3f" * 4, embedding_model="m", semantic_dedup_threshold=0.8)
    assert store.list_memories()[-1] == mine or mine in store.list_memories()
    assert contents(store) == ["我喜歡喝咖啡。", "我最喜歡喝咖啡了"]
    store.add_memory("我最喜歡喝咖啡", source="auto", embedding=b"\0\0\x80\x3f" * 4, embedding_model="m", semantic_dedup_threshold=0.8)
    assert len(contents(store)) == 2  # those from conversations are still put together


def test_what_was_changed_by_hand_counts_as_written_by_hand(store: MemoryStore) -> None:
    found, _ = store.add_memory("喜歡茶", source="auto")
    assert store.update_memory(found["id"], content="喜歡綠茶")["source"] == "manual"
    assert store.update_memory(store.add_memory("喜歡狗", source="auto")[0]["id"], kind="core")["source"] == "auto"
    store.add_memory("喜歡綠茶。", source="auto")
    assert contents(store) == ["喜歡狗", "喜歡綠茶"]


@pytest.mark.parametrize(
    "one, other",
    [("不要，停下", "不要停下"), ("No, stop", "No stop"), ("I like coffee", "I do not like coffee"), ("I like coffee", "I don’t like coffee"), ("コーヒーが好き", "コーヒーが好きじゃない"), ("コーヒーを飲みます", "コーヒーを飲みません")],
)
def test_the_opposite_is_not_the_same(store: MemoryStore, one: str, other: str) -> None:
    for text in (one, other):
        store.add_memory(text, source="auto", embedding=b"\0\0\x80\x3f" * 4, embedding_model="m", semantic_dedup_threshold=0.8)
    assert contents(store) == sorted([one, other])


@pytest.mark.parametrize("one, other", [("喜歡貓。", "喜歡貓"), ("喜歡 貓！", "喜歡貓"), ("喜歡貓,狗", "喜歡貓，狗。"), ("雨が降るかもしれない", "雨が降るかも")])
def test_the_same_in_other_words_is_still_one(store: MemoryStore, one: str, other: str) -> None:
    for text in (one, other):
        store.add_memory(text, source="auto", embedding=b"\0\0\x80\x3f" * 4, embedding_model="m", semantic_dedup_threshold=0.8)
    assert len(contents(store)) == 1


def test_what_is_too_long_is_not_cut_off_in_silence(world) -> None:  # noqa: F811
    client, ctx = world
    assert client.post("/api/memories", json={"content": "茶" * 240}).status_code == 200
    made = client.post("/api/memories", json={"content": "茶" * 241})
    assert made.status_code == 400 and "240" in made.json()["detail"]
    mem_id = ctx.memory_store.list_memories()[0]["id"]
    changed = client.patch(f"/api/memories/{mem_id}", json={"content": "水" * 241})
    assert changed.status_code == 400 and "240" in changed.json()["detail"]
    assert contents(ctx.memory_store) == ["茶" * 240]


# ---- deleting: all of it, or nothing ----


class Conn(sqlite3.Connection):
    """A database that is asked to do something and cannot."""

    refuse = ""

    def execute(self, sql: str, *a):
        if Conn.refuse and Conn.refuse in sql:
            raise sqlite3.OperationalError("disk I/O error")
        return super().execute(sql, *a)

    def commit(self) -> None:
        if Conn.refuse == "COMMIT":
            raise sqlite3.OperationalError("database or disk is full")
        super().commit()


def refusing(monkeypatch: pytest.MonkeyPatch, store, what: str) -> None:
    def connect(*_a, **_kw):
        conn = sqlite3.connect(str(store.db_path), factory=Conn, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr(store, "_connect", connect)
    monkeypatch.setattr(Conn, "refuse", what)


@pytest.mark.parametrize("what", ["COMMIT", "DELETE FROM memories_fts"])
def test_when_the_memories_cannot_be_deleted_everything_stays(world, monkeypatch: pytest.MonkeyPatch, what: str) -> None:  # noqa: F811
    client, ctx = world
    moon = add(client, "小月", id="moon")
    fill(client, ctx, moon, rig=False)
    with monkeypatch.context() as m:
        refusing(m, ctx.memory_store, what)
        answer = client.delete(f"/api/profiles/{moon}")
    assert answer.status_code == 500 and "記憶" in answer.json()["detail"]
    assert ctx.affection_store.score_of(moon) == 88
    assert ctx.memory_store.count_private(moon) == 1 and len(ctx.hub.get_history(moon)) == 2
    assert moon in [p["id"] for p in client.get("/api/profiles").json()["profiles"]]
    assert client.delete(f"/api/profiles/{moon}").status_code == 200


def test_a_memory_is_deleted_only_when_its_words_are_gone_everywhere(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    client, ctx = world
    mem_id = client.post("/api/memories", json={"content": "我的秘密"}).json()["memory"]["id"]
    with monkeypatch.context() as m:
        refusing(m, ctx.memory_store, "DELETE FROM memories_fts")
        assert client.delete(f"/api/memories/{mem_id}").status_code == 503
    assert contents(ctx.memory_store) == ["我的秘密"]
    assert client.delete(f"/api/memories/{mem_id}").status_code == 200
    with closing(sqlite3.connect(ctx.memory_store.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0] == 0


@pytest.mark.parametrize("again", [False, True])
def test_nothing_is_kept_for_somebody_who_was_deleted_in_the_meantime(world, monkeypatch: pytest.MonkeyPatch, again: bool) -> None:  # noqa: F811
    client, ctx = world
    add(client, "小月", id="moon")
    ctx.config_mgr.settings.memory_embedding_provider = "omlx"

    async def go() -> int:
        started, let_go = asyncio.Event(), asyncio.Event()

        async def slow(*_a, **_kw):
            started.set()
            await let_go.wait()
            return None, ""

        monkeypatch.setattr(ctx.embedding_client, "embed_one", slow)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(client.app), base_url="http://127.0.0.1") as page:
            work = asyncio.create_task(page.post("/api/memories", json={"content": "只有她知道", "scope": "moon"}))
            await started.wait()
            ctx.forget_character("moon")
            if again:  # another one gets her id
                ctx.profile_mgr.create(CharacterProfileCreate(id="moon", name="新月", model_profile_id="qwen"))
            let_go.set()
            return (await work).status_code

    assert asyncio.run(go()) == 404 and ctx.memory_store.list_memories() == []


# ---- a file that cannot be read at the moment ----


def unreadable(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    for what in ("read_text", "read_bytes"):
        real = getattr(Path, what)

        def refuse(path: Path, *a, real=real, **kw):
            if path.name in names:
                raise PermissionError(13, "The process cannot access the file")
            return real(path, *a, **kw)

        monkeypatch.setattr(Path, what, refuse)


def test_a_conversation_that_cannot_be_read_is_not_written_over(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    client, ctx = world
    folder = talked(ctx)
    files = [f"{kind}_qianwen.json" for kind in ("history", "spoken", "summary")]
    before = {name: (folder / name).read_bytes() for name in files}
    again = AppContext()
    for kept in (again.hub._histories, again.hub._spoken, again.hub._summaries):
        kept.clear()
    with monkeypatch.context() as m:
        unreadable(m, *files)
        asyncio.run(again.hub.add_message("user", "再說一句", profile_id="qianwen"))
        asyncio.run(again.hub.add_message("assistant", "好", profile_id="qianwen"))
        again.hub.set_session_summary("qianwen", "只知道最後一句")
        assert again.hub.unsaved == {"qianwen"} and [x["text"] for x in again.hub.get_history("qianwen")] == ["再說一句", "好"]
    assert {name: (folder / name).read_bytes() for name in files} == before
    asyncio.run(again.hub.add_message("user", "第三句", profile_id="qianwen"))
    asyncio.run(again.hub.add_message("assistant", "嗯", profile_id="qianwen"))
    texts = [x["text"] for x in json.loads((folder / files[0]).read_text(encoding="utf-8"))]
    assert texts[0] == "我的秘密" and texts[2:] == ["再說一句", "好", "第三句", "嗯"] and not again.hub.unsaved
    first = next(iter(json.loads(before[files[1]])))
    assert first in json.loads((folder / files[1]).read_text(encoding="utf-8"))
    assert again.hub.get_session_summary("qianwen")["summary"] == "聊過秘密"
    assert not list(folder.glob("*.corrupt-*"))


@pytest.mark.parametrize("name", ["profiles.json", "model_profiles.json", "runtime_config.json"])
def test_it_does_not_start_with_nothing_when_a_file_cannot_be_read(world, monkeypatch: pytest.MonkeyPatch, name: str) -> None:  # noqa: F811
    client, ctx = world
    ctx.profile_mgr._save()
    file = ctx.rig_mgr._dir.parent / name
    before = file.read_bytes()
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)
    with monkeypatch.context() as m:
        unreadable(m, name)
        with pytest.raises(OSError):
            AppContext()
    assert file.read_bytes() == before and not list(file.parent.glob("*.corrupt-*"))


def test_muse_that_cannot_be_read_is_only_not_connected(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    client, ctx = world
    ctx.muse_client.pairing_path.parent.mkdir(parents=True, exist_ok=True)
    ctx.muse_client.pairing_path.write_text(json.dumps({"access_token": "a", "refresh_token": "b"}), encoding="utf-8")
    assert ctx.muse_client.is_paired()
    with monkeypatch.context() as m:
        unreadable(m, ctx.muse_client.pairing_path.name)
        assert not ctx.muse_client.is_paired()
    assert ctx.muse_client.is_paired()


def test_a_file_that_is_in_use_for_a_moment_is_read_a_moment_later(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    file, real, asked = tmp_path / "x.json", Path.read_bytes, []
    file.write_text("[1]", encoding="utf-8")

    def busy(path: Path) -> bytes:
        asked.append(path)
        if len(asked) < 3:
            raise PermissionError(13, "The process cannot access the file")
        return real(path)

    monkeypatch.setattr(Path, "read_bytes", busy)
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)
    assert storage.load_json_safe(file) == ([1], False) and len(asked) == 3


# ---- what was left behind when it is started again ----


def test_the_only_whole_copy_survives_half_a_file(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """Clearing fails, putting it back fails as well, and the disk is full in the middle of writing over it."""
    client, ctx = world
    folder = talked(ctx)
    names = [f"{kind}_qianwen.json" for kind in ("history", "summary", "spoken")]
    before = {name: (folder / name).read_bytes() for name in names}
    for name in names:
        (folder / name).replace(folder / f".{name}.1.abcd.tmp")
        (folder / name).write_bytes(before[name][:20])
    again = AppContext().hub
    assert len(again.get_history("qianwen")) == 2 and again.get_session_summary("qianwen")["summary"] == "聊過秘密"
    assert {name: (folder / name).read_bytes() for name in names} == before and not list(folder.glob(".*.tmp"))


@pytest.mark.parametrize("busy", ["history_qianwen.json", ".history_qianwen.json.1.abcd.tmp"])
def test_nothing_is_thrown_away_while_the_conversation_cannot_be_read(world, monkeypatch: pytest.MonkeyPatch, busy: str) -> None:  # noqa: F811
    client, ctx = world
    folder = talked(ctx)
    for kind in ("history", "summary", "spoken"):
        name = f"{kind}_qianwen.json"
        (folder / f".{name}.1.abcd.tmp").write_bytes((folder / name).read_bytes())
        if kind != "history" or busy.startswith("."):
            (folder / name).unlink()
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)
    with monkeypatch.context() as m:
        unreadable(m, busy)
        AppContext()
    assert len(list(folder.glob(".*.tmp"))) == 3
    again = AppContext().hub
    assert len(again.get_history("qianwen")) == 2 and again.get_session_summary("qianwen")["summary"] == "聊過秘密"
    assert not list(folder.glob(".*.tmp"))


@pytest.mark.parametrize("ends", ["clear", "delete"])
def test_what_was_deleted_does_not_come_back_when_a_copy_could_not_be_removed(world, monkeypatch: pytest.MonkeyPatch, ends: str) -> None:  # noqa: F811
    client, ctx = world
    moon = add(client, "小月", id="moon")
    fill(client, ctx, moon, rig=False)
    folder, real = ctx.rig_mgr._dir.parent, Path.unlink

    def stuck(path: Path, *a, **kw) -> None:
        if path.name.endswith(".tmp"):
            raise PermissionError(13, "The process cannot access the file")
        real(path, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", stuck)
        done = client.post(f"/api/history/clear?profile_id={moon}") if ends == "clear" else client.delete(f"/api/profiles/{moon}")
        assert done.status_code == 200
    assert list(folder.glob(".*.tmp"))
    if ends == "clear":  # and they go on talking
        asyncio.run(ctx.hub.add_message("user", "新的一句", profile_id=moon))
    else:  # and another one gets her id
        add(client, "新月", id="moon")
    again = AppContext().hub
    assert [m["text"] for m in again.get_history(moon)] == (["新的一句"] if ends == "clear" else [])
    assert again.get_session_summary(moon)["summary"] == "" and not list(folder.glob(".*_moon.json.*"))


def test_held_files_are_what_these_tests_take_them_for(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    client, ctx = world
    folder = talked(ctx)
    held(monkeypatch, "history_qianwen.json")
    with pytest.raises(StoreUnavailableError):
        asyncio.run(ctx.hub.clear_history("qianwen"))
    assert (folder / "history_qianwen.json").exists()


# ---- the watch ----


def test_an_old_heart_rate_is_not_told_as_a_new_one(world) -> None:  # noqa: F811
    client, ctx = world
    tracker = ctx.telemetry_tracker
    tracker.update(heart_rate=115, now_ts=1000.0)
    assert tracker.public_dict(now_ts=1000.0)["heart_rate"] == 115
    tracker.update(heart_rate=115, heart_rate_age=1200, steps=10, now_ts=2200.0)  # the same one again
    assert tracker.public_dict(now_ts=2200.0)["heart_rate"] is None
    tracker.update(heart_rate=80, heart_rate_age=60, now_ts=2200.0)
    assert tracker.public_dict(now_ts=2200.0)["heart_rate"] == 80 and tracker.public_dict(now_ts=3050.0)["heart_rate"] is None
    for nonsense in (None, "x", True, float("nan"), -50):  # as from an older watch app
        tracker.update(heart_rate=90, heart_rate_age=nonsense, now_ts=5000.0)
        assert tracker.public_dict(now_ts=5000.0)["heart_rate"] == 90


@pytest.mark.parametrize("what", ["another character", "a fresh start"])
def test_the_watch_hears_that_nobody_listens_to_it_any_more(world, what: str) -> None:  # noqa: F811
    client, _ = world
    with client.websocket_connect("/ws/watch") as watch:
        while watch.receive_json()["type"] != "welcome":
            pass
        watch.send_json({"type": "audio_start", "sample_rate": 16000})
        while (msg := watch.receive_json()).get("state") != "listening":
            pass
        done = client.post("/api/profiles/gemini/activate" if what == "another character" else "/api/history/clear")
        assert done.status_code == 200
        seen = []
        while (msg := watch.receive_json())["type"] != "status":
            seen.append(msg["type"])
        assert seen[0] == "recording_dropped" and msg["state"] == "idle"
