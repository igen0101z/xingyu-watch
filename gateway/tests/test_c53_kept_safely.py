"""What the user has said and saved is really kept, and whoever cannot keep it says so (C-53)."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config, profiles, session_store, storage, voice_profiles
from app.context import AppContext
from app.main import create_app
from app.spoken import Reply
from app.storage import StoreUnavailableError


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


def full_disk(*_a, **_k) -> None:
    raise OSError(28, "No space left on device")


def test_a_backup_has_every_memory(world) -> None:
    client, ctx = world
    for i in range(501):
        ctx.memory_store.add_memory(f"第 {i} 件事")
    saved = client.get("/api/memories/export").json()
    assert len(saved["memories"]) == 501 == len({m["content"] for m in saved["memories"]})


def test_there_is_no_empty_backup_when_the_memories_cannot_be_read(world, monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctx = world
    ctx.memory_store.add_memory("喜歡喝茶")
    monkeypatch.setattr(ctx.memory_store, "_connect", lambda: (_ for _ in ()).throw(__import__("sqlite3").OperationalError("database is locked")))
    answer = client.get("/api/memories/export")
    assert answer.status_code == 503 and "attachment" not in answer.headers.get("content-disposition", "")


def test_a_conversation_that_cannot_be_cleared_is_still_there(world, monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctx = world
    asyncio.run(ctx.hub.add_message("user", "我的秘密", profile_id="qianwen"))
    ctx.hub.set_session_summary("qianwen", "聊過秘密")
    with monkeypatch.context() as m:
        m.setattr(session_store, "atomic_write_json", full_disk)
        answer = client.post("/api/history/clear")
    assert answer.status_code == 503 and answer.json()["detail"]
    assert [m["text"] for m in client.get("/api/history").json()["messages"]] == ["我的秘密"]
    assert client.post("/api/history/clear").status_code == 200
    assert client.get("/api/history").json()["messages"] == [] == json.loads((ctx.rig_mgr._dir.parent / "history_qianwen.json").read_text())


def test_the_console_hears_that_a_conversation_is_not_saved(world, monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctx = world

    def warned() -> list[str]:
        return [w["message"] for w in client.get("/api/storage/warnings").json()["warnings"]]

    assert warned() == []
    with monkeypatch.context() as m:
        m.setattr(session_store, "atomic_write_json", full_disk)
        asyncio.run(ctx.hub.add_message("user", "存不進去的話", profile_id="qianwen"))
    assert len(warned()) == 1
    assert [m["text"] for m in client.get("/api/history").json()["messages"]] == ["存不進去的話"]  # the conversation goes on
    asyncio.run(ctx.hub.add_message("user", "又可以了", profile_id="qianwen"))
    assert warned() == []
    assert "存不進去的話" in (ctx.rig_mgr._dir.parent / "history_qianwen.json").read_text(encoding="utf-8")


@pytest.mark.parametrize("store, ask", [("affection_store", "score_of"), ("memory_store", "count_private")])
def test_nobody_looks_for_a_free_name_for_ever(world, monkeypatch: pytest.MonkeyPatch, store: str, ask: str) -> None:
    client, ctx = world
    before, asked = client.get("/api/profiles").json()["profiles"], []

    def closed(pid: str) -> int:
        asked.append(pid)
        assert len(asked) < 20, "it goes on and on"
        raise StoreUnavailableError("closed")

    monkeypatch.setattr(getattr(ctx, store), ask, closed)
    answer = client.post("/api/profiles", json={"name": "小月", "model_profile_id": "qwen"})
    assert answer.status_code == 503 and len(client.get("/api/profiles").json()["profiles"]) == len(before)


@pytest.mark.parametrize("name", ["Global", "Shared", "All", "None", "Default"])
def test_nobody_is_called_like_something_the_program_uses(world, name: str) -> None:
    client, ctx = world
    for asked in ({"name": name}, {"name": "小月", "id": name}):
        pid = client.post("/api/profiles", json={**asked, "model_profile_id": "qwen"}).json()["profile"]["id"]
        client.post("/api/memories", json={"content": f"只有{pid}知道", "scope": pid})
        assert ctx.memory_store.count_private(pid) == 1 and ctx.memory_store.count_visible("qianwen") == 0
        assert client.delete(f"/api/profiles/{pid}").status_code == 200 and ctx.memory_store.count_private(pid) == 0


def test_a_character_from_before_with_such_a_name_can_be_deleted(world) -> None:
    client, ctx = world
    client.post("/api/memories", json={"content": "大家都知道", "scope": "shared"})
    ctx.profile_mgr._profiles["global"] = ctx.profile_mgr.get("qianwen").model_copy(update={"id": "global"})
    assert client.delete("/api/profiles/global").status_code == 200
    assert [m["content"] for m in client.get("/api/memories").json()["memories"]] == ["大家都知道"]


@pytest.mark.parametrize("lang", ["fr", "ko", "xx", ""])
def test_a_clip_is_not_changed_for_a_language_there_is_none_for(world, lang: str) -> None:
    client, ctx = world
    voice, wav = client.get("/api/voice-profiles").json()["voice_profiles"][0]["id"], ("a.mp3", b"ID3" + b"\0" * 200, "audio/mpeg")
    place = f"/api/voice-profiles/{voice}/ref-audio"
    assert client.post(place, params={"lang": "zh"}, files={"file": wav}).status_code == 200
    first = client.get(place, params={"lang": "zh"}).content
    assert client.post(place, params={"lang": lang}, files={"file": ("b.mp3", b"ID3" + b"\1" * 200, "audio/mpeg")}).status_code == 400
    assert client.delete(place, params={"lang": lang}).status_code == 400
    assert client.get(place, params={"lang": "zh"}).content == first
    assert client.delete(place, params={"lang": "zh-TW"}).status_code == 200 and client.get(place).status_code == 404


# ---- a change that cannot be saved has not happened ----


@pytest.mark.parametrize("broken", [(storage.os, "replace"), (Path, "mkdir")], ids=["the file", "the folder"])
def test_nothing_changes_when_it_cannot_be_saved(world, monkeypatch: pytest.MonkeyPatch, broken: tuple) -> None:
    client, ctx = world
    voice = client.get("/api/voice-profiles").json()["voice_profiles"][0]
    server = client.post("/api/mcp/servers", json={"name": "工具", "transport": "http", "url": "http://10.0.0.9:9/mcp"}).json()["server"]["id"]
    pages = ("/api/profiles", "/api/voice-profiles", "/api/model-profiles", "/api/mcp/servers", "/api/config")
    before = {page: client.get(page).json() for page in pages}
    changes = {
        "another character": ("POST", "/api/profiles/gemini/activate", None),
        "a new character": ("POST", "/api/profiles", {"name": "小月", "model_profile_id": "qwen"}),
        "a character": ("POST", "/api/profiles/qianwen", {"name": "改名"}),
        "her persona": ("POST", "/api/profiles/qianwen/reset-prompt", None),
        "a new voice": ("POST", "/api/voice-profiles", {"name": "聲線"}),
        "a voice": ("POST", f"/api/voice-profiles/{voice['id']}", {"name": "改名"}),
        "a new model": ("POST", "/api/model-profiles", {"name": "模型", "llm_provider": "openai_compat", "llm_model": "m"}),
        "a model": ("POST", "/api/model-profiles/qwen", {"name": "改名"}),
        "a tool": ("POST", f"/api/mcp/servers/{server}", {"name": "改名"}),
        "a setting": ("POST", "/api/config", {"timezone": "Asia/Tokyo", "memory_enabled": False}),
    }
    for what, (method, page, body) in changes.items():
        with monkeypatch.context() as m:
            m.setattr(*broken, full_disk)
            answer = client.request(method, page, json=body)
        assert answer.status_code == 503 and answer.json()["detail"], (what, answer.text)
        assert answer.json()["detail"] == "無法儲存，請檢查磁碟空間和資料夾權限" or broken[1] == "mkdir", answer.text
        assert {page: client.get(page).json() for page in pages} == before, what
        assert client.request(method, page, json=body).status_code == 200, what  # and it can be tried again
        before = {page: client.get(page).json() for page in pages}
    assert not list(ctx.rig_mgr._dir.parent.glob("*.tmp")) + list(ctx.rig_mgr._dir.parent.glob(".*.tmp"))


def test_the_watch_stays_connected_when_a_change_cannot_be_saved(world, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = world
    with client.websocket_connect("/ws/watch") as watch:
        assert watch.receive_json()["type"] == "welcome"
        with monkeypatch.context() as m:
            m.setattr(storage.os, "replace", full_disk)
            watch.send_json({"type": "set_profile", "profile_id": "gemini"})
            seen = [watch.receive_json()]
            while seen[-1]["type"] != "error":
                seen.append(watch.receive_json())
        assert "無法儲存" in seen[-1]["message"]
        watch.send_json({"type": "ping"})
        while watch.receive_json()["type"] != "pong":
            pass
    assert client.get("/api/profiles").json()["active_id"] == "qianwen"


@pytest.mark.parametrize("code, kept", [(5, "old"), (28, "old"), (22, "new")])
def test_a_file_is_replaced_only_when_the_new_one_is_on_the_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, kept: str) -> None:
    """5 is a broken disk and 28 a full one; 22 is a network drive that cannot be asked at all."""
    folder = tmp_path / "files"
    storage.atomic_write_json(folder / "a.json", "old")

    def fsync(_fd: int) -> None:
        raise OSError(code, "no")

    monkeypatch.setattr(storage.os, "fsync", fsync)
    if kept == "old":
        with pytest.raises(OSError):
            storage.atomic_write_json(folder / "a.json", "new")
    else:
        storage.atomic_write_json(folder / "a.json", "new")
    assert json.loads((folder / "a.json").read_text()) == kept and len(list(folder.iterdir())) == 1


@pytest.mark.parametrize("fails", ["the clip", "the list"])
def test_the_old_clip_stays_until_the_new_one_is_kept(world, monkeypatch: pytest.MonkeyPatch, fails: str) -> None:
    client, ctx = world
    voice = client.get("/api/voice-profiles").json()["voice_profiles"][0]["id"]
    place, folder = f"/api/voice-profiles/{voice}/ref-audio", ctx.rig_mgr._dir.parent / "voices"

    def upload(content: bytes) -> int:
        return client.post(place, files={"file": ("a.mp3", b"ID3" + content * 200, "audio/mpeg")}).status_code

    assert upload(b"1") == 200
    replace, asked = storage.os.replace, []

    def once(*a) -> None:
        asked.append(a)
        if len(asked) == (1 if fails == "the clip" else 2):
            full_disk()
        replace(*a)

    with monkeypatch.context() as m:
        m.setattr(storage.os, "replace", once)
        assert upload(b"2") == 503
    assert client.get(place).content == b"ID3" + b"1" * 200 and len([p for p in folder.iterdir() if p.is_file()]) == 1
    assert upload(b"3") == 200
    assert client.get(place).content == b"ID3" + b"3" * 200 and len([p for p in folder.iterdir() if p.is_file()]) == 1


@pytest.mark.parametrize("broken", [{"text": None}, {"timestamp": None}, {"timestamp": float("nan")}, {"role": 5}, {"role": "nobody"}, {"id": None}, {"emotion": 3}])
def test_one_unreadable_message_does_not_stop_the_conversation(world, broken: dict) -> None:
    client, ctx = world
    data = ctx.rig_mgr._dir.parent
    good = {"id": "a", "role": "user", "text": "看得懂的", "timestamp": 1.0, "later": "a newer version wrote this"}
    (data / "history_gemini.json").write_text(json.dumps([good, {**good, "text": "壞的", **broken}]), encoding="utf-8")
    texts = [m["text"] for m in client.get("/api/history", params={"profile_id": "gemini"}).json()["messages"]]
    assert texts in (["看得懂的"], ["看得懂的", "壞的"])
    assert [m["content"] for m in ctx.hub.get_openai_messages("", profile_id="gemini")][1:] == texts
    asyncio.run(ctx.hub.add_message("user", "再說一句", profile_id="gemini"))
    assert len(list(data.glob("history_gemini.json.corrupt-*"))) == 2 - len(texts)  # what is left out is kept beside it


# ---- what belongs together: all of it, or nothing (C-57) ----


def held(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """A file that another program has open: on Windows it can be neither removed, renamed nor replaced."""
    for owner, what in ((os, "replace"), (os, "rename"), (Path, "unlink"), (Path, "replace"), (Path, "rename")):
        real = getattr(owner, what)

        def refuse(path, *a, real=real, **kw):
            if name in (Path(path).name, *(Path(p).name for p in a if isinstance(p, (str, Path)))):
                raise PermissionError(13, "The process cannot access the file")
            return real(path, *a, **kw)

        monkeypatch.setattr(owner, what, refuse)


def talked(ctx: AppContext) -> Path:
    asyncio.run(ctx.hub.add_message("user", "我的秘密", profile_id="qianwen"))
    asyncio.run(ctx.hub.add_message("assistant", Reply("ねえ、お茶にしよう。", say_lang="ja"), profile_id="qianwen"))
    ctx.hub.set_session_summary("qianwen", "聊過秘密")
    return ctx.rig_mgr._dir.parent


def kept_of(client: TestClient, ctx: AppContext, folder: Path) -> tuple:
    """What there is of the conversation, on the pages and after the next start."""
    files = {p.name: p.read_bytes() for p in sorted(folder.glob("*_qianwen.json"))}
    return len(client.get("/api/history").json()["messages"]), ctx.hub.get_session_summary("qianwen")["summary"], files


@pytest.mark.parametrize("name", ["history_qianwen.json", "summary_qianwen.json", "spoken_qianwen.json"])
def test_a_conversation_is_cleared_with_everything_or_not_at_all(world, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    client, ctx = world
    folder = talked(ctx)
    before = kept_of(client, ctx, folder)
    assert before[0] == 2 and name in before[2]
    with monkeypatch.context() as m:
        held(m, name)
        assert client.post("/api/history/clear").status_code == 503
        assert kept_of(client, ctx, folder) == before
        answer = client.delete("/api/profiles/qianwen")
        assert answer.status_code == 500 and "對話紀錄" in answer.json()["detail"] and "已刪除" not in answer.json()["detail"]
        assert kept_of(client, ctx, folder) == before
    assert client.post("/api/history/clear").status_code == 200
    assert kept_of(client, ctx, folder)[:2] == (0, "") and not [p.name for p in folder.iterdir() if p.name.endswith(".tmp")]


SEVERAL = {
    "a new character": ("POST", "/api/profiles", {"name": "Moon", "model_profile_id": "qwen"}),
    "her voice": ("POST", "/api/profiles/qianwen", {"name": "改名", "tts_mode": "voice_design", "tts_instruct": "很小聲"}),
    "another service": ("POST", "/api/model-profiles/gemini", {"llm_provider": "anthropic", "llm_model": "m", "llm_api_key": "test"}),
    "a setting of the model": ("POST", "/api/model-profiles/gemini", {"llm_model": "m", "llm_api_key": "test"}),
    "no such model": ("DELETE", "/api/model-profiles/mine", None),
}


@pytest.mark.parametrize("what", SEVERAL)
def test_a_change_to_several_files_happens_in_all_of_them_or_in_none(world, monkeypatch: pytest.MonkeyPatch, what: str) -> None:
    client, ctx = world
    folder, real = ctx.rig_mgr._dir.parent, storage.atomic_write_json
    client.post("/api/model-profiles", json={"id": "mine", "name": "Mine", "llm_provider": "openai_compat", "llm_model": "m"})
    client.post("/api/config", json={"memory_extract_model_profile_id": "mine"})
    method, page, body = SEVERAL[what]

    def now() -> tuple:
        pages = [client.get(p).json() for p in ("/api/profiles", "/api/voice-profiles", "/api/model-profiles", "/api/config")]
        return pages, {p.name: json.loads(p.read_text(encoding="utf-8")) for p in folder.glob("*.json")}

    before, room = now(), 0
    while True:  # the disk is full at the first file, at the second one…
        written = []

        def full(path: Path, data, written: list = written, room: int = room) -> None:
            if len(written) >= room:
                raise storage.NotSavedError(28, "No space left on device")
            written.append(path.name)
            real(path, data)

        with monkeypatch.context() as m:
            for module in (storage, config):
                m.setattr(module, "atomic_write_json", full)
            answer = client.request(method, page, json=body)
        if answer.status_code == 200:
            break
        assert answer.status_code == 503 and now() == before, room
        assert not list(folder.glob(".*.tmp"))
        room += 1
    assert room >= 2 and now() != before
    if what == "a new character":
        assert (answer.json()["profile"]["id"], answer.json()["profile"]["voice_profile_id"]) == ("moon", "moon")


@pytest.mark.parametrize("still", [False, True])
def test_what_cannot_be_put_back_is_not_thrown_away(world, monkeypatch: pytest.MonkeyPatch, still: bool) -> None:
    """The first file is written, then another program opens it, and the second one cannot be written."""
    client, ctx = world
    folder, real = ctx.rig_mgr._dir.parent, storage.atomic_write_json
    ctx.profile_mgr._save()
    ctx.voice_mgr._save()
    before = {p.name: p.read_bytes() for p in folder.glob("*.json")}
    written: list[str] = []
    with monkeypatch.context() as m:
        def write(path: Path, data) -> None:
            if written:
                raise storage.NotSavedError(28, "No space left on device")
            real(path, data)
            written.append(path.name)
            held(m, path.name)
            if still:  # it cannot even be written over
                m.setattr(storage.shutil, "copyfile", full_disk)

        m.setattr(storage, "atomic_write_json", write)
        answer = client.post("/api/profiles", json={"name": "Moon", "model_profile_id": "qwen"})
    assert answer.status_code == 503 and answer.json()["detail"] and len(written) == 1
    assert [p["id"] for p in client.get("/api/profiles").json()["profiles"]] == ["qianwen", "gemini"]
    after = {p.name: p.read_bytes() for p in folder.glob("*.json")}
    left = [p.read_bytes() for p in folder.glob(f".{written[0]}.*.tmp")]
    if still:
        assert after[written[0]] != before[written[0]] and left == [before[written[0]]]
    else:
        assert after == before and left == []


def test_who_she_is_and_what_she_said_go_together_when_it_is_stopped(world, monkeypatch: pytest.MonkeyPatch) -> None:
    """Everything is done, and only the pages are still to be told."""
    client, ctx = world
    folder = talked(ctx)
    client.post("/api/profiles/qianwen", json={"system_prompt": "我自己寫的"})

    async def go() -> None:
        telling = asyncio.Event()

        async def tell(_payload: dict) -> None:
            telling.set()
            await asyncio.sleep(60)

        monkeypatch.setattr(ctx.hub, "broadcast_monitors", tell)
        ctx.turn_lock = asyncio.Lock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(client.app), base_url="http://127.0.0.1") as page:
            work = asyncio.create_task(page.post("/api/profiles/qianwen/reset-prompt"))
            await telling.wait()
            work.cancel()
            with pytest.raises(asyncio.CancelledError):
                await work

    asyncio.run(go())
    kept = "我自己寫的" in (folder / "profiles.json").read_text(encoding="utf-8")
    assert kept is (ctx.profile_mgr.get("qianwen").system_prompt == "我自己寫的") is bool(ctx.hub.get_history("qianwen"))


def test_the_instructions_stay_when_the_conversation_cannot_be_cleared(world, monkeypatch: pytest.MonkeyPatch) -> None:
    client, ctx = world
    folder = talked(ctx)
    assert client.post("/api/profiles/qianwen", json={"system_prompt": "我自己寫的"}).status_code == 200
    file, before = folder / "profiles.json", kept_of(client, ctx, folder)
    with monkeypatch.context() as m:
        held(m, "history_qianwen.json")
        answer = client.post("/api/profiles/qianwen/reset-prompt")
    assert answer.status_code == 503 and answer.json()["detail"]
    assert ctx.profile_mgr.get("qianwen").system_prompt == "我自己寫的" and "我自己寫的" in file.read_text(encoding="utf-8")
    assert kept_of(client, ctx, folder) == before
    assert client.post("/api/profiles/qianwen/reset-prompt").status_code == 200
    assert "我自己寫的" not in file.read_text(encoding="utf-8") and kept_of(client, ctx, folder)[0] == 0


def test_what_was_left_behind_goes_with_the_next_start(world) -> None:
    _, ctx = world
    left = ctx.rig_mgr._dir.parent / ".history_qianwen.json.1.abcd.tmp"
    left.write_text("我的秘密", encoding="utf-8")
    session_store.SessionHub("qianwen")
    assert not left.exists()


@pytest.mark.parametrize("name, damaged, back", [("qianwen", False, True), ("nobody", False, False), ("nobody", True, True)])
def test_the_only_copy_comes_back_with_the_next_start(world, name: str, damaged: bool, back: bool) -> None:
    """The power went off, or the files could not be put back. Of a character that was deleted nothing comes back."""
    _, ctx = world
    folder = talked(ctx)
    for kind in ("history", "summary", "spoken"):
        (folder / f"{kind}_qianwen.json").replace(folder / f".{kind}_{name}.json.1.abcd.tmp")
    if damaged:  # whether she was deleted cannot be known then
        (folder / "profiles.json").write_text("{", encoding="utf-8")
    again = AppContext().hub
    assert len(again.get_history(name)) == (2 if back else 0) and bool(again.get_session_summary(name)["summary"]) is back
    assert not list(folder.glob(".*.tmp")) and bool(list(folder.glob(f"*_{name}.json"))) is back


def test_the_summary_of_a_conversation_that_was_cleared_does_not_come_back(world) -> None:
    client, ctx = world
    folder = talked(ctx)
    summary = (folder / "summary_qianwen.json").read_bytes()
    client.post("/api/history/clear")
    (folder / ".summary_qianwen.json.1.abcd.tmp").write_bytes(summary)
    assert AppContext().hub.get_session_summary("qianwen")["summary"] == "" and not list(folder.glob(".*.tmp"))


@pytest.mark.parametrize("ends", ["clear", "delete"])
def test_the_console_hears_that_nothing_is_unsaved_any_more(world, monkeypatch: pytest.MonkeyPatch, ends: str) -> None:
    client, ctx = world
    with monkeypatch.context() as m:
        m.setattr(session_store, "atomic_write_json", full_disk)
        asyncio.run(ctx.hub.add_message("user", "存不進去的話", profile_id="qianwen"))
    with client.websocket_connect("/ws/monitor") as ws:
        while ws.receive_json().get("type") != "welcome":
            pass
        assert (client.post("/api/history/clear") if ends == "clear" else client.delete("/api/profiles/qianwen")).status_code == 200
        assert client.post("/api/config", json={"memory_auto_extract": False}).status_code == 200
        heard = []
        while (msg := ws.receive_json()).get("type") != "config_updated":
            heard.append(msg)
    assert [m["warnings"] for m in heard if m["type"] == "storage_warning"] == [[]]
