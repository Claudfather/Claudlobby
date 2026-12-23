"""A computer prepared once per test process, and put back from a copy for each test that starts from it.

Starting a computer and its first team takes about ten seconds, and many tests only begin there. The first
test to ask for a state prepares it (`put_back`'s `build`); it is then copied aside, and every test, that first
one included, gets it from the copy.

- **One folder.** Records, units and the launcher hold absolute paths, so a state is prepared and put back at the
  same path, `live()`. Before it is emptied for the next test, nothing may still use it (`_in_the_way`).
- **Files.** Every put-back computer has the names, kinds, modes, times and bytes the copy was taken with; the
  copy itself is checked again at the end of the process (`saved_copies_unchanged`).
- **Git.** A copied file has another inode, so Git's index would take each for changed and read it again. The
  index is refreshed, and keeps its own time, on which Git and the updater both rely.
- **Folder numbers.** A finished update's record keeps the inode of each folder it made, and a copy gets another,
  so `named_folders` are written into the record anew. The test below looks for any other number of this kind.
- **Memory.** `Case.again` gives each test its own unit table and lists, and sets the stand-ins with that test's
  own monkeypatch.

tests/test_prepared_computer.py compares a computer put back with one freshly prepared, for every state.
"""

from __future__ import annotations

from contextlib import contextmanager
import gc
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest

from claudlobby import composer


class _Copies:
    """This process's saved computers."""

    folder = None  # set while a session's `saved_copies_unchanged` stands
    kept: dict = {}  # name: (case, listing)
    prepare = False  # while `freshly_prepared` stands


@pytest.fixture(scope="session", autouse=True)
def saved_copies_unchanged(tmp_path_factory):
    """Import this into each test file that puts a computer back. It fails the run if a test changed a copy.

    Every importing file has its own fixture of this name; the first makes the folder, and the last to end checks.
    """
    if _Copies.folder is not None:
        yield
        return
    _Copies.folder, _Copies.kept = tmp_path_factory.mktemp("prepared"), {}
    yield
    try:
        for name, (_, listing) in _Copies.kept.items():
            same(listing, listed(_copy(name)), f"the saved copy {name!r}")
    finally:
        _Copies.folder, _Copies.kept = None, {}


def live() -> Path:
    """The one folder in which every prepared computer of this process lives."""
    assert _Copies.folder is not None, "import saved_copies_unchanged from tests.prepared_computer into this test file"
    return _Copies.folder / "computer"


def _copy(name):
    return _Copies.folder / "copies" / name


def listed(folder) -> dict:
    """Every path below `folder` with its kind, mode, time, links and content."""
    found = {}
    for parent, folders, files in os.walk(folder):
        for name in [*folders, *files]:
            path = Path(parent, name)
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                content = os.readlink(path)
            elif stat.S_ISREG(info.st_mode):
                content = hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                assert stat.S_ISDIR(info.st_mode), f"{path} is neither a file, a folder nor a link; it cannot be copied"
                content = None
            found[str(path.relative_to(folder))] = (
                stat.filemode(info.st_mode), info.st_mtime_ns, 0 if content is None else info.st_nlink, content)
    return found


def same(expected, found, what):
    differ = [f"{path}: {expected.get(path, 'absent')} -> {found.get(path, 'absent')}"
              for path in sorted({*expected, *found}) if expected.get(path) != found.get(path)]
    if differ:
        pytest.fail(f"{what} differs in {len(differ)} places:\n" + "\n".join(differ[:20]), pytrace=False)


def checkouts(folder):
    """{checkout: its index} for every Git checkout below `folder`, a linked worktree's included."""
    found = {}
    for mark in sorted(folder.rglob(".git")):
        index = subprocess.run(["git", "-C", mark.parent, "rev-parse", "--path-format=absolute", "--git-path", "index"],
                               check=True, capture_output=True, text=True).stdout.strip()
        found[mark.parent] = Path(index)
    return found


def named_folders(record) -> list[dict]:
    """The rows of an update's record that name a folder it made by its device and inode, as `identity`."""
    return [row for row in (record.get("publication") or {}).get("rows", []) if "identity" in row]


