"""The computer around the Gateway. In Docker, 127.0.0.1 is the container itself, and that computer has a name of its own."""
from __future__ import annotations

import os
import sys

import httpx

from .lang import tr

DOCKER_HOST = "host.docker.internal"  # Docker Desktop knows it; docker-compose.yml adds it on Linux


def in_container() -> bool:
    """The image says so. What is found there are addresses of the container, and no watch can reach those."""
    return bool(os.environ.get("WATCHBOT_IN_CONTAINER"))


def speech_installer() -> str:
    """Which installer of `voice-cpu` fits this computer: `docker`, `windows` or `linux`. Empty when it is not known."""
    if in_container():
        return "docker"
    return {"win32": "windows", "linux": "linux"}.get(sys.platform, "")


def beside(url: str) -> str:
    """The address of a service on the same computer, as it is reached from here."""
    return url.replace("127.0.0.1", DOCKER_HOST) if in_container() else url


def usual_omlx() -> str:
    """Where the shared oMLX is until an address is entered."""
    return beside("http://127.0.0.1:8000/v1")


def connection_advice(exc: BaseException) -> str:
    """What to look at when nobody was reached, for pages where the address is entered. Empty for other errors."""
    if not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return ""
    try:
        host = exc.request.url.host
    except RuntimeError:  # it does not know its request
        host = ""
    if in_container() and (host in ("localhost", "::1") or host.startswith("127.")):
        return tr("{host} 在 Docker 中代表容器本身，若服務在同一台主機上執行，請改為 {other}", host=host, other=DOCKER_HOST)
    return tr("請確認服務已啟動，且網址正確")
