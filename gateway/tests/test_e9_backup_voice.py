from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.model_profiles import ModelProfileCreate
from app.protocol import pcm16_to_wav_bytes
from app.voice_providers import base as voice_base
from app.voice_service import (
    VOICE_CONNECT_TIMEOUT_SEC,
    VOICE_PROBE_TIMEOUT_SEC,
    VOICE_RECOVERY_INTERVAL_SEC,
    VoiceServiceNotConfiguredError,
    VoiceServiceUnreachableError,
    format_service_error,
    is_voice_failover_error,
    voice_turn_scope,
)

FAKE_WAV_24K = pcm16_to_wav_bytes(b"\x05\x00" * 4800, sample_rate=24000)
AUDIBLE_PCM_16K = b"\x00\x08" * 8000


def _start_http_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, int]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    srv.daemon_threads = True
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def _make_fake_voice_server(
    seen: list[dict[str, Any]],
    name: str,
    *,
    state: dict[str, Any] | None = None,
) -> tuple[ThreadingHTTPServer, int]:
    """Configurable local HTTP voice server supporting /models, /audio/speech, /audio/transcriptions."""
    cfg = state if state is not None else {}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            seen.append({"server": name, "method": "GET", "path": self.path, "headers": dict(self.headers)})
            status = int(cfg.get("models_status", 200))
            body = json.dumps({"data": [{"id": "fake-voice-model"}]}).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            is_tts = self.path.endswith("/audio/speech")
            is_asr = self.path.endswith("/audio/transcriptions")
            rec: dict[str, Any] = {
                "server": name,
                "method": "POST",
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "x_voice_language": self.headers.get("X-Voice-Language"),
                "body": json.loads(raw) if is_tts and raw else raw,
            }
            seen.append(rec)

            on_tts = cfg.get("on_tts")
            if is_tts and callable(on_tts):
                on_tts(rec)

            status_key = "tts_status" if is_tts else ("asr_status" if is_asr else "status")
            status = int(cfg.get(status_key, 200))
            if status != 200:
                err = json.dumps({"error": f"{name} forced {status}"}).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

            if is_tts:
                out = FAKE_WAV_24K
                ctype = "audio/wav"
            else:
                transcript = str(cfg.get("asr_text", f"{name}辨識文字"))
                out = json.dumps({"text": transcript}, ensure_ascii=False).encode("utf-8")
                ctype = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    return _start_http_server(_Handler)


