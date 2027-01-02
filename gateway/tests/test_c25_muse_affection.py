"""A character on Meta Muse is never told how close she feels, so nothing is counted or shown (C-25)."""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    app = create_app()

    async def reply(text, history, callbacks):
        await callbacks.on_status("idle")
        return "好喔", "happy"

    for engine in (app.state.muse_engine, app.state.omlx_engine):
        monkeypatch.setattr(engine, "handle_text_turn", reply)
    with TestClient(app) as client:
        client.post("/api/config", json={"memory_embedding_provider": "none", "memory_auto_extract": False})
        client.post("/api/model-profiles", json={"id": "muse", "name": "Meta Muse", "llm_provider": "muse_bridge"})
        client.post("/api/profiles", json={"id": "moon", "name": "小月", "model_profile_id": "qwen"})
        client.post("/api/affection/moon", json={"score": 50})
        client.post("/api/profiles/moon/activate")
        yield client


def score(client: TestClient) -> int:
    return client.get("/api/affection").json()["items"]["moon"]["score"]


def shown(client: TestClient) -> dict | None:
    return next(p for p in client.get("/api/profiles").json()["profiles"] if p["id"] == "moon")["affection"]


def until(ws, kind: str, **more) -> list[dict]:
    seen: list[dict] = []
    for _ in range(80):
        msg = ws.receive()
        if msg.get("text"):
            seen.append(json.loads(msg["text"]))
            if seen[-1]["type"] == kind and all(seen[-1].get(k) == v for k, v in more.items()):
                return seen
    raise AssertionError(f"{kind} did not come")


def talk(ws) -> list[str]:
    """Says something, strokes her head and shakes the watch; returns what the connection was told."""
    ws.send_json({"type": "text", "text": "謝謝你，你好棒"})
    seen = until(ws, "chat_message") + until(ws, "chat_message")
    ws.send_json({"type": "pet"})
    ws.send_json({"type": "shake", "voice_reply": False})
    ws.send_json({"type": "ping"})
    return [e["type"] for e in seen + until(ws, "pong")]


def test_nothing_is_counted_or_shown_and_the_score_comes_back(client: TestClient) -> None:
    client.post("/api/profiles/moon", json={"model_profile_id": "muse"})
    with client.websocket_connect("/ws/monitor") as web, client.websocket_connect("/ws/watch") as watch:
        assert until(web, "welcome")[-1]["profile"]["affection"] is None
        assert until(watch, "welcome")[-1]["affection"] is None
        assert "affection_updated" not in talk(web)
        watch.send_json({"type": "ping"})
        assert "affection_updated" not in [e["type"] for e in until(watch, "pong")]
        assert client.post("/api/send-text", json={"text": "謝謝"}).json()["ok"] is True
        pet = client.post("/api/pet", json={}).json()
        assert (pet["emotion"], pet["affection"]) == ("shy", None)
        assert score(client) == 50 and shown(client) is None

        client.post("/api/profiles/moon", json={"model_profile_id": "qwen"})
        assert until(watch, "profile_changed")[-1]["affection"]["score"] == 50
        assert shown(client)["score"] == 50
        assert "affection_updated" in talk(web)
        end = time.monotonic() + 5
        while score(client) == 50 and time.monotonic() < end:  # what was said is counted after the answer, maybe later than the rest
            time.sleep(0.02)
        assert score(client) != 50


def test_the_score_cannot_be_changed_meanwhile(client: TestClient) -> None:
    client.post("/api/profiles/moon", json={"model_profile_id": "muse"})
    for change in ({"score": 88}, {"reset": True}):
        refused = client.post("/api/affection/moon", json=change)
        assert refused.status_code == 409 and "Meta Muse" in refused.json()["detail"]
    client.post("/api/profiles/moon", json={"model_profile_id": "qwen"})
    assert shown(client)["score"] == 50
    assert client.post("/api/affection/moon", json={"score": 88}).json()["state"]["score"] == 88


def test_other_characters_are_not_affected(client: TestClient) -> None:
    client.post("/api/profiles/moon", json={"model_profile_id": "muse"})
    client.post("/api/profiles/qianwen/activate")
    before = client.get("/api/affection").json()["items"]["qianwen"]["score"]
    with client.websocket_connect("/ws/monitor") as web:
        assert "affection_updated" in talk(web)
    assert client.get("/api/affection").json()["items"]["qianwen"]["score"] != before


def test_her_score_is_still_deleted_with_her_and_the_question_says_so(client: TestClient) -> None:
    client.post("/api/profiles/moon", json={"model_profile_id": "muse"})
    assert client.get("/api/profiles/moon/belongings").json()["affection"] == 50
    assert client.delete("/api/profiles/moon").status_code == 200
    client.post("/api/profiles", json={"id": "moon", "name": "小月", "model_profile_id": "qwen"})
    assert shown(client)["score"] != 50
