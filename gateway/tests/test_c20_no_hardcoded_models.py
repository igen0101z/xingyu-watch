"""C-20 baseline comparison tests: pre-update configs MUST send identical model names before and after C-20.

Written and verified against the pre-C-20 codebase before any C-20 changes were made.
"""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import config as cfg_mod
from app import model_profiles as mp_mod
from app import profiles as prof_mod
from app.context import AppContext
from app.engines import gemini_live_engine
from app.engines.base import EngineCallbacks
from app.protocol import pcm16_to_wav_bytes
from app.voice_providers import VoiceServiceConfig


class _CaptureServer:
    """Tiny local HTTP server that records outgoing request paths, JSON bodies, and multipart form fields."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.wav_bytes = pcm16_to_wav_bytes(b"\x01\x00" * 600, sample_rate=24000)
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                ctype = self.headers.get("Content-Type") or ""
                parsed: Any = None
                if "application/json" in ctype:
                    try:
                        parsed = json.loads(raw.decode("utf-8"))
                    except Exception:
                        parsed = raw.decode("utf-8", errors="ignore")
                else:
                    parsed = raw.decode("utf-8", errors="ignore")
                parent.calls.append({"path": self.path, "ctype": ctype, "body": parsed})

                if self.path.endswith("/chat/completions"):
                    sse = (
                        b'data: {"choices":[{"delta":{"content":"[happy] \xe5\xa5\xbd\xe5\x91\x80\xef\xbc\x81"},"finish_reason":null}]}\n\n'
                        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                        b"data: [DONE]\n\n"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(sse)))
                    self.end_headers()
                    self.wfile.write(sse)
                    return
                if self.path.endswith("/v1/messages"):
                    sse = (
                        b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"[happy] \xe5\xa5\xbd\xe5\x91\x80\xef\xbc\x81"}}\n\n'
                        b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":4}}\n\n'
                        b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(sse)))
                    self.end_headers()
                    self.wfile.write(sse)
                    return
                if self.path.endswith("/embeddings"):
                    body = json.dumps({"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.endswith("/audio/speech"):
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Content-Length", str(len(parent.wav_bytes)))
                    self.end_headers()
                    self.wfile.write(parent.wav_bytes)
                    return
                if self.path.endswith("/audio/transcriptions"):
                    body = json.dumps({"text": "你好"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._srv.daemon_threads = True
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        self.base_url = f"http://127.0.0.1:{self._srv.server_address[1]}/v1"
        self.root_url = f"http://127.0.0.1:{self._srv.server_address[1]}"

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


def _noop_callbacks() -> EngineCallbacks:
    async def _noop(*_a, **_kw) -> None:
        return None

    return EngineCallbacks(
        on_status=_noop,
        on_user_transcript=_noop,
        on_subtitle=_noop,
        on_emotion=_noop,
        on_audio_start=_noop,
        on_audio_chunk=_noop,
        on_audio_end=_noop,
        on_clear_audio=_noop,
        on_error=_noop,
    )


def _write_pre_c20_configs(data_dir: Path, fake_v1: str, fake_root: str) -> None:
    """Seed realistic pre-C-20 runtime_config.json, model_profiles.json, and profiles.json with fake keys."""
    runtime_cfg = {
        "omlx_base_url": fake_v1,
        "omlx_api_key": "not-needed",
        "omlx_llm_model": "Qwen4-35B-A3B-Uncensored-oQ4e-mtp",
        "omlx_stt_model": "mlx-community--Qwen3-ASR-1.7B-8bit",
        "omlx_tts_model": "mlx-community--Qwen3-TTS-12Hz-1.7B-VoiceDesign-8bit",
        "omlx_tts_base_model": "mlx-community--Qwen3-TTS-12Hz-1.7B-Base-8bit",
        "omlx_tts_custom_voice_model": "mlx-community--Qwen3-TTS-12Hz-1.7B-CustomVoice-8bit",
        "shared_voice_provider": "none",
        "gemini_api_key": "fake-gemini-key",
        "memory_enabled": False,
        "memory_auto_extract": False,
        "memory_embedding_provider": "openai_compat",
        "memory_embedding_base_url": fake_v1,
        "memory_embedding_model": "",
    }
    (data_dir / "runtime_config.json").write_text(json.dumps(runtime_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    # Pre-C-20 model_profiles.json (no schema_version) covering every provider + legacy blank cloud fields
    model_profiles = {
        "model_profiles": {
            "qwen": {
                "id": "qwen",
                "name": "Qwen",
                "llm_provider": "omlx",
                "llm_preset": "custom",
                "llm_base_url": "",
                "llm_api_key": "",
                "llm_model": "Qwen4-35B-A3B-Uncensored-oQ4e-mtp",
                "llm_search_mode": "off",
                "voice_pipeline": "shared_omlx",
            },
            "gemini": {
                "id": "gemini",
                "name": "Gemini",
                "llm_provider": "gemini",
                "llm_preset": "custom",
                "llm_api_key": "fake-gemini-key",
                "llm_model": "",  # pre-C-20 blank -> resolved to gemini-3.5-flash-lite
                "llm_search_mode": "off",
                "voice_pipeline": "shared_omlx",
                "gemini_live_model": "",  # pre-C-20 blank -> resolved to gemini-3.8-live
            },
            "gemini_explicit": {
                "id": "gemini_explicit",
                "name": "GeminiPro",
                "llm_provider": "gemini",
                "llm_preset": "custom",
                "llm_api_key": "fake-gemini-key-2",
                "llm_model": "gemini-3.5-flash",
                "llm_search_mode": "off",
                "voice_pipeline": "gemini_live",
                "gemini_live_model": "gemini-3.8-live-extended-thinking",
            },
            "deepseek": {
                "id": "deepseek",
                "name": "DeepSeek",
                "llm_provider": "openai_compat",
                "llm_preset": "deepseek",
                "llm_base_url": fake_v1,
                "llm_api_key": "fake-ds-key",
                "llm_model": "deepseek-flash",
                "llm_search_mode": "off",
                "voice_pipeline": "shared_omlx",
            },
            "grok": {
                "id": "grok",
                "name": "Grok",
                "llm_provider": "openai_compat",
                "llm_preset": "xai",
                "llm_base_url": fake_v1,
                "llm_api_key": "fake-xai-key",
                "llm_model": "grok-4-1-fast-non-reasoning",
                "llm_search_mode": "off",
                "voice_pipeline": "shared_omlx",
            },
            "claude_blank": {
                "id": "claude_blank",
                "name": "ClaudeBlank",
                "llm_provider": "anthropic",
                "llm_preset": "custom",
                "llm_base_url": fake_root,
                "llm_api_key": "fake-ant-key",
                "llm_model": "",  # pre-C-20 blank -> resolved to claude-haiku-4-5
                "llm_search_mode": "off",
                "voice_pipeline": "shared_omlx",
            },
            "claude_explicit": {
                "id": "claude_explicit",
                "name": "ClaudeSonnet",
                "llm_provider": "anthropic",
                "llm_preset": "custom",
                "llm_base_url": fake_root,
                "llm_api_key": "fake-ant-key-2",
                "llm_model": "claude-sonnet-4-5",
                "llm_search_mode": "off",
                "voice_pipeline": "shared_omlx",
            },
            "glm": {
                "id": "glm",
                "name": "GLM",
                "llm_provider": "openai_compat",
                "llm_preset": "zhipu",
                "llm_base_url": fake_v1,
                "llm_api_key": "fake-glm-key",
                "llm_model": "glm-4.7-flash",
                "llm_search_mode": "off",
                "voice_pipeline": "shared_omlx",
            },
            "openai_m": {
                "id": "openai_m",
                "name": "OpenAI",
                "llm_provider": "openai_compat",
                "llm_preset": "openai",
                "llm_base_url": fake_v1,
                "llm_api_key": "fake-oai-key",
                "llm_model": "gpt-6-luna",
                "llm_search_mode": "off",
                "voice_pipeline": "shared_omlx",
            },
            "muse": {
                "id": "muse",
                "name": "Meta Muse",
                "llm_provider": "muse_bridge",
                "llm_preset": "custom",
                "llm_model": "meta-muse",
                "llm_search_mode": "off",
                "voice_pipeline": "shared_omlx",
            },
        }
    }
    (data_dir / "model_profiles.json").write_text(json.dumps(model_profiles, ensure_ascii=False, indent=2), encoding="utf-8")

    profiles = {
        "schema_version": 2,
        "active_id": "qianwen",
        "profiles": {
            "qianwen": {"id": "qianwen", "name": "千問", "engine": "omlx", "model_profile_id": "qwen"},
            "gemini": {"id": "gemini", "name": "哈基米", "engine": "hybrid", "model_profile_id": "gemini"},
            "c_gem_exp": {"id": "c_gem_exp", "name": "哈基米Live", "engine": "gemini_live", "model_profile_id": "gemini_explicit"},
            "c_ds": {"id": "c_ds", "name": "大肥魚", "engine": "openai_compat", "model_profile_id": "deepseek"},
            "c_grok": {"id": "c_grok", "name": "格蘿絲", "engine": "openai_compat", "model_profile_id": "grok"},
            "c_ant_b": {"id": "c_ant_b", "name": "小克舊", "engine": "anthropic", "model_profile_id": "claude_blank"},
            "c_ant_e": {"id": "c_ant_e", "name": "小克", "engine": "anthropic", "model_profile_id": "claude_explicit"},
            "c_glm": {"id": "c_glm", "name": "狐子", "engine": "openai_compat", "model_profile_id": "glm"},
            "c_oai": {"id": "c_oai", "name": "霜月", "engine": "openai_compat", "model_profile_id": "openai_m"},
            "c_muse": {"id": "c_muse", "name": "小雪", "engine": "muse_bridge", "model_profile_id": "muse"},
        },
    }
    (data_dir / "profiles.json").write_text(json.dumps(profiles, ensure_ascii=False, indent=2), encoding="utf-8")


def test_c20_baseline_existing_configs_send_exact_same_models(isolate_gateway_data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Baseline: every character & legacy blank config sends the exact same outgoing model name before and after C-20."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    # Isolate from developer's local gateway/.env so baseline tests only our fixture
    monkeypatch.setattr(
        cfg_mod.GatewaySettings,
        "model_config",
        {**cfg_mod.GatewaySettings.model_config, "env_file": None},
    )

    srv = _CaptureServer()
    try:
        _write_pre_c20_configs(isolate_gateway_data_dir, srv.base_url, srv.root_url)
        ctx = AppContext()

        # Mock Gemini Hybrid client to capture outgoing model name without hitting Google
        gem_hybrid_models: list[str] = []

        class _FakeGemInteractions:
            async def create(self, **kwargs):
                gem_hybrid_models.append(str(kwargs.get("model") or ""))

                async def _stream():
                    yield SimpleNamespace(
                        event_type="step.delta",
                        index=0,
                        delta=SimpleNamespace(type="text", text="[happy] 喵！"),
                    )
                    yield SimpleNamespace(
                        event_type="interaction.complete",
                        interaction=SimpleNamespace(status="completed", usage=None, steps=[]),
                    )

                return _stream()

        monkeypatch.setattr(
            ctx.hybrid_engine,
            "_get_client",
            lambda _key: SimpleNamespace(aio=SimpleNamespace(interactions=_FakeGemInteractions())),
        )

        # Mock Gemini Live client to capture outgoing live model name without hitting Google
        gem_live_models: list[str] = []

        class _FakeLiveCM:
            async def __aenter__(self):
                return SimpleNamespace(
                    receive=self._empty_recv,
                    send_client_content=self._noop,
                )

            async def _empty_recv(self):
                if False:
                    yield None

            async def _noop(self, **_kw):
                return None

            async def __aexit__(self, *_a):
                return None

        class _FakeLiveClient:
            def __init__(self, **_kw):
                self.aio = SimpleNamespace(live=SimpleNamespace(connect=self._connect))

            def _connect(self, **kw):
                gem_live_models.append(str(kw.get("model") or ""))
                return _FakeLiveCM()

        fake_types = SimpleNamespace(
            Modality=SimpleNamespace(AUDIO="AUDIO"),
            Content=lambda **kw: kw,
            Part=lambda **kw: kw,
            SpeechConfig=lambda **kw: kw,
            VoiceConfig=lambda **kw: kw,
            PrebuiltVoiceConfig=lambda **kw: kw,
            AudioTranscriptionConfig=lambda **kw: kw,
            RealtimeInputConfig=lambda **kw: kw,
            AutomaticActivityDetection=lambda **kw: kw,
            ContextWindowCompressionConfig=lambda **kw: kw,
            SlidingWindow=lambda **kw: kw,
            SessionResumptionConfig=lambda **kw: kw,
            Tool=lambda **kw: kw,
            GoogleSearch=lambda **kw: kw,
            ThinkingConfig=lambda **kw: kw,
            LiveConnectConfig=lambda **kw: kw,
        )
        monkeypatch.setattr(gemini_live_engine, "_import_genai", lambda: (SimpleNamespace(Client=_FakeLiveClient), fake_types))

        async def _run_all() -> dict[str, str]:
            sent: dict[str, str] = {}
            cbs = _noop_callbacks()
            hist = [{"role": "system", "content": "你是測試角色。"}]

            # 1) oMLX character
            ctx.profile_mgr.activate("qianwen")
            srv.calls.clear()
            await ctx.omlx_engine.handle_text_turn("你好", hist, cbs)
            sent["qianwen"] = srv.calls[-1]["body"]["model"]

            # 2) Gemini Hybrid (pre-C-20 blank llm_model -> gemini-3.5-flash-lite)
            ctx.profile_mgr.activate("gemini")
            gem_hybrid_models.clear()
            await ctx.hybrid_engine.handle_text_turn("你好", hist, cbs)
            sent["gemini_hybrid"] = gem_hybrid_models[-1]

            # 3) Gemini Live (pre-C-20 blank gemini_live_model -> gemini-3.8-live)
            gem_live_models.clear()
            live_sess = ctx.gemini_engine.create_session(cbs, lambda *_a: asyncio.sleep(0))
            await live_sess.connect()
            await live_sess.close()
            sent["gemini_live_blank"] = gem_live_models[-1]

            # 4) Gemini explicit Hybrid + Live
            ctx.profile_mgr.activate("c_gem_exp")
            gem_hybrid_models.clear()
            await ctx.hybrid_engine.handle_text_turn("你好", hist, cbs)
            sent["gemini_explicit_hybrid"] = gem_hybrid_models[-1]
            gem_live_models.clear()
            live_sess2 = ctx.gemini_engine.create_session(cbs, lambda *_a: asyncio.sleep(0))
            await live_sess2.connect()
            await live_sess2.close()
            sent["gemini_explicit_live"] = gem_live_models[-1]

            # 5) OpenAI-compatible characters (DeepSeek, Grok, GLM, OpenAI)
            for pid in ("c_ds", "c_grok", "c_glm", "c_oai"):
                ctx.profile_mgr.activate(pid)
                srv.calls.clear()
                await ctx.openai_compat_engine.handle_text_turn("你好", hist, cbs)
                sent[pid] = srv.calls[-1]["body"]["model"]

            # 6) Anthropic characters (blank legacy + explicit)
            for pid in ("c_ant_b", "c_ant_e"):
                ctx.profile_mgr.activate(pid)
                srv.calls.clear()
                await ctx.anthropic_engine.handle_text_turn("你好", hist, cbs)
                sent[pid] = srv.calls[-1]["body"]["model"]

            # 7) Meta Muse keeps meta-muse
            sent["c_muse"] = ctx.model_mgr.resolve_for_character(ctx.profile_mgr.get("c_muse")).llm_model

            # 8) Embedding (pre-C-20 blank openai_compat -> nomic-embed-text)
            srv.calls.clear()
            await ctx.embedding_client.embed_one("測試記憶")
            sent["embedding_compat_blank"] = srv.calls[-1]["body"]["model"]
            sent["embedding_compat_key"] = ctx.embedding_client.active_model_key()
            return sent

        actual = asyncio.run(_run_all())
        assert actual == {
            "qianwen": "Qwen4-35B-A3B-Uncensored-oQ4e-mtp",
            "gemini_hybrid": "gemini-3.5-flash-lite",
            "gemini_live_blank": "gemini-3.8-live",
            "gemini_explicit_hybrid": "gemini-3.5-flash",
            "gemini_explicit_live": "gemini-3.8-live-extended-thinking",
            "c_ds": "deepseek-flash",
            "c_grok": "grok-4-1-fast-non-reasoning",
            "c_glm": "glm-4.7-flash",
            "c_oai": "gpt-6-luna",
            "c_ant_b": "claude-haiku-4-5",
            "c_ant_e": "claude-sonnet-4-5",
            "c_muse": "meta-muse",
            "embedding_compat_blank": "nomic-embed-text",
            "embedding_compat_key": "openai_compat:nomic-embed-text",
        }
    finally:
        srv.close()


def test_c20_baseline_self_hosted_voice_blank_models_stay_identical(isolate_gateway_data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Baseline: self-hosted voice services (voice-cpu/openai_audio local, oMLX, vLLM-Omni, SGLang-Omni) keep exact payloads when blank."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    srv = _CaptureServer()
    try:
        ctx = AppContext()
        pcm16 = b"\x01\x00" * 3200

        async def _run_voice() -> dict[str, Any]:
            out: dict[str, Any] = {}

            # 1) Self-hosted OpenAI-compatible voice (e.g. voice-cpu) with blank models
            cpu_cfg = VoiceServiceConfig(provider="openai_audio", asr_base_url=srv.base_url, tts_base_url=srv.base_url)
            srv.calls.clear()
            await ctx.voice_service.transcribe(pcm16, service_config=cpu_cfg, allow_backup=False)
            await ctx.voice_service.synthesize_sentence("早安", service_config=cpu_cfg, allow_backup=False)
            out["self_hosted_openai_audio_asr_has_whisper1"] = 'name="model"\r\n\r\nwhisper-1' in srv.calls[0]["body"]
            out["self_hosted_openai_audio_tts_model"] = srv.calls[1]["body"]["model"]
            out["self_hosted_openai_audio_tts_voice"] = srv.calls[1]["body"]["voice"]

            # 2) oMLX with blank overrides -> uses config.py omlx defaults
            omlx_cfg = VoiceServiceConfig(
                provider="omlx",
                asr_base_url=srv.base_url,
                asr_model=ctx.config_mgr.settings.omlx_stt_model,
            )
            srv.calls.clear()
            await ctx.voice_service.transcribe(pcm16, service_config=omlx_cfg, allow_backup=False)
            await ctx.voice_service.synthesize_sentence("早安", service_config=omlx_cfg, allow_backup=False)
            out["omlx_asr_has_model"] = ctx.config_mgr.settings.omlx_stt_model in srv.calls[0]["body"]
            out["omlx_tts_model"] = srv.calls[1]["body"]["model"]

            # 3) vLLM-Omni & SGLang-Omni with blank models
            for prov in ("vllm_omni", "sglang_omni"):
                omni_cfg = VoiceServiceConfig(provider=prov, asr_base_url=srv.base_url, tts_base_url=srv.base_url)
                srv.calls.clear()
                await ctx.voice_service.transcribe(pcm16, service_config=omni_cfg, allow_backup=False)
                await ctx.voice_service.synthesize_sentence("早安", service_config=omni_cfg, allow_backup=False)
                out[f"{prov}_asr_has_model_field"] = 'name="model"' in srv.calls[0]["body"]
                out[f"{prov}_tts_model"] = srv.calls[1]["body"]["model"]

            return out

        actual = asyncio.run(_run_voice())
        assert actual == {
            "self_hosted_openai_audio_asr_has_whisper1": True,
            "self_hosted_openai_audio_tts_model": "tts-1",
            "self_hosted_openai_audio_tts_voice": "alloy",
            "omlx_asr_has_model": True,
            "omlx_tts_model": "mlx-community--Qwen3-TTS-12Hz-1.7B-VoiceDesign-8bit",
            "vllm_omni_asr_has_model_field": False,
            "vllm_omni_tts_model": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
            "sglang_omni_asr_has_model_field": False,
            "sglang_omni_tts_model": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
        }
    finally:
        srv.close()


def test_c20_baseline_pre_update_openai_official_voice_and_gemini_embedding(
    isolate_gateway_data_dir: Path,
) -> None:
    """Baseline: pre-update OpenAI official voice & Gemini embedding blank fields resolve to the same models after C-20."""
    runtime_cfg = {
        "shared_voice_provider": "openai_audio",
        "shared_voice_asr_base_url": "",
        "shared_voice_asr_api_key": "sk-fake-openai-voice",
        "shared_voice_asr_model": "",
        "shared_voice_tts_base_url": "",
        "shared_voice_tts_api_key": "",
        "shared_voice_tts_model": "",
        "gemini_api_key": "fake-gemini-key",
        "memory_embedding_provider": "gemini",
        "memory_embedding_model": "",
    }
    (isolate_gateway_data_dir / "runtime_config.json").write_text(
        json.dumps(runtime_cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    model_profiles = {
        "model_profiles": {
            "qwen": {"id": "qwen", "name": "Qwen", "llm_provider": "omlx", "llm_model": "Qwen4-35B-A3B-Uncensored-oQ4e-mtp"},
            "gemini": {"id": "gemini", "name": "Gemini", "llm_provider": "gemini", "llm_api_key": "fake-gemini-key", "llm_model": "gemini-3.5-flash-lite", "gemini_live_model": "gemini-3.8-live"},
            "oai_voice": {
                "id": "oai_voice",
                "name": "OpenAIWithOfficialVoice",
                "llm_provider": "openai_compat",
                "llm_preset": "openai",
                "llm_base_url": "https://api.openai.com/v1",
                "llm_api_key": "sk-fake-oai",
                "llm_model": "gpt-6-luna",
                "voice_pipeline": "openai_audio",
                "voice_base_url": "https://api.openai.com/v1",
                "voice_api_key": "sk-fake-oai-voice",
                "asr_model": "",
                "voice_tts_model": "",
            },
        }
    }
    (isolate_gateway_data_dir / "model_profiles.json").write_text(
        json.dumps(model_profiles, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    ctx = AppContext()
    # Shared OpenAI official voice resolves to whisper-1 & tts-1
    shared_cfg = ctx.voice_service.resolve_shared_config()
    prov = ctx.voice_service.get_provider()
    _, _, asr_model = prov.resolve_asr_endpoint(shared_cfg)
    assert asr_model == "whisper-1"
    _, _, tts_model, _ = ctx.voice_service._resolve_openai_audio_tts_cfg()
    assert tts_model == "tts-1"

    # Per-model OpenAI official voice resolves to whisper-1 & tts-1
    oai_mp = ctx.model_mgr.get("oai_voice")
    assert oai_mp is not None
    m_cfg = ctx.voice_service.resolve_service_config(model_profile=oai_mp)
    _, _, m_asr = prov.resolve_asr_endpoint(m_cfg)
    assert m_asr == "whisper-1"
    _, _, m_tts, _ = ctx.voice_service._resolve_openai_audio_tts_cfg(model_profile=oai_mp)
    assert m_tts == "tts-1"

    # Gemini embedding key resolves to gemini:text-embedding-004
    assert ctx.embedding_client.active_model_key() == "gemini:text-embedding-004"


def test_c20_migration_backs_up_materializes_once_and_skips_second_startup(
    isolate_gateway_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Point 6: first startup backs up & materializes legacy blank cloud models; second startup leaves files untouched."""
    monkeypatch.setattr(
        cfg_mod.GatewaySettings,
        "model_config",
        {**cfg_mod.GatewaySettings.model_config, "env_file": None},
    )
    rt_path = isolate_gateway_data_dir / "runtime_config.json"
    mp_path = isolate_gateway_data_dir / "model_profiles.json"

    rt_orig_obj = {
        "omlx_base_url": "http://127.0.0.1:8000/v1",
        "gemini_api_key": "fake-gem-key",
        "shared_voice_provider": "openai_audio",
        "shared_voice_asr_base_url": "",
        "shared_voice_asr_api_key": "sk-oai-voice",
        "shared_voice_asr_model": "",
        "shared_voice_tts_base_url": "",
        "shared_voice_tts_model": "",
        "backup_voice_provider": "openai_audio",
        "backup_voice_asr_base_url": "http://127.0.0.1:8880/v1",  # self-hosted voice-cpu -> MUST stay blank!
        "backup_voice_asr_model": "",
        "backup_voice_tts_model": "",
        "memory_embedding_provider": "gemini",
        "memory_embedding_model": "",
    }
    mp_orig_obj = {
        "model_profiles": {
            "qwen": {"id": "qwen", "name": "Qwen", "llm_provider": "omlx", "llm_model": "my-local-qwen"},
            "gemini": {"id": "gemini", "name": "Gemini", "llm_provider": "gemini", "llm_api_key": "fake-gem-key", "llm_model": "", "gemini_live_model": ""},
            "claude": {"id": "claude", "name": "Claude", "llm_provider": "anthropic", "llm_api_key": "sk-ant", "llm_model": ""},
            "claude_keep": {"id": "claude_keep", "name": "ClaudeKeep", "llm_provider": "anthropic", "llm_api_key": "sk-ant2", "llm_model": "claude-custom-keep"},
            "oai_official_v": {
                "id": "oai_official_v",
                "name": "OaiV",
                "llm_provider": "openai_compat",
                "llm_preset": "openai",
                "llm_base_url": "https://api.openai.com/v1",
                "llm_api_key": "sk-oai",
                "llm_model": "my-gpt",
                "voice_pipeline": "openai_audio",
                "voice_base_url": "https://api.openai.com/v1",
                "voice_api_key": "sk-oai-v",
                "asr_model": "",
                "voice_tts_model": "",
            },
            "self_v": {
                "id": "self_v",
                "name": "SelfV",
                "llm_provider": "openai_compat",
                "llm_preset": "ollama",
                "llm_base_url": "http://127.0.0.1:11434/v1",
                "llm_model": "llama3",
                "voice_pipeline": "openai_audio",
                "voice_base_url": "http://127.0.0.1:8880/v1",
                "voice_api_key": "local-secret",
                "asr_model": "",
                "voice_tts_model": "",
            },
        }
    }
    rt_orig_bytes = json.dumps(rt_orig_obj, ensure_ascii=False, indent=2).encode("utf-8")
    mp_orig_bytes = json.dumps(mp_orig_obj, ensure_ascii=False, indent=2).encode("utf-8")
    rt_path.write_bytes(rt_orig_bytes)
    mp_path.write_bytes(mp_orig_bytes)

    # First startup: migrates and writes .pre-c20.bak backups
    ctx1 = AppContext()
    rt_bak = isolate_gateway_data_dir / "runtime_config.json.pre-c20.bak"
    mp_bak = isolate_gateway_data_dir / "model_profiles.json.pre-c20.bak"
    assert rt_bak.exists() and rt_bak.read_bytes() == rt_orig_bytes
    assert mp_bak.exists() and mp_bak.read_bytes() == mp_orig_bytes

    rt_after = json.loads(rt_path.read_text(encoding="utf-8"))
    assert rt_after["schema_version"] == 2
    assert rt_after["gemini_text_model"] == "gemini-3.5-flash-lite"
    assert rt_after["gemini_live_model"] == "gemini-3.8-live"
    assert rt_after["shared_voice_asr_model"] == "whisper-1"
    assert rt_after["shared_voice_tts_model"] == "tts-1"
    assert rt_after["backup_voice_asr_model"] == ""  # self-hosted untouched
    assert rt_after["backup_voice_tts_model"] == ""  # self-hosted untouched
    assert rt_after["memory_embedding_model"] == "text-embedding-004"

    mp_after = json.loads(mp_path.read_text(encoding="utf-8"))
    assert mp_after["schema_version"] == 2
    mps = mp_after["model_profiles"]
    assert mps["qwen"]["llm_model"] == "my-local-qwen"
    assert mps["gemini"]["llm_model"] == "gemini-3.5-flash-lite"
    assert mps["gemini"]["gemini_live_model"] == "gemini-3.8-live"
    assert mps["claude"]["llm_model"] == "claude-haiku-4-5"
    assert mps["claude_keep"]["llm_model"] == "claude-custom-keep"  # untouched!
    assert mps["oai_official_v"]["asr_model"] == "whisper-1"
    assert mps["oai_official_v"]["voice_tts_model"] == "tts-1"
    assert mps["self_v"]["asr_model"] == ""  # self-hosted untouched
    assert mps["self_v"]["voice_tts_model"] == ""
    assert "schema_version" not in ctx1.config_mgr.public_dict()

    # Record mtimes & exact contents before 2nd startup
    rt_stat_1 = (rt_path.stat().st_mtime_ns, rt_path.read_bytes())
    mp_stat_1 = (mp_path.stat().st_mtime_ns, mp_path.read_bytes())

    # Second startup: MUST NOT touch either file
    _ctx2 = AppContext()
    assert (rt_path.stat().st_mtime_ns, rt_path.read_bytes()) == rt_stat_1
    assert (mp_path.stat().st_mtime_ns, mp_path.read_bytes()) == mp_stat_1


