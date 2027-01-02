"""Safe atomic JSON persistence, corrupt-file preservation, and secret-safe error formatting."""

from __future__ import annotations

import copy
import errno
import fnmatch
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
import traceback
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, BinaryIO, Callable

from pydantic import ValidationError

logger = logging.getLogger("watchbot.storage")

SQLITE_LOCK_TIMEOUT_SEC = 0.25
SQLITE_BUSY_TIMEOUT_MS = 250


CANNOT_SAVE = "無法儲存，請檢查磁碟空間和資料夾權限"
NO_FSYNC = {errno.EINVAL, errno.ENOTSUP, getattr(errno, "ENOSYS", 38)}  # some network drives do not know it at all


class StoreUnavailableError(RuntimeError):
    """Raised on explicit user actions when a SQLite store cannot be accessed (locked, readonly, full)."""


class NotSavedError(OSError):
    """A file could not be written. The one from before is still there, unchanged."""


_SECRET_QUERY_RE = re.compile(r"([?&](?:key|api_key|token|access_token|secret)=)[^&\s'\"]+", re.IGNORECASE)
_SECRET_TOKEN_RE = re.compile(
    r"\b(AIza[0-9A-Za-z_-]{16,}|sk-ant-[0-9A-Za-z_-]{16,}|sk-[0-9A-Za-z_-]{16,}|xai-[0-9A-Za-z_-]{16,}|tvly-[0-9A-Za-z_-]{16,}|mgst_[0-9A-Za-z_-]{8,}|wbw_[0-9A-Za-z_-]{8,}|hatch_(?:refresh|access):[^\s'\"\\]{8,})\b",
    re.ASCII,  # otherwise no word begins between a Chinese character and a key
)
_BEARER_RE = re.compile(r"\b(Bearer\s+)(?=[^\s'\",}]*\d)[^\s'\",}]+", re.IGNORECASE | re.ASCII)  # with a digit: "bearer token" is none
_URL_RE = re.compile(r"(?:https?|wss?)://[^\s'\"<>]+", re.IGNORECASE)
_ADDRESS_RE = re.compile(  # the same without http in front: a service at home, or one behind the service that was asked
    r"(?<![\w.])(?:(?:\d{1,3}\.){3}\d{1,3}(?=:\d|/)|(?:(?:10|100|127)(?:\.\d{1,3}){3}|(?:169\.254|192\.168|172\.(?:1[6-9]|2\d|3[01]))(?:\.\d{1,3}){2})(?!\.?\d)"  # a version has four numbers too
    r"|\[(?=[^\]]{0,40}(?:::|[a-f]))[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}\]|(?<!-)(?:localhost|[\w.-]+\.(?:local|internal|lan))\b)"  # and [15:33:41] is a time
    r"(?::\d+)?(?:/[\w./%?=&#~+:@-]*)?",
    re.IGNORECASE | re.ASCII,
)
key_in_use: ContextVar[str] = ContextVar("key of the service that is asked", default="")  # a service can repeat it, and not every one looks like a key


def is_there(path: Path) -> bool:
    """Whether this file or folder is there. When that cannot be found out, it is an OSError: from Python 3.14 `Path.exists()` says
    no to a disk that fails for a moment, and whoever took that for a missing file would write over it, or delete it (C-88)."""
    try:
        path.stat()
    except NotADirectoryError:
        return False
    except FileNotFoundError as exc:
        if getattr(exc, "winerror", None) not in (None, 2, 3):  # Windows calls a network drive that does not answer "not found" too
            raise
        return False
    return True


def in_folder(folder: Path, pattern: str) -> list[Path]:
    """What is in this folder under such a name. When the folder cannot be read, that is an OSError: from Python 3.13 `Path.glob()`
    finds nothing then, and whoever took that for no copy would write a new file, and delete the only copy with the next start (C-88)."""
    return [folder / name for name in fnmatch.filter(os.listdir(folder), pattern)] if is_there(folder) else []


def _next_to(path: Path) -> Path:
    return path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")


def _to_disk(file: BinaryIO) -> None:
    """Now, and not when the system gets to it: until then a power cut would leave nothing of it."""
    file.flush()
    try:
        os.fsync(file.fileno())
    except OSError as exc:
        if exc.errno not in NO_FSYNC:
            raise


def atomic_write_json(path: Path, data: Any) -> None:
    """Write JSON so that a crash or a power cut in the middle never damages the file that is there."""
    atomic_write_bytes(path, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))


