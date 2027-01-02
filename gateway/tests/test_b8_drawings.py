"""B-8: the drawings come from a public repository of their own, after somebody agreed to their licence. Without them everything works."""
from __future__ import annotations

import errno
import io
import json
import os
import shutil
import threading
import time
import tracemalloc
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import drawings
from app.main import create_app
from app.rig_manager import is_drawing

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
    """It is ready as soon as no drawing is missing, and only then cleans up. What comes next looks at both."""
    for _ in range(200):
        now, task = client.get("/api/drawings").json(), client.app.state.drawings._task
        if now["state"] in states and (task is None or task.done()):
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
    put(folder, source, "gpt")
    (folder / "gpt" / "rig.json").write_bytes(source.files["gpt/rig.json"].replace(b'"version": 1', b'"version": 77'))
    (folder / ".glm.new").mkdir()  # one that was cut off
    client.post("/api/drawings")
    wait(client, "ready")
    assert client.get("/api/rigs").json()["rigs"]["gpt"]["version"] == 77 and not (folder / ".glm.new").exists()


def put(folder: Path, source: Source, who: str) -> None:
    for name, content in source.files.items():
        if name.startswith(f"{who}/"):
            (folder / who).mkdir(exist_ok=True)
            (folder / name).write_bytes(content)


# what stands in a rig.json in place of its layers
NO_LAYERS = [None, [], {}, "face.png", 1, [None], ["face.png"], [{}], [{"file": ""}], [{"file": None}], [{"id": "layer_00", "role": "face"}]]


@pytest.mark.parametrize("rig", [None, [1], "x", {}, *({"layers": layers} for layers in NO_LAYERS)])
def test_what_is_no_drawing(rig: Any) -> None:
    assert not is_drawing(rig)
    assert is_drawing({"layers": [{"file": "face.png"}]})


@pytest.mark.parametrize("layers", [None, [None], [{"id": "layer_00", "role": "face"}]])
def test_a_broken_drawing_breaks_nothing_else(client: TestClient, source: Source, layers: Any) -> None:
    client.post("/api/drawings")
    wait(client, "ready")
    rigs, rig = client.app.state.rig_mgr, json.loads(source.files["gpt/rig.json"])
    own = rigs.import_pngs("moon", [("own.png", source.files["glm/face.png"])])
    for who, was in (("gpt", rig), ("moon", own)):
        (rigs.folder / who / "rig.json").write_text(json.dumps(was | {"layers": layers}), encoding="utf-8")
    assert set(client.get("/api/rigs").json()["rigs"]) == set(WHO) - {"gpt"}
    for address in ("/ws/monitor", "/ws/watch"):
        with client.websocket_connect(address) as ws:
            assert set(ws.receive_json()["rigs"]) == set(WHO) - {"gpt"}
    for who in ("gpt", "moon"):
        assert client.get(f"/api/rigs/{who}").json() == {"exists": False, "avatar_id": who, "rig": None}
        assert client.get(f"/api/rigs/{who}/face.webp").status_code == 404
        assert client.post(f"/api/rigs/{who}", json={"framing": {"scale": 2}}).status_code == 404
    assert client.get("/api/drawings").json()["state"] == "missing"


@pytest.mark.parametrize("damage", ["cut off", "not a rig", "nothing in it", "a layer is gone", "a layer is empty", "moved, and a layer is gone", "no layers"])
def test_a_damaged_one_can_be_downloaded_again(client: TestClient, source: Source, damage: str) -> None:
    client.post("/api/drawings")
    wait(client, "ready")
    gpt = client.app.state.rig_mgr.folder / "gpt"
    client.get("/api/rigs/gpt/face.webp")
    rig = json.loads((gpt / "rig.json").read_text(encoding="utf-8"))
    broken = {"cut off": '{"avatar_id": "gpt", "lay', "not a rig": "[1]", "nothing in it": "{}", "no layers": json.dumps(rig | {"layers": None, "anchors": "x", "framing": {"scale": 9}})}
    if damage == "moved, and a layer is gone":
        rig["framing"]["scale"] = 2.5
        (gpt / "rig.json").write_text(json.dumps(rig), encoding="utf-8")
    if damage in broken:
        (gpt / "rig.json").write_text(broken[damage], encoding="utf-8")
    elif damage == "a layer is empty":  # a power cut can leave that
        (gpt / "face.png").write_bytes(b"")
    else:
        (gpt / "face.png").unlink()
    assert client.get("/api/drawings").json()["state"] == "missing"
    others = {p: p.stat().st_mtime_ns for p in gpt.parent.rglob("*") if p.is_file() and p.parent.name not in ("gpt", "rigs")}
    with client.websocket_connect("/ws/monitor") as page:
        client.post("/api/drawings")
        came = []
        while (msg := page.receive_json())["type"] != "drawings" or msg["drawings"]["state"] != "ready":
            came += [msg] if msg["type"] == "rig_updated" else []
    assert [m["avatar_id"] for m in came] == ["gpt"] and came[0]["version"] > rig["version"], "what was kept of the damaged one is old"
    now = json.loads((gpt / "rig.json").read_text(encoding="utf-8"))
    assert now | {"version": 1} == rig | {"version": 1}, "what was moved in the workshop stays moved"
    assert all((gpt.parent / n).read_bytes() == c for n, c in source.files.items() if n.startswith("gpt/") and not n.endswith("rig.json"))
    assert {p: p.stat().st_mtime_ns for p in others} == others
    assert not [p.name for p in gpt.parent.iterdir() if p.name.startswith(".")]


