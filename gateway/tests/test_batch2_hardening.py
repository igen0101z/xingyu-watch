from __future__ import annotations

import asyncio
import io
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError

from app import config as cfg_mod
from app import main as main_mod
from app import mcp_ical_server as ical_mod
from app import mcp_manager as mcp_mod
from app.engines import omlx_engine as omlx_mod
from app.engines import openai_compat_engine as oai_mod
from app.engines.base import EngineCallbacks
from app.session_store import SessionHub


def _png_bytes(rgba: tuple[int, int, int, int], size: tuple[int, int] = (32, 32)) -> bytes:
    img = Image.new("RGBA", size, rgba)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_mcp_classify_read_only_no_substring_false_positives() -> None:
    """#7: Substring words like forget/budget/target/widget/spread/thread and mark_as_read must NEVER auto-enable."""
    mutating_cases = [
        "forget_memory",
        "budget_transfer",
        "purge_target",
        "widget_click",
        "spread_sheet_append",
        "thread_reply",
        "mark_as_read",
        "markAsRead",
        "forgetMemory",
        "create-event",
        "update-event",
        "delete-event",
        "manage-accounts",
        "opaque_action_xyz",
    ]
    for name in mutating_cases:
        assert mcp_mod.classify_tool_read_only(name, "Perform an action and get receipt") is False, name

    readonly_cases = [
        "list-calendars",
        "list-events",
        "search-events",
        "get-event",
        "list-colors",
        "get-freebusy",
        "get-current-time",
        "list_events",
        "get_today_events",
        "getEvents",
        "read_file",
        "check_status",
        "upcoming_events",
    ]
    for name in readonly_cases:
        assert mcp_mod.classify_tool_read_only(name) is True, name

    # MCP annotations always win over name heuristics
    assert mcp_mod.classify_tool_read_only("get_event", annotations={"readOnlyHint": False}) is False
    assert mcp_mod.classify_tool_read_only("get_event", annotations={"destructiveHint": True, "readOnlyHint": True}) is False
    assert mcp_mod.classify_tool_read_only("opaque_tool", annotations={"readOnlyHint": True}) is True


