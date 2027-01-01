"""Takes this service out of the settings of the Gateway in the same repository. Both uninstallers run it."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sys
from urllib.parse import urlsplit


def _is_here(url: str, port: str) -> bool:
    """Whether this address is the service on this computer. Another computer can have one on the same port."""
    try:
        address = urlsplit(url)
        host = address.hostname or ""
        if host == "voice-cpu":  # its name in docker-compose.yml
            return True
        if not host or str(address.port) != port:
            return False
        if host in ("localhost", "host.docker.internal"):
            return True
        family, kind, _, _, where = socket.getaddrinfo(host, 0, type=socket.SOCK_STREAM)[0]
        with socket.socket(family, kind) as s:
            s.bind(where)  # only works with an address of this computer
        return True
    except (OSError, ValueError):
        return False


def reset(path: str, port: str, mode: str = "auto") -> str:
    """`reset`, `backup` (only the backup was this service), `other` (neither was), `unreadable: <why>` or `unwritable: <why>`.
    `mode` "yes" sets the main service back whatever it is."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        return f"unreadable: {exc}"
    gone = []
    for role in ("shared_voice", "backup_voice"):
        urls = [data.get(f"{role}_{part}_base_url") or "" for part in ("asr", "tts")]
        here = data.get(role + "_provider") == "openai_audio" and any(_is_here(url, port) for url in urls)
        if here or (mode == "yes" and role == "shared_voice"):
            gone.append(role)
            data.update({role + "_provider": "none", role + "_asr_base_url": "", role + "_tts_base_url": ""})
    if not gone:
        return "other"
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        shutil.copymode(path, tmp)
        if hasattr(os, "chown"):
            os.chown(tmp, os.stat(path).st_uid, os.stat(path).st_gid)
        os.replace(tmp, path)
    except OSError as exc:
        if os.path.exists(tmp):
            os.remove(tmp)
        return f"unwritable: {exc}"
    return "reset" if "shared_voice" in gone else "backup"


if __name__ == "__main__":
    print(reset(*sys.argv[1:4]))