def atomic_write_bytes(path: Path, content: bytes) -> None:
    """Into a file next to it first, which takes its place only once all of it is on the disk."""
    tmp_path = _next_to(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp_path, "wb") as fh:
            fh.write(content)
            _to_disk(fh)
        os.replace(tmp_path, path)
    except OSError as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise NotSavedError(exc.errno, exc.strerror) from exc


class InFile:
    """For a manager whose attributes are kept in one file: a change that cannot be saved has not happened (C-53)."""

    _kept_in_file: tuple[str, ...] = ()

    def _file(self) -> Path:
        raise NotImplementedError

    def _as_in_file(self) -> None:
        self._last_saved = {name: copy.copy(getattr(self, name)) for name in self._kept_in_file}

    def as_it_is(self) -> Callable[[], None]:
        """Remembers what there is now. The function that it returns puts it back."""
        values = {name: copy.copy(getattr(self, name)) for name in self._kept_in_file}

        def put_back() -> None:
            for name, value in values.items():
                setattr(self, name, value)
            self._as_in_file()

        return put_back

    def _write_or_undo(self, payload: Any) -> None:
        try:
            atomic_write_json(self._file(), payload)
        except Exception:
            for name, value in getattr(self, "_last_saved", {}).items():
                setattr(self, name, copy.copy(value))
            raise
        self._as_in_file()


def _put_back(spare: Path, path: Path) -> None:
    """Another program may have the file open, most likely only for a moment. Then it cannot be replaced, but perhaps it can be
    written over. When nothing helps, the copy stays: it is the only one."""
    for wait in (0, 0.05, 0.1, 0.2):
        time.sleep(wait)
        try:
            os.replace(spare, path)
            return
        except OSError:
            pass
    try:
        shutil.copyfile(spare, path)
    except OSError as exc:
        logger.error("%s could not be put back: %s. What was in it is now in %s", path.name, exc, spare.name)
    else:
        _remove(spare)


def _remove(spare: Path) -> bool:
    try:
        spare.unlink(missing_ok=True)
        return True
    except OSError as exc:
        logger.warning("%s could not be removed: %s", spare.name, exc)
        return False


def note_that_it_is_gone(left: Path) -> Path:
    """The name of an empty file: with it next to it, what is left of a file is something that was deleted, and never the
    only copy of something that is missing (C-60)."""
    return left.with_name(left.name + ".gone")


def note_that_it_goes(left: Path) -> Path:
    """The same while it is being deleted. It does not count yet: when that fails, and this file cannot be removed again
    either, the copy is still there with the next start (C-69)."""
    return left.with_name(left.name + ".going")


def _is_the_same(path: Path, spare: Path) -> bool:
    try:
        return path.read_bytes() == spare.read_bytes()
    except OSError:
        return False


@contextmanager
def all_or_nothing(*managers: Any) -> Iterator[None]:
    """For a change to more than one file (C-57): when one of them cannot be written, the others become what they were.
    They are copied first, so that nothing has to be written then: the disk may be full."""
    before: list[tuple[Path, Path | None, Callable[[], None]]] = []
    try:
        for manager in managers:
            path = manager._file()
            spare = _next_to(path) if is_there(path) else None
            before.append((path, spare, manager.as_it_is()))
            if spare is not None:
                shutil.copyfile(path, spare)
    except OSError as exc:
        for _, spare, _ in before:
            if spare is not None:
                _remove(spare)
        raise NotSavedError(exc.errno, exc.strerror) from exc
    try:
        yield
    except BaseException:  # also when it was stopped in the middle
        for path, spare, put_back in before:
            put_back()
            if spare is None:
                _remove(path)
            elif _is_the_same(path, spare):  # the one that could not be written has not changed, and may still be in use
                _remove(spare)
            else:
                _put_back(spare, path)
        raise
    for _, spare, _ in before:
        if spare is not None:
            _remove(spare)


