"""A computer put back from a copy (tests/prepared_computer.py) stands for one freshly prepared."""

from __future__ import annotations

import base64
from collections import Counter
from contextlib import suppress
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from claudlobby.git_update import read_update
from tests import prepared_computer
from tests.prepared_computer import (check_copies, checkouts, freshly_prepared, listed, live,  # noqa: F401
                                     named_folders, numbered_truly, records, saved_copies_unchanged)
from tests.test_add_team_or_bot import _in_use
from tests.test_update_changed_file import KINDS, _sessions, _stopped  # noqa: F401
from tests.test_update_refused import _cut_off

STATES = {"in use": lambda monkeypatch: _in_use(None, monkeypatch),
          "cut off": lambda monkeypatch: _cut_off(monkeypatch)[0],
          **{f"stopped {kind}": lambda monkeypatch, kind=kind: _stopped(None, monkeypatch, kind)[0] for kind in KINDS}}

#: What differs between any two computers: a time, and an id, a digest or a random name.
VARIES = [(re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)?"), "<time>"),
          (re.compile(r"\b[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"), "<id>"),
          (re.compile(r"(?<![0-9a-f])[0-9a-f]{7,}(?![0-9a-f])"), "<id>"),
          (re.compile(r"\b\d{9,}(\.\d+)?\b"), "<number>")]


def _plain(text):
    for varies, word in VARIES:
        text = varies.sub(word, text)
    return text


def _leaves(value, at=""):
    """Each value of a record with its place, in no order: a list sorted by id comes in another order each time."""
    if isinstance(value, dict):
        return [leaf for key, item in value.items() for leaf in _leaves(item, f"{at}.{_plain(str(key))}")]
    if isinstance(value, list):
        return [leaf for item in value for leaf in _leaves(item, at + "[]")]
    if at.endswith(".base64"):
        value = base64.b64decode(value).decode(errors="replace")
    if at.endswith((".runtime_waits[].seconds", ".monotonic")):
        value = "<seconds>"  # the first is rounded: 0.0 or, on a slow computer, more
    if at.endswith(".publication.rows[].identity[]"):
        value = "<folder number>"  # `numbered_truly` has checked it
    return [f"{at} = {_plain(str(value))}"]


def _database(path):
    connection = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    try:
        return list(connection.iterdump())
    finally:
        connection.close()


def _said(path):
    """What a file says, as lines that two freshly prepared computers have in common."""
    content = path.read_bytes()
    if content.startswith(b"SQLite format 3\0"):
        return sorted(map(_plain, _database(path)))
    text = content.decode(errors="replace")
    try:
        return sorted(_leaves(json.loads(text)))
    except ValueError:
        return _plain(text).splitlines()


def _computer(case):
    """Everything about a computer that must not depend on how it came about, as {line: how often}."""
    folder, found = live(), []
    numbered_truly(folder, case)
    for path, (mode, _, links, _) in listed(folder).items():
        if ".git/objects" in path:
            continue  # named and packed by content; what they hold is what Git answers below
        file, place = folder / path, _plain(path)
        found.append(f"{place}: {mode}, {links} links, {os.readlink(file) if file.is_symlink() else 'no link'}")
        if file.is_file() and not file.is_symlink() and ".git/" not in path:  # Git's own files: its answers below
            found += [f"{place}: {line}" for line in _said(file)]
    for checkout in checkouts(folder):
        for ask in (["status", "--porcelain=v1", "--untracked-files=all"], ["diff-files", "--name-only"],
                    ["ls-files", "--stage"], ["log", "--format=%s"], ["worktree", "list", "--porcelain"]):
            answer = subprocess.run(["git", "--no-optional-locks", "-C", checkout, *ask], check=True,
                                    capture_output=True, text=True).stdout
            found += [_plain(f"{checkout}, git {ask[0]}: {line}") for line in answer.splitlines()]
    for owner in (case, case.native):
        found += [f"in memory{line}" for name, value in vars(owner).items()
                  if isinstance(value, (str, int, list, dict, type(None)))
                  for line in _leaves([repr(call) for call in value] if name == "calls" else value, f".{name}")]
    found += [f"{name}={os.environ.get(name)}" for name in ("HOME", "CLAUDLOBBY_HOST_SYSTEM_YAML", "PLANE_EMIT_DISABLED")]
    return Counter(found)


def _file_numbers(value, name=""):
    """The names in a record that say they are a file's number and hold a number, not a digest."""
    if isinstance(value, dict):
        return [found for key, item in value.items() for found in _file_numbers(item, key)]
    if isinstance(value, list):
        return [found for item in value for found in _file_numbers(item, name)]
    return [name] if type(value) is int and name in ("inode", "ino", "identity") else []


