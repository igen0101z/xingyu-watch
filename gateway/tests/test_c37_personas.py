"""C-37 and C-38: a persona says who somebody is, and the Gateway adds the rest: her name, the language, how long, the emotion tags."""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import clock, lang
from app.languages import Speech
from app.main import create_app
from app.profiles import CharacterProfile, CharacterProfileUpdate, ProfileManager, build_effective_system_prompt, get_character_default, load_character_defaults, normalize_bond_profile
from app.language_rules import says_master
from app.voice_service import _call_her

NOON = datetime(2026, 12, 26, 4, 0, tzinfo=timezone.utc)
ZH, JA, EN = Speech("zh", "zh-TW"), Speech("ja", "zh-TW"), Speech("en", "zh-TW")
RULES = ("第四面牆", "全程嚴格使用台灣繁體中文", "1 到 3 句話", "情緒標籤")
BEFORE = (  # as every persona was written until now
    "你是「小雪」，住在雪山上。\n你稱呼使用者為「主人」。\n請全程嚴格使用台灣繁體中文與台灣日常口語。\n"
    "每次回覆嚴格控制在 1 到 3 句話，不要使用 Markdown。\n每次回覆開頭請附帶一個情緒標籤，例如：[happy] 主人好。"
)
JA_BEFORE = "無論主人用中文或日文跟你說話，你都必須「完全使用自然的日本語」回覆。\n提到自己名字「小雪」時一律寫成片假名「コユキ」。"


def made(**fields) -> CharacterProfile:
    return CharacterProfile(**{"id": "snow", "name": "小雪", "engine": "omlx", "theme_color": "#ffffff", **fields})


def prompt(profile: CharacterProfile, speech: Speech = ZH, **more) -> str:
    return build_effective_system_prompt(profile, speech, now=NOON, **more)


def static(profile: CharacterProfile, speech: Speech = ZH, **more) -> str:
    return prompt(profile, speech, **more).partition("\n\n【目前即時時間】")[0]


@pytest.mark.parametrize("pid", list(load_character_defaults()))
def test_the_characters_that_come_with_it_are_written_like_that(pid: str) -> None:
    texts = load_character_defaults()[pid]
    who = made(id=pid, **{k: texts[k] for k in ("name", "system_prompt", "speaking")}, called=texts.get("called"))
    assert not any(rule in texts["system_prompt"] for rule in (*RULES, "[happy]", "日語"))
    names = {texts["name"], *texts["called"].values()}
    if pid == "deepseek":  # 大肥魚 is what she does not want to be called
        names.remove("大肥魚")
        assert static(who).startswith("你的名字是「汐可」，下面提到的「大肥魚」也是你。\n")
    else:
        assert static(who).startswith(f"你的名字是「{texts['name']}」。\n")
    # none of them is written anywhere else, or she would keep it after she got another one
    for ours in (texts, get_character_default(pid, "en")):
        written = json.dumps([ours["system_prompt"], ours["speaking"], ours["bond"]], ensure_ascii=False)
        assert not [name for name in names if name in written]
    assert all(static(who).count(rule) == 1 for rule in RULES)
    assert not any(rule in static(who, JA) for rule in RULES[1:3])
    assert all(static(who, speech).count(RULES[0]) == 1 for speech in (JA, EN, Speech("ja", "ja"), Speech("en", "en")))  # an example with [happy] is no old persona
    assert "ご主人様" in static(who, JA) and "Master" in static(who, EN)


def test_a_persona_from_before_is_sent_as_it_is() -> None:
    old = made(system_prompt=BEFORE)
    assert static(old) == BEFORE
    assert static(made(system_prompt=BEFORE, speaking={"ja": JA_BEFORE}), JA).split("\n\n")[:2] == [
        "你是「小雪」，住在雪山上。\n你稱呼使用者為「主人」。\n每次回覆嚴格控制在 1 到 3 句話，不要使用 Markdown。",
        f"【重要：目前為日本語語音模式（請覆蓋前面的語言要求）】\n{JA_BEFORE}",
    ]


