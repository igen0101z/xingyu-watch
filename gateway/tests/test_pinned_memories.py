"""Which memories go along with a conversation when there are more of them than fit, and many are pinned."""
from __future__ import annotations

import random
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.embeddings import pack_embedding
from app.main import create_app
from app.memory_store import MemoryStore

QUESTION = "我的腳踏車停在哪裡？"


def _store(tmp_path: Path, pinned: int, others: int) -> MemoryStore:
    """Every third one is hers alone. The very last note is the one that answers the question."""
    store = MemoryStore(db_path=tmp_path / "memory.db")
    for n in range(pinned):
        store.add_memory(f"常駐的第 {n} 件事", kind="core", scope="shared" if n % 3 else "star", importance=5 - n % 3)
    for n in range(others):
        store.add_memory(f"其他的第 {n} 件事", scope="shared" if n % 3 else "star", importance=5 - n % 2)
    store.add_memory("主人的腳踏車停在車站後面", importance=1)
    store.add_memory("別的角色才知道的事", kind="core", scope="moon", importance=5)
    return store


def _picked(store: MemoryStore, max_items: int = 24, mode: str = "hybrid") -> tuple[int, list[dict[str, Any]]]:
    found = store.retrieve_for_profile("star", query_text=QUESTION, max_items=max_items, retrieval_mode=mode)
    pinned = [m for m in found if m["kind"] == "core"]
    assert found[: len(pinned)] == pinned and len({m["id"] for m in found}) == len(found)
    assert all(m["scope"] in ("shared", "star") for m in found)
    return len(pinned), found[len(pinned) :]


@pytest.mark.parametrize("mode", ["hybrid", "recent"])
@pytest.mark.parametrize(("pinned", "max_items", "expected"), [
    (0, 24, (0, 24)),
    (16, 24, (16, 8)),
    (17, 24, (17, 8)),
    (24, 24, (24, 8)),
    (30, 24, (30, 8)),
    (40, 24, (40, 8)),
    (45, 24, (40, 8)),
    (4, 12, (4, 8)),
    (30, 23, (23, 7)),
    (30, 12, (12, 4)),  # fewer than usual: somebody wants short requests
    (30, 4, (4, 1)),
    (50, 60, (50, 10)),
    (70, 60, (60, 8)),
])
def test_many_pinned_memories_leave_room_for_others(tmp_path: Path, mode: str, pinned: int, max_items: int, expected: tuple[int, int]) -> None:
    store = _store(tmp_path, pinned, others=40)
    core, others = _picked(store, max_items, mode)
    assert (core, len(others)) == expected
    if mode == "hybrid":
        assert others[0]["content"] == "主人的腳踏車停在車站後面"


@pytest.mark.parametrize("mode", ["hybrid", "recent"])
def test_the_order_is_what_it_was(tmp_path: Path, mode: str) -> None:
    """Hers first, then what is important, then what is new."""
    store = _store(tmp_path, pinned=45, others=10)
    found = [m for m in store.retrieve_for_profile("star", query_text=QUESTION, retrieval_mode=mode) if m["kind"] == "core"]
    wanted = [m for m in store.list_memories(kind="core") if m["scope"] in ("shared", "star")]
    wanted.sort(key=lambda m: (m["scope"] != "star", -m["importance"], -m["updated_at"]))
    assert [m["id"] for m in found] == [m["id"] for m in wanted[:40]]


def _as_before(store: MemoryStore, query: str, vector: bytes | None, max_items: int, mode: str) -> list[dict[str, Any]]:
    """How they were chosen until there were more places for pinned ones."""
    with store._lock:
        conn = store._connect()
        try:
            rows = conn.execute(
                "SELECT id, scope, kind, content, importance, source, embedding, embedding_model, created_at, updated_at "
                "FROM memories WHERE scope IN ('shared', 'star') ORDER BY CASE WHEN kind = 'core' THEN 0 ELSE 1 END, "
                "CASE WHEN scope = 'star' THEN 0 ELSE 1 END, importance DESC, updated_at DESC"
            ).fetchall()
            if mode == "recent":
                return [store._row_to_dict(r) for r in rows[:max_items]]
            core, notes = [r for r in rows if r["kind"] == "core"], [r for r in rows if r["kind"] != "core"]
            chosen = [store._row_to_dict(r) for r in core[:max_items]]
            left = max_items - len(chosen)
            if len(notes) <= left:
                return chosen + [store._row_to_dict(r) for r in notes]
            return chosen + store._rank_rows_hybrid(
                conn, notes, query_text=query, query_embedding=vector, embedding_model="omlx:test", preferred_scope="star", allowed_scopes=("shared", "star")
            )[:left]
        finally:
            conn.close()


@pytest.mark.parametrize("mode", ["hybrid", "recent"])
def test_up_to_sixteen_pinned_nothing_changes(tmp_path: Path, mode: str) -> None:
    chance = random.Random(7)
    vector = lambda: pack_embedding([chance.gauss(0, 1) for _ in range(8)])  # noqa: E731
    words = ["咖啡", "腳踏車", "車站", "貓", "早餐", "東京", "停車場", "生日"]
    for pinned in (0, 1, 7, 15, 16):
        for others in (0, 3, 8, 9, 30):
            store = MemoryStore(db_path=tmp_path / f"{pinned}-{others}.db")
            for n in range(pinned + others):
                store.add_memory(
                    f"第 {n} 件事和{chance.choice(words)}、{chance.choice(words)}有關", kind="core" if n < pinned else "note",
                    scope=chance.choice(["shared", "star"]), importance=chance.randint(1, 5), embedding=vector(), embedding_model="omlx:test",
                )
            asked = vector()
            now = store.retrieve_for_profile("star", query_text=QUESTION, query_embedding=asked, embedding_model="omlx:test", retrieval_mode=mode)
            before = _as_before(store, QUESTION, asked, 24, mode)
            assert [m["id"] for m in now] == [m["id"] for m in before], (pinned, others)


def test_the_page_can_tell_that_there_are_too_many() -> None:
    app = create_app()
    with TestClient(app) as client:
        for scope, kind in (("shared", "core"), ("shared", "core"), ("qianwen", "core"), ("qianwen", "note")):
            app.state.memory_store.add_memory(f"第 {app.state.memory_store.stats()['total']} 件事", scope=scope, kind=kind)
        assert client.get("/api/memories").json()["stats"]["core_by_scope"] == {"shared": 2, "qianwen": 1}
        assert client.get("/api/config").json()["memory_max_pinned"] == 40
        assert client.post("/api/config", json={"memory_max_prompt_items": 50}).json()["memory_max_pinned"] == 50
        assert client.post("/api/config", json={"memory_max_prompt_items": 12}).json()["memory_max_pinned"] == 12
