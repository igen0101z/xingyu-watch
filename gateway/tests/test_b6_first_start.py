"""B-6: the first start from an image, with an empty data folder and nobody who could sign in yet."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import first_start
from app.config import ConfigManager
from app.main import create_app

GATEWAY = Path(first_start.__file__).resolve().parents[1]


@pytest.fixture()
def image(monkeypatch: pytest.MonkeyPatch) -> None:
    """What the Dockerfile sets."""
    monkeypatch.setenv("WATCHBOT_MAKE_FIRST_KEY", "1")
    monkeypatch.delenv("WATCHBOT_ACCESS_TOKEN", raising=False)


def test_an_image_has_nothing_of_the_user_and_no_drawings() -> None:
    lines = (GATEWAY / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert {"data/", ".env"} <= set(lines) and not [x for x in lines if x.startswith("!")]
    docker = (GATEWAY / "Dockerfile").read_text(encoding="utf-8")
    assert "WATCHBOT_MAKE_FIRST_KEY=1" in docker and [x for x in docker.splitlines() if x.startswith("COPY")] == ["COPY requirements.txt .", "COPY app ./app", "COPY static ./static"]


def test_the_first_start_says_a_key_that_works_from_another_computer(image: None, capsys: pytest.CaptureFixture[str]) -> None:
    client = TestClient(create_app(), client=("192.0.2.7", 40000), base_url="http://192.0.2.1:18765")
    said = capsys.readouterr().out
    key = ConfigManager().settings.watchbot_access_token
    assert len(key) >= 32 and said.count(key) == 1
    assert said.isascii(), "whoever reads the English guide has to understand it (C-67)"
    status = client.get("/api/auth/status").json()
    assert status["token_configured"] and not status["authenticated"] and status["key_in_log"]
    assert client.get("/api/profiles").status_code == 401
    assert client.post("/api/auth/login", json={"token": key}).status_code == 200
    assert client.get("/api/profiles").status_code == 200 and not client.get("/api/auth/status").json()["key_in_log"]

    # the next start keeps the key and does not say it again
    again = TestClient(create_app(), client=("192.0.2.7", 40000), base_url="http://192.0.2.1:18765")
    assert key not in capsys.readouterr().out and ConfigManager().settings.watchbot_access_token == key
    again.app.state.billing_svc.record_usage("qwen", requests=1)
    assert again.get("/api/auth/status").json()["key_in_log"] is False, "somebody who has used it knows the key"


def test_a_key_of_ones_own_is_left_alone(image: None, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WATCHBOT_ACCESS_TOKEN", "my-own-key")
    assert create_app().state.config_mgr.settings.watchbot_access_token == "my-own-key"
    assert "my-own-key" not in capsys.readouterr().out


def test_without_an_image_nothing_is_made(isolate_gateway_data_dir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WATCHBOT_ACCESS_TOKEN", raising=False)
    app = create_app()
    assert app.state.config_mgr.settings.watchbot_access_token == "" and capsys.readouterr().out == ""
    assert not TestClient(app).get("/api/auth/status").json()["key_in_log"]
