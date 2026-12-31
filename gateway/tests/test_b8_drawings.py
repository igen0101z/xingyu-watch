"""B-8: the drawings come from a public repository of their own, after somebody agreed to their licence. Without them everything works."""
from __future__ import annotations

import io
import json
import time
import tracemalloc
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import drawings
from app.main import create_app

from art_source import Source, archive, listing, made_up, serve

pytestmark = pytest.mark.new_installation
WHO = list(json.loads((Path(drawings.__file__).parent / "character_defaults.json").read_text(encoding="utf-8")))


@pytest.fixture()
def source(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Source]:
    files = made_up(WHO)
    (tmp_path / "drawings.json").write_text(json.dumps(listing(files)), encoding="utf-8")
    monkeypatch.setattr(drawings, "LIST", tmp_path / "drawings.json")
    drawings.wanted.cache_clear()
    with serve() as s:
        s.data, s.files = archive(files), files
        monkeypatch.setenv("WATCHBOT_DRAWINGS_URL", s.url)
        yield s
    drawings.wanted.cache_clear()


@pytest.fixture()
def client(source: Source) -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


def wait(client: TestClient, *states: str) -> dict:
    for _ in range(200):
        if (now := client.get("/api/drawings").json())["state"] in states:
            return now
        time.sleep(0.05)
    raise AssertionError(now)


def test_nothing_is_fetched_before_somebody_agrees(client: TestClient, source: Source) -> None:
    now = client.get("/api/drawings").json()
    assert now["state"] == "missing" and now["bytes"] > 1000 and now["notice_url"] == "https://github.com/somebody/art/blob/v-1/NOTICE"
    with client.websocket_connect("/ws/monitor") as page:
        assert page.receive_json()["drawings"]["state"] == "missing"
    assert client.get("/api/rigs").json() == {"rigs": {}} and source.asked == 0


def test_the_drawings_come_and_the_pages_and_the_watch_hear_of_it(client: TestClient, source: Source) -> None:
    client.post("/api/profiles", json={"template": "glm", "name": "狐子", "model_profile_id": "qwen"})
    source.go.clear()
    with client.websocket_connect("/ws/monitor") as page, client.websocket_connect("/ws/watch") as watch:
        assert client.post("/api/drawings").json()["state"] == "loading"
        assert client.post("/api/drawings").json()["state"] == "loading"  # pressed twice
        while (msg := page.receive_json())["type"] != "drawings" or not msg["drawings"]["done"]:
            pass
        assert 0 < msg["drawings"]["done"] < msg["drawings"]["bytes"]
        source.go.set()
        came = set()
        while (msg := page.receive_json())["type"] != "drawings" or msg["drawings"]["state"] != "ready":
            came |= {msg["avatar_id"]} if msg["type"] == "rig_updated" else set()
        assert came == set(WHO)
        while watch.receive_json()["type"] != "rig_updated":
            pass
    found = client.get("/api/rigs").json()["rigs"]
    assert set(found) == set(WHO) and found["glm"]["name"] == "狐子" and found["glm"]["used_by"] == ["glm"] and all(r["builtin"] for r in found.values())
    folder = client.app.state.rig_mgr.folder
    assert client.get("/api/rigs/glm/face.webp").status_code == 200
    assert {p.name for p in folder.iterdir()} == {*WHO, "LICENSE", "NOTICE"} and source.asked == 1
    client.post("/api/drawings")
    assert wait(client, "ready") and source.asked == 1  # they are here


def test_what_was_changed_here_stays(client: TestClient, source: Source) -> None:
    folder = client.app.state.rig_mgr.folder
    (folder / "gpt").mkdir()
    (folder / "gpt" / "rig.json").write_bytes(source.files["gpt/rig.json"].replace(b'"version": 1', b'"version": 77'))
    (folder / ".glm.new").mkdir()  # one that was cut off
    client.post("/api/drawings")
    wait(client, "ready")
    assert client.get("/api/rigs").json()["rigs"]["gpt"]["version"] == 77 and not (folder / "gpt" / "face.png").exists() and not (folder / ".glm.new").exists()


