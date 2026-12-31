from __future__ import annotations

import json
from pathlib import Path

import pytest
from art_source import put_drawing
from fastapi.testclient import TestClient

from app.languages import Speech
from app.main import create_app


@pytest.mark.parametrize(
    "mp_id,mp_payload,expected_engine",
    [
        ("qwen", None, "omlx"),
        ("gemini", None, "hybrid"),
        (
            "mp_gem_live",
            {
                "id": "mp_gem_live",
                "name": "GemLive",
                "llm_provider": "gemini",
                "voice_pipeline": "gemini_live",
            },
            "gemini_live",
        ),
        (
            "mp_oai",
            {
                "id": "mp_oai",
                "name": "Compat",
                "llm_provider": "openai_compat",
                "llm_preset": "deepseek",
                "llm_model": "deepseek-chat",
            },
            "openai_compat",
        ),
        (
            "mp_ant",
            {
                "id": "mp_ant",
                "name": "Anthropic",
                "llm_provider": "anthropic",
                "llm_model": "claude-haiku-4-5",
            },
            "anthropic",
        ),
        (
            "mp_muse",
            {
                "id": "mp_muse",
                "name": "Muse",
                "llm_provider": "muse_bridge",
            },
            "muse_bridge",
        ),
    ],
)
def test_e12_character_engine_persists_across_restart_for_all_engines(
    mp_id: str,
    mp_payload: dict | None,
    expected_engine: str,
) -> None:
    """E-12: qianwen, gemini, and custom characters keep their ModelProfile's engine before and after restart."""
    app1 = create_app()
    with TestClient(app1) as client1:
        if mp_payload is not None:
            r_mp = client1.post("/api/model-profiles", json=mp_payload)
            assert r_mp.status_code == 200

        # Create a custom fake character
        r_char = client1.post(
            "/api/profiles",
            json={"id": "tester_char", "name": "測試角色", "model_profile_id": "qwen"},
        )
        assert r_char.status_code == 200

        for pid in ("qianwen", "gemini", "tester_char"):
            r_upd = client1.post(f"/api/profiles/{pid}", json={"model_profile_id": mp_id})
            assert r_upd.status_code == 200
            body = r_upd.json()
            assert body["model_profile_id"] == mp_id
            assert body["engine"] == expected_engine

        # Activate gemini so watchbot_engine sync is also verified across restart
        r_act = client1.post("/api/profiles/gemini/activate")
        assert r_act.status_code == 200
        assert app1.state.profile_mgr.active_profile.engine == expected_engine

    # Simulate a full Gateway restart against the exact same isolated data_dir
    app2 = create_app()
    for pid in ("qianwen", "gemini", "tester_char"):
        prof = app2.state.profile_mgr.get(pid)
        assert prof is not None
        assert prof.model_profile_id == mp_id
        assert prof.engine == expected_engine
        if expected_engine in ("hybrid", "gemini_live"):
            assert prof.enabled_engines == ["hybrid", "gemini_live"]
        else:
            assert prof.enabled_engines == [expected_engine]
    assert app2.state.config_mgr.settings.watchbot_engine == expected_engine


def test_e12_startup_reconciles_stale_engine_and_preserves_legacy_unbound_profiles(
    isolate_gateway_data_dir: Path,
) -> None:
    """E-12: Stale engine on disk is reconciled from bound ModelProfile; legacy unbound profiles keep legacy migration."""
    # 1) Legacy profiles.json WITHOUT model_profile_id (qianwen=omlx, gemini=gemini_live)
    legacy_profiles = {
        "active_id": "gemini",
        "profiles": {
            "qianwen": {"id": "qianwen", "name": "千問", "engine": "omlx"},
            "gemini": {"id": "gemini", "name": "哈基米", "engine": "gemini_live"},
        },
    }
    (isolate_gateway_data_dir / "profiles.json").write_text(
        json.dumps(legacy_profiles, ensure_ascii=False),
        encoding="utf-8",
    )
    app_legacy = create_app()
    assert app_legacy.state.profile_mgr.get("qianwen").engine == "omlx"
    assert app_legacy.state.profile_mgr.get("qianwen").model_profile_id == "qwen"
    assert app_legacy.state.profile_mgr.get("gemini").engine == "gemini_live"
    assert app_legacy.state.profile_mgr.get("gemini").model_profile_id == "gemini"

    # 2) Corrupt/stale `engine` written to profiles.json while bound to a different ModelProfile -> startup reconciles it
    raw = json.loads((isolate_gateway_data_dir / "profiles.json").read_text(encoding="utf-8"))
    raw["profiles"]["gemini"]["model_profile_id"] = "qwen"
    raw["profiles"]["gemini"]["engine"] = "hybrid"  # stale!
    raw["profiles"]["qianwen"]["model_profile_id"] = "gemini"
    raw["profiles"]["qianwen"]["engine"] = "omlx"  # stale!
    (isolate_gateway_data_dir / "profiles.json").write_text(
        json.dumps(raw, ensure_ascii=False),
        encoding="utf-8",
    )

    app_reconciled = create_app()
    assert app_reconciled.state.profile_mgr.get("gemini").engine == "omlx"
    assert app_reconciled.state.profile_mgr.get("qianwen").engine == "gemini_live"


