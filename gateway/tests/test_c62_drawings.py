"""C-62: a drawing is replaced by a whole one or not at all, and an old window does not undo what a newer one did."""
from __future__ import annotations

import io
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psd_tools
import pytest
from art_source import made_up
from fastapi.testclient import TestClient
from PIL import Image

from app.drawings import Drawings
from app.main import create_app
from app.rig_manager import RigManager


def picture(kind: str = "PNG", color: tuple[int, ...] = (120, 180, 255, 255)) -> bytes:
    out = io.BytesIO()
    drawn(color).convert("RGB" if kind == "JPEG" else "RGBA").save(out, kind)
    return out.getvalue()


def drawn(color: tuple[int, ...] = (120, 180, 255, 255)) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    img.paste(Image.new("RGBA", (32, 32), color), (16, 16))
    return img


def files(*names: str, **other: bytes) -> list[Any]:
    return [("files", (n, picture(), "image/png")) for n in names] + [("files", (f"{n}.png", raw, "image/png")) for n, raw in other.items()]


@pytest.fixture
def client() -> Any:
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def mine(client: TestClient) -> dict[str, Any]:
    return client.post("/api/rigs", data={"name": "冬天"}, files=files("00_body.png", "01_face.png")).json()["rig"]


def now(client: TestClient, rig: dict[str, Any]) -> dict[str, Any]:
    return client.get(f"/api/rigs/{rig['avatar_id']}").json()["rig"]


def test_an_old_window_does_not_break_a_new_drawing(client: TestClient, mine: dict[str, Any]) -> None:
    address = f"/api/rigs/{mine['avatar_id']}"
    assert client.post(f"{address}/import", files=files("00_dress.png", "01_head.png")).status_code == 200
    new = now(client, mine)
    late = client.post(address, json={k: mine[k] for k in ("framing", "physics", "layers")})
    assert late.status_code == 400 and "重新載入" in late.json()["detail"]
    assert now(client, mine) == new
    assert client.post(address, json={"framing": {"scale": 2.0}, "layers": new["layers"]}).status_code == 200


@pytest.mark.parametrize("layers", [[None], [], [{"id": "x"}], ["x"]])
def test_layers_that_are_none_change_nothing(client: TestClient, mine: dict[str, Any], layers: list[Any]) -> None:
    assert client.post(f"/api/rigs/{mine['avatar_id']}", json={"layers": layers}).status_code == 400
    assert now(client, mine) == mine


@pytest.mark.parametrize("wrong, says", [(b"", "沒有內容"), (picture("JPEG"), "PNG"), (b"no picture", "PNG"), (picture()[:120], "PNG")])
def test_one_wrong_file_and_the_drawing_stays(client: TestClient, mine: dict[str, Any], wrong: bytes, says: str) -> None:
    r = client.post(f"/api/rigs/{mine['avatar_id']}/import", files=files("00_dress.png", wrong=wrong))
    assert r.status_code == 400 and says in r.json()["detail"] and "wrong.png" in r.json()["detail"]
    assert now(client, mine) == mine


class Layer(SimpleNamespace):
    left = top = 0

    def is_visible(self) -> bool:
        return True

    def is_group(self) -> bool:
        return False

    def has_pixels(self) -> bool:
        return self.pixels

    def composite(self) -> Image.Image:
        if self.broken:
            raise ValueError("unknown compression")
        return drawn()


@pytest.mark.parametrize("pixels, works", [(True, False), (False, True)])
def test_a_layer_that_cannot_be_read_is_not_left_out(client: TestClient, mine: dict[str, Any], monkeypatch: pytest.MonkeyPatch, pixels: bool, works: bool) -> None:
    class Psd(list):
        width = height = 64

    psd = Psd([Layer(name="body", broken=False, pixels=True), Layer(name="face", broken=True, pixels=pixels)])
    monkeypatch.setattr(psd_tools.PSDImage, "open", lambda _f: psd)
    r = client.post(f"/api/rigs/{mine['avatar_id']}/import", files=[("files", ("her.psd", b"x", "application/octet-stream"))])
    if works:  # a layer with only settings has nothing to draw
        assert r.status_code == 200 and [x["name"] for x in now(client, mine)["layers"]] == ["body"]
    else:
        assert r.status_code == 400 and "face" in r.json()["detail"] and now(client, mine) == mine


def test_a_drawing_that_could_not_be_put_back_comes_back_later(client: TestClient, mine: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    real, folder = os.rename, client.app.state.rig_mgr.folder

    def rename(a: Any, b: Any) -> None:
        if os.path.basename(b) == mine["avatar_id"]:
            raise PermissionError(13, "in use")
        real(a, b)

    monkeypatch.setattr(os, "rename", rename)
    r = client.post(f"/api/rigs/{mine['avatar_id']}/import", files=files("00_dress.png"))
    assert r.status_code == 400 and "重新啟動" in r.json()["detail"]
    monkeypatch.setattr(os, "rename", real)
    assert RigManager(folder).get_rig(mine["avatar_id"]) == mine
    assert not list(folder.glob(".backup_*"))


def test_an_old_copy_does_not_replace_the_drawing(client: TestClient, mine: dict[str, Any]) -> None:
    folder = client.app.state.rig_mgr.folder
    (folder / f".backup_{mine['avatar_id']}_0a1b2c3d").mkdir()
    assert RigManager(folder).get_rig(mine["avatar_id"]) == mine


def test_a_download_leaves_what_was_brought_in_meanwhile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rigs, real = RigManager(tmp_path / "rigs"), Path.write_bytes
    here = Drawings(rigs, lambda *_a: None)
    monkeypatch.setattr(here, "missing", lambda: [] if rigs.has_rig("qianwen") else ["qianwen"])

    def write(self: Path, data: bytes) -> int:
        if self.name == "rig.json" and self.parent.name == ".qianwen.new":  # this very moment
            someone = threading.Thread(target=rigs.import_pngs, args=("qianwen", [("mine.png", picture())]), daemon=True)
            someone.start()
            someone.join(5)  # it does not have to wait until all of them are written
        return real(self, data)

    monkeypatch.setattr(Path, "write_bytes", write)
    came: list[str] = []
    here._put(made_up(["qianwen"]), came)
    assert [x["name"] for x in rigs.get_rig("qianwen")["layers"]] == ["mine"] and came == []
    assert not (rigs.folder / ".qianwen.new").exists()
