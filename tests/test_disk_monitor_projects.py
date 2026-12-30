"""disk-monitor.sh on the bots' projects/ folders (#1619): their size, and the checkouts whose HEAD has not moved
for long. Every folder here is made up, and the script runs no git command in any of them."""

import os
import re
import shutil
import subprocess
import time

import pytest

from tests.conftest import _write_exec, booby_trap_git, constructed_env, git_isolation_env
from tests.test_maintenance_jobs import (
    GONE, NOT_ROOT, SIZE, _complains, _full_disk, _one_script_error, _run, _signal_root)

KEPT_FILE = "state/disk-monitor-projects.txt"
FOLDERS = "state/disk-monitor-folders.txt"      # when the folders were last measured, once a day
WHO = "Nobody Invented <nobody@example.invalid>"
SAID = "commit: words of an invented message"


def _head_line(days, said=SAID):
    """A line of a HEAD log, as git writes it: HEAD moved this many days ago, an hour to spare."""
    at = int(time.time()) - days * 86400 - 3600
    return f"{'0' * 40} {'1' * 40} {WHO} {at} +0000\t{said}\n"


def _checkout(folder, log, *, git_dir=None, names=None):
    """A made-up checkout: a clone, or with `git_dir` a work tree, whose .git file names that folder (`names`: in
    other words than the folder's own path). `log` is the text of its HEAD log, or None for no log."""
    folder.mkdir(parents=True)
    if git_dir is None:
        git_dir = folder / ".git"
    else:
        (folder / ".git").write_text(f"gitdir: {names or git_dir}\n")
    git_dir.mkdir(parents=True)
    if log is not None:
        (git_dir / "logs").mkdir()
        (git_dir / "logs" / "HEAD").write_text(log)
    return folder


@pytest.fixture
def one_bot(tmp_path):
    """A root with one bot, and the place of its projects/ folder, which is not there yet."""
    root = _signal_root(tmp_path, bots_at="local/eng/runtime/bots")
    return root, root / "local" / "eng" / "runtime" / "bots" / "tbot" / "projects"


@pytest.fixture
def report(tmp_path, scratch_plane_env):
    """Run the script on a new day and give the lines of the projects part of its log, and the run."""
    def run(root, extra_env=None, *, ends=0, serve=False):
        log = root / "state" / "logs" / "disk-monitor.log"
        log.unlink(missing_ok=True)                 # one run's lines alone
        (root / FOLDERS).unlink(missing_ok=True)
        done = _run("disk-monitor.sh", ["--threshold", "100"], root, tmp_path, extra_env,
                    scratch_plane_env=scratch_plane_env, serve=serve)
        assert done.returncode == ends, done.stdout + done.stderr
        lines = log.read_text().splitlines()
        start = next((at for at, line in enumerate(lines) if " PROJECTS, " in line), len(lines))
        return lines[start:], done
    return run


def _unsized(lines):
    """The lines without the sizes, which differ from one disk to the next."""
    return [re.sub(rf": {SIZE},", ":", line) for line in lines]


def test_old_checkouts_are_listed_oldest_first_with_their_size_and_age(tmp_path, one_bot, report):
    root, projects = one_bot
    _checkout(projects / "clone-45", _head_line(90) + _head_line(45))        # the newest line counts
    _checkout(projects / "tree-100", _head_line(100), git_dir=tmp_path / "trees" / "tree-100")
    _checkout(projects / "near-60", _head_line(60), git_dir=projects / "clone-45" / ".git" / "worktrees" / "n",
              names="../clone-45/.git/worktrees/n")                             # the .git file may say it so
    _checkout(projects / "recent", _head_line(29))
    _checkout(projects / "edge", _head_line(30))
    (projects / "notes").mkdir()                    # no git: no checkout
    (projects / "a file").write_text("x\n")
    lines, _ = report(root)
    assert re.fullmatch(r"\S+ PROJECTS, measured \d{4}-\d\d-\d\d\. Listed: checkouts whose HEAD has not moved for "
                        r"30 days or more, oldest first\. The age is when HEAD last moved there, not when somebody "
                        r"last worked in it\. Before one is removed, look there for work that is not committed or "
                        r"not pushed\.", lines[0]), lines
    assert re.fullmatch(rf"  tbot/projects: {SIZE}", lines[1]), lines
    assert re.fullmatch(rf"    tree-100: {SIZE}, HEAD unmoved for 100 days", lines[2]), lines
    assert _unsized(lines[2:]) == ["    tree-100: HEAD unmoved for 100 days",
                                   "    near-60: HEAD unmoved for 60 days",
                                   "    clone-45: HEAD unmoved for 45 days",
                                   "    edge: HEAD unmoved for 30 days"]


