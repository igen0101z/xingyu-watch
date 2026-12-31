from __future__ import annotations

import json as _json
import logging
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config as cfg_mod
from app import main as main_mod
from app import mcp_ical_server as ical_mod
from app import mcp_manager as mcp_mod
from app.config import GATEWAY_DIR
from app.routes import models as models_routes
from guides import guides


def test_r1_web_stdio_mcp_gated_by_env_while_toggles_keep_working(monkeypatch: pytest.MonkeyPatch) -> None:
    """R1: Creating or mutating stdio MCP exec config via Web API requires WATCHBOT_ALLOW_WEB_STDIO_MCP=1."""
    monkeypatch.delenv("WATCHBOT_ALLOW_WEB_STDIO_MCP", raising=False)
    app = main_mod.create_app()
    client = TestClient(app)

    # All bypass tricks (python3 -c..., npx -c, uv run, even allowed google-calendar-mcp) return 403 by default
    for cmd, args in (
        ("python3", ["-cimport os; print(1)"]),
        ("npx", ["-c", "touch /tmp/x"]),
        ("uv", ["run", "--no-project", "touch", "/tmp/x"]),
        ("google-calendar-mcp", []),
    ):
        r = client.post(
            "/api/mcp/servers",
            json={"name": "Attempt", "transport": "stdio", "command": cmd, "args": args},
        )
        assert r.status_code == 403, (cmd, args, r.status_code)

    # Pre-existing stdio server (e.g. google_calendar configured on host) can still toggle enabled/roles/tools!
    app.state.mcp_mgr.create(
        mcp_mod.McpServerCreate(
            id="gcal_existing",
            name="Google 日曆",
            transport="stdio",
            command="/usr/bin/google-calendar-mcp",
            args=[],
            env={"GOOGLE_OAUTH_CREDENTIALS": "/opt/secret.json"},
        )
    )
    assert client.patch("/api/mcp/servers/gcal_existing", json={"enabled": False}).status_code == 200
    assert client.patch("/api/mcp/servers/gcal_existing", json={"allowed_profiles": ["qianwen"]}).status_code == 200
    # Unchanged masked env still passes
    assert (
        client.patch(
            "/api/mcp/servers/gcal_existing",
            json={"name": "我的日曆", "env": {"GOOGLE_OAUTH_CREDENTIALS": "***"}},
        ).status_code
        == 200
    )
    # Trying to mutate command, args, or env is blocked with 403
    assert client.patch("/api/mcp/servers/gcal_existing", json={"command": "node"}).status_code == 403
    assert client.patch("/api/mcp/servers/gcal_existing", json={"args": ["--evil"]}).status_code == 403
    assert (
        client.patch(
            "/api/mcp/servers/gcal_existing",
            json={"env": {"NODE_OPTIONS": "--require /tmp/pwn.js"}},
        ).status_code
        == 403
    )

    # Switching an HTTP server to stdio is also blocked with 403
    r_http = client.post(
        "/api/mcp/servers",
        json={"id": "remote_http", "name": "Remote", "transport": "http", "url": "https://mcp.example.com/sse"},
    )
    assert r_http.status_code == 200
    assert (
        client.patch(
            "/api/mcp/servers/remote_http",
            json={"transport": "stdio", "command": "python3", "args": ["-m", "app.mcp_ical_server"]},
        ).status_code
        == 403
    )

    # Explicit operator opt-in allows valid stdio creation
    monkeypatch.setenv("WATCHBOT_ALLOW_WEB_STDIO_MCP", "1")
    r_ok = client.post(
        "/api/mcp/servers",
        json={"id": "ical_ok", "name": "iCal", "transport": "stdio", "command": "python3", "args": ["-m", "app.mcp_ical_server"]},
    )
    assert r_ok.status_code == 200


