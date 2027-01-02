"""From Python 3.14 `Path.exists()` says no when the disk fails for a moment. Nothing may be written over or deleted because of that (C-88)."""
from __future__ import annotations

import asyncio
import errno
import fnmatch
import json
import os
import shutil
import sqlite3
import stat as kinds
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from test_c53_kept_safely import talked, world  # noqa: F401
from test_c60_kept_and_private import unreadable
from test_c62_muse import bundle
from test_c63_really_gone import put_aside, texts

from app import c20_migration, config, hajimi_migration, storage
from app.context import AppContext
from app.storage import all_or_nothing, is_there, set_aside
from app.watch_pairing import PairedWatch

ALWAYS = 1_000_000
Failing = Callable[..., int]


@pytest.fixture
def failing(monkeypatch: pytest.MonkeyPatch) -> Failing:
    """`failing(name)`: the disk does not answer the next question about this file, or the next few, or one that comes `after` some
    others. `failing(name, 0)`: it does again. What it returns is how many it did not answer until then. The questions of pathlib
    behave as in Python 3.14, whichever version this is."""
    left: dict[str, int] = {}
    wait: dict[str, int] = {}
    real = os.stat

    def stat(path, *a, **kw):
        name = os.path.basename(os.fspath(path)) if isinstance(path, (str, os.PathLike)) else ""
        if left.get(name, 0) > 0:
            if wait[name] > 0:
                wait[name] -= 1
            else:
                left[name] -= 1
                raise OSError(errno.EIO, "Input/output error")
        return real(path, *a, **kw)

    def asks(right: Callable[[int], bool]):
        def ask(path: Path, **_kw) -> bool:
            try:
                return right(os.stat(path).st_mode)
            except (OSError, ValueError):
                return False

        return ask

    monkeypatch.setattr(os, "stat", stat)
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)
    for name, right in (("exists", lambda _mode: True), ("is_file", kinds.S_ISREG), ("is_dir", kinds.S_ISDIR)):
        monkeypatch.setattr(Path, name, asks(right))

    def fail(name: str, times: int = 1, *, after: int = 0) -> int:
        before = left.get(name, 0)
        left[name], wait[name] = times, after
        return before

    return fail


def each_question(failing: Failing, name: str, what: Callable[[], None]) -> Iterator[bool]:
    """Does it again and again. Each time the disk does not answer another one of the questions about this file, until all of
    them have had their turn. Whether it ended with an error."""
    for number in range(100):
        failing(name, after=number)
        try:
            what()
            ended = False
        except OSError:
            ended = True
        if failing(name, 0):  # there was no such question any more
            assert number, f"nobody asks for {name}"
            return
        yield ended
    raise AssertionError("it never ends")


def contents(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.iterdir() if p.suffix == ".json"}


# ---- the question itself ----


def test_only_a_file_that_was_not_found_is_not_there(tmp_path: Path, failing: Failing) -> None:
    file = tmp_path / "x.json"
    assert not is_there(file) and not is_there(tmp_path / "nowhere" / "x.json")
    file.write_text("{}", encoding="utf-8")
    assert is_there(file) and is_there(tmp_path) and not is_there(file / "below a file")
    failing("x.json")
    with pytest.raises(OSError):
        is_there(file)
    assert is_there(file)


@pytest.mark.parametrize(("winerror", "there"), [(2, False), (3, False), (267, False), (53, None), (67, None)])
def test_a_network_drive_that_does_not_answer_is_not_a_missing_file(monkeypatch: pytest.MonkeyPatch, winerror: int, there: bool | None) -> None:
    def stat(_path: Path, **_kw):
        exc = NotADirectoryError(errno.ENOTDIR, "not a folder") if winerror == 267 else FileNotFoundError(errno.ENOENT, "not found")
        exc.winerror = winerror
        raise exc

    monkeypatch.setattr(Path, "stat", stat)
    if there is None:
        with pytest.raises(FileNotFoundError):
            is_there(Path("x.json"))
    else:
        assert is_there(Path("x.json")) is there