def records(folder) -> list[Path]:
    """The standing update's record, and the one it replaced while that is kept."""
    return sorted(folder.glob("persistent-data/state/update.json")) + sorted(
        folder.glob("persistent-data/state/update-before-*.json"))


def _name_folders_anew(folder):
    for path in records(folder):
        content, times = path.read_bytes(), path.stat()
        record = json.loads(content)
        assert _written(record) == content, f"{path.name} is no longer written as this helper writes it"
        for row in named_folders(record):
            made = os.lstat(row["target"])
            row["identity"] = [made.st_dev, made.st_ino]
        path.write_bytes(_written(record))
        os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))


def _written(record) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode()


def _in_the_way(folder) -> list[str]:
    """What still uses `folder`: a process, this one included, that works in it, has a file of it open, or was
    started with it by name."""
    if not folder.exists():
        return []
    where, found = str(folder.resolve()), []
    if sys.platform == "linux":
        for process in Path("/proc").glob("[0-9]*"):
            try:
                if process.stat().st_uid != os.getuid():
                    continue
                used = [os.readlink(link) for link in (process / "cwd", *(process / "fd").iterdir())]
                command = (process / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue  # it ended meanwhile
            found += [f"process {process.name} ({command.strip()}): {path}" for path in {*used, command} if where in path]
        return found
    rows = subprocess.run(["/usr/sbin/lsof", "-nPw", "-u", str(os.getuid()), "-Fpn"], capture_output=True, text=True,
                          errors="replace").stdout.splitlines()
    assert rows, "lsof told nothing, so nobody knows who still uses the folder"
    process = None
    for row in rows:
        if row.startswith("p"):
            process = row[1:]
        elif row.startswith("n") and where in row:
            found.append(f"process {process}: {row[1:]}")
    commands = subprocess.run(["ps", "-xo", "pid=,command="], check=True, capture_output=True, text=True,
                              errors="replace").stdout.splitlines()
    return found + [f"process {row.strip()}" for row in commands if where in row]


def _emptied():
    """The live folder, gone, after proof that nothing of the test before can still write there."""
    folder = live()
    if _in_the_way(folder):
        gc.collect()  # a connection that nothing refers to any more is closed by this
        left = _in_the_way(folder)
        if left:
            pytest.fail(f"something still uses {folder}, so no computer can be put back there:\n" + "\n".join(left),
                        pytrace=False)
    if folder.exists():
        shutil.rmtree(folder)
    # What the renderer remembers by path belongs to the computer that was here.
    composer._host_boot_rung_bases.cache_clear()
    composer._brief_cli_probe.cache_clear()
    return folder


def put_back(name, build, monkeypatch):
    """The computer `name`, as `build(folder, monkeypatch)` prepared it. `build` returns its Case, and may itself
    start from another state put back in the same folder."""
    from tests.test_update_addition import _home

    if _Copies.prepare:
        return build(_emptied(), monkeypatch)
    if name not in _Copies.kept:
        with pytest.MonkeyPatch.context() as patch:
            case = build(_emptied(), patch).again()
        shutil.copytree(live(), _copy(name), symlinks=True)
        _Copies.kept[name] = case, listed(live())
    case, listing = _Copies.kept[name]
    folder = _emptied()
    shutil.copytree(_copy(name), folder, symlinks=True)
    same(listing, listed(folder), f"the computer put back as {name!r}")
    _name_folders_anew(folder)
    for checkout, index in checkouts(folder).items():
        times = index.stat()
        subprocess.run(["git", "-C", checkout, "update-index", "-q", "--refresh"], check=True, capture_output=True)
        os.utime(index, ns=(times.st_atime_ns, times.st_mtime_ns))
    _home(folder, monkeypatch)
    return case.again(monkeypatch)


@contextmanager
def freshly_prepared():
    """In here, `put_back` prepares the computer and every state under it, and nothing comes from a copy."""
    _Copies.prepare = True
    try:
        yield
    finally:
        _Copies.prepare = False
