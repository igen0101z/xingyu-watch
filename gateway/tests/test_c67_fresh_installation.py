"""C-67: what went wrong when somebody followed the guide on a computer that had never seen the program."""
from __future__ import annotations

import socket
import threading
import time

import httpx
import pytest
import uvicorn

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