def _held(folder):
    """What records hold of a file that a copy changes: its inode, or the time of its last change of any kind.
    `named_folders` are left out, because `put_back` writes those anew. A small inode may well be something else, so
    in JSON a number whose name says what it is counts too, whatever its size."""
    marks = {}
    for path in [folder, *folder.rglob("*")]:
        info, name = path.lstat(), str(path.relative_to(folder))
        marks[str(info.st_ctime_ns)] = f"the change time of {name}"
        if info.st_ino >= 100_000:
            marks[str(info.st_ino)] = f"the inode of {name}"
    held = []
    for path in folder.rglob("*"):
        if path.is_symlink() or not path.is_file() or ".git" in path.parts:
            continue
        content = path.read_bytes()
        text = "\n".join(_database(path)) if content.startswith(b"SQLite format 3\0") else content.decode(errors="replace")
        if path in records(folder):
            record = json.loads(text)
            for row in named_folders(record):
                del row["identity"]
            text = json.dumps(record)
        with suppress(ValueError):
            held += [f"{path.relative_to(folder)} holds a file number: {name}" for name in _file_numbers(json.loads(text))]
        held += [f"{path.relative_to(folder)} holds {marks[number]}"
                 for number in sorted(set(re.findall(r"(?<![\w.])\d{5,}(?![\w.])", text))) if number in marks]
    return held


@pytest.mark.parametrize("name", STATES)
def test_a_computer_put_back_equals_one_freshly_prepared(monkeypatch, name):
    # The copy may be from an earlier test that ran under the usual 022. The shared setup puts this one back.
    os.umask(0o077)
    with freshly_prepared(), monkeypatch.context() as patch:
        fresh, held = _computer(STATES[name](patch)), _held(live())
        # Where this fails, a record holds what a copy changes: `put_back` has to write it anew, or not copy the state.
        assert held == []
        # The state is one that a copy can get wrong.
        assert [row for path in records(live()) for row in named_folders(json.loads(path.read_bytes()))]
    back = _computer(STATES[name](monkeypatch))
    only = [f"only {what}: {line}" for what, some in (("freshly prepared", fresh - back), ("put back", back - fresh))
            for line in sorted(some)]
    if only:
        pytest.fail(f"{len(only)} lines differ:\n" + "\n".join(line[:400] for line in only[:40]), pytrace=False)


def test_each_test_gets_a_computer_of_its_own(monkeypatch):
    """Whatever one test does to its computer, the next starts from the same one."""
    with monkeypatch.context() as patch:
        case = _in_use(None, patch)
        first, request_id = _computer(case), read_update(case.installation)["request_id"]
        case.native.states.clear()
        case.dispatches.append("another")
        (case.root / "state/update.json").unlink()
        (case.installation.source / "templates/candidate.txt").write_text("changed\n")
        (live() / "left behind").touch()
        # A test that fails half way leaves what it had shut.
        (case.root / "local/web-app/fleet.yaml").chmod(0)
        (case.root / "local/web-app/runtime").chmod(0)
        case.root.chmod(0)
    again = _in_use(None, monkeypatch)
    assert _computer(again) == first and read_update(again.installation)["request_id"] == request_id


def test_a_file_written_in_place_leaves_the_copy_alone(monkeypatch):
    _in_use(None, monkeypatch)
    copy = prepared_computer._copy("in use")
    numbers = {path.lstat().st_ino for path in copy.rglob("*") if path.is_file()}
    assert numbers and not numbers & {path.lstat().st_ino for path in live().rglob("*") if path.is_file()}


def test_git_reads_no_file_of_a_computer_put_back_again(monkeypatch):
    """Git takes a copied file for changed until its index is refreshed, and then reads it at every look."""
    _in_use(None, monkeypatch)
    source, = checkouts(live())

    def taken_for_changed():
        return subprocess.run(["git", "-C", source, "diff-files", "--name-only"], check=True, capture_output=True,
                              text=True).stdout.splitlines()
    assert taken_for_changed() == []
    for path in source.rglob("*.py"):
        shutil.copy2(path, path.with_suffix(".copy"))
        os.replace(path.with_suffix(".copy"), path)
    assert taken_for_changed() != []  # a copy without the refresh, to show that this looks at the right thing


