"""Drawings for the tests, and what stands in for GitHub: an archive of them and a server that gives it out (B-8)."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import threading
import zipfile
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageDraw

from app.rig_manager import ROLE_DEFAULTS, compute_anchors_and_autofit

HERE = Path(__file__).resolve().parents[1]
REAL = HERE / "data" / "rigs"  # only in the private repository


# where the parts of a face are, about as in the real ones: left, top, width, height
PARTS = {"back_hair": (0.38, 0.07, 0.22, 0.4), "body": (0.36, 0.3, 0.27, 0.66), "face": (0.421, 0.12, 0.141, 0.174), "eyewhite": (0.441, 0.21, 0.1, 0.029), "iris": (0.452, 0.211, 0.078, 0.027), "mouth": (0.484, 0.261, 0.022, 0.008)}


def _layer(shape: str, size: tuple[int, int], color: str) -> bytes:
    picture = Image.new("RGBA", size)
    getattr(ImageDraw.Draw(picture), shape)((0, 0, size[0] - 1, size[1] - 1), fill=color)
    out = io.BytesIO()
    picture.save(out, "PNG")
    return out.getvalue()


def made_up(characters: list[str]) -> dict[str, bytes]:
    """A few circles for each character. Good enough for everything but looks."""
    files = {"LICENSE": b"a licence", "NOTICE": b"who drew them"}
    for i, pid in enumerate(characters):
        colors = {"face": "#ffe8dc", "eyewhite": "#ffffff", "iris": f"hsl({i * 50}, 60%, 40%)", "mouth": "#e0a0a0"}
        layers = []
        for z, (role, (x, y, w, h)) in enumerate(PARTS.items()):
            files[f"{pid}/{role}.png"] = _layer("rectangle" if role == "body" else "ellipse", (round(w * 1024), round(h * 1024)), colors.get(role, f"hsl({i * 50}, 60%, 80%)"))
            layers.append({"id": f"layer_{z:02}", "name": role, "file": f"{role}.png", "role": role, "visible": True, "z_index": z, "x": x, "y": y, "w": w, "h": h, **ROLE_DEFAULTS[role]})
        anchors, framing, physics = compute_anchors_and_autofit(layers, 1024, 1024, pid)
        files[f"{pid}/rig.json"] = json.dumps({"avatar_id": pid, "version": 1, "canvas_w": 1024, "canvas_h": 1024, "anchors": anchors, "framing": framing, "physics": physics, "layers": layers}).encode()
    return files


def drawings_of(characters: list[str]) -> dict[str, bytes]:
    return {str(p.relative_to(REAL).as_posix()): p.read_bytes() for p in REAL.rglob("*") if p.is_file() and p.relative_to(REAL).parts[0] in (*characters, "LICENSE", "NOTICE")}


def put_drawing(folder: Path, name: str = "qianwen", of: str = "qianwen") -> None:
    """The drawing of a character as `name`. The public repository has none, so there it is made of circles."""
    if (REAL / of).is_dir():
        shutil.copytree(REAL / of, folder / name, dirs_exist_ok=True)
        return
    for path, data in made_up([of]).items():
        if path.startswith(of):
            (folder / name).mkdir(parents=True, exist_ok=True)
            (folder / name / path.partition("/")[2]).write_bytes(data)


def listing(files: dict[str, bytes]) -> dict:
    return {"repo": "somebody/art", "version": "v-1", "bytes": sum(map(len, files.values())), "files": {n: hashlib.sha256(d).hexdigest() for n, d in files.items()}}


def archive(files: dict[str, bytes], folder: str = "art-v-1/") -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in files.items():
            z.writestr(folder + name, data)
    return out.getvalue()


class Source:
    def __init__(self) -> None:
        self.data, self.status, self.asked = b"", 200, 0
        self.go = threading.Event()  # while it is cleared, only the first half is given out
        self.go.set()
        self.url = ""


@contextlib.contextmanager
def serve() -> Iterator[Source]:
    source = Source()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            source.asked += 1
            self.send_response(source.status)
            self.end_headers()
            if source.status == 200:
                half = len(source.data) // 2
                self.wfile.write(source.data[:half])
                self.wfile.flush()
                source.go.wait(20)
                with contextlib.suppress(OSError):
                    self.wfile.write(source.data[half:])

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    source.url = f"http://127.0.0.1:{server.server_port}/art.zip"
    try:
        yield source
    finally:
        source.go.set()
        server.shutdown()
        server.server_close()
