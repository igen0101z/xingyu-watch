"""What a new installation has before anything is chosen (B-5), and that an old one keeps what it had."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from app import config
from app.config import ConfigManager, GatewaySettings
from app.main import create_app
from dotenv import dotenv_values
from fastapi.testclient import TestClient


@pytest.mark.new_installation
def test_a_new_installation_has_no_model_no_voice_and_keeps_the_heart_rate_to_itself() -> None:
    with TestClient(create_app()) as client:
        settings = client.get("/api/config").json()
        assert (settings["omlx_llm_model"], settings["shared_voice_provider"], settings["telemetry_enabled"]) == ("", "none", False)
        assert settings["voice_service_configured"] is False
        assert {m["id"]: m["llm_model"] for m in client.get("/api/model-profiles").json()["model_profiles"]} == {"qwen": "", "gemini": ""}


@pytest.mark.new_installation
def test_a_new_installation_asks_nobody_for_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    """There may be no Mac. Nothing was chosen, so there is nobody to ask."""
    asked: list[str] = []

    async def send(self: httpx.AsyncClient, request: httpx.Request, **_: object) -> httpx.Response:
        asked.append(str(request.url))
        raise httpx.ConnectError("nobody is there")

    with TestClient(create_app()) as client:
        monkeypatch.setattr(httpx.AsyncClient, "send", send)
        for model in ("qwen", "gemini"):
            tried = client.post(f"/api/model-profiles/{model}/test").json()
            assert tried["ok"] is False and "尚未選擇模型" in tried["error"]
        memory = client.post("/api/memories", json={"content": "養了一隻貓"}).json()
        kept = next(iter(client.get("/api/memories").json()["memories"]))
        assert memory["ok"] is True and client.patch(f"/api/memories/{kept['id']}", json={"content": "養了兩隻貓"}).status_code == 200
    assert asked == []


def test_docker_does_not_decide_about_the_voice() -> None:
    """What stands there counts as chosen, and an old installation in Docker would lose its voice."""
    assert "SHARED_VOICE_PROVIDER" not in (Path(config.GATEWAY_DIR).parent / "docker-compose.yml").read_text(encoding="utf-8")


def test_the_licence_of_the_files_from_meta_is_beside_them() -> None:
    text = (Path(config.GATEWAY_DIR) / "app/muse_sdk/LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in text and "END OF TERMS AND CONDITIONS" in text


@pytest.mark.new_installation
@pytest.mark.parametrize(("saved", "env", "voice"), [
    ({"bot_name": "x"}, "", "omlx"),  # from before there was a choice
    ({"bot_name": "x"}, "openai_audio", "openai_audio"),
    ({"shared_voice_provider": "none"}, "", "none"),
    ({"shared_voice_provider": "vllm_omni"}, "openai_audio", "vllm_omni"),
    (None, "", "none"),
])
def test_an_old_installation_keeps_its_voice(monkeypatch: pytest.MonkeyPatch, saved: dict | None, env: str, voice: str) -> None:
    if saved is not None:
        config.RUNTIME_CONFIG_PATH.write_text(json.dumps(saved), encoding="utf-8")
    if env:
        monkeypatch.setenv("SHARED_VOICE_PROVIDER", env)
    assert ConfigManager().settings.shared_voice_provider == voice


@pytest.mark.new_installation
def test_an_old_installation_keeps_sending_what_it_sent() -> None:
    """Whoever used it before the default changed has the old one in the file."""
    saved = {"telemetry_enabled": True, "omlx_llm_model": "mine", "shared_voice_provider": "omlx", "memory_embedding_provider": "omlx"}
    config.RUNTIME_CONFIG_PATH.write_text(json.dumps(saved), encoding="utf-8")
    s = ConfigManager().settings
    assert {name: getattr(s, name) for name in saved} == saved


@pytest.mark.new_installation
def test_the_example_for_env_changes_nothing() -> None:
    """`run.ps1` copies it as it is, so an example in it would be used as if somebody had wanted it."""
    values = dotenv_values(Path(config.GATEWAY_DIR) / ".env.example")
    assert GatewaySettings(**{k.lower(): v for k, v in values.items()}) == GatewaySettings()
