from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, TypeVar

from . import clock
from . import config as _config_mod
from .lang import tr
from .storage import (
    RateLimitedWarn,
    StoreUnavailableError,
    connect_sqlite,
    is_sqlite_corrupt_error,
    quarantine_corrupt_sqlite,
    read_surviving_rows,
    restore_rows,
    sanitize_error_message,
)

logger = logging.getLogger("watchbot.affection")
_T = TypeVar("_T")

AFFECTION_DB_PATH: Path | None = None

# 5 bond levels with clear thresholds (0..100)
LEVEL_THRESHOLDS: tuple[tuple[int, int, int], ...] = (
    (1, 0, 19),
    (2, 20, 39),
    (3, 40, 64),
    (4, 65, 84),
    (5, 85, 100),
)

DAILY_CHAT_GAIN_CAP = 8
DAILY_PET_GAIN_CAP = 3
PET_COOLDOWN_SEC = 600.0        # 10 min between pet gains
SHAKE_COOLDOWN_SEC = 600.0      # 10 min between shake penalties
PET_VOICE_COOLDOWN_SEC = 180.0  # C-6: minimum 3 min between spoken pet replies

SHAKE_STAGE_PROMPTS: dict[int, str] = {
    1: (
        "（系統互動彩蛋：對方突然用力搖晃手錶，你現在頭暈眼花。"
        "目前關係還不熟，請完全保持你的角色性格與目前語言模式，只用簡短 1 句帶點警戒與不滿地叫對方住手抗議。）"
    ),
    2: (
        "（系統互動彩蛋：對方淘氣地把你的手錶左右搖晃了好幾下，你有點頭暈。"
        "目前關係剛熟起來，請保持角色性格與目前語言模式，只用簡短 1 句略帶抱怨地抗議別亂搖。）"
    ),
    3: (
        "（系統互動彩蛋：主人又淘氣地左右搖晃你的手錶，你頭暈眼花天旋地轉！"
        "彼此已經很熟了，請保持角色性格與目前語言模式，只用簡短 1 句半真半假地吐槽抱怨並叫對方快停下來。）"
    ),
    4: (
        "（系統互動彩蛋：主人淘氣地把你的手錶搖得天旋地轉！"
        "彼此關係很親近，請保持角色性格與目前語言模式，只用簡短 1 句暈乎乎地抗議：平常會撒嬌的可以帶點撒嬌，嘴硬的照樣嘴硬，但聽得出跟主人很親。）"
    ),
    5: (
        "（系統互動彩蛋：最親近的主人又把你的手錶搖得暈頭轉向！"
        "請保持角色性格與目前語言模式，只用簡短 1 句暈乎乎地反應：平常會撒嬌的就撒嬌求饒，嘴硬的就嘴硬抗議，但藏不住對主人的在意。）"
    ),
}

PET_STAGE_PROMPTS: dict[int, str] = {
    1: (
        "（系統互動彩蛋：對方突然伸手摸了摸你的頭。"
        "目前剛認識還不熟，請完全保持你的角色性格與目前語言模式，只用簡短 1 句略顯驚訝、有點防備或拘謹地回應。）"
    ),
    2: (
        "（系統互動彩蛋：對方溫柔地摸了摸你的頭。"
        "目前關係剛熟絡，請保持角色性格與目前語言模式，只用簡短 1 句微帶不好意思但友善接受地回應。）"
    ),
    3: (
        "（系統互動彩蛋：主人溫柔地摸了摸你的頭。"
        "彼此已經很熟了，請保持角色性格與目前語言模式，只用簡短 1 句害羞又開心、自然放鬆地回應。）"
    ),
    4: (
        "（系統互動彩蛋：主人親暱地摸了摸你的頭。"
        "彼此十分信賴偏愛，請保持角色性格與目前語言模式，只用簡短 1 句回應：平常會撒嬌的可以小小撒嬌，嘴硬的就嘴上嫌棄，但聽得出其實很享受。）"
    ),
    5: (
        "（系統互動彩蛋：最親近的主人溫柔地摸了摸你的頭。"
        "請保持角色性格與目前語言模式，只用簡短 1 句回應：平常會撒嬌的就盡情撒嬌，嘴硬的就彆扭地承認其實很喜歡。）"
    ),
}


