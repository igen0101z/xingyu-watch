from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
import uuid
from collections import Counter
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from weakref import WeakSet

from fastapi import WebSocket

from .config import DATA_DIR
from .lang import tr
from .profiles import annotate_user_message_with_time
from .spoken import Reply, for_pages, from_text
from .storage import StoreUnavailableError, atomic_write_json, backup_corrupt_file, backups_of, in_folder, is_there, load_json_safe, note_that_it_is_gone, remove_for_good, set_aside

logger = logging.getLogger("watchbot.session")

MAX_HISTORY_ITEMS = 120
# What is written next to the files of a conversation: `_next_to` and `backup_corrupt_file`. Everything else there is somebody else's.
A_FILE = r"(?:history|summary|spoken)_[\w-]+\.json"
A_COPY = re.compile(rf"\.{A_FILE}\.\d+\.[0-9a-f]+\.tmp")
A_BACKUP = re.compile(rf"(?:{A_FILE}|{A_COPY.pattern})\.corrupt-[0-9a-f-]+")
PAGES_COME_BACK = 4408  # close code: connect again at once, whoever still may


@dataclass
class ChatMessage:
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    role: str = "user"  # "user" | "assistant" | "system"
    text: str = ""
    emotion: str = "neutral"
    engine: str = "omlx"
    source: str = "watch"  # "watch" | "web"
    profile_id: str = "qianwen"
    timestamp: float = field(default_factory=time.time)
    refused: bool = False  # by the rules of the service, or cut off by them. Stays on the page, but no model gets it again (C-61)


def _from_file(item: Any, profile_id: str) -> ChatMessage | None:
    """A message as it was written, or nothing when it cannot be one. A newer version may have written more than is known here."""
    if not isinstance(item, dict) or not isinstance(item.get("text"), str) or item.get("role") not in ("user", "assistant", "system"):
        return None
    when = item.get("timestamp", 0.0)
    if isinstance(when, bool) or not isinstance(when, (int, float)) or not math.isfinite(when):
        return None
    known = {f.name for f in fields(ChatMessage)} - {"timestamp", "refused"}
    return ChatMessage(**{"profile_id": profile_id, "timestamp": when, "refused": item.get("refused") is True, **{k: v for k, v in item.items() if k in known and isinstance(v, str) and (v or k == "text")}})


def _copies_of(path: Path) -> list[Path]:
    """What was left of this file under other names (`set_aside`, or a power cut while it was written)."""
    return [left for left in in_folder(path.parent, f".{path.name}.*.tmp") if A_COPY.fullmatch(left.name)]


def _whole(path: Path) -> Any:
    """What is in one of the files of a conversation. Nothing when it is missing or when it is not that at all, such as `{}`
    instead of the messages. When it cannot be read at the moment, that is an OSError."""
    try:
        raw = json.loads(path.read_bytes().decode("utf-8")) if is_there(path) else None
    except ValueError:
        return None
    if path.name.lstrip(".").startswith("history_"):
        return raw if isinstance(raw, list) and (not raw or any(_from_file(item, "") for item in raw)) else None
    if path.name.lstrip(".").startswith("summary_"):
        return raw if isinstance(raw, dict) and isinstance(raw.get("summary"), str) else None
    return raw if isinstance(raw, dict) else None


def _readable(raw: list[Any]) -> int:
    """How many messages there are in what `_whole` found."""
    return sum(_from_file(item, "") is not None for item in raw)


def _said_in(raw: list[Any]) -> Counter[tuple[str, str, float]]:
    return Counter((m.role, m.text, m.timestamp) for m in (_from_file(item, "") for item in raw) if m is not None)