class _SilentHangTcpServer:
    """Real OS TCP server that accepts connections and NEVER responds or closes (neither replies nor refuses)."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self.port: int = self._sock.getsockname()[1]
        self.accepted_count = 0
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
                self.accepted_count += 1
                self._conns.append(conn)
            except socket.timeout:
                continue
            except OSError:
                break

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        for c in self._conns:
            try:
                c.close()
            except OSError:
                pass
        self._conns.clear()


class _BlackholeRoutingTransport(httpx.AsyncBaseTransport):
    """Simulates a powered-off host (never replies, never refuses) honoring the caller's exact connect timeout,
    while forwarding all other hosts to a real local `httpx.AsyncHTTPTransport`.
    """

    def __init__(self, blackhole_hosts: set[str], *, sleep_actual_connect: bool = False) -> None:
        self.blackhole_hosts = set(blackhole_hosts)
        self.sleep_actual_connect = sleep_actual_connect
        self.blackhole_calls: list[dict[str, Any]] = []
        self.models_responses: dict[str, int] = {}
        self._real = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host or ""
        if host in self.blackhole_hosts:
            timeout_ext = request.extensions.get("timeout") or {}
            connect_to = timeout_ext.get("connect")
            self.blackhole_calls.append(
                {
                    "method": request.method,
                    "url": str(request.url),
                    "connect_timeout": connect_to,
                    "read_timeout": timeout_ext.get("read"),
                }
            )
            if request.method == "GET" and request.url.path.endswith("/models") and host in self.models_responses:
                code = self.models_responses[host]
                return httpx.Response(code, json={"data": []})
            if self.sleep_actual_connect and isinstance(connect_to, (int, float)) and connect_to > 0:
                await asyncio.sleep(float(connect_to))
            # Real httpx.ConnectTimeout often formats as empty string ""!
            raise httpx.ConnectTimeout("")
        return await self._real.handle_async_request(request)

    async def aclose(self) -> None:
        await self._real.aclose()


def _recv_until(ws, stop_pred, *, max_events: int = 40) -> list[dict[str, Any]]:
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


def _openai_sse_bytes(tokens: list[str]) -> bytes:
    lines: list[str] = []
    for tok in tokens:
        lines.append(f"data: {json.dumps({'choices': [{'delta': {'content': tok}, 'finish_reason': None}]}, ensure_ascii=False)}\n\n")
    lines.append(f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}]}, ensure_ascii=False)}\n\n")
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


# ---------------------------------------------------------------------------
# 1. Config (`backup_voice_*`), R5 Key Security, and `VoiceProfile.backup_voices`
# ---------------------------------------------------------------------------


def test_e9_config_and_voice_profile_backup_fields_and_r5_key_security() -> None:
    """E-9 Step 2: backup_voice_* defaults, R5 masking/origin-change clearing, and VoiceProfile.backup_voices."""
    assert VOICE_CONNECT_TIMEOUT_SEC == 3.0
    assert VOICE_PROBE_TIMEOUT_SEC == 3.0
    assert VOICE_RECOVERY_INTERVAL_SEC == 30.0

    app = create_app()
    with TestClient(app) as client:
        cfg0 = client.get("/api/config").json()
        assert cfg0["backup_voice_provider"] == "none"
        assert cfg0["backup_voice_configured"] is False
        assert cfg0["backup_voice_asr_api_key"] == ""
        assert cfg0["backup_voice_asr_api_key_set"] is False
        assert cfg0["backup_voice_tts_api_key"] == ""
        assert cfg0["backup_voice_tts_api_key_set"] is False

        # Save backup service with API keys -> masked as "***" in public_dict
        r1 = client.post(
            "/api/config",
            json={
                "backup_voice_provider": "openai_audio",
                "backup_voice_asr_base_url": "http://10.0.0.20:18766/v1",
                "backup_voice_asr_api_key": "bk-asr-secret",
                "backup_voice_tts_base_url": "http://10.0.0.21:18766/v1",
                "backup_voice_tts_api_key": "bk-tts-secret",
                "backup_voice_tts_model": "tts-1",
                "backup_voice_tts_voice": "zf_001",
            },
        )
        assert r1.status_code == 200
        c1 = r1.json()
        assert c1["backup_voice_provider"] == "openai_audio"
        assert c1["backup_voice_configured"] is True
        assert c1["backup_voice_asr_api_key"] == "***" and c1["backup_voice_asr_api_key_set"] is True
        assert c1["backup_voice_tts_api_key"] == "***" and c1["backup_voice_tts_api_key_set"] is True
        assert "bk-asr-secret" not in json.dumps(c1)
        assert "bk-tts-secret" not in json.dumps(c1)

        # Updating unrelated fields or sending "***" keeps stored keys intact
        r2 = client.post(
            "/api/config",
            json={"backup_voice_tts_voice": "zf_002", "backup_voice_asr_api_key": "***"},
        )
        assert r2.status_code == 200
        assert app.state.config_mgr.settings.backup_voice_asr_api_key == "bk-asr-secret"
        assert app.state.config_mgr.settings.backup_voice_tts_api_key == "bk-tts-secret"

        # R5: Changing backup TTS origin without a new key clears only TTS key, preserving ASR key
        r3 = client.post(
            "/api/config",
            json={"backup_voice_tts_base_url": "http://10.0.0.99:18766/v1", "backup_voice_tts_api_key": "***"},
        )
        assert r3.status_code == 200
        assert app.state.config_mgr.settings.backup_voice_tts_api_key == ""
        assert app.state.config_mgr.settings.backup_voice_asr_api_key == "bk-asr-secret"

        # VoiceProfile.backup_voices: language-keyed dict (no _ja field), trims whitespace, drops empty entries
        rv_create = client.post(
            "/api/voice-profiles",
            json={
                "id": "e9_vp_1",
                "name": "備援測試聲線",
                "openai_voice": "nova",
                "backup_voices": {"ZH": " zf_002 ", "ja": "jf_nezumi", "ko": "   "},
            },
        )
        assert rv_create.status_code == 200
        vp = rv_create.json()["voice_profile"]
        assert vp["backup_voices"] == {"zh": "zf_002", "ja": "jf_nezumi"}
        assert "backup_voices_ja" not in vp

        rv_upd = client.post(
            "/api/voice-profiles/e9_vp_1",
            json={"backup_voices": {"zh": "zf_005", "ja": ""}},
        )
        assert rv_upd.status_code == 200
        assert rv_upd.json()["voice_profile"]["backup_voices"] == {"zh": "zf_005"}


# ---------------------------------------------------------------------------
# 2. Black-hole ("不回應也不拒絕"): Real 3s Connect Timeout + Failover + Badge
# ---------------------------------------------------------------------------


def test_e9_blackhole_real_3s_timeout_failover_watch_badge_and_monitor_welcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E-9 Step 2: Powered-off black-hole hits real 3s connect timeout once; 2nd sentence skips primary immediately."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    seen: list[dict[str, Any]] = []
    backup_srv, backup_port = _make_fake_voice_server(seen, "backup")
    transport = _BlackholeRoutingTransport({"mac-off.local"}, sleep_actual_connect=True)

    app = create_app()
    vs = app.state.voice_service
    vs._external_get_http_client = lambda: httpx.AsyncClient(transport=transport)

    # Cloud LLM returning a 2-sentence reply cleanly through real ReplyPipeline -> VoiceService
    sse_body = _openai_sse_bytes(["[happy] 今天天氣真好呀！", "我們一起出門散步吧。"])
    app.state.openai_compat_engine._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, content=sse_body, headers={"content-type": "text/event-stream"})
        )
    )

    try:
        with TestClient(app) as client:
            assert client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "omlx",
                    "omlx_base_url": "http://mac-off.local:8000/v1",
                    "backup_voice_provider": "openai_audio",
                    "backup_voice_asr_base_url": f"http://127.0.0.1:{backup_port}/v1",
                    "backup_voice_tts_base_url": f"http://127.0.0.1:{backup_port}/v1",
                    "backup_voice_tts_model": "tts-1",
                    "backup_voice_tts_voice": "zf_001",
                    "memory_embedding_provider": "none",
                    "memory_auto_extract": False,
                    "omlx_tts_min_chunk_chars": 6,
                },
            ).status_code == 200

            mp = app.state.model_mgr.create(
                ModelProfileCreate(
                    id="e9_cloud",
                    name="E9 Cloud",
                    llm_provider="openai_compat",
                    llm_base_url="https://api.example.test/v1",
                    llm_api_key="sk-e9",
                    llm_model="e9-chat",
                    llm_search_mode="off",
                    llm_enable_search=False,
                    voice_pipeline="shared_omlx",
                )
            )
            assert client.post(
                "/api/profiles",
                json={"id": "e9_char", "name": "測試角", "model_profile_id": mp.id},
            ).status_code == 200
            assert client.post("/api/profiles/e9_char/activate").status_code == 200

            with client.websocket_connect("/ws/monitor") as mon_ws:
                mon_welcome = mon_ws.receive_json()
                assert mon_welcome["voice_service_status"]["asr"] == "main"
                assert mon_welcome["voice_service_status"]["tts"] == "main"
                assert mon_welcome["voice_service_status"]["backup_configured"] is True

                with client.websocket_connect("/ws/watch") as watch_ws:
                    _ = watch_ws.receive_json()  # welcome
                    _ = mon_ws.receive_json()  # watch_status

                    t0 = time.perf_counter()
                    watch_ws.send_json({"type": "text", "text": "早安"})
                    w_evs = _recv_until(watch_ws, lambda e: e.get("type") == "affection_updated")
                    elapsed = time.perf_counter() - t0

                    # Sentence 1 waited real 3s connect timeout; sentence 2 skipped primary immediately (not 6s or 10s!)
                    assert 2.7 <= elapsed <= 5.0, f"Expected ~3s failover, got {elapsed:.2f}s"
                    assert len(transport.blackhole_calls) == 1
                    assert transport.blackhole_calls[0]["connect_timeout"] == 3.0
                    assert transport.blackhole_calls[0]["read_timeout"] == 45.0

                    # Both sentences produced audio via backup
                    backup_tts = [r for r in seen if r["server"] == "backup" and r["path"].endswith("/audio/speech")]
                    assert len(backup_tts) == 2

                    # Watch received `telemetry_badge` "備用語音" ONCE, audio frames, and ZERO error frames
                    badges = [e for e in w_evs if e.get("type") == "telemetry_badge"]
                    assert len(badges) == 1 and badges[0]["text"] == "備用語音"
                    assert any(e.get("type") == "audio_start" for e in w_evs)
                    assert any("_binary" in e for e in w_evs)
                    assert not any(e.get("type") == "error" for e in w_evs)

                    # Monitor received `voice_service_status` showing tts="backup"
                    m_evs = _recv_until(mon_ws, lambda e: e.get("type") == "affection_updated")
                    vss = [e for e in m_evs if e.get("type") == "voice_service_status"]
                    assert len(vss) == 1
                    assert vss[0]["asr"] == "main"
                    assert vss[0]["tts"] == "backup"

                    # A newly connected monitor's welcome also includes current `voice_service_status`
                    with client.websocket_connect("/ws/monitor") as mon2_ws:
                        w2 = mon2_ws.receive_json()
                        assert w2["voice_service_status"]["tts"] == "backup"
                        assert w2["voice_service_status"]["asr"] == "main"

                    # Turn 2: already known offline -> 0ms wait, primary TTS NOT touched, badge NOT repeated!
                    t1 = time.perf_counter()
                    watch_ws.send_json({"type": "text", "text": "再說一次"})
                    w_evs2 = _recv_until(watch_ws, lambda e: e.get("type") == "affection_updated")
                    elapsed2 = time.perf_counter() - t1
                    assert elapsed2 < 1.5
                    post_calls = [c for c in transport.blackhole_calls if c["method"] == "POST"]
                    probe_calls = [c for c in transport.blackhole_calls if c["method"] == "GET" and c["url"].endswith("/models")]
                    assert len(post_calls) == 1
                    assert len(probe_calls) == 1  # triggered by mon2_ws connecting while offline!
                    assert probe_calls[0]["connect_timeout"] == 3.0 and probe_calls[0]["read_timeout"] == 3.0
                    assert not any(e.get("type") == "telemetry_badge" for e in w_evs2)
                    assert any("_binary" in e for e in w_evs2)
    finally:
        backup_srv.shutdown()
        backup_srv.server_close()


# ---------------------------------------------------------------------------
# 3. Real OS Silent-Hang TCP Socket ("不回應也不拒絕")
# ---------------------------------------------------------------------------


def test_e9_real_silent_hang_tcp_socket_probe_and_failover(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real OS TCP socket that accepts and never replies/refuses triggers probe timeout and failover."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    silent = _SilentHangTcpServer()
    seen: list[dict[str, Any]] = []
    backup_srv, backup_port = _make_fake_voice_server(seen, "backup")

    async def _run() -> None:
        app = create_app()
        vs = app.state.voice_service
        vs._probe_timeout_sec = 0.25
        app.state.config_mgr.settings.shared_voice_provider = "omlx"
        app.state.config_mgr.settings.omlx_base_url = f"http://127.0.0.1:{silent.port}/v1"
        app.state.config_mgr.settings.backup_voice_provider = "openai_audio"
        app.state.config_mgr.settings.backup_voice_tts_base_url = f"http://127.0.0.1:{backup_port}/v1"
        app.state.config_mgr.settings.backup_voice_asr_base_url = f"http://127.0.0.1:{backup_port}/v1"

        # 1) probe_endpoint against silent TCP socket times out cleanly and returns False
        t0 = time.perf_counter()
        ok = await vs.probe_endpoint(f"http://127.0.0.1:{silent.port}/v1")
        elapsed = time.perf_counter() - t0
        assert ok is False
        # Less than the usual 3 seconds: the limit set above was used. A busy computer once took 1.6.
        assert 0.2 <= elapsed < 3
        assert silent.accepted_count >= 1

        # 2) synthesize_sentence against silent TCP socket (using short read timeout) fails over & caches offline
        real_post = httpx.AsyncClient.post

        async def _short_read_post(self_c, url, *args, **kwargs):
            if f":{silent.port}/" in str(url):
                kwargs["timeout"] = httpx.Timeout(0.25, connect=0.25)
            return await real_post(self_c, url, *args, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "post", _short_read_post)
        before_acc = silent.accepted_count
        pcm1 = await vs.synthesize_sentence("第一句測試。")
        assert len(pcm1) > 0
        assert silent.accepted_count == before_acc + 1

        # Second sentence skips the silent socket completely!
        pcm2 = await vs.synthesize_sentence("第二句測試。")
        assert len(pcm2) > 0
        assert silent.accepted_count == before_acc + 1
        assert len([r for r in seen if r["server"] == "backup"]) == 2
        await vs.aclose()

    try:
        asyncio.run(_run())
    finally:
        silent.close()
        backup_srv.shutdown()
        backup_srv.server_close()


# ---------------------------------------------------------------------------
# 4. Chinese & Japanese Backup Audio + `backup_voices` (Never Leaks `openai_voice`)
# ---------------------------------------------------------------------------


def test_e9_backup_zh_ja_and_backup_voices_without_leaking_openai_voice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two characters with different backup_voices get different voices; blank uses backup default, never openai_voice."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    seen: list[dict[str, Any]] = []
    backup_srv, backup_port = _make_fake_voice_server(seen, "backup")
    transport = _BlackholeRoutingTransport({"primary-down.local"}, sleep_actual_connect=False)

    app = create_app()
    vs = app.state.voice_service
    vs._external_get_http_client = lambda: httpx.AsyncClient(transport=transport)

    try:
        with TestClient(app) as client:
            assert client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "openai_audio",
                    "shared_voice_asr_base_url": "http://primary-down.local:9000/v1",
                    "shared_voice_tts_base_url": "http://primary-down.local:9000/v1",
                    "backup_voice_provider": "openai_audio",
                    "backup_voice_asr_base_url": f"http://127.0.0.1:{backup_port}/v1",
                    "backup_voice_tts_base_url": f"http://127.0.0.1:{backup_port}/v1",
                    "backup_voice_tts_model": "tts-1",
                    "backup_voice_tts_voice": "alloy",
                },
            ).status_code == 200

            assert client.post(
                "/api/voice-profiles",
                json={
                    "id": "vp_a",
                    "name": "甲聲線",
                    "openai_voice": "primary_nova",
                    "openai_voice_ja": "primary_shimmer",
                    "backup_voices": {"zh": "zf_002", "ja": "jf_nezumi"},
                },
            ).status_code == 200
            assert client.post(
                "/api/voice-profiles",
                json={
                    "id": "vp_b",
                    "name": "乙聲線",
                    "openai_voice": "primary_echo",
                    "openai_voice_ja": "primary_onyx",
                    "backup_voices": {},
                },
            ).status_code == 200
            assert client.post(
                "/api/voice-profiles",
                json={
                    "id": "vp_c",
                    "name": "丙聲線",
                    "openai_voice": "primary_fable",
                    "backup_voices": {"zh": "zf_009"},
                },
            ).status_code == 200

            async def _synth_all() -> None:
                vp_a = app.state.voice_mgr.get("vp_a")
                vp_b = app.state.voice_mgr.get("vp_b")
                vp_c = app.state.voice_mgr.get("vp_c")
                assert len(await vs.synthesize_sentence("你好呀！", language_override="zh", voice_profile=vp_a)) > 0
                assert len(await vs.synthesize_sentence("こんにちは！", language_override="ja", voice_profile=vp_a)) > 0
                assert len(await vs.synthesize_sentence("早安！", language_override="zh", voice_profile=vp_b)) > 0
                assert len(await vs.synthesize_sentence("おはよう！", language_override="ja", voice_profile=vp_b)) > 0
                assert len(await vs.synthesize_sentence("了解！", language_override="ja", voice_profile=vp_c)) > 0

            asyncio.run(_synth_all())

            tts_reqs = [r for r in seen if r["server"] == "backup" and r["path"].endswith("/audio/speech")]
            assert len(tts_reqs) == 5
            assert tts_reqs[0]["body"]["voice"] == "zf_002"
            assert tts_reqs[0]["x_voice_language"] is None

            assert tts_reqs[1]["body"]["voice"] == "jf_nezumi"
            assert tts_reqs[1]["x_voice_language"] == "ja"

            # Blank backup_voices MUST use backup service default ("alloy"), NEVER primary's openai_voice!
            assert tts_reqs[2]["body"]["voice"] == "alloy"
            assert tts_reqs[3]["body"]["voice"] == "alloy"
            assert tts_reqs[3]["x_voice_language"] == "ja"

            # Only zh filled in backup_voices -> ja falls back to backup default, not zh voice or openai_voice!
            assert tts_reqs[4]["body"]["voice"] == "alloy"
            assert tts_reqs[4]["x_voice_language"] == "ja"
    finally:
        backup_srv.shutdown()
        backup_srv.server_close()


# ---------------------------------------------------------------------------
# 5. No Backup: Watch Keeps Subtitle (Zero Error), Web Shows Plain Chinese Error
# ---------------------------------------------------------------------------


def test_e9_no_backup_watch_keeps_subtitle_web_gets_error_and_plain_llm_voice_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No backup: watch subtitle stays (zero error frames), subsequent turns skip TTS; plain Chinese ASR & LLM errors."""
    transport = _BlackholeRoutingTransport({"mac-off.local"}, sleep_actual_connect=False)
    app = create_app()
    app.state.voice_service._external_get_http_client = lambda: httpx.AsyncClient(transport=transport)

    sse_body = _openai_sse_bytes(["[happy] 這是第一句字幕！", "這是第二句字幕。"])
    app.state.openai_compat_engine._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, content=sse_body, headers={"content-type": "text/event-stream"})
        )
    )

    with TestClient(app) as client:
        assert client.post(
            "/api/config",
            json={
                "shared_voice_provider": "omlx",
                "omlx_base_url": "http://mac-off.local:8000/v1",
                "backup_voice_provider": "none",
                "memory_embedding_provider": "none",
                "memory_auto_extract": False,
                "omlx_tts_min_chunk_chars": 6,
            },
        ).status_code == 200
        mp = app.state.model_mgr.create(
            ModelProfileCreate(
                id="e9_nb_cloud",
                name="E9 NB Cloud",
                llm_provider="openai_compat",
                llm_base_url="https://api.example.test/v1",
                llm_api_key="sk-e9",
                llm_model="e9-chat",
                llm_search_mode="off",
                llm_enable_search=False,
                voice_pipeline="shared_omlx",
            )
        )
        assert client.post(
            "/api/profiles",
            json={"id": "e9_nb_char", "name": "無備援角", "model_profile_id": mp.id},
        ).status_code == 200
        assert client.post("/api/profiles/e9_nb_char/activate").status_code == 200

        with client.websocket_connect("/ws/monitor") as mon_ws:
            _ = mon_ws.receive_json()  # welcome
            with client.websocket_connect("/ws/watch") as watch_ws:
                _ = watch_ws.receive_json()  # welcome
                _ = mon_ws.receive_json()  # watch_status

                # 1) Watch-originated text turn (no backup): watch gets "語音離線" + subtitle, ZERO error!
                watch_ws.send_json({"type": "text", "text": "哈囉"})
                w_evs = _recv_until(watch_ws, lambda e: e.get("type") == "affection_updated")
                assert len(transport.blackhole_calls) == 1  # sentence 2 skipped primary!
                assert any(e.get("type") == "telemetry_badge" and e.get("text") == "語音離線" for e in w_evs)
                subs = [e for e in w_evs if e.get("type") == "subtitle" and e.get("final") is True]
                assert len(subs) == 1 and "這是第一句字幕" in subs[0]["text"]
                assert not any(e.get("type") == "error" for e in w_evs), f"Watch must never get TTS error: {w_evs}"

                m_evs = _recv_until(mon_ws, lambda e: e.get("type") == "affection_updated")
                assert any(e.get("type") == "voice_service_status" and e.get("tts") == "offline" for e in m_evs)
                m_errs = [e["message"] for e in m_evs if e.get("type") == "error"]
                assert len(m_errs) == 1
                assert "語音合成失敗" in m_errs[0]
                assert "語音服務沒有回應" in m_errs[0]
                assert "Qwen3-TTS" not in m_errs[0]

                # 2) Second watch turn skips TTS immediately (0 primary hits, subtitle arrives, no error)
                watch_ws.send_json({"type": "text", "text": "第二輪"})
                w_evs2 = _recv_until(watch_ws, lambda e: e.get("type") == "affection_updated")
                assert len(transport.blackhole_calls) == 1
                assert any(e.get("type") == "subtitle" and e.get("final") is True for e in w_evs2)
                assert not any(e.get("type") == "error" for e in w_evs2)
                _ = _recv_until(mon_ws, lambda e: e.get("type") == "affection_updated")

                # 3) Voice input via watch when ASR is black-hole (no backup) -> plain Chinese "語音服務沒有回應"
                watch_ws.send_json({"type": "audio_start", "sample_rate": 16000})
                _ = _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "listening")
                watch_ws.send_bytes(AUDIBLE_PCM_16K)
                watch_ws.send_json({"type": "audio_end"})
                w_asr_evs = _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                asr_errs = [e["message"] for e in w_asr_evs if e.get("type") == "error"]
                assert asr_errs == ["語音服務沒有回應"]
                _ = _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")

                # 4) Web-originated turn against a freshly configured offline host -> web DOES get error toast
                transport.blackhole_hosts.add("mac-off-2.local")
                assert client.post("/api/config", json={"omlx_base_url": "http://mac-off-2.local:8000/v1"}).status_code == 200
                _ = _recv_until(mon_ws, lambda e: e.get("type") == "profile_changed")
                _ = _recv_until(watch_ws, lambda e: e.get("type") == "profile_changed")
                mon_ws.send_json({"type": "text", "text": "網頁測試"})
                m_web = _recv_until(mon_ws, lambda e: e.get("type") == "affection_updated")
                web_errs = [e["message"] for e in m_web if e.get("type") == "error"]
                assert len(web_errs) == 1 and "語音合成失敗" in web_errs[0] and "語音服務沒有回應" in web_errs[0]
                _ = _recv_until(watch_ws, lambda e: e.get("type") == "affection_updated")

                # 5) Local Mac LLM unreachable -> plain Chinese "對話模型沒有回應" (no blank / no English!)
                app.state.openai_compat_engine._http_client = httpx.AsyncClient(
                    transport=_BlackholeRoutingTransport({"api.example.test"}, sleep_actual_connect=False)
                )
                mon_ws.send_json({"type": "text", "text": "模型斷線測試"})
                m_llm = _recv_until(mon_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                llm_errs = [e["message"] for e in m_llm if e.get("type") == "error"]
                assert llm_errs == ["對話模型沒有回應"]


# ---------------------------------------------------------------------------
# 6. Recovery Probe (200/401/404 vs 502/503/504), Mid-Reply Stickiness, Loop Lifecycle
# ---------------------------------------------------------------------------


def test_e9_recovery_probe_codes_mid_reply_stickiness_and_background_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recovery probe accepts 200/401/404, keeps mid-reply voice sticky, switches next turn, stops loop when idle."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    seen: list[dict[str, Any]] = []
    primary_state: dict[str, Any] = {"models_status": 200}
    primary_srv, primary_port = _make_fake_voice_server(seen, "primary", state=primary_state)
    backup_srv, backup_port = _make_fake_voice_server(seen, "backup")

    async def _run_probe_codes() -> None:
        app = create_app()
        vs = app.state.voice_service
        for ok_code in (200, 401, 404):
            primary_state["models_status"] = ok_code
            assert await vs.probe_endpoint(f"http://127.0.0.1:{primary_port}/v1") is True
        for bad_code in (502, 503, 504):
            primary_state["models_status"] = bad_code
            assert await vs.probe_endpoint(f"http://127.0.0.1:{primary_port}/v1") is False
        await vs.aclose()

    try:
        asyncio.run(_run_probe_codes())

        # Mid-reply stickiness: primary recovers while sentence 1 runs on backup -> sentence 2 stays on backup;
        # next turn switches back to primary!
        seen.clear()
        primary_state["models_status"] = 404  # 404 still counts as recovered!
        primary_state["tts_status"] = 200

        app2 = create_app()
        vs2 = app2.state.voice_service
        sse_2sent = _openai_sse_bytes(["[happy] 第一句開始說囉！", "第二句也在同一個回答裡。"])
        app2.state.openai_compat_engine._http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, content=sse_2sent, headers={"content-type": "text/event-stream"})
            )
        )
        # First mark primary offline by returning 503 on TTS, then run real recovery probe mid-reply during sentence 1!
        primary_state["tts_status"] = 503
        recovered_mid_reply = {"done": False}

        def _on_backup_tts(_rec: dict[str, Any]) -> None:
            if not recovered_mid_reply["done"]:
                recovered_mid_reply["done"] = True
                primary_state["tts_status"] = 200
                # Run the real `GET /models` recovery probe (404 -> recovered!) right while sentence 1 runs on backup
                asyncio.run(vs2.probe_offline_endpoints())

        backup_srv_state = {"on_tts": _on_backup_tts}
        backup_srv2, backup_port2 = _make_fake_voice_server(seen, "backup2", state=backup_srv_state)
        try:
            with TestClient(app2) as client:
                assert client.post(
                    "/api/config",
                    json={
                        "shared_voice_provider": "omlx",
                        "omlx_base_url": f"http://127.0.0.1:{primary_port}/v1",
                        "backup_voice_provider": "openai_audio",
                        "backup_voice_asr_base_url": f"http://127.0.0.1:{backup_port2}/v1",
                        "backup_voice_tts_base_url": f"http://127.0.0.1:{backup_port2}/v1",
                        "memory_embedding_provider": "none",
                        "memory_auto_extract": False,
                        "omlx_tts_min_chunk_chars": 6,
                    },
                ).status_code == 200
                mp = app2.state.model_mgr.create(
                    ModelProfileCreate(
                        id="e9_sticky",
                        name="Sticky",
                        llm_provider="openai_compat",
                        llm_base_url="https://api.example.test/v1",
                        llm_api_key="sk-e9",
                        llm_model="e9-chat",
                        llm_search_mode="off",
                        llm_enable_search=False,
                        voice_pipeline="shared_omlx",
                    )
                )
                assert client.post(
                    "/api/profiles",
                    json={"id": "e9_sticky_c", "name": "固定角", "model_profile_id": mp.id},
                ).status_code == 200
                assert client.post("/api/profiles/e9_sticky_c/activate").status_code == 200

                # Turn 1: S1 fails on primary (503) -> backup2 (and primary recovers mid-reply!) -> S2 stays on backup2!
                r_t1 = client.post("/api/send-text", json={"text": "第一輪"})
                assert r_t1.status_code == 200 and r_t1.json()["ok"] is True
                t1_primary = [r for r in seen if r["server"] == "primary" and r["path"].endswith("/audio/speech")]
                t1_backup = [r for r in seen if r["server"] == "backup2" and r["path"].endswith("/audio/speech")]
                assert len(t1_primary) == 1
                assert len(t1_backup) == 2  # BOTH S1 and S2 stayed on backup2!
                assert vs2.status_dict()["tts"] == "main"

                # Turn 2: Next turn switches cleanly back to primary!
                seen.clear()
                r_t2 = client.post("/api/send-text", json={"text": "第二輪"})
                assert r_t2.status_code == 200 and r_t2.json()["ok"] is True
                t2_primary = [r for r in seen if r["server"] == "primary" and r["path"].endswith("/audio/speech")]
                t2_backup = [r for r in seen if r["server"] == "backup2" and r["path"].endswith("/audio/speech")]
                assert len(t2_primary) == 2
                assert len(t2_backup) == 0
        finally:
            backup_srv2.shutdown()
            backup_srv2.server_close()

        # Background 30s probe loop lifecycle (with fast interval in test, running on real Gateway event loop)
        seen.clear()
        app3 = create_app()
        vs3 = app3.state.voice_service
        vs3._probe_interval_sec = 0.05
        transport3 = _BlackholeRoutingTransport({"mac-recover.local"}, sleep_actual_connect=False)
        vs3._external_get_http_client = lambda: httpx.AsyncClient(transport=transport3)
        sse_one = _openai_sse_bytes(["[happy] 探測測試句子。"])
        app3.state.openai_compat_engine._http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, content=sse_one, headers={"content-type": "text/event-stream"})
            )
        )

        with TestClient(app3) as client:
            assert client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "omlx",
                    "omlx_base_url": "http://mac-recover.local:8000/v1",
                    "backup_voice_provider": "openai_audio",
                    "backup_voice_tts_base_url": f"http://127.0.0.1:{backup_port}/v1",
                    "backup_voice_asr_base_url": f"http://127.0.0.1:{backup_port}/v1",
                    "memory_embedding_provider": "none",
                    "memory_auto_extract": False,
                },
            ).status_code == 200
            mp3 = app3.state.model_mgr.create(
                ModelProfileCreate(
                    id="e9_loop_m",
                    name="LoopM",
                    llm_provider="openai_compat",
                    llm_base_url="https://api.example.test/v1",
                    llm_api_key="sk-e9",
                    llm_model="e9-chat",
                    llm_search_mode="off",
                    llm_enable_search=False,
                    voice_pipeline="shared_omlx",
                )
            )
            assert client.post(
                "/api/profiles",
                json={"id": "e9_loop_c", "name": "探測角", "model_profile_id": mp3.id},
            ).status_code == 200
            assert client.post("/api/profiles/e9_loop_c/activate").status_code == 200

            with client.websocket_connect("/ws/monitor") as mon_ws:
                _ = mon_ws.receive_json()  # welcome
                # Trigger offline via real /api/send-text while monitor is connected -> starts probe loop on server loop
                assert client.post("/api/send-text", json={"text": "觸發離線"}).json()["ok"] is True
                m_down = _recv_until(mon_ws, lambda e: e.get("type") == "affection_updated")
                assert any(e.get("type") == "voice_service_status" and e.get("tts") == "backup" for e in m_down)
                assert vs3.status_dict()["tts"] == "backup"

                # Bring primary /models back with 401 -> background loop detects recovery and broadcasts main!
                transport3.models_responses["mac-recover.local"] = 401
                m_up = _recv_until(
                    mon_ws,
                    lambda e: e.get("type") == "voice_service_status" and e.get("tts") == "main",
                )
                assert any(e.get("type") == "voice_service_status" and e.get("tts") == "main" for e in m_up)
                assert vs3.status_dict()["tts"] == "main"

                # Once recovered, probe loop stops (no further /models probes!)
                models_count_after_recover = len(
                    [c for c in transport3.blackhole_calls if c["url"].endswith("/models")]
                )
                time.sleep(0.18)
                assert (
                    len([c for c in transport3.blackhole_calls if c["url"].endswith("/models")])
                    == models_count_after_recover
                )

            # When 0 clients are connected while offline, loop does NOT poll; reconnecting probes immediately!
            transport3.models_responses.clear()
            assert client.post("/api/send-text", json={"text": "無人連線離線"}).json()["ok"] is True
            assert vs3.status_dict()["tts"] == "backup"
            calls_before_idle = len([c for c in transport3.blackhole_calls if c["url"].endswith("/models")])
            time.sleep(0.18)
            assert len([c for c in transport3.blackhole_calls if c["url"].endswith("/models")]) == calls_before_idle

            transport3.models_responses["mac-recover.local"] = 200
            with client.websocket_connect("/ws/monitor") as mon_reconn:
                w_rec = mon_reconn.receive_json()
                assert w_rec["type"] == "welcome"
                # Connect triggered an immediate recovery probe -> monitor receives recovery status!
                ev_rec = mon_reconn.receive_json()
                assert ev_rec["type"] == "voice_service_status" and ev_rec["tts"] == "main"
    finally:
        primary_srv.shutdown()
        primary_srv.server_close()
        backup_srv.shutdown()
        backup_srv.server_close()