# ---- conversations ----


@pytest.mark.parametrize("times", [1, ALWAYS])
def test_a_conversation_stays_when_the_disk_fails(world, failing: Failing, times: int) -> None:  # noqa: F811
    client, ctx = world
    folder = talked(ctx)
    files = [f"{kind}_qianwen.json" for kind in ("history", "spoken", "summary")]
    before = contents(folder)
    again = AppContext().hub
    for kept in (again._histories, again._spoken, again._summaries):
        kept.clear()
    for name in files:
        failing(name, times)
    asyncio.run(again.add_message("user", "再說一句", profile_id="qianwen"))
    again.set_session_summary("qianwen", "只知道最後一句") if times == ALWAYS else again.get_session_summary("qianwen")
    for name in files:
        failing(name, 0)
    asyncio.run(again.add_message("assistant", "嗯", profile_id="qianwen"))
    assert texts(again)[0] == "我的秘密" and texts(again)[2:] == ["再說一句", "嗯"] and not again.unsaved
    assert [m["text"] for m in json.loads((folder / files[0]).read_bytes())] == texts(again)
    assert set(json.loads(before[files[1]])) <= set(json.loads((folder / files[1]).read_bytes()))
    assert again.get_session_summary("qianwen")["summary"] == "聊過秘密"


def not_listed(m: pytest.MonkeyPatch, folder: Path, times: int) -> None:
    """What is in the folder cannot be read for some time. As from Python 3.13, `Path.glob()` keeps that to itself."""
    left = [times]

    def fails(real):
        def ask(path=".", *a):
            if isinstance(path, (str, os.PathLike)) and Path(path) == folder and left[0] > 0:
                left[0] -= 1
                raise OSError(errno.EIO, "Input/output error")
            return real(path, *a)

        return ask

    def glob(path: Path, pattern: str, **_kw) -> list[Path]:
        try:
            return [path / name for name in fnmatch.filter(os.listdir(path), pattern)]
        except OSError:
            return []

    m.setattr(os, "listdir", fails(os.listdir))
    m.setattr(os, "scandir", fails(os.scandir))
    m.setattr(Path, "glob", glob)


@pytest.mark.parametrize("times", [1, 2, 3, 4, ALWAYS])
def test_the_only_copy_stays_when_nobody_can_say_what_is_in_the_folder(world, monkeypatch: pytest.MonkeyPatch, times: int) -> None:  # noqa: F811
    """After a power cut the copy was not seen, the next words were written to a new file, and with the next start the copy went."""
    client, ctx = world
    folder = talked(ctx)
    before = texts(ctx.hub)
    put_aside(folder)
    with monkeypatch.context() as m:
        not_listed(m, folder, times)
        again = AppContext().hub
        asyncio.run(again.add_message("user", "再說一句", profile_id="qianwen"))
        assert again.unsaved or times != ALWAYS  # and the console says so
    assert texts(again) == [*before, "再說一句"] and not again.unsaved
    for _ in range(2):
        last = AppContext().hub
        assert texts(last) == [*before, "再說一句"] and last.get_session_summary("qianwen")["summary"] == "聊過秘密"
    assert not list(folder.glob(".*.tmp"))