def test_only_what_is_missing_is_added() -> None:
    english = static(made(name="Luna", system_prompt="You are Luna, a cheerful witch."))
    assert english.startswith("You are Luna, a cheerful witch.\n請完全融入角色") and all(rule in english for rule in RULES)
    some = static(made(system_prompt="你是小雪，請用中文，每次兩到三句。"))
    assert [rule in some for rule in RULES] == [True, False, False, True]
    assert static(made(system_prompt="")).startswith("你的名字是「小雪」。\n請完全融入角色")
    # subtitles in another language bring the tags with their own rules, and a model that speaks by itself has none
    assert static(made(system_prompt="愛雪。"), Speech("zh", "en")).count("情緒標籤") == 1
    assert "情緒標籤" not in prompt(made(system_prompt="愛雪。"), for_live_audio=True)


def test_another_name() -> None:
    manager = ProfileManager()
    manager.update("qianwen", CharacterProfileUpdate(called={"zh": "小露"}))
    luna = manager.update("qianwen", CharacterProfileUpdate(name="Luna"))
    assert luna.called == {"zh": "小露"}  # what we called 千問 is gone, what the user wrote is not
    for speech in (ZH, JA, EN):
        text = prompt(luna, speech)
        assert not any(name in text for name in ("千問", "チェンウェン", "Qianwen"))
        assert ("小露" if speech is ZH else "Luna") in text
    assert manager.update("qianwen", CharacterProfileUpdate(name="千問")).called == {"zh": "小露", "ja": "チェンウェン", "en": "Qianwen"}
    # her name stands in what somebody wrote about her
    assert static(made(name="Luna", system_prompt=BEFORE)) == f"你的名字是「Luna」，下面提到的「小雪」也是你。\n{BEFORE}"


@pytest.mark.parametrize("pid", list(load_character_defaults()))
def test_her_name_in_the_subtitles(pid: str) -> None:
    """She says チェンウェン and the subtitles are Chinese, so both have to be known."""
    texts = load_character_defaults()[pid]
    who = made(id=pid, **{k: texts[k] for k in ("name", "called", "system_prompt", "speaking")})
    chinese, english = texts["called"].get("zh", texts["name"]), texts["called"]["en"]
    for speech, said, shown in ((JA, "中文", chinese), (EN, "中文", chinese), (Speech("zh", "en"), "英文", english), (Speech("ja", "en"), "英文", english)):
        assert static(who, speech).count(f"{said}字幕裡，你的名字寫成「{shown}」。") == 1
        assert "字幕裡，你的名字" not in prompt(who, speech, for_live_audio=True)
    for speech in (ZH, Speech("ja", "ja"), Speech("en", "en")):
        assert "字幕裡，你的名字" not in static(who, speech)


def test_a_name_that_is_known_already() -> None:
    line = "字幕裡，你的名字"
    assert line not in static(made(system_prompt=BEFORE, called={"ja": "コユキ"}), JA)  # 「你是「小雪」」
    assert line not in static(made(name="Luna", system_prompt="愛貓。"), JA)  # the same everywhere
    assert line not in static(made(system_prompt="愛雪。"), Speech("ja", "en"))  # what 小雪 is in English is not known
    assert "中文字幕裡，你的名字寫成「露娜」。" in static(made(name="Luna", called={"zh": "露娜"}, system_prompt="You are Luna."), EN)