# ---------------------------------------------------------------------------
# 7. HTTP 400/401/404/500 Never Fail Over; HTTP 502/503/504 Do; `none` Never Fails Over
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [400, 401, 404, 500])
def test_e9_non_failover_http_errors_never_switch_to_backup(
    status_code: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 400/401/404/500 MUST NOT trigger backup or mark offline; watch still keeps subtitle on TTS error."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    seen: list[dict[str, Any]] = []
    primary_srv, primary_port = _make_fake_voice_server(
        seen,
        "primary",
        state={"tts_status": status_code, "asr_status": status_code},
    )
    backup_srv, backup_port = _make_fake_voice_server(seen, "backup")

    app = create_app()
    try:
        with TestClient(app) as client:
            assert client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "openai_audio",
                    "shared_voice_asr_base_url": f"http://127.0.0.1:{primary_port}/v1",
                    "shared_voice_tts_base_url": f"http://127.0.0.1:{primary_port}/v1",
                    "backup_voice_provider": "openai_audio",
                    "backup_voice_asr_base_url": f"http://127.0.0.1:{backup_port}/v1",
                    "backup_voice_tts_base_url": f"http://127.0.0.1:{backup_port}/v1",
                },
            ).status_code == 200

            with pytest.raises(httpx.HTTPStatusError) as exc_tts:
                asyncio.run(app.state.voice_service.synthesize_sentence("你好測試。"))
            assert exc_tts.value.response.status_code == status_code
            assert not is_voice_failover_error(exc_tts.value)
            assert str(status_code) in format_service_error(exc_tts.value, kind="voice")

            with pytest.raises(httpx.HTTPStatusError) as exc_asr:
                asyncio.run(app.state.voice_service.transcribe(AUDIBLE_PCM_16K))
            assert exc_asr.value.response.status_code == status_code

            # Backup was NEVER called and primary is still marked "main"
            assert [r for r in seen if r["server"] == "backup"] == []
            assert app.state.voice_service.status_dict()["tts"] == "main"
            assert app.state.voice_service.status_dict()["asr"] == "main"

            # Verify watch turn suppresses error on 401/404 TTS failure too (keeps subtitle!), while monitor gets error
            if status_code == 401:
                sse_body = _openai_sse_bytes(["[happy] 就算驗證錯也要看得到字幕！"])
                app.state.openai_compat_engine._http_client = httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda _req: httpx.Response(200, content=sse_body, headers={"content-type": "text/event-stream"})
                    )
                )
                mp = app.state.model_mgr.create(
                    ModelProfileCreate(
                        id="e9_401_m",
                        name="401M",
                        llm_provider="openai_compat",
                        llm_base_url="https://api.example.test/v1",
                        llm_api_key="sk-e9",
                        llm_model="e9-chat",
                        llm_search_mode="off",
                        llm_enable_search=False,
                        voice_pipeline="shared_omlx",
                    )
                )
                assert client.post(
                    "/api/profiles",
                    json={"id": "e9_401_c", "name": "驗證角", "model_profile_id": mp.id},
                ).status_code == 200
                assert client.post("/api/profiles/e9_401_c/activate").status_code == 200
                with client.websocket_connect("/ws/monitor") as mon_ws:
                    _ = mon_ws.receive_json()
                    with client.websocket_connect("/ws/watch") as watch_ws:
                        _ = watch_ws.receive_json()
                        _ = mon_ws.receive_json()
                        watch_ws.send_json({"type": "text", "text": "測試401"})
                        w_evs = _recv_until(watch_ws, lambda e: e.get("type") == "affection_updated")
                        assert any(e.get("type") == "subtitle" and "就算驗證錯" in e.get("text", "") for e in w_evs)
                        assert not any(e.get("type") == "error" for e in w_evs)
                        m_evs = _recv_until(mon_ws, lambda e: e.get("type") == "affection_updated")
                        assert any(e.get("type") == "error" and "401" in e.get("message", "") for e in m_evs)
    finally:
        primary_srv.shutdown()
        primary_srv.server_close()
        backup_srv.shutdown()
        backup_srv.server_close()