@contextmanager
def set_aside(*paths: Path, left: Iterable[Path] = ()) -> Iterator[Callable[[], None]]:
    """These files are gone when the block ends well, and in their places again when it does not (C-57). So are the copies of
    them that were `left` from an earlier time.

    It is noted that a copy is gone before it is removed: somebody may be using it, and then it would be back with the next
    start. What cannot even be noted is not gone, and that is an error (C-63). It happens at the end, or when the block calls
    what it is given: before it does something that cannot be taken back. After that nothing here can fail any more (C-66).
    The note counts only after the block has ended well (C-69)."""
    left = list(left)
    moved: list[tuple[Path, Path]] = []
    absent: list[Path] = []  # not there before: what the block writes there goes away again if it fails
    noted: list[Path] = []
    done = False

    def copies() -> list[Path]:
        return [aside for _, aside in moved] + left

    def note() -> None:
        nonlocal done
        if done:
            return
        for spare in copies():
            if not is_there(note_that_it_is_gone(spare)):
                noted.append(note_that_it_goes(spare))
                noted[-1].touch()
        done = True

    try:
        for path in paths:
            if is_there(path):
                aside = _next_to(path)
                os.replace(path, aside)
                moved.append((path, aside))
            else:
                absent.append(path)
        yield note
        note()
    except BaseException:
        for going in noted:
            _remove(going)
        for path in absent:
            _remove(path)
        for path, aside in moved:
            _put_back(aside, path)
        raise
    for spare in copies():
        remove_for_good(spare)


def remove_for_good(spare: Path) -> None:
    """A copy that nobody needs. If it is in use now, the next start removes it, and does not take it for the only one."""
    gone, going = note_that_it_is_gone(spare), note_that_it_goes(spare)
    if _remove(spare):
        _remove(gone)
        _remove(going)
        return
    try:
        try:
            os.replace(going, gone)  # there is room for this one, also when the disk is full
        except OSError:  # most likely there is no such note
            gone.touch()
    except OSError as exc:
        logger.warning("It could not be noted that %s was deleted: %s", spare.name, exc)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def backups_of(path: Path) -> list[Path]:
    """What `backup_corrupt_file` has kept of this file. Before C-69 a backup of something that was left of it had another name."""
    found = (p for name in (path.name, f".{path.name}.*.tmp") for p in in_folder(path.parent, f"{name}.corrupt-*"))
    return sorted(p for p in found if p.suffix not in (".gone", ".going"))


def backup_corrupt_file(path: Path, reason: Exception, log: logging.Logger | None = None, *, of: Path | None = None) -> Path | None:
    """Preserve a damaged JSON file as `<name>.corrupt-<timestamp>`, deduplicating identical backups by SHA-256.
    `of`: the file that this one is a copy of. Its name is used then."""
    use_log, of = log or logger, of or path
    said = what_failed(reason) if isinstance(reason, ValidationError) else reason  # it repeats what is in the file, keys included
    try:
        digest = _sha256_file(path)
        try:
            before = backups_of(of)
        except OSError:
            before = []  # the same one twice is better than none
        for existing in before:
            try:
                if is_there(note_that_it_is_gone(existing)) or is_there(note_that_it_goes(existing)):
                    continue  # it does not stay (C-71)
                if existing.is_file() and _sha256_file(existing) == digest:
                    use_log.error(
                        "Corrupt JSON file detected at %s (%s). Identical backup already exists at %s; refused to overwrite.",
                        path,
                        said,
                        existing,
                    )
                    return existing
            except OSError:
                continue
        ts = time.strftime("%Y%m%d-%H%M%S")
        backup = of.with_name(f"{of.name}.corrupt-{ts}-{secrets.token_hex(2)}")
        try:
            with open(path, "rb") as source, open(backup, "wb") as copied:  # whoever asks for it may write over the file next
                shutil.copyfileobj(source, copied)
                _to_disk(copied)
            shutil.copystat(path, backup)
        except BaseException:
            _remove(backup)
            raise
        use_log.error(
            "Corrupt JSON file detected at %s (%s). Preserved original copy at %s and refused to overwrite.",
            path,
            said,
            backup,
        )
        return backup
    except Exception as bk_exc:
        use_log.error(
            "Corrupt JSON file detected at %s (%s), and backup also failed (%s).",
            path,
            said,
            bk_exc,
        )
        return None


def read_patiently(path: Path, *, wait: tuple[float, ...] = (0.05, 0.1, 0.2, 0.4)) -> bytes | None:
    """What is in the file. Nothing when it is not there. When it cannot be read, because another program has it open, it belongs to
    somebody else or the disk does not answer, that is an OSError after waiting for a moment: whoever took it for empty would write
    over it (C-60)."""
    for pause in (*wait, None):
        try:
            return path.read_bytes() if is_there(path) else None
        except OSError:
            if pause is None:
                raise
            time.sleep(pause)