def test_how_she_speaks_in_each_language() -> None:
    snow = made(
        system_prompt="住在雪山上，稱呼使用者為「主人」。",
        speaking={"zh": "口頭禪是「冷嗎」。", "ja": "自稱「わらわ」。\n[happy] 寒いか？||冷嗎？", "en": "Says “brr” a lot.\n[happy] Brr!||好冷！"},
    )
    assert "口頭禪是「冷嗎」。" in static(snow) and "わらわ" not in static(snow)
    japanese = static(snow, JA)
    assert "完全使用自然的日本語" in japanese and "以下優先：\n自稱「わらわ」。" in japanese and "口頭禪是" not in japanese
    assert "範例：\n[happy] 寒いか？||冷嗎？\n規則" in japanese and japanese.count("寒いか") == 1
    for other in (Speech("ja", "en"), Speech("ja", "ja")):  # with other subtitles only what she says is an example
        assert "\n例如：寒いか？\n" in static(snow, other) and "冷嗎" not in static(snow, other)
    assert "冷嗎？" not in prompt(snow, JA, for_live_audio=True) and "[happy] 寒いか" not in prompt(snow, JA, for_live_audio=True)
    assert "this comes first:\nSays “brr” a lot." in static(snow, EN) and "範例：\n[happy] Brr!||好冷！\n" in static(snow, EN)


def test_nobody_has_to_say_master() -> None:
    friend = made(name="Luna", system_prompt="A witch who calls the user “boss”.")
    for speech in (ZH, JA, EN, Speech("ja", "en"), Speech("ja", "ja"), Speech("en", "en"), Speech("zh", "en")):
        text = prompt(friend, speech, memory_block="【記憶】主人喜歡貓").replace("其他說明裡的「主人」指的是使用者，不要這樣稱呼對方。", "", 1)
        assert "Master" not in text and text.count("主人") == 1, speech  # what is remembered stays as it was written


def from_template(pid: str, **fields) -> CharacterProfile:
    texts = load_character_defaults()[pid]
    return made(**{"template": pid, **{k: texts[k] for k in ("name", "called", "speaking", "bond")}, **fields})


@pytest.mark.parametrize("speech", (ZH, JA, EN, Speech("zh", "en"), Speech("ja", "en"), Speech("en", "en")))
@pytest.mark.parametrize("pid", list(load_character_defaults()))
def test_only_the_persona_was_changed(pid: str, speech: Speech) -> None:
    """How she speaks and the stages of the affection came with her, and still say 「主人」."""
    who = from_template(pid, system_prompt="溫柔的大小姐，稱呼使用者為「阿明」。")
    for language in ("zh-TW", "en"):
        for tier in get_character_default(pid, language)["bond"]["tiers"].values():
            text = static(who, speech, affection_block=f"【與主人的目前關係階段】\n{tier['guidance']}\n（以這個階段的寫法優先。）")
            assert "不要這樣稱呼對方" in text and "Master" not in text and text.count("主人") == 2, text  # in that rule, and in the headline
            assert not any(odd in text for odd in ("，。", "。。", "「」", "“”", ", .")), text


@pytest.mark.parametrize("language", ("zh-TW", "en"))
@pytest.mark.parametrize("pid", list(load_character_defaults()))
def test_only_that_one_word_was_changed(pid: str, language: str) -> None:
    """「稱呼使用者為「阿明」」, and the rest of the persona still says 「安靜地陪在主人身邊」."""
    persona = get_character_default(pid, language)["system_prompt"]
    changed = persona.replace("“Master”", "“Alex”", 1) if language == "en" else persona.replace("為「主人」", "為「阿明」", 1)
    assert changed != persona and says_master(persona)
    if pid != "grok":  # 「吐槽時偶爾叫「笨蛋主人」」 is still there
        assert says_master(changed) == ""
        assert "不要這樣稱呼對方" in static(from_template(pid, system_prompt=changed))


