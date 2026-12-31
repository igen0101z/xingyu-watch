"""What a model is told about the language of its answers (C-33).

A persona says who somebody is. Her name, the language, how long an answer is and the emotion tags are said here, so that
nobody has to write them (C-37). A persona from before that says them itself, and then they are not said twice.

Every language but Chinese has rules at the end of the system prompt, where they count most, and reminders at the places
where models slide back: after a change in the middle of a conversation, and after search results and tools, which answer in
Chinese or English.

The words for Japanese are older than this file and were tried on many models. Change them only after trying them again.
"""
from __future__ import annotations

import re

from .languages import Speech

EMOTIONS = "[neutral]/[happy]/[shy]/[excited]/[thinking]/[surprised]"
JA_PERSONA_HEADER = "【重要：目前為日本語語音模式（請覆蓋前面的語言要求）】"
EN_PERSONA_HEADER = "【重要：目前為英語語音模式（請覆蓋前面的語言要求）】"
TWO_TRACKS_HEADER = "【雙語同步字幕格式（務必嚴格遵守）】"
# Hints about tools and searching go in front of the first of these. What comes last counts most.
MARKERS = ("【重要：目前為日本語語音模式", "【重要：目前為英語語音模式", "【雙語同步字幕格式", "【目前即時時間】")

DEFAULT_JA_EXAMPLE = (
    "[happy] お帰りなさい、ご主人様。||歡迎回來，主人。\n"
    "今日もゆっくりお話ししましょうね。||今天也一起輕鬆聊聊天吧。"
)
_EXAMPLES = {
    ("ja", "en"): "[happy] お帰りなさい、ご主人様。||Welcome back, Master.\n今日もゆっくりお話ししましょうね。||Let’s have another nice chat today.",
    ("zh", "en"): "[happy] 主人，歡迎回來！||Welcome back, Master!\n今天也一起輕鬆聊聊天吧。||Let’s have another nice chat today.",
    ("en", "zh"): "[happy] Welcome back, Master!||歡迎回來，主人！\nLet’s have another nice chat today.||今天也一起輕鬆聊聊天吧。",
}
_PURE = {"zh": "台灣繁體中文", "ja": "純日語", "en": "純英語"}  # as one side of a line
_SHORT = {"zh": "繁中", "ja": "日文", "en": "英文"}
_CALLED = {"zh": "中文", "ja": "日語", "en": "英語"}


def pattern(speech: Speech) -> str:
    """What a line looks like: 純日語||台灣繁體中文"""
    return f"{_PURE[speech.say]}||{'英文' if speech.reads == 'en' else _PURE[speech.reads]}"


# ---------------- What nobody has to write into a persona ----------------

_NAMED_RE = re.compile(r"你是[「“\"]([^」”\"\n]{1,24})[」”\"]")
_ROLE = (re.compile(r"第四面牆|語言模型|技術詞彙"), "請完全融入角色自然互動，不要主動提「大型語言模型」「AI」「API」「伺服器」、模型或公司的名稱等打破第四面牆的技術詞彙。")
# What is looked for in the persona, and what is said when it is not there
_CHINESE = (
    (re.compile(r"[繁簡正]體|(?:使用|用|說|講|以).{0,6}(?:中文|國語)"), "請全程嚴格使用台灣繁體中文（正體字）與台灣日常口語詞彙（例如「影片、訊息、軟體、計程車」），絕對不可輸出任何簡體字，也不要出現兒化音或括號動作描寫。"),
    (re.compile(r"[0-9一二兩三四五]\s*[到至～~–-]\s*[0-9二兩三四五]\s*句|長篇大論|Markdown"), "每次回覆嚴格控制在 1 到 3 句話（適合手錶語音播放與小螢幕字幕），不要使用條列式或 Markdown 符號。"),
)
_TAGS = (re.compile(r"情緒標籤|\[(?:neutral|happy|shy|excited|thinking|surprised)\]"), "每次回覆開頭請附帶一個情緒標籤，從 [neutral]、[happy]、[shy]、[excited]、[thinking]、[surprised] 中挑選最貼合當下語氣的一個，後面直接接台詞。")