def test_a_changed_copy_fails_the_run(monkeypatch):
    """By the check that `saved_copies_unchanged` ends with."""
    _in_use(None, monkeypatch)
    record = prepared_computer._copy("in use") / "persistent-data/state/update.json"
    content, times = record.read_bytes(), record.stat()
    check_copies()
    try:
        record.write_bytes(content.replace(b"web-app", b"web-apq", 1))
        os.utime(record, ns=(times.st_atime_ns, times.st_mtime_ns))
        with pytest.raises(pytest.fail.Exception, match="the saved copy 'in use' differs in 1 places:\n.*update.json: "):
            check_copies()
    finally:
        record.write_bytes(content)
        os.utime(record, ns=(times.st_atime_ns, times.st_mtime_ns))
    check_copies()


def test_a_wrong_folder_number_is_seen_and_not_mended(monkeypatch):
    case = _in_use(None, monkeypatch)
    path, = records(live())
    record = json.loads(path.read_bytes())
    named_folders(record)[0]["identity"][1] += 1
    path.write_text(json.dumps(record))
    with pytest.raises(AssertionError, match="the record names another folder than "):
        prepared_computer.numbered_truly(live(), case)


def test_a_failed_tests_computer_is_kept(monkeypatch):
    _in_use(None, monkeypatch)
    (live() / "what it did").touch()
    session = SimpleNamespace(testsfailed=prepared_computer._Copies.failed + 1)
    monkeypatch.setattr(prepared_computer._Copies, "session", session)
    monkeypatch.setattr(prepared_computer, "_FAILED_KEPT", 1000)
    _in_use(None, monkeypatch)
    kept = live().with_name(f"failed-{session.testsfailed}")
    try:
        assert (kept / "what it did").exists() and not (live() / "what it did").exists()
        assert "test_a_failed_tests_computer_is_kept" in (kept / "last put back for").read_text()
    finally:
        shutil.rmtree(kept)
        prepared_computer._Copies.failed -= 1


@pytest.mark.parametrize("place", ["beside the one put back", "under a name of its own", "a change time"])
def test_another_number_of_a_file_in_a_record_is_found(monkeypatch, place):
    """In the records only `publication.rows[].identity` is left out. An inode below 100,000 is found by the name it
    stands under, and not under another name."""
    case = _in_use(None, monkeypatch)
    path, = records(live())
    record, info = json.loads(path.read_bytes()), (case.root / "local").lstat()
    assert _held(live()) == []
    if place == "beside the one put back":
        record["publication"]["identity"] = [info.st_dev, info.st_ino]
    elif place == "under a name of its own":
        record["lock"] = {"inode": info.st_ino}
    else:
        record["seen"] = info.st_ctime_ns
    path.write_text(json.dumps(record))
    held = _held(live())
    assert held and all(found.startswith("persistent-data/state/update.json holds ") for found in held)


def test_the_search_for_file_numbers_tells_them_from_digests():
    record = {"quiet": {"unit": {"identity": "a524301b"}}, "rows": [{"identity": [16777232, 57]}], "lock": {"inode": 9}}
    assert _file_numbers(record) == ["identity", "identity", "inode"]


@pytest.mark.parametrize("how", ["works in it", "has a file open", "was started with it", "this process",
                                 # A Mac does not tell another process's environment.
                                 *(["knows it from its environment"] if sys.platform == "linux" else [])])
def test_nothing_is_put_back_while_the_folder_is_in_use(monkeypatch, how):
    monkeypatch.setattr(prepared_computer, "_SETTLE_S", 0)
    _in_use(None, monkeypatch)
    wait = "import sys; print('up', flush=True); sys.stdin.read()"
    if how == "this process":
        with open(live() / "still open", "w"), pytest.raises(pytest.fail.Exception, match="still open"):
            _in_use(None, monkeypatch)
        return
    known = {name: value for name, value in os.environ.items() if str(live()) not in value}
    if how == "knows it from its environment":
        known["HOME"] = str(live() / "home")
    with open(live() / "held", "w") as held:
        words = [sys.executable, "-c", wait, *([str(live())] if how == "was started with it" else [])]
        child = subprocess.Popen(words, stdin=subprocess.PIPE, cwd=live() if how == "works in it" else "/", env=known,
                                 stdout=subprocess.PIPE, stderr=held if how == "has a file open" else None)
    try:
        child.stdout.readline()
        with pytest.raises(pytest.fail.Exception, match=f"something still uses .*(?s:.*)process {child.pid}"):
            _in_use(None, monkeypatch)
    finally:
        child.communicate(b"")
    _in_use(None, monkeypatch)  # and once it has ended, the computer is there again
