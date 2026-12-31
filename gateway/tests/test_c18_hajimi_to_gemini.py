"""C-18 tests: rename character ID `hajimi` -> `gemini` with crash-safe, idempotent migration and old-watch compat."""

from __future__ import annotations

import io
import json
import sqlite3
import time
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app.affection_store import AffectionStore
from app.hajimi_migration import migrate_hajimi_to_gemini
from app.main import create_app
from app.memory_store import MemoryStore
from app.protocol import pcm16_to_wav_bytes
from app.usage_billing import UsageStore


def _tiny_png_bytes(color: tuple[int, int, int, int] = (168, 85, 247, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (64, 64), color).save(buf, format="PNG")
    return buf.getvalue()


def _seed_legacy_hajimi_dataset(data_dir: Path) -> None:
    """Create a complete synthetic pre-C-18 dataset across all 7 data stores (never touching repo gateway/data/)."""
    # 1. profiles.json (active_id="hajimi", plus another custom character reusing hajimi's voice/avatar)
    profiles_payload = {
        "schema_version": 2,
        "active_id": "hajimi",
        "profiles": {
            "qianwen": {
                "id": "qianwen",
                "name": "千問",
                "badge": "🌸",
                "avatar_id": "qianwen",
                "model_profile_id": "qwen",
                "voice_profile_id": "qianwen",
                "engine": "omlx",
                "system_prompt": "假千問人設",
            },
            "hajimi": {
                "id": "hajimi",
                "name": "哈基米",
                "badge": "🐾",
                "avatar_id": "hajimi",
                "theme_color": "#a855f7",
                "model_profile_id": "gemini",
                "voice_profile_id": "hajimi",
                "engine": "hybrid",
                "language_mode": "ja",
                "purr_style": "cat",
                "system_prompt": "假哈基米人設",
                "ref_audio_file": "hajimi_ref.wav",
                "ref_audio_file_ja": "hajimi_ref_ja.wav",
            },
            "sidekick": {
                "id": "sidekick",
                "name": "小跟班",
                "badge": "✨",
                "avatar_id": "hajimi",
                "model_profile_id": "qwen",
                "voice_profile_id": "hajimi",
                "engine": "omlx",
                "system_prompt": "假跟班人設",
            },
        },
    }
    (data_dir / "profiles.json").write_text(json.dumps(profiles_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 2. voice_profiles.json + voices/*hajimi*
    voices_dir = data_dir / "voices"
    voices_dir.mkdir(parents=True, exist_ok=True)
    wav_zh = pcm16_to_wav_bytes(b"\x01\x00" * 600, sample_rate=24000)
    wav_ja = pcm16_to_wav_bytes(b"\x02\x00" * 600, sample_rate=24000)
    (voices_dir / "hajimi_ref.wav").write_bytes(wav_zh)
    (voices_dir / "hajimi_ref_ja.wav").write_bytes(wav_ja)
    (voices_dir / "qianwen_ref.wav").write_bytes(wav_zh)

    vp_payload = {
        "voice_profiles": {
            "qianwen": {
                "id": "qianwen",
                "name": "千問聲線",
                "tts_mode": "voice_clone",
                "ref_audio_file": "qianwen_ref.wav",
                "ref_text": "千問樣本",
            },
            "hajimi": {
                "id": "hajimi",
                "name": "哈基米聲線",
                "tts_mode": "voice_clone",
                "ref_audio_file": "hajimi_ref.wav",
                "ref_text": "哈基米中文樣本",
                "ref_audio_file_ja": "hajimi_ref_ja.wav",
                "ref_text_ja": "ハージーミー日本語サンプル",
            },
        }
    }
    (data_dir / "voice_profiles.json").write_text(json.dumps(vp_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 3. rigs/hajimi/
    rig_dir = data_dir / "rigs" / "hajimi"
    rig_dir.mkdir(parents=True, exist_ok=True)
    (rig_dir / "01_face.png").write_bytes(_tiny_png_bytes())
    rig_json = {
        "avatar_id": "hajimi",
        "version": 123456,
        "canvas_w": 64,
        "canvas_h": 64,
        "anchors": {"face_box": [0.2, 0.2, 0.6, 0.6], "eye_y": 0.4, "mouth_box": [0.4, 0.6, 0.2, 0.1]},
        "framing": {"scale": 1.0, "offset_x": 0.0, "offset_y": 0.0},
        "physics": {"blush_tint": "#e879f9"},
        "layers": [
            {
                "id": "face",
                "file": "01_face.png",
                "role": "face",
                "group": "head",
                "z_index": 1,
                "x": 0.0,
                "y": 0.0,
                "w": 1.0,
                "h": 1.0,
                "visible": True,
            }
        ],
    }
    (rig_dir / "rig.json").write_text(json.dumps(rig_json, ensure_ascii=False, indent=2), encoding="utf-8")

    # 4. history_hajimi.json & summary_hajimi.json
    history_payload = [
        {"id": "m1", "role": "user", "text": "我最喜歡吃抹茶蛋糕", "profile_id": "hajimi", "timestamp": 1700000001.0},
        {"id": "m2", "role": "assistant", "text": "哈基米記下來了喵！", "profile_id": "hajimi", "timestamp": 1700000002.0},
    ]
    (data_dir / "history_hajimi.json").write_text(json.dumps(history_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    summary_payload = {
        "summary": "主人之前提到最愛吃抹茶蛋糕。",
        "summarized_up_to_id": "m2",
        "summarized_count": 2,
        "updated_at": 1700000010.0,
    }
    (data_dir / "summary_hajimi.json").write_text(json.dumps(summary_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 5. memory.db (memories.scope + extract_progress.profile_id)
    mem_store = MemoryStore(db_path=data_dir / "memory.db")
    mem_store.add_memory("和哈基米約好週末去吃抹茶蛋糕", scope="hajimi", kind="core", importance=5)
    mem_store.add_memory("主人戴的是手錶", scope="shared", kind="note", importance=3)
    mem_store.save_extract_progress("hajimi", "m2")

    # 6. affection.db (affection_state.profile_id)
    aff_store = AffectionStore(db_path=data_dir / "affection.db")
    aff_store.set_score("hajimi", 78)

    # 7. mcp_servers.json (allowed_profiles) — real McpManager schema uses a list under "servers"
    mcp_payload = {
        "servers": [
            {
                "id": "cal",
                "name": "測試日曆",
                "transport": "http",
                "url": "http://127.0.0.1:9999/mcp",
                "enabled": True,
                "allowed_profiles": ["qianwen", "hajimi"],
            }
        ]
    }
    (data_dir / "mcp_servers.json").write_text(json.dumps(mcp_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 8. usage.db (keyed by model_profile_id="gemini" -> MUST remain untouched)
    usage_store = UsageStore(db_path=data_dir / "usage.db")
    usage_store.record("gemini", requests=3, input_tokens=300, output_tokens=120, cost_usd=0.01)


def test_c18_full_migration_and_idempotent_second_startup(isolate_gateway_data_dir: Path) -> None:
    """C-18: Full startup migration moves all 7 data types, keeps one 哈基米, preserves usage, and is idempotent."""
    _seed_legacy_hajimi_dataset(isolate_gateway_data_dir)

    app1 = create_app()
    assert app1.state.profile_mgr.active_id == "gemini"
    all_pids = list(app1.state.profile_mgr._profiles.keys())
    assert "hajimi" not in all_pids
    assert all_pids.count("gemini") == 1
    assert [p.name for p in app1.state.profile_mgr._profiles.values()].count("哈基米") == 1

    # Character fields & cross-character references
    gem = app1.state.profile_mgr.get("gemini")
    assert gem is not None
    assert gem.name == "哈基米"
    assert gem.avatar_id == "gemini"
    assert gem.voice_profile_id == "gemini"
    assert gem.model_profile_id == "gemini"
    sidekick = app1.state.profile_mgr.get("sidekick")
    assert sidekick is not None
    assert sidekick.avatar_id == "gemini"
    assert sidekick.voice_profile_id == "gemini"

    # Voice profile + audio clips
    assert app1.state.voice_mgr.get("hajimi") is None
    vp = app1.state.voice_mgr.get("gemini")
    assert vp is not None
    assert vp.ref_audio_file == "gemini_ref.wav"
    assert vp.ref_audio_file_ja == "gemini_ref_ja.wav"
    assert (isolate_gateway_data_dir / "voices" / "gemini_ref.wav").is_file()
    assert (isolate_gateway_data_dir / "voices" / "gemini_ref_ja.wav").is_file()
    assert not (isolate_gateway_data_dir / "voices" / "hajimi_ref.wav").exists()
    assert not (isolate_gateway_data_dir / "voices" / "hajimi_ref_ja.wav").exists()

    # Rig directory + rig.json avatar_id
    assert not (isolate_gateway_data_dir / "rigs" / "hajimi").exists()
    rig = app1.state.rig_mgr.get_rig("gemini")
    assert rig is not None and rig["avatar_id"] == "gemini"

    # History & summary
    assert not (isolate_gateway_data_dir / "history_hajimi.json").exists()
    assert not (isolate_gateway_data_dir / "summary_hajimi.json").exists()
    hist = app1.state.hub.get_history("gemini")
    assert len(hist) == 2 and all(m["profile_id"] == "gemini" for m in hist)
    assert "抹茶蛋糕" in app1.state.hub.get_session_summary("gemini")["summary"]

    # Long-term memory + FTS + extract_progress
    mems = app1.state.memory_store.list_memories(scope="gemini")
    assert any("抹茶蛋糕" in m["content"] and m["scope"] == "gemini" for m in mems)
    assert app1.state.memory_store.list_memories(scope="hajimi") == []
    assert app1.state.memory_store.extract_progress("gemini") == "m2"
    assert app1.state.memory_store.extract_progress("hajimi") == ""
    mem_block = app1.state.memory_store.build_prompt_block("gemini", profile_name="哈基米")
    assert "抹茶蛋糕" in mem_block and "手錶" in mem_block

    # Affection preserved
    assert app1.state.affection_store.get_state("gemini")["score"] == 78

    # MCP allowed_profiles preserved
    srv = app1.state.mcp_mgr.get("cal")
    assert srv is not None
    assert srv.allowed_profiles == ["qianwen", "gemini"]

    # Usage stats (keyed by model profile "gemini") untouched
    assert app1.state.billing_svc.usage_store.get_stats("gemini")["month"]["requests"] == 3

    # Backup folder created and preserves original files
    backups = list((isolate_gateway_data_dir / "backups").glob("hajimi_to_gemini_*"))
    assert len(backups) == 1
    assert (backups[0] / "profiles.json").is_file()
    assert (backups[0] / "memory.db").is_file()
    assert (backups[0] / "affection.db").is_file()

    # Second startup MUST be a complete no-op (no new backup, identical files)
    snap_before = {
        p.name: p.read_bytes()
        for p in (
            isolate_gateway_data_dir / "profiles.json",
            isolate_gateway_data_dir / "voice_profiles.json",
            isolate_gateway_data_dir / "history_gemini.json",
            isolate_gateway_data_dir / "summary_gemini.json",
            isolate_gateway_data_dir / "mcp_servers.json",
        )
    }
    rep2 = migrate_hajimi_to_gemini(isolate_gateway_data_dir)
    assert rep2.migrated is False
    assert rep2.conflicted is False
    assert rep2.warnings == []
    assert list((isolate_gateway_data_dir / "backups").glob("hajimi_to_gemini_*")) == backups
    for fname, raw_bytes in snap_before.items():
        assert (isolate_gateway_data_dir / fname).read_bytes() == raw_bytes


def test_c18_resumes_partial_migration_and_simulated_midway_crash(
    isolate_gateway_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C-18: Resumes cleanly when profiles.json is already `gemini` or when a crash stops mid-migration."""
    _seed_legacy_hajimi_dataset(isolate_gateway_data_dir)

    # Case A: Simulated power cut right before atomic_write_json writes profiles.json
    import app.hajimi_migration as mig_mod

    orig_atomic = mig_mod.atomic_write_json
    call_count = {"n": 0}

    def _crash_on_profiles(path: Path, data):
        call_count["n"] += 1
        if path.name == "profiles.json":
            raise OSError("Simulated power failure before profiles.json")
        return orig_atomic(path, data)

    monkeypatch.setattr(mig_mod, "atomic_write_json", _crash_on_profiles)
    with pytest.raises(OSError, match="Simulated power failure"):
        migrate_hajimi_to_gemini(isolate_gateway_data_dir)

    # Old files MUST STILL EXIST because Phase 4 never ran before the crash!
    assert (isolate_gateway_data_dir / "rigs" / "hajimi").is_dir()
    assert (isolate_gateway_data_dir / "voices" / "hajimi_ref.wav").is_file()
    assert (isolate_gateway_data_dir / "history_hajimi.json").is_file()
    assert (isolate_gateway_data_dir / "summary_hajimi.json").is_file()
    assert (isolate_gateway_data_dir / ".hajimi_migration_state.json").is_file()

    # Restore normal writes -> next startup resumes and finishes cleanly!
    monkeypatch.setattr(mig_mod, "atomic_write_json", orig_atomic)
    app = create_app()
    assert app.state.profile_mgr.active_id == "gemini"
    assert not (isolate_gateway_data_dir / "rigs" / "hajimi").exists()
    assert not (isolate_gateway_data_dir / "voices" / "hajimi_ref.wav").exists()
    assert not (isolate_gateway_data_dir / "history_hajimi.json").exists()
    assert not (isolate_gateway_data_dir / ".hajimi_migration_state.json").exists()
    assert app.state.affection_store.get_state("gemini")["score"] == 78
    assert len(app.state.hub.get_history("gemini")) == 2

    # Case B: profiles.json is ALREADY `gemini` (no `hajimi`), but leftover legacy history/summary still exist
    (isolate_gateway_data_dir / "history_gemini.json").unlink()
    (isolate_gateway_data_dir / "history_hajimi.json").write_text(
        json.dumps([{"id": "left1", "role": "user", "text": "遺留對話", "profile_id": "hajimi", "timestamp": 1.0}]),
        encoding="utf-8",
    )
    rep_leftover = migrate_hajimi_to_gemini(isolate_gateway_data_dir)
    assert rep_leftover.conflicted is False
    assert rep_leftover.migrated is True
    assert "history" in rep_leftover.steps_done
    assert not (isolate_gateway_data_dir / "history_hajimi.json").exists()
    migrated_h = json.loads((isolate_gateway_data_dir / "history_gemini.json").read_text(encoding="utf-8"))
    assert migrated_h[0]["text"] == "遺留對話" and migrated_h[0]["profile_id"] == "gemini"


def test_c18_conflict_existing_gemini_character_aborts_and_warns_web_console(isolate_gateway_data_dir: Path) -> None:
    """C-18: If a separate `gemini` character already exists alongside `hajimi`, abort without overwriting and warn UI."""
    _seed_legacy_hajimi_dataset(isolate_gateway_data_dir)
    profs_path = isolate_gateway_data_dir / "profiles.json"
    raw = json.loads(profs_path.read_text(encoding="utf-8"))
    raw["profiles"]["gemini"] = {
        "id": "gemini",
        "name": "自建雙子座",
        "badge": "⭐",
        "avatar_id": "gemini",
        "engine": "hybrid",
        "system_prompt": "使用者自己建的 gemini 角色，不能被覆蓋",
    }
    profs_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")

    app = create_app()
    # Neither character is overwritten; legacy files stay intact
    assert app.state.profile_mgr.get("hajimi") is not None
    assert app.state.profile_mgr.get("hajimi").name == "哈基米"
    assert app.state.profile_mgr.get("gemini") is not None
    assert app.state.profile_mgr.get("gemini").name == "自建雙子座"
    assert (isolate_gateway_data_dir / "history_hajimi.json").is_file()
    assert (isolate_gateway_data_dir / "rigs" / "hajimi").is_dir()

    with TestClient(app) as client:
        res = client.get("/api/storage/warnings")
        assert res.status_code == 200
        warnings = res.json()["warnings"]
        assert any(w.get("store") == "hajimi_migration" and "gemini" in w.get("message", "") for w in warnings)

        with client.websocket_connect("/ws/monitor") as mon_ws:
            welcome = mon_ws.receive_json()
            ws_warns = welcome.get("storage_warnings") or []
            assert any(w.get("store") == "hajimi_migration" and "覆蓋" in w.get("message", "") for w in ws_warns)


def test_c18_corrupt_files_do_not_crash_and_healthy_artifacts_still_migrate(isolate_gateway_data_dir: Path) -> None:
    """C-18: Corrupt DB or JSON files emit warnings and are preserved safely while healthy artifacts still migrate."""
    _seed_legacy_hajimi_dataset(isolate_gateway_data_dir)
    # Corrupt history_hajimi.json and memory.db, keep profiles.json & affection.db & rigs/hajimi healthy
    (isolate_gateway_data_dir / "history_hajimi.json").write_text("{corrupt json!!!", encoding="utf-8")
    (isolate_gateway_data_dir / "memory.db").write_bytes(b"NOT_A_VALID_SQLITE_HEADER_000000")

    app = create_app()
    # Healthy artifacts still migrated cleanly
    assert app.state.profile_mgr.get("gemini") is not None
    assert app.state.profile_mgr.get("hajimi") is None
    assert app.state.affection_store.get_state("gemini")["score"] == 78
    assert app.state.rig_mgr.get_rig("gemini") is not None
    # Corrupt history quarantined, corrupt memory.db quarantined by MemoryStore, both surfaced in storage_warnings
    assert not (isolate_gateway_data_dir / "history_hajimi.json").exists()
    assert list(isolate_gateway_data_dir.glob("history_hajimi.json.corrupt-*"))
    assert list(isolate_gateway_data_dir.glob("memory.db.corrupt-*"))

    with TestClient(app) as client:
        warnings = client.get("/api/storage/warnings").json()["warnings"]
        stores = {w["store"] for w in warnings}
        assert "hajimi_migration" in stores
        assert "memory" in stores


def test_c18_legacy_watch_compat_accepts_hajimi_for_profile_and_rigs(isolate_gateway_data_dir: Path) -> None:
    """C-18: Un-updated watch apps sending `hajimi` over WebSocket or HTTP rigs still work against migrated Gateway."""
    _seed_legacy_hajimi_dataset(isolate_gateway_data_dir)
    app = create_app()
    # Start on qianwen so switching to hajimi is observable
    app.state.profile_mgr.activate("qianwen")

    with TestClient(app) as client:
        # Old watch fetches rig & layer & face using legacy `hajimi` ID
        r_rig = client.get("/api/rigs/hajimi")
        assert r_rig.status_code == 200
        body = r_rig.json()
        assert body["exists"] is True
        assert body["rig"]["avatar_id"] == "gemini"

        r_asset = client.get("/api/rigs/hajimi/assets/01_face.png")
        assert r_asset.status_code == 200 and r_asset.content[:8] == b"\x89PNG\r\n\x1a\n"

        r_face = client.get("/api/rigs/hajimi/face.webp")
        assert r_face.status_code == 200 and r_face.headers["content-type"].startswith("image/webp")

        # Old watch sends `set_profile: hajimi` over WebSocket -> activates `gemini`
        with client.websocket_connect("/ws/watch") as watch_ws:
            welcome = watch_ws.receive_json()
            assert welcome["type"] == "welcome"
            assert welcome["profile_id"] == "qianwen"
            assert any(p["id"] == "gemini" and p["name"] == "哈基米" for p in welcome["profiles"])

            watch_ws.send_json({"type": "set_profile", "profile_id": "hajimi"})
            ev = watch_ws.receive_json()
            while ev.get("type") == "telemetry_badge":
                ev = watch_ws.receive_json()
            assert ev["type"] == "profile_changed"
            assert ev["profile_id"] == "gemini"
            assert ev["avatar_id"] == "gemini"
            assert ev["name"] == "哈基米"


def test_c18_corrupt_profiles_json_still_migrates_healthy_dbs_and_warns(isolate_gateway_data_dir: Path) -> None:
    """C-18: Corrupt profiles.json warns and preserves original without blocking healthy DB migration."""
    _seed_legacy_hajimi_dataset(isolate_gateway_data_dir)
    (isolate_gateway_data_dir / "profiles.json").write_text("{broken profiles json", encoding="utf-8")

    app = create_app()
    assert app.state.affection_store.get_state("gemini")["score"] == 78
    assert app.state.memory_store.extract_progress("gemini") == "m2"
    assert list(isolate_gateway_data_dir.glob("profiles.json.corrupt-*"))
    with TestClient(app) as client:
        warnings = client.get("/api/storage/warnings").json()["warnings"]
        assert any(w.get("store") == "hajimi_migration" and w.get("filename") == "profiles.json" for w in warnings)


def test_c18_character_gemini_and_model_profile_gemini_stay_independent(isolate_gateway_data_dir: Path) -> None:
    """C-18: Switching character `gemini` to another model keeps model profile `gemini` and its usage untouched."""
    _seed_legacy_hajimi_dataset(isolate_gateway_data_dir)
    app = create_app()
    with TestClient(app) as client:
        r = client.post("/api/profiles/gemini", json={"model_profile_id": "qwen"})
        assert r.status_code == 200
        assert r.json()["id"] == "gemini"
        assert r.json()["model_profile_id"] == "qwen"
        # ModelProfile "gemini" and its usage remain completely separate and intact
        assert app.state.model_mgr.get("gemini") is not None
        assert app.state.billing_svc.usage_store.get_stats("gemini")["month"]["requests"] == 3


def test_c18_voice_id_already_taken_still_moves_character_and_keeps_both_voices(isolate_gateway_data_dir: Path) -> None:
    """Another voice named `gemini` must not leave two 哈基米 in the list, nor swap the recordings."""
    _seed_legacy_hajimi_dataset(isolate_gateway_data_dir)
    voices_path = isolate_gateway_data_dir / "voice_profiles.json"
    raw = json.loads(voices_path.read_text(encoding="utf-8"))
    raw["voice_profiles"]["gemini"] = {
        "id": "gemini",
        "name": "我的聲線",
        "tts_mode": "voice_clone",
        "ref_audio_file": "gemini_ref.wav",
        "ref_text": "這是我錄的",
    }
    voices_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    mine = isolate_gateway_data_dir / "voices" / "gemini_ref.wav"
    mine.write_bytes(b"RIFF-my-own-recording")
    hers = (isolate_gateway_data_dir / "voices" / "hajimi_ref.wav").read_bytes()

    app = create_app()
    ids = [p.id for p in app.state.profile_mgr._profiles.values() if p.name == "哈基米"]
    assert ids == ["gemini"]
    voice_mgr = app.state.voice_mgr
    assert voice_mgr.get("gemini").name == "我的聲線" and mine.read_bytes() == b"RIFF-my-own-recording"
    bound = voice_mgr.resolve_for_character(app.state.profile_mgr.get("gemini"))
    assert bound.id == "hajimi" and voice_mgr.get_ref_audio_path(bound).read_bytes() == hers
    assert not (isolate_gateway_data_dir / "history_hajimi.json").exists()

    backups = list((isolate_gateway_data_dir / "backups").glob("hajimi_to_gemini_*"))
    assert migrate_hajimi_to_gemini(isolate_gateway_data_dir).migrated is False
    assert list((isolate_gateway_data_dir / "backups").glob("hajimi_to_gemini_*")) == backups