def test_c20_fresh_install_and_dotenv_gemini_models(
    isolate_gateway_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Point 6: fresh install has blank Gemini models; user's .env / env vars still take effect; .env.example is blank."""
    monkeypatch.setattr(
        cfg_mod.GatewaySettings,
        "model_config",
        {**cfg_mod.GatewaySettings.model_config, "env_file": None},
    )
    monkeypatch.delenv("GEMINI_TEXT_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_LIVE_MODEL", raising=False)

    ctx_fresh = AppContext()
    assert ctx_fresh.config_mgr.settings.gemini_text_model == ""
    assert ctx_fresh.config_mgr.settings.gemini_live_model == ""
    gem_mp = ctx_fresh.model_mgr.get("gemini")
    assert gem_mp is not None
    assert gem_mp.llm_model == ""
    assert gem_mp.gemini_live_model == ""
    assert not (isolate_gateway_data_dir / "runtime_config.json.pre-c20.bak").exists()
    assert not (isolate_gateway_data_dir / "model_profiles.json.pre-c20.bak").exists()
    mp_saved = json.loads((isolate_gateway_data_dir / "model_profiles.json").read_text(encoding="utf-8"))
    assert mp_saved["schema_version"] == 2

    # User's own env vars still apply on a fresh dir
    (isolate_gateway_data_dir / "model_profiles.json").unlink()
    monkeypatch.setenv("GEMINI_TEXT_MODEL", "gemini-user-env-text")
    monkeypatch.setenv("GEMINI_LIVE_MODEL", "gemini-user-env-live")
    ctx_env = AppContext()
    assert ctx_env.config_mgr.settings.gemini_text_model == "gemini-user-env-text"
    assert ctx_env.config_mgr.settings.gemini_live_model == "gemini-user-env-live"
    assert ctx_env.model_mgr.get("gemini").llm_model == "gemini-user-env-text"
    assert ctx_env.model_mgr.get("gemini").gemini_live_model == "gemini-user-env-live"

    # .env.example has blank GEMINI_LIVE_MODEL= and GEMINI_TEXT_MODEL=
    env_ex = (cfg_mod.GATEWAY_DIR / ".env.example").read_text(encoding="utf-8")
    assert "\nGEMINI_LIVE_MODEL=\n" in env_ex
    assert "\nGEMINI_TEXT_MODEL=\n" in env_ex


def test_c20_point1_no_cloud_defaults_key_requires_model_and_missing_model_chat_and_memory(
    isolate_gateway_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Point 1: cloud presets have no default models; key without model blocked; chat errors without outbound calls; memory & summary skip cleanly."""
    from fastapi.testclient import TestClient

    monkeypatch.setattr(
        cfg_mod.GatewaySettings,
        "model_config",
        {**cfg_mod.GatewaySettings.model_config, "env_file": None},
    )
    from app import main as main_mod
    from app.profiles import OPENAI_COMPAT_PRESETS

    for preset in ("deepseek", "xai", "zhipu", "openai", "openrouter"):
        assert OPENAI_COMPAT_PRESETS[preset]["default_model"] == "", preset
        assert OPENAI_COMPAT_PRESETS[preset]["models"] == [], preset

    app = main_mod.create_app()
    client = TestClient(app)

    # Every cloud service: blank create succeeds with llm_model == ""; create with key & blank model fails with 請先選擇模型
    cloud_cases = [
        ("ds", {"llm_provider": "openai_compat", "llm_preset": "deepseek"}),
        ("xai", {"llm_provider": "openai_compat", "llm_preset": "xai"}),
        ("zhipu", {"llm_provider": "openai_compat", "llm_preset": "zhipu"}),
        ("oai", {"llm_provider": "openai_compat", "llm_preset": "openai"}),
        ("or", {"llm_provider": "openai_compat", "llm_preset": "openrouter"}),
        ("ant", {"llm_provider": "anthropic"}),
        ("gem2", {"llm_provider": "gemini"}),
    ]
    for cid, payload in cloud_cases:
        r_bad = client.post("/api/model-profiles", json={"id": f"{cid}_bad", "name": f"{cid}Bad", **payload, "llm_api_key": "sk-test"})
        assert r_bad.status_code == 400, cid
        assert r_bad.json()["detail"] == "請先選擇模型"

        r_ok = client.post("/api/model-profiles", json={"id": cid, "name": f"Cloud-{cid}", **payload})
        assert r_ok.status_code == 200, cid
        mp_pub = r_ok.json()["model_profile"]
        assert mp_pub["llm_model"] == "", cid
        assert mp_pub["gemini_live_model"] == "", cid

        # Adding a key without a model is also rejected
        r_upd_bad = client.post(f"/api/model-profiles/{cid}", json={"llm_api_key": "sk-new"})
        assert r_upd_bad.status_code == 400, cid
        assert r_upd_bad.json()["detail"] == "請先選擇模型"

        # Adding both key and model succeeds; clearing model afterwards while key stays is rejected
        r_upd_ok = client.post(f"/api/model-profiles/{cid}", json={"llm_api_key": "sk-new", "llm_model": "chosen-m"})
        assert r_upd_ok.status_code == 200, cid
        r_clr_bad = client.post(f"/api/model-profiles/{cid}", json={"llm_model": ""})
        assert r_clr_bad.status_code == 400, cid
        assert r_clr_bad.json()["detail"] == "請先選擇模型"

    # Muse stays unaffected (fixed meta-muse)
    r_muse = client.post("/api/model-profiles", json={"id": "muse1", "name": "Muse", "llm_provider": "muse_bridge"})
    assert r_muse.status_code == 200
    assert r_muse.json()["model_profile"]["llm_model"] == "meta-muse"

    # Unselected model at chat time: returns exact error to BOTH Web and Watch with ZERO outbound calls
    r_empty_oai = client.post("/api/model-profiles", json={"id": "oai_empty", "name": "OpenAI", "llm_provider": "openai_compat", "llm_preset": "openai"})
    assert r_empty_oai.status_code == 200
    r_empty_ant = client.post("/api/model-profiles", json={"id": "ant_empty", "name": "Claude", "llm_provider": "anthropic"})
    assert r_empty_ant.status_code == 200

    outbound_called = False

    async def _forbid_http(*_a, **_kw):
        nonlocal outbound_called
        outbound_called = True
        raise AssertionError("Outbound HTTP call MUST NOT happen when model is unselected!")

    monkeypatch.setattr(app.state.openai_compat_engine, "_get_http_client", _forbid_http)
    monkeypatch.setattr(app.state.anthropic_engine, "_get_http_client", _forbid_http)
    monkeypatch.setattr(app.state.hybrid_engine, "_get_client", _forbid_http)

    for mp_id, expected_name in (("oai_empty", "OpenAI"), ("ant_empty", "Claude"), ("gemini", "Gemini")):
        client.post("/api/profiles/qianwen", json={"model_profile_id": mp_id})
        client.post("/api/profiles/qianwen/activate")
        with client.websocket_connect("/ws/watch") as ws_watch, client.websocket_connect("/ws/monitor") as ws_web:
            # drain welcome
            _ = ws_watch.receive_json()
            _ = ws_web.receive_json()
            # Watch turn -> both Watch and Web receive the exact C-20 missing-model error
            ws_watch.send_json({"type": "text", "text": "嗨"})
            watch_errs: list[str] = []
            web_errs: list[str] = []
            for _ in range(12):
                msg = ws_watch.receive_json()
                if msg.get("type") == "error":
                    watch_errs.append(msg["message"])
                    break
            for _ in range(12):
                msg = ws_web.receive_json()
                if msg.get("type") == "error":
                    web_errs.append(msg["message"])
                    break
            expected_msg = f"「{expected_name}」尚未選擇模型，請前往「設定 → 對話模型」選擇"
            assert watch_errs == [expected_msg], mp_id
            assert web_errs == [expected_msg], mp_id

            # Web turn -> Web receives the exact C-20 missing-model error
            ws_web.send_json({"type": "text", "text": "嗨"})
            web_errs_2: list[str] = []
            for _ in range(12):
                msg = ws_web.receive_json()
                if msg.get("type") == "error":
                    web_errs_2.append(msg["message"])
                    break
            assert web_errs_2 == [expected_msg], mp_id
    assert outbound_called is False

    # Memory extraction & context summary skip cleanly when unselected (neither errors nor falls back to another model)
    client.post("/api/profiles/qianwen", json={"model_profile_id": "oai_empty"})
    client.post("/api/config", json={"memory_extract_model_profile_id": "auto", "context_summary_enabled": True})

    async def _seed_and_check_memory() -> tuple[dict[str, Any], dict[str, Any]]:
        for i in range(10):
            await app.state.hub.add_message("user", f"這是一段測試對話內容第 {i} 句話", engine="openai_compat", profile_id="qianwen")
            await app.state.hub.add_message("assistant", f"收到第 {i} 句話", engine="openai_compat", profile_id="qianwen")
        ext_res = await app.state.memory_extractor.extract_recent("qianwen", force=True)
        sum_res = await app.state.context_summarizer.summarize_overflow("qianwen", keep_turns=2, force=True)
        return ext_res, sum_res

    ext_res, sum_res = asyncio.run(_seed_and_check_memory())
    assert ext_res["ok"] is True and ext_res.get("skipped") is True
    assert sum_res["ok"] is True and sum_res.get("skipped") is True
    assert outbound_called is False


def test_c20_point2_discover_models_date_ordering_and_service_order(
    isolate_gateway_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Point 2: providers with `created` / `created_at` sort newest-first; undated providers preserve service order, except Google (by name)."""
    import httpx

    responses: dict[str, dict[str, Any]] = {
        "https://api.openai.com/v1/models": {
            "data": [
                {"id": "gpt-old", "created": 1700000000},
                {"id": "gpt-newest", "created": 1760000000},
                {"id": "gpt-mid", "created": 1730000000},
            ]
        },
        "https://api.anthropic.com/v1/models": {
            "data": [
                {"id": "claude-older", "display_name": "Older", "created_at": "2025-05-01T00:00:00Z"},
                {"id": "claude-latest", "display_name": "Latest", "created_at": "2026-03-15T12:00:00Z"},
                {"id": "claude-mid", "display_name": "Mid", "created_at": "2025-10-01T00:00:00Z"},
            ]
        },
        "https://api.deepseek.com/v1/models": {
            "data": [
                {"id": "deepseek-chat"},
                {"id": "deepseek-reasoner"},
                {"id": "deepseek-alpha"},
            ]
        },
        "https://generativelanguage.googleapis.com/v1beta/models": {
            "models": [
                {"name": "models/gemini-2.0-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemma-3", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.5-flash", "supportedGenerationMethods": ["generateContent"]},
            ]
        },
        "http://127.0.0.1:11434/v1/models": {
            "data": [
                {"id": "local-b", "created": 0},
                {"id": "local-a", "created": 0},
            ]
        },
    }

    def _handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url).split("?", 1)[0]
        body = responses.get(url)
        if body is None:
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(200, json=body)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(mp_mod.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(_handler)))
    settings = cfg_mod.GatewaySettings()

    async def _run() -> dict[str, list[str]]:
        oai = await mp_mod.discover_provider_models(provider="openai_compat", preset="openai", api_key="sk-x", settings=settings)
        ant = await mp_mod.discover_provider_models(provider="anthropic", api_key="sk-ant", settings=settings)
        ds = await mp_mod.discover_provider_models(provider="openai_compat", preset="deepseek", api_key="sk-ds", settings=settings)
        gem = await mp_mod.discover_provider_models(provider="gemini", api_key="AIza-x", settings=settings)
        loc = await mp_mod.discover_provider_models(provider="openai_compat", base_url="http://127.0.0.1:11434/v1", settings=settings)
        return {
            "openai": [m["id"] for m in oai["models"]],
            "anthropic": [m["id"] for m in ant["models"]],
            "deepseek": [m["id"] for m in ds["models"]],
            "gemini": [m["id"] for m in gem["models"]],
            "local_zero_ts": [m["id"] for m in loc["models"]],
        }

    out = asyncio.run(_run())
    assert out["openai"] == ["gpt-newest", "gpt-mid", "gpt-old"]
    assert out["anthropic"] == ["claude-latest", "claude-mid", "claude-older"]
    assert out["deepseek"] == ["deepseek-chat", "deepseek-reasoner", "deepseek-alpha"]
    assert out["gemini"] == ["gemini-3.5-flash", "gemini-2.0-flash", "gemma-3"]  # no dates, and Google begins with its oldest
    assert out["local_zero_ts"] == ["local-b", "local-a"]


def test_c20_point3_model_not_found_vs_wrong_url_and_ambiguous_404(
    isolate_gateway_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Point 3: distinguish removed/missing model (404/400) vs wrong URL (404) vs ambiguous 404, including end-to-end engine error."""
    import httpx
    from app.engines.openai_compat_engine import OpenAICompatEngine
    from app.voice_service import format_service_error
    from tests.test_reply_pipeline import _FakeOmlxTTS

    # 1) Classifier & formatter matrix
    cases = [
        (404, '{"error":{"message":"The model `gpt-old` does not exist","code":"model_not_found"}}', "application/json", "gpt-old", "model_not_found"),
        (400, '{"error":{"message":"Model Not Exist","code":"invalid_request_error"}}', "application/json", "deepseek-old", "model_not_found"),
        (400, '{"error":{"message":"The model `llama-old` has been decommissioned","code":"model_decommissioned"}}', "application/json", "llama-old", "model_not_found"),
        (404, '{"type":"error","error":{"type":"not_found_error","message":"model: claude-2.1"}}', "application/json", "claude-2.1", "model_not_found"),
        (404, '{"error":{"code":404,"message":"models/gemini-old is not found for API version v1beta","status":"NOT_FOUND"}}', "application/json", "gemini-old", "model_not_found"),
        (404, "<html><body><h1>404 Not Found</h1></body></html>", "text/html", "gpt-old", "wrong_url"),
        (404, '{"detail":"Not Found"}', "application/json", "gpt-old", "wrong_url"),
        (404, '{"error":{"message":"Invalid URL (POST /v1/wrong/chat/completions)","type":"invalid_request_error"}}', "application/json", "gpt-old", "wrong_url"),
        (404, "404 page not found\n", "text/plain", "gpt-old", "wrong_url"),
        (404, "", "application/json", "gpt-old", "ambiguous_404"),
        (404, '{"error":"Not Found"}', "application/json", "gpt-old", "ambiguous_404"),
        (404, '{"error":{"message":"No endpoints found for anthropic/claude-old.","code":404}}', "application/json", "anthropic/claude-old", "model_not_found"),
        (400, '{"error":{"message":"Unknown Model, please check the model code."}}', "application/json", "glm-old", "model_not_found"),
        (400, '{"error":{"message":"max_tokens must be positive"}}', "application/json", "gpt-old", "other"),
        # The model is named in passing. These have to stay "other", or the field that is refused is not left out and tried again
        (400, '{"error":{"message":"Tool \'web_search\' was not found for model claude-x"}}', "application/json", "claude-x", "other"),
        (400, '{"error":{"message":"Function get_weather does not exist in tools for model grok-4"}}', "application/json", "grok-4", "other"),
        (400, '{"error":{"message":"chat_template_kwargs: field not found in model ChatCompletionRequest"}}', "application/json", "qwen", "other"),
        (400, '{"error":{"message":"Invalid model parameter: temperature must be <= 1"}}', "application/json", "qwen", "other"),
        (400, '{"error":{"message":"\'max_tokens\' is not supported with this model."}}', "application/json", "gpt-6", "other"),
    ]
    for status, body, ctype, model, expected_kind in cases:
        got = mp_mod.classify_llm_http_error(status, body, content_type=ctype, model=model)
        assert got == expected_kind, (status, body, got)
        msg = mp_mod.format_llm_http_error(status, body, content_type=ctype, model=model)
        if expected_kind == "model_not_found":
            assert msg == f"對話模型 {model} 可能已停用，請前往「設定 → 對話模型」重新選擇"
        elif expected_kind == "wrong_url":
            assert "網址" in msg and "停用" not in msg
        elif expected_kind == "ambiguous_404":
            assert "停用" in msg and "網址" in msg and model in msg
        else:
            assert msg.startswith("對話模型拒絕要求（400）：")  # and what the service itself says about it
            assert "max_tokens" in msg or "model" in msg
    for status, body, wanted in (
        (400, "400 INVALID_ARGUMENT. {'error': {'code': 400, 'message': 'API key not valid. Please pass a valid API key.'}}", "對話模型驗證失敗（400）"),
        (402, '{"error":{"message":"Insufficient Balance"}}', "對話模型的帳戶餘額不足（402）"),
        (429, '{"error":{"message":"You exceeded your current quota"}}', "對話模型已達用量上限或請求過於頻繁（429）：You exceeded your current quota"),
        (418, "<html>teapot</html>", "對話模型回應錯誤（418）"),
        (409, "trouble with sk-abcdefghijklmnopqrstuvwx", "對話模型回應錯誤（409）：trouble with ***"),
        (429, json.dumps({"error": {"code": "1113", "message": "餘額不足或無可用資源包"}}), "對話模型已達用量上限或請求過於頻繁（429）：餘額不足或無可用資源包"),
        (400, json.dumps({"error": {"message": 'Parameter "temperature" must be <= 1'}}), '對話模型拒絕要求（400）：Parameter "temperature" must be <= 1'),
        (400, json.dumps([{"error": {"message": "第一行\n第二行"}}]), "對話模型拒絕要求（400）：第一行 第二行"),
        (400, json.dumps({"detail": [{"loc": ["body"], "msg": "field required"}]}), "對話模型拒絕要求（400）：field required"),
        (400, json.dumps({"error": "太長了"}), "對話模型拒絕要求（400）：太長了"),
        (400, json.dumps({"error": {"message": "", "code": "bad_request"}}), "對話模型拒絕要求（400）：bad_request"),
        (400, "400 INVALID_ARGUMENT. {'error': {'message': 'It\\'s too long'}}", "對話模型拒絕要求（400）：It's too long"),
    ):
        assert mp_mod.format_llm_http_error(status, body, model="gpt-old") == wanted

    # 2) End-to-end OpenAICompatEngine: model_not_found 400 must NOT retry-strip fields, and formats to exact C-20 message
    settings = cfg_mod.GatewaySettings(dual_track_opencc=False, searxng_base_url="")
    profiles = prof_mod.ProfileManager()
    models = mp_mod.ModelProfileManager(settings, profiles)
    mp = models.create(
        mp_mod.ModelProfileCreate(
            id="oai_removed",
            name="OpenAI",
            llm_provider="openai_compat",
            llm_preset="openai",
            llm_base_url="https://api.openai.com/v1",
            llm_api_key="sk-fake",
            llm_model="gpt-removed-2025",
            llm_search_mode="off",
        )
    )
    profiles._profiles[profiles.active_id] = profiles.active_profile.model_copy(
        update={"model_profile_id": mp.id, "engine": "openai_compat"}
    )

    calls: list[dict[str, Any]] = []

    def _run_with_response(status: int, body: bytes, ctype: str) -> str:
        calls.clear()

        def _handler(req: httpx.Request) -> httpx.Response:
            calls.append(json.loads(req.content))
            return httpx.Response(status, content=body, headers={"content-type": ctype})

        async def _go() -> str:
            engine = OpenAICompatEngine(lambda: settings, _FakeOmlxTTS(), profile_mgr=profiles, model_mgr=models)  # type: ignore[arg-type]
            engine._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
            engine._http_loop = asyncio.get_running_loop()
            try:
                await engine._stream_llm_and_tts([{"role": "user", "content": "嗨"}], _noop_callbacks())
                return ""
            except Exception as exc:
                return format_service_error(exc, kind="llm")
            finally:
                await engine._http_client.aclose()

        return asyncio.run(_go())

    # 400 with "unsupported" + "model_not_found" must NOT retry stripping reasoning_effort (only 1 request sent!)
    msg_400 = _run_with_response(
        400,
        b'{"error":{"code":"model_not_found","message":"The model gpt-removed-2025 is unsupported and does not exist"}}',
        "application/json",
    )
    assert len(calls) == 1
    assert msg_400 == "對話模型 gpt-removed-2025 可能已停用，請前往「設定 → 對話模型」重新選擇"

    msg_html_404 = _run_with_response(404, b"<html>404 Not Found</html>", "text/html")
    assert "網址" in msg_html_404 and "停用" not in msg_html_404

    msg_ambig = _run_with_response(404, b'{"error":"Not Found"}', "application/json")
    assert "停用" in msg_ambig and "網址" in msg_ambig and "gpt-removed-2025" in msg_ambig


def test_c20_point4_openai_official_voice_requires_models_while_self_hosted_stays_unchanged(
    isolate_gateway_data_dir: Path,
) -> None:
    """Point 4: OpenAI official voice (blank URL or api.openai.com) refuses blank ASR/TTS models; self-hosted keeps defaults."""
    from app.voice_providers import VoiceServiceConfig, get_voice_provider

    prov = get_voice_provider("openai_audio")
    for official_url in ("", "https://api.openai.com/v1", "https://api.openai.com", "api.openai.com/v1"):
        cfg = VoiceServiceConfig(provider="openai_audio", asr_base_url=official_url, asr_api_key="sk-fake")
        with pytest.raises(RuntimeError, match="尚未選擇語音"):
            prov.resolve_asr_endpoint(cfg)

    ctx = AppContext()
    ctx.config_mgr.update(
        cfg_mod.RuntimeConfigUpdate(
            shared_voice_provider="openai_audio",
            shared_voice_asr_base_url="https://api.openai.com/v1",
            shared_voice_asr_api_key="sk-fake",
            shared_voice_asr_model="",
            shared_voice_tts_model="",
        )
    )
    with pytest.raises(RuntimeError, match="尚未選擇語音"):
        ctx.voice_service._resolve_openai_audio_tts_cfg()

    # Self-hosted ASR URL + blank TTS URL inherits self-hosted URL -> still keeps whisper-1 / tts-1!
    self_cfg = VoiceServiceConfig(
        provider="openai_audio",
        asr_base_url="http://127.0.0.1:8880/v1",
        tts_base_url="",
        asr_model="",
        tts_model="",
    )
    base, _, asr_m = prov.resolve_asr_endpoint(self_cfg)
    assert base == "http://127.0.0.1:8880/v1" and asr_m == "whisper-1"

    ctx.config_mgr.update(
        cfg_mod.RuntimeConfigUpdate(
            shared_voice_provider="openai_audio",
            shared_voice_asr_base_url="http://127.0.0.1:8880/v1",
            shared_voice_tts_base_url="",
            shared_voice_asr_model="",
            shared_voice_tts_model="",
        )
    )
    t_base, _, t_model, t_voice = ctx.voice_service._resolve_openai_audio_tts_cfg()
    assert (t_base, t_model, t_voice) == ("http://127.0.0.1:8880/v1", "tts-1", "alloy")


def test_c20_point5_embedding_no_cloud_or_compat_defaults_and_keyword_only_fallback(
    isolate_gateway_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Point 5: gemini & openai_compat embeddings do not default to hardcoded models; blank model uses keyword-only search."""
    from fastapi.testclient import TestClient

    monkeypatch.setattr(
        cfg_mod.GatewaySettings,
        "model_config",
        {**cfg_mod.GatewaySettings.model_config, "env_file": None},
    )
    from app import main as main_mod

    app = main_mod.create_app()
    client = TestClient(app)

    client.post("/api/memories", json={"content": "主人最喜歡喝無糖綠茶", "scope": "shared", "kind": "note"})

    for prov in ("gemini", "openai_compat"):
        client.post(
            "/api/config",
            json={
                "memory_embedding_provider": prov,
                "memory_embedding_model": "",
                "memory_embedding_base_url": "http://127.0.0.1:1/v1" if prov == "openai_compat" else "",
            },
        )
        assert app.state.embedding_client.active_model_key() == "", prov

        # embed_batch skips with zero outbound HTTP calls
        blobs, key = asyncio.run(app.state.embedding_client.embed_batch(["測試"]))
        assert blobs == [None] and key == "", prov

        # test-embedding clearly says 尚未選擇模型
        r_test = client.post("/api/memories/test-embedding")
        assert r_test.status_code == 200
        d_test = r_test.json()
        assert d_test["ok"] is False and "尚未選擇模型" in d_test["error"], prov

        # hybrid search falls back to FTS5 keyword search cleanly
        r_search = client.post("/api/memories/search", json={"query": "無糖綠茶"})
        assert r_search.status_code == 200
        d_search = r_search.json()
        assert d_search["ok"] is True and d_search["used_vector"] is False
        assert any("無糖綠茶" in item["content"] for item in d_search["results"]), prov


def test_c20_one_gemini_model_does_not_borrow_the_name_of_another(isolate_gateway_data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The page says 尚未選擇模型 for the second one, so it must not talk with the model of the first (review)."""
    from fastapi.testclient import TestClient
    from google import genai

    from app.main import create_app

    asked: list[str] = []

    class FakeClient:
        def __init__(self, *a: Any, **k: Any) -> None:
            self.aio = self.interactions = self

        async def create(self, **k: Any) -> None:
            asked.append(k["model"])
            raise RuntimeError("enough")

    monkeypatch.setattr(genai, "Client", FakeClient)
    with TestClient(create_app()) as client:
        client.post("/api/model-profiles/gemini", json={"llm_api_key": "AIza-fake", "llm_model": "gem-one"})
        client.post("/api/model-profiles", json={"id": "g2", "name": "第二個", "llm_provider": "gemini"})
        client.post("/api/profiles", json={"id": "a", "name": "a", "model_profile_id": "g2"})
        client.post("/api/profiles/a/activate")
        want = "「第二個」尚未選擇模型，請前往「設定 → 對話模型」選擇"
        assert client.post("/api/send-text", json={"text": "嗨"}).json()["error"] == want
        assert client.post("/api/model-profiles/g2/test", json={}).json()["error"] == want
        client.post("/api/model-profiles/g2", json={"voice_pipeline": "gemini_live", "llm_model": "gem-two"})
        assert client.post("/api/model-profiles/g2/test", json={}).json()["error"] == want
        assert asked == []
        client.post("/api/profiles/gemini/activate")
        client.post("/api/send-text", json={"text": "嗨"})
        assert asked == ["gem-one"]


def test_c20_omlx_without_a_name_keeps_using_the_shared_one(isolate_gateway_data_dir: Path) -> None:
    settings = cfg_mod.GatewaySettings()
    models = mp_mod.ModelProfileManager(settings, prof_mod.ProfileManager())
    mac = models.create(mp_mod.ModelProfileCreate(id="mac", name="Mac", llm_provider="omlx", llm_base_url="http://mac:8000/v1", llm_api_key="sk-mac"))
    assert mac.llm_model == ""
    assert models.update("mac", mp_mod.ModelProfileUpdate(name="另一台 Mac")).name == "另一台 Mac"


def test_c20_a_full_disk_does_not_keep_the_gateway_from_starting(isolate_gateway_data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app import c20_migration
    from app.main import create_app

    before = json.dumps({"gemini_api_key": "AIza-fake"})
    (cfg_mod.RUNTIME_CONFIG_PATH).write_text(before, encoding="utf-8")

    def full(*a: Any, **k: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(c20_migration, "atomic_write_json", full)
    create_app()
    assert cfg_mod.RUNTIME_CONFIG_PATH.read_text(encoding="utf-8") == before  # and it is tried again at the next start


def test_c20_code_search_no_hardcoded_cloud_model_names() -> None:
    """C-20 regression guard: no hardcoded cloud model names remain in gateway/app or gateway/static/console."""
    import re

    gateway_dir = cfg_mod.GATEWAY_DIR
    forbidden_re = re.compile(
        r"\b("
        r"deepseek-flash|deepseek-chat|deepseek-reasoner|"
        r"grok-4[^\s\"'`]*|grok-3[^\s\"'`]*|"
        r"claude-haiku-[^\s\"'`]*|claude-sonnet-[^\s\"'`]*|claude-opus-[^\s\"'`]*|"
        r"glm-4\.[^\s\"'`]*|"
        r"gpt-6[^\s\"'`]*|gpt-4o[^\s\"'`]*|gpt-5[^\s\"'`]*|"
        r"gemini-3\.5[^\s\"'`]*|gemini-3\.8[^\s\"'`]*|gemini-2\.5[^\s\"'`]*|"
        r"text-embedding-004|nomic-embed-text|LIVE_MODELS|ANTHROPIC_DEFAULT_MODEL"
        r")\b"
    )

    hits: list[str] = []
    # Check all Python source under gateway/app (excluding one-time c20_migration.py and docstrings/comments)
    for py_path in sorted((gateway_dir / "app").rglob("*.py")):
        if py_path.name == "c20_migration.py":
            continue
        for lineno, line in enumerate(py_path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("#") or "Handles fast models" in stripped:
                continue
            m = forbidden_re.search(line)
            if m:
                hits.append(f"{py_path.relative_to(gateway_dir)}:{lineno}: {m.group(0)}")

    # Check all new console JS files under gateway/static/console (excluding lang/zh-TW.js deprecation notice)
    for js_path in sorted((gateway_dir / "static" / "console").rglob("*.js")):
        if js_path.name == "zh-TW.js":
            continue
        for lineno, line in enumerate(js_path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("//"):
                continue
            m = forbidden_re.search(line)
            if m:
                hits.append(f"{js_path.relative_to(gateway_dir)}:{lineno}: {m.group(0)}")

    assert hits == [], f"Found remaining hardcoded cloud model names:\n" + "\n".join(hits)
