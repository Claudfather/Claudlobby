"""The picture of a page as one commit has it (claudlobby/page_picture.py): which page, which of its files the browser is
given, how the pictures become frames, and what the card is told when there is none.

No browser runs here. Its limits, its own sandbox and the picture itself are the kernel's and Chrome's to show: that
takes a Linux computer with the installed browser."""
import base64
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time

import pytest

from claudlobby import page_picture
from claudlobby.page_picture import Beside, Files, NoPicture, Page, Picture, choose, pieces, take

_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


class Project:
    """A repository with one commit on ``main``, and changes that leave it."""

    def __init__(self, folder: Path, files: dict):
        self.folder = folder
        folder.mkdir()
        self.git("init", "-q", "-b", "main")
        self.main = self.commit(files)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.folder, env=_ENV, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files: dict) -> str:
        for name, text in files.items():
            path = self.folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(text, Path):
                path.symlink_to(text)
            else:
                path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")
        return self.git("rev-parse", "HEAD")

    def change(self, files: dict) -> str:
        self.git("checkout", "-q", "-B", "work", self.main)
        commit = self.commit(files)
        self.git("checkout", "-q", "main")
        return commit

    @property
    def git_dir(self) -> Path:
        return self.folder / ".git"


@pytest.fixture
def site(tmp_path):
    return Project(tmp_path / "site", {"index.html": "<h1>Start</h1>", "about.html": "About", "docs/index.html": "Docs", "site.css": "p{}"})


@pytest.mark.parametrize("files, page", [
    ({"about.html": "New"}, Page("about.html", 0)),
    ({"docs/new.htm": "New", "site.css": "p{color:red}"}, Page("docs/new.htm", 0)),
    ({"index.html": "New"}, Page("index.html", 0)),
    ({"site.css": "p{color:red}"}, Page("index.html", 0)),
    ({"about.html": "New", "docs/index.html": "New"}, Page("index.html", 2)),
    ({"index.html": "New", "about.html": "New"}, Page("index.html", 1)),
])
def test_a_change_to_one_page_shows_that_one_and_any_other_the_start_page(site, files, page):
    assert choose(site.git_dir, site.change(files)) == page


def test_what_main_changed_since_is_not_this_change(site):
    commit = site.change({"about.html": "New"})
    site.commit({"docs/index.html": "Newer on main"})
    assert choose(site.git_dir, commit) == Page("about.html", 0)


def test_a_tag_that_is_called_main_hides_no_page(site):
    first = site.change({"docs/index.html": "New"})
    site.git("checkout", "-q", "work")
    both = site.commit({"about.html": "New"})
    site.git("checkout", "-q", "main")
    site.git("tag", "main", first)
    assert choose(site.git_dir, both) == Page("index.html", 2)


def test_a_page_that_goes_away_is_counted(site):
    site.git("checkout", "-q", "-B", "work", site.main)
    site.git("rm", "-q", "docs/index.html")
    commit = site.commit({"about.html": "New"})
    assert choose(site.git_dir, commit) == Page("about.html", 1)


def _bomb(project, levels) -> str:
    """A commit of a few small objects that lists ten times as many files with each level."""
    def make(*args, said):
        return subprocess.run(["git", *args], cwd=project.folder, env=_ENV, check=True, capture_output=True, text=True, input=said).stdout.strip()
    within = make("mktree", said="".join(f"100644 blob {make('hash-object', '-w', '--stdin', said='x')}\tf{at}.html\n" for at in range(10)))
    for _ in range(levels):
        within = make("mktree", said="".join(f"040000 tree {within}\td{at}\n" for at in range(10)))
    return make("commit-tree", within, "-p", project.main, "-m", "small", said="")


def test_a_small_commit_that_lists_endless_files_is_given_up(site, monkeypatch):
    monkeypatch.setattr(page_picture, "GIT_SECONDS", 3)
    commit, began = _bomb(site, 9), time.monotonic()
    for look in (lambda: choose(site.git_dir, commit), lambda: Files(site.git_dir, commit)):
        with pytest.raises(NoPicture) as none:
            look()
        assert none.value.why == "failed"
    over = threading.Event()
    threading.Timer(0.5, over.set).start()
    with pytest.raises(NoPicture):
        choose(site.git_dir, commit, over=over)
    assert time.monotonic() - began < 12