def test_what_is_left_of_her() -> None:
    grok = static(from_template("grok", system_prompt="吸血鬼，叫使用者「阿明」。"), JA)
    assert "自稱「わたくし」。不熟時叫使用者「あんた」，熟一點叫「貴方」。" in grok and "語尾用「ふんっ」" in grok and "夜更かしはほどほどに" in grok
    stage = load_character_defaults()["qianwen"]["bond"]["tiers"]["2"]["guidance"]
    who = from_template("qianwen", system_prompt="大小姐，叫我阿明。")
    text = static(who, affection_block=stage)
    assert "\n\n語氣放鬆少許。回答完會順口關心一句天氣或休息" in text and "示範" not in text
    # what the user wrote is not ours to change
    who.speaking["zh"] += "\n開心時叫「主人」。"
    assert "開心時叫「主人」。" in static(who) and stage.replace("主人", "") not in static(who, affection_block=stage)
    assert "稱呼改為自己寫的「主人」。" in static(who, affection_block="稱呼改為自己寫的「主人」。")
    # 「主人」 was only taken out of the persona: it goes there as well, and stays for a persona that has it anywhere
    quiet = static(from_template("qianwen", system_prompt="溫柔的大小姐。"), affection_block=stage)
    assert "主人辛苦了" not in quiet and stage not in quiet and "不要這樣稱呼對方" in quiet
    # unless the user wrote it somewhere else
    own = static(from_template("qianwen", system_prompt="溫柔的大小姐。"), affection_block="【與主人的目前關係階段】\n自然一點。示範：「主人回來啦。」")
    assert "主人辛苦了" in own and "不要這樣稱呼對方" not in own
    later = {**load_character_defaults()["qianwen"]["bond"], "tiers": {"1": {"title": "", "guidance": "叫「您」。"}, "5": {"title": "", "guidance": "改叫「主人」。"}}}
    assert "主人辛苦了" in static(from_template("qianwen", system_prompt="溫柔的大小姐。", bond=later), affection_block="叫「您」。")
    beside = static(from_template("qianwen", system_prompt="安靜地陪在主人身邊。"), affection_block=stage)
    assert "主人辛苦了" in beside and stage in beside and "不要這樣稱呼對方" not in beside


@pytest.mark.parametrize(
    ("persona", "calls"),
    [
        ("稱呼使用者為「主人」。", "主人"),
        ("安靜地陪在主人身邊。", "主人"),
        ("不要忘記關心主人的身體。", "主人"),
        ("不熟時不會叫「主人」，熟了才叫「笨蛋主人」。", "主人"),
        ("Calls the user “Master”.", "Master"),
        ("Always at her Master’s side.", "Master"),
        ("Doesn’t call the user by name, only “Master”.", "Master"),
        ("絕對不要叫使用者主人，要叫「阿明」。", ""),
        ("安靜地陪在主人身邊。不要叫我「主人」。", ""),
        ("不用叫我主人。", ""),
        ("Never call the user Master.", ""),
        ("Don’t call me “Master”.", ""),
        ("A researcher with a Master's degree.", ""),
        ("She has a Master of Arts.", ""),
        ("故事的主人公，古堡的女主人。", ""),
        ("稱呼使用者為「阿明」，不要叫他主人。", ""),
        ("稱呼使用者為「阿明」而不是主人。", ""),
        ("不要把使用者當作主人，你們是平等的朋友。", ""),
        ("拒絕叫使用者主人。", ""),
        ("她是一家咖啡廳的主人，稱呼使用者為「阿明」。", ""),
        ("這隻貓一直在等前主人回家，現在稱呼使用者為「阿明」。", ""),
        ("总是陪在主人身边。称呼用户为「阿明」。", ""),
        ("She has a Master of Fine Arts and calls the user Alex.", ""),
        ("She has a Master of Fine Arts.", ""),
        ("A chess Master who calls the user Alex.", ""),
        ("She refuses to call the user Master.", ""),
        ("稱呼使用者為「阿明」，撒嬌時叫「主人」。", "主人"),
        ("稱呼使用者為最尊敬的主人。", "主人"),
        ("主人是我的唯一。生氣時，叫使用者「笨蛋」。", "主人"),
        ("陪在主人身邊，大家都叫我「小雪」。", "主人"),
        ("稱呼使用者時很有禮貌，總是陪在主人身邊。", "主人"),
        ("安靜地陪在主人身邊，不想當主人的累贅。", "主人"),
        ("At her Master’s side. When teasing, she calls the user “Dummy”.", "Master"),
        ("Everyone calls me “Frost”. I live with my Master.", "Master"),
    ],
)
def test_whether_she_calls_the_user_master(persona: str, calls: str) -> None:
    assert says_master(persona) == calls
    japanese, english = static(made(system_prompt=persona), JA), static(made(system_prompt=persona), Speech("en", "en"))
    assert ("ご主人様" in japanese, "Welcome back, Master!" in english) == (bool(calls), bool(calls))
    assert ("不要這樣稱呼對方" in japanese) == (not calls)


