"""fleet-pulse assignment alerts: overdue pages (#2457) and idle workers (#1024).

An assignment past its deadline with no terminal linked report pages its bot's
manager once. The page stands while the assignment stays open and past due:
the progress grace taking it off the overdue list and then lapsing, a manager
restart and the passage of time are no new fact about it, so none of them
pages it again (`task recheck` re-asks the manager about a task past its
deadline once a day). Another assignment past its deadline is a new fact and
pages, naming that assignment. A row the reader defers is past due and not
overdue, and the sweep pages it only once it is overdue: one inside the
progress grace pages when the grace lapses, and one past the expiry cap or
orphaned by its worker's restart never pages. A page no manager session took
records nothing, so it goes out once a manager is there, and a reader that
cannot answer changes nothing.

Each case drives the REAL sweep (the repo's claudlobby/_runtime_scripts/,
linked file by file) and the REAL matcher over a throwaway plane. The manager
is the stand-in input box in tmux, which logs each line it is submitted; the
workers have live sessions, so the sweep raises nothing else about them.
Stand-ins: tg-post.sh, plane-lookup.py (no escalation to read) and systemctl.
The expiry, respawn and idle-worker cases check events committed to a private Plane.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.conftest import _write_exec, constructed_env, load_lib_module
from tests.plane_fixtures import F, FLEET_YAML, REPO, _deadline_changed, _live_dispatch, _report, plane_root
from tests.test_fleet_pulse_usage_limit import _events
from tests.test_plane_events_door import _serving

LIB = REPO / "claudlobby/_runtime_scripts"
BOX = REPO / "tests/fixtures/input-box-stub.py"
pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="fleet-pulse needs tmux")
STUBS = {
    "tg-post.sh": "#!/bin/bash\nexit 0\n",
    "plane-lookup.py": "import sys\nsys.exit(0)\n",
}
REFUSING = ('import sys\nprint("dispatch-overdue: --all: the plane is UNREACHABLE (stub)",'
            " file=sys.stderr)\nsys.exit(3)\n")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


class Fleet:
    """Fleet f: workers w1 and w2, their manager a stand-in box in tmux, and
    the plane the real matcher reads."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.root = plane_root(tmp)
        (self.root / "home").mkdir()
        fleet_dir = self.root / "local" / F
        fleet_dir.mkdir(parents=True)
        (fleet_dir / "fleet.yaml").write_text(FLEET_YAML)
        # a short path: a tmux socket's path is limited to about 100 bytes
        self.tmux = Path(tempfile.mkdtemp(prefix="t2457-", dir="/tmp"))
        self.tmux_env = {**os.environ, "TMUX_TMPDIR": str(self.tmux)}
        self.bin = tmp / "bin"
        self.bin.mkdir()
        _write_exec(self.bin / "systemctl", "#!/bin/sh\nexit 3\n")
        self.proc = tmp / "proc"
        self.proc.mkdir()
        self.lib = self.pulse_lib(tmp / "lib")
        self.managers = 0
        self.bots = fleet_dir / "runtime" / "bots"
        for bot in ("w1", "w2"):
            bot_dir = self.bots / bot
            (bot_dir / "data").mkdir(parents=True)
            (bot_dir / "bot.conf").write_text(
                f"BOT_NAME={bot}\nBOT_ID={bot}\nFLEET_NAME={F}\nTMUX_SOCKET=t2457-{bot}\n"
                "MANAGER_TMUX=mgr\nMANAGER_TMUX_SOCKET=t2457-mgr\n")
            r = self.tmux_cmd("-L", f"t2457-{bot}", "new-session", "-d", "-s", bot, "sleep 3600")
            assert r.returncode == 0, r.stderr

    def pulse_lib(self, lib: Path, **extra: str) -> Path:
        """The repo's runtime scripts, linked file by file, with the stand-ins."""
        lib.mkdir()
        stubs = {**STUBS, **extra}
        for f in LIB.iterdir():
            if f.name not in stubs:
                (lib / f.name).symlink_to(f)
        for name, body in stubs.items():
            _write_exec(lib / name, body)
        return lib

    def tmux_cmd(self, *argv):
        return subprocess.run(["tmux", *argv], env=self.tmux_env, capture_output=True, text=True, timeout=30)

    def _box(self, script: str):
        return subprocess.run(["bash", "-c", f". {shlex.quote(str(LIB / 'lib-common.sh'))} && {script}"],
                              env=self.tmux_env, capture_output=True, text=True, timeout=120)

    def start_manager(self) -> Path:
        """A new manager session; returns the log of the lines it is submitted."""
        self.managers += 1
        log = self.tmp / f"manager-{self.managers}.log"
        log.touch()
        box = f"{shlex.quote(sys.executable)} {shlex.quote(str(BOX))} --log {shlex.quote(str(log))}"
        r = self._box(f"harness_box_up t2457-mgr mgr {shlex.quote(box)}")
        assert r.stdout.strip() == "drawn", r.stdout + r.stderr
        return log

    def stop_manager(self):
        self._box("harness_box_down t2457-mgr mgr")

    def assign(self, n: str, bot: str, *, due_ago: int, dispatched_ago: int = 3600,
               task_id: str = "") -> tuple[str, str]:
        """An assignment dispatched *dispatched_ago* seconds ago and due
        *due_ago* seconds ago, made with `task assign` (a request ref, no legacy
        task id), or by the legacy dispatch door when *task_id* is given."""
        now = time.time()
        wi, asg, _msg = _live_dispatch(self.root, n, task_id, ts=_iso(now - dispatched_ago), bot=bot,
                                       expected_by=_iso(now - due_ago),
                                       ref=None if task_id else f"request:{n:0>36}")
        return wi, asg

    def report(self, wi: str, asg: str, event: str, *, ago: int = 1):
        """w1's report on the assignment, *ago* seconds ago."""
        _report(self.root, wi, asg, _iso(time.time() - ago), bot="w1", event=event)

    def move_deadline(self, wi: str, asg: str, *, due_in: int | None):
        """The manager moves the assignment's deadline to *due_in* seconds from
        now (None = open-ended): the deadline_changed `assignment reschedule`
        records on the same assignment."""
        now = time.time()
        _deadline_changed(self.root, wi, asg, None if due_in is None else _iso(now + due_in), ts=_iso(now))

    def overdue(self) -> dict:
        """bot -> overdue rows, as the matcher reads the plane now."""
        doors = load_lib_module("dispatch-overdue")
        return doors.overdue_all(int(time.time()), fleet=F, root=str(self.root))

    def matcher(self, mode: str, **env) -> list[list[str]]:
        r = subprocess.run(
            [sys.executable, str(LIB / "dispatch-overdue.py"), mode, "--fleet", F,
             "--root", str(self.root), "--bots-dir", str(self.bots)],
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", **env},
            capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return [line.split() for line in r.stdout.splitlines()]

    def verdicts(self, **env) -> dict:
        """assignment id -> the verdict `--all` gives its row now, read as the
        sweep reads it: with the bots dir (the orphan split needs it), and with
        only the knobs given, since the sweep's env takes none from the caller."""
        return {asg: verdict for _bot, _da, _exp, _elapsed, asg, verdict, _tid
                in self.matcher("--all", **env)}

    def sweep(self, lib: Path | None = None, **env):
        (self.root / ".claudlobby-harness-root").write_text(str(self.root.resolve()))
        env.setdefault("CLAUDLOBBY_ROOT", self.root)
        result = subprocess.run(
            [sys.executable, str(REPO / "harness/compose.py"), "--root", str(self.root),
             "--fleet", F, "--pulse", "--native-dir", str(lib or self.lib),
             *(["--record-plane"] if "PLANE_SOCKET" in env else [])],
            env=constructed_env(PATH=f"{self.bin}:/usr/local/bin:/usr/bin:/bin", HOME=self.root / "home",
                                FLEET_NAME=F, TMUX_TMPDIR=self.tmux, BROWSER_SCAN_PROC=self.proc, **env),
            capture_output=True, text=True, errors="replace", timeout=300)
        assert result.returncode == 0, result.stderr[-3000:]
        return result

    def close(self):
        for sock in ("t2457-mgr", "t2457-w1", "t2457-w2"):
            self.tmux_cmd("-L", sock, "kill-server")
        shutil.rmtree(self.tmux, ignore_errors=True)


def pages(log: Path, bot: str = "w1", kind: str = "overdue_dispatch") -> list[str]:
    """The *kind* pages about *bot* that the manager was submitted."""
    return [line for line in log.read_text().splitlines()
            if line.startswith(f"[FLEET-PULSE] {bot} {kind}")]


@pytest.fixture
def fleet(tmp_path):
    f = Fleet(tmp_path)
    try:
        yield f
    finally:
        f.close()


def test_the_page_stands_while_the_progress_grace_defers_the_assignment(fleet, monkeypatch):
    """The issue's night: w1's assignment pages, then w1 reports progress on
    other work, so the grace takes the row off the overdue list while w2's row
    keeps the list from being empty, and then the grace lapses. The row was
    never resolved, so its return is no new fact."""
    log = fleet.start_manager()
    wi, asg = fleet.assign("1", "w1", due_ago=600)
    fleet.assign("2", "w2", due_ago=600)
    fleet.sweep()
    assert len(pages(log)) == 1, log.read_text()
    fleet.report(wi, asg, "progress")
    over = fleet.overdue()
    assert "w1" not in over and "w2" in over, over     # deferred, and the list is not empty
    fleet.sweep()
    time.sleep(2)
    monkeypatch.setenv("DISPATCH_PROGRESS_GRACE_S", "1")
    assert "w1" in fleet.overdue()                     # the grace has lapsed
    fleet.sweep(DISPATCH_PROGRESS_GRACE_S="1")
    assert len(pages(log)) == 1, log.read_text()


def test_a_row_inside_the_grace_at_its_deadline_pages_once_the_grace_lapses(fleet):
    """w1 reported progress a minute ago, before its assignment fell due half
    a minute ago, so the first sweep to see the row past due finds the grace
    deferring it: no page. Once the grace lapses the row is overdue, and it
    pages once."""
    log = fleet.start_manager()
    wi, asg = fleet.assign("1", "w1", due_ago=30)
    fleet.report(wi, asg, "progress", ago=60)
    assert fleet.verdicts() == {asg: "progress_grace"}
    fleet.sweep()
    assert pages(log) == [], log.read_text()
    lapsed = {"DISPATCH_PROGRESS_GRACE_S": "30"}  # the progress is over a minute old
    assert fleet.verdicts(**lapsed) == {asg: "overdue"}
    fleet.sweep(**lapsed)
    fleet.sweep(**lapsed)
    got = pages(log)
    assert len(got) == 1 and asg in got[0], log.read_text()


def test_the_page_and_its_row_name_the_assignment_and_the_task(fleet, scratch_plane_env):
    """#2115. An assignment made with `task assign` carries no legacy task id: the row read `-` and
    the page named no task. Both now name the task by its own ID. The worker restarted after the
    dispatch, and that keeps such a row on the overdue list, where it pages: only a legacy
    dispatch is split off as orphaned."""
    log = fleet.start_manager()
    wi, asg = fleet.assign("1", "w1", due_ago=600)
    (fleet.bots / "w1" / "data" / ".spawn").touch()
    assert [line[-3:] for line in fleet.matcher("--all")] == [[asg, "overdue", wi]]
    with _serving(fleet.root, scratch_plane_env) as socket:
        fleet.sweep(**scratch_plane_env(fleet.root, socket=socket))
        [(bot, row)] = _events(fleet.root, "overdue_dispatch")
    assert bot == f"bot:{F}/w1"
    assert (row["data"]["assignment_id"], row["data"]["task_id"]) == (asg, wi)
    [page] = pages(log)
    assert f"with no terminal linked report: {asg} (task {wi})." in page, page


def test_a_row_past_the_expiry_cap_never_pages(fleet, scratch_plane_env):
    """An assignment dispatched 25 hours ago is past the expiry cap (#460) the
    first time the sweep sees it, as every such row is at rollout: past due,
    never paged. w2's overdue row pages, so the sweep did read the rows."""
    log = fleet.start_manager()
    _wi, asg = fleet.assign("1", "w1", due_ago=89400, dispatched_ago=90000)
    _, capped = fleet.assign("2", "w2", due_ago=89400, dispatched_ago=90000, task_id="t-aged-0000")
    _, control = fleet.assign("3", "w2", due_ago=60, task_id="t-1-aaaa")
    assert fleet.verdicts() == {asg: "max_age_cap", capped: "max_age_cap", control: "overdue"}
    with _serving(fleet.root, scratch_plane_env) as socket:
        for count in (1, 2):
            fleet.sweep(**scratch_plane_env(fleet.root, socket=socket))
            rows = _events(fleet.root, "overdue_dispatch")
            assert [(bot.split("/")[-1], d["data"]["task_id"]) for bot, d in rows] == [("w2", "t-1-aaaa")] * count
    assert pages(log) == [], log.read_text()
    [page] = pages(log, "w2")
    elapsed = rows[0][1]["data"]["elapsed_seconds"]
    assert elapsed >= 60
    assert (f"a dispatched task is {elapsed}s past its deadline with no terminal linked report: "
            f"{control} (task t-1-aaaa)") in page, page


def test_a_row_whose_worker_respawned_never_pages(fleet, scratch_plane_env):
    """w1 restarted after the dispatch (its data/.spawn is newer), so the
    session that held the task is gone and the row is orphaned (#835): past
    due, never paged. Only a dispatch with a legacy task id is orphan-split.
    w2's overdue row pages, so the sweep did read the rows. It reads them once:
    the same answer serves the page and the orphan's record."""
    log = fleet.start_manager()
    runs = fleet.tmp / "reader-runs"
    counting = fleet.pulse_lib(fleet.tmp / "counting-lib", **{"dispatch-overdue.py": (
        f"import os, sys\nwith open({str(runs)!r}, 'a') as out:\n    out.write(sys.argv[1] + '\\n')\n"
        f"os.execv(sys.executable, [sys.executable, {str(LIB / 'dispatch-overdue.py')!r}, *sys.argv[1:]])\n")})
    _wi, asg = fleet.assign("1", "w1", due_ago=600, task_id="t-835-0001")
    _wi, control = fleet.assign("2", "w2", due_ago=60)
    (fleet.bots / "w1" / "data" / ".spawn").touch()
    assert fleet.verdicts() == {asg: "orphaned", control: "overdue"}
    with _serving(fleet.root, scratch_plane_env) as socket:
        for _ in range(2):
            fleet.sweep(counting, **scratch_plane_env(fleet.root, socket=socket))
            rows = _events(fleet.root, "dispatch_orphaned")
            assert [(bot.split("/")[-1], d["data"]["task_id"]) for bot, d in rows] == [("w1", "t-835-0001")]
            assert all(not bot.endswith("/w1") for bot, _ in _events(fleet.root, "overdue_dispatch"))
    assert runs.read_text().split() == ["--all"] * 2
    assert (fleet.root / "state/pulse" / f"{F}.w1.orphaned").read_text() == "t-835-0001\n"
    assert [(row[0], row[-1]) for row in fleet.matcher("--orphans")] == [("w1", "t-835-0001")]
    assert pages(log) == [] and len(pages(log, "w2")) == 1, log.read_text()


@pytest.mark.parametrize("case", ["amended", "reassigned", "default", "off", "manager", "expired"])
def test_worker_unassigned_after_a_terminal_report(fleet, scratch_plane_env, case):
    """#1024. w1 always needs work. Only the amended case should also page for w2."""
    log = fleet.start_manager()
    for bot in ("w1", "w2"):
        conf = fleet.bots / bot / "bot.conf"
        settings = conf.read_text()
        if bot == "w2" and case == "manager":
            settings = settings.replace("MANAGER_TMUX=mgr", "export MANAGER_TMUX=w2  # manager")
        if bot == "w2" and case == "off":
            settings += "export OBSERVABILITY_UNASSIGNED_CHECK=0\n"
        elif bot == "w1" or case != "default":
            settings += "OBSERVABILITY_UNASSIGNED_CHECK=1\n"
        conf.write_text(settings)

    # An unlinked terminal note leaves the original dispatch open.
    fleet.assign("1", "w1", dispatched_ago=14400, due_ago=13800, task_id="t-1024-0001")
    _report(fleet.root, None, None, _iso(time.time() - 10800), event=None, status="completed")

    # An amendment answers only the last of six dispatches, leaving five open.
    idle = 108000 if case == "expired" else 10800
    for i in range(6 if case == "amended" else 1):
        age = idle + 3600 - i * 300
        wi, asg = fleet.assign(str(i + 2), "w2", dispatched_ago=age, due_ago=age - 600,
                               task_id=f"t-1024-060{i}")
    _report(fleet.root, wi, asg, _iso(time.time() - idle), bot="w2")
    if case == "reassigned":
        fleet.assign("8", "w2", dispatched_ago=3600, due_ago=3000, task_id="t-1024-0606")

    with _serving(fleet.root, scratch_plane_env) as socket:
        fleet.sweep(**scratch_plane_env(fleet.root, socket=socket))
    expected = ["w1", "w2"] if case == "amended" else ["w1"]
    assert sorted(bot.split("/")[-1] for bot, _ in _events(fleet.root, "worker_unassigned")) == expected
    for bot in ("w1", "w2"):
        assert len(pages(log, bot, "worker_unassigned")) == expected.count(bot), log.read_text()
    for bot, row in _events(fleet.root, "worker_unassigned"):  # it lasts since the report (#1089)
        since = fleet.root / "state/pulse" / f"{F}.{bot.split('/')[-1]}.unassigned_alerted.since"
        assert since.read_text() == f"{row['data']['reported_at']}|1\n"


def test_a_manager_restart_does_not_page_the_assignment_again(fleet):
    """The new session is told about what changes after it starts: an
    assignment it was already paged about stays quiet, a new one pages."""
    first = fleet.start_manager()
    fleet.assign("1", "w1", due_ago=600)
    fleet.sweep()
    assert len(pages(first)) == 1, first.read_text()
    fleet.stop_manager()
    second = fleet.start_manager()
    fleet.sweep()
    assert pages(second) == [], second.read_text()
    _wi, asg = fleet.assign("2", "w1", due_ago=60)
    fleet.sweep()
    got = pages(second)
    assert len(got) == 1 and asg in got[0], second.read_text()


def test_time_alone_does_not_page_the_assignment_again(fleet):
    """The re-notify window (one second here) still re-pages the sweep's
    other alerts; an overdue assignment is not re-paged for its age."""
    log = fleet.start_manager()
    fleet.assign("1", "w1", due_ago=600)
    fleet.sweep(FLEET_PULSE_RENOTIFY_AFTER_S="1")
    time.sleep(2)
    fleet.sweep(FLEET_PULSE_RENOTIFY_AFTER_S="1")
    assert len(pages(log)) == 1, log.read_text()


def test_a_moved_deadline_ends_the_episode_and_its_passing_pages_once(fleet):
    """#2469: the manager moves a paged assignment's deadline a day out. The row
    leaves the list, so the sweep lets its id go and pages nothing while it
    waits. When the moved deadline has passed (here a second move puts it 30 s
    back), the row is a new episode and pages once."""
    log = fleet.start_manager()
    latch = fleet.root / "state" / "pulse" / f"{F}.w1.dispatch_alerted"
    wi, asg = fleet.assign("1", "w1", due_ago=600)
    fleet.sweep()
    assert len(pages(log)) == 1 and asg in latch.read_text(), log.read_text()
    fleet.move_deadline(wi, asg, due_in=86400)
    assert fleet.verdicts() == {}
    fleet.sweep()
    assert len(pages(log)) == 1, log.read_text()
    assert asg not in (latch.read_text() if latch.exists() else "")
    fleet.move_deadline(wi, asg, due_in=-30)
    assert fleet.verdicts() == {asg: "overdue"}
    fleet.sweep()
    fleet.sweep()
    got = pages(log)
    assert len(got) == 2 and asg in got[1], log.read_text()
    assert all("claudlobby --json assignment reschedule" in page for page in got), got


def test_each_assignment_past_its_deadline_pages_once_naming_itself(fleet):
    """A second assignment pages while the first is still past due, and a
    third pages after both closed and nothing in the fleet was past due. Each
    page names its own assignment and says what is missing."""
    log = fleet.start_manager()
    wi1, first = fleet.assign("1", "w1", due_ago=600)
    fleet.sweep()
    wi2, second = fleet.assign("2", "w1", due_ago=60)
    fleet.sweep()
    fleet.report(wi1, first, "completed")
    fleet.report(wi2, second, "completed")
    fleet.sweep()
    assert fleet.overdue() == {}
    _wi, third = fleet.assign("3", "w1", due_ago=60)
    fleet.sweep()
    got = pages(log)
    assert len(got) == 3, log.read_text()
    for page, asg in zip(got, (first, second, third)):
        assert asg in page and "no terminal linked report" in page, page
    assert first not in got[1] and first not in got[2] and second not in got[2], got


def test_a_page_no_manager_took_goes_out_once_one_is_there(fleet):
    """With no manager session the push types nothing, so nothing is
    recorded, and the first sweep with a manager sends the page (#831)."""
    fleet.assign("1", "w1", due_ago=600)
    fleet.sweep()
    log = fleet.start_manager()
    fleet.sweep()
    fleet.sweep()
    assert len(pages(log)) == 1, log.read_text()


def test_a_reader_that_cannot_answer_changes_nothing(fleet):
    """A refused overdue read is not "nothing past due": the record stands."""
    log = fleet.start_manager()
    fleet.assign("1", "w1", due_ago=600)
    fleet.sweep()
    fleet.sweep(lib=fleet.pulse_lib(fleet.tmp / "lib-refusing", **{"dispatch-overdue.py": REFUSING}))
    fleet.sweep()
    assert len(pages(log)) == 1, log.read_text()