def test_clearing_says_so_when_it_cannot_see_what_else_there_is(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """It said that all of it was gone, and a backup with the conversation in it stayed."""
    client, ctx = world
    folder = talked(ctx)
    backup = folder / "history_qianwen.json.corrupt-20270101-000000-abcd"
    backup.write_text("我的秘密", encoding="utf-8")
    with monkeypatch.context() as m:
        not_listed(m, folder, ALWAYS)
        with pytest.raises(storage.StoreUnavailableError):
            asyncio.run(ctx.hub.clear_history("qianwen"))
    assert texts(AppContext().hub)[0] == "我的秘密"
    asyncio.run(ctx.hub.clear_history("qianwen"))
    assert not backup.exists()


def test_a_damaged_file_is_backed_up_although_nobody_can_say_what_is_in_the_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    file = tmp_path / "watches.json"
    file.write_text("{", encoding="utf-8")
    not_listed(monkeypatch, tmp_path, 1)
    kept = storage.backup_corrupt_file(file, ValueError("damaged"))
    assert kept is not None and kept.read_text(encoding="utf-8") == "{"


@pytest.mark.parametrize("about", ["", ".gone"])
def test_a_conversation_that_was_cleared_does_not_come_back(world, failing: Failing, about: str) -> None:  # noqa: F811
    """What was left of it has a note that it is gone. The disk fails when it is asked for the one or for the other."""
    client, ctx = world
    folder = talked(ctx)
    put_aside(folder)
    copies = list(folder.glob(".*.tmp"))
    assert len(copies) == 3
    for copy in copies:
        copy.with_name(copy.name + ".gone").touch()
        failing(copy.name + about, ALWAYS)
    assert texts(AppContext().hub) == []
    for copy in copies:
        failing(copy.name + about, 0)
    assert texts(AppContext().hub) == [] and not list(folder.glob(".*.tmp*"))


def test_a_damaged_conversation_is_kept_before_the_copy_replaces_it(world, failing: Failing) -> None:  # noqa: F811
    client, ctx = world
    folder = talked(ctx)
    put_aside(folder, kinds=("history",))
    (folder / "history_qianwen.json").write_bytes(b"what nobody can read")
    failing("history_qianwen.json", ALWAYS)
    AppContext()
    failing("history_qianwen.json", 0)
    assert len(texts(AppContext().hub)) == 2
    assert [p.read_bytes() for p in folder.glob("history_qianwen.json.corrupt-*")] == [b"what nobody can read"]


# ---- characters, models, voices, tools, watches and settings ----


@pytest.mark.parametrize("name", ["profiles.json", "model_profiles.json", "voice_profiles.json", "mcp_servers.json", "watches.json", "runtime_config.json"])
def test_it_does_not_start_with_nothing_when_the_disk_fails(world, failing: Failing, name: str) -> None:  # noqa: F811
    client, ctx = world
    folder = ctx.rig_mgr._dir.parent
    client.post("/api/mcp/servers", json={"name": "工具", "transport": "http", "url": "http://10.0.0.9:9/mcp"})
    ctx.watch_mgr._save()
    ctx.profile_mgr._save()
    before = contents(folder)
    assert name in before
    failing(name, ALWAYS)
    with pytest.raises(OSError):
        AppContext()
    assert contents(folder) == before
    failing(name, 0)
    AppContext()
    assert contents(folder)[name] == before[name] and not list(folder.glob("*.corrupt-*"))


@pytest.mark.parametrize("name", ["profiles.json", "model_profiles.json", "voice_profiles.json", "mcp_servers.json", "watches.json", "runtime_config.json"])
def test_it_starts_with_everything_or_not_at_all(world, failing: Failing, name: str) -> None:  # noqa: F811
    """One question is not answered, and it is another one each time."""
    client, ctx = world
    folder = ctx.rig_mgr._dir.parent
    client.post("/api/mcp/servers", json={"name": "工具", "transport": "http", "url": "http://10.0.0.9:9/mcp"})
    client.post("/api/model-profiles", json={"id": "mine", "name": "Mine", "llm_provider": "openai_compat", "llm_base_url": "http://10.0.0.9:9/v1", "llm_model": "m"})
    client.post("/api/voice-profiles", json={"name": "自己的聲音"})
    client.post("/api/config", json={"memory_enabled": False})
    ctx.watch_mgr._watches["w"] = PairedWatch(id="w", name="Watch", device_id="d", model="m", token_hash="h")
    ctx.watch_mgr._save()
    ctx.profile_mgr._save()

    def everything(of: AppContext) -> tuple:
        return [*of.profile_mgr._profiles], [*of.model_mgr._models], [*of.voice_mgr._voices], [*of.mcp_mgr._servers], [*of.watch_mgr._watches], of.config_mgr.settings.model_dump()

    AppContext()
    assert len(ctx.voice_mgr._voices) == 3 and "mine" in ctx.model_mgr._models and ctx.mcp_mgr._servers
    before, had, started = contents(folder), everything(AppContext()), []
    for _ended in each_question(failing, name, lambda: started.append(AppContext())):
        assert contents(folder) == before
    assert all(everything(one) == had for one in started)


def test_it_does_not_start_without_the_access_key_in_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: Failing) -> None:
    monkeypatch.delenv("WATCHBOT_TEST_ONLY", raising=False)
    env = tmp_path / ".env"
    assert config.load_gateway_dotenv(env) is False
    env.mkdir()  # as Docker does
    assert config.load_gateway_dotenv(env) is False
    env.rmdir()
    env.write_text("WATCHBOT_TEST_ONLY=1\n", encoding="utf-8")
    for ended in each_question(failing, ".env", lambda: config.load_gateway_dotenv(env)):
        assert ended or os.environ.pop("WATCHBOT_TEST_ONLY") == "1"
    assert os.environ.pop("WATCHBOT_TEST_ONLY") == "1"

    def refuse(*_a, **_kw) -> None:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(config, "open", refuse, raising=False)
    with pytest.raises(OSError):
        config.load_gateway_dotenv(env)


