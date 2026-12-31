"""C-23: drawings stand on their own. A character chooses one, and one drawing can belong to several characters."""
from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest
from art_source import put_drawing
from fastapi.testclient import TestClient
from PIL import Image

from app import rig_manager
from app.main import create_app



def png(color=(120, 180, 255, 255)) -> bytes:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    img.paste(Image.new("RGBA", (32, 32), color), (16, 16))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def layers() -> list:
    return [("files", ("00_body.png", png(), "image/png")), ("files", ("01_face.png", png((255, 200, 120, 255)), "image/png"))]


@pytest.fixture()
def client(isolate_gateway_data_dir: Path):
    app = create_app()
    put_drawing(app.state.rig_mgr.folder)
    with TestClient(app) as c:
        yield c


def add(client: TestClient, name: str = "冬天的衣服") -> str:
    r = client.post("/api/rigs", data={"name": name}, files=layers())
    assert r.status_code == 200, r.text
    return r.json()["rig"]["avatar_id"]


def character(client: TestClient, pid: str, **more) -> dict:
    r = client.post("/api/profiles", json={"id": pid, "name": pid.title(), **more})
    assert r.status_code == 200, r.text
    return r.json()["profile"]


def rigs(client: TestClient) -> dict:
    return client.get("/api/rigs").json()["rigs"]


def avatar(client: TestClient, pid: str) -> str:
    return next(p["avatar_id"] for p in client.get("/api/profiles").json()["profiles"] if p["id"] == pid)


def until(ws, *kinds: str) -> list[dict]:
    seen: list[dict] = []
    for kind in kinds:
        while not seen or seen[-1]["type"] != kind:
            seen.append(ws.receive_json())
    return seen


def test_a_drawing_has_a_name_of_its_own_and_nobody_uses_it_yet(client: TestClient) -> None:
    winter, snow, again = add(client), add(client, "  Snow   White  "), add(client, "Snow White")
    assert (winter, snow, again) == ("drawing", "snow_white", "snow_white_2")
    found = rigs(client)
    assert [(found[i]["name"], found[i]["used_by"], found[i]["builtin"]) for i in (winter, snow, again)] == [("冬天的衣服", [], False), ("Snow White", [], False), ("Snow White", [], False)]
    for name in ("", "   "):
        assert client.post("/api/rigs", data={"name": name}, files=layers()).status_code == 400
    broken = client.post("/api/rigs", data={"name": "壞掉的"}, files=[("files", ("x.psd", b"no picture", "application/octet-stream"))])
    assert broken.status_code == 400 and len(rigs(client)) == len(found)


def test_a_new_drawing_goes_to_nobody_by_itself(client: TestClient) -> None:
    character(client, "luna")  # as the old console adds her: her drawing would have her id
    assert avatar(client, "luna") == "luna"
    character(client, "none")
    assert add(client, "Luna") == "luna_2" and add(client, "None") == "none_2"
    assert rigs(client)["luna_2"]["used_by"] == []


def test_drawings_from_before_have_the_name_of_whom_they_were_made_for(client: TestClient) -> None:
    folder = client.app.state.rig_mgr._dir
    for rid in ("luna", "gpt", "somebody"):
        put_drawing(folder, rid)
    character(client, "luna")
    found = rigs(client)
    assert {i: found[i]["name"] for i in ("qianwen", "luna", "gpt", "somebody")} == {"qianwen": "千問", "luna": "Luna", "gpt": "霜月", "somebody": "somebody"}
    assert (found["qianwen"]["used_by"], found["luna"]["used_by"]) == (["qianwen"], ["luna"])
    assert [found[i]["builtin"] for i in ("qianwen", "gpt", "luna")] == [True, True, False]
    client.post("/api/profiles/luna", json={"name": "小月"})
    assert rigs(client)["luna"]["name"] == "小月"
    client.post("/api/rigs/luna", json={"name": "小月的便服"})
    client.post("/api/profiles/luna", json={"name": "阿月"})
    assert rigs(client)["luna"]["name"] == "小月的便服"  # its own name from then on


def test_another_name_is_nothing_new_for_the_watch(client: TestClient) -> None:
    rid = add(client)
    before = rigs(client)[rid]["version"]
    with client.websocket_connect("/ws/watch") as watch, client.websocket_connect("/ws/monitor") as web:
        until(web, "welcome")
        assert client.post(f"/api/rigs/{rid}", json={"name": "  雪地 "}).json()["rig"]["name"] == "雪地"
        told = until(web, "rig_updated")[-1]
        assert (told["avatar_id"], told["name"], told["version"], told["used_by"]) == (rid, "雪地", before, [])
        watch.send_json({"type": "ping"})
        assert "rig_updated" not in [e["type"] for e in until(watch, "pong")]
    assert client.post(f"/api/rigs/{rid}", json={"name": " "}).status_code == 400
    assert client.post("/api/rigs/nobody", json={"name": "x"}).status_code == 404
    assert client.post(f"/api/rigs/{rid}/import", files=layers()).json()["rig"]["name"] == "雪地"  # other layers, the same drawing
    assert rigs(client)[rid]["version"] > before