@pytest.mark.parametrize("status_code", [502, 503, 504])
def test_e9_gateway_errors_502_503_504_failover_and_provider_none_never_fails_over(
    status_code: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 502/503/504 trigger backup; shared_voice_provider='none' never uses backup."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    seen: list[dict[str, Any]] = []
    primary_srv, primary_port = _make_fake_voice_server(
        seen,
        "primary",
        state={"tts_status": status_code, "asr_status": status_code},
    )
    backup_srv, backup_port = _make_fake_voice_server(seen, "backup", state={"asr_text": "備援辨識成功"})

    app = create_app()
    try:
        with TestClient(app) as client:
            assert client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "openai_audio",
                    "shared_voice_asr_base_url": f"http://127.0.0.1:{primary_port}/v1",
                    "shared_voice_tts_base_url": f"http://127.0.0.1:{primary_port}/v1",
                    "backup_voice_provider": "openai_audio",
                    "backup_voice_asr_base_url": f"http://127.0.0.1:{backup_port}/v1",
                    "backup_voice_tts_base_url": f"http://127.0.0.1:{backup_port}/v1",
                },
            ).status_code == 200

            pcm = asyncio.run(app.state.voice_service.synthesize_sentence("測試備援。"))
            txt = asyncio.run(app.state.voice_service.transcribe(AUDIBLE_PCM_16K))
            assert len(pcm) > 0
            assert "備援辨識成功" in txt
            assert app.state.voice_service.status_dict()["tts"] == "backup"
            assert app.state.voice_service.status_dict()["asr"] == "backup"

            # Switching primary to "none" (text-only) MUST NOT call backup!
            seen.clear()
            assert client.post("/api/config", json={"shared_voice_provider": "none"}).status_code == 200
            assert asyncio.run(app.state.voice_service.synthesize_sentence("純文字不該用備援。")) == b""
            with pytest.raises(VoiceServiceNotConfiguredError):
                asyncio.run(app.state.voice_service.transcribe(AUDIBLE_PCM_16K))
            assert [r for r in seen if r["server"] == "backup"] == []
            assert app.state.voice_service.status_dict()["tts"] == "none"
            assert app.state.voice_service.status_dict()["asr"] == "none"
    finally:
        primary_srv.shutdown()
        primary_srv.server_close()
        backup_srv.shutdown()
        backup_srv.server_close()


