from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


def _wait_for_len(lst: list, target: int, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(lst) >= target:
            return True
        time.sleep(0.02)
    return len(lst) >= target


def _drain_ws_until_type(ws, target_type: str, max_msgs: int = 12) -> dict:
    for _ in range(max_msgs):
        msg = ws.receive_json()
        if msg.get("type") == target_type:
            return msg
    raise AssertionError(f"Did not receive WS message of type {target_type!r}")


# ---------------------------------------------------------------------------
# E-13: SQLite auxiliary stores (affection.db, memory.db, usage.db) resilience
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "db_name,store_key",
    [
        ("affection.db", "affection"),
        ("memory.db", "memory"),
        ("usage.db", "usage"),
    ],
)
def test_e13_startup_corrupt_dbs_quarantined_and_gateway_runs(
    isolate_gateway_data_dir: Path,
    db_name: str,
    store_key: str,
) -> None:
    """E-13: Startup with a corrupt SQLite file quarantines it (with -wal/-shm) and boots cleanly."""
    corrupt_bytes = b"NOT-A-VALID-SQLITE-DATABASE-PAYLOAD-E13\x00\xff" * 40
    db_path = isolate_gateway_data_dir / db_name
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    db_path.write_bytes(corrupt_bytes)
    wal_path.write_bytes(b"corrupt-wal-bytes")
    shm_path.write_bytes(b"corrupt-shm-bytes")

    app = create_app()
    captured: list[str] = []

    async def _fake_omlx_turn(user_text, history, callbacks):
        captured.append(user_text)
        await callbacks.on_subtitle("收到囉", False, True)
        await callbacks.on_status("idle")
        return "收到囉", "happy"

    app.state.omlx_engine.handle_text_turn = _fake_omlx_turn

    with TestClient(app) as client:
        # 1) Original corrupt file preserved untouched with matching -wal/-shm sidecars
        backups = sorted(isolate_gateway_data_dir.glob(f"{db_name}.corrupt-*"))
        main_backups = [p for p in backups if not p.name.endswith(("-wal", "-shm"))]
        assert len(main_backups) == 1
        assert main_backups[0].read_bytes() == corrupt_bytes
        assert Path(f"{main_backups[0]}-wal").read_bytes() == b"corrupt-wal-bytes"
        assert Path(f"{main_backups[0]}-shm").read_bytes() == b"corrupt-shm-bytes"

        # 2) REST endpoints work cleanly
        r_prof = client.get("/api/profiles")
        assert r_prof.status_code == 200
        assert len(r_prof.json()["profiles"]) >= 2

        r_mem = client.get("/api/memories")
        assert r_mem.status_code == 200

        r_warn = client.get("/api/storage/warnings")
        assert r_warn.status_code == 200
        warns = r_warn.json()["warnings"]
        assert any(w["store"] == store_key and w["backup_path"] == str(main_backups[0]) for w in warns)

        # 3) Web monitor gets warning in welcome; Watch connects, chats, pets, and shakes without disconnecting
        with client.websocket_connect("/ws/monitor") as web_ws:
            welcome = _drain_ws_until_type(web_ws, "welcome")
            assert any(w["store"] == store_key for w in welcome.get("storage_warnings", []))

        with client.websocket_connect("/ws/watch") as watch_ws:
            _drain_ws_until_type(watch_ws, "welcome")
            watch_ws.send_json({"type": "text", "text": "你好呀"})
            assert _wait_for_len(captured, 1)
            watch_ws.send_json({"type": "pet", "voice_reply": False})
            watch_ws.send_json({"type": "shake"})
            assert _wait_for_len(captured, 2)


@pytest.mark.parametrize(
    "db_name,store_key",
    [
        ("affection.db", "affection"),
        ("memory.db", "memory"),
        ("usage.db", "usage"),
    ],
)
def test_e13_runtime_corrupt_dbs_recover_without_breaking_chat_pet_shake(
    isolate_gateway_data_dir: Path,
    db_name: str,
    store_key: str,
) -> None:
    """E-13: Runtime corruption of any SQLite DB preserves the original and keeps chat/pet/shake working."""
    app = create_app()
    captured: list[str] = []

    async def _fake_omlx_turn(user_text, history, callbacks):
        captured.append(user_text)
        await callbacks.on_subtitle("一切正常", False, True)
        await callbacks.on_status("idle")
        return "一切正常", "happy"

    app.state.omlx_engine.handle_text_turn = _fake_omlx_turn

    with TestClient(app) as client:
        r_c = client.post(
            "/api/profiles",
            json={"id": "e13_rt_char", "name": "恢復測試角", "model_profile_id": "qwen"},
        )
        assert r_c.status_code == 200
        assert client.post("/api/profiles/e13_rt_char/activate").status_code == 200
        # Ensure usage.db also has data on disk before corruption
        app.state.billing_svc.record_usage("qwen", requests=1, input_tokens=10, output_tokens=5)

        corrupt_bytes = b"RUNTIME-CORRUPTION-BYTES-E13!!" * 50
        db_path = isolate_gateway_data_dir / db_name
        # Remove sidecars so SQLite sees the corrupt main header directly
        for suf in ("-wal", "-shm"):
            side = Path(f"{db_path}{suf}")
            if side.exists():
                side.unlink()
        db_path.write_bytes(corrupt_bytes)

        # Trigger normal REST & WS usage through real flows
        r_prof = client.get("/api/profiles")
        assert r_prof.status_code == 200
        r_mem = client.get("/api/memories")
        assert r_mem.status_code == 200
        r_bill = client.get("/api/billing/summary")
        assert r_bill.status_code == 200

        with client.websocket_connect("/ws/watch") as watch_ws:
            _drain_ws_until_type(watch_ws, "welcome")
            watch_ws.send_json({"type": "text", "text": "測試對話"})
            assert _wait_for_len(captured, 1)
            watch_ws.send_json({"type": "pet", "voice_reply": False})
            watch_ws.send_json({"type": "shake"})
            assert _wait_for_len(captured, 2)

        # Verify original corrupt file is preserved intact and warning reported
        backups = [
            p
            for p in sorted(isolate_gateway_data_dir.glob(f"{db_name}.corrupt-*"))
            if not p.name.endswith(("-wal", "-shm"))
        ]
        assert len(backups) == 1
        assert backups[0].read_bytes() == corrupt_bytes
        warns = client.get("/api/storage/warnings").json()["warnings"]
        assert any(w["store"] == store_key and w["backup_path"] == str(backups[0]) for w in warns)


@pytest.mark.parametrize("db_name", ["affection.db", "memory.db", "usage.db"])
def test_e13_locked_dbs_do_not_rename_do_not_stall_and_fail_explicit_user_mutations(
    isolate_gateway_data_dir: Path,
    db_name: str,
) -> None:
    """E-13: An external exclusive lock never renames the DB, never stalls long, keeps chat alive, and fails user writes."""
    app = create_app()
    captured: list[str] = []

    async def _fake_omlx_turn(user_text, history, callbacks):
        captured.append(user_text)
        await callbacks.on_subtitle("沒被卡住", False, True)
        await callbacks.on_status("idle")
        return "沒被卡住", "neutral"

    app.state.omlx_engine.handle_text_turn = _fake_omlx_turn

    with TestClient(app) as client:
        r_c = client.post(
            "/api/profiles",
            json={"id": "e13_lock_char", "name": "鎖定測試角", "model_profile_id": "qwen"},
        )
        assert r_c.status_code == 200
        assert client.post("/api/profiles/e13_lock_char/activate").status_code == 200

        # Seed one memory and one usage row so all DBs are initialized in WAL mode
        r_m = client.post("/api/memories", json={"content": "主人喜歡喝烏龍茶", "scope": "shared", "kind": "note"})
        assert r_m.status_code == 200
        mem_id = r_m.json()["memory"]["id"]
        app.state.billing_svc.record_usage("qwen", requests=1, input_tokens=10, output_tokens=5)

        # Acquire a genuine external SQLite exclusive lock (simulating backup tool)
        db_path = isolate_gateway_data_dir / db_name
        ext_conn = sqlite3.connect(str(db_path), isolation_level=None)
        ext_conn.execute("BEGIN EXCLUSIVE")
        try:
            t0 = time.monotonic()
            r_prof = client.get("/api/profiles")
            assert r_prof.status_code == 200
            r_mem = client.get("/api/memories")
            assert r_mem.status_code == 200
            r_bill = client.get("/api/billing/summary")
            assert r_bill.status_code == 200
            # Verify short lock timeout (not stalling for 3-5 seconds per call!)
            assert (time.monotonic() - t0) < 2.5

            with client.websocket_connect("/ws/watch") as watch_ws:
                _drain_ws_until_type(watch_ws, "welcome")
                watch_ws.send_json({"type": "text", "text": "資料庫被鎖住也能聊嗎"})
                assert _wait_for_len(captured, 1)
                watch_ws.send_json({"type": "pet", "voice_reply": False})
                watch_ws.send_json({"type": "shake"})
                assert _wait_for_len(captured, 2)

            # Explicit user-triggered mutations MUST fail honestly (HTTP 503), never pretend success
            if db_name == "affection.db":
                r_set = client.post("/api/affection/e13_lock_char", json={"score": 77})
                assert r_set.status_code == 503
                r_rst = client.post("/api/affection/e13_lock_char", json={"reset": True})
                assert r_rst.status_code == 503
            elif db_name == "memory.db":
                r_add = client.post("/api/memories", json={"content": "被鎖住時的新記憶", "scope": "shared"})
                assert r_add.status_code == 503
                r_upd = client.patch(f"/api/memories/{mem_id}", json={"content": "嘗試修改"})
                assert r_upd.status_code == 503
                r_del = client.delete(f"/api/memories/{mem_id}")
                assert r_del.status_code == 503

            # Locked DB must NEVER be renamed to .corrupt-*
            assert list(isolate_gateway_data_dir.glob(f"{db_name}.corrupt-*")) == []
            assert client.get("/api/storage/warnings").json()["warnings"] == []
        finally:
            ext_conn.execute("ROLLBACK")
            ext_conn.close()

        # After releasing the lock, normal operations recover automatically
        if db_name == "affection.db":
            r_ok = client.post("/api/affection/e13_lock_char", json={"score": 77})
            assert r_ok.status_code == 200
            assert r_ok.json()["state"]["score"] == 77
        elif db_name == "memory.db":
            r_ok = client.post("/api/memories", json={"content": "解鎖後的新記憶", "scope": "shared"})
            assert r_ok.status_code == 200
            assert len(client.get("/api/memories").json()["memories"]) >= 2
        elif db_name == "usage.db":
            st = app.state.billing_svc.record_usage("qwen", requests=1, input_tokens=20, output_tokens=10)
            assert st["today"]["requests"] >= 2


