"""Whoever sets this up for the first time gets on, or reads what is wrong (C-60)."""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_c11_voice_cpu_and_text_only import _load_voice_cpu_test_app

from app.main import create_app
from app.routes import models, system

OPENAI = "https://api.openai.com/v1"


def test_the_addresses_of_a_container_are_not_offered_to_a_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(create_app()) as client:
        assert client.get("/api/health").json()["in_container"] is False
        monkeypatch.setenv("WATCHBOT_IN_CONTAINER", "1")
        monkeypatch.setattr(system.socket, "gethostname", lambda: "0123456789ab")
        monkeypatch.setattr(system.socket, "getaddrinfo", lambda *_: [(2, 1, 6, "", ("10.0.0.2", 0))])
        here = client.get("/api/health").json()
        assert (here["in_container"], here["lan_ips"], here["watch_ws_urls"], here["web_urls"]) == (True, [], [], [])
        client.post("/api/config", json={"watchbot_public_url": "wss://bot.example.com/ws/watch"})
        assert client.get("/api/health").json()["watch_ws_urls"] == ["wss://bot.example.com/ws/watch"]


@pytest.mark.parametrize("wrong", ["https://", "ftp://bot.example.com", "wss:///ws/watch"])
def test_an_outside_address_that_is_none_does_not_erase_the_one_there(wrong: str) -> None:
    with TestClient(create_app()) as client:
        client.post("/api/config", json={"watchbot_public_url": "wss://bot.example.com"})
        refused = client.post("/api/config", json={"watchbot_public_url": wrong})
        assert refused.status_code == 400 and "外網網址格式錯誤" in refused.json()["detail"]
        assert client.get("/api/config").json()["watchbot_public_url"] == "wss://bot.example.com/ws/watch"
        assert client.post("/api/config", json={"watchbot_public_url": ""}).status_code == 200  # taking it out is something else
        assert client.get("/api/config").json()["watchbot_public_url"] == ""


def test_the_image_says_that_it_is_a_container() -> None:
    assert "WATCHBOT_IN_CONTAINER=1" in (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(encoding="utf-8")


def test_a_refusal_says_whether_there_is_a_key_at_all() -> None:
    app = create_app()
    with TestClient(app, client=("192.168.1.20", 50000), base_url="http://192.168.1.10:18765") as other:
        assert other.get("/api/ready").json()["token_configured"] is False  # so there is nothing to sign in with
        with TestClient(app) as here:
            here.post("/api/config", json={"watchbot_access_token": "a-key-that-is-long-enough"})
        refused = other.get("/api/ready")
        assert refused.status_code == 401 and refused.json()["token_configured"] is True


@pytest.mark.parametrize("which", ["shared", "backup"])
def test_models_for_speech_are_listed_with_the_stored_key(which: str, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str, str]] = []

    async def discover(**request):
        asked.append((request["base_url"], request["api_key"]))
        return {"ok": True, "models": []}

    monkeypatch.setattr(models, "discover_provider_models", discover)

    def key_for(part: str, base_url: str) -> str:
        client.post("/api/models/discover", json={"provider": "openai_compat", "base_url": base_url, "api_key": "***", "category": part, "target": f"{which}_voice_{part}"})
        return asked.pop()[1]

    with TestClient(create_app()) as client:
        # the address stays empty, as the page suggests, and one key is enough for both
        client.post("/api/config", json={f"{which}_voice_provider": "openai_audio", f"{which}_voice_asr_api_key": "sk-one-for-both"})
        assert key_for("asr", OPENAI) == key_for("tts", OPENAI) == "sk-one-for-both"
        assert key_for("asr", "https://somewhere.example/v1") == key_for("tts", "https://somewhere.example/v1") == ""
        client.post("/api/config", json={f"{which}_voice_asr_base_url": "http://10.0.0.5:9000/v1", f"{which}_voice_asr_api_key": "sk-at-home"})
        assert key_for("tts", "http://10.0.0.5:9000/v1") == "sk-at-home"
        assert key_for("asr", OPENAI) == key_for("tts", OPENAI) == ""
        # only this kind of service means OpenAI when the address is empty
        client.post("/api/config", json={f"{which}_voice_provider": "vllm_omni", f"{which}_voice_asr_base_url": "", f"{which}_voice_asr_api_key": "sk-of-another"})
        assert key_for("asr", OPENAI) == ""


# ---- the voice service that was installed with some of its parts ----


@pytest.fixture
def voice_cpu(monkeypatch: pytest.MonkeyPatch):
    """A Gateway that talks to voice-cpu, and what was installed there."""
    service, backend = _load_voice_cpu_test_app()
    missing = service.routes[-1].endpoint.__globals__["ComponentUnavailableError"]
    installed = {"asr", "zh", "ja"}
    speak, listen = backend.synthesize, backend.transcribe

    def synthesize(text: str, **more):
        language = more["language_hint"] or "zh"
        if language not in installed and not (language == "en" and installed & {"zh", "ja"}):
            raise missing("尚未安裝", language)
        return speak(text, **more)

    def transcribe(audio: bytes, **more):
        if "asr" not in installed:
            raise missing("尚未安裝", "asr")
        return listen(audio, **more)

    backend.synthesize, backend.transcribe = synthesize, transcribe
    app = create_app()
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=service), base_url="http://voice-cpu.local")
    monkeypatch.setattr(app.state.voice_service, "_get_http_client", lambda: http)
    with TestClient(app) as client:
        client.post("/api/config", json={"shared_voice_provider": "openai_audio", "shared_voice_asr_base_url": "http://voice-cpu.local/v1"})
        yield client, installed, backend


def speaks(client: TestClient, language: str) -> None:
    active = client.get("/api/profiles").json()["active_id"]
    assert client.post(f"/api/profiles/{active}", json={"language_mode": language}).status_code == 200


def test_the_voice_test_speaks_the_language_of_the_character(voice_cpu) -> None:
    client, installed, backend = voice_cpu
    for language, words, model in (("zh", "語音測試", "zh"), ("ja", "音声テスト", "ja"), ("en", "voice test", "ja")):  # its Japanese model has the better English voices
        speaks(client, language)
        done = client.post("/api/test-voice-service").json()
        assert done["ok"] is True and words in done["sample_text"]
        assert backend.tts_requests[-1]["lang"] == model


def test_the_voice_test_says_which_part_is_missing(voice_cpu) -> None:
    client, installed, _ = voice_cpu
    speaks(client, "ja")
    installed -= {"zh"}
    assert client.post("/api/test-voice-service").json()["ok"] is True  # what the installer calls 「只用日文對話」
    speaks(client, "zh")
    assert client.post("/api/test-voice-service").json()["error"] == "語音合成（TTS）失敗：語音服務未安裝中文"
    installed ^= {"zh", "ja", "asr"}
    assert client.post("/api/test-voice-service").json()["error"] == "語音辨識（ASR）失敗：語音服務未安裝語音辨識"
    speaks(client, "ja")
    assert client.post("/api/test-voice-service").json()["error"] == "語音合成（TTS）失敗：語音服務未安裝日語"


@pytest.mark.new_installation
def test_without_a_character_any_installed_language_will_do(voice_cpu) -> None:
    client, installed, backend = voice_cpu
    assert client.get("/api/profiles").json()["active_id"] == ""
    installed -= {"zh"}
    done = client.post("/api/test-voice-service").json()
    assert done["ok"] is True and "音声テスト" in done["sample_text"]
    installed.clear()
    assert client.post("/api/test-voice-service").json()["ok"] is False
