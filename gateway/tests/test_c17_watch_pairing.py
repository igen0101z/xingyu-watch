"""Tests for C-17: Watch pairing (6-digit code), scoped per-watch tokens, single-watch eviction, and URL normalization."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import time
from typing import Any

import pytest
from console_page import ConsolePage
from fastapi.testclient import TestClient
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from app.auth import PUBLIC_EXACT_PATHS, normalize_watch_ws_url
from app.main import create_app
from app.watch_pairing import APPROVED_GRACE_SEC, PAIRING_WINDOW_SEC, WatchPairingManager


def _pair_watch(
    admin: TestClient,
    watch_client: TestClient,
    *,
    device_id: str = "dev-watch-1",
    name: str = "Galaxy Watch 8",
    model: str = "SM-L320",
    replaces: bool = False,
) -> tuple[dict[str, Any], str, str]:
    """Drive the full pairing flow and return `(watch_record, access_token, poll_token)`."""
    r_start = admin.post("/api/watches/pairing")
    assert r_start.status_code == 200
    assert r_start.json()["active"] is True

    r_req = watch_client.post(
        "/api/watches/pairing/request",
        json={"device_id": device_id, "name": name, "model": model},
    )
    assert r_req.status_code == 200
    req_data = r_req.json()
    code = req_data["code"]
    poll_token = req_data["poll_token"]
    assert len(code) == 6 and code.isdigit()
    assert req_data["interval"] == 3

    # Lookup shows watch name & model without leaking secrets
    r_look = admin.post("/api/watches/pairing/lookup", json={"code": f"{code[:3]} {code[3:]}"})
    assert r_look.status_code == 200
    assert r_look.json() == {"name": name, "model": model, "replaces": replaces}

    # Polling before approval -> waiting
    r_wait = watch_client.post("/api/watches/pairing/poll", json={"poll_token": poll_token})
    assert r_wait.status_code == 200
    assert r_wait.json()["status"] == "waiting"

    # Approve -> returns public watch info (NO plaintext access_token!) and closes pairing window
    r_ok = admin.post("/api/watches/pairing/approve", json={"code": code})
    assert r_ok.status_code == 200
    approve_body = r_ok.json()
    assert "access_token" not in approve_body
    assert "token_hash" not in approve_body["watch"]
    assert approve_body["pairing"]["active"] is False

    # Poll returns approved + watch's own access_token
    r_poll = watch_client.post("/api/watches/pairing/poll", json={"poll_token": poll_token})
    assert r_poll.status_code == 200
    poll_body = r_poll.json()
    assert poll_body["status"] == "approved"
    watch_token = poll_body["access_token"]
    assert watch_token.startswith("wbw_") and len(watch_token) >= 28

    return approve_body["watch"], watch_token, poll_token


def test_c17_normalize_watch_ws_url_table() -> None:
    """Shared URL normalization truth table (must match Kotlin GatewayClient.normalizeWsUrl)."""
    cases = [
        ("192.168.1.50", "ws://192.168.1.50:18765/ws/watch"),
        ("192.168.1.50:9000", "ws://192.168.1.50:9000/ws/watch"),
        ("10.0.0.12", "ws://10.0.0.12:18765/ws/watch"),
        ("172.20.1.8:8080", "ws://172.20.1.8:8080/ws/watch"),
        ("100.64.1.5", "ws://100.64.1.5:18765/ws/watch"),
        ("nas.local", "ws://nas.local:18765/ws/watch"),
        ("nas.local:9000", "ws://nas.local:9000/ws/watch"),
        ("localhost", "ws://localhost:18765/ws/watch"),
        ("watch.example.com", "wss://watch.example.com/ws/watch"),
        ("10.evil.com", "wss://10.evil.com/ws/watch"),
        ("192.168.1.1.example.com", "wss://192.168.1.1.example.com/ws/watch"),
        ("https://watch.example.com", "wss://watch.example.com/ws/watch"),
        ("http://192.168.1.50:9000", "ws://192.168.1.50:9000/ws/watch"),
        ("ws://192.168.1.50:18765/ws/watch", "ws://192.168.1.50:18765/ws/watch"),
        ("wss://watch.example.com/ws/watch", "wss://watch.example.com/ws/watch"),
        ("", ""),
    ]
    for raw, expected in cases:
        assert normalize_watch_ws_url(raw) == expected, f"Failed for {raw!r}"


WRONG_ADDRESS = (400, {"detail": "外網網址格式錯誤，須以 https 或 wss 開頭"})


@pytest.mark.parametrize("raw", ["http://my.example.com", "http://my.example.com:18765", "ws://my.example.com/ws/watch", "HTTP://My.Example.com", "http://203.0.113.5:18765", "http://192.168.1.1.example.com", "http://[2001:db8::5]:18765", "http://nas:18765", "http://[2001:db8::1:18765", "[2001:db8::1"])
def test_an_address_that_the_watch_would_not_use_is_not_saved(raw: str) -> None:
    """Outside the home network it only connects with wss, so with these it never did, and nobody said why."""
    app = create_app()
    admin = ConsolePage(app)
    for r in (admin.post("/api/config", json={"watchbot_public_url": raw, "omlx_max_tokens": 222}), admin.post("/api/remote/push-watch", json={"remote_url": raw})):
        assert (r.status_code, r.json()) == WRONG_ADDRESS
    settings = app.state.config_mgr.settings
    assert settings.watchbot_public_url == "" and settings.omlx_max_tokens != 222


@pytest.mark.parametrize("raw, kept", [
    ("http://192.168.1.50:9000", "ws://192.168.1.50:9000/ws/watch"),
    ("http://100.64.1.5:18765", "ws://100.64.1.5:18765/ws/watch"),  # Tailscale
    ("ws://nas.local", "ws://nas.local/ws/watch"),
    ("my.example.com", "wss://my.example.com/ws/watch"),
    ("my.example.com:8443", "wss://my.example.com:8443/ws/watch"),
    ("https://my.example.com", "wss://my.example.com/ws/watch"),
    ("", ""),
])
def test_an_address_that_the_watch_uses_is_saved(raw: str, kept: str) -> None:
    admin = ConsolePage(create_app())
    assert admin.post("/api/config", json={"watchbot_public_url": raw}).json()["watchbot_public_url"] == kept


@pytest.mark.parametrize("old", ["ws://my.example.com/ws/watch", "http://my.example.com"])  # from the page, or from .env
def test_a_wrong_address_from_before_holds_up_nothing(old: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WATCHBOT_PUBLIC_URL", old)
    admin = ConsolePage(create_app())
    assert admin.post("/api/config", json={"omlx_max_tokens": 222}).json()["watchbot_public_url"] == old
    assert admin.get("/api/health").json()["public_ws_url"] == "ws://my.example.com/ws/watch"
    assert admin.post("/api/config", json={"omlx_max_tokens": 223, "watchbot_public_url": old}).status_code == 200  # sent along unchanged
    # Otherwise a watch with the shared key would not hear of a new key, and could never connect again
    key = admin.post("/api/auth/generate-token").json()["token"]
    with admin.websocket_connect("/ws/watch", headers=_bearer(key)) as watch:
        assert watch.receive_json()["type"] == "welcome"
        assert admin.post("/api/remote/push-watch", json={"remote_url": old}).status_code == 200
        assert watch.receive_json()["access_token"] == key
    r = admin.post("/api/config", json={"watchbot_public_url": "http://other.example.com"})
    assert (r.status_code, r.json()) == WRONG_ADDRESS
    assert admin.post("/api/config", json={"watchbot_public_url": "https://my.example.com"}).json()["watchbot_public_url"] == "wss://my.example.com/ws/watch"


def test_an_address_in_the_env_file_that_is_none_holds_up_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WATCHBOT_PUBLIC_URL", "http://[2001:db8::1:18765")
    admin = ConsolePage(create_app())
    assert admin.get("/api/health").json()["public_ws_url"] == ""
    _pair_watch(admin, admin)


def test_c17_pairing_flow_limits_expiry_repoll_and_no_secret_leaks(caplog: pytest.LogCaptureFixture, tmp_path: Path) -> None:
    """Full lifecycle: closed=403, bad code=404, re-request invalidates old, >5=429, expiry, 2-min re-poll grace, zero leaks."""
    now = [1_700_000_000.0]
    app = create_app()
    app.state.watch_mgr._now = lambda: now[0]

    admin = ConsolePage(app)
    lan_watch = TestClient(app, base_url="http://192.168.1.10:18765", client=("192.168.1.55", 51000))

    # 1) Pairing is closed by default -> 403
    r_closed = lan_watch.post("/api/watches/pairing/request", json={"device_id": "d1", "name": "W1", "model": "M1"})
    assert r_closed.status_code == 403

    # 2) Start pairing, same watch re-requests -> old code invalidated, only new code works
    assert admin.post("/api/watches/pairing").status_code == 200
    r1 = lan_watch.post("/api/watches/pairing/request", json={"device_id": "d1", "name": "W1", "model": "M1"}).json()
    r2 = lan_watch.post("/api/watches/pairing/request", json={"device_id": "d1", "name": "W1", "model": "M1"}).json()
    assert r1["code"] != r2["code"] or r1["poll_token"] != r2["poll_token"]
    assert admin.post("/api/watches/pairing/lookup", json={"code": r1["code"]}).status_code == 404
    assert admin.post("/api/watches/pairing/lookup", json={"code": r2["code"]}).status_code == 200
    nobody = next(c for c in ("000000", "111111") if c != r2["code"])  # either of them can be a real code
    assert admin.post("/api/watches/pairing/lookup", json={"code": nobody}).status_code == 404

    # 3) Up to 5 distinct watches waiting -> 6th returns 429
    for idx in range(2, 6):
        r = lan_watch.post("/api/watches/pairing/request", json={"device_id": f"d{idx}", "name": f"W{idx}", "model": "M"})
        assert r.status_code == 200
    r_over = lan_watch.post("/api/watches/pairing/request", json={"device_id": "d6", "name": "W6", "model": "M"})
    assert r_over.status_code == 429

    # 4) Restarting pairing invalidates all previous waiting codes
    assert admin.post("/api/watches/pairing").status_code == 200
    assert admin.post("/api/watches/pairing/lookup", json={"code": r2["code"]}).status_code == 404

    # 5) Window expires after 5 minutes -> lookup/approve 404, poll expired
    r_exp = lan_watch.post("/api/watches/pairing/request", json={"device_id": "d-exp", "name": "Exp", "model": "M"}).json()
    now[0] += PAIRING_WINDOW_SEC + 1.0
    assert admin.post("/api/watches/pairing/lookup", json={"code": r_exp["code"]}).status_code == 404
    assert admin.post("/api/watches/pairing/approve", json={"code": r_exp["code"]}).status_code == 404
    assert lan_watch.post("/api/watches/pairing/poll", json={"poll_token": r_exp["poll_token"]}).json()["status"] == "expired"

    # 6) Cancel pairing invalidates waiting codes
    assert admin.post("/api/watches/pairing").status_code == 200
    r_can = lan_watch.post("/api/watches/pairing/request", json={"device_id": "d-can", "name": "Can", "model": "M"}).json()
    assert admin.delete("/api/watches/pairing").status_code == 200
    assert admin.post("/api/watches/pairing/lookup", json={"code": r_can["code"]}).status_code == 404

    # 7) Full end-to-end pairing with log capture -> neither 6-digit code nor access_token ever logged or saved in plaintext!
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        assert admin.post("/api/config", json={"watchbot_public_url": "https://watch.example.com"}).status_code == 200
        assert admin.post("/api/watches/pairing").status_code == 200
        req_out = lan_watch.post("/api/watches/pairing/request", json={"device_id": "dev-main", "name": "My Watch", "model": "GW8"}).json()
        code = req_out["code"]
        poll_token = req_out["poll_token"]
        app_out = admin.post("/api/watches/pairing/approve", json={"code": code}).json()
        assert app_out["ok"] is True

        # Re-polling within 2 minutes returns the same token + remote_url (handles dropped HTTP responses)
        p1 = lan_watch.post("/api/watches/pairing/poll", json={"poll_token": poll_token}).json()
        now[0] += 60.0
        p2 = lan_watch.post("/api/watches/pairing/poll", json={"poll_token": poll_token}).json()
        assert p1 == p2
        assert p1["status"] == "approved"
        assert p1["remote_url"] == "wss://watch.example.com/ws/watch"
        tok = p1["access_token"]

        # Once the watch connects with the token, poll stops handing it out immediately!
        with lan_watch.websocket_connect("/ws/watch", headers={"Authorization": f"Bearer {tok}"}) as ws:
            welcome = ws.receive_json()
            assert welcome["type"] == "welcome"
            p3 = lan_watch.post("/api/watches/pairing/poll", json={"poll_token": poll_token}).json()
            assert p3["status"] == "expired"

    # Verify watches.json has ONLY SHA-256 hash, NEVER plaintext token or code
    raw_disk = app.state.watch_mgr.file_path.read_text(encoding="utf-8")
    assert tok not in raw_disk
    assert code not in raw_disk
    assert poll_token not in raw_disk

    # Verify logs contain NEITHER the 6-digit code NOR the plaintext token NOR poll_token
    log_text = "\n".join(r.getMessage() for r in caplog.records)
    assert tok not in log_text
    assert code not in log_text
    assert poll_token not in log_text

    # 8) Verify 2-minute grace expires if watch never connects
    assert admin.post("/api/watches/pairing").status_code == 200
    r_g = lan_watch.post("/api/watches/pairing/request", json={"device_id": "dev-grace", "name": "G", "model": "M"}).json()
    assert admin.post("/api/watches/pairing/approve", json={"code": r_g["code"]}).status_code == 200
    now[0] += APPROVED_GRACE_SEC + 1.0
    assert lan_watch.post("/api/watches/pairing/poll", json={"poll_token": r_g["poll_token"]}).json()["status"] == "expired"


def test_c17_watch_token_strictly_scoped_across_every_app_route() -> None:
    """Iterate EVERY route in app.routes: watch token ONLY works on `/ws/watch` and `GET /api/rigs/...`, 401 everywhere else."""
    app = create_app()
    admin = ConsolePage(app)
    shared_tok = admin.post("/api/auth/generate-token").json()["token"]
    assert shared_tok

    lan_watch = TestClient(app, base_url="http://192.168.1.10:18765", client=("192.168.1.55", 51000))
    _watch, watch_tok, _ = _pair_watch(admin, lan_watch, device_id="dev-scope")
    headers = {"Authorization": f"Bearer {watch_tok}"}

    # 1) Allowed: /ws/watch
    with lan_watch.websocket_connect("/ws/watch", headers=headers) as ws:
        assert ws.receive_json()["type"] == "welcome"

    # 2) Allowed: GET /api/rigs/{avatar_id} & assets & face.webp (returns 200 or 404, NEVER 401!)
    assert lan_watch.get("/api/rigs/qianwen", headers=headers).status_code == 200
    assert lan_watch.get("/api/rigs/qianwen/assets/missing.png", headers=headers).status_code == 404
    assert lan_watch.get("/api/rigs/qianwen/face.webp", headers=headers).status_code in (200, 404)

    # 3) Denied: /ws/monitor -> 4401
    with lan_watch.websocket_connect("/ws/monitor", headers=headers) as bad_mon:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            bad_mon.receive_json()
        assert exc_info.value.code == 4401

    # 4) Public status/health/login must NOT treat watch token as admin
    h = lan_watch.get("/api/health", headers=headers).json()
    assert h["authenticated"] is False and "lan_ips" not in h
    st = lan_watch.get("/api/auth/status", headers=headers).json()
    assert st["authenticated"] is False
    assert lan_watch.post("/api/auth/login", json={"token": watch_tok}).status_code == 401

    # 5) Exhaustively check EVERY HTTP & WS route registered on `app.routes` (including sub-routers!)
    def _iter_routes(routes):
        for r in routes:
            if hasattr(r, "original_router"):
                yield from _iter_routes(r.original_router.routes)
            elif hasattr(r, "routes") and not isinstance(r, (Route, WebSocketRoute)):
                yield from _iter_routes(r.routes)
            else:
                yield r

    checked_http = 0
    checked_ws: list[str] = []
    for route in _iter_routes(app.routes):
        if isinstance(route, WebSocketRoute):
            checked_ws.append(route.path)
            if route.path != "/ws/watch":
                with lan_watch.websocket_connect(route.path, headers=headers) as bad_ws:
                    with pytest.raises(WebSocketDisconnect) as exc_info:
                        bad_ws.receive_json()
                    assert exc_info.value.code == 4401, f"Watch token MUST get 4401 on WS {route.path}"
            continue
        if not isinstance(route, Route):
            continue
        path = route.path
        if path.startswith(("/openapi", "/docs", "/redoc")):
            continue
        if path in PUBLIC_EXACT_PATHS:
            continue
        # Substitute path parameters with dummy values
        concrete = (
            path.replace("{profile_id}", "qianwen")
            .replace("{mp_id}", "qwen")
            .replace("{vp_id}", "qianwen")
            .replace("{avatar_id}", "qianwen")
            .replace("{filename}", "layer.png")
            .replace("{mem_id}", "1")
            .replace("{server_id}", "s1")
            .replace("{watch_id}", "w1")
        )
        for method in sorted(m for m in (route.methods or set()) if m not in ("HEAD", "OPTIONS")):
            if method == "GET" and concrete.startswith("/api/rigs/"):
                continue
            resp = lan_watch.request(method, concrete, headers=headers)
            assert resp.status_code == 401, f"Watch token MUST get 401 on {method} {concrete}, got {resp.status_code}"
            checked_http += 1
    assert checked_http >= 70
    assert "/ws/monitor" in checked_ws and "/ws/watch" in checked_ws

    # Even from localhost 127.0.0.1 when shared token is cleared, watch token STILL gets 401 on admin routes!
    assert admin.post("/api/config", json={"watchbot_access_token": ""}).status_code == 200
    assert admin.get("/api/config", headers=headers).status_code == 401
    assert admin.get("/api/rigs/qianwen", headers=headers).status_code == 200


def test_c17_removal_disconnects_shared_key_rotation_and_tokenless_gateway() -> None:
    """Removing watch disconnects with 4401; rotating shared token does not break paired watch; tokenless Gateway lets paired watch in while blocking unauthenticated non-loopback."""
    app = create_app()
    admin = ConsolePage(app)
    lan_watch = TestClient(app, base_url="http://192.168.1.10:18765", client=("192.168.1.55", 51000))

    # Gateway has NO shared token configured
    assert admin.get("/api/config").json()["access_token_enabled"] is False
    # Unauthenticated non-loopback device is rejected
    assert lan_watch.get("/api/config").status_code == 401
    with lan_watch.websocket_connect("/ws/watch") as bad_ws:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            bad_ws.receive_json()
        assert exc_info.value.code == 4401

    # Pair watch while Gateway has NO shared token -> paired watch CAN connect from non-loopback!
    watch, watch_tok, _ = _pair_watch(admin, lan_watch, device_id="dev-tokenless")
    headers = {"Authorization": f"Bearer {watch_tok}"}
    with lan_watch.websocket_connect("/ws/watch", headers=headers) as ws:
        assert ws.receive_json()["type"] == "welcome"
        assert lan_watch.get("/api/rigs/qianwen", headers=headers).status_code == 200
        assert lan_watch.get("/api/config", headers=headers).status_code == 401

    # Set and then rotate shared admin token -> paired watch STILL connects cleanly!
    t1 = admin.post("/api/auth/generate-token").json()["token"]
    t2 = admin.post("/api/auth/generate-token").json()["token"]
    assert t1 != t2
    with lan_watch.websocket_connect("/ws/watch", headers=headers) as ws:
        assert ws.receive_json()["type"] == "welcome"
        # Removing watch immediately disconnects it with 4401!
        r_del = admin.delete(f"/api/watches/{watch['id']}")
        assert r_del.status_code == 200
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_json()
        assert exc_info.value.code == 4401

    # Removed watch token can no longer connect (even from loopback!)
    with admin.websocket_connect("/ws/watch", headers=headers) as ws_revoked:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws_revoked.receive_json()
        assert exc_info.value.code == 4401


def test_c17_push_watch_does_not_overwrite_paired_watch_token() -> None:
    """`POST /api/remote/push-watch` sends only `remote_url` to paired watches, while legacy shared-token watches still receive `access_token`."""
    app = create_app()
    admin = ConsolePage(app)
    shared_tok = admin.post("/api/auth/generate-token").json()["token"]
    lan_watch = TestClient(app, base_url="http://192.168.1.10:18765", client=("192.168.1.55", 51000))

    _, watch_tok, _ = _pair_watch(admin, lan_watch, device_id="dev-push-paired")

    # 1) Paired watch gets ONLY remote_url (no access_token!)
    with lan_watch.websocket_connect("/ws/watch", headers={"Authorization": f"Bearer {watch_tok}"}) as ws_paired:
        assert ws_paired.receive_json()["type"] == "welcome"
        res = admin.post("/api/remote/push-watch", json={"remote_url": "https://watch.example.com"})
        assert res.status_code == 200
        assert res.json()["token_synced"] is False
        ev = ws_paired.receive_json()
        assert ev == {"type": "sync_remote_config", "remote_url": "wss://watch.example.com/ws/watch"}
        assert "access_token" not in ev

    # 2) Legacy shared-token watch still gets remote_url + shared access_token
    with lan_watch.websocket_connect("/ws/watch", headers={"Authorization": f"Bearer {shared_tok}"}) as ws_legacy:
        assert ws_legacy.receive_json()["type"] == "welcome"
        res = admin.post("/api/remote/push-watch", json={"remote_url": "https://watch.example.com"})
        assert res.status_code == 200
        assert res.json()["token_synced"] is True
        ev = ws_legacy.receive_json()
        assert ev == {
            "type": "sync_remote_config",
            "remote_url": "wss://watch.example.com/ws/watch",
            "access_token": shared_tok,
        }


def test_c17_single_watch_eviction_4409_and_telemetry_reset_rules() -> None:
    """Second watch evicts first with 4409 and clears telemetry; same watch reconnecting keeps telemetry and gets 1000."""
    app = create_app()
    admin = ConsolePage(app)
    lan_watch = TestClient(app, base_url="http://192.168.1.10:18765", client=("192.168.1.55", 51000))

    w1, tok1, _ = _pair_watch(admin, lan_watch, device_id="dev-A", name="Watch A", model="GW8")

    # Watch A connects and sends telemetry + hello metadata
    with lan_watch.websocket_connect("/ws/watch", headers={"Authorization": f"Bearer {tok1}"}) as ws_a1:
        assert ws_a1.receive_json()["type"] == "welcome"
        ws_a1.send_json({"type": "hello", "device_id": "dev-A", "name": "Watch A", "model": "GW8", "app_version": "2.6.0"})
        ws_a1.send_json({"type": "telemetry", "heart_rate": 84, "steps": 3210, "battery": 88})
        ws_a1.send_json({"type": "ping"})
        assert ws_a1.receive_json()["type"] == "pong"
        tel = admin.get("/api/watch/telemetry").json()["telemetry"]
        assert tel["heart_rate"] == 84 and tel["steps"] == 3210 and tel["battery"] == 88

        # Same watch A reconnects (e.g. network handoff): its old socket is closed with 1000, telemetry is PRESERVED!
        # Not 4409, which means "stop reconnecting": if the two connections arrive in the wrong order, this is the live one
        with lan_watch.websocket_connect("/ws/watch", headers={"Authorization": f"Bearer {tok1}"}) as ws_a2:
            assert ws_a2.receive_json()["type"] == "welcome"
            with pytest.raises(WebSocketDisconnect) as exc_same:
                ws_a1.receive_json()
            assert exc_same.value.code == 1000
            tel_same = admin.get("/api/watch/telemetry").json()["telemetry"]
            assert tel_same["heart_rate"] == 84 and tel_same["steps"] == 3210 and tel_same["battery"] == 88

            # Different watch B is paired. Watch A stays until B connects; then it gets 4409 AND telemetry is CLEARED!
            w2, tok2, _ = _pair_watch(admin, lan_watch, device_id="dev-B", name="Watch B", model="GW7", replaces=True)
            kept = {w["id"]: w for w in admin.get("/api/watches").json()["watches"]}
            assert kept[w1["id"]]["connected"] is True and kept[w1["id"]]["app_version"] == "2.6.0"
            with lan_watch.websocket_connect("/ws/watch", headers={"Authorization": f"Bearer {tok2}"}) as ws_b:
                assert ws_b.receive_json()["type"] == "welcome"
                with pytest.raises(WebSocketDisconnect) as exc_diff:
                    ws_a2.receive_json()
                assert exc_diff.value.code == 4409
                tel_cleared = admin.get("/api/watch/telemetry").json()["telemetry"]
                assert tel_cleared["has_data"] is False
                assert tel_cleared["heart_rate"] is None
                assert tel_cleared["steps"] is None
                assert tel_cleared["battery"] is None

                # Only one watch is kept: B (C-34)
                watches = admin.get("/api/watches").json()["watches"]
                assert [(w["id"], w["connected"]) for w in watches] == [(w2["id"], True)]


def test_c17_corrupt_watches_json_starts_safely_with_warning(tmp_path: Path) -> None:
    """Corrupt watches.json is preserved as `.corrupt-*`, reported via storage warnings, and Gateway starts normally."""
    import app.watch_pairing as wp_mod

    corrupt_path = wp_mod.WATCHES_PATH
    assert corrupt_path is not None
    corrupt_path.write_text("{broken json!!!", encoding="utf-8")

    app = create_app()
    client = TestClient(app)

    r_list = client.get("/api/watches")
    assert r_list.status_code == 200
    assert r_list.json()["watches"] == []

    warnings = client.get("/api/storage/warnings").json()["warnings"]
    assert any(w["store"] == "watches" for w in warnings)
    backups = list(corrupt_path.parent.glob("watches.json.corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{broken json!!!"


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class _UnreachableWatch:
    """A connection whose other side does not answer any more: closing it takes as long as the library waits."""

    def __init__(self, wait: float) -> None:
        self.wait = wait
        self.close_code: int | None = None

    async def send_json(self, _payload: dict[str, Any]) -> None:
        return None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_code = code
        await asyncio.sleep(self.wait)


def test_c17_nobody_waits_for_a_watch_that_is_out_of_reach() -> None:
    """With older libraries closing takes 20 seconds; neither the next watch nor the click on 移除 may wait for it."""
    app = create_app()
    with ConsolePage(app) as admin:
        watch, token, _ = _pair_watch(admin, admin, device_id="dev-far")
        away = _UnreachableWatch(4.0)
        app.state.hub.register_watch(away, watch_id=watch["id"], device_id="dev-far", auth_kind="watch")

        started = time.monotonic()
        with admin.websocket_connect("/ws/watch", headers=_bearer(token)) as ws:
            assert ws.receive_json()["type"] == "welcome"
            assert time.monotonic() - started < 2.0
            assert away.close_code == 1000  # the same watch, from another network

        away = _UnreachableWatch(4.0)
        app.state.hub.register_watch(away, watch_id=watch["id"], device_id="dev-far", auth_kind="watch")
        started = time.monotonic()
        body = admin.delete(f"/api/watches/{watch['id']}").json()
        assert time.monotonic() - started < 2.0
        assert body["watches"] == []
        assert away.close_code == 4401


@pytest.mark.parametrize("how", ["removed", "replaced"])
def test_c17_what_a_removed_or_replaced_watch_still_sends_is_ignored(how: str) -> None:
    app = create_app()
    with ConsolePage(app) as admin:
        watch, token, _ = _pair_watch(admin, admin, device_id="dev-old")
        _, token_b, _ = _pair_watch(admin, admin, device_id="dev-new", replaces=True)
        with admin.websocket_connect("/ws/watch", headers=_bearer(token)) as ws:
            assert ws.receive_json()["type"] == "welcome"
            if how == "removed":
                assert admin.delete(f"/api/watches/{watch['id']}").status_code == 200
            else:
                with admin.websocket_connect("/ws/watch", headers=_bearer(token_b)) as ws_b:
                    assert ws_b.receive_json()["type"] == "welcome"
            # This side has not noticed yet that it is out and goes on talking
            ws.send_json({"type": "text", "text": "我已經不在名單上了"})
            with pytest.raises(WebSocketDisconnect) as gone:
                while True:
                    ws.receive_json()
            assert gone.value.code == (4401 if how == "removed" else 4409)
        assert all(m["text"] != "我已經不在名單上了" for m in app.state.hub.get_history())


def test_c17_a_full_disk_does_not_cut_off_a_paired_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Notes like "last seen" may get lost; a change to who may connect happens completely or not at all."""
    app = create_app()
    with ConsolePage(app) as admin:
        watch, token, _ = _pair_watch(admin, admin, device_id="dev-disk")

        def _disk_full(*_args: Any, **_kwargs: Any) -> None:
            raise OSError(28, "No space left on device")

        with monkeypatch.context() as broken:
            broken.setattr("app.watch_pairing.atomic_write_json", _disk_full)
            with admin.websocket_connect("/ws/watch", headers=_bearer(token)) as ws:
                assert ws.receive_json()["type"] == "welcome"
                ws.send_json({"type": "hello", "device_id": "dev-disk", "name": "新名字", "app_version": "9.9"})
                ws.send_json({"type": "ping"})
                assert ws.receive_json()["type"] == "pong"
            assert app.state.hub.watch_count == 0  # it was signed off properly as well

            assert admin.post("/api/watches/pairing").status_code == 200
            code = admin.post("/api/watches/pairing/request", json={"device_id": "dev-2", "name": "第二支"}).json()["code"]
            failed = admin.post("/api/watches/pairing/approve", json={"code": code})
            assert failed.status_code == 503 and "變更未套用" in failed.json()["detail"]
            assert [w["id"] for w in admin.get("/api/watches").json()["watches"]] == [watch["id"]]
            assert admin.delete(f"/api/watches/{watch['id']}").status_code == 503

        # Nothing was half done: the watch still gets in, and the same code works once there is room again
        with admin.websocket_connect("/ws/watch", headers=_bearer(token)) as ws:
            assert ws.receive_json()["type"] == "welcome"
        assert admin.post("/api/watches/pairing/approve", json={"code": code}).status_code == 200


