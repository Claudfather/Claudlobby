"""`host hold set` and `lift` (#2160): the operator's two commands and the rows they leave."""

from __future__ import annotations

import calendar
import json
from pathlib import Path
import subprocess
import time

import pytest

from claudlobby.__main__ import main
from claudlobby.commands import operator_context
from claudlobby.paths import Paths
from claudlobby.plane import emit_api
from claudlobby.plane.registries import SYSTEM_EVENT_SEVERITY
from claudlobby.plane.retention import PRUNABLE_SYSTEM_EVENTS
from tests.conftest import constructed_env, read_fleet_events
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — selected activation
from tests.package_fixtures import source_package
from tests.test_brief import _seed_plane_for
from tests.test_releases import installed  # noqa: F401 — cold fixture dependency
from tests.test_task_write_cli import _call, active  # noqa: F401 — real selected activation fixture

SCRIPT = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts" / "heavy-slot.py"
SET = ("host", "hold", "set", "--reason", "made-up reason", "--by", "made-up operator")
LIFT = ("host", "hold", "lift", "--by", "another operator")


@pytest.fixture
def computer(active, monkeypatch):  # noqa: F811
    """A made-up data folder, and the roots the operator check was asked about.

    The check of the service manager's units is stood in for; the refusal of a bot session is the real one.
    """
    root, _release = active
    _seed_plane_for(Paths(root=root, fleet_dir=None, package=source_package()), "north")
    asked = []
    real = operator_context.require_operator_context

    def check(where=None, **_kwargs):
        asked.append(where)
        real()

    monkeypatch.setattr(operator_context, "require_operator_context", check)
    return root, asked


def _file(root: Path) -> Path:
    return root / "state" / "heavy-slot" / "hold"


def _epoch(text: str) -> int:
    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


def _rows(root: Path, kind: str) -> list:
    rows = [json.loads(line) for line in read_fleet_events(root).splitlines() if line]
    return [row["data"] for row in rows if row["type"] == kind]


def test_set_writes_the_hold_and_a_row_that_is_kept(computer, capsys):
    root, asked = computer
    before = int(time.time())
    data = _call(capsys, root, *SET)["data"]
    record = json.loads(_file(root).read_text())
    assert (record["reason"], record["set_by"]) == ("made-up reason", "made-up operator")
    assert before <= _epoch(record["set_at"]) <= time.time()
    assert _epoch(record["until"]) - _epoch(record["set_at"]) == 3600  # an hour where none is named
    assert data["until"] == record["until"]
    assert _rows(root, "host_hold_set") == [
        {"reason": "made-up reason", "by": "made-up operator", "until": record["until"]}]
    assert asked == [None]  # the quick check: a busy computer can still be held
    listed = _call(capsys, root, "event", "list", "--host")["data"]
    assert "host_hold_set" in json.dumps(listed)  # where the operator reads it
    for kind in ("host_hold_set", "host_hold_lifted"):
        assert SYSTEM_EVENT_SEVERITY[kind] == "notice" and kind not in PRUNABLE_SYSTEM_EVENTS


def test_the_slot_reads_what_set_wrote(computer, capsys, tmp_path):  # noqa: F811
    root, _asked = computer
    _call(capsys, root, *SET, "--minutes", "30")
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_input": {"command": "pytest tests/test_a.py"}}
    env = constructed_env(CLAUDLOBBY_ROOT=root, HEAVY_SLOT_EVENTS_FILE=tmp_path / "events.jsonl",
                          FLEET_NAME="north", BOT_ID="alex", TZ="UTC")
    p = subprocess.run([str(SCRIPT), "hook"], input=json.dumps(payload), env=env, capture_output=True,
                       text=True, timeout=60)
    assert json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny", p.stderr


def test_set_says_whom_it_holds(computer, capsys):
    root, _asked = computer
    assert main(["--root", str(root), *SET]) == 0
    said = capsys.readouterr().out
    assert "until " in said and "whoever asks the slot" in said and "host hold lift" in said


def test_a_second_set_replaces_the_hold(computer, capsys):
    root, _asked = computer
    _call(capsys, root, *SET)
    _call(capsys, root, *SET, "--minutes", "1440")
    record = json.loads(_file(root).read_text())
    assert _epoch(record["until"]) - _epoch(record["set_at"]) == 86400
    assert len(_rows(root, "host_hold_set")) == 2


def test_lift_removes_the_file_and_records_whose_hold_it_was(computer, capsys):
    root, asked = computer
    _call(capsys, root, *SET)
    since = json.loads(_file(root).read_text())["set_at"]
    _call(capsys, root, *LIFT)
    assert not _file(root).exists()
    assert _rows(root, "host_hold_lifted") == [{"by": "another operator", "hold_since": since}]
    assert asked == [None, root]  # lift asks the service manager, whole


def test_lift_with_no_hold_says_so_and_names_the_render_hold(computer, capsys):
    root, _asked = computer
    error = _call(capsys, root, *LIFT, expected=3)["error"]["message"]
    assert "no host hold" in error and "lift-hold" in error
    assert _rows(root, "host_hold_lifted") == []


def test_lift_of_a_hold_that_has_ended_clears_the_file_and_records_no_lift(computer, capsys):
    root, _asked = computer
    _file(root).parent.mkdir(parents=True, exist_ok=True)
    _file(root).write_text(json.dumps({"reason": "r", "set_by": "s", "set_at": "2001-01-01T00:00:00Z",
                                       "until": "2001-01-01T01:00:00Z"}))
    error = _call(capsys, root, *LIFT, expected=3)["error"]["message"]
    assert "no host hold" in error
    assert not _file(root).exists() and _rows(root, "host_hold_lifted") == []


def test_every_bot_session_is_refused_and_nothing_changes(computer, capsys, monkeypatch):
    root, _asked = computer
    _call(capsys, root, *SET)
    before = _file(root).read_bytes()
    for name in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE"):
        with monkeypatch.context() as session:
            session.setenv(name, "alex")
            for argv in (SET, LIFT):
                error = _call(capsys, root, *argv, expected=4)["error"]["message"]
                assert "operator shell" in error, (name, argv)
    assert _file(root).read_bytes() == before
    assert len(_rows(root, "host_hold_set")) == 1 and _rows(root, "host_hold_lifted") == []


def test_set_refuses_what_it_cannot_hold_to(computer, capsys):
    root, _asked = computer
    for reason, by, minutes in (("", "b", "60"), ("two\nlines", "b", "60"), ("r" * 201, "b", "60"),
                                ("r", " ", "60"), ("r", "b" * 65, "60"), ("r", "b", "0"),
                                ("r", "b", "1441")):
        _call(capsys, root, "host", "hold", "set", "--reason", reason, "--by", by, "--minutes", minutes,
              expected=2)
    _call(capsys, root, "--fleet", "north", *SET, expected=2)  # a hold belongs to no team
    assert not _file(root).exists()


def test_a_record_that_fails_leaves_the_hold_standing_and_says_so(computer, capsys, monkeypatch):
    root, _asked = computer

    def down(*_args, **_kwargs):
        raise RuntimeError("the shared record is away")

    monkeypatch.setattr(emit_api, "emit_batch", down)
    error = _call(capsys, root, *SET, expected=11)["error"]["message"]
    assert "set, not recorded" in error and _file(root).exists()
    error = _call(capsys, root, *LIFT, expected=11)["error"]["message"]
    assert "lifted, not recorded" in error and not _file(root).exists()
