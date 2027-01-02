from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Mount, Route, WebSocketRoute

from app import main as main_mod
from app.main import create_app


# ==============================================================================
# E-14 baseline: routes, app.state, REST responses, and WebSocket sequences
# Recorded from the single-file `main.py` before it was split into `context.py`,
# `routes/`, and `voice_session.py`. It catches a route that gets lost or a message
# that arrives in another order by accident. New features may add routes; a change
# of behaviour that is made on purpose updates this file.
# ==============================================================================

EXPECTED_ROUTES: list[tuple[str, str, tuple[str, ...]]] = [
    ("HTTP", "/api/auth/status", ("GET",)),
    ("HTTP", "/api/auth/login", ("POST",)),
    ("HTTP", "/api/auth/logout", ("POST",)),
    ("HTTP", "/api/auth/generate-token", ("POST",)),
    ("HTTP", "/api/remote/push-watch", ("POST",)),
    ("HTTP", "/api/health", ("GET",)),
    ("HTTP", "/api/config", ("GET",)),
    ("HTTP", "/api/config", ("POST",)),
    ("HTTP", "/api/profiles", ("GET",)),
    ("HTTP", "/api/profiles", ("POST",)),
    ("HTTP", "/api/profiles/{profile_id}", ("POST",)),
    ("HTTP", "/api/profiles/{profile_id}", ("DELETE",)),
    ("HTTP", "/api/profiles/{profile_id}/test-llm", ("POST",)),
    ("HTTP", "/api/model-profiles", ("GET",)),
    ("HTTP", "/api/model-profiles", ("POST",)),
    ("HTTP", "/api/model-profiles/{mp_id}", ("POST",)),
    ("HTTP", "/api/model-profiles/{mp_id}", ("DELETE",)),
    ("HTTP", "/api/billing/summary", ("GET",)),
    ("HTTP", "/api/model-profiles/{mp_id}/billing", ("GET",)),
    ("HTTP", "/api/watch/telemetry", ("GET",)),
    ("HTTP", "/api/storage/warnings", ("GET",)),
    ("HTTP", "/api/affection", ("GET",)),
    ("HTTP", "/api/affection/{profile_id}", ("POST",)),
    ("HTTP", "/api/models/discover", ("POST",)),
    ("HTTP", "/api/model-profiles/{mp_id}/models", ("POST",)),
    ("HTTP", "/api/model-profiles/{mp_id}/test", ("POST",)),
    ("HTTP", "/api/profiles/{profile_id}/reset-prompt", ("POST",)),
    ("HTTP", "/api/profiles/{profile_id}/activate", ("POST",)),
    ("HTTP", "/api/voice-profiles", ("GET",)),
    ("HTTP", "/api/voice-profiles", ("POST",)),
    ("HTTP", "/api/voice-profiles/{vp_id}", ("POST",)),
    ("HTTP", "/api/voice-profiles/{vp_id}", ("DELETE",)),
    ("HTTP", "/api/voice-profiles/{vp_id}/ref-audio", ("POST",)),
    ("HTTP", "/api/voice-profiles/{vp_id}/ref-audio", ("DELETE",)),
    ("HTTP", "/api/voice-profiles/{vp_id}/test", ("POST",)),
    ("HTTP", "/api/rigs", ("GET",)),
    ("HTTP", "/api/rigs/{avatar_id}", ("GET",)),
    ("HTTP", "/api/rigs/{avatar_id}/assets/{filename}", ("GET",)),
    ("HTTP", "/api/rigs/{avatar_id}/face.webp", ("GET",)),
    ("HTTP", "/api/rigs/{avatar_id}/import", ("POST",)),
    ("HTTP", "/api/rigs/{avatar_id}", ("POST",)),
    ("HTTP", "/api/rigs/{avatar_id}/sync-watch", ("POST",)),
    ("HTTP", "/api/rigs/{avatar_id}", ("DELETE",)),
    ("HTTP", "/api/memories", ("GET",)),
    ("HTTP", "/api/memories", ("POST",)),
    ("HTTP", "/api/memories/{mem_id}", ("PATCH",)),
    ("HTTP", "/api/memories/{mem_id}", ("DELETE",)),
    ("HTTP", "/api/memories/export", ("GET",)),
    ("HTTP", "/api/memories/extract-now", ("POST",)),
    ("HTTP", "/api/memories/test-embedding", ("POST",)),
    ("HTTP", "/api/memories/reindex", ("POST",)),
    ("HTTP", "/api/memories/search", ("POST",)),
    ("HTTP", "/api/history", ("GET",)),
    ("HTTP", "/api/history/clear", ("POST",)),
    ("HTTP", "/api/context/summary", ("GET",)),
    ("HTTP", "/api/context/summarize", ("POST",)),
    ("HTTP", "/api/voice-providers", ("GET",)),
    ("HTTP", "/api/voice-service/switch-impact", ("GET",)),
    ("HTTP", "/api/test-voice-service", ("POST",)),
    ("HTTP", "/api/test-omlx", ("POST",)),
    ("HTTP", "/api/test-gemini", ("POST",)),
    ("HTTP", "/api/test-searxng", ("POST",)),
    ("HTTP", "/api/test-search", ("POST",)),
    ("HTTP", "/api/find-searxng", ("POST",)),
    ("HTTP", "/api/pet", ("POST",)),
    ("HTTP", "/api/send-text", ("POST",)),
    ("HTTP", "/api/mcp/servers", ("GET",)),
    ("HTTP", "/api/mcp/servers", ("POST",)),
    ("HTTP", "/api/mcp/servers/{server_id}", ("PATCH",)),
    ("HTTP", "/api/mcp/servers/{server_id}", ("POST",)),
    ("HTTP", "/api/mcp/servers/{server_id}", ("DELETE",)),
    ("HTTP", "/api/mcp/servers/{server_id}/discover", ("POST",)),
    ("HTTP", "/api/mcp/servers/{server_id}/readonly", ("POST",)),
    ("HTTP", "/api/mcp/servers/{server_id}/test-tool", ("POST",)),
    ("HTTP", "/api/muse/status", ("GET",)),
    ("HTTP", "/api/muse/import-pairing", ("POST",)),
    ("HTTP", "/api/muse/test", ("POST",)),
    ("HTTP", "/api/muse/pairing", ("DELETE",)),
    ("WS", "/ws/watch", ()),
    ("WS", "/ws/monitor", ()),
    ("MOUNT", "/static", ()),
    ("HTTP", "/", ("GET",)),
    ("HTTP", "/rig", ("GET",)),
    ("HTTP", "/new", ("GET",)),
]

