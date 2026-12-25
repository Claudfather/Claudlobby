"""A paused fleet's check-in beat (#2065), as claudlobby/_runtime_scripts/manager-checkin.sh
reads the pause: held while the record is there, and held on a record it cannot
read until the beat's ceiling. The stubs and the run are test_manager_checkin.py's.
That a usage limit's row and log line did not change is held there
(`test_a_manager_held_by_a_usage_limit_gets_no_checkin` and the three after it).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time

import pytest

from tests import test_manager_checkin as checkin
from tests.plane_fixtures import _checkin_decision, _checkin_triggered, _receipt_history
from tests.test_manager_checkin import (_beat_log_tail, _dispatched, _events, _held, _log,
                                        _other_work, _plane_argv, _quiet_tick, _real_plane, _run)


SINCE = "2026-12-25T14:00:00Z"
TRICKY = 'say "no" \\ café — ", "since": "1999-01-01T00:00:00Z'
AS_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root reads and searches past mode 000")


def _line(by: str = "operator", reason: str = "hold everything") -> str:
    record = {"by": by, "reason": reason, "request_id": "00000000-0000-4000-8000-000000000000", "since": SINCE}
    return json.dumps(record, sort_keys=True) + "\n"


def _record(tmp_path: Path, text: str | None = None, fleet: str = "f") -> Path:
    path = tmp_path / "state" / "fleet-pause" / f"{fleet}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if text is not None:
        path.write_text(text, encoding="utf-8")
    return path


def _beat(tmp_path: Path, scratch_plane_env, **env: str) -> str:
    """One tick; what it dispatched."""
    (tmp_path / "dispatch_capture").unlink(missing_ok=True)
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}], env_extra=env,
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    return _dispatched(tmp_path)


def test_a_paused_fleet_gets_no_beat_and_nothing_else_is_asked(tmp_path, *, scratch_plane_env):
    _record(tmp_path, _line())
    _other_work(tmp_path, 257)  # a queue that would hold the beat, were it read
    assert _beat(tmp_path, scratch_plane_env, STUB_SESSION_RC="1") == ""  # so would a dead session
    assert _held(tmp_path) == [("checkin_skipped", "paused", "mgr")]
    assert not (tmp_path / "busy_calls").exists()
    assert _plane_argv(tmp_path) == []
    note = f"SKIP f/mgr -- fleet paused since {SINCE}, by operator, not firing"
    assert note in _beat_log_tail(tmp_path)

    row = '{"bot":"mgr","type":"checkin_skipped","data":{"bot":"mgr","reason":"paused"}}\n'
    assert _beat(tmp_path, scratch_plane_env, STUB_PLANE_SKIPPED=row) == ""
    assert len(_events(tmp_path)) == 1
    assert _log(tmp_path).count(note) == 2


@pytest.mark.parametrize("text, reason, note", [
    (_line(), "paused", f"fleet paused since {SINCE}, by operator, not firing"),
    ("half a rec", "pause_unreadable", "the pause record {record} cannot be read, so the beat holds"),
])
def test_a_pause_that_comes_while_a_beat_is_on_its_way_holds_it(tmp_path, monkeypatch, text, reason, note,
                                                                *, scratch_plane_env):
    """`fleet pause` answers between the first look and the send: the stand-in for the Plane's reader puts the
    record there, and it is asked in between. One that cannot be read holds this tick too, though no check-in
    went out for longer than the ceiling."""
    record, ready = _record(tmp_path), tmp_path / "ready.json"
    ready.write_text(text, encoding="utf-8")
    puts = (f"import os\nif os.path.exists({str(ready)!r}):\n"
            f"    os.replace({str(ready)!r}, {str(record)!r})\n")
    monkeypatch.setattr(checkin, "STUB_PLANE_LOOKUP",
                        checkin.STUB_PLANE_LOOKUP.replace("import os\n", puts, 1))
    assert _beat(tmp_path, scratch_plane_env) == ""
    assert record.exists() and _plane_argv(tmp_path) != []
    assert _held(tmp_path) == [("checkin_skipped", reason, "mgr")]
    assert f"SKIP f/mgr -- {note.format(record=record)}" in _log(tmp_path)


def test_end_to_end_a_quiet_fleet_is_held_and_fires_once_resumed(tmp_path, monkeypatch, *, scratch_plane_env):
    """The shipped reader over a real Plane, and the real pause and resume. Only who
    asks and the admitted runtime are made up."""
    from claudlobby import fleet_pause

    @contextmanager
    def admitted(root, fleet, identity):
        yield root, "f", "operator", None

    monkeypatch.setattr(fleet_pause, "_admitted", admitted)
    _real_plane(tmp_path)
    _receipt_history(tmp_path)
    _checkin_triggered(tmp_path, datetime.now(timezone.utc).isoformat())
    _checkin_decision(tmp_path, 1)
    time.sleep(1.1)  # --min-gap-s 0 still holds a beat stamped in this same second
    assert _quiet_tick(tmp_path, scratch_plane_env)[:2] == ("", ["checkin_skipped:unchanged"])

    assert fleet_pause.pause_fleet(root=tmp_path, fleet="f", reason="hold").recording == "committed"
    assert _quiet_tick(tmp_path, scratch_plane_env)[:2] == ("", ["checkin_skipped:paused"])

    assert fleet_pause.resume_fleet(root=tmp_path, fleet="f").recording == "committed"
    sent, rows, log = _quiet_tick(tmp_path, scratch_plane_env)
    assert (sent, rows) == ("mgr\t/checkin", ["checkin_triggered:"])
    assert log[-2].endswith("FIRE f/mgr -- changed since the last beat: resumed (1)")


def test_another_fleets_pause_does_not_hold_this_one(tmp_path, *, scratch_plane_env):
    _record(tmp_path, _line(), fleet="g")
    assert _beat(tmp_path, scratch_plane_env) == "mgr\t/checkin"
    assert [e["type"] for e in _events(tmp_path)] == ["checkin_triggered"]


def test_a_reason_cannot_pass_for_another_field(tmp_path, *, scratch_plane_env):
    _record(tmp_path, _line(by="bot:f/mgr", reason=TRICKY))
    assert _beat(tmp_path, scratch_plane_env) == ""
    assert f"fleet paused since {SINCE}, by bot:f/mgr, not firing" in _log(tmp_path)


def test_the_record_fleet_pause_writes_is_read_as_paused(tmp_path, *, scratch_plane_env):
    from claudlobby.pause_record import write_pause
    write_pause(tmp_path, "f", by="bot:f/mgr", reason=TRICKY, request_id="00000000-0000-4000-8000-000000000000")
    assert _beat(tmp_path, scratch_plane_env) == ""
    assert _held(tmp_path) == [("checkin_skipped", "paused", "mgr")]
    assert ", by bot:f/mgr, not firing" in _log(tmp_path)


def _closed_folder(path: Path) -> None:
    path.write_text(_line())
    path.parent.chmod(0)


def _link_to_a_record(path: Path) -> None:
    other = path.with_name("other.json")
    other.write_text(_line())
    path.symlink_to(other)


def _no_permission(path: Path) -> None:
    path.write_text(_line())
    path.chmod(0)


@pytest.mark.parametrize("spoil", [
    pytest.param(lambda p: p.write_text('{"by": "operator", "reason": \n'), id="damaged"),
    pytest.param(lambda p: p.write_text(_line().rstrip("\n")), id="no-newline"),
    pytest.param(lambda p: p.write_text(_line() * 2), id="second-line"),
    pytest.param(lambda p: p.write_text(_line(reason="")), id="empty-reason"),
    pytest.param(lambda p: p.write_text(_line(reason="a\nb")), id="line-break-in-reason"),
    pytest.param(_no_permission, id="no-read-permission", marks=AS_ROOT),
    pytest.param(_closed_folder, id="closed-folder", marks=AS_ROOT),
    pytest.param(Path.mkdir, id="a-folder-in-its-place"),
    pytest.param(lambda p: p.symlink_to(p.with_name("nowhere")), id="dangling-link"),
    pytest.param(_link_to_a_record, id="link-to-a-record"),
])
def test_a_record_that_cannot_be_read_holds_until_the_ceiling(tmp_path, spoil, *, scratch_plane_env):
    record = _record(tmp_path)
    spoil(record)
    try:
        assert _beat(tmp_path, scratch_plane_env, STUB_PLANE_LAST_BEAT_AGO_S="3600") == ""
        assert _held(tmp_path) == [("checkin_skipped", "pause_unreadable", "mgr")]
        held = _beat_log_tail(tmp_path)
        assert f"SKIP f/mgr -- the pause record {record} cannot be read, so the beat holds" in held
        assert "`fleet resume` removes the record" in held
        # past the 21600 s ceiling
        assert _beat(tmp_path, scratch_plane_env, STUB_PLANE_LAST_BEAT_AGO_S="30000") == "mgr\t/checkin"
        assert (f"WARN f/mgr -- the pause record {record} cannot be read, but no check-in went out "
                "in the last 21600s, so this beat goes on") in _log(tmp_path)
    finally:
        record.parent.chmod(0o700)
        if record.is_file():
            record.chmod(0o600)


def test_at_a_max_quiet_of_zero_an_unreadable_record_lets_nothing_out(tmp_path, *, scratch_plane_env):
    _record(tmp_path, "damaged\n")
    assert _beat(tmp_path, scratch_plane_env, STUB_PLANE_LAST_BEAT_AGO_S="30000", CHECKIN_MAX_QUIET_S="0") == ""
    assert _held(tmp_path) == [("checkin_skipped", "pause_unreadable", "mgr")]


@pytest.mark.parametrize("text,reason", [
    (_line(reason=TRICKY), "paused"),
    (_line(reason="café").replace("\\u00e9", "é"), "paused"),
    ("damaged\n", "pause_unreadable"),
], ids=["paused", "raw-utf8", "unreadable"])
def test_the_bin_bash_reads_it_the_same(tmp_path, text, reason, *, scratch_plane_env):
    """/bin first in PATH: on macOS that is bash 3.2."""
    _record(tmp_path, text)
    assert _beat(tmp_path, scratch_plane_env, PATH=f"/bin{os.pathsep}{os.environ['PATH']}",
                 STUB_PLANE_LAST_BEAT_AGO_S="3600") == ""
    assert _held(tmp_path) == [("checkin_skipped", reason, "mgr")]