# ---------------------------------------------------------------------------
# 8. Hybrid ASR Order (Primary -> Backup -> Gemini), Separate ASR/TTS, Custom Model Voice
# ---------------------------------------------------------------------------


def test_e9_hybrid_asr_order_separate_endpoints_and_custom_model_voice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hybrid ASR runs primary -> backup -> Gemini; ASR/TTS endpoints & custom model voice fail over independently."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    seen: list[dict[str, Any]] = []
    asr_ok_srv, asr_ok_port = _make_fake_voice_server(seen, "primary_asr", state={"asr_text": "主辨識成功"})
    backup_state: dict[str, Any] = {"asr_text": "備援辨識文字", "asr_status": 200}
    backup_srv, backup_port = _make_fake_voice_server(seen, "backup", state=backup_state)
    transport = _BlackholeRoutingTransport({"dead-primary.local", "dead-custom.local"}, sleep_actual_connect=False)

    app = create_app()
    app.state.voice_service._external_get_http_client = lambda: httpx.AsyncClient(transport=transport)

    hybrid_calls: list[dict[str, Any]] = []

    async def _fake_hybrid_text(user_text: str, history_messages, callbacks):
        hybrid_calls.append({"mode": "text", "text": user_text})
        await callbacks.on_subtitle("收到文字！", False, True)
        await callbacks.on_status("idle")
        return "收到文字！", "happy"

    async def _fake_hybrid_audio(pcm_bytes, history_messages, callbacks, *, prev_timestamp=None, skip_asr=False):
        hybrid_calls.append({"mode": "inline_audio", "skip_asr": skip_asr})
        await callbacks.on_user_transcript("（語音訊息）", True)
        await callbacks.on_subtitle("收到音訊！", False, True)
        await callbacks.on_status("idle")
        return "（語音訊息）", "收到音訊！", "happy"

    monkeypatch.setattr(app.state.hybrid_engine, "handle_text_turn", _fake_hybrid_text)
    monkeypatch.setattr(app.state.hybrid_engine, "handle_audio_turn", _fake_hybrid_audio)

    try:
        with TestClient(app) as client:
            assert client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "omlx",
                    "omlx_base_url": "http://dead-primary.local:8000/v1",
                    "backup_voice_provider": "openai_audio",
                    "backup_voice_asr_base_url": f"http://127.0.0.1:{backup_port}/v1",
                    "backup_voice_tts_base_url": f"http://127.0.0.1:{backup_port}/v1",
                    "memory_embedding_provider": "none",
                    "memory_auto_extract": False,
                },
            ).status_code == 200
            assert client.post(
                "/api/profiles",
                json={"id": "e9_hyb", "name": "混血角", "model_profile_id": "gemini"},
            ).status_code == 200
            assert client.post("/api/profiles/e9_hyb/activate").status_code == 200

            with client.websocket_connect("/ws/watch") as watch_ws:
                _ = watch_ws.receive_json()

                # Case A: Primary ASR offline, Backup ASR working -> Hybrid gets backup ASR text (not inline audio!)
                watch_ws.send_json({"type": "audio_start", "sample_rate": 16000})
                _ = _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "listening")
                watch_ws.send_bytes(AUDIBLE_PCM_16K)
                watch_ws.send_json({"type": "audio_end"})
                _ = _recv_until(watch_ws, lambda e: e.get("type") == "affection_updated")
                assert len(hybrid_calls) == 1 and hybrid_calls[0]["mode"] == "text"
                assert "備援辨識文字" in hybrid_calls[0]["text"]

                # Case B: Backup ASR also fails (503) -> falls back to Gemini inline audio with skip_asr=True!
                backup_state["asr_status"] = 503
                watch_ws.send_json({"type": "audio_start", "sample_rate": 16000})
                _ = _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "listening")
                watch_ws.send_bytes(AUDIBLE_PCM_16K)
                watch_ws.send_json({"type": "audio_end"})
                _ = _recv_until(watch_ws, lambda e: e.get("type") == "affection_updated")
                assert len(hybrid_calls) == 2
                assert hybrid_calls[1] == {"mode": "inline_audio", "skip_asr": True}

            # Separate ASR/TTS endpoints (vllm_omni): TTS dead, ASR healthy -> status asr="main", tts="backup"
            backup_state["asr_status"] = 200
            assert client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "vllm_omni",
                    "shared_voice_asr_base_url": f"http://127.0.0.1:{asr_ok_port}/v1",
                    "shared_voice_tts_base_url": "http://dead-primary.local:8091/v1",
                },
            ).status_code == 200
            assert "主辨識成功" in asyncio.run(app.state.voice_service.transcribe(AUDIBLE_PCM_16K))
            assert len(asyncio.run(app.state.voice_service.synthesize_sentence("測試分開位址。"))) > 0
            st_sep = app.state.voice_service.status_dict()
            assert st_sep["asr"] == "main"
            assert st_sep["tts"] == "backup"

            # Per-model custom voice service fails over to backup independently
            mp_custom = app.state.model_mgr.create(
                ModelProfileCreate(
                    id="e9_custom_v",
                    name="Custom Voice",
                    llm_provider="openai_compat",
                    llm_base_url="https://api.example.test/v1",
                    llm_api_key="sk-e9",
                    llm_model="e9-chat",
                    voice_pipeline="custom_omlx",
                    voice_base_url="http://dead-custom.local:8000/v1",
                )
            )
            assert client.post(
                "/api/profiles",
                json={"id": "e9_custom_char", "name": "自訂語音角", "model_profile_id": mp_custom.id},
            ).status_code == 200
            custom_prof = app.state.profile_mgr.get("e9_custom_char")
            assert len(asyncio.run(app.state.voice_service.synthesize_sentence("自訂備援。", profile=custom_prof))) > 0
            assert app.state.voice_service.status_dict(custom_prof)["tts"] == "backup"
            assert app.state.voice_service.is_endpoint_offline("tts", "http://dead-custom.local:8000/v1")
    finally:
        asr_ok_srv.shutdown()
        asr_ok_srv.server_close()
        backup_srv.shutdown()
        backup_srv.server_close()