HERE, THERE = "你是溫柔的女僕，陪在主人身邊。", "You are a gentle maid at her Master’s side. "


@pytest.mark.parametrize(
    "persona",
    [
        *(HERE + said for said in (
            "請叫我阿明。", "请叫我阿明。", "叫使用者阿明。", "平常喊我老大。", "叫我少爺就好。", "叫使用者的名字。", "用「學長」稱呼使用者。", "用“老板”称呼用户。",
            "稱呼您為「大人」。", "把使用者當成朋友，稱呼為「搭檔」。",
        )),
        "溫柔的女僕，陪在主人身邊。稱呼你為「指揮官」。",
        *(THERE + said for said in ("Calls the user boss.", "Calls the user by name.", "Refers to the user as “Alex”.", "She calls the user captain, always.")),
        "A gentle maid at her Master’s side. Calls you “Alex”.",
        "She is a Tea Master.", "She is a Master Chef.", "你是這座城堡的主人，活了三百年。", "她是這間咖啡廳的主人，平常喜歡泡手沖咖啡。",
    ],
)
def test_what_else_she_calls_the_user(persona: str) -> None:
    assert says_master(persona) == ""


@pytest.mark.parametrize(
    "persona",
    [
        *(HERE + said for said in (
            "每天早上叫我起床。", "睡前叫我早點睡。", "會叫使用者多喝水。", "可以叫我少喝酒。", "叫我一聲就好。", "叫我的時候，語氣要溫柔。", "叫我時很溫柔。", "稱呼使用者很有禮貌。", "按時叫我吃藥。", "偶爾叫我笨蛋。",
            "稱呼你為「小千」。", "大家都叫你小千。", "大家都用「小千」稱呼你。", "朋友叫我小千。",
        )),
        *(THERE + said for said in (
            "Calls the user when dinner is ready.", "Calls the user every morning.", "Calls the user regularly.", "Never calls the user by name.", "Calls you “Nana”.", "Everyone calls you “Nana”.",
        )),
        "他是這座城堡的主人，你是他的女僕。", "你是這座城堡的主人的女僕。", "使用者是你的主人。", "She serves the Young Master.", "你是這座城堡的主人，使用者是你的主人。",
    ],
)
def test_what_does_not_say_how_she_calls_the_user(persona: str) -> None:
    assert says_master(persona)


def test_a_long_persona_is_read_at_once() -> None:
    began = time.perf_counter()
    for text in ("\n" * 6000, "平常叫我，會，都，" * 600, "she calls the user when she " * 300, "你是" + "很" * 5000 + "的主人"):
        says_master(text)
    assert time.perf_counter() - began < 1


def test_a_persona_from_before_without_a_master() -> None:
    """Its rules are its own, but 「主人」 stands in what is said about the watch and the affection as well."""
    old = BEFORE.replace("你稱呼使用者為「主人」", "你叫使用者「阿明」").replace("主人好", "阿明好")
    assert static(made(system_prompt=old)) == f"{old}\n其他說明裡的「主人」指的是使用者，不要這樣稱呼對方。"


def test_character_cards_from_elsewhere() -> None:
    card = made(name="Luna", called={"ja": "ルナ"}, system_prompt="{{char}} is a witch. {{Char}} teases {{user}}.")
    assert static(card).startswith("Luna is a witch. Luna teases 使用者.\n")
    assert static(card, JA).startswith("中文字幕裡，你的名字寫成「Luna」。\nルナ is a witch. ルナ teases 使用者.\n")
    assert "你的名字是" not in static(card) + static(card, JA)
    assert "\\1" in static(made(name="\\1", system_prompt="{{char}}"))