def load_json_safe(
    path: Path, *, kind: type | tuple[type, ...] = object, log: logging.Logger | None = None, wait: tuple[float, ...] = (0.05, 0.1, 0.2, 0.4)
) -> tuple[Any | None, bool]:
    """Read and parse JSON safely. Returns `(parsed_data, was_corrupt)`. A file with anything but a `kind` in it is damaged too.

    When damaged, preserves a `.corrupt-*` backup and returns `(None, True)` so callers
    can avoid overwriting user credentials/configs with empty defaults.

    One that cannot be read at all is not damaged: that is the OSError of `read_patiently`.
    """
    content = read_patiently(path, wait=wait)
    if content is None:
        return None, False
    try:
        data = json.loads(content.decode("utf-8"))
        if not isinstance(data, kind):
            raise ValueError(f"unexpected {type(data).__name__}")
        return data, False
    except Exception as exc:
        backup_corrupt_file(path, exc, log=log)
        return None, True


def sanitize_error_message(exc: Exception | str, *, strip_urls: bool = False) -> str:
    """Redact API keys, query credentials, and optionally full URLs and addresses from error strings."""
    text = str(exc or "")
    if key := key_in_use.get():  # a short one can also be a part of a word
        text = text.replace(key, "***") if len(key) >= 8 else re.sub(rf"(?<!\w){re.escape(key)}(?!\w)", "***", text, flags=re.ASCII)
    text = _SECRET_QUERY_RE.sub(r"\1***", text)
    text = _SECRET_TOKEN_RE.sub("***", text)
    text = _BEARER_RE.sub(r"\1***", text)
    if strip_urls:
        text = _ADDRESS_RE.sub("<url>", _URL_RE.sub("<url>", text))
    return text.strip()


def what_failed(exc: BaseException) -> str:
    """An error for the log: what kind it is and where it happened, but not its text. Services repeat in it what was said
    to them, and logs are kept (C-52). Whoever is using the console sees the text there."""
    kinds: list[str] = []
    cause: BaseException | None = exc
    while cause is not None and len(kinds) < 4:
        status = getattr(cause, "status_code", None) or getattr(getattr(cause, "response", None), "status_code", None) or getattr(cause, "code", None)
        kinds.append(f"{type(cause).__name__} {status}" if isinstance(status, int) else type(cause).__name__)
        cause = cause.__cause__
    steps = [f"{Path(step.filename).name}:{step.lineno}" for step in traceback.extract_tb(exc.__traceback__)][-5:]
    return " from ".join(kinds) + (f" ({' > '.join(steps)})" if steps else "")


def is_sqlite_corrupt_error(exc: BaseException) -> bool:
    """Return True ONLY for genuine SQLite file corruption (never for locks, disk full, or permissions)."""
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)  # Python 3.11+
    if code is not None:
        # Messages are not enough: a damaged search index and a busy one can both say "vtable constructor failed"
        return (code & 0xFF) in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)
    msg = str(exc).lower()
    return ("file is not a database" in msg) or ("database disk image is malformed" in msg)


SQLITE_HEADER_MAGIC = b"SQLite format 3\x00"


def connect_sqlite(path: Path, *, enable_wal: bool = False) -> sqlite3.Connection:
    """Open a SQLite connection with a short lock timeout so external locks never stall the Gateway."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # like any other database that cannot be opened
        raise sqlite3.OperationalError("unable to open database file") from exc
    if path.exists():
        try:
            if path.stat().st_size > 0:
                with open(path, "rb") as fh:
                    hdr = fh.read(len(SQLITE_HEADER_MAGIC))
                if hdr != SQLITE_HEADER_MAGIC:
                    raise sqlite3.DatabaseError("file is not a database")
        except sqlite3.DatabaseError:
            raise
        except OSError:
            pass
    conn = sqlite3.connect(str(path), timeout=SQLITE_LOCK_TIMEOUT_SEC, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS};")
        if enable_wal:
            conn.execute("PRAGMA journal_mode=WAL;")
        # Not stored in the file: every connection has to set it, or each write waits for the disk
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        raise


_RESCUE_MAX_ROWID = 200_000  # a damaged page can hold any number; never probe row by row up to 2**60


def read_surviving_rows(path: Path, table: str) -> list[dict[str, Any]]:
    """Read every row of `table` that is still readable in a damaged database.

    Rows are fetched one by one, so a bad page costs only the rows stored on it. This works on a temporary copy:
    the file is the only copy of the data and must stay exactly as it was found, but even reading a database that
    has a WAL file changes it on disk.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="watchbot-rescue-", ignore_cleanup_errors=True) as tmp:
            copy = Path(tmp) / path.name
            shutil.copyfile(path, copy)
            try:
                shutil.copyfile(f"{path}-wal", f"{copy}-wal")
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("What was saved last in %s could not be read: %s", path.name, exc)
            return _read_rows_one_by_one(copy, table)
    except (OSError, sqlite3.Error) as exc:
        logger.warning("Could not read the remaining rows of %s: %s", path.name, exc)
        return []


