"""What was deleted is gone, and what was not deleted is there, also after the next start (C-63)."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from test_c53_kept_safely import talked, world  # noqa: F401
from test_c60_kept_and_private import LOCAL, Conn, contents, refusing, store, unreadable  # noqa: F401
from test_e24_delete_character import add, fill

from app import storage
from app.context import AppContext
from app.memory_store import MemoryStore, parse_extracted_memories
from app.storage import StoreUnavailableError

CLOUD = "https://api.example.com/v1"


def texts(hub, name: str = "qianwen") -> list[str]:
    return [m["text"] for m in hub.get_history(name)]


def put_aside(folder: Path, name: str = "qianwen", kinds: tuple[str, ...] = ("history", "summary", "spoken")) -> None:
    """As after a power cut in the middle of clearing: the files are there, but under other names."""
    for kind in kinds:
        (folder / f"{kind}_{name}.json").replace(folder / f".{kind}_{name}.json.1.abcd.tmp")


# ---- the only copy ----


def test_talking_on_does_not_replace_a_copy_that_is_in_use(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    client, ctx = world
    folder = talked(ctx)
    before = texts(ctx.hub)
    put_aside(folder)
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)
    with monkeypatch.context() as m:
        unreadable(m, ".history_qianwen.json.1.abcd.tmp")
        again = AppContext()
        asyncio.run(again.hub.add_message("user", "再說一句", profile_id="qianwen"))
        assert again.hub.unsaved == {"qianwen"}  # and the console says so
        third = AppContext()  # started again, and still in use
        assert texts(third.hub) == [] and not (folder / "history_qianwen.json").exists()
    assert texts(AppContext().hub) == before
    assert texts(again.hub) == [*before, "再說一句"] and not again.hub.unsaved
    assert texts(AppContext().hub) == [*before, "再說一句"]
    assert again.hub.get_session_summary("qianwen")["summary"] == "聊過秘密" and not list(folder.glob(".*.tmp"))


@pytest.mark.parametrize("instead", ["{}", '{"a": 1}', "null", "[1, 2]", '[{"role": "user"}]'])
def test_a_file_with_something_else_in_it_does_not_count_as_the_conversation(world, instead: str) -> None:  # noqa: F811
    client, ctx = world
    folder = talked(ctx)
    before = texts(ctx.hub)
    put_aside(folder)
    (folder / "history_qianwen.json").write_text(instead, encoding="utf-8")
    (folder / "summary_qianwen.json").write_text("[]", encoding="utf-8")
    again = AppContext().hub
    assert texts(again) == before and again.get_session_summary("qianwen")["summary"] == "聊過秘密"


def test_of_two_copies_the_older_one_does_not_win_because_the_newer_one_is_in_use(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    client, ctx = world
    folder = talked(ctx)
    before = texts(ctx.hub)
    old = folder / ".history_qianwen.json.1.0000.tmp"
    old.write_text(json.dumps([{"role": "user", "text": "很久以前", "timestamp": 1}]), encoding="utf-8")
    storage.os.utime(old, (1, 1))
    put_aside(folder)
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)
    with monkeypatch.context() as m:
        unreadable(m, ".history_qianwen.json.1.abcd.tmp")
        assert texts(AppContext().hub) == []
    assert texts(AppContext().hub) == before


def test_what_was_said_meanwhile_is_saved_as_soon_as_the_file_can_be_read(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """Also when nothing more is said, and somebody only looks at the page."""
    client, ctx = world
    folder = talked(ctx)
    before = texts(ctx.hub)
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)
    with monkeypatch.context() as m:
        unreadable(m, "history_qianwen.json")
        again = AppContext()
        asyncio.run(again.hub.add_message("user", "再說一句", profile_id="qianwen"))
    assert texts(again.hub) == [*before, "再說一句"] and not again.hub.unsaved
    assert len(json.loads((folder / "history_qianwen.json").read_text(encoding="utf-8"))) == 3


# ---- what was cleared or deleted ----


def stuck(m: pytest.MonkeyPatch, *, notes: bool = False) -> None:
    """Copies cannot be removed. With `notes`, no new file can be made either."""
    remove, touch = Path.unlink, Path.touch

    def unlink(path: Path, *a, **kw) -> None:
        if path.name.endswith(".tmp"):
            raise PermissionError(13, "The process cannot access the file")
        remove(path, *a, **kw)

    def make(path: Path, *a, **kw) -> None:
        if notes and path.name.endswith((".gone", ".going")):
            raise PermissionError(13, "Access is denied")
        touch(path, *a, **kw)

    m.setattr(Path, "unlink", unlink)
    m.setattr(Path, "touch", make)


@pytest.mark.parametrize("ends", ["clear", "delete"])
@pytest.mark.parametrize("kind", ["summary", "history", "spoken"])
def test_a_copy_from_an_earlier_start_does_not_come_back(world, monkeypatch: pytest.MonkeyPatch, ends: str, kind: str) -> None:  # noqa: F811
    client, ctx = world
    moon = add(client, "小月", id="moon")
    fill(client, ctx, moon, rig=False)
    folder = ctx.rig_mgr._dir.parent
    left = folder / f".{kind}_moon.json.1.abcd.tmp"
    left.write_bytes(b'{"summary": "\xe8\x88\x8a\xe7\x9a\x84"}' if kind == "summary" else json.dumps([{"role": "user", "text": "舊的", "timestamp": 1}]).encode() if kind == "history" else b'{"a": {"lines": []}}')
    with monkeypatch.context() as m:
        stuck(m)
        done = client.post("/api/history/clear?profile_id=moon") if ends == "clear" else client.delete("/api/profiles/moon")
        assert done.status_code == 200
    assert left.exists()
    if ends == "clear":
        asyncio.run(ctx.hub.add_message("user", "新的一句", profile_id=moon))
    else:
        add(client, "新月", id="moon")
    again = AppContext().hub
    assert texts(again, moon) == (["新的一句"] if ends == "clear" else [])
    assert again.get_session_summary(moon)["summary"] == "" and not list(folder.glob(".*_moon.json.*"))


@pytest.mark.parametrize("ends", ["clear", "delete"])
def test_when_nothing_can_be_removed_or_noted_nothing_is_said_to_be_gone(world, monkeypatch: pytest.MonkeyPatch, ends: str) -> None:  # noqa: F811
    client, ctx = world
    moon = add(client, "小月", id="moon")
    fill(client, ctx, moon, rig=False)
    folder = ctx.rig_mgr._dir.parent
    before = {p.name: p.read_bytes() for p in folder.glob("*_moon.json")}
    with monkeypatch.context() as m:
        stuck(m, notes=True)
        done = client.post("/api/history/clear?profile_id=moon") if ends == "clear" else client.delete("/api/profiles/moon")
        assert done.status_code >= 500 and done.json()["detail"]
    assert {p.name: p.read_bytes() for p in folder.glob("*_moon.json")} == before
    assert len(texts(ctx.hub, moon)) == 2 and ctx.affection_store.score_of(moon) == 88
    assert moon in [p["id"] for p in client.get("/api/profiles").json()["profiles"]]
    assert len(texts(AppContext().hub, moon)) == 2


def test_an_id_with_a_copy_that_could_not_be_removed_is_not_given_to_another_one(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    client, ctx = world
    folder = ctx.rig_mgr._dir.parent
    (folder / ".history_moon.json.1.abcd.tmp").write_text(json.dumps([{"role": "user", "text": "舊的", "timestamp": 1}]), encoding="utf-8")
    assert ctx.has_leftovers("moon")
    (folder / ".history_moon.json.1.abcd.tmp.gone").touch()
    assert not ctx.has_leftovers("moon")


# ---- which model reads what was said ----


def test_a_model_that_nobody_chose_does_not_read_conversations_later_either(world) -> None:  # noqa: F811
    """It runs at home when the chosen one is deleted, and is set up for a company afterwards."""
    client, ctx = world
    client.post("/api/model-profiles", json={"id": "mine", "name": "Mine", "llm_provider": "openai_compat", "llm_base_url": LOCAL, "llm_model": "m"})
    client.post("/api/config", json={"memory_extract_model_profile_id": "mine"})
    client.post("/api/model-profiles/qwen", json={"llm_provider": "openai_compat", "llm_base_url": LOCAL, "llm_model": "big", "llm_api_key": "test"})
    assert client.delete("/api/model-profiles/mine").status_code == 200
    client.post("/api/model-profiles/qwen", json={"llm_base_url": CLOUD, "llm_api_key": "test"})
    assert ctx.memory_extractor._resolve_extraction_target(ctx.profile_mgr.get("qianwen"))[0] == "skip"


def test_no_model_can_have_the_name_that_stands_for_none(world) -> None:  # noqa: F811
    client, ctx = world
    made = client.post("/api/model-profiles", json={"id": "none", "name": "None", "llm_provider": "openai_compat", "llm_base_url": LOCAL, "llm_model": "m"})
    assert made.status_code == 200 and made.json()["model_profile"]["id"] not in ("none", "")


# ---- switched off ----


@pytest.mark.parametrize("what", ["switched off", "cleared", "deleted"])
def test_nothing_goes_to_the_service_that_compares_when_it_is_not_wanted_any_more(world, monkeypatch: pytest.MonkeyPatch, what: str) -> None:  # noqa: F811
    client, ctx = world
    add(client, "小月", id="moon")
    assert client.post("/api/config", json={"memory_enabled": True, "memory_auto_extract": True}).status_code == 200
    asyncio.run(ctx.hub.add_message("user", "我下個月要搬到台中", profile_id="moon"))
    asyncio.run(ctx.hub.add_message("assistant", "我會記得", profile_id="moon"))
    sent: list = []

    async def answer(*_a, **_kw) -> str:
        if what == "switched off":
            ctx.config_mgr.settings.memory_auto_extract = False
        elif what == "cleared":
            await ctx.hub.clear_history("moon")
        else:
            ctx.forget_character("moon")
        return json.dumps([{"scope": "shared", "content": "主人的秘密"}], ensure_ascii=False)

    async def embed(wanted, **_kw):
        sent.extend(wanted)
        return [None] * len(wanted), ""

    monkeypatch.setattr(ctx.memory_extractor, "_resolve_extraction_target", lambda *_a, **_kw: ("omlx", None))
    monkeypatch.setattr(ctx.memory_extractor, "_call_omlx_json", answer)
    monkeypatch.setattr(ctx.embedding_client, "embed_batch", embed)
    asyncio.run(ctx.memory_extractor.extract_recent("moon"))
    assert sent == [] and ctx.memory_store.list_memories() == []


# ---- who may know it ----


def test_written_in_two_scripts_it_is_the_same_secret(store: MemoryStore) -> None:  # noqa: F811
    raw = json.dumps([{"content": "我喜欢喝茶", "scope": "shared"}, {"content": "我喜歡喝茶", "scope": "moon"}], ensure_ascii=False)
    assert [m["scope"] for m in parse_extracted_memories(raw, "moon")] == ["moon"]


@pytest.mark.parametrize("text", ["我喜歡喝茶。", "我喜欢喝茶"])
def test_what_only_she_knows_is_not_told_to_everybody_later(store: MemoryStore, text: str) -> None:  # noqa: F811
    mine, _ = store.add_memory("我喜歡喝茶", scope="moon", source="auto")
    found, new = store.add_memory(text, scope="shared", source="auto", found_by="moon")
    assert (found["id"], found["scope"], new) == (mine["id"], "moon", False) and len(store.list_memories()) == 1
    # another one heard it herself, and does not know that it was a secret with somebody else
    assert store.add_memory(text, scope="shared", source="auto", found_by="sun")[1] is True


def test_what_turns_out_to_be_a_secret_is_not_known_to_everybody_any_more(store: MemoryStore) -> None:  # noqa: F811
    first, _ = store.add_memory("我喜歡喝茶", source="auto", found_by="sun")
    found, new = store.add_memory("我喜歡喝茶", scope="moon", source="auto", found_by="moon")
    assert (found["id"], found["scope"], new) == (first["id"], "moon", False)
    assert [(m["scope"], m["content"]) for m in store.list_memories()] == [("moon", "我喜歡喝茶")]
    with closing(sqlite3.connect(store.db_path)) as conn:
        assert conn.execute("SELECT scope FROM memories_fts").fetchall() == [("moon",)]


def test_what_somebody_wrote_for_everybody_stays_for_everybody(store: MemoryStore) -> None:  # noqa: F811
    mine, _ = store.add_memory("我喜歡喝茶")
    assert store.add_memory("我喜歡喝茶。", scope="moon", source="auto", found_by="moon") == (mine, False)
    assert store.add_memory("我喜歡喝茶", scope="moon")[1] is True  # by hand both can be written


# ---- the index ----


@pytest.mark.parametrize("how", ["a character", "one memory"])
def test_an_index_that_failed_at_the_start_still_has_the_words(world, monkeypatch: pytest.MonkeyPatch, how: str) -> None:  # noqa: F811
    client, ctx = world
    moon = add(client, "小月", id="moon")
    fill(client, ctx, moon, rig=False)
    mem_id = ctx.memory_store.list_memories(scope=moon)[0]["id"]
    path = f"/api/profiles/{moon}" if how == "a character" else f"/api/memories/{mem_id}"

    def in_index() -> int:
        with closing(sqlite3.connect(ctx.memory_store.db_path)) as conn:
            return conn.execute("SELECT COUNT(*) FROM memories_fts WHERE rowid = ?", (mem_id,)).fetchone()[0]

    with monkeypatch.context() as m:
        refusing(m, ctx.memory_store, "memories_fts")
        ctx.memory_store._initialized_path = None
        assert ctx.memory_store.count_private(moon) == 1 and not ctx.memory_store._fts_available
        assert client.delete(path).status_code >= 500
    assert ctx.memory_store.count_private(moon) == 1 and in_index() == 1
    assert client.delete(path).status_code == 200 and in_index() == 0


def test_without_an_index_memories_can_be_deleted(store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """A computer whose SQLite does not know this kind of index, with a file from one that does."""
    mem = store.add_memory("我的秘密")[0]

    class Old(Conn):
        def execute(self, sql: str, *a):
            if "memories_fts" in sql and "sqlite_master" not in sql:
                raise sqlite3.OperationalError("no such module: fts5")
            return super().execute(sql, *a)

    def connect(*_a, **_kw):
        conn = sqlite3.connect(str(store.db_path), factory=Old, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr(store, "_connect", connect)
    store._initialized_path = None
    assert store.delete_memory(mem["id"]) and contents(store) == []


def test_an_index_with_other_words_in_it_is_made_anew(store: MemoryStore) -> None:  # noqa: F811
    """As many rows as there are memories, but written while the index did not work."""
    store.add_memory("我的秘密")
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.execute("UPDATE memories SET content = '新的內容'")
        conn.commit()
    again = MemoryStore(store.db_path)
    with closing(sqlite3.connect(again.db_path)) as conn:
        assert conn.execute("SELECT content FROM memories_fts").fetchall() == [("新的內容",)]


def test_a_store_that_cannot_delete_says_so(store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    mem = store.add_memory("我的秘密")[0]
    refusing(monkeypatch, store, "DELETE FROM memories_fts")
    store._fts_available = False
    with pytest.raises(StoreUnavailableError):
        store.delete_memory(mem["id"])


# ---- a drawing whose pictures are being sent ----


@pytest.mark.parametrize("busy", [3, 1000])
def test_a_drawing_is_deleted_when_its_pictures_have_been_sent(world, monkeypatch: pytest.MonkeyPatch, busy: int) -> None:  # noqa: F811
    client, ctx = world
    real, tried = ctx.rig_mgr.delete_rig, []

    def delete_rig(avatar_id: str) -> bool:
        tried.append(avatar_id)
        if len(tried) <= busy:
            raise PermissionError(5, "Access is denied")  # what Windows says when a file in the folder is open
        return real(avatar_id)

    waited: list[float] = []

    async def no_wait(seconds: float) -> None:
        waited.append(seconds)

    folder = ctx.rig_mgr._dir / "winter"
    folder.mkdir(parents=True)
    (folder / "rig.json").write_text('{"name": "冬天", "layers": []}', encoding="utf-8")
    monkeypatch.setattr(ctx.rig_mgr, "delete_rig", delete_rig)
    monkeypatch.setattr("app.context.asyncio.sleep", no_wait)
    try:
        removed = asyncio.run(ctx.forget_rig("winter"))
    except PermissionError:
        removed = None
    assert removed is (True if busy == 3 else None) and folder.exists() is (busy != 3)
    assert sum(waited) <= 1  # nobody waits long for an answer