def test_watches_that_cannot_be_read_are_not_damaged(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    client, ctx = world
    ctx.watch_mgr._watches["w"] = PairedWatch(id="w", name="Watch", device_id="d", model="m", token_hash="h")
    ctx.watch_mgr._save()
    file = ctx.watch_mgr.file_path
    before = file.read_bytes()
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)
    with monkeypatch.context() as m:
        unreadable(m, file.name)
        with pytest.raises(OSError):
            AppContext()
    assert file.read_bytes() == before and not list(file.parent.glob("*.corrupt-*")) and [*AppContext().watch_mgr._watches] == ["w"]


def test_a_drawing_that_was_changed_is_not_taken_for_a_missing_one(world, failing: Failing) -> None:  # noqa: F811
    client, ctx = world
    rig = ctx.rig_mgr.folder / "moon" / "rig.json"
    assert not ctx.rig_mgr.has_rig("moon")
    rig.parent.mkdir(parents=True)
    rig.write_text("{}", encoding="utf-8")
    failing("rig.json")
    with pytest.raises(OSError):
        ctx.rig_mgr.has_rig("moon")
    assert ctx.rig_mgr.has_rig("moon")


# ---- files from earlier versions ----


def test_what_was_kept_from_an_earlier_version_is_not_written_over(tmp_path: Path, failing: Failing) -> None:
    file, kept = tmp_path / "x.json", tmp_path / "x.json.pre-c20.bak"
    file.write_text('{"schema_version": 1}', encoding="utf-8")
    kept.write_text("the first one", encoding="utf-8")
    failing(kept.name)
    with pytest.raises(OSError):
        c20_migration._backup_before_write(file)
    assert kept.read_text(encoding="utf-8") == "the first one"
    failing(file.name)
    with pytest.raises(OSError):  # not "nothing to do": it would be loaded as a new one then
        c20_migration._read_unmigrated_dict(file)


def test_the_voices_from_before_are_kept_once(world, failing: Failing) -> None:  # noqa: F811
    client, ctx = world
    folder = ctx.rig_mgr._dir.parent
    old = {"voice_profiles": {"v": {"name": "聲音", "tts_mode": "voice_design", "voice_instruct": "溫柔"}}}
    kept = folder / "voice_profiles.v1.json"
    kept.write_text("the first one", encoding="utf-8")

    def start() -> None:
        (folder / "voice_profiles.json").write_text(json.dumps(old), encoding="utf-8")
        AppContext()

    assert all(each_question(failing, kept.name, start)) and kept.read_text(encoding="utf-8") == "the first one"