def test_c17_lookup_says_whether_another_watch_would_be_cut_off() -> None:
    """Pairing the watch that is connected right now (with the shared key so far) replaces nobody."""
    app = create_app()
    with ConsolePage(app) as admin:
        shared = admin.post("/api/auth/generate-token").json()["token"]
        with admin.websocket_connect("/ws/watch", headers=_bearer(shared)) as ws:
            assert ws.receive_json()["type"] == "welcome"
            ws.send_json({"type": "hello", "device_id": "dev-same", "name": "我的手錶"})
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"

            assert admin.post("/api/watches/pairing").status_code == 200
            for device_id, replaces in (("dev-same", False), ("dev-other", True)):
                asked = admin.post("/api/watches/pairing/request", json={"device_id": device_id, "name": "W"}).json()
                found = admin.post("/api/watches/pairing/lookup", json={"code": asked["code"]}).json()
                assert found["replaces"] is replaces


def test_c17_shared_key_wins_even_if_it_looks_like_the_key_of_a_watch() -> None:
    app = create_app()
    admin = ConsolePage(app)
    assert admin.post("/api/config", json={"watchbot_access_token": "wbw_my-own-made-up-test-key"}).status_code == 200
    assert admin.get("/api/config", headers=_bearer("wbw_my-own-made-up-test-key")).status_code == 200
    assert admin.get("/api/config", headers=_bearer("wbw_something-else")).status_code == 401