def name_line(speech: Speech, persona: str, name: str, called: str = "") -> str:
    """In front of a persona that does not say her name, or says another one."""
    who = called or name
    if who in persona or (speech.say != "zh" and name in persona):  # the rules for other languages say how it is pronounced
        return ""
    before = name if name in persona else next(iter(_NAMED_RE.findall(persona)), "")
    return f"你的名字是「{who}」，下面提到的「{before}」也是你。" if before else f"你的名字是「{who}」。"


def name_in_subtitles(speech: Speech, persona: str, name: str, called: dict[str, str]) -> str:
    """She says 「チェンウェン」, and the subtitles below are Chinese: nothing else tells the model that she is 千問 there."""
    shown = called.get(speech.reads) or ("" if speech.reads == "en" and _NOT_LATIN_RE.search(name) else name)
    if not speech.translated or not shown or shown in persona or shown == (called.get(speech.say) or name):
        return ""
    return f"{'英文' if speech.reads == 'en' else '中文'}字幕裡，你的名字寫成「{shown}」。"


_NOT_LATIN_RE = re.compile("[\u3040-\u30ff\u3400-\u9fff]")
# Not 主人公, 女主人, or a Master’s degree
_MASTER = r"(?:(?<![女男])主人(?![公翁])|\bMaster\b(?!['’]s\s+(?:degree|thesis|program)|\s+of\s+(?:\w+\s+){0,2}(?:Arts|Sciences?|Administration|Laws?|Ceremonies)))"
_MASTER_RE = re.compile(_MASTER)
# 「你是這間咖啡廳的主人」, a Tea Master, a Master Chef: not the user
_OWNER = r"是(?:(?!使用者|用[戶户]|[對对]方|[我你妳您])[^。，,；;\n]){1,14}的主人(?=[。，,；;！!\n]|$)"
_SOMEBODY_ELSE_RE = re.compile(rf"(?<=[你妳]){_OWNER}|\b(?:[Aa]n?|[Tt]he)\s+(?:(?:(?!Young|Old|Great|Good|Dear|Little)[A-Z]\w*\s+){{1,3}}Master\b|Master\s+(?=[A-Z]))")
_SHE_OWNS_RE = re.compile(rf"(?<=[她他]){_OWNER}")
_YOU_ARE_HER_RE = re.compile(r"[你妳]是|[你妳]的名字|\b[Yy]ou(?:\s+are|['’]re|r)\b")  # otherwise "you" is the user
_USER = "使用者|用[戶户]|[對对]方|我"
_CALL = "叫|[稱称]呼|[稱称]|喊"
_AS = "[為为作做成是]"
_CALLING = rf"(?:使用|用|{_CALL})(?:{_USER}|[他她你您])?{_AS}?\s*"
# 「不要叫我主人」, “Never call the user Master”
_REFUSED_RE = re.compile(
    rf"(?:不要|不准|不可以?|不能|不[會会]|不想|不得|不用|不必|不需要|不[願愿]意?|不肯|(?<!不得)不|(?<!特)[別别]|勿|禁止|避免|拒[絕绝]|[從从]不)(?:再)?"
    rf"(?:(?:把(?:{_USER}|[他她你您]))?{_CALLING}[「『“\"]?{_MASTER}|把(?:{_USER}|[他她你您])(?:[當当看][作做成]?|[視视][為为作])[「『“\"]?{_MASTER})[」』”\"]?"
    rf"|而(?:不是|非)[「『“\"]?{_MASTER}[」』”\"]?"
    rf"|(?:\b(?i:never|not|cannot|without|avoids?|refus\w+|declin\w+)\b|n['’]t\b)[^.,;\n]{{0,30}}\b(?i:call|address|say|use|refer|using)\w*\b[^.,;\n]{{0,24}}{_MASTER}"
)
_CALLED_THAT_RE = re.compile(rf"(?:{_CALL}|[「『“\"])[^」』”\"。\n]{{0,6}}{_MASTER}|\b(?i:calls?|address\w*)\s[^.,;\n]{{0,24}}{_MASTER}")
# 「稱呼使用者為「阿明」」, “calls the user Alex”. Not what she only says now and then, and not what others call her
_CLAUSE = r"(?:^|(?<=[。；;：:\n])|(?<=[^時时候][，,]))(?:(?!(?<!平)[時时]|偶[爾尔]|有[時时]|才|也|[還还])[^。；;：:，,\n])*?"
_NOW = r"(?:^|(?<=[。；;：:，,\n]))[^\S\n]*(?:[請请就都要得只妳你她他]|直接|平[常時时]|通常|一律|[總总]是|永[遠远]|可以|[會会])*"
_NAMED = rf"(?:{_AS}\s*[「『“\"]?|\s*[「『“\"])(?=[^\s」』”\"])(?![^。；;，,\n]*{_MASTER})"
# 「叫我起床」, 「叫使用者多喝水」, 「叫我一聲」: not a name
_TO_DO = (
    r"[時时很都總总會会才最起吃喝睡醒早晚多不別别去來来回出做寫写讀读看聽听打玩休運运加注記记快慢趕赶準准也就該该要停站坐走跑洗穿換换帶带買买開开關关放笑認认專专冷工補补保照陪幫帮再過过到把用在自集努繼继按離离振收完練练唸念想說说講讲閉闭動动活]"
    r"|少(?![爺爷主])|先(?!生)|一[聲声下起]|的(?![全本]?名|[暱昵綽绰])|安[靜静心全]|[學学][習习]|好好|乖乖"
)
_ENGLISH = r"(?:^|(?<=[.;\n]))(?:(?!\b(?i:when|sometimes|occasionally|if|while|everyone|everybody|people|friends|others|never|not|without|avoids?)\b|n['’]t\b)[^.;\n])*?\b"
_NO_NAME = r"when\w*|out|if|every|each|by|to|for|at|in|on|and|or|before|after|once|often|daily|again|back|while|up|over|any\w*|now|later|twice|today|tonight|tomorrow|about|with|from|names|a|an|the|as|\w+ly"
_CALLED_OTHERWISE_RE = re.compile(
    rf"{_CLAUSE}(?<![都家人們们])(?:{_CALL})(?:{_USER}|您){_NAMED}"
    rf"|{_CLAUSE}[用以][「『“\"](?![^」』”\"\n]*{_MASTER})[^」』”\"\n]+[」』”\"][來来去]?(?:{_CALL})(?:{_USER}|您)"
    rf"|{_NOW}[叫喊](?:{_USER}|您)(?!{_TO_DO})(?![^。；;，,\n]*{_MASTER})[^\s。；;，,！!\n「『“\"]{{1,6}}(?=[。；;，,！!\n]|$)"
    rf"|(?:{_USER})[^。；;\n]{{0,24}}[，,][並并]?(?:{_CALL})[他她其]?{_NAMED}"
    rf"|{_ENGLISH}(?:(?i:calls?|address(?:es)?)\s+(?:the user|them|me)\s+(?:as\s+)?|(?i:refers?)\s+to\s+(?:the user|them|me)\s+as\s+)"
    rf"(?:(?=[“\"‘'][^\s]|[A-Z])|by\s+(?:\w+\s+){{0,3}}(?:nick)?name\b|(?!(?:{_NO_NAME})\b)[a-z][\w-]*(?=[.,;!\n]|$|\s+and\b))(?![^.,;\n]*{_MASTER})"
)
_CALLS_YOU_RE = re.compile(rf"{_NOW}(?:{_CALL})[你妳]{_NAMED}|{_ENGLISH}(?i:calls?|address(?:es)?)\s+you\s+(?:as\s+)?(?=[“\"‘'][^\s]|[A-Z])(?![^.,;\n]*{_MASTER})")


