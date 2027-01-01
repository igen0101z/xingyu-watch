"""What time it is where the user is (C-36).

The computer of the Gateway often does not know that: containers run on UTC. The first browser says it, like the language,
and it can be changed on the page 「語言與地區」. Until then it is Taipei, as before there was a choice.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

FIRST = "Asia/Taipei"


def _load(name: str) -> tzinfo | None:
    try:
        return ZoneInfo(name)
    except Exception:  # unknown, or a computer without the list of zones
        return timezone(timedelta(hours=8)) if name == FIRST else None


_name, _zone = FIRST, _load(FIRST)


def known(name: str) -> bool:
    return bool(name) and _load(name) is not None


def use(name: str) -> None:
    """There is one time zone for the whole Gateway."""
    global _name, _zone
    _name = name if known(name) else FIRST
    _zone = _load(_name)


def zone_name() -> str:
    return _name


def zone() -> tzinfo:
    return _zone


def local(at: datetime | float | None = None) -> datetime:
    """Now, or the moment that is given."""
    if at is None:
        return datetime.now(_zone)
    return at.astimezone(_zone) if isinstance(at, datetime) else datetime.fromtimestamp(at, tz=_zone)


def day(at: datetime | float | None = None) -> str:
    return f"{local(at):%Y-%m-%d}"


def last_day(start: datetime, end: datetime) -> date:
    """Of something in a calendar. What ends at midnight does not go on that day any more; whole days are written like that too."""
    return (end - timedelta(microseconds=1)).date() if end.date() > start.date() else start.date()


def place(at: datetime | float | None = None) -> str:
    """For a model: 台北時間 UTC+8, New York 時間 UTC-5."""
    minutes = round((local(at).utcoffset() or timedelta()).total_seconds() / 60)
    hours, rest = divmod(abs(minutes), 60)
    city = "台北" if _name == FIRST else _name.rpartition("/")[2].replace("_", " ") + " "
    return f"{city}時間 UTC{'-' if minutes < 0 else '+'}{hours}{f':{rest:02d}' if rest else ''}"
