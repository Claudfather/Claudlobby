"""Behavioral tests for the Phase 7 value-completeness maintenance jobs:
data-sweep (per-fleet weekly purge), disk-monitor + fleet-memory-check
(host jobs alerting via the fleet signal path), and reload-fleet's
connector downloads.

Real scripts run against throwaway CLAUDLOBBY_ROOTs; tg-post.sh is stubbed
to capture signal delivery (the notify-behind harness pattern)."""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time

import pytest

from tests.conftest import TG_STUB, _scrubbed_env, _write_exec, read_fleet_events
from tests.test_message_transport import _private_recipient
from tests.test_plane_events_door import _serving

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(REPO_ROOT, "claudlobby", "_runtime_scripts")


# notify-behind.sh and update-siblings.sh look at, fetch and pull every checkout of the root's organization that a
# Python on PATH has installed as editable. On a computer with a real Claudlobby checkout that would be the real one.
# So a copy of lib-common.sh for a test keeps the script's own search and drops what lies outside the test's folder.
_SEARCH = "\n_editable_project_locations() {\n"
_ONLY_INSIDE = _SEARCH + """    local found real
    _every_editable_project_locations | while IFS= read -r found; do
        real=$(cd "$found" 2>/dev/null && pwd -P || true)
        case "$real/" in %s/*) printf '%%s\\n' "$found" ;; esac
    done
}
"""


def _native_fixture(tmp_path, *scripts):
    """Real private native peers with one owned Telegram transport stub."""
    native = tmp_path / "native"
    native.mkdir(exist_ok=True)
    # The native scripts call the pane worker beside their directory.
    support = tmp_path / "standalone"
    if not support.is_symlink():
        support.symlink_to(Path(LIB).parent / "standalone", target_is_directory=True)
    for name in ("lib-common.sh", "supervisor.sh", "cli-context.sh", "plane-emit.sh",
                 "plane-socket-client.py", *scripts):
        if name == "plane-socket-client.py":
            # Keep the client beside its shared capture-policy package.
            if not (native / name).is_symlink():
                (native / name).symlink_to(Path(LIB) / name)
        else:
            shutil.copy2(Path(LIB) / name, native / name)
        if name == "lib-common.sh":
            text = (native / name).read_text(encoding="utf-8")
            assert text.count(_SEARCH) == 1, "the script's search has another name now"
            (native / name).write_text(text.replace(_SEARCH, _SEARCH.replace("_editable", "_every_editable"))
                                       + _ONLY_INSIDE % shlex.quote(os.path.realpath(tmp_path)), encoding="utf-8")
    if not (native / "tg-post.sh").exists():
        _write_exec(native / "tg-post.sh", TG_STUB)
    return native


def _signal_root(tmp_path, bots_at="runtime/bots"):
    """Throwaway data root with private native peers + a chat-declaring bot,
    so emit_failure_alert's Telegram leg is observable."""
    root = tmp_path / "root"
    _native_fixture(tmp_path)
    bot = root / bots_at / "tbot"
    bot.mkdir(parents=True)
    (bot / "bot.conf").write_text('export TELEGRAM_GROUP_CHAT_ID="-100123"\n')
    return root


def _run(script, args, root, tmp_path, extra_env=None, *, scratch_plane_env,
         serve=False):
    if serve:
        with _serving(root, scratch_plane_env) as socket:
            return _run(script, args, root, tmp_path,
                        {**(extra_env or {}), "PLANE_SOCKET": str(socket)},
                        scratch_plane_env=scratch_plane_env)
    native = _native_fixture(tmp_path, script)
    env = _scrubbed_env(
        TG_CAPTURE=str(tmp_path / "tg-capture"),
        **scratch_plane_env(root, initialize=True),          # the host job's receipt lands on the plane under _host
    )
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", str(native / script), *args],
        env=env,
        capture_output=True,
        text=True,
    )


def _captured(tmp_path):
    cap = tmp_path / "tg-capture"
    return cap.read_text() if cap.exists() else ""


_events = read_fleet_events


# A du size such as 4.0K, also with spaces in front; never "unknown".
SIZE = r" *[0-9][0-9.,]*[BKMGTP]?"
# The same tree each time: the cases differ in the mode of `locked` only.
NOT_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores a folder's mode")
UNREADABLE = pytest.param(0o000, id="unreadable", marks=NOT_ROOT)
DELETE_FAILS = pytest.param(0o500, id="delete-fails", marks=NOT_ROOT)
READABLE = pytest.param(0o700, id="readable")

MARKER = ".plane-rc-relay-0a1b"         # plane-rc-relay-out.sh writes such names, directly in data/
KEPT = "    kept {} *.bak files older than 30 days, {} together{}; nothing deletes them"


@pytest.fixture
def three_bots(tmp_path):
    """Bots a, b and c, each with an expired marker and an old backup; b's data/ also holds a `locked` folder with both."""
    root = tmp_path / "root"
    bots = root / "local" / "f7" / "runtime" / "bots"
    locked = bots / "b" / "data" / "locked"
    stale_mtime = time.time() - 40 * 86400
    for data in (bots / "a" / "data", bots / "b" / "data", locked, bots / "c" / "data"):
        data.mkdir(parents=True)
        (data / "notes.md").write_text("current\n")
        for name, text in ((MARKER, ""), ("old.bak", "stale\n")):
            (data / name).write_text(text)
            os.utime(data / name, (stale_mtime, stale_mtime))
    yield root, bots, locked
    locked.parent.chmod(0o700)   # or pytest cannot clean up
    locked.chmod(0o700)


def _left(bots):
    """The bots whose expired marker is still there. Nothing else in the three folders is the sweep's to delete."""
    for name in ("old.bak", "notes.md"):
        assert len(list(bots.rglob(name))) == 4, f"{name} was deleted"
    assert (bots / "b" / "data" / "locked" / MARKER).exists(), "a marker below data/ was deleted"
    return [bot for bot in "abc" if (bots / bot / "data" / MARKER).exists()]


def _one_script_error(root, script, reason):
    """The run recorded exactly one script_error with this message, or none."""
    rows = [json.loads(line) for line in _events(root).splitlines()]
    errors = [row["data"] for row in rows if row["type"] == "script_error"]
    assert errors == ([{"script": script, "exit_code": 1, "message": reason}] if reason else [])