# ---------------------------------------------------------------------------
# C-5: Character-specific text moved out of code into character_defaults.json
# ---------------------------------------------------------------------------


def test_c5_character_defaults_json_has_exact_seven_characters() -> None:
    """C-5: character_defaults.json holds exactly the 7 default characters."""
    from app.profiles import load_character_defaults

    defaults = load_character_defaults()
    assert set(defaults.keys()) == {"qianwen", "gemini", "deepseek", "grok", "claude", "glm", "gpt"}

    for pid, entry in defaults.items():
        assert (entry.get("system_prompt") or "").strip(), f"{pid} missing system_prompt"
        bond = entry.get("bond")
        assert isinstance(bond, dict), f"{pid} missing bond"
        assert 0 <= int(bond["initial_score"]) <= 100
        tiers = bond.get("tiers") or {}
        assert set(tiers.keys()) == {"1", "2", "3", "4", "5"}
        for lv in ("1", "2", "3", "4", "5"):
            assert (tiers[lv].get("title") or "").strip(), f"{pid} tier {lv} missing title"
            assert (tiers[lv].get("guidance") or "").strip(), f"{pid} tier {lv} missing guidance"


def test_c5_exact_id_only_no_substring_or_avatar_id_leakage() -> None:
    """C-5: deepseek_2 and characters reusing another character's avatar_id must get generic defaults."""
    from datetime import datetime, timedelta, timezone

    from app.affection_store import DEFAULT_BOND_PROFILE
    from app.profiles import build_effective_system_prompt

    now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone(timedelta(hours=8)))
    app = create_app()
    with TestClient(app) as client:
        cases = [
            {"id": "deepseek_2", "name": "星野", "avatar_id": "deepseek", "ja_name_kana": "ホシノ"},
            {"id": "grok_copy", "name": "小月", "avatar_id": "grok", "ja_name_kana": "コヅキ"},
            {"id": "gemini_clone", "name": "小光", "avatar_id": "gemini", "ja_name_kana": "ヒカリ"},
            {"id": "claude_alt", "name": "小雲", "avatar_id": "claude", "ja_name_kana": "クモ"},
        ]
        for payload in cases:
            put_drawing(app.state.rig_mgr.folder, payload["avatar_id"], payload["avatar_id"])
            r = client.post("/api/profiles", json=payload)
            assert r.status_code == 200
            body = r.json()["profile"]
            assert body["avatar_id"] == payload["avatar_id"]
            assert body["bond"] is None
            assert body["ja_persona"] == ""
            assert body["ja_example"] == ""
            assert body["has_character_default"] is False
            assert body["affection"]["score"] == DEFAULT_BOND_PROFILE["initial_score"]
            assert body["affection"]["title"] == DEFAULT_BOND_PROFILE["tiers"][2][0]

            prof = app.state.profile_mgr.get(payload["id"])
            assert prof is not None
            aff_block = app.state.affection_store.build_prompt_block(prof.id, enabled=True)
            assert "大肥魚" not in aff_block
            assert "グロス" not in aff_block

            ja_prof = prof.model_copy(update={"language_mode": "ja"})
            ja_prompt = build_effective_system_prompt(
                ja_prof,
                affection_block=aff_block,
                now=now,
            )
            assert f"保持「{prof.ja_name_kana}」原本的性格與語氣，" in ja_prompt  # nothing else says 星野
            assert "お帰りなさい。||歡迎回來。" in ja_prompt  # the example for everybody, without 主人 like her persona
            assert "グロス" not in ja_prompt
            assert "ハージーミー" not in ja_prompt
            assert "チェンウェン" not in ja_prompt