EXPECTED_STATE_ATTRS: tuple[str, ...] = (
    "config_mgr",
    "profile_mgr",
    "model_mgr",
    "voice_mgr",
    "voice_service",
    "mcp_mgr",
    "billing_svc",
    "rig_mgr",
    "memory_store",
    "embedding_client",
    "affection_store",
    "pet_voice_last_at",
    "telemetry_tracker",
    "memory_extractor",
    "context_summarizer",
    "hub",
    "omlx_engine",
    "gemini_engine",
    "hybrid_engine",
    "openai_compat_engine",
    "anthropic_engine",
    "muse_client",
    "muse_engine",
)


def _iter_routes(routes):
    for r in routes:
        if hasattr(r, "original_router"):
            yield from _iter_routes(r.original_router.routes)
        else:
            yield r


def _extract_routes(app) -> list[tuple[str, str, tuple[str, ...]]]:
    rows: list[tuple[str, str, tuple[str, ...]]] = []
    for r in _iter_routes(app.routes):
        if isinstance(r, Route):
            if r.path.startswith(("/openapi", "/docs", "/redoc")):
                continue
            methods = tuple(sorted(m for m in (r.methods or set()) if m not in ("HEAD", "OPTIONS")))
            rows.append(("HTTP", r.path, methods))
        elif isinstance(r, WebSocketRoute):
            rows.append(("WS", r.path, ()))
        elif isinstance(r, Mount):
            rows.append(("MOUNT", r.path, ()))
    return rows


def test_e14_baseline_route_inventory_prefix_order_and_app_state() -> None:
    """E-14 Baseline: Exact route set, intra-prefix registration order, uvicorn app, and app.state attributes."""
    # `uvicorn app.main:app` compatibility
    assert hasattr(main_mod, "app")
    assert hasattr(main_mod, "create_app")

    app = create_app()
    actual = _extract_routes(app)

    # 1) Every route is still there with the same methods, and none is registered twice
    assert [r for r in EXPECTED_ROUTES if r not in actual] == []
    assert len(actual) == len(set(actual))

    # 2) Relative registration order within every shared path prefix MUST remain identical
    prefixes = (
        "/api/auth/",
        "/api/profiles",
        "/api/model-profiles",
        "/api/voice-profiles",
        "/api/rigs",
        "/api/memories",
        "/api/mcp/servers",
        "/api/muse/",
        "/api/affection",
        "/api/history",
        "/api/context/",
        "/ws/",
    )
    for pref in prefixes:
        exp_seq = [r for r in EXPECTED_ROUTES if r[1].startswith(pref)]
        act_seq = [r for r in actual if r[1].startswith(pref) and r in exp_seq]
        assert act_seq == exp_seq, f"Route order drifted for prefix {pref}:\nexpected={exp_seq}\nactual={act_seq}"

    # Static & UI routes stay registered after API/WS routes
    assert actual[-5:] == EXPECTED_ROUTES[-5:]

    # 3) Every `app.state.*` attribute relied on by tests and runtime remains attached
    for attr in EXPECTED_STATE_ATTRS:
        assert hasattr(app.state, attr), f"Missing app.state.{attr}"


