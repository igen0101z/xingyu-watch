from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Literal, TypeVar

import httpx

from . import config as _config_mod
from .config import GatewaySettings, max_pinned_memories, omlx_key_for
from .embeddings import EmbeddingClient, batch_cosine_similarities
from .lang import tr
from .languages import language_of
from .model_profiles import LLMHTTPError, broken_off, ended_badly, error_in_stream, gemini_model_of, is_local_endpoint, refused_for_content
from .storage import (
    RateLimitedWarn,
    StoreUnavailableError,
    connect_sqlite,
    is_sqlite_corrupt_error,
    key_in_use,
    quarantine_corrupt_sqlite,
    read_surviving_rows,
    restore_rows,
    sanitize_error_message,
    what_failed,
)
from .text_convert import converter

logger = logging.getLogger("watchbot.memory")
_T = TypeVar("_T")

MEMORY_DB_PATH: Path | None = None
MemoryKind = Literal["core", "note"]
MEMORY_MAX_CHARS = 240
NO_MODEL = "none"  # for reading conversations: the one that was chosen has been deleted
EXTRACT_REPLY_LIMIT = 700  # tokens: three memories of the greatest length, with what is around them

_SCOPE_SAFE_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_NORM_DEDUP_RE = re.compile(r"[\s，。！？、,.!?；;：:「」『』（）()~～…]+")
_PAUSE_RE = re.compile(r"[，。！？,.!?；;…]")
_LEX_CHUNK_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff\u3040-\u30ff]+")
_NEGATION_TOKEN_RE = re.compile(r"(?:不要|沒有|不|沒|別|未|非|勿)")
_NOT_RE = re.compile(r"\b(?:not?|never|cannot|without)\b|n['’]t\b|ない|なく|なかっ|ませ[んぬ]", re.IGNORECASE)  # English and Japanese
# Everyday words that contain a negation character without negating anything ("特別喜歡" still means "喜歡")
_NOT_NEGATION_RE = re.compile(
    r"[特分個个級级性類类區区差識识告]別|別[人的墅]|非[常洲]|未[來来]|不[錯错](?![過过])|差不多|忍不住|[了瞭]不起"
    r"|危ない|少ない|もったいない|かもしれ(?:ない|ません)|な(?:ければ|いと|くては)(?:なら|いけ)(?:ない|ません)"
)
# 「無糖」 is not 「有糖」. Everyday words with 「無」 that deny nothing do not count
_WITHOUT_RE = re.compile(r"(?<!無時)無(?![論聊所線奈限比印敵辜駄]|數(?![學位據])|助(?![理學聽教手])|意[間中]|條件(?!錄)|尾熊|花果|人機|名指|微不至|時無|事に)")

# Liking and disliking. Where they stand matters as well: in Chinese and English before what it is about, in Japanese after it.
_ZH_LIKE = r"(?:喜[歡欢愛爱]|(?<![可戀恋親亲])[愛爱](?![情人心]))"
_EN_LIKE = r"(?:(?:like|love)[sd]?|enjoy(?:s|ed)?|(?:fond|fan) of)\b"
_DISLIKE_RE = re.compile(
    rf"不(?:[太大很是再算]|真的?|[那這这怎][麼么]|\s)*{_ZH_LIKE}|[討讨][厭厌]|[厭厌][惡恶]|受不了"
    rf"|(?:n['’]t|\b(?:not|never|no longer))\s+(?:(?:a|big|very|really|much|particularly|especially)\s+)*{_EN_LIKE}"
    r"|\b(?:(?:dislike|hate)[sd]?|can(?:no|['’])?t stand)\b",
    re.IGNORECASE,
)
_LIKE_RE = re.compile(rf"{_ZH_LIKE}|\b{_EN_LIKE}", re.IGNORECASE)
_JA_DISLIKE_RE = re.compile(r"大?好き(?:じゃ|では|で|く)(?:な[いくか]|ありません)|(?<!好き)大?嫌い|苦手")
_JA_LIKE_RE = re.compile(r"大?好き(?!嫌い)")
_LIKES, _DISLIKES, _BEGINS, _ENDS = "\x01\x02\x03\x04"
# What is said after one of these can be the opposite of what is said before it
_BUT_RE = re.compile(
    r"[，。！？,.!?；;…\n]|(?<=[\u3040-\u30ff])、|但是?|可是|然而|[卻却]|(?<![不一兩两幾几\d])只|けれど|けど|ので|(?:だ|です|[うくすつむる])が"
    r"|\b(?:but|while|whereas|although|though|however|yet|only|because|so|since)\b"
    r"|\band(?=\s+(?:(?:is|has|can|lives|works|eats|drinks|prefers|wants|needs|takes|uses|goes|plays|owns|keeps|gets|often|usually|always)"
    r"|(?:\w+\s+)?(?:not?|never|cannot|\w+n['’]t))\b)",  # not "cats and dogs"
    re.IGNORECASE,
)
# 「養」 in 「不養貓」, and both 「能」 and 「吃」 in 「不能吃蝦」
_DENIED_VERB_RE = re.compile(r"[不沒未](?=([^\W\da-z過过]))(?:[有要能會会想敢]|可以)?([^\W\da-z過过])")
_TE_RE = re.compile(r"[てで](?=[^てではが\W\d_]{1,8}[はが])")  # 「兄がいて姉はいない」
_WORD_RE = re.compile(r"[a-z0-9]+|[\u3400-\u9fff\u3040-\u30ff]")
_SMALL_WORDS = frozenset("主人我他她的了是很也都がはをにもでとのだすま") | frozenset(
    "the user i he she they a an of to and or also is are was do does did his her their my it".split()
)


def runs_at_home(mp: Any, settings: GatewaySettings) -> bool:
    """Whether this model runs on a computer of the user."""
    url = (getattr(mp, "llm_base_url", "") or "").strip()
    if getattr(mp, "llm_provider", "omlx") == "omlx":
        return is_local_endpoint(url or settings.omlx_base_url)
    return getattr(mp, "llm_provider", "") == "openai_compat" and is_local_endpoint(url)


def _extract_negation_markers(text: str) -> frozenset[str]:
    """Extract normalized negation cue set to avoid merging opposite-polarity memories during semantic dedup."""
    normalized = (text or "").replace("没", "沒").replace("别", "別")
    normalized = _NOT_NEGATION_RE.sub(" ", normalized)
    return frozenset([*_NEGATION_TOKEN_RE.findall(normalized), *(["not"] if _NOT_RE.search(normalized) else [])])


def _claims(text: str, *, apart: bool = False) -> list[tuple[frozenset[str], set[str]]]:
    """The parts of a memory: for each of them what denies it, and the words that it is about. To dislike something is to
    deny that one likes it, in whatever words: 「不喜歡」 and 「討厭」 are the same. `apart`: what stands in front of a "not" is
    a part of its own, as in 「喝茶不喝咖啡」 and unlike in 「花生不能吃」."""
    said = _NOT_NEGATION_RE.sub(" ", (text or "").replace("没", "沒").replace("别", "別"))
    for sign, before, after in ((_DISLIKES, _DISLIKE_RE, _JA_DISLIKE_RE), (_LIKES, _LIKE_RE, _JA_LIKE_RE)):
        said = after.sub(sign + _ENDS, before.sub(_BEGINS + sign, said))
    found = []
    for part in _BUT_RE.split(_TE_RE.sub("\n", said) if apart else said):
        for verb in {verb for found_verbs in _DENIED_VERB_RE.findall(part) for verb in found_verbs}:
            if verb * 2 not in part:  # 「養狗不養貓」 are two, and 「不常常」 is not
                part = re.sub(rf"(?<![不沒未])(?<![不沒未][有要能會会想敢])(?<!不可以){verb}", _BEGINS + verb, part)
        part = _NEGATION_TOKEN_RE.sub(lambda m: _BEGINS + m.group(), part)
        # What stands in front of the first one belongs to it, such as the subject. In Japanese it is what follows the last one.
        denied: frozenset[str] = frozenset()
        for piece in re.split(f"[{_BEGINS}{_ENDS}]", part if apart else part.replace(_BEGINS, "", 1)):
            denied |= _extract_negation_markers(piece) | ({"dislike"} if _DISLIKES in piece else set())
            words = _WORD_RE.findall(_NOT_RE.sub(" ", _NEGATION_TOKEN_RE.sub(" ", piece)).lower())
            words = {w.rstrip("s") if len(w) > 3 else w for w in words if w not in _SMALL_WORDS}
            if words:  # until there are any it goes on: 「不」 and 「討厭咖啡」 are one
                found.append((denied, words))
                denied = frozenset()
        if denied:
            found.append((denied, set()))
    return found


def _may_be_opposite(one: str, other: str) -> bool:
    """Whether two memories that are alike deny different things. In doubt they do: two that say the same are no harm."""
    my_text, their_text = (_dedup_key(text).replace("沒有", "沒").replace("不要", "不") for text in (one, other))
    if my_text == their_text:  # 「沒有養貓」 and 「沒養貓」. When more is different, it is in doubt: 「不要加糖」 and 「不加糖就喝不下」
        return False
    if bool(_WITHOUT_RE.search(my_text)) != bool(_WITHOUT_RE.search(their_text)):
        return True
    mine, theirs = _claims(one), _claims(other)
    if frozenset().union(*(d for d, _ in mine)) != frozenset().union(*(d for d, _ in theirs)):
        return True

    def only(text: str) -> tuple[set[str], set[str]]:
        """The words that are only denied, and those that are only said."""
        no, yes = set(), set()
        for denied, words in _claims(text, apart=True):
            (no if denied else yes).update(words)
        return no - yes, yes - no

    (my_no, my_yes), (their_no, their_yes) = only(one), only(other)
    if my_no & their_yes and my_yes & their_no:
        return True

    def closest(words: set[str], parts: list[set[str]]) -> float:
        return max((len(words & w) / (min(len(words), len(w)) or 1) for w in parts), default=-1)

    return any(
        closest(words, [w for d, w in there if d != denied]) >= closest(words, [w for d, w in there if d == denied])
        for here, there in ((mine, theirs), (theirs, mine))
        for denied, words in here
        if denied
    )


def _extract_lexical_tokens(text: str) -> set[str]:
    """Extract ASCII words + CJK bigrams for short-query lexical matching alongside FTS5 trigram."""
    tokens: set[str] = set()
    for chunk in _LEX_CHUNK_RE.findall((text or "").lower()):
        if chunk.isascii():
            if len(chunk) >= 2:
                tokens.add(chunk)
        else:
            if len(chunk) == 1:
                tokens.add(chunk)
            else:
                for i in range(len(chunk) - 1):
                    tokens.add(chunk[i : i + 2])
    return tokens


def _lexical_overlap_score(query_tokens: set[str], text: str) -> float:
    if not query_tokens or not text:
        return 0.0
    doc_tokens = _extract_lexical_tokens(text)
    if not doc_tokens:
        return 0.0
    hits = len(query_tokens & doc_tokens)
    if hits == 0:
        return 0.0
    return hits / len(query_tokens)


def _build_fts5_trigram_query(query: str) -> str:
    """Build a safe SQLite FTS5 trigram MATCH expression (OR of quoted 3-char windows & ASCII tokens)."""
    terms: list[str] = []
    seen: set[str] = set()
    for chunk in _LEX_CHUNK_RE.findall((query or "").strip()):
        safe = chunk.replace('"', "")
        if not safe:
            continue
        if safe.isascii():
            if len(safe) >= 3:
                low = safe.lower()
                if low not in seen:
                    seen.add(low)
                    terms.append(f'"{low}"')
        else:
            if len(safe) == 3:
                if safe not in seen:
                    seen.add(safe)
                    terms.append(f'"{safe}"')
            elif len(safe) > 3:
                for i in range(0, len(safe) - 2):
                    tri = safe[i : i + 3]
                    if tri not in seen:
                        seen.add(tri)
                        terms.append(f'"{tri}"')
                    if len(terms) >= 14:
                        break
        if len(terms) >= 16:
            break
    return " OR ".join(terms)


def normalize_scope(scope: str | None) -> str:
    raw = (scope or "shared").strip().lower()
    if not raw or raw in ("shared", "global", "all"):
        return "shared"
    cleaned = _SCOPE_SAFE_RE.sub("", raw)
    return cleaned or "shared"


def normalize_kind(kind: str | None) -> MemoryKind:
    return "core" if (kind or "").strip().lower() == "core" else "note"


@lru_cache(maxsize=4096)
def _dedup_key(text: str) -> str:
    """The same for what is the same: without punctuation, and in one script. Models write a sentence once in Simplified and
    once in Traditional Chinese (C-63)."""
    text = converter.to_tw_display((text or "").strip()).lower()
    denies = bool(_extract_negation_markers(text))

    def between(m: re.Match[str]) -> str:
        if text[m.start() - 1 : m.start()].isdigit() and text[m.end() : m.end() + 1].isdigit():
            return m.group().strip()[:1]  # 3.5 is not 35, and 10:30 is not 1030
        inside = 0 < m.start() and m.end() < len(text)
        return "," if denies and inside and _PAUSE_RE.search(m.group()) else ""  # 「不要，停下」 is not 「不要停下」

    return _NORM_DEDUP_RE.sub(between, text)


