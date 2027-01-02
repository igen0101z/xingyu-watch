"""The drawings of the characters that come with the program (B-8).

They have a licence of their own, so they are not a part of the program: a public repository of their own has them, and
they are fetched only after somebody agreed to that licence in the console. `drawings.json` says which version of it, and
what every file has to be, so nothing else can come in here. It is made by `scripts/publish/drawings.py`.

Nothing depends on them. When that repository is gone one day, every character still works, with the first letter of her
name in place of a face. A version of the program that shall not offer them any more has an empty `repo` in that file."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import shutil
import time
import zipfile
from collections.abc import Awaitable, Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx

from .rig_manager import RigManager, is_drawing
from .storage import atomic_write_json, backup_corrupt_file, in_folder, is_there

logger = logging.getLogger("watchbot.gateway")

LIST = Path(__file__).with_name("drawings.json")
TEXTS = ("LICENSE", "NOTICE")  # who drew them and what is allowed: always next to them
MOST_BYTES = 80 * 1024 * 1024


@lru_cache(maxsize=1)
def wanted() -> dict[str, Any]:
    return json.loads(LIST.read_text(encoding="utf-8"))


def address() -> str:
    """Where the archive is. `WATCHBOT_DRAWINGS_URL` is for places that GitHub cannot be reached from; the files are checked all the same."""
    if other := os.environ.get("WATCHBOT_DRAWINGS_URL", "").strip():
        return other
    d = wanted()
    return f"https://github.com/{d['repo']}/archive/refs/tags/{d['version']}.zip" if d["repo"] else ""


def ids() -> list[str]:
    return list(dict.fromkeys(name.split("/")[0] for name in wanted()["files"] if "/" in name))


def checked(archive: bytes) -> dict[str, bytes]:
    """The files we know from the archive, or an error. GitHub puts everything in one folder; whatever else is there is not read."""
    files = {}
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        inside = {name: info for info in z.infolist() for name in (info.filename, info.filename.partition("/")[2])}
        for name, digest in wanted()["files"].items():
            if (info := inside.get(name)) is None or info.file_size > MOST_BYTES:
                raise ValueError(f"{name} is missing")
            with z.open(info) as packed:  # `z.read` unpacks all of it before it looks at the size, which can be a lie
                files[name] = packed.read(info.file_size + 1)
            if hashlib.sha256(files[name]).hexdigest() != digest:
                raise ValueError(f"{name} is not the file it should be")
    return files


class Drawings:
    def __init__(self, rigs: RigManager, tell: Callable[[list[str]], Awaitable[None]]) -> None:
        self._rigs, self._tell = rigs, tell  # tell: what came, or nothing but that the state is another one
        self._task: asyncio.Task[None] | None = None
        self._failed, self._done = False, 0

    def missing(self) -> list[str]:
        return [i for i in ids() if self._is_missing(i)]

    def _is_missing(self, i: str) -> bool:
        return not self._rigs.has_rig(i) or self._damaged(i)

    def _rig(self, i: str) -> Any:
        """What stands in its rig.json. Not with `get_rig`: when the disk fails for a moment, that says there is none."""
        try:
            return json.loads((self._rigs.folder / self._rigs.id_of(i) / "rig.json").read_bytes())
        except ValueError:
            return None

    def _ours(self, i: str) -> dict[str, str]:
        return {name.partition("/")[2]: digest for name, digest in wanted()["files"].items() if name.startswith(f"{i}/")}

    def _damaged(self, i: str) -> bool:
        """Its rig.json cannot be used, or a picture of it is gone. Only when all the others are ours: whoever brought in
        pictures of their own keeps them, whatever happened to them."""
        folder, rig = self._rigs.folder / self._rigs.id_of(i), self._rig(i)
        if is_drawing(rig):
            layers = {layer["file"] for layer in rig["layers"]}
            if not layers <= self._ours(i).keys() or layers <= {p.name for p in os.scandir(folder) if p.stat().st_size}:
                return False
        return self._all_ours(i, folder, "*.png")

    def _all_ours(self, i: str, folder: Path, pattern: str) -> bool:
        """Nobody brought in any of these. An empty one is what a power cut can leave of ours."""
        ours = self._ours(i)
        return all(p.name in ours and (not p.stat().st_size or hashlib.sha256(p.read_bytes()).hexdigest() == ours[p.name]) for p in in_folder(folder, pattern))

    def public(self) -> dict[str, Any]:
        """`ready`: all are here. `none`: they are not offered. `missing`, `loading` or `failed` otherwise."""
        d, loading = wanted(), self._task is not None and not self._task.done()
        try:
            missing = bool(self.missing())
        except OSError:  # the console opens with this. Nothing is written over a drawing that cannot be looked at.
            missing = True
        state = "ready" if not missing else "none" if not address() else "loading" if loading else "failed" if self._failed else "missing"
        source = f"https://github.com/{d['repo']}/blob/{d['version']}/NOTICE" if d["repo"] else ""
        return {"state": state, "bytes": d["bytes"], "done": min(self._done, d["bytes"]) if loading else 0, "notice_url": source}

    def begin(self) -> None:
        if self.public()["state"] in ("missing", "failed"):
            self._failed, self._done = False, 0
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _run(self) -> None:
        came: list[str] = []
        try:
            await self._tell([])
            files = await asyncio.to_thread(checked, await self._fetch())
            await asyncio.to_thread(self._put, files, came)
        except Exception as exc:  # no network, the repository is gone, the disk is full: she has no drawing then, and that is all
            self._failed = True
            logger.warning("The drawings could not be downloaded from %s: %s", address(), str(exc) or type(exc).__name__)
        self._task = None  # done, for whoever is told now
        await self._tell(came)

    async def _fetch(self) -> bytes:
        got, told = bytearray(), 0
        async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30, connect=15)) as client, client.stream("GET", address()) as res:
            res.raise_for_status()
            async for chunk in res.aiter_bytes():
                got += chunk
                self._done = len(got)
                if self._done > MOST_BYTES:
                    raise ValueError("the archive is much too big")
                if self._done - told > wanted()["bytes"] // 20:
                    told = self._done
                    await self._tell([])
        return bytes(got)

    def _put(self, files: dict[str, bytes], came: list[str]) -> None:
        """A drawing that is here already and not damaged stays as it is: it may have been changed in the workshop.
        `came` is told of every one at once, because the disk can be full before the last one."""
        folder = self._rigs.folder
        folder.mkdir(parents=True, exist_ok=True)
        for name in TEXTS:
            (folder / name).write_bytes(files[name])
        for i in self.missing():
            half = folder / f".{i}.new"  # one that is cut off must not look like a drawing
            shutil.rmtree(half, ignore_errors=True)
            for name in files:
                if name.startswith(f"{i}/"):
                    place = half / name.partition("/")[2]
                    place.parent.mkdir(parents=True, exist_ok=True)
                    place.write_bytes(files[name])
            with self._rigs.changing:  # from the last look until it is done, nobody brings in an own one or moves this one
                if self._is_missing(i):
                    self._replace(i, half, json.loads(files[f"{i}/rig.json"]))
                    came.append(i)
                else:
                    shutil.rmtree(half, ignore_errors=True)  # somebody brought in an own one meanwhile

    def _replace(self, i: str, half: Path, ours: dict[str, Any]) -> None:
        if self._rigs.has_rig(i):  # damaged. Only what is missing comes back: a PSD or notes that somebody put next to it are theirs
            place, rig = self._rigs.folder / self._rigs.id_of(i), self._rig(i)
            if not is_drawing(rig) and (place / "rig.json").stat().st_size and backup_corrupt_file(place / "rig.json", ValueError("it is no drawing")) is None:
                raise OSError("The damaged rig.json could not be kept")
            for p in in_folder(half, "*.png"):
                if not is_there(place / p.name) or not (place / p.name).stat().st_size:
                    os.replace(p, place / p.name)
            # last, so that one that fails here is still damaged. What was moved in the workshop stays, and the version tells everybody to load it again
            atomic_write_json(place / "rig.json", {**(rig if is_drawing(rig) else ours), "version": int(time.time() * 1000)})
            shutil.rmtree(half, ignore_errors=True)
            return
        place = self._rigs.folder / i
        if self._all_ours(i, place, "*"):
            shutil.rmtree(place, ignore_errors=True)  # an empty folder, or one without its rig.json
        else:  # somebody's own pictures. Without their rig.json nobody knows where they belong, but they are not ours to delete
            aside = self._rigs.folder / self._rigs.new_id(f"{i}_own", ())
            place.rename(aside)
            logger.warning("%s had no rig.json. What was in it is now in %s", place, aside)
        half.rename(place)
