"""Every windowed read door states how much of its window the record covers (#1658).

The defect these pin is not a wrong number — it is a right number rendered as
though its window were covered. Measured on this estate while the issue was
filed: `report-back --since 14d` returned 325 rows over a record **2.2 days**
old, and printed `325 event(s)` with nothing naming the denominator.

**These tests are about the line being DERIVED, not about it existing.** A
constant string would satisfy "a coverage line is printed" and assert nothing,
so every case below moves the record or the window and requires the line to
move with it.
"""

from __future__ import annotations

import importlib.util
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent


def _readers():
    spec = importlib.util.spec_from_file_location(
        "plane_readers", REPO / "claudlobby/_runtime_scripts" / "plane-readers.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


PR = _readers()


def _plane(tmp_path: Path, rows: list[tuple[str, str]]) -> sqlite3.Connection:
    """A throwaway ingest_ledger holding (family, ingested_at)."""
    db = tmp_path / "plane.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE ingest_ledger (ingest_seq INTEGER PRIMARY KEY,"
              " event_id TEXT, family TEXT, ingested_at TEXT)")
    c.execute("CREATE TABLE prune_watermarks (family TEXT PRIMARY KEY, pruned_before TEXT, pruned_at TEXT)")
    c.executemany("INSERT INTO ingest_ledger (event_id, family, ingested_at)"
                  " VALUES (?, ?, ?)",
                  [(f"e{i}", fam, at) for i, (fam, at) in enumerate(rows)])
    c.commit()
    return c


def _ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


class TestCoverageIsDerived:
    def test_an_under_covered_window_names_the_shortfall(self, tmp_path):
        conn = _plane(tmp_path, [("system", _ago(2.2)), ("system", _ago(0))])
        first, last, rows = PR.coverage(conn)
        line = PR.coverage_line(first, last, rows, 14 * 86400)
        assert "of the 14.0d window" in line
        assert "2.2d" in line, line
        assert "16%" in line or "15%" in line or "17%" in line, line

    def test_a_covered_window_says_so_rather_than_going_silent(self, tmp_path):
        """The line prints either way ON PURPOSE. A statement that appears only
        when something is wrong makes its ABSENCE carry the all-clear, which is
        the shape this whole issue is about."""
        conn = _plane(tmp_path, [("system", _ago(9)), ("system", _ago(0))])
        first, last, rows = PR.coverage(conn)
        line = PR.coverage_line(first, last, rows, 7 * 86400)
        assert "full 7.0d window" in line, line

    def test_the_line_MOVES_with_the_record(self, tmp_path):
        """The control against a constant string: same window, two record ages,
        two different lines. A hardcoded sentence passes every other test here
        and fails this one."""
        (tmp_path / "a").mkdir()
        (tmp_path / "b").mkdir()
        old = _plane(tmp_path / "a", [("system", _ago(6)), ("system", _ago(0))])
        young = _plane(tmp_path / "b", [("system", _ago(0.5)), ("system", _ago(0))])
        la = PR.coverage_line(*PR.coverage(old), 30 * 86400)
        lb = PR.coverage_line(*PR.coverage(young), 30 * 86400)
        assert la != lb, (la, lb)

    def test_the_line_MOVES_with_the_window(self, tmp_path):
        conn = _plane(tmp_path, [("system", _ago(3)), ("system", _ago(0))])
        short = PR.coverage_line(*PR.coverage(conn), 86400)
        long_ = PR.coverage_line(*PR.coverage(conn), 30 * 86400)
        assert short != long_
        assert "full" in short and "of the 30.0d window" in long_

    def test_coverage_is_per_family_because_families_differ(self, tmp_path):
        """Measured on the live estate: `system` reached back 2.35d while
        `workstream` reached 1.32d. One global instant would overstate coverage
        for one door and understate it for another."""
        conn = _plane(tmp_path, [
            ("system", _ago(5)), ("system", _ago(0)),
            ("workstream", _ago(1)), ("workstream", _ago(0)),
        ])
        sys_first, _, _ = PR.coverage(conn, "system")
        ws_first, _, _ = PR.coverage(conn, "workstream")
        assert sys_first < ws_first
        assert PR.coverage(conn, "system")[2] == 2
        assert PR.coverage(conn, "workstream")[2] == 2
        assert PR.coverage(conn)[2] == 4          # family=None is the whole record

    def test_an_empty_plane_is_not_a_covered_window(self, tmp_path):
        """Nothing recorded yet is a legitimate state and must not render as
        100% coverage — the fail-open direction this issue is about."""
        conn = _plane(tmp_path, [])
        line = PR.coverage_line(*PR.coverage(conn), 7 * 86400)
        assert "no rows" in line
        assert "full" not in line

    def test_no_window_states_the_record_rather_than_a_fraction(self, tmp_path):
        """A door with no `--since` (events) has no window to fall short of, so
        it names the record's extent instead of inventing a percentage."""
        conn = _plane(tmp_path, [("system", _ago(3)), ("system", _ago(0))])
        line = PR.coverage_line(*PR.coverage(conn), None)
        assert "record starts" in line and "%" not in line

    def test_a_line_without_the_count_costs_the_same_however_long_the_record_is(self, tmp_path):
        """A line that names a window prints no count, so the record's two ends are enough for it.
        Counting the rows walks them all: that read grows with the record, and says the same."""
        ends = ("system", _ago(3)), ("system", _ago(0))
        taken = {}
        for name, between in (("short", 0), ("long", 500)):
            (tmp_path / name).mkdir()
            conn = _plane(tmp_path / name, [ends[0], *[("task", _ago(1))] * between, ends[1]])
            for count in (True, False):
                steps: list[None] = []
                conn.set_progress_handler(lambda: steps.append(None), 1)
                read = PR.coverage(conn, count=count)
                conn.set_progress_handler(None, 0)
                taken[name, count] = len(steps)
                assert read[:2] == (ends[0][1], ends[1][1])
                assert read[2] == (between + 2 if count else None)
        assert taken["short", False] == taken["long", False] > 0
        assert taken["long", True] > taken["short", True] + 500

    @pytest.mark.parametrize("ages", [(), (0,), (3, 0), (40, 2, 0)], ids=["empty", "one", "two", "three"])
    def test_the_line_reads_the_same_without_the_count(self, tmp_path, ages):
        conn = _plane(tmp_path, [("system", _ago(age)) for age in ages])
        ends = PR.coverage(conn, count=False)
        for window_s in (86400, 7 * 86400, 30 * 86400):
            assert PR.coverage_line(*ends, window_s) == PR.coverage_line(*PR.coverage(conn), window_s)
        assert "None" not in PR.coverage_line(*ends, None)


