"""Backend support tests for A-M9 (watch face.webp access & affection disabled)."""
from __future__ import annotations

from pathlib import Path

from art_source import put_drawing
from fastapi.testclient import TestClient

from app.main import create_app



def test_watch_welcome_and_profile_changed_omit_affection_when_disabled(isolate_gateway_data_dir: Path) -> None:
    app = create_app()
    with TestClient(app) as client:
        client.post("/api/config", json={"memory_embedding_provider": "none", "memory_auto_extract": False})

        with client.websocket_connect("/ws/watch") as watch:
            welcome = watch.receive_json()
            assert welcome["type"] == "welcome"
            assert isinstance(welcome["affection"], dict)
            assert welcome["affection"]["title"]

            # Disabling affection broadcasts profile_changed with affection=None to watch
            client.post("/api/config", json={"affection_enabled": False})
            got = None
            for _ in range(10):
                ev = watch.receive_json()
                if ev.get("type") == "profile_changed":
                    got = ev
                    break
            assert got is not None
            assert got["affection"] is None

        # A fresh watch connection while affection is disabled gets affection=None in welcome
        with client.websocket_connect("/ws/watch") as watch2:
            welcome2 = watch2.receive_json()
            assert welcome2["type"] == "welcome"
            assert welcome2["affection"] is None


def test_watch_token_can_fetch_face_webp(isolate_gateway_data_dir: Path) -> None:
    put_drawing(isolate_gateway_data_dir / "rigs")
    app = create_app()
    with TestClient(app) as client:
        client.post("/api/config", json={"watchbot_access_token": "admin-secret-token"})
        # Pair a watch via the normal pairing flow to get a scoped watch token (`wbw_...`)
        hdr = {"Authorization": "Bearer admin-secret-token"}
        assert client.post("/api/watches/pairing", headers=hdr).status_code == 200
        req = client.post("/api/watches/pairing/request", json={"device_id": "emu-am9", "name": "Test Watch"}).json()
        assert client.post("/api/watches/pairing/approve", json={"code": req["code"]}, headers=hdr).status_code == 200
        poll = client.post("/api/watches/pairing/poll", json={"poll_token": req["poll_token"]}).json()
        watch_tok = poll["access_token"]
        assert watch_tok.startswith("wbw_")

        # Watch token can read GET /api/rigs/{id}/face.webp
        res = client.get("/api/rigs/qianwen/face.webp", headers={"Authorization": f"Bearer {watch_tok}"})
        assert res.status_code == 200
        assert res.headers["content-type"] == "image/webp"
        assert res.content[:4] == b"RIFF"

        # Missing rig returns 404 cleanly
        res_404 = client.get("/api/rigs/nonexistent/face.webp", headers={"Authorization": f"Bearer {watch_tok}"})
        assert res_404.status_code == 404