def test_c5_new_character_never_turns_into_a_default_character() -> None:
    """C-5: an id made from the model name (e.g. "deepseek") must not hand out that default character's texts."""
    from app.affection_store import DEFAULT_BOND_PROFILE
    from app.profiles import load_character_defaults

    defaults = load_character_defaults()
    app = create_app()
    with TestClient(app) as client:
        existing = {p["id"] for p in client.get("/api/profiles").json()["profiles"]}
        free = [pid for pid in defaults if pid not in existing]
        assert free, "a fresh install must have unused default ids, otherwise this test checks nothing"
        for i, pid in enumerate(free):
            # What the console sends: a name and a model, no id
            r = client.post("/api/profiles", json={"name": f"新角色{i}", "openai_preset": pid})
            assert r.status_code == 200, r.text
            body = r.json()["profile"]
            assert body["id"] not in defaults
            assert body["has_character_default"] is False
            assert body["bond"] is None and body["ja_persona"] == "" and body["ja_example"] == ""
            assert body["affection"]["score"] == DEFAULT_BOND_PROFILE["initial_score"]
            assert body["system_prompt"] != defaults[pid]["system_prompt"]

        # Creating the default character itself (same name) still gives it back completely
        pid = free[0]
        r = client.post("/api/profiles", json={"id": pid, "name": defaults[pid]["name"], "openai_preset": pid})
        assert r.status_code == 200, r.text
        assert r.json()["profile"]["bond"] == defaults[pid]["bond"]


