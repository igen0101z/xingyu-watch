from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.engines.base import EngineCallbacks
from app.engines.reply_pipeline import ReplyPipeline
from app.languages import Speech
from app.main import create_app


def _recv_until(ws, stop_pred, *, max_events: int = 30) -> list[dict[str, Any]]:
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


# ==============================================================================
# C-11 Step 5 (backend): No voice service configured -> text-only without errors
# ==============================================================================


def test_c11_text_only_mode_when_shared_voice_is_none_or_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C-11 Step 5: When no voice service is configured (`none` or blank URL), text turns succeed cleanly with zero TTS errors."""
    app = create_app()
    http_calls: list[str] = []

    class _FailIfCalledClient:
        async def post(self, url, *args, **kwargs):
            http_calls.append(str(url))
            raise AssertionError(f"Must not attempt HTTP voice call in text-only mode: {url}")

    monkeypatch.setattr(app.state.voice_service, "_get_http_client", lambda: _FailIfCalledClient())

    async def _fake_text_turn_via_real_pipeline(user_text: str, history_messages, callbacks: EngineCallbacks):
        await callbacks.on_status("thinking")
        prof = app.state.profile_mgr.active_profile
        async with ReplyPipeline(
            callbacks=callbacks,
            synthesize_sentence=app.state.voice_service.synthesize_sentence,
            profile=prof,
            speech=Speech(prof.language_mode, prof.language_mode),
            to_display=lambda text, so_far: text,
            engine_label="TestLLM",
        ) as pipe:
            await pipe.feed("[happy] 沒裝語音也能正常文字聊天喔！")
            res = await pipe.finish()
            return res.full_text, res.final_emotion

    monkeypatch.setattr(app.state.omlx_engine, "handle_text_turn", _fake_text_turn_via_real_pipeline)

    with TestClient(app) as client:
        assert client.post("/api/config", json={"memory_embedding_provider": "none", "memory_auto_extract": False}).status_code == 200
        assert client.post("/api/profiles", json={"id": "c11_char", "name": "文字角", "model_profile_id": "qwen"}).status_code == 200
        assert client.post("/api/profiles/c11_char/activate").status_code == 200

        # 1) Explicit `shared_voice_provider="none"`
        r_cfg = client.post("/api/config", json={"shared_voice_provider": "none"})
        assert r_cfg.status_code == 200
        assert r_cfg.json()["shared_voice_provider"] == "none"
        assert r_cfg.json()["voice_service_configured"] is False

        # Round-trip test & voice test return clear unconfigured responses without touching network
        r_probe = client.post("/api/test-voice-service")
        assert r_probe.status_code == 200
        assert r_probe.json()["ok"] is False and r_probe.json()["unconfigured"] is True

        vp_id = client.get("/api/profiles").json()["profiles"][0]["voice_profile_id"]
        r_vtest = client.post(f"/api/voice-profiles/{vp_id}/test", json={"lang": "zh"})
        assert r_vtest.status_code == 400 and "尚未設定語音服務" in r_vtest.json()["detail"]

        r_imp = client.get("/api/voice-service/switch-impact?target_provider=none")
        assert r_imp.status_code == 200 and r_imp.json()["will_affect"] is False

        # Full WS watch + monitor text turn: delivers text & watch fallback subtitle with ZERO error events!
        with client.websocket_connect("/ws/monitor") as mon_ws:
            assert mon_ws.receive_json()["type"] == "welcome"
            with client.websocket_connect("/ws/watch") as watch_ws:
                assert watch_ws.receive_json()["type"] == "welcome"
                assert mon_ws.receive_json()["type"] == "watch_status"

                watch_ws.send_json({"type": "text", "text": "早安"})
                w_evs = _recv_until(watch_ws, lambda e: e.get("type") == "affection_updated")
                m_evs = _recv_until(mon_ws, lambda e: e.get("type") == "affection_updated")

                assert not any(e.get("type") == "error" for e in w_evs), f"Unexpected watch error: {w_evs}"
                assert not any(e.get("type") == "error" for e in m_evs), f"Unexpected monitor error: {m_evs}"
                assert not any(e.get("type") == "audio_start" for e in w_evs)
                # Watch receives fallback text subtitle and returns cleanly to idle
                assert any(e.get("type") == "subtitle" and "文字聊天" in e.get("text", "") for e in w_evs)
                assert any(e.get("type") == "status" and e.get("state") == "idle" for e in w_evs)
                assert http_calls == []

                # Voice input when ASR is not configured -> clean notice + idle (no crash, no HTTP call)
                watch_ws.send_json({"type": "audio_start", "sample_rate": 16000})
                _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "listening")
                watch_ws.send_bytes(b"\x00\x08" * 8000)
                watch_ws.send_json({"type": "audio_end"})
                w_aud = _recv_until(watch_ws, lambda e: e.get("type") == "status" and e.get("state") == "idle")
                assert any(e.get("type") == "error" and "尚未設定語音服務" in e.get("message", "") for e in w_aud)
                assert http_calls == []

        # 2) Blank URLs under `omlx`, `vllm_omni`, and `openai_audio` (no key) ALSO behave as text-only
        for patch in (
            {"shared_voice_provider": "omlx", "omlx_base_url": ""},
            {"shared_voice_provider": "vllm_omni", "shared_voice_asr_base_url": "", "shared_voice_tts_base_url": ""},
            {
                "shared_voice_provider": "openai_audio",
                "shared_voice_asr_base_url": "",
                "shared_voice_tts_base_url": "",
                "shared_voice_asr_api_key": "",
                "shared_voice_tts_api_key": "",
            },
        ):
            r = client.post("/api/config", json=patch)
            assert r.status_code == 200 and r.json()["voice_service_configured"] is False
            r_st = client.post("/api/send-text", json={"text": "純文字檢查"})
            assert r_st.status_code == 200 and r_st.json()["ok"] is True
            assert "文字聊天" in r_st.json()["reply"]
            assert http_calls == []


# ==============================================================================
# C-11 Step 2: End-to-end Gateway (`openai_audio`) <-> `voice-cpu` ASGI integration
# ==============================================================================


def _load_voice_cpu_test_app():
    """Import `voice-cpu` FastAPI app + fake backend cleanly without polluting Gateway's `app` package."""
    repo_root = Path(__file__).resolve().parents[2]
    vc_root = repo_root / "voice-cpu"
    assert (vc_root / "app" / "main.py").is_file()

    # Load voice-cpu modules under an isolated namespace `voice_cpu_pkg` so they never collide with gateway's `app`
    pkg_name = "_voice_cpu_isolated"
    for mod_suffix in ("__init__", "config", "catalog", "engines", "main"):
        full = f"{pkg_name}.{mod_suffix}" if mod_suffix != "__init__" else pkg_name
        if full in sys.modules:
            del sys.modules[full]

    def _load(rel: str, name: str, *, is_pkg: bool = False):
        spec = importlib.util.spec_from_file_location(
            name,
            vc_root / rel,
            submodule_search_locations=[str(vc_root / "app")] if is_pkg else None,
        )
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod

    _load("app/__init__.py", pkg_name, is_pkg=True)
    cfg_mod = _load("app/config.py", f"{pkg_name}.config")
    _load("app/catalog.py", f"{pkg_name}.catalog")
    eng_mod = _load("app/engines.py", f"{pkg_name}.engines")
    main_mod = _load("app/main.py", f"{pkg_name}.main")

    # Build lightweight fake backend (zero models downloaded)
    import numpy as np

    class _InProcessBackend:
        def __init__(self) -> None:
            self.tts_requests: list[dict[str, Any]] = []
            self.asr_requests: list[int] = []
            self.zh_voices = ["zf_001", "zf_002"]
            self.ja_voices = ["jf_alpha", "jf_nezumi"]

        def health_info(self) -> dict[str, Any]:
            return {"ok": True, "service": "watchbot-voice-cpu", "installed": {"asr": True, "zh": True, "ja": True}}

        def list_models(self) -> list[dict[str, Any]]:
            return [{"id": "tts-1", "object": "model"}, {"id": "sensevoice-small-int8", "object": "model"}]

        def list_voices(self) -> dict[str, Any]:
            return {"default_voices": {"zh": "zf_001", "ja": "jf_alpha"}, "voices": []}

        def synthesize(self, text: str, *, voice: str = "", speed: float = 1.0, response_format: str = "wav", language_hint: str = ""):
            target = eng_mod.detect_target_language(text, voice=voice, language_hint=language_hint)
            avail = self.zh_voices if target == "zh" else self.ja_voices
            default_v = "zf_001" if target == "zh" else "jf_alpha"
            resolved = eng_mod.resolve_voice_for_model(voice, avail, target_lang=target, default_voice=default_v)
            self.tts_requests.append({"text": text, "requested_voice": voice, "resolved_voice": resolved, "lang": target})
            wav = eng_mod.pcm_float_to_wav_bytes(np.full(2400, 0.12, dtype=np.float32), sample_rate=24000)
            return eng_mod.SynthesisResult(
                audio_bytes=wav,
                sample_rate=24000,
                voice=resolved,
                model="kokoro-v1.1-zh" if target == "zh" else "kokoro-v1.0",
                language=target,
                media_type="audio/wav",
            )

        def transcribe(self, audio_bytes: bytes, *, filename: str = "audio.wav", language: str = ""):
            self.asr_requests.append(len(audio_bytes))
            return eng_mod.TranscriptionResult(text="你好，語音測試正常。", language="zh", duration_sec=0.1)

    backend = _InProcessBackend()
    vc_app = main_mod.create_app(settings=cfg_mod.VoiceCpuSettings(), backend=backend)
    return vc_app, backend


