"""Models that take no tools.

Searching and external tools are offered to every model, and some services answer that theirs cannot use any. Then the
question is asked again without them, and without the words about them: a model that was told it can look things up, and
cannot, makes them up.
"""
from __future__ import annotations

import re
import time
from collections.abc import Iterable

from ..lang import tr
from .base import EngineCallbacks

ASK_AGAIN_AFTER_SEC = 600.0  # the service can have been set up for tools since then, and one request for nothing costs little
KEPT = 64
ONE_OF_THEM = "one of them"  # in place of the search: only told, and all of them are offered again with the next question

_TOOLS = r"(?:\btools?\b(?!['\"`\]]?\s*[.,\[]\s*\d)|\bfunctions\b|\bfunction[- _]call(?:s|ing)?\b|(?:工具|函[数數式])(?:[调調]用|呼叫))"  # `tools.0` is only about one of them
_NOT = r"(?:not (?:support|enabled|allowed|available|permitted)|n['’]t support|unsupported|unrecogni[sz]ed|unknown|disabled|不支[持援])"
_TAKES_NO_TOOLS = re.compile(
    rf"{_NOT}[^.。{{}}]{{0,60}}{_TOOLS}|{_TOOLS}[^.。{{}}]{{0,60}}{_NOT}"
    r"|--enable-auto-tool-choice|\btool\w* param requires --jinja|no endpoints found that support [^.]{0,40}tool"  # vLLM, llama.cpp, OpenRouter
)
_ONE_TOOL = re.compile(  # its name, its parameters or its schema. `mcp__…` and `web_search` are names, the words of a sentence have no `_`
    r"""\btools?(?:['’]s?)?[ _](?:names?|(?:\w+ )?schemas?)\b|\bschemas?\b[^.。{}]{0,40}\btools?\b|\btool(?:['’]s)?[ _](?:parameters?|arguments?)\b"""
    r"""|\btool(?: ?:| \\*['"`\[]+\w| \w*_\w)|\w_\w+\\*['"`\]]* tool\b"""
    r"""|\btools?\b[^{}]{0,40}\bmcp__|\btools\.\w+\["""  # several names; `tools.function_declarations[0]` of Gemini
)


def takes_no_tools(error_text: str, model: str) -> bool:
    """Whether the service says so. An error can name tools for other reasons: the conversation is too long, one of them has
    a name it does not like or is described wrongly, or they do not go together with thinking. They are left out then as
    well, but only this once."""
    low = _plain(error_text, model)
    return _TAKES_NO_TOOLS.search(low) is not None and not _ONE_TOOL.search(low)


def about_one_tool(error_text: str, model: str) -> bool:
    """Whether it names one of them. The others are left out with it, and without a word nobody would know why nothing is looked up."""
    low = _plain(error_text, model)
    return _ONE_TOOL.search(low) is not None or re.search(r"\b(?:mcp__\w|web_search\b|tools\W{1,3}\d)", low) is not None


def takes_no_search(error_text: str, model: str, called: str) -> bool:
    """The same about the one that the service searches with. What is wrong with that one stays wrong: it is never described differently."""
    return re.search(rf"{_NOT}[^.。{{}}]{{0,60}}{called}|{called}[^.。{{}}]{{0,60}}{_NOT}", _plain(error_text, model)) is not None


def _plain(error_text: str, model: str) -> str:
    low = re.sub(r"\\+u([0-9a-f]{4})", lambda m: chr(int(m[1], 16)), error_text.lower())  # it is JSON, and often has Chinese as `\u4e0d`
    name = model.lower()
    for called in (name, name.rpartition("/")[2].partition(":")[0]):  # some are called `…-thinking` or `…-tool-use`
        low = low.replace(called, "")
    return "" if any(word in low for word in ("thinking", "reasoning", "思考")) else low


class RefusedTools:
    """Which tools were refused for which model in the settings, so that they are not offered again with every question.

    Only in memory. Other tools, or another model, are tried at once. So is everything of a model that was saved or tested.
    With another key the same address can take them, so each one in the settings counts for itself."""

    def __init__(self) -> None:
        self._known: dict[tuple, tuple[float, bool]] = {}  # when it was, and whether the user has been told. The oldest comes first

    @staticmethod
    def about(model_id: str, address: str, model: str, search: str, tools: Iterable[str]) -> tuple:
        return model_id, address, model, search, frozenset(tools)

    def __contains__(self, what: tuple) -> bool:
        return what in self._known and time.monotonic() - self._known[what][0] < ASK_AGAIN_AFTER_SEC

    def add(self, what: tuple) -> None:
        _, told = self._known.pop(what, (0.0, False))
        self._known[what] = (time.monotonic(), told)
        while len(self._known) > KEPT:
            del self._known[next(iter(self._known))]

    def forget(self, model_id: str | None = None) -> None:
        for what in [w for w in self._known if model_id in (None, w[0])]:
            del self._known[what]

    async def confirm(self, refused: list[tuple], callbacks: EngineCallbacks) -> None:
        """The service has begun to answer without them, so the tools were the reason. Before that nobody can know."""
        for what in refused:
            self.add(what)
        while refused:
            await self.tell(refused.pop(0), callbacks)

    async def tell(self, what: tuple, callbacks: EngineCallbacks) -> None:
        """Once, and not before there is somebody who can read it."""
        if what not in self._known or self._known[what][1] or callbacks.on_notice is None:
            return
        *_, search, tools = what
        if search == "x_search":  # the web is still searched
            return
        if not tools and search in ("native", ONE_OF_THEM):  # only its own search
            said = tr("目前的模型服務無法搜尋網路")
        elif search == ONE_OF_THEM:
            said = tr("模型服務不接受其中一個工具，無法搜尋網路或使用外部工具")
        else:
            said = tr("目前的模型不支援工具，無法搜尋網路或使用外部工具")
        if await callbacks.on_notice(said) and what in self._known:
            self._known[what] = (self._known[what][0], True)