def _read_rows_one_by_one(path: Path, table: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(path, timeout=SQLITE_LOCK_TIMEOUT_SEC)
    conn.row_factory = sqlite3.Row
    rows: list[dict[str, Any]] = []
    try:
        last = 0
        for sql in (
            f"SELECT max(rowid) FROM {table} NOT INDEXED",
            f"SELECT seq FROM sqlite_sequence WHERE name = '{table}'",
        ):
            try:
                found = conn.execute(sql).fetchone()
                last = max(last, int(found[0] or 0) if found else 0)
            except (sqlite3.Error, TypeError, ValueError):
                pass
        try:
            for r in conn.execute(f"SELECT rowid FROM {table} NOT INDEXED"):
                last = max(last, int(r[0]))
        except sqlite3.Error:
            pass
        for rowid in range(1, min(last, _RESCUE_MAX_ROWID) + 1):
            try:
                row = conn.execute(f"SELECT * FROM {table} NOT INDEXED WHERE rowid = ?", (rowid,)).fetchone()
            except sqlite3.Error:
                continue
            if row is not None:
                rows.append(dict(row))
    finally:
        conn.close()
    return rows


def restore_rows(
    conn: sqlite3.Connection,
    table: str,
    rows: list[dict[str, Any]],
    is_valid: Callable[[dict[str, Any]], bool],
) -> int:
    """Copy rows saved from a damaged database into its fresh replacement, leaving out half-destroyed ones."""
    columns = [str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    count = 0
    for row in rows:
        try:
            if not is_valid(row):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        cols = [c for c in columns if c in row]
        conn.execute(
            f"INSERT OR IGNORE INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
            [row[c] for c in cols],
        )
        count += 1
    logger.warning("Brought back %d of the %d rows still readable in the damaged `%s` table.", count, len(rows), table)
    return count


def quarantine_corrupt_sqlite(
    path: Path,
    reason: BaseException,
    *,
    log: logging.Logger | None = None,
) -> Path | None:
    """Rename a corrupted SQLite DB (and its -wal/-shm sidecars) to `<name>.corrupt-<ts>` without deleting it."""
    use_log = log or logger
    if not path.exists():
        return None
    ts = time.strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.corrupt-{ts}-{secrets.token_hex(2)}")
    try:
        os.replace(path, backup)
    except OSError as exc:
        use_log.error(
            "Corrupt SQLite file detected at %s (%s), but quarantine rename failed (%s).",
            path,
            reason,
            exc,
        )
        return None

    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{path}{suffix}")
        try:
            os.replace(sidecar, f"{backup}{suffix}")
        except FileNotFoundError:
            pass
        except OSError as side_exc:
            use_log.warning("Could not move SQLite sidecar %s during quarantine: %s", sidecar, side_exc)

    use_log.error(
        "Corrupt SQLite file detected at %s (%s). Preserved original file at %s; recreating fresh empty database.",
        path,
        reason,
        backup,
    )
    return backup


class RateLimitedWarn:
    """Emit one warning when a store degrades and avoid log-spamming every turn; log recovery when healthy."""

    def __init__(self, log: logging.Logger, label: str, *, min_interval_sec: float = 60.0) -> None:
        self._log = log
        self._label = label
        self._min_interval_sec = float(min_interval_sec)
        self._last_warn_at: float = 0.0
        self._degraded: bool = False

    def warn(self, action: str, exc: BaseException) -> None:
        now = time.monotonic()
        if not self._degraded or (now - self._last_warn_at) >= self._min_interval_sec:
            self._log.warning(
                "%s unavailable during %s (%s); continuing in degraded fallback mode.",
                self._label,
                action,
                sanitize_error_message(exc),
            )
            self._last_warn_at = now
        self._degraded = True

    def mark_healthy(self) -> None:
        if self._degraded:
            self._log.info("%s recovered and is accessible again.", self._label)
            self._degraded = False
            self._last_warn_at = 0.0