def _silent_du(tmp_path):
    """PATH on which `du` prints nothing and exits 1."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _write_exec(bindir / "du", "#!/bin/bash\nexit 1\n")
    return {"PATH": f"{bindir}:{os.environ['PATH']}"}


GONE, DENIED = "No such file or directory", "Permission denied"
# In a stand-in's `case`: the sweep's search for old markers, and the one for old backups.
MARKERS, OLD_BACKUPS = "'-maxdepth 1 -type f -name .plane-rc-relay-'", "'-type f -name *.bak -mtime'"


def _complains(tmp_path, tool, says, only_for="*"):
    """PATH on which `tool` does its work, then says this of one file in a bot's data/ and ends with 1. It speaks
    another language unless it is asked for the plain one."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _write_exec(bindir / tool, f"""#!/bin/bash
{shutil.which(tool)} "$@"
case "$*" in {only_for}) ;; *) exit 0 ;; esac
[ "${{LC_ALL:-}}" = C ] || {{ echo "{tool}: Datei oder Verzeichnis nicht gefunden" >&2; exit 1; }}
echo "{tool}: cannot access '/x/data/a file': {says}" >&2
exit 1
""")
    return {"PATH": f"{bindir}:{os.environ['PATH']}"}


def _blocked_log(root, name, in_the_way):
    """As on a full disk, no line gets into the log: a folder has its name, or a file has its folder's."""
    log = root / "state" / "logs" / name
    if in_the_way == "logs":
        log.parent.parent.mkdir()
        log.parent.touch()
    else:
        log.mkdir(parents=True)
    return log