# Stage texts end with a sample line: `示範：「…」`, or `Example: “…”` in those for an English console
BOND_SAMPLE_NOTE = "示範只是語氣參考，不要照抄。"
_BOND_SAMPLES = {"zh": re.compile(r"示範[：:]\s*(?:「[^」]*」)+"), "en": re.compile(r"Example:\s*“[^”]*”")}


def strip_bond_samples(block: str, say: str) -> str:
    """Drop the sample lines in another language than the one she speaks: they make models drift back into it."""
    left = block or ""
    for language, sample in _BOND_SAMPLES.items():
        if language != say:
            left = sample.sub("", left)
    own = _BOND_SAMPLES.get(say)
    if (own and own.search(left)) or (say == "zh" and left == block):
        return left
    return left.replace(BOND_SAMPLE_NOTE, "")


# Used while the affection system is switched off: no closeness is implied
SHAKE_NEUTRAL_PROMPT = (
    "（系統互動彩蛋：主人剛剛淘氣地把你的手錶左右搖晃了好幾下，你現在頭暈眼花天旋地轉！"
    "請完全保持你的角色性格與目前設定的語言模式，只用簡短 1 句可愛地暈乎乎抗議或撒嬌求饒。）"
)
PET_NEUTRAL_PROMPT = (
    "（系統互動彩蛋：主人剛剛溫柔地摸了摸你的頭。"
    "請完全保持你的角色性格與目前設定的語言模式，只用簡短 1 句害羞又開心地回應。）"
)


def shake_prompt_for_level(level: int | None) -> str:
    """Return the ephemeral shake prompt for affection level 1..5 (None: affection system is off)."""
    return SHAKE_NEUTRAL_PROMPT if level is None else SHAKE_STAGE_PROMPTS[max(1, min(5, int(level)))]


def pet_prompt_for_level(level: int | None) -> str:
    """Return the ephemeral pet reply prompt for affection level 1..5 (None: affection system is off)."""
    return PET_NEUTRAL_PROMPT if level is None else PET_STAGE_PROMPTS[max(1, min(5, int(level)))]

_PRAISE_RE = re.compile(
    r"(謝謝|感謝|辛苦|可愛|喜歡|愛你|好棒|超讚|好厲害|真聰明|乖乖|誇獎|做得好|貼心|"
    r"ありがとう|かわいい|可愛い|好き|えらい|すごい|お疲れ)",
    re.IGNORECASE,
)
_RUDE_RE = re.compile(
    r"(閉嘴|滾開|好吵|吵死|好煩|煩死|笨蛋|好笨|白癡|蠢|討厭你|沒用|垃圾|壞掉了嗎|"
    r"うるさい|バカ|馬鹿|嫌い|黙れ)",
    re.IGNORECASE,
)

DEFAULT_BOND_PROFILE: dict[str, Any] = {
    "initial_score": 20,
    "tiers": {
        1: ("初識", "稱呼保持禮貌克制，有問必答、態度友善。不主動探問私事、不開玩笑也不撒嬌，被誇獎時大方致謝即可。示範：「你好，請問今天有什麼我可以幫忙的嗎？」"),
        2: ("熟悉", "稱呼自然放鬆，回答問題後會順口關心一句日常小事。仍維持適度分寸，不主動撒嬌或過度親暱，被誇獎時笑著收下。示範：「這件事處理好了，記得也稍微休息一下喔。」"),
        3: ("親近", "語氣熟稔自在，會主動關心對方的疲憊與心情，偶爾帶點輕鬆打趣。不會說太黏膩的話，被誇獎時自然露出開心反應。示範：「今天聽起來有點累呢，要不要先歇一會兒？」"),
        4: ("信賴", "明顯流露偏心與信任，會主動記掛對方細節、替對方打氣或護短，偶爾自然撒個小嬌。依然守住原本的角色性格。示範：「別硬撐啦，有什麼煩心事直接跟我說就好。」"),
        5: ("羈絆", "毫無客套距離，把對方當成最重視的專屬夥伴，主動關心、護短與直球偏愛，但始終守住核心人設絕不 OOC。示範：「不管發生什麼，我都會一直站在你這邊的。」"),
    },
}


