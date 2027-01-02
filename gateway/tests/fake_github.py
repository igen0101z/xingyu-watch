"""The place that says which release is the latest (C-79). No test may ask the real one."""
from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class GitHub:
    """`says` is the name of the latest release, or what comes instead of it; `status` other than 200 is an error."""

    def __init__(self) -> None:
        self.says: object = "v0.0.1"
        self.status = 200
        self.asked: list[dict[str, str]] = []  # the headers of every request
        self.wait = 0.0  # seconds before it answers
        self.url = ""


@contextlib.contextmanager
def github() -> Iterator[GitHub]:
    place = GitHub()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            place.asked.append({k.lower(): v for k, v in self.headers.items()} | {"path": self.path})
            says = place.says
            time.sleep(place.wait)
            if self.path == "/moved":  # as after a new name for the repository
                self.send_response(301)
                self.send_header("Location", "/latest")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = says if isinstance(says, bytes) else json.dumps({"tag_name": says, "html_url": "https://example.com/elsewhere", "body": "…"}).encode()
            self.send_response(place.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with contextlib.suppress(OSError):  # whoever asked did not wait, or has heard enough
                self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        place.url = f"http://127.0.0.1:{server.server_port}/latest"
        try:
            yield place
        finally:
            server.shutdown()
