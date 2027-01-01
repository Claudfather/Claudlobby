"""Old `tool_call` and `wip_uncommitted` rows go after 30 days, and one checked copy of the record is saved first.

Every record here is made up. A night is one run of `claudlobby plane prune`, called below the installation's lock;
its pauses are taken out, and its disk has room unless a test says otherwise.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import fcntl
from itertools import count
import json
import os
import shutil
import sqlite3
import stat
import time
from types import SimpleNamespace
import uuid

import pytest

from claudlobby import migration_apply
from claudlobby.command_result import CommandFailure
from claudlobby.commands import plane, plane_maintenance
from claudlobby.plane import retention
from claudlobby.plane.db import connect, connect_ro, db_file
from claudlobby.plane.ingest import _explained_by_a_prune
from tests.package_fixtures import source_package
from tests.plane_fixtures import plane_root, ro

OLD_KINDS = ("tool_call", "wip_uncommitted")


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(plane_maintenance, "sleep", lambda seconds: None, raising=False)
    _disk(monkeypatch, used=0, free=10 ** 12)
    return plane_root(tmp_path, initialize=True)


@pytest.fixture
def small_steps(monkeypatch):
    """Two rows a step."""
    monkeypatch.setattr(retention, "_GROUP", 2, raising=False)
    monkeypatch.setattr(retention, "_LOCK_S", 0, raising=False)


def _disk(monkeypatch, *, used, free):
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(total=used + free, used=used, free=free))


def put(root, *events, days, kind="system", **columns):
    """Rows of the record, written after all that are there and `days` days ago."""
    at = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    columns = columns or {"subject_kind": "bot_instance", "subject_uid": "actor_1", "subject_alias": "bot:f/b",
                          "severity": "notice"}
    with closing(connect(db_file(root))) as conn:
        for event in events:
            name = f"ev_{uuid.uuid4().hex}"
            seq = conn.execute("INSERT INTO ingest_ledger (event_id, family, ingested_at) VALUES (?, ?, ?)",
                               (name, kind, at)).lastrowid
            row = {"ingest_seq": seq, "event_id": name, "schema_version": "1", "occurred_at": at, "ingested_at": at,
                   "host_uid": "host_1", "emitter": "made-up", "kind": kind, "event": event, **columns}
            conn.execute(f"INSERT INTO events ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                         tuple(row.values()))


def later(root, days):
    """`days` days go by: every date in the record lies that much further back."""
    with closing(connect(db_file(root))) as conn:
        for table, column in (("events", "ingested_at"), ("ingest_ledger", "ingested_at"),
                              ("prune_watermarks", "pruned_before")):
            for row, at in conn.execute(f"SELECT rowid, {column} FROM {table}").fetchall():
                if "T" in at:
                    moved = (datetime.fromisoformat(at) - timedelta(days=days)).isoformat()
                    conn.execute(f"UPDATE {table} SET {column} = ? WHERE rowid = ?", (moved, row))


def night(root, *, days=30, dry_run=False):
    return plane_maintenance._prune_under_scope(root, SimpleNamespace(dry_run=dry_run), days, None)


def rows(path, table="events", column="event"):
    with closing(connect_ro(path)) as conn:
        return [row[0] for row in conn.execute(f"SELECT {column} FROM {table} ORDER BY ingest_seq")]


def left(root):
    return rows(db_file(root))


def copies(root):
    return sorted(db_file(root).parent.glob("plane-before-*.db"))


def note(root):
    return db_file(root).parent / "old-rows-copy.json"


def doctor(root, monkeypatch, capsys):
    """What `claudlobby plane doctor` says about the copies and the old rows."""
    monkeypatch.setattr("claudlobby.context.get_resources", source_package)
    plane.cmd_plane_doctor(SimpleNamespace(root=str(root), json=True))
    rungs = json.loads(capsys.readouterr().out)["data"]["rungs"]
    return [(rung["status"], rung["detail"]) for rung in rungs if rung["name"] in ("copy of the record", "old rows")]


class _Cut(BaseException):
    """The power goes, or an update stops the night."""


class TestTheCopyComesFirst:
    def test_the_first_night_saves_a_copy_of_the_whole_record_and_deletes_nothing(self, root):
        put(root, *OLD_KINDS, days=40)
        put(root, "fleet_rescue", "tool_call", days=1)
        told = night(root)
        assert left(root) == [*OLD_KINDS, "fleet_rescue", "tool_call"]
        copy, = copies(root)
        assert rows(copy) == left(root)
        assert rows(copy, "ingest_ledger", "event_id") == rows(db_file(root), "ingest_ledger", "event_id")
        assert stat.S_IMODE(copy.stat().st_mode) == stat.S_IMODE(note(root).stat().st_mode) == 0o600
        assert told.data["system_events"] == 0 and told.data["first_pass_complete"] is False
        saved = told.data["record_copy"]
        assert (saved["path"], saved["size"], saved["old_rows"]) == (str(copy), copy.stat().st_size, 2)
        assert any(str(copy) in line for line in told.lines)

    def test_from_the_second_night_on_old_rows_go_and_everything_else_stays(self, root):
        put(root, "fleet_rescue", "some_event_invented_next_year", days=400)
        put(root, "progress", days=400, kind="task", work_item_id="wi_1")
        put(root, "progressed", days=400, kind="workstream", workstream_id="ws_1")
        put(root, "received", days=400, kind="transmission", msg_id="msg_1", carrier="tmux", attempt_no=1)
        kept = left(root)
        put(root, *OLD_KINDS * 3, days=31)
        put(root, *OLD_KINDS, days=29)
        ledger = rows(db_file(root), "ingest_ledger", "event_id")
        night(root)
        told = night(root)
        assert told.data["system_events"] == 6 and told.data["first_pass_complete"] is True
        assert left(root) == [*kept, *OLD_KINDS]
        assert rows(db_file(root), "ingest_ledger", "event_id") == ledger

    @staticmethod
    def _another_file(copy, note):
        """The same bytes, size and date."""
        shutil.copy2(copy, copy.with_suffix(".other"))
        os.replace(copy.with_suffix(".other"), copy)

    @staticmethod
    def _a_link(copy, note):
        copy.rename(copy.with_suffix(".moved"))
        copy.symlink_to(copy.with_suffix(".moved"))

    @staticmethod
    def _of_another_record(copy, note):
        note.write_text(json.dumps({**json.loads(note.read_text()), "last_event": f"ev_{uuid.uuid4().hex}"}))

    @pytest.mark.parametrize("harm", [
        pytest.param(lambda copy, note: copy.unlink(), id="gone"),
        pytest.param(lambda copy, note: os.truncate(copy, copy.stat().st_size // 2), id="cut"),
        pytest.param(lambda copy, note: os.utime(copy), id="written-to-later"),
        pytest.param(_another_file.__func__, id="another-file"),
        pytest.param(_a_link.__func__, id="a-link"),
        pytest.param(_of_another_record.__func__, id="of-another-record"),
        pytest.param(lambda copy, note: note.unlink(), id="note-gone"),
        pytest.param(lambda copy, note: note.write_text("{"), id="note-unreadable"),
        pytest.param(lambda copy, note: note.write_text('{"name": 1, "last_row": "x"}'), id="note-of-another-shape"),
    ])
    def test_without_the_copy_that_was_noted_not_one_row_goes(self, root, harm):
        """That night saves a new one under a new name, and the next one goes by it."""
        put(root, *OLD_KINDS, days=40)
        night(root)
        first, = copies(root)
        harm(first, note(root))
        lying = {path: path.stat().st_ino for path in copies(root)}
        assert night(root).data["system_events"] == 0
        assert left(root) == [*OLD_KINDS]
        assert len(copies(root)) == len(lying) + 1
        assert all(path.stat().st_ino == inode for path, inode in lying.items()), "no file is overwritten"
        assert night(root).data["system_events"] == 2

    @pytest.mark.parametrize("where", [
        pytest.param("claudlobby.migration_apply._backup", id="while-it-is-made"),
        pytest.param("claudlobby.record_copy._file", id="while-it-is-noted"),
    ])
    def test_when_the_copy_fails_not_one_row_goes_and_the_doctor_says_why(self, root, monkeypatch, capsys, where):
        def fail(*_):
            raise migration_apply.MigrationApplyError("SQLite backup failed its integrity check")

        put(root, *OLD_KINDS, days=40)
        with monkeypatch.context() as broken:
            broken.setattr(where, fail)
            with pytest.raises(CommandFailure, match="integrity check"):
                night(root)
        assert left(root) == [*OLD_KINDS]
        assert copies(root) == [], "a copy that is no use must not lie there every night anew"
        (status, detail), = doctor(root, monkeypatch, capsys)
        assert status == "attention" and "integrity check" in detail
        night(root)
        assert len(copies(root)) == 1
        assert [status for status, _ in doctor(root, monkeypatch, capsys)] == ["ok"]

    @pytest.mark.parametrize("used, unwritten, fits", [(8, 0, False), (7, 1, False), (7, 0, True)])
    def test_a_copy_that_would_fill_the_disk_to_its_alert_is_not_made(
            self, root, monkeypatch, capsys, used, unwritten, fits):
        """disk-monitor.sh raises its alert above 90 percent. What the write-ahead file still holds comes on top."""
        put(root, *OLD_KINDS, days=40)
        size = db_file(root).stat().st_size
        _disk(monkeypatch, used=used * size, free=(10 - used) * size)
        monkeypatch.setattr("claudlobby.record_copy.wal_size", lambda _root: unwritten * size)
        if fits:
            night(root)
        else:
            with pytest.raises(CommandFailure, match="room"):
                night(root)
            (status, detail), = doctor(root, monkeypatch, capsys)
            assert status == "attention" and "room" in detail
        assert len(copies(root)) == fits and left(root) == [*OLD_KINDS]

    def test_a_row_that_came_after_the_copy_stays_in_the_first_pass_whatever_its_date(self, root):
        """A clock that was wrong for a moment can give a new row an old date, and the copy does not hold it."""
        put(root, *OLD_KINDS, days=40)
        night(root)
        put(root, "tool_call", days=40)
        told = night(root)
        assert told.data["system_events"] == 2 and left(root) == ["tool_call"]
        assert told.data["first_pass_complete"] is True

    def test_a_night_cut_between_the_copy_and_its_note_leaves_no_second_copy(self, root, monkeypatch):
        """No row went by a copy that nothing noted, so the next night removes it and makes its own."""
        def cut(*_, **__):
            raise _Cut

        put(root, *OLD_KINDS, days=40)
        with monkeypatch.context() as broken:
            broken.setattr("claudlobby.record_copy.old_system_rows", cut)
            with pytest.raises(_Cut):
                night(root)
        first, = copies(root)
        assert night(root).data["system_events"] == 0 and left(root) == [*OLD_KINDS]
        second, = copies(root)
        assert second != first
        assert night(root).data["system_events"] == 2

    @pytest.mark.parametrize("nights", [0, 1], ids=["before-the-copy", "after-the-copy"])
    def test_a_run_with_a_wider_window_does_not_call_the_backlog_gone(self, root, nights):
        """`--days 3650` by hand sees no old row. The nights after it still need the copy."""
        put(root, *OLD_KINDS, days=40)
        for _ in range(nights):
            night(root)
        told = night(root, days=3650)
        assert told.data["system_events"] == 0 and told.data["first_pass_complete"] is False
        for copy in copies(root):
            copy.unlink()
        assert night(root).data["system_events"] == 0 and left(root) == [*OLD_KINDS]
        assert len(copies(root)) == 1 and night(root).data["system_events"] == 2

    @pytest.mark.parametrize("saved_for, then, complete", [
        pytest.param(90, 90, True, id="always-wider"),
        pytest.param(30, 90, False, id="widened-since-the-copy"),
        pytest.param(7, 30, True, id="saved-by-hand-for-a-narrower-one"),
    ])
    def test_a_night_goes_by_its_own_window_and_by_the_copy(self, root, saved_for, then, complete):
        """The copy holds all that goes. But a window wider than the backlog's leaves some of that behind, so the copy
        is still needed, until nothing that it holds is left to delete."""
        put(root, "tool_call", days=100)
        put(root, "wip_uncommitted", days=then - 20)
        night(root, days=saved_for)
        told = night(root, days=then)
        assert left(root) == ["wip_uncommitted"] and told.data["first_pass_complete"] is complete
        later(root, 30)
        told = night(root, days=then)
        assert left(root) == [] and told.data["first_pass_complete"] is True

    def test_a_row_that_gets_old_after_the_look_for_a_backlog_stays(self, root, monkeypatch):
        """That look found none, so there is no copy, and the night only notes it."""
        put(root, *OLD_KINDS, days=40)
        monkeypatch.setattr(retention, "old_system_rows", lambda *_, **__: 0, raising=False)
        told = night(root)
        assert told.data["system_events"] == 0 and left(root) == [*OLD_KINDS]
        assert told.data["first_pass_complete"] is True

    def test_a_clock_that_is_behind_does_not_call_the_backlog_gone(self, root):
        """No row looks old then."""
        put(root, *OLD_KINDS, days=-325)
        told = night(root)
        assert told.data["first_pass_complete"] is False and "clock" in told.lines[-1]
        later(root, 365)
        assert night(root).data["system_events"] == 0 and len(copies(root)) == 1

    def test_old_rows_behind_one_from_a_clock_that_ran_ahead_belong_to_the_backlog(self, root):
        """A search by halves would meet that row first and take everything behind it for young."""
        put(root, "fleet_rescue", "fleet_rescue", days=40)
        put(root, "fleet_rescue", days=-9)
        put(root, *OLD_KINDS, days=40)
        assert night(root).data["record_copy"]["old_rows"] == 2
        told = night(root)
        assert told.data["system_events"] == 2 and told.data["first_pass_complete"] is True

    def test_two_clean_ups_do_not_work_at_the_same_time(self, root):
        """Each would save a copy, and look at a disk without the other's."""
        put(root, *OLD_KINDS, days=40)
        with open(db_file(root).with_name("old-rows.lock"), "w") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            with pytest.raises(CommandFailure, match="another clean-up"):
                night(root)
        assert copies(root) == [] and left(root) == [*OLD_KINDS]
        night(root)
        assert len(copies(root)) == 1

    def test_what_a_cut_copy_left_behind_goes_before_the_next_one(self, root):
        """A copy that is stopped in the middle leaves a file as large as the record, under a name nobody looks for."""
        put(root, *OLD_KINDS, days=40)
        stale, fresh = (db_file(root).parent / f".plane-backup-{name}" for name in ("stale", "fresh"))
        for path in (stale, fresh):
            path.write_bytes(b"half a copy")
        os.utime(stale, (time.time() - 7200,) * 2)
        night(root)
        assert not stale.exists() and fresh.exists()