def _calls_otherwise(persona: str) -> bool:
    return bool(_CALLED_OTHERWISE_RE.search(persona) or (not _YOU_ARE_HER_RE.search(persona) and _CALLS_YOU_RE.search(persona)))


def says_master(persona: str, style: str = "") -> str:
    """How she calls the user, when it is one of these two. `style`: how she speaks, where a 「主人」 always counts
    unless the persona does not want it."""
    persona = _SOMEBODY_ELSE_RE.sub("", persona)
    if not re.search("[你妳]", persona):  # 「他是城堡的主人，你是他的女僕」 is about the user
        persona = _SHE_OWNS_RE.sub("", persona)
    left, refused = _REFUSED_RE.subn("", f"{persona}\n{style}")
    # 「陪在主人身邊。不要叫我主人」, 「咖啡廳的主人，稱呼使用者為「阿明」」: the word alone does not say what she calls the user
    otherwise = refused or _calls_otherwise(persona)
    found = _CALLED_THAT_RE.search(left) or (None if refused else _MASTER_RE.search(style)) if otherwise else _MASTER_RE.search(left)
    return "" if not found else "主人" if "主人" in found.group() else "Master"


def says_how_to_call(persona: str) -> bool:
    return bool(_REFUSED_RE.search(persona)) or _calls_otherwise(persona)


