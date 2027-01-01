from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import GatewaySettings
from app.engines.anthropic_engine import (
    AnthropicEngine,
    _model_deprecates_temperature,
    _parse_claude_version,
    resolve_supports_disable_thinking,
    resolve_supports_temperature,
)
from app.engines.base import EngineCallbacks
from app.model_profiles import ModelProfileCreate, ModelProfileManager, ModelProfileUpdate
from app.profiles import ProfileManager

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_anthropic_sse(text: str = "[happy] 你好呀！") -> bytes:
    events = [
        {
            "type": "message_start",
            "message": {"usage": {"input_tokens": 12, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}},
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 8}},
        {"type": "message_stop"},
    ]
    return "".join(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n" for ev in events).encode("utf-8")


class _StubOmlx:
    async def synthesize_sentence(self, text: str, profile=None, language_override=None) -> bytes:
        return b""


def _noop_callbacks() -> EngineCallbacks:
    async def _noop(*_args, **_kwargs) -> None:
        return None

    return EngineCallbacks(
        on_status=_noop,
        on_emotion=_noop,
        on_user_transcript=_noop,
        on_subtitle=_noop,
        on_audio_start=_noop,
        on_audio_chunk=_noop,
        on_audio_end=_noop,
        on_clear_audio=_noop,
        on_error=_noop,
    )


def test_e1_claude_version_parsing_and_temperature_auto_rules():
    """E-1: Auto heuristic only flags Claude 5.x+ and Opus 4.7+, never 4.5 or 3.5."""
    assert _parse_claude_version("claude-haiku-4-5") == (4, 5)
    assert _parse_claude_version("claude-haiku-4-5-20251001") == (4, 5)
    assert _parse_claude_version("claude-sonnet-4-5") == (4, 5)
    assert _parse_claude_version("claude-sonnet-4-20250514") == (4, 0)
    assert _parse_claude_version("claude-3-5-sonnet-latest") == (3, 5)
    assert _parse_claude_version("claude-opus-4-7") == (4, 7)
    assert _parse_claude_version("claude-opus-4.7") == (4, 7)
    assert _parse_claude_version("claude-haiku-5-5") == (5, 5)
    assert _parse_claude_version("claude-5-opus") == (5, 0)
    assert _parse_claude_version("custom-model-5") is None

    # 4.5 / 3.5 / Opus 4.1-4.6 MUST support temperature in auto mode
    for model in (
        "claude-haiku-4-5",
        "claude-haiku-4-5-20251001",
        "claude-sonnet-4-5",
        "claude-3-5-sonnet-latest",
        "claude-3-7-sonnet-20250219",
        "claude-opus-4-1",
        "claude-opus-4-6",
        "claude-sonnet-4-7",
    ):
        assert _model_deprecates_temperature(model) is False, model
        assert resolve_supports_temperature(model, None) is True, model

    # 5.x+ and Opus 4.7+ deprecate temperature in auto mode
    for model in (
        "claude-haiku-5-5",
        "claude-sonnet-5",
        "claude-5-sonnet",
        "claude-opus-4-7",
        "claude-opus-4.7",
        "claude-opus-4-8-20260601",
    ):
        assert _model_deprecates_temperature(model) is True, model
        assert resolve_supports_temperature(model, None) is False, model

    # Explicit overrides always win over heuristic
    assert resolve_supports_temperature("claude-opus-4-7", True) is True
    assert resolve_supports_temperature("claude-haiku-4-5", False) is False
    assert resolve_supports_disable_thinking("claude-haiku-4-5", None) is True
    assert resolve_supports_disable_thinking("claude-haiku-4-5", False) is False
    assert resolve_supports_disable_thinking("claude-opus-4-7", True) is True


def test_e1_anthropic_payload_auto_manual_and_400_retry_persistence():
    """E-1: AnthropicEngine respects auto/manual capability settings and persists 400-rejected capabilities."""

    async def _run() -> None:
        settings = GatewaySettings(dual_track_opencc=False)
        prof_mgr = ProfileManager()
        model_mgr = ModelProfileManager(settings, prof_mgr)
        mp = model_mgr.create(
            ModelProfileCreate(
                id="claude_e1",
                name="Claude E1",
                llm_provider="anthropic",
                llm_api_key="sk-ant-test-key",
                llm_model="claude-haiku-4-5",
                llm_temperature=0.65,
                llm_max_tokens=320,
                llm_disable_thinking=True,
                llm_search_mode="off",
                llm_enable_search=False,
            )
        )
        prof_mgr._profiles[prof_mgr.active_id] = prof_mgr.active_profile.model_copy(
            update={"model_profile_id": mp.id, "engine": "anthropic", "language_mode": "zh"}
        )

        captured_payloads: list[dict[str, Any]] = []
        mode = {"reject_once": False}

        def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured_payloads.append(body)
            if mode["reject_once"]:
                if "temperature" in body:
                    return httpx.Response(
                        400,
                        json={"type": "error", "error": {"message": "temperature is not supported for this model"}},
                    )
                if "thinking" in body:
                    return httpx.Response(
                        400,
                        json={"type": "error", "error": {"message": "thinking cannot be disabled for this model"}},
                    )
            return httpx.Response(200, content=_make_anthropic_sse(), headers={"content-type": "text/event-stream"})

        engine = AnthropicEngine(lambda: settings, _StubOmlx(), profile_mgr=prof_mgr, model_mgr=model_mgr)
        engine._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        engine._http_loop = asyncio.get_running_loop()

        try:
            msgs = [{"role": "system", "content": "你是小克"}, {"role": "user", "content": "哈囉"}]

            # 1. Auto mode: 4.5 & 3.5 send temperature; 5.5 & Opus 4.7 omit temperature
            for model_name, expect_temp in (
                ("claude-haiku-4-5", True),
                ("claude-sonnet-4-5", True),
                ("claude-3-5-sonnet-latest", True),
                ("claude-haiku-5-5", False),
                ("claude-opus-4-7", False),
            ):
                model_mgr.update(
                    mp.id,
                    ModelProfileUpdate(
                        llm_model=model_name,
                        llm_supports_temperature=None,
                        llm_supports_disable_thinking=None,
                    ),
                )
                captured_payloads.clear()
                await engine._stream_llm_and_tts(msgs, _noop_callbacks())
                assert len(captured_payloads) == 1
                sent = captured_payloads[0]
                if expect_temp:
                    assert sent.get("temperature") == 0.65, f"{model_name} should send temperature"
                else:
                    assert "temperature" not in sent, f"{model_name} should omit temperature"

            # 2. Manual overrides take precedence over model name heuristic
            model_mgr.update(
                mp.id,
                ModelProfileUpdate(
                    llm_model="claude-opus-4-7",
                    llm_supports_temperature=True,
                    llm_supports_disable_thinking=False,
                ),
            )
            captured_payloads.clear()
            await engine._stream_llm_and_tts(msgs, _noop_callbacks())
            assert captured_payloads[0].get("temperature") == 0.65
            assert "thinking" not in captured_payloads[0]
            assert captured_payloads[0]["max_tokens"] >= 1600

            model_mgr.update(
                mp.id,
                ModelProfileUpdate(
                    llm_model="claude-haiku-4-5",
                    llm_supports_temperature=False,
                    llm_supports_disable_thinking=True,
                ),
            )
            captured_payloads.clear()
            await engine._stream_llm_and_tts(msgs, _noop_callbacks())
            assert "temperature" not in captured_payloads[0]
            assert captured_payloads[0].get("thinking") == {"type": "disabled"}

            # 3. Updating unrelated field preserves overrides; explicit None resets back to Auto
            model_mgr.update(mp.id, ModelProfileUpdate(name="Claude Renamed"))
            assert model_mgr.get(mp.id).llm_supports_temperature is False
            model_mgr.update(mp.id, ModelProfileUpdate(llm_supports_temperature=None, llm_supports_disable_thinking=None))
            assert model_mgr.get(mp.id).llm_supports_temperature is None
            assert model_mgr.get(mp.id).llm_supports_disable_thinking is None

            # 4. 400 retry strips temperature & thinking, succeeds, and persists False back to ModelProfile
            model_mgr.update(mp.id, ModelProfileUpdate(llm_model="claude-future-adapt"))
            mode["reject_once"] = True
            captured_payloads.clear()
            text, _emo = await engine._stream_llm_and_tts(msgs, _noop_callbacks())
            assert "你好" in text
            assert len(captured_payloads) == 3  # attempt 1 (temp 400), attempt 2 (thinking 400), attempt 3 (200)
            saved_mp = model_mgr.get(mp.id)
            assert saved_mp.llm_supports_temperature is False
            assert saved_mp.llm_supports_disable_thinking is False

            # Next turn immediately skips both rejected fields on the very first attempt (no 400 round-trip)
            captured_payloads.clear()
            await engine._stream_llm_and_tts(msgs, _noop_callbacks())
            assert len(captured_payloads) == 1
            assert "temperature" not in captured_payloads[0]
            assert "thinking" not in captured_payloads[0]
            assert captured_payloads[0]["max_tokens"] >= 1600
        finally:
            await engine.aclose()

    asyncio.run(_run())


def test_e1_new_claude_family_names_are_recognized():
    """E-1: the version is read from any family name, not only opus/sonnet/haiku."""
    assert _parse_claude_version("claude-fable-5") == (5, 0)
    assert _parse_claude_version("claude-mythos-5-2") == (5, 2)
    assert _parse_claude_version("claude-instant-1.2") == (1, 2)
    assert _parse_claude_version("claude-3-5-sonnet-20241022") == (3, 5)
    assert _parse_claude_version("claude-mythos-preview") is None
    assert resolve_supports_temperature("claude-fable-5-2", None) is False


def test_e1_learned_rejection_is_dropped_when_the_model_changes():
    """E-1: "unsupported" learned from one model must not follow the profile to another model."""
    settings = GatewaySettings(dual_track_opencc=False)
    model_mgr = ModelProfileManager(settings, ProfileManager())
    model_mgr.create(
        ModelProfileCreate(
            id="claude_sw", name="Claude SW", llm_provider="anthropic", llm_api_key="sk-ant-test", llm_model="claude-opus-5"
        )
    )
    learned = ModelProfileUpdate(llm_supports_temperature=False, llm_supports_disable_thinking=False)

    # Saving other fields keeps what was learned (the form resends the model name unchanged)
    model_mgr.update("claude_sw", learned)
    kept = model_mgr.update("claude_sw", ModelProfileUpdate(llm_model="claude-opus-5", llm_max_tokens=512))
    assert (kept.llm_supports_temperature, kept.llm_supports_disable_thinking) == (False, False)

    # Changing the model resets both to auto, even though the web form resends the stored False
    switched = model_mgr.update(
        "claude_sw",
        ModelProfileUpdate(llm_model="claude-haiku-4-5", llm_supports_temperature=False, llm_supports_disable_thinking=False),
    )
    assert (switched.llm_supports_temperature, switched.llm_supports_disable_thinking) == (None, None)

    # A value picked by hand in the same save wins
    model_mgr.update("claude_sw", ModelProfileUpdate(llm_supports_disable_thinking=False))
    by_hand = model_mgr.update(
        "claude_sw",
        ModelProfileUpdate(llm_model="claude-opus-5", llm_supports_temperature=False, llm_supports_disable_thinking=True),
    )
    assert (by_hand.llm_supports_temperature, by_hand.llm_supports_disable_thinking) == (False, True)


def test_e5_semantic_dedup_blocks_opposite_negation_and_merges_same_polarity(tmp_path, caplog):
    """E-5: Semantic dedup never merges memories whose negation cue sets disagree, while still merging matching polarity."""
    import logging
    from app.embeddings import pack_embedding
    from app.memory_store import MemoryStore, _extract_negation_markers

    assert _extract_negation_markers("主人喜歡吃拉麵") == frozenset()
    assert _extract_negation_markers("主人不喜歡吃拉麵") == frozenset({"不"})
    assert _extract_negation_markers("主人沒有養貓") == frozenset({"沒有"})
    assert _extract_negation_markers("主人没有養貓") == frozenset({"沒有"})
    assert _extract_negation_markers("主人不要喝冰美式") == frozenset({"不要"})
    assert _extract_negation_markers("別忘記、未完成、非素食、勿打擾") == frozenset({"別", "未", "非", "勿"})

    store = MemoryStore(db_path=tmp_path / "memory.db")
    vec_same = pack_embedding([1.0, 0.0, 0.0, 0.0])
    vec_near = pack_embedding([0.96, 0.28, 0.0, 0.0])  # cosine 0.96 with vec_same

    with caplog.at_level(logging.INFO, logger="watchbot.memory"):
        m1, c1 = store.add_memory(
            "主人習慣早睡",
            scope="shared",
            embedding=vec_same,
            embedding_model="omlx:test",
            semantic_dedup_threshold=0.86,
        )
        m2, c2 = store.add_memory(
            "主人習慣不早睡",
            scope="shared",
            embedding=vec_same,
            embedding_model="omlx:test",
            semantic_dedup_threshold=0.86,
        )
    assert c1 is True and c2 is True
    assert m1["id"] != m2["id"]
    assert any("negation mismatch" in rec.message for rec in caplog.records)

    # Another negative phrasing with higher similarity to m1 (1.0) than m2 (0.96) skips m1 and merges into m2
    m3, c3 = store.add_memory(
        "主人平時習慣不早睡",
        scope="shared",
        embedding=vec_near,
        embedding_model="omlx:test",
        semantic_dedup_threshold=0.86,
    )
    assert c3 is False
    assert m3["id"] == m2["id"]
    assert m3.get("semantic_merged") is True

    # Affirmative near-duplicate still merges into m1
    m4, c4 = store.add_memory(
        "主人平時習慣早睡",
        scope="shared",
        embedding=vec_near,
        embedding_model="omlx:test",
        semantic_dedup_threshold=0.86,
    )
    assert c4 is False
    assert m4["id"] == m1["id"]
    assert m4.get("semantic_merged") is True
    assert len(store.list_memories(scope="shared")) == 2


def test_e5_everyday_words_with_a_negation_character_are_not_negations():
    """E-5: words such as 特別 / 非常 / 未來 must not stop near-identical memories from merging."""
    from app.memory_store import _extract_negation_markers

    same = [
        ("主人喜歡喝咖啡", "主人特別喜歡喝咖啡"),
        ("主人喜歡吃辣", "主人非常喜歡吃辣"),
        ("主人的目標是當工程師", "主人的未來目標是當工程師"),
        ("主人覺得這部動畫好看", "主人覺得這部動畫很不錯"),
        ("主人记得大家的生日", "主人记得别人的生日"),
    ]
    for a, b in same:
        assert _extract_negation_markers(a) == _extract_negation_markers(b), (a, b)

    opposite = [
        ("主人喜歡喝咖啡", "主人不特別喜歡喝咖啡"),
        ("主人非常喜歡吃辣", "主人非常不喜歡吃辣"),
        ("主人過生日", "主人不過生日"),
        ("主人錯過每一集", "主人不錯過每一集"),
        ("主人管錢", "主人不管錢"),
        ("主人已婚", "主人未婚"),
        ("主人請你叫他起床", "主人請你別叫他起床"),
    ]
    for a, b in opposite:
        assert _extract_negation_markers(a) != _extract_negation_markers(b), (a, b)


OPPOSITE = [  # both are kept: who loses a memory does not notice
    ("主人喜歡喝咖啡", "主人討厭喝咖啡"),
    ("主人喜歡喝咖啡", "主人不愛喝咖啡"),
    ("主人愛喝咖啡", "主人受不了咖啡"),
    ("主人喜欢喝咖啡", "主人讨厌喝咖啡"),
    ("主人不討厭咖啡", "主人討厭咖啡"),
    ("主人不討厭咖啡", "主人喜歡咖啡"),
    ("主人沒有喜歡的歌手", "主人不喜歡歌手"),
    # as many that deny something, in another place
    ("主人不喜歡狗，喜歡貓", "主人喜歡狗，不喜歡貓"),
    ("主人不喜歡狗、喜歡貓", "主人喜歡狗、不喜歡貓"),
    ("主人喜歡狗討厭貓", "主人喜歡貓討厭狗"),
    ("主人討厭狗但喜歡貓", "主人喜歡狗但討厭貓"),
    ("狗喜歡，貓不喜歡", "貓喜歡，狗不喜歡"),
    ("主人喜歡喝咖啡，不喜歡喝茶", "主人喜歡喝茶，不喜歡喝咖啡"),
    ("主人養狗，沒養貓", "主人沒養狗，養貓"),
    ("主人養狗不養貓", "主人不養狗養貓"),
    ("主人有車沒有房", "主人沒有車有房"),
    ("主人可以吃蝦，不能吃蟹", "主人不能吃蝦，可以吃蟹"),
    ("主人不碰咖啡只喝茶", "主人只喝咖啡不碰茶"),
    ("主人會吃牛肉不吃蝦子", "主人不能吃牛肉可以吃蝦子"),
    ("The user likes coffee", "The user dislikes coffee"),
    ("The user loves coffee", "The user can’t stand coffee"),
    ("The user likes cats but hates dogs", "The user likes dogs but hates cats"),
    ("The user doesn't like cats, but likes dogs.", "The user likes cats, but doesn't like dogs."),
    ("The user eats meat and doesn't drink milk", "The user doesn't eat meat and drinks milk"),
    ("ご主人様はコーヒーが好き", "ご主人様はコーヒーが嫌い"),
    ("ご主人様はコーヒーが好き", "ご主人様はコーヒーが苦手"),
    ("犬が好きで、猫が嫌い", "猫が好きで、犬が嫌い"),
    ("犬は好きだが猫は好きじゃない", "猫は好きだが犬は好きじゃない"),
    ("お茶は飲むけど、コーヒーは飲まない", "コーヒーは飲むけど、お茶は飲まない"),
    ("ご主人様は兄がいて姉はいない", "ご主人様は姉がいて兄はいない"),
    ("犬を飼っていて猫は飼っていない", "猫を飼っていて犬は飼っていない"),
    ("月曜は休みで火曜は休みではない", "火曜は休みで月曜は休みではない"),
    # with the same words at the end, or in front of the "not"
    ("The user takes milk but no sugar in coffee", "The user takes sugar but no milk in coffee"),
    ("主人想喝熱的不要冰的", "主人想喝冰的不要熱的"),
    ("主人喝茶不碰咖啡", "主人喝咖啡不碰茶"),
    ("主人對咖啡過敏，對茶不過敏", "主人對茶過敏對咖啡不過敏"),
    ("主人喜歡東京，不喜歡京都的東西", "主人喜歡京都，不喜歡東京的東西"),
    # 「無」 is a "not" as well
    ("主人喜歡喝無糖綠茶", "主人喜歡喝有糖綠茶"),
    ("主人喝无糖绿茶", "主人喝加糖绿茶"),
    ("主人無過敏史", "主人有過敏史"),
    ("主人無法喝牛奶", "主人可以喝牛奶"),
    ("主人上班時無法接電話", "主人上班時可以接電話"),
    ("主人家裡只有無糖豆漿", "主人家裡只有含糖豆漿"),
    ("主人無數學基礎", "主人有數學基礎"),
    ("主人無助理", "主人有助理"),
    ("ご主人様は無糖コーヒーを飲む", "ご主人様は加糖コーヒーを飲む"),
    # 「沒有」 is 「沒」, but what is around them has to be the same too
    ("主人不要加糖", "主人不加糖就喝不下"),
    ("主人不要別人幫忙", "主人不幫忙別人"),
    ("主人跟爸爸沒有聯絡，跟媽媽有", "主人跟媽媽沒聯絡，跟爸爸有"),
    ("主人比較喜歡貓，沒那麼喜歡狗", "主人比較喜歡狗，沒有那麼喜歡貓"),
]
ALIKE = [
    ("主人不喜歡咖啡", "主人討厭咖啡"),
    ("主人不喜歡喝咖啡", "主人不愛喝咖啡"),
    ("主人不特別喜歡喝咖啡", "主人不喜歡喝咖啡"),
    ("主人喜歡喝咖啡", "主人常喝咖啡"),
    ("主人喜歡喝無糖綠茶", "主人愛喝無糖綠茶"),
    ("主人養了一隻可愛的貓", "主人養了一隻貓"),
    ("主人不喜歡狗，喜歡貓", "主人喜歡貓，討厭狗"),
    ("狗喜歡，貓不喜歡", "主人喜歡狗，不喜歡貓"),
    ("主人不喝咖啡，住在台北", "主人住在台北，不喝咖啡"),
    ("主人養狗不養貓", "主人不養貓，養狗"),
    ("主人不能吃花生", "主人花生不能吃"),
    ("主人不能吃蝦子不吃羊肉", "主人不吃羊肉不吃蝦子"),
    ("主人沒有養貓，也不喝咖啡", "主人沒有養貓也不太喝咖啡"),
    ("主人不常喝咖啡", "主人不常常喝咖啡"),
    ("主人不只喜歡咖啡，也喜歡茶", "主人不只喜歡咖啡，也愛喝茶"),
    ("主人沒有養貓", "主人沒養貓"),
    ("主人没有养猫。", "主人沒養貓"),
    ("主人漢堡不要加香菜，因為怕味道", "主人漢堡不加香菜，因為怕味道"),
    ("主人無聊時會滑手機", "主人閒著時會滑手機"),
    ("主人无论多忙都会吃早餐", "主人再忙都會吃早餐"),
    ("主人用無線耳機聽音樂", "主人平常用耳機聽音樂"),
    ("主人無時無刻都在聽音樂", "主人隨時都在聽音樂"),
    ("主人對午餐無所謂", "主人對午餐隨便都好"),
    ("主人喜歡無尾熊", "主人很喜歡無尾熊玩偶"),
    ("主人去過動物園看無尾熊", "主人去過動物園看動物"),
    ("主人收集無數模型", "主人收集很多模型"),
    ("主人對狗毛無條件喜歡", "主人對狗毛很喜歡"),
    ("The user dislikes coffee", "The user doesn't like coffee"),
    ("The user likes dogs and hates cats", "The user doesn't like cats but loves dogs"),
    ("The user does not eat meat or fish", "The user doesn't eat meat and fish"),
    ("The user is vegetarian and does not eat meat", "The user does not eat meat and is vegetarian"),
    ("ご主人様はコーヒーが嫌い", "ご主人様はコーヒーが好きじゃない"),
    ("好きなかき氷はいちご", "ご主人様の好きなかき氷はいちご"),
    ("犬が好きで、猫が嫌い", "猫が苦手で、犬が大好き"),
    ("The user doesn't eat meat because they are vegetarian", "The user is vegetarian and doesn't eat meat"),
    ("The user doesn't own a car and takes the train to work", "The user takes the train to work and doesn't own a car"),
    ("ご主人様は電車通勤で、車を持っていない", "ご主人様は車を持っていないので電車で通勤している"),
]


@pytest.mark.parametrize(("one", "other", "together"), [(*pair, False) for pair in OPPOSITE] + [(*pair, True) for pair in ALIKE])
def test_e5_what_is_liked_and_what_is_not(tmp_path, one, other, together):
    """E-5: 「喜歡」 and 「討厭」 have no "not" in them, and a "not" belongs to what stands beside it."""
    from app.embeddings import pack_embedding
    from app.memory_store import MemoryStore

    alike = {"source": "auto", "embedding": pack_embedding([1.0, 0.0]), "embedding_model": "omlx:test", "semantic_dedup_threshold": 0.86}
    for n, (first, second) in enumerate(((one, other), (other, one))):
        store = MemoryStore(db_path=tmp_path / f"{n}.db")
        store.add_memory(first, **alike)
        _, is_new = store.add_memory(second, **alike)
        assert is_new is not together
        kept = {m["content"] for m in store.list_memories()}
        assert len(kept) == 1 if together else kept == {first, second}
        assert [store.add_memory(text, **alike)[1] for text in kept] == [False] * len(kept)  # the very same is never there twice


def test_e10_time_annotation_and_gap_notice_never_mutate_history():
    """E-10: Time tag + gap reminder appear only on LLM message copies, never modifying stored SessionHub history."""
    from datetime import datetime, timedelta, timezone
    from app.session_store import ChatMessage, SessionHub

    tz8 = timezone(timedelta(hours=8))
    old_dt = datetime(2026, 12, 17, 14, 20, tzinfo=tz8)
    now_dt = datetime(2026, 12, 19, 16, 33, tzinfo=tz8)

    hub = SessionHub("deepseek")
    hub._histories["deepseek"] = [
        ChatMessage(role="user", text="現在幾點？", profile_id="deepseek", timestamp=old_dt.timestamp()),
        ChatMessage(role="assistant", text="現在是下午兩點多喔！", profile_id="deepseek", timestamp=(old_dt + timedelta(seconds=10)).timestamp()),
        ChatMessage(role="user", text="早安呀，現在幾點了？", profile_id="deepseek", timestamp=now_dt.timestamp()),
    ]

    # Default get_openai_messages preserves legacy raw behavior
    raw_msgs = hub.get_openai_messages("系統提示詞", profile_id="deepseek")
    assert raw_msgs[-1]["content"] == "早安呀，現在幾點了？"

    # With annotate_latest_time=True, adds gap notice + compact Taipei clock on latest user message copy only
    annotated = hub.get_openai_messages(
        "系統提示詞",
        profile_id="deepseek",
        annotate_latest_time=True,
        gap_threshold_hours=3.0,
        now=now_dt,
    )
    assert annotated[0]["content"] == "系統提示詞"
    assert annotated[1]["content"] == "現在幾點？"
    assert annotated[2]["content"] == "現在是下午兩點多喔！"
    latest = annotated[-1]["content"]
    assert latest.startswith("（距離上一段對話已經過了約 2 天，以上是先前的對話）\n")
    assert "早安呀，現在幾點了？" in latest
    assert latest.endswith("\n（現在時間：12/19 週六 16:33）")

    # Stored history MUST remain completely unmodified
    stored = hub.get_history("deepseek")
    assert stored[-1]["text"] == "早安呀，現在幾點了？"
    assert "現在時間" not in stored[-1]["text"]
    assert "距離上一段對話" not in stored[-1]["text"]

    # Short gap (< 3h) includes current time tag WITHOUT gap reminder
    near_dt = old_dt + timedelta(minutes=25)
    hub._histories["deepseek"][-1].timestamp = near_dt.timestamp()
    near_annotated = hub.annotate_turn_input(
        "再聊一下",
        profile_id="deepseek",
        exclude_latest=True,
        gap_threshold_hours=3.0,
        now=near_dt,
    )
    assert "距離上一段對話" not in near_annotated
    assert near_annotated == "再聊一下\n（現在時間：12/17 週四 14:45）"


def test_e10_text_and_voice_paths_annotate_llm_only_and_preserve_clean_history_subtitle_memory(monkeypatch):
    """E-10: Both text (/api/send-text) and voice (/ws/watch ASR + Hybrid inline audio) inject time/gap into LLM only."""
    import time
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from app.engines.hybrid_engine import HybridEngine
    from app.main import create_app
    from app.memory_store import ContextSummarizer
    from app.session_store import ChatMessage

    app = create_app()
    hub = app.state.hub
    prof_id = app.state.profile_mgr.active_id
    two_days_ago = time.time() - (2 * 86400 + 300)
    hub._histories[prof_id] = [
        ChatMessage(role="user", text="之前問過時間", profile_id=prof_id, timestamp=two_days_ago),
        ChatMessage(role="assistant", text="之前是兩點多", profile_id=prof_id, timestamp=two_days_ago + 5),
    ]

    llm_seen_user_texts: list[str] = []
    mem_queries: list[str] = []

    orig_build_prompt = app.state.memory_store.build_prompt_block

    def _spy_build_prompt(*args, **kwargs):
        qt = kwargs.get("query_text", "")
        if qt:
            mem_queries.append(qt)
        return orig_build_prompt(*args, **kwargs)

    monkeypatch.setattr(app.state.memory_store, "build_prompt_block", _spy_build_prompt)

    async def _fake_handle_text_turn(user_text, history_messages, callbacks):
        llm_seen_user_texts.append(user_text)
        await callbacks.on_status("idle")
        return "現在是剛好的時間喔！", "happy"

    active_eng = app.state.omlx_engine
    monkeypatch.setattr(active_eng, "handle_text_turn", _fake_handle_text_turn)

    with TestClient(app) as client:
        # 1) Text turn via /api/send-text
        res = client.post("/api/send-text", json={"text": "現在幾點了？"})
        assert res.status_code == 200
        assert res.json()["ok"] is True

        assert len(llm_seen_user_texts) == 1
        assert "距離上一段對話已經過了約 2 天" in llm_seen_user_texts[0]
        assert "現在幾點了？" in llm_seen_user_texts[0]
        assert "（現在時間：" in llm_seen_user_texts[0]
        # Memory retrieval and stored history must receive clean text without time annotations
        assert mem_queries[-1] == "現在幾點了？"
        stored_user = [m for m in hub.get_history(prof_id) if m["role"] == "user"][-1]
        assert stored_user["text"] == "現在幾點了？"

        # 2) Voice turn via /ws/watch (ASR-first path)
        hub._histories[prof_id] = [
            ChatMessage(role="user", text="舊問題", profile_id=prof_id, timestamp=two_days_ago),
            ChatMessage(role="assistant", text="舊回答", profile_id=prof_id, timestamp=two_days_ago + 5),
        ]
        llm_seen_user_texts.clear()
        mem_queries.clear()

        async def _fake_transcribe(pcm_bytes, profile=None):
            return "幫我看現在幾點"

        monkeypatch.setattr(app.state.voice_service, "transcribe", _fake_transcribe)

        with client.websocket_connect("/ws/watch") as watch_ws:
            watch_ws.receive_json()  # welcome
            watch_ws.send_json({"type": "audio_start", "sample_rate": 16000})
            watch_ws.send_bytes(b"\x00\x04" * 8000)
            watch_ws.send_json({"type": "audio_end"})
            transcripts: list[str] = []
            for _ in range(15):
                ev = watch_ws.receive_json()
                if ev.get("type") == "user_transcript":
                    transcripts.append(ev.get("text", ""))
                if ev.get("type") == "status" and ev.get("state") == "idle":
                    break

        assert transcripts == ["幫我看現在幾點"]
        assert len(llm_seen_user_texts) == 1
        assert "距離上一段對話已經過了約 2 天" in llm_seen_user_texts[0]
        assert "幫我看現在幾點" in llm_seen_user_texts[0]
        assert "（現在時間：" in llm_seen_user_texts[0]
        assert mem_queries[-1] == "幫我看現在幾點"
        stored_voice_user = [m for m in hub.get_history(prof_id) if m["role"] == "user"][-1]
        assert stored_voice_user["text"] == "幫我看現在幾點"

    # 3) Hybrid inline-audio fallback path (handle_audio_turn with prev_timestamp when ASR fails)
    async def _run_hybrid_inline() -> None:
        settings = GatewaySettings(dual_track_opencc=False, gemini_api_key="AIza-test", gemini_text_model="gemini-test")
        prof_mgr = ProfileManager()
        model_mgr = ModelProfileManager(settings, prof_mgr)
        prof_mgr._profiles[prof_mgr.active_id] = prof_mgr.active_profile.model_copy(
            update={"model_profile_id": "gemini", "engine": "hybrid", "language_mode": "zh"}
        )

        class _FailingAsrOmlx:
            async def transcribe(self, pcm, profile=None):
                raise RuntimeError("asr offline")

            async def synthesize_sentence(self, text, profile=None, language_override=None):
                return b""

        captured_inputs: list[Any] = []

        class _CaptureStream:
            def __aiter__(self):
                self._items = [
                    SimpleNamespace(event_type="step.delta", index=0, delta=SimpleNamespace(type="text", text="[happy] 收到！")),
                    SimpleNamespace(
                        event_type="interaction.complete",
                        interaction=SimpleNamespace(status="completed", usage=None, steps=[]),
                    ),
                ]
                self._i = 0
                return self

            async def __anext__(self):
                if self._i >= len(self._items):
                    raise StopAsyncIteration
                item = self._items[self._i]
                self._i += 1
                return item

        async def _create(**kwargs):
            captured_inputs.append(kwargs["input"])
            return _CaptureStream()

        seen_transcripts: list[str] = []

        async def _on_ut(txt: str, final: bool) -> None:
            seen_transcripts.append(txt)

        cbs = _noop_callbacks()
        cbs.on_user_transcript = _on_ut
        hyb = HybridEngine(lambda: settings, _FailingAsrOmlx(), profile_mgr=prof_mgr, model_mgr=model_mgr)  # type: ignore[arg-type]
        hyb._cached_client = SimpleNamespace(aio=SimpleNamespace(interactions=SimpleNamespace(create=_create)))
        hyb._cached_api_key = "AIza-test"
        user_text, _reply, _emo = await hyb.handle_audio_turn(
            b"\x00\x00" * 1600,
            [{"role": "system", "content": "你是哈基米"}],
            cbs,
            prev_timestamp=two_days_ago,
        )
        assert user_text == "（語音訊息）"
        assert seen_transcripts == ["（語音訊息）"]
        sent_text = captured_inputs[0][-1]["content"][0]["text"]
        assert "距離上一段對話已經過了約 2 天" in sent_text
        assert "（現在時間：" in sent_text

    asyncio.run(_run_hybrid_inline())

    # 4) Conversation summary prompt explicitly forbids recording transient time/date info
    prompt = app.state.context_summarizer._build_summary_prompt("大肥魚", "", [{"role": "user", "text": "現在幾點？"}])
    assert "不要寫入當下時間" in prompt


def test_e10_anthropic_static_system_cache_prefix_unchanged():
    """E-10: Time annotation on user turn leaves Anthropic's cached static system block byte-identical across turns."""
    from datetime import datetime, timedelta, timezone
    from app.profiles import annotate_user_message_with_time, build_effective_system_prompt

    async def _run() -> None:
        settings = GatewaySettings(dual_track_opencc=False)
        prof_mgr = ProfileManager()
        model_mgr = ModelProfileManager(settings, prof_mgr)
        mp = model_mgr.create(
            ModelProfileCreate(
                id="claude_e10_cache",
                name="Claude Cache",
                llm_provider="anthropic",
                llm_api_key="sk-ant-test",
                llm_model="claude-haiku-4-5",
                llm_search_mode="off",
                llm_enable_search=False,
            )
        )
        prof_mgr._profiles[prof_mgr.active_id] = prof_mgr.active_profile.model_copy(
            update={"model_profile_id": mp.id, "engine": "anthropic", "language_mode": "zh"}
        )
        captured: list[dict[str, Any]] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, content=_make_anthropic_sse(), headers={"content-type": "text/event-stream"})

        engine = AnthropicEngine(lambda: settings, _StubOmlx(), profile_mgr=prof_mgr, model_mgr=model_mgr)
        engine._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        engine._http_loop = asyncio.get_running_loop()
        try:
            tz8 = timezone(timedelta(hours=8))
            t1 = datetime(2026, 12, 19, 16, 33, tzinfo=tz8)
            t2 = datetime(2026, 12, 19, 16, 40, tzinfo=tz8)
            sys1 = build_effective_system_prompt(prof_mgr.active_profile)
            sys2 = build_effective_system_prompt(prof_mgr.active_profile)
            await engine.handle_text_turn(
                annotate_user_message_with_time("你好", now=t1),
                [{"role": "system", "content": sys1}],
                _noop_callbacks(),
            )
            await engine.handle_text_turn(
                annotate_user_message_with_time("現在幾點", now=t2, prev_timestamp=(t1 - timedelta(days=2)).timestamp()),
                [{"role": "system", "content": sys2}],
                _noop_callbacks(),
            )
            assert len(captured) == 2
            # Static cached block with cache_control must remain 100% byte-identical
            assert captured[0]["system"][0] == captured[1]["system"][0]
            assert captured[0]["system"][0]["cache_control"] == {"type": "ephemeral"}
            assert "12/19 週六 16:40" in captured[1]["messages"][-1]["content"]
            assert "距離上一段對話已經過了約 2 天" in captured[1]["messages"][-1]["content"]
        finally:
            await engine.aclose()

    asyncio.run(_run())


