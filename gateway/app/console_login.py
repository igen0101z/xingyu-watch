"""Signing in to the console with a password of one's own (C-27).

The access key stays what it was: programs and older watches use it, and it always opens the console, also when the
password is forgotten. It is long and random. A password is short and chosen by a person, so it is never stored as it
is, simple ones are refused, and whoever guesses has to wait longer and longer."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
import unicodedata

from .lang import tr

SESSION_PREFIX = "wbs_"
TICKET_SEC, MOST_TICKETS = 30, 100
FREE_TRIES, FIRST_WAIT, LONGEST_WAIT = 5, 30, 900
WINDOWS = ((60, 20), (3600, 200))  # seconds, and how many wrong tries one neighbour on the network may make in them
_N, _R, _P = 2**14, 8, 1
_COMMON = ("password", "passw0rd", "qwertyui", "qwerty123", "asdfghjk", "iloveyou", "watchbot", "xingyu", "abc12345", "admin123")


def tidy(password: str) -> str:
    """The same password from every keyboard: some phones write wide letters, or a space at the end."""
    return unicodedata.normalize("NFKC", password or "").strip()


def too_simple(password: str) -> str:
    """Why this password cannot be used, or ""."""
    if len(password) < 8:
        return tr("密碼至少需要 8 個字元")
    if len(password) > 200:
        return tr("密碼過長")
    if password.isdigit() and len(password) < 12:
        return tr("僅使用數字時，至少需要 12 位數")
    if len(set(password)) < 4 or password.lower().rstrip("0123456789!.") in _COMMON or password.lower() in _COMMON:
        return tr("密碼強度不足，請使用其他密碼")
    return ""


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8", "surrogateescape"), salt=salt, n=_N, r=_R, p=_P, dklen=32)


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    return "$".join(("scrypt", base64.b64encode(salt).decode(), base64.b64encode(_scrypt(password, salt)).decode()))


def password_matches(password: str, stored: str) -> bool:
    try:
        kind, salt, digest = stored.split("$")
        return kind == "scrypt" and hmac.compare_digest(_scrypt(password, base64.b64decode(salt)), base64.b64decode(digest))
    except ValueError:
        return False


def session_value(key: str, password_hash: str, since: str = "") -> str:
    """What the browser keeps instead of the key. Another key or another password makes all of them worthless.

    `since` is new with every such change. Without it, going back to an earlier key or removing the password would let
    in everybody again who had been signed out."""
    about = f"console:{password_hash}" + (f":{since}" if since else "")
    return SESSION_PREFIX + hmac.new(key.encode("utf-8"), about.encode(), hashlib.sha256).hexdigest()


class Tickets:
    """A page that is signed in gets one just before it connects, see `cookie_is_enough`. It stands in the address, and addresses
    are written down, so it is good for one connection only. Kept in memory, and tied to what the browser had as a cookie:
    after another key or password nobody gets in with it."""

    def __init__(self) -> None:
        self._given: dict[bytes, tuple[float, bytes]] = {}  # until when, and for which cookie

    def give(self, cookie: str) -> str:
        now = time.monotonic()
        self._given = {t: x for t, x in self._given.items() if x[0] > now}
        while len(self._given) >= MOST_TICKETS:
            del self._given[next(iter(self._given))]  # the oldest
        ticket = secrets.token_urlsafe(24)
        self._given[ticket.encode()] = (now + TICKET_SEC, cookie.encode("utf-8", "replace"))
        return ticket

    def take(self, ticket: str, cookie: str) -> bool:
        brought, mine = ticket.encode("utf-8", "replace"), cookie.encode("utf-8", "replace")
        found = [t for t in self._given if hmac.compare_digest(t, brought)]
        if not found:
            return False
        until, owner = self._given.pop(found[0])
        return until > time.monotonic() and hmac.compare_digest(owner, mine)


class LoginGuard:
    """Makes guessing slow. Counts in memory only: a restart forgets, and nobody is locked out for good.

    `peer` is who is really connected, for example a reverse proxy. `claims` is the address that one passes on. It
    separates the visitors behind a proxy, but anybody can write anything there, so the peer has a limit of its own.
    A stranger can use that up and keep the owner from signing in with the password. The access key is not guessed,
    it is long and random, so it gets in all the same: see `/api/auth/login`."""

    def __init__(self) -> None:
        self._tries: dict[tuple[str, str], tuple[int, float, float]] = {}  # how often in a row, not before, last time
        self._wrong: dict[str, list[float]] = {}

    def wait(self, peer: str, claims: str = "") -> int:
        """Seconds until the next try is looked at; 0 when that is now."""
        now = time.monotonic()
        until = self._tries.get((peer, claims), (0, 0.0, 0.0))[1]
        recent = self._wrong.get(peer, [])
        for seconds, most in WINDOWS:
            inside = [t for t in recent if t > now - seconds]
            if len(inside) >= most:
                until = max(until, inside[-most] + seconds)
        return max(0, int(until - now + 0.999))

    def wrong(self, peer: str, claims: str = "") -> None:
        now = time.monotonic()
        longest = WINDOWS[-1][0]
        self._wrong = {p: kept for p, times in self._wrong.items() if (kept := [t for t in times if t > now - longest])}
        self._wrong.setdefault(peer, []).append(now)
        self._tries = {who: x for who, x in self._tries.items() if x[2] > now - longest}
        count = self._tries.get((peer, claims), (0, 0.0, 0.0))[0] + 1
        pause = min(FIRST_WAIT * 2 ** (count - FREE_TRIES), LONGEST_WAIT) if count >= FREE_TRIES else 0
        self._tries[(peer, claims)] = (count, now + pause, now)

    def right(self, peer: str, claims: str = "") -> None:
        self._tries.pop((peer, claims), None)
        if self._wrong.get(peer):
            self._wrong[peer].pop()  # every try is counted before it is looked at, see `/api/auth/login`
