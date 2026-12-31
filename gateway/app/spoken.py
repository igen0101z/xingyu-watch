"""What a character said aloud, and what was shown for it (C-26).

`text` of a message keeps its form, `日本語\\n（中文）`: the model, the memory and older versions read it. The pages only know
"say" and "show" with the language of each, so that another pair of languages needs nothing new there.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

_HIRAGANA_RE = re.compile(r"[\u3040-\u309f]")
_KATAKANA_RE = re.compile(r"[\u30a0-\u30ff]")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_QUOTED_RE = re.compile(r"[「『“\"][^」』”\"]*[」』”\"]")
_QUOTED_NON_CJK_RE = re.compile(r"[「『\"'(（][^\u3040-\u309f\u4e00-\u9fff」』\"')）]+[」』\"')）]")


def looks_japanese(text: str) -> bool:
    """Return True if `text` is genuinely Japanese rather than Chinese quoting a katakana name (e.g. `「クロエ」`)."""
    s = (text or "").strip()
    if not s:
        return False
    if _HIRAGANA_RE.search(s):
        return True
    stripped = _QUOTED_NON_CJK_RE.sub("", s)
    kata_cnt = len(_KATAKANA_RE.findall(stripped))
    if kata_cnt == 0:
        return False
    cjk_cnt = len(CJK_RE.findall(stripped))
    return kata_cnt > cjk_cnt


# Words that only exist in Chinese, and characters that Japanese writes differently (氣 is 気, 說 is 説)
_ONLY_CHINESE_RE = re.compile(
    r"[你妳您們嗎吧呢喔哦啊啦嘛呀囉這哪麼她它很氣會來國學體點覺歡樂聽讀寫賣邊關變實應當圖單雙萬與兩從歲驗檢對說沒讓經續總聲畫發戀]"
    r"|[好是]的|[今明昨]天|[早晚]安|謝謝|再見|不好意思|太.{1,3}了(?!解)|(?<!写)真[好可棒是]|可以|知道|加油|我[是有在也不想要知喜去的]"
)


def is_chinese(text: str) -> bool:
    """True for Chinese, False for Japanese, in kanji alone as well (了解！, 大丈夫？)."""
    han = "".join(re.findall(r"[\u4e00-\u9fff]", text))
    if not han or re.search(r"[\u3040-\u30ff]", text):
        return False
    try:
        han.encode("cp932")
    except UnicodeEncodeError:
        return True  # simplified characters such as 这 and 说 are not part of Japanese at all
    return len(han) > 12 or bool(_ONLY_CHINESE_RE.search(text))


class Reply(str):
    """An answer in the form it is stored in, which also knows its lines. As a plain string it behaves like any other."""

    lines: list[tuple[str, str]]  # (say, show)
    say_lang: str
    show_lang: str

    def __new__(cls, text: str, lines: Iterable[tuple[str, str]] = (), say_lang: str = "", show_lang: str = "") -> Reply:
        self = super().__new__(cls, text)
        self.lines, self.say_lang, self.show_lang = list(lines), say_lang, show_lang
        return self

    @classmethod
    def in_two(cls, lines: list[tuple[str, str]], say_lang: str, show_lang: str, said: int | None = None) -> Reply:
        """`said`: only so many of the lines were read aloud. The text has all of them."""
        text = "\n".join(f"{say}\n（{show}）" if show and not same(say, show) else say for say, show in lines).strip()
        return cls(text, [(say if said is None or i < said else "", show or say) for i, (say, show) in enumerate(lines)], say_lang, show_lang)


def same(say: str, show: str) -> bool:
    return "".join(say.split()) == "".join(show.split())


# Written like this in Chinese only
_CHINESE_RE = re.compile(r"[嗎喔吧呢們這很你妳她啦麼沒說還啊哦呀嗯]|是(?![非正])")
_REMARK_RE = re.compile(r"(?:爆笑|苦笑|微笑|笑|泣|涙|汗|照|怒|[wW])+")  # （笑）: how something is said, not what it means


def _japanese(text: str) -> bool:
    """Chinese that quotes a Japanese word, or writes の for 的, is Chinese."""
    own = _QUOTED_RE.sub("", text).strip() or text
    kana = len(_HIRAGANA_RE.findall(own)) + len(_KATAKANA_RE.findall(own))
    return looks_japanese(own) and not _CHINESE_RE.search(own) and kana * 2 >= len(CJK_RE.findall(own))


def for_pages(reply: Reply) -> dict[str, Any]:
    """The part of a message that says how to show it. Without `lines`, what is spoken is also what is shown; without
    `show_lang` it is Chinese, like the pages. A line whose `say` is empty was shown, but not read aloud."""
    lines = [(say, show or say) for say, show in reply.lines]
    if any(say and not same(say, show) for say, show in lines):
        return {"lines": [{"say": say, "show": show} for say, show in lines], "say_lang": reply.say_lang, "show_lang": reply.show_lang}
    known = reply.say_lang if reply.say_lang != "ja" or _japanese(reply) else ""
    return {"show_lang": known} if known not in ("", "zh-TW") else {}


def in_brackets(row: str) -> str:
    """What stands between brackets that open at the start of the row and close at its end."""
    if len(row) < 3 or row[0] not in "（(":
        return ""
    depth = 0
    for i, char in enumerate(row):
        depth += (char in "（(") - (char in "）)")
        if depth == 0:
            return row[1:-1].strip() if i == len(row) - 1 else ""
    return ""


def from_text(text: str) -> Reply:
    """For a message of which only the text is known, like all from before C-26: Japanese with the Chinese below, or one language."""
    rows = [r for r in (r.strip() for r in text.splitlines()) if r]
    in_japanese = any(_japanese(row) for row in rows if not in_brackets(row))
    lines: list[tuple[str, str]] = []
    for row in rows:
        inner = in_brackets(row)
        translated = inner and not _japanese(inner) and not _REMARK_RE.fullmatch(inner) and re.search(r"[A-Za-z\u4e00-\u9fff]", inner)
        # beside other lines in Japanese, one without kana (本当？) is Japanese as well
        if translated and lines and same(*lines[-1]) and in_japanese and not _CHINESE_RE.search(lines[-1][0]):
            lines[-1] = (lines[-1][0], inner)
        else:
            lines.append((row, row))
    return Reply(text, lines, "ja", "zh-TW") if in_japanese else Reply(text)
