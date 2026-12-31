"""C-24: the home page asks whether the present character can be talked to. Asking must cost nothing."""
from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


class Service:
    """Another computer with models on it. Remembers what it was asked."""

    def __init__(self) -> None:
        self.models, self.key, self.status, self.asked = ["a-model"], "", 200, []
        service = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                service.asked.append(f"GET {self.path.split('?')[0]}")
                wrong = service.key and self.headers.get("Authorization") != f"Bearer {service.key}"
                body = json.dumps({"data": [{"id": m} for m in service.models]}).encode()
                self.send_response(401 if wrong else service.status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                service.asked.append(f"POST {self.path}")
                self.send_response(500)
                self.end_headers()

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}/v1"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture()
def service() -> Iterator[Service]:
    s = Service()
    yield s
    s.close()


@pytest.fixture()
def client(isolate_gateway_data_dir: Path) -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/config", json={"shared_voice_provider": "none"})
        yield c


def use(client: TestClient, **model) -> None:
    """The present character answers with a new model."""
    made = client.post("/api/model-profiles", json={"name": "試試看", **model})
    assert made.status_code == 200, made.text
    active = client.app.state.profile_mgr.active_id
    assert client.post(f"/api/profiles/{active}", json={"model_profile_id": made.json()["model_profile"]["id"]}).status_code == 200


def ready(client: TestClient) -> dict:
    r = client.get("/api/ready")
    assert r.status_code == 200, r.text
    return r.json()


def test_nobody_has_to_answer_for_the_home_page(client: TestClient, service: Service) -> None:
    use(client, llm_provider="openai_compat", llm_preset="custom", llm_base_url=service.url, llm_model="a-model")
    client.post("/api/config", json={"shared_voice_provider": "vllm_omni", "shared_voice_asr_base_url": service.url, "shared_voice_asr_model": "ears", "shared_voice_tts_model": "mouth"})
    now = ready(client)
    assert now["model"] == {"state": "ok", "error": ""} and now["voice"] == {"state": "main", "error": ""}
    assert set(service.asked) == {"GET /v1/models"} and len(service.asked) == 2, "listening and speaking are one service here"


def test_a_model_that_cannot_answer_says_why(client: TestClient, service: Service) -> None:
    here = {"llm_provider": "openai_compat", "llm_preset": "custom", "llm_base_url": service.url}
    use(client, **here, llm_model="another")
    assert ready(client)["model"] == {"state": "away", "error": "主機上找不到模型「another」"}
    service.models = ["another:latest"]  # the way Ollama calls it
    assert ready(client)["model"]["state"] == "ok"
    service.status = 404  # some have no list at all, and answer all the same
    assert ready(client)["model"]["state"] == "ok"
    service.status = 502
    assert ready(client)["model"]["state"] == "away" and "502" in ready(client)["model"]["error"]
    service.status, service.key = 200, "right"
    assert ready(client)["model"]["state"] == "unset", "it wants a key, and there is none"
    use(client, **here, llm_model="another", llm_api_key="wrong")
    assert ready(client)["model"]["state"] == "away" and "401" in ready(client)["model"]["error"]
    use(client, **here, llm_model="another", llm_api_key="right")
    assert ready(client)["model"]["state"] == "ok"
    service.close()
    assert ready(client)["model"] == {"state": "away", "error": "無法連線到對話模型"}


def test_a_model_that_was_never_set_up(client: TestClient) -> None:
    for model in (
        {"llm_provider": "gemini"},
        {"llm_provider": "anthropic", "llm_model": "some-claude"},
        {"llm_provider": "openai_compat", "llm_preset": "deepseek"},
        {"llm_provider": "muse_bridge"},
    ):
        use(client, **model)
        assert ready(client)["model"]["state"] == "unset", model