_JSON_BEGINS_RE = re.compile(r"""\[(?=\s*(?:[\[\]{"'`]|$))|\{(?=\s*(?:["'}`]|$))""")  # and not the brackets of [重點]
_THINKING_RE = re.compile(r"<think>.*?(?:</think>|\Z)|\A(?:(?!<think>).)*</think>", re.DOTALL)  # some models leave out one of the two


class _Answer(str):
    """What a model has written. `cut`: it had no room to go on."""

    cut = False


def _answer(text: str, reason: Any) -> _Answer:
    """`reason` is why the model stopped, in the words of its service."""
    from .engines.reply_pipeline import held_back, is_length_truncated

    if ended_badly(reason):
        raise broken_off()
    if held_back(str(reason or "")):  # some say it with HTTP 200, and then what there is of the answer does not count either
        raise LLMHTTPError(200, json.dumps({"error": {"code": "content_filter"}}))
    answer = _Answer(_THINKING_RE.sub("", text).strip())
    answer.cut = is_length_truncated(str(reason or ""))
    return answer


def _chat_answer(data: dict[str, Any], model: str) -> _Answer:
    """From the services that answer like OpenAI. Some send an error as if it was an answer."""
    if (failed := error_in_stream(data, model)) is not None:
        raise failed
    choice = next(iter(data.get("choices") or []), None)
    if not isinstance(choice, dict):
        raise broken_off()
    return _answer(str((choice.get("message") or {}).get("content") or ""), choice.get("finish_reason"))


def _read_answer(raw_text: str) -> tuple[list[Any], bool]:
    """Everything in the lists of an answer, with whatever words around them, and whether a part of it is missing."""
    found: list[Any] = []
    text, at = raw_text or "", 0
    while (begins := _JSON_BEGINS_RE.search(text, at)) is not None:
        try:
            part, at = json.JSONDecoder().raw_decode(text, begins.start())
        except json.JSONDecodeError:
            return [], True
        if isinstance(part, dict):  # {"memories": [...]}, or only one of them without the list
            part = [part] if "content" in part else next((value for value in part.values() if isinstance(value, list)), [])
        found += part
    return found, not found and getattr(raw_text, "cut", False)


def was_cut_off(raw_text: str) -> bool:
    """Whether something of an answer is missing: "nothing worth remembering" looks different."""
    return _read_answer(raw_text)[1]


def parse_extracted_memories(raw_text: str, default_scope: str) -> list[dict[str, Any]]:
    """Safely extract structured memory dicts from an LLM JSON response."""
    parsed, _ = _read_answer(raw_text)
    results: list[dict[str, Any]] = []
    seen_keys: dict[str, dict[str, Any]] = {}
    only_hers = normalize_scope(default_scope)
    for item in parsed:
        if isinstance(item, str):
            content = item.strip()
            scope = only_hers
            kind: MemoryKind = "note"
            importance = 3
        elif isinstance(item, dict):
            content = str(item.get("content") or item.get("text") or "").strip()
            # What is only between the two of them must not become known to everybody because the model wrote her name in another way,
            # or left out for whom it is
            scope = "shared" if str(item.get("scope") or "").strip().lower() in ("shared", "global", "all") else only_hers
            kind = normalize_kind(str(item.get("kind") or "note"))
            try:
                importance = max(1, min(5, int(item.get("importance", 3))))
            except (TypeError, ValueError):
                importance = 3
        else:
            continue

        # Reject empty, overly tiny, or bloated entries
        if not 4 <= len(content) <= (240 if language_of(content) == "en" else 140):  # English takes more letters
            continue
        # Strip accidental leading bullets or brackets
        content = content.lstrip("-•*· ").strip()
        if len(content) < 4:
            continue
        key = _dedup_key(content)
        if not key:
            continue
        if key in seen_keys:  # some write a draft first. Said to be for her alone even once, it is.
            if scope == only_hers:
                seen_keys[key]["scope"] = only_hers
            continue
        seen_keys[key] = {
            "scope": scope,
            "kind": kind,
            "content": content,
            "importance": importance,
        }
    return list(seen_keys.values())[:3]


