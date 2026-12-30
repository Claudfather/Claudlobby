"""Two installs of one connector copy at once, the first held at an exact place.

`mcp_direct.install_copy` in a made-up root, with stand-ins for npm and uv that
lay out what the real ones would. While the first install stands at a place, the
second does all its work: a copy that can run must then still be there, whoever
made it and however the first one ends.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from claudlobby import mcp_direct
from tests.conftest import constructed_env, load_lib_module

DATE, OTHER_DATE = "2026-05-09", "2026-06-10"

#: runtime, spec, bare name, version, date: `install_copy`'s own arguments.
PINS = {
    "npm": ("npx", "good-mcp@1.0.0", "good-mcp", "1.0.0", ""),
    "npm-dated": ("npx", "@org/good-mcp@1.0.0", "@org/good-mcp", "1.0.0", DATE),
    "uv": ("uvx", "good==1.0", "good", "1.0", DATE),
}
CONCURRENT = ("present", "installed concurrently")
NO_NETWORK = "exited 1: made-up network failure"


class Copy:
    """One pin's copy, and the installs a test runs on it."""

    def __init__(self, pin: tuple, root: Path, monkeypatch):
        self.launch = load_lib_module("connector-launch")
        self.pin, self.root = pin, root
        self.runtime, self.spec, self.bare, self.version, self.as_of = pin
        self.final = self.launch.copy_dir(root, self.runtime, self.bare, self.version, self.as_of)
        self.run = threading.local()
        self.places: dict = {}
        self.lost: list = []
        self._look = self.launch.copy_state
        monkeypatch.setattr(self.launch, "copy_state", self._looked)
        monkeypatch.setattr(mcp_direct, "_run", self._installer)
        for module, name in ((mcp_direct.os, "rename"), (mcp_direct.shutil, "rmtree")):
            monkeypatch.setattr(module, name, self._watched(getattr(module, name)))

    def state(self, as_of: str | None = None) -> str | None:
        as_of = self.as_of if as_of is None else as_of
        return self._look(self.root, self.runtime, self.bare, self.version, as_of)

    def made_by(self, final: Path | None = None) -> str:
        return ((final or self.final) / "made-by").read_text()

    def leftovers(self) -> list[str]:
        return sorted(f.name for f in self.final.parent.iterdir() if f != self.final)

    def warm(self, name: str, *, fails: bool = False, runs: bool = True, as_of: str | None = None):
        """One whole install, called ``name``: its installer ``fails``, or lays out a copy that ``runs`` or not."""
        before = getattr(self.run, "now", None)
        self.run.now = (name, fails, runs)
        try:
            return mcp_direct.install_copy(
                self.launch, self.runtime, self.root, self.spec, self.bare, self.version,
                self.as_of if as_of is None else as_of)
        finally:
            self.run.now = before

    def at(self, place: str, act) -> None:
        """What happens once, while the first install stands at ``place``:

        * ``looked``: it has heard that the copy needs an install, and done nothing yet;
        * ``building``: its installer begins;
        * ``built``: its installer has ended.
        """
        self.places[place] = act

    def _reached(self, place: str) -> None:
        act = self.places.pop(place, None)
        if act:
            act()

    def _looked(self, *args):
        why = self._look(*args)
        self._reached("looked")
        return why

    def _watched(self, change):
        def changed(*args, **kwargs):
            could_run = self.state() is None
            try:
                return change(*args, **kwargs)
            finally:
                if could_run and self.state() is not None:
                    self.lost.append((change.__name__, *map(str, args)))
        return changed

    def _installer(self, argv, what, cwd=None) -> str:
        name, fails, runs = self.run.now
        self._reached("building")
        last = argv[1] != "venv"
        if fails and last:
            why = f"{what} {NO_NETWORK}"
        else:
            why = ""
            if argv[0] == "npm":
                self.lay_out(Path(argv[argv.index("--prefix") + 1]), name, runs)
            elif not last:
                self.lay_out(Path(argv[-1]), name, runs)
        if last:
            self._reached("built")
        return why

    def lay_out(self, where: Path, name: str, runs: bool = True) -> None:
        """What npm or uv leaves in ``where``."""
        if self.runtime == "npx":
            package = where / "node_modules" / self.bare
            package.mkdir(parents=True)
            (package / "package.json").write_text('{"bin": "index.js"}')
            (package / "index.js").write_text("#!/usr/bin/env node\n" if runs else "#!/bin/sh\n")
        else:
            (where / "bin").mkdir(parents=True)
            (where / "pyvenv.cfg").write_text("")
            (where / "bin" / "python").symlink_to(sys.executable if runs else self.root / "gone-python")
        (where / "made-by").write_text(name)

    def broken(self) -> str:
        """Put a copy in place that an install can repair; returns why it cannot run."""
        self.lay_out(self.final, "an old one", runs=self.runtime == "npx")
        if self.runtime == "npx":
            (self.final / "node_modules" / self.bare / "package.json").unlink()
        why = self.state()
        assert why in self.launch.WARM_FIXES
        return why