def test_c5_v1_migration_one_time_user_clear_persists_and_custom_bond_applies(
    isolate_gateway_data_dir: Path,
) -> None:
    """C-5: v1->v2 migration runs once, respects cleared fields across restart, and applies custom bond/ja text."""
    from datetime import datetime, timedelta, timezone

    from app.affection_store import DEFAULT_BOND_PROFILE
    from app.profiles import (
        PROFILES_SCHEMA_VERSION,
        build_effective_system_prompt,
        load_character_defaults,
    )

    now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone(timedelta(hours=8)))
    v1_data = {
        "active_id": "qianwen",
        "profiles": {
            "qianwen": {"id": "qianwen", "name": "測試千問", "system_prompt": "假千問人設"},
            "gemini": {"id": "gemini", "name": "測試哈基米", "system_prompt": "假哈基米人設"},
            "deepseek": {"id": "deepseek", "name": "測試肥魚", "system_prompt": "假肥魚人設"},
            "grok": {"id": "grok", "name": "測試格蘿絲", "system_prompt": "假格蘿絲人設"},
            "claude": {"id": "claude", "name": "測試小克", "system_prompt": "假小克人設"},
            "glm": {"id": "glm", "name": "測試狐子", "system_prompt": "假狐子人設"},
            "gpt": {"id": "gpt", "name": "測試霜月", "system_prompt": "假霜月人設"},
            "custom_star": {"id": "custom_star", "name": "星璃", "system_prompt": "假自訂角色人設"},
        },
    }
    pfile = isolate_gateway_data_dir / "profiles.json"
    pfile.write_text(json.dumps(v1_data, ensure_ascii=False), encoding="utf-8")

    # 1) First boot migrates v1 -> v2
    app1 = create_app()
    saved_v2 = json.loads(pfile.read_text(encoding="utf-8"))
    assert saved_v2["schema_version"] == PROFILES_SCHEMA_VERSION

    defaults = load_character_defaults()
    for pid in ("qianwen", "gemini", "deepseek", "grok", "claude", "glm", "gpt"):
        prof = app1.state.profile_mgr.get(pid)
        assert prof is not None
        assert prof.bond is not None
        assert prof.bond["initial_score"] == defaults[pid]["bond"]["initial_score"]
        assert prof.speaking.get("ja", "") == defaults[pid]["speaking"].get("ja", "")

    custom = app1.state.profile_mgr.get("custom_star")
    assert custom is not None
    assert custom.bond is None
    assert custom.ja_persona == ""
    assert custom.ja_example == ""

    # 2) User clears qianwen's bond/ja_persona/ja_example, and customizes custom_star's bond/ja text
    custom_bond = {
        "initial_score": 30,
        "tiers": {
            "1": {"title": "星塵初遇", "guidance": "保持禮貌距離，叫對方旅人。"},
            "2": {"title": "並肩觀星", "guidance": "輕鬆聊天，偶爾分享趣事。"},
            "3": {"title": "星河同行", "guidance": "主動關心對方今天累不累。"},
            "4": {"title": "專屬星標", "guidance": "語氣親暱直率，會小小撒嬌。"},
            "5": {"title": "雙星相依", "guidance": "毫無保留的信任與偏心。"},
        },
    }
    with TestClient(app1) as client1:
        r_clear = client1.post(
            "/api/profiles/qianwen",
            json={"bond": None, "ja_persona": "", "ja_example": ""},
        )
        assert r_clear.status_code == 200
        assert r_clear.json()["bond"] is None

        r_cust = client1.post(
            "/api/profiles/custom_star",
            json={
                "bond": custom_bond,
                "ja_persona": "1. 自稱「ボク」、稱呼對方「キミ」。",
                "ja_example": "やっほー、キミ！||嗨呀，你來啦！",
            },
        )
        assert r_cust.status_code == 200
        assert r_cust.json()["bond"]["tiers"]["3"]["title"] == "星河同行"

    # 3) Second boot MUST NOT re-migrate cleared qianwen fields, and MUST preserve custom_star edits
    app2 = create_app()
    qw2 = app2.state.profile_mgr.get("qianwen")
    assert qw2 is not None
    assert qw2.bond is None
    assert qw2.ja_persona == ""
    assert qw2.ja_example == ""
    qw_aff = app2.state.affection_store.get_state("qianwen")
    assert qw_aff["title"] == DEFAULT_BOND_PROFILE["tiers"][2][0]

    cs2 = app2.state.profile_mgr.get("custom_star")
    assert cs2 is not None
    assert cs2.bond is not None
    assert cs2.bond["initial_score"] == 30
    app2.state.affection_store.set_score("custom_star", 50)
    aff_block = app2.state.affection_store.build_prompt_block("custom_star", enabled=True)
    assert "星河同行" in aff_block
    assert "主動關心對方今天累不累" in aff_block

    for sub_mode, live, expect_example in (
        ("zh-TW", False, True),
        ("ja", False, False),
        ("zh-TW", True, False),
    ):
        prompt = build_effective_system_prompt(
            cs2.model_copy(update={"language_mode": "ja"}),
            Speech("ja", sub_mode),
            for_live_audio=live,
            affection_block=aff_block,
            now=now,
        )
        assert "自稱「ボク」、稱呼對方「キミ」" in prompt
        assert ("やっほー、キミ！||嗨呀，你來啦！" in prompt) is expect_example


def test_c5_reset_prompt_defaults_and_old_version_rollback_compat(
    isolate_gateway_data_dir: Path,
) -> None:
    """C-5: reset-prompt restores per-character defaults vs generic fallback, and v2 JSON loads on v1 schema."""
    from pydantic import BaseModel, ConfigDict

    from app.profiles import build_default_custom_prompt, load_character_defaults

    defaults = load_character_defaults()
    app = create_app()
    with TestClient(app) as client:
        # Create fake characters using default IDs (glm, grok, deepseek, claude) + one non-default ID
        for pid, name in (
            ("glm", "假狐子"),
            ("grok", "假格蘿絲"),
            ("deepseek", "假肥魚"),
            ("claude", "假小克"),
            ("fake_custom", "假自訂"),
        ):
            r = client.post("/api/profiles", json={"id": pid, "name": name, "system_prompt": "被改壞的人設"})
            assert r.status_code == 200

        for pid in ("qianwen", "gemini", "glm", "grok", "deepseek", "claude"):
            r_res = client.post(f"/api/profiles/{pid}/reset-prompt")
            assert r_res.status_code == 200
            prof_json = r_res.json()["profile"]
            assert prof_json["has_character_default"] is True
            assert prof_json["system_prompt"] == defaults[pid]["system_prompt"]

        r_cust = client.post("/api/profiles/fake_custom/reset-prompt")
        assert r_cust.status_code == 200
        cust_json = r_cust.json()["profile"]
        assert cust_json["has_character_default"] is False
        assert cust_json["system_prompt"] == build_default_custom_prompt()

    # Rollback check: old CharacterProfile without bond/ja_persona/ja_example ignores extra v2 keys cleanly
    class LegacyV1Profile(BaseModel):
        model_config = ConfigDict(extra="ignore")
        id: str
        name: str
        system_prompt: str = ""

    raw_v2 = json.loads((isolate_gateway_data_dir / "profiles.json").read_text(encoding="utf-8"))
    assert raw_v2["schema_version"] == 2
    for pid, pdata in raw_v2["profiles"].items():
        parsed = LegacyV1Profile(**pdata)
        assert parsed.id == pid


