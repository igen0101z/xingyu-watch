"""Whether there is a newer version (C-79): the Gateway asks GitHub once a day, and compares the app of the watch itself."""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import WATCH_APP, __version__, config, storage, updates
from app.config import RuntimeConfigUpdate
from app.main import create_app
from app.updates import Updates, UpdatesUnknownError, older, parts

from fake_github import GitHub, github

NEWER = "9.8.7"
KEY = "a-key-of-sixteen-or-more"


@pytest.fixture()
def hub(monkeypatch: pytest.MonkeyPatch) -> Iterator[GitHub]:
    with github() as place:
        monkeypatch.setenv("WATCHBOT_UPDATES_URL", place.url)
        yield place


async def nobody() -> None:
    pass


def fresh(tell: Callable = nobody) -> Updates:
    return Updates(config.ConfigManager(), tell)


def kept() -> Path:
    return config.DATA_DIR / "updates.json"


def heard(line) -> list[dict]:
    """All that has come until now. Waiting for one message would take for ever if it were missing."""
    line.send_json({"type": "ping"})
    messages = [line.receive_json()]
    while messages[-1]["type"] != "pong":
        messages.append(line.receive_json())
    return messages


@pytest.mark.parametrize(("version", "than", "answer"), [
    ("0.9.1", "0.9.2", True), ("0.9.9", "0.9.10", True), ("0.9.1", "v1.0", True), ("1.0", "1.0.0.1", True),
    ("0.9.1", "0.9.1", False), ("0.9.1", "v0.9.1", False), ("1.0", "1.0.0", False), ("0.10.0", "0.9.9", False),
    ("", "0.9.1", False), ("0.9.1", "", False), ("0.9.1", "nightly", False), ("dev", "0.9.1", False), ("0.9.1", "0.9.2-rc1", False), ("0.9.1", "٠.٩.٢", False),
])
def test_which_of_two_versions_is_older(version: str, than: str, answer: bool) -> None:
    assert older(version, than) is answer


def test_the_app_of_the_watch_is_not_newer_than_this_version() -> None:
    """Otherwise a watch would be asked to update to an app that nobody has published."""
    assert parts(WATCH_APP) and not older(__version__, WATCH_APP)


def test_where_it_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    """A mistake here would be silent: whoever does not press the button is not told that it failed."""
    monkeypatch.delenv("WATCHBOT_UPDATES_URL")
    assert updates.address() == "https://api.github.com/repos/igen0101z/xingyu-watch/releases/latest"


def test_docker_passes_the_setting_on() -> None:
    compose = (Path(config.GATEWAY_DIR).parent / "docker-compose.yml").read_text(encoding="utf-8")
    assert "- UPDATE_CHECK_ENABLED=${UPDATE_CHECK_ENABLED:-1}" in compose


def test_a_newer_version_is_found_and_told(hub: GitHub) -> None:
    hub.says = f"v{NEWER}"
    with TestClient(create_app()) as client, client.websocket_connect("/ws/monitor") as page:
        before = page.receive_json()["updates"]
        assert (before["version"], before["latest"], before["newer"], before["url"], before["checked_at"]) == (__version__, "", False, "", 0)
        answer = client.post("/api/updates/check").json()
        assert [m["updates"] for m in heard(page) if m["type"] == "updates"] == [answer]
        assert answer["latest"] == NEWER and answer["newer"] is True and abs(answer["checked_at"] - time.time()) < 20
        assert answer["url"] == f"https://github.com/igen0101z/xingyu-watch/releases/tag/v{NEWER}", "made here, not taken from the answer"
        assert answer["watch_app_url"] == f"https://github.com/igen0101z/xingyu-watch/releases/download/v{WATCH_APP}/xingyu-watch.apk"
    assert fresh().public() == answer, "after a restart it is still known"


@pytest.mark.parametrize("says", [__version__, f"v{__version__}", "0.0.1"])
def test_this_is_the_latest_one(hub: GitHub, says: str) -> None:
    hub.says = says
    now = TestClient(create_app()).post("/api/updates/check").json()
    assert now["latest"] == says.removeprefix("v") and now["newer"] is False
    assert now["url"].endswith(f"/releases/tag/{says}"), "the name as it was given, or there is no such page"


