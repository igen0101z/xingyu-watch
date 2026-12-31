"""What is needed the first time the program starts from an image (B-6).

Nobody can open the console from outside a container without a key, so there the first start makes one."""

from __future__ import annotations

import os

from .auth import generate_access_token
from .config import ConfigManager, RuntimeConfigUpdate


def makes_first_key() -> bool:
    return (os.environ.get("WATCHBOT_MAKE_FIRST_KEY") or "").strip().lower() in ("1", "true", "yes")


def make_first_key(config: ConfigManager) -> str:
    """Make a key when there is none, keep it with the settings, and say it in the log. Returns it, or ""."""
    if not makes_first_key() or config.settings.watchbot_access_token.strip():
        return ""
    key = generate_access_token()
    config.update(RuntimeConfigUpdate(watchbot_access_token=key))
    line = "=" * 64
    print(
        f"\n{line}\n  XingYu started for the first time and made an access key:\n\n      {key}\n\n"
        f"  Open http://<host IP>:{config.settings.watchbot_port} in a browser and sign in with it.\n"
        f"  To find it later: watchbot_access_token in gateway/data/runtime_config.json\n{line}\n",
        flush=True,
    )
    return key