def test_e3_memory_embedding_uses_visible_count_not_global_total(tmp_path, monkeypatch):
    """E-3: Query embedding runs only when memories visible to the active character exceed memory_max_prompt_items."""
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.memory_store import MemoryStore

    # 1) Direct MemoryStore.count_visible check
    store = MemoryStore(db_path=tmp_path / "mem_e3.db")
    store.add_memory("共用記憶一", scope="shared")
    store.add_memory("共用記憶二", scope="shared")
    store.add_memory("角色A專屬記憶", scope="char_a")
    for idx in range(10):
        store.add_memory(f"角色B專屬記憶 {idx}", scope="char_b")

    assert store.stats()["total"] == 13
    assert store.count_visible("char_a") == 3
    assert store.count_visible("char_b") == 12
    assert store.count_visible("shared") == 2

    # 2) End-to-end check through Gateway /api/send-text -> _memory_block_for_async
    app = create_app()
    prof_id = app.state.profile_mgr.active_id
    other_scope = "other_char_e3" if prof_id != "other_char_e3" else "another_char_e3"
    app.state.config_mgr.settings.memory_enabled = True
    app.state.config_mgr.settings.memory_retrieval_mode = "hybrid"
    app.state.config_mgr.settings.memory_embedding_provider = "omlx"
    app.state.config_mgr.settings.memory_max_prompt_items = 4

    # Populate 6 memories in another character's scope (> max_prompt_items=4),
    # while active character only sees 2 (1 shared + 1 own <= 4).
    app.state.memory_store.add_memory("共用嗜好：喜歡無糖綠茶", scope="shared")
    app.state.memory_store.add_memory("目前角色的秘密記憶", scope=prof_id)
    for idx in range(6):
        app.state.memory_store.add_memory(f"別的角色的記憶 {idx}", scope=other_scope)

    embed_calls: list[str] = []

    async def _spy_embed_one(text: str, *, timeout: float = 4.0, settings=None):
        embed_calls.append(text)
        return None, "omlx:test"

    async def _fake_handle_text_turn(user_text, history_messages, callbacks):
        await callbacks.on_status("idle")
        return "好喔！", "happy"

    monkeypatch.setattr(app.state.embedding_client, "embed_one", _spy_embed_one)
    monkeypatch.setattr(app.state.omlx_engine, "handle_text_turn", _fake_handle_text_turn)

    with TestClient(app) as client:
        # Global total is 8 (> 4), but active character visible count is 2 (<= 4) -> must NOT embed
        res1 = client.post("/api/send-text", json={"text": "今天喝什麼？"})
        assert res1.status_code == 200
        assert embed_calls == []

        # Add 3 more memories visible to active character -> visible count becomes 5 (> 4) -> MUST embed
        for idx in range(3):
            app.state.memory_store.add_memory(f"目前角色額外記憶 {idx}", scope=prof_id)
        assert app.state.memory_store.count_visible(prof_id) == 5

        res2 = client.post("/api/send-text", json={"text": "再幫我想想今天喝什麼？"})
        assert res2.status_code == 200
        assert embed_calls == ["再幫我想想今天喝什麼？"]