def _destroy_page(db_path: Path, page_no: int) -> bytes:
    """Overwrite one page of a database at rest with garbage and return the damaged file."""
    raw = bytearray(db_path.read_bytes())
    size = int.from_bytes(raw[16:18], "big")
    size = 65536 if size == 1 else size
    raw[(page_no - 1) * size : page_no * size] = b"\xa5" * size
    db_path.write_bytes(raw)
    return bytes(raw)


def _index_root_page(db_path: Path, where: str) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        return int(conn.execute(f"SELECT rootpage FROM sqlite_master WHERE type = 'index' AND {where}").fetchone()[0])
    finally:
        conn.close()


def _kept_copies(db_path: Path) -> list[Path]:
    return [p for p in db_path.parent.glob(f"{db_path.name}.corrupt-*") if not p.name.endswith(("-wal", "-shm"))]


def _memory_db_with_rows(db_path: Path, count: int = 80):
    from app.memory_store import MemoryStore

    store = MemoryStore(db_path=db_path)
    for i in range(count):
        store.add_memory(f"第{i:02d}號記憶：主人喜歡編號{i:02d}的美式咖啡，每週也會去第{i:02d}間店", scope="shared", kind="note")
    return store


@pytest.mark.parametrize("when", ["running", "restart"])
@pytest.mark.parametrize("damage", ["search_index", "ordinary_index"])
def test_e13_damaged_memory_index_keeps_every_memory_and_the_original_file(
    isolate_gateway_data_dir: Path, damage: str, when: str
) -> None:
    """E-13: a damaged index must not cost a single memory, and the damaged file is kept byte for byte."""
    from app.memory_store import MemoryStore

    db_path = isolate_gateway_data_dir / "memory.db"
    store = _memory_db_with_rows(db_path)
    if damage == "search_index":
        raw_conn = sqlite3.connect(str(db_path))
        raw_conn.execute("UPDATE memories_fts_data SET block = X'ffffffffffffffffdeadbeef' WHERE id > 1")
        raw_conn.commit()
        raw_conn.close()
        damaged = db_path.read_bytes()
    else:
        damaged = _destroy_page(db_path, _index_root_page(db_path, "name = 'idx_memories_scope_kind'"))

    if when == "restart":
        store = MemoryStore(db_path=db_path)
    hits = store.search_hybrid("美式咖啡")
    store.list_memories()

    assert any("美式咖啡" in h["content"] for h in hits)
    assert store.stats()["total"] == 80
    assert [p.read_bytes() for p in _kept_copies(db_path)] == [damaged]
    assert [n["restored_rows"] for n in store.get_corrupt_notices()] == [80]
    # The replacement works and stays healthy after another restart
    assert store.add_memory("壞掉之後新記下來的一件事", scope="shared", kind="note")
    again = MemoryStore(db_path=db_path)
    assert again.stats()["total"] == 81
    assert again.get_corrupt_notices() == []


