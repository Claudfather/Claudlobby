"""A computer prepared once per test process, and put back from a copy for each test that starts from it.

Starting a computer and its first team takes about ten seconds, and many tests only begin there. The first
test to ask for a state prepares it (`put_back`'s `build`); it is then copied aside, and every test, that first
one included, gets it from the copy.

- **One folder.** Records, units and the launcher hold absolute paths, so a state is prepared and put back at the
  same path, `live()`. Before it is emptied for the next test, nothing may still use it (`_in_the_way`; on a Mac
  that misses a process which knows the folder only from its environment). A failed test's computer is kept.
- **Files.** The whole folder is removed and copied again, file by file and never by a hard link, since tests write
  files in place. Every put-back computer has the names, kinds, modes, times and bytes the copy was taken with; the
  copy itself is checked again at the end of the process (`saved_copies_unchanged`).
- **Git.** A copied file has another inode, so Git's index would take each for changed and read it again. The
  index is refreshed, and keeps its own time, on which Git and the updater both rely.
- **Permissions.** A state is always prepared and put back under umask 022, whatever this process has at that moment.
- **Folder numbers.** A finished update's record keeps the inode of each folder it made, and a copy gets another,
  so `named_folders`, true when the copy is taken, are written into the record anew. The test below looks for any other number of this kind.
- **Memory.** `Case.again` gives each test its own unit table and lists, and sets the stand-ins with that test's
  own monkeypatch.

tests/test_prepared_computer.py compares a computer put back with one freshly prepared, for every state.
"""

from __future__ import annotations

from contextlib import contextmanager, suppress
import gc
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

import pytest

from claudlobby import composer


class _Copies:
    """This process's saved computers."""

    folder = None  # set while a session's `saved_copies_unchanged` stands
    kept: dict = {}  # name: (case, listing)
    prepare = False  # while `freshly_prepared` stands
    session = None  # the running pytest session
    failed = 0  # how many tests had failed when a computer was last put back
    user = None  # the test that it was put back for


#: How long something that is just ending may still use the folder, and how many failed tests' computers are kept.
_SETTLE_S, _FAILED_KEPT = 5, 3


@pytest.fixture(scope="session", autouse=True)
def saved_copies_unchanged(tmp_path_factory, request):
    """Import this into each test file that puts a computer back. It fails the run if a test changed a copy.

    Every importing file has its own fixture of this name; the first makes the folder, and the last to end checks.
    """
    if _Copies.folder is not None:
        yield
        return
    _Copies.folder, _Copies.kept, _Copies.session = tmp_path_factory.mktemp("prepared"), {}, request.session
    yield
    try:
        check_copies()
    finally:
        _Copies.folder, _Copies.kept, _Copies.session = None, {}, None


def check_copies():
    for name, (_, listing) in _Copies.kept.items():
        same(listing, listed(_copy(name)), f"the saved copy {name!r}")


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


def folder_number(row) -> list[int]:
    made = os.lstat(row["target"])
    return [made.st_dev, made.st_ino]


def numbered_truly(folder, case):
    """Every named folder's number is that folder's own. A wrong one must be seen here: `put_back` would mend it."""
    for record in [*(json.loads(path.read_bytes()) for path in records(folder)), *_remembered(case)]:
        for row in named_folders(record):
            assert row["identity"] == folder_number(row), f"the record names another folder than {row['target']}"


def _remembered(case) -> list[dict]:
    """The records that a test's preparation read and keeps on its Case."""
    return [record for record in getattr(case, "stopped", []) if isinstance(record, dict)]