def test_e14_baseline_rest_endpoints_responses_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """E-14 Baseline: Representative REST responses, payloads, status codes, and exact error messages."""
    app = create_app()

    # Stub external network calls cleanly so baseline tests never hit real network
    async def _fake_text_turn(user_text: str, history_messages, callbacks):
        await callbacks.on_status("thinking")
        await callbacks.on_emotion("happy")
        await callbacks.on_subtitle("你好呀！", False, True)
        await callbacks.on_status("idle")
        return "你好呀！", "happy"

    async def _fake_voice_roundtrip(cfg=None, **kw):
        return {
            "ok": True,
            "provider": "omlx",
            "provider_label": "oMLX",
            "sample_text": "你好，語音測試正常。",
            "transcript": "你好，語音測試正常。",
            "tts": {"ok": True, "latency_ms": 10.0, "audio_bytes": 1600},
            "asr": {"ok": True, "latency_ms": 10.0, "text": "你好，語音測試正常。"},
            "total_latency_ms": 20.0,
        }

    async def _fake_gemini_test(**kw):
        return {"ok": True, "live_model": "gemini-3.8-live"}

    monkeypatch.setattr(app.state.omlx_engine, "handle_text_turn", _fake_text_turn)
    monkeypatch.setattr(app.state.voice_service, "test_voice_roundtrip", _fake_voice_roundtrip)
    monkeypatch.setattr(app.state.gemini_engine, "test_connection", _fake_gemini_test)

    with TestClient(app) as client:
        # Auth & Health & Config & Remote
        r_as = client.get("/api/auth/status")
        assert r_as.status_code == 200
        assert r_as.json() == {"auth_required": False, "authenticated": True, "token_configured": False, "password_set": False, "key_in_log": False}

        assert client.post("/api/auth/login", json={"token": ""}).json() == {"ok": True, "auth_required": False}
        assert client.post("/api/auth/logout").json() == {"ok": True}

        r_h = client.get("/api/health")
        assert r_h.status_code == 200
        h = r_h.json()
        assert h["ok"] is True and h["authenticated"] is True
        assert {
            "ok",
            "version",
            "auth_required",
            "authenticated",
            "active_profile",
            "active_name",
            "engine",
            "watch_connected",
            "watch_count",
            "monitor_count",
            "in_container",
            "lan_ips",
            "public_ws_url",
            "watch_ws_urls",
            "web_urls",
        }.issubset(h.keys())

        r_cfg = client.get("/api/config")
        assert r_cfg.status_code == 200 and "omlx_base_url" in r_cfg.json()
        r_cfg_post = client.post("/api/config", json={"memory_embedding_provider": "none", "dual_track_opencc": True})
        assert r_cfg_post.status_code == 200 and r_cfg_post.json()["memory_embedding_provider"] == "none"

        r_rem_bad = client.post("/api/remote/push-watch", json={"remote_url": "ftp://bad.example"})
        assert r_rem_bad.status_code == 400
        assert "外網網址格式錯誤" in r_rem_bad.json()["detail"]

        r_rem_ok = client.post("/api/remote/push-watch", json={"remote_url": ""})
        assert r_rem_ok.status_code == 200
        assert set(r_rem_ok.json().keys()) == {"ok", "watch_count", "remote_url", "token_synced"}

        # Profiles & Affection
        r_profs = client.get("/api/profiles")
        assert r_profs.status_code == 200
        assert {"active_id", "profiles", "model_profiles", "voice_profiles", "openai_presets"}.issubset(r_profs.json().keys())

        r_p_new = client.post("/api/profiles", json={"id": "e14_char", "name": "基準角"})
        assert r_p_new.status_code == 200 and r_p_new.json()["ok"] is True
        assert r_p_new.json()["profile"]["id"] == "e14_char"

        r_p_upd = client.post("/api/profiles/e14_char", json={"name": "基準角二"})
        assert r_p_upd.status_code == 200 and r_p_upd.json()["name"] == "基準角二"

        assert client.post("/api/profiles/nonexistent", json={"name": "x"}).status_code == 404
        assert client.post("/api/profiles/nonexistent", json={"name": "x"}).json()["detail"] == "找不到此角色，可能已被刪除"
        assert client.post("/api/profiles/nonexistent/activate").status_code == 404
        assert client.post("/api/profiles/nonexistent/reset-prompt").status_code == 404
        assert client.post("/api/profiles/nonexistent/test-llm").status_code == 404

        r_act = client.post("/api/profiles/e14_char/activate")
        assert r_act.status_code == 200 and r_act.json()["ok"] is True and "history" in r_act.json()

        r_rst = client.post("/api/profiles/e14_char/reset-prompt")
        assert r_rst.status_code == 200 and r_rst.json()["ok"] is True

        r_aff = client.get("/api/affection")
        assert r_aff.status_code == 200 and r_aff.json()["ok"] is True and "e14_char" in r_aff.json()["items"]
        r_aff_set = client.post("/api/affection/e14_char", json={"score": 55})
        assert r_aff_set.status_code == 200 and r_aff_set.json()["state"]["score"] == 55
        assert client.post("/api/affection/nonexistent", json={"score": 10}).status_code == 404

        r_p_del = client.delete("/api/profiles/e14_char")
        assert r_p_del.status_code == 200 and r_p_del.json()["deleted_id"] == "e14_char"

        # Model profiles & Billing
        r_mps = client.get("/api/model-profiles")
        assert r_mps.status_code == 200 and {"model_profiles", "openai_presets"} == set(r_mps.json().keys())
        r_mp_c = client.post("/api/model-profiles", json={"id": "e14_mp", "name": "E14Model", "llm_provider": "omlx"})
        assert r_mp_c.status_code == 200 and r_mp_c.json()["model_profile"]["id"] == "e14_mp"
        assert client.post("/api/model-profiles/e14_mp", json={"name": "E14Model2"}).json()["model_profile"]["name"] == "E14Model2"
        assert client.get("/api/billing/summary").json()["ok"] is True
        assert client.get("/api/model-profiles/e14_mp/billing").json()["ok"] is True
        assert client.get("/api/model-profiles/missing_mp/billing").status_code == 404
        assert client.post("/api/model-profiles/missing_mp/models", json={}).status_code == 404
        assert client.post("/api/model-profiles/missing_mp/test").status_code == 404
        assert client.delete("/api/model-profiles/qwen").status_code == 400
        assert client.delete("/api/model-profiles/e14_mp").json()["deleted_id"] == "e14_mp"

        # Voice profiles & Providers & Switch impact
        r_vps = client.get("/api/voice-profiles")
        assert r_vps.status_code == 200 and {"voice_profiles", "preset_voices"} == set(r_vps.json().keys())
        r_vp_c = client.post("/api/voice-profiles", json={"id": "e14_vp", "name": "E14聲線"})
        assert r_vp_c.status_code == 200 and r_vp_c.json()["voice_profile"]["id"] == "e14_vp"
        assert client.post("/api/voice-profiles/e14_vp", json={"name": "E14聲線2"}).json()["voice_profile"]["name"] == "E14聲線2"
        assert client.delete("/api/voice-profiles/e14_vp/ref-audio?lang=zh").json()["ok"] is True
        assert client.post("/api/voice-profiles/missing_vp/test", json={}).status_code == 404
        assert client.delete("/api/voice-profiles/e14_vp").json()["deleted_id"] == "e14_vp"

        r_vprov = client.get("/api/voice-providers")
        assert r_vprov.status_code == 200 and {"providers", "shared_provider", "preset_voices"} == set(r_vprov.json().keys())
        r_imp = client.get("/api/voice-service/switch-impact?target_provider=openai_audio&scope=shared")
        assert r_imp.status_code == 200 and "will_affect" in r_imp.json()

        # Rigs
        assert client.get("/api/rigs").status_code == 200 and "rigs" in client.get("/api/rigs").json()
        assert client.get("/api/rigs/no_such_rig").json() == {"exists": False, "avatar_id": "no_such_rig", "rig": None}
        assert client.get("/api/rigs/no_such_rig/assets/head.png").status_code == 404
        assert client.get("/api/rigs/no_such_rig/assets/head.png").json()["detail"] == "找不到此立繪圖層"
        assert client.post("/api/rigs/no_such_rig", json={}).status_code == 404
        assert client.post("/api/rigs/no_such_rig/sync-watch").status_code == 404
        assert client.post("/api/rigs/no_such_rig/sync-watch").json()["detail"] == "尚未匯入此角色的 2.5D 立繪"
        assert client.delete("/api/rigs/no_such_rig").json() == {"ok": True, "removed": False}

        # Memories
        r_mems = client.get("/api/memories")
        assert r_mems.status_code == 200 and "memories" in r_mems.json() and "stats" in r_mems.json()
        r_m_add = client.post("/api/memories", json={"content": "主人喜歡手沖咖啡", "scope": "shared", "kind": "note", "importance": 3})
        assert r_m_add.status_code == 200 and r_m_add.json()["ok"] is True
        mid = r_m_add.json()["memory"]["id"]
        r_m_patch = client.patch(f"/api/memories/{mid}", json={"content": "主人非常喜歡手沖咖啡"})
        assert r_m_patch.status_code == 200 and r_m_patch.json()["memory"]["content"] == "主人非常喜歡手沖咖啡"
        assert client.patch("/api/memories/999999", json={"content": "x"}).status_code == 404
        assert client.patch("/api/memories/999999", json={"content": "x"}).json()["detail"] == "找不到該筆記憶"
        r_m_exp = client.get("/api/memories/export")
        assert r_m_exp.status_code == 200 and r_m_exp.json()["version"] == 2
        r_m_srch = client.post("/api/memories/search", json={"query": "咖啡", "limit": 5})
        assert r_m_srch.status_code == 200 and r_m_srch.json()["ok"] is True and len(r_m_srch.json()["results"]) >= 1
        assert client.post("/api/memories/reindex", json={"force_all": False}).json()["ok"] is True
        assert client.post("/api/memories/extract-now", json={}).json()["ok"] is True
        assert client.delete(f"/api/memories/{mid}").json()["deleted_id"] == mid
        assert client.delete("/api/memories/999999").status_code == 404

        # History, Context, Telemetry, Storage Warnings, Tests, Pet, Send-Text
        assert client.get("/api/history").status_code == 200 and "messages" in client.get("/api/history").json()
        assert client.post("/api/history/clear").json()["ok"] is True
        assert client.get("/api/context/summary").json()["ok"] is True
        assert client.get("/api/watch/telemetry").json()["ok"] is True
        assert client.get("/api/storage/warnings").json() == {"ok": True, "warnings": []}
        assert client.post("/api/test-omlx").json()["ok"] is True
        assert client.post("/api/test-voice-service").json()["ok"] is True
        assert client.post("/api/test-gemini").json()["ok"] is True

        r_pet = client.post("/api/pet", json={"x": 0.5, "y": 0.35})
        assert r_pet.status_code == 200 and r_pet.json()["ok"] is True and r_pet.json()["emotion"] == "shy"

        assert client.post("/api/send-text", json={"text": "   "}).json() == {"ok": False, "error": "請輸入文字"}
        r_st = client.post("/api/send-text", json={"text": "你好"})
        assert r_st.status_code == 200 and r_st.json()["ok"] is True and r_st.json()["reply"] == "你好呀！"

        # MCP Servers
        r_mcp_l = client.get("/api/mcp/servers")
        assert r_mcp_l.status_code == 200 and {"ok", "servers", "stats", "web_stdio_mcp_allowed"} == set(r_mcp_l.json().keys())
        r_mcp_403 = client.post("/api/mcp/servers", json={"name": "bad", "transport": "stdio", "command": "echo"})
        assert r_mcp_403.status_code == 403 and "WATCHBOT_ALLOW_WEB_STDIO_MCP=1" in r_mcp_403.json()["detail"]
        r_mcp_c = client.post("/api/mcp/servers", json={"id": "e14_mcp", "name": "Demo", "transport": "http", "url": "http://127.0.0.1:9999/mcp"})
        assert r_mcp_c.status_code == 200 and r_mcp_c.json()["server"]["id"] == "e14_mcp"
        assert client.patch("/api/mcp/servers/e14_mcp", json={"name": "Demo2"}).json()["server"]["name"] == "Demo2"
        assert client.post("/api/mcp/servers/e14_mcp", json={"name": "Demo3"}).json()["server"]["name"] == "Demo3"
        assert client.post("/api/mcp/servers/missing_mcp/discover").status_code == 404
        assert client.post("/api/mcp/servers/missing_mcp/readonly").status_code == 404
        assert client.post("/api/mcp/servers/missing_mcp/test-tool", json={"tool_name": "x"}).status_code == 404
        assert client.delete("/api/mcp/servers/e14_mcp").json()["deleted_id"] == "e14_mcp"

        # Muse Bridge
        assert client.get("/api/muse/status").json()["ok"] is True
        assert client.post("/api/muse/import-pairing", json={}).status_code == 400
        assert client.delete("/api/muse/pairing").json()["ok"] is True

        # Static HTML UI routes
        r_idx = client.get("/")
        assert r_idx.status_code == 200 and r_idx.headers.get("cache-control") == "no-cache, no-store, must-revalidate"
        r_new = client.get("/new", follow_redirects=False)
        assert r_new.status_code == 302 and r_new.headers.get("location") == "/"
        r_rig = client.get("/rig")
        assert r_rig.status_code == 200 and r_rig.headers.get("cache-control") == "no-cache, no-store, must-revalidate"