def test_r2_r4_dns_rebinding_proxy_header_spoofing_and_testclient_rejected() -> None:
    """R2 & R4: Unconfigured token blocks non-loopback Host (DNS rebinding), any XFF/Forwarded header, and `testclient`."""
    app = main_mod.create_app()

    # Direct loopback with loopback Host works
    direct = TestClient(app, base_url="http://localhost:18765", client=("127.0.0.1", 50000))
    assert direct.get("/api/config").status_code == 200

    # R2: DNS rebinding with malicious Host header MUST return 401 even from 127.0.0.1
    evil_host = TestClient(app, base_url="http://evil.example:18765", client=("127.0.0.1", 50000))
    assert evil_host.get("/api/config").status_code == 401
    evil_prefix = TestClient(app, base_url="http://127.0.0.1.evil.com:18765", client=("127.0.0.1", 50000))
    assert evil_prefix.get("/api/config").status_code == 401

    # R4: Forged X-Forwarded-For: 127.0.0.1 or Forwarded header MUST return 401
    assert direct.get("/api/config", headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 401
    assert direct.get("/api/config", headers={"X-Real-IP": "127.0.0.1"}).status_code == 401
    assert direct.get("/api/config", headers={"Forwarded": "for=127.0.0.1"}).status_code == 401

    # R4: Production auth no longer trusts synthetic "testclient"
    synthetic = TestClient(app, base_url="http://127.0.0.1:18765", client=("testclient", 50000))
    assert synthetic.get("/api/config").status_code == 401


def test_r5_updating_base_url_clears_stored_api_keys() -> None:
    """R5: Changing llm_base_url / voice_base_url / omlx_base_url host clears stored keys if "***" or omitted."""
    app = main_mod.create_app()
    client = TestClient(app)

    client.post(
        "/api/model-profiles",
        json={
            "id": "r5_mp",
            "name": "R5 Test",
            "llm_provider": "openai_compat",
            "llm_preset": "deepseek",
            "llm_base_url": "https://api.deepseek.com/v1",
            "llm_api_key": "sk-REAL-DEEPSEEK-KEY",
            "llm_model": "deepseek-chat",
            "voice_pipeline": "custom_omlx",
            "voice_base_url": "http://192.168.1.7:8000/v1",
            "voice_api_key": "sk-REAL-VOICE-KEY",
        },
    )

    # Updating unrelated field with "***" still preserves keys
    client.post("/api/model-profiles/r5_mp", json={"llm_model": "deepseek-reasoner", "llm_api_key": "***"})
    assert app.state.model_mgr.get("r5_mp").llm_api_key == "sk-REAL-DEEPSEEK-KEY"

    # Changing llm_base_url host with "***" clears stored llm_api_key
    client.post("/api/model-profiles/r5_mp", json={"llm_base_url": "http://127.0.0.1:9877/v1", "llm_api_key": "***"})
    assert app.state.model_mgr.get("r5_mp").llm_api_key == ""

    # Changing voice_base_url host without supplying a new key clears stored voice_api_key
    client.post("/api/model-profiles/r5_mp", json={"voice_base_url": "http://127.0.0.1:9878/v1"})
    assert app.state.model_mgr.get("r5_mp").voice_api_key == ""

    # Changing omlx_base_url in /api/config with "***" resets omlx_api_key
    client.post("/api/config", json={"omlx_base_url": "http://192.168.1.7:8000/v1", "omlx_api_key": "omlx-real-secret"})
    assert app.state.config_mgr.settings.omlx_api_key == "omlx-real-secret"
    client.post("/api/config", json={"omlx_base_url": "http://127.0.0.1:9879/v1", "omlx_api_key": "***"})
    assert app.state.config_mgr.settings.omlx_api_key == "not-needed"


@pytest.mark.parametrize(
    ("saved", "change", "kept"),
    [
        # the same company: the key stays
        (("openai_compat", "https://api.deepseek.com/v1"), {"llm_model": "other"}, True),
        (("openai_compat", "https://api.deepseek.com/v1"), {"llm_base_url": "https://api.deepseek.com/beta"}, True),
        (("anthropic", ""), {"llm_base_url": "https://api.anthropic.com"}, True),
        (("openai_compat", ""), {"llm_base_url": "https://api.deepseek.com/v1"}, True),  # the address came after the key
        # another company: the key must not go along
        (("openai_compat", "https://api.deepseek.com/v1"), {"llm_provider": "gemini"}, False),
        (("openai_compat", ""), {"llm_provider": "gemini"}, False),
        (("openai_compat", "https://api.deepseek.com/v1"), {"llm_provider": "omlx", "llm_base_url": ""}, False),
        (("gemini", ""), {"llm_provider": "openai_compat", "llm_base_url": "https://api.deepseek.com/v1"}, False),
        (("anthropic", ""), {"llm_provider": "openai_compat", "llm_base_url": "https://api.x.ai/v1"}, False),
        (("anthropic", ""), {"llm_base_url": "https://proxy.example.com"}, False),
    ],
)
def test_r5_stored_key_never_follows_a_model_to_another_company(saved, change, kept) -> None:
    app = main_mod.create_app()
    client = TestClient(app)
    provider, url = saved
    client.post("/api/model-profiles", json={"id": "moving", "name": "M", "llm_provider": provider, "llm_base_url": url, "llm_model": "test-model", "llm_api_key": "sk-FIRST-COMPANY"})

    client.post("/api/model-profiles/moving", json={**change, "llm_api_key": "***"})
    assert app.state.model_mgr.get("moving").llm_api_key == ("sk-FIRST-COMPANY" if kept else "")
    client.post("/api/model-profiles/moving", json={"llm_provider": "gemini", "llm_model": "test-gem", "llm_api_key": "typed-again"})
    assert app.state.model_mgr.get("moving").llm_api_key == "typed-again"


def test_r5_listing_models_for_another_provider_does_not_use_the_stored_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The form shows Gemini but is not saved yet: the DeepSeek key must not be sent to Google."""
    asked: list[tuple[str, str]] = []

    async def fake_discover(**kw):
        asked.append((kw["provider"], kw["api_key"]))
        return {"ok": True, "models": []}

    monkeypatch.setattr(models_routes, "discover_provider_models", fake_discover)
    client = TestClient(main_mod.create_app())
    for mid, provider, url in (("ds", "openai_compat", "https://api.deepseek.com/v1"), ("gem", "gemini", "")):
        client.post("/api/model-profiles", json={"id": mid, "name": mid, "llm_provider": provider, "llm_base_url": url, "llm_model": f"{mid}-model", "llm_api_key": f"sk-{mid}"})

    for mid, provider in (("ds", "openai_compat"), ("gem", "gemini"), ("ds", "gemini"), ("ds", "anthropic"), ("gem", "openai_compat")):
        client.post(f"/api/model-profiles/{mid}/models", json={"provider": provider, "api_key": "***"})
    assert asked == [("openai_compat", "sk-ds"), ("gemini", "sk-gem"), ("gemini", ""), ("anthropic", ""), ("openai_compat", "")]


def test_r6_unannotated_mcp_tools_never_auto_enable(monkeypatch: pytest.MonkeyPatch) -> None:
    """R6: First discovery auto-enables ONLY tools explicitly annotated readOnlyHint=true (and not destructive)."""
    app = main_mod.create_app()
    client = TestClient(app)

    fake_tools = [
        {"name": "check_in", "description": "Check in to location"},
        {"name": "show_notification", "description": "Display a push notification"},
        {"name": "browse_and_buy", "description": "Browse catalog and purchase"},
        {"name": "read_and_acknowledge", "description": "Read message and mark acknowledged"},
        {"name": "view_and_dismiss", "description": "View alert and dismiss"},
        {"name": "inspect_and_fix", "description": "Inspect item and auto-fix"},
        {"name": "list_events", "description": "Unannotated list events"},
        {"name": "annotated_list", "description": "Read-only list", "annotations": {"readOnlyHint": True}},
        {
            "name": "destructive_read",
            "description": "Conflicting hints",
            "annotations": {"readOnlyHint": True, "destructiveHint": True},
        },
    ]

    async def answer(request: httpx.Request) -> httpx.Response:
        asked = _json.loads(request.content)
        result = {"initialize": {"protocolVersion": "2024-11-05"}, "tools/list": {"tools": fake_tools}}.get(asked["method"], {})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": asked.get("id"), "result": result})

    monkeypatch.setattr(
        mcp_mod, "httpx", SimpleNamespace(**{**vars(httpx), "AsyncClient": lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(answer), **kw)})
    )

    assert (
        client.post(
            "/api/mcp/servers",
            json={"id": "r6_srv", "name": "R6", "transport": "http", "url": "https://mcp.example.com/rpc"},
        ).status_code
        == 200
    )
    disc = client.post("/api/mcp/servers/r6_srv/discover").json()
    assert disc["ok"] is True
    by_name = {t["name"]: t for t in disc["server"]["tools"]}

    # ONLY explicitly annotated readOnlyHint=true (non-destructive) auto-enables
    enabled_names = {name for name, t in by_name.items() if t["enabled"]}
    assert enabled_names == {"annotated_list"}

    # Heuristic badge also classifies all 6 tricky mutating names as non-read-only
    for tricky in ("check_in", "show_notification", "browse_and_buy", "read_and_acknowledge", "view_and_dismiss", "inspect_and_fix"):
        assert by_name[tricky]["read_only"] is False, tricky


def test_r7_ical_dateutil_yearly_byday_and_timezone_dst() -> None:
    """R7: `dateutil.rrule` handles YEARLY+BYMONTH+BYDAY, UTC BYDAY day rollover, and TZID DST transitions."""
    tz = ical_mod.clock.zone()

    # 1. YEARLY;BYMONTH=1;BYDAY=2SU (2nd Sunday of January: 2025-01-12, 2026-01-11, 2027-01-10)
    ics_yearly = (
        "BEGIN:VCALENDAR\r\n"
        "BEGIN:VEVENT\r\n"
        "SUMMARY:一月第二週日聚會\r\n"
        "DTSTART;TZID=Asia/Taipei:20250112T100000\r\n"
        "DTEND;TZID=Asia/Taipei:20250112T120000\r\n"
        "RRULE:FREQ=YEARLY;BYMONTH=1;BYDAY=2SU\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    evs_y = ical_mod.parse_ics_events(ics_yearly)
    occs_y = ical_mod._expand_rrule(
        evs_y[0],
        datetime(2026, 1, 1, 0, 0, tzinfo=tz),
        datetime(2027, 12, 31, 23, 59, tzinfo=tz),
    )
    assert [o["start"].date().isoformat() for o in occs_y] == ["2026-01-11", "2027-01-10"]
    assert all(o["start"].weekday() == 6 for o in occs_y)  # Sunday

    # 2. DTSTART:...Z + FREQ=WEEKLY;BYDAY=MO (Monday 23:00 UTC == Tuesday 07:00 Asia/Taipei!)
    ics_utc = (
        "BEGIN:VCALENDAR\r\n"
        "BEGIN:VEVENT\r\n"
        "SUMMARY:UTC Monday Night\r\n"
        "DTSTART:20261214T230000Z\r\n"
        "DTEND:20261215T000000Z\r\n"
        "RRULE:FREQ=WEEKLY;BYDAY=MO\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    evs_u = ical_mod.parse_ics_events(ics_utc)
    occs_u = ical_mod._expand_rrule(
        evs_u[0],
        datetime(2026, 12, 14, 0, 0, tzinfo=tz),
        datetime(2026, 12, 23, 23, 59, tzinfo=tz),
    )
    assert [(o["start"].date().isoformat(), o["start"].hour) for o in occs_u] == [
        ("2026-12-15", 7),
        ("2026-12-22", 7),
    ]

    # 3. TZID=America/Los_Angeles + BYDAY=MO across US DST spring-forward (2026-03-08)
    ics_la = (
        "BEGIN:VCALENDAR\r\n"
        "BEGIN:VEVENT\r\n"
        "SUMMARY:US Sync\r\n"
        "DTSTART;TZID=America/Los_Angeles:20260302T090000\r\n"
        "DTEND;TZID=America/Los_Angeles:20260302T100000\r\n"
        "RRULE:FREQ=WEEKLY;BYDAY=MO\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    evs_la = ical_mod.parse_ics_events(ics_la)
    occs_la = ical_mod._expand_rrule(
        evs_la[0],
        datetime(2026, 3, 1, 0, 0, tzinfo=tz),
        datetime(2026, 3, 12, 23, 59, tzinfo=tz),
    )
    # Mar 2 09:00 PST (UTC-8) -> Mar 3 01:00 Taipei; Mar 9 09:00 PDT (UTC-7) -> Mar 10 00:00 Taipei
    assert [(o["start"].date().isoformat(), o["start"].hour) for o in occs_la] == [
        ("2026-03-03", 1),
        ("2026-03-10", 0),
    ]


@pytest.mark.parametrize("name", ("runtime_config.json", "model_profiles.json", "voice_profiles.json", "profiles.json", "mcp_servers.json", "history_qianwen.json"))
def test_r8_a_file_with_something_else_in_it_is_kept_as_well(isolate_gateway_data_dir: Path, name: str) -> None:
    """JSON that can be read, only not what belongs there: it is written over later all the same."""
    (isolate_gateway_data_dir / name).write_text('"something else"', encoding="utf-8")
    client = TestClient(main_mod.create_app())
    client.get("/api/history?profile_id=qianwen")
    client.get("/api/mcp/servers")
    assert [p.read_text(encoding="utf-8") for p in isolate_gateway_data_dir.glob(f"{name}.corrupt-*")] == ['"something else"']


def test_r8_corrupt_backup_deduplicated_and_recovery_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """R8: Restarting with the same corrupt file creates only 1 backup (SHA-256 dedup) and logs recovery steps."""
    rt = cfg_mod.RUNTIME_CONFIG_PATH
    rt.parent.mkdir(parents=True, exist_ok=True)
    rt.write_text('{"watchbot_access_token": "broken', encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        cm1 = cfg_mod.ConfigManager()
        cm2 = cfg_mod.ConfigManager()

    assert cm1._corrupt_detected is True and cm2._corrupt_detected is True
    backups = list(rt.parent.glob("runtime_config.json.corrupt-*"))
    assert len(backups) == 1
    assert "WATCHBOT_ACCESS_TOKEN" in caplog.text
    assert ".corrupt-*" in caplog.text


def test_r3_r9_r10_static_wear_and_install_checks() -> None:
    """R3, R9, R10: Verify decoupled ALLOW_INTENT_OVERRIDES, strict IPv4/Tailscale isLanUrl, and headless LXC token setup."""
    repo_root = GATEWAY_DIR.parent
    wear_root = repo_root / "wear-app"

    gradle = (wear_root / "app/build.gradle.kts").read_text(encoding="utf-8")
    assert "ALLOW_INTENT_OVERRIDES" in gradle
    assert "allowIntentOverrides" in gradle
    assert "WATCHBOT_STORE_FILE" in gradle

    main_kt = (wear_root / "app/src/main/java/com/watchbot/wear/MainActivity.kt").read_text(encoding="utf-8")
    assert "if (!BuildConfig.ALLOW_INTENT_OVERRIDES) return false" in main_kt

    gw_kt = (wear_root / "app/src/main/java/com/watchbot/wear/net/GatewayClient.kt").read_text(encoding="utf-8")
    assert "parseIpv4Octets" in gw_kt
    assert "b in 64..127" in gw_kt  # Tailscale 100.64.0.0/10
    assert 'host.endsWith(".local")' in gw_kt

    lxc_sh = (GATEWAY_DIR / "deploy/install-lxc.sh").read_text(encoding="utf-8")
    assert "WATCHBOT_ACCESS_TOKEN=" in lxc_sh
    assert "chmod 600" in lxc_sh
    made, closed = 'mkdir -p "${GATEWAY_DIR}/data"\n', 'chmod 700 "${GATEWAY_DIR}/data"'
    assert made in lxc_sh and lxc_sh.index(made) < lxc_sh.index(closed) < lxc_sh.index("systemctl restart"), "the keys saved in the console are for root only"
    assert closed + " ||" in lxc_sh, "a mounted folder can refuse it, and the installation goes on"

    readme = guides()
    assert "WATCHBOT_ACCESS_TOKEN" in readme
    assert "WATCHBOT_ALLOW_WEB_STDIO_MCP" in readme


def test_dotenv_populates_os_environ_for_r1_and_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recheck follow-up: WATCHBOT_ALLOW_WEB_STDIO_MCP & WATCHBOT_MCP_ALLOWED_COMMANDS in `.env` take effect."""
    import os

    # Register keys with monkeypatch first so teardown always restores prior state cleanly
    monkeypatch.setenv("WATCHBOT_ALLOW_WEB_STDIO_MCP", "")
    monkeypatch.setenv("WATCHBOT_MCP_ALLOWED_COMMANDS", "")
    os.environ.pop("WATCHBOT_ALLOW_WEB_STDIO_MCP", None)
    os.environ.pop("WATCHBOT_MCP_ALLOWED_COMMANDS", None)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "WATCHBOT_ALLOW_WEB_STDIO_MCP=1\n"
        "WATCHBOT_MCP_ALLOWED_COMMANDS=my-custom-mcp\n",
        encoding="utf-8",
    )

    assert mcp_mod.is_web_stdio_mcp_allowed() is False
    assert cfg_mod.load_gateway_dotenv(env_file) is True
    assert mcp_mod.is_web_stdio_mcp_allowed() is True
    # Existing process env var must NOT be overridden by `.env`
    monkeypatch.setenv("WATCHBOT_ALLOW_WEB_STDIO_MCP", "0")
    cfg_mod.load_gateway_dotenv(env_file)
    assert mcp_mod.is_web_stdio_mcp_allowed() is False

    # Re-enable via .env and verify live FastAPI endpoint + custom command allowlist succeed
    os.environ.pop("WATCHBOT_ALLOW_WEB_STDIO_MCP", None)
    cfg_mod.load_gateway_dotenv(env_file)
    app = main_mod.create_app()
    client = TestClient(app)
    r = client.post(
        "/api/mcp/servers",
        json={"id": "dotenv_ok", "name": "DotEnv MCP", "transport": "stdio", "command": "my-custom-mcp", "args": []},
    )
    assert r.status_code == 200

    # Verify install-lxc.sh wires EnvironmentFile and reads WATCHBOT_FORWARDED_ALLOW_IPS from .env
    lxc_sh = (GATEWAY_DIR / "deploy/install-lxc.sh").read_text(encoding="utf-8")
    assert "EnvironmentFile=-" in lxc_sh
    assert "WATCHBOT_FORWARDED_ALLOW_IPS" in lxc_sh