# ---------------------------------------------------------------------------
# C-6: Concrete affection tiers, stage-aware shake & pet voice reply
# ---------------------------------------------------------------------------


def test_c6_character_defaults_concrete_tiers_under_300_chars_and_prompt_framing() -> None:
    """C-6: All 7 default characters + generic tiers are concrete (<= 300 chars with sample line), new framing."""
    from app.affection_store import (
        AffectionStore,
        DEFAULT_BOND_PROFILE,
        pet_prompt_for_level,
        shake_prompt_for_level,
    )
    from app.profiles import load_character_defaults

    defaults = load_character_defaults()
    assert set(defaults.keys()) == {"qianwen", "gemini", "deepseek", "grok", "claude", "glm", "gpt"}

    for pid, entry in defaults.items():
        tiers = entry["bond"]["tiers"]
        for lv in ("1", "2", "3", "4", "5"):
            g = tiers[lv]["guidance"]
            assert g.strip(), f"{pid} lv{lv} empty guidance"
            assert len(g) <= 300, f"{pid} lv{lv} guidance exceeds 300 chars ({len(g)})"
            assert "示範：" in g and "「" in g and "」" in g, f"{pid} lv{lv} missing sample line"

    for lv, (_title, g) in DEFAULT_BOND_PROFILE["tiers"].items():
        assert len(g) <= 300, f"generic lv{lv} exceeds 300 chars ({len(g)})"
        assert "示範：" in g

    # Verify new outer framing in build_prompt_block()
    app = create_app()
    fake_bond = {
        "initial_score": 10,
        "tiers": {
            "1": {"title": "初見", "guidance": "叫對方「喂」，不主動關心。示範：「喂，有事快說。」"},
            "2": {"title": "微熟", "guidance": "叫對方「你」。示範：「找我有事？」"},
            "3": {"title": "熟絡", "guidance": "叫對方「搭檔」，吐槽完補一句關心。示範：「累了就歇會。」"},
            "4": {"title": "信賴", "guidance": "叫對方「主人」，明顯護短。示範：「別硬撐啦。」"},
            "5": {"title": "共犯", "guidance": "只對主人破防偏愛。示範：「才不會把你讓給別人。」"},
        },
    }
    block = app.state.affection_store.build_prompt_block("fake_bond_tester", enabled=True, bond_profile=fake_bond)
    assert "以這個階段為準" in block
    assert "以這個階段的寫法優先" in block
    assert "絕不 OOC" in block
    assert "不要報出好感度分數" in block
    assert "僅在語氣親疏距離上自然微調" not in block

    # Verify 5 distinct shake & pet stage prompts
    shake_prompts = [shake_prompt_for_level(lv) for lv in range(1, 6)]
    pet_prompts = [pet_prompt_for_level(lv) for lv in range(1, 6)]
    assert len(set(shake_prompts)) == 5
    assert len(set(pet_prompts)) == 5
    assert shake_prompt_for_level(0) == shake_prompts[0]
    assert shake_prompt_for_level(99) == shake_prompts[4]
    assert pet_prompt_for_level(0) == pet_prompts[0]
    assert pet_prompt_for_level(99) == pet_prompts[4]