@pytest.mark.parametrize("name", ["history_gemini.json", "summary_gemini.json", "gemini_ref.wav", "face.png", "history_hajimi.json", "rig.json"])
def test_an_older_name_does_not_replace_what_there_is(tmp_path: Path, failing: Failing, name: str) -> None:
    def files(of: str) -> dict[str, bytes]:
        return {
            f"history_{of}.json": json.dumps([{"role": "user", "text": of}]).encode(),
            f"summary_{of}.json": json.dumps({"summary": of}).encode(),
            f"voices/{of}_ref.wav": of.encode(),
            f"rigs/{of}/rig.json": json.dumps({"avatar_id": of}).encode(),
            f"rigs/{of}/face.png": of.encode(),
        }

    place = iter(range(100))

    def move() -> None:
        here.append(tmp_path / f"data{next(place)}")
        for path, content in (files("gemini") | files("hajimi")).items():
            (here[-1] / path).parent.mkdir(parents=True, exist_ok=True)
            (here[-1] / path).write_bytes(content)
        hajimi_migration.migrate_hajimi_to_gemini(here[-1])

    here: list[Path] = []
    for _ended in each_question(failing, name, move):
        assert {path: (here[-1] / path).read_bytes() for path in files("gemini")} == files("gemini")
        assert not list(here[-1].glob("*.corrupt-*"))
        assert set(files("hajimi").values()) <= {p.read_bytes() for p in here[-1].rglob("*") if os.path.isfile(p)}  # a copy, before it goes


def test_a_drawing_with_an_older_name_is_not_taken_for_damaged(tmp_path: Path, failing: Failing) -> None:
    place = iter(range(100))

    def move() -> None:
        here.append(tmp_path / f"data{next(place)}" / "rigs")
        (here[-1] / "hajimi").mkdir(parents=True)
        (here[-1] / "hajimi" / "rig.json").write_text('{"avatar_id": "hajimi"}', encoding="utf-8")
        (here[-1] / "hajimi" / "face.png").write_bytes(b"face")
        hajimi_migration.migrate_hajimi_to_gemini(here[-1].parent)

    here: list[Path] = []
    for ended in each_question(failing, "rig.json", move):
        assert not list(here[-1].glob("*.corrupt-*")) and (ended or (here[-1] / "gemini" / "face.png").read_bytes() == b"face")


# ---- a change that fails ----


@pytest.mark.parametrize("note", [".gone", ".going"])
def test_a_backup_that_does_not_stay_is_not_taken_for_one(tmp_path: Path, failing: Failing, note: str) -> None:
    file, old = tmp_path / "x.json", tmp_path / "x.json.corrupt-20270101-000000-abcd"
    for path in (file, old):
        path.write_bytes(b"damaged")
    old.with_name(old.name + note).touch()
    failing(old.name + note)
    kept = storage.backup_corrupt_file(file, ValueError("damaged"))
    assert kept not in (None, old) and kept.read_bytes() == b"damaged"


def test_an_id_is_not_taken_only_because_the_disk_does_not_answer(world, monkeypatch: pytest.MonkeyPatch, failing: Failing) -> None:  # noqa: F811
    """Every other id would get the same answer, and the search for a free one would never end."""
    client, ctx = world
    failing("history_moon.json", ALWAYS)
    with pytest.raises(OSError):
        ctx.hub.left_behind("moon")
    failing("history_moon.json", 0)
    assert not ctx.hub.left_behind("moon")
    (ctx.rig_mgr.folder.parent / "history_moon.json").write_text("[]", encoding="utf-8")
    with monkeypatch.context() as m:
        unreadable(m, "history_moon.json")  # in use by another program: that one is taken
        ctx.hub._histories.clear()
        assert ctx.hub.left_behind("moon")