def test_a_file_from_before(isolate_gateway_data_dir: Path) -> None:
    path = isolate_gateway_data_dir / "profiles.json"
    ProfileManager()
    old = json.loads(path.read_text(encoding="utf-8"))
    for profile in old["profiles"].values():
        del profile["speaking"]
    old["profiles"]["qianwen"] |= {"ja_persona": JA_BEFORE, "ja_example": "[happy] やあ||嗨"}
    old["profiles"]["gemini"] |= {"ja_persona": "", "ja_example": ""}  # cleared by the user
    path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")

    manager = ProfileManager()
    assert manager.get("qianwen").speaking == {"ja": f"{JA_BEFORE}\n[happy] やあ||嗨"}
    assert manager.get("gemini").speaking == {}
    manager.update("gemini", CharacterProfileUpdate(speaking={"zh": "喵"}))
    # an older version finds what it knows, and this one what it wrote
    stored = json.loads(path.read_text(encoding="utf-8"))["profiles"]["qianwen"]
    assert (stored["ja_persona"], stored["ja_example"]) == (JA_BEFORE, "[happy] やあ||嗨")
    assert ProfileManager().get("gemini").speaking == {"zh": "喵"}


@pytest.mark.parametrize("version", (1, 2))
def test_a_file_from_before_that_explains_the_format(isolate_gateway_data_dir: Path, version: int) -> None:
    """「純日語||台灣繁體中文」 in a sentence is no example, and an example does not need a translation."""
    path = isolate_gateway_data_dir / "profiles.json"
    ProfileManager()
    old = json.loads(path.read_text(encoding="utf-8")) | {"schema_version": version}
    del old["profiles"]["qianwen"]["speaking"]
    old["profiles"]["qianwen"] |= {"ja_persona": "請用「純日語||台灣繁體中文」格式回覆。\n女僕口吻。", "ja_example": "魚じゃないです！\n[shy] えへへ||嘿嘿"}
    path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    for _ in range(2):  # and the same after it was stored
        manager = ProfileManager()
        qianwen = manager.update("qianwen", CharacterProfileUpdate(badge="🌸"))
        assert qianwen.ja_persona == "請用「純日語||台灣繁體中文」格式回覆。\n女僕口吻。\n例如：魚じゃないです！"
        assert qianwen.ja_example == "[shy] えへへ||嘿嘿"
        assert "範例：\n[shy] えへへ||嘿嘿\n規則" in static(qianwen, JA)


def test_each_language_is_changed_alone() -> None:
    with TestClient(create_app()) as client:
        change = lambda **patch: client.post("/api/profiles/gemini", json=patch).json()
        change(speaking={"zh": " 喵 ", "ja": "", "en": "meow"})
        assert change(speaking={"en": ""})["speaking"] == {"zh": "喵"}
        # the original console knows two fields for Japanese
        assert change(ja_persona="自稱「ボク」")["speaking"] == {"zh": "喵", "ja": "自稱「ボク」"}
        now = change(ja_example="やあ||嗨")
        assert (now["speaking"]["ja"], now["ja_persona"], now["ja_example"]) == ("自稱「ボク」\nやあ||嗨", "自稱「ボク」", "やあ||嗨")
        assert client.post("/api/profiles/gemini", json={"speaking": {"fr": "miaou"}}).status_code == 422
        # back to how she came, with both parts of it
        ours = load_character_defaults()["gemini"]
        back = client.post("/api/profiles/gemini/reset-prompt").json()["profile"]
        assert (back["system_prompt"], back["speaking"]) == (ours["system_prompt"], ours["speaking"])


@pytest.mark.parametrize("change", (True, False))
def test_every_test_begins_in_the_same_language_and_place(change: bool) -> None:
    assert (lang.current(), clock.zone_name()) == ("zh-TW", "Asia/Taipei")
    if change:  # and leaves it like that, for the next one
        lang.use("en")
        clock.use("Europe/Berlin")