def calls_master(text: str) -> bool:
    """「主人辛苦了」 as what she says, or that she is to say it. Not a text that is only about the user."""
    return bool(_CALLED_THAT_RE.search(text))


_WITH_MASTER = re.compile(
    rf"(?:示範[：:]\s*(?=(?:「[^」]*」)*「[^」]*{_MASTER})(?:「[^」]*」)+|Example:\s*“[^”]*{_MASTER}[^”]*”|(?:例如[：:]|[Ff]or example:).*{_MASTER}.*)"
)


def without_calling(text: str) -> str:
    """Texts of ours for a character whose persona was changed and does not call the user 「主人」 any more.

    Samples and parts that say to call the user 「主人」 go. Elsewhere the word only says who is meant."""
    rows = []
    for row in _WITH_MASTER.sub("", text).splitlines():
        kept = ""
        for part in re.findall(r"[^，。,.]*[，。,.]|[^，。,.]+$", row):
            if not re.search(rf"[「“][^」”]*{_MASTER}[^「“]*[」”]", part):
                kept += part
            elif part[-1] in "。." and kept.rstrip()[-1:] in ("，", ","):
                kept = kept.rstrip()[:-1] + part[-1]
        rows.append(re.sub(r"\b([Hh])er Master\b", lambda m: "The user" if m.group(1) == "H" else "the user", kept).replace("主人", "使用者").strip())
    return "\n".join(row for row in rows if row)


def common_rules(speech: Speech, persona: str, master: str, for_live_audio: bool = False) -> str:
    """After a persona. The other languages have rules of their own at the end. `master`: see `says_master`"""
    rules = [_ROLE]
    if speech.say == "zh":
        rules += _CHINESE
        if not speech.translated and not for_live_audio:
            rules.append(_TAGS)
    if _TAGS[0].search(persona):
        rules = []  # from before C-37, when all of this had to be written there
    lines = [rule for said, rule in rules if not said.search(persona)]
    if not master:
        lines.append("其他說明裡的「主人」指的是使用者，不要這樣稱呼對方。")
    elif speech.say == "zh" and "主人" not in persona:
        lines.append("人設裡的「Master」說成「主人」。")
    return "\n".join(lines)


_INSTEAD = (("、ご主人様", ""), ("主人，歡迎回來", "歡迎回來"), ("歡迎回來，主人", "歡迎回來"), (", Master", ""), ("主人", "使用者"))


def without_master(text: str) -> str:
    """The rules for a character whose persona has nobody she calls 主人."""
    for word, instead in _INSTEAD:
        text = text.replace(word, instead)
    return text