@pytest.mark.parametrize("name", ["spoken_moon.json", ".history_moon.json.1.abcd.tmp.gone"])
def test_an_id_is_free_only_when_that_is_certain(world, failing: Failing, name: str) -> None:  # noqa: F811
    client, ctx = world
    folder = ctx.rig_mgr._dir.parent
    (folder / name).write_text("{}", encoding="utf-8")
    (folder / ".history_moon.json.1.abcd.tmp").write_text("[]", encoding="utf-8")
    sure = ctx.hub.left_behind("moon")
    failing(name)
    with pytest.raises(OSError):
        ctx.hub.left_behind("moon")
    assert ctx.hub.left_behind("moon") is sure


def test_what_should_be_put_back_is_not_deleted(tmp_path: Path, failing: Failing) -> None:
    file = tmp_path / "here" / "x.json"
    file.parent.mkdir()
    file.write_text("[1]", encoding="utf-8")

    class Manager:
        def _file(self) -> Path:
            return file

        def as_it_is(self) -> Callable[[], None]:
            return lambda: None

    for change in (lambda: all_or_nothing(Manager()), lambda: set_aside(file)):
        failing("x.json")
        with pytest.raises(OSError), change():
            raise OSError(errno.EIO, "Input/output error")
        assert file.read_text(encoding="utf-8") == "[1]" and os.listdir(file.parent) == ["x.json"]


def test_muse_keeps_the_account_when_another_one_cannot_be_saved(world, monkeypatch: pytest.MonkeyPatch, failing: Failing) -> None:  # noqa: F811
    client, ctx = world
    muse = ctx.muse_client
    muse.import_bundle(bundle=bundle("A"))
    before = {path.name: path.read_bytes() for path in muse._files if os.path.exists(path)}

    def full(*_a, **_kw) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(muse, "_save_identity", full)
    failing("pairing.json")
    with pytest.raises(OSError):
        muse.import_bundle(bundle=bundle("B"))
    assert "pairing.json" in before and {path.name: path.read_bytes() for path in muse._files if os.path.exists(path)} == before


def test_a_voice_sample_is_not_replaced_before_the_new_one_is_saved(world, failing: Failing) -> None:  # noqa: F811
    client, ctx = world
    voices = ctx.voice_mgr
    vid = next(iter(voices._voices))
    first = voices.save_ref_audio(vid, "a.wav", b"the first one").languages["zh"].ref_audio_file
    clip = ctx.rig_mgr._dir.parent / "voices" / first
    failing(first)
    with pytest.raises(OSError):
        voices.save_ref_audio(vid, "b.wav", b"the second one")
    assert clip.read_bytes() == b"the first one"


# ---- what GPT and Gemini found in the review ----


def test_a_damaged_conversation_is_kept_although_another_backup_cannot_be_looked_at(world, failing: Failing) -> None:  # noqa: F811
    client, ctx = world
    folder = talked(ctx)
    (folder / "history_qianwen.json").write_bytes(b"what nobody can read")
    other = folder / "history_qianwen.json.corrupt-20270101-000000-abcd"
    for about in (".gone", ".going"):
        other.write_bytes(b"something else")
        failing(other.name + about)
        kept = storage.backup_corrupt_file(folder / "history_qianwen.json", ValueError("damaged"))
        assert kept not in (None, other) and kept.read_bytes() == b"what nobody can read"
        kept.unlink()