def _name_folders_anew(folder, case):
    for path in records(folder):
        content, times = path.read_bytes(), path.stat()
        record = json.loads(content)
        assert _written(record) == content, f"{path.name} is no longer written as this helper writes it"
        for row in named_folders(record):
            row["identity"] = folder_number(row)
        path.write_bytes(_written(record))
        os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
    for record in _remembered(case):
        for row in named_folders(record):
            row["identity"] = folder_number(row)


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
            used = []
            # Each on its own: a process may end, or close a file, between two looks. Listing this process's own
            # files always names one that is closed again.
            with suppress(OSError):
                if process.stat().st_uid != os.getuid():
                    continue
                used = [process / "cwd", *(process / "fd").iterdir()]
            for link in used:
                with suppress(OSError):
                    if where in (path := os.readlink(link)):
                        found.append(f"process {process.name}: {path}")
            for words in ("cmdline", "environ"):
                with suppress(OSError):
                    text = (process / words).read_bytes().replace(b"\0", b" ").decode(errors="replace")
                    if where in text:
                        found.append(f"process {process.name}: its {words} names it")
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


def _at_rest(folder):
    """Fail unless nothing uses `folder` any more. What is just ending gets a moment."""
    if not (left := _in_the_way(folder)):
        return
    gc.collect()  # a connection that nothing refers to any more is closed by this
    until = time.monotonic() + _SETTLE_S
    while left := _in_the_way(folder):
        if time.monotonic() >= until:
            pytest.fail(f"something still uses {folder}, last put back for {_Copies.user}:\n" + "\n".join(left),
                        pytrace=False)
        time.sleep(0.1)


def _removed(folder):
    """Remove a folder in which a test that failed half way may have left folders that nobody may open."""
    folder.chmod(0o700)
    for parent, folders, _ in os.walk(folder):
        for name in folders:
            if not (path := Path(parent, name)).is_symlink():
                path.chmod(0o700)  # before the walk goes into it
    shutil.rmtree(folder)


def _emptied():
    """The live folder, gone, after proof that nothing of the test before can still write there."""
    folder = live()
    _at_rest(folder)
    if folder.exists():
        kept, others = _Copies.folder / f"failed-{_Copies.session.testsfailed}", _Copies.folder.glob("failed-*")
        if _Copies.failed < _Copies.session.testsfailed and len(list(others)) < _FAILED_KEPT:
            os.rename(folder, kept)  # to be read; the paths inside still name `folder`
            (kept / "last put back for").write_text(f"{_Copies.user}\n")
        else:
            _removed(folder)
    _Copies.failed, _Copies.user = _Copies.session.testsfailed, os.environ.get("PYTEST_CURRENT_TEST")
    # What the renderer remembers by path belongs to the computer that was here.
    composer._host_boot_rung_bases.cache_clear()
    composer._brief_cli_probe.cache_clear()
    return folder


def _keep(name, case):
    """Take the copy of the computer just prepared, at rest and true to itself."""
    _at_rest(live())
    numbered_truly(live(), case)
    listing, part = listed(live()), _copy(name).with_name("part")
    shutil.rmtree(part, ignore_errors=True)  # of a copy that could not be finished
    shutil.copytree(live(), part, symlinks=True)
    same(listing, listed(part), f"the copy just taken of {name!r}")
    os.rename(part, _copy(name))
    _Copies.kept[name] = case, listing


@contextmanager
def _usual_umask():
    """A copy is kept for tests that run much later, so it must not depend on the umask of the test that made it.
    Git writes a refreshed index anew, so putting one back must not depend on it either."""
    before = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(before)


@_usual_umask()
def put_back(name, build, monkeypatch):
    """The computer `name`, as `build(folder, monkeypatch)` prepared it. `build` returns its Case, and may itself
    start from another state put back in the same folder."""
    from tests.test_update_addition import _home

    if _Copies.prepare:
        return build(_emptied(), monkeypatch)
    if name not in _Copies.kept:
        with pytest.MonkeyPatch.context() as patch:
            case = build(_emptied(), patch).again()
        _keep(name, case)
    case, listing = _Copies.kept[name]
    folder = _emptied()
    shutil.copytree(_copy(name), folder, symlinks=True)
    same(listing, listed(folder), f"the computer put back as {name!r}")
    case = case.again()
    _name_folders_anew(folder, case)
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