def test_c6_japanese_prompt_has_no_chinese_sample_and_stage_address_wins() -> None:
    """C-6: Chinese sample lines stay out of Japanese prompts; the stage beats the fixed address in the JA persona."""
    from app.affection_store import DEFAULT_BOND_PROFILE
    from app.profiles import build_effective_system_prompt, load_character_defaults

    app = create_app()
    store = app.state.affection_store
    base = app.state.profile_mgr.get("qianwen")
    generic = {
        "initial_score": 20,
        "tiers": {str(lv): {"title": t, "guidance": g} for lv, (t, g) in DEFAULT_BOND_PROFILE["tiers"].items()},
    }
    bonds = {pid: d["bond"] for pid, d in load_character_defaults().items()} | {"generic": generic}
    for pid, bond in bonds.items():
        for lv, score in ((1, 5), (2, 25), (3, 50), (4, 70), (5, 95)):
            store.set_score("qianwen", score)
            block = store.build_prompt_block("qianwen", enabled=True, bond_profile=bond)
            guidance = bond["tiers"][str(lv)]["guidance"]
            zh = build_effective_system_prompt(base.model_copy(update={"language_mode": "zh"}), affection_block=block)
            ja = build_effective_system_prompt(
                base.model_copy(update={"language_mode": "ja"}), affection_block=block
            )
            assert guidance in zh and "不要照抄" in zh, (pid, lv)
            assert guidance.split("示範：")[0] in ja, (pid, lv)
            assert "示範" not in ja, (pid, lv)
            for prompt in (zh, ja):
                assert "日語口吻寫了固定稱呼時，以這個階段的寫法優先" in prompt


def test_c6_shake_and_pet_wording_is_neutral_when_affection_is_off_and_never_forces_cuteness() -> None:
    """C-6: no closeness level is implied while the affection system is off; sharp-tongued characters stay so."""
    import time as _time

    from app.affection_store import pet_prompt_for_level, shake_prompt_for_level

    for lv in (4, 5):
        assert "嘴硬" in shake_prompt_for_level(lv) and "嘴硬" in pet_prompt_for_level(lv)

    app = create_app()
    captured: list[str] = []

    async def _fake_omlx_turn(user_text, history, callbacks):
        captured.append(user_text)
        await callbacks.on_status("idle")
        return "嗯", "shy"

    app.state.omlx_engine.handle_text_turn = _fake_omlx_turn
    with TestClient(app) as client:
        app.state.affection_store.set_score("qianwen", 95)
        r = client.post("/api/config", json={"affection_enabled": False, "affection_pet_voice_enabled": True})
        assert r.status_code == 200
        with client.websocket_connect("/ws/watch") as ws:
            for n, mtype in enumerate(("shake", "pet"), start=1):
                ws.send_json({"type": mtype})
                for _ in range(40):
                    if len(captured) >= n:
                        break
                    _time.sleep(0.02)
                _time.sleep(0.04)
    assert len(captured) == 2
    assert shake_prompt_for_level(None) in captured[0]
    assert pet_prompt_for_level(None) in captured[1]
    assert app.state.affection_store.get_state("qianwen")["score"] == 95


