"""C-39: a new installation has nobody, only templates. Everybody can be deleted, and without anybody nothing breaks."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.profiles import ProfileManager, get_character_default, load_character_defaults

WHO = list(load_character_defaults())
MODEL = {"model_profile_id": "qwen"}


@pytest.fixture()
def client():
    with TestClient(create_app()) as c:
        yield c


def until(ws, *types: str) -> dict:
    while (msg := ws.receive_json())["type"] not in types:
        pass
    return msg


@pytest.mark.new_installation
def test_a_new_installation_has_nobody_and_nothing_breaks(client: TestClient, isolate_gateway_data_dir: Path) -> None:
    assert client.get("/api/profiles").json()["profiles"] == [] and client.get("/api/voice-profiles").json()["voice_profiles"] == []
    for path in ("/api/health", "/api/ready", "/api/history", "/api/context/summary", "/api/memories", "/api/mcp/servers", "/api/rigs", "/api/model-profiles"):
        assert client.get(path).status_code == 200, path
    assert client.post("/api/config", json={"watchbot_engine": "hybrid"}).status_code == 200
    assert client.post("/api/send-text", json={"text": "哈囉"}).json() == {"ok": False, "error": "尚未新增角色"}
    for path in ("/api/pet", "/api/memories/extract-now", "/api/history/clear", "/api/context/summarize"):
        assert (r := client.post(path, json={})).status_code == 409 and r.json()["detail"] == "尚未新增角色", path
    assert client.post("/api/history/clear?profile_id=moon").status_code == 404  # deleted on another page
    assert [p.name for p in isolate_gateway_data_dir.glob("history_*")] == []


@pytest.mark.new_installation
def test_the_watch_hears_that_nobody_is_there_and_when_somebody_is(client: TestClient) -> None:
    with client.websocket_connect("/ws/watch") as watch, client.websocket_connect("/ws/monitor") as page:
        hello, seen = watch.receive_json(), page.receive_json()
        assert (hello["profile_id"], hello["bot_name"], hello["avatar_id"], hello["profiles"], hello["affection"]) == ("", "尚未新增角色", "none", [], None)
        assert (seen["profile_id"], seen["profile"], seen["profiles"], seen["first_time"]) == ("", None, [], True)
        for asked in ({"type": "text", "text": "哈囉"}, {"type": "audio_start"}):
            watch.send_json(asked)
            assert until(watch, "error")["message"] == "尚未新增角色，請先在控制台新增" and until(watch, "status")["state"] == "idle"
        watch.send_json({"type": "audio_end"})  # the watch waits for an answer from here on
        assert until(watch, "error", "status")["state"] == "idle"
        for asked in ({"type": "pet"}, {"type": "shake"}, {"type": "set_language", "language": "ja"}, {"type": "set_engine", "engine": "hybrid"}, {"type": "set_profile", "profile_id": "qianwen"}, {"type": "ping"}):
            watch.send_json(asked)
        assert until(watch, "pong", "error", "status")["type"] == "pong"

        client.post("/api/profiles", json={"template": "gpt", "name": "霜月", **MODEL})
        now = until(watch, "profile_changed")
        assert (now["profile_id"], now["name"], [p["id"] for p in now["profiles"]]) == ("gpt", "霜月", ["gpt"])
        assert until(page, "profile_changed")["active_id"] == "gpt"
        client.delete("/api/profiles/gpt")
        gone = until(watch, "profile_changed")
        assert (gone["profile_id"], gone["name"], gone["profiles"]) == ("", "尚未新增角色", [])
        assert (msg := until(page, "profile_changed"))["active_id"] == "" and msg["profile"] is None


@pytest.mark.new_installation
@pytest.mark.parametrize("pid", WHO)
def test_one_click_makes_her_whole(client: TestClient, pid: str) -> None:
    ours = get_character_default(pid)
    template = next(t for t in client.get("/api/templates").json()["templates"] if t["id"] == pid)
    assert template["name"] == ours["name"] and template["about"]
    made = client.post("/api/profiles", json={"template": pid, "name": ours["name"], **MODEL}).json()["profile"]
    assert (made["id"], made["template"], made["avatar_id"], made["model_profile_id"], made["language_mode"]) == (pid, pid, pid, "qwen", "zh")
    assert all(made[key] == ours[key] for key in ("name", "called", "tagline", "system_prompt", "speaking", "theme_color", "purr_style", "badge", "bond", "gemini_voice_name"))
    voice = next(v for v in client.get("/api/voice-profiles").json()["voice_profiles"] if v["id"] == made["voice_profile_id"])
    assert {lang: voice["languages"][lang]["instruct"] for lang in ("zh", "ja", "en")} == ours["voice"]
    assert made["has_character_default"] and client.post(f"/api/profiles/{pid}/reset-prompt").json()["profile"]["system_prompt"] == ours["system_prompt"]


@pytest.mark.new_installation
def test_another_name_and_a_second_one_from_the_same_template(client: TestClient) -> None:
    add = lambda **body: client.post("/api/profiles", json={**MODEL, **body}).json()["profile"]
    first, second = add(template="glm", name="狐子"), add(template="glm", name="小雪", theme_color="#123456")
    assert (second["id"], second["avatar_id"], second["called"], second["theme_color"]) == ("glm_2", "glm", {}, "#123456")
    assert second["system_prompt"] == first["system_prompt"]
    # what is said about the original one goes with her name, and comes back with it
    back = client.post("/api/profiles/glm_2", json={"name": "狐子"}).json()
    assert back["called"] == first["called"]
    client.post("/api/profiles/glm_2", json={"system_prompt": "自己寫的"})
    assert client.post("/api/profiles/glm_2/reset-prompt").json()["profile"]["system_prompt"] == first["system_prompt"]
    assert client.post("/api/profiles", json={"template": "nobody", "name": "小月"}).json()["detail"] == "找不到此模板"

    empty = add(name="小月")
    assert (empty["template"], empty["has_character_default"], empty["called"], empty["speaking"]) == ("", False, {}, {})
    assert not any(ours["system_prompt"] == empty["system_prompt"] for ours in load_character_defaults().values())

    # an empty one stays empty, even with the name of one of ours and the model that has her id
    namesake = add(name="哈基米", model_profile_id="gemini")
    assert (namesake["id"], namesake["template"], namesake["has_character_default"], namesake["speaking"], namesake["bond"]) == ("gemini_2", "", False, {}, None)
    assert namesake["system_prompt"] == empty["system_prompt"] and namesake["called"] == {}


def test_everybody_can_be_deleted_and_stays_away(client: TestClient) -> None:
    listed = client.get("/api/profiles").json()
    assert [(p["id"], p["builtin"]) for p in listed["profiles"]] == [("qianwen", False), ("gemini", False)]
    assert client.delete("/api/profiles/qianwen").json()["active_id"] == "gemini"
    assert client.delete("/api/profiles/gemini").json()["active_id"] == ""
    assert ProfileManager().all() == [] and ProfileManager().active_id == ""  # after the next start too
    assert client.delete("/api/profiles/gemini").status_code == 404


def test_an_installation_from_before_keeps_everybody(isolate_gateway_data_dir: Path) -> None:
    file = isolate_gateway_data_dir / "profiles.json"
    before = {p.id: p.model_dump() for p in ProfileManager().all()}
    raw = json.loads(file.read_text(encoding="utf-8"))
    for p in raw["profiles"].values():
        p.pop("template")
    file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    assert {p.id: p.model_dump() for p in ProfileManager().all()} == before


@pytest.mark.new_installation
@pytest.mark.parametrize("text", ("{", "[]", "null", "[1, 2]"))
def test_a_damaged_file_does_not_stop_the_start(isolate_gateway_data_dir: Path, text: str) -> None:
    (isolate_gateway_data_dir / "profiles.json").write_text(text, encoding="utf-8")
    client = TestClient(create_app())
    assert [p.read_text(encoding="utf-8") for p in isolate_gateway_data_dir.glob("profiles.json.corrupt-*")] == [text]
    assert client.get("/api/profiles").json()["profiles"] == [] and client.get("/api/storage/warnings").json()["warnings"]
    assert client.post("/api/profiles", json={"template": "gpt", "name": "霜月", **MODEL}).json()["ok"]