class SessionHub:
    """Stores per-character synced conversation history and broadcasts live events to monitors & watches."""

    def __init__(self, initial_profile_id: str = "qianwen", known: Collection[str] | None = None) -> None:
        """`known`: the characters there are. Of any other nothing comes back that was left behind."""
        self._active_profile_id: str = initial_profile_id
        self._histories: dict[str, list[ChatMessage]] = {}
        self._summaries: dict[str, dict[str, Any]] = {}
        self._spoken: dict[str, dict[str, dict[str, Any]]] = {}  # by character and message: what was spoken and what was shown
        self._monitors: set[WebSocket] = set()
        self._watches: set[WebSocket] = set()
        self._watch_meta: dict[WebSocket, dict[str, Any]] = {}
        self._closing: dict[WebSocket, asyncio.Task] = {}
        self._given_up: WeakSet[WebSocket] = WeakSet()
        self._unread: set[Path] = set()  # files that could not be read yet. Nothing is written over them.
        self._in_doubt: set[Path] = set()  # those with a copy that may be the only one, and cannot be read yet either (C-63)
        self.unsaved: set[str] = set()  # whose conversation is only in memory, because the file could not be written
        self.on_unsaved: Callable[[], None] | None = None  # called when that begins, and when it is over
        self._lock = asyncio.Lock()
        self._current_state: str = "idle"
        self._current_emotion: str = "neutral"
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._sort_out_what_was_left(known)
        self._ensure_loaded(initial_profile_id)

    def _sort_out_what_was_left(self, known: Collection[str] | None) -> None:
        """Files that were aside (`set_aside`) when the power went off, or that could not be put back. When there is no other
        copy, or only half of one, it comes back. What belongs to a conversation that was cleared or to a character that was
        deleted does not. While one of the files cannot be read, all of them stay: this may be the only copy."""

        ours = None if known is None else {self._history_path(pid).name for pid in known}
        kinds = ("history", "summary", "spoken")  # the conversation first: the others are nothing without it
        try:
            copies = [left for left in in_folder(DATA_DIR, ".*.tmp") if A_COPY.fullmatch(left.name)]
            notes = [*in_folder(DATA_DIR, "*.gone"), *in_folder(DATA_DIR, "*.going")]
        except OSError as exc:
            logger.warning("Nobody knows what was left of the conversations, so nothing is written to them until that is clear: %s", exc)
            self._in_doubt.update(path for pid in ([self._active_profile_id] if known is None else known) for path in self._files_of(pid))
            return
        for kind in kinds:
            for name in sorted({left.name[1:].rsplit(".", 3)[0] for left in copies if left.name.startswith(f".{kind}_")}):
                if ours is None or name.replace(kind, "history", 1) in ours:
                    self._sort_out(DATA_DIR / name)
                else:
                    for left in copies:
                        if left.name.startswith(f".{name}."):
                            remove_for_good(left)
        for note in notes:
            about = note.with_suffix("")
            if not (A_COPY.fullmatch(about.name) or A_BACKUP.fullmatch(about.name)):
                continue  # somebody else's file can end like that too (C-71)
            try:
                if not is_there(about):
                    note.unlink()
                elif note.suffix == ".gone":  # it could not be removed when it was deleted, such as a backup
                    remove_for_good(about)
            except OSError:
                pass  # the next start looks again

    def _sort_out(self, path: Path) -> bool:
        """Takes what was left of this file, if the file itself is not whole. Whether that is done. If not, it is `_in_doubt`:
        nothing may be written to it, or the copy would no longer be needed with the next start.

        Of a conversation the copy with most in it is used, or the newest of those, and only when there is more in it than in
        the file. What only the others have stays under another name (C-69). All of that comes before the file is replaced:
        after a power cut a whole file means that nobody needs the copies."""
        talk = path.with_name("history_" + path.name.split("_", 1)[1])
        try:
            if path != talk and talk in self._in_doubt and not self._sort_out(talk):
                self._in_doubt.add(path)
                return False
            found = _whole(path)
            copies = sorted(_copies_of(path), key=lambda p: p.stat().st_mtime, reverse=True)
            if found is None or (path == talk and _readable(found) < len(found)):
                whole = {left: raw for left in copies if not is_there(note_that_it_is_gone(left)) and (raw := _whole(left))}
                best = None
                if path != talk:
                    best = next(iter(whole), None) if _whole(talk) else None
                elif whole:
                    best = max(whole, key=lambda left: _readable(whole[left]))
                    if found is not None and _readable(whole[best]) <= _readable(found):
                        best = None
                    used = _said_in(found if best is None else whole[best])
                    for left, raw in whole.items():
                        if left != best and not _said_in(raw) <= used:
                            self._keep(left, path)
                if best is not None:
                    if found is not None:
                        self._keep(path, path)
                    elif is_there(path):
                        self._keep(path, path, "it cannot be used")  # nothing in it can be read here
                    best.replace(path)
                    copies.remove(best)
            for left in copies:
                remove_for_good(left)
        except OSError as exc:
            if path not in self._in_doubt:
                logger.warning("What was left of %s could not be sorted out, so nothing is written to it: %s", path.name, exc)
            self._in_doubt.add(path)
            return False
        self._in_doubt.discard(path)
        return True

    @staticmethod
    def _keep(file: Path, of: Path, why: str = "only a part of it is used") -> None:
        if backup_corrupt_file(file, ValueError(why), of=of) is None:
            raise OSError(f"{file.name} could not be copied")

    def _history_path(self, profile_id: str) -> Path:
        safe = "".join(ch for ch in profile_id if ch.isalnum() or ch in ("_", "-")) or "default"
        return DATA_DIR / f"history_{safe}.json"

    def _summary_path(self, profile_id: str) -> Path:
        safe = "".join(ch for ch in profile_id if ch.isalnum() or ch in ("_", "-")) or "default"
        return DATA_DIR / f"summary_{safe}.json"

    def _ensure_summary_loaded(self, profile_id: str) -> dict[str, Any]:
        if profile_id in self._summaries:
            return self._summaries[profile_id]
        path = self._summary_path(profile_id)
        data: dict[str, Any] = {  # stays when the file is damaged
            "summary": "",
            "summarized_up_to_id": "",
            "summarized_count": 0,
            "updated_at": 0.0,
        }
        if path in self._in_doubt and not self._sort_out(path):
            return data
        try:
            raw = json.loads(path.read_text(encoding="utf-8")) if is_there(path) else None
            if isinstance(raw, dict):
                data["summary"] = str(raw.get("summary") or "").strip()
                data["summarized_up_to_id"] = str(raw.get("summarized_up_to_id") or "").strip()
                data["summarized_count"] = int(raw.get("summarized_count") or 0)
                data["updated_at"] = float(raw.get("updated_at") or 0.0)
        except OSError:
            return data  # it is read again the next time, and nothing is written until then
        except Exception:
            pass
        self._summaries[profile_id] = data
        return data

    def _save_summary(self, profile_id: str) -> None:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            data = self._summaries.get(profile_id)
            path = self._summary_path(profile_id)
            if not data or not (data.get("summary") or "").strip():
                path.unlink(missing_ok=True)
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(path, data)
        except OSError as exc:
            logger.warning("The summary of a conversation could not be saved: %s", exc)

    def _ensure_loaded(self, profile_id: str) -> list[ChatMessage]:
        path = self._history_path(profile_id)
        if profile_id in self._histories and path not in self._unread:
            return self._histories[profile_id]
        msgs: list[ChatMessage] = self._histories.setdefault(profile_id, [])  # said while the file could not be read
        waiting = path in self._unread and bool(msgs)
        raw = self._read(path, list)
        if raw:
            found = [_from_file(item, profile_id) for item in raw[-MAX_HISTORY_ITEMS:]]
            known = [m for m in found if m is not None]
            if len(known) < len(found):  # the next message writes the file anew, without them
                backup_corrupt_file(path, ValueError(f"{len(found) - len(known)} messages cannot be read"))
            msgs[:0] = known
        if waiting and path not in self._unread:
            self._save_history(profile_id)  # nobody knows whether anything more will be said
        return msgs

    def _read(self, path: Path, kind: type) -> Any:
        """Nothing when it is missing, damaged or cannot be read at the moment. In the last case it is `_unread` until it can."""
        if path in self._in_doubt and not self._sort_out(path):
            self._unread.add(path)
            return None
        try:
            raw, _ = load_json_safe(path, kind=kind, **({"wait": ()} if path in self._unread else {}))
        except OSError as exc:
            if path not in self._unread:
                logger.warning("%s cannot be read, so nothing is written to it: %s", path.name, exc)
            self._unread.add(path)
            return None
        self._unread.discard(path)
        return raw

    def _spoken_path(self, profile_id: str) -> Path:
        return self._history_path(profile_id).with_name(self._history_path(profile_id).name.replace("history_", "spoken_", 1))

    def _spoken_of(self, profile_id: str) -> dict[str, dict[str, Any]]:
        """Kept in a file of its own (C-26): the versions before it lose a whole conversation over one unknown field."""
        path = self._spoken_path(profile_id)
        if profile_id not in self._spoken or path in self._unread:
            raw = self._read(path, dict) or {}
            self._spoken[profile_id] = {**{k: v for k, v in raw.items() if isinstance(v, dict)}, **self._spoken.get(profile_id, {})}
        return self._spoken[profile_id]

    def _keep_spoken(self, msg: ChatMessage, spoken: dict[str, Any]) -> None:
        kept = {m.id for m in self._ensure_loaded(msg.profile_id)}
        self._spoken_of(msg.profile_id)[msg.id] = spoken
        if self._unread & {self._history_path(msg.profile_id), self._spoken_path(msg.profile_id)}:
            return
        self._spoken[msg.profile_id] = {k: v for k, v in self._spoken[msg.profile_id].items() if k in kept}
        try:
            atomic_write_json(self._spoken_path(msg.profile_id), self._spoken[msg.profile_id])
        except OSError:
            pass  # the text has it as well, only less exactly

    def for_pages(self, msg: ChatMessage) -> dict[str, Any]:
        """A message together with how to show it: `lines` when something else was spoken than what is shown."""
        spoken = self._spoken_of(msg.profile_id).get(msg.id) if msg.role == "assistant" else {}
        return {**asdict(msg), **(for_pages(from_text(msg.text)) if spoken is None else spoken)}

    def _save_history(self, profile_id: str) -> None:
        """The conversation goes on when it cannot be saved, but the console says so. The next message saves all of it."""
        self._ensure_loaded(profile_id)
        if self._history_path(profile_id) in self._unread:
            self._is_saved(profile_id, False)
            return
        try:
            atomic_write_json(self._history_path(profile_id), [asdict(m) for m in self._histories.get(profile_id, [])[-MAX_HISTORY_ITEMS:]])
            self._is_saved(profile_id, True)
        except OSError as exc:
            if not self.unsaved:
                logger.warning("The conversation could not be saved: %s", exc)
            self._is_saved(profile_id, False)

    def _is_saved(self, profile_id: str, saved: bool) -> None:
        before = bool(self.unsaved)
        (self.unsaved.discard if saved else self.unsaved.add)(profile_id)
        if before != bool(self.unsaved) and self.on_unsaved is not None:
            self.on_unsaved()

    @property
    def active_profile_id(self) -> str:
        return self._active_profile_id

    def set_active_profile(self, profile_id: str) -> None:
        self._active_profile_id = profile_id
        self._ensure_loaded(profile_id)

    @property
    def watch_count(self) -> int:
        return len(self._watches)

    @property
    def monitor_count(self) -> int:
        return len(self._monitors)

    def get_history(self, profile_id: str | None = None) -> list[dict[str, Any]]:
        pid = profile_id or self._active_profile_id
        msgs = self._ensure_loaded(pid)
        return [asdict(m) for m in msgs]

    def history_for_pages(self, profile_id: str) -> list[dict[str, Any]]:
        return [self.for_pages(m) for m in self._ensure_loaded(profile_id)]

    def last_messages(self, profile_ids: list[str]) -> dict[str, dict[str, Any]]:
        """The newest message of each character, for the list of partners in the console."""
        return {pid: self.for_pages(msgs[-1]) for pid in profile_ids if (msgs := self._ensure_loaded(pid))}

    def last_message_timestamp(
        self,
        profile_id: str | None = None,
        *,
        exclude_latest: bool = False,
    ) -> float | None:
        """Return timestamp of the most recent stored user/assistant turn (or prior turn if `exclude_latest`)."""
        pid = profile_id or self._active_profile_id
        msgs_src = self._ensure_loaded(pid)
        relevant = [m for m in msgs_src if m.role in ("user", "assistant") and m.text.strip()]
        if exclude_latest:
            relevant = relevant[:-1]
        if not relevant:
            return None
        return float(relevant[-1].timestamp)

    def annotate_turn_input(
        self,
        user_text: str,
        *,
        profile_id: str | None = None,
        exclude_latest: bool = False,
        gap_threshold_hours: float = 3.0,
        now: datetime | None = None,
    ) -> str:
        """Build a transient time/gap-annotated copy of `user_text` for LLM input without mutating stored history."""
        prev_ts = self.last_message_timestamp(profile_id, exclude_latest=exclude_latest)
        return annotate_user_message_with_time(
            user_text,
            now=now,
            prev_timestamp=prev_ts,
            gap_threshold_hours=gap_threshold_hours,
        )

    def get_openai_messages(
        self,
        system_prompt: str,
        max_turns: int = 12,
        profile_id: str | None = None,
        *,
        annotate_latest_time: bool = False,
        gap_threshold_hours: float = 3.0,
        now: datetime | None = None,
    ) -> list[dict[str, str]]:
        pid = profile_id or self._active_profile_id
        msgs_src = self._ensure_loaded(pid)
        msgs: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
        relevant = [m for m in msgs_src if m.role in ("user", "assistant") and m.text.strip()]
        keep_n = max(4, min(30, int(max_turns))) * 2
        # What was refused takes its place: when the reason is something older, that has to move out of here in the end
        window = [m for m in relevant[-keep_n:] if not m.refused]
        for m in window:
            msgs.append({"role": m.role, "content": m.text})
        if annotate_latest_time and window and msgs[-1]["role"] == "user":
            prev_ts = float(window[-2].timestamp) if len(window) >= 2 else None
            msgs[-1]["content"] = annotate_user_message_with_time(
                msgs[-1]["content"],
                now=now,
                prev_timestamp=prev_ts,
                gap_threshold_hours=gap_threshold_hours,
            )
        return msgs

    def get_session_summary(self, profile_id: str | None = None) -> dict[str, Any]:
        pid = profile_id or self._active_profile_id
        return dict(self._ensure_summary_loaded(pid))

    def set_session_summary(
        self,
        profile_id: str,
        summary: str,
        *,
        summarized_up_to_id: str = "",
        added_count: int = 0,
    ) -> dict[str, Any]:
        clean = (summary or "").strip()[:500]
        cur = self._ensure_summary_loaded(profile_id)
        if profile_id not in self._summaries:
            return cur  # the file cannot be read, and there is something else in it
        updated = {
            "summary": clean,
            "summarized_up_to_id": (summarized_up_to_id or cur.get("summarized_up_to_id") or "").strip(),
            "summarized_count": int(cur.get("summarized_count") or 0) + max(0, int(added_count)),
            "updated_at": time.time(),
        }
        self._summaries[profile_id] = updated
        self._save_summary(profile_id)
        return dict(updated)

    def get_summary_prompt_block(self, profile_id: str | None = None) -> str:
        pid = profile_id or self._active_profile_id
        summary = str(self._ensure_summary_loaded(pid).get("summary") or "").strip()
        if not summary:
            return ""
        return (
            "【近期對話前情提要（僅限本次長對話的早期脈絡，/reset 後自動清空；"
            "僅供延續話題參考，切勿複述摘要口吻或主動背誦）】\n"
            f"{summary}"
        )

    def get_overflow_for_summary(
        self,
        profile_id: str,
        *,
        keep_turns: int = 12,
    ) -> tuple[list[dict[str, Any]], str]:
        """Return messages that slid out of the active sliding window and have not been summarized yet."""
        msgs_src = self._ensure_loaded(profile_id)
        relevant = [m for m in msgs_src if m.role in ("user", "assistant") and m.text.strip()]
        keep_n = max(4, min(30, int(keep_turns))) * 2
        if len(relevant) <= keep_n:
            return [], str(self._ensure_summary_loaded(profile_id).get("summary") or "").strip()

        overflow = relevant[:-keep_n]
        cur_sum = self._ensure_summary_loaded(profile_id)
        if profile_id not in self._summaries:
            return [], ""  # later, when the file can be read
        last_id = str(cur_sum.get("summarized_up_to_id") or "").strip()
        if last_id:
            # It can be in the window by now, when another model with a longer one is in use: then there is nothing new
            idx = next((i for i, m in enumerate(relevant) if m.id == last_id), -1)
            overflow = overflow[idx + 1 :]
        return [asdict(m) for m in overflow if not m.refused], str(cur_sum.get("summary") or "").strip()

    async def add_message(
        self,
        role: str,
        text: str,
        *,
        emotion: str = "neutral",
        engine: str = "omlx",
        source: str = "watch",
        profile_id: str | None = None,
        refused: bool = False,
    ) -> ChatMessage:
        pid = profile_id or self._active_profile_id
        msg = ChatMessage(
            role=role,
            text=str(text),
            emotion=emotion,
            engine=engine,
            source=source,
            profile_id=pid,
            refused=refused,
        )
        async with self._lock:
            bucket = self._ensure_loaded(pid)
            bucket.append(msg)
            if refused and role == "user":
                self._refuse(bucket, msg)
            if len(bucket) > MAX_HISTORY_ITEMS:
                self._histories[pid] = bucket[-MAX_HISTORY_ITEMS:]
            self._save_history(pid)
            if role == "assistant":
                # an answer in two languages always comes as a `Reply`, so nothing has to be guessed about any other
                spoken = for_pages(text if isinstance(text, Reply) else Reply(text, say_lang="ja"))
                if spoken or for_pages(from_text(msg.text)):  # Chinese that also looks like it needs no note
                    self._keep_spoken(msg, spoken)
        # It is written down already: whoever ends this turn meanwhile must not keep it from the pages that have not heard of it
        await asyncio.shield(self.broadcast_monitors({"type": "chat_message", "message": self.for_pages(msg)}))
        return msg

    def was_refused(self, msg: ChatMessage) -> None:
        """Only the end of the answer says so, and the question is in the conversation by then."""
        bucket = self._ensure_loaded(msg.profile_id)
        if msg in bucket:  # not when it was cleared
            self._refuse(bucket, msg)
            self._save_history(msg.profile_id)

    @staticmethod
    def _refuse(bucket: list[ChatMessage], msg: ChatMessage) -> None:
        """Also what was asked since the last answer that was allowed. Any of it can be the reason: when a question is ended
        before the service has refused it, nobody hears of that, and the next one is refused because of it. A wrong key or a
        busy service says nothing either: nobody had looked at the question. In doubt it is marked. One too many is only not
        sent any more, but with one too few everything that follows would be refused."""
        for m in reversed(bucket[: bucket.index(msg) + 1]):
            if m.role != "user" and not m.refused:
                break
            m.refused = True

    def left_behind(self, profile_id: str) -> bool:
        """Whether there is anything of a conversation with this id."""
        path = self._history_path(profile_id)
        said = bool(self.get_history(profile_id)) or (path in self._unread and is_there(path))  # an error, not the same answer for every id
        others = any(is_there(path) for path in self._files_of(profile_id)[1:])
        copies = (left for path in self._files_of(profile_id) for left in _copies_of(path) if not is_there(note_that_it_is_gone(left)))
        return bool(said or others or any(copies))

    def _files_of(self, profile_id: str) -> tuple[Path, Path, Path]:
        return self._history_path(profile_id), self._summary_path(profile_id), self._spoken_path(profile_id)

    @contextmanager
    def _without_files(self, profile_id: str) -> Iterator[Callable[[], None]]:
        """As `set_aside`, for all that is kept of a conversation, whatever was left of it and backups of damaged files included."""
        files = self._files_of(profile_id)
        with set_aside(*files, left=[left for path in files for left in (*_copies_of(path), *backups_of(path))]) as note:
            yield note
        self._unread.difference_update(files)
        self._in_doubt.difference_update(files)

    @contextmanager
    def forgetting(self, profile_id: str) -> Iterator[Callable[[], None]]:
        """The conversation and its summary are gone, files included, when the block ends well. If not, all of it stays.
        The block calls what it is given before it does what cannot be taken back (`set_aside`)."""
        with self._without_files(profile_id) as note:
            yield note
        self._histories.pop(profile_id, None)
        self._summaries.pop(profile_id, None)
        self._spoken.pop(profile_id, None)
        self._is_saved(profile_id, True)

    async def clear_history(self, profile_id: str | None = None) -> None:
        """All of it, or nothing and an error. The pages are told by whoever calls this."""
        pid = profile_id or self._active_profile_id
        async with self._lock:
            try:  # in the files first, or everything would be back after the next start
                with self._without_files(pid) as files_are_gone:
                    files_are_gone()  # an error if they could come back: then nothing has been written yet
                    atomic_write_json(self._history_path(pid), [])
            except OSError as exc:
                raise StoreUnavailableError(tr("無法清空對話，請檢查磁碟空間和資料夾權限")) from exc
            self._histories[pid] = []
            self._is_saved(pid, True)
            self._spoken[pid] = {}
            self._summaries[pid] = {
                "summary": "",
                "summarized_up_to_id": "",
                "summarized_count": 0,
                "updated_at": 0.0,
            }

    def register_watch(
        self,
        ws: WebSocket,
        *,
        watch_id: str | None = None,
        device_id: str = "",
        auth_kind: str = "shared",
        by_cookie: bool = False,
    ) -> None:
        """Register the active watch connection and close any prior one: one watch at a time (C-17)."""
        device_id = (device_id or "").strip()
        for old in [w for w in self._watches if w is not ws]:
            old_device_id = (self._watch_meta.get(old) or {}).get("device_id") or ""
            if not device_id and not old_device_id:
                # Versions of the app before C-17 do not say which watch they are, and open several connections at
                # once when they start. Closing one of them could hit the one in use, so they stay as they were.
                continue
            self.unregister_watch(old)
            if old_device_id == device_id:
                # The same watch again (other network, app reopened). Connections can arrive in the wrong order: the one
                # closed here may be the newer one, and then the watch has to connect again. 4409 would keep it away.
                self.close_in_background(old, code=1000, reason="Newer connection from the same watch")
            else:
                self.close_in_background(old, code=4409, reason="Replaced by another watch")
        self._watches.add(ws)
        self._watch_meta[ws] = {"watch_id": watch_id, "device_id": device_id, "auth_kind": auth_kind, "by_cookie": by_cookie}

    def unregister_watch(self, ws: WebSocket) -> dict[str, Any] | None:
        self._watches.discard(ws)
        return self._watch_meta.pop(ws, None)

    def has_watch(self, ws: WebSocket) -> bool:
        return ws in self._watches

    def other_watch_connected(self, device_id: str) -> bool:
        """Whether the watch that is connected now is a different one than `device_id`."""
        return any((self._watch_meta.get(ws) or {}).get("device_id") != device_id for ws in self._watches)

    def close_in_background(self, ws: WebSocket, *, code: int, reason: str) -> None:
        """Close a connection without making anyone wait for the other side.

        With some versions of the WebSocket library, closing takes 20 seconds when the watch is out of reach.
        The watch that takes over, or the click on 移除, must not wait for that.
        """

        async def _close() -> None:
            try:
                await ws.close(code=code, reason=reason)
            except Exception:
                pass

        task = asyncio.get_running_loop().create_task(_close())
        self._closing[ws] = task
        task.add_done_callback(lambda _done: self._closing.pop(ws, None))

    async def let_pages_sign_in_again(self) -> None:
        """After the key or the password was changed. The page that changed it has just been given what it needs.
        A real watch brings a key, not the cookie. It stays: a new key gets there over this connection."""
        await asyncio.sleep(0.5)  # until that has arrived there
        for ws in [*self._monitors, *(w for w in self._watches if self.get_watch_meta(w).get("by_cookie"))]:
            self.unregister_watch(ws)  # what it still sends no longer counts
            self.close_in_background(ws, code=PAGES_COME_BACK, reason="Signed in by whom?")

    def is_closing(self, ws: WebSocket) -> bool:
        return ws in self._closing or ws in self._given_up

    def give_up(self, ws: WebSocket) -> None:
        """This device has taken nothing for a long time. Nobody waits for it again; if it is still there, it comes back."""
        if self.is_closing(ws):
            return
        self._given_up.add(ws)
        self._watches.discard(ws)
        self._monitors.discard(ws)
        self.close_in_background(ws, code=1011, reason="slow consumer timeout")

    async def wait_until_closed(self, ws: WebSocket) -> None:
        """For the session of a connection that `close_in_background` is closing.

        Ending the session earlier would cut the line before the close code (4401 / 4409) is out.
        """
        task = self._closing.get(ws)
        if task is not None:
            await asyncio.wait({task})

    def get_watch_meta(self, ws: WebSocket) -> dict[str, Any]:
        return dict(self._watch_meta.get(ws) or {})

    def update_watch_meta(self, ws: WebSocket, *, device_id: str | None = None) -> None:
        meta = self._watch_meta.get(ws)
        if meta is not None and device_id:
            meta["device_id"] = device_id.strip()

    def is_paired_watch_ws(self, ws: WebSocket) -> bool:
        return (self._watch_meta.get(ws) or {}).get("auth_kind") == "watch"

    def connected_watch_ids(self) -> set[str]:
        return {
            str(m["watch_id"])
            for ws, m in self._watch_meta.items()
            if ws in self._watches and m.get("watch_id")
        }

    def watches_by_id(self, watch_id: str) -> list[WebSocket]:
        return [
            ws
            for ws in list(self._watches)
            if (self._watch_meta.get(ws) or {}).get("watch_id") == watch_id
        ]

    def register_monitor(self, ws: WebSocket) -> None:
        self._monitors.add(ws)

    def unregister_monitor(self, ws: WebSocket) -> None:
        self._monitors.discard(ws)

    async def set_state(self, state: str, engine: str) -> None:
        self._current_state = state
        await self.broadcast_monitors(
            {
                "type": "status",
                "state": state,
                "engine": engine,
                "profile_id": self._active_profile_id,
                "watch_connected": self.watch_count > 0,
            }
        )

    async def set_emotion(self, emotion: str, *, exclude: WebSocket | None = None) -> None:
        self._current_emotion = emotion
        await self.broadcast_monitors({"type": "emotion", "emotion": emotion}, exclude=exclude)

    @staticmethod
    async def _close_stalled_ws(ws: WebSocket, reason: str = "slow consumer timeout") -> None:
        close_fn = getattr(ws, "close", None)
        if not callable(close_fn):
            return
        try:
            await asyncio.wait_for(close_fn(code=1011, reason=reason), timeout=1.0)
        except Exception:
            pass

    async def broadcast_monitors(
        self,
        payload: dict[str, Any],
        *,
        exclude: WebSocket | None = None,
        timeout: float = 3.0,
    ) -> None:
        async def _send_one(ws: WebSocket) -> None:
            try:
                await asyncio.wait_for(ws.send_json(payload), timeout=timeout)
            except Exception:
                self._monitors.discard(ws)
                await self._close_stalled_ws(ws)

        monitors = [ws for ws in list(self._monitors) if ws is not exclude]
        if monitors:
            await asyncio.gather(*(_send_one(ws) for ws in monitors), return_exceptions=True)

    async def broadcast_watches(
        self,
        payload: dict[str, Any],
        *,
        exclude: WebSocket | None = None,
        timeout: float = 3.0,
    ) -> None:
        async def _send_one(ws: WebSocket) -> None:
            try:
                await asyncio.wait_for(ws.send_json(payload), timeout=timeout)
            except Exception:
                self._watches.discard(ws)
                await self._close_stalled_ws(ws)

        watches = [ws for ws in list(self._watches) if ws is not exclude]
        if watches:
            await asyncio.gather(*(_send_one(ws) for ws in watches), return_exceptions=True)

    async def broadcast_watches_bytes(self, data: bytes, *, timeout: float = 3.0) -> None:
        async def _send_one(ws: WebSocket) -> None:
            try:
                await asyncio.wait_for(ws.send_bytes(data), timeout=timeout)
            except Exception:
                self._watches.discard(ws)
                await self._close_stalled_ws(ws)

        watches = list(self._watches)
        if watches:
            await asyncio.gather(*(_send_one(ws) for ws in watches), return_exceptions=True)