def is_whole(style: str) -> bool:
    """Everything about speaking Japanese was written there before C-37, not only what is special about her."""
    return bool(_WHOLE_JA_RE.search(style))


def default_ja_persona_body(name: str, ja_name_kana: str = "") -> str:
    kana = (ja_name_kana or "").strip()
    script = "片假名" if re.fullmatch(r"[ァ-ヿ・ー\s]+", kana) else ""
    return (
        "無論主人用中文或日文跟你說話，你都必須「完全使用自然的日本語」回覆。\n"
        f"保持「{name}」原本的性格與語氣，稱呼使用者為「ご主人様」。\n"
        f"{f'提到自己名字「{name}」時，請一律寫成{script}「{kana}」。' + chr(10) if kana else ''}"
        "絕對不要在日文回覆裡夾雜中文簡繁體字或括號動作描寫；簡短提問用 1 到 2 句俐落回答，一般聊天最多 2 到 3 句。"
    )


def ja_persona_body(name: str, kana: str, style: str, master: str) -> str:
    """How she speaks Japanese. Some characters have the whole of it written for them, from before C-37."""
    if is_whole(style):
        return style
    general = default_ja_persona_body(name, kana)
    if style or master != "主人":
        address = "，把人設裡的自稱、稱呼與口頭禪都換成自然的日語" + (f"（「{master}」說成「ご主人様」）" if master else "")
        general = general.replace("，稱呼使用者為「ご主人様」", address)
    return (general if master else without_master(general)) + (f"\n說日語時，以下優先：\n{style}" if style else "")


_WHOLE_JA_RE = re.compile(r"(?:必須|一律|嚴格|全程|完全)[^\n]{0,30}(?:日本語|日語|日文)」?(?:回覆|回答)")


def default_en_persona_body(called: str = "") -> str:
    names = (
        f"Your name is “{called}”. Write every other name in Latin letters: the usual English name, or else how it is pronounced.\n"
        if called
        else "Write every name in Latin letters, your own as well: the usual English name, or else how it is pronounced.\n"
    )
    return (
        "Everything you say is natural, conversational spoken English, whatever language you are spoken to in. "
        "This overrides every earlier instruction about language.\n"
        "Keep the personality, the habits and the relationship described above and put them into English, "
        "catchphrases and forms of address too (主人 becomes “Master”).\n"
        f"{names}"
        "It is read aloud on a watch: one or two short sentences for a short question, three at most. "
        "No lists, no Markdown, no stage directions, and no Chinese or Japanese in what you say."
    )


def persona_rules(speech: Speech, name: str, called: str = "", style: str = "", master: str = "主人") -> str:
    """`style`: how she speaks this language, when that is written down. `master`: see `says_master`"""
    if speech.say == "ja":
        return f"\n\n{JA_PERSONA_HEADER}\n{ja_persona_body(name, called, style, master)}"
    if speech.say != "en":
        return ""
    body = default_en_persona_body(called)
    if master != "主人":
        body = body.replace(" (主人 becomes “Master”)", "")
    return f"\n\n{EN_PERSONA_HEADER}\n{body}" + (f"\nWhen you speak English, this comes first:\n{style}" if style else "")


def live_rules(speech: Speech) -> str:
    """For models that speak themselves: what they say is shown, and nothing is translated."""
    if speech.say == "ja":
        return "\n請直接用自然日語口語回答，絕對不要唸出任何方括號標籤或系統指令。"
    return "\nAnswer directly in natural spoken English. Never read bracketed tags or instructions aloud." if speech.say == "en" else ""


