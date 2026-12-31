"""C-50: who is not signed in can only send something small. A request is kept in memory until it is complete."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.auth import MAX_PUBLIC_BODY
from app.main import create_app

KEY = "a-key-only-for-this-test-0123456789"
OPEN = ["/api/auth/login", "/api/watches/pairing/request", "/api/watches/pairing/poll"]


@pytest.fixture
def stranger(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WATCHBOT_ACCESS_TOKEN", KEY)
    with TestClient(create_app(), base_url="http://192.168.1.10:18765", client=("192.168.1.66", 5000)) as client:
        yield client


async def send(app, path: str, parts: int, says_how_long: bool) -> tuple[int, str, int]:
    """Sends parts of 16 KB to the program itself. Answers with the status, the words and how many parts it took."""
    taken, answer = 0, []
    headers = [(b"host", b"192.168.1.10:18765"), (b"content-type", b"application/json"), (b"accept-language", b"zh-TW")]
    if says_how_long:
        headers.append((b"content-length", str(parts * 16384).encode()))

    async def receive() -> dict:
        nonlocal taken
        taken += 1
        return {"type": "http.request", "body": b" " * 16384, "more_body": taken < parts}

    async def answered(message: dict) -> None:
        answer.append(message)

    await app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
               "query_string": b"", "headers": headers, "client": ("192.168.1.66", 5000), "server": ("192.168.1.10", 18765)}, receive, answered)
    return answer[0]["status"], b"".join(m.get("body", b"") for m in answer[1:]).decode(), taken


@pytest.mark.parametrize("says_how_long", [True, False])
@pytest.mark.parametrize("path", OPEN)
def test_a_stranger_cannot_fill_the_memory(stranger: TestClient, path: str, says_how_long: bool) -> None:
    status, words, taken = stranger.portal.call(send, stranger.app, path, 1000, says_how_long)
    assert (status, json.loads(words)["detail"]) == (413, "傳送的內容過大")
    assert taken == MAX_PUBLIC_BODY // 16384 + 1  # the rest was never read


def test_what_is_sent_normally_still_arrives(stranger: TestClient) -> None:
    assert stranger.post("/api/auth/login", json={"token": KEY}).status_code == 200
    fits = {"device_id": "d", "name": "手錶" * 9000}
    assert MAX_PUBLIC_BODY * 0.8 < len(json.dumps(fits, ensure_ascii=False).encode()) < MAX_PUBLIC_BODY
    assert stranger.post(OPEN[1], json=fits).status_code == 403  # it was read: pairing is not open


def test_who_is_signed_in_can_send_more(stranger: TestClient) -> None:
    much = {"name": "x" * (MAX_PUBLIC_BODY * 2)}
    assert stranger.patch("/api/config", json=much, headers={"X-WatchBot-Token": KEY}).status_code != 413
    assert stranger.patch("/api/config", json=much).status_code == 401


def test_a_recording_that_is_too_large_leaves_the_old_one(stranger: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.voice_profiles._MAX_AUDIO_BYTES", 1000)
    signed_in = {"X-WatchBot-Token": KEY}
    voice = stranger.get("/api/voice-profiles", headers=signed_in).json()["voice_profiles"][0]["id"]
    send_in = lambda size: stranger.post(f"/api/voice-profiles/{voice}/ref-audio", files={"file": ("a.mp3", b"x" * size)}, headers=signed_in)
    heard = lambda: stranger.get(f"/api/voice-profiles/{voice}/ref-audio?lang=zh", headers=signed_in).content
    assert send_in(1000).status_code == 200
    answer = send_in(1001)
    assert (answer.status_code, answer.json()["detail"]) == (400, "參考音檔不得超過 18 MB")
    assert heard() == b"x" * 1000