def _recv_until(ws, stop_pred, *, max_events: int = 30) -> list[dict[str, Any]]:
    """Receive WS JSON and binary frames until `stop_pred(event)` is True."""
    events: list[dict[str, Any]] = []
    for _ in range(max_events):
        msg = ws.receive()
        if msg.get("bytes") is not None:
            ev: dict[str, Any] = {"_binary": len(msg["bytes"])}
        elif msg.get("text") is not None:
            ev = json.loads(msg["text"])
        else:
            break
        events.append(ev)
        if stop_pred(ev):
            break
    return events


def _event_sig(ev: dict[str, Any]) -> str:
    if "_binary" in ev:
        return f"bytes:{ev['_binary']}"
    t = ev.get("type", "")
    if t == "status":
        return f"status:{ev.get('state')}"
    if t == "emotion":
        return f"emotion:{ev.get('emotion')}"
    if t == "audio_cue":
        return f"audio_cue:{ev.get('text')}"
    if t == "subtitle":
        return f"subtitle:{ev.get('final')}"
    if t == "user_transcript":
        return f"user_transcript:{ev.get('text')}:{ev.get('final')}"
    if t == "profile_changed":
        return f"profile_changed:{ev.get('profile_id') or ev.get('active_id')}"
    return t


def test_e14_baseline_ws_text_voice_interrupt_shake_pet_switch_sequences(monkeypatch: pytest.MonkeyPatch) -> None:
    """E-14 Baseline: Exact WebSocket event sequences on /ws/watch & /ws/monitor for all 6 core interactions + isolation."""
    app = create_app()
    slow_turn_started = asyncio.Event()
    turn_mode = {"slow": False}

    async def _fake_text_turn(user_text: str, history_messages, callbacks):
        await callbacks.on_status("thinking")
        if turn_mode["slow"]:
            slow_turn_started.set()
            await asyncio.sleep(5.0)
        await callbacks.on_emotion("happy")
        await callbacks.on_subtitle("基準回覆！", False, True)
        await callbacks.on_audio_start(24000)
        await callbacks.on_audio_cue("基準回覆！")
        await callbacks.on_audio_chunk(b"\x01\x00" * 400)
        await callbacks.on_audio_end()
        await callbacks.on_status("idle")
        return "基準回覆！", "happy"

    async def _fake_transcribe(pcm_bytes: bytes, *, convert_display: bool = True, profile=None):
        return "語音測試句子"

    monkeypatch.setattr(app.state.omlx_engine, "handle_text_turn", _fake_text_turn)
    monkeypatch.setattr(app.state.voice_service, "transcribe", _fake_transcribe)

    with TestClient(app) as client:
        # Prepare two fake characters bound to built-in `qwen` (omlx) so set_profile & affection are deterministic
        assert client.post("/api/config", json={"memory_embedding_provider": "none", "memory_auto_extract": False}).status_code == 200
        assert client.post("/api/profiles", json={"id": "e14_a", "name": "甲角", "model_profile_id": "qwen"}).status_code == 200
        assert client.post("/api/profiles", json={"id": "e14_b", "name": "乙角", "model_profile_id": "qwen"}).status_code == 200
        assert client.post("/api/profiles/e14_a/activate").status_code == 200

        with client.websocket_connect("/ws/monitor") as mon_ws:
            mon_welcome = mon_ws.receive_json()
            assert mon_welcome["type"] == "welcome"
            assert {
                "voice_profiles",
                "mcp_servers",
                "mcp_stats",
                "muse_status",
                "storage_warnings",
                "voice_providers",
                "preset_voices",
            }.issubset(mon_welcome.keys())

            with client.websocket_connect("/ws/watch") as watch_ws:
                watch_welcome = watch_ws.receive_json()
                assert watch_welcome["type"] == "welcome"
                assert "voice_profiles" not in watch_welcome
                assert "mcp_servers" not in watch_welcome
                assert watch_welcome["profile_id"] == "e14_a"

                # Monitor receives watch_status connected
                mon_ws_conn = mon_ws.receive_json()
                assert mon_ws_conn == {"type": "watch_status", "connected": True, "watch_count": 1}

                # 1) Text turn via /ws/watch
                watch_ws.send_json({"type": "text", "text": "你好呀"})
                w_text_evs = _recv_until(watch_ws, lambda e: e.get("type") == "affection_updated")
                assert [_event_sig(e) for e in w_text_evs] == [
                    "status:thinking",
                    "emotion:happy",
                    "audio_start",
                    "audio_cue:基準回覆！",
                    "bytes:800",
                    "audio_end",
                    "status:idle",
                    "affection_updated",
                ]
                m_text_evs = _recv_until(mon_ws, lambda e: e.get("type") == "affection_updated")
                assert [_event_sig(e) for e in m_text_evs] == [
                    "chat_message",  # user
                    "status:thinking",
                    "emotion:happy",
                    "subtitle:True",
                    "audio_start",
                    "audio_end",
                    "status:idle",
                    "chat_message",  # assistant
                    "affection_updated",
                ]

                # 2) Voice turn via /ws/watch (audio_start -> PCM -> audio_end)
                watch_ws.send_json({"type": "audio_start", "sample_rate": 16000})
                w_start = _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "listening")
                assert [_event_sig(e) for e in w_start] == ["clear_audio", "status:listening"]
                m_start = _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "listening")
                assert [_event_sig(e) for e in m_start] == ["clear_audio", "status:listening"]

                # Send audible PCM (> 12800 bytes, RMS > 0.0005)
                watch_ws.send_bytes(b"\x00\x08" * 8000)
                watch_ws.send_json({"type": "audio_end"})
                w_voice_evs = _recv_until(watch_ws, lambda e: e.get("type") == "affection_updated")
                assert [_event_sig(e) for e in w_voice_evs] == [
                    "status:thinking",
                    "user_transcript:語音測試句子:True",
                    "status:thinking",
                    "emotion:happy",
                    "audio_start",
                    "audio_cue:基準回覆！",
                    "bytes:800",
                    "audio_end",
                    "status:idle",
                    "affection_updated",
                ]
                m_voice_evs = _recv_until(mon_ws, lambda e: e.get("type") == "affection_updated")
                assert [_event_sig(e) for e in m_voice_evs] == [
                    "status:thinking",
                    "user_transcript:語音測試句子:True",
                    "status:thinking",
                    "emotion:happy",
                    "subtitle:True",
                    "audio_start",
                    "audio_end",
                    "status:idle",
                    "chat_message",
                    "chat_message",
                    "affection_updated",
                ]

                # 3) Interrupt mid-turn
                turn_mode["slow"] = True
                time.sleep(0.3)  # until the last answer has come to its end and was heard, or this question would end it (C-76)
                watch_ws.send_json({"type": "text", "text": "慢慢講"})
                w_think = _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")
                assert [_event_sig(e) for e in w_think] == ["status:thinking"]
                m_think = _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "thinking")
                assert [_event_sig(e) for e in m_think] == ["chat_message", "status:thinking"]

                watch_ws.send_json({"type": "interrupt"})
                # E-15: the stopped turn clears its audio first, then `interrupt` clears once more and sets idle
                w_int = _recv_until(watch_ws, lambda e: False, max_events=3)
                assert [_event_sig(e) for e in w_int] == ["clear_audio", "clear_audio", "status:idle"]
                m_int = _recv_until(mon_ws, lambda e: False, max_events=3)
                assert [_event_sig(e) for e in m_int] == ["clear_audio", "clear_audio", "status:idle"]
                turn_mode["slow"] = False

                # Clear audio playback timer (previous turn ended cleanly via interrupt)
                hist_before_ephemeral = len(client.get("/api/history?profile_id=e14_a").json()["messages"])

                # 4) Shake (ephemeral voice reply, does NOT pollute history)
                watch_ws.send_json({"type": "shake", "voice_reply": True})
                w_shake = _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                # affection_updated may precede or interleave with status:thinking since task runs concurrently
                w_shake_sigs = [_event_sig(e) for e in w_shake]
                assert "affection_updated" in w_shake_sigs
                assert [s for s in w_shake_sigs if s != "affection_updated"] == [
                    "status:thinking",
                    "emotion:happy",
                    "audio_start",
                    "audio_cue:基準回覆！",
                    "bytes:800",
                    "audio_end",
                    "status:idle",
                ]
                m_shake = _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                m_shake_sigs = [_event_sig(e) for e in m_shake]
                assert m_shake_sigs[0] == "shake_event"
                assert "affection_updated" in m_shake_sigs
                assert [s for s in m_shake_sigs if s not in ("shake_event", "affection_updated")] == [
                    "status:thinking",
                    "emotion:happy",
                    "subtitle:True",
                    "audio_start",
                    "audio_end",
                    "status:idle",
                ]
                assert len(client.get("/api/history?profile_id=e14_a").json()["messages"]) == hist_before_ephemeral

                # Clear playback_until via interrupt so pet voice isn't suppressed by simulated playback window
                watch_ws.send_json({"type": "interrupt"})
                _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")

                # 5) Pet (with affection_pet_voice_enabled=True -> emotion:shy + pet_event + ephemeral reply)
                assert client.post("/api/config", json={"affection_pet_voice_enabled": True}).status_code == 200
                # Drain config_updated + profile_changed from POST /api/config
                _recv_until(watch_ws, lambda e: e.get("type") == "profile_changed")
                _recv_until(mon_ws, lambda e: e.get("type") == "profile_changed")

                watch_ws.send_json({"type": "pet"})
                w_pet = _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                w_pet_sigs = [_event_sig(e) for e in w_pet]
                assert w_pet_sigs[0] == "emotion:shy"
                assert "affection_updated" in w_pet_sigs
                assert [s for s in w_pet_sigs[1:] if s != "affection_updated"] == [
                    "status:thinking",
                    "emotion:happy",
                    "audio_start",
                    "audio_cue:基準回覆！",
                    "bytes:800",
                    "audio_end",
                    "status:idle",
                ]
                m_pet = _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                m_pet_sigs = [_event_sig(e) for e in m_pet]
                assert m_pet_sigs[0] == "emotion:shy"
                assert "pet_event" in m_pet_sigs
                assert "affection_updated" in m_pet_sigs
                assert len(client.get("/api/history?profile_id=e14_a").json()["messages"]) == hist_before_ephemeral

                # 6) Switch profile (`set_profile`)
                time.sleep(0.3)  # until that has come to its end and was heard, or it would be stopped first (C-89)
                watch_ws.send_json({"type": "set_profile", "profile_id": "e14_b"})
                w_sw = _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                assert [_event_sig(e) for e in w_sw] == [
                    "profile_changed:e14_b",
                    "status:idle",
                ]
                m_sw = _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                assert [_event_sig(e) for e in m_sw] == [
                    "emotion:neutral",
                    "profile_changed:e14_b",
                    "status:idle",
                ]

                # 7) Per-connection isolation: monitor starts recording while watch sends interrupt -> monitor stays recording!
                mon_ws.send_json({"type": "audio_start", "sample_rate": 16000})
                _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "listening")
                mon_ws.send_bytes(b"\x00\x08" * 8000)

                # Interrupting watch must NOT clear monitor's audio_buffer or recording state!
                watch_ws.send_json({"type": "interrupt"})
                _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                mon_ws.send_json({"type": "ping"})  # and it does not hear that nothing goes on, because it is being listened to
                assert [e["type"] for e in _recv_until(mon_ws, lambda e: e.get("type") == "pong")] == ["pong"]

                mon_ws.send_json({"type": "audio_end"})
                m_iso = _recv_until(mon_ws, lambda e: e.get("type") == "user_transcript")
                assert any(_event_sig(e) == "user_transcript:語音測試句子:True" for e in m_iso)
                _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")

                # 8) ping -> pong, /reset command, and set_language
                watch_ws.send_json({"type": "ping"})
                w_pong = _recv_until(watch_ws, lambda e: e.get("type") == "pong")
                assert any(e == {"type": "pong"} for e in w_pong)

                watch_ws.send_json({"type": "text", "text": "/reset"})
                w_rst = _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                # The affection of the turn before can arrive this late
                assert [sig for e in w_rst if (sig := _event_sig(e)) != "affection_updated"] == ["clear_audio", "status:idle"]
                m_rst = _recv_until(mon_ws, lambda e: e.get("type") == "subtitle")
                assert any(e.get("type") == "subtitle" and e.get("text") == "已清空對話" for e in m_rst)

                watch_ws.send_json({"type": "set_language", "language": "ja"})
                w_lang = _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                assert any(e.get("type") == "profile_changed" and e.get("language_mode") == "ja" for e in w_lang)
                assert _event_sig(w_lang[-1]) == "status:idle"