_OUR_TITLES = {title for title, _ in DEFAULT_BOND_PROFILE["tiers"].values()}


def shown_title(title: str) -> str:
    """The name of a stage on the screen: ours in the language of the console, somebody's own as it was written."""
    return tr(title) if title in _OUR_TITLES else title


def default_bond_profile_dict() -> dict[str, Any]:
    """Return the JSON-serializable generic 5-stage bond profile."""
    return {
        "initial_score": int(DEFAULT_BOND_PROFILE["initial_score"]),
        "tiers": {
            str(lvl): {"title": title, "guidance": guidance}
            for lvl, (title, guidance) in DEFAULT_BOND_PROFILE["tiers"].items()
        },
    }


def normalize_bond_profile(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalize a character's custom bond profile dict into canonical JSON shape, or None if unset."""
    if not raw or not isinstance(raw, dict):
        return None
    try:
        init_score = max(0, min(100, int(raw.get("initial_score", DEFAULT_BOND_PROFILE["initial_score"]))))
    except (TypeError, ValueError):
        init_score = int(DEFAULT_BOND_PROFILE["initial_score"])
    raw_tiers = raw.get("tiers")
    if not isinstance(raw_tiers, dict):
        raw_tiers = {}
    tiers: dict[str, dict[str, str]] = {}
    for lvl in range(1, 6):
        def_title, def_guidance = DEFAULT_BOND_PROFILE["tiers"][lvl]
        entry = raw_tiers.get(str(lvl))
        if entry is None:
            entry = raw_tiers.get(lvl)
        if isinstance(entry, dict):
            title = str(entry.get("title") or "").strip()[:32] or def_title
            guidance = str(entry.get("guidance") or "").strip()[:300] or def_guidance
        elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
            title = str(entry[0] or "").strip()[:32] or def_title
            guidance = str(entry[1] or "").strip()[:300] or def_guidance
        else:
            title, guidance = def_title, def_guidance
        tiers[str(lvl)] = {"title": title, "guidance": guidance}
    return {"initial_score": init_score, "tiers": tiers}


def _extract_tier(bp: dict[str, Any], lvl: int) -> tuple[str, str]:
    def_title, def_guidance = DEFAULT_BOND_PROFILE["tiers"][lvl]
    tiers = bp.get("tiers") if isinstance(bp, dict) else None
    if not isinstance(tiers, dict):
        return def_title, def_guidance
    entry = tiers.get(str(lvl))
    if entry is None:
        entry = tiers.get(lvl)
    if isinstance(entry, dict):
        return (
            str(entry.get("title") or "").strip() or def_title,
            str(entry.get("guidance") or "").strip() or def_guidance,
        )
    if isinstance(entry, (tuple, list)) and len(entry) >= 2:
        return (
            str(entry[0] or "").strip() or def_title,
            str(entry[1] or "").strip() or def_guidance,
        )
    return def_title, def_guidance


def _exact_default_bond(profile_id: str) -> dict[str, Any] | None:
    """Exact-ID lookup in character_defaults.json (never substring-matched)."""
    from .profiles import get_character_default

    cdef = get_character_default(profile_id)
    if not cdef:
        return None
    return normalize_bond_profile(cdef.get("bond"))


def score_to_level(score: int) -> int:
    s = max(0, min(100, int(score)))
    for lvl, lo, hi in LEVEL_THRESHOLDS:
        if lo <= s <= hi:
            return lvl
    return 5 if s >= 85 else 1


def level_bounds(level: int) -> tuple[int, int]:
    for lvl, lo, hi in LEVEL_THRESHOLDS:
        if lvl == level:
            return lo, hi
    return 0, 19


class AffectionStore:
    """Single-file SQLite WAL per-character bond/affection store with OOC-proof distance tiers."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        get_bond_profile: Callable[[str], dict[str, Any] | None] | None = None,
        on_corrupt: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._explicit_path = db_path
        self._get_bond_profile = get_bond_profile
        self._on_corrupt = on_corrupt
        self._lock = threading.RLock()
        self._initialized_path: Path | None = None
        self._corrupt_notices: list[dict[str, Any]] = []
        self._surviving_rows: list[dict[str, Any]] = []
        self._warn = RateLimitedWarn(logger, "affection.db")
        self._ensure_schema()

    def get_corrupt_notices(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(n) for n in self._corrupt_notices]

    def _quarantine_and_record(self, path: Path, exc: BaseException) -> Path | None:
        self._initialized_path = None
        backup = quarantine_corrupt_sqlite(path, exc, log=logger)
        if backup is not None:
            self._surviving_rows = read_surviving_rows(backup, "affection_state")
            notice = {
                "store": "affection",
                "label": tr("好感度資料庫"),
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

    def _default_state(
        self,
        profile_id: str,
        *,
        now_ts: float | None = None,
        bond_profile: dict[str, Any] | None = None,
        degraded: bool = False,
    ) -> dict[str, Any]:
        pid = (profile_id or "qianwen").strip()
        ts = now_ts if now_ts is not None else time.time()
        bp = self._resolve_bond(pid, bond_profile=bond_profile)
        init_score = int(bp.get("initial_score", 20))
        st = self._format_state(
            {
                "profile_id": pid,
                "score": init_score,
                "daily_chat_gain": 0,
                "daily_pet_gain": 0,
                "total_interactions": 0,
                "updated_at": ts,
            },
            bond_profile=bond_profile,
        )
        if degraded:
            st["degraded"] = True
        return st

    def _resolve_bond(
        self,
        profile_id: str,
        bond_profile: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if bond_profile is not None:
            norm = normalize_bond_profile(bond_profile)
            return norm if norm is not None else DEFAULT_BOND_PROFILE
        if self._get_bond_profile is not None:
            norm = normalize_bond_profile(self._get_bond_profile(profile_id))
            return norm if norm is not None else DEFAULT_BOND_PROFILE
        exact = _exact_default_bond(profile_id)
        return exact if exact is not None else DEFAULT_BOND_PROFILE

    @property
    def db_path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        if AFFECTION_DB_PATH is not None:
            return AFFECTION_DB_PATH
        return _config_mod.DATA_DIR / "affection.db"

    def _connect(self, *, enable_wal: bool = False) -> sqlite3.Connection:
        return connect_sqlite(self.db_path, enable_wal=enable_wal)

    def _restore_surviving_rows(self, conn: sqlite3.Connection) -> None:
        """Bring back what could still be read from a damaged file (see `_quarantine_and_record`)."""
        if self._surviving_rows:
            self._corrupt_notices[-1]["restored_rows"] = restore_rows(
                conn,
                "affection_state",
                self._surviving_rows,
                lambda r: bool(str(r["profile_id"]).strip()) and 0 <= int(r["score"]) <= 100 and float(r["updated_at"]) > 0,
            )

    def _init_schema_once(self, path: Path) -> None:
        conn = self._connect(enable_wal=True)
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS affection_state (
                    profile_id          TEXT PRIMARY KEY,
                    score               INTEGER NOT NULL,
                    highest_level       INTEGER NOT NULL DEFAULT 1,
                    daily_day           TEXT NOT NULL DEFAULT '',
                    daily_chat_gain     INTEGER NOT NULL DEFAULT 0,
                    daily_pet_gain      INTEGER NOT NULL DEFAULT 0,
                    last_pet_at         REAL NOT NULL DEFAULT 0.0,
                    last_shake_at       REAL NOT NULL DEFAULT 0.0,
                    total_interactions  INTEGER NOT NULL DEFAULT 0,
                    updated_at          REAL NOT NULL
                );
                """
            )
            self._restore_surviving_rows(conn)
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
                            tr("好感度資料庫暫時無法存取（{why}）", why=sanitize_error_message(exc))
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
                raise StoreUnavailableError(tr("好感度資料庫暫時無法存取"))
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
                            tr("好感度資料庫暫時無法存取（{why}）", why=sanitize_error_message(exc))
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
            raise StoreUnavailableError(tr("好感度資料庫暫時無法存取"))

    def _get_or_create_row(
        self,
        conn: sqlite3.Connection,
        profile_id: str,
        now_ts: float,
        *,
        bond_profile: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        pid = (profile_id or "qianwen").strip()
        row = conn.execute("SELECT * FROM affection_state WHERE profile_id = ?", (pid,)).fetchone()
        today = clock.day(now_ts)
        if row is not None:
            data = dict(row)
            if data["daily_day"] != today:
                data["daily_day"] = today
                data["daily_chat_gain"] = 0
                data["daily_pet_gain"] = 0
            return data

        bp = self._resolve_bond(pid, bond_profile=bond_profile)
        init_score = int(bp.get("initial_score", 20))
        init_lvl = score_to_level(init_score)
        data = {
            "profile_id": pid,
            "score": init_score,
            "highest_level": init_lvl,
            "daily_day": today,
            "daily_chat_gain": 0,
            "daily_pet_gain": 0,
            "last_pet_at": 0.0,
            "last_shake_at": 0.0,
            "total_interactions": 0,
            "updated_at": now_ts,
        }
        conn.execute(
            """
            INSERT INTO affection_state (
                profile_id, score, highest_level, daily_day, daily_chat_gain,
                daily_pet_gain, last_pet_at, last_shake_at, total_interactions, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pid,
                init_score,
                init_lvl,
                today,
                0,
                0,
                0.0,
                0.0,
                0,
                now_ts,
            ),
        )
        conn.commit()
        return data

    def _save_row(self, conn: sqlite3.Connection, data: dict[str, Any]) -> None:
        conn.execute(
            """
            UPDATE affection_state SET
                score = ?,
                highest_level = ?,
                daily_day = ?,
                daily_chat_gain = ?,
                daily_pet_gain = ?,
                last_pet_at = ?,
                last_shake_at = ?,
                total_interactions = ?,
                updated_at = ?
            WHERE profile_id = ?
            """,
            (
                data["score"],
                data["highest_level"],
                data["daily_day"],
                data["daily_chat_gain"],
                data["daily_pet_gain"],
                data["last_pet_at"],
                data["last_shake_at"],
                data["total_interactions"],
                data["updated_at"],
                data["profile_id"],
            ),
        )
        conn.commit()

    def _format_state(
        self,
        data: dict[str, Any],
        *,
        bond_profile: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        pid = data["profile_id"]
        score = max(0, min(100, int(data["score"])))
        lvl = score_to_level(score)
        lo, hi = level_bounds(lvl)
        bp = self._resolve_bond(pid, bond_profile=bond_profile)
        title, guidance = _extract_tier(bp, lvl)
        next_threshold = hi + 1 if lvl < 5 else 100
        span = max(1, (hi - lo + 1)) if lvl < 5 else max(1, 100 - lo)
        lvl_progress = min(1.0, max(0.0, (score - lo) / float(span)))
        return {
            "profile_id": pid,
            "score": score,
            "level": lvl,
            "title": shown_title(title),
            "guidance": guidance,
            "level_min": lo,
            "level_max": hi,
            "next_threshold": next_threshold,
            "level_progress": round(lvl_progress, 3),
            "daily_chat_gain": int(data["daily_chat_gain"]),
            "daily_chat_cap": DAILY_CHAT_GAIN_CAP,
            "daily_pet_gain": int(data["daily_pet_gain"]),
            "daily_pet_cap": DAILY_PET_GAIN_CAP,
            "total_interactions": int(data["total_interactions"]),
            "updated_at": float(data["updated_at"]),
        }

    def get_state(
        self,
        profile_id: str,
        *,
        now_ts: float | None = None,
        bond_profile: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ts = now_ts if now_ts is not None else time.time()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            data = self._get_or_create_row(conn, profile_id, ts, bond_profile=bond_profile)
            return self._format_state(data, bond_profile=bond_profile)

        return self._run_db(
            "get_state",
            _op,
            fallback=lambda: self._default_state(profile_id, now_ts=ts, bond_profile=bond_profile, degraded=True),
        )

    def get_all(self, profile_ids: list[str]) -> dict[str, dict[str, Any]]:
        return {pid: self.get_state(pid) for pid in profile_ids}

    def set_score(
        self,
        profile_id: str,
        score: int,
        *,
        now_ts: float | None = None,
        bond_profile: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ts = now_ts if now_ts is not None else time.time()
        clamped = max(0, min(100, int(score)))

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            data = self._get_or_create_row(conn, profile_id, ts, bond_profile=bond_profile)
            old_score = int(data["score"])
            old_lvl = score_to_level(old_score)
            new_lvl = score_to_level(clamped)
            data["score"] = clamped
            data["highest_level"] = max(int(data["highest_level"]), new_lvl)
            data["updated_at"] = ts
            self._save_row(conn, data)
            return {
                "state": self._format_state(data, bond_profile=bond_profile),
                "delta": clamped - old_score,
                "leveled_up": new_lvl > old_lvl,
                "reason": "manual",
            }

        return self._run_db("set_score", _op, raise_on_error=True)

    def score_of(self, profile_id: str) -> int | None:
        """The score, or None when nothing is kept about this character. Unlike `get_state`, asking creates nothing."""

        def _op(conn: sqlite3.Connection) -> int | None:
            row = conn.execute("SELECT score FROM affection_state WHERE profile_id = ?", (profile_id,)).fetchone()
            return int(row["score"]) if row is not None else None

        return self._run_db("score_of", _op, raise_on_error=True)

    def forget(self, profile_id: str, with_it: Callable[[], None] = lambda: None) -> dict[str, Any] | None:
        """`with_it` is done when nothing but saving is left to do here. When it fails, nothing is forgotten.
        Returns what there was, for `put_back`."""

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute("SELECT * FROM affection_state WHERE profile_id = ?", (profile_id,)).fetchone()
            conn.execute("DELETE FROM affection_state WHERE profile_id = ?", (profile_id,))
            with_it()
            conn.commit()
            return dict(row) if row is not None else None

        return self._run_db("forget", _op, raise_on_error=True)

    def put_back(self, row: dict[str, Any]) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(f"INSERT OR REPLACE INTO affection_state ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
            conn.commit()

        self._run_db("put_back", _op, raise_on_error=True)

    def reset(
        self,
        profile_id: str,
        *,
        now_ts: float | None = None,
        bond_profile: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        bp = self._resolve_bond(profile_id, bond_profile=bond_profile)
        return self.set_score(
            profile_id,
            int(bp.get("initial_score", 20)),
            now_ts=now_ts,
            bond_profile=bond_profile,
        )

    def record_chat_turn(
        self,
        profile_id: str,
        user_text: str,
        *,
        allow_decrease: bool = True,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        ts = now_ts if now_ts is not None else time.time()
        txt = (user_text or "").strip()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            data = self._get_or_create_row(conn, profile_id, ts)
            old_score = int(data["score"])
            old_lvl = score_to_level(old_score)
            floor_min, _ = level_bounds(old_lvl)
            delta = 0
            reason = "chat"

            if len(txt) >= 2:
                if allow_decrease and _RUDE_RE.search(txt):
                    # Playful micro-deduction protected by current level floor (never drops a tier!)
                    if old_score > floor_min:
                        delta = -1
                        reason = "tease"
                else:
                    rem_cap = max(0, DAILY_CHAT_GAIN_CAP - int(data["daily_chat_gain"]))
                    if rem_cap > 0 and old_score < 100:
                        wanted = 2 if _PRAISE_RE.search(txt) else 1
                        delta = min(wanted, rem_cap, 100 - old_score)
                        data["daily_chat_gain"] = int(data["daily_chat_gain"]) + delta
                        reason = "praise" if wanted > 1 else "chat"

            new_score = max(floor_min if delta < 0 else 0, min(100, old_score + delta))
            actual_delta = new_score - old_score
            new_lvl = score_to_level(new_score)
            data["score"] = new_score
            data["highest_level"] = max(int(data["highest_level"]), new_lvl)
            data["total_interactions"] = int(data["total_interactions"]) + 1
            data["updated_at"] = ts
            self._save_row(conn, data)
            return {
                "state": self._format_state(data),
                "delta": actual_delta,
                "leveled_up": new_lvl > old_lvl,
                "reason": reason,
            }

        return self._run_db(
            "record_chat_turn",
            _op,
            fallback=lambda: {
                "state": self._default_state(profile_id, now_ts=ts, degraded=True),
                "delta": 0,
                "leveled_up": False,
                "reason": "degraded",
            },
        )

    def record_pet(self, profile_id: str, *, now_ts: float | None = None) -> dict[str, Any]:
        ts = now_ts if now_ts is not None else time.time()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            data = self._get_or_create_row(conn, profile_id, ts)
            old_score = int(data["score"])
            old_lvl = score_to_level(old_score)
            on_cooldown = (ts - float(data["last_pet_at"])) < PET_COOLDOWN_SEC
            rem_cap = max(0, DAILY_PET_GAIN_CAP - int(data["daily_pet_gain"]))

            delta = 0
            if not on_cooldown and rem_cap > 0 and old_score < 100:
                delta = 1
                data["daily_pet_gain"] = int(data["daily_pet_gain"]) + 1
                data["last_pet_at"] = ts

            new_score = min(100, old_score + delta)
            new_lvl = score_to_level(new_score)
            data["score"] = new_score
            data["highest_level"] = max(int(data["highest_level"]), new_lvl)
            data["total_interactions"] = int(data["total_interactions"]) + 1
            data["updated_at"] = ts
            self._save_row(conn, data)
            return {
                "state": self._format_state(data),
                "delta": new_score - old_score,
                "leveled_up": new_lvl > old_lvl,
                "reason": "pet",
            }

        return self._run_db(
            "record_pet",
            _op,
            fallback=lambda: {
                "state": self._default_state(profile_id, now_ts=ts, degraded=True),
                "delta": 0,
                "leveled_up": False,
                "reason": "degraded",
            },
        )

    def record_shake(
        self,
        profile_id: str,
        *,
        allow_decrease: bool = True,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        ts = now_ts if now_ts is not None else time.time()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            data = self._get_or_create_row(conn, profile_id, ts)
            old_score = int(data["score"])
            old_lvl = score_to_level(old_score)
            floor_min, _ = level_bounds(old_lvl)
            on_cooldown = (ts - float(data["last_shake_at"])) < SHAKE_COOLDOWN_SEC

            delta = 0
            if allow_decrease and not on_cooldown and old_score > floor_min:
                delta = -1
                data["last_shake_at"] = ts

            new_score = max(floor_min, old_score + delta)
            data["score"] = new_score
            data["total_interactions"] = int(data["total_interactions"]) + 1
            data["updated_at"] = ts
            self._save_row(conn, data)
            return {
                "state": self._format_state(data),
                "delta": new_score - old_score,
                "leveled_up": False,
                "reason": "shake",
            }

        return self._run_db(
            "record_shake",
            _op,
            fallback=lambda: {
                "state": self._default_state(profile_id, now_ts=ts, degraded=True),
                "delta": 0,
                "leveled_up": False,
                "reason": "degraded",
            },
        )

    def build_prompt_block(
        self,
        profile_id: str,
        *,
        enabled: bool = True,
        bond_profile: dict[str, Any] | None = None,
    ) -> str:
        """Build a concrete, OOC-proof relationship stage instruction for the character's System Prompt."""
        if not enabled:
            return ""
        st = self.get_state(profile_id, bond_profile=bond_profile)
        title, _ = _extract_tier(self._resolve_bond(st["profile_id"], bond_profile=bond_profile), st["level"])
        return (
            f"【與主人的目前關係階段（Lv.{st['level']} {title} · 好感度 {st['score']}/100）】\n"
            f"{st['guidance']}\n"
            "（稱呼、主動程度、吐槽或撒嬌的尺度以這個階段為準；角色人設或日語口吻寫了固定稱呼時，以這個階段的寫法優先。"
            f"{BOND_SAMPLE_NOTE}核心人設與口癖不變、絕不 OOC，不要報出好感度分數。）"
        )
