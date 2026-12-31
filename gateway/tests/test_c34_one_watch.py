"""Tests for C-34: a watch that was used is known even when its app is closed, and only one watch is kept."""
from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import watch_pairing
from app.main import create_app
from app.watch_pairing import MAX_REMOVED, WatchPairingManager

SHARED = "the-shared-key-of-this-test"


@pytest.fixture
def admin():
    with TestClient(create_app()) as client:
        assert client.post("/api/config", json={"watchbot_access_token": SHARED}).status_code == 200
        client.headers["Authorization"] = f"Bearer {SHARED}"
        yield client


def _pair(admin: TestClient, device_id: str, name: str = "手錶") -> str:
    assert admin.post("/api/watches/pairing").status_code == 200
    asked = admin.post("/api/watches/pairing/request", json={"device_id": device_id, "name": name}).json()
    assert admin.post("/api/watches/pairing/approve", json={"code": asked["code"]}).status_code == 200
    return admin.post("/api/watches/pairing/poll", json={"poll_token": asked["poll_token"]}).json()["access_token"]


def _watches(admin: TestClient) -> list[dict[str, Any]]:
    return admin.get("/api/watches").json()["watches"]


def _open(admin: TestClient, key: str = SHARED, device_id: str = "", **hello: str):
    """A connection that has been let in, and said its name."""
    line = admin.websocket_connect("/ws/watch", headers={"Authorization": f"Bearer {key}", **({"X-WatchBot-Device": device_id} if device_id else {})})

    class _Line:
        def __enter__(self):
            self.ws = line.__enter__()
            assert self.ws.receive_json()["type"] == "welcome"
            self.ws.send_json({"type": "hello", "device_id": device_id, **hello})
            self.ws.send_json({"type": "ping"})
            while self.ws.receive_json()["type"] != "pong":
                pass
            return self.ws

        def __exit__(self, *exc):
            return line.__exit__(*exc)

    return _Line()


def _refused(admin: TestClient, key: str, device_id: str = "") -> bool:
    with admin.websocket_connect("/ws/watch", headers={"Authorization": f"Bearer {key}", "X-WatchBot-Device": device_id}) as ws:
        try:
            ws.receive_json()
        except WebSocketDisconnect as gone:
            return gone.code == 4401
    return False


def test_a_watch_with_the_shared_key_is_known_after_it_was_closed(admin) -> None:
    assert _watches(admin) == []
    with _open(admin, device_id="dev-1", name="Galaxy Watch8", model="SM-L320", app_version="2.6"):
        (watch,) = _watches(admin)
        assert (watch["name"], watch["model"], watch["connected"], watch["paired"]) == ("Galaxy Watch8", "SM-L320", True, False)
    (watch,) = _watches(admin)
    assert (watch["name"], watch["connected"]) == ("Galaxy Watch8", False) and watch["last_seen_at"] > 0

    # The same watch again is the same entry, and a restart does not lose it
    with _open(admin, device_id="dev-1"):
        assert [w["id"] for w in _watches(admin)] == [watch["id"]]
    assert [(w["id"], w["name"], w["paired"]) for w in WatchPairingManager().public_list()] == [(watch["id"], "Galaxy Watch8", False)]


def test_an_app_that_does_not_say_which_watch_it_is_works_as_before(admin) -> None:
    with _open(admin):
        assert _watches(admin) == []
    assert not _refused(admin, SHARED)


def test_a_removed_watch_has_to_be_paired_again_even_with_the_shared_key(admin) -> None:
    with _open(admin, device_id="dev-1") as ws:
        (watch,) = _watches(admin)
        assert admin.delete(f"/api/watches/{watch['id']}").status_code == 200
        with pytest.raises(WebSocketDisconnect) as gone:
            while True:
                ws.receive_json()
        assert gone.value.code == 4401
    assert _refused(admin, SHARED, "dev-1") and _watches(admin) == []
    assert WatchPairingManager().was_removed("dev-1")
    assert not _refused(admin, SHARED, "dev-2")  # nobody else is meant

    key = _pair(admin, "dev-1")
    with _open(admin, key, "dev-1"):
        assert [(w["device_id"], w["paired"]) for w in _watches(admin) if w["connected"]] == [("dev-1", True)]


def test_the_old_watch_goes_when_the_new_one_connects_and_not_before(admin) -> None:
    old = _pair(admin, "dev-old", "舊手錶")
    with _open(admin, old, "dev-old"):
        pass
    unused = _pair(admin, "dev-unused", "配對後沒開過")
    new = _pair(admin, "dev-new", "新手錶")
    assert len(_watches(admin)) == 3
    with _open(admin, old, "dev-old"):  # it still works, and pushes nobody out
        assert len(_watches(admin)) == 3

    with _open(admin, new, "dev-new", name="新手錶"):
        assert [w["name"] for w in _watches(admin)] == ["新手錶"]
    assert _refused(admin, old, "dev-old") and _refused(admin, unused, "dev-unused")
    assert [w["name"] for w in WatchPairingManager().public_list()] == ["新手錶"]


