"""A model on the same computer, seen from Docker, and what is said when nobody answers there (C-75)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import socket
import subprocess
import zipfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config
from app.config import GatewaySettings, omlx_key_for
from app.embeddings import EmbeddingClient
from app.engines.anthropic_engine import normalize_anthropic_base_url
from app.engines.openai_compat_engine import normalize_openai_base_url
from app.host import DOCKER_HOST, beside, connection_advice
from app.main import create_app
from app.memory_store import runs_at_home
from app.model_profiles import ModelProfile, discover_provider_models, is_local_endpoint
from app.usage_billing import detect_billing_provider

GATEWAY = Path(__file__).resolve().parents[1]
SCRIPTS = GATEWAY.parent / "scripts"


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WATCHBOT_IN_CONTAINER", "1")


@pytest.fixture
def nobody() -> str:
    """An address where nothing listens."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}/v1"


def test_which_size_the_speech_models_have_is_left_to_the_service() -> None:
    """On ARM it takes the full ones: the half-sized ones give no sound for many sentences there (C-86)."""
    for place, line in (("docker-compose.yml", "VOICE_CPU_KOKORO_VARIANT=${VOICE_CPU_KOKORO_VARIANT:-}"), ("voice-cpu/.env.example", "VOICE_CPU_KOKORO_VARIANT=")):
        assert [text.strip().removeprefix("- ") for text in (GATEWAY.parent / place).read_text(encoding="utf-8").splitlines() if "KOKORO_VARIANT=" in text] == [line]


def test_the_name_for_the_host_is_the_one_that_compose_adds(docker: None) -> None:
    assert f'"{DOCKER_HOST}:host-gateway"' in (GATEWAY.parent / "docker-compose.yml").read_text(encoding="utf-8")
    assert beside("http://127.0.0.1:11434/v1") == f"http://{DOCKER_HOST}:11434/v1"
    assert beside("https://api.example.com/v1") == "https://api.example.com/v1"


def test_the_host_of_docker_is_not_a_cloud_service() -> None:
    """It was one: memories were not tidied with it on their own, and an address without http:// was asked with https."""
    assert is_local_endpoint(f"{DOCKER_HOST}:11434/v1") and not is_local_endpoint("https://internal.example.com")
    model = ModelProfile(id="here", name="here", llm_provider="openai_compat", llm_preset="custom", llm_base_url=f"http://{DOCKER_HOST}:11434/v1", llm_model="some-model")
    assert runs_at_home(model, GatewaySettings()) and detect_billing_provider(model) == "local"


def test_other_names_that_end_in_internal_can_be_of_a_company() -> None:
    """They were taken for a computer of the user: https became http for a key that was stored, and conversations could be
    tidied there without being asked (GPT, 19th report)."""
    assert not is_local_endpoint("https://team.internal/v1") and not is_local_endpoint("team.internal.")
    assert normalize_openai_base_url("team.internal") == "https://team.internal/v1"
    model = ModelProfile(id="qwen", name="team", llm_provider="openai_compat", llm_preset="custom", llm_base_url="https://team.internal/v1", llm_model="some-model")
    assert not runs_at_home(model, GatewaySettings()) and detect_billing_provider(model) == "openai_compat"


@pytest.mark.parametrize("provider", ["openai_compat", "anthropic"])
@pytest.mark.parametrize("host", ["192.168.1.10:8000", "team.internal", "api.example.com"])
def test_a_key_stays_only_where_it_was_really_sent(provider: str, host: str) -> None:
    """An address without http:// or https:// is completed in the engine. A key that went out with https must not follow to http."""
    complete = {"openai_compat": normalize_openai_base_url, "anthropic": normalize_anthropic_base_url}[provider]
    used = complete(host).split(":")[0]
    with TestClient(create_app()) as client:
        for scheme in ("http", "https"):
            made = client.post("/api/model-profiles", json={"name": "Mine", "llm_provider": provider, "llm_preset": "custom", "llm_base_url": host, "llm_model": "some-model", "llm_api_key": "test-key"}).json()["model_profile"]
            now = client.post(f"/api/model-profiles/{made['id']}", json={"llm_base_url": f"{scheme}://{host}", "llm_api_key": "***"}).json()["model_profile"]
            assert made["llm_api_key_set"] and now["llm_api_key_set"] == (scheme == used)


