"""A copy that has more in it is not thrown away, and a key that was kept without an address goes nowhere new (C-69, C-71, C-73)."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
from test_c53_kept_safely import talked, world  # noqa: F401
from test_c60_kept_and_private import unreadable
from test_c63_really_gone import put_aside, texts
from test_c64_key_of_omlx import MAC, OTHER, macs  # noqa: F401
from test_e24_delete_character import add, fill

from app import session_store, storage
from app.context import AppContext
from app.engines.omlx_engine import OmlxEngine

# ---- conversations ----


def lines(*said: str) -> list[dict]:
    return [{"id": f"id-{text}", "role": "user", "text": text, "timestamp": 1_790_000_000 + i} for i, text in enumerate(said)]


@pytest.mark.parametrize("file", ["half of it", "nonsense", "missing"])
def test_of_several_copies_the_one_with_most_in_it_is_used(world, file: str) -> None:  # noqa: F811
    client, ctx = world
    folder = talked(ctx)
    path, long, short = folder / "history_qianwen.json", ["一", "二", "三", "四"], ["五", "六"]
    for name, said, when in ((".1.0000.tmp", long, 1_000), (".1.abcd.tmp", short, 2_000)):
        copy = folder / f".{path.name}{name}"
        copy.write_text(json.dumps(lines(*said)), encoding="utf-8")
        os.utime(copy, (when, when))
    if file == "missing":
        path.unlink()
    else:
        path.write_text(json.dumps([*lines("一"), {"role": "assistant", "text": None}]) if file == "half of it" else "[{", encoding="utf-8")
    assert texts(AppContext().hub) == long
    kept = "".join(p.read_text(encoding="utf-8") for p in folder.glob(f"{path.name}.corrupt-*"))
    assert all(json.dumps(text)[1:-1] in kept for text in short), "the other one has to be somewhere too"
    assert texts(AppContext().hub) == long and not list(folder.glob(".history_*.tmp"))


def two_copies(folder: Path, first: list[dict], second: list[dict]) -> Path:
    path = folder / "history_qianwen.json"
    path.unlink()
    for name, said in ((".1.0000.tmp", first), (".1.abcd.tmp", second)):
        (folder / f".{path.name}{name}").write_text(json.dumps(said), encoding="utf-8")
    return path


def test_what_was_said_twice_is_kept_twice(world) -> None:  # noqa: F811
    """A clock can stand still, and a file from somewhere else can be without times."""
    _, ctx = world
    folder = talked(ctx)
    path = two_copies(folder, [{**m, "timestamp": 0} for m in lines("一", "二", "三")], [{**m, "timestamp": 0} for m in lines("一", "一")])
    assert texts(AppContext().hub) == ["一", "二", "三"]
    [kept] = folder.glob(f"{path.name}.corrupt-*")
    assert [m["text"] for m in json.loads(kept.read_text(encoding="utf-8"))] == ["一", "一"]


@pytest.mark.parametrize("note", [".gone", ".going"])
def test_a_backup_that_is_being_deleted_is_no_reason_to_make_none(world, note: str) -> None:  # noqa: F811
    _, ctx = world
    folder = talked(ctx)
    path = two_copies(folder, lines("一", "二", "三"), lines("四"))
    old = folder / f"{path.name}.corrupt-20261231-000000-abcd"
    old.write_text(json.dumps(lines("四")), encoding="utf-8")
    old.with_name(old.name + note).touch()
    AppContext()
    kept = [p for p in folder.glob(f"{path.name}.corrupt-*") if p != old and p.suffix != note]
    assert [json.loads(p.read_text(encoding="utf-8")) for p in kept] == [lines("四")]
    assert old.exists() is (note == ".going")


def test_only_what_is_left_of_conversations_is_tidied_up(world) -> None:  # noqa: F811
    _, ctx = world
    folder = talked(ctx)
    others = [folder / name for name in ("notes.txt", "notes.txt.gone", "alone.gone", "alone.going", "history_of_rome.txt", "history_of_rome.txt.gone",
                                              # nearly as ours are called (C-73)
                                              ".history_notes.tmp-old", ".history_notes.tmp-old.gone", ".history_notes.my.own.tmp", ".history_moon.json.my.own.tmp", "history_moon.json.corrupt-by me", "history_moon.json.corrupt-by me.gone")]
    ours = [folder / name for name in ("history_moon.json.corrupt-1", "history_moon.json.corrupt-1.gone", ".spoken_moon.json.1.ab.tmp.gone", ".summary_moon.json.1.ab.tmp.corrupt-1.going")]
    for file in (*others, *ours):
        file.write_text("mine", encoding="utf-8")
    AppContext()
    assert [f.name for f in others if not f.exists()] == [] == [f.name for f in ours if f.exists()]


@pytest.mark.parametrize("ends", ["clear", "delete"])
def test_a_backup_with_the_name_from_before_goes_too(world, ends: str) -> None:  # noqa: F811
    client, ctx = world
    moon = add(client, "小月", id="moon")
    fill(client, ctx, moon, rig=False)
    folder = ctx.rig_mgr._dir.parent
    mine, other = (folder / f".history_{name}.json.1.abcd.tmp.corrupt-20261230-000000-abcd" for name in (moon, "moon_2"))
    for file in (mine, other):
        file.write_text(json.dumps(lines("一")), encoding="utf-8")
    if ends == "clear":
        asyncio.run(ctx.hub.clear_history(moon))
    else:
        assert client.delete(f"/api/profiles/{moon}").status_code == 200
    assert not mine.exists() and other.exists()


def test_a_backup_is_on_the_disk_before_anything_is_written_over(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """A power cut cannot be tried here, but the order can."""
    _, ctx = world
    folder = talked(ctx)
    path = two_copies(folder, lines("一", "二", "三"), lines("四"))
    happened: list[str] = []
    fsync, replace, copy = storage.os.fsync, Path.replace, storage.shutil.copyfileobj
    monkeypatch.setattr(storage.os, "fsync", lambda fd: (fsync(fd), happened.append("on the disk")))
    monkeypatch.setattr(Path, "replace", lambda self, to: (happened.append(f"over {Path(to).name}"), replace(self, to))[1])
    AppContext()
    assert happened[:2] == ["on the disk", f"over {path.name}"]

    def full(source, to, *_a) -> None:
        copy(source, to)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(storage.shutil, "copyfileobj", full)
    before = sorted(folder.glob(f"{path.name}.corrupt-*"))
    path.write_text("[{", encoding="utf-8")
    assert storage.backup_corrupt_file(path, ValueError("x")) is None
    assert sorted(folder.glob(f"{path.name}.corrupt-*")) == before, "half a backup is none"


@pytest.mark.parametrize("damaged", ['[{"role": "user", "text": "half', json.dumps([*lines("一"), {"nobody": "knows"}])])
def test_a_damaged_conversation_is_only_replaced_when_there_is_a_backup_of_it(world, monkeypatch: pytest.MonkeyPatch, damaged: str) -> None:  # noqa: F811
    """C-73. Until the disk works again, nothing is written: neither what was left of it nor what is said now."""
    _, ctx = world
    folder = talked(ctx)
    path = two_copies(folder, lines("一", "二", "三"), lines("一", "二"))
    path.write_text(damaged, encoding="utf-8")

    def broken(_file) -> None:
        raise OSError(5, "Input/output error")

    with monkeypatch.context() as disk:
        disk.setattr(storage, "_to_disk", broken)
        AppContext()
    assert path.read_text(encoding="utf-8") == damaged and len(list(folder.glob(f".{path.name}.*.tmp"))) == 2
    assert texts(AppContext().hub) == ["一", "二", "三"]
    assert damaged in [p.read_text(encoding="utf-8") for p in folder.glob(f"{path.name}.corrupt-*")]


@pytest.mark.parametrize("ends", ["clear", "delete"])
def test_when_it_failed_and_the_note_stays_as_well_the_only_copy_is_not_thrown_away(world, monkeypatch: pytest.MonkeyPatch, ends: str) -> None:  # noqa: F811
    client, ctx = world
    moon = add(client, "小月", id="moon")
    fill(client, ctx, moon, rig=False)
    folder = ctx.rig_mgr._dir.parent
    before = texts(ctx.hub, moon)
    put_aside(folder, moon, kinds=("history",))
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)
    unlink = Path.unlink

    def full(*_a, **_kw) -> None:
        raise OSError(28, "No space left on device")

    def busy(path: Path, *a, **kw) -> None:
        if ".json.1.abcd.tmp" in path.name:
            raise PermissionError(13, "The process cannot access the file")
        unlink(path, *a, **kw)

    with monkeypatch.context() as m:
        unreadable(m, ".history_moon.json.1.abcd.tmp")
        again = AppContext()
        m.setattr(Path, "unlink", busy)
        m.setattr(session_store, "atomic_write_json", full)
        with pytest.raises((OSError, storage.StoreUnavailableError)):
            if ends == "clear":
                asyncio.run(again.hub.clear_history(moon))
            else:
                with again.hub.forgetting(moon) as files_are_gone:
                    files_are_gone()
                    full()
    assert before and texts(AppContext().hub, moon) == before


@pytest.mark.parametrize("ends", ["clear", "delete"])
def test_what_was_kept_of_a_damaged_conversation_goes_with_it(world, ends: str) -> None:  # noqa: F811
    client, ctx = world
    moon, star = add(client, "小月", id="moon"), add(client, "小星", id="moon_2")
    fill(client, ctx, moon, rig=False)
    folder = ctx.rig_mgr._dir.parent
    kept = [folder / f"{kind}_{who}.json.corrupt-20261231-120000-abcd" for kind in ("history", "summary", "spoken") for who in (moon, star)]
    for file in kept:
        file.write_text('[{"role": "user", "text": "秘密"', encoding="utf-8")
    done = client.post(f"/api/history/clear?profile_id={moon}") if ends == "clear" else client.delete(f"/api/profiles/{moon}")
    assert done.status_code == 200
    assert [p.name for p in kept if p.exists()] == [p.name for p in kept if "moon_2" in p.name]


# ---- keys ----


def key_that_goes_to(address: str, asked: list[tuple[str, str]]) -> set[str]:
    return {key for host, key in asked if host in address}


@pytest.mark.parametrize("how", ["new", "changed"])
def test_the_shared_mac_gets_no_key_of_one_model(world, macs: list, how: str) -> None:  # noqa: F811
    client, ctx = world
    client.post("/api/config", json={"omlx_base_url": MAC, "omlx_api_key": "main"})
    mine = {"id": "mine", "name": "Mine", "llm_provider": "omlx", "llm_model": "m"}
    keys = {"voice_pipeline": "custom_omlx", "voice_base_url": "", "voice_api_key": "private"}
    client.post("/api/model-profiles", json={**mine, **(keys if how == "new" else {})})
    if how == "changed":
        client.post("/api/model-profiles/mine", json=keys)
    refused = client.post("/api/model-profiles/mine", json={"llm_api_key": "private"})
    client.post("/api/config", json={"omlx_base_url": OTHER, "omlx_api_key": "of the other"})
    for target, category in (("llm", "llm"), ("voice", "asr")):
        client.post("/api/model-profiles/mine/models", json={"target": target, "category": category})
        client.post("/api/model-profiles/mine/models", json={"target": target, "category": category, "provider": "omlx", "voice_pipeline": "custom_omlx", "base_url": "", "api_key": "typed"})
    voice = ctx.voice_service.resolve_service_config(model_profile=ctx.model_mgr.get("mine"))
    assert key_that_goes_to(OTHER, macs) == {"of the other"} == {voice.asr_api_key}
    assert refused.status_code == 400 and "網址" in refused.json()["detail"]


GOOGLE = "generativelanguage.googleapis.com"


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    """Every request that leaves: the host, what it is for and the key it carries."""
    asked: list[tuple[str, str, str]] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        embeds = request.url.path.endswith("batchEmbedContents")
        asked.append((request.url.host, "search" if embeds else "list", request.headers.get("x-goog-api-key", "")))
        return httpx.Response(200, json={"embeddings": [{"values": [0.6, 0.8]}]} if embeds else {"models": [{"name": "models/embedder"}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **{k: v for k, v in kw.items() if k != "transport"}))
    return asked


def gemini(mp_id: str, key: str, **more: str) -> dict:
    return {"id": mp_id, "name": mp_id, "llm_provider": "gemini", "llm_model": "m", "llm_api_key": key, **more}


@pytest.mark.parametrize("shared, models, used", [
    ("", [gemini("one", ""), gemini("two", "of-two"), gemini("three", "of-three")], "of-two"),
    ("shared", [gemini("two", "of-two")], "shared"),
    ("", [gemini("two", "of-two", llm_base_url=f"https://{GOOGLE}/v1beta")], "of-two"),
    # a key goes only where it belongs
    ("", [gemini("away", "elsewhere", llm_base_url="https://gateway.example.com/v1"), gemini("two", "of-two")], "of-two"),
    ("", [gemini("away", "elsewhere", llm_base_url="https://gateway.example.com/v1")], ""),
    ("", [gemini("away", "elsewhere", llm_base_url=f"https://{GOOGLE}.example.com")], ""),
    ("", [{**gemini("gpt", "of-gpt"), "llm_provider": "openai_compat", "llm_base_url": "https://api.example.com/v1"}], ""),
    ("", [], ""),
])
def test_a_gemini_model_that_can_be_chosen_for_searching_can_be_used(world, google: list, shared: str, models: list, used: str) -> None:  # noqa: F811
    """The list came with the key of any Gemini model, and then the test said that there was none."""
    client, ctx = world
    client.post("/api/config", json={"gemini_api_key": shared, "memory_embedding_provider": "gemini", "memory_embedding_model": "embedder"})
    client.post("/api/model-profiles/gemini", json={"llm_api_key": shared})
    for m in models:
        assert client.post("/api/model-profiles", json=m).status_code == 200
    google.clear()
    listed = client.post("/api/models/discover", json={"provider": "gemini", "category": "embedding"}).json()
    tested = client.post("/api/memories/test-embedding").json()
    blob, _ = asyncio.run(ctx.embedding_client.embed_one("綠茶"))
    assert (listed["ok"], tested["ok"], bool(blob)) == (bool(used),) * 3
    assert google == ([(GOOGLE, "list", used), (GOOGLE, "search", used), (GOOGLE, "search", used)] if used else [])
    if not used:
        assert tested["error"] == "尚未設定 Gemini API Key"


@pytest.mark.parametrize("own, used", [("of-two", "of-two"), ("", "old")])
def test_an_old_shared_key_does_not_stand_before_that_of_a_gemini_model(world, google: list, own: str, used: str) -> None:  # noqa: F811
    """When the built-in model has moved to another service, no page shows the shared key any more, so nobody can change it."""
    client, ctx = world
    client.post("/api/config", json={"memory_embedding_provider": "gemini", "memory_embedding_model": "embedder"})
    client.post("/api/model-profiles/gemini", json={"llm_model": "m", "llm_api_key": "old"})
    client.post("/api/model-profiles", json=gemini("two", own))
    there, back = {"llm_provider": "openai_compat", "llm_preset": "ollama", "llm_base_url": "http://192.168.1.5:11434/v1"}, {"llm_provider": "gemini", "llm_base_url": ""}
    for moved, key in (({}, "old"), (there, used), (back, "old")):
        assert client.post("/api/model-profiles/gemini", json=moved).status_code == 200
        google.clear()
        client.post("/api/models/discover", json={"provider": "gemini", "category": "embedding"})
        client.post("/api/memories/test-embedding")
        asyncio.run(ctx.embedding_client.embed_one("綠茶"))
        assert google == [(GOOGLE, "list", key), (GOOGLE, "search", key), (GOOGLE, "search", key)]
        lent = [m["id"] for m in client.get("/api/model-profiles").json()["model_profiles"] if m["llm_api_key_lent"]]
        assert lent == (["two"] if key == "of-two" else [])  # the page asks before it clears that one


def test_the_key_of_a_gemini_model_that_is_gone_is_not_used_any_more(world, google: list) -> None:  # noqa: F811
    client, _ = world
    client.post("/api/config", json={"memory_embedding_provider": "gemini", "memory_embedding_model": "embedder"})
    client.post("/api/model-profiles", json=gemini("two", "of-two"))
    assert client.post("/api/memories/test-embedding").json()["ok"]
    client.delete("/api/model-profiles/two")
    assert not client.post("/api/memories/test-embedding").json()["ok"]
    assert len(google) == 1


@pytest.mark.parametrize("how", ["new", "changed"])
def test_no_key_needed_means_the_shared_one_where_the_shared_mac_is_used(world, how: str) -> None:  # noqa: F811
    client, ctx = world
    client.post("/api/config", json={"omlx_base_url": MAC, "omlx_api_key": "main"})
    none = {"llm_api_key": "not-needed"}
    client.post("/api/model-profiles", json={"id": "mine", "name": "Mine", "llm_provider": "omlx", "llm_model": "m", **(none if how == "new" else {})})
    if how == "changed":
        client.post("/api/model-profiles/mine", json=none)

    def sent() -> str:
        mine = ctx.model_mgr.get("mine")
        return OmlxEngine(lambda: ctx.config_mgr.settings)._headers(mine.llm_api_key, mine.llm_base_url)["Authorization"]

    assert sent() == "Bearer main"
    client.post("/api/model-profiles/mine", json={"llm_base_url": OTHER, **none})
    assert sent() == "Bearer not-needed"


def test_a_key_of_one_model_from_before_stays_with_the_mac_it_was_used_with(world, macs: list) -> None:  # noqa: F811
    """Until now it could be kept without an address."""
    client, ctx = world
    client.post("/api/config", json={"omlx_base_url": MAC, "omlx_api_key": "main"})
    mine = {"llm_provider": "omlx", "llm_model": "m", "voice_pipeline": "custom_omlx"}
    for name in ("own", "same", "empty"):
        client.post("/api/model-profiles", json={"id": name, "name": name, **mine})
    file = ctx.model_mgr._file()
    kept = json.loads(file.read_text(encoding="utf-8"))
    kept["model_profiles"]["own"].update(llm_api_key="private", voice_api_key="private too")
    kept["model_profiles"]["same"].update(llm_api_key="main", voice_api_key="main")
    kept["model_profiles"]["empty"].update(llm_api_key="not-needed")
    file.write_text(json.dumps(kept), encoding="utf-8")

    again = AppContext()
    own, same, empty = (again.model_mgr.get(name) for name in ("own", "same", "empty"))
    assert (own.llm_base_url, own.llm_api_key, own.voice_base_url, own.voice_api_key) == (MAC, "private", MAC, "private too")
    assert (same.llm_base_url, same.llm_api_key, same.voice_base_url, same.voice_api_key) == ("", "", "", "")  # as if it had none: it follows the shared one
    assert empty.llm_base_url == ""
    assert AppContext().model_mgr.get("own").llm_base_url == MAC, "it is saved"


OLD_KEYS = [
    ("shared_voice_asr_api_key", {"shared_voice_provider": "vllm_omni"}, {"shared_voice_asr_base_url": OTHER}),
    ("shared_voice_tts_api_key", {"shared_voice_provider": "vllm_omni"}, {"shared_voice_tts_base_url": OTHER}),
    ("backup_voice_asr_api_key", {"backup_voice_provider": "omlx"}, {"backup_voice_asr_base_url": OTHER}),
    ("backup_voice_tts_api_key", {"backup_voice_provider": "vllm_omni"}, {"backup_voice_asr_base_url": OTHER}),
    ("memory_embedding_api_key", {"memory_embedding_provider": "openai_compat"}, {"memory_embedding_base_url": OTHER}),
]


@pytest.mark.parametrize(("field", "service", "address"), OLD_KEYS)
def test_a_key_from_before_without_an_address_does_not_go_to_the_first_one(world, field: str, service: dict, address: dict) -> None:  # noqa: F811
    client, ctx = world
    settings = ctx.config_mgr.settings
    client.post("/api/config", json=service)
    setattr(settings, field, "from-before")
    client.post("/api/config", json={"ui_language": settings.ui_language})  # something else is saved: nothing happens to it
    assert getattr(settings, field) == "from-before"
    client.post("/api/config", json=address)
    assert getattr(settings, field) == ""


def test_the_same_for_a_model(world) -> None:  # noqa: F811
    client, ctx = world
    client.post("/api/model-profiles", json={"id": "mine", "name": "Mine", "llm_provider": "openai_compat", "llm_preset": "custom", "llm_model": "m", "voice_pipeline": "vllm_omni"})
    models = ctx.model_mgr
    models._models["mine"] = models.get("mine").model_copy(update={"llm_api_key": "from-before", "voice_api_key": "from-before", "voice_tts_api_key": "from-before"})
    client.post("/api/model-profiles/mine", json={"llm_base_url": "https://api.example.com/v1", "voice_base_url": OTHER})
    mine = models.get("mine")
    assert (mine.llm_api_key, mine.voice_api_key, mine.voice_tts_api_key) == ("", "", "")


def test_a_key_that_is_entered_with_its_address_is_kept(world) -> None:  # noqa: F811
    client, ctx = world
    for field, service, address in OLD_KEYS:
        client.post("/api/config", json={**service, **address, field: "typed"})
        assert getattr(ctx.config_mgr.settings, field) == "typed", field
