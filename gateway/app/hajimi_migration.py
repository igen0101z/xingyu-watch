"""One-time, crash-resumable, idempotent C-18 migration: rename character ID `hajimi` -> `gemini`.

Runs on Gateway startup before managers load `gateway/data/`.
Every artifact (profiles, voice_profiles, voices, rigs, history, summary, memory.db,
affection.db, mcp_servers.json) is checked independently so partial/interrupted migrations
resume cleanly while real naming conflicts (a separate existing `gemini` character alongside
`hajimi`) halt safely without overwriting user data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import config as _cfg_mod
from .storage import (
    atomic_write_json,
    backup_corrupt_file,
    connect_sqlite,
    is_sqlite_corrupt_error,
    is_there,
    sanitize_error_message,
)

logger = logging.getLogger("watchbot.migration.c18")

OLD_ID = "hajimi"
NEW_ID = "gemini"
_STATE_FILENAME = ".hajimi_migration_state.json"
_HAJIMI_TOKEN_RE = re.compile(r"hajimi", re.IGNORECASE)


@dataclass
class HajimiMigrationReport:
    migrated: bool = False
    conflicted: bool = False
    backup_dir: Path | None = None
    warnings: list[dict[str, Any]] = field(default_factory=list)
    steps_done: list[str] = field(default_factory=list)


def _replace_hajimi_filename(filename: str) -> str:
    """Replace `hajimi` (case-insensitive) with `gemini` in a voice filename."""
    if not filename:
        return filename
    return _HAJIMI_TOKEN_RE.sub(NEW_ID, filename)


def _has_hajimi_token(filename: str) -> bool:
    return bool(filename and _HAJIMI_TOKEN_RE.search(filename))


def _read_json_strict(path: Path) -> tuple[Any | None, Exception | None]:
    if not is_there(path):
        return None, None
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except Exception as exc:
        return None, exc


def _make_warning(
    *,
    label: str,
    filename: str,
    message: str,
    reason: str = "",
    backup_path: Path | None = None,
) -> dict[str, Any]:
    return {
        "store": "hajimi_migration",
        "label": label,
        "filename": filename,
        "backup_filename": backup_path.name if backup_path else "",
        "backup_path": str(backup_path) if backup_path else "",
        "detected_at": time.time(),
        "reason": reason,
        "restored_rows": 0,
        "message": message,
    }


def _backup_sqlite(src: Path, dst: Path) -> None:
    """Create a consistent point-in-time backup of a SQLite DB (including WAL contents)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        return
    src_conn = connect_sqlite(src, enable_wal=False)
    try:
        dst_conn = sqlite3.connect(str(dst))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def _sqlite_has_hajimi_memory(db_path: Path) -> tuple[bool, Exception | None]:
    if not db_path.is_file():
        return False, None
    try:
        conn = connect_sqlite(db_path, enable_wal=False)
        try:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "memories" in tables:
                row = conn.execute("SELECT 1 FROM memories WHERE scope = ? LIMIT 1", (OLD_ID,)).fetchone()
                if row is not None:
                    return True, None
            if "extract_progress" in tables:
                row = conn.execute(
                    "SELECT 1 FROM extract_progress WHERE profile_id = ? LIMIT 1", (OLD_ID,)
                ).fetchone()
                if row is not None:
                    return True, None
            return False, None
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        return False, exc


def _sqlite_has_hajimi_affection(db_path: Path) -> tuple[bool, Exception | None]:
    if not db_path.is_file():
        return False, None
    try:
        conn = connect_sqlite(db_path, enable_wal=False)
        try:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "affection_state" in tables:
                row = conn.execute(
                    "SELECT 1 FROM affection_state WHERE profile_id = ? LIMIT 1", (OLD_ID,)
                ).fetchone()
                if row is not None:
                    return True, None
            return False, None
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        return False, exc


def _voice_name_taken(raw: Any) -> bool:
    """Return True when another voice already uses the new ID; hers then keeps its old one (nobody sees the ID)."""
    vps = raw.get("voice_profiles") if isinstance(raw, dict) else None
    return isinstance(vps, dict) and OLD_ID in vps and NEW_ID in vps


