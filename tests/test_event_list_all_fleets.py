"""#1585: `event list --all-fleets` lists every fleet's events to the operator, newest first, and refuses a bot.
`event list --bot`, in one fleet and in all, also lists the events that name the bot, and marks them."""

import json
import subprocess
import sys
from types import SimpleNamespace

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
ABOUT = ("--bot finds the events recorded for the bot and those that list it by name,"
         " not a name that stands only in an event's text.")


def _at(minute):
    return f"2026-06-10T10:{minute:02d}:00+00:00"


def _away(root, bot, etype, minute, data=None):
    [landed] = emit_batch(root, [{
        "event_type": "system", "emitter": "pulse", "fleet": GONE, "occurred_at": _at(minute),
        "source_ref": "fleet-events:sha:" + "cd" * 14 + f"{minute:04d}",
        "payload": {"event": etype, "subject_kind": "actor", "subject": f"bot:{GONE}/{bot}",
                    "data": {"source": "pulse", "legacy_ts": _at(minute), "data": data or {}}}}])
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


def _slot(fleet, bot):
    return {"slot": 0, "previous": {"fleet": fleet, "bot": bot, "pid": 1}, "across_reset": False}


@pytest.fixture
def naming(tmp_path):
    """Rows of F, two in each minute. ``found`` are w1's, newest first, each with what ties it to w1; the rest only
    look like it."""
    root, *_ = _scene(tmp_path)
    found, landed = [], []

    def put(bot, etype, data, match=None):
        landed.append(_land(root, bot, etype, _at(len(landed) // 2), data,
                            source="alert" if bot == "fleet" else "pulse"))
        if match:
            found.insert(0, (landed[-1], match))
        return landed[-1]

    put("w1", "session_missing", {"session": "w1"}, "about")
    put("fleet", "keepalive_silent", {"reason": "not watched: w2 and w1", "bots": ["w2", "w1"]}, "names")
    put("fleet", "keepalive_silent", {"reason": "not watched: w10", "bots": ["w10"]})
    put("fleet", "key_problem_opened", {"key": "MADE_UP", "bots": ["w1", "w2"]}, "names")
    put("fleet", "key_changed", {"key": "MADE_UP", "bot": "w1"}, "names")
    put("fleet", "fleet_alert", {"reason": "w1 needs a look"})  # only in its text
    put("w2", "heavy_slot_unreleased", _slot(F, "w1"), "names")
    put("w2", "heavy_slot_ticket_dropped", {"ticket": {"n": 1, "fleet": F, "bot": "w1"}, "silent_s": 5}, "names")
    put("fleet", "fleet_notice", {"reason": "no type that keeps names", "bots": ["w1"]})
    put("fleet", "bridge_down", {"reason": "not where an alert keeps them", "bot": "w1"})
    put("w1", "heavy_slot_unreleased", _slot(F, "w1"), "about")  # its own row, which names it too
    put("fleet", "restart_failed", {"reason": "x" * 17_000, "bots": ["w1"]})  # too large to keep
    return SimpleNamespace(root=root, found=found, elsewhere=put("w2", "heavy_slot_unreleased", _slot(GONE, "w1")),
                           nowhere=put("w2", "heavy_slot_unreleased", _slot(None, "w1")))


def _matches(data):
    return [(one["event_id"], one["match"]) for one in data["items"]]


@pytest.mark.parametrize("typed", ["w1", "W1"])
def test_a_bots_rows_are_those_recorded_for_it_and_those_that_list_it_by_name(naming, capsys, typed):
    root, found = naming.root, naming.found
    assert _matches(_data(capsys, root, "--bot", typed, fleet=F)) == found
    lines = _list(capsys, root, "--bot", typed, fleet=F).splitlines()[:-1]
    for line, (event_id, match) in zip(lines, found, strict=True):
        columns = line.split("\t")
        assert columns[0] == event_id and len(columns) == 6, line
        assert (columns[2] == "w1") is (match == "about"), line  # for whom it is recorded stays to be seen
        assert columns[5].startswith(f"(names {typed}) ") is (match == "names"), line


def test_without_a_bot_no_row_is_matched_and_the_fleets_own_stay_as_they_were(naming, capsys):
    every = _data(capsys, naming.root, fleet=F)["items"]
    assert {one["match"] for one in every} == {None} and any(one["detail_truncated"] for one in every)
    assert "(names " not in _list(capsys, naming.root, fleet=F)
    assert _matches(_data(capsys, naming.root, "--bot", "fleet", fleet=F)) == [
        (one["event_id"], "about") for one in every if one["bot"] == "fleet"]


def test_pages_count_both_kinds_of_rows_and_neither_lose_nor_repeat_one(naming, capsys):
    pages, cursor = [], None
    for _ in naming.found:
        data = _data(capsys, naming.root, "--bot", "w1", "--limit", "2",
                     *(["--cursor", cursor] if cursor else []), fleet=F)
        pages.append(_matches(data))
        cursor = data["next_cursor"]
        if cursor is None:
            break
    assert [len(page) for page in pages] == [2, 2, 2, 1] and sum(pages, []) == naming.found


def test_the_other_filters_hold_for_the_rows_that_name_the_bot(naming, capsys):
    found = _data(capsys, naming.root, "--bot", "w1", fleet=F)["items"]
    for asked, kept in (
            (("--type", "keepalive_silent"), [one for one in found if one["type"] == "keepalive_silent"]),
            (("--source", "alert"), [one for one in found if one["source"] == "alert"]),
            (("--critical",), [one for one in found if one["severity"] == "critical"]),
            (("--since", _at(2)), [one for one in found if one["occurred_at"] >= "2026-06-10T10:02:00Z"])):
        assert 0 < len(kept) < len(found), asked
        assert _data(capsys, naming.root, "--bot", "w1", *asked, fleet=F)["items"] == kept, asked


def test_over_all_fleets_a_row_can_name_a_bot_of_another_fleet_and_says_so(naming, operator, capsys):
    root = naming.root
    abroad = _away(root, "w3", "heavy_slot_unreleased", 40, _slot(F, "w1"))
    theirs = _away(root, "w1", "session_missing", 41)
    marks = {columns[0]: columns[6].partition(") ")[0] for columns in (
        line.split("\t") for line in _list(capsys, root, "--bot", "w1").splitlines()) if len(columns) == 7
        and columns[6].startswith("(")}
    assert marks == {**{event_id: "(names w1" for event_id, match in naming.found if match == "names"},
                     naming.nowhere: "(names w1", naming.elsewhere: "(names w1 of another fleet",
                     abroad: "(names w1 of another fleet"}
    assert _matches(_data(capsys, root, "--bot", "w1")) == [
        (theirs, "about"), (abroad, "names"), (naming.nowhere, "names"), (naming.elsewhere, "names"), *naming.found]
