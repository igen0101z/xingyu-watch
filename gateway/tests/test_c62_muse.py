"""C-62: the pairing with Meta Muse stays what the user made it, and half an answer is not an answer."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.context import format_service_error
from app.muse_bridge import MuseBridgeClient
from app.muse_sdk import link_client, muse_api
from app.storage import NotSavedError


def bundle(who: str, *, saved_at: float | None = None) -> dict[str, Any]:
    return {
        "pairing": {"access_token": f"access of {who}", "refresh_token": f"refresh of {who}", "username": who, "node_id": f"node {who}", "access_token_saved_at": saved_at or time.time()},
        "identity": {"device_id": f"device {who}"},
        "sdk_token": f"key of {who}",
    }  # fmt: skip


def client_with(folder: Path, *, renewed: Any = (None, 503), machines: Any = ([], 401), meanwhile: Any = lambda: None) -> MuseBridgeClient:
    def renew(*_a: Any) -> Any:
        meanwhile()
        return renewed

    return MuseBridgeClient(data_dir=folder, api_module=SimpleNamespace(api_root=muse_api.api_root, refresh_device_token=renew, fetch_vms_with_status=lambda *_a: machines))


NEW = ({"access_token": "new", "refresh_token": "newer"}, 200)


@pytest.mark.parametrize("renewed", [NEW, (None, 401)])
def test_what_was_unpaired_meanwhile_stays_so(tmp_path: Path, renewed: Any) -> None:
    client = client_with(tmp_path, renewed=renewed, meanwhile=lambda: client.clear_pairing())
    client.import_bundle(bundle=bundle("A", saved_at=1.0))
    asyncio.run(client._maybe_refresh_token())
    assert not client.is_paired() and client.status_dict()["state"] == "unpaired" and not client.status_dict()["last_error"]


@pytest.mark.parametrize("renewed", [NEW, (None, 401)])
def test_a_pairing_brought_in_meanwhile_is_kept(tmp_path: Path, renewed: Any) -> None:
    client = client_with(tmp_path, renewed=renewed, meanwhile=lambda: client.import_bundle(bundle=bundle("B")))
    client.import_bundle(bundle=bundle("A", saved_at=1.0))
    asyncio.run(client._maybe_refresh_token())
    assert client.load_pairing()["refresh_token"] == "refresh of B" and client._state != "auth_error"


def test_a_new_key_is_kept_when_only_the_other_one_was_changed(tmp_path: Path) -> None:
    client = client_with(tmp_path, renewed=NEW, meanwhile=lambda: client.import_bundle(sdk_token="another"))
    client.import_bundle(bundle=bundle("A", saved_at=1.0))
    asyncio.run(client._maybe_refresh_token())
    assert client.load_pairing()["refresh_token"] == "newer" and client.load_sdk_token() == "another"


@pytest.mark.parametrize("stays", ["pairing.json", "identity.json", "sdk_token"])
def test_it_is_said_when_it_could_not_be_deleted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stays: str) -> None:
    client = client_with(tmp_path)
    client.import_bundle(bundle=bundle("A"))
    real = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == stays:
            raise PermissionError(13, "in use")
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(NotSavedError):
        client.clear_pairing()
    assert client.status_dict()["paired"] is (stays == "pairing.json")


@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize("fails", ["_save_identity", "_save_sdk_token"])
def test_two_pairings_are_not_mixed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: str, before: bool) -> None:
    client = client_with(tmp_path / "muse")
    if before:
        client.import_bundle(bundle=bundle("A"))

    def full(*_a: Any) -> None:
        raise NotSavedError(28, "disk full")

    monkeypatch.setattr(client, fails, full)
    with pytest.raises(NotSavedError):
        client.import_bundle(bundle=bundle("B"))
    assert client.is_paired() is before
    if before:
        assert (client.load_pairing()["username"], client.load_identity()["device_id"], client.load_sdk_token()) == ("A", "device A", "key of A")
    else:
        assert not list((tmp_path / "muse").iterdir())


async def until(what: Any) -> None:
    async with asyncio.timeout(3):
        while not what():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("status, says", [(503, "503"), (None, "network error"), (401, "401")])
def test_only_a_refusal_needs_a_new_pairing(tmp_path: Path, status: int | None, says: str) -> None:
    client = client_with(tmp_path, renewed=(None, status))
    client.import_bundle(bundle=bundle("A"))
    assert says in asyncio.run(client.test_connection())["error"]

    async def go() -> None:
        await client.start()
        await until(lambda: client.status_dict()["last_error"])
        await client.stop()

    client.import_bundle(bundle=bundle("A"))
    asyncio.run(go())
    assert (client._state == "auth_error") is (status == 401)
    client.import_bundle(sdk_token="another")  # worth another try
    assert client._state != "auth_error"


def said(text: str, name: str = "delta.text_append") -> dict[str, Any]:
    return {"type": "event", "event": name, "payload": {"message_id": "a", "reply_to_message_id": "u", "text": text, "display_text": text}}


def task(status: str) -> dict[str, Any]:
    return {"type": "event", "event": "task.status", "payload": {"reply_to_message_id": "u", "status": status}}


async def answer(folder: Path, events: list[dict[str, Any]], *, hangs: bool, refuses: dict[str, Any] | None = None, where: str = "send") -> str:
    class Session:
        muse_name, _closed = "Luna", False

        def __init__(self) -> None:
            self.registered, self.sent = asyncio.Event(), asyncio.Event()
            self.registered.set()

        async def open_side_chat(self, session_id: str) -> Any:
            if where == "side chat":
                raise link_client.HttpStreamError(refuses["status"], "/chat/subscribe")
            return link_client.SideChat(session_id=session_id, exists=True)

        async def subscribe_chat(self, _sid: Any = None, *, opened: asyncio.Event) -> Any:
            if where == "subscribe":
                raise link_client.HttpStreamError(refuses["status"], "/chat/subscribe")
            opened.set()
            await self.sent.wait()
            for event in events:
                yield event
            if hangs:
                await asyncio.sleep(60)

        async def send_chat(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            self.sent.set()
            if refuses:
                return {"ok": False, **refuses}
            return {"ok": True, "status": 200, "response": {"result": {"message_id": "u", "session_id": "main"}}}

    client = client_with(folder)

    async def connected() -> Any:
        return Session()

    client.ensure_connected = connected  # type: ignore[method-assign]
    return await client.stream_chat_turn("幾點？", timeout=0.6, session_id="side" if where == "side chat" else "")


HALF, WHOLE = said("明天三"), said("明天三點", "delta.message_done")


@pytest.mark.parametrize("events, hangs", [([HALF], True), ([HALF], False), ([HALF, task("failed")], True), ([task("failed")], True), ([], True), ([], False)])
def test_half_an_answer_is_not_an_answer(tmp_path: Path, events: list[dict[str, Any]], hangs: bool) -> None:
    with pytest.raises(RuntimeError, match="中斷"):
        asyncio.run(answer(tmp_path, events, hangs=hangs))


@pytest.mark.parametrize("events, hangs", [([HALF, WHOLE, task("completed")], True), ([HALF, WHOLE], False), ([HALF, WHOLE], True), ([HALF, task("completed")], True), ([HALF, WHOLE, task("failed")], True)])
def test_a_whole_answer_still_is(tmp_path: Path, events: list[dict[str, Any]], hangs: bool) -> None:
    assert asyncio.run(answer(tmp_path, events, hangs=hangs)).startswith("明天三")


@pytest.mark.parametrize("where", ["send", "subscribe", "side chat"])
@pytest.mark.parametrize("status, says", [(503, "對話模型暫時無法使用（503）"), (529, "對話模型暫時無法使用（529）"), (429, "對話模型已達用量上限或請求過於頻繁（429）"), (500, "對話模型發生內部錯誤（500）"), (403, "Muse 拒絕對話請求：HTTP 403")])
def test_why_muse_does_not_answer(tmp_path: Path, where: str, status: int, says: str) -> None:
    refuses = {"status": status, "response": {"error": {"message": "Limit 5 at 10.0.0.7:9900"}}}
    with pytest.raises(RuntimeError) as failed:
        asyncio.run(answer(tmp_path, [], hangs=True, refuses=refuses, where=where))
    explained = {429: "：Limit 5 at <url>", 403: " (Limit 5 at <url>)"}.get(status, "") if where == "send" else ""
    assert format_service_error(failed.value, kind="llm") == says + explained


def test_why_muse_was_not_reached(tmp_path: Path) -> None:
    def no_machines(*_a: Any) -> Any:
        raise OSError("cannot reach wss://example.com/vm?token=abc at 10.0.0.7:9900")

    client = client_with(tmp_path)
    client._api.fetch_vms_with_status = no_machines
    client.import_bundle(bundle=bundle("A"))
    assert asyncio.run(client.test_connection())["error"] == "連線測試失敗：cannot reach <url> at <url>"
