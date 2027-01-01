"""C-72: whichever service somebody sets up first, the character uses it. A calendar's secret address stays here, and the
installers do not begin with a Python that is too old."""
from __future__ import annotations

import json
import re
import traceback
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import mcp_ical_server
from app.main import create_app
from app.mcp_manager import format_mcp_call_result
from app.storage import NotSavedError

GATEWAY = Path(__file__).resolve().parents[1]
DEEPSEEK = {"name": "DeepSeek", "llm_provider": "openai_compat", "llm_preset": "deepseek", "llm_model": "chat", "llm_api_key": "k"}
GEMINI = {"llm_model": "gemini-of-today", "llm_api_key": "k"}


@pytest.fixture()
def client():
    with TestClient(create_app()) as c:
        yield c


def add(client: TestClient, who: str, model: str = "qwen") -> None:
    assert client.post("/api/profiles", json={"template": who, "name": who, "model_profile_id": model}).status_code == 200


def models(client: TestClient) -> dict[str, tuple[str, str]]:
    return {p["id"]: (p["model_profile_id"], p["engine"]) for p in client.get("/api/profiles").json()["profiles"]}


@pytest.mark.new_installation
def test_the_model_that_is_set_up_first_goes_to_everybody(client: TestClient, isolate_gateway_data_dir: Path) -> None:
    add(client, "qianwen")
    add(client, "gpt")
    with client.websocket_connect("/ws/monitor") as page:
        page.receive_json()
        assert client.post("/api/model-profiles/gemini", json=GEMINI).json()["given_to"] == ["qianwen", "gpt"]
        while (msg := page.receive_json())["type"] != "profile_changed":
            pass
        assert [p["model_profile_id"] for p in msg["profiles"]] == ["gemini", "gemini"]
    assert models(client) == {"qianwen": ("gemini", "hybrid"), "gpt": ("gemini", "hybrid")}
    kept = json.loads((isolate_gateway_data_dir / "profiles.json").read_text(encoding="utf-8"))["profiles"]
    assert {p["model_profile_id"] for p in (kept.values() if isinstance(kept, dict) else kept)} == {"gemini"}
    # They have one now, so the next one changes nothing
    assert client.post("/api/model-profiles", json=DEEPSEEK).json()["given_to"] == []
    assert client.post("/api/model-profiles/qwen", json={"llm_model": "local"}).json()["given_to"] == []
    assert set(models(client).values()) == {("gemini", "hybrid")}


@pytest.mark.new_installation
def test_a_model_that_is_added_goes_to_her_as_well_but_not_an_unfinished_one(client: TestClient) -> None:
    add(client, "qianwen")
    assert client.post("/api/model-profiles", json=DEEPSEEK | {"llm_model": "", "llm_api_key": ""}).json()["given_to"] == []
    assert client.post("/api/model-profiles", json={"name": "Muse", "llm_provider": "muse_bridge"}).json()["given_to"] == []  # it has to be paired first
    assert client.post("/api/model-profiles/gemini", json={"name": "G"}).json()["given_to"] == []
    assert models(client) == {"qianwen": ("qwen", "omlx")}
    made = client.post("/api/model-profiles", json=DEEPSEEK | {"id": "mine"}).json()
    assert made["given_to"] == ["qianwen"] and models(client) == {"qianwen": ("mine", "openai_compat")}


def test_somebody_who_waits_for_her_own_model_keeps_it(client: TestClient) -> None:
    """One of the two has a model. The other one is on Gemini, and its key comes later."""
    before = models(client)
    assert before["gemini"][0] == "gemini"
    assert client.post("/api/model-profiles", json=DEEPSEEK).json()["given_to"] == []
    assert models(client) == before


@pytest.mark.new_installation
def test_nobody_gets_another_model_once_somebody_has_answered(client: TestClient) -> None:
    """Later on a model can be without a name for a moment. What was said with it does not go to another service unasked."""
    add(client, "qianwen")
    client.app.state.billing_svc.usage_store.record("qwen", input_tokens=1, output_tokens=1)
    assert client.post("/api/model-profiles/gemini", json=GEMINI).json()["given_to"] == []
    assert client.post("/api/model-profiles", json=DEEPSEEK).json()["given_to"] == []
    assert models(client) == {"qianwen": ("qwen", "omlx")}