@pytest.mark.parametrize("damage", ["cut off", "no layers", "a layer is gone"])
def test_what_somebody_put_next_to_ours_stays(client: TestClient, source: Source, damage: str) -> None:
    """A PSD, notes, older ones. 0.9.1 never replaced such a folder, so they were safe there. They are not even touched: a copy can
    fill the disk, and misses what is saved meanwhile."""
    client.post("/api/drawings")
    wait(client, "ready")
    gpt = client.app.state.rig_mgr.folder / "gpt"
    rig = json.loads((gpt / "rig.json").read_text(encoding="utf-8"))
    rig["framing"]["scale"] = 2.22
    was = json.dumps(rig | ({"layers": []} if damage == "no layers" else {}))[: 300 if damage == "cut off" else None]
    (gpt / "rig.json").write_text(was, encoding="utf-8")
    own = {"gpt.psd": b"8BPS", "notes.txt": b"colours", "before/face.png": b"an older face"}
    for name, content in own.items():
        (gpt / name).parent.mkdir(exist_ok=True)
        (gpt / name).write_bytes(content)
    same = {name: ((gpt / name).stat().st_ino, (gpt / name).stat().st_mtime_ns) for name in own}
    if damage == "a layer is gone":
        (gpt / "face.png").unlink()

    client.post("/api/drawings")
    wait(client, "ready")
    assert {name: (gpt / name).read_bytes() for name in own if (gpt / name).is_file()} == own
    assert {name: ((gpt / name).stat().st_ino, (gpt / name).stat().st_mtime_ns) for name in own} == same
    assert (gpt / "face.png").read_bytes() == source.files["gpt/face.png"] and set(client.get("/api/rigs").json()["rigs"]) == set(WHO)
    kept = [p.read_text(encoding="utf-8") for p in gpt.glob("rig.json.corrupt-*")]
    assert kept == ([] if damage == "a layer is gone" else [was])  # what was moved can be read there


def test_a_folder_in_capitals_is_repaired_too(client: TestClient, source: Source) -> None:
    client.post("/api/drawings")
    wait(client, "ready")
    rigs = client.app.state.rig_mgr.folder
    (rigs / "gpt").rename(rigs / "GPT")
    (rigs / "GPT" / "face.png").unlink()
    client.post("/api/drawings")
    wait(client, "ready")
    assert (rigs / "GPT" / "face.png").read_bytes() == source.files["gpt/face.png"]
    assert sorted(p.name for p in rigs.iterdir() if p.is_dir()) == sorted({*WHO, "GPT"} - {"gpt"})


@pytest.mark.parametrize("fails", ["the picture", "the copy of rig.json", "rig.json"])
def test_when_it_cannot_be_repaired_the_next_try_can(client: TestClient, source: Source, monkeypatch: pytest.MonkeyPatch, fails: str) -> None:
    client.post("/api/drawings")
    wait(client, "ready")
    gpt = client.app.state.rig_mgr.folder / "gpt"
    (gpt / "gpt.psd").write_bytes(b"8BPS")
    (gpt / "face.png").unlink()
    (gpt / "rig.json").write_text("{", encoding="utf-8")

    def full(*args: Any, **more: Any) -> Any:
        raise OSError(errno.ENOSPC, "No space left on device")

    replace, name = os.replace, "face.png" if fails == "the picture" else "rig.json"
    with monkeypatch.context() as m:
        if fails == "the copy of rig.json":
            m.setattr(shutil, "copyfileobj", full)
        else:
            m.setattr(os, "replace", lambda a, b: full() if Path(b) == gpt / name else replace(a, b))
        client.post("/api/drawings")
        wait(client, "failed")
    assert (gpt / "gpt.psd").read_bytes() == b"8BPS" and (gpt / "rig.json").read_text(encoding="utf-8") == "{"

    (gpt / "gpt.psd").write_bytes(b"8BPS, and more of it")
    client.post("/api/drawings")
    wait(client, "ready")
    assert (gpt / "gpt.psd").read_bytes() == b"8BPS, and more of it" and len(list(gpt.glob("rig.json.corrupt-*"))) == 1
    assert json.loads((gpt / "rig.json").read_text(encoding="utf-8"))["layers"] and (gpt / "face.png").read_bytes() == source.files["gpt/face.png"]
    assert not [p.name for p in gpt.parent.iterdir() if p.name.startswith(".")]