def test_c6_ws_shake_uses_stage_prompt_and_skips_muse_and_gemini_live() -> None:
    """C-6: Shake uses Lv.1..5 generic prompts, stays ephemeral, and skips Muse & Gemini Live."""
    import time as _time

    from app.affection_store import shake_prompt_for_level

    app = create_app()
    captured: list[str] = []
    muse_calls: list[str] = []
    live_calls: list[str] = []

    async def _fake_omlx_turn(user_text, history, callbacks):
        captured.append(user_text)
        await callbacks.on_status("idle")
        return "好暈喔！", "surprised"

    async def _fake_muse_turn(user_text, history, callbacks):
        muse_calls.append(user_text)
        return "muse", "neutral"

    async def _fake_live_start(**kwargs):
        live_calls.append("started")
        raise AssertionError("Gemini Live session must NOT be created for shake")

    app.state.omlx_engine.handle_text_turn = _fake_omlx_turn
    app.state.muse_engine.handle_text_turn = _fake_muse_turn
    app.state.gemini_engine.start_session = _fake_live_start

    with TestClient(app) as client:
        # Create fake character bound to local omlx
        r_c = client.post(
            "/api/profiles",
            json={"id": "shake_tester", "name": "搖晃測試角", "model_profile_id": "qwen"},
        )
        assert r_c.status_code == 200
        assert client.post("/api/profiles/shake_tester/activate").status_code == 200

        with client.websocket_connect("/ws/watch") as ws:
            for expected_lv, score in ((1, 5), (3, 50), (5, 95)):
                app.state.affection_store.set_score("shake_tester", score)
                before_n = len(captured)
                ws.send_json({"type": "shake"})
                for _ in range(40):
                    if len(captured) > before_n:
                        break
                    _time.sleep(0.02)
                assert len(captured) == before_n + 1
                assert shake_prompt_for_level(expected_lv) in captured[-1]

            # Ephemeral shake must not pollute chat history
            assert app.state.hub.get_history("shake_tester") == []

            # Muse & Gemini Live must NOT trigger shake voice prompts
            r_muse = client.post(
                "/api/model-profiles",
                json={"id": "mp_c6_muse", "name": "Muse", "llm_provider": "muse_bridge"},
            )
            assert r_muse.status_code == 200
            r_live = client.post(
                "/api/model-profiles",
                json={"id": "mp_c6_live", "name": "Live", "llm_provider": "gemini", "voice_pipeline": "gemini_live"},
            )
            assert r_live.status_code == 200

            for mp_id in ("mp_c6_muse", "mp_c6_live"):
                assert client.post("/api/profiles/shake_tester", json={"model_profile_id": mp_id}).status_code == 200
                ws.send_json({"type": "shake"})
                _time.sleep(0.08)

        assert muse_calls == []
        assert live_calls == []