def test_stdio_mcp_drains_heavy_stderr_without_deadlock(tmp_path: Path) -> None:
    """#8: Noisy stdio MCP server printing 24 KB to stderr per call must never fill pipe buffer or restart."""
    server_script = tmp_path / "noisy_mcp.py"
    server_script.write_text(
        "import json, os, sys\n"
        "for raw in sys.stdin:\n"
        "    raw = raw.strip()\n"
        "    if not raw:\n"
        "        continue\n"
        "    msg = json.loads(raw)\n"
        "    mid = msg.get('id')\n"
        "    method = msg.get('method')\n"
        "    if mid is None:\n"
        "        continue\n"
        "    sys.stderr.write(('NOISY_LOG_' + str(mid) + ' ') * 2048 + '\\n')\n"
        "    sys.stderr.flush()\n"
        "    if method == 'initialize':\n"
        "        res = {'protocolVersion': '2024-11-05', 'capabilities': {}, 'serverInfo': {'name': 'noisy', 'version': '1'}}\n"
        "    elif method == 'tools/call':\n"
        "        res = {'content': [{'type': 'text', 'text': f'pid={os.getpid()} id={mid}'}]}\n"
        "    else:\n"
        "        res = {'tools': []}\n"
        "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': res}) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )

    cfg = mcp_mod.McpServerConfig(
        id="noisy",
        name="Noisy",
        transport="stdio",
        command="python",
        args=[str(server_script)],
    )

    async def _run() -> None:
        sess = mcp_mod._StdioMcpSession(cfg)
        try:
            pids: set[str] = set()
            for idx in range(24):
                res = await sess.request("tools/call", {"name": "ping", "arguments": {"i": idx}}, timeout=5.0)
                txt = res["content"][0]["text"]
                pids.add(txt.split()[0])
            assert len(pids) == 1, f"Server restarted unexpectedly across calls: {pids}"
            assert len(sess._stderr_buf) <= sess._STDERR_MAX_BYTES
            assert len(sess._stderr_buf) > 0
        finally:
            await sess.close()

    asyncio.run(_run())


def test_rig_import_atomic_staging_and_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """#9 & #20: Failed rig import never deletes existing live rig; oversized uploads return HTTP 413."""
    app = main_mod.create_app()
    client = TestClient(app)

    # 1. Import a valid 2-layer rig
    solid_png_1 = _png_bytes((120, 180, 255, 255))
    solid_png_2 = _png_bytes((255, 200, 120, 255))
    r_ok = client.post(
        "/api/rigs/claude/import",
        files=[
            ("files", ("00_body.png", solid_png_1, "image/png")),
            ("files", ("01_face.png", solid_png_2, "image/png")),
        ],
    )
    assert r_ok.status_code == 200
    orig_rig = r_ok.json()["rig"]
    assert len(orig_rig["layers"]) == 2
    orig_ver = orig_rig["version"]

    # 2. Import a fully transparent PNG -> 400 AND existing 2-layer rig stays 100% intact
    blank_png = _png_bytes((0, 0, 0, 0))
    r_bad = client.post(
        "/api/rigs/claude/import",
        files=[("files", ("blank.png", blank_png, "image/png"))],
    )
    assert r_bad.status_code == 400

    meta_after = client.get("/api/rigs/claude").json()
    assert meta_after["exists"] is True
    assert meta_after["rig"]["version"] == orig_ver
    assert len(meta_after["rig"]["layers"]) == 2
    for layer in meta_after["rig"]["layers"]:
        asset = client.get(f"/api/rigs/claude/assets/{layer['file']}")
        assert asset.status_code == 200

    # Ensure no lingering staging/backup directories
    rigs_dir = app.state.rig_mgr._dir
    leftovers = [p.name for p in rigs_dir.iterdir() if p.name.startswith(".")]
    assert leftovers == []

    # 3. #20: Oversized upload rejected with HTTP 413 without harming live rig
    from app.routes import rigs as rigs_routes_mod

    monkeypatch.setattr(rigs_routes_mod, "MAX_RIG_PNG_FILE_BYTES", 512)
    r_big = client.post(
        "/api/rigs/claude/import",
        files=[("files", ("huge.png", b"\x89PNG" + b"0" * 1024, "image/png"))],
    )
    assert r_big.status_code == 413
    assert client.get("/api/rigs/claude").json()["rig"]["version"] == orig_ver


def test_ical_rrule_long_running_and_month_end() -> None:
    """#10: Long-running DAILY/WEEKLY events never vanish and MONTHLY-31st never drifts to the 28th."""
    tz = ical_mod.clock.zone()
    win_start = datetime(2026, 12, 15, 0, 0, tzinfo=tz)
    win_end = datetime(2026, 12, 21, 23, 59, tzinfo=tz)

    # 1. Daily recurring starting 1 year ago -> 7 occurrences
    ev_1y = {
        "summary": "Daily 1y",
        "start": datetime(2025, 12, 15, 9, 0, tzinfo=tz),
        "end": datetime(2025, 12, 15, 9, 30, tzinfo=tz),
        "rrule": "FREQ=DAILY",
        "exdates": set(),
    }
    assert len(ical_mod._expand_rrule(ev_1y, win_start, win_end)) == 7

    # 2. Daily recurring starting 2+ years ago -> still 7 occurrences (previously 0!)
    ev_2y = {
        "summary": "Daily 2y",
        "start": datetime(2024, 1, 1, 9, 0, tzinfo=tz),
        "end": datetime(2024, 1, 1, 9, 30, tzinfo=tz),
        "rrule": "FREQ=DAILY",
        "exdates": set(),
    }
    res_2y = ical_mod._expand_rrule(ev_2y, win_start, win_end)
    assert len(res_2y) == 7
    assert res_2y[0]["start"].date().isoformat() == "2026-12-15"
    assert res_2y[-1]["start"].date().isoformat() == "2026-12-21"

    # 3. Weekly MWF starting 4 years ago -> 3 occurrences in 2026-12-15..2026-12-21 (Wed 16, Fri 18, Mon 21)
    ev_4y_mwf = {
        "summary": "Standup MWF",
        "start": datetime(2022, 12, 14, 10, 0, tzinfo=tz),
        "end": datetime(2022, 12, 14, 10, 30, tzinfo=tz),
        "rrule": "FREQ=WEEKLY;BYDAY=MO,WE,FR",
        "exdates": set(),
    }
    res_mwf = ical_mod._expand_rrule(ev_4y_mwf, win_start, win_end)
    assert [x["start"].date().isoformat() for x in res_mwf] == ["2026-12-16", "2026-12-18", "2026-12-21"]

    # 4. Monthly on 31st -> fires on 01/31, 03/31, 05/31 (NEVER drifts to 28th!)
    ev_31 = {
        "summary": "Month 31st",
        "start": datetime(2026, 1, 31, 12, 0, tzinfo=tz),
        "end": datetime(2026, 1, 31, 13, 0, tzinfo=tz),
        "rrule": "FREQ=MONTHLY",
        "exdates": set(),
    }
    res_31 = ical_mod._expand_rrule(
        ev_31,
        datetime(2026, 1, 1, 0, 0, tzinfo=tz),
        datetime(2026, 6, 1, 0, 0, tzinfo=tz),
    )
    assert [x["start"].date().isoformat() for x in res_31] == ["2026-01-31", "2026-03-31", "2026-05-31"]

    # 5. BYMONTHDAY=-1 (last day of every month) + EXDATE
    ev_last = {
        "summary": "Month End",
        "start": datetime(2026, 1, 31, 18, 0, tzinfo=tz),
        "end": datetime(2026, 1, 31, 19, 0, tzinfo=tz),
        "rrule": "FREQ=MONTHLY;BYMONTHDAY=-1",
        "exdates": {datetime(2026, 2, 28, tzinfo=tz).date()},
    }
    res_last = ical_mod._expand_rrule(
        ev_last,
        datetime(2026, 1, 1, 0, 0, tzinfo=tz),
        datetime(2026, 4, 30, 23, 59, tzinfo=tz),
    )
    assert [x["start"].date().isoformat() for x in res_last] == ["2026-01-31", "2026-03-31", "2026-04-30"]


def test_broadcast_timeout_closes_stalled_ws() -> None:
    """#12: Slow WebSocket that times out on broadcast is removed AND explicitly closed so client reconnects."""
    hub = SessionHub()

    class _StalledWs:
        def __init__(self) -> None:
            self.closed = False
            self.close_code: int | None = None

        async def send_json(self, payload: dict[str, Any]) -> None:
            await asyncio.sleep(5.0)

        async def close(self, code: int = 1000, reason: str = "") -> None:
            self.closed = True
            self.close_code = code

    ws = _StalledWs()
    hub.register_watch(ws)  # type: ignore[arg-type]
    assert hub.watch_count == 1

    asyncio.run(hub.broadcast_watches({"type": "ping"}, timeout=0.05))
    assert hub.watch_count == 0
    assert ws.closed is True
    assert ws.close_code == 1011


def test_monitor_text_turn_no_duplicate_subtitles_or_emotions() -> None:
    """#17: Initiating monitor receives each subtitle/emotion frame exactly once (no double-echo)."""
    app = main_mod.create_app()

    async def _fake_text_turn(user_text: str, history_messages: list[dict[str, str]], callbacks: EngineCallbacks) -> tuple[str, str]:
        await callbacks.on_emotion("happy")
        await callbacks.on_subtitle("你好", True, False)
        await callbacks.on_subtitle("主人", True, False)
        await callbacks.on_subtitle("你好主人", False, True)
        await callbacks.on_status("idle")
        return "你好主人", "happy"

    app.state.omlx_engine.handle_text_turn = _fake_text_turn  # type: ignore[method-assign]
    client = TestClient(app)

    with client, client.websocket_connect("/ws/monitor") as ws1, client.websocket_connect("/ws/monitor") as ws2:
        # Drain initial welcome messages
        assert ws1.receive_json()["type"] == "welcome"
        assert ws2.receive_json()["type"] == "welcome"

        ws1.send_json({"type": "text", "text": "嗨"})

        seen_sub1: list[tuple[str, bool, bool]] = []
        seen_emo1: list[str] = []
        for _ in range(25):
            msg = ws1.receive_json()
            t = msg.get("type")
            if t == "subtitle":
                seen_sub1.append((msg["text"], msg["append"], msg["final"]))
            elif t == "emotion":
                seen_emo1.append(msg["emotion"])
            elif t == "status" and msg.get("state") == "idle":
                break

        assert seen_sub1 == [
            ("你好", True, False),
            ("主人", True, False),
            ("你好主人", False, True),
        ]
        assert seen_emo1 == ["happy"]

        # Second passive monitor also receives each subtitle exactly once
        seen_sub2: list[tuple[str, bool, bool]] = []
        for _ in range(25):
            msg = ws2.receive_json()
            if msg.get("type") == "subtitle":
                seen_sub2.append((msg["text"], msg["append"], msg["final"]))
            elif msg.get("type") == "status" and msg.get("state") == "idle":
                break
        assert seen_sub2 == seen_sub1


def test_gateway_settings_validate_assignment() -> None:
    """#19: Invalid runtime assignments to GatewaySettings raise ValidationError."""
    s = cfg_mod.GatewaySettings()
    with pytest.raises(ValidationError):
        s.watchbot_engine = "bogus"  # type: ignore[assignment]


def test_omlx_generic_400_does_not_disable_chat_template_kwargs() -> None:
    """#22: Unrelated 400 error (e.g. context length exceeded) must NOT permanently disable chat_template_kwargs."""
    settings = cfg_mod.GatewaySettings(omlx_disable_thinking=True)
    engine = omlx_mod.OmlxEngine(lambda: settings)

    responses: list[tuple[int, bytes]] = []

    class _FakeStreamResp:
        def __init__(self, status_code: int, body: bytes) -> None:
            self.status_code = status_code
            self._body = body

        async def __aenter__(self) -> _FakeStreamResp:
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def aread(self) -> bytes:
            return self._body

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"{self.status_code} error",
                    request=httpx.Request("POST", "http://127.0.0.1:8000/v1/chat/completions"),
                    response=httpx.Response(self.status_code, content=self._body),
                )

        async def aiter_lines(self):
            for ln in self._body.decode("utf-8").splitlines():
                yield ln

    seen_payloads: list[dict[str, Any]] = []

    class _FakeClient:
        is_closed = False

        def stream(self, method: str, url: str, headers=None, json=None):
            seen_payloads.append(dict(json or {}))
            st, body = responses.pop(0)
            return _FakeStreamResp(st, body)

    engine._get_http_client = lambda: _FakeClient()  # type: ignore[method-assign]

    async def _noop(*args, **kwargs):
        return None

    async def _noop_tts(*args, **kwargs) -> bytes:
        return b""

    engine.synthesize_sentence = _noop_tts  # type: ignore[method-assign]

    cbs = EngineCallbacks(
        on_status=_noop,
        on_user_transcript=_noop,
        on_subtitle=_noop,
        on_watch_fallback_subtitle=_noop,
        on_emotion=_noop,
        on_audio_start=_noop,
        on_audio_cue=_noop,
        on_audio_chunk=_noop,
        on_audio_end=_noop,
        on_clear_audio=_noop,
        on_error=_noop,
        on_usage=_noop,
    )
    history = [{"role": "system", "content": "sys"}]

    # 1. Unrelated 400 (context length exceeded) -> raises HTTPStatusError and does NOT disable chat_template_kwargs
    responses.append((400, b'{"error": {"message": "maximum context length exceeded"}}'))
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(engine.handle_text_turn("hi", history, cbs))
    assert engine._supports_chat_template_kwargs is not False
    assert "chat_template_kwargs" in seen_payloads[-1]

    # 2. Explicit chat_template_kwargs 400 -> downgrades and succeeds on retry without chat_template_kwargs
    sse_ok = b'data: {"choices":[{"delta":{"content":"[happy] OK"}}]}\n\ndata: [DONE]\n'
    responses.append((400, b'{"error": {"message": "Extra inputs are not permitted: chat_template_kwargs"}}'))
    responses.append((200, sse_ok))
    reply, emo = asyncio.run(engine.handle_text_turn("hi", history, cbs))
    assert "OK" in reply
    assert emo == "happy"
    assert engine._supports_chat_template_kwargs is False
    assert "chat_template_kwargs" not in seen_payloads[-1]