@pytest.mark.parametrize("trouble", ["gone", "nobody answers", "not an archive", "another file", "one is missing"])
def test_when_they_cannot_be_had_everything_else_works(client: TestClient, source: Source, monkeypatch: pytest.MonkeyPatch, trouble: str) -> None:
    whole = source.data
    if trouble == "gone":
        source.status = 404
    elif trouble == "nobody answers":
        monkeypatch.setenv("WATCHBOT_DRAWINGS_URL", "http://127.0.0.1:9/art.zip")
    elif trouble == "not an archive":
        source.data = b"<html>This repository is not available</html>"
    elif trouble == "another file":
        source.data = archive({**source.files, "grok/face.png": b"something else"})
    else:
        source.data = archive({n: d for n, d in source.files.items() if n != "gpt/rig.json"})
    client.post("/api/drawings")
    wait(client, "failed")
    assert client.get("/api/rigs").json() == {"rigs": {}} and list(client.app.state.rig_mgr.folder.iterdir()) == []

    names = {t["id"]: t["name"] for t in client.get("/api/templates").json()["templates"]}
    assert list(names) == WHO  # everybody can still be chosen
    made = client.post("/api/profiles", json={"template": "gpt", "name": names["gpt"], "model_profile_id": "qwen"}).json()["profile"]
    assert made["avatar_id"] == "gpt" and client.get("/api/profiles").json()["active_id"] == "gpt"
    assert TestClient(create_app()).get("/api/profiles").json()["active_id"] == "gpt"  # and after the next start

    source.status, source.data = 200, whole
    monkeypatch.setenv("WATCHBOT_DRAWINGS_URL", source.url)
    client.post("/api/drawings")
    wait(client, "ready")
    assert client.get("/api/rigs").json()["rigs"]["gpt"]["used_by"] == ["gpt"]


def test_a_file_that_is_much_bigger_than_it_says(source: Source) -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in {**source.files, "gpt/rig.json": b"\0" * 60_000_000}.items():
            z.writestr(f"art/{name}", content)
    data = bytearray(out.getvalue())
    entry = data.rfind(b"PK\x01\x02", 0, data.rfind(b"art/gpt/rig.json"))
    data[entry + 24:entry + 28] = (1000).to_bytes(4, "little")
    packed = bytes(data)
    tracemalloc.start()
    try:
        with pytest.raises((ValueError, zipfile.BadZipFile)):
            drawings.checked(packed)
        assert tracemalloc.get_traced_memory()[1] < 20_000_000
    finally:
        tracemalloc.stop()


def test_the_disk_is_full_after_the_second_one(client: TestClient, source: Source, monkeypatch: pytest.MonkeyPatch) -> None:
    client.post("/api/profiles", json={"template": WHO[1], "name": "她", "model_profile_id": "qwen"})
    write = Path.write_bytes

    def full(self: Path, data: bytes) -> int:
        if f".{WHO[2]}.new" in str(self):
            raise OSError(28, "No space left on device")
        return write(self, data)

    monkeypatch.setattr(Path, "write_bytes", full)
    with client.websocket_connect("/ws/monitor") as page, client.websocket_connect("/ws/watch") as watch:
        client.post("/api/drawings")
        came = []
        while (msg := page.receive_json())["type"] != "drawings" or msg["drawings"]["state"] != "failed":
            came += [msg["avatar_id"]] if msg["type"] == "rig_updated" else []
        assert came == WHO[:2]  # these are here, and are shown at once
        while (msg := watch.receive_json())["type"] != "rig_updated":
            pass
        assert msg["avatar_id"] in WHO[:2]
    monkeypatch.setattr(Path, "write_bytes", write)
    client.post("/api/drawings")
    wait(client, "ready")
    assert set(client.get("/api/rigs").json()["rigs"]) == set(WHO)


def test_nothing_else_in_the_archive_is_read(client: TestClient, source: Source, tmp_path: Path) -> None:
    source.data = archive({**source.files, "../../../outside.txt": b"x", "somebody/rig.json": b"{}"})
    client.post("/api/drawings")
    wait(client, "ready")
    assert set(client.get("/api/rigs").json()["rigs"]) == set(WHO) and not list(tmp_path.rglob("outside.txt"))


def test_a_version_without_an_address_does_not_offer_them(source: Source, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "drawings.json").write_text(json.dumps({**drawings.wanted(), "repo": ""}), encoding="utf-8")
    drawings.wanted.cache_clear()
    monkeypatch.delenv("WATCHBOT_DRAWINGS_URL")
    with TestClient(create_app()) as client:
        assert client.post("/api/drawings").json()["state"] == "none" and source.asked == 0


def test_the_list_of_this_version_is_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    drawings.wanted.cache_clear()
    monkeypatch.delenv("WATCHBOT_DRAWINGS_URL", raising=False)
    files = drawings.wanted()["files"]
    assert drawings.ids() and set(drawings.ids()) == set(WHO) and all(f"{i}/rig.json" in files for i in WHO) and {"LICENSE", "NOTICE"} <= set(files)
    assert drawings.address() == f"https://github.com/igen0101z/xingyu-watch-art/archive/refs/tags/{drawings.wanted()['version']}.zip"
