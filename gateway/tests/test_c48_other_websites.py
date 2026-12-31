"""C-48: while no access key is set, whoever sits at the computer gets in. A website that is open in the same browser must not."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import main as main_mod
from app.config import RuntimeConfigUpdate

HOME = {"Host": "localhost:18765"}
# What browsers send along: (is it let in, headers)
ASKS = [
    pytest.param(True, {}, id="a program, not a browser"),
    pytest.param(True, {"Sec-Fetch-Site": "same-origin"}, id="our page reads something"),
    pytest.param(True, {"Sec-Fetch-Site": "none"}, id="typed into the address bar"),
    pytest.param(True, {"Origin": "http://localhost:18765", "Sec-Fetch-Site": "same-origin"}, id="our page sends something"),
    pytest.param(False, {"Origin": "https://evil.example"}, id="a website"),
    pytest.param(False, {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}, id="a website in a new browser"),
    pytest.param(False, {"Sec-Fetch-Site": "cross-site"}, id="a picture or link on a website"),
    pytest.param(False, {"Origin": "http://localhost:3000"}, id="something else on this computer"),
    pytest.param(False, {"Origin": "http://localhost:18765.evil.example"}, id="an address that looks like ours"),
    pytest.param(False, {"Origin": "null"}, id="a file or a sandboxed frame"),
]


@pytest.fixture
def gateway():
    app = main_mod.create_app()
    with TestClient(app, client=("127.0.0.1", 5000), base_url="http://localhost:18765") as client:
        client.app.state.config_mgr.update(RuntimeConfigUpdate(watchbot_access_token=""))
        yield client


def gets_in(client: TestClient, path: str, headers: dict[str, str]) -> bool:
    try:
        with client.websocket_connect(path, headers=HOME | headers) as ws:
            return ws.receive_json()["type"] == "welcome"
    except WebSocketDisconnect as closed:
        assert closed.code == 4401
        return False


@pytest.mark.parametrize(("welcome", "headers"), ASKS)
def test_without_a_key_only_our_own_pages_get_in(gateway: TestClient, welcome: bool, headers: dict[str, str]) -> None:
    assert gets_in(gateway, "/ws/monitor", headers) is welcome
    assert gets_in(gateway, "/ws/watch", headers) is welcome
    assert (gateway.get("/api/config", headers=headers).status_code == 200) is welcome
    assert (gateway.post("/api/auth/generate-token", headers=headers).status_code == 200) is welcome
    assert bool(gateway.app.state.config_mgr.settings.watchbot_access_token) is welcome  # nobody else made one


def test_a_website_that_was_allowed_gets_in(gateway: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway.app.state.config_mgr.settings, "watchbot_cors_origins", "*, http://localhost:3000/")
    assert gets_in(gateway, "/ws/monitor", {"Origin": "http://localhost:3000"})
    assert not gets_in(gateway, "/ws/monitor", {"Origin": "https://evil.example"})  # "*" lets nobody in