@pytest.mark.parametrize("files, why", [({"app.py": "1"}, "no_page"), ({"a\u202eb.html": "New"}, "failed"), ({"a" * 120 + "/" + "b" * 90 + ".html": "New"}, "failed")])
def test_a_change_without_a_page_that_can_be_shown_says_so(tmp_path, files, why):
    project = Project(tmp_path / "tool", {"readme.md": "A tool"})
    with pytest.raises(NoPicture) as none:
        choose(project.git_dir, project.change(files))
    assert none.value.why == why


def test_a_page_gets_only_the_files_of_its_own_commit(site, tmp_path):
    (tmp_path / "secret").write_text("a key")
    commit = site.change({"about.html": "New", "a b.css": "b{}", "link.html": tmp_path / "secret", "docs/link": Path("..")})
    site.commit({"later.css": "x"})
    files = Files(site.git_dir, commit)
    at = lambda path: files.at("http://page.invalid/" + path)
    assert [at("about.html"), at("a%20b.css?v=2#x"), at(""), at("docs/"), at("docs")] == ["about.html", "a b.css", "index.html", "docs/index.html", "docs/index.html"]
    assert files.read("about.html") == b"New"
    for path in ("later.css", "link.html", "docs/link", "../secret", "%2e%2e/secret", "docs/../../secret", ".git/config", str(tmp_path / "secret")):
        assert at(path) is None, path
    for url in ("https://page.invalid/about.html", "http://example.com/about.html", "file:///etc/passwd", "http://page.invalid.example.com/about.html", "http://page.invalid:80/about.html", "http://page.invalid/" + "a" * 5000):
        assert files.at(url) is None, url
    assert files.read("../secret") is None


@pytest.mark.parametrize("text, is_unbuilt", [
    ('<script type="module" src="/src/main.tsx"></script>', True), ("<SCRIPT defer src=app.jsx></SCRIPT>", True), ('<script src="/src/App.vue?t=1">', True),
    ('<script src="site.js"></script>', False), ('<a href="main.tsx">code</a>', False), ('<script src="tsx.js">', False),
])
def test_a_page_that_has_to_be_built_first_is_never_opened(site, monkeypatch, text, is_unbuilt):
    monkeypatch.setattr(page_picture, "Browser", lambda *_: (_ for _ in ()).throw(NoPicture("failed", "opened")))
    with pytest.raises(NoPicture) as none:
        next(take(site.git_dir, site.change({"about.html": text}), Page("about.html", 0), Path("/a/browser"), threading.Event()))
    assert none.value.why == ("needs_build" if is_unbuilt else "failed")