@pytest.mark.parametrize(
    "first_device, second_device, code",
    [("dev-A", "dev-A", 1000), ("dev-A", "dev-B", 4409), ("dev-A", None, 4409), (None, "dev-A", 4409)],
)
def test_c17_watch_with_the_shared_key_is_recognised_by_its_device_header(
    first_device: str | None, second_device: str | None, code: int
) -> None:
    """4409 tells a watch to stay away, so it is only for another watch."""
    app = create_app()
    with ConsolePage(app) as admin:
        shared = admin.post("/api/auth/generate-token").json()["token"]

        def _headers(device: str | None) -> dict[str, str]:
            return {**_bearer(shared), **({"X-WatchBot-Device": device} if device else {})}

        with admin.websocket_connect("/ws/watch", headers=_headers(first_device)) as first:
            assert first.receive_json()["type"] == "welcome"
            with admin.websocket_connect("/ws/watch", headers=_headers(second_device)) as second:
                assert second.receive_json()["type"] == "welcome"
                with pytest.raises(WebSocketDisconnect) as gone:
                    first.receive_json()
                assert gone.value.code == code


def test_c17_older_watch_app_keeps_working_as_before() -> None:
    """It opens several connections when it starts and does not say which watch it is: none of them may be closed."""
    app = create_app()
    with ConsolePage(app) as admin:
        shared = admin.post("/api/auth/generate-token").json()["token"]
        with admin.websocket_connect("/ws/watch", headers=_bearer(shared)) as first:
            assert first.receive_json()["type"] == "welcome"
            with admin.websocket_connect("/ws/watch", headers=_bearer(shared)) as second:
                assert second.receive_json()["type"] == "welcome"
                for ws in (first, second):
                    ws.send_json({"type": "ping"})
                    assert ws.receive_json()["type"] == "pong"