def test_e9_openai_audio_asr_and_tts_standard_spec_and_no_omlx_leak(tmp_path):
    """E-9 Step 1: Standard OpenAI /v1/audio/transcriptions & /v1/audio/speech work without Mac oMLX or oMLX-only params."""
    import pytest
    from app.engines.omlx_engine import OmlxEngine
    from app.protocol import pcm16_to_wav_bytes

    async def _run() -> None:
        settings = GatewaySettings(
            omlx_base_url="http://mac-omlx.local:8000/v1",
            omlx_api_key="omlx-secret-do-not-leak",
            dual_track_opencc=True,
        )
        prof_mgr = ProfileManager()
        model_mgr = ModelProfileManager(settings, prof_mgr)

        # 1) Split-origin OpenAI audio (e.g. faster-whisper ASR + Kokoro TTS on different hosts)
        mp_split = model_mgr.create(
            ModelProfileCreate(
                id="oai_audio_split",
                name="Standard Audio Split",
                llm_provider="openai_compat",
                llm_api_key="sk-llm",
                llm_model="gpt-4o-mini",
                voice_pipeline="openai_audio",
                voice_base_url="http://whisper.local:8001",
                voice_api_key="sk-asr-secret",
                asr_model="Systran/faster-whisper-small",
                voice_tts_base_url="http://kokoro.local:8880/v1",
                voice_tts_api_key="",
                voice_tts_model="kokoro",
                voice_tts_voice="af_heart",
            )
        )
        assert mp_split.resolved_engine_mode() == "openai_compat"

        # Bind active character with voice_clone + uploaded reference audio to prove voice cloning is bypassed
        ref_wav = pcm16_to_wav_bytes(b"\x01\x00" * 2400, sample_rate=24000)
        prof_mgr.save_ref_audio(prof_mgr.active_id, "ref.wav", ref_wav, lang="zh")
        prof_mgr._profiles[prof_mgr.active_id] = prof_mgr.active_profile.model_copy(
            update={
                "model_profile_id": mp_split.id,
                "tts_mode": "voice_clone",
                "ref_text": "這是一段參考聲音台詞",
                "language_mode": "zh",
            }
        )
        active_prof = prof_mgr.active_profile

        captured_reqs: list[httpx.Request] = []
        tts_wav_reply = pcm16_to_wav_bytes(b"\x10\x00" * 1200, sample_rate=24000)

        def _handler(request: httpx.Request) -> httpx.Response:
            captured_reqs.append(request)
            if request.url.path.endswith("/audio/transcriptions"):
                return httpx.Response(200, json={"text": "测试标准语音识别"})
            if request.url.path.endswith("/audio/speech"):
                return httpx.Response(200, content=tts_wav_reply, headers={"content-type": "audio/wav"})
            return httpx.Response(404)

        engine = OmlxEngine(lambda: settings, profile_mgr=prof_mgr, model_mgr=model_mgr)
        engine._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        engine._http_loop = asyncio.get_running_loop()
        try:
            transcript = await engine.transcribe(b"\x01\x00" * 2000, profile=active_prof)
            assert transcript == "測試標準語音識別"
            assert len(captured_reqs) == 1
            asr_req = captured_reqs[0]
            assert str(asr_req.url) == "http://whisper.local:8001/v1/audio/transcriptions"
            assert asr_req.headers.get("authorization") == "Bearer sk-asr-secret"
            raw_multipart = asr_req.content
            assert b'name="model"' in raw_multipart and b"Systran/faster-whisper-small" in raw_multipart
            assert b'filename="watch_audio.wav"' in raw_multipart and b"RIFF" in raw_multipart

            pcm_out = await engine.synthesize_sentence("你好呀，這是測試。", profile=active_prof)
            assert len(pcm_out) == 2400
            assert len(captured_reqs) == 2
            tts_req = captured_reqs[1]
            assert str(tts_req.url) == "http://kokoro.local:8880/v1/audio/speech"
            # R5: TTS on a different host must NOT receive ASR key or Mac oMLX key
            assert "authorization" not in tts_req.headers
            tts_body = json.loads(tts_req.content.decode("utf-8"))
            assert set(tts_body.keys()) == {"model", "input", "voice", "response_format"}
            assert tts_body["model"] == "kokoro"
            assert tts_body["voice"] == "af_heart"
            assert tts_body["response_format"] == "wav"
            for forbidden in ("ref_audio", "ref_text", "instructions", "instruct", "top_k", "top_p", "repetition_penalty", "max_tokens", "language", "temperature"):
                assert forbidden not in tts_body

            # 2) Single-endpoint OpenAI Audio:
            #    (a) Official OpenAI (blank URL) with blank models refuses silent whisper-1/tts-1 (C-20 #4)
            mp_official_blank = model_mgr.create(
                ModelProfileCreate(
                    id="oai_audio_official_blank",
                    name="OpenAI Audio Official Blank",
                    llm_provider="gemini",
                    llm_api_key="AIza-test",
                    llm_model="gemini-test",
                    voice_pipeline="openai_audio",
                    voice_api_key="sk-openai-shared",
                )
            )
            prof_official_blank = active_prof.model_copy(update={"model_profile_id": mp_official_blank.id})
            with pytest.raises(RuntimeError, match="尚未選擇語音"):
                await engine.transcribe(b"\x01\x00" * 2000, profile=prof_official_blank)
            with pytest.raises(RuntimeError, match="尚未選擇語音"):
                await engine.synthesize_sentence("Hello world.", profile=prof_official_blank)

            #    (b) Official OpenAI with explicit models uses https://api.openai.com/v1 + same-origin key reuse
            mp_official = model_mgr.create(
                ModelProfileCreate(
                    id="oai_audio_official",
                    name="OpenAI Audio Official",
                    llm_provider="gemini",
                    llm_api_key="AIza-test",
                    llm_model="gemini-test",
                    voice_pipeline="openai_audio",
                    voice_api_key="sk-openai-shared",
                    asr_model="gpt-4o-mini-transcribe",
                    voice_tts_model="gpt-4o-mini-tts",
                )
            )
            assert mp_official.resolved_engine_mode() == "hybrid"
            prof_official = active_prof.model_copy(update={"model_profile_id": mp_official.id})

            captured_reqs.clear()
            await engine.transcribe(b"\x01\x00" * 2000, profile=prof_official)
            await engine.synthesize_sentence("Hello world.", profile=prof_official)
            assert str(captured_reqs[0].url) == "https://api.openai.com/v1/audio/transcriptions"
            assert captured_reqs[0].headers.get("authorization") == "Bearer sk-openai-shared"
            assert b"gpt-4o-mini-transcribe" in captured_reqs[0].content
            assert str(captured_reqs[1].url) == "https://api.openai.com/v1/audio/speech"
            assert captured_reqs[1].headers.get("authorization") == "Bearer sk-openai-shared"
            official_tts_body = json.loads(captured_reqs[1].content.decode("utf-8"))
            assert official_tts_body == {
                "model": "gpt-4o-mini-tts",
                "input": "Hello world.",
                "voice": "alloy",
                "response_format": "wav",
            }

            #    (c) Self-hosted OpenAI-compat endpoint with blank models keeps whisper-1/tts-1/alloy + same-origin key reuse
            mp_self = model_mgr.create(
                ModelProfileCreate(
                    id="oai_audio_self",
                    name="Self-hosted Audio",
                    llm_provider="gemini",
                    llm_api_key="AIza-test",
                    llm_model="gemini-test",
                    voice_pipeline="openai_audio",
                    voice_base_url="http://voice-cpu.local:8880/v1",
                    voice_api_key="sk-self-shared",
                )
            )
            prof_self = active_prof.model_copy(update={"model_profile_id": mp_self.id})
            captured_reqs.clear()
            await engine.transcribe(b"\x01\x00" * 2000, profile=prof_self)
            await engine.synthesize_sentence("Hello world.", profile=prof_self)
            assert str(captured_reqs[0].url) == "http://voice-cpu.local:8880/v1/audio/transcriptions"
            assert captured_reqs[0].headers.get("authorization") == "Bearer sk-self-shared"
            assert b"whisper-1" in captured_reqs[0].content
            assert str(captured_reqs[1].url) == "http://voice-cpu.local:8880/v1/audio/speech"
            assert captured_reqs[1].headers.get("authorization") == "Bearer sk-self-shared"
            assert json.loads(captured_reqs[1].content.decode("utf-8")) == {
                "model": "tts-1",
                "input": "Hello world.",
                "voice": "alloy",
                "response_format": "wav",
            }
        finally:
            await engine._http_client.aclose()

    asyncio.run(_run())