class MemoryStore:
    """Single-file SQLite long-term memory store (extensible to arbitrary characters & V2 embeddings)."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        on_corrupt: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._explicit_path = db_path
        self._on_corrupt = on_corrupt
        self._lock = threading.RLock()
        self._initialized_path: Path | None = None
        self._fts_available: bool = False
        self._corrupt_notices: list[dict[str, Any]] = []
        self._surviving_rows: list[dict[str, Any]] = []
        self._warn = RateLimitedWarn(logger, "memory.db")
        self._ensure_schema()

    def get_corrupt_notices(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(n) for n in self._corrupt_notices]

    def _quarantine_and_record(self, path: Path, exc: BaseException) -> Path | None:
        self._initialized_path = None
        self._fts_available = False
        backup = quarantine_corrupt_sqlite(path, exc, log=logger)
        if backup is not None:
            self._surviving_rows = read_surviving_rows(backup, "memories")
            notice = {
                "store": "memory",
                "label": tr("長期記憶資料庫"),
                "filename": path.name,
                "backup_filename": backup.name,
                "backup_path": str(backup),
                "detected_at": time.time(),
                "reason": sanitize_error_message(exc),
                "restored_rows": 0,
            }
            if not any(n.get("backup_path") == notice["backup_path"] for n in self._corrupt_notices):
                self._corrupt_notices.append(notice)
            if self._on_corrupt is not None:
                try:
                    self._on_corrupt(dict(notice))
                except Exception:
                    pass
        return backup

    @property
    def db_path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        if MEMORY_DB_PATH is not None:
            return MEMORY_DB_PATH
        return _config_mod.DATA_DIR / "memory.db"

    def _connect(self, *, enable_wal: bool = False) -> sqlite3.Connection:
        return connect_sqlite(self.db_path, enable_wal=enable_wal)

    def _restore_surviving_rows(self, conn: sqlite3.Connection) -> None:
        """Bring back what could still be read from a damaged file (see `_quarantine_and_record`)."""
        if self._surviving_rows:
            self._corrupt_notices[-1]["restored_rows"] = restore_rows(
                conn,
                "memories",
                self._surviving_rows,
                lambda r: isinstance(r["content"], str) and bool(r["content"].strip()) and bool(self._row_to_dict(r)),
            )

    def _init_schema_once(self, path: Path) -> None:
        conn = self._connect(enable_wal=True)
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope           TEXT NOT NULL DEFAULT 'shared',
                    kind            TEXT NOT NULL DEFAULT 'note',
                    content         TEXT NOT NULL,
                    importance      INTEGER NOT NULL DEFAULT 3,
                    source          TEXT NOT NULL DEFAULT 'manual',
                    embedding       BLOB,
                    embedding_model TEXT NOT NULL DEFAULT '',
                    created_at      REAL NOT NULL,
                    updated_at      REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_memories_scope_kind
                    ON memories (scope, kind, updated_at DESC);
                CREATE TABLE IF NOT EXISTS extract_progress (
                    profile_id  TEXT PRIMARY KEY,
                    last_msg_id TEXT NOT NULL,
                    updated_at  REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS extract_runs (
                    profile_id  TEXT PRIMARY KEY,
                    done_at     REAL NOT NULL DEFAULT 0,
                    failed_at   REAL NOT NULL DEFAULT 0,
                    error       TEXT NOT NULL DEFAULT ''
                );
                INSERT OR IGNORE INTO extract_runs (profile_id, done_at)
                    SELECT profile_id, updated_at FROM extract_progress;
                """
            )
            # Safe idempotent migration for V1 databases missing `embedding_model`
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
            if "embedding_model" not in cols:
                conn.execute("ALTER TABLE memories ADD COLUMN embedding_model TEXT NOT NULL DEFAULT ''")
            self._restore_surviving_rows(conn)
            # Probe primary memories table early so DB corruption is caught before FTS work
            mem_cnt = int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])

            # SQLite FTS5 trigram index for CJK + English hybrid lexical retrieval
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts "
                    "USING fts5(content, scope UNINDEXED, tokenize='trigram')"
                )
                conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('integrity-check')")
                fts_cnt = int(conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0])
                same = "SELECT COUNT(*) FROM memories m JOIN memories_fts f ON f.rowid = m.id WHERE f.content = m.content AND f.scope = m.scope"
                if mem_cnt != fts_cnt or mem_cnt != int(conn.execute(same).fetchone()[0]):  # it did not work for a while
                    conn.execute("DELETE FROM memories_fts")
                    conn.execute(
                        "INSERT INTO memories_fts (rowid, content, scope) "
                        "SELECT id, content, scope FROM memories"
                    )
                self._fts_available = True
            except sqlite3.DatabaseError as exc:
                msg_low = str(exc).lower()
                if "locked" in msg_low or "busy" in msg_low or is_sqlite_corrupt_error(exc):
                    raise
                logger.warning("SQLite FTS5 trigram unavailable, falling back to bigram lexical search: %s", exc)
                self._fts_available = False

            conn.commit()
            self._surviving_rows = []
            self._initialized_path = path
        finally:
            conn.close()

    def _ensure_schema(self, *, raise_on_error: bool = False) -> bool:
        with self._lock:
            path = self.db_path
            if self._initialized_path == path and path.exists():
                return True
            for attempt in range(2):
                try:
                    self._init_schema_once(path)
                    self._warn.mark_healthy()
                    return True
                except sqlite3.Error as exc:
                    if attempt == 0 and is_sqlite_corrupt_error(exc):
                        if self._quarantine_and_record(path, exc) is not None:
                            continue
                    if raise_on_error:
                        raise StoreUnavailableError(
                            tr("長期記憶資料庫暫時無法存取（{why}）", why=sanitize_error_message(exc))
                        ) from exc
                    self._warn.warn("init", exc)
                    return False
            return False

    def _run_db(
        self,
        action: str,
        fn: Callable[[sqlite3.Connection], _T],
        *,
        fallback: Callable[[], _T] | None = None,
        raise_on_error: bool = False,
    ) -> _T:
        with self._lock:
            path = self.db_path
            if not self._ensure_schema(raise_on_error=raise_on_error):
                if fallback is not None:
                    return fallback()
                raise StoreUnavailableError(tr("長期記憶資料庫暫時無法存取"))
            for attempt in range(2):
                conn: sqlite3.Connection | None = None
                try:
                    conn = self._connect()
                    result = fn(conn)
                    self._warn.mark_healthy()
                    return result
                except sqlite3.Error as exc:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
                    if attempt == 0 and is_sqlite_corrupt_error(exc):
                        if self._quarantine_and_record(path, exc) is not None:
                            if self._ensure_schema(raise_on_error=raise_on_error):
                                continue
                    if raise_on_error:
                        raise StoreUnavailableError(
                            tr("長期記憶資料庫暫時無法存取（{why}）", why=sanitize_error_message(exc))
                        ) from exc
                    self._warn.warn(action, exc)
                    if fallback is not None:
                        return fallback()
                    raise
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
            if fallback is not None:
                return fallback()
            raise StoreUnavailableError(tr("長期記憶資料庫暫時無法存取"))

    def _sync_fts_upsert(self, conn: sqlite3.Connection, mem_id: int, content: str, scope: str) -> None:
        if not self._fts_available:
            return
        try:
            conn.execute("DELETE FROM memories_fts WHERE rowid = ?", (mem_id,))
            conn.execute(
                "INSERT INTO memories_fts (rowid, content, scope) VALUES (?, ?, ?)",
                (mem_id, content, scope),
            )
        except sqlite3.DatabaseError as exc:
            if is_sqlite_corrupt_error(exc):
                raise

    def _sync_fts_delete(self, conn: sqlite3.Connection, mem_id: int) -> None:
        """The index has the words in it as well. While they cannot be taken out there, nothing may say that they are gone."""
        if not self._fts_available and conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'memories_fts'").fetchone() is None:
            return
        try:
            conn.execute("DELETE FROM memories_fts WHERE rowid = ?", (mem_id,))
        except sqlite3.DatabaseError as exc:  # one that failed at the start still has the words (C-63)
            if self._fts_available or not re.search(r"no such (?:module|tokenizer)", str(exc)):
                raise
            logger.warning("This SQLite cannot open the index of the memories. It is made anew by one that can: %s", exc)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        emb_model = ""
        if "embedding_model" in row.keys():
            emb_model = str(row["embedding_model"] or "")
        return {
            "id": int(row["id"]),
            "scope": str(row["scope"]),
            "kind": str(row["kind"]),
            "content": str(row["content"]),
            "importance": int(row["importance"]),
            "source": str(row["source"]),
            "has_embedding": row["embedding"] is not None,
            "embedding_model": emb_model,
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def list_memories(
        self,
        *,
        scope: str | None = None,
        kind: str | None = None,
        query: str | None = None,
        limit: int | None = 200,
        raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        """With `limit=None` all of them."""
        clauses: list[str] = []
        params: list[Any] = []
        if scope and scope != "all":
            clauses.append("scope = ?")
            params.append(normalize_scope(scope))
        if kind and kind != "all":
            clauses.append("kind = ?")
            params.append(normalize_kind(kind))
        if query and query.strip():
            clauses.append("LOWER(content) LIKE ?")
            params.append(f"%{query.strip().lower()}%")

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            "SELECT id, scope, kind, content, importance, source, embedding, embedding_model, created_at, updated_at "
            f"FROM memories {where} "
            "ORDER BY CASE WHEN kind = 'core' THEN 0 ELSE 1 END, importance DESC, updated_at DESC "
            "LIMIT ?"
        )
        params.append(-1 if limit is None else max(1, min(limit, 500)))
        return self._run_db(
            "list_memories",
            lambda conn: [self._row_to_dict(r) for r in conn.execute(sql, params).fetchall()],
            fallback=None if raise_on_error else list,
            raise_on_error=raise_on_error,
        )

    def get_memory(self, mem_id: int) -> dict[str, Any] | None:
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT id, scope, kind, content, importance, source, embedding, embedding_model, created_at, updated_at "
                "FROM memories WHERE id = ?",
                (mem_id,),
            ).fetchone()
            return self._row_to_dict(row) if row else None

        return self._run_db("get_memory", _op, fallback=lambda: None)

    def add_memory(
        self,
        content: str,
        *,
        scope: str = "shared",
        kind: str = "note",
        importance: int = 3,
        source: str = "manual",
        embedding: bytes | None = None,
        embedding_model: str = "",
        semantic_dedup_threshold: float = 0.0,
        found_by: str = "",
    ) -> tuple[dict[str, Any], bool]:
        """Insert a memory or refresh an existing exact/semantic duplicate in the same scope. What was written by hand is
        never changed by what was found in a conversation. `found_by`: whose conversation that was. The same sentence is not
        kept both for her alone and for everybody: only for her, unless somebody wrote it down for everybody (C-63).

        Returns (item_dict, created_new_bool).
        """
        clean = (content or "").strip()
        if not clean:
            raise ValueError(tr("請輸入記憶內容"))
        norm_src = "auto" if source == "auto" else "manual"
        if len(clean) > MEMORY_MAX_CHARS:
            if norm_src == "manual":
                raise ValueError(tr("記憶內容最多 {n} 個字元", n=MEMORY_MAX_CHARS))
            clean = clean[:MEMORY_MAX_CHARS].rstrip()

        norm_scope = normalize_scope(scope)
        norm_kind = normalize_kind(kind)
        clamped_imp = max(1, min(5, int(importance)))
        emb_blob = embedding if (embedding and len(embedding) % 4 == 0) else None
        emb_model = (embedding_model or "").strip() if emb_blob is not None else ""
        now = time.time()
        new_key = _dedup_key(clean)
        hers = normalize_scope(found_by) if norm_src == "auto" else "shared"

        def _op(conn: sqlite3.Connection) -> tuple[dict[str, Any], bool]:
            def rows_of(some_scope: str) -> list[sqlite3.Row]:
                return conn.execute(
                    "SELECT id, scope, kind, content, importance, source, embedding, embedding_model, created_at, updated_at "
                    "FROM memories WHERE scope = ?",
                    (some_scope,),
                ).fetchall()

            existing_rows = rows_of(norm_scope)
            became_private = False
            if hers != "shared" and norm_scope in ("shared", hers):
                here = any(_dedup_key(row["content"]) == new_key for row in existing_rows)
                for row in rows_of("shared" if norm_scope == hers else hers):
                    if _dedup_key(row["content"]) != new_key:
                        continue
                    if norm_scope == "shared" or row["source"] == "manual":
                        if here:
                            continue
                        return self._row_to_dict(row), False
                    if here:
                        conn.execute("DELETE FROM memories WHERE id = ?", (row["id"],))
                        self._sync_fts_delete(conn, int(row["id"]))
                    else:
                        conn.execute("UPDATE memories SET scope = ? WHERE id = ?", (hers, row["id"]))
                    here = became_private = True
                if became_private:
                    existing_rows = rows_of(norm_scope)
            told = {"became_private": True} if became_private else {}

            # 1) Exact normalized-key deduplication (V1 fast path)
            for row in existing_rows:
                if _dedup_key(row["content"]) == new_key:
                    if norm_src == "auto" and row["source"] == "manual":
                        conn.commit()
                        return {**self._row_to_dict(row), **told}, False
                    merged_kind = "core" if (row["kind"] == "core" or norm_kind == "core") else "note"
                    merged_imp = max(int(row["importance"]), clamped_imp)
                    if emb_blob is not None:
                        conn.execute(
                            "UPDATE memories SET content = ?, kind = ?, importance = ?, source = ?, embedding = ?, embedding_model = ?, updated_at = ? WHERE id = ?",
                            (clean, merged_kind, merged_imp, norm_src, emb_blob, emb_model, now, row["id"]),
                        )
                    else:
                        conn.execute(
                            "UPDATE memories SET content = ?, kind = ?, importance = ?, source = ?, updated_at = ? WHERE id = ?",
                            (clean, merged_kind, merged_imp, norm_src, now, row["id"]),
                        )
                    self._sync_fts_upsert(conn, int(row["id"]), clean, norm_scope)
                    conn.commit()
                    updated = conn.execute(
                        "SELECT id, scope, kind, content, importance, source, embedding, embedding_model, created_at, updated_at "
                        "FROM memories WHERE id = ?",
                        (row["id"],),
                    ).fetchone()
                    return {**self._row_to_dict(updated), **told}, False

            # 2) Semantic vector deduplication (V2): merge near-duplicate memories in the same scope
            if emb_blob is not None and semantic_dedup_threshold > 0.0 and existing_rows:
                cand_rows: list[sqlite3.Row] = []
                cand_blobs: list[bytes] = []
                for row in existing_rows:
                    r_blob = row["embedding"]
                    if not r_blob or len(r_blob) != len(emb_blob):
                        continue
                    if norm_src == "auto" and row["source"] == "manual":
                        continue  # alike is not the same: both are kept
                    r_model = str(row["embedding_model"] or "")
                    if emb_model and r_model and r_model != emb_model:
                        continue
                    cand_rows.append(row)
                    cand_blobs.append(bytes(r_blob))
                if cand_blobs:
                    sims = batch_cosine_similarities(emb_blob, cand_blobs)
                    new_neg = _extract_negation_markers(clean)
                    ranked_indices = sorted(
                        (i for i, sim in enumerate(sims) if sim >= semantic_dedup_threshold),
                        key=lambda i: sims[i],
                        reverse=True,
                    )
                    dup_row: sqlite3.Row | None = None
                    best_sim = 0.0
                    for cand_idx in ranked_indices:
                        cand_row = cand_rows[cand_idx]
                        cand_sim = sims[cand_idx]
                        # In 「不要，停下」 and 「不要停下」 only the pause tells what is not wanted
                        if _may_be_opposite(clean, str(cand_row["content"])) or (new_neg and _dedup_key(cand_row["content"]).replace(",", "") == new_key.replace(",", "")):
                            logger.info(
                                "Semantic dedup skipped due to negation mismatch (memory #%d, sim=%.3f, scope=%s)",
                                int(cand_row["id"]),
                                cand_sim,
                                norm_scope,
                            )
                            continue
                        dup_row = cand_row
                        best_sim = cand_sim
                        break
                    if dup_row is not None:
                        merged_kind = "core" if (dup_row["kind"] == "core" or norm_kind == "core") else "note"
                        merged_imp = max(int(dup_row["importance"]), clamped_imp)
                        old_content = str(dup_row["content"])
                        use_new = norm_src == "manual" or len(clean) >= int(len(old_content) * 0.8)
                        final_content = clean if use_new else old_content
                        final_emb = emb_blob if use_new else bytes(dup_row["embedding"])
                        final_model = emb_model if use_new else str(dup_row["embedding_model"] or emb_model)
                        conn.execute(
                            "UPDATE memories SET content = ?, kind = ?, importance = ?, source = ?, embedding = ?, embedding_model = ?, updated_at = ? WHERE id = ?",
                            (final_content, merged_kind, merged_imp, norm_src, final_emb, final_model, now, dup_row["id"]),
                        )
                        if final_content != old_content:
                            self._sync_fts_upsert(conn, int(dup_row["id"]), final_content, norm_scope)
                        conn.commit()
                        logger.info(
                            "Semantic dedup merged memory #%d (sim=%.3f, scope=%s)",
                            int(dup_row["id"]),
                            best_sim,
                            norm_scope,
                        )
                        updated = conn.execute(
                            "SELECT id, scope, kind, content, importance, source, embedding, embedding_model, created_at, updated_at "
                            "FROM memories WHERE id = ?",
                            (dup_row["id"],),
                        ).fetchone()
                        d = self._row_to_dict(updated)
                        d["semantic_merged"] = True
                        d["semantic_similarity"] = round(float(best_sim), 3)
                        return d, False

            cur = conn.execute(
                "INSERT INTO memories (scope, kind, content, importance, source, embedding, embedding_model, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (norm_scope, norm_kind, clean, clamped_imp, norm_src, emb_blob, emb_model, now, now),
            )
            new_id = int(cur.lastrowid)
            self._sync_fts_upsert(conn, new_id, clean, norm_scope)
            conn.commit()
            row = conn.execute(
                "SELECT id, scope, kind, content, importance, source, embedding, embedding_model, created_at, updated_at "
                "FROM memories WHERE id = ?",
                (new_id,),
            ).fetchone()
            return self._row_to_dict(row), True

        return self._run_db("add_memory", _op, raise_on_error=True)

    def update_memory(
        self,
        mem_id: int,
        *,
        content: str | None = None,
        scope: str | None = None,
        kind: str | None = None,
        importance: int | None = None,
    ) -> dict[str, Any] | None:
        if content is not None and not content.strip():
            raise ValueError(tr("請輸入記憶內容"))
        if content is not None and len(content.strip()) > MEMORY_MAX_CHARS:
            raise ValueError(tr("記憶內容最多 {n} 個字元", n=MEMORY_MAX_CHARS))

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            cur_row = conn.execute(
                "SELECT id, scope, kind, content, importance, source, embedding, embedding_model, created_at, updated_at "
                "FROM memories WHERE id = ?",
                (mem_id,),
            ).fetchone()
            if cur_row is None:
                return None
            new_content = cur_row["content"]
            clear_embedding = False
            if content is not None:
                new_content = content.strip()
                if new_content != cur_row["content"]:
                    clear_embedding = True
            new_scope = normalize_scope(scope) if scope is not None else cur_row["scope"]
            new_kind = normalize_kind(kind) if kind is not None else cur_row["kind"]
            new_imp = max(1, min(5, int(importance))) if importance is not None else int(cur_row["importance"])
            now = time.time()
            if clear_embedding:
                conn.execute(
                    "UPDATE memories SET content = ?, scope = ?, kind = ?, importance = ?, source = 'manual', embedding = NULL, embedding_model = '', updated_at = ? "
                    "WHERE id = ?",
                    (new_content, new_scope, new_kind, new_imp, now, mem_id),
                )
            else:
                conn.execute(
                    "UPDATE memories SET content = ?, scope = ?, kind = ?, importance = ?, updated_at = ? WHERE id = ?",
                    (new_content, new_scope, new_kind, new_imp, now, mem_id),
                )
            if new_content != cur_row["content"] or new_scope != cur_row["scope"]:
                self._sync_fts_upsert(conn, mem_id, new_content, new_scope)
            conn.commit()
            row = conn.execute(
                "SELECT id, scope, kind, content, importance, source, embedding, embedding_model, created_at, updated_at "
                "FROM memories WHERE id = ?",
                (mem_id,),
            ).fetchone()
            return self._row_to_dict(row) if row else None

        return self._run_db("update_memory", _op, raise_on_error=True)

    def set_embedding(self, mem_id: int, embedding: bytes, embedding_model: str, *, of: str) -> bool:
        """Persist a pre-normalized float32 embedding blob for an existing memory row, unless it says something else than `of` by now."""
        if not embedding or len(embedding) % 4 != 0:
            return False

        def _op(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                "UPDATE memories SET embedding = ?, embedding_model = ? WHERE id = ? AND content = ?",
                (embedding, (embedding_model or "").strip(), mem_id, of),
            )
            conn.commit()
            return cur.rowcount > 0

        return self._run_db("set_embedding", _op, fallback=lambda: False)

    def list_needing_embedding(self, target_model: str, *, force_all: bool = False) -> list[dict[str, Any]]:
        """Return memory rows lacking an embedding for `target_model` (or all rows if `force_all`)."""
        t_mod = (target_model or "").strip()

        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if force_all or not t_mod:
                rows = conn.execute("SELECT id, content, scope FROM memories ORDER BY id ASC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, content, scope FROM memories "
                    "WHERE embedding IS NULL OR embedding_model != ? "
                    "ORDER BY id ASC",
                    (t_mod,),
                ).fetchall()
            return [{"id": int(r["id"]), "content": str(r["content"]), "scope": str(r["scope"])} for r in rows]

        return self._run_db("list_needing_embedding", _op, fallback=list)

    def rebuild_fts(self) -> int:
        """Rebuild the SQLite FTS5 trigram index from the primary `memories` table."""

        def _op(conn: sqlite3.Connection) -> int:
            if not self._fts_available:
                return 0
            conn.execute("DELETE FROM memories_fts")
            conn.execute(
                "INSERT INTO memories_fts (rowid, content, scope) "
                "SELECT id, content, scope FROM memories"
            )
            cnt = int(conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0])
            conn.commit()
            return cnt

        return self._run_db("rebuild_fts", _op, raise_on_error=True)

    def delete_memory(self, mem_id: int) -> bool:
        def _op(conn: sqlite3.Connection) -> bool:
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (mem_id,))
            self._sync_fts_delete(conn, mem_id)
            conn.commit()
            return cur.rowcount > 0

        return self._run_db("delete_memory", _op, raise_on_error=True)

    def count_private(self, profile_id: str) -> int:
        """How many memories only this character knows."""
        scope = normalize_scope(profile_id)
        if scope == "shared":
            return 0  # her id is one of the words for everybody, from a time when that was not noticed (C-53)

        def _op(conn: sqlite3.Connection) -> int:
            return int(conn.execute("SELECT COUNT(*) FROM memories WHERE scope = ?", (scope,)).fetchone()[0])

        return self._run_db("count_private", _op, raise_on_error=True)

    def forget(self, profile_id: str, with_it: Callable[[], None] = lambda: None) -> None:
        """Removes what only this character knows. What everybody knows stays. `with_it` is done when nothing but saving is
        left to do here. When it fails, nothing is forgotten."""
        scope = normalize_scope(profile_id)

        def _op(conn: sqlite3.Connection) -> None:
            ids = [int(r["id"]) for r in conn.execute("SELECT id FROM memories WHERE scope = ? AND scope != 'shared'", (scope,))]
            conn.execute("DELETE FROM memories WHERE scope = ? AND scope != 'shared'", (scope,))
            for mem_id in ids:
                self._sync_fts_delete(conn, mem_id)
            conn.execute("DELETE FROM extract_progress WHERE profile_id = ?", (profile_id,))
            conn.execute("DELETE FROM extract_runs WHERE profile_id = ?", (profile_id,))
            with_it()
            conn.commit()

        self._run_db("forget", _op, raise_on_error=True)

    def extract_progress(self, profile_id: str) -> str:
        """The last message of this character that was read for memories ("" when there is no record)."""

        def _op(conn: sqlite3.Connection) -> str:
            row = conn.execute(
                "SELECT last_msg_id FROM extract_progress WHERE profile_id = ?", (profile_id,)
            ).fetchone()
            return str(row["last_msg_id"]) if row is not None else ""

        return self._run_db("read extract progress", _op, fallback=lambda: "")

    def save_extract_progress(self, profile_id: str, msg_id: str) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO extract_progress (profile_id, last_msg_id, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(profile_id) DO UPDATE SET last_msg_id = excluded.last_msg_id, updated_at = excluded.updated_at",
                (profile_id, msg_id, time.time()),
            )
            conn.commit()

        self._run_db("save extract progress", _op, fallback=lambda: None)

    def save_extract_run(self, profile_id: str, error: str = "") -> None:
        """When the conversation with this character was last gone through, or why that did not work."""
        column = "failed_at" if error else "done_at"

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                f"INSERT INTO extract_runs (profile_id, {column}, error) VALUES (?, ?, ?) "
                f"ON CONFLICT(profile_id) DO UPDATE SET {column} = excluded.{column}, error = excluded.error",
                (profile_id, time.time(), error),
            )
            conn.commit()

        self._run_db("save extract run", _op, fallback=lambda: None)

    def forget_failed_run(self, profile_id: str) -> None:
        """The conversation that could not be gone through is gone."""

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("UPDATE extract_runs SET failed_at = 0, error = '' WHERE profile_id = ?", (profile_id,))
            conn.commit()

        self._run_db("forget failed extract run", _op, fallback=lambda: None)

    def stats(self, *, active_embedding_model: str = "") -> dict[str, Any]:
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            total = int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
            core = int(conn.execute("SELECT COUNT(*) FROM memories WHERE kind = 'core'").fetchone()[0])
            if active_embedding_model:
                embedded = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM memories WHERE embedding IS NOT NULL AND embedding_model = ?",
                        (active_embedding_model,),
                    ).fetchone()[0]
                )
            else:
                embedded = int(
                    conn.execute("SELECT COUNT(*) FROM memories WHERE embedding IS NOT NULL").fetchone()[0]
                )
            by_scope_rows = conn.execute(
                "SELECT scope, COUNT(*) AS cnt FROM memories GROUP BY scope"
            ).fetchall()
            by_scope = {str(r["scope"]): int(r["cnt"]) for r in by_scope_rows}
            core_by_scope = {
                str(r["scope"]): int(r["cnt"])
                for r in conn.execute("SELECT scope, COUNT(*) AS cnt FROM memories WHERE kind = 'core' GROUP BY scope")
            }
            runs = {
                str(r["profile_id"]): {"done_at": float(r["done_at"]), "failed_at": float(r["failed_at"]), "error": str(r["error"])}
                for r in conn.execute("SELECT profile_id, done_at, failed_at, error FROM extract_runs")
            }
            return {
                "total": total,
                "core": core,
                "embedded": embedded,
                "fts_enabled": self._fts_available,
                "embedding_model": active_embedding_model,
                "by_scope": by_scope,
                "core_by_scope": core_by_scope,
                "runs": runs,
            }

        return self._run_db(
            "stats",
            _op,
            fallback=lambda: {
                "total": 0,
                "core": 0,
                "embedded": 0,
                "fts_enabled": False,
                "embedding_model": active_embedding_model,
                "by_scope": {},
                "core_by_scope": {},
                "runs": {},
                "degraded": True,
            },
        )

    def export_all(self) -> list[dict[str, Any]]:
        """For a backup: every one of them, or an error. A backup that lacks something would only be noticed when it is needed."""
        return self.list_memories(limit=None, raise_on_error=True)

    def count_visible(self, profile_id: str) -> int:
        """Count memories visible to `profile_id` ('shared' + character-specific scope)."""
        pid = normalize_scope(profile_id)
        return self._run_db(
            "count_visible",
            lambda conn: int(
                conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE scope IN ('shared', ?)",
                    (pid,),
                ).fetchone()[0]
            ),
            fallback=lambda: 0,
        )

    def _visible(self, conn: sqlite3.Connection, pid: str, limit: int) -> tuple[list[dict[str, Any]], list[sqlite3.Row], int]:
        """The pinned memories that go along, all the others in order, and how many places there are for those. However many
        are pinned, some places are left: one of the others can be the very answer to what was asked."""
        rows = conn.execute(
            "SELECT id, scope, kind, content, importance, source, embedding, embedding_model, created_at, updated_at "
            "FROM memories WHERE scope IN ('shared', ?) "
            "ORDER BY CASE WHEN kind = 'core' THEN 0 ELSE 1 END, "
            "CASE WHEN scope = ? THEN 0 ELSE 1 END, importance DESC, updated_at DESC",
            (pid, pid),
        ).fetchall()
        core = [self._row_to_dict(r) for r in rows if r["kind"] == "core"][: max_pinned_memories(limit)]
        return core, [r for r in rows if r["kind"] != "core"], max(limit - len(core), min(8, limit // 3))

    def get_for_profile(self, profile_id: str, max_items: int = 24) -> list[dict[str, Any]]:
        """Fetch memories visible to `profile_id` ('shared' + character-specific), core-first."""
        pid = normalize_scope(profile_id)
        limit = max(1, min(int(max_items), 60))

        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            core, note_rows, places = self._visible(conn, pid, limit)
            return core + [self._row_to_dict(r) for r in note_rows[:places]]

        return self._run_db("get_for_profile", _op, fallback=list)

    def _fts_rank_map(
        self,
        conn: sqlite3.Connection,
        query_text: str,
        *,
        allowed_scopes: tuple[str, ...] | None = None,
    ) -> dict[int, int]:
        """Query FTS5 trigram BM25 and return `{memory_id: 1-based rank}`."""
        if not self._fts_available:
            return {}
        fts_expr = _build_fts5_trigram_query(query_text)
        if not fts_expr:
            return {}

        try:
            if allowed_scopes:
                placeholders = ",".join("?" for _ in allowed_scopes)
                rows = conn.execute(
                    f"SELECT rowid FROM memories_fts "
                    f"WHERE memories_fts MATCH ? AND scope IN ({placeholders}) "
                    f"ORDER BY bm25(memories_fts) ASC LIMIT 100",
                    (fts_expr, *allowed_scopes),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT rowid FROM memories_fts WHERE memories_fts MATCH ? "
                    "ORDER BY bm25(memories_fts) ASC LIMIT 100",
                    (fts_expr,),
                ).fetchall()
            return {int(r["rowid"]): rank for rank, r in enumerate(rows, start=1)}
        except sqlite3.DatabaseError as exc:
            if is_sqlite_corrupt_error(exc):
                raise
            logger.debug("FTS5 MATCH skipped: %s", what_failed(exc))
            return {}

    def _rank_rows_hybrid(
        self,
        conn: sqlite3.Connection,
        rows: list[sqlite3.Row],
        *,
        query_text: str,
        query_embedding: bytes | None = None,
        embedding_model: str = "",
        preferred_scope: str = "",
        allowed_scopes: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        """Rank candidate rows via Reciprocal Rank Fusion (Vector Cosine + FTS5/Bigram + Importance/Recency)."""
        if not rows:
            return []

        now = time.time()
        vec_sims: dict[int, float] = {}
        vec_ranks: dict[int, int] = {}
        if query_embedding and len(query_embedding) % 4 == 0:
            q_len = len(query_embedding)
            vec_ids: list[int] = []
            vec_blobs: list[bytes] = []
            for r in rows:
                b = r["embedding"]
                if not b or len(b) != q_len:
                    continue
                rm = str(r["embedding_model"] or "")
                if embedding_model and rm and rm != embedding_model:
                    continue
                vec_ids.append(int(r["id"]))
                vec_blobs.append(bytes(b))
            if vec_blobs:
                sims = batch_cosine_similarities(query_embedding, vec_blobs)
                scored_vec: list[tuple[int, float]] = []
                for mid, sim in zip(vec_ids, sims):
                    vec_sims[mid] = sim
                    if sim >= 0.22:
                        scored_vec.append((mid, sim))
                scored_vec.sort(key=lambda pair: pair[1], reverse=True)
                for rank, (mid, _) in enumerate(scored_vec, start=1):
                    vec_ranks[mid] = rank

        fts_ranks = self._fts_rank_map(conn, query_text, allowed_scopes=allowed_scopes)
        q_tokens = _extract_lexical_tokens(query_text)
        lex_scores: dict[int, float] = {}
        for r in rows:
            mid = int(r["id"])
            ov = _lexical_overlap_score(q_tokens, str(r["content"]))
            if mid in fts_ranks:
                fts_bonus = 1.0 / (1.0 + 0.15 * (fts_ranks[mid] - 1))
                lex_scores[mid] = min(1.0, max(ov, 0.55 * fts_bonus + 0.45 * ov))
            elif ov > 0.0:
                lex_scores[mid] = ov

        lex_ordered = sorted(lex_scores.items(), key=lambda pair: pair[1], reverse=True)
        lex_ranks = {mid: rank for rank, (mid, _) in enumerate(lex_ordered, start=1)}

        prior_scored: list[tuple[int, float]] = []
        for r in rows:
            mid = int(r["id"])
            age_days = max(0.0, (now - float(r["updated_at"])) / 86400.0)
            recency = 1.0 / (1.0 + age_days / 14.0)
            imp_norm = max(1, min(5, int(r["importance"]))) / 5.0
            scope_boost = 0.08 if (preferred_scope and str(r["scope"]) == preferred_scope) else 0.0
            prior_scored.append((mid, imp_norm * 0.65 + recency * 0.35 + scope_boost))
        prior_scored.sort(key=lambda pair: pair[1], reverse=True)
        prior_ranks = {mid: rank for rank, (mid, _) in enumerate(prior_scored, start=1)}

        rrf_k = 60.0
        ranked: list[tuple[float, dict[str, Any]]] = []
        for r in rows:
            mid = int(r["id"])
            r_vec = vec_ranks.get(mid)
            r_lex = lex_ranks.get(mid)
            r_pri = prior_ranks.get(mid, len(rows))

            score = 0.22 / (rrf_k + r_pri)
            if r_vec is not None:
                score += 1.00 / (rrf_k + r_vec)
            if r_lex is not None:
                score += 0.75 / (rrf_k + r_lex)

            if r_vec is not None and r_lex is not None:
                matched_by = "hybrid"
            elif r_vec is not None:
                matched_by = "vector"
            elif r_lex is not None:
                matched_by = "fts"
            else:
                matched_by = "recent"

            item = self._row_to_dict(r)
            item["rrf_score"] = round(score, 5)
            item["vec_sim"] = round(vec_sims[mid], 3) if mid in vec_sims else None
            item["lex_score"] = round(lex_scores[mid], 3) if mid in lex_scores else 0.0
            item["matched_by"] = matched_by
            ranked.append((score, item))

        ranked.sort(key=lambda pair: (pair[0], pair[1]["importance"], pair[1]["updated_at"]), reverse=True)
        return [item for _, item in ranked]

    def search_hybrid(
        self,
        query_text: str,
        *,
        scope: str | None = None,
        profile_id: str | None = None,
        query_embedding: bytes | None = None,
        embedding_model: str = "",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Hybrid vector + FTS5 semantic search across memories (for Web UI testing & debugging)."""
        cap = max(1, min(int(limit), 100))

        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            allowed_scopes: tuple[str, ...] | None = None
            preferred_scope = ""
            if profile_id:
                pid = normalize_scope(profile_id)
                allowed_scopes = ("shared", pid)
                preferred_scope = pid
                rows = conn.execute(
                    "SELECT id, scope, kind, content, importance, source, embedding, embedding_model, created_at, updated_at "
                    "FROM memories WHERE scope IN ('shared', ?)",
                    (pid,),
                ).fetchall()
            elif scope and scope != "all":
                ns = normalize_scope(scope)
                allowed_scopes = (ns,)
                rows = conn.execute(
                    "SELECT id, scope, kind, content, importance, source, embedding, embedding_model, created_at, updated_at "
                    "FROM memories WHERE scope = ?",
                    (ns,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, scope, kind, content, importance, source, embedding, embedding_model, created_at, updated_at "
                    "FROM memories"
                ).fetchall()

            ranked = self._rank_rows_hybrid(
                conn,
                rows,
                query_text=query_text,
                query_embedding=query_embedding,
                embedding_model=embedding_model,
                preferred_scope=preferred_scope,
                allowed_scopes=allowed_scopes,
            )
            return ranked[:cap]

        return self._run_db("search_hybrid", _op, fallback=list)

    def retrieve_for_profile(
        self,
        profile_id: str,
        *,
        query_text: str = "",
        query_embedding: bytes | None = None,
        embedding_model: str = "",
        max_items: int = 24,
        retrieval_mode: str = "hybrid",
    ) -> list[dict[str, Any]]:
        """Fetch memories for prompt injection: core memories guaranteed + Hybrid RRF for remaining notes."""
        pid = normalize_scope(profile_id)
        limit = max(1, min(int(max_items), 60))
        use_hybrid = (retrieval_mode == "hybrid") and bool((query_text or "").strip())

        if not use_hybrid:
            return self.get_for_profile(pid, max_items=limit)

        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            selected_core, note_rows, rem_slots = self._visible(conn, pid, limit)
            if len(note_rows) <= rem_slots:
                return selected_core + [self._row_to_dict(r) for r in note_rows]

            ranked_notes = self._rank_rows_hybrid(
                conn,
                note_rows,
                query_text=query_text,
                query_embedding=query_embedding,
                embedding_model=embedding_model,
                preferred_scope=pid,
                allowed_scopes=("shared", pid),
            )
            return selected_core + ranked_notes[:rem_slots]

        return self._run_db("retrieve_for_profile", _op, fallback=list)

    def build_prompt_block(
        self,
        profile_id: str,
        *,
        profile_name: str = "",
        max_items: int = 24,
        query_text: str = "",
        query_embedding: bytes | None = None,
        embedding_model: str = "",
        retrieval_mode: str = "hybrid",
    ) -> str:
        """Format long-term memories into a concise, model-agnostic system prompt block."""
        items = self.retrieve_for_profile(
            profile_id,
            query_text=query_text,
            query_embedding=query_embedding,
            embedding_model=embedding_model,
            max_items=max_items,
            retrieval_mode=retrieval_mode,
        )
        if not items:
            return ""
        shared_lines = [f"- {m['content']}" for m in items if m["scope"] == "shared"]
        char_lines = [f"- {m['content']}" for m in items if m["scope"] != "shared"]

        parts: list[str] = [
            "【關於主人的長期記憶（背景事實參考：僅在話題直接相關或主人主動問起時才自然引用；回答簡短提問時切勿硬塞無關的地點、飲料或喜好，也不要說「根據記憶庫」）】"
        ]
        if shared_lines:
            parts.extend(shared_lines)
        if char_lines:
            label = f"與「{profile_name}」的專屬回憶" if profile_name else "專屬回憶"
            parts.append(f"（{label}）")
            parts.extend(char_lines)
        return "\n".join(parts)


_EXTRACT_BATCH_SIZE = 8
_CUT_OFF_TRIES = 3
_EXTRACT_CONTEXT_MSGS = 2
# What is remembered stands on the page 「長期記憶」, so it is written in the language of the pages.
_ONE_SENTENCE = {"zh-CN": "精簡簡體中文單句（10~40字）", "en": "one concise sentence in English (at most 25 words)"}


def _may_ask_again(resp: httpx.Response) -> bool:
    """Whether another form of the same request can help. Not when it is about the content: that would only be sent once more."""
    return resp.status_code in (400, 422) and not refused_for_content(resp.text)


def _refused_by_its_rules(exc: BaseException) -> bool:
    """The service says that this is about the content. So it does work, however many parts it refuses one after the other."""
    from .engines.reply_pipeline import blocked_by_gemini

    said = exc.response.text if isinstance(exc, httpx.HTTPStatusError) else getattr(exc, "body", "")
    if isinstance(said, dict):  # from Google's package
        error = said.get("error")
        return isinstance(error, dict) and blocked_by_gemini(error.get("code"))
    return isinstance(said, str) and refused_for_content(said)


def _text_was_refused(exc: BaseException) -> bool:
    """The model service works but does not take this text (content rules, too long). Asking again changes nothing."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    return status in (400, 413, 422) or _refused_by_its_rules(exc)  # OpenRouter and xAI: with 403, as if the key was wrong


class MemoryExtractor:
    """Idle-debounced background memory extractor that never blocks live watch voice chat."""

    def __init__(
        self,
        store: MemoryStore,
        get_settings: Callable[[], GatewaySettings],
        get_profile: Callable[[str], Any],
        get_history: Callable[[str], list[dict[str, Any]]],
        on_memories_added: Callable[[list[dict[str, Any]], dict[str, Any]], Any] | None = None,
        on_run_saved: Callable[[], Any] | None = None,
        describe_error: Callable[[Exception], str] = str,
        model_mgr: Any = None,
        embedder: EmbeddingClient | None = None,
    ) -> None:
        self._store = store
        self._get_settings = get_settings
        self._get_profile = get_profile
        self._get_history = get_history
        self._on_memories_added = on_memories_added
        self._on_run_saved = on_run_saved
        self._describe_error = describe_error
        self._model_mgr = model_mgr
        self._embedder = embedder
        self._pending_tasks: dict[str, asyncio.Task] = {}
        self._extract_locks: dict[str, asyncio.Lock] = {}
        self._last_extracted_msg_id: dict[str, str] = {}
        # by character: how often the answer to a batch was not complete, for the batches that are not read yet
        self._cut_off: dict[str, dict[tuple[str, ...], int]] = {}
        self._schedule_gen: dict[str, int] = {}
        self._asked_for: dict[str, asyncio.Task[dict[str, Any]]] = {}  # runs somebody waits for
        self._started_at = time.time()

    def _resolve_model_profile(self, profile: Any) -> Any:
        if self._model_mgr is None or profile is None:
            return None
        try:
            return self._model_mgr.resolve_for_character(profile)
        except Exception:
            return None

    def _lock_for(self, profile_id: str) -> asyncio.Lock:
        lock = self._extract_locks.get(profile_id)
        if lock is None:
            lock = asyncio.Lock()
            self._extract_locks[profile_id] = lock
        return lock

    def _wanted(self) -> bool:
        """Whether conversations are to be read without being asked. It can be switched off at any moment, also while one is being read."""
        s = self._get_settings()
        return bool(s.memory_enabled and s.memory_auto_extract)

    def schedule(self, profile_id: str) -> None:
        """Schedule a debounced extraction after the user pauses chatting."""
        self._schedule_gen[profile_id] = self._schedule_gen.get(profile_id, 0) + 1
        s = self._get_settings()
        if not self._wanted():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        old = self._pending_tasks.get(profile_id)
        if old and not old.done():
            old.cancel()
        delay = max(5, int(s.memory_extract_delay_sec))
        self._pending_tasks[profile_id] = loop.create_task(self._debounced_run(profile_id, delay))

    def forget(self, profile_id: str) -> None:
        task = self._pending_tasks.pop(profile_id, None)
        if task is not None:
            task.cancel()
        self._asked_for.pop(profile_id, None)  # another one with her id does not wait for it
        self._last_extracted_msg_id.pop(profile_id, None)
        self._cut_off.pop(profile_id, None)

    def on_cleared(self, profile_id: str) -> None:
        """The conversation was cleared: nobody waits for what is being read from it right now, and it cannot fail any more."""
        self._asked_for.pop(profile_id, None)
        self._store.forget_failed_run(profile_id)

    def cancel_all(self) -> None:
        for task in list(self._pending_tasks.values()):
            if not task.done():
                task.cancel()
        self._pending_tasks.clear()

    async def _debounced_run(self, profile_id: str, delay_sec: int) -> None:
        try:
            await asyncio.sleep(delay_sec)
            if self._wanted():
                await self.extract_recent(profile_id, force=False)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("Background memory extract skipped (%s): %s", profile_id, what_failed(exc))

    def _build_extraction_prompt(
        self,
        profile_id: str,
        profile_name: str,
        recent_msgs: list[dict[str, Any]],
        existing: list[dict[str, Any]],
        *,
        context_msgs: list[dict[str, Any]] | None = None,
    ) -> str:
        existing_lines = "\n".join(f"- [{m['scope']}] {m['content']}" for m in existing[:30]) or "（目前空白）"

        def _fmt_lines(msgs: list[dict[str, Any]]) -> str:
            lines: list[str] = []
            for m in msgs:
                who = "主人" if m.get("role") == "user" else (profile_name or profile_id)
                txt = str(m.get("text") or "").strip().replace("\n", " ")
                if txt:
                    lines.append(f"{who}：{txt[:220]}")
            return "\n".join(lines)

        ctx_block = ""
        if context_msgs:
            ctx_text = _fmt_lines(context_msgs[-_EXTRACT_CONTEXT_MSGS:])
            if ctx_text:
                ctx_block = (
                    "【前文，只供理解（請勿重複提取前文單獨的內容，僅用來理解下方最新對話的脈絡）】\n"
                    f"{ctx_text}\n\n"
                )
        convo_text = _fmt_lines(recent_msgs)
        one_sentence = _ONE_SENTENCE.get(self._get_settings().ui_language, "精簡台灣繁體中文單句（10~40字）")
        return (
            "你是「星語」的長期記憶整理助手。請檢查以下最新對話，判斷有沒有「值得長期記住的新事實」。\n"
            "【應該記住的內容】\n"
            "- 主人的稱呼、個性、偏好、忌口、作息、居住/工作/設備資訊\n"
            "- 重要計畫、行程、願望、剛買的物品、正在做的專案或明確說「幫我記住…」的事\n"
            "- 主人與該角色之間的特別約定或有意義的專屬回憶\n"
            "【絕對不要記住的內容】\n"
            "- 打招呼、閒聊廢話、問時間/天氣/單次新聞、無長期價值的短句\n"
            "- 角色原本的基礎設定（例如角色自稱、稱呼主人方式、口癖等）\n"
            "- 已經存在於「現有記憶」裡的重複內容\n\n"
            f"【現有記憶（請勿重複）】\n{existing_lines}\n\n"
            f"{ctx_block}"
            f"【最新對話（對象：{profile_name or profile_id} / id={profile_id}）】\n{convo_text}\n\n"
            "【輸出格式】\n"
            "只輸出純 JSON 陣列（不要任何解釋或 Markdown）。如果沒有值得長期記住的新內容，請直接輸出 []。\n"
            "若有，最多 3 筆，每筆格式：\n"
            f'[{{"scope": "shared" 或 "{profile_id}", "kind": "core" 或 "note", "content": "{one_sentence}", "importance": 1到5整數}}]\n'
            "- 關於主人本身的通用事實/喜好/行程請用 \"shared\"；只屬於與該角色的專屬約定或互動再用 \""
            + profile_id
            + "\"。\n"
            "- 長期不變的個人基本畫像用 \"core\"，一般事件或近期狀態用 \"note\"。"
        )

    async def _call_omlx_json(self, prompt: str, mp: Any = None) -> str:
        from .model_profiles import build_disable_thinking_fields

        s = self._get_settings()
        mp_is_omlx = mp is not None and getattr(mp, "llm_provider", "") == "omlx"
        raw_base = (getattr(mp, "llm_base_url", "") if mp_is_omlx else "").strip() or s.omlx_base_url
        base = raw_base.rstrip("/")
        if base and not base.startswith(("http://", "https://")):
            base = f"{'http' if is_local_endpoint(base) else 'https'}://{base}"
        if not base.endswith("/v1"):
            base += "/v1"
        api_key = (getattr(mp, "llm_api_key", "") if mp_is_omlx else "").strip() or omlx_key_for(s, raw_base)
        model = (getattr(mp, "llm_model", "") if mp_is_omlx else "").strip() or s.omlx_llm_model

        headers = {"Content-Type": "application/json"}
        if api_key and api_key != "not-needed":
            headers["Authorization"] = f"Bearer {api_key}"
            key_in_use.set(api_key)
        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
            "max_tokens": EXTRACT_REPLY_LIMIT,
            "stream": False,
        }
        think_fields = build_disable_thinking_fields(
            "omlx",
            base_url=base,
            model=model,
            disable_thinking=True,  # even if the chat thinks: 280 tokens would be gone before the answer starts
        )
        payload.update(think_fields)
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=8.0)) as client:
            resp = await client.post(f"{base}/chat/completions", headers=headers, json=payload)
            if think_fields and _may_ask_again(resp):
                for k in think_fields:
                    payload.pop(k, None)
                resp = await client.post(f"{base}/chat/completions", headers=headers, json=payload)
            resp.raise_for_status()
            return _chat_answer(resp.json(), model)

    async def _call_gemini_json(self, prompt: str, mp: Any = None) -> str:
        from .engines.hybrid_engine import resolve_thinking_config

        s = self._get_settings()
        mp_is_gem = mp is not None and getattr(mp, "llm_provider", "") == "gemini"
        api_key = (getattr(mp, "llm_api_key", "") if mp_is_gem else "").strip() or s.gemini_api_key.strip()
        if not api_key:
            raise RuntimeError(tr("尚未設定 Gemini API Key"))
        key_in_use.set(api_key)
        model = gemini_model_of(mp, s)
        if not model:
            raise RuntimeError(tr("尚未選擇 Gemini 對話模型"))
        thinking_level, base_max_tok = resolve_thinking_config(model)

        def _sync_call() -> str:
            from google import genai

            client = genai.Client(api_key=api_key)
            resp = client.interactions.create(
                model=model,
                input=prompt,
                store=False,
                generation_config={
                    "temperature": 0.1,
                    "max_output_tokens": max(EXTRACT_REPLY_LIMIT, base_max_tok),
                    "thinking_level": thinking_level,
                },
            )
            texts: list[str] = []
            # Modern Interactions API puts assistant text in `resp.steps` (`model_output`)
            for step in getattr(resp, "steps", None) or []:
                if getattr(step, "type", None) == "model_output":
                    for item in getattr(step, "content", None) or []:
                        if getattr(item, "type", None) == "text" and getattr(item, "text", None):
                            texts.append(str(item.text))
            # Backward-compatible fallback for older `resp.outputs` shape
            if not texts:
                for out in getattr(resp, "outputs", None) or []:
                    t = getattr(out, "text", None)
                    if t:
                        texts.append(str(t))
            return _answer("\n".join(texts), getattr(resp, "status", None))

        return await asyncio.to_thread(_sync_call)

    async def _call_openai_compat_json(self, prompt: str, profile: Any, mp: Any = None) -> str:
        from .engines.openai_compat_engine import normalize_openai_base_url
        from .model_profiles import (
            THINKING_REPLY_LIMIT,
            build_disable_thinking_fields,
            is_openai_official,
            rejected_limit_field,
            rejects_temperature,
            rename_limit_field,
            reply_limit_field,
        )

        mp_is_oai = mp is not None and getattr(mp, "llm_provider", "") == "openai_compat"
        raw_base = (
            (getattr(mp, "llm_base_url", "") if mp_is_oai else "").strip()
            or (getattr(profile, "openai_base_url", "") or "").strip()
        )
        base = normalize_openai_base_url(raw_base)
        api_key = (
            (getattr(mp, "llm_api_key", "") if mp_is_oai else "").strip()
            or (getattr(profile, "openai_api_key", "") or "").strip()
        )
        model = (
            (getattr(mp, "llm_model", "") if mp_is_oai else "").strip()
            or (getattr(profile, "openai_model", "") or "").strip()
        )
        preset = (
            (getattr(mp, "llm_preset", "") if mp_is_oai else "").strip()
            or (getattr(profile, "openai_preset", "") or "").strip()
        )
        if not base or not model:
            return await self._call_fallback_local_json(prompt)
        headers = {"Content-Type": "application/json"}
        if api_key and api_key != "not-needed":
            headers["Authorization"] = f"Bearer {api_key}"
            key_in_use.set(api_key)
        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
            reply_limit_field(base, preset): EXTRACT_REPLY_LIMIT,
            "stream": False,
        }
        think_fields = build_disable_thinking_fields(
            "openai_compat",
            base_url=base,
            preset=preset,
            model=model,
            disable_thinking=True,  # even if the chat thinks: 300 tokens would be gone before the answer starts
        )
        payload.update(think_fields)
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=8.0)) as client:
            resp = await client.post(f"{base}/chat/completions", headers=headers, json=payload)
            refused_limit = rejected_limit_field(payload, resp.text) if _may_ask_again(resp) else ""
            if refused_limit:
                rename_limit_field(payload, refused_limit)
                resp = await client.post(f"{base}/chat/completions", headers=headers, json=payload)
            if _may_ask_again(resp) and rejects_temperature(payload, resp.text):
                payload.pop("temperature", None)
                resp = await client.post(f"{base}/chat/completions", headers=headers, json=payload)
            if think_fields and _may_ask_again(resp):
                for k in think_fields:
                    payload.pop(k, None)
                if is_openai_official(base, preset):
                    payload[reply_limit_field(base, preset)] = THINKING_REPLY_LIMIT
                resp = await client.post(f"{base}/chat/completions", headers=headers, json=payload)
            if "temperature" in payload and _may_ask_again(resp):
                payload.pop("temperature", None)
                resp = await client.post(f"{base}/chat/completions", headers=headers, json=payload)
            resp.raise_for_status()
            return _chat_answer(resp.json(), model)

    async def _call_fallback_local_json(self, prompt: str) -> str:
        """Fallback to the built-in local ModelProfile (`qwen`), whatever service it is configured to use."""
        qwen_mp = self._model_mgr.get("qwen") if self._model_mgr is not None else None
        if qwen_mp is not None:
            q_prov = getattr(qwen_mp, "llm_provider", "omlx")
            q_model = (getattr(qwen_mp, "llm_model", "") or "").strip()
            if q_prov == "openai_compat" and (getattr(qwen_mp, "llm_base_url", "") or "").strip() and q_model:
                return await self._call_openai_compat_json(prompt, None, mp=qwen_mp)
            if q_prov == "anthropic" and (getattr(qwen_mp, "llm_api_key", "") or "").strip() and q_model:
                return await self._call_anthropic_json(prompt, mp=qwen_mp)
            if q_prov == "gemini":
                s = self._get_settings()
                if ((getattr(qwen_mp, "llm_api_key", "") or "").strip() or s.gemini_api_key.strip()) and gemini_model_of(qwen_mp, s):
                    return await self._call_gemini_json(prompt, mp=qwen_mp)
            if q_prov == "omlx":
                return await self._call_omlx_json(prompt, mp=qwen_mp)
        return await self._call_omlx_json(prompt, mp=None)

    async def _call_anthropic_json(self, prompt: str, mp: Any = None) -> str:
        from .engines.anthropic_engine import (
            ANTHROPIC_API_VERSION,
            _model_deprecates_temperature,
            normalize_anthropic_base_url,
        )

        if mp is None or getattr(mp, "llm_provider", "") != "anthropic":
            return await self._call_fallback_local_json(prompt)
        api_key = (getattr(mp, "llm_api_key", "") or "").strip()
        model = (getattr(mp, "llm_model", "") or "").strip()
        if not api_key or not model:
            raise RuntimeError(tr("尚未選擇 Anthropic 對話模型或 API Key"))
        key_in_use.set(api_key)
        base = normalize_anthropic_base_url(getattr(mp, "llm_base_url", ""))
        headers = {
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_API_VERSION,
            "content-type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": EXTRACT_REPLY_LIMIT,
            "thinking": {"type": "disabled"},
            "messages": [{"role": "user", "content": prompt}],
        }
        if not _model_deprecates_temperature(model):
            payload["temperature"] = 0.1
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=8.0)) as client:
            resp = await client.post(f"{base}/v1/messages", headers=headers, json=payload)
            if "thinking" in payload and _may_ask_again(resp):
                payload.pop("thinking", None)
                payload["max_tokens"] = 1200
                resp = await client.post(f"{base}/v1/messages", headers=headers, json=payload)
            if "temperature" in payload and _may_ask_again(resp):
                payload.pop("temperature", None)
                resp = await client.post(f"{base}/v1/messages", headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            texts = [
                str(b.get("text") or "")
                for b in (data.get("content") or [])
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            return _answer("\n".join(texts), data.get("stop_reason"))

    def _resolve_extraction_target(self, profile: Any, char_mp: Any = None) -> tuple[str, Any]:
        """Resolve `(provider, target_model_profile)` for memory extraction & context summary.

        Uses `memory_extract_model_profile_id` (empty / 'auto' follows the character's ModelProfile;
        legacy `memory_extract_provider` values 'omlx'/'gemini' map to 'qwen'/'gemini').
        When the chosen profile is unusable (e.g. Muse or missing key/URL), falls back to the
        built-in ModelProfile (`qwen`), as long as that one runs at home.
        """
        s = self._get_settings()
        target_mp_id = (getattr(s, "memory_extract_model_profile_id", "") or "").strip()
        if not target_mp_id:
            legacy_pref = (s.memory_extract_provider or "auto").strip().lower()
            if legacy_pref == "omlx":
                target_mp_id = "qwen"
            elif legacy_pref == "gemini":
                target_mp_id = "gemini"

        def _model_is_missing(cand_mp: Any) -> bool:
            if cand_mp is None:
                return False
            prov = getattr(cand_mp, "llm_provider", "omlx")
            if prov == "muse_bridge":
                return False
            m = (getattr(cand_mp, "llm_model", "") or "").strip()
            if prov == "gemini":
                return not gemini_model_of(cand_mp, s)
            if prov == "omlx":
                return not (m or (s.omlx_llm_model or "").strip())
            return not m

        def _usable_provider(cand_mp: Any) -> str | None:
            if cand_mp is None or _model_is_missing(cand_mp):
                return None
            prov = getattr(cand_mp, "llm_provider", "omlx")
            if prov == "muse_bridge":
                return None
            if prov == "anthropic":
                return "anthropic" if (getattr(cand_mp, "llm_api_key", "") or "").strip() else None
            if prov == "openai_compat":
                has_url = bool((getattr(cand_mp, "llm_base_url", "") or "").strip())
                return "openai_compat" if has_url else None
            if prov == "gemini":
                has_gem = bool((getattr(cand_mp, "llm_api_key", "") or "").strip() or s.gemini_api_key.strip())
                return "gemini" if has_gem else None
            return "omlx"

        if target_mp_id == NO_MODEL:
            return "skip", None

        # 1) Explicit model profile selected (or mapped from legacy omlx/gemini)
        if target_mp_id and target_mp_id != "auto":
            explicit_mp = self._model_mgr.get(target_mp_id) if self._model_mgr is not None else None
            if explicit_mp is not None:
                if _model_is_missing(explicit_mp):
                    return "skip", explicit_mp
                prov = _usable_provider(explicit_mp)
                if prov is not None:
                    return prov, explicit_mp
            elif target_mp_id == "gemini":
                if not (s.gemini_text_model or "").strip():
                    return "skip", None
                if s.gemini_api_key.strip():
                    return "gemini", None
            elif target_mp_id == "qwen":
                if not (s.omlx_llm_model or "").strip():
                    return "skip", None
                return "omlx", None

        # 2) Auto: follow character's ModelProfile (unless explicit target failed -> fall through to qwen)
        if not target_mp_id or target_mp_id == "auto":
            if char_mp is not None:
                if _model_is_missing(char_mp):
                    return "skip", char_mp
                prov = _usable_provider(char_mp)
                if prov is not None:
                    return prov, char_mp
            elif profile is not None:
                eng = getattr(profile, "engine", "omlx")
                if eng == "openai_compat":
                    if not (getattr(profile, "openai_model", "") or "").strip():
                        return "skip", None
                    if (getattr(profile, "openai_base_url", "") or "").strip():
                        return "openai_compat", None
                if eng in ("hybrid", "gemini_live"):
                    if not (s.gemini_text_model or "").strip():
                        return "skip", None
                    if s.gemini_api_key.strip():
                        return "gemini", None

        # 3) Fallback: built-in ModelProfile (`qwen`), but only when it runs at home. Nobody chose it for this, and it can be
        # set up for a cloud service: a conversation does not go to another company without being asked (C-60).
        qwen_mp = self._model_mgr.get("qwen") if self._model_mgr is not None else None
        if qwen_mp is not None:
            if _model_is_missing(qwen_mp) or not runs_at_home(qwen_mp, s):
                return "skip", qwen_mp
            q_prov = _usable_provider(qwen_mp)
            if q_prov is not None:
                return q_prov, qwen_mp
        if not (s.omlx_llm_model or "").strip():
            return "skip", qwen_mp
        return "omlx", qwen_mp

    def _choose_provider(self, profile: Any, mp: Any = None) -> str:
        provider, _ = self._resolve_extraction_target(profile, char_mp=mp)
        return provider

    async def call_lightweight_llm(self, prompt: str, *, profile_id: str) -> tuple[str, str]:
        """Run a lightweight non-streaming LLM call routed via memory_extract_model_profile_id."""
        prof = self._get_profile(profile_id)
        char_mp = self._resolve_model_profile(prof)
        provider, target_mp = self._resolve_extraction_target(prof, char_mp=char_mp)
        if provider == "skip":
            return "", "skip"
        if provider == "gemini":
            raw = await self._call_gemini_json(prompt, mp=target_mp)
        elif provider == "anthropic":
            raw = await self._call_anthropic_json(prompt, mp=target_mp)
        elif provider == "openai_compat":
            raw = await self._call_openai_compat_json(prompt, prof, mp=target_mp)
        else:
            raw = await self._call_omlx_json(prompt, mp=target_mp)
        return raw, provider

    def _first_unread(self, profile_id: str, relevant: list[dict[str, Any]]) -> int:
        """Index of the first message that has not been read for memories yet."""
        last_read = self._last_extracted_msg_id.get(profile_id) or self._store.extract_progress(profile_id)
        if last_read:
            # Not in the list: the conversation was cleared or newer messages pushed it out, so all that is left is unread
            return next((i + 1 for i, m in enumerate(relevant) if str(m.get("id") or "") == last_read), 0)
        # No record of this character yet. Reading the whole old conversation again would take up to 15 calls and
        # bring back memories the person has deleted: take what was said since this program started, and at least
        # the last few messages.
        since_start = next(
            (i for i, m in enumerate(relevant) if float(m.get("timestamp") or self._started_at) >= self._started_at),
            len(relevant),
        )
        return min(since_start, max(0, len(relevant) - _EXTRACT_BATCH_SIZE))

    def was_cleared(self, profile_id: str, msg_id: str) -> bool:
        """Whether the conversation was cleared while a model was reading it. What it found is then not kept either."""
        return bool(msg_id) and all(str(m.get("id") or "") != msg_id for m in self._get_history(profile_id))

    def _mark_read(self, profile_id: str, msg_id: str) -> None:
        if msg_id:
            self._last_extracted_msg_id[profile_id] = msg_id
            self._cut_off.pop(profile_id, None)
            self._store.save_extract_progress(profile_id, msg_id)

    async def extract_now(self, profile_id: str) -> dict[str, Any]:
        """Somebody asked for it. Asking again before it is done, here or on another page, waits for the same answer."""
        run = self._asked_for.get(profile_id)
        if run is None:
            run = self._asked_for[profile_id] = asyncio.create_task(self.extract_recent(profile_id, force=True))

            def _done(task: asyncio.Task[dict[str, Any]]) -> None:
                if self._asked_for.get(profile_id) is task:
                    del self._asked_for[profile_id]
                if not task.cancelled():
                    task.exception()  # whoever asked may have closed the page

            run.add_done_callback(_done)
        return await asyncio.shield(run)

    async def extract_recent(self, profile_id: str, *, force: bool = False) -> dict[str, Any]:
        """Goes through what was not read yet, and keeps when that was or why it did not work.

        Most runs start by themselves after a conversation, so the page is the only place where a failure can be seen.
        """
        res = await self._read_unseen(profile_id, force=force)
        asked = "provider" in res and not res.get("interrupted")  # nothing new to read: the last time stays what it was
        if not asked and not res.get("skipped"):
            return res
        if self._get_profile(profile_id) is None:
            return res  # deleted in the meantime, with everything that was kept about her
        self._store.save_extract_run(profile_id, "" if res.get("ok") and asked else str(res.get("error") or res.get("reason") or ""))
        key = self._embedder.active_model_key(self._get_settings()) if self._embedder is not None else ""
        res["stats"] = self._store.stats(active_embedding_model=key)
        if self._on_run_saved is not None:
            told = self._on_run_saved()
            if asyncio.iscoroutine(told):
                await told
        return res

    async def _read_unseen(self, profile_id: str, *, force: bool) -> dict[str, Any]:
        """Extract noteworthy long-term facts from unseen conversation messages in sequential batches."""
        async with self._lock_for(profile_id):
            start_gen = self._schedule_gen.get(profile_id, 0)
            history = self._get_history(profile_id)
            relevant = [m for m in history if m.get("role") in ("user", "assistant") and str(m.get("text") or "").strip()]
            read = self._first_unread(profile_id, relevant)  # among all of them: what was refused can be the last one that was read
            start_idx = sum(not m.get("refused") for m in relevant[:read])
            relevant = [m for m in relevant if not m.get("refused")]
            if len(relevant) < 2:
                return {"ok": True, "added": [], "reason": tr("目前沒有可整理的對話")}

            if start_idx >= len(relevant):
                if not force:
                    return {"ok": True, "added": [], "reason": tr("無新對話")}
                # Manual extraction with no unseen messages falls back to the latest 8 messages
                start_idx = max(0, len(relevant) - _EXTRACT_BATCH_SIZE)

            unseen = relevant[start_idx:]
            total_user_chars = sum(len(str(m.get("text") or "").strip()) for m in unseen if m.get("role") == "user")
            if not force and total_user_chars < 5:
                # Not marked as read: a short answer such as 「花生」 is read together with what comes next
                return {"ok": True, "added": [], "reason": tr("內容過短略過")}

            prof = self._get_profile(profile_id)
            char_mp = self._resolve_model_profile(prof)
            prof_name = getattr(prof, "name", profile_id) if prof is not None else profile_id
            provider, target_mp = self._resolve_extraction_target(prof, char_mp=char_mp)
            s = self._get_settings()
            if provider == "skip":
                logger.info("Memory extraction skipped for %s: model not selected", profile_id)
                active_emb_key = self._embedder.active_model_key(s) if self._embedder is not None else ""
                return {
                    "ok": True,
                    "added": [],
                    "merged": [],
                    "skipped": True,
                    "reason": tr("尚未選擇整理記憶用的模型"),
                    "stats": self._store.stats(active_embedding_model=active_emb_key),
                }

            was_on = s.memory_enabled  # by hand it also works while memories are off

            def stopped() -> bool:
                """Whether it was switched off meanwhile. Whoever started it by hand does not need the automatic one (C-66)."""
                return was_on and not self._get_settings().memory_enabled if force else not self._wanted()

            read_now = {m.get("id") for m in relevant}

            def refused_since() -> bool:
                """The last question can still be refused while this is going on. The next run leaves it out (C-61)."""
                return any(m.get("refused") and m.get("id") in read_now for m in self._get_history(profile_id))

            added: list[dict[str, Any]] = []
            merged: list[dict[str, Any]] = []
            batches_completed = 0
            interrupted = False
            refused: Exception | None = None  # why what comes before this batch is not read: left out if the model manages this one
            turned_down = False  # the last one that was asked for was refused by the service, and nobody knows whether that is about the text

            async def _notify_batch(batch_added: list[dict[str, Any]], batch_merged: list[dict[str, Any]]) -> dict[str, Any]:
                active_emb_key = self._embedder.active_model_key(s) if self._embedder is not None else ""
                cur_stats = self._store.stats(active_embedding_model=active_emb_key)
                if batch_added or batch_merged:
                    logger.info(
                        "Auto-extracted %d new (+%d semantic-merged) memories for %s via %s",
                        len(batch_added),
                        len(batch_merged),
                        profile_id,
                        provider,
                    )
                    if self._on_memories_added is not None:
                        res = self._on_memories_added(batch_added or batch_merged, cur_stats)
                        if asyncio.iscoroutine(res):
                            await res
                return cur_stats

            def _failed(exc: Exception) -> dict[str, Any]:
                if not self._store.extract_progress(profile_id) and self._get_profile(profile_id) is not None:
                    # Where it began: without a record, the next start of the program would only read the last few messages
                    before = str(relevant[start_idx - 1].get("id") or "") if start_idx else ""
                    self._store.save_extract_progress(profile_id, before or "none")
                active_emb_key = self._embedder.active_model_key(s) if self._embedder is not None else ""
                return {
                    "ok": False,
                    "added": added,
                    "merged": merged,
                    "error": self._describe_error(exc) or type(exc).__name__,
                    "provider": provider,
                    "stats": self._store.stats(active_embedding_model=active_emb_key),
                }

            for offset in range(start_idx, len(relevant), _EXTRACT_BATCH_SIZE):
                if stopped() or refused_since() or (not force and self._schedule_gen.get(profile_id, 0) != start_gen):
                    interrupted = True
                    break
                if offset > start_idx:  # she or the model can have been deleted, or another one chosen, while it was reading (C-66)
                    now = self._get_profile(profile_id)
                    provider, target_mp = self._resolve_extraction_target(now, char_mp=self._resolve_model_profile(now))
                    if provider == "skip" or (now is None and prof is not None):
                        interrupted = True
                        break

                batch_end = min(offset + _EXTRACT_BATCH_SIZE, len(relevant))
                batch_msgs = relevant[offset:batch_end]
                batch_last_id = str(batch_msgs[-1].get("id") or "")

                # Skip trailing batches that contain no user utterance at all in background mode
                batch_user_chars = sum(
                    len(str(m.get("text") or "").strip()) for m in batch_msgs if m.get("role") == "user"
                )
                if not force and batch_user_chars == 0:
                    if refused is None:
                        self._mark_read(profile_id, batch_last_id)
                    batches_completed += 1
                    continue

                # The same batch: nothing was added to it, and it is read by the same model
                batch = (str(batch_msgs[0].get("id") or ""), batch_last_id, provider, str(getattr(target_mp, "llm_model", "") or ""))
                tries = self._cut_off.setdefault(profile_id, {})
                if not force and tries.get(batch, 0) >= _CUT_OFF_TRIES:
                    refused = ValueError(tr("模型的回答多次不完整，請變更整理記憶的模型"))
                    continue

                ctx_start = max(0, offset - _EXTRACT_CONTEXT_MSGS)
                context_msgs = relevant[ctx_start:offset] if refused is None else []
                existing = self._store.get_for_profile(profile_id, max_items=35)
                prompt = self._build_extraction_prompt(
                    profile_id,
                    prof_name,
                    batch_msgs,
                    existing,
                    context_msgs=context_msgs,
                )

                over = {"ok": True, "added": added, "merged": merged, "cleared": True}
                try:
                    if provider == "gemini":
                        raw = await self._call_gemini_json(prompt, mp=target_mp)
                    elif provider == "anthropic":
                        raw = await self._call_anthropic_json(prompt, mp=target_mp)
                    elif provider == "openai_compat":
                        raw = await self._call_openai_compat_json(prompt, prof, mp=target_mp)
                    else:
                        raw = await self._call_omlx_json(prompt, mp=target_mp)
                except Exception as exc:
                    if self.was_cleared(profile_id, batch_last_id):
                        return over
                    logger.warning(
                        "Memory extraction via %s failed on batch %d: %s",
                        provider,
                        batches_completed + 1,
                        what_failed(exc),
                    )
                    by_its_rules = _refused_by_its_rules(exc)
                    if by_its_rules or (not turned_down and _text_was_refused(exc)):
                        # The same text would be refused every time and nothing after it would ever be read.
                        # Try the next batch: if the model takes that one, the refused one is left out for good.
                        refused, turned_down = exc, not by_its_rules
                        continue
                    return _failed(exc)
                turned_down = False

                if was_cut_off(raw):
                    if self.was_cleared(profile_id, batch_last_id):
                        return over
                    logger.warning("Memory extraction via %s: the answer to batch %d was cut off", provider, batches_completed + 1)
                    tries[batch] = tries.get(batch, 0) + 1
                    if tries[batch] < _CUT_OFF_TRIES:  # it stays unread: the next answer may well be complete
                        return _failed(ValueError(tr("模型的回答不完整，下次整理時會再試一次")))
                    refused = ValueError(tr("模型的回答多次不完整，請變更整理記憶的模型"))
                    continue  # as above, or nothing after it would ever be read

                candidates = parse_extracted_memories(raw, default_scope=profile_id)
                normalized_texts: list[str] = []
                for cand in candidates:
                    text = cand["content"]
                    if s.dual_track_opencc and converter.available:
                        text = converter.to_tw_display(text)
                    normalized_texts.append(text)

                def no_longer() -> str:
                    """Why what the model found is neither sent to another service nor kept."""
                    if prof is not None and self._get_profile(profile_id) is None:
                        return "deleted"  # her memories went with her
                    if self.was_cleared(profile_id, batch_last_id):
                        return "cleared"
                    if refused_since():
                        return "refused"  # then it stays unread, as when it was
                    return "switched off" if stopped() else ""

                emb_blobs: list[bytes | None] = [None] * len(candidates)
                emb_model = ""
                why = no_longer()
                if not why and self._embedder is not None and normalized_texts:
                    emb_blobs, emb_model = await self._embedder.embed_batch(normalized_texts, settings=s)
                    why = no_longer()
                if why == "deleted":
                    return {"ok": True, "added": added, "reason": tr("角色已經刪除")}
                if why == "cleared":
                    return over
                if why:
                    interrupted = True
                    break
                dedup_thr = float(s.memory_dedup_threshold) if s.memory_semantic_dedup else 0.0
                batch_added: list[dict[str, Any]] = []
                batch_merged: list[dict[str, Any]] = []
                write_failed = False
                for cand, text, blob in zip(candidates, normalized_texts, emb_blobs):
                    try:
                        item, created = self._store.add_memory(
                            text,
                            scope=cand["scope"],
                            kind=cand["kind"],
                            importance=cand["importance"],
                            source="auto",
                            embedding=blob,
                            embedding_model=emb_model,
                            semantic_dedup_threshold=dedup_thr,
                            found_by=profile_id,
                        )
                    except StoreUnavailableError as exc:
                        if force:
                            raise
                        logger.warning("Skipping background memory write while memory.db is unavailable: %s", exc)
                        write_failed = True
                        break
                    if created:
                        added.append(item)
                        batch_added.append(item)
                    elif item.get("semantic_merged") or item.get("became_private"):
                        merged.append(item)
                        batch_merged.append(item)

                if not write_failed:
                    # Before telling the consoles: a new conversation can stop this task there
                    self._mark_read(profile_id, batch_last_id)
                    refused = None

                if batch_added or batch_merged:
                    await _notify_batch(batch_added, batch_merged)

                if write_failed:
                    break
                batches_completed += 1

            if refused is not None and not interrupted:
                return _failed(refused)

            active_emb_key = self._embedder.active_model_key(s) if self._embedder is not None else ""
            stats = self._store.stats(active_embedding_model=active_emb_key)
            res_dict: dict[str, Any] = {
                "ok": True,
                "added": added,
                "merged": merged,
                "provider": provider,
                "stats": stats,
            }
            if interrupted:
                res_dict["interrupted"] = True
            return res_dict


_SUMMARY_PART_SIZE = 24  # messages in one request
_SUMMARY_PARTS_AT_ONCE = 10  # more than a conversation can have, which is kept to 120 messages


class ContextSummarizer:
    """Background rolling short-term conversation summarizer.

    Triggers only when messages overflowing the active sliding window accumulate
    >= `batch_messages` (default 12 messages = 6 full turns) so Prompt / Prefix
    Caches stay hot between updates and live voice turns incur zero added latency.
    """

    def __init__(
        self,
        *,
        hub: Any,
        extractor: MemoryExtractor,
        get_settings: Callable[[], GatewaySettings],
        get_profile: Callable[[str], Any],
        batch_messages: int = 12,
        debounce_sec: float = 4.0,
    ) -> None:
        self._hub = hub
        self._extractor = extractor
        self._get_settings = get_settings
        self._get_profile = get_profile
        self._batch_messages = max(4, int(batch_messages))
        self._debounce_sec = max(0.5, float(debounce_sec))
        self._pending_tasks: dict[str, asyncio.Task] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._refused: dict[tuple[str, str, str], dict[str, bool]] = {}

    def _refused_so_far(self, profile_id: str) -> dict[str, bool]:
        """The messages in parts that the model in use has refused, and whether its content rules said so. Another model may take
        them. They wait for a batch of new ones: asking again after every answer changes nothing."""
        prof = self._get_profile(profile_id)
        provider, mp = self._extractor._resolve_extraction_target(prof, char_mp=self._extractor._resolve_model_profile(prof))
        return self._refused.setdefault((profile_id, provider, str(getattr(mp, "llm_model", "") or "")), {})

    def _lock_for(self, profile_id: str) -> asyncio.Lock:
        lock = self._locks.get(profile_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[profile_id] = lock
        return lock

    def maybe_schedule(self, profile_id: str, *, keep_turns: int = 12) -> None:
        """Schedule background compaction only when overflow >= batch_messages."""
        s = self._get_settings()
        if not getattr(s, "context_summary_enabled", True):
            return
        overflow, _ = self._hub.get_overflow_for_summary(profile_id, keep_turns=keep_turns)
        if len(overflow) < self._batch_messages:
            return
        refused = self._refused_so_far(profile_id)
        if sum(m["id"] not in refused for m in overflow) < self._batch_messages:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        old = self._pending_tasks.get(profile_id)
        if old and not old.done():
            old.cancel()
        self._pending_tasks[profile_id] = loop.create_task(
            self._debounced_run(profile_id, keep_turns=keep_turns)
        )

    def forget(self, profile_id: str) -> None:
        task = self._pending_tasks.pop(profile_id, None)
        if task is not None:
            task.cancel()

    def cancel_all(self) -> None:
        for task in list(self._pending_tasks.values()):
            if not task.done():
                task.cancel()
        self._pending_tasks.clear()

    async def _debounced_run(self, profile_id: str, *, keep_turns: int = 12) -> None:
        try:
            await asyncio.sleep(self._debounce_sec)
            if getattr(self._get_settings(), "context_summary_enabled", True):
                await self.summarize_overflow(profile_id, keep_turns=keep_turns, force=False)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("Background context summary skipped (%s): %s", profile_id, what_failed(exc))

    def _build_summary_prompt(
        self,
        profile_name: str,
        prev_summary: str,
        overflow_msgs: list[dict[str, Any]],
    ) -> str:
        convo_lines: list[str] = []
        for m in overflow_msgs:
            who = "主人" if m.get("role") == "user" else (profile_name or "夥伴")
            txt = str(m.get("text") or "").strip().replace("\n", " ")
            if txt:
                convo_lines.append(f"{who}：{txt[:240]}")
        convo_text = "\n".join(convo_lines)
        prev_block = prev_summary.strip() or "（無）"
        return (
            "你是對話前情提要整理助手。請將「既有前情提要」與「剛滑出視窗的早期對話」合併濃縮成一段客觀精簡的繁體中文前情提要。\n"
            "【規則】\n"
            "- 用客觀第三人稱陳述（稱呼使用者為「主人」、稱呼角色為「"
            f"{profile_name or '夥伴'}"
            "」），絕對不要模仿角色口癖、語氣或加情緒標籤。\n"
            "- 只保留有助於延續當前話題的關鍵脈絡：討論中的主題、剛決定的計畫/選項、未解問題、剛發生的事件與情緒轉折。\n"
            "- 不要寫入當下時間、星期、日期等會過期的短暫時間資訊（例如「現在下午兩點」「今天週四」），以免後續對話被舊時間誤導。\n"
            "- 省略寒暄廢話與重複內容；總長度嚴格控制在 120～240 字以內，直接輸出純文字段落（不要標題、不要 JSON、不要 Markdown）。\n\n"
            f"【既有前情提要】\n{prev_block}\n\n"
            f"【剛滑出視窗的早期對話】\n{convo_text}\n\n"
            "請直接輸出更新後的精簡前情提要："
        )

    async def summarize_overflow(
        self,
        profile_id: str,
        *,
        keep_turns: int = 12,
        force: bool = False,
    ) -> dict[str, Any]:
        """Fold overflowed conversation messages into the profile's rolling short-term summary: the oldest first, as many as
        go into one request, then the next ones, until fewer than a batch is left or something goes wrong. Each part is saved
        as soon as it is done, so this can be stopped at any moment. What the model refuses is left out once it takes a later part."""
        async with self._lock_for(profile_id):
            was_on = getattr(self._get_settings(), "context_summary_enabled", True)

            def switched_off() -> bool:  # while the model was writing
                return (was_on or not force) and not getattr(self._get_settings(), "context_summary_enabled", True)

            done: dict[str, Any] = {}  # about the last part that was saved
            failed: dict[str, Any] = {}  # about the last one, if it was refused
            turned_down = False  # it was, and nobody knows whether that is about the text
            refused = self._refused_so_far(profile_id)
            for msg_id in [i for i, by_its_rules in refused.items() if force or not by_its_rules]:
                del refused[msg_id]  # by hand all of it is tried again
            for _ in range(_SUMMARY_PARTS_AT_ONCE):
                refused = self._refused_so_far(profile_id)  # somebody can choose another model meanwhile
                overflow, prev_summary = self._hub.get_overflow_for_summary(profile_id, keep_turns=keep_turns)
                waiting = [m for m in overflow if m["id"] not in refused]
                if not waiting or (not force and len(waiting) < self._batch_messages):
                    if done or failed:
                        break
                    if not overflow:
                        return {"ok": True, "updated": False, "reason": tr("目前對話尚未超過上下文視窗")}
                    return {
                        "ok": True,
                        "updated": False,
                        "reason": tr("累積溢出 {n}/{batch_messages} 則，暫緩更新以維持快取命中", n=len(waiting), batch_messages=self._batch_messages),
                    }
                part = waiting[:_SUMMARY_PART_SIZE]
                prof = self._get_profile(profile_id)
                prof_name = getattr(prof, "name", profile_id) if prof is not None else profile_id
                prompt = self._build_summary_prompt(prof_name, prev_summary, part)
                try:
                    raw, provider = await self._extractor.call_lightweight_llm(prompt, profile_id=profile_id)
                except Exception as exc:
                    logger.warning("Context summary via extractor failed (%s): %s", profile_id, what_failed(exc))
                    failed = {"ok": False, "error": str(exc)}
                    by_its_rules = _refused_by_its_rules(exc)
                    if by_its_rules or _text_was_refused(exc):
                        refused.update({m["id"]: by_its_rules for m in (waiting if turned_down and not by_its_rules else part)})
                        if (by_its_rules or not turned_down) and not switched_off():
                            turned_down = not by_its_rules
                            continue
                    return {"updated": False, **done, **failed}
                if provider == "skip":
                    logger.info("Context summary skipped for %s: model not selected", profile_id)
                    return done or {"ok": True, "updated": False, "skipped": True, "reason": tr("尚未選擇模型，略過前情提要")}

                clean = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", (raw or "").strip()).strip()
                clean = re.sub(r"\s*\n+\s*", " ", clean).strip()
                s = self._get_settings()
                if clean and s.dual_track_opencc and converter.available:
                    clean = converter.to_tw_display(clean)
                if not clean:
                    return {"updated": False, **done, "ok": False, "error": tr("模型未回傳有效摘要")}

                if prof is not None and self._get_profile(profile_id) is None:
                    return {"ok": True, "updated": False, "reason": tr("角色已經刪除")}
                if switched_off():
                    return done or {"ok": True, "updated": False}
                last_id = str(part[-1].get("id") or "")
                if self._extractor.was_cleared(profile_id, last_id):
                    return {"ok": True, "updated": False, "reason": tr("對話已清空")}
                saved = self._hub.set_session_summary(
                    profile_id,
                    clean[:450],
                    summarized_up_to_id=last_id,
                    added_count=len(part),
                )
                logger.info(
                    "Updated rolling context summary for %s (+%d msgs, total=%d) via %s",
                    profile_id,
                    len(part),
                    saved.get("summarized_count", 0),
                    provider,
                )
                done, failed, turned_down = {"ok": True, "updated": True, "provider": provider, "summary_state": saved}, {}, False
                refused.clear()
            return {"updated": False, **done, **failed}
