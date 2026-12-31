"""Browser tests for the new console. They need Playwright and Chrome, and are skipped where those are missing."""
from __future__ import annotations

import itertools
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from art_source import put_drawing
from two_characters import add_two_characters

from .fake_ai import FakeAI

try:
    from playwright import sync_api
except ImportError:
    if os.environ.get("CI"):
        raise  # CI must run these tests, not skip them unnoticed
    sync_api = None  # the test files skip themselves

GATEWAY = Path(__file__).resolve().parents[2]
SIZES = {"desktop": (1440, 900), "laptop": (1280, 720), "tablet": (900, 1100), "phone": (390, 844)}
# WebGL without a graphics card, for the portraits, and a microphone that beeps
UNSAFE_PORTS = {0, 1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566, *range(6665, 6670), 6679, 6697, 10080}  # Chrome refuses to open these
# When several tests run at the same time (`pytest -n 4`), each worker has ports of its own. A free port from the system
# could be given to two of them: it is only taken once the gateway has started.
PORTS = itertools.count(21000 + 1500 * int("".join(c for c in os.environ.get("PYTEST_XDIST_WORKER", "") if c.isdigit()) or 0))
CHROME = ["--enable-unsafe-swiftshader", "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"]


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """`WATCHBOT_UI_PART=2/4` runs every fourth browser test, beginning with the second: CI shares them out among several
    machines. One after the other, so that the slow ones, which stand together, do not all go to the same machine."""
    if not (part := os.environ.get("WATCHBOT_UI_PART")):
        return
    number, parts = map(int, part.split("/"))
    if not 1 <= number <= parts:
        raise pytest.UsageError(f"WATCHBOT_UI_PART={part}: there is no such part")
    here = [item for item in items if item.path.is_relative_to(Path(__file__).parent)]
    others = {id(item) for i, item in enumerate(here) if i % parts != number - 1}
    config.hook.pytest_deselected(items=[item for item in items if id(item) in others])
    items[:] = [item for item in items if id(item) not in others]


def is_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
        return True


class Server:
    """A real gateway in its own process, with an empty data folder and nothing outside this computer."""

    def __init__(self, data: Path, env: dict[str, str] | None = None) -> None:
        self.data = data
        self.env = env or {}
        self.port = next(p for p in PORTS if p not in UNSAFE_PORTS and is_free(p))
        self.url = f"http://127.0.0.1:{self.port}"
        self.process: subprocess.Popen | None = None

    def start(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("WATCHBOT_", "GEMINI", "OMLX", "OPENAI", "SHARED_VOICE", "MEMORY_"))}
        env |= {"WATCHBOT_DATA_DIR": str(self.data), "WATCHBOT_SKIP_DOTENV": "1", "WATCHBOT_ALLOW_WEB_STDIO_MCP": "1", "UI_LANGUAGE": "zh-TW", "TIMEZONE": "Asia/Taipei", "NO_PROXY": "127.0.0.1", **self.env}
        self.process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(self.port), "--log-level", "warning"],
            cwd=GATEWAY, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(150):
            try:
                urllib.request.urlopen(f"{self.url}/api/health", timeout=1)
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("the gateway did not start")

    def stop(self) -> None:
        if self.process is not None:
            self.process.terminate()
            self.process.wait(timeout=10)

    def api(self, path: str, body: object = None, method: str | None = None) -> dict:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data, method=method, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as res:
            return json.loads(res.read() or b"{}")


@pytest.fixture
def make_server(tmp_path):
    started: list[Server] = []

    def make(*, nobody: bool = False, **env: str) -> Server:
        """With 千問, her drawing, 哈基米 and the services of a Mac, or with `nobody`, like a new installation."""
        data = tmp_path / f"data{len(started)}"
        data.mkdir()
        if not nobody:
            put_drawing(data / "rigs")
            add_two_characters(data / "profiles.json")
            env = {"SHARED_VOICE_PROVIDER": "omlx", "OMLX_LLM_MODEL": "local-model", "MEMORY_EMBEDDING_PROVIDER": "omlx"} | env
        server = Server(data, env)
        server.start()
        started.append(server)
        return server

    yield make
    for server in started:
        server.stop()


@pytest.fixture
def server(make_server) -> Server:
    s = make_server()
    s.api("/api/config", {"memory_embedding_provider": "none", "memory_auto_extract": False})
    return s


@pytest.fixture
def ai():
    """The services that would run on another computer."""
    fake = FakeAI()
    yield fake
    fake.close()


@pytest.fixture(scope="session")
def browser():
    chrome = next(filter(None, map(shutil.which, ("google-chrome", "google-chrome-stable", "chromium", "chrome"))), None)
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch(args=CHROME, **({"executable_path": chrome} if chrome else {"channel": "chrome"}))
        except sync_api.Error as exc:
            if os.environ.get("CI"):
                raise
            pytest.skip(f"Chrome is not available: {exc}")
        yield b
        b.close()


@pytest.fixture
def open_page(browser):
    """Opens the console at a size and theme; the test fails if the page reports any error.

    Portraits stand still unless a test is about them: drawing them without a graphics card slows everything down."""
    pages: list[tuple[object, list[str]]] = []

    def go(server: Server, where: str = "memory", size: str = "desktop", theme: str = "dark", allow: tuple[str, ...] = (), moving: bool = False, locale: str = "zh-TW", zone: str = "Asia/Taipei", first=lambda page: None):
        w, h = SIZES[size]
        context = browser.new_context(locale=locale, timezone_id=zone, viewport={"width": w, "height": h}, has_touch=size in ("tablet", "phone"), is_mobile=size == "phone")
        context.set_default_timeout(8000)
        page = context.new_page()
        for key, value in (("xy.theme", theme), ("xy.motion", "on" if moving else "off")):
            page.add_init_script(f"localStorage.getItem('{key}') || localStorage.setItem('{key}', '{value}')")
        problems: list[str] = []
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.on("console", lambda m: m.type in ("error", "warning") and not any(a in m.text for a in (*allow, "GL Driver Message")) and problems.append(m.text))
        first(page)
        page.goto(f"{server.url}/#{where}")
        pages.append((context, problems))
        page.locator("#app > *").first.wait_for(state="attached")  # its words are loaded after the page itself
        return page

    yield go
    for context, problems in pages:
        context.close()
        assert problems == []