# ---------------------------------------------------------------------------
# 9. Test Endpoints Never Fail Over + Support `?target=backup`
# ---------------------------------------------------------------------------


def test_e9_test_endpoints_never_failover_and_support_backup_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Audition and /api/test-voice-service NEVER fail over to backup; `?target=backup` tests backup directly."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    seen: list[dict[str, Any]] = []
    backup_srv, backup_port = _make_fake_voice_server(seen, "backup", state={"asr_text": "你好，語音測試正常。"})
    transport = _BlackholeRoutingTransport({"dead-primary.local"}, sleep_actual_connect=False)

    app = create_app()
    app.state.voice_service._external_get_http_client = lambda: httpx.AsyncClient(transport=transport)

    try:
        with TestClient(app) as client:
            assert client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "omlx",
                    "omlx_base_url": "http://dead-primary.local:8000/v1",
                    "backup_voice_provider": "openai_audio",
                    "backup_voice_asr_base_url": f"http://127.0.0.1:{backup_port}/v1",
                    "backup_voice_tts_base_url": f"http://127.0.0.1:{backup_port}/v1",
                    "backup_voice_tts_model": "tts-1",
                    "backup_voice_tts_voice": "zf_001",
                },
            ).status_code == 200
            assert client.post(
                "/api/voice-profiles",
                json={
                    "id": "vp_test_only",
                    "name": "試聽聲線",
                    "openai_voice": "primary_only_voice",
                    "backup_voices": {"zh": "zf_007"},
                },
            ).status_code == 200

            # Even after runtime marks primary offline, test endpoints MUST still hit primary (NEVER backup)!
            assert len(asyncio.run(app.state.voice_service.synthesize_sentence("暖身離線。"))) > 0
            assert app.state.voice_service.status_dict()["tts"] == "backup"
            seen.clear()

            # 1) POST /api/test-voice-service (default target=primary) -> fails cleanly, 0 backup calls
            r_prim = client.post("/api/test-voice-service")
            assert r_prim.status_code == 200
            d_prim = r_prim.json()
            assert d_prim["ok"] is False and d_prim["stage"] == "tts"
            assert "語音服務沒有回應" in d_prim["error"]
            assert seen == []

            # 2) POST /api/voice-profiles/{vp_id}/test -> 502 with plain Chinese error, 0 backup calls
            r_aud = client.post("/api/voice-profiles/vp_test_only/test", json={"lang": "zh"})
            assert r_aud.status_code == 502
            assert "語音服務沒有回應" in r_aud.json()["detail"]
            assert seen == []

            # 3) POST /api/test-voice-service?target=backup -> tests backup directly (and uses backup voice!)
            r_bk = client.post("/api/test-voice-service?target=backup")
            assert r_bk.status_code == 200
            d_bk = r_bk.json()
            assert d_bk["ok"] is True and d_bk["provider"] == "openai_audio"
            bk_tts = [r for r in seen if r["server"] == "backup" and r["path"].endswith("/audio/speech")]
            assert len(bk_tts) == 1
            assert bk_tts[0]["body"]["voice"] == "zf_001"  # active profile has no backup_voices -> backup default!

            # 4) POST /api/voice-profiles/vp_test_only/test with target="backup" -> uses backup_voices["zh"]="zf_007"
            seen.clear()
            r_aud_bk = client.post(
                "/api/voice-profiles/vp_test_only/test",
                json={"lang": "zh", "target": "backup"},
            )
            assert r_aud_bk.status_code == 200
            assert r_aud_bk.content[:4] == b"RIFF"
            assert seen[0]["body"]["voice"] == "zf_007"

            # 5) Preview unsaved backup settings via POST /api/test-voice-service?target=backup
            seen.clear()
            r_bk_prev = client.post(
                "/api/test-voice-service?target=backup",
                json={"backup_voice_provider": "none"},
            )
            assert r_bk_prev.status_code == 200
            assert r_bk_prev.json()["ok"] is False and r_bk_prev.json()["unconfigured"] is True
            assert seen == []
    finally:
        backup_srv.shutdown()
        backup_srv.server_close()


