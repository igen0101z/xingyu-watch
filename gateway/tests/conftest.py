from __future__ import annotations

import atexit
import concurrent.futures
import contextlib
import os
import shutil
import tempfile
import threading
from pathlib import Path

# Must run BEFORE importing any `app.*` module so module-level `app = create_app()`
# in `app.main` never reads or writes the real `gateway/data/` directory or local `.env` during collection.
_SESSION_DATA_DIR = Path(tempfile.mkdtemp(prefix="watchbot_pytest_session_")).resolve()
os.environ["WATCHBOT_SKIP_DOTENV"] = "1"
os.environ["WATCHBOT_DATA_DIR"] = str(_SESSION_DATA_DIR)
# What somebody with a Mac has chosen. A new installation has no model, no voice and no search by meaning.
CHOSEN = {"SHARED_VOICE_PROVIDER": "omlx", "OMLX_LLM_MODEL": "local-model", "MEMORY_EMBEDDING_PROVIDER": "omlx"}
os.environ |= CHOSEN
os.environ["WATCHBOT_UPDATES_URL"] = "http://127.0.0.1:9/latest"  # no test may ask GitHub (C-79)
os.environ["WATCHBOT_TAVILY_URL"] = "http://127.0.0.1:9/search"  # nor Tavily (C-40)
atexit.register(lambda: shutil.rmtree(_SESSION_DATA_DIR, ignore_errors=True))

import anyio.from_thread  # noqa: E402
import pytest  # noqa: E402
from starlette.testclient import TestClient as _StarletteTestClient  # noqa: E402
from starlette.testclient import WebSocketTestSession as _WebSocketTestSession  # noqa: E402

from app import (  # noqa: E402
    affection_store,
    clock,
    config,
    lang,
    mcp_manager,
    memory_store,
    model_profiles,
    muse_bridge,
    profiles,
    rig_manager,
    session_store,
    usage_billing,
    voice_profiles,
    watch_pairing,
)
from two_characters import add_two_characters  # noqa: E402

# R4: Production `auth.is_loopback_host()` no longer trusts Starlette's synthetic `"testclient"` /
# `"testserver"` defaults. Patch TestClient's unspecified defaults in pytest to real loopback
# `127.0.0.1` so tests that omit `client`/`base_url` simulate local loopback while explicit
# overrides like `client=("testclient", 50000)` or `base_url="http://evil.example"` pass untouched.
_ORIG_TC_INIT = _StarletteTestClient.__init__
_ORIG_TC_WS_CONNECT = _StarletteTestClient.websocket_connect


def _loopback_default_tc_init(self, app, *args, **kwargs):
    if len(args) < 1 and "base_url" not in kwargs:
        kwargs["base_url"] = "http://127.0.0.1"
    if len(args) < 4 and "client" not in kwargs:
        kwargs["client"] = ("127.0.0.1", 50000)
    return _ORIG_TC_INIT(self, app, *args, **kwargs)


def _loopback_default_ws_connect(self, url, *args, **kwargs):
    if isinstance(url, str) and url.startswith("/"):
        ws_base = str(self.base_url).replace("https://", "wss://", 1).replace("http://", "ws://", 1).rstrip("/")
        url = f"{ws_base}{url}"
    return _ORIG_TC_WS_CONNECT(self, url, *args, **kwargs)


@contextlib.contextmanager
def _one_loop_while_connected(self):
    """Without `with TestClient(app)`, every connection gets an event loop of its own. What one connection sends to another
    then crosses threads, and on a busy computer it is sometimes never noticed: the test waits for ever. So everything that
    happens while a connection is open runs in its loop."""
    if self.portal is not None and not getattr(self, "_loop_users", 0):
        yield self.portal  # `with TestClient(app)`
        return
    if self.portal is None:
        self._loop = anyio.from_thread.start_blocking_portal(**self.async_backend)
        self.portal, self._loop_users = self._loop.__enter__(), 0
    self._loop_users += 1
    try:
        yield self.portal
    finally:
        self._loop_users -= 1
        if not self._loop_users:
            self.portal = None
            self._loop.__exit__(None, None, None)


_StarletteTestClient._portal_factory = _one_loop_while_connected  # type: ignore[method-assign]
_StarletteTestClient.__init__ = _loopback_default_tc_init  # type: ignore[method-assign]
_StarletteTestClient.websocket_connect = _loopback_default_ws_connect  # type: ignore[method-assign]