def test_e13_destroyed_page_costs_only_the_memories_stored_on_it(isolate_gateway_data_dir: Path) -> None:
    """E-13: when part of the memory table itself is gone, everything else is still brought back."""
    db_path = isolate_gateway_data_dir / "memory.db"
    store = _memory_db_with_rows(db_path)
    raw = db_path.read_bytes()
    size = int.from_bytes(raw[16:18], "big")
    conn = sqlite3.connect(str(db_path))
    row = conn.execute("SELECT content FROM memories WHERE id = 40").fetchone()[0].encode("utf-8")
    fts_pages = {int(r[0]) for r in conn.execute("SELECT rootpage FROM sqlite_master WHERE name LIKE 'memories_fts%'")}
    conn.close()
    pages = [n + 1 for n in range(len(raw) // size) if row in raw[n * size : (n + 1) * size]]
    page = next(p for p in pages if p not in fts_pages)
    damaged = _destroy_page(db_path, page)

    total = len(store.list_memories(limit=200))
    assert 40 <= total < 80
    assert store.stats()["total"] == total == store.get_corrupt_notices()[0]["restored_rows"]
    assert [p.read_bytes() for p in _kept_copies(db_path)] == [damaged]


def test_e13_memories_that_only_exist_in_the_wal_survive_a_destroyed_header(isolate_gateway_data_dir: Path) -> None:
    """E-13: the Gateway was killed before a checkpoint, then the main file got damaged. Reading the leftovers
    must not change the kept files, not even their -wal and -shm."""
    from app.memory_store import MemoryStore

    db_path = isolate_gateway_data_dir / "memory.db"
    MemoryStore(db_path=db_path)
    reader = sqlite3.connect(str(db_path))
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM memories").fetchone()  # holds back the checkpoint
    _memory_db_with_rows(db_path, 12)
    names = ("", "-wal", "-shm")
    left_behind = {n: Path(f"{db_path}{n}").read_bytes() for n in names}
    reader.close()
    left_behind[""] = b"\x00" * 4096 + left_behind[""][4096:]
    for n in names:
        Path(f"{db_path}{n}").write_bytes(left_behind[n])

    store = MemoryStore(db_path=db_path)
    assert store.stats()["total"] == 12
    kept = _kept_copies(db_path)
    assert len(kept) == 1
    assert {n: Path(f"{kept[0]}{n}").read_bytes() for n in names} == left_behind


def test_e13_garbage_row_number_does_not_hang_the_gateway(isolate_gateway_data_dir: Path) -> None:
    """E-13: a damaged page can claim any row number; bringing rows back must still finish quickly."""
    from app.memory_store import MemoryStore

    db_path = isolate_gateway_data_dir / "memory.db"
    _memory_db_with_rows(db_path, 5)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO memories (id, scope, kind, content, importance, created_at, updated_at) "
        "VALUES (?, 'shared', 'note', '編號壞掉的記憶', 3, 1, 1)",
        (2**60,),
    )
    conn.commit()
    conn.close()
    _destroy_page(db_path, _index_root_page(db_path, "name = 'idx_memories_scope_kind'"))

    started = time.monotonic()
    store = MemoryStore(db_path=db_path)
    store.list_memories()
    assert store.stats()["total"] == 5
    assert time.monotonic() - started < 15


def test_e13_scores_and_usage_survive_a_damaged_index(isolate_gateway_data_dir: Path) -> None:
    """E-13: affection scores and usage counts are brought back the same way."""
    from app.affection_store import AffectionStore
    from app.usage_billing import UsageStore

    aff_path = isolate_gateway_data_dir / "affection.db"
    scores = AffectionStore(db_path=aff_path)
    scores.set_score("char_a", 63)
    scores.set_score("char_b", 88)
    _destroy_page(aff_path, _index_root_page(aff_path, "name LIKE 'sqlite_autoindex%'"))
    assert [scores.get_state(p)["score"] for p in ("char_a", "char_b")] == [63, 88]
    assert [n["restored_rows"] for n in scores.get_corrupt_notices()] == [2]

    use_path = isolate_gateway_data_dir / "usage.db"
    usage = UsageStore(db_path=use_path)
    usage.record("mp_x", requests=3, input_tokens=100, output_tokens=20)
    _destroy_page(use_path, _index_root_page(use_path, "name = 'idx_usage_daily_mp_day'"))
    _destroy_page(use_path, _index_root_page(use_path, "name LIKE 'sqlite_autoindex%'"))
    assert usage.get_stats("mp_x")["today"]["requests"] == 3
    assert [n["restored_rows"] for n in usage.get_corrupt_notices()] == [1]


def test_e13_every_connection_waits_for_the_disk_only_at_checkpoints(tmp_path: Path) -> None:
    """E-13: `synchronous` is a per-connection setting, so it has to be NORMAL on every one, not only the first."""
    from app.storage import connect_sqlite

    for enable_wal in (True, False):
        conn = connect_sqlite(tmp_path / "x.db", enable_wal=enable_wal)
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        conn.close()


def test_e13_only_real_corruption_counts_as_corruption() -> None:
    """E-13: SQLite says "vtable constructor failed" for a damaged search index and for a busy one alike."""
    from app.storage import is_sqlite_corrupt_error

    def _error(message: str, code: int | None) -> sqlite3.DatabaseError:
        exc = sqlite3.DatabaseError(message)
        if code is not None:
            exc.sqlite_errorcode = code
        return exc

    vtable = "vtable constructor failed: memories_fts"
    assert is_sqlite_corrupt_error(_error(vtable, 267)) is True  # SQLITE_CORRUPT_VTAB
    assert is_sqlite_corrupt_error(_error('malformed database schema (memories) - near "x": syntax error', 11)) is True
    assert is_sqlite_corrupt_error(_error("file is not a database", 26)) is True
    assert is_sqlite_corrupt_error(_error("file is not a database", None)) is True  # raised by connect_sqlite itself
    for message, code in ((vtable, 5), ("database is locked", 5), ("database or disk is full", 13), ("disk I/O error", 10)):
        assert is_sqlite_corrupt_error(_error(message, code)) is False
    assert is_sqlite_corrupt_error(OSError("file is not a database")) is False


def test_e13_console_warning_says_how_much_was_saved(isolate_gateway_data_dir: Path) -> None:
    """E-13: the live warning is sent after the store has recovered, so it already knows the number of rows."""
    app = create_app()
    db_path = isolate_gateway_data_dir / "memory.db"
    _memory_db_with_rows(db_path, 7)
    with TestClient(app) as client:
        with client.websocket_connect("/ws/monitor") as web_ws:
            _drain_ws_until_type(web_ws, "welcome")
            _destroy_page(db_path, _index_root_page(db_path, "name = 'idx_memories_scope_kind'"))
            assert client.get("/api/memories").status_code == 200
            warning = _drain_ws_until_type(web_ws, "storage_warning")
    assert [w["restored_rows"] for w in warning["warnings"] if w["store"] == "memory"] == [7]


# ---------------------------------------------------------------------------
# C-7: Local != Mac (Part 1) — Local LLM presets, disable-thinking, is_local_endpoint, memory extraction
# ---------------------------------------------------------------------------


def _start_fake_openai_server(handler_cls):
    import threading
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def test_c7_is_local_endpoint_and_url_scheme_normalization() -> None:
    """C-7: is_local_endpoint covers loopback, RFC 1918, IPv6 ULA, Tailscale 100.64/10, .local/.lan, single-label hosts."""
    from app.embeddings import EmbeddingClient
    from app.engines.omlx_engine import normalize_openai_audio_base_url
    from app.engines.openai_compat_engine import normalize_openai_base_url
    from app.model_profiles import is_local_endpoint

    local_cases = [
        "127.0.0.1:11434/v1",
        "localhost:1234",
        "[::1]:8000/v1",
        "192.168.1.50:11434",
        "10.0.0.8:8000/v1",
        "172.20.1.3:8080",
        "100.80.12.34:11434",  # Tailscale CGNAT 100.64.0.0/10
        "[fd12:3456::1]:8000",  # IPv6 ULA
        "mac-studio.local:8000",
        "gpu-box.lan:11434",
        "win-pc:11434",  # single-label hostname without dots
    ]
    for raw in local_cases:
        assert is_local_endpoint(raw) is True, f"expected local: {raw}"
        assert normalize_openai_base_url(raw).startswith("http://"), f"expected http:// for {raw}"
        assert normalize_openai_audio_base_url(raw).startswith("http://")
        assert EmbeddingClient._normalize_openai_embeddings_base_url(raw).startswith("http://")

    remote_cases = [
        "api.deepseek.com/v1",
        "openrouter.ai/api/v1",
        "8.8.8.8:8000/v1",
        "100.128.0.1:8000/v1",  # outside 100.64.0.0/10
    ]
    for raw in remote_cases:
        assert is_local_endpoint(raw) is False, f"expected remote: {raw}"
        assert normalize_openai_base_url(raw).startswith("https://"), f"expected https:// for {raw}"


def test_c7_fake_ollama_lmstudio_vllm_chat_memory_retry_and_reasoning_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """C-7: Real HTTP server verifies Ollama/LM Studio/vLLM chat & memory extraction, 400 retry, and reasoning-only."""
    from http.server import BaseHTTPRequestHandler

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    recorded: list[dict] = []
    server_mode = {"reject_thinking_once": False, "reasoning_only": False, "rejected_once_done": False}

    class _FakeLocalLlmHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            recorded.append({"path": self.path, "body": body})

            if server_mode["reject_thinking_once"] and not server_mode["rejected_once_done"]:
                if any(k in body for k in ("reasoning_effort", "chat_template_kwargs", "thinking")):
                    server_mode["rejected_once_done"] = True
                    err = json.dumps({"error": {"message": "unknown field reasoning_effort / chat_template_kwargs"}}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if server_mode["reasoning_only"]:
                    chunks = [
                        {"choices": [{"delta": {"reasoning_content": "先想一下這題要怎麼答..."}, "finish_reason": None}]},
                        {"choices": [{"delta": {}, "finish_reason": "length"}]},
                    ]
                else:
                    chunks = [
                        {"choices": [{"delta": {"content": "[happy] 測試回覆成功！"}, "finish_reason": "stop"}]},
                    ]
                for ch in chunks:
                    self.wfile.write(f"data: {json.dumps(ch, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            else:
                out = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": '[{"scope":"shared","kind":"note","content":"主人喜歡本機跑大模型","importance":3}]'
                                }
                            }
                        ]
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

    server, port = _start_fake_openai_server(_FakeLocalLlmHandler)
    try:
        app = create_app()
        # Stub TTS only so we don't try to reach a real TTS server
        async def _no_tts(text, **kw):
            return b""

        app.state.voice_service.synthesize_sentence = _no_tts

        with TestClient(app) as client:
            # 1) Create fake character & test Ollama, LM Studio, vLLM, llama.cpp, SGLang
            r_c = client.post("/api/profiles", json={"id": "c7_tester", "name": "本機測試角"})
            assert r_c.status_code == 200
            assert client.post("/api/profiles/c7_tester/activate").status_code == 200
            # Turn off memory embedding to avoid hitting a non-running embedding server
            assert client.post("/api/config", json={"memory_embedding_provider": "none"}).status_code == 200

            cases = [
                ("mp_ollama", "ollama", {"reasoning_effort": "none"}),
                ("mp_lmstudio", "lmstudio", {"reasoning_effort": "none"}),
                ("mp_vllm", "vllm", {"chat_template_kwargs": {"enable_thinking": False}}),
                ("mp_llamacpp", "llamacpp", {"chat_template_kwargs": {"enable_thinking": False}}),
                ("mp_sglang", "sglang", {"chat_template_kwargs": {"enable_thinking": False}}),
            ]
            for mp_id, preset, expected_kv in cases:
                r_mp = client.post(
                    "/api/model-profiles",
                    json={
                        "id": mp_id,
                        "name": preset,
                        "llm_provider": "openai_compat",
                        "llm_preset": preset,
                        # Omit http:// intentionally to verify is_local_endpoint adds http://!
                        "llm_base_url": f"127.0.0.1:{port}/v1",
                        "llm_model": f"fake-{preset}-model",
                    },
                )
                assert r_mp.status_code == 200
                mp_body = r_mp.json()["model_profile"]
                assert mp_body["resolved_search_mode"] == "searxng"
                assert mp_body["is_local_endpoint"] is True

                assert client.post("/api/profiles/c7_tester", json={"model_profile_id": mp_id}).status_code == 200

                # Run real chat turn
                recorded.clear()
                r_chat = client.post("/api/send-text", json={"text": f"測試 {preset} 對話"})
                assert r_chat.status_code == 200 and r_chat.json()["ok"] is True
                assert len(recorded) == 1
                chat_body = recorded[0]["body"]
                for k, v in expected_kv.items():
                    assert chat_body.get(k) == v, f"{preset} chat missing {k}={v}: {chat_body}"
                assert "think" not in chat_body  # Never send Ollama's `think` param

                # Run real memory extraction
                recorded.clear()
                r_ext = client.post("/api/memories/extract-now", json={"profile_id": "c7_tester"})
                assert r_ext.status_code == 200 and r_ext.json()["ok"] is True
                assert len(recorded) == 1
                mem_body = recorded[0]["body"]
                for k, v in expected_kv.items():
                    assert mem_body.get(k) == v, f"{preset} memory missing {k}={v}: {mem_body}"
                assert "think" not in mem_body

            # 2) HTTP 400 rejecting disable-thinking field retries cleanly without it (chat + memory)
            assert client.post("/api/profiles/c7_tester", json={"model_profile_id": "mp_ollama"}).status_code == 200
            server_mode["reject_thinking_once"] = True
            server_mode["rejected_once_done"] = False
            recorded.clear()
            r_retry_chat = client.post("/api/send-text", json={"text": "測試 400 重試"})
            assert r_retry_chat.status_code == 200 and r_retry_chat.json()["ok"] is True
            assert len(recorded) == 2
            assert recorded[0]["body"].get("reasoning_effort") == "none"
            assert "reasoning_effort" not in recorded[1]["body"]

            server_mode["rejected_once_done"] = False
            recorded.clear()
            r_retry_mem = client.post("/api/memories/extract-now", json={"profile_id": "c7_tester"})
            assert r_retry_mem.status_code == 200 and r_retry_mem.json()["ok"] is True
            assert len(recorded) == 2
            assert recorded[0]["body"].get("reasoning_effort") == "none"
            assert "reasoning_effort" not in recorded[1]["body"]
            server_mode["reject_thinking_once"] = False

            # 3) Reasoning-only reply reports clear reason to console instead of only saying 分神了
            server_mode["reasoning_only"] = True
            with client.websocket_connect("/ws/monitor") as mon_ws:
                _drain_ws_until_type(mon_ws, "welcome")
                r_ro = client.post("/api/send-text", json={"text": "測試純思考無正文"})
                assert r_ro.status_code == 200
                err_msg = _drain_ws_until_type(mon_ws, "error")
                assert "思考" in err_msg["message"]
                assert "分神" not in err_msg["message"]
            server_mode["reasoning_only"] = False
    finally:
        server.shutdown()
        server.server_close()