def test_e9_mac_omlx_voice_pipeline_behavior_unchanged():
    """E-9 Step 1 regression: existing shared_omlx and custom_omlx Mac voice paths keep exact oMLX payloads."""
    from app.engines.omlx_engine import OmlxEngine
    from app.protocol import pcm16_to_wav_bytes

    async def _run() -> None:
        settings = GatewaySettings(
            omlx_base_url="http://127.0.0.1:8000/v1",
            omlx_api_key="mac-shared-key",
            omlx_stt_model="mlx-community--Qwen3-ASR-1.7B-8bit",
            omlx_tts_base_model="mlx-community--Qwen3-TTS-12Hz-1.7B-Base-8bit",
            dual_track_opencc=False,
        )
        prof_mgr = ProfileManager()
        model_mgr = ModelProfileManager(settings, prof_mgr)
        ref_wav = pcm16_to_wav_bytes(b"\x01\x00" * 2400, sample_rate=24000)
        prof_mgr.save_ref_audio(prof_mgr.active_id, "ref.wav", ref_wav, lang="zh")
        prof_mgr._profiles[prof_mgr.active_id] = prof_mgr.active_profile.model_copy(
            update={
                "model_profile_id": "qwen",
                "tts_mode": "voice_clone",
                "ref_text": "早安主人",
                "language_mode": "zh",
            }
        )
        active_prof = prof_mgr.active_profile

        seen: list[httpx.Request] = []
        wav_reply = pcm16_to_wav_bytes(b"\x05\x00" * 1200, sample_rate=24000)

        def _handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path.endswith("/audio/transcriptions"):
                return httpx.Response(200, json={"text": "早安"})
            return httpx.Response(200, content=wav_reply, headers={"content-type": "audio/wav"})

        engine = OmlxEngine(lambda: settings, profile_mgr=prof_mgr, model_mgr=model_mgr)
        engine._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        engine._http_loop = asyncio.get_running_loop()
        try:
            txt = await engine.transcribe(b"\x01\x00" * 2000, profile=active_prof)
            assert txt == "早安"
            assert str(seen[0].url) == "http://127.0.0.1:8000/v1/audio/transcriptions"
            assert seen[0].headers.get("authorization") == "Bearer mac-shared-key"
            assert b"mlx-community--Qwen3-ASR-1.7B-8bit" in seen[0].content

            pcm = await engine.synthesize_sentence("早安主人！", profile=active_prof)
            assert len(pcm) == 2400
            assert str(seen[1].url) == "http://127.0.0.1:8000/v1/audio/speech"
            assert seen[1].headers.get("authorization") == "Bearer mac-shared-key"
            body = json.loads(seen[1].content.decode("utf-8"))
            assert body["model"] == "mlx-community--Qwen3-TTS-12Hz-1.7B-Base-8bit"
            assert body["ref_text"] == "早安主人"
            assert "ref_audio" in body
            assert body["top_k"] == settings.omlx_tts_top_k
            assert body["top_p"] == settings.omlx_tts_top_p
            assert body["repetition_penalty"] == settings.omlx_tts_repetition_penalty
            assert body["response_format"] == "wav"
        finally:
            await engine._http_client.aclose()

    asyncio.run(_run())