def test_a_changed_persona_is_still_there_after_a_restart() -> None:
    """The first versions had one that said Mac Studio, which was replaced at every start, together with what the user had written."""
    manager = ProfileManager()
    manager.update("qianwen", CharacterProfileUpdate(system_prompt="愛開玩笑，不要主動提「Mac Studio」。"))
    assert ProfileManager().get("qianwen").system_prompt == "愛開玩笑，不要主動提「Mac Studio」。"


@pytest.mark.new_installation
def test_a_new_character_in_an_english_console() -> None:
    with TestClient(create_app()) as client:
        client.post("/api/config", json={"ui_language": "en"})
        qianwen = client.post("/api/profiles", json={"template": "qianwen", "name": "Qianwen"}).json()["profile"]
        client.post("/api/profiles", json={"template": "gemini", "name": "Hajimi", "system_prompt": "自己寫的"})
        hajimi = client.get("/api/profiles").json()["profiles"][1]
        assert (qianwen["name"], qianwen["called"]) == ("Qianwen", {"ja": "チェンウェン", "zh": "千問"})  # her name in English is her name
        ours = get_character_default("qianwen", "en")
        assert [qianwen[k] for k in ("system_prompt", "speaking", "bond")] == [ours[k] for k in ("system_prompt", "speaking", "bond")]
        assert (hajimi["name"], hajimi["system_prompt"]) == ("Hajimi", "自己寫的")
        assert client.post("/api/profiles/gemini/reset-prompt").json()["profile"]["system_prompt"].startswith("A catgirl")
        assert client.post("/api/profiles", json={"id": "new", "name": "New"}).json()["profile"]["system_prompt"].startswith("A caring companion")


@pytest.mark.parametrize("pid", list(load_character_defaults()))
def test_the_same_characters_for_an_english_console(pid: str) -> None:
    ours, english = get_character_default(pid, "zh-TW"), get_character_default(pid, "en")
    assert english["name"] == ours["name"] and english["bond"]["initial_score"] == ours["bond"]["initial_score"]
    assert normalize_bond_profile(english["bond"]) == english["bond"]  # nothing is cut off
    assert set(english["speaking"]) == set(ours["speaking"]) == {"zh", "ja", "en"}
    texts = [english["system_prompt"], english["speaking"]["en"], *(t for tier in english["bond"]["tiers"].values() for t in tier.values())]
    assert not any("\u3040" <= letter <= "\u9fff" for letter in "".join(texts))
    who = made(id=pid, name=ours["called"]["en"], system_prompt=english["system_prompt"], speaking=english["speaking"])
    assert all(static(who).count(rule) == 1 for rule in RULES) and "主人" in static(who)
    assert "「Master」說成「ご主人様」" in static(who, JA) and "for example: [happy] Welcome back, Master!" in static(who, Speech("en", "en"))


def test_samples_are_in_the_language_she_speaks() -> None:
    chinese, english = "（示範只是語氣參考，不要照抄。）有禮。示範：「您好。」", "（示範只是語氣參考，不要照抄。）Polite. Example: “Good day.”"
    luna = made(name="Luna", system_prompt="有禮。")

    def shown(block: str, speech: Speech) -> tuple[bool, bool, bool]:
        text = prompt(luna, speech, affection_block=block)
        return "您好" in text, "Good day" in text, "不要照抄" in text

    assert [shown(chinese, s) for s in (ZH, JA, EN)] == [(True, False, True), (False, False, False), (False, False, False)]
    assert [shown(english, s) for s in (ZH, JA, EN)] == [(False, False, False), (False, False, False), (False, True, True)]
    assert shown("（示範只是語氣參考，不要照抄。）自己寫的", ZH) == (False, False, True)


def test_a_name_that_can_be_read_is_not_replaced() -> None:
    assert _call_her("我才不是大肥魚！", "大肥魚", "汐可", "zh") == "我才不是大肥魚！"
    assert _call_her("I am 大肥魚.", "大肥魚", "Shiko", "en") == "I am Shiko."
    assert _call_her("我是Luna。", "Luna", "露娜", "zh") == "我是露娜。"