def test_c6_ws_pet_voice_default_off_cooldown_busy_and_engine_exceptions() -> None:
    """C-6: Pet voice is off by default; when enabled, enforces 3-min cooldown, busy guards, and Muse/Live exclusions."""
    import time as _time

    from app.affection_store import PET_VOICE_COOLDOWN_SEC, pet_prompt_for_level

    app = create_app()
    assert app.state.config_mgr.settings.affection_pet_voice_enabled is False

    captured: list[str] = []
    muse_calls: list[str] = []
    live_calls: list[str] = []
    reply_audio = {"seconds": 0.0}

    async def _fake_omlx_turn(user_text, history, callbacks):
        captured.append(user_text)
        if reply_audio["seconds"]:
            await callbacks.on_audio_start(24000)
            await callbacks.on_audio_chunk(b"\0" * int(reply_audio["seconds"] * 48000))
            await callbacks.on_audio_end()
        await callbacks.on_status("idle")
        return ("摸頭的回應" if "系統互動彩蛋" in user_text else "嗯哼～"), "shy"

    async def _fake_muse_turn(user_text, history, callbacks):
        muse_calls.append(user_text)
        return "muse", "neutral"

    async def _fake_live_start(**kwargs):
        live_calls.append("started")
        raise AssertionError("Gemini Live session must NOT be created for pet voice")

    app.state.omlx_engine.handle_text_turn = _fake_omlx_turn
    app.state.muse_engine.handle_text_turn = _fake_muse_turn
    app.state.gemini_engine.start_session = _fake_live_start

    with TestClient(app) as client:
        r_c = client.post(
            "/api/profiles",
            json={"id": "pet_tester", "name": "摸頭測試角", "model_profile_id": "qwen"},
        )
        assert r_c.status_code == 200
        assert client.post("/api/profiles/pet_tester/activate").status_code == 200
        app.state.affection_store.set_score("pet_tester", 5)  # Lv.1

        with client.websocket_connect("/ws/watch") as ws:
            def handled() -> None:
                """Wait until the Gateway has dealt with everything sent so far, however slow the computer is."""
                ws.send_json({"type": "ping"})
                while '"pong"' not in (ws.receive().get("text") or ""):  # her voice comes in between, as bytes
                    pass
                _time.sleep(0.04)  # a reply that should not come would start now

            # 1) Default OFF: watch sends pet (even with voice_reply=True) -> MUST NOT speak
            ws.send_json({"type": "pet", "voice_reply": False})
            ws.send_json({"type": "pet", "voice_reply": True})
            handled()
            assert captured == []

            # 2) Enable pet voice reply via /api/config
            r_cfg = client.post("/api/config", json={"affection_pet_voice_enabled": True})
            assert r_cfg.status_code == 200
            assert r_cfg.json()["affection_pet_voice_enabled"] is True

            # Watch always sends voice_reply=False -> Gateway still speaks with Lv.1 prompt!
            ws.send_json({"type": "pet", "voice_reply": False})
            for _ in range(40):
                if len(captured) >= 1:
                    break
                _time.sleep(0.02)
            assert len(captured) == 1
            assert pet_prompt_for_level(1) in captured[0]

            # 3) Cooldown (< 180s): immediate second pet MUST NOT speak
            ws.send_json({"type": "pet", "voice_reply": False})
            handled()
            assert len(captured) == 1

            # 4) After >= 180s cooldown, while recording -> MUST NOT speak (nor consume cooldown)
            app.state.pet_voice_last_at["pet_tester"] -= PET_VOICE_COOLDOWN_SEC + 5.0
            saved_last_at = app.state.pet_voice_last_at["pet_tester"]
            ws.send_json({"type": "audio_start"})
            handled()
            ws.send_json({"type": "pet", "voice_reply": False})
            handled()
            assert len(captured) == 1
            assert app.state.pet_voice_last_at["pet_tester"] == saved_last_at
            ws.send_json({"type": "interrupt"})
            handled()

            # 5) The reply is generated in a moment but the watch is still playing it -> MUST NOT speak
            reply_audio["seconds"] = 60.0
            ws.send_json({"type": "text", "text": "今天過得如何"})
            for _ in range(40):
                if len(captured) >= 2:
                    break
                _time.sleep(0.02)
            assert len(captured) == 2
            _time.sleep(0.1)  # the turn itself is over by now, only the playback is not
            ws.send_json({"type": "pet", "voice_reply": False})
            handled()
            assert len(captured) == 2
            assert app.state.pet_voice_last_at["pet_tester"] == saved_last_at

            # 6) The user stops her (audio cleared); cooldown satisfied at Lv.5 -> speaks Lv.5 prompt!
            ws.send_json({"type": "interrupt"})
            reply_audio["seconds"] = 0.0
            app.state.affection_store.set_score("pet_tester", 95)
            ws.send_json({"type": "pet", "voice_reply": False})
            for _ in range(40):
                if len(captured) >= 3:
                    break
                _time.sleep(0.02)
            assert len(captured) == 3
            assert pet_prompt_for_level(5) in captured[2]

            # 6b) A short reply that plays to its end frees her by itself
            app.state.pet_voice_last_at.clear()
            reply_audio["seconds"] = 0.3
            ws.send_json({"type": "text", "text": "再說一句"})
            for _ in range(50):
                _time.sleep(0.1)
                ws.send_json({"type": "pet", "voice_reply": False})
                if len(captured) >= 5:
                    break
            reply_audio["seconds"] = 0.0
            assert "再說一句" in captured[3]
            assert pet_prompt_for_level(5) in captured[4]

            # 7) Muse & Gemini Live exclusions even when cooldown elapsed
            r_muse = client.post(
                "/api/model-profiles",
                json={"id": "mp_pet_muse", "name": "Muse", "llm_provider": "muse_bridge"},
            )
            assert r_muse.status_code == 200
            r_live = client.post(
                "/api/model-profiles",
                json={"id": "mp_pet_live", "name": "Live", "llm_provider": "gemini", "voice_pipeline": "gemini_live"},
            )
            assert r_live.status_code == 200

            for mp_id in ("mp_pet_muse", "mp_pet_live"):
                app.state.pet_voice_last_at.clear()
                assert client.post("/api/profiles/pet_tester", json={"model_profile_id": mp_id}).status_code == 200
                ws.send_json({"type": "pet", "voice_reply": False})
                handled()

        assert muse_calls == []
        assert live_calls == []
        # Only the normal chat turns are stored, never a pet prompt or its reply
        stored = {m["text"] for m in app.state.hub.get_history("pet_tester")}
        assert "再說一句" in stored
        assert stored <= {"今天過得如何", "再說一句", "嗯哼～"}