def test_a_character_changes_her_drawing_and_the_watch_follows(client: TestClient) -> None:
    rid = add(client)
    with client.websocket_connect("/ws/watch") as watch:
        until(watch, "welcome")
        assert client.post("/api/profiles/qianwen", json={"avatar_id": rid}).status_code == 200
        told = until(watch, "profile_changed")[-1]
        assert told["avatar_id"] == rid and next(p for p in told["profiles"] if p["id"] == "qianwen")["avatar_id"] == rid
        client.post("/api/profiles/qianwen", json={"avatar_id": "none"})
        assert until(watch, "profile_changed")[-1]["avatar_id"] == "none"
    assert rigs(client)[rid]["used_by"] == rigs(client)["qianwen"]["used_by"] == []
    refused = client.post("/api/profiles/qianwen", json={"avatar_id": "gone"})
    assert refused.status_code == 400 and "立繪" in refused.json()["detail"] and avatar(client, "qianwen") == "none"


def test_a_new_character_can_start_with_a_drawing_or_without(client: TestClient) -> None:
    rid = add(client)
    assert character(client, "luna", avatar_id=rid)["avatar_id"] == rid
    assert character(client, "nova", avatar_id="none")["avatar_id"] == "none"
    assert client.post("/api/profiles", json={"id": "vega", "name": "Vega", "avatar_id": "gone"}).status_code == 400
    assert client.app.state.profile_mgr.get("vega") is None


def test_one_drawing_for_two(client: TestClient) -> None:
    rid = add(client)
    character(client, "luna", avatar_id=rid)
    character(client, "nova", avatar_id=rid)
    assert rigs(client)[rid]["used_by"] == ["luna", "nova"]
    assert client.delete("/api/profiles/luna").status_code == 200
    assert (rigs(client)[rid]["used_by"], avatar(client, "nova")) == (["nova"], rid)
    client.delete("/api/profiles/nova")
    assert rigs(client)[rid]["used_by"] == []  # and it is still there


def test_removing_a_drawing_leaves_the_characters_without_one(client: TestClient) -> None:
    rid = add(client)
    character(client, "luna", avatar_id=rid)
    client.post("/api/profiles/qianwen", json={"avatar_id": rid})
    with client.websocket_connect("/ws/watch") as watch, client.websocket_connect("/ws/monitor") as web:
        until(watch, "welcome"), until(web, "welcome")
        assert client.delete(f"/api/rigs/{rid}").json() == {"ok": True, "removed": True}
        for told in (until(watch, "rig_deleted", "profile_changed")[-1], until(web, "rig_deleted", "profile_changed")[-1]):
            assert {p["id"]: p["avatar_id"] for p in told["profiles"]}.items() >= {"luna": "none", "qianwen": "none"}.items()
    assert rid not in rigs(client) and avatar(client, "qianwen") == avatar(client, "luna") == "none"
    assert client.get(f"/api/rigs/{rid}").json()["exists"] is False
    assert [p.name for p in client.app.state.rig_mgr._dir.iterdir() if p.name.startswith(".")] == []
    assert add(client) == rid  # the id is free again, and nobody gets the new one unasked
    assert rigs(client)[rid]["used_by"] == []


def test_the_watch_also_learns_it_of_characters_that_are_not_in_use(client: TestClient) -> None:
    rid = add(client)
    character(client, "luna", avatar_id=rid)
    with client.websocket_connect("/ws/watch") as watch:
        until(watch, "welcome")
        client.delete(f"/api/rigs/{rid}")
        told = until(watch, "rig_deleted", "profiles_updated")[-1]
        assert {p["id"]: p["avatar_id"] for p in told["profiles"]}["luna"] == "none"


def test_drawings_that_come_with_the_program_stay(client: TestClient) -> None:
    refused = client.delete("/api/rigs/qianwen")
    assert refused.status_code == 400 and "無法刪除" in refused.json()["detail"]
    assert "qianwen" in rigs(client)