@pytest.mark.parametrize("damage", ["cut off", "a layer is gone", "all are gone", "a layer with the name of ours is gone"])
def test_an_own_one_is_never_replaced(client: TestClient, source: Source, damage: str) -> None:
    """Somebody brought in other pictures for a character that comes with the program."""
    client.post("/api/drawings")
    wait(client, "ready")
    gpt = client.app.state.rig_mgr.folder / "gpt"
    other = source.files["glm/face.png"]
    layers = json.loads((gpt / "rig.json").read_text(encoding="utf-8"))["layers"]
    if damage != "a layer with the name of ours is gone":
        (gpt / "face.png").rename(gpt / "00_face.png")
        layers = [x | ({"file": "00_face.png"} if x["file"] == "face.png" else {}) for x in layers]
    for picture in gpt.glob("*.png"):
        picture.write_bytes(other)
    (gpt / "rig.json").write_text(json.dumps({"layers": layers})[: 60 if damage == "cut off" else None], encoding="utf-8")
    if damage != "cut off":
        for layer in layers if damage == "all are gone" else layers[:1]:
            (gpt / layer["file"]).unlink()
    before = {p.name: p.read_bytes() for p in gpt.iterdir()}
    assert client.get("/api/drawings").json()["state"] == "ready"
    shutil.rmtree(gpt.parent / "glm")  # one that is really missing
    client.post("/api/drawings")
    wait(client, "ready")
    assert {p.name: p.read_bytes() for p in gpt.iterdir()} == before and (gpt.parent / "glm" / "rig.json").exists()


def test_an_own_one_that_comes_in_between_is_kept(client: TestClient, source: Source, monkeypatch: pytest.MonkeyPatch) -> None:
    client.post("/api/drawings")
    wait(client, "ready")
    rigs, own = client.app.state.rig_mgr, source.files["glm/face.png"]
    (rigs.folder / "gpt" / "face.png").unlink()
    ours = drawings.Drawings(rigs, None)
    real = ours._is_missing

    def ask(i: str) -> bool:
        if found := real(i):
            rigs.import_pngs("gpt", [("own.png", own)])
        return found

    monkeypatch.setattr(ours, "_is_missing", ask)
    came: list[str] = []
    ours._put(drawings.checked(source.data), came)
    assert came == [] and [p.name for p in (rigs.folder / "gpt").glob("*.png")] == ["00_own.png"]
    assert not [p.name for p in rigs.folder.iterdir() if p.name.startswith(".")]


@pytest.mark.parametrize("was", ["damaged", "missing"])
@pytest.mark.parametrize("does", ["brings in another one", "moves it", "gives it a name"])
def test_nobody_comes_between_the_last_look_and_the_replacement(client: TestClient, source: Source, monkeypatch: pytest.MonkeyPatch, was: str, does: str) -> None:
    """The download writes in a thread of its own, and the workshop does not wait for it to be over."""
    client.post("/api/drawings")
    wait(client, "ready")
    rigs, own = client.app.state.rig_mgr, source.files["glm/face.png"]
    gpt = rigs.folder / "gpt"
    (gpt / "face.png").unlink() if was == "damaged" else shutil.rmtree(gpt)
    ours, problems = drawings.Drawings(rigs, None), []

    def work() -> None:
        try:
            if does == "brings in another one":
                rigs.import_pngs("gpt", [("own.png", own)])
            elif does == "moves it":
                rigs.update_rig("gpt", {"framing": {"scale": 2.5}})
            else:
                rigs.rename("gpt", "霜月")
        except Exception as exc:
            problems.append(exc)

    someone = threading.Thread(target=work, daemon=True)

    def then(real: Any, when: Callable[..., bool]) -> Any:
        def ask(*a: Any) -> Any:
            said = real(*a)
            if threading.current_thread() is not someone and when(*a) and not someone.ident:
                someone.start()
                someone.join(0.5)  # as far as it gets
            return said
        return ask

    looked: list[str] = []
    monkeypatch.setattr(ours, "_is_missing", then(ours._is_missing, lambda i: looked.append(i) or looked.count("gpt") == 2))
    if does != "brings in another one" and was == "damaged":  # after what it says has been read for the new one
        monkeypatch.setattr(ours, "_is_missing", type(ours)._is_missing.__get__(ours))
        monkeypatch.setattr(ours, "_rig", then(ours._rig, lambda i: looked.append(i) or looked.count("gpt") == 3))
    ours._put(drawings.checked(source.data), [])
    someone.join(5)
    assert not someone.is_alive() and not problems
    rig = json.loads((gpt / "rig.json").read_text(encoding="utf-8"))
    assert {p.name for p in gpt.glob("*.png")} == {layer["file"] for layer in rig["layers"]}
    if does != "brings in another one":
        assert (rig["framing"]["scale"] == 2.5 if does == "moves it" else rig["name"] == "霜月") and (gpt / "face.png").read_bytes() == source.files["gpt/face.png"]
    else:
        assert [p.name for p in gpt.glob("*.png")] == ["00_own.png"]
    assert not [p.name for p in rigs.folder.iterdir() if p.name.startswith(".")]