@pytest.fixture(params=PINS.values(), ids=PINS.keys())
def copy(request, tmp_path: Path, monkeypatch) -> Copy:
    return Copy(request.param, tmp_path / "root", monkeypatch)


# --- another install puts a copy in place ------------------------------------------


@pytest.mark.parametrize("before", ["nothing", "broken"])
@pytest.mark.parametrize("fails", [False, True], ids=["builds", "fails"])
@pytest.mark.parametrize("place", ["looked", "building", "built"])
def test_a_copy_that_another_install_finished_stays(copy: Copy, place, fails, before):
    if before == "broken":
        copy.broken()
    others = []
    copy.at(place, lambda: others.append(copy.warm("second")))
    assert copy.warm("first", fails=fails) == CONCURRENT
    assert others == [("installed", str(copy.final))]
    assert copy.made_by() == "second" and copy.state() is None
    assert copy.lost == [], "a start could have found no copy"
    assert copy.leftovers() == []


@pytest.mark.parametrize("copy", [PINS["npm"], PINS["npm-dated"]], ids=["npm", "npm-dated"], indirect=True)
def test_a_package_that_cannot_run_from_a_copy_keeps_the_other_installs_copy(copy: Copy):
    """Its reason lasts for the launcher and `doctor`, whichever install found it."""
    copy.at("looked", lambda: copy.warm("second", runs=False))
    outcome, why = copy.warm("first", runs=False)
    assert outcome == "unusable" and why == copy.state() and "not a plain node script" in why
    assert copy.made_by() == "second" and copy.leftovers() == []


@pytest.mark.parametrize("copy", [PINS["uv"]], ids=["uv"], indirect=True)
def test_a_copy_whose_python_comes_back_meanwhile_stays(copy: Copy):
    """uv can put the missing Python back while it builds: the old copy then runs again."""
    copy.broken()
    copy.at("built", lambda: (copy.root / "gone-python").symlink_to(sys.executable))
    assert copy.warm("first")[0] == "present"
    assert copy.made_by() == "an old one" and copy.state() is None
    assert copy.lost == [] and copy.leftovers() == []


def test_another_date_installs_while_the_first_one_builds(copy: Copy):
    others = []
    copy.at("building", lambda: others.append(copy.warm("second", as_of=OTHER_DATE)))
    assert copy.warm("first") == ("installed", str(copy.final))
    other = copy.launch.copy_dir(copy.root, copy.runtime, copy.bare, copy.version, OTHER_DATE)
    assert others == [("installed", str(other))]
    assert (copy.made_by(), copy.made_by(other)) == ("first", "second")
    assert copy.state() is None and copy.state(OTHER_DATE) is None


def test_two_finished_builds_move_in_one_after_the_other(copy: Copy, monkeypatch):
    """The first has set the broken copy aside and not yet moved its own in: the second waits, then keeps it."""
    copy.broken()
    moving, waits, go = threading.Event(), threading.Event(), threading.Event()
    rename, flock, said = os.rename, mcp_direct.fcntl.flock, {}

    def held(source, target):
        if Path(target) == copy.final and not moving.is_set():
            moving.set()
            go.wait(20)
        return rename(source, target)

    def asked(lock, how):
        if moving.is_set():
            waits.set()
        return flock(lock, how)

    monkeypatch.setattr(mcp_direct.os, "rename", held)
    monkeypatch.setattr(mcp_direct.fcntl, "flock", asked)
    runs = {name: threading.Thread(target=lambda name=name: said.update({name: copy.warm(name)}))
            for name in ("first", "second")}
    try:
        runs["first"].start()
        assert moving.wait(10)
        assert not copy.final.exists(), "the broken copy is set aside"
        runs["second"].start()
        assert waits.wait(5), "the second install moved in without waiting"
        runs["second"].join(0.2)
        assert runs["second"].is_alive() and said == {}
    finally:
        go.set()
        for run in runs.values():
            if run.ident:
                run.join(10)
    assert said == {"first": ("installed", str(copy.final)), "second": CONCURRENT}
    assert copy.made_by() == "first" and copy.leftovers() == []


# --- a copy that cannot run --------------------------------------------------------