def _profiles_needs_migration(raw: Any, *, keep_voice: bool = False) -> bool:
    if not isinstance(raw, dict):
        return False
    if raw.get("active_id") == OLD_ID:
        return True
    profiles = raw.get("profiles")
    if not isinstance(profiles, dict):
        return False
    if OLD_ID in profiles:
        return True
    for pdata in profiles.values():
        if not isinstance(pdata, dict):
            continue
        if pdata.get("avatar_id") == OLD_ID:
            return True
        if keep_voice:
            continue
        if pdata.get("voice_profile_id") == OLD_ID:
            return True
        if _has_hajimi_token(str(pdata.get("ref_audio_file") or "")) or _has_hajimi_token(
            str(pdata.get("ref_audio_file_ja") or "")
        ):
            return True
    return False


def _voice_profiles_needs_migration(raw: Any) -> bool:
    if not isinstance(raw, dict):
        return False
    vps = raw.get("voice_profiles")
    if not isinstance(vps, dict):
        return False
    if OLD_ID in vps:
        return True
    for vdata in vps.values():
        if not isinstance(vdata, dict):
            continue
        if _has_hajimi_token(str(vdata.get("ref_audio_file") or "")) or _has_hajimi_token(
            str(vdata.get("ref_audio_file_ja") or "")
        ):
            return True
        langs = vdata.get("languages")
        if isinstance(langs, dict):
            for lcfg in langs.values():
                if isinstance(lcfg, dict) and _has_hajimi_token(str(lcfg.get("ref_audio_file") or "")):
                    return True
    return False


def _iter_mcp_server_entries(raw: Any) -> list[dict[str, Any]]:
    """Yield server dicts from `mcp_servers.json` (`{"servers": [...]}` list, top-level list, or dict)."""
    if isinstance(raw, list):
        return [s for s in raw if isinstance(s, dict)]
    if isinstance(raw, dict):
        servers = raw.get("servers")
        if isinstance(servers, list):
            return [s for s in servers if isinstance(s, dict)]
        if isinstance(servers, dict):
            return [s for s in servers.values() if isinstance(s, dict)]
    return []


def _mcp_needs_migration(raw: Any) -> bool:
    for sdata in _iter_mcp_server_entries(raw):
        allowed = sdata.get("allowed_profiles")
        if isinstance(allowed, list) and OLD_ID in allowed:
            return True
    return False


def _find_hajimi_voice_files(voices_dir: Path) -> list[Path]:
    if not voices_dir.is_dir():
        return []
    return sorted(
        p for p in voices_dir.iterdir() if p.is_file() and _has_hajimi_token(p.name)
    )


def _rig_gemini_needs_avatar_fix(rigs_dir: Path) -> bool:
    rig_json = rigs_dir / NEW_ID / "rig.json"
    if not rig_json.is_file():
        return False
    data, err = _read_json_strict(rig_json)
    return err is None and isinstance(data, dict) and data.get("avatar_id") == OLD_ID


def _quarantine_corrupt_path(path: Path, reason: Exception) -> Path | None:
    """Move a corrupt file or directory aside as `<name>.corrupt-<ts>` without deleting its bytes."""
    if not path.exists():
        return None
    ts = time.strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.corrupt-{ts}-{secrets.token_hex(2)}")
    try:
        os.replace(path, backup)
        logger.error("Corrupt file/dir %s (%s) quarantined to %s", path, reason, backup)
        return backup
    except OSError as exc:
        logger.error("Failed to quarantine corrupt %s (%s): %s", path, reason, exc)
        return backup_corrupt_file(path, reason, log=logger) if path.is_file() else None


def _copy_file_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _update_rig_json_avatar_id(rig_json: Path) -> None:
    raw, err = _read_json_strict(rig_json)
    if err is not None or not isinstance(raw, dict):
        raise ValueError(f"rig.json damaged: {err or 'not a JSON object'}")
    if raw.get("avatar_id") != NEW_ID:
        raw["avatar_id"] = NEW_ID
        if isinstance(raw.get("version"), int):
            raw["version"] = int(time.time() * 1000)
        atomic_write_json(rig_json, raw)