def test_what_could_not_be_removed_is_noted_although_the_disk_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: Failing) -> None:
    """Without the note it is back with the next start."""
    folder = tmp_path / "here"
    folder.mkdir()
    spare = folder / ".summary_moon.json.1.abcd.tmp"
    gone, going = storage.note_that_it_is_gone(spare), storage.note_that_it_goes(spare)
    monkeypatch.setattr(storage, "_remove", lambda path: path != spare and not path.unlink(missing_ok=True))
    for noted in (False, True):
        spare.write_text("{}", encoding="utf-8")
        gone.unlink(missing_ok=True)
        if noted:
            going.touch()
        failing(going.name)
        storage.remove_for_good(spare)
        failing(going.name, 0)
        assert sorted(os.listdir(folder)) == [spare.name, gone.name]


def test_a_new_character_does_not_get_the_summary_of_another_one(world, failing: Failing) -> None:  # noqa: F811
    client, ctx = world
    (ctx.rig_mgr.folder.parent / "summary_moon.json").write_text('{"summary": "聊過秘密"}', encoding="utf-8")
    taken: list[bool] = []
    for _ended in each_question(failing, "summary_moon.json", lambda: taken.append(ctx.hub.left_behind("moon"))):
        ctx.hub._summaries.clear()
    assert all(taken)
    assert ctx.hub.left_behind("moon")