def test_after_updating_it_is_no_longer_newer(hub: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    hub.says = NEWER
    asyncio.run(fresh().check())
    assert fresh().public()["newer"] is True
    monkeypatch.setattr(updates, "__version__", NEWER)
    assert fresh().public()["newer"] is False


def test_github_learns_nothing_about_this_installation(hub: GitHub) -> None:
    asyncio.run(fresh().check())
    (asked,) = hub.asked
    assert asked["user-agent"] == "xingyu" and asked["path"] == "/latest"
    assert set(asked) == {"host", "accept", "accept-encoding", "connection", "user-agent", "path"}


@pytest.mark.parametrize(("status", "says", "words"), [
    (500, NEWER, "GitHub 傳回錯誤（500）"), (403, NEWER, "GitHub 傳回錯誤（403）"), (404, NEWER, "GitHub 傳回錯誤（404）"),
    (200, b"<html>sign in to this network</html>", "無法連線到 GitHub"), (200, b"[]", "無法連線到 GitHub"), (200, b"{}", "無法連線到 GitHub"),
    (200, None, "無法連線到 GitHub"), (200, 99.9, "無法連線到 GitHub"), (200, b"[" * 50_000, "無法連線到 GitHub"), (200, b" " * 1_000_001 + b'{"tag_name": "99.0.0"}', "無法連線到 GitHub"), (200, "nightly", "無法連線到 GitHub"), (200, "../../evil", "無法連線到 GitHub"),
])
def test_an_answer_without_a_version_changes_nothing(hub: GitHub, status: int, says: object, words: str) -> None:
    client = TestClient(create_app())
    hub.says = NEWER
    before = client.post("/api/updates/check").json()
    hub.status, hub.says = status, says
    res = client.post("/api/updates/check")
    assert (res.status_code, res.json()["detail"]) == (503, words)
    assert client.app.state.updates.public() == before == fresh().public()


def test_the_repository_has_a_new_name(hub: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WATCHBOT_UPDATES_URL", hub.url.replace("/latest", "/moved"))
    hub.says = NEWER
    assert TestClient(create_app()).post("/api/updates/check").json()["newer"] is True


def test_without_a_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WATCHBOT_UPDATES_URL", "http://127.0.0.1:9/latest")
    res = TestClient(create_app()).post("/api/updates/check")
    assert (res.status_code, res.json()["detail"]) == (503, "無法連線到 GitHub")
    assert not kept().exists()


def test_only_who_is_signed_in_can_ask(hub: GitHub) -> None:
    client = TestClient(create_app())
    client.app.state.config_mgr.update(RuntimeConfigUpdate(watchbot_access_token=KEY))
    admin = {"Authorization": f"Bearer {KEY}"}
    client.post("/api/watches/pairing", headers=admin)
    asked = client.post("/api/watches/pairing/request", json={"device_id": "w1", "name": "手錶"}).json()
    client.post("/api/watches/pairing/approve", json={"code": asked["code"]}, headers=admin)
    watch = client.post("/api/watches/pairing/poll", json={"poll_token": asked["poll_token"]}).json()["access_token"]
    for headers in ({}, {"Authorization": f"Bearer {watch}"}):
        assert client.post("/api/updates/check", headers=headers).status_code == 401 and hub.asked == []
    assert client.post("/api/updates/check", headers=admin).status_code == 200


def test_once_a_day(hub: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1_800_000_000.0]
    monkeypatch.setattr(updates.time, "time", lambda: now[0])
    u = fresh()
    assert u.due()
    asyncio.run(u.check())
    assert not u.due() and not fresh().due(), "a restart does not count as a new day"
    now[0] += 23 * 3600
    assert not u.due()
    now[0] += 3600
    assert u.due()
    now[0] -= 24 * 3600 + 5
    assert not u.due(), "the clock was put back a little"
    now[0] -= 30 * 24 * 3600
    assert u.due(), "the clock was wrong the last time"
    assert updates.FIRST <= 300 and updates.AGAIN <= 6 * 3600


def test_it_can_be_turned_off(hub: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(create_app())
    u = client.app.state.updates
    assert client.get("/api/config").json()["update_check_enabled"] is True and u.due()
    assert client.post("/api/config", json={"update_check_enabled": False}).json()["update_check_enabled"] is False
    assert not u.due() and not fresh().due()
    assert client.post("/api/updates/check").status_code == 200, "whoever presses the button wants to know"
    monkeypatch.setenv("UPDATE_CHECK_ENABLED", "0")
    config.RUNTIME_CONFIG_PATH.unlink()
    assert not fresh().due(), "also in .env, before the first start"


def test_github_answers_with_an_error_and_is_left_alone_for_a_day(hub: GitHub) -> None:
    u = fresh()
    hub.status = 403
    with pytest.raises(UpdatesUnknownError):
        asyncio.run(u.check())
    for now in (u, fresh()):  # also after a restart
        assert not now.due() and now.public()["checked_at"] == 0


@pytest.mark.parametrize("damage", ["", "{", "[]", "null", "{}", '{"latest": "9.9.9"}', "[" * 50_000, *(f'{{"latest": {tag}, "checked_at": {at}, "asked_at": {asked}}}' for tag, at, asked in (
    ('"9.9.9"', "NaN", 1), ('"9.9.9"', '"soon"', 1), ('"9.9.9"', "null", 1), ('"9.9.9"', "true", 1), ('"9.9.9"', "1e20", 1), ('"9.9.9"', "-1", 1), ('"9.9.9"', 1, "9" * 401), ('"9.9.9"', 0, 1),
    ('"\\" onclick="', 1, 1), (9.9, 1, 1), ('""', 1, 1)))], ids=range(18))
def test_a_damaged_note_is_forgotten(damage: str) -> None:
    kept().write_text(damage, encoding="utf-8")
    u = fresh()
    now = u.public()
    assert (now["latest"], now["newer"], now["checked_at"]) == ("", False, 0) and u.due()


def test_a_full_disk_is_no_reason_to_be_silent(hub: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    def full(*_: object) -> None:
        raise storage.NotSavedError(28, "No space left on device")

    hub.says = NEWER
    monkeypatch.setattr(updates, "atomic_write_json", full)
    assert TestClient(create_app()).post("/api/updates/check").json()["newer"] is True


def running(u: Updates, until: Callable[[], bool] = lambda: False) -> None:
    """A little longer than it takes, to see whether there is more of it."""
    async def run() -> None:
        u.start()
        for _ in range(200):
            if until():
                break
            await asyncio.sleep(0.03)
        await asyncio.sleep(0.3)
        await u.stop()

    asyncio.run(run())


def test_it_looks_by_itself(hub: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(updates, "FIRST", 0)
    monkeypatch.setattr(updates, "AGAIN", 0.01)
    hub.says, told = NEWER, []

    async def tell() -> None:
        told.append(1)

    u = fresh(tell)
    running(u, lambda: bool(told))
    assert u.public()["newer"] and len(hub.asked) == len(told) == 1


def test_it_goes_on_after_a_time_without_network(hub: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    """Within hours, not only the next day: GitHub was not reached."""
    monkeypatch.setattr(updates, "FIRST", 0)
    monkeypatch.setattr(updates, "AGAIN", 0.01)
    tries = []

    def address() -> str:
        tries.append(1)
        if len(tries) < 3:
            raise httpx.ConnectError("no network")
        return hub.url

    monkeypatch.setattr(updates, "address", address)
    hub.says = NEWER
    u = fresh()
    running(u, lambda: len(tries) == 3)
    assert u.public()["newer"] and len(tries) == 3


@pytest.mark.parametrize("trouble", [OSError(24, "Too many open files"), ImportError("socksio"), RecursionError()])
def test_the_next_day_it_looks_again_whatever_happened(hub: GitHub, monkeypatch: pytest.MonkeyPatch, trouble: Exception) -> None:
    monkeypatch.setattr(updates, "FIRST", 0)
    monkeypatch.setattr(updates, "AGAIN", 0.01)
    days, tries = [1_800_000_000.0], []
    monkeypatch.setattr(updates.time, "time", lambda: days[0])

    def address() -> str:
        tries.append(1)
        if len(tries) == 1:
            raise trouble
        return hub.url

    async def run() -> None:
        u.start()
        for day in (1, 2, 3):
            for _ in range(100):
                if len(tries) == day:
                    break
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.15)
            seen.append((len(tries), u.public()["latest"]))
            hub.says = f"v9.0.{day}"
            days[0] += 24 * 3600
        await u.stop()

    monkeypatch.setattr(updates, "address", address)
    u, seen = fresh(), []
    asyncio.run(run())
    assert seen == [(1, ""), (2, "9.0.1"), (3, "9.0.2")]


def test_two_at_once_ask_only_one_time(hub: GitHub) -> None:
    hub.says, hub.wait, told = NEWER, 0.2, []

    async def tell() -> None:
        told.append(1)

    async def both() -> None:
        await asyncio.gather(u.check(), u.check(), u.check(by_itself=True))

    u = fresh(tell)
    asyncio.run(both())
    assert len(hub.asked) == len(told) == 1 and u.public()["newer"]


def test_turned_off_while_it_was_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(updates, "FIRST", 0)
    asked = []

    async def ask() -> str:
        asked.append(1)
        return NEWER

    async def run() -> None:
        async with u._lock:
            u.start()
            await asyncio.sleep(0.05)
            u._config.update(RuntimeConfigUpdate(update_check_enabled=False))
        await asyncio.sleep(0.1)
        await u.stop()

    u = fresh()
    monkeypatch.setattr(u, "_ask", ask)
    asyncio.run(run())
    assert asked == []


def test_github_does_not_answer(hub: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whoever presses the button is told, and stopping the gateway does not wait for it."""
    hub.wait = 2
    limit = asyncio.timeout
    monkeypatch.setattr(updates.asyncio, "timeout", lambda seconds: limit(seconds and seconds / 100))
    u = fresh()
    with pytest.raises(UpdatesUnknownError, match="無法連線到 GitHub"):
        asyncio.run(u.check())
    assert not u.due(), "it may have been asked"
    monkeypatch.undo()
    monkeypatch.setattr(updates, "FIRST", 0)

    async def run() -> float:
        u.start()
        await asyncio.sleep(0.3)
        began = time.monotonic()
        await u.stop()
        return time.monotonic() - began

    u._asked_at = 0
    assert asyncio.run(run()) < 1


def test_turned_off_it_never_looks(hub: GitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(updates, "FIRST", 0)
    monkeypatch.setattr(updates, "AGAIN", 0.01)
    u = fresh()
    u._config.update(RuntimeConfigUpdate(update_check_enabled=False))
    running(u, lambda: True)
    assert hub.asked == []


def test_it_begins_and_ends_with_the_gateway() -> None:
    app = create_app()
    with TestClient(app):
        task = app.state.updates._task
        assert task is not None and not task.done()
    assert task.cancelled()


@pytest.mark.parametrize(("app_version", "old"), [("0.0.9", True), (WATCH_APP, False), ("99.0.0", False), ("", False), ("debug", False)])
def test_the_app_of_a_watch(app_version: str, old: bool) -> None:
    client = TestClient(create_app())
    client.app.state.config_mgr.update(RuntimeConfigUpdate(watchbot_access_token=KEY))
    client.headers["Authorization"] = f"Bearer {KEY}"
    with client.websocket_connect("/ws/watch", headers={"Authorization": f"Bearer {KEY}", "X-WatchBot-Device": "w1"}) as watch:
        assert "updates" not in watch.receive_json(), "the watch is not told"
        watch.send_json({"type": "hello", "device_id": "w1", "name": "Galaxy Watch8", "model": "SM-L330", "app_version": app_version})
        heard(watch)
        (known,) = client.get("/api/watches").json()["watches"]
        assert known["app_is_old"] is old and known["name"] == "Galaxy Watch8"


def test_after_updating_the_watch_it_is_no_longer_old() -> None:
    client = TestClient(create_app())
    client.app.state.config_mgr.update(RuntimeConfigUpdate(watchbot_access_token=KEY))
    client.headers["Authorization"] = f"Bearer {KEY}"
    with client.websocket_connect("/ws/monitor", headers={"Authorization": f"Bearer {KEY}"}) as page:
        for version, old in (("0.0.9", True), (WATCH_APP, False)):
            with client.websocket_connect("/ws/watch", headers={"Authorization": f"Bearer {KEY}", "X-WatchBot-Device": "w1"}) as watch:
                watch.send_json({"type": "hello", "device_id": "w1", "name": "Galaxy Watch8", "model": "SM-L330", "app_version": version})
                heard(watch)
                told = [m for m in heard(page) if m["type"] == "watches_updated"][-1]["watches"][0]
                assert (told["app_version"], told["app_is_old"]) == (version, old)


def test_the_note_has_nothing_else_in_it(hub: GitHub) -> None:
    asyncio.run(fresh().check())
    assert set(json.loads(kept().read_text(encoding="utf-8"))) == {"latest", "checked_at", "asked_at"}