@pytest.mark.parametrize("piece", [b"<script ", b"<script src=", b"<script src='" + b"a.ts" * 200, b"<script" + b" src" * 200])
def test_no_page_holds_up_the_answer_while_it_is_looked_at(piece):
    began = time.monotonic()
    page_picture._is_unbuilt(piece * (page_picture.FILE_BYTES // len(piece)))
    assert time.monotonic() - began < 1


def test_a_picture_is_cut_into_frames_that_each_fit_a_line():
    from claudlobby.commands.owner_stdio import BESIDE_BYTES, MAX_FRAMES, OUTPUT_BYTES
    data = b"RIFF" + bytes(range(256)) * 640
    picture = Picture("phone", 780, 4800, True, data[:page_picture.PICTURE_BYTES])
    bodies = list(pieces(Page("a" * page_picture.PATH_LENGTH, 999), picture))
    assert b"".join(base64.b64decode(body["data"], validate=True) for body in bodies) == picture.data
    assert [body["part"] for body in bodies] == list(range(1, len(bodies) + 1)) and {body["parts"] for body in bodies} == {len(bodies)}
    assert not any("=" in body["data"] for body in bodies[:-1])
    lengths = [len(json.dumps(body)) + 300 for body in bodies]  # and what every frame carries
    assert max(lengths) <= OUTPUT_BYTES and 2 * sum(lengths) <= BESIDE_BYTES and 2 * len(bodies) + 10 < MAX_FRAMES // 2


def _said(beside):
    bodies = []
    while select.select([beside], [], [], 5)[0]:
        body = beside.next()
        if body is None:
            return bodies
        bodies.append(body)
    pytest.fail("it never ended")


@pytest.fixture
def quiet(tmp_path, monkeypatch):
    """A computer with nothing under way and enough free memory, and its slot's own folder."""
    from claudlobby.paths import load_lib_module
    slot = load_lib_module(Path(page_picture.__file__).with_name("_runtime_scripts"), "heavy-slot.py")
    free = {"mib": page_picture.START_MIB}
    monkeypatch.setattr(slot, "_meminfo_mib", lambda _path: free["mib"])
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(page_picture, "_browser", lambda: Path("/a/browser"))
    root = tmp_path / "root"
    folder = slot.slot_dir(root)
    folder.mkdir(parents=True)
    return type("Quiet", (), {"root": root, "slot": slot, "folder": folder, "free": free, "lock": tmp_path / "claudlobby-page-picture.lock"})


def test_the_open_card_is_told_each_picture_as_it_is_taken(site, quiet, monkeypatch):
    commit = site.change({"about.html": "New", "docs/index.html": "New"})
    taken = [Picture("phone", 780, 1688, False, b"RIFFone"), Picture("desktop", 1280, 800, True, b"RIFFtwo")]
    monkeypatch.setattr(page_picture, "take", lambda *_: (it for it in taken))
    said = _said(Beside(quiet.root, site.git_dir, commit))
    assert said[0] == {"commit": commit, "none": "taking"}
    assert said[1:] == [{"commit": commit, **body} for picture in taken for body in pieces(Page("index.html", 2), picture)]


@pytest.mark.parametrize("case, why", [("memory", "busy"), ("hold", "busy"), ("slot", "busy"), ("another", "busy"), ("page", "no_page"), ("browser", "no_browser"), ("bug", "failed")])
def test_whatever_goes_wrong_is_a_word_for_the_card(site, quiet, monkeypatch, case, why):
    import fcntl
    commit, held = site.change({"about.html": "New"}), None
    monkeypatch.setattr(page_picture, "take", lambda *_: (_ for _ in ()).throw(NoPicture("failed")))
    monkeypatch.setattr(page_picture, "SECONDS", -5)  # it waits for another no longer
    if case == "memory":
        quiet.free["mib"] -= 1
    elif case == "hold":
        quiet.slot.write_host_hold(quiet.folder, "quiet please", "sam", 5, time.time())
    elif case in ("slot", "another"):
        held = open(quiet.folder / "slot-0.lock" if case == "slot" else quiet.lock, "w")
        fcntl.flock(held, fcntl.LOCK_EX)
    elif case == "page":
        monkeypatch.setattr(page_picture, "choose", lambda *_: (_ for _ in ()).throw(NoPicture("no_page")))
    elif case == "browser":
        monkeypatch.setattr(page_picture, "_browser", lambda: (_ for _ in ()).throw(NoPicture("no_browser")))
    else:
        monkeypatch.setattr(page_picture, "take", lambda *_: 1 / 0)
    try:
        assert _said(Beside(quiet.root, site.git_dir, commit)) == [{"commit": commit, "none": "taking"}, {"commit": commit, "none": why}]
    finally:
        if held:
            held.close()


def test_a_second_card_waits_for_the_first_and_then_gets_its_own(site, quiet, monkeypatch):
    commit, at_once, most, goes_on = site.change({"about.html": "New"}), [], [], threading.Event()

    def one(*_):
        at_once.append(1)
        most.append(len(at_once))
        goes_on.wait(5)
        at_once.pop()
        yield Picture("phone", 780, 1688, False, b"RIFFone")
    monkeypatch.setattr(page_picture, "take", one)
    first, second = Beside(quiet.root, site.git_dir, commit), Beside(quiet.root, site.git_dir, commit)
    assert select.select([second], [], [], 5)[0] and second.next()["none"] == "taking"
    time.sleep(0.5)
    assert len(at_once) == 1
    goes_on.set()
    assert [body["data"] for body in (_said(first)[1], _said(second)[0])] == [base64.b64encode(b"RIFFone").decode()] * 2
    assert most == [1, 1]


#: Stands in for the browser: it hears everything and says nothing. ``stays``: also once nobody talks to it any more.
_SILENT = "import sys, time\nsys.stdin.read()\nif {stays}: time.sleep(60)"


@pytest.mark.parametrize("stays", [False, True])
@pytest.mark.parametrize("ends", ["the card is gone", "the time is over"])
def test_the_browser_ends_with_its_card_and_with_its_time(site, quiet, monkeypatch, ends, stays):
    started, stopped, popen, run = [], [], subprocess.Popen, subprocess.run

    def starts(argv, **how):
        process = popen(argv, **how)
        if argv[0] == sys.executable:
            started.append(process)
        return process

    def runs(argv, **how):
        if argv[0] != "/usr/bin/systemctl":
            return run(argv, **how)
        stopped.append(argv)
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(page_picture, "command", lambda browser, unit: [sys.executable, "-c", _SILENT.format(stays=stays)])
    monkeypatch.setattr(page_picture.subprocess, "Popen", starts)
    monkeypatch.setattr(page_picture.subprocess, "run", runs)
    if ends == "the time is over":
        monkeypatch.setattr(page_picture, "SECONDS", 1)
    beside = Beside(quiet.root, site.git_dir, site.change({"about.html": "New"}))
    end = time.monotonic() + 5
    while not started and time.monotonic() < end:
        time.sleep(0.02)
    if ends == "the card is gone":
        beside.close()
    beside._thread.join(6)
    assert not beside._thread.is_alive() and started[0].poll() is not None
    assert [argv[:3] for argv in stopped] == ([["/usr/bin/systemctl", "--user", "stop"]] if stays else [])


def test_a_computer_that_can_start_nothing_more_still_shows_the_card(quiet, site, monkeypatch):
    monkeypatch.setattr(page_picture.threading.Thread, "start", lambda _: (_ for _ in ()).throw(RuntimeError("can't start new thread")))
    assert page_picture.beside(quiet.root, site.git_dir, site.main) is None


def test_the_browser_never_starts_in_a_service_without_its_limits(tmp_path):
    started = tmp_path / "started"
    browser = tmp_path / "browser"
    browser.write_text(f"#!/bin/sh\ntouch {started}\n")
    browser.chmod(0o755)
    launcher = Path(page_picture.__file__).with_name("_runtime_scripts") / "page-browser.py"
    done = subprocess.run([sys.executable, "-I", launcher, browser, tmp_path, "1"], capture_output=True, text=True)
    assert done.returncode and "the service may open sockets" in done.stderr and not started.exists()


def test_only_a_browser_that_root_alone_can_change_is_used(tmp_path):
    bots, empty = tmp_path / "bots", tmp_path / "empty"
    (bots / "1").mkdir(parents=True)
    (bots / "1" / "chrome-headless-shell").write_text("")
    (bots / "1" / "chrome-headless-shell").chmod(0o755)
    (empty / ".new-half").mkdir(parents=True)
    for folder in (bots, empty, tmp_path / "missing"):
        with pytest.raises(NoPicture) as none:
            page_picture._browser(folder)
        assert none.value.why == "no_browser"


def test_the_browser_runs_with_every_limit_it_is_said_to_have(monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    argv = page_picture.command(Path("/a/browser"), "claudlobby-page-picture-1")
    rules = dict(part.removeprefix("--property=").split("=", 1) for part in argv if part.startswith("--property="))
    assert (rules["MemoryMax"], rules["MemorySwapMax"], rules["OOMScoreAdjust"], rules["RuntimeMaxSec"]) == ("700M", "0", "1000", "30")
    calls = rules["SystemCallFilter"].split()
    assert calls[0] == "~socket" and {"clone3:ENOSYS", "chmod", "fchmodat2", "@chown", "setxattr", "utimensat", "shmget", "msgget", "@keyring", "kill"} <= set(calls)
    assert argv[argv.index("--"):][5:7] == [f"/run/user/{os.getuid()}/claudlobby-page-picture-1", str(700 * 1024 * 1024)]
    assert rules["NoNewPrivileges"] == "yes" and rules["SystemCallArchitectures"] == "native"
    assert "--remote-debugging-pipe" in argv and not [part for part in argv if "no-sandbox" in part or "remote-debugging-port" in part]
    assert rules["RuntimeDirectory"] == "claudlobby-page-picture-1" and "RuntimeDirectoryPreserve" not in rules  # its folder goes with it
