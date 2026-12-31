"""C-51: a key that was changed in the console stays changed after a restart, although .env still has the old one."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import config
from app.config import ConfigManager, RuntimeConfigUpdate
from app.main import create_app

OLD, NEW = "the-old-key-from-the-env-file", "another-key-in-the-env-file"


@pytest.fixture(autouse=True)
def env_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WATCHBOT_ACCESS_TOKEN", OLD)


def gets_in(key: str) -> bool:
    """After a restart, from another computer."""
    client = TestClient(create_app(), client=("192.168.1.66", 5000), base_url="http://192.168.1.10:18765")
    return client.get("/api/config", headers={"X-WatchBot-Token": key}).status_code == 200


def test_the_old_key_does_not_come_back(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(create_app(), base_url="http://192.168.1.10:18765", headers={"X-WatchBot-Token": OLD})
    made = client.post("/api/auth/generate-token").json()
    assert "env_key_replaced" not in made["config"]
    for _ in range(2):  # also after the second restart, when other settings were saved in between
        assert gets_in(made["token"]) and not gets_in(OLD)
        ConfigManager().update(RuntimeConfigUpdate(omlx_max_tokens=200))
    # who has lost the key puts another one in .env
    monkeypatch.setenv("WATCHBOT_ACCESS_TOKEN", NEW)
    assert gets_in(NEW) and not gets_in(made["token"]) and not gets_in(OLD)


def test_the_key_in_env_counts_while_the_console_has_not_changed_it() -> None:
    ConfigManager().update(RuntimeConfigUpdate(omlx_max_tokens=200))
    saved = json.loads(config.RUNTIME_CONFIG_PATH.read_text(encoding="utf-8"))
    config.RUNTIME_CONFIG_PATH.write_text(json.dumps(saved | {"watchbot_access_token": "from-before-it-was-in-env"}), encoding="utf-8")
    assert gets_in(OLD) and not gets_in("from-before-it-was-in-env")


def test_a_key_that_was_removed_stays_removed() -> None:
    ConfigManager().update(RuntimeConfigUpdate(watchbot_access_token=""))
    assert ConfigManager().settings.watchbot_access_token == ""
    assert not gets_in(OLD) and not gets_in("")  # only from the computer itself


def test_a_damaged_file_still_asks_for_the_key_in_env() -> None:
    ConfigManager().update(RuntimeConfigUpdate(watchbot_access_token="the-key-from-the-console"))
    config.RUNTIME_CONFIG_PATH.write_text("{", encoding="utf-8")
    assert gets_in(OLD)