def test_c11_gateway_openai_audio_connects_to_voice_cpu_end_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """C-11 Step 2: Gateway connects to `voice-cpu` via standard `openai_audio` for zh/ja TTS, ASR, and round-trip test."""
    vc_app, vc_backend = _load_voice_cpu_test_app()
    gw_app = create_app()

    # Wire Gateway's VoiceService HTTP client directly to voice-cpu ASGI app (no sockets, no downloads)
    asgi_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=vc_app), base_url="http://voice-cpu.local")
    monkeypatch.setattr(gw_app.state.voice_service, "_get_http_client", lambda: asgi_client)

    try:
        with TestClient(gw_app) as client:
            r_cfg = client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "openai_audio",
                    "shared_voice_asr_base_url": "http://voice-cpu.local/v1",
                    "shared_voice_tts_base_url": "http://voice-cpu.local/v1",
                    "shared_voice_asr_model": "sensevoice-small-int8",
                    "shared_voice_tts_model": "tts-1",
                    "shared_voice_tts_voice": "",
                },
            )
            assert r_cfg.status_code == 200 and r_cfg.json()["voice_service_configured"] is True

            # Character A: explicit per-character Chinese & Japanese Kokoro voices
            r_va = client.post(
                "/api/voice-profiles",
                json={"id": "vc_custom", "name": "自訂聲線", "openai_voice": "zf_002", "openai_voice_ja": "jf_nezumi"},
            )
            assert r_va.status_code == 200
            r_pa = client.post(
                "/api/profiles",
                json={"id": "char_custom", "name": "角甲", "model_profile_id": "qwen", "voice_profile_id": "vc_custom"},
            )
            assert r_pa.status_code == 200

            # Character B: blank openai_voice / openai_voice_ja -> voice-cpu defaults to zf_001 / jf_alpha
            r_vb = client.post("/api/voice-profiles", json={"id": "vc_default", "name": "預設聲線"})
            assert r_vb.status_code == 200
            r_pb = client.post(
                "/api/profiles",
                json={"id": "char_default", "name": "角乙", "model_profile_id": "qwen", "voice_profile_id": "vc_default"},
            )
            assert r_pb.status_code == 200

            # 1) Round-trip probe (/api/test-voice-service) succeeds against real voice-cpu FastAPI app!
            r_rt = client.post("/api/test-voice-service")
            assert r_rt.status_code == 200
            rt_data = r_rt.json()
            assert rt_data["ok"] is True
            assert rt_data["tts"]["ok"] is True and rt_data["asr"]["ok"] is True
            assert "測試正常" in rt_data["transcript"]

            # 2) Character A zh & ja -> voice-cpu receives zf_002 and jf_nezumi
            vc_backend.tts_requests.clear()
            r_a_zh = client.post(
                "/api/voice-profiles/vc_custom/test",
                json={"profile_id": "char_custom", "lang": "zh", "text": "早安！"},
            )
            assert r_a_zh.status_code == 200 and r_a_zh.content[:4] == b"RIFF"
            r_a_ja = client.post(
                "/api/voice-profiles/vc_custom/test",
                json={"profile_id": "char_custom", "lang": "ja", "text": "おはようございます！"},
            )
            assert r_a_ja.status_code == 200 and r_a_ja.content[:4] == b"RIFF"
            assert [req["resolved_voice"] for req in vc_backend.tts_requests] == ["zf_002", "jf_nezumi"]

            # 3) Character B blank voices -> voice-cpu defaults to zf_001 (zh) and jf_alpha (ja)
            vc_backend.tts_requests.clear()
            r_b_zh = client.post(
                "/api/voice-profiles/vc_default/test",
                json={"profile_id": "char_default", "lang": "zh", "text": "你好呀！"},
            )
            assert r_b_zh.status_code == 200 and r_b_zh.content[:4] == b"RIFF"
            r_b_ja = client.post(
                "/api/voice-profiles/vc_default/test",
                json={"profile_id": "char_default", "lang": "ja", "text": "こんにちは！"},
            )
            assert r_b_ja.status_code == 200 and r_b_ja.content[:4] == b"RIFF"
            assert [req["resolved_voice"] for req in vc_backend.tts_requests] == ["zf_001", "jf_alpha"]

            # 4) Japanese in kanji alone stays Japanese, with and without a chosen voice (E-17)
            vc_backend.tts_requests.clear()
            for voice, character in (("vc_custom", "char_custom"), ("vc_default", "char_default")):
                body = {"profile_id": character, "lang": "ja", "text": "了解！"}
                assert client.post(f"/api/voice-profiles/{voice}/test", json=body).status_code == 200
            assert [req["resolved_voice"] for req in vc_backend.tts_requests] == ["jf_nezumi", "jf_alpha"]
    finally:
        asyncio.run(asgi_client.aclose())