# Leaving a `websocket_connect()` block cancels the server side right after closing it. A real server is not stopped when
# somebody leaves: it notices that and finishes what it has to do. Here an answer was lost now and then, because it is
# written down only after the last message was sent. So the server side gets the time to come to its end.
_ORIG_WS_INIT = _WebSocketTestSession.__init__
_ORIG_WS_EXIT = _WebSocketTestSession.__exit__


def _ws_init_noticing_the_end(self, app, *args, **kwargs):
    self._at_its_end = threading.Event()

    async def app_with_an_end(scope, receive, send):
        try:
            await app(scope, receive, send)
        finally:
            self._at_its_end.set()

    _ORIG_WS_INIT(self, app_with_an_end, *args, **kwargs)


def _ws_exit_like_a_real_one(self, *args):
    self.close()
    self._at_its_end.wait(5)
    try:
        return _ORIG_WS_EXIT(self, *args)
    except concurrent.futures.CancelledError:  # it did not come to its end. Real errors in the app are not CancelledError
        return None


_WebSocketTestSession.__init__ = _ws_init_noticing_the_end  # type: ignore[method-assign]
_WebSocketTestSession.__exit__ = _ws_exit_like_a_real_one  # type: ignore[method-assign]


add_two_characters(_SESSION_DATA_DIR / "profiles.json")  # for the app that `app.main` makes when it is imported


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """`WATCHBOT_TEST_PART=2/4` runs every fourth test, beginning with the second: CI shares them out among several machines.
    One after the other, so that the slow ones, which stand together, do not all go to the same machine."""
    if not (part := os.environ.get("WATCHBOT_TEST_PART")):
        return
    number, parts = map(int, part.split("/"))
    if not 1 <= number <= parts:
        raise pytest.UsageError(f"WATCHBOT_TEST_PART={part}: there is no such part")
    config.hook.pytest_deselected(items=[item for i, item in enumerate(items) if i % parts != number - 1])
    items[:] = items[number - 1::parts]


@pytest.fixture(autouse=True)
def isolate_gateway_data_dir(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Guarantee every test runs against an isolated temp data directory and never mutates real `gateway/data/`.

    With `@pytest.mark.new_installation` nobody is there yet and nothing is chosen. The language and the time zone are the first ones again as well."""
    lang.use("")
    clock.use("")
    data_dir = tmp_path / "wb_data"
    data_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("WATCHBOT_DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "RUNTIME_CONFIG_PATH", data_dir / "runtime_config.json")

    monkeypatch.setattr(session_store, "DATA_DIR", data_dir)

    monkeypatch.setattr(profiles, "DATA_DIR", data_dir)
    monkeypatch.setattr(profiles, "PROFILES_PATH", data_dir / "profiles.json")
    monkeypatch.setattr(profiles, "VOICES_DIR", data_dir / "voices")

    monkeypatch.setattr(model_profiles, "DATA_DIR", data_dir)
    monkeypatch.setattr(model_profiles, "MODEL_PROFILES_PATH", data_dir / "model_profiles.json")
    monkeypatch.setattr(voice_profiles, "VOICE_PROFILES_PATH", data_dir / "voice_profiles.json")

    monkeypatch.setattr(mcp_manager, "MCP_SERVERS_PATH", data_dir / "mcp_servers.json")
    monkeypatch.setattr(memory_store, "MEMORY_DB_PATH", data_dir / "memory.db")
    monkeypatch.setattr(affection_store, "AFFECTION_DB_PATH", data_dir / "affection.db")
    monkeypatch.setattr(usage_billing, "USAGE_DB_PATH", data_dir / "usage.db")

    monkeypatch.setattr(rig_manager, "DATA_DIR", data_dir)
    monkeypatch.setattr(rig_manager, "RIGS_DIR", data_dir / "rigs")
    monkeypatch.setattr(muse_bridge, "MUSE_DIR", data_dir / "muse")
    monkeypatch.setattr(watch_pairing, "WATCHES_PATH", data_dir / "watches.json")
    if request.node.get_closest_marker("new_installation"):
        for name in CHOSEN:
            monkeypatch.delenv(name, raising=False)
    else:
        for folder in (data_dir, tmp_path):  # some older tests keep the file one folder higher
            add_two_characters(folder / "profiles.json")

    return data_dir
