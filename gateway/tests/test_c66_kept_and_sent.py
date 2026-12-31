"""What is kept stays when one thing goes wrong, and keys and conversations go only where they were meant to (C-66)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_c53_kept_safely import talked, world  # noqa: F401
from test_c60_kept_and_private import LOCAL, unreadable
from test_c63_really_gone import put_aside, stuck, texts
from test_c64_key_of_omlx import MAC, OTHER, macs  # noqa: F401
from test_e24_delete_character import add, fill

from app import storage
from app.context import AppContext
from app.main import app
from app.memory_store import MemoryStore

# ---- conversations and memories ----


def test_a_whole_copy_is_worth_more_than_a_file_with_a_damaged_message(world) -> None:  # noqa: F811
    client, ctx = world
    folder = talked(ctx)
    before, whole = texts(ctx.hub), json.loads((folder / "history_qianwen.json").read_text(encoding="utf-8"))
    put_aside(folder, kinds=("history",))
    (folder / "history_qianwen.json").write_text(json.dumps([whole[0], {"role": "assistant", "text": None}]), encoding="utf-8")
    assert len(before) == 2 and texts(AppContext().hub) == before
    assert list(folder.glob("history_qianwen.json.corrupt-*")) and not list(folder.glob(".history_*.tmp"))


def test_an_older_copy_is_kept_when_the_damaged_file_has_more_in_it(world) -> None:  # noqa: F811
    client, ctx = world
    folder = talked(ctx)
    path = folder / "history_qianwen.json"
    whole = json.loads(path.read_text(encoding="utf-8"))
    (folder / ".history_qianwen.json.1.abcd.tmp").write_text(json.dumps([{"role": "user", "text": "只剩這裡有", "timestamp": 1}]), encoding="utf-8")
    path.write_text(json.dumps([*whole, {"role": "assistant", "text": None}]), encoding="utf-8")
    assert texts(AppContext().hub) == texts(ctx.hub)
    assert any("只剩這裡有" in json.loads(p.read_text(encoding="utf-8"))[0]["text"] for p in folder.glob("*.corrupt-*"))
    assert not list(folder.glob(".history_*.tmp"))


def test_a_conversation_that_could_not_be_cleared_is_there_after_the_next_start(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """There is only a copy, somebody is using it, and it cannot be noted that it is gone either."""
    client, ctx = world
    folder = talked(ctx)
    before = texts(ctx.hub)
    put_aside(folder)
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)
    with monkeypatch.context() as m:
        unreadable(m, ".history_qianwen.json.1.abcd.tmp")
        again = AppContext()
        stuck(m, notes=True)
        with pytest.raises(storage.StoreUnavailableError):
            asyncio.run(again.hub.clear_history("qianwen"))
    assert not (folder / "history_qianwen.json").exists()
    assert texts(AppContext().hub) == before


def test_nothing_can_fail_any_more_once_the_memories_are_deleted(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    client, ctx = world
    moon = add(client, "小月", id="moon")
    fill(client, ctx, moon, rig=False)
    forget, exists, touch = MemoryStore.forget, Path.exists, Path.touch
    deleted: list[bool] = []

    def refuse(real):
        def ask(path: Path, *a, **kw):
            if deleted and path.name.endswith((".gone", ".going")):
                raise PermissionError(13, "Access is denied")
            return real(path, *a, **kw)

        return ask

    def forget_it(self, *a, **kw) -> None:
        forget(self, *a, **kw)
        deleted.append(True)

    with monkeypatch.context() as m:
        m.setattr(MemoryStore, "forget", forget_it)
        m.setattr(Path, "exists", refuse(exists))
        m.setattr(Path, "touch", refuse(touch))
        answer = client.delete(f"/api/profiles/{moon}")
    there = moon in [p["id"] for p in client.get("/api/profiles").json()["profiles"]]
    assert deleted and there == bool(ctx.memory_store.count_private(moon)), "half of her is gone"
    assert answer.status_code == 200 and not there and texts(ctx.hub, moon) == []


# ---- what is sent to a model ----


@pytest.fixture
def long_talk(world):  # noqa: F811
    """Ten questions with answers: more than one part for the model that looks for memories."""
    client, ctx = world
    add(client, "小月", id="moon")
    client.post("/api/config", json={"memory_enabled": True, "memory_auto_extract": True})
    client.post("/api/model-profiles", json={"id": "mine", "name": "Mine", "llm_provider": "openai_compat", "llm_base_url": LOCAL, "llm_model": "m"})
    client.post("/api/config", json={"memory_extract_model_profile_id": "mine"})
    for i in range(10):
        asyncio.run(ctx.hub.add_message("user", f"第 {i} 件我想說的事情", profile_id="moon"))
        asyncio.run(ctx.hub.add_message("assistant", "我會記得", profile_id="moon"))
    return client, ctx


@pytest.mark.parametrize("by_hand", [True, False])
def test_a_model_that_was_deleted_does_not_read_the_rest(long_talk, monkeypatch: pytest.MonkeyPatch, by_hand: bool) -> None:
    client, ctx = long_talk
    read: list[str] = []

    async def answer(prompt: str, *_a, mp=None, **_kw) -> str:
        read.append(mp.id)
        assert client.delete("/api/model-profiles/mine").status_code == (200 if len(read) == 1 else 404)
        return "[]"

    monkeypatch.setattr(ctx.memory_extractor, "_call_openai_compat_json", answer)
    asyncio.run(ctx.memory_extractor.extract_recent("moon", force=by_hand))
    assert read == ["mine"]


@pytest.mark.parametrize("what", ["another model", "deleted"])
def test_it_is_looked_up_again_who_reads_the_rest(long_talk, monkeypatch: pytest.MonkeyPatch, what: str) -> None:
    """Her own model tidies up. She gets another one, and the first is deleted, or she is deleted herself."""
    client, ctx = long_talk
    client.post("/api/config", json={"memory_extract_model_profile_id": "auto"})
    for name in ("first", "second"):
        client.post("/api/model-profiles", json={"id": name, "name": name, "llm_provider": "openai_compat", "llm_base_url": LOCAL, "llm_model": "m"})
    client.post("/api/profiles/moon", json={"model_profile_id": "first"})
    read: list[str] = []

    async def answer(prompt: str, *_a, mp=None, **_kw) -> str:
        read.append(mp.id)
        if len(read) == 1:
            if what == "deleted":
                assert client.delete("/api/profiles/moon").status_code == 200
            else:
                assert client.post("/api/profiles/moon", json={"model_profile_id": "second"}).status_code == 200
                assert client.delete("/api/model-profiles/first").status_code == 200
        return "[]"

    monkeypatch.setattr(ctx.memory_extractor, "_call_openai_compat_json", answer)
    asyncio.run(ctx.memory_extractor.extract_recent("moon", force=True))
    assert read == (["first"] if what == "deleted" else ["first", "second", "second"])


@pytest.mark.parametrize("goes_on", [False, True])
def test_switching_memories_off_also_stops_what_was_started_by_hand(long_talk, monkeypatch: pytest.MonkeyPatch, goes_on: bool) -> None:
    client, ctx = long_talk
    if goes_on:  # it was off before somebody asked for it all the same
        client.post("/api/config", json={"memory_enabled": False})
    sent: list = []
    read: list[int] = []

    async def answer(*_a, **_kw) -> str:
        read.append(1)
        client.post("/api/config", json={"memory_enabled": False})
        return json.dumps([{"scope": "shared", "content": f"主人的第 {len(read)} 個秘密"}], ensure_ascii=False)

    async def embed(wanted, **_kw):
        sent.extend(wanted)
        return [None] * len(wanted), ""

    monkeypatch.setattr(ctx.memory_extractor, "_call_openai_compat_json", answer)
    monkeypatch.setattr(ctx.embedding_client, "embed_batch", embed)
    asyncio.run(ctx.memory_extractor.extract_recent("moon", force=True))
    if goes_on:
        assert len(read) > 1 and len(sent) == len(read)
    else:
        assert len(read) == 1 and sent == [] and ctx.memory_store.list_memories() == []


# ---- keys ----


def settings_of(client: TestClient) -> dict:
    return client.get("/api/config").json()


@pytest.mark.parametrize("which", ["shared", "backup"])
@pytest.mark.parametrize("asks", [{"provider": "none"}, {"provider": "vllm_omni", "asr_base_url": ""}])
def test_a_key_without_an_address_is_not_kept(which: str, asks: dict) -> None:
    client = TestClient(app)
    client.post("/api/config", json={f"{which}_voice_{k}": v for k, v in {**asks, "asr_api_key": "typed", "tts_api_key": "typed"}.items()})
    client.post("/api/config", json={f"{which}_voice_provider": "vllm_omni", f"{which}_voice_asr_base_url": OTHER})
    now = settings_of(client)
    assert not now[f"{which}_voice_asr_api_key_set"] and not now[f"{which}_voice_tts_api_key_set"]


def test_a_key_for_speaking_only_is_kept() -> None:
    client = TestClient(app)
    client.post("/api/config", json={"shared_voice_provider": "vllm_omni", "shared_voice_asr_base_url": "", "shared_voice_tts_base_url": OTHER, "shared_voice_asr_api_key": "a", "shared_voice_tts_api_key": "b"})
    now = settings_of(client)
    assert (now["shared_voice_asr_api_key_set"], now["shared_voice_tts_api_key_set"]) == (False, True)


def test_the_other_keys_do_not_wait_for_an_address_either() -> None:
    client = TestClient(app)
    client.post("/api/config", json={"memory_embedding_provider": "openai_compat", "memory_embedding_base_url": "", "memory_embedding_api_key": "typed"})
    client.post("/api/config", json={"memory_embedding_base_url": "https://api.example.com/v1"})
    client.post("/api/config", json={"omlx_base_url": "", "omlx_api_key": "of this computer"})
    client.post("/api/config", json={"omlx_base_url": MAC})
    now = settings_of(client)
    assert not now["memory_embedding_api_key_set"] and not now["omlx_api_key_set"]


def test_a_model_without_an_address_takes_no_key() -> None:
    client = TestClient(app)
    mine = {"id": "mine", "name": "Mine", "llm_provider": "openai_compat", "llm_preset": "custom", "llm_model": "m"}
    refused = client.post("/api/model-profiles", json={**mine, "llm_api_key": "typed"})
    assert refused.status_code == 400 and "網址" in refused.json()["detail"]
    assert client.post("/api/model-profiles", json=mine).status_code == 200
    assert client.post("/api/model-profiles/mine", json={"llm_api_key": "typed"}).status_code == 400
    client.post("/api/model-profiles/mine", json={"voice_pipeline": "shared_omlx", "voice_api_key": "typed", "voice_tts_api_key": "typed"})
    now = client.post("/api/model-profiles/mine", json={"llm_base_url": "https://api.example.com/v1", "voice_pipeline": "vllm_omni", "voice_base_url": OTHER}).json()["model_profile"]
    assert not any(now[k] for k in ("llm_api_key_set", "voice_api_key_set", "voice_tts_api_key_set"))


def test_a_key_that_was_typed_does_not_go_to_the_shared_mac(macs: list) -> None:  # noqa: F811
    client = TestClient(app)
    client.post("/api/config", json={"omlx_base_url": MAC, "omlx_api_key": "main"})
    for target in ("backup_voice_asr", "shared_voice_asr"):
        client.post("/api/models/discover", json={"provider": "omlx", "base_url": "", "api_key": "typed", "category": "asr", "target": target})
    assert {key for _, key in macs} == {"main"}