def test_what_cannot_be_removed_changes_nothing(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    rid = add(client)
    character(client, "luna", avatar_id=rid)

    def locked(*_a) -> None:
        raise PermissionError("in use")

    monkeypatch.setattr(rig_manager.os, "rename", locked)
    assert client.delete(f"/api/rigs/{rid}").status_code == 500
    monkeypatch.undo()
    assert (rigs(client)[rid]["used_by"], avatar(client, "luna")) == (["luna"], rid)


def test_a_layer_that_goes_away_while_it_is_asked_for_is_not_found(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = client.get("/api/rigs/qianwen").json()["rig"]
    address = f"/api/rigs/qianwen/assets/{rig['layers'][0]['file']}"
    picture = client.get(address)
    assert picture.status_code == 200 and picture.headers["content-type"] == "image/png" and picture.content[:4] == b"\x89PNG"
    manager = client.app.state.rig_mgr
    monkeypatch.setattr(manager, "get_layer_image_path", lambda *_: manager._dir / "qianwen" / "gone.png")
    assert client.get(address).status_code == 404


def test_there_is_never_a_drawing_with_the_id_that_means_none(client: TestClient) -> None:
    assert client.post("/api/rigs/none/import", files=layers()).status_code == 400
    assert "none" not in rigs(client)


def test_nothing_was_moved(client: TestClient) -> None:
    """The files keep their form: an older version still finds every drawing."""
    rid = add(client)
    written = json.loads((client.app.state.rig_mgr._dir / rid / "rig.json").read_text(encoding="utf-8"))
    assert written["avatar_id"] == rid and written["name"] == "冬天的衣服"
    assert {"version", "canvas_w", "canvas_h", "anchors", "framing", "physics", "layers"} <= set(written)


# ---------------- What Gemini found on 12/26: one drawing can be written in several ways ----------------


@pytest.mark.parametrize("written", ["none", "_none_", "none.", "%20none", "!!!", "None", "_NONE_", "---", "_-_"])
def test_nothing_can_be_put_where_none_stands_for_nothing(client: TestClient, written: str) -> None:
    assert client.post(f"/api/rigs/{written}/import", files=layers()).status_code == 400
    assert set(rigs(client)) == {"qianwen"}


@pytest.mark.parametrize("written", ["qianwen", "_qianwen_", "qianwen!", "Qianwen", "_QIANWEN_"])
def test_what_belongs_to_the_program_stays_however_it_is_written(client: TestClient, written: str) -> None:
    assert client.delete(f"/api/rigs/{written}").status_code == 400
    assert "qianwen" in rigs(client) and avatar(client, "qianwen") == "qianwen"


def test_a_drawing_of_ones_own_never_gets_the_id_of_one_that_belongs_to_the_program(client: TestClient) -> None:
    rid = add(client, "gpt")
    assert rid == "gpt_2" and rigs(client)[rid]["builtin"] is False
    assert client.delete(f"/api/rigs/_{rid}_").json()["removed"] is True and rid not in rigs(client)


def test_a_drawing_can_be_added_when_the_folder_is_gone(client: TestClient) -> None:
    shutil.rmtree(client.app.state.rig_mgr._dir)
    rid = add(client)
    assert rigs(client)[rid]["name"] == "冬天的衣服"


def test_no_id_is_not_a_drawing_called_avatar(client: TestClient) -> None:
    assert add(client, "avatar") == "avatar"
    for nothing in ("", "  ", "！！"):
        assert client.post("/api/profiles/gemini", json={"avatar_id": nothing}).status_code == 400
    assert avatar(client, "gemini") == "gemini"
    assert not client.app.state.rig_mgr.has_rig("") and client.app.state.rig_mgr.get_rig("!!") is None


def test_saving_tells_the_watch_once(client: TestClient) -> None:
    with client.websocket_connect("/ws/watch") as watch:
        watch.receive_json()
        r = client.post("/api/rigs/qianwen", json={"framing": {"scale": 1.5}})
        assert r.json()["watch_count"] == 1
        client.post("/api/rigs/qianwen", json={"name": "千問的衣服"})  # nothing changes for the watch
        client.post("/api/profiles/qianwen", json={"name": "千問二號"})
        kinds = [m["type"] for m in until(watch, "profile_changed")]
    assert kinds.count("rig_updated") == 1


def test_capital_letters_do_not_make_another_drawing(client: TestClient) -> None:
    """Windows takes `Qianwen` for the folder `qianwen`, so it has to be the same everywhere (Gemini, 12/26)."""
    assert client.post("/api/profiles/gemini", json={"avatar_id": "Qianwen"}).status_code == 200
    assert avatar(client, "gemini") == "qianwen" and "gemini" in rigs(client)["qianwen"]["used_by"]
    assert client.post("/api/profiles/gemini", json={"avatar_id": "NONE"}).status_code == 200
    assert avatar(client, "gemini") == "none"
    assert client.post("/api/rigs/QianWen", json={"name": "千問的衣服"}).json()["rig"]["avatar_id"] == "qianwen"
    assert client.get("/api/rigs/QIANWEN/face.webp").status_code == client.get("/api/rigs/qianwen/face.webp").status_code
    assert client.post("/api/rigs/Glm/import", files=layers()).json()["rig"]["avatar_id"] == "glm"  # one that belongs to the program, and is not there yet
    assert set(rigs(client)) == {"qianwen", "glm"}


def test_an_older_drawing_with_capital_letters_is_still_found(client: TestClient) -> None:
    folder = client.app.state.rig_mgr._dir
    shutil.copytree(folder / "qianwen", folder / "MyGirl")
    rig = json.loads((folder / "MyGirl/rig.json").read_text(encoding="utf-8"))
    (folder / "MyGirl/rig.json").write_text(json.dumps({**rig, "avatar_id": "MyGirl"}), encoding="utf-8")
    assert "MyGirl" in rigs(client) and client.get("/api/rigs/mygirl").json()["rig"]["avatar_id"] == "MyGirl"
    assert add(client, "mygirl") == "mygirl_2"
    assert client.delete("/api/rigs/mygirl").json()["removed"] is True and "MyGirl" not in rigs(client)
