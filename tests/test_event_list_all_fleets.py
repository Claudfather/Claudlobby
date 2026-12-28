"""#1585: `event list --all-fleets` lists every fleet's events to the operator, newest first, and refuses a bot."""

import json
import subprocess
import sys

import pytest

from claudlobby.__main__ import main
from claudlobby.commands import operator_context
from claudlobby.plane.emit_api import emit_batch
from tests.plane_fixtures import F, _env, _scene
from tests.plane_setup import initialize_plane
from tests.test_event_list_host import _host_row
from tests.test_plane_events_door import _drop_plane, _land

GONE = "gone"  # a fleet that the record holds and that has no folder here
NOTE = "The computer's own events are not in this list: `claudlobby event list --host` shows them."
ABOUT = "--bot matches the bot an event is about, not a bot it only names."


def _at(minute):
    return f"2026-06-10T10:{minute:02d}:00+00:00"


def _away(root, bot, etype, minute):
    [landed] = emit_batch(root, [{
        "event_type": "system", "emitter": "pulse", "fleet": GONE, "occurred_at": _at(minute),
        "source_ref": "fleet-events:sha:" + "cd" * 14 + f"{minute:04d}",
        "payload": {"event": etype, "subject_kind": "actor", "subject": f"bot:{GONE}/{bot}",
                    "data": {"source": "pulse", "legacy_ts": _at(minute), "data": {}}}}])
    assert landed.status == "committed", landed
    return landed.event_id


@pytest.fixture
def scene(tmp_path):
    """Fleet F is declared here, GONE is only in the record, and their rows take turns in time."""
    root, *_ = _scene(tmp_path)
    ids = [_land(root, "w1", "session_missing", _at(1), {"session": "w1"}),
           _away(root, "w1", "session_missing", 2),
           _land(root, "w2", "bridge_down", _at(3)),
           _away(root, "w3", "bridge_down", 4),
           _land(root, "fleet", "reload_failed", _at(5), {"reason": "of the team"})]
    return root, ids


@pytest.fixture
def operator(monkeypatch):
    """The command as an operator's shell runs it: only an installed computer can tell that it is one."""
    asked = []
    monkeypatch.setattr(operator_context, "require_operator_context", asked.append)
    return asked


def _list(capsys, root, *args, fleet=None, code=0):
    capsys.readouterr()
    got = main(["--root", str(root), *(["--fleet", fleet] if fleet else []), "event", "list",
                *([] if fleet else ["--all-fleets"]), *args])
    told = capsys.readouterr()
    assert (got == 0) is (code == 0), told
    return told.out


def _data(capsys, root, *args, **kw):
    return json.loads(_list(capsys, root, "--json", *args, **kw))["data"]


def test_every_fleets_events_are_listed_newest_first_each_with_its_fleet(scene, operator, capsys):
    root, ids = scene
    _host_row(root)  # the computer's own: not in this list
    data = _data(capsys, root)
    assert data["fleet"] is None and operator == [root]
    assert [(one["event_id"], one["fleet"], one["bot"]) for one in data["items"]] == [
        (ids[4], F, "fleet"), (ids[3], GONE, "w3"), (ids[2], F, "w2"), (ids[1], GONE, "w1"), (ids[0], F, "w1")]
    lines = _list(capsys, root).splitlines()
    assert lines[0].split("\t")[:5] == [ids[4], "2026-06-10T10:05:00Z", F, "fleet", "reload_failed"]
    assert lines[1].split("\t")[2:4] == [GONE, "w3"]  # no folder here any more, and its rows still show
    assert lines[-2] == NOTE and lines[-1].startswith("coverage:")


def test_one_fleets_list_has_no_fleet_column_and_no_new_line(scene, capsys):
    root, ids = scene
    lines = _list(capsys, root, fleet=F).splitlines()
    assert lines[0].split("\t")[:4] == [ids[4], "2026-06-10T10:05:00Z", "fleet", "reload_failed"]
    assert NOTE not in lines


def test_a_bot_is_refused_before_anything_is_read(scene):
    root, _ = scene
    for plane in ("there", "gone"):
        told = subprocess.run([sys.executable, "-m", "claudlobby", "--root", str(root), "event", "list",
                               "--all-fleets", "--json"],
                              capture_output=True, text=True, timeout=180, env=_env(root, BOT_ID="w1"))
        error = json.loads(told.stdout)["error"]
        assert told.returncode and error["code"] == "conflict" and "operator shell" in error["message"], plane
        assert "session_missing" not in told.stdout + told.stderr
        _drop_plane(root)


@pytest.mark.parametrize("before, args, words", [
    (("--fleet", F), (), "--all-fleets reads every fleet: leave out --fleet"),
    ((), ("--host",), "--host and --all-fleets read different rows: leave out --all-fleets for the computer's,"
                      " or --host for the fleets'"),
])
def test_all_fleets_is_refused_with(scene, capsys, before, args, words):
    root, _ = scene
    assert main(["--root", str(root), *before, "event", "list", "--all-fleets", "--json", *args]) != 0
    error = json.loads(capsys.readouterr().out)["error"]
    assert (error["code"], error["message"]) == ("invalid_argument", words)


def test_the_filters_reach_every_fleet_and_a_bot_name_counts_in_each(scene, operator, capsys):
    root, ids = scene

    def shown(*args):
        return [(one["fleet"], one["event_id"]) for one in _data(capsys, root, *args)["items"]]

    assert shown("--bot", "w1") == [(GONE, ids[1]), (F, ids[0])]
    assert shown("--type", "bridge_down") == [(GONE, ids[3]), (F, ids[2])]
    assert shown("--since", "2026-06-10T10:04:00Z") == [(F, ids[4]), (GONE, ids[3])]
    assert shown("--source", "nobody") == []
    critical = [(one["fleet"], one["event_id"]) for one in _data(capsys, root)["items"]
                if one["severity"] == "critical"]
    assert critical and shown("--critical") == critical


def test_a_cursor_goes_through_every_fleet_and_holds_for_this_scope_only(scene, operator, capsys):
    root, ids = scene
    seen, cursor, first = [], None, None
    for _ in range(4):
        data = _data(capsys, root, "--limit", "2", *(["--cursor", cursor] if cursor else []))
        seen += [one["event_id"] for one in data["items"]]
        cursor = data["next_cursor"]
        first = first or cursor
        if cursor is None:
            break
    assert seen == ids[::-1] and cursor is None
    own = _data(capsys, root, "--limit", "2", fleet=F)["next_cursor"]
    for fleet, token in ((F, first), (None, own)):
        told = json.loads(_list(capsys, root, "--json", "--limit", "2", "--cursor", token, fleet=fleet, code=1))
        assert told["error"]["code"] == "invalid_argument", told


def test_an_empty_list_says_all_fleets_and_claims_no_bot_it_cannot_know_of(tmp_path, operator, capsys):
    root, *_ = _scene(tmp_path)
    initialize_plane(root)

    def said(*args):
        lines = _list(capsys, root, *args).splitlines()
        assert lines[-1].startswith("coverage:"), lines
        return lines[:-1]

    looked = "Looked at: all fleets; --bot w9; --type bot_hold; no --since."
    asked = ("--bot", "w9", "--type", "bot_hold")
    assert said(*asked) == ["No events found.", looked, ABOUT, "No bot of that name in any fleet.", NOTE]
    assert said("--bot", "W1", "--type", "bot_hold")[2:] == [ABOUT, NOTE]  # declared in F
    _away(root, "w1", "bridge_down", 2)  # a fleet with no folder: who its bots were is not known
    assert said(*asked) == ["No events found.", looked, ABOUT, NOTE]