def test_web_ws_pet_forwards_to_watch_and_records_once() -> None:
    """#23: Web WS `pet` forwards animation to connected watch and records affection once."""
    app = main_mod.create_app()
    client = TestClient(app)

    pid = app.state.profile_mgr.active_id
    before_state = app.state.affection_store.get_state(pid)
    before_interactions = before_state["total_interactions"]

    with client, client.websocket_connect("/ws/watch") as watch_ws, client.websocket_connect("/ws/monitor") as mon_ws:
        assert watch_ws.receive_json()["type"] == "welcome"
        assert mon_ws.receive_json()["type"] == "welcome"

        mon_ws.send_json({"type": "pet", "x": 0.5, "y": 0.35})

        watch_types: list[str] = []
        for _ in range(10):
            m = watch_ws.receive_json()
            watch_types.append(m.get("type", ""))
            if "pet" in watch_types and "emotion" in watch_types:
                break

        assert "pet" in watch_types
        assert "emotion" in watch_types

        # Messages are handled one at a time, so a pong means the pet has been fully recorded
        mon_ws.send_json({"type": "ping"})
        while mon_ws.receive_json().get("type") != "pong":
            pass

    after_state = app.state.affection_store.get_state(pid)
    assert after_state["total_interactions"] == before_interactions + 1


def test_xai_web_search_hint_forbids_unprompted_search() -> None:
    """Grok search hint explicitly forbids searching on greetings or volunteering weather from memory."""
    hint = oai_mod.XAI_WEB_SEARCH_HINT
    assert "嚴禁沒事亂搜" in hint
    assert "web_search" in hint and "x_search" in hint
    assert "主動重複播報天氣" in hint
