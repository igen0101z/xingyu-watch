"""The console in a browser, as far as the Gateway sees it (C-49)."""
from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from app.auth import AUTH_COOKIE_NAME, CONSOLE_HEADER


class ConsolePage(TestClient):
    """Signs in with a cookie, says with every request that it is one of our pages, and gets a ticket before it connects.
    Tests that bring the key in a header, or have none, can use `TestClient`."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, headers={CONSOLE_HEADER: "1"}, **kwargs)

    def websocket_connect(self, url: str, *args: Any, **kwargs: Any) -> Any:
        if AUTH_COOKIE_NAME in self.cookies and (answer := self.post("/api/auth/ticket")).status_code == 200:
            url += f"{'&' if '?' in url else '?'}ticket={answer.json()['ticket']}"
        return super().websocket_connect(url, *args, **kwargs)