def migrate_hajimi_to_gemini(data_dir: Path | None = None) -> HajimiMigrationReport:
    """Migrate all persisted `hajimi` character data to `gemini` safely, idempotently, and crash-resumably."""
    base = Path(data_dir) if data_dir is not None else _cfg_mod.DATA_DIR
    report = HajimiMigrationReport()
    if not base.exists():
        return report

    profiles_path = base / "profiles.json"
    voice_profiles_path = base / "voice_profiles.json"
    mcp_path = base / "mcp_servers.json"
    history_old = base / f"history_{OLD_ID}.json"
    history_new = base / f"history_{NEW_ID}.json"
    summary_old = base / f"summary_{OLD_ID}.json"
    summary_new = base / f"summary_{NEW_ID}.json"
    memory_db = base / "memory.db"
    affection_db = base / "affection.db"
    voices_dir = base / "voices"
    rigs_dir = base / "rigs"
    rig_old = rigs_dir / OLD_ID
    rig_new = rigs_dir / NEW_ID
    state_path = base / _STATE_FILENAME

    # ---- Phase 0: Inspect every artifact independently ----
    profiles_raw, profiles_err = _read_json_strict(profiles_path)
    vp_raw, vp_err = _read_json_strict(voice_profiles_path)
    mcp_raw, mcp_err = _read_json_strict(mcp_path)
    mem_has, mem_err = _sqlite_has_hajimi_memory(memory_db)
    aff_has, aff_err = _sqlite_has_hajimi_affection(affection_db)
    keep_voice = _voice_name_taken(vp_raw)
    voice_files = [] if keep_voice else _find_hajimi_voice_files(voices_dir)

    need_profiles = profiles_err is None and _profiles_needs_migration(profiles_raw, keep_voice=keep_voice)
    need_vp = vp_err is None and not keep_voice and _voice_profiles_needs_migration(vp_raw)
    need_mcp = mcp_err is None and _mcp_needs_migration(mcp_raw)
    need_voices = bool(voice_files)
    need_rig_dir = rig_old.is_dir()
    need_rig_fix = _rig_gemini_needs_avatar_fix(rigs_dir)
    need_history = history_old.is_file()
    need_summary = summary_old.is_file()
    need_mem = mem_err is None and mem_has
    need_aff = aff_err is None and aff_has
    has_pending_state = state_path.is_file()

    # Record warnings for corrupt JSON files encountered when other hajimi data exists
    any_work = any(
        (
            need_profiles,
            need_vp,
            need_mcp,
            need_voices,
            need_rig_dir,
            need_rig_fix,
            need_history,
            need_summary,
            need_mem,
            need_aff,
            has_pending_state,
        )
    )

    if not any_work:
        return report

    # ---- Phase 1: Conflict check (ONLY when BOTH `hajimi` and `gemini` coexist in the same store) ----
    if profiles_err is None and isinstance(profiles_raw, dict):
        profs = profiles_raw.get("profiles")
        if isinstance(profs, dict) and OLD_ID in profs and NEW_ID in profs:
            report.conflicted = True
            msg = (
                "偵測到已存在另一個代號為「gemini」的角色，為避免覆蓋資料，已暫停自動將哈基米（hajimi）"
                "搬移為 gemini。請先重新命名或刪除重複的 gemini 角色後再重啟 Gateway。"
            )
            logger.error("C-18 migration aborted due to existing '%s' character conflict in %s", NEW_ID, profiles_path)
            report.warnings.append(
                _make_warning(
                    label="哈基米代號搬移（hajimi → gemini）",
                    filename=profiles_path.name,
                    message=msg,
                    reason="conflict_existing_gemini_character",
                )
            )
            return report

    # Surface warnings for corrupt JSON config files (their own managers will also handle fallback)
    for label, fpath, ferr in (
        ("角色設定檔", profiles_path, profiles_err),
        ("聲線設定檔", voice_profiles_path, vp_err),
        ("MCP 工具設定檔", mcp_path, mcp_err),
    ):
        if ferr is not None:
            bk = backup_corrupt_file(fpath, ferr, log=logger)
            report.warnings.append(
                _make_warning(
                    label=label,
                    filename=fpath.name,
                    backup_path=bk,
                    reason=sanitize_error_message(ferr),
                    message=f"{label}（{fpath.name}）格式損壞，搬移時已略過並保留原檔，其餘正常資料仍會繼續搬移。",
                )
            )
    for label, dbp, derr in (
        ("長期記憶資料庫", memory_db, mem_err),
        ("好感度資料庫", affection_db, aff_err),
    ):
        if derr is not None:
            logger.warning(
                "C-18 migration skipping corrupt SQLite %s (%s); store recovery will handle it.",
                dbp.name,
                sanitize_error_message(derr),
            )

    # ---- Phase 2: Backup before modifying ANY target (resumable via state file) ----
    backup_dir: Path | None = None
    if has_pending_state:
        st_raw, st_err = _read_json_strict(state_path)
        if st_err is None and isinstance(st_raw, dict) and st_raw.get("backup_dir"):
            cand = Path(str(st_raw["backup_dir"]))
            if cand.is_dir():
                backup_dir = cand
    if backup_dir is None:
        stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
        backup_dir = base / "backups" / f"hajimi_to_gemini_{stamp}"
        backup_dir.mkdir(parents=True, exist_ok=True)
    report.backup_dir = backup_dir

    # Snapshot every source artifact that still needs work (never overwrite an existing backup copy)
    def _backup_file_once(src: Path, rel: str) -> None:
        if not is_there(src):
            return
        dst = backup_dir / rel
        if is_there(dst):
            return
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    if need_profiles:
        _backup_file_once(profiles_path, "profiles.json")
    if need_vp:
        _backup_file_once(voice_profiles_path, "voice_profiles.json")
    if need_mcp:
        _backup_file_once(mcp_path, "mcp_servers.json")
    if need_history:
        _backup_file_once(history_old, history_old.name)
    if need_summary:
        _backup_file_once(summary_old, summary_old.name)
    for vf in voice_files:
        _backup_file_once(vf, f"voices/{vf.name}")
    if need_rig_dir and not (backup_dir / "rigs" / OLD_ID).exists():
        shutil.copytree(rig_old, backup_dir / "rigs" / OLD_ID)
    elif need_rig_fix and not (backup_dir / "rigs" / NEW_ID / "rig.json").exists():
        _backup_file_once(rig_new / "rig.json", f"rigs/{NEW_ID}/rig.json")
    if need_mem:
        try:
            _backup_sqlite(memory_db, backup_dir / "memory.db")
        except sqlite3.DatabaseError as exc:
            logger.warning("Failed to backup memory.db before C-18 migration (%s); skipping memory.db", exc)
            need_mem = False
    if need_aff:
        try:
            _backup_sqlite(affection_db, backup_dir / "affection.db")
        except sqlite3.DatabaseError as exc:
            logger.warning("Failed to backup affection.db before C-18 migration (%s); skipping affection.db", exc)
            need_aff = False

    atomic_write_json(
        state_path,
        {"status": "in_progress", "backup_dir": str(backup_dir), "started_at": time.time()},
    )

    # ---- Phase 3: Write/update targets (keep ALL old files until every step succeeds!) ----
    old_files_to_delete: list[Path] = []
    old_dirs_to_delete: list[Path] = []

    # 3a. Voice audio clips (`voices/*hajimi*` -> `voices/*gemini*`)
    if need_voices:
        for vf in voice_files:
            target_vf = voices_dir / _replace_hajimi_filename(vf.name)
            if target_vf != vf:
                if not is_there(target_vf):
                    _copy_file_atomic(vf, target_vf)
                old_files_to_delete.append(vf)
        report.steps_done.append("voices")

    # 3b. Rig directory (`rigs/hajimi/` -> `rigs/gemini/` + update `rig.json` avatar_id)
    if need_rig_dir:
        src_rig_json = rig_old / "rig.json"
        _, rig_json_err = _read_json_strict(src_rig_json) if is_there(src_rig_json) else (None, FileNotFoundError("rig.json missing"))
        if rig_json_err is not None and not rig_new.is_dir():
            bk_rig = _quarantine_corrupt_path(rig_old, rig_json_err)
            report.warnings.append(
                _make_warning(
                    label="哈基米立繪設定（rig.json）",
                    filename="rigs/hajimi/rig.json",
                    backup_path=bk_rig,
                    reason=sanitize_error_message(rig_json_err),
                    message="哈基米立繪設定檔（rigs/hajimi/rig.json）損壞，已保留備份並略過搬移此立繪。",
                )
            )
        else:
            if not rig_new.exists():
                tmp_rig_dir = rigs_dir / f".{NEW_ID}_migrating_{secrets.token_hex(3)}"
                try:
                    shutil.copytree(rig_old, tmp_rig_dir)
                    if (tmp_rig_dir / "rig.json").is_file():
                        _update_rig_json_avatar_id(tmp_rig_dir / "rig.json")
                    os.replace(tmp_rig_dir, rig_new)
                except Exception:
                    shutil.rmtree(tmp_rig_dir, ignore_errors=True)
                    raise
            else:
                # Resuming after partial copy or git-mv: ensure missing files and avatar_id are synced
                for item in rig_old.iterdir():
                    dst_item = rig_new / item.name
                    if item.is_file() and not is_there(dst_item):
                        _copy_file_atomic(item, dst_item)
                if (rig_new / "rig.json").is_file():
                    _update_rig_json_avatar_id(rig_new / "rig.json")
            old_dirs_to_delete.append(rig_old)
            report.steps_done.append("rigs")
    elif need_rig_fix:
        _update_rig_json_avatar_id(rig_new / "rig.json")
        report.steps_done.append("rigs")

    # 3c. Chat history (`history_hajimi.json` -> `history_gemini.json`)
    if need_history:
        h_raw, h_err = _read_json_strict(history_old)
        if h_err is not None or not isinstance(h_raw, list):
            err_obj = h_err if h_err is not None else ValueError("history_hajimi.json is not a JSON list")
            bk_h = _quarantine_corrupt_path(history_old, err_obj)
            report.warnings.append(
                _make_warning(
                    label="哈基米對話紀錄",
                    filename=history_old.name,
                    backup_path=bk_h,
                    reason=sanitize_error_message(err_obj),
                    message=f"哈基米對話紀錄（{history_old.name}）損壞，已保留備份並略過搬移。",
                )
            )
        else:
            rewritten: list[Any] = []
            for item in h_raw:
                if isinstance(item, dict):
                    copied = dict(item)
                    if copied.get("profile_id") == OLD_ID:
                        copied["profile_id"] = NEW_ID
                    rewritten.append(copied)
                else:
                    rewritten.append(item)
            write_target = not is_there(history_new)
            if not write_target:
                existing_h, existing_err = _read_json_strict(history_new)
                if existing_err is not None or (isinstance(existing_h, list) and len(existing_h) == 0 and len(rewritten) > 0):
                    write_target = True
            if write_target:
                atomic_write_json(history_new, rewritten)
            old_files_to_delete.append(history_old)
            report.steps_done.append("history")

    # 3d. Context summary (`summary_hajimi.json` -> `summary_gemini.json`)
    if need_summary:
        s_raw, s_err = _read_json_strict(summary_old)
        if s_err is not None or not isinstance(s_raw, dict):
            err_obj = s_err if s_err is not None else ValueError("summary_hajimi.json is not a JSON object")
            bk_s = _quarantine_corrupt_path(summary_old, err_obj)
            report.warnings.append(
                _make_warning(
                    label="哈基米前情提要",
                    filename=summary_old.name,
                    backup_path=bk_s,
                    reason=sanitize_error_message(err_obj),
                    message=f"哈基米前情提要（{summary_old.name}）損壞，已保留備份並略過搬移。",
                )
            )
        else:
            write_target = not is_there(summary_new)
            if not write_target:
                existing_s, existing_err = _read_json_strict(summary_new)
                if existing_err is not None or (
                    isinstance(existing_s, dict)
                    and not str(existing_s.get("summary") or "").strip()
                    and str(s_raw.get("summary") or "").strip()
                ):
                    write_target = True
            if write_target:
                atomic_write_json(summary_new, s_raw)
            old_files_to_delete.append(summary_old)
            report.steps_done.append("summary")

    # 3e. Long-term memories + extract_progress (`memory.db`)
    if need_mem:
        conn = connect_sqlite(memory_db, enable_wal=False)
        try:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "memories" in tables:
                cur = conn.execute("UPDATE memories SET scope = ? WHERE scope = ?", (NEW_ID, OLD_ID))
                if cur.rowcount and "memories_fts" in tables:
                    try:
                        conn.execute(
                            "DELETE FROM memories_fts WHERE rowid IN (SELECT id FROM memories WHERE scope = ?)",
                            (NEW_ID,),
                        )
                        conn.execute(
                            "INSERT INTO memories_fts (rowid, content, scope) "
                            "SELECT id, content, scope FROM memories WHERE scope = ?",
                            (NEW_ID,),
                        )
                    except sqlite3.DatabaseError as fts_exc:
                        if is_sqlite_corrupt_error(fts_exc):
                            raise
                        logger.warning("memories_fts sync skipped during C-18 migration: %s", fts_exc)
            if "extract_progress" in tables:
                has_new_ep = conn.execute(
                    "SELECT 1 FROM extract_progress WHERE profile_id = ? LIMIT 1", (NEW_ID,)
                ).fetchone()
                if has_new_ep is None:
                    conn.execute(
                        "UPDATE extract_progress SET profile_id = ? WHERE profile_id = ?",
                        (NEW_ID, OLD_ID),
                    )
                else:
                    conn.execute("DELETE FROM extract_progress WHERE profile_id = ?", (OLD_ID,))
            conn.commit()
            report.steps_done.append("memory_db")
        except sqlite3.DatabaseError as exc:
            conn.rollback()
            if is_sqlite_corrupt_error(exc):
                logger.warning("memory.db corrupted during C-18 migration (%s); store recovery will handle it.", exc)
            else:
                raise
        finally:
            conn.close()

    # 3f. Affection (`affection.db`)
    if need_aff:
        conn = connect_sqlite(affection_db, enable_wal=False)
        try:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "affection_state" in tables:
                old_row = conn.execute(
                    "SELECT total_interactions FROM affection_state WHERE profile_id = ?", (OLD_ID,)
                ).fetchone()
                new_row = conn.execute(
                    "SELECT total_interactions FROM affection_state WHERE profile_id = ?", (NEW_ID,)
                ).fetchone()
                if old_row is not None:
                    if new_row is None:
                        conn.execute(
                            "UPDATE affection_state SET profile_id = ? WHERE profile_id = ?",
                            (NEW_ID, OLD_ID),
                        )
                    elif int(new_row["total_interactions"] or 0) == 0 and int(old_row["total_interactions"] or 0) > 0:
                        conn.execute("DELETE FROM affection_state WHERE profile_id = ?", (NEW_ID,))
                        conn.execute(
                            "UPDATE affection_state SET profile_id = ? WHERE profile_id = ?",
                            (NEW_ID, OLD_ID),
                        )
                    else:
                        conn.execute("DELETE FROM affection_state WHERE profile_id = ?", (OLD_ID,))
            conn.commit()
            report.steps_done.append("affection_db")
        except sqlite3.DatabaseError as exc:
            conn.rollback()
            if is_sqlite_corrupt_error(exc):
                logger.warning("affection.db corrupted during C-18 migration (%s); store recovery will handle it.", exc)
            else:
                raise
        finally:
            conn.close()

    # 3g. MCP tool permissions (`mcp_servers.json`)
    if need_mcp and mcp_raw is not None:
        changed_mcp = False
        for sdata in _iter_mcp_server_entries(mcp_raw):
            allowed = sdata.get("allowed_profiles")
            if isinstance(allowed, list) and OLD_ID in allowed:
                new_allowed: list[str] = []
                for pid in allowed:
                    mapped = NEW_ID if pid == OLD_ID else pid
                    if mapped not in new_allowed:
                        new_allowed.append(mapped)
                sdata["allowed_profiles"] = new_allowed
                changed_mcp = True
        if changed_mcp:
            atomic_write_json(mcp_path, mcp_raw)
            report.steps_done.append("mcp_servers")

    # 3h. Voice profiles (`voice_profiles.json`)
    if need_vp and isinstance(vp_raw, dict):
        vps = vp_raw.get("voice_profiles")
        if isinstance(vps, dict):
            new_vps: dict[str, Any] = {}
            for vid, vdata in vps.items():
                if not isinstance(vdata, dict):
                    new_vps[vid] = vdata
                    continue
                updated_v = dict(vdata)
                target_vid = NEW_ID if vid == OLD_ID else vid
                if vid == OLD_ID:
                    updated_v["id"] = NEW_ID
                for af_field in ("ref_audio_file", "ref_audio_file_ja"):
                    af_val = updated_v.get(af_field)
                    if isinstance(af_val, str) and _has_hajimi_token(af_val):
                        updated_v[af_field] = _replace_hajimi_filename(af_val)
                langs = updated_v.get("languages")
                if isinstance(langs, dict):
                    new_langs: dict[str, Any] = {}
                    for lk, lcfg in langs.items():
                        if isinstance(lcfg, dict):
                            lc_copy = dict(lcfg)
                            laf = lc_copy.get("ref_audio_file")
                            if isinstance(laf, str) and _has_hajimi_token(laf):
                                lc_copy["ref_audio_file"] = _replace_hajimi_filename(laf)
                            new_langs[lk] = lc_copy
                        else:
                            new_langs[lk] = lcfg
                    updated_v["languages"] = new_langs
                new_vps[target_vid] = updated_v
            vp_raw["voice_profiles"] = new_vps
            atomic_write_json(voice_profiles_path, vp_raw)
            report.steps_done.append("voice_profiles")

    # 3i. Character profiles (`profiles.json`)
    if need_profiles and isinstance(profiles_raw, dict):
        if profiles_raw.get("active_id") == OLD_ID:
            profiles_raw["active_id"] = NEW_ID
        profs = profiles_raw.get("profiles")
        if isinstance(profs, dict):
            new_profs: dict[str, Any] = {}
            for pid, pdata in profs.items():
                if not isinstance(pdata, dict):
                    new_profs[pid] = pdata
                    continue
                updated_p = dict(pdata)
                target_pid = NEW_ID if pid == OLD_ID else pid
                if pid == OLD_ID:
                    updated_p["id"] = NEW_ID
                if updated_p.get("avatar_id") == OLD_ID:
                    updated_p["avatar_id"] = NEW_ID
                if updated_p.get("voice_profile_id") == OLD_ID and not keep_voice:
                    updated_p["voice_profile_id"] = NEW_ID
                for af_field in () if keep_voice else ("ref_audio_file", "ref_audio_file_ja"):
                    af_val = updated_p.get(af_field)
                    if isinstance(af_val, str) and _has_hajimi_token(af_val):
                        updated_p[af_field] = _replace_hajimi_filename(af_val)
                new_profs[target_pid] = updated_p
            profiles_raw["profiles"] = new_profs
        atomic_write_json(profiles_path, profiles_raw)
        report.steps_done.append("profiles")

    # ---- Phase 4: Delete old files ONLY after every target migration succeeded ----
    for old_f in old_files_to_delete:
        try:
            old_f.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not delete migrated legacy file %s: %s", old_f, exc)
    for old_d in old_dirs_to_delete:
        try:
            shutil.rmtree(old_d)
        except OSError as exc:
            logger.warning("Could not delete migrated legacy dir %s: %s", old_d, exc)

    state_path.unlink(missing_ok=True)
    report.migrated = bool(report.steps_done)
    if report.migrated:
        logger.info(
            "C-18 migration completed (%s); backup kept at %s",
            ", ".join(report.steps_done),
            backup_dir,
        )
    return report