def test_a_model_without_an_address_gets_the_one_beside_the_gateway(docker: None) -> None:
    with TestClient(create_app()) as client:
        made = client.post("/api/model-profiles", json={"name": "Ollama", "llm_provider": "openai_compat", "llm_preset": "ollama", "llm_model": "some-model"}).json()["model_profile"]
        assert (made["llm_base_url"], made["is_local_endpoint"]) == (f"http://{DOCKER_HOST}:11434/v1", True)


def test_the_list_of_models_is_looked_for_in_the_same_place(docker: None, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    async def get(self, url, **_):
        asked.append(str(url))
        return httpx.Response(200, json={"data": [{"id": "some-model"}]}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    found = asyncio.run(discover_provider_models(settings=GatewaySettings(), provider="openai_compat", preset="ollama"))
    assert found["ok"] and asked == [f"http://{DOCKER_HOST}:11434/v1/models"]


USUAL, IN_DOCKER = "http://127.0.0.1:8000/v1", f"http://{DOCKER_HOST}:8000/v1"


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """What was asked for, and with which key."""
    got: list[tuple[str, str]] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        got.append((str(request.url), request.headers.get("authorization", "").removeprefix("Bearer ")))
        return httpx.Response(200, json={"data": [{"id": "some-model", "index": 0, "embedding": [1.0, 0.0]}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **{k: v for k, v in kw.items() if k != "transport"}))
    return got


@pytest.mark.parametrize(("inside", "url"), [("", USUAL), ("1", IN_DOCKER)])
def test_the_shared_omlx_is_looked_for_beside_the_gateway(monkeypatch: pytest.MonkeyPatch, asked: list, inside: str, url: str) -> None:
    """It was the container itself, where no oMLX can be. Also when the address was emptied."""
    monkeypatch.setenv("WATCHBOT_IN_CONTAINER", inside)
    with TestClient(create_app()) as client:
        assert client.get("/api/config").json()["omlx_base_url"] == url
    for settings in (GatewaySettings(), GatewaySettings(omlx_base_url="")):
        asked.clear()
        assert asyncio.run(discover_provider_models(settings=settings, provider="omlx"))["ok"]
        assert asyncio.run(EmbeddingClient(lambda: settings)._embed_omlx(["a word"], settings)) == [[1.0, 0.0]]
        assert [address for address, _ in asked] == [f"{url}/models", f"{url}/embeddings"]


def test_an_address_that_was_chosen_stays_in_docker(docker: None, monkeypatch: pytest.MonkeyPatch) -> None:
    config.RUNTIME_CONFIG_PATH.write_text(json.dumps({"omlx_base_url": USUAL, "omlx_api_key": "of the mac"}), encoding="utf-8")
    model = ModelProfile(id="own", name="own", llm_provider="omlx", llm_base_url=USUAL, llm_model="some-model")
    with TestClient(create_app()) as client:
        client.post("/api/config", json={"ui_language": "zh-TW"})
        assert client.get("/api/config").json()["omlx_base_url"] == USUAL
        assert omlx_key_for(client.app.state.config_mgr.settings, model.llm_base_url) == "of the mac"
    saved = json.loads(config.RUNTIME_CONFIG_PATH.read_text(encoding="utf-8"))
    assert (saved["omlx_base_url"], saved["omlx_api_key"]) == (USUAL, "of the mac")
    monkeypatch.setenv("OMLX_BASE_URL", "http://192.168.1.10:8000/v1")
    assert GatewaySettings().omlx_base_url == "http://192.168.1.10:8000/v1"


@pytest.mark.parametrize(("inside", "here", "other"), [("", USUAL, IN_DOCKER), ("1", IN_DOCKER, USUAL)])
def test_a_key_for_the_usual_address_goes_there_and_nowhere_else(monkeypatch: pytest.MonkeyPatch, asked: list, inside: str, here: str, other: str) -> None:
    """The container and the computer that runs it are two places."""
    monkeypatch.setenv("WATCHBOT_IN_CONTAINER", inside)
    with TestClient(create_app()) as client:
        client.post("/api/config", json={"omlx_api_key": "of the mac"})  # the address is the one that was there
        for url, key in ((here, "of the mac"), ("", "of the mac"), (other, "not-needed")):
            asked.clear()
            assert client.post("/api/models/discover", json={"provider": "omlx", "base_url": url}).json()["ok"]
            assert asked == [(f"{url or here}/models", key)]
        client.post("/api/config", json={"omlx_base_url": here})
        assert client.get("/api/config").json()["omlx_api_key_set"] is True
        assert client.post("/api/config", json={"omlx_base_url": other}).json()["omlx_api_key_set"] is False


@pytest.mark.parametrize("inside", [False, True])
def test_a_list_of_models_that_nobody_gives(nobody: str, inside: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """“All connection attempts failed” was all that somebody new could read there."""
    if inside:
        monkeypatch.setenv("WATCHBOT_IN_CONTAINER", "1")
    with TestClient(create_app()) as client:
        said = client.post("/api/models/discover", json={"provider": "openai_compat", "preset": "ollama", "base_url": nobody}).json()
        made = client.post("/api/model-profiles", json={"name": "Ollama", "llm_provider": "openai_compat", "llm_preset": "ollama", "llm_base_url": nobody, "llm_model": "some-model"}).json()["model_profile"]
        tested = client.post(f"/api/model-profiles/{made['id']}/test").json()
        client.post("/api/config", json={"ui_language": "en"})
        english = client.post("/api/models/discover", json={"provider": "omlx", "base_url": nobody}).json()
    advice = f"127.0.0.1 在 Docker 中代表容器本身，若服務在同一台主機上執行，請改為 {DOCKER_HOST}" if inside else "請確認服務已啟動，且網址正確"
    assert (said["ok"], said["error"]) == (False, f"無法連線到此服務。{advice}")
    assert (tested["ok"], tested["error"]) == (False, f"無法連線到對話模型。{advice}")
    assert english["error"].startswith("Can’t connect to this service. ") and not re.search("[\u4e00-\u9fff]", english["error"])


def test_only_a_service_that_was_not_reached_comes_with_advice(docker: None) -> None:
    request = httpx.Request("GET", "http://127.0.0.1:1/v1/models")
    assert DOCKER_HOST in connection_advice(httpx.ConnectError("no", request=request))
    assert DOCKER_HOST not in connection_advice(httpx.ConnectError("no", request=httpx.Request("GET", "http://192.168.1.20:1/v1/models")))
    assert connection_advice(httpx.ConnectError("it does not know its request"))
    assert connection_advice(httpx.ReadTimeout("slow", request=request)) == "" == connection_advice(ValueError("something else"))


def test_windows_needs_no_python_of_its_own() -> None:
    script = (SCRIPTS / "windows-python.ps1").read_text(encoding="utf-8-sig")
    get, use = script.index("function Get-Uv"), script.index("Invoke-Uv python install")
    assert re.search(r'\$UvUrl = "https://github\.com/astral-sh/uv/releases/download/\d+\.\d+\.\d+/', script), "always the version that was checked"
    assert re.search(r'\$UvHash = "[0-9a-f]{64}"', script)
    assert get < script.index("Get-FileHash") < script.index("-ne $UvHash") < script.index("ExtractToDirectory") < use, "checked before it runs"


@pytest.mark.skipif(not shutil.which("powershell"), reason="needs Windows PowerShell")
def test_unpacking_needs_no_texts_in_the_language_of_the_user(tmp_path: Path) -> None:
    """C-82: `Expand-Archive` cannot be loaded where Windows has no texts for it in that language, such as English on a Chinese Windows."""
    script = (SCRIPTS / "windows-python.ps1").read_text(encoding="utf-8-sig")
    get = script[script.index("function Get-Uv"):script.index("function Invoke-Uv")]
    folder = tmp_path / "my [new] files"
    folder.mkdir()
    with zipfile.ZipFile(tmp_path / "uv.zip", "w") as z:
        z.writestr("uv.exe", "not a program")
    (tmp_path / "get.ps1").write_text(f"""\ufeff$ErrorActionPreference = "Stop"
function Expand-Archive {{ throw "the module could not be loaded" }}
$Folder = "{folder}"
Set-Location -LiteralPath $Folder
$UvUrl = "http://192.168.1.20/uv.zip"
$UvHash = "{hashlib.sha256((tmp_path / "uv.zip").read_bytes()).hexdigest()}"
function Invoke-WebRequest([switch]$UseBasicParsing, $Uri, $OutFile) {{ [IO.File]::Copy("{tmp_path / "uv.zip"}", (Join-Path $Folder $OutFile)) }}
{get}
Get-Uv $Folder
""", encoding="utf-8")
    ran = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(tmp_path / "get.ps1")], cwd=tmp_path, capture_output=True, text=True, errors="replace", timeout=60)
    assert (folder / ".uv" / "uv.exe").read_text() == "not a program", ran.stdout + ran.stderr