def test_the_age_is_the_time_in_the_line_and_not_the_files(one_bot, report):
    """git's housekeeping rewrites the file; an old file may hold a new line."""
    root, projects = one_bot
    new_file = _checkout(projects / "new-file", _head_line(200)) / ".git" / "logs" / "HEAD"
    old_file = _checkout(projects / "old-file", _head_line(2)) / ".git" / "logs" / "HEAD"
    os.utime(new_file)
    long_ago = time.time() - 200 * 86400
    os.utime(old_file, (long_ago, long_ago))
    lines, _ = report(root)
    assert _unsized(lines[2:]) == ["    new-file: HEAD unmoved for 200 days"]


def test_an_emptied_log_is_listed_first(one_bot, report):
    root, projects = one_bot
    _checkout(projects / "older", _head_line(400))
    _checkout(projects / "quiet", "")                   # git has emptied it
    lines, done = report(root)
    assert _unsized(lines[2:]) == ["    quiet: no entry left in its HEAD log",
                                   "    older: HEAD unmoved for 400 days"], done.stderr


@pytest.mark.parametrize("log", [
    "words of an invented message\n",
    f"{'0' * 40} {'1' * 40} {WHO} soon +0000\t{SAID}\n",
    f"{'0' * 40} {'1' * 40} {WHO} 1700000000\n",                                     # no time zone after it
    f"{'0' * 40} {'1' * 40} {WHO} {'9' * 30} +0000\t{SAID}\n",
    _head_line(2) + "words of an invented message\n",                                  # only the newest line counts
    "invented " * 20000,
], ids=["words", "no-number", "cut", "too-long-a-number", "broken-newest", "no-line-end"])
def test_a_newest_line_that_gives_no_time_leaves_the_age_unknown_and_is_not_printed(one_bot, report, log):
    """Such a line may be the last move of HEAD, cut short: the checkout may have been in use today."""
    root, projects = one_bot
    _checkout(projects / "older", _head_line(400))
    _checkout(projects / "quiet", log)
    lines, done = report(root)
    assert _unsized(lines[2:]) == [
        "    older: HEAD unmoved for 400 days",
        "    no HEAD log that says when HEAD last moved, so age unknown: quiet"], done.stderr
    said = "\n".join(lines) + done.stdout + done.stderr + (root / KEPT_FILE).read_text()
    for word in ("Nobody", "nobody@", "invented"):
        assert word not in said, said


def test_nothing_of_a_line_that_gives_a_time_is_printed(one_bot, report):
    root, projects = one_bot
    _checkout(projects / "old", _head_line(50, "commit: words of an invented message > 1 +0000"))
    lines, done = report(root)
    assert _unsized(lines[2:]) == ["    old: HEAD unmoved for 50 days"]
    said = "\n".join(lines) + done.stdout + done.stderr + (root / KEPT_FILE).read_text()
    for word in ("Nobody", "nobody@", "invented"):
        assert word not in said, said