def test_voice_says_what_works(client: TestClient, service: Service) -> None:
    assert ready(client)["voice"] == {"state": "none", "error": ""}
    main = {"shared_voice_provider": "vllm_omni", "shared_voice_asr_base_url": service.url, "shared_voice_asr_model": "ears", "shared_voice_tts_model": "mouth"}
    client.post("/api/config", json=main)
    service.status = 503
    assert ready(client)["voice"] == {"state": "offline", "error": "語音服務暫時無法使用（503）"}
    service.status = 404  # it is there, only without a list
    assert ready(client)["voice"]["state"] == "main"
    service.status, service.key = 200, "secret"
    assert ready(client)["voice"] == {"state": "offline", "error": "語音服務驗證失敗（401）"}
    client.post("/api/config", json={"shared_voice_asr_api_key": "secret"})
    assert ready(client)["voice"]["state"] == "main"

    other = Service()
    try:
        client.post("/api/config", json={"backup_voice_provider": "vllm_omni", "backup_voice_asr_base_url": other.url, "backup_voice_asr_model": "ears", "backup_voice_tts_model": "mouth"})
        service.status = 503
        assert ready(client)["voice"] == {"state": "backup", "error": "語音服務暫時無法使用（503）"}
        assert client.app.state.voice_service.status_dict()["asr"] == "main", "asking decides nothing"
        other.status = 503  # and now nobody is there who could stand in
        assert ready(client)["voice"] == {"state": "offline", "error": "語音服務暫時無法使用（503）"}
        assert set(other.asked) == {"GET /v1/models"}
    finally:
        other.close()


def test_a_service_that_was_away_is_asked_again_at_once(client: TestClient, service: Service) -> None:
    client.post("/api/config", json={"shared_voice_provider": "vllm_omni", "shared_voice_asr_base_url": service.url, "shared_voice_asr_model": "ears", "shared_voice_tts_model": "mouth"})
    voice = client.app.state.voice_service
    for role in ("asr", "tts"):
        voice._mark_offline(voice.resolve_shared_config(), role, RuntimeError("剛才沒有回應"))
    service.status = 503
    assert ready(client)["voice"] == {"state": "offline", "error": "剛才沒有回應"}
    service.status = 200
    assert ready(client)["voice"] == {"state": "main", "error": ""} and voice.status_dict()["tts"] == "main"


def test_a_wrong_key_for_the_shared_mac_is_not_a_missing_one(client: TestClient, service: Service) -> None:
    service.key = "right"
    client.post("/api/config", json={"omlx_base_url": service.url, "omlx_api_key": "wrong"})
    client.post("/api/model-profiles/qwen", json={"llm_model": "a-model"})
    assert ready(client)["model"] == {"state": "away", "error": "oMLX 驗證失敗（HTTP 401）"}
    client.post("/api/config", json={"omlx_api_key": "right"})
    assert ready(client)["model"]["state"] == "ok"


def test_a_model_that_speaks_itself_is_another_than_the_one_for_text(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def there(**_asked) -> dict:
        return {"ok": True, "models": []}

    monkeypatch.setattr("app.readiness.discover_provider_models", there)
    client.post("/api/config", json={"gemini_api_key": "k"})
    use(client, llm_provider="gemini", voice_pipeline="gemini_live", gemini_live_model="a-live-model")
    assert ready(client)["model"]["state"] == "ok"
    use(client, llm_provider="gemini", llm_model="for-text", voice_pipeline="gemini_live")
    assert ready(client)["model"] == {"state": "unset", "error": "尚未選擇模型"}
    use(client, llm_provider="gemini", llm_model="for-text")
    assert ready(client)["model"]["state"] == "ok"


def test_a_model_with_a_voice_of_its_own(client: TestClient) -> None:
    use(client, llm_provider="gemini", voice_pipeline="gemini_live")
    assert ready(client)["voice"] == {"state": "live", "error": ""}


@pytest.mark.parametrize("sign", ["an answer", "a message"])
def test_it_is_the_first_time_until_somebody_was_talked_to(client: TestClient, sign: str) -> None:
    with client.websocket_connect("/ws/monitor") as page:
        assert page.receive_json()["first_time"] is True and ready(client)["first_time"] is True
    with client.websocket_connect("/ws/watch") as watch:
        assert "first_time" not in watch.receive_json()
    if sign == "an answer":
        client.app.state.billing_svc.record_usage("qwen", requests=1)
    else:
        client.portal.call(client.app.state.hub.add_message, "user", "嗨")
    assert ready(client)["first_time"] is False
    with client.websocket_connect("/ws/monitor") as page:
        assert page.receive_json()["first_time"] is False


def test_what_is_not_wanted_is_remembered_by_the_gateway(client: TestClient) -> None:
    r = client.post("/api/config", json={"home_without_voice": True, "home_without_watch": True})
    assert r.status_code == 200
    config = client.get("/api/config").json()
    config = config.get("config", config)
    assert config["home_without_voice"] is True and config["home_without_watch"] is True


def test_only_somebody_who_signed_in_may_ask(client: TestClient) -> None:
    client.app.state.config_mgr.settings.watchbot_access_token = "a-long-secret-for-the-test"
    assert client.get("/api/ready").status_code == 401