def test_the_only_copy_stays_when_the_network_drive_is_gone_for_a_moment(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    client, ctx = world
    folder = talked(ctx)
    put_aside(folder)
    (copy,) = folder.glob(".history_qianwen.json.*.tmp")
    real = Path.read_bytes

    def read(path: Path) -> bytes:
        if path.name == copy.name:
            raise FileNotFoundError(errno.ENOENT, "No such file or directory")  # what Windows makes of it for `open`
        return real(path)

    with monkeypatch.context() as m:
        m.setattr(Path, "read_bytes", read)
        AppContext()
    assert copy.exists() and texts(AppContext().hub)[0] == "我的秘密"


def test_what_was_just_saved_goes_with_the_damaged_database(tmp_path: Path, failing: Failing) -> None:
    for name in ("memory.db", "memory.db-wal"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    failing("memory.db-wal", ALWAYS)
    kept = storage.quarantine_corrupt_sqlite(tmp_path / "memory.db", ValueError("damaged"))
    assert Path(f"{kept}-wal").read_text(encoding="utf-8") == "memory.db-wal" and not os.path.lexists(tmp_path / "memory.db-wal")


def test_it_reads_again_after_a_moment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: Failing) -> None:
    file = tmp_path / "x.json"
    file.write_text("{}", encoding="utf-8")
    failing("x.json", 4)
    assert storage.read_patiently(file) == b"{}"
    failing("x.json", 5)
    with pytest.raises(OSError):
        storage.read_patiently(file)


def test_watches_in_use_for_a_moment_are_read_after_it(world, failing: Failing) -> None:  # noqa: F811
    client, ctx = world
    ctx.watch_mgr._watches["w"] = PairedWatch(id="w", name="Watch", device_id="d", model="m", token_hash="h")
    ctx.watch_mgr._save()
    failing("watches.json", 4)
    assert [*AppContext().watch_mgr._watches] == ["w"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Windows has no such files")
def test_env_that_is_a_pipe_does_not_stop_the_start(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / ".env")
    assert config.load_gateway_dotenv(tmp_path / ".env") is False


def test_a_new_character_does_not_get_the_drawing_of_another_one(world, failing: Failing) -> None:  # noqa: F811
    client, ctx = world
    rig = ctx.rig_mgr.folder / "moon" / "rig.json"
    assert not ctx.has_leftovers("moon")
    rig.parent.mkdir(parents=True)
    rig.write_text("{}", encoding="utf-8")
    failing("rig.json")
    with pytest.raises(OSError):
        ctx.has_leftovers("moon")
    assert ctx.has_leftovers("moon")


def test_what_was_saved_last_is_rescued_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: Failing) -> None:
    file = tmp_path / "memory.db"
    con = sqlite3.connect(file, isolation_level=None)
    for what in ("PRAGMA journal_mode=WAL", "CREATE TABLE memories (text)", "INSERT INTO memories VALUES ('first')", "PRAGMA wal_checkpoint", "INSERT INTO memories VALUES ('last')"):
        con.execute(what).fetchall()
    failing("memory.db-wal", ALWAYS)
    assert [row["text"] for row in storage.read_surviving_rows(file, "memories")] == ["first", "last"]
    real = shutil.copyfile
    monkeypatch.setattr(shutil, "copyfile", lambda a, b: fail() if str(a).endswith("-wal") else real(a, b))

    def fail() -> None:
        raise OSError(errno.EIO, "Input/output error")

    assert [row["text"] for row in storage.read_surviving_rows(file, "memories")] == ["first"]  # better than nothing
    con.close()


def test_the_console_opens_although_a_drawing_cannot_be_looked_at(world, failing: Failing) -> None:  # noqa: F811
    client, ctx = world
    failing("rig.json", ALWAYS)
    with client.websocket_connect("/ws/monitor") as page:
        assert page.receive_json()["type"] == "welcome"
    assert client.get("/api/drawings").json()["state"] != "ready"


def test_the_page_hears_that_the_download_is_over(world, failing: Failing) -> None:  # noqa: F811
    client, ctx = world
    with client.websocket_connect("/ws/monitor") as page:
        failing("rig.json", ALWAYS)
        client.portal.call(ctx.tell_drawings, ["moon"])
        while page.receive_json()["type"] != "drawings":
            pass


def test_a_drawing_is_put_back_and_not_said_to_be_gone(world, monkeypatch: pytest.MonkeyPatch, failing: Failing) -> None:  # noqa: F811
    client, ctx = world
    rigs = ctx.rig_mgr
    rigs._save_rig("moon", {"name": "Moon"})
    real = os.rename

    def rename(a, b) -> None:
        if ".staging_" in str(a):
            for copy in rigs.folder.glob(".backup_*"):
                failing(copy.name, ALWAYS)
            failing("moon", ALWAYS)
            raise OSError(errno.EIO, "Input/output error")
        real(a, b)

    monkeypatch.setattr(os, "rename", rename)
    with pytest.raises(OSError):
        rigs._commit_staging_dir("moon", rigs._create_staging_dir("moon"), {"name": "Moon"})
    assert json.loads((rigs.folder / "moon" / "rig.json").read_text(encoding="utf-8"))["name"] == "Moon"
    with pytest.raises(OSError):
        rigs.delete_rig("moon")
    failing("moon", 0)
    assert rigs.delete_rig("moon") and not rigs.delete_rig("moon")


def test_muse_stays_connected_when_it_could_not_be_forgotten(world, monkeypatch: pytest.MonkeyPatch, failing: Failing) -> None:  # noqa: F811
    client, ctx = world
    muse = ctx.muse_client
    muse.import_bundle(bundle=bundle("A"))
    state, real = muse._state, Path.unlink

    def unlink(path: Path, *a, **kw) -> None:
        if path == muse.pairing_path:
            raise PermissionError(errno.EACCES, "in use")
        real(path, *a, **kw)

    monkeypatch.setattr(Path, "unlink", unlink)
    failing("pairing.json", ALWAYS)
    with pytest.raises(OSError):
        muse.clear_pairing()
    assert muse._state == state != "unpaired"


def test_nobody_goes_on_listening_when_the_character_could_not_be_changed(world, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    client, ctx = world
    other = next(p.id for p in ctx.profile_mgr.all() if p.id != ctx.profile_mgr.active_id)
    told: list[str] = []

    async def stopped(**_kw) -> bool:
        return True

    async def idle() -> None:
        told.append("idle")

    def full() -> None:
        raise storage.NotSavedError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(ctx, "stop_turns", stopped)
    monkeypatch.setattr(ctx, "broadcast_idle", idle)
    monkeypatch.setattr(ctx.profile_mgr, "_save", full)
    assert client.post(f"/api/profiles/{other}/activate").status_code == 503 and told == ["idle"]