class TestTheDoorsPrintIt:
    @pytest.mark.parametrize("window, window_s, counts", [("24h", 86400, False), (None, None, True)],
                             ids=["window", "no.window"])
    def test_the_doors_count_the_rows_only_for_a_line_that_prints_the_count(self, tmp_path, window, window_s, counts):
        from claudlobby.commands.events import _events_coverage_line
        from claudlobby.commands.status_read import _coverage_line

        conn = _plane(tmp_path, [("system", _ago(2)), ("system", _ago(0))])
        paths = SimpleNamespace(lib=REPO / "claudlobby/_runtime_scripts")
        for line in (lambda: _events_coverage_line(conn, paths, window),
                     lambda: _coverage_line(SimpleNamespace(pr=PR, conn=conn), window_s)):
            sent: list[str] = []
            conn.set_trace_callback(sent.append)
            printed = line()
            conn.set_trace_callback(None)
            assert any("COUNT(*)" in sql for sql in sent) is counts, sent
            assert ("(2 row(s))" in printed) is counts and ("full 24h window" in printed) is not counts, printed

    @pytest.mark.parametrize("window, said", [("7d", False), ("60d", True), (None, True), ("an-hour-before", True)])
    def test_a_window_that_reaches_behind_the_clean_up_says_which_events_are_gone(self, tmp_path, window, said):
        """Events of these two types go after 30 days, so "full 60d window" alone would promise them."""
        from claudlobby.commands.events import _events_coverage_line

        conn, before = _plane(tmp_path, [("system", _ago(90)), ("system", _ago(0))]), _ago(30)
        if window == "an-hour-before":    # typed in another time zone, it reads as four hours later
            window = (datetime.fromisoformat(before) - timedelta(hours=1)).astimezone(
                timezone(timedelta(hours=5))).isoformat()
        told = f"tool_call and wip_uncommitted events from before {before[:16].replace('T', ' ')}Z are "
        for family, place, state in (("system", before, "being deleted"),
                                     ("system-events-done", "2", "no longer kept")):
            conn.execute("INSERT INTO prune_watermarks VALUES (?, ?, ?)", (family, place, _ago(0)))
            line = _events_coverage_line(conn, SimpleNamespace(lib=REPO / "claudlobby/_runtime_scripts"), window)
            assert (told + state in line) is said, line

    @pytest.mark.parametrize("window_s,needle", [
        (14 * 86400, "of the 14.0d window"),
        (86400, "full 24h window"),
    ])
    def test_the_shared_helper_is_what_the_doors_call(self, tmp_path, window_s, needle):
        """`commands/status_read._coverage_line` is the one wording for report-back and
        uptime; events has its own entry point but the same two reader calls.
        Pinned so a door cannot quietly grow a second phrasing."""
        from claudlobby.commands.status_read import _coverage_line

        conn = _plane(tmp_path, [("system", _ago(2.2)), ("system", _ago(0))])

        class _Session:
            pr = PR

        sess = _Session()
        sess.conn = conn
        assert needle in _coverage_line(sess, window_s)

    @pytest.mark.parametrize("readers", [
        SimpleNamespace(),
        SimpleNamespace(coverage=lambda conn, family=None: (None, None, 0), coverage_line=PR.coverage_line),
    ], ids=["without-coverage", "without-its-count"])
    def test_an_install_whose_readers_predate_this_says_so(self, readers, monkeypatch):
        """The degradation path, and it is NOT dead code: it fired live the
        first time the door ran against a shared install that had not been
        updated. A door must not lose its answer because the sentence about
        that answer could not be built."""
        from claudlobby.commands.events import _events_coverage_line
        from claudlobby.commands.status_read import _coverage_line

        monkeypatch.setattr("claudlobby.paths.load_lib_module", lambda *_: readers)
        for line in (_events_coverage_line(None, SimpleNamespace(lib=None), "24h"),
                     _coverage_line(SimpleNamespace(pr=readers, conn=None), 86400)):
            assert "predate" in line

    def test_any_other_error_is_named_as_it_is(self, monkeypatch):
        """Only an argument that the readers do not know is a sign of older ones."""
        from claudlobby.commands.events import _events_coverage_line
        from claudlobby.commands.status_read import _coverage_line

        readers = SimpleNamespace(coverage=lambda conn, family=None, count=True: 1 + "")
        monkeypatch.setattr("claudlobby.paths.load_lib_module", lambda *_: readers)
        for line in (_events_coverage_line(None, SimpleNamespace(lib=None), "24h"),
                     _coverage_line(SimpleNamespace(pr=readers, conn=None), 86400)):
            assert "unsupported operand" in line and "predate" not in line, line