def test_a_broken_copy_is_replaced_by_a_finished_build(copy: Copy):
    copy.broken()
    there = []
    copy.at("built", lambda: there.append(copy.final.is_dir()))
    assert copy.warm("first") == ("installed", str(copy.final))
    assert there == [True], "it went before the new one was ready"
    assert copy.made_by() == "first" and copy.state() is None and copy.leftovers() == []


def test_a_build_that_fails_leaves_the_broken_copy(copy: Copy):
    why = copy.broken()
    outcome, said = copy.warm("first", fails=True)
    assert outcome == "failed" and said.endswith(NO_NETWORK)
    assert copy.made_by() == "an old one" and copy.state() == why and copy.leftovers() == []


#: An installer that is running when its install is killed.
KILLED = "#!/bin/sh\nkill -9 $PPID\n"
INSTALL = """
import sys
from pathlib import Path
from claudlobby import mcp_direct
from claudlobby.paths import load_lib_module
launch = load_lib_module(Path(sys.argv[1]), mcp_direct.LAUNCHER_FILENAME)
runtime, root, *pin = sys.argv[2:]
mcp_direct.install_copy(launch, runtime, Path(root), *pin)
"""


def test_a_killed_build_leaves_the_broken_copy_and_the_next_install_repairs_it(copy: Copy, tmp_path: Path):
    why = copy.broken()
    (tmp_path / "bin").mkdir()
    for name in ("npm", "uv"):
        (tmp_path / "bin" / name).write_text(KILLED)
        (tmp_path / "bin" / name).chmod(0o755)
    scripts = Path(copy.launch.__file__).parent
    killed = subprocess.run(
        [sys.executable, "-c", INSTALL, str(scripts), copy.runtime, str(copy.root), *copy.pin[1:]],
        env=constructed_env(PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}"),
        capture_output=True, text=True, timeout=60)
    assert killed.returncode == -9, killed.stderr
    assert copy.made_by() == "an old one" and copy.state() == why
    assert len(copy.leftovers()) == 1, "what the killed one was building"
    assert copy.warm("next") == ("installed", str(copy.final))
    assert copy.made_by() == "next" and copy.leftovers() == []


@pytest.mark.parametrize("present", [True, False], ids=["a copy is there", "none is there"])
def test_what_a_killed_install_set_aside_goes_with_the_next_one(copy: Copy, present):
    """Also when that one finds a copy it can keep, so nothing would install in that folder again."""
    ended = subprocess.Popen(["true"])
    ended.wait()
    beside = copy.final.parent
    if present:
        copy.lay_out(copy.final, "an earlier one")
    kept = [f".{copy.final.name}.pid{os.getpid()}.abcd1234_old", "another-1.0"]
    killed = f".{copy.final.name}.pid{ended.pid}.abcd1234"
    for name in (*kept, killed, f"{killed}_old"):
        (beside / name / "part").mkdir(parents=True)
    assert copy.warm("next")[0] == ("present" if present else "installed")
    assert copy.leftovers() == sorted(kept)
    assert copy.lost == []


# --- the move itself fails ---------------------------------------------------------


def _no_move(monkeypatch, copy: Copy, times: int) -> None:
    """The next ``times`` moves to the copy's place are refused."""
    rename, left = os.rename, [times]

    def refused(source, target):
        if Path(target) == copy.final and left[0]:
            left[0] -= 1
            raise PermissionError(13, f"made-up refusal {times - left[0]}")
        return rename(source, target)

    monkeypatch.setattr(mcp_direct.os, "rename", refused)


def test_a_copy_goes_back_when_the_new_one_cannot_move_in(copy: Copy, monkeypatch):
    why = copy.broken()
    _no_move(monkeypatch, copy, 1)
    outcome, said = copy.warm("first")
    assert outcome == "failed" and "made-up refusal 1" in said
    assert copy.made_by() == "an old one" and copy.state() == why and copy.leftovers() == []


def test_a_copy_that_cannot_go_back_is_named(copy: Copy, monkeypatch):
    copy.broken()
    _no_move(monkeypatch, copy, 2)
    outcome, said = copy.warm("first")
    assert outcome == "failed" and "made-up refusal 1" in said and "made-up refusal 2" in said
    [aside] = copy.leftovers()
    assert re.fullmatch(rf"\.{re.escape(copy.final.name)}\.pid{os.getpid()}\.\w+_old", aside)
    assert copy.made_by(copy.final.parent / aside) == "an old one"


def test_without_its_lock_nothing_moves(copy: Copy):
    why = copy.broken()
    lock = copy.root / "state" / "mcp" / ".copy-swap.lock"
    lock.mkdir()
    outcome, said = copy.warm("first")
    assert outcome == "failed" and str(lock) in said
    assert copy.made_by() == "an old one" and copy.state() == why and copy.leftovers() == []