@pytest.mark.parametrize("left", ["own ones", "one of ours that was painted over", "something else"])
def test_pictures_without_their_rig_json_are_put_aside(client: TestClient, source: Source, left: str) -> None:
    client.post("/api/drawings")
    wait(client, "ready")
    rigs, own = client.app.state.rig_mgr, source.files["glm/body.png"]
    gpt = rigs.folder / "gpt"
    for place in ("gpt_own", "gpt_own_2"):
        if left == "own ones":
            rigs.import_pngs("gpt", [("own.png", own)])
        else:
            (gpt / ("face.png" if "ours" in left else "gpt.psd")).write_bytes(own)
        (gpt / "rig.json").unlink()
        before = {p.name: p.read_bytes() for p in gpt.iterdir()}
        assert client.get("/api/drawings").json()["state"] == "missing"
        client.post("/api/drawings")
        wait(client, "ready")
        assert {p.name: p.read_bytes() for p in (rigs.folder / place).iterdir()} == before
        assert {f"gpt/{p.name}": p.read_bytes() for p in gpt.iterdir()} == {n: c for n, c in source.files.items() if n.startswith("gpt/")}
        assert set(client.get("/api/rigs").json()["rigs"]) == set(WHO)
    asked = source.asked
    client.post("/api/drawings")
    assert wait(client, "ready") and source.asked == asked  # once is enough


def test_what_is_left_of_ours_is_not_put_aside(client: TestClient, source: Source) -> None:
    client.post("/api/drawings")
    wait(client, "ready")
    folder = client.app.state.rig_mgr.folder
    (folder / "gpt" / "rig.json").unlink()
    (folder / "gpt" / "face.png").write_bytes(b"")
    client.post("/api/drawings")
    wait(client, "ready")
    assert {p.name for p in folder.iterdir()} == {*WHO, "LICENSE", "NOTICE"} and (folder / "gpt" / "face.png").read_bytes()


@pytest.mark.parametrize("away, asked", [("rig.json", "stat"), ("rig.json", "open"), ("face.png", "open"), ("gpt", "listdir")])
def test_a_disk_that_fails_for_a_moment_is_not_a_damaged_drawing(client: TestClient, source: Source, monkeypatch: pytest.MonkeyPatch, away: str, asked: str) -> None:
    client.post("/api/drawings")
    wait(client, "ready")
    gpt = client.app.state.rig_mgr.folder / "gpt"
    (gpt / "body.png").unlink()  # this one is damaged, but nobody can say what else is in it
    before = {p.name: p.read_bytes() for p in gpt.iterdir()}
    fails = lambda path: os.path.basename(os.fspath(path)) == away and "gpt" in os.fspath(path) and ".new" not in os.fspath(path)

    def failing(real):
        def ask(path=".", *a, **kw):
            if isinstance(path, (str, os.PathLike)) and fails(path):
                raise OSError(errno.EIO, "Input/output error")
            return real(path, *a, **kw)
        return ask

    with monkeypatch.context() as m:
        place = io if asked == "open" else os
        m.setattr(place, asked, failing(getattr(place, asked)))
        with pytest.raises(OSError):
            drawings.Drawings(client.app.state.rig_mgr, None).missing()
        client.post("/api/drawings")
        wait(client, "failed")
    assert {p.name: p.read_bytes() for p in gpt.iterdir()} == before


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