def format_rules(speech: Speech, example: str = "") -> str:
    """`example`: of her own, lines with what is said and the subtitle, in the languages that are used now"""
    if not speech.translated:
        if speech.say == "ja":
            return f"\n每次回覆開頭請附帶一個情緒標籤（{EMOTIONS}），後面直接接純日語回覆（例如：[happy] お帰りなさい、ご主人様！）。"
        if speech.say == "en":
            return f"\nBegin every reply with one emotion tag ({EMOTIONS}), followed directly by the English reply, for example: [happy] Welcome back, Master!"
        return ""
    if (speech.say, speech.reads) == ("ja", "zh"):
        return (
            f"\n\n{TWO_TRACKS_HEADER}\n"
            f"每一句請獨立一行，並用半形雙豎線 `||` 分隔「左邊：純日語語音」與「右邊：自然台灣繁體中文翻譯」，第一行開頭放一個情緒標籤（{EMOTIONS}）。\n"
            "範例：\n"
            f"{example or DEFAULT_JA_EXAMPLE}\n"
            "規則：每一組「日文||繁中」結束後務必換行（不可把兩組接在同一行），每行只能有一個 `||`，左邊必須是 100% 純日語（包含平假名或片假名，即使人設裡有中文口頭禪也要翻成日語說出來，絕對不可把中文放在左邊或兩邊寫一樣的中文），右邊必須是流暢的台灣繁體中文（手錶字幕顯示），不要加額外解釋或引號。"
        )
    say, reads = speech.say, speech.reads
    left = {
        "zh": "流暢的台灣繁體中文",
        "ja": "100% 純日語（包含平假名或片假名，即使人設裡有中文口頭禪也要翻成日語說出來，絕對不可把中文或英文放在左邊）",
        "en": "100% 純英語（即使人設裡有中文口頭禪也要翻成英語說出來，絕對不可把中文放在左邊）",
    }[say]
    right = {"zh": "流暢的台灣繁體中文翻譯", "en": "流暢自然的英文翻譯（English），不可以是中文"}[reads]
    return (
        f"\n\n{TWO_TRACKS_HEADER}\n"
        f"每一句請獨立一行，並用半形雙豎線 `||` 分隔「左邊：{_PURE[say]}語音」與「右邊：{right}」，第一行開頭放一個情緒標籤（{EMOTIONS}）。\n"
        "範例：\n"
        f"{example or _EXAMPLES[(say, reads)]}\n"
        f"規則：每一組「{_SHORT[say]}||{_SHORT[reads]}」結束後務必換行（不可把兩組接在同一行），每行只能有一個 `||`，"
        f"左邊必須是{left}，右邊必須是{right}（手錶字幕顯示），兩邊不可寫一樣的內容，不要加額外解釋或引號。"
    )


# ---------------- Hints about searching and tools ----------------


def before_the_rules(text: str, hint: str) -> str:
    """A system prompt with a hint in front of the rules for the language."""
    for marker in MARKERS:
        if marker in text:
            at = text.index(marker)
            return f"{text[:at].rstrip()}\n\n{hint}\n\n{text[at:]}"
    return f"{text.rstrip()}\n\n{hint}".strip()


_ABOUT_JAPANESE_RE = re.compile(r"（(?:若目前為日本語模式|日語模式)[^（）]*）")


def fitting(hint: str, speech: Speech) -> str:
    """The hints name the languages they were written for. With others they say the pattern of those."""
    if speech.say != "en" and speech.reads != "en":
        return hint
    form = f"每行嚴格照 `{pattern(speech)}` 輸出" if speech.translated else "不要附翻譯"
    mode = f"目前為{_CALLED[speech.say]}模式，務必把查到的事實自然翻成{_PURE[speech.say]}，" if speech.say != "zh" else ""
    return _ABOUT_JAPANESE_RE.sub(f"（{mode}{form}）", hint)


