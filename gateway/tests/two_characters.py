"""千問 and 哈基米, whom most tests talk to. A new installation has nobody (C-39)."""
from __future__ import annotations

import json
from pathlib import Path

from app.profiles import PROFILES_SCHEMA_VERSION, default_profiles


def add_two_characters(profiles_path: Path) -> None:
    who = {pid: p.model_dump(exclude={"ja_name_kana", "ja_persona", "ja_example"}) for pid, p in default_profiles().items()}
    profiles_path.write_text(json.dumps({"schema_version": PROFILES_SCHEMA_VERSION, "active_id": "qianwen", "profiles": who}, ensure_ascii=False), encoding="utf-8")