# ---------------------------------------------------------------------------
# 10. Regression Baseline: Healthy Primary + No Backup Sends Identical Requests
# ---------------------------------------------------------------------------


def test_e9_healthy_primary_without_backup_sends_identical_requests_and_zero_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When backup is 'none' and primary is healthy, outgoing ASR/TTS requests are unchanged and 0 /models probes run."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    seen: list[dict[str, Any]] = []
    primary_srv, primary_port = _make_fake_voice_server(seen, "primary", state={"asr_text": "基準測試"})

    app = create_app()
    try:
        with TestClient(app) as client:
            assert client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "omlx",
                    "omlx_base_url": f"http://127.0.0.1:{primary_port}/v1",
                    "omlx_api_key": "mac-test-key",
                    "backup_voice_provider": "none",
                },
            ).status_code == 200

            with client.websocket_connect("/ws/monitor") as mon_ws:
                w = mon_ws.receive_json()
                assert w["voice_service_status"] == {
                    "asr": "main",
                    "tts": "main",
                    "backup_configured": False,
                    "backup_provider": "none",
                }
                with client.websocket_connect("/ws/watch") as watch_ws:
                    _ = watch_ws.receive_json()

                    # Connecting healthy clients MUST NOT trigger any GET /models probe!
                    time.sleep(0.05)
                    assert [r for r in seen if r["method"] == "GET"] == []

                    txt = asyncio.run(app.state.voice_service.transcribe(AUDIBLE_PCM_16K))
                    pcm = asyncio.run(app.state.voice_service.synthesize_sentence("你好，基準比對。"))
                    assert "基準測試" in txt
                    assert len(pcm) > 0

            assert len(seen) == 2
            assert seen[0]["method"] == "POST" and seen[0]["path"] == "/v1/audio/transcriptions"
            assert seen[0]["auth"] == "Bearer mac-test-key"
            assert seen[1]["method"] == "POST" and seen[1]["path"] == "/v1/audio/speech"
            assert seen[1]["auth"] == "Bearer mac-test-key"
            assert seen[1]["body"]["response_format"] == "wav"
            assert seen[1]["body"]["input"]
    finally:
        primary_srv.shutdown()
        primary_srv.server_close()


# ---------------------------------------------------------------------------
# 11. MuseBridge Watch Suppression, Non-OpenAI Backup Provider, and Double-Offline
# ---------------------------------------------------------------------------


def test_e9_muse_watch_suppression_vllm_omni_backup_and_double_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MuseBridge suppresses watch TTS errors & drops Qwen3-TTS text; vllm_omni works as backup; double-offline emits only 語音離線."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    seen: list[dict[str, Any]] = []
    backup_srv, backup_port = _make_fake_voice_server(seen, "vllm_backup")
    transport = _BlackholeRoutingTransport({"dead-primary.local", "dead-backup.local"}, sleep_actual_connect=False)

    app = create_app()
    app.state.voice_service._external_get_http_client = lambda: httpx.AsyncClient(transport=transport)

    async def _fake_muse_stream(outbound_text: str, *, session_id="", wearable_hint=True, on_delta=None):
        if on_delta is not None:
            await on_delta("繆思測試回覆！")
        return "繆思測試回覆！"

    monkeypatch.setattr(app.state.muse_client, "stream_chat_turn", _fake_muse_stream)

    try:
        with TestClient(app) as client:
            # 1) vllm_omni works as a backup provider too (C-8 providers all supported)
            assert client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "omlx",
                    "omlx_base_url": "http://dead-primary.local:8000/v1",
                    "backup_voice_provider": "vllm_omni",
                    "backup_voice_asr_base_url": f"http://127.0.0.1:{backup_port}/v1",
                    "backup_voice_tts_base_url": f"http://127.0.0.1:{backup_port}/v1",
                    "backup_voice_tts_design_model": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
                    "memory_embedding_provider": "none",
                    "memory_auto_extract": False,
                },
            ).status_code == 200
            pcm = asyncio.run(app.state.voice_service.synthesize_sentence("備援顯卡測試。"))
            assert len(pcm) > 0
            assert seen[-1]["server"] == "vllm_backup"
            assert seen[-1]["body"]["task_type"] == "VoiceDesign"

            # 2) Double-offline (primary AND backup both black-hole) + MuseBridge via /ws/watch:
            # Watch gets ONLY "語音離線" (never flashes "備用語音"), receives subtitle, and ZERO error frames!
        app2 = create_app()
        app2.state.voice_service._external_get_http_client = lambda: httpx.AsyncClient(transport=transport)
        monkeypatch.setattr(app2.state.muse_client, "stream_chat_turn", _fake_muse_stream)
        with TestClient(app2) as client2:
            assert client2.post(
                "/api/config",
                json={
                    "shared_voice_provider": "omlx",
                    "omlx_base_url": "http://dead-primary.local:8000/v1",
                    "backup_voice_provider": "openai_audio",
                    "backup_voice_asr_base_url": "http://dead-backup.local:18766/v1",
                    "backup_voice_tts_base_url": "http://dead-backup.local:18766/v1",
                    "memory_embedding_provider": "none",
                    "memory_auto_extract": False,
                },
            ).status_code == 200
            mp_muse = app2.state.model_mgr.create(
                ModelProfileCreate(
                    id="e9_muse_mp",
                    name="Muse E9",
                    llm_provider="muse_bridge",
                    voice_pipeline="shared_omlx",
                )
            )
            assert client2.post(
                "/api/profiles",
                json={"id": "e9_muse_char", "name": "繆思角", "model_profile_id": mp_muse.id},
            ).status_code == 200
            assert client2.post("/api/profiles/e9_muse_char/activate").status_code == 200

            with client2.websocket_connect("/ws/monitor") as mon_ws:
                _ = mon_ws.receive_json()
                with client2.websocket_connect("/ws/watch") as watch_ws:
                    _ = watch_ws.receive_json()
                    _ = mon_ws.receive_json()

                    # nothing is counted for a character on Muse (C-25), so the end of the turn is "idle"
                    turn_over = lambda e: e.get("type") == "status" and e.get("state") == "idle"

                    watch_ws.send_json({"type": "text", "text": "你好繆思"})
                    w_evs = _recv_until(watch_ws, turn_over)
                    badges = [e["text"] for e in w_evs if e.get("type") == "telemetry_badge"]
                    assert badges == ["語音離線"]
                    assert any(e.get("type") == "subtitle" and "繆思測試回覆" in e.get("text", "") for e in w_evs)
                    assert not any(e.get("type") == "error" for e in w_evs)

                    m_evs = _recv_until(mon_ws, turn_over)
                    m_errs = [e["message"] for e in m_evs if e.get("type") == "error"]
                    assert len(m_errs) == 1
                    assert "語音合成失敗" in m_errs[0] and "語音服務沒有回應" in m_errs[0]
                    assert "Qwen3-TTS" not in m_errs[0]
                    vss = [e for e in m_evs if e.get("type") == "voice_service_status"]
                    assert any(v.get("tts") == "offline" for v in vss)
                    assert not any(v.get("tts") == "backup" for v in vss)
    finally:
        backup_srv.shutdown()
        backup_srv.server_close()


# ---------------------------------------------------------------------------
# 12. Added in the review: the backup can be away too, mistakes in the settings, and a watch that was not connected
# ---------------------------------------------------------------------------


def _app_with_services_away(**config: str):
    transport = _BlackholeRoutingTransport({"main.local", "backup.local"})
    app = create_app()
    app.state.voice_service._external_get_http_client = lambda: httpx.AsyncClient(transport=transport)
    voice = {"shared_voice_provider": "omlx", "omlx_base_url": "http://main.local/v1", **config}
    app.state.config_mgr.settings = app.state.config_mgr.settings.model_copy(update=voice)
    return app, app.state.voice_service, transport