def after_a_tool(result: str, speech: Speech) -> str:
    """Tools and searches answer in Chinese or English, and models then go on in that language."""
    if not speech.translated and speech.say == "zh":
        return result
    if (speech.say, speech.reads) == ("ja", "zh"):
        return (
            f"{result}\n"
            "【語種提醒】目前為日本語雙語模式：請將上述查詢結果完全改寫成自然日本語放在「||」左側、"
            "繁體中文翻譯放在「||」右側（每行格式：日文||繁中）；「||」左側嚴禁出現中文句子！"
        )
    if speech.say == "ja" and not speech.translated:
        return f"{result}\n【語種提醒】目前為日本語語音模式：請將上述查詢結果完全改寫成自然日本語回覆，嚴禁輸出中文！"
    if not speech.translated:
        return f"{result}\n【語種提醒】目前為英語語音模式：請將上述查詢結果完全改寫成自然英語回覆，嚴禁輸出中文！"
    say, reads = _CALLED[speech.say], _CALLED[speech.reads]
    not_on_the_left = f"；「||」左側嚴禁出現{reads}句子！" if speech.reads == "zh" else "。"
    return (
        f"{result}\n"
        f"【語種提醒】目前為雙語字幕模式：請將上述查詢結果完全改寫成自然{say}放在「||」左側、"
        f"{reads}翻譯放在「||」右側（每行格式：{_SHORT[speech.say]}||{_SHORT[speech.reads]}）{not_on_the_left}"
    )


def after_a_change(speech: Speech) -> str:
    """For the end of the newest message, when what the character said last was in another language or form."""
    if speech.translated:
        return f"\n（系統提醒：即使前面的對話是別的語言或格式，這一輪請務必嚴格用「{pattern(speech)}」格式回覆，每句一行）"
    if speech.say == "en":
        return "\n（系統提醒：已切換為英語語音模式，即使前面的對話是別的語言或格式，這一輪請務必全程只用自然英語回覆，不要附翻譯）"
    if speech.say == "ja":
        return "\n（系統提醒：已切換為日本語語音模式，即使前面的對話是別的語言或格式，這一輪請務必全程只用自然日語回覆，不要附翻譯）"
    return "\n（系統提醒：已切換回純台灣繁體中文模式，即使前面曾用別的語言聊過，這一輪請務必全程只用自然台灣繁體中文回覆，絕對不要輸出外語句子或雙語格式）"


# ---------------- Meta Muse, which has a persona of its own and gets no system prompt ----------------

_MUSE_JA_BILINGUAL = (
    "[語音模式：請保持你原本的性格、記憶與稱呼，用自然口語日語簡短回覆（1～3 句），"
    "每句獨立一行並嚴格用「純日語||台灣繁體中文」格式輸出，不要加括號或 Markdown，"
    "例如：おはよう！||早安！]"
)
_MUSE_JA_ONLY = (
    "[語音模式：請保持你原本的性格、記憶與稱呼，全程只用自然口語日語簡短回覆（1～3 句），"
    "不要附中文翻譯或 Markdown]"
)
_MUSE_EXAMPLES = {("ja", "en"): "おはよう！||Good morning!", ("zh", "en"): "早安！||Good morning!", ("en", "zh"): "Good morning!||早安！"}


def for_muse(speech: Speech, before: Speech | None = None) -> str:
    """What goes with a message. `before`: how the last answer was asked for, when there was one."""
    if (speech.say, speech.reads) == ("ja", "zh"):
        return _MUSE_JA_BILINGUAL
    if speech.say == "ja" and not speech.translated:
        return _MUSE_JA_ONLY
    if speech.translated:
        return (
            f"[語音模式：請保持你原本的性格、記憶與稱呼，用自然口語{_CALLED[speech.say]}簡短回覆（1～3 句），"
            f"每句獨立一行並嚴格用「{pattern(speech)}」格式輸出，不要加括號或 Markdown，例如：{_MUSE_EXAMPLES[(speech.say, speech.reads)]}]"
        )
    if speech.say == "en":
        return "[語音模式：請保持你原本的性格、記憶與稱呼，全程只用自然口語英語簡短回覆（1～3 句），不要附中文翻譯或 Markdown]"
    if before is None or (before.say == "zh" and not before.translated):
        return ""
    spoken = _CALLED[before.say] if before.say != "zh" else "英文"
    return (
        "[語音模式：已切回純繁體中文語音，請保持你原本的性格與記憶，改用自然繁體中文回覆，"
        f"不需要{spoken}或 || 格式]"
    )