class TestSmallSteps:
    @staticmethod
    def _whole(root, ledger):
        """Sound, with every ledger row, and an event that is gone counts as pruned when it comes again."""
        assert rows(db_file(root), "ingest_ledger", "event_id") == ledger
        with ro(root) as conn:
            assert [row[0] for row in conn.execute("PRAGMA integrity_check")] == ["ok"]
            for row in conn.execute("SELECT * FROM ingest_ledger WHERE event_id NOT IN (SELECT event_id FROM events)"
                                    ).fetchall():
                assert _explained_by_a_prune(conn, row)

    @pytest.mark.parametrize("steps", [1, 2, 3, 4, 5])
    def test_a_night_cut_after_any_step_leaves_the_record_whole_and_the_next_one_goes_on(
            self, root, small_steps, monkeypatch, steps):
        put(root, *OLD_KINDS * 5, days=40)
        put(root, "fleet_rescue", *OLD_KINDS, days=1)
        ledger = rows(db_file(root), "ingest_ledger", "event_id")
        night(root)
        pauses = []

        def pause(seconds):
            pauses.append(seconds)
            if len(pauses) == steps:
                raise _Cut

        with monkeypatch.context() as cut:
            cut.setattr(plane_maintenance, "sleep", pause, raising=False)
            with pytest.raises(_Cut):
                night(root)
        assert len(left(root)) == 13 - 2 * steps
        self._whole(root, ledger)
        told = night(root)
        assert told.data["system_events"] == 10 - 2 * steps and told.data["first_pass_complete"] is True
        assert left(root) == ["fleet_rescue", *OLD_KINDS]
        self._whole(root, ledger)

    @staticmethod
    def _at_the_third_step(monkeypatch, error):
        """Raised after that step deleted its rows, before it is committed."""
        record, calls = getattr(retention, "_record_prune", None), count(1)

        def fail(*args):
            if next(calls) == 3:
                raise error
            record(*args)

        monkeypatch.setattr(retention, "_record_prune", fail, raising=False)

    def test_a_night_cut_inside_a_step_undoes_that_step_alone(self, root, small_steps, monkeypatch):
        put(root, *OLD_KINDS * 5, days=40)
        ledger = rows(db_file(root), "ingest_ledger", "event_id")
        night(root)
        with monkeypatch.context() as cut:
            self._at_the_third_step(cut, _Cut())
            with pytest.raises(_Cut):
                night(root)
        assert len(left(root)) == 6
        self._whole(root, ledger)
        assert night(root).data["system_events"] == 6

    def test_an_error_in_the_middle_does_not_hide_how_many_rows_went(self, root, small_steps, monkeypatch):
        put(root, *OLD_KINDS * 5, days=40)
        night(root)
        self._at_the_third_step(monkeypatch, sqlite3.OperationalError("disk I/O error"))
        with pytest.raises(CommandFailure, match="after 4 system event") as failed:
            night(root)
        assert failed.value.data["system_events"] == 4 and len(left(root)) == 6

    def test_a_night_out_of_time_stops_and_the_next_one_goes_on(self, root, small_steps, monkeypatch):
        put(root, *OLD_KINDS * 5, days=40)
        night(root)
        clock = count(step=100)
        with monkeypatch.context() as slow:
            slow.setattr(plane_maintenance, "monotonic", lambda: next(clock), raising=False)
            told = night(root)
        gone = told.data["system_events"]
        assert 0 < gone < 10 and len(left(root)) == 10 - gone
        assert told.data["first_pass_complete"] is False
        assert told.data["stopped"] and any(told.data["stopped"] in line for line in told.lines)
        told = night(root)
        assert left(root) == [] and told.data["first_pass_complete"] is True and told.data["stopped"] is None

    def test_a_writer_gets_in_between_two_steps(self, root, small_steps, monkeypatch):
        put(root, *OLD_KINDS * 5, days=40)
        night(root)
        pauses = []

        def pause(seconds):
            pauses.append(seconds)
            with closing(sqlite3.connect(db_file(root), timeout=0)) as writer:
                writer.execute("BEGIN IMMEDIATE")

        monkeypatch.setattr(plane_maintenance, "sleep", pause, raising=False)
        night(root)
        assert left(root) == [] and len(pauses) == 5
        assert min(pauses) > 0.1, "a writer that waits looks again only after 100 ms"

    def test_a_step_waits_longer_for_its_turn_than_a_door_does(self, root, monkeypatch):
        """A writer that is slow for once is no reason to end the night as failed."""
        waits = []

        def look(conn, **_):
            waits.append(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            return iter(())

        monkeypatch.setattr(retention, "prune_system_events", look)
        night(root)
        assert waits and waits[0] >= 30_000

    def test_the_next_step_waits_while_the_write_ahead_file_is_large(self, root, small_steps, monkeypatch):
        put(root, *OLD_KINDS * 2, days=40)
        night(root)
        sizes, seen = iter([10 ** 9, 10 ** 9]), []

        def size(_root):
            seen.append(len(left(root)))
            return next(sizes, 0)

        monkeypatch.setattr(plane_maintenance, "wal_size", size, raising=False)
        night(root)
        assert seen == [2, 2, 2, 0] and left(root) == []

    def test_a_write_ahead_file_that_stays_large_ends_the_night_and_is_named(self, root, small_steps, monkeypatch):
        put(root, *OLD_KINDS * 2, days=40)
        night(root)
        clock = count(step=100)
        monkeypatch.setattr(plane_maintenance, "monotonic", lambda: next(clock), raising=False)
        monkeypatch.setattr(plane_maintenance, "wal_size", lambda _root: 10 ** 9, raising=False)
        told = night(root)
        assert told.data["system_events"] == 2 and "write-ahead file" in told.data["stopped"]

    @pytest.mark.parametrize("change, word", [
        pytest.param(lambda root, patch: copies(root)[0].unlink(), "copy", id="the-copy-goes"),
        pytest.param(lambda root, patch: _disk(patch, used=10 ** 12, free=10 ** 8), "free", id="the-disk-fills"),
    ])
    def test_the_night_ends_when_a_condition_ends_in_the_middle_of_it(
            self, root, small_steps, monkeypatch, change, word):
        put(root, *OLD_KINDS * 5, days=40)
        night(root)
        monkeypatch.setattr(plane_maintenance, "sleep", lambda seconds: change(root, monkeypatch), raising=False)
        told = night(root)
        assert told.data["system_events"] == 2 and len(left(root)) == 8
        assert told.data["first_pass_complete"] is False and word in told.data["stopped"]

    @pytest.mark.parametrize("free, gone", [(10 ** 9 - 1, 0), (10 ** 9, 2)])
    def test_nothing_goes_while_the_disk_is_nearly_full(self, root, monkeypatch, free, gone):
        """A deletion writes, too."""
        put(root, *OLD_KINDS, days=40)
        night(root)
        _disk(monkeypatch, used=10 ** 12, free=free)
        if gone:
            night(root)
        else:
            with pytest.raises(CommandFailure, match="free"):
                night(root)
        assert len(left(root)) == 2 - gone


class TestAfterTheFirstPass:
    def test_old_rows_go_without_the_copy_and_none_is_made_again(self, root):
        put(root, *OLD_KINDS, days=40)
        put(root, *OLD_KINDS, days=25)
        night(root)
        night(root)
        copies(root)[0].unlink()
        later(root, 10)
        told = night(root)
        assert told.data["system_events"] == 2 and left(root) == []
        assert copies(root) == []

    def test_a_record_without_old_rows_never_gets_a_copy(self, root):
        put(root, *OLD_KINDS, days=5)
        assert night(root).data["first_pass_complete"] is True
        later(root, 40)
        assert night(root).data["system_events"] == 2
        assert left(root) == [] and copies(root) == [] and not note(root).exists()

    def test_a_row_whose_clock_ran_ahead_goes_once_its_date_is_old(self, root):
        """The pass goes on behind it, and later nights still find it."""
        put(root, "tool_call", days=40)
        put(root, "wip_uncommitted", days=20)
        put(root, "tool_call", days=38)
        put(root, "fleet_rescue", days=1)
        night(root)
        assert night(root).data["system_events"] == 2 and left(root) == ["wip_uncommitted", "fleet_rescue"]
        later(root, 15)
        assert night(root).data["system_events"] == 1 and left(root) == ["fleet_rescue"]

    def test_a_later_night_does_not_walk_through_what_stays(self, tmp_path):
        """The other kinds are kept for good, so a walk through them would grow with the age of the record."""
        def work(kept):
            root = plane_root(tmp_path / str(kept), initialize=True)
            put(root, *["fleet_rescue"] * kept, days=60)
            put(root, *OLD_KINDS, days=1)
            steps = []
            with closing(connect(db_file(root))) as conn:
                sum(retention.prune_system_events(conn))
                conn.set_progress_handler(lambda: steps.append(1), 1)
                sum(retention.prune_system_events(conn))
                conn.set_progress_handler(None, 1)
            return len(steps)

        assert work(400) - work(4) < 396, "less than one step for each row more that is kept"


class TestWhatAPersonSees:
    def test_the_doctor_names_every_copy_and_says_when_it_can_go(self, root, monkeypatch, capsys):
        put(root, *OLD_KINDS, days=40)
        assert doctor(root, monkeypatch, capsys) == []
        night(root)
        note(root).unlink()
        night(root)
        first, second = copies(root)
        for words in ({first: "it can go", second: "keep it"}, {first: "it can go", second: "it can go"}):
            said = doctor(root, monkeypatch, capsys)
            assert [status for status, _ in said] == ["ok", "ok"]
            for (copy, word), (_, detail) in zip(words.items(), said):
                assert str(copy) in detail and word in detail
            night(root)

    def test_a_dry_run_says_what_the_night_would_do_and_changes_nothing(self, root):
        def dry():
            before = left(root), copies(root), note(root).exists() and note(root).read_text()
            told = night(root, dry_run=True)
            assert (left(root), copies(root), note(root).exists() and note(root).read_text()) == before
            return told.data["system_events"], " ".join(told.lines)

        put(root, *OLD_KINDS, days=40)
        would, said = dry()
        assert would == 0 and "copy" in said and "2 row(s)" in said
        night(root)
        would, said = dry()
        assert would == 2 and "copy" not in said
        night(root)
        assert dry()[0] == 0
