"""C-67: what went wrong when somebody followed the guide on a computer that had never seen the program."""
from __future__ import annotations

import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.main import create_app
from app.routes import system


def test_the_address_for_the_watch_has_the_port_that_was_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    """`run.ps1 -Port 18790` said 18765 in the console, and so did a port that was changed in `.env` later."""
    monkeypatch.setattr(system, "get_lan_ips", lambda: ["192.168.1.10"])
    monkeypatch.setenv("WATCHBOT_PORT", "18765")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        said = httpx.get(f"http://127.0.0.1:{port}/api/health", trust_env=False).json()
    finally:
        server.should_exit = True
        thread.join(10)
    assert said["watch_ws_urls"] == [f"ws://192.168.1.10:{port}/ws/watch"] and said["web_urls"] == [f"http://192.168.1.10:{port}"]


SPEECH = {"shared_voice_provider": "openai_audio", "shared_voice_asr_base_url": "http://10.0.0.5:8880/v1"}


@pytest.mark.new_installation
def test_nobody_is_asked_about_voices_before_there_are_any() -> None:
    """The first speech service said that the voices of some characters would change."""
    with TestClient(create_app()) as client:
        models = {
            "shared": {"voice_pipeline": "shared_omlx"},
            "own": {"voice_pipeline": "openai_audio", "voice_base_url": "http://10.0.0.6:8880/v1"},
            "empty": {"voice_pipeline": "openai_audio"},
            "live": {"voice_pipeline": "gemini_live", "llm_provider": "gemini"},
        }
        ids = {}
        for name, more in models.items():
            made = client.post("/api/model-profiles", json={"name": name, "llm_provider": "openai_compat", "llm_model": "m", "llm_base_url": "http://10.0.0.5:8000/v1", **more}).json()["model_profile"]
            assert made["voice_pipeline"] == more["voice_pipeline"]
            ids[name] = made["id"]
            assert client.post("/api/profiles", json={"id": f"with_{name}", "name": name, "model_profile_id": made["id"], "language_mode": "zh"}).status_code == 200

        def asked(**params: str) -> set[str]:
            told = client.get("/api/voice-service/switch-impact", params={"target_provider": "openai_audio", **params}).json()
            assert told["provider"] == "openai_audio" and told["will_affect"] is bool(told["affected_characters"])
            return {who["profile_id"] for who in told["affected_characters"]}

        def of(name: str) -> set[str]:
            return asked(scope="model_profile", model_profile_id=ids[name])

        assert asked(scope="shared") == set()
        assert of("shared") == of("empty") == set()
        assert of("own") == {"with_own"} and of("live") == {"with_live"}  # they have one: of their own service, and of Gemini

        client.post("/api/config", json={"backup_voice_provider": "openai_audio", "backup_voice_asr_base_url": "http://10.0.0.7:8880/v1"})
        assert asked(scope="shared") == set()  # the backup is used only when there is a main service, and it is away

        client.post("/api/config", json={"shared_voice_provider": "openai_audio"})
        assert asked(scope="shared") == set()  # chosen, but without an address
        client.post("/api/config", json=SPEECH)
        assert asked(scope="shared") == of("shared") == {"with_shared"}