def test_e9_neither_service_is_waited_for_twice() -> None:
    _, vs, transport = _app_with_services_away(
        backup_voice_provider="openai_audio",
        backup_voice_asr_base_url="http://backup.local/v1",
        backup_voice_tts_base_url="http://backup.local/v1",
    )
    waited = transport.blackhole_calls

    async def run() -> None:
        with voice_turn_scope():
            with pytest.raises(VoiceServiceUnreachableError):
                await vs.synthesize_sentence("第一句。")
            assert [await vs.synthesize_sentence(t) for t in ("第二句。", "第三句。")] == [b"", b""]
        with voice_turn_scope():
            assert await vs.synthesize_sentence("下一次回答。") == b""
        assert [call["url"] for call in waited] == ["http://main.local/v1/audio/speech", "http://backup.local/v1/audio/speech"]

        for _ in range(2):  # what was said cannot be left out, but nobody has to wait for the message
            with pytest.raises(VoiceServiceUnreachableError, match="語音服務沒有回應"):
                await vs.transcribe(AUDIBLE_PCM_16K)
        assert len(waited) == 4
        assert (vs.status_dict()["asr"], vs.status_dict()["tts"]) == ("offline", "offline")

        # as soon as the main service answers, the backup no longer matters and is not asked again
        transport.models_responses["main.local"] = 200
        await vs.probe_offline_endpoints()
        assert (vs.status_dict()["asr"], vs.status_dict()["tts"]) == ("main", "main")
        waited.clear()
        await vs.probe_offline_endpoints()
        assert waited == []

    asyncio.run(run())


def test_e9_mistakes_in_the_settings_do_not_look_like_a_service_that_is_away() -> None:
    line_break_in_key = httpx.LocalProtocolError("Illegal header value b'Bearer a\\nb'")
    assert not is_voice_failover_error(line_break_in_key)
    assert is_voice_failover_error(httpx.RemoteProtocolError("Server disconnected without sending a response."))
    for exc in (line_break_in_key, httpx.UnsupportedProtocol("no http://"), UnicodeEncodeError("ascii", "金鑰", 0, 2, "ordinal not in range")):
        assert format_service_error(exc) == "語音服務的網址或金鑰格式錯誤"


def test_e9_a_watch_that_was_away_is_told_once_when_it_connects() -> None:
    app, vs, _ = _app_with_services_away()
    with pytest.raises(VoiceServiceUnreachableError):
        asyncio.run(vs.transcribe(AUDIBLE_PCM_16K))  # noticed while no watch was connected

    badges = []
    with TestClient(app) as client:
        for _ in range(2):
            with client.websocket_connect("/ws/watch") as watch:
                time.sleep(0.2)
                watch.send_json({"type": "pet"})
                events = _recv_until(watch, lambda e: e.get("type") == "emotion")
                badges.append([e["text"] for e in events if e["type"] == "telemetry_badge"])
    assert badges == [["語音離線"], []]


def test_e9_a_backup_on_another_mac_has_one_address_and_the_usual_models() -> None:
    """oMLX has one address. The page does not show what another kind of service left behind, so it must not be used."""
    from app.config import GatewaySettings
    from app.voice_service import VoiceService

    settings = GatewaySettings(
        backup_voice_provider="omlx",
        backup_voice_asr_base_url="http://other-mac.test:8000/v1",
        backup_voice_tts_base_url="http://old-server.test:18766/v1",
        backup_voice_tts_api_key="key-of-the-old-server",
    )
    svc = VoiceService(lambda: settings)
    cfg = svc.resolve_backup_config()
    assert svc._resolve_endpoint_info(cfg, "asr")[0] == svc._resolve_endpoint_info(cfg, "tts")[0] == "http://other-mac.test:8000/v1"
    assert "key-of-the-old-server" not in str(svc._resolve_endpoint_info(cfg, "tts"))
    assert (cfg.asr_model, cfg.tts_base_model) == (settings.omlx_stt_model, settings.omlx_tts_base_model)

    settings.backup_voice_asr_model = "another-model"
    assert svc.resolve_backup_config().asr_model == "another-model"


def _status_after(monitor, change) -> tuple[str, str] | None:
    """What the open page hears about listening and speaking after a change. The pong marks the end."""
    change()
    monitor.send_json({"type": "ping"})
    told = [e for e in _recv_until(monitor, lambda e: e.get("type") == "pong") if e.get("type") == "voice_service_status"]
    return (told[-1]["asr"], told[-1]["tts"]) if told else None


def test_c74_an_open_page_hears_that_speech_was_set_up() -> None:
    """The first time, too: it said “not set up” until the page was loaded again."""
    with TestClient(create_app()) as client:
        assert client.post("/api/config", json={"shared_voice_provider": "none"}).status_code == 200
        with client.websocket_connect("/ws/monitor") as monitor:
            first = monitor.receive_json()["voice_service_status"]
            assert (first["asr"], first["tts"]) == ("none", "none")
            service = {
                "shared_voice_provider": "openai_audio",
                "shared_voice_asr_base_url": "http://voice.local/v1",
                "shared_voice_asr_model": "ears",
                "shared_voice_tts_base_url": "http://voice.local/v1",
                "shared_voice_tts_model": "tts-1",
            }
            assert _status_after(monitor, lambda: client.post("/api/config", json=service)) == ("main", "main")
            assert _status_after(monitor, lambda: client.post("/api/config", json={"timezone": "Asia/Tokyo"})) is None  # nothing new
            assert _status_after(monitor, lambda: client.post("/api/config", json={"shared_voice_provider": "none"})) == ("none", "none")


def test_c74_an_open_page_hears_that_this_character_has_speech_of_its_own() -> None:
    app = create_app()
    own = ModelProfileCreate(id="own_voice", name="Own", llm_provider="openai_compat", llm_model="m", voice_pipeline="openai_audio", voice_base_url="http://voice.local/v1", voice_tts_base_url="http://voice.local/v1", voice_tts_model="tts-1")
    with TestClient(app) as client:
        assert client.post("/api/config", json={"shared_voice_provider": "none"}).status_code == 200
        app.state.model_mgr.create(own)
        assert client.post("/api/profiles", json={"id": "speaks", "name": "會說話", "model_profile_id": "own_voice"}).status_code == 200
        app.state.voice_service._last_emitted_status = None  # as after a start of the Gateway
        with client.websocket_connect("/ws/monitor") as monitor:
            assert monitor.receive_json()["voice_service_status"]["tts"] == "none"
            assert _status_after(monitor, lambda: client.post("/api/profiles/speaks/activate")) == ("main", "main")


@pytest.mark.parametrize("fails, backup, silent, why", [
    (500, False, [1], "語音服務發生內部錯誤（500）"),
    (500, False, [0, 2], "語音服務發生內部錯誤（500）"),
    (503, False, [1, 2], "語音服務暫時無法使用（503）"),  # it is given up after the first one
    (503, True, [], ""),  # the other one says it, and there is nothing to tell
])  # fmt: skip
def test_e9_a_sentence_without_sound_is_shown_on_the_watch_and_told_once(fails: int, backup: bool, silent: list[int], why: str) -> None:
    said = ["這是第一句要說的話。", "這是第二句要說的話。", "這是第三句要說的話。"]
    state: dict[str, Any] = {}
    main, port = _make_fake_voice_server(seen := [], "主要", state=state)
    other, port_2 = _make_fake_voice_server(seen_2 := [], "備用")
    bad = [said[n] for n in silent] or said[1:]
    state["on_tts"] = lambda rec: state.update(tts_status=fails if any(s[2:5] in rec["body"]["input"] for s in bad) else 200)
    app = create_app()
    app.state.openai_compat_engine._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=_openai_sse_bytes(["[happy]", *said]), headers={"content-type": "text/event-stream"}))
    )
    try:
        with TestClient(app) as client:
            voice = {"shared_voice_provider": "openai_audio", "shared_voice_tts_base_url": f"http://127.0.0.1:{port}/v1", "backup_voice_tts_base_url": f"http://127.0.0.1:{port_2}/v1"}
            client.post("/api/config", json={**voice, "backup_voice_provider": "openai_audio" if backup else "none", "memory_embedding_provider": "none", "memory_auto_extract": False})
            made = client.post("/api/model-profiles", json={"name": "m", "llm_provider": "openai_compat", "llm_base_url": "http://127.0.0.1:9/v1", "llm_model": "m", "llm_api_key": "test"}).json()
            client.post("/api/profiles/qianwen", json={"model_profile_id": made["model_profile"]["id"], "language_mode": "zh"})
            with client.websocket_connect("/ws/monitor") as page, client.websocket_connect("/ws/watch") as watch:
                watch.send_json({"type": "text", "text": "嗨"})
                got = _recv_until(watch, over := lambda e: e.get("type") == "status" and e.get("state") == "idle")
                cues = [e["text"] for e in got if e.get("type") == "audio_cue"]
                assert all(any(s in cue for cue in cues) for s in said)
                assert len(cues) == (2 if 0 in silent else 3) and not any(e.get("type") == "error" for e in got)
                told = [e["message"] for e in _recv_until(page, over) if e.get("type") == "error"]
                assert len(told) == bool(why) and all(m.startswith("部分內容沒有播放語音：" + why) for m in told)
        assert len([r for r in seen_2 if r["path"].endswith("/audio/speech")]) == (2 if backup else 0)
        assert len([r for r in seen if r["path"].endswith("/audio/speech")]) == (3 if fails == 500 else 2)
    finally:
        main.shutdown()
        other.shutdown()