def test_the_age_survives_gits_housekeeping(tmp_path, one_bot, report):
    """Real git, on a made-up clone and work tree: `git gc` rewrites their HEAD logs and empties those whose
    entries are older than it keeps. How long it keeps them is set here, because git's own default differs between
    versions: 2.50 to 2.56 drop after 30 days what older and newer ones keep for 90."""
    root, projects = one_bot
    projects.mkdir(parents=True)

    def made(name, days):
        when = f"{int(time.time()) - days * 86400 - 3600} +0000"
        env = git_isolation_env(os.devnull, base=constructed_env(HOME=tmp_path),
                                GIT_AUTHOR_NAME="Nobody Invented", GIT_AUTHOR_EMAIL="nobody@example.invalid",
                                GIT_COMMITTER_NAME="Nobody Invented", GIT_COMMITTER_EMAIL="nobody@example.invalid",
                                GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
        clone, tree = projects / f"clone-{name}", projects / f"tree-{name}"
        for args in (("init", "-q", str(clone)), ("-C", str(clone), "commit", "-q", "--allow-empty", "-m", "one"),
                     ("-C", str(clone), "worktree", "add", "-q", "-b", "side", str(tree)),
                     ("-C", str(clone), "-c", "gc.reflogExpire=90.days", "-c", "gc.reflogExpireUnreachable=30.days",
                      "gc", "-q")):
            subprocess.run(["git", *args], env=env, check=True, capture_output=True, text=True)

    made("kept", 40)
    made("emptied", 200)
    lines, _ = report(root)
    assert _unsized(lines[2:4]) == ["    clone-emptied: no entry left in its HEAD log",
                                    "    tree-emptied: no entry left in its HEAD log"], lines
    assert sorted(_unsized(lines[4:])) == ["    clone-kept: HEAD unmoved for 40 days",
                                           "    tree-kept: HEAD unmoved for 40 days"], lines


def test_a_checkout_without_a_head_log_is_named_with_an_unknown_age(tmp_path, one_bot, report):
    root, projects = one_bot
    _checkout(projects / "no-log", None)
    (projects / "points-nowhere").mkdir()
    (projects / "points-nowhere" / ".git").write_text(f"gitdir: {tmp_path / 'gone'}\n")
    (projects / "no-gitdir").mkdir()
    (projects / "no-gitdir" / ".git").write_text("words of an invented message\n")
    (projects / "a-pipe").mkdir()
    os.mkfifo(projects / "a-pipe" / ".git")            # never opened: it would wait for a writer for ever
    lines, done = report(root)
    assert lines[2:] == ["    no HEAD log that says when HEAD last moved, so age unknown: a-pipe, no-gitdir, no-log, "
                         "points-nowhere"], done.stderr
    assert "invented" not in "\n".join(lines) + done.stderr


def test_a_name_is_shown_without_its_control_characters(one_bot, report):
    """du gives a name with a line break or a tab as it is, so no size can be found for that one."""
    root, projects = one_bot
    _checkout(projects / "bad\x1b[31m name é", _head_line(32))
    _checkout(projects / "two\nlines\there", _head_line(31))
    lines, _ = report(root)
    assert _unsized(lines[2:]) == ["    bad?[31m name ??: HEAD unmoved for 32 days",
                                   "    two?lines?here: unknown, HEAD unmoved for 31 days"]


def test_a_long_list_is_cut_and_says_its_whole_number(one_bot, report):
    root, projects = one_bot
    for days in range(31, 44):                          # 13 old ones
        _checkout(projects / f"old-{days}", _head_line(days))
    for number in range(11, 23):                        # 12 without a log
        _checkout(projects / f"no-log-{number}", None)
    lines, _ = report(root)
    assert _unsized(lines[2:]) == (
        [f"    old-{days}: HEAD unmoved for {days} days" for days in range(43, 33, -1)]
        + ["    and 3 more, 13 in all",
           "    no HEAD log that says when HEAD last moved, so age unknown: "
           + ", ".join(f"no-log-{number}" for number in range(11, 21)) + " and 2 more, 12 in all"])


def test_without_a_projects_folder_there_is_no_projects_part(one_bot, report):
    root, _ = one_bot
    lines, _ = report(root)
    assert lines == []


def test_a_link_is_not_followed(tmp_path, one_bot, report):
    root, projects = one_bot
    elsewhere = tmp_path / "elsewhere"
    _checkout(elsewhere / "old", _head_line(99))
    projects.symlink_to(elsewhere)
    lines, _ = report(root)
    assert lines[1:] == ["  tbot/projects: a link, not measured"]
    (root / KEPT_FILE).unlink()
    projects.unlink()
    projects.mkdir()
    (projects / "linked").symlink_to(elsewhere / "old")      # nor a link inside the folder
    lines, _ = report(root)
    assert len(lines) == 2, lines


@NOT_ROOT
@pytest.mark.parametrize("closed", ["", "shut"], ids=["projects", "a-checkout"])
def test_a_folder_that_cannot_be_read_is_marked_and_does_not_fail_the_job(
        one_bot, report, closed, *, scratch_plane_env):
    """A checkout may hold files of another user, a container's say: the mark in the log is all."""
    root, projects = one_bot
    _checkout(projects / "shut", _head_line(99))
    locked = projects / closed
    locked.chmod(0o000)
    try:
        lines, _ = report(root, serve=True)
    finally:
        locked.chmod(0o700)
    # A Mac's du gives no size at all for a folder it cannot open, GNU du gives the folder's own.
    size = SIZE if closed else rf"(?:{SIZE}|unknown)"
    assert re.fullmatch(rf"  tbot/projects: {size} \(incomplete\)", lines[1]), lines
    _one_script_error(root, "disk-monitor.sh", None)


def test_a_file_that_goes_away_while_projects_is_measured_is_no_failure(tmp_path, one_bot, report):
    root, projects = one_bot
    _checkout(projects / "old", _head_line(99))
    lines, _ = report(root, _complains(tmp_path, "du", GONE))
    assert re.fullmatch(rf"  tbot/projects: {SIZE}", lines[1]), lines


def test_the_folders_are_measured_once_a_week_and_the_day_is_said(one_bot, report):
    root, projects = one_bot
    _checkout(projects / "first", _head_line(45))
    first, _ = report(root)
    kept = root / KEPT_FILE
    assert sorted((root / "state").glob("disk-monitor*")) == [root / FOLDERS, kept]
    _checkout(projects / "second", _head_line(46))

    def age_the_kept_file(seconds):
        _, rest = kept.read_text().split("\n", 1)
        kept.write_text(f"{int(time.time()) - seconds} 2000-01-02\n{rest}")

    age_the_kept_file(6 * 86400)                        # the sixth day: what was measured then, and its day
    lines, _ = report(root)
    assert "measured 2000-01-02." in lines[0], lines
    assert lines[1:] == first[1:]
    age_the_kept_file(7 * 86400 - 900)                  # the seventh day, and the timer a little early
    lines, _ = report(root)
    assert "measured 2000-01-02." not in lines[0], lines
    assert [line.split(":")[0].strip() for line in lines[2:]] == ["second", "first"]


@pytest.mark.parametrize("first_line", ["", "words 2000-01-02", "9999999999 2000-01-02",
                                        "0099999999 2000-01-02"],
                         ids=["empty", "no-number", "from-the-future", "leading-zero"])
def test_a_kept_file_that_cannot_be_trusted_is_measured_anew(one_bot, report, first_line):
    root, projects = one_bot
    _checkout(projects / "first", _head_line(45))
    (root / "state").mkdir(exist_ok=True)
    (root / KEPT_FILE).write_text(f"{first_line}\n  old lines\n")
    lines, _ = report(root)
    assert _unsized(lines[2:]) == ["    first: HEAD unmoved for 45 days"]


def test_a_run_for_one_fleet_measures_anew_and_leaves_the_kept_file(one_bot, report):
    root, projects = one_bot
    _checkout(projects / "first", _head_line(45))
    report(root)
    kept = (root / KEPT_FILE).read_text()
    _checkout(projects / "second", _head_line(46))
    lines, _ = report(root, {"CLAUDLOBBY_FLEET": "eng"})
    assert [line.split(":")[0].strip() for line in lines[2:]] == ["second", "first"]
    assert (root / KEPT_FILE).read_text() == kept


def test_it_runs_no_git_command_changes_nothing_and_measures_under_nice(tmp_path, one_bot, report):
    root, projects = one_bot
    _checkout(projects / "clone", _head_line(45))
    _checkout(projects / "tree", _head_line(46), git_dir=projects / "clone" / ".git" / "worktrees" / "tree")

    def everything():
        return {str(path): (path.lstat().st_size, path.lstat().st_mtime_ns, path.lstat().st_mode)
                for path in (projects, *projects.rglob("*"))}

    bindir = tmp_path / "bin"
    bindir.mkdir()
    called = booby_trap_git(bindir)
    _write_exec(bindir / "nice", '#!/bin/bash\nprintf "%s\\n" "$*" >> "$STUB_DIR/niced"\nexec "$@"\n')
    before = everything()
    lines, _ = report(root, {"PATH": f"{bindir}:{os.environ['PATH']}", "STUB_DIR": str(bindir)})
    assert len(lines) == 4, lines
    assert everything() == before
    assert not called.exists()
    assert (bindir / "niced").read_text() == f"du -h -d1 {projects}\n"


@pytest.mark.parametrize("taken", [KEPT_FILE, f"{KEPT_FILE}.new"], ids=["the-file", "the-temporary-file"])
def test_a_kept_file_that_cannot_be_written_fails_the_job_after_the_report(
        one_bot, report, taken, *, scratch_plane_env):
    root, projects = one_bot
    _checkout(projects / "first", _head_line(45))
    (root / taken).mkdir(parents=True)                  # a folder has its name
    lines, _ = report(root, ends=1, serve=True)
    assert _unsized(lines[2:]) == ["    first: HEAD unmoved for 45 days"]
    _one_script_error(root, "disk-monitor.sh", f"could not write {root / KEPT_FILE}")


def test_with_no_free_disk_space_the_run_measures_nothing_and_leaves_no_half_file(
        tmp_path, one_bot, *, scratch_plane_env):
    """The report would go to the log, and no line gets into that."""
    root, projects = one_bot
    _checkout(projects / "first", _head_line(45))
    env = _full_disk(tmp_path)
    _write_exec(tmp_path / "bin" / "du",
                f'#!/bin/bash\nulimit -S -f unlimited\nprintf "%s\\n" "$*" >> "{tmp_path}/du-calls"\n'
                f'exec {shutil.which("du")} "$@"\n')
    done = _run("disk-monitor.sh", ["--threshold", "100"], root, tmp_path, env, scratch_plane_env=scratch_plane_env)
    assert done.returncode == 1, done.stdout + done.stderr
    assert not (tmp_path / "du-calls").exists(), done.stderr
    # The script itself makes no temporary file; the report of the failed run is another matter.
    assert not re.search(r"disk-monitor\.sh: line \d+: cannot create temp file", done.stderr), done.stderr
    assert list((root / "state").glob("disk-monitor*")) == []


def test_a_work_trees_age_is_read_when_head_goes_on_after_the_bytes(tmp_path, one_bot, report):
    """A `head` may make one more call after its bytes are out, and fail when the reader has gone. This stand-in
    makes that certain: asked for the start of a .git file, it writes it and then a megabyte more."""
    root, projects = one_bot
    _checkout(projects / "tree", _head_line(40), git_dir=tmp_path / "admin")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    head = shutil.which("head")
    _write_exec(bindir / "head", f'#!/bin/bash\n"{head}" "$@" || exit\n'
                                 f'if [ "$1" = -c ] && [ "${{3##*/}}" = .git ]; then\n'
                                 f'    exec "{head}" -c 1000000 /dev/zero\nfi\n')
    lines, _ = report(root, {"PATH": f"{bindir}:{os.environ['PATH']}"})
    assert _unsized(lines[2:]) == ["    tree: HEAD unmoved for 40 days"], lines