@pytest.mark.new_installation
def test_when_it_cannot_be_kept_there_is_no_model_either(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    add(client, "qianwen")

    def full() -> None:
        raise NotSavedError(28, "No space left on device")

    monkeypatch.setattr(client.app.state.profile_mgr, "_save", full)
    assert client.post("/api/model-profiles", json=DEEPSEEK | {"id": "mine"}).status_code == 503
    monkeypatch.undo()
    assert client.app.state.model_mgr.get("mine") is None and models(client) == {"qianwen": ("qwen", "omlx")}


SECRET = "https://calendar.example.com/ical/me/private-SECRET123/basic.ics"


@pytest.mark.parametrize("answer", [503, 404, 301, httpx.ConnectError(f"cannot reach {SECRET}"), httpx.InvalidURL(f"Invalid URL {SECRET}"), httpx.ReadTimeout("")])
def test_what_goes_wrong_with_a_calendar_does_not_say_its_address(monkeypatch: pytest.MonkeyPatch, answer: int | Exception) -> None:
    def get(url: str, **_: object) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, request=httpx.Request("GET", url))

    monkeypatch.setenv("ICAL_URLS", f"工作={SECRET}")
    monkeypatch.setattr(mcp_ical_server, "_CACHE", {})
    monkeypatch.setattr(mcp_ical_server.httpx, "get", get)
    with pytest.raises(RuntimeError) as said:
        mcp_ical_server._load_all_events()
    told = format_mcp_call_result({"content": [{"type": "text", "text": str(said.value)}], "isError": True})
    assert "工作" in told and (str(answer) if isinstance(answer, int) else type(answer).__name__) in told
    assert "SECRET" not in told and "calendar.example.com" not in told
    assert "SECRET" not in "".join(traceback.format_exception(said.value))  # nor does the log


@pytest.mark.parametrize("given, called", [
    (SECRET, "日曆"), (SECRET.replace("https", "HTTPS"), "日曆"), (f"{SECRET}?token=SECRET", "日曆"), (f"{SECRET.replace('https', 'HTTPS')}?token=SECRET", "日曆"),
    (f"{SECRET.replace('https', 'webcal')}?token=SECRET", "日曆"), (f"{SECRET.removeprefix('https://')}?token=SECRET", "日曆"), (f"{SECRET}?next=https://SECRET", "日曆"),
    (f"工作={SECRET}?token=SECRET", "工作"), (f"工作/家 = {SECRET.replace('https', 'Https')}", "工作/家"), (f"={SECRET}", "日曆"),
])
def test_an_address_is_never_taken_for_the_name_of_a_calendar(monkeypatch: pytest.MonkeyPatch, given: str, called: str) -> None:
    """C-73: everything before the first = was the name, unless the address began with a small https://."""
    def get(url: str, **_: object) -> httpx.Response:
        assert "SECRET123" in url
        raise ValueError(f"cannot be used: {url}")

    monkeypatch.setenv("ICAL_URLS", given)
    monkeypatch.setattr(mcp_ical_server, "_CACHE", {})
    monkeypatch.setattr(mcp_ical_server.httpx, "get", get)
    with pytest.raises(RuntimeError) as said:
        mcp_ical_server._load_all_events()
    assert str(said.value) == f"無法讀取「{called}」：ValueError"


def test_the_installers_look_at_the_version_of_python_first() -> None:
    """`asyncio.timeout` came with 3.11. With 3.10 everything can be installed and starts, but nobody gets an answer."""
    linux, shared, windows = ((GATEWAY / name).read_text(encoding="utf-8-sig") for name in ("deploy/install-lxc.sh", "../scripts/windows-python.ps1", "run.ps1"))
    windows = windows.replace('. (Join-Path $RepoDir "scripts\\windows-python.ps1")', shared)  # it loads this file
    version = re.search(r"FROM python:(\d+\.\d+)", (GATEWAY / "Dockerfile").read_text(encoding="utf-8"))[1]
    assert f"sys.version_info < ({version.replace('.', ', ')})" in linux and f'[version]"{version}"' in windows
    for script in (linux, windows):
        assert script.index("version_info") < script.index("-m venv .venv") < script.index("requirements.txt")
        assert f"--python {version} .venv" in script and "UV_PYTHON_INSTALL_DIR" in script and ".python" in script
        assert script.index("-m pip --version") < script.index("-m venv .venv"), "without pip it was interrupted, and is made again (C-73)"
    ignored = (GATEWAY / ".dockerignore").read_text(encoding="utf-8").split()
    assert {".python/", ".uv/"} <= set(ignored)
