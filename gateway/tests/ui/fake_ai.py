"""Stands in for the services on another computer: a chat model, speech recognition and speech."""
from __future__ import annotations

import io
import json
import math
import struct
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def tone(seconds: float) -> bytes:
    """A WAV file with a hum, loud enough to open a mouth."""
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"".join(struct.pack("<h", int(9000 * math.sin(i / 9))) for i in range(int(24000 * seconds))))
    return out.getvalue()


class FakeAI:
    def __init__(self) -> None:
        self.answer = "好呀，我們去散步。"
        self.heard = "今天要不要出門"  # what speech recognition makes of any recording
        self.speech = tone(1.5)
        self.recordings: list[bytes] = []
        self.ready = threading.Event()  # cleared: the model goes on thinking
        self.ready.set()
        self.can_speak = threading.Event()  # cleared: what is said is not spoken yet
        self.can_speak.set()
        self.broken = False
        self.finish = "stop"  # "length": cut off by the limit of the answer
        self.takes_tools = True
        ai = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def give(self, kind: str, body: bytes, status: int = 200) -> None:
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self.give("application/json", b'{"data": [{"id": "a-model"}]}')

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path.endswith("/audio/speech"):
                    ai.can_speak.wait(20)
                    return self.give("audio/wav", ai.speech)
                if self.path.endswith("/audio/transcriptions"):
                    ai.recordings.append(body[body.index(b"RIFF"):])
                    return self.give("application/json", json.dumps({"text": ai.heard}).encode())
                ai.ready.wait(20)
                if ai.broken:
                    return self.give("application/json", b'{"error": "broken"}', 500)
                if not ai.takes_tools and json.loads(body).get("tools"):
                    return self.give("application/json", b'{"error": {"message": "a-model does not support tools"}}', 400)
                if not json.loads(body).get("stream"):
                    return self.give("application/json", json.dumps({"choices": [{"message": {"content": ai.answer}}]}).encode())
                chunks = [{"choices": [{"delta": {"content": c}}]} for c in ai.answer] + [{"choices": [{"delta": {}, "finish_reason": ai.finish}]}]
                self.give("text/event-stream", b"".join(b"data: %s\n\n" % json.dumps(c).encode() for c in chunks) + b"data: [DONE]\n\n")

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}/v1"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.ready.set()
        self.can_speak.set()
        self.http.shutdown()
        self.http.server_close()