def test_e9_openai_compat_standard_embeddings_and_r5_key_clearing():
    """E-9 Step 1: Standard /v1/embeddings (e.g. Ollama) works cleanly and R5 clears keys on origin change."""
    from fastapi.testclient import TestClient
    from app.embeddings import EmbeddingClient
    from app.main import create_app

    async def _run() -> None:
        settings = GatewaySettings(
            omlx_base_url="http://mac-omlx.local:8000/v1",
            omlx_api_key="omlx-secret-never-sent",
            memory_embedding_provider="openai_compat",
            memory_embedding_base_url="http://127.0.0.1:11434",
            memory_embedding_api_key="",
            memory_embedding_model="nomic-embed-text",
        )
        seen: list[httpx.Request] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            body = json.loads(request.content.decode("utf-8"))
            inputs = body["input"]
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": idx, "embedding": [1.0, 0.0, float(idx), 0.0]}
                        for idx in range(len(inputs))
                    ]
                },
            )

        client = EmbeddingClient(lambda: settings)
        client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        client._http_loop = asyncio.get_running_loop()
        blobs, model_key = await client.embed_batch(["喜歡無糖綠茶", "習慣早睡"])
        assert model_key == "openai_compat:nomic-embed-text"
        assert len(blobs) == 2 and all(b is not None and len(b) == 16 for b in blobs)
        assert str(seen[0].url) == "http://127.0.0.1:11434/v1/embeddings"
        assert "authorization" not in seen[0].headers
        sent = json.loads(seen[0].content.decode("utf-8"))
        assert sent == {"model": "nomic-embed-text", "input": ["喜歡無糖綠茶", "習慣早睡"]}

        probe = await client.test_connection(settings)
        assert probe["ok"] is True
        assert probe["provider"] == "openai_compat"
        assert probe["dims"] == 4

    asyncio.run(_run())

    # R5 key masking & origin-change clearing for memory_embedding_api_key and voice_tts_api_key
    app = create_app()
    with TestClient(app) as tc:
        r1 = tc.post(
            "/api/config",
            json={
                "memory_embedding_provider": "openai_compat",
                "memory_embedding_base_url": "https://emb-a.example.com/v1",
                "memory_embedding_api_key": "sk-emb-secret",
            },
        )
        assert r1.status_code == 200
        pub = tc.get("/api/config").json()
        assert pub["memory_embedding_api_key"] == "***"
        assert pub["memory_embedding_api_key_set"] is True
        assert app.state.config_mgr.settings.memory_embedding_api_key == "sk-emb-secret"

        # Origin change with "***" clears stored embedding API key
        r2 = tc.post(
            "/api/config",
            json={
                "memory_embedding_base_url": "https://emb-b.example.com/v1",
                "memory_embedding_api_key": "***",
            },
        )
        assert r2.status_code == 200
        assert app.state.config_mgr.settings.memory_embedding_api_key == ""

        # ModelProfile voice_tts_api_key masking & R5 origin-change clearing
        r_mp = tc.post(
            "/api/model-profiles",
            json={
                "id": "e9_r5_tts",
                "name": "E9 TTS",
                "llm_provider": "openai_compat",
                "voice_pipeline": "openai_audio",
                "voice_base_url": "https://asr.example.com/v1",
                "voice_tts_base_url": "https://tts-a.example.com/v1",
                "voice_tts_api_key": "sk-tts-secret",
                "voice_tts_model": "tts-1",
                "voice_tts_voice": "nova",
            },
        )
        assert r_mp.status_code == 200
        mp_pub = r_mp.json()["model_profile"]
        assert mp_pub["voice_tts_api_key"] == "***"
        assert mp_pub["voice_tts_api_key_set"] is True
        assert app.state.model_mgr.get("e9_r5_tts").voice_tts_api_key == "sk-tts-secret"

        r_mp2 = tc.post(
            "/api/model-profiles/e9_r5_tts",
            json={"voice_tts_base_url": "https://tts-b.example.com/v1", "voice_tts_api_key": "***"},
        )
        assert r_mp2.status_code == 200
        assert app.state.model_mgr.get("e9_r5_tts").voice_tts_api_key == ""


