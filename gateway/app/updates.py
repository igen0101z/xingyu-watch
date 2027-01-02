"""Whether there is a newer version (C-79). It only says so: nothing is downloaded or installed, and no watch is kept out.

The Gateway asks GitHub once a day which release of the public repository is the latest. The app of the watch is not looked
up there. A watch says its version when it connects, and `WATCH_APP` is the last one in which the app was changed, so a
release with changes to the Gateway alone asks nobody to install the app again."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from . import WATCH_APP, __version__, config
from .lang import tr
from .storage import NotSavedError, atomic_write_json

logger = logging.getLogger("watchbot.gateway")

REPO = "igen0101z/xingyu-watch"
DAY = 24 * 3600
FIRST, AGAIN = 60, 3600  # seconds: after the start, and from one look at whether a day has passed to the next
LARGEST = 1_000_000  # bytes; the description of a release has a few thousand


class UpdatesUnknownError(RuntimeError):
    """GitHub did not say which version is the latest. With the words for whoever pressed the button."""


def address() -> str:
    """Where the latest release is described. `WATCHBOT_UPDATES_URL` is another place that answers in the same way."""
    return os.environ.get("WATCHBOT_UPDATES_URL", "").strip() or f"https://api.github.com/repos/{REPO}/releases/latest"


def parts(version: str) -> tuple[int, ...]:
    """(0, 9, 1, 0) for 0.9.1 and v0.9.1, and nothing for all that is not a version of ours."""
    if not re.fullmatch(r"v?[0-9]{1,6}(\.[0-9]{1,6}){1,3}", version):
        return ()
    numbers = tuple(int(n) for n in version.removeprefix("v").split("."))
    return numbers + (0,) * (4 - len(numbers))


def older(version: str, than: str) -> bool:
    """One that is not known is not called old."""
    return bool(parts(version) and parts(than)) and parts(version) < parts(than)


class Updates:
    def __init__(self, config_mgr: config.ConfigManager, tell: Callable[[], Awaitable[None]]) -> None:
        self._config, self._tell = config_mgr, tell
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._tag, self._checked_at, self._asked_at = self._kept()  # asked later than checked: GitHub answered, but not with a version

    def _kept(self) -> tuple[str, float, float]:
        """From before the restart. Without it GitHub is asked again, and that is all."""
        nothing = "", 0.0, 0.0
        try:
            kept = json.loads((config.DATA_DIR / "updates.json").read_text(encoding="utf-8"))
            tag, *times = kept["latest"], kept["checked_at"], kept["asked_at"]
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return nothing
        # A time that no calendar knows would break the page that shows it
        if not isinstance(tag, str) or not all(type(at) in (int, float) and 0 <= at < 1e11 for at in times) or bool(parts(tag)) != bool(times[0]):
            return nothing
        return tag, *times

    def _keep(self) -> None:
        try:
            atomic_write_json(config.DATA_DIR / "updates.json", {"latest": self._tag, "checked_at": self._checked_at, "asked_at": self._asked_at})
        except NotSavedError as exc:
            logger.warning("What GitHub said about the latest version could not be saved: %s", exc)

    def public(self) -> dict[str, Any]:
        releases = f"https://github.com/{REPO}/releases"
        return {
            "version": __version__,
            "latest": self._tag.removeprefix("v"),  # empty: not known yet
            "newer": older(__version__, self._tag),
            "url": f"{releases}/tag/{self._tag}" if self._tag else "",
            "checked_at": self._checked_at,
            "watch_app": WATCH_APP,
            "watch_app_url": f"{releases}/download/v{WATCH_APP}/xingyu-watch.apk",
        }

    def due(self) -> bool:
        """Also when the last time lies far ahead, because the clock was wrong then."""
        return self._config.settings.update_check_enabled and abs(time.time() - self._asked_at) >= DAY

    async def _ask(self) -> str:
        async with asyncio.timeout(20), httpx.AsyncClient(follow_redirects=True, timeout=10, headers={"User-Agent": "xingyu"}) as client, client.stream("GET", address()) as res:
            res.raise_for_status()
            answer = b""
            async for piece in res.aiter_bytes():
                answer += piece
                if len(answer) > LARGEST:
                    raise ValueError("the answer is too long")
        tag = json.loads(answer)["tag_name"]
        if not isinstance(tag, str) or not parts(tag):
            raise ValueError(f"{str(tag)[:40]!r} is not a version")
        return tag

    async def check(self, by_itself: bool = False) -> None:
        """`by_itself`: nobody pressed the button, so it is only for when a day has passed."""
        before = self._checked_at
        async with self._lock:
            if self._checked_at != before or (by_itself and not self.due()):
                return  # while this one waited for another to end, which has told everybody
            try:
                self._tag = await self._ask()
                self._checked_at = self._asked_at = time.time()
                self._keep()
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:  # GitHub was not reached: again in an hour
                raise UpdatesUnknownError(tr("無法連線到 GitHub")) from exc
            except Exception as exc:  # whatever it says, it is asked only once a day
                self._asked_at = time.time()
                self._keep()
                refused = isinstance(exc, httpx.HTTPStatusError)
                raise UpdatesUnknownError(tr("GitHub 傳回錯誤（{code}）", code=exc.response.status_code) if refused else tr("無法連線到 GitHub")) from exc
        await self._tell()

    def start(self) -> None:
        self._task = asyncio.create_task(self._daily())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _daily(self) -> None:
        await asyncio.sleep(FIRST)
        while True:
            if self.due():
                try:
                    await self.check(by_itself=True)
                except UpdatesUnknownError as exc:  # no network, for example: the console does not speak of it
                    logger.info("Not known whether there is a newer version: %r", exc.__cause__)
            await asyncio.sleep(AGAIN)