def test_the_old_watch_cannot_come_back_with_the_shared_key(admin) -> None:
    with _open(admin, device_id="dev-old"):
        pass
    new = _pair(admin, "dev-new")
    with _open(admin, new, "dev-new"):
        assert _refused(admin, SHARED, "dev-old")
        assert [(w["device_id"], w["connected"]) for w in _watches(admin)] == [("dev-new", True)]


def test_pairing_the_watch_that_uses_the_shared_key_gives_it_a_key_of_its_own(admin) -> None:
    with _open(admin, device_id="dev-1", name="我的手錶"):
        (before,) = _watches(admin)
        key = _pair(admin, "dev-1", "我的手錶")
    with _open(admin, key, "dev-1"):
        (after,) = _watches(admin)
    assert after["id"] == before["id"] and after["paired"] is True
    assert not _refused(admin, SHARED, "dev-1")  # the same watch, whichever key it uses
    assert [w["paired"] for w in _watches(admin)] == [True]


def test_pairing_the_same_watch_again_keeps_its_old_key_until_it_comes_with_the_new_one(admin) -> None:
    first = _pair(admin, "dev-1")
    with _open(admin, first, "dev-1"):
        pass
    assert admin.post("/api/watches/pairing").status_code == 200
    asked = admin.post("/api/watches/pairing/request", json={"device_id": "dev-1", "name": "手錶"}).json()
    assert admin.post("/api/watches/pairing/approve", json={"code": asked["code"]}).status_code == 200
    with _open(admin, first, "dev-1"):  # it has not fetched the new key yet
        assert len(_watches(admin)) == 1
    assert WatchPairingManager().verify_token(first), "also after a restart"
    answer = admin.post("/api/watches/pairing/poll", json={"poll_token": asked["poll_token"]}).json()
    assert answer["status"] == "approved", "connecting with the old key does not use it up"

    third = _pair(admin, "dev-1")  # once more, before the second key was ever used
    assert not _refused(admin, first, "dev-1") and _refused(admin, answer["access_token"], "dev-1")
    with _open(admin, third, "dev-1"):
        assert [w["paired"] for w in _watches(admin)] == [True]
    assert _refused(admin, first, "dev-1") and not WatchPairingManager().verify_token(first)


def test_removing_a_watch_takes_both_of_its_keys(admin) -> None:
    first, second = _pair(admin, "dev-1"), _pair(admin, "dev-1")
    (watch,) = _watches(admin)
    assert admin.delete(f"/api/watches/{watch['id']}").status_code == 200
    assert _refused(admin, first, "dev-1") and _refused(admin, second, "dev-1")


def test_files_of_older_versions_and_for_older_versions(admin) -> None:
    path = watch_pairing.WATCHES_PATH
    entry = {"device_id": "d", "name": "舊", "model": "", "app_version": "", "paired_at": 1.0, "last_seen_at": 2.0}
    path.write_text(json.dumps({"version": 1, "watches": [{**entry, "id": "w_1", "token_hash": "a" * 64}, {**entry, "id": "w_2", "token_hash": "b" * 64}]}), encoding="utf-8")
    kept = WatchPairingManager()
    assert {w["id"] for w in kept.public_list()} == {"w_1", "w_2"} and not kept.get_corrupt_notices()

    # Before C-34 a watch without `token_hash` meant that the file is broken
    kept.on_key_connected("dev-key")
    assert all(w["token_hash"] for w in json.loads(path.read_text(encoding="utf-8"))["watches"])


def test_the_list_of_removed_watches_does_not_grow_for_ever() -> None:
    kept = WatchPairingManager()
    for n in range(MAX_REMOVED + 5):
        assert kept.remove_watch(kept.on_key_connected(f"dev-{n}"))
    assert not kept.was_removed("dev-0") and kept.was_removed(f"dev-{MAX_REMOVED + 4}")


def test_removing_is_undone_when_it_cannot_be_saved(admin, monkeypatch) -> None:
    with _open(admin, device_id="dev-1"):
        pass
    (watch,) = _watches(admin)

    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as broken:
        broken.setattr("app.watch_pairing.atomic_write_json", full)
        assert admin.delete(f"/api/watches/{watch['id']}").status_code == 503
    assert not _refused(admin, SHARED, "dev-1") and len(_watches(admin)) == 1