def test_e9_non_wav_replies_raise_instead_of_playing_noise():
    """E-9: MP3 / Ogg / JSON bytes must never reach the speaker as raw PCM (they play as loud noise)."""
    import pytest

    from app.engines.omlx_engine import decode_openai_audio_response
    from app.protocol import pcm16_to_wav_bytes

    pcm = b"\x01\x02" * 2400
    assert decode_openai_audio_response(pcm16_to_wav_bytes(pcm, sample_rate=24000), "audio/mpeg") == pcm
    assert decode_openai_audio_response(pcm, "audio/pcm; rate=24000") == pcm
    for content, ctype in (
        (b"ID3\x04" + b"\x55" * 4000, "audio/mpeg"),
        (b"\xff\xf3\x64\xc4" + b"\x55" * 4000, ""),
        (b"OggS" + b"\x55" * 4000, "audio/ogg"),
        (b'{"error": "voice not found"}', "application/json"),
    ):
        with pytest.raises(RuntimeError, match="不是 WAV"):
            decode_openai_audio_response(content, ctype)
    with pytest.raises(RuntimeError, match="音檔沒有內容"):
        decode_openai_audio_response(pcm16_to_wav_bytes(b"", sample_rate=24000), "audio/wav")


def test_e9_saved_keys_do_not_follow_to_another_server_when_the_url_was_empty():
    """E-9: an empty URL means the official OpenAI API, so typing another server in must drop the stored key."""
    model_mgr = ModelProfileManager(GatewaySettings(), ProfileManager())

    def _create(mp_id: str, **voice: str):
        return model_mgr.create(
            ModelProfileCreate(
                id=mp_id,
                name=mp_id,
                llm_provider="openai_compat",
                llm_base_url="https://llm.example.test/v1",
                llm_api_key="llm-key",
                llm_model="m",
                voice_pipeline="openai_audio",
                **voice,
            )
        )

    _create("asr_key", voice_api_key="openai-key")
    same = model_mgr.update("asr_key", ModelProfileUpdate(voice_base_url="https://api.openai.com/v1", voice_api_key="***"))
    assert same.voice_api_key == "openai-key"
    moved = model_mgr.update("asr_key", ModelProfileUpdate(voice_base_url="http://192.0.2.10:8000/v1", voice_api_key="***"))
    assert moved.voice_api_key == ""
    typed = model_mgr.update("asr_key", ModelProfileUpdate(voice_base_url="https://other.example.test/v1", voice_api_key="new"))
    assert typed.voice_api_key == "new"

    _create("tts_key", voice_base_url="https://asr.example.test/v1", voice_api_key="asr-key", voice_tts_api_key="tts-key")
    split = model_mgr.update("tts_key", ModelProfileUpdate(voice_tts_base_url="https://tts.example.test/v1"))
    assert (split.voice_api_key, split.voice_tts_api_key) == ("asr-key", "")