def _full_disk(tmp_path):
    """Environment in which no temporary folder can be made and no byte gets into a file.

    BASH_COMPAT=5.0: a here-document is a temporary file, as in the bash 3.2 that macOS ships.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _write_exec(bindir / "mktemp", "#!/bin/bash\nexit 1\n")
    limit = tmp_path / "full-disk"          # bash reads it before the script
    limit.write_text("trap '' XFSZ\nulimit -S -f 0\n")
    return {"PATH": f"{bindir}:{os.environ['PATH']}", "BASH_ENV": str(limit), "BASH_COMPAT": "5.0"}


class TestDataSweep:
    # Purge is allowlist-scoped: only the framework's own markers may be
    # removed, and only where the framework writes them, directly in data/.
    # Everything else under data/ is durable by default, however old —
    # including every .log name (a LevelDB-style 000003.log is live database
    # state, and a cron.log there is the bot's own file: no framework job
    # writes a log under data/).
    EPHEMERAL = [MARKER]
    # An events file is no longer the sweep's (F18 closure R2b-2): nothing
    # writes `data/events/*.jsonl` and nothing reads it, so a leftover is the
    # operator's archive — durable to this sweep, however old.
    # A backup is the bot's own, and it can be the only copy (#4148): it stays at
    # any depth, whatever stands before the ending. So does a file with a marker's
    # name in a folder where the framework writes none.
    BACKUPS = ["ledger.json.bak", "archive/2026/only-copy.bak", f"{MARKER}.bak"]
    DURABLE = ["scripts/audit-tracker.py", "ledger.json", "notes.md", "000003.log", "cron.log", "events/old.jsonl",
               f"scripts/{MARKER}", *BACKUPS]

    def _fleet_data(self, root):
        data = root / "local" / "f7" / "runtime" / "bots" / "b1" / "data"
        (data / "events").mkdir(parents=True)
        stale_mtime = time.time() - 40 * 86400
        for rel in self.EPHEMERAL + self.DURABLE:
            f = data / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("stale\n")
            os.utime(f, (stale_mtime, stale_mtime))
        for rel in ("events/fresh.jsonl", ".plane-rc-relay-fresh"):
            (data / rel).write_text("current\n")
        return data

    def test_composed_invocation_purges_old_ephemeral_keeps_fresh(self, tmp_path, *, scratch_plane_env):
        # The composed unit runs `data-sweep.sh --purge <fleet>` — flags
        # first, positional fleet name appended by the composer.
        root = tmp_path / "root"
        data = self._fleet_data(root)
        r = _run("data-sweep.sh", ["--purge", "f7"], root, tmp_path, scratch_plane_env=scratch_plane_env)
        assert r.returncode == 0, r.stderr
        for rel in self.EPHEMERAL:
            assert not (data / rel).exists(), f"{rel} should be purged"
        assert (data / "events" / "fresh.jsonl").exists()
        assert (data / ".plane-rc-relay-fresh").exists()

    def test_durable_files_survive_purge(self, tmp_path, *, scratch_plane_env):
        # The recurring incident: operational scripts/ledgers under data/
        # aged out and vanished. Durable files must survive any purge.
        root = tmp_path / "root"
        data = self._fleet_data(root)
        r = _run("data-sweep.sh", ["--purge", "f7"], root, tmp_path, scratch_plane_env=scratch_plane_env)
        assert r.returncode == 0, r.stderr
        for rel in self.DURABLE:
            assert (data / rel).exists(), f"{rel} must never be swept"

    def test_report_only_deletes_nothing(self, tmp_path, *, scratch_plane_env):
        root = tmp_path / "root"
        data = self._fleet_data(root)
        r = _run("data-sweep.sh", ["f7"], root, tmp_path, scratch_plane_env=scratch_plane_env)
        assert r.returncode == 0, r.stderr
        for rel in self.EPHEMERAL + self.DURABLE:
            assert (data / rel).exists()

    def test_days_override_spares_younger_files(self, tmp_path, *, scratch_plane_env):
        # Retention is fleet-overridable via the job's script line — prove
        # the flag the override carries actually widens the window.
        root = tmp_path / "root"
        data = self._fleet_data(root)
        r = _run("data-sweep.sh", ["--purge", "--days", "60", "f7"], root, tmp_path, scratch_plane_env=scratch_plane_env)
        assert r.returncode == 0, r.stderr
        for rel in self.EPHEMERAL:
            assert (data / rel).exists()
        assert ".bak" not in r.stdout           # the count of old backups has the same window

    @pytest.mark.parametrize("args", [["--purge"], []], ids=["purge", "report-only"])
    def test_old_backups_are_counted_and_stay(self, tmp_path, args, *, scratch_plane_env):
        """One line for a bot that has some: how many, and their size together, without a name. It is no error."""
        root = tmp_path / "root"
        data = self._fleet_data(root)
        big = data / "archive" / "two\nlines.bak"
        big.write_bytes(b"x" * 1536)
        os.utime(big, (0, 0))
        other = data.parent.parent / "b2" / "data"
        other.mkdir(parents=True)
        for folder in (data, other):
            (folder / "today.bak").write_text("current\n")
        r = _run("data-sweep.sh", [*args, "f7"], root, tmp_path, scratch_plane_env=scratch_plane_env, serve=True)
        assert r.returncode == 0, r.stdout + r.stderr
        assert [line for line in r.stdout.splitlines() if "kept" in line or "bak" in line] == [
            KEPT.format(len(self.BACKUPS) + 1, "1.5K", "")], r.stdout
        assert (root / "state" / "logs" / "data-sweep.log").read_text() == r.stdout
        for backup in (big, data / "today.bak", other / "today.bak", *(data / rel for rel in self.BACKUPS)):
            assert backup.exists(), f"{backup.name} was deleted"
        _one_script_error(root, "data-sweep.sh", None)

    def test_unknown_flag_still_rejected(self, tmp_path, *, scratch_plane_env):
        # Rejected at arg parse — no fixture needed.
        r = _run("data-sweep.sh", ["--bogus"], tmp_path / "root", tmp_path, scratch_plane_env=scratch_plane_env)
        assert r.returncode == 2

    @pytest.mark.parametrize("mode", [UNREADABLE, DELETE_FAILS, READABLE])
    def test_a_folder_it_cannot_sweep_in_full_is_named_and_the_sweep_goes_on(
            self, tmp_path, three_bots, mode, *, scratch_plane_env):
        """Bot c, after the bad one, is still swept; only then does the job fail. The sweep deletes in data/ itself
        only, so that is the folder where a delete can fail."""
        root, bots, locked = three_bots
        closed = locked.parent if mode == 0o500 else locked
        closed.chmod(mode)
        r = _run("data-sweep.sh", ["--purge", "f7"], root, tmp_path,
                 scratch_plane_env=scratch_plane_env, serve=True)
        closed.chmod(0o700)
        assert r.returncode == (0 if mode == 0o700 else 1), r.stdout + r.stderr

        def bot(name, files, backups, last="    purged 1 ephemeral files older than 30 days", more="", undone=()):
            return [rf"  {name}: {SIZE} \({files} files{more}\)", *undone, re.escape(KEPT.format(*backups, more)), last]

        reason = {0o000: "could not read b/data/locked",
                  0o500: "could not delete from b/data", 0o700: None}[mode]
        b = {0o000: bot("b", 3, (1, "6B"), more=", incomplete", undone=[f"    {reason}"]),
             0o500: bot("b", 6, (2, "12B"), f"    {reason}"),
             0o700: bot("b", 6, (2, "12B"))}[mode]
        expected = bot("a", 3, (1, "6B")) + b + bot("c", 3, (1, "6B"))
        lines = r.stdout.splitlines()[1:]
        assert len(lines) == len(expected), r.stdout
        for pattern, line in zip(expected, lines):
            assert re.fullmatch(pattern, line), r.stdout
        assert (root / "state" / "logs" / "data-sweep.log").read_text() == r.stdout
        assert _left(bots) == (["b"] if mode == 0o500 else [])
        _one_script_error(root, "data-sweep.sh", reason)

    def test_each_folder_is_named_once_and_every_reason_is_kept(
            self, tmp_path, three_bots, *, scratch_plane_env):
        if os.geteuid() == 0:
            pytest.skip("root ignores a folder's mode")
        root, bots, _ = three_bots
        data = bots / "b" / "data"
        (data / ".plane-rc-relay-second").touch()
        os.utime(data / ".plane-rc-relay-second", (0, 0))
        data.chmod(0o500)
        closed = bots / "c"
        closed.chmod(0o000)
        try:
            r = _run("data-sweep.sh", ["--purge", "f7"], root, tmp_path,
                     scratch_plane_env=scratch_plane_env, serve=True)
        finally:
            closed.chmod(0o700)
        assert r.returncode == 1, r.stdout + r.stderr
        assert r.stdout.count("    could not delete from b/data\n") == 1, r.stdout
        assert "  c: unknown\n    could not read c\n" in r.stdout
        _one_script_error(root, "data-sweep.sh",
                          "could not delete from b/data; could not read c")

    @pytest.mark.parametrize("search, left", [(MARKERS, ["b"]), (OLD_BACKUPS, [])], ids=["markers", "backups"])
    def test_a_search_that_fails_alone_still_fails_the_job(
            self, tmp_path, three_bots, search, left, *, scratch_plane_env):
        """The size scan reads everything; only the search for old markers fails, or the one for old backups, on bot b."""
        root, bots, _ = three_bots
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _write_exec(bindir / "find", f'#!/bin/bash\ncase "$1 $*" in */b/data*{search}*) exit 1 ;; esac\n'
                                     f'exec {shutil.which("find")} "$@"\n')
        r = _run("data-sweep.sh", ["--purge", "f7"], root, tmp_path,
                 {"PATH": f"{bindir}:{os.environ['PATH']}"},
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert r.returncode == 1, r.stdout + r.stderr
        assert _left(bots) == left
        _one_script_error(root, "data-sweep.sh", "could not read b/data")

    @pytest.mark.parametrize("end", ["exit 1", f'echo "find: x: {GONE}" >&2; kill -KILL $$'], ids=["fails", "killed"])
    def test_a_list_of_old_files_cut_short_never_deletes_a_file_to_keep(
            self, tmp_path, three_bots, end, *, scratch_plane_env):
        """The list for bot b ends inside one marker's name, where it is the name of another that still counts: as on
        a full disk, or in a search that is killed after it met a file that had just gone away."""
        root, bots, _ = three_bots
        fresh = bots / "b" / "data" / MARKER[:-1]
        fresh.touch()
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _write_exec(bindir / "find", f'#!/bin/bash\ncase "$1 $*" in */b/data*{MARKERS}*)\n'
                                     f'printf "%s\\0%s" "$1/{MARKER}" "$1/{fresh.name}"; {end} ;; esac\n'
                                     f'exec {shutil.which("find")} "$@"\n')
        r = _run("data-sweep.sh", ["--purge", "f7"], root, tmp_path,
                 {"PATH": f"{bindir}:{os.environ['PATH']}"},
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert r.returncode == 1, r.stdout + r.stderr
        assert fresh.exists()
        assert _left(bots) == []
        _one_script_error(root, "data-sweep.sh", "could not read b/data")

    def test_old_files_are_purged_when_a_list_of_them_does_not_fit_on_the_disk(
            self, tmp_path, three_bots, *, scratch_plane_env):
        """As on a full disk: `find` can write one block to a file. A pipe takes everything."""
        root, bots, _ = three_bots
        for n in range(40):
            old = bots / "b" / "data" / f".plane-rc-relay-{n:060}"
            old.touch()
            os.utime(old, (0, 0))
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _write_exec(bindir / "find", "#!/bin/bash\ntrap '' XFSZ\nulimit -f 1\n"
                                     f'exec {shutil.which("find")} "$@"\n')
        r = _run("data-sweep.sh", ["--purge", "f7"], root, tmp_path,
                 {"PATH": f"{bindir}:{os.environ['PATH']}"},
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert not list((bots / "b" / "data").glob(".plane-rc-relay-*")), r.stdout + r.stderr
        assert _left(bots) == []
        assert "    purged 41 ephemeral files older than 30 days\n" in r.stdout
        assert r.returncode == 0, r.stdout + r.stderr
        _one_script_error(root, "data-sweep.sh", None)

    def test_a_log_that_cannot_be_written_does_not_end_the_sweep(
            self, tmp_path, three_bots, *, scratch_plane_env):
        """A folder has the log's name, so no line gets into the log, as on a full disk."""
        root, bots, _ = three_bots
        log = root / "state" / "logs" / "data-sweep.log"
        log.mkdir(parents=True)
        r = _run("data-sweep.sh", ["--purge", "f7"], root, tmp_path,
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert _left(bots) == [], r.stdout + r.stderr
        assert r.returncode == 1, r.stdout + r.stderr
        _one_script_error(root, "data-sweep.sh", f"could not write {log}")

    def test_the_purge_runs_with_no_free_disk_space(self, tmp_path, three_bots, *, scratch_plane_env):
        root, bots, _ = three_bots
        r = _run("data-sweep.sh", ["--purge", "f7"], root, tmp_path, _full_disk(tmp_path),
                 scratch_plane_env=scratch_plane_env)
        assert _left(bots) == [], r.stdout + r.stderr
        assert r.returncode == 1, r.stdout + r.stderr          # its log got no line

    def test_a_failed_delete_that_leaves_no_file_behind_still_fails_the_job(
            self, tmp_path, three_bots, *, scratch_plane_env):
        root, _, _ = three_bots
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _write_exec(bindir / "rm", '#!/bin/bash\n/bin/rm "$@"\ncase "$*" in */b/data/*) exit 1 ;; esac\n')
        r = _run("data-sweep.sh", ["--purge", "f7"], root, tmp_path,
                 {"PATH": f"{bindir}:{os.environ['PATH']}"},
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert r.returncode == 1, r.stdout + r.stderr
        _one_script_error(root, "data-sweep.sh", "could not delete from b/data")

    @NOT_ROOT
    @pytest.mark.parametrize("script, args", [("data-sweep.sh", ["--purge", "f7"]),
                                              ("disk-monitor.sh", ["--threshold", "100"])])
    @pytest.mark.parametrize("closed", ["b", "."])
    def test_a_closed_bot_or_bots_folder_fails_the_job(
            self, tmp_path, three_bots, script, args, closed, *, scratch_plane_env):
        root, bots, _ = three_bots
        (bots / closed).chmod(0o000)
        try:
            r = _run(script, args, root, tmp_path, scratch_plane_env=scratch_plane_env, serve=True)
        finally:
            (bots / closed).chmod(0o700)
        assert r.returncode == 1, r.stdout + r.stderr
        name = str(bots) if closed == "." else closed
        verb = "could not read" if script == "data-sweep.sh" else "could not read in full:"
        _one_script_error(root, script, f"{verb} {name}")
        log = (root / "state" / "logs" / script.replace(".sh", ".log")).read_text()
        assert name in log
        assert closed == "." or re.search(r"^  c", log, re.M), log      # and the next bot

    @pytest.mark.parametrize("says", [GONE, DENIED], ids=["gone", "denied"])
    @pytest.mark.parametrize("tool, only_for", [("du", "*"), ("find", "*-mtime*"), ("find", "*")],
                             ids=["size", "old-files", "every-search"])
    def test_a_file_that_goes_away_during_the_scan_is_no_failure(
            self, tmp_path, three_bots, tool, only_for, says, *, scratch_plane_env):
        """A bot that works deletes files all the time. Anything else that was not read still fails the job."""
        root, bots, _ = three_bots
        r = _run("data-sweep.sh", ["--purge", "f7"], root, tmp_path, _complains(tmp_path, tool, says, only_for),
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert r.returncode == (0 if says == GONE else 1), r.stdout + r.stderr
        assert _left(bots) == []
        assert ("files, incomplete)" in r.stdout) == (says == DENIED and only_for == "*"), r.stdout
        assert ("together, incomplete;" in r.stdout) == (says == DENIED and tool == "find"), r.stdout
        _one_script_error(root, "data-sweep.sh", None if says == GONE else
                          "could not read a/data; could not read b/data; could not read c/data")

    def test_a_size_that_cannot_be_read_at_all_says_unknown(self, tmp_path, *, scratch_plane_env):
        root = tmp_path / "root"
        self._fleet_data(root)
        r = _run("data-sweep.sh", ["f7"], root, tmp_path, _silent_du(tmp_path),
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert r.returncode == 1, r.stdout + r.stderr
        assert re.search(r"^  b1: unknown \(\d+ files, incomplete\)\n    could not read b1/data$",
                         r.stdout, re.M), r.stdout
        _one_script_error(root, "data-sweep.sh", "could not read b1/data")


class TestDiskMonitor:
    def test_high_usage_raises_disk_high_signal(self, tmp_path, *, scratch_plane_env):
        # --threshold 1 makes any real disk exceed it deterministically.
        root = _signal_root(tmp_path)
        r = _run("disk-monitor.sh", ["--threshold", "1"], root, tmp_path,
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert r.returncode == 0, r.stderr
        assert '"type":"disk_high"' in _events(root)
        cap = _captured(tmp_path)
        assert "FLEET ALERT [disk_high]" in cap
        assert "disk usage" in cap

    @pytest.mark.parametrize("in_the_way", ["disk-monitor.log", "logs"])
    def test_the_alert_goes_out_when_the_log_cannot_be_written(self, tmp_path, in_the_way, *, scratch_plane_env):
        root = _signal_root(tmp_path)
        log = _blocked_log(root, "disk-monitor.log", in_the_way)
        r = _run("disk-monitor.sh", ["--threshold", "1"], root, tmp_path,
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert "FLEET ALERT [disk_high]" in _captured(tmp_path), r.stdout + r.stderr
        assert r.returncode == 1, r.stdout + r.stderr
        _one_script_error(root, "disk-monitor.sh", f"could not write {log}")

    def test_the_alert_reaches_telegram_with_no_free_disk_space(self, tmp_path, *, scratch_plane_env):
        """The real tg-post.sh sends."""
        root = _signal_root(tmp_path, bots_at="local/eng/runtime/bots")
        _native_fixture(tmp_path, "tg-post.sh")
        channel = tmp_path / "channel"
        channel.mkdir()
        (channel / ".env").write_text("TELEGRAM_BOT_TOKEN=8888888:AAAAAAAAAAAAAAAAAAAA\n")
        with (root / "local/eng/runtime/bots/tbot/bot.conf").open("a") as conf:
            conf.write(f'export TELEGRAM_STATE_DIR="{channel}"\n')
        env = _full_disk(tmp_path)
        _write_exec(tmp_path / "bin" / "curl",
                    '#!/bin/bash\nulimit -S -f unlimited\nprintf "%s\\n" "$@" >> "$TG_CAPTURE"\n'
                    "echo '{\"ok\":true}'\n")
        r = _run("disk-monitor.sh", ["--threshold", "1"], root, tmp_path, env, scratch_plane_env=scratch_plane_env)
        assert "text=FLEET ALERT [disk_high]" in _captured(tmp_path), r.stdout + r.stderr
        assert r.returncode == 1, r.stdout + r.stderr          # its log got no line

    def test_the_alert_is_sent_in_the_managers_pane_with_no_free_disk_space(self, tmp_path, *, scratch_plane_env):
        """A real tmux pane: the alert's line is typed and sent, and the input box is empty afterwards. The pane is
        enough, so the next look sends nothing.

        BASH_COMPAT=5.0: a here-string is a temporary file, as in the bash 3.2 that macOS ships.
        """
        root = _signal_root(tmp_path, bots_at="local/eng/runtime/bots")
        full = tmp_path / "full-disk"          # bash reads it before the script
        full.write_text("trap '' XFSZ\nulimit -S -f 0\n")
        with _private_recipient("-disk-") as (native, _, log, manager, _):
            with (root / "local/eng/runtime/bots/tbot/bot.conf").open("a") as conf:
                conf.write(f'export MANAGER_TMUX="{manager.session}"\nexport MANAGER_TMUX_SOCKET="{manager.socket}"\n')
            runs = [_run("disk-monitor.sh", ["--threshold", "1"], root, tmp_path,
                         {"BASH_ENV": str(full), "BASH_COMPAT": "5.0", "TMUX_TMPDIR": str(manager.tmux_tmpdir)},
                         scratch_plane_env=scratch_plane_env) for _ in range(2)]
            box = native("capture-pane", "-t", manager.session, "-p").stdout
            sent = log.read_text() if log.exists() else ""
        assert re.fullmatch(r"\[FLEET-ALERT\] disk_high: disk usage at \d+% on / .*\n", sent), runs[0].stderr + box
        assert box.split()[-1] == ">", box          # nothing stands after the prompt sign
        assert ["ALERT-DELIVERY-FAILED disk_high" in r.stderr for r in runs] == [True, False]      # Telegram's part
        assert [r.returncode for r in runs] == [1, 1], runs          # the log got no line

    def test_ok_usage_is_silent(self, tmp_path, *, scratch_plane_env):
        root = _signal_root(tmp_path)
        r = _run("disk-monitor.sh", ["--threshold", "100"], root, tmp_path,
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert r.returncode == 0, r.stderr
        assert _captured(tmp_path) == ""
        assert "disk_high" not in _events(root)

    def test_fleetless_reports_bot_data_sizes_across_fleets(self, tmp_path, *, scratch_plane_env):
        # Host jobs run fleet-less; the sizes report must still find bots
        # under local/*/runtime/bots.
        root = _signal_root(tmp_path, bots_at="local/eng/runtime/bots")
        data = root / "local" / "eng" / "runtime" / "bots" / "tbot" / "data"
        data.mkdir(parents=True)
        (data / "x").write_text("x\n")
        r = _run("disk-monitor.sh", ["--threshold", "100"], root, tmp_path, scratch_plane_env=scratch_plane_env)
        assert r.returncode == 0, r.stderr
        log = (root / "state" / "logs" / "disk-monitor.log").read_text()
        assert "tbot/data:" in log

    @pytest.mark.parametrize("mode", [UNREADABLE, READABLE])
    def test_a_partly_unreadable_folder_is_marked_and_the_report_goes_on(
            self, tmp_path, three_bots, mode, *, scratch_plane_env):
        root, _, locked = three_bots
        locked.chmod(mode)
        r = _run("disk-monitor.sh", ["--threshold", "100"], root, tmp_path,
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert r.returncode == (1 if mode == 0o000 else 0), r.stderr
        log = (root / "state" / "logs" / "disk-monitor.log").read_text()
        lines = [line for line in log.splitlines() if "/data:" in line]
        mark = r" \(incomplete\)" if mode == 0o000 else ""
        expected = [rf"  a/data: {SIZE}", rf"  b/data: {SIZE}{mark}", rf"  c/data: {SIZE}"]
        assert len(lines) == len(expected), log
        for pattern, line in zip(expected, lines):
            assert re.fullmatch(pattern, line), log
        _one_script_error(root, "disk-monitor.sh",
                          "could not read in full: b/data" if mode == 0o000 else None)
        assert "disk_high" not in _events(root)

    def test_a_size_that_cannot_be_read_at_all_says_unknown(self, tmp_path, *, scratch_plane_env):
        root = _signal_root(tmp_path, bots_at="local/eng/runtime/bots")
        (root / "local" / "eng" / "runtime" / "bots" / "tbot" / "data").mkdir()
        r = _run("disk-monitor.sh", ["--threshold", "100"], root, tmp_path, _silent_du(tmp_path),
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert r.returncode == 1, r.stderr
        log = (root / "state" / "logs" / "disk-monitor.log").read_text()
        assert "  tbot/data: unknown (incomplete)\n" in log
        _one_script_error(root, "disk-monitor.sh", "could not read in full: tbot/data")


    @pytest.mark.parametrize("says", [GONE, DENIED, f"{GONE}\ndu: cannot read '/x/data/b': {DENIED}",
                                      f"{GONE}\ndu: fts_read failed: /x/data: {GONE}"],
                             ids=["gone", "denied", "both", "gave-up"])
    def test_a_file_that_goes_away_while_it_is_measured_is_no_failure(
            self, tmp_path, three_bots, says, *, scratch_plane_env):
        """A bot that works deletes files all the time. Anything else that was not read still fails the job (#3981)."""
        root, _, _ = three_bots
        r = _run("disk-monitor.sh", ["--threshold", "100"], root, tmp_path, _complains(tmp_path, "du", says),
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert r.returncode == (0 if says == GONE else 1), r.stdout + r.stderr
        log = (root / "state" / "logs" / "disk-monitor.log").read_text()
        mark = "" if says == GONE else r" \(incomplete\)"
        assert re.findall(rf"^  (.)/data: {SIZE}{mark}$", log, re.M) == ["a", "b", "c"], log
        _one_script_error(root, "disk-monitor.sh",
                          None if says == GONE else "could not read in full: a/data, b/data, c/data")

    @pytest.mark.parametrize("command", ['du -sh "$1" "$1/gone"', 'find "$1" "$1/gone" -type f'], ids=["du", "find"])
    @pytest.mark.parametrize("folder, ends", [("here", 0), ("away", 1)])
    def test_the_computers_own_tools_name_a_file_that_is_gone(self, tmp_path, command, folder, ends):
        """Their real words, on Linux and on a Mac. A folder that is itself gone stays a failure."""
        (tmp_path / "here").mkdir()
        (tmp_path / "here" / "a").write_text("a\n")
        r = _source_lib_common(tmp_path, f'set -- "{tmp_path / folder}"; read_changing_folder "$1" {command}',
                               os.environ["PATH"])
        assert r.returncode == ends and r.stderr == "", r.stdout + r.stderr
        assert (str(tmp_path / "here") in r.stdout) == (ends == 0)

    @pytest.mark.parametrize("says, end, ends", [
        ("du: x", "kill -KILL $$", 137), ("du: fts_read failed: x", "exit 1", 1), ("find: fts_read", "exit 1", 1),
        ("find: failed to read file names from file system at or below x", "exit 1", 1),
    ], ids=["killed", "du-gave-up", "bsd-gave-up", "find-gave-up"])
    def test_a_command_that_did_not_reach_its_end_did_not_read_the_folder(self, tmp_path, says, end, ends):
        """Killed, or it gave up its walk: that a file was gone is then not all that happened."""
        r = _source_lib_common(tmp_path, f'read_changing_folder "{tmp_path}" sh -c \'echo "{says}: {GONE}" >&2; '
                                         f"{end}'", os.environ["PATH"])
        assert r.returncode == ends, r.stdout + r.stderr


class TestFleetMemoryCheck:
    def test_pressure_raises_memory_high_signal(self, tmp_path, *, scratch_plane_env):
        # --threshold 1 → reserve floor 99% of RAM → any real host is
        # "below reserve" deterministically.
        root = _signal_root(tmp_path)
        r = _run("fleet-memory-check.sh", ["--threshold", "1"], root, tmp_path,
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert r.returncode == 0, r.stderr
        assert '"type":"memory_high"' in _events(root)
        assert "FLEET ALERT [memory_high]" in _captured(tmp_path)

    def test_ok_is_silent_and_exits_zero(self, tmp_path, *, scratch_plane_env):
        root = _signal_root(tmp_path)
        r = _run("fleet-memory-check.sh", ["--threshold", "99"], root, tmp_path,
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert r.returncode == 0, r.stderr
        assert _captured(tmp_path) == ""
        assert "memory_high" not in _events(root)

    def test_the_alert_goes_out_before_the_report(self, tmp_path, *, scratch_plane_env):
        """The report asks every bot's tmux server, and that can take long while memory is short."""
        root = _signal_root(tmp_path, bots_at="local/eng/runtime/bots")
        log = root / "state" / "logs" / "fleet-memory-check.log"
        _write_exec(tmp_path / "native" / "tg-post.sh",
                    TG_STUB + f'[ ! -s "{log}" ] || echo "after the report" >> "$TG_CAPTURE"\n')
        r = _run("fleet-memory-check.sh", ["--threshold", "1"], root, tmp_path,
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert r.returncode == 0, r.stderr
        assert "FLEET ALERT [memory_high]" in _captured(tmp_path)
        assert "after the report" not in _captured(tmp_path)
        report = log.read_text()
        assert re.search(r"^    tbot +\d+ MB", report, re.M), report
        assert " ALERT — available RAM " in report

    @pytest.mark.parametrize("threshold, in_the_way", [
        ("1", "fleet-memory-check.log"), ("1", "logs"), ("99", "fleet-memory-check.log")])
    def test_a_log_that_cannot_be_written_keeps_no_alert_back_and_fails_the_job(
            self, tmp_path, threshold, in_the_way, *, scratch_plane_env):
        root = _signal_root(tmp_path)
        log = _blocked_log(root, "fleet-memory-check.log", in_the_way)
        r = _run("fleet-memory-check.sh", ["--threshold", threshold], root, tmp_path,
                 scratch_plane_env=scratch_plane_env, serve=True)
        assert ("FLEET ALERT [memory_high]" in _captured(tmp_path)) == (threshold == "1"), r.stdout + r.stderr
        assert r.returncode == 1, r.stdout + r.stderr
        _one_script_error(root, "fleet-memory-check.sh", f"could not write {log}")

    def test_the_alert_goes_out_with_no_free_disk_space(self, tmp_path, *, scratch_plane_env):
        root = _signal_root(tmp_path)
        _write_exec(tmp_path / "native" / "tg-post.sh",          # it has to write down what it is given
                    TG_STUB.replace("\n", "\nulimit -S -f unlimited\n", 1))
        r = _run("fleet-memory-check.sh", ["--threshold", "1"], root, tmp_path, _full_disk(tmp_path),
                 scratch_plane_env=scratch_plane_env)
        assert "FLEET ALERT [memory_high]" in _captured(tmp_path), r.stdout + r.stderr
        assert r.returncode == 1, r.stdout + r.stderr          # its log got no line


class TestReloadFleetRefreshesOnlyPlugins:
    """What the bots' MCP servers start from is another job's (`connector-copies`)."""

    def _harness(self, tmp_path, plugins=("somepkg@Somewhere",)):
        root = tmp_path / "root"
        libdir = root / "lib"
        libdir.mkdir(parents=True)
        # supervisor.sh is a required sibling: lib-common.sh unconditionally
        # sources it from its own directory (#1573 task 6).
        for script in ("reload-fleet.sh", "lib-common.sh", "supervisor.sh", "cli-context.sh"):
            with open(os.path.join(LIB, script)) as f:
                content = f.read()
            _write_exec(str(libdir / script), content)
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _write_exec(str(bindir / "claude"), '#!/bin/bash\necho "claude $*" >> "$CALL_LOG"\nexit 0\n')
        _write_exec(str(bindir / "claudlobby"), '#!/bin/bash\necho "claudlobby $*" >> "$CALL_LOG"\nexit 1\n')
        # Plugin scope is supplied by the selected plan, not bot.conf.
        bot = root / "runtime" / "bots" / "tbot"
        bot.mkdir(parents=True)
        (bot / "bot.conf").write_text('export BOT_SERVICE="test-tbot"\n')
        env = _scrubbed_env(
            CLAUDLOBBY_ROOT=str(root),
            CLAUDLOBBY_CLI=str(bindir / "claudlobby"),
            CLAUDLOBBY_NATIVE_DIR=str(libdir),
            CLAUDLOBBY_INSTALLATION=str(tmp_path / "installation"),
            CLAUDLOBBY_NATIVE_ADMITTED="1",
            CLAUDLOBBY_FLEET="test",
            CALL_LOG=str(tmp_path / "calls.log"),
            PATH=f"{bindir}:{os.environ['PATH']}",
            TMUX_TMPDIR=str(tmp_path / "no-tmux"),
        )
        return root, env, plugins

    def _run_reload(self, root, env, plugins):
        r = subprocess.run(
            ["bash", str(root / "lib" / "reload-fleet.sh"), "--admitted-runtime",
             "--fleet", "test", "--bots-dir", str(root / "runtime/bots"), "--bot", "tbot",
             *(part for plugin in plugins for part in ("--plugin", plugin))],
            env=env,
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stderr + r.stdout

    def _calls(self, tmp_path):
        log = tmp_path / "calls.log"
        return log.read_text() if log.exists() else ""

    def test_a_reload_downloads_nothing_for_the_mcp_servers(self, tmp_path):
        root, env, plugins = self._harness(tmp_path)
        self._run_reload(root, env, plugins)
        calls = self._calls(tmp_path)
        assert "claude plugin update" in calls and "claudlobby" not in calls
        log = (root / "state/reload-fleet.log").read_text()
        assert "plugin refresh OK" in log and "MCP" not in log
        assert not list((root / "state/reload-fleet.inflight").iterdir())

    def test_selected_plugin_arguments_stay_separate(self, tmp_path):
        root, env, plugins = self._harness(tmp_path, plugins=("alpha@Src", "beta@Src"))
        self._run_reload(root, env, plugins)
        calls = self._calls(tmp_path)
        assert "claude plugin update --scope user alpha@Src" in calls
        assert "claude plugin update --scope user beta@Src" in calls


def _source_lib_common(tmp_path, snippet, path, **extra_env):
    """Run `snippet` in a bash shell that has sourced lib-common with an exact
    PATH — the only way to assert on tool resolution the way a timer sees it."""
    return subprocess.run(
        ["bash", "-c", f'. "{LIB}/lib-common.sh"\n{snippet}'],
        env=_scrubbed_env(
            CLAUDLOBBY_ROOT=str(tmp_path / "clroot"), PATH=path, **extra_env
        ),
        capture_output=True,
        text=True,
        timeout=10,
    )


def _venv_stub(tmp_path, body="#!/bin/bash\necho venv\n"):
    """An unselected data-root venv lookalike, never an implicit CLI choice."""
    venv_bin = tmp_path / "clroot" / ".venv" / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    _write_exec(str(venv_bin / "claudlobby"), body)
    return venv_bin


class TestOwnToolPath:
    """#805: systemd/launchd hand a script a minimal PATH, so a timer-invoked
    script must add actual tool prefixes; Claudlobby has an explicit selection."""

    MINIMAL = "/usr/bin:/bin:/usr/sbin:/sbin"

    def test_resolves_a_tool_a_minimal_path_cannot_see(self, tmp_path, sysbin_excluding):
        """User tools resolve, while a data-root venv cannot select the CLI."""
        _venv_stub(tmp_path)
        home = tmp_path / "home"
        prefix = home / ".local" / "bin"
        prefix.mkdir(parents=True)
        _write_exec(prefix / "claude", "#!/bin/bash\necho tool\n")
        selected = tmp_path / "selected-cli"
        _write_exec(selected, "#!/bin/bash\necho selected\n")
        r = _source_lib_common(
            tmp_path,
            "command -v claude >/dev/null 2>&1 && echo BEFORE_FOUND || echo BEFORE_MISSING\n"
            "own_tool_path\n"
            "command -v claude\n"
            "command -v claudlobby >/dev/null 2>&1 || echo NO_AMBIENT_CLI\n"
            "claudlobby_cli",
            str(sysbin_excluding("claude", "claudlobby")), HOME=str(home), CLAUDLOBBY_CLI=str(selected),
            CLAUDLOBBY_TOOL_PREFIXES=str(prefix),
        )
        assert r.returncode == 0, r.stderr
        assert "BEFORE_MISSING" in r.stdout, r.stdout
        assert str(prefix / "claude") in r.stdout, r.stdout + r.stderr
        assert "NO_AMBIENT_CLI" in r.stdout and r.stdout.endswith("selected\n")

    def test_appends_so_it_never_shadows_the_callers_path(self, tmp_path):
        """APPEND, not prepend. An operator-pinned (or test-stubbed) binary must
        keep winning: prepending would silently re-point a job at a shadow user
        copy while the fleet runs the system one — the #635 failure class."""
        home = tmp_path / "home"
        prefix = home / ".local" / "bin"
        prefix.mkdir(parents=True)
        _write_exec(prefix / "claude", "#!/bin/bash\necho fallback\n")
        pinned = tmp_path / "pinned"
        pinned.mkdir()
        _write_exec(str(pinned / "claude"), "#!/bin/bash\necho pinned\n")
        r = _source_lib_common(
            tmp_path, "own_tool_path\ncommand -v claude", f"{pinned}:{self.MINIMAL}",
            HOME=str(home),
        )
        assert str(pinned / "claude") in r.stdout, r.stdout
        assert str(prefix) not in r.stdout.strip().splitlines()[-1]

    def test_is_idempotent(self, tmp_path):
        """keepalive-style repeat invocation must not grow PATH without bound."""
        r = _source_lib_common(
            tmp_path,
            'own_tool_path; a="$PATH"; own_tool_path; own_tool_path\n'
            '[ "$a" = "$PATH" ] && echo STABLE || echo GREW',
            self.MINIMAL,
        )
        assert "STABLE" in r.stdout, r.stdout


class TestClaudlobbyCli:
    """The composed entrypoint wins; ambient installs cannot substitute for it."""

    def test_executes_selected_cli_with_arguments_despite_stale_path(self, tmp_path):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _write_exec(str(bindir / "claudlobby"), '#!/bin/bash\necho STALE; exit 99\n')
        selected = tmp_path / "selected cli"
        _write_exec(str(selected), '#!/bin/bash\nprintf "ARG:%s\\n" "$@"\nexit 23\n')
        r = _source_lib_common(
            tmp_path, "claudlobby_cli --fleet 'example fleet' generate",
            f"{bindir}:/usr/bin:/bin", CLAUDLOBBY_CLI=str(selected),
        )
        assert r.returncode == 23, r.stderr
        assert r.stdout.splitlines() == ["ARG:--fleet", "ARG:example fleet", "ARG:generate"]

    @pytest.mark.parametrize("selection", ["unset", "relative", "missing", "nonexecutable"])
    def test_invalid_selection_refuses_even_with_a_stale_cli(self, tmp_path, selection):
        bindir = _venv_stub(tmp_path, '#!/bin/bash\necho STALE; exit 99\n')
        not_executable = tmp_path / "not-executable"
        not_executable.write_text("#!/bin/bash\necho MUST-NOT-RUN\n")
        extra = {}
        if selection != "unset":
            extra["CLAUDLOBBY_CLI"] = {
                "relative": "claudlobby",
                "missing": str(tmp_path / "missing-cli"),
                "nonexecutable": str(not_executable),
            }[selection]
        r = _source_lib_common(
            tmp_path, "claudlobby_cli generate", f"{bindir}:/usr/bin:/bin", **extra
        )
        assert r.returncode == 127
        assert "CLAUDLOBBY_CLI" in r.stderr, r.stderr
        assert r.stdout == ""


class TestReloadFailureReasonIsTheRealError:
    """#805: the alert said `claude plugin update failed: example-skills@...`,
    which reads as a broken plugin. The plugin was fine — `claude` was not on
    the PATH. The reason must carry what actually failed, not the last command
    name; that misdirection is what cost the triage."""

    def _harness(self, tmp_path, claude_body=None, sysbin=None, **env_extra):
        """claude_body=None omits the `claude` stub entirely — the literal #805
        state, where the tool is absent rather than merely failing.

        `sysbin` replaces the real system bin dirs on the harness PATH. Omitting
        a stub is only half of "the tool is absent": the system dirs below still
        resolve whatever the host installed there, so a test asserting absence
        MUST pass a mirror that excludes the tool (see the sysbin_excluding
        fixture). Tests that write their own stub shadow the host copy from
        `bindir` and do not need one."""
        root = tmp_path / "root"
        libdir = root / "lib"
        libdir.mkdir(parents=True)
        (root / "standalone").symlink_to(Path(LIB).parent / "standalone", target_is_directory=True)
        # supervisor.sh is a required sibling: lib-common.sh unconditionally
        # sources it from its own directory (#1573 task 6).
        for script in ("reload-fleet.sh", "lib-common.sh", "supervisor.sh", "cli-context.sh"):
            with open(os.path.join(LIB, script)) as f:
                _write_exec(str(libdir / script), f.read())
        _write_exec(str(libdir / "tg-post.sh"), TG_STUB)
        bindir = tmp_path / "bin"
        bindir.mkdir()
        if claude_body is not None:
            _write_exec(str(bindir / "claude"), claude_body)
        _write_exec(str(bindir / "claudlobby"), "#!/bin/bash\nexit 0\n")
        bot = root / "runtime" / "bots" / "tbot"
        bot.mkdir(parents=True)
        (bot / "bot.conf").write_text(
            'export BOT_SERVICE="test-tbot"\n'
            'export TELEGRAM_GROUP_CHAT_ID="-100123"\n'
        )
        r = subprocess.run(
            ["bash", str(libdir / "reload-fleet.sh"), "--admitted-runtime",
             "--fleet", "test", "--bots-dir", str(root / "runtime/bots"),
             "--bot", "tbot", "--plugin", "alpha@Src"],
            env=_scrubbed_env(
                CLAUDLOBBY_ROOT=str(root),
                CLAUDLOBBY_CLI=str(bindir / "claudlobby"),
                CLAUDLOBBY_NATIVE_DIR=str(libdir),
                CLAUDLOBBY_INSTALLATION=str(tmp_path / "installation"),
                CLAUDLOBBY_NATIVE_ADMITTED="1",
                CLAUDLOBBY_FLEET="test",
                PATH=f"{bindir}:{sysbin or '/usr/bin:/bin:/usr/sbin:/sbin'}",
               TG_CAPTURE=str(tmp_path / "tg-capture"),
                TMUX_TMPDIR=str(tmp_path / "no-tmux"),
                **env_extra,
            ),
            capture_output=True,
            text=True,
        )
        log = root / "state" / "reload-fleet.log"
        return r, (log.read_text() if log.exists() else "")

    def _reason(self, log):
        lines = [ln for ln in log.splitlines() if "reload_failed:" in ln]
        assert lines, log
        return lines[0]

    def test_reason_carries_exit_code_and_the_commands_own_error(self, tmp_path):
        r, log = self._harness(
            tmp_path,
            '#!/bin/bash\necho "Plugin \\"alpha\\" not found" >&2\nexit 3\n',
        )
        assert r.returncode == 1
        reason = self._reason(log)
        assert "exit 3" in reason, reason
        assert 'Plugin "alpha" not found' in reason, reason

    def test_command_not_found_is_reported_as_a_path_fault(self, tmp_path):
        """The #805 signature: exit 127 must name the command and the PATH it
        was not found on, not blame the plugin."""
        r, log = self._harness(
            tmp_path, '#!/bin/bash\necho "claude: command not found" >&2\nexit 127\n'
        )
        assert r.returncode == 1
        reason = self._reason(log)
        assert "exit 127" in reason, reason
        assert "claude not found on PATH=" in reason, reason

    def test_a_long_line_with_control_bytes_reaches_the_chat_cut_and_cleaned(self, tmp_path):
        """#3107: a failed update's last line can be any length and carry control
        bytes, and Telegram refuses a message over 4,096 characters. The reason
        keeps the first 300 bytes of the line, cleaned as the manager's pane
        cleans text, in the log and in the alert."""
        r, log = self._harness(
            tmp_path,
            '#!/bin/bash\nprintf "\\033[31mError:\\033[0m\\t%05000d\\r\\n" 0 >&2\nexit 1\n',
        )
        assert r.returncode == 1
        reason = "claude plugin update alpha@Src failed (exit 1): Error: " + "0" * 293
        assert self._reason(log).split(" ", 1)[1] == f"reload_failed: {reason}"
        sent = (tmp_path / "tg-capture").read_bytes().decode().rstrip("\n").split("\n")
        texts = [line.split("|", 2)[2] for line in sent]
        assert texts == [f"FLEET ALERT [reload_failed]: {reason}"]
        assert len(texts[0]) <= 4096

    def test_absent_claude_names_the_tool_not_the_plugin(
        self, tmp_path, sysbin_excluding
    ):
        """The literal #805 case: no `claude` anywhere. The preflight must fail
        on the missing TOOL, so the alert is actionable — the old code blamed
        whichever plugin the loop happened to reach first.

        Absence has to be built, on both halves of the PATH: `sysbin` mirrors the
        system dirs without `claude` (a host with Claude Code at /usr/bin/claude
        otherwise satisfies the preflight and this test never runs its branch),
        and CLAUDLOBBY_TOOL_PREFIXES pins own_tool_path's fallback list empty so
        it cannot append a prefix that puts the tool back."""
        r, log = self._harness(
            tmp_path,
            claude_body=None,
            sysbin=sysbin_excluding("claude"),
            CLAUDLOBBY_TOOL_PREFIXES="",
        )
        assert r.returncode == 1
        reason = self._reason(log)
        assert "claude not found" in reason, reason
        assert "alpha@Src" not in reason, reason  # must NOT blame the plugin
