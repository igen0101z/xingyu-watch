"""How sentences are read. The expected readings are what a person would say; no model is needed."""

from __future__ import annotations

import pytest

pytest.importorskip("misaki", reason="the speech packages are not installed")

from app.phonemes import chinese, chinese_words, english, japanese, japanese_words

CHINESE = {
    "下午2点05分": "下午两点零5分",
    "2点30分": "两点30分",
    "12:30": "12点30分",
    "8:05": "8点零5分",
    "10:00": "10点",
    "2026年12月24日": "2026年12月24日",
    "今天走了12,345步": "今天走了12345步",
    "1, 2, 3": "1, 2, 3",
    "-5°C": "零下5度",
    "25℃": "25度",
    "2个人": "两个人",
    "2小时": "两小时",
    "第2个": "第2个",
    "2年级": "2年级",
    "12个": "12个",
    "2.5公里": "2.5公里",
    "2km": "两公里",
    "2~3天": "两到3天",
    "0912345678": "零九一二三四五六七八",
    "COVID-19": "COVID-19",
    "3:2获胜": "3:2获胜",
}
JAPANESE = {
    "12月24日": "じゅうにがつにじゅうよっか",
    "4月1日": "しがつついたち",
    "9月20日": "くがつはつか",
    "12月25日": "じゅうにがつにじゅうごにち",
    "3日": "みっか",
    "1日": "いちにち",
    "3時25分": "さんじにじゅうごふん",
    "14:30": "じゅうよじさんじゅっぷん",
    "9:00": "くじ",
    "7時": "しちじ",
    "4時間": "よじかん",
    "10分": "じゅっぷん",
    "6分間": "ろっぷんかん",
    "3分": "さんぷん",
    "1人": "ひとり",
    "4人": "よにん",
    "2つ": "ふたつ",
    "5,421歩": "ごせんよんひゃくにじゅういっぽ",
    "3回": "さんかい",
    "82%": "82パーセント",
    "-3℃": "マイナス3度",
    "2026年": "2026年",
}


@pytest.mark.parametrize(("text", "spoken"), CHINESE.items())
def test_chinese_numbers(text: str, spoken: str) -> None:
    assert chinese_words(text) == spoken


@pytest.mark.parametrize(("text", "spoken"), JAPANESE.items())
def test_japanese_numbers(text: str, spoken: str) -> None:
    assert japanese_words(text) == spoken


@pytest.fixture(scope="module")
def voices():
    pytest.importorskip("phonemizer")
    return chinese(), japanese(), english()


def test_english_words_are_spoken_in_both_languages(voices) -> None:
    zh, ja, en = voices
    watch = en("Galaxy Watch")
    assert watch and watch.isascii() is False
    for say, sentence in ((zh, "我用 Galaxy Watch 看時間"), (zh, "Galaxy Watch"), (ja, "Galaxy Watch の電池"), (ja, "Ｇａｌａｘｙ　Ｗａｔｃｈ！")):
        spoken = say(sentence)
        assert watch in spoken and "❓" not in spoken, sentence
    assert "❓" not in zh("OK，沒問題！") and en("OK") in zh("ＯＫ，沒問題！")


def test_traditional_chinese_is_read_like_simplified(voices) -> None:
    zh = voices[0]
    for traditional, simplified in (("銀行行長說", "银行行长说"), ("頭髮長長的", "头发长长的"), ("還覺得自己睡不著覺", "还觉得自己睡不着觉")):
        assert zh(traditional) == zh(simplified)
    assert zh("銀行") == zh("银杭"), "行 is háng here, not xíng"


def test_japanese_counters_sound_right(voices) -> None:
    ja, plain = voices[1], lambda s: s.replace(" ", "")
    for text, kana in (("4時", "よじ"), ("9時", "くじ"), ("10分", "じゅっぷん"), ("1人", "ひとり"), ("8歩", "はっぽ"), ("了解", "りょうかい"), ("大丈夫", "だいじょうぶ")):
        assert plain(ja(text)) == plain(ja(kana)), text