def test_send_text_endpoint_follows_the_same_rules_as_the_websocket_path(monkeypatch):
    """`/api/send-text` uses the model's own context length, and keeps Muse chats out of long-term memory."""
    from fastapi.testclient import TestClient

    from app import main as main_mod
    from app.engines.muse_engine import MuseBridgeEngine
    from app.engines.omlx_engine import OmlxEngine
    from app.memory_store import MemoryExtractor

    calls: list[tuple[str, int]] = []
    extracted: list[str] = []

    async def _fake_turn(self, user_text, history_messages, callbacks):
        calls.append((user_text, len(history_messages)))
        return "好的。", "neutral"

    for engine_cls in (OmlxEngine, MuseBridgeEngine):
        monkeypatch.setattr(engine_cls, "handle_text_turn", _fake_turn)
    monkeypatch.setattr(MemoryExtractor, "schedule", lambda self, pid, *a, **k: extracted.append(pid))

    app = main_mod.create_app()
    client = TestClient(app)
    profile_mgr, model_mgr = app.state.profile_mgr, app.state.model_mgr
    pid = profile_mgr.active_id
    profile_mgr._profiles[pid] = profile_mgr.active_profile.model_copy(update={"model_profile_id": "qwen", "engine": "omlx"})
    model_mgr.update("qwen", ModelProfileUpdate(llm_context_turns=4))
    for i in range(20):
        asyncio.run(app.state.hub.add_message("user" if i % 2 == 0 else "assistant", f"訊息{i}", profile_id=pid))

    assert client.post("/api/send-text", json={"text": "你好"}).json()["ok"] is True
    text, history_len = calls[-1]
    assert text.startswith("你好") and "（現在時間：" in text
    assert history_len == 1 + (4 * 2 - 1)  # system prompt + the last 4 turns, minus the message being sent
    assert extracted == [pid]

    profile_mgr._profiles[pid] = profile_mgr.active_profile.model_copy(update={"engine": "muse_bridge"})
    assert client.post("/api/send-text", json={"text": "哈囉"}).json()["ok"] is True
    assert calls[-1][0] == "哈囉"
    assert extracted == [pid]