def test_c7_local_billing_free_manual_paid_override_and_memory_extract_qwen_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """C-7: Local endpoints show free billing unless overridden; memory extraction maps legacy values & falls back to qwen."""
    from http.server import BaseHTTPRequestHandler

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    recorded: list[dict] = []

    class _FakeExtractHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            recorded.append({"path": self.path, "body": body})
            out = json.dumps({"choices": [{"message": {"content": "[]"}}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    server, port = _start_fake_openai_server(_FakeExtractHandler)
    try:
        app = create_app()
        with TestClient(app) as client:
            # 1) Local Ollama endpoint -> billing provider == "local" (本機免費)
            r_mp = client.post(
                "/api/model-profiles",
                json={
                    "id": "mp_lan_ollama",
                    "name": "WinOllama",
                    "llm_provider": "openai_compat",
                    "llm_preset": "ollama",
                    "llm_base_url": f"127.0.0.1:{port}/v1",
                    "llm_model": "qwen3:8b",
                },
            )
            assert r_mp.status_code == 200
            r_bill1 = client.get("/api/model-profiles/mp_lan_ollama/billing")
            assert r_bill1.status_code == 200
            assert r_bill1.json()["balance"]["provider"] == "local"

            # Manual override: mark LAN relay as paid -> no longer "local"
            r_upd = client.post("/api/model-profiles/mp_lan_ollama", json={"billing_force_paid": True})
            assert r_upd.status_code == 200
            r_bill2 = client.get("/api/model-profiles/mp_lan_ollama/billing?refresh=true")
            assert r_bill2.status_code == 200
            assert r_bill2.json()["balance"]["provider"] == "openai_compat"

            # 2) Legacy memory_extract_provider="omlx" maps to qwen; reconfigure qwen to Ollama and verify fallback!
            assert client.post("/api/config", json={"memory_extract_provider": "omlx"}).status_code == 200
            assert client.get("/api/memories").json()["extract_model_profile_id"] == "qwen"

            # Reconfigure built-in `qwen` profile from oMLX to Ollama on our fake server
            r_qw = client.post(
                "/api/model-profiles/qwen",
                json={
                    "llm_provider": "openai_compat",
                    "llm_preset": "ollama",
                    "llm_base_url": f"http://127.0.0.1:{port}/v1",
                    "llm_model": "qwen3-fallback",
                },
            )
            assert r_qw.status_code == 200

            # Switch to auto and bind fake character to Muse (cannot extract -> must fall back to qwen's Ollama!)
            assert client.post("/api/config", json={"memory_extract_model_profile_id": "auto"}).status_code == 200
            r_muse = client.post("/api/model-profiles", json={"id": "mp_c7_muse", "name": "Muse", "llm_provider": "muse_bridge"})
            assert r_muse.status_code == 200
            r_ch = client.post("/api/profiles", json={"id": "c7_muse_char", "name": "測試角", "model_profile_id": "mp_c7_muse"})
            assert r_ch.status_code == 200

            # Seed 2 messages via hub so extract-now runs
            import asyncio as _asyncio

            _asyncio.run(app.state.hub.add_message("user", "我平常晚上十一點睡覺", profile_id="c7_muse_char"))
            _asyncio.run(app.state.hub.add_message("assistant", "好喔我記住了", profile_id="c7_muse_char"))

            recorded.clear()
            r_ext = client.post("/api/memories/extract-now", json={"profile_id": "c7_muse_char"})
            assert r_ext.status_code == 200 and r_ext.json()["ok"] is True
            assert len(recorded) == 1
            assert recorded[0]["body"]["model"] == "qwen3-fallback"
            assert recorded[0]["body"].get("reasoning_effort") == "none"

            # 3) Explicit model profile selection (memory_extract_model_profile_id="mp_lan_ollama")
            assert client.post("/api/config", json={"memory_extract_model_profile_id": "mp_lan_ollama"}).status_code == 200
            recorded.clear()
            r_ext2 = client.post("/api/memories/extract-now", json={"profile_id": "c7_muse_char"})
            assert r_ext2.status_code == 200 and r_ext2.json()["ok"] is True
            assert len(recorded) == 1
            assert recorded[0]["body"]["model"] == "qwen3:8b"
    finally:
        server.shutdown()
        server.server_close()


def test_c7_memory_extraction_never_thinks_even_when_the_chat_does(monkeypatch: pytest.MonkeyPatch) -> None:
    """C-7: a model that may think while chatting would spend all 300 tokens on thinking and save no memory."""
    from http.server import BaseHTTPRequestHandler

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    recorded: list[dict] = []

    class _FakeOllama(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
            recorded.append(body)
            if body.get("stream"):
                chunk = {"choices": [{"delta": {"content": "[happy] 好呀！"}, "finish_reason": "stop"}]}
                out, ctype = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode("utf-8"), "text/event-stream"
            else:
                out, ctype = json.dumps({"choices": [{"message": {"content": "[]"}}]}).encode("utf-8"), "application/json"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    server, port = _start_fake_openai_server(_FakeOllama)
    try:
        app = create_app()

        async def _no_tts(text, **kw):
            return b""

        app.state.voice_service.synthesize_sentence = _no_tts
        with TestClient(app) as client:
            assert client.post("/api/config", json={"memory_embedding_provider": "none"}).status_code == 200
            for mp_id, preset in (("mp_thinks", "ollama"), ("mp_thinks_ds", "deepseek")):
                r = client.post(
                    "/api/model-profiles",
                    json={
                        "id": mp_id,
                        "name": preset,
                        "llm_provider": "openai_compat",
                        "llm_preset": preset,
                        "llm_base_url": f"http://127.0.0.1:{port}/{preset}/v1",
                        "llm_model": "some-model",
                        "llm_disable_thinking": False,
                    },
                )
                assert r.status_code == 200
            assert client.post("/api/profiles", json={"id": "c7_thinker", "name": "會想", "model_profile_id": "mp_thinks"}).status_code == 200
            assert client.post("/api/profiles/c7_thinker/activate").status_code == 200
            assert client.post("/api/send-text", json={"text": "我平常十一點睡覺"}).status_code == 200
            assert "reasoning_effort" not in recorded[0]

            assert client.post("/api/config", json={"omlx_base_url": f"http://127.0.0.1:{port}/v1"}).status_code == 200
            assert client.post("/api/model-profiles/qwen", json={"llm_disable_thinking": False}).status_code == 200
            for mp_id, field, off in (
                ("mp_thinks", "reasoning_effort", "none"),
                ("mp_thinks_ds", "thinking", {"type": "disabled"}),
                ("qwen", "chat_template_kwargs", {"enable_thinking": False}),
            ):
                assert client.post("/api/config", json={"memory_extract_model_profile_id": mp_id}).status_code == 200
                recorded.clear()
                assert client.post("/api/memories/extract-now", json={"profile_id": "c7_thinker"}).json()["ok"] is True
                assert [b.get(field) for b in recorded] == [off]
    finally:
        server.shutdown()
        server.server_close()


def test_c7_deleting_the_memory_model_leaves_the_choice_to_the_user() -> None:
    """C-7: the console would show "follow the character" for a deleted model; that could send memories to the cloud.
    So could any other that nobody chose (C-63)."""
    app = create_app()
    with TestClient(app) as client:
        for mp_id in ("mp_mem", "mp_other"):
            body = {"id": mp_id, "name": mp_id, "llm_provider": "openai_compat", "llm_base_url": "http://127.0.0.1:9/v1"}
            assert client.post("/api/model-profiles", json=body).status_code == 200
        assert client.post("/api/config", json={"memory_extract_model_profile_id": "mp_mem"}).status_code == 200

        assert client.delete("/api/model-profiles/mp_other").status_code == 200
        assert client.get("/api/config").json()["memory_extract_model_profile_id"] == "mp_mem"

        with client.websocket_connect("/ws/monitor") as mon_ws:
            _drain_ws_until_type(mon_ws, "welcome")
            assert client.delete("/api/model-profiles/mp_mem").status_code == 200
            assert client.get("/api/memories").json()["extract_model_profile_id"] == "none"
            told = _drain_ws_until_type(mon_ws, "config_updated")
        assert told["config"]["memory_extract_model_profile_id"] == "none"


# ==============================================================================
# C-8: Unified Multi-Provider Voice Service (oMLX / vLLM-Omni / SGLang-Omni / OpenAI Audio)
# ==============================================================================


def test_c8_vllm_omni_and_sglang_omni_ref_audio_data_uri_mime_and_max_new_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C-8: Fake vLLM-Omni/SGLang-Omni servers enforce data:<mime>;base64 ref_audio, max_new_tokens, and split ASR/TTS URLs."""
    from http.server import BaseHTTPRequestHandler
    from app.protocol import pcm16_to_wav_bytes

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    wav_reply = pcm16_to_wav_bytes(b"\x02\x00" * 1200, sample_rate=24000)
    asr_calls: list[dict] = []
    tts_calls: list[dict] = []

    class _FakeOmniAsrHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            asr_calls.append({"path": self.path, "auth": self.headers.get("Authorization", ""), "has_wav": b"RIFF" in raw})
            out = json.dumps({"text": "顯卡辨識成功"}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    class _FakeOmniTtsHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            tts_calls.append({"path": self.path, "auth": self.headers.get("Authorization", ""), "body": body})
            # Reject oMLX-only fields & plain base64 ref_audio just like real vLLM-Omni!
            forbidden = [k for k in ("max_tokens", "top_k", "top_p", "repetition_penalty") if k in body]
            if forbidden:
                err = json.dumps({"error": f"unsupported top-level fields: {forbidden}"}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return
            if "ref_audio" in body and not str(body["ref_audio"]).startswith("data:"):
                err = json.dumps({"error": "ref_audio must be a data URI or URL, plain base64 is rejected"}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(wav_reply)))
            self.end_headers()
            self.wfile.write(wav_reply)

    asr_srv, asr_port = _start_fake_openai_server(_FakeOmniAsrHandler)
    tts_srv, tts_port = _start_fake_openai_server(_FakeOmniTtsHandler)
    try:
        app = create_app()
        with TestClient(app) as client:
            # Switch SHARED voice service once -> affects ALL characters using shared_omlx!
            r_cfg = client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "vllm_omni",
                    "shared_voice_asr_base_url": f"127.0.0.1:{asr_port}/v1",
                    "shared_voice_asr_api_key": "asr-secret-key",
                    "shared_voice_asr_model": "Qwen/Qwen3-ASR-1.7B",
                    "shared_voice_tts_base_url": f"127.0.0.1:{tts_port}/v1",
                    "shared_voice_tts_api_key": "tts-secret-key",
                    "shared_voice_tts_base_model": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
                    "shared_voice_tts_design_model": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
                },
            )
            assert r_cfg.status_code == 200

            # Create a fake character & voice with .wav, .mp3, and .m4a ref audio clips to test MIME matching
            r_vp = client.post(
                "/api/voice-profiles",
                json={"id": "vp_omni_clone", "name": "顯卡測試聲", "tts_mode": "voice_clone"},
            )
            assert r_vp.status_code == 200
            r_ch = client.post(
                "/api/profiles",
                json={"id": "c8_omni_char", "name": "測試顯卡角", "model_profile_id": "qwen", "voice_profile_id": "vp_omni_clone"},
            )
            assert r_ch.status_code == 200

            for ext, expected_mime in (
                ("sample.wav", "data:audio/wav;base64,"),
                ("sample.mp3", "data:audio/mpeg;base64,"),
                ("sample.m4a", "data:audio/mp4;base64,"),
            ):
                r_up = client.post(
                    "/api/voice-profiles/vp_omni_clone/ref-audio?lang=zh",
                    files={"file": (ext, wav_reply if ext.endswith(".wav") else b"FAKEAUDIO" * 100, "application/octet-stream")},
                )
                assert r_up.status_code == 200
                r_rt = client.post("/api/voice-profiles/vp_omni_clone", json={"ref_text": "這是一段參考語音。"})
                assert r_rt.status_code == 200

                tts_calls.clear()
                r_test = client.post(
                    "/api/voice-profiles/vp_omni_clone/test",
                    json={"lang": "zh", "text": "你好，測試顯卡複製！", "profile_id": "c8_omni_char"},
                )
                assert r_test.status_code == 200
                assert len(tts_calls) == 1
                body = tts_calls[0]["body"]
                assert tts_calls[0]["auth"] == "Bearer tts-secret-key"
                assert body["task_type"] == "Base"
                assert body["model"] == "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
                assert body["ref_audio"].startswith(expected_mime), f"expected {expected_mime}, got {body['ref_audio'][:40]}"
                assert isinstance(body.get("max_new_tokens"), int) and body["max_new_tokens"] >= 120
                assert "max_tokens" not in body
                assert "top_k" not in body and "top_p" not in body and "repetition_penalty" not in body

            # Test VoiceDesign on SGLang-Omni per-model pipeline (ASR & TTS split with separate keys)
            r_mp = client.post(
                "/api/model-profiles",
                json={
                    "id": "mp_sglang_voice",
                    "name": "SGLangVoice",
                    "llm_provider": "openai_compat",
                    "llm_preset": "sglang",
                    "llm_base_url": f"http://127.0.0.1:{tts_port}/v1",
                    "llm_model": "qwen3",
                    "voice_pipeline": "sglang_omni",
                    "voice_base_url": f"http://127.0.0.1:{asr_port}/v1",
                    "voice_api_key": "sg-asr-key",
                    "asr_model": "Qwen/Qwen3-ASR-1.7B",
                    "voice_tts_base_url": f"http://127.0.0.1:{tts_port}/v1",
                    "voice_tts_api_key": "sg-tts-key",
                    "tts_design_model": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
                },
            )
            assert r_mp.status_code == 200
            assert client.post("/api/profiles/c8_omni_char", json={"model_profile_id": "mp_sglang_voice"}).status_code == 200
            assert client.post(
                "/api/voice-profiles/vp_omni_clone",
                json={"tts_mode": "voice_design", "tts_instruct": "清澈溫柔女聲"},
            ).status_code == 200

            tts_calls.clear()
            r_vd = client.post(
                "/api/voice-profiles/vp_omni_clone/test",
                json={"lang": "zh", "text": "文字描述合成測試。", "profile_id": "c8_omni_char"},
            )
            assert r_vd.status_code == 200
            assert len(tts_calls) == 1
            vd_body = tts_calls[0]["body"]
            assert tts_calls[0]["auth"] == "Bearer sg-tts-key"
            assert vd_body["task_type"] == "VoiceDesign"
            assert vd_body["instructions"] == "清澈溫柔女聲"
            assert isinstance(vd_body.get("max_new_tokens"), int)
            assert "max_tokens" not in vd_body and "ref_audio" not in vd_body

            # ASR hits separate ASR server with ASR key (not TTS key!)
            import asyncio as _asyncio

            asr_calls.clear()
            txt = _asyncio.run(
                app.state.voice_service.transcribe(b"\x01\x00" * 2000, profile=app.state.profile_mgr.get("c8_omni_char"))
            )
            assert "辨識成功" in txt
            assert len(asr_calls) == 1 and asr_calls[0]["auth"] == "Bearer sg-asr-key" and asr_calls[0]["has_wav"]
    finally:
        asr_srv.shutdown()
        asr_srv.server_close()
        tts_srv.shutdown()
        tts_srv.server_close()


def test_c8_openai_voice_ja_override_and_switch_impact_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    """C-8: Standard OpenAI TTS respects openai_voice_ja (fallback openai_voice -> default); switch-impact lists affected chars."""
    from http.server import BaseHTTPRequestHandler
    from app.protocol import pcm16_to_wav_bytes

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    wav_reply = pcm16_to_wav_bytes(b"\x01\x00" * 1200, sample_rate=24000)
    sent_voices: list[str] = []

    class _FakeOaiTtsHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            sent_voices.append(body.get("voice", ""))
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(wav_reply)))
            self.end_headers()
            self.wfile.write(wav_reply)

    srv, port = _start_fake_openai_server(_FakeOaiTtsHandler)
    try:
        app = create_app()
        with TestClient(app) as client:
            # Configure shared voice service to standard OpenAI Audio
            r_cfg = client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "openai_audio",
                    "shared_voice_asr_base_url": f"http://127.0.0.1:{port}/v1",
                    "shared_voice_tts_model": "tts-1",
                    "shared_voice_tts_voice": "alloy",
                },
            )
            assert r_cfg.status_code == 200

            # Voice A: separate zh & ja OpenAI voice names
            r_va = client.post(
                "/api/voice-profiles",
                json={"id": "vp_bilingual", "name": "雙語聲線", "openai_voice": "nova", "openai_voice_ja": "jf_alpha"},
            )
            assert r_va.status_code == 200
            # Voice B: only zh openai_voice (ja must fall back to nova)
            r_vb = client.post(
                "/api/voice-profiles",
                json={"id": "vp_zh_only", "name": "單名聲線", "openai_voice": "shimmer", "openai_voice_ja": ""},
            )
            assert r_vb.status_code == 200
            # Voice C: neither set (must appear in switch-impact warning and fall back to alloy)
            r_vc = client.post(
                "/api/voice-profiles",
                json={"id": "vp_unset", "name": "未設名稱聲線", "tts_mode": "voice_clone"},
            )
            assert r_vc.status_code == 200

            assert client.post("/api/profiles", json={"id": "c8_char_a", "name": "角A", "model_profile_id": "qwen", "voice_profile_id": "vp_bilingual"}).status_code == 200
            assert client.post("/api/profiles", json={"id": "c8_char_b", "name": "角B", "model_profile_id": "qwen", "voice_profile_id": "vp_zh_only"}).status_code == 200
            assert client.post("/api/profiles", json={"id": "c8_char_c", "name": "角C", "model_profile_id": "qwen", "voice_profile_id": "vp_unset"}).status_code == 200

            sent_voices.clear()
            assert client.post("/api/voice-profiles/vp_bilingual/test", json={"lang": "zh", "text": "早安", "profile_id": "c8_char_a"}).status_code == 200
            assert client.post("/api/voice-profiles/vp_bilingual/test", json={"lang": "ja", "text": "おはよう", "profile_id": "c8_char_a"}).status_code == 200
            assert client.post("/api/voice-profiles/vp_zh_only/test", json={"lang": "ja", "text": "おはよう", "profile_id": "c8_char_b"}).status_code == 200
            assert client.post("/api/voice-profiles/vp_unset/test", json={"lang": "zh", "text": "早安", "profile_id": "c8_char_c"}).status_code == 200
            assert sent_voices == ["nova", "jf_alpha", "shimmer", "alloy"]

            # Pre-switch impact check: openai_audio flags c8_char_c (no openai_voice), NOT c8_char_a / c8_char_b!
            r_imp = client.get("/api/voice-service/switch-impact?target_provider=openai_audio&scope=shared")
            assert r_imp.status_code == 200
            imp = r_imp.json()
            assert imp["will_affect"] is True
            affected_ids = {c["profile_id"] for c in imp["affected_characters"]}
            assert "c8_char_c" in affected_ids
            assert "c8_char_a" not in affected_ids
            assert "c8_char_b" not in affected_ids

            # Cloning-capable provider (vllm_omni) has zero affected characters
            r_imp_ok = client.get("/api/voice-service/switch-impact?target_provider=vllm_omni&scope=shared")
            assert r_imp_ok.status_code == 200
            assert r_imp_ok.json()["will_affect"] is False
            assert r_imp_ok.json()["affected_characters"] == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_c8_real_roundtrip_voice_test_and_stage_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    """C-8: /api/test-omlx actually synthesizes a sentence and transcribes it back, reporting timings & exact failure stage."""
    from http.server import BaseHTTPRequestHandler
    from app.protocol import pcm16_to_wav_bytes

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    wav_reply = pcm16_to_wav_bytes(b"\x03\x00" * 2400, sample_rate=24000)
    mode = {"fail_tts": False, "fail_asr": False}
    seen_paths: list[str] = []

    class _FakeRoundtripHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(length)
            seen_paths.append(self.path)
            if self.path.endswith("/audio/speech"):
                if mode["fail_tts"]:
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b"tts exploded")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav_reply)))
                self.end_headers()
                self.wfile.write(wav_reply)
            elif self.path.endswith("/audio/transcriptions"):
                if mode["fail_asr"]:
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b"asr offline")
                    return
                out = json.dumps({"text": "你好，語音測試正常。"}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

    srv, port = _start_fake_openai_server(_FakeRoundtripHandler)
    try:
        app = create_app()
        with TestClient(app) as client:
            assert client.post("/api/config", json={"omlx_base_url": f"http://127.0.0.1:{port}/v1"}).status_code == 200

            # 1) Full round-trip success (TTS -> ASR)
            seen_paths.clear()
            r_ok = client.post("/api/test-omlx")
            assert r_ok.status_code == 200
            d_ok = r_ok.json()
            assert d_ok["ok"] is True
            assert d_ok["tts"]["ok"] is True and d_ok["tts"]["latency_ms"] >= 0
            assert d_ok["asr"]["ok"] is True and d_ok["asr"]["latency_ms"] >= 0
            assert "測試正常" in d_ok["transcript"]
            assert seen_paths == ["/v1/audio/speech", "/v1/audio/transcriptions"]

            # 2) TTS stage failure (must NOT call ASR and must report stage == "tts")
            mode["fail_tts"] = True
            seen_paths.clear()
            r_tts_fail = client.post("/api/test-voice-service")
            assert r_tts_fail.status_code == 200
            d_tf = r_tts_fail.json()
            assert d_tf["ok"] is False
            assert d_tf["stage"] == "tts"
            assert "TTS" in d_tf["error"]
            assert d_tf["asr"]["skipped"] is True
            assert seen_paths == ["/v1/audio/speech"]
            mode["fail_tts"] = False

            # 3) ASR stage failure (TTS succeeds, ASR fails -> report stage == "asr")
            mode["fail_asr"] = True
            seen_paths.clear()
            r_asr_fail = client.post("/api/test-omlx")
            assert r_asr_fail.status_code == 200
            d_af = r_asr_fail.json()
            assert d_af["ok"] is False
            assert d_af["stage"] == "asr"
            assert "ASR" in d_af["error"]
            assert d_af["tts"]["ok"] is True
            assert seen_paths == ["/v1/audio/speech", "/v1/audio/transcriptions"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_c8_wav_unknown_length_0xffffffff_zero_length_and_r5_shared_key_clearing() -> None:
    """C-8: Streaming WAV (0xFFFFFFFF) decodes cleanly, length-0 WAV raises empty error, and shared voice keys clear on origin change (R5)."""
    import struct
    from app.protocol import pcm16_to_wav_bytes, wav_bytes_to_pcm16
    from app.voice_service import decode_openai_audio_response

    pcm = b"\x11\x00" * 1600
    wav_ff = bytearray(pcm16_to_wav_bytes(pcm, sample_rate=24000))
    wav_ff[4:8] = struct.pack("<I", 0xFFFFFFFF)
    wav_ff[40:44] = struct.pack("<I", 0xFFFFFFFF)
    assert wav_bytes_to_pcm16(bytes(wav_ff), target_rate=24000) == pcm
    assert decode_openai_audio_response(bytes(wav_ff), "audio/wav") == pcm

    wav_zero = bytearray(pcm16_to_wav_bytes(pcm, sample_rate=24000))
    wav_zero[4:8] = struct.pack("<I", 36)
    wav_zero[40:44] = struct.pack("<I", 0)
    assert wav_bytes_to_pcm16(bytes(wav_zero), target_rate=24000) == b""
    with pytest.raises(RuntimeError, match="音檔沒有內容"):
        decode_openai_audio_response(bytes(wav_zero), "audio/wav")

    # R5: Changing shared voice ASR/TTS origins clears stored API keys and masks them in public_dict
    app = create_app()
    with TestClient(app) as client:
        r1 = client.post(
            "/api/config",
            json={
                "shared_voice_provider": "vllm_omni",
                "shared_voice_asr_base_url": "http://10.0.0.10:8090/v1",
                "shared_voice_asr_api_key": "secret-asr",
                "shared_voice_tts_base_url": "http://10.0.0.10:8091/v1",
                "shared_voice_tts_api_key": "secret-tts",
            },
        )
        assert r1.status_code == 200
        cfg1 = r1.json()
        assert cfg1["shared_voice_asr_api_key"] == "***" and cfg1["shared_voice_asr_api_key_set"] is True
        assert cfg1["shared_voice_tts_api_key"] == "***" and cfg1["shared_voice_tts_api_key_set"] is True

        # Change TTS host without passing a new key -> TTS key cleared, ASR key preserved!
        r2 = client.post(
            "/api/config",
            json={
                "shared_voice_tts_base_url": "http://10.0.0.99:8091/v1",
                "shared_voice_tts_api_key": "***",
            },
        )
        assert r2.status_code == 200
        assert app.state.config_mgr.settings.shared_voice_tts_api_key == ""
        assert app.state.config_mgr.settings.shared_voice_asr_api_key == "secret-asr"


def _start_fake_voice_server(seen: list[dict], name: str):
    from http.server import BaseHTTPRequestHandler
    from app.protocol import pcm16_to_wav_bytes

    wav = pcm16_to_wav_bytes(b"\x03\x00" * 4800, sample_rate=24000)

    class _FakeVoice(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            is_tts = self.path.endswith("/audio/speech")
            seen.append(
                {
                    "server": name,
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": json.loads(raw) if is_tts else raw,
                }
            )
            out = wav if is_tts else json.dumps({"text": "你好，語音測試正常。"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav" if is_tts else "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    return _start_fake_openai_server(_FakeVoice)


def test_c8_going_back_to_omlx_never_talks_to_the_previous_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """C-8: the console keeps the vLLM-Omni address for next time; the Mac must not inherit it, nor its keys."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    seen: list[dict] = []
    mac, mac_port = _start_fake_voice_server(seen, "mac")
    gpu, gpu_port = _start_fake_voice_server(seen, "gpu")
    try:
        app = create_app()
        with TestClient(app) as client:
            assert client.post(
                "/api/config", json={"omlx_base_url": f"http://127.0.0.1:{mac_port}/v1", "omlx_api_key": "mac-key"}
            ).status_code == 200
            before = app.state.voice_service.resolve_shared_config()
            assert client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "vllm_omni",
                    "shared_voice_asr_base_url": f"http://127.0.0.1:{gpu_port}/v1",
                    "shared_voice_asr_model": "gpu-asr",
                    "shared_voice_tts_base_url": f"http://127.0.0.1:{gpu_port}/v1",
                    "shared_voice_tts_api_key": "gpu-key",
                    "shared_voice_tts_base_model": "gpu-base",
                    "shared_voice_tts_design_model": "gpu-design",
                    "shared_voice_tts_custom_voice_model": "gpu-custom",
                },
            ).status_code == 200
            assert client.post("/api/test-voice-service").json()["ok"] is True
            assert {r["server"] for r in seen} == {"gpu"}

            seen.clear()
            assert client.post("/api/config", json={"shared_voice_provider": "omlx"}).status_code == 200
            assert app.state.voice_service.resolve_shared_config() == before
            assert client.post("/api/test-voice-service").json()["ok"] is True
            assert [r["server"] for r in seen] == ["mac", "mac"]
            assert {r["auth"] for r in seen} == {"Bearer mac-key"}
            assert "gpu" not in json.dumps(seen[0]["body"])
            assert "max_tokens" in seen[0]["body"] and "task_type" not in seen[0]["body"]
            # The other service is still there for next time
            assert client.get("/api/config").json()["shared_voice_tts_base_model"] == "gpu-base"
    finally:
        for srv in (mac, gpu):
            srv.shutdown()
            srv.server_close()


def test_c8_test_button_tries_the_form_without_saving_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """C-8: testing a new voice service must not switch every character to it, and must not leak the stored key."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    seen: list[dict] = []
    mac, mac_port = _start_fake_voice_server(seen, "mac")
    gpu, gpu_port = _start_fake_voice_server(seen, "gpu")
    try:
        app = create_app()
        with TestClient(app) as client:
            assert client.post(
                "/api/config", json={"omlx_base_url": f"http://127.0.0.1:{mac_port}/v1", "omlx_api_key": "mac-key"}
            ).status_code == 200
            saved = client.get("/api/config").json()

            form = {
                "shared_voice_provider": "sglang_omni",
                "shared_voice_asr_base_url": f"http://127.0.0.1:{gpu_port}/v1",
                "shared_voice_tts_api_key": "typed-but-not-saved",
            }
            tried = client.post("/api/test-voice-service", json=form).json()
            assert tried["ok"] is True and tried["provider"] == "sglang_omni"
            assert {r["server"] for r in seen} == {"gpu"}
            assert client.get("/api/config").json() == saved

            # A masked key belongs to the saved address: it is used there and nowhere else
            for port, expected in ((mac_port, "Bearer mac-key"), (gpu_port, "Bearer not-needed")):
                seen.clear()
                form = {"shared_voice_provider": "omlx", "omlx_base_url": f"http://127.0.0.1:{port}/v1", "omlx_api_key": "***"}
                assert client.post("/api/test-voice-service", json=form).json()["ok"] is True
                assert {r["auth"] for r in seen} == {expected}
            assert client.get("/api/config").json() == saved
            assert app.state.config_mgr.settings.omlx_api_key == "mac-key"
    finally:
        for srv in (mac, gpu):
            srv.shutdown()
            srv.server_close()


def test_c8_own_omlx_endpoint_ignores_what_another_service_left_behind() -> None:
    """C-8: a model switched from vLLM-Omni to its own oMLX endpoint has one address for both ASR and TTS."""
    app = create_app()
    with TestClient(app) as client:
        body = {
            "id": "mp_own_voice",
            "name": "自己的語音",
            "llm_provider": "omlx",
            "voice_pipeline": "vllm_omni",
            "voice_base_url": "http://gpu.lan:8090/v1",
            "voice_tts_base_url": "http://gpu.lan:8091/v1",
            "voice_tts_api_key": "gpu-key",
        }
        assert client.post("/api/model-profiles", json=body).status_code == 200
        switched = client.post(
            "/api/model-profiles/mp_own_voice", json={"voice_pipeline": "custom_omlx", "voice_base_url": "http://mac2.lan:8000/v1"}
        )
        assert switched.status_code == 200
        svc = app.state.voice_service
        mp = app.state.model_mgr.get("mp_own_voice")
        cfg = svc.resolve_service_config(model_profile=mp)
        base, headers = svc.get_provider(model_profile=mp).resolve_tts_endpoint(cfg)
        assert base == "http://mac2.lan:8000/v1"
        assert "gpu-key" not in headers.get("Authorization", "")


def test_c8_probe_recording_is_long_enough_for_vllm_omni() -> None:
    """C-8: vLLM-Omni answers HTTP 400 when the reference audio is shorter than one second."""
    import base64
    import io
    import wave

    from app.voice_service import _synthetic_ref_wav_b64

    with wave.open(io.BytesIO(base64.b64decode(_synthetic_ref_wav_b64()))) as clip:
        assert 1.0 <= clip.getnframes() / clip.getframerate() <= 30.0


def test_c8_providers_declare_what_they_can_do() -> None:
    """C-8: /api/voice-providers declares capabilities. What the page makes of them: ui/test_new_console_voice.py."""
    app = create_app()
    with TestClient(app) as client:
        r = client.get("/api/voice-providers")
        assert r.status_code == 200
        provs = {p["id"]: p for p in r.json()["providers"]}
        assert set(provs.keys()) == {"omlx", "vllm_omni", "sglang_omni", "openai_audio"}
        assert provs["omlx"]["capabilities"]["voice_clone"] is True
        assert provs["vllm_omni"]["capabilities"]["voice_clone"] is True
        assert provs["sglang_omni"]["capabilities"]["voice_design"] is True
        assert provs["openai_audio"]["capabilities"]["voice_clone"] is False
        assert provs["openai_audio"]["capabilities"]["voice_design"] is False
        assert provs["openai_audio"]["capabilities"]["preset"] is True


# ==============================================================================
# C-10: 3-Way Voice Source (參考音複製 / 文字描述 / 內建聲音) & Qwen3-TTS CustomVoice
# ==============================================================================


def test_c10_three_sources_zh_ja_payloads_on_omlx_vllm_omni_and_openai_separation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C-10: All 3 sources (voice_clone, voice_design, preset) x zh/ja send exact models & fields, keeping preset_voice separate from openai_voice."""
    from http.server import BaseHTTPRequestHandler
    from app.protocol import pcm16_to_wav_bytes

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    wav_reply = pcm16_to_wav_bytes(b"\x04\x00" * 1200, sample_rate=24000)
    recorded: list[dict] = []

    class _FakeTtsHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            recorded.append(body)
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(wav_reply)))
            self.end_headers()
            self.wfile.write(wav_reply)

    srv, port = _start_fake_openai_server(_FakeTtsHandler)
    try:
        app = create_app()
        with TestClient(app) as client:
            # Configure oMLX shared voice with explicit CustomVoice model
            assert client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "omlx",
                    "omlx_base_url": f"http://127.0.0.1:{port}/v1",
                    "omlx_tts_base_model": "test-omlx-Base",
                    "omlx_tts_model": "test-omlx-VoiceDesign",
                    "omlx_tts_custom_voice_model": "test-omlx-CustomVoice",
                },
            ).status_code == 200

            r_vp = client.post(
                "/api/voice-profiles",
                json={
                    "id": "vp_c10_all",
                    "name": "三來源測試聲線",
                    "tts_mode": "preset",
                    "tts_instruct": "溫柔中文描述",
                    "tts_instruct_ja": "優しい日本語の声",
                    "preset_voice": "Vivian",
                    "preset_voice_ja": "Ono_Anna",
                    "openai_voice": "nova",
                    "openai_voice_ja": "shimmer",
                },
            )
            assert r_vp.status_code == 200
            r_ch = client.post(
                "/api/profiles",
                json={"id": "c10_char", "name": "測試角十", "model_profile_id": "qwen", "voice_profile_id": "vp_c10_all"},
            )
            assert r_ch.status_code == 200

            # Upload zh & ja reference clips so voice_clone can also be tested
            for lang_slot, ref_txt in (("zh", "這是中文參考音。"), ("ja", "これは日本語の音声です。")):
                assert client.post(
                    f"/api/voice-profiles/vp_c10_all/ref-audio?lang={lang_slot}",
                    files={"file": (f"ref_{lang_slot}.wav", wav_reply, "audio/wav")},
                ).status_code == 200
                patch = {"ref_text_ja": ref_txt} if lang_slot == "ja" else {"ref_text": ref_txt}
                assert client.post("/api/voice-profiles/vp_c10_all", json=patch).status_code == 200

            # 1) oMLX: test preset, voice_design, voice_clone x zh & ja
            for mode in ("preset", "voice_design", "voice_clone"):
                assert client.post("/api/voice-profiles/vp_c10_all", json={"tts_mode": mode}).status_code == 200
                for lang_code, sample in (("zh", "早安，今天天氣真好！"), ("ja", "おはようございます！")):
                    recorded.clear()
                    r = client.post(
                        "/api/voice-profiles/vp_c10_all/test",
                        json={"lang": lang_code, "text": sample, "profile_id": "c10_char"},
                    )
                    assert r.status_code == 200
                    assert len(recorded) == 1
                    b = recorded[0]
                    if mode == "preset":
                        assert b["model"] == "test-omlx-CustomVoice"
                        assert b["voice"] == ("Ono_Anna" if lang_code == "ja" else "Vivian")
                        assert "ref_audio" not in b and "max_tokens" in b
                    elif mode == "voice_design":
                        assert b["model"] == "test-omlx-VoiceDesign"
                        assert b["instructions"] == ("優しい日本語の声" if lang_code == "ja" else "溫柔中文描述")
                        assert "ref_audio" not in b
                    else:
                        assert b["model"] == "test-omlx-Base"
                        assert b["ref_audio"] and not b["ref_audio"].startswith("data:")

            # 2) vLLM-Omni: test all 3 sources x zh & ja
            assert client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "vllm_omni",
                    "shared_voice_asr_base_url": f"http://127.0.0.1:{port}/v1",
                    "shared_voice_tts_base_url": f"http://127.0.0.1:{port}/v1",
                    "shared_voice_tts_base_model": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
                    "shared_voice_tts_design_model": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
                    "shared_voice_tts_custom_voice_model": "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
                },
            ).status_code == 200

            for mode in ("preset", "voice_design", "voice_clone"):
                assert client.post("/api/voice-profiles/vp_c10_all", json={"tts_mode": mode}).status_code == 200
                for lang_code, sample in (("zh", "你好呀！"), ("ja", "こんにちは！")):
                    recorded.clear()
                    r = client.post(
                        "/api/voice-profiles/vp_c10_all/test",
                        json={"lang": lang_code, "text": sample, "profile_id": "c10_char"},
                    )
                    assert r.status_code == 200
                    assert len(recorded) == 1
                    b = recorded[0]
                    assert "max_new_tokens" in b and "max_tokens" not in b
                    if mode == "preset":
                        assert b["model"] == "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"
                        assert b["task_type"] == "CustomVoice"
                        assert b["voice"] == ("Ono_Anna" if lang_code == "ja" else "Vivian")
                        assert "ref_audio" not in b
                    elif mode == "voice_design":
                        assert b["model"] == "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"
                        assert b["task_type"] == "VoiceDesign"
                        assert b["instructions"] == ("優しい日本語の声" if lang_code == "ja" else "溫柔中文描述")
                    else:
                        assert b["model"] == "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
                        assert b["task_type"] == "Base"
                        assert b["ref_audio"].startswith("data:audio/wav;base64,")

            # 3) Separation check: switching to openai_audio uses openai_voice/openai_voice_ja, NOT preset_voice!
            assert client.post("/api/voice-profiles/vp_c10_all", json={"tts_mode": "preset"}).status_code == 200
            assert client.post(
                "/api/config",
                json={
                    "shared_voice_provider": "openai_audio",
                    "shared_voice_asr_base_url": f"http://127.0.0.1:{port}/v1",
                    "shared_voice_tts_model": "tts-1",
                    "shared_voice_tts_voice": "alloy",
                },
            ).status_code == 200
            recorded.clear()
            assert client.post("/api/voice-profiles/vp_c10_all/test", json={"lang": "zh", "text": "早安", "profile_id": "c10_char"}).status_code == 200
            assert client.post("/api/voice-profiles/vp_c10_all/test", json={"lang": "ja", "text": "おはよう", "profile_id": "c10_char"}).status_code == 200
            assert [b["voice"] for b in recorded] == ["nova", "shimmer"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_c10_fresh_install_without_recordings_chats_with_preset_and_voice_design(
    monkeypatch: pytest.MonkeyPatch,
    isolate_gateway_data_dir: Path,
) -> None:
    """C-10: On a fresh install with ZERO reference audio files, both preset and voice_design speak cleanly in full chat."""
    from http.server import BaseHTTPRequestHandler
    from app.protocol import pcm16_to_wav_bytes

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    # Confirm voices dir has zero recordings
    voices_dir = isolate_gateway_data_dir / "voices"
    assert not voices_dir.exists() or list(voices_dir.iterdir()) == []

    wav_reply = pcm16_to_wav_bytes(b"\x05\x00" * 1200, sample_rate=24000)
    tts_bodies: list[dict] = []

    class _FakeLlmAndTtsHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path.endswith("/chat/completions"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunk = {"choices": [{"delta": {"content": "[happy] 沒有錄音也能直接開口說話喔！"}, "finish_reason": "stop"}]}
                self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            elif self.path.endswith("/audio/speech"):
                tts_bodies.append(body)
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav_reply)))
                self.end_headers()
                self.wfile.write(wav_reply)

    srv, port = _start_fake_openai_server(_FakeLlmAndTtsHandler)
    try:
        app = create_app()
        with TestClient(app) as client:
            assert client.post(
                "/api/config",
                json={"omlx_base_url": f"http://127.0.0.1:{port}/v1", "memory_embedding_provider": "none"},
            ).status_code == 200
            assert client.post(
                "/api/model-profiles/qwen",
                json={"llm_base_url": f"http://127.0.0.1:{port}/v1", "llm_model": "fake-qwen"},
            ).status_code == 200

            # 1) Fresh preset voice (defaults Serena / Ono_Anna, zero audio files)
            assert client.post("/api/voice-profiles", json={"id": "vp_fresh_preset", "name": "預設內建聲", "tts_mode": "preset"}).status_code == 200
            assert client.post("/api/profiles", json={"id": "c10_fresh", "name": "全新角色", "model_profile_id": "qwen", "voice_profile_id": "vp_fresh_preset"}).status_code == 200
            assert client.post("/api/profiles/c10_fresh/activate").status_code == 200

            tts_bodies.clear()
            r1 = client.post("/api/send-text", json={"text": "嗨！"})
            assert r1.status_code == 200 and r1.json()["ok"] is True
            assert len(tts_bodies) >= 1
            assert tts_bodies[0]["voice"] == "Serena"
            assert "CustomVoice" in tts_bodies[0]["model"]

            # 2) Fresh voice_design voice (zero audio files)
            assert client.post(
                "/api/voice-profiles",
                json={"id": "vp_fresh_design", "name": "預設描述聲", "tts_mode": "voice_design", "tts_instruct": "開朗清亮少女聲"},
            ).status_code == 200
            assert client.post("/api/profiles/c10_fresh", json={"voice_profile_id": "vp_fresh_design"}).status_code == 200

            tts_bodies.clear()
            r2 = client.post("/api/send-text", json={"text": "再試一次！"})
            assert r2.status_code == 200 and r2.json()["ok"] is True
            assert len(tts_bodies) >= 1
            assert "VoiceDesign" in tts_bodies[0]["model"]
            assert tts_bodies[0].get("instructions") == "開朗清亮少女聲"
    finally:
        srv.shutdown()
        srv.server_close()


def test_c10_preset_voices_catalog() -> None:
    """C-10: 9 Qwen3-TTS preset voices. Choosing one, and what overwriting asks: ui/test_new_console_voices.py."""
    app = create_app()
    with TestClient(app) as client:
        r = client.get("/api/voice-providers")
        assert r.status_code == 200
        voices = r.json()["preset_voices"]
        ids = {v["id"] for v in voices}
        assert ids == {"Serena", "Vivian", "Uncle_Fu", "Dylan", "Eric", "Ono_Anna", "Ryan", "Aiden", "Sohee"}
        assert all(v.get("native_lang") for v in voices)


def test_console_and_errors_say_mac_only_when_they_mean_it() -> None:
    """C-7, C-8: the shared voice service can be any of the four kinds now."""
    root = Path(__file__).resolve().parents[1]
    words = (root / "static" / "console" / "lang" / "zh-TW.js").read_text(encoding="utf-8")
    hybrid = (root / "app" / "engines" / "hybrid_engine.py").read_text(encoding="utf-8")
    for old in ("共用 Mac", "搭配 Mac", "Mac Studio 本機", "本機 oMLX 推論", "Mac Qwen3-TTS 無法連線"):
        assert old not in words + hybrid, old
