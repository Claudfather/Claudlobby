"""update-status asked with bots_version: which bots the start or update on record has brought up."""

import base64
import json
import os
import subprocess
import time
import types

import pytest

from claudlobby import git_update as updater
from claudlobby.git_update import UpdateError, browser_bots, browser_status
from tests.test_host_install import (REQUEST_ID, ROOT, SUMMARY_BASE, UPDATE_KEYS, _bot, _launched, _prepared, _record,
                                     _rewrite, invoke_update, local_install_source, payload, update_frame)  # noqa: F401

FLEET = "web-app"
#: A team's bots, each with the seconds its unit waits before it starts: the lead the fewest.
TEAM = (("lead", 0), ("engineer", 3), ("reviewer", 6))
PULSE = FLEET + ".pulse.timer"


def units(team=TEAM, **marks):
    """The units of a team's start in the order the store saves them, by name: its bots, each as the restore has marked
    it, and one timed job."""
    rows = dict(_bot(FLEET, name, wait, **marks.get(name, {})) for name, wait in team)
    rows[PULSE] = {"intent": {"target": PULSE, "manager": "Linux", "bot_binding": None, "disposition": "resident",
                              "declaration": {"fleet": FLEET, "bot": None}}, **marks.get("pulse", {})}
    return dict(sorted(rows.items()))


def crowd(count, length=64):
    """`count` bots of one team, whose name and their own have `length` characters each."""
    return dict(_bot("f" * length, f"{index:02d}".ljust(length, "b"), index) for index in range(count))


def restoring(consumers, **more):
    return {**SUMMARY_BASE, "phase": "restore", "consumers": consumers, **more}


def listed(*states, team=TEAM):
    return [{"fleet": FLEET, "bot": name, "state": state} for (name, _wait), state in zip(team, states)]


def through(monkeypatch, reply, **how):
    """The status that the script makes of one answer of the updater's to `status --browser-status`."""
    module = payload()
    monkeypatch.setattr(module, "launch", lambda *args, **_k: subprocess.CompletedProcess(args, 0, reply.encode()))
    return module.read_record(None, None, None, None, **how)


# What may be asked.

@pytest.mark.parametrize("value", [2, 0, "1", True, None])
def test_only_version_1_is_read_and_never_beside_the_progress_view(value):
    module = payload()
    base = {"schema_version": 1, "expected_uid": os.getuid()}
    assert module.update_request("update-status", {**base, "bots_version": 1})
    assert not module.update_request("update-status", {**base, "bots_version": value})
    assert not module.update_request("update-status", {**base, "bots_version": 1, "browser_status_version": 2})
    assert module.update_request("update-status", {**base, "bots_version": 1, "detail_version": 1, "closed_version": 1})
    # Only the read takes it.
    assert not module.update_request("update-continue", {**base, "request_id": REQUEST_ID, "bots_version": 1})
    assert not module.update_request("update", {**base, "expected_installed_revision": "a" * 40,
                                                "target_revision": "b" * 40, "bots_version": 1})


def test_the_fullest_question_is_still_one_line_that_the_script_reads():
    """Every key that may stand beside it, each at its longest, within the 512 bytes of a request."""
    module = payload()
    asked = {"schema_version": 1, "expected_uid": 2**32 - 2, "compare_revision": "a" * 40, "detail_version": 1,
             "ingress_node_key": "nodekey:" + "a" * 64, "system_leaf_sha256": "b" * 64, "closed_version": 1,
             "bots_version": 1}
    raw = (json.dumps(asked, sort_keys=True, separators=(",", ":")) + "\n").encode()
    reader, writer = os.pipe()
    os.write(writer, raw)
    os.close(writer)
    try:
        assert len(raw) <= 512 and module.request(reader, time.monotonic() + 10, "update-status") == asked
    finally:
        os.close(reader)


# The updater's list.

def test_the_list_has_each_bot_that_the_restore_is_to_bring_up_with_what_became_of_it():
    record = restoring(units(lead={"restore": "done"}, reviewer={"restore": "pending", "restore_error": "x"}))
    # The record keeps its units by name. The list starts with the lead, as the restore does.
    assert list(record["consumers"])[:2] == [FLEET + ".engineer.service", FLEET + ".lead.service"]
    assert browser_bots(record) == listed("up", "not_yet", "failed")
    assert json.loads(browser_status(record))["bots"] == listed("up", "not_yet", "failed")
    # A bot is up by the rule of `units`: its restore is done, and it has no restore error.
    for row, state in (({}, "not_yet"), ({"restore": "files"}, "not_yet"), ({"restore": "pending"}, "not_yet"),
                       ({"restore": "done"}, "up"), ({"restore": "done", "restore_error": "x"}, "failed"),
                       ({"restore_error": "x"}, "failed")):
        assert browser_bots(restoring(units(lead=row)))[0] == {"fleet": FLEET, "bot": "lead", "state": state}
        assert (state == "up") == updater._unit_done(row, "restore")
    # An update that is done keeps its list as it ended.
    done = {**record, "phase": "done", "health_errors": {FLEET + ".reviewer.service": "x"}}
    assert json.loads(browser_status(done))["bots"] == listed("up", "not_yet", "failed")


LEFT_OUT = {
    "stopped_before_and_stays_so": {"intent": {"disposition": "stopped"}, "restore": "done"},
    "new_and_to_stay_stopped": {"intent": {"disposition": "uninstalled", "enroll": False}, "restore": "done"},
    "asked_to_stop_while_the_update_ran": {"restore": "done", "stop_asked": True},
    "new_with_its_service_switched_off_by_a_person": {"intent": {"kind": "added", "enabled": False}, "restore": "done"},
}


@pytest.mark.parametrize("name", sorted(LEFT_OUT))
def test_a_bot_that_the_update_is_not_to_have_running_is_not_in_the_list(name):
    """Its restore is done too, and nobody may read that as "up"."""
    record = restoring(units(lead={"restore": "done"}, engineer=LEFT_OUT[name]))
    assert [(bot["bot"], bot["state"]) for bot in browser_bots(record)] == [("lead", "up"), ("reviewer", "not_yet")]


def test_a_unit_that_is_no_bot_is_not_in_the_list():
    timer = {**units()[PULSE], "restore": "done"}
    service = {"intent": {**timer["intent"], "target": "recorder.service"}, "restore": "done"}
    every = restoring(units(pulse={"restore": "done"}))
    assert len(browser_bots(every)) == 3 and json.loads(browser_status(every))["units"] == {"done": 1, "total": 4}
    # A start that brings no bot up has an empty list. That is an answer, and not "cannot tell".
    only = json.loads(browser_status(restoring({PULSE: timer, "recorder.service": service})))
    assert only["bots"] == [] and only["units"] == {"done": 2, "total": 2}


@pytest.mark.parametrize("phase", [phase for phase in updater.PHASES if phase not in ("restore", "done")])
def test_before_the_bots_are_brought_up_nobody_can_tell(phase, monkeypatch):
    record = {**restoring(units(lead={"restore": "done"})), "phase": phase}
    assert browser_bots(record) is None
    line = browser_status(record)
    assert set(json.loads(line)) == {"read_only", "update", "units"}  # the read as it was before there was a list
    assert through(monkeypatch, line, bots=True)["bots"] is None and "bots" not in through(monkeypatch, line)
    # The script holds to it too, whatever an updater says.
    early = json.dumps({**json.loads(line), "bots": [GOOD]})
    assert through(monkeypatch, early, bots=True)["bots"] is None


CANNOT_TELL = {
    "no_units": {},
    "units_that_were_never_written": None,
    "units_in_another_form": [FLEET + ".lead.service"],
    "a_row_that_does_not_say_what_it_is": {FLEET + ".lead.service": {"restore": "done"}},
    "one_such_row_among_the_others": {**units(), FLEET + ".writer.service": {"restore": "done"}},
    "a_row_in_another_form": {FLEET + ".lead.service": "done"},
    "a_bot_without_its_names": dict([_bot(FLEET, "lead", intent={"declaration": {}})]),
    "a_bot_of_no_team": dict([_bot(FLEET, "lead", intent={"declaration": {"fleet": None, "bot": "lead"}})]),
    "a_name_that_no_team_can_have": dict([_bot("web app", "lead")]),
    "a_name_that_is_too_long": dict([_bot(FLEET, "b" * 65)]),
}


@pytest.mark.parametrize("name", sorted(CANNOT_TELL))
def test_a_record_that_does_not_say_reads_cannot_tell_and_costs_no_answer(name, monkeypatch):
    """Never a list with a bot missing: "1 of 3" would be wrong."""
    record = restoring(CANNOT_TELL[name])
    if CANNOT_TELL[name] is None:
        del record["consumers"]
    assert browser_bots(record) is None
    status = through(monkeypatch, browser_status(record), bots=True)
    assert status["bots"] is None and status["phase"] == "restore"


# The order of the list.

def _unit(text):
    content = text if isinstance(text, bytes) else ("[Service]\n" + text).encode()
    return {"content": {"base64": base64.b64encode(content).decode()}}


WAITS = {
    "none": ("", 0), "zero": ("ExecStartPre=/bin/sleep 0\n", 0), "three": ("ExecStartPre=/bin/sleep 3\n", 3),
    "indented": ("  ExecStartPre=/bin/sleep 9  \n", 9), "the_longest": ("ExecStartPre=/bin/sleep 3600\n", 3600),
    "too_long": ("ExecStartPre=/bin/sleep 3601\n", 0), "five_digits": ("ExecStartPre=/bin/sleep 10000\n", 0),
    "a_leading_zero": ("ExecStartPre=/bin/sleep 03\n", 0), "another_command": ("ExecStartPre=/bin/true\n", 0),
    "two_of_them": ("ExecStartPre=/bin/sleep 3\nExecStartPre=/bin/sleep 6\n", 0),
}


@pytest.mark.parametrize("name", sorted(WAITS))
def test_a_bots_turn_in_the_list_is_the_one_that_the_restore_gives_it(name):
    """The installed updater is one stdlib file and cannot import the restore's own rule, so it has a copy."""
    from claudlobby import update_operation
    text, seconds = WAITS[name]
    key, row = _bot(FLEET, "lead", intent={"candidate": _unit(text)})
    assert updater._boot_wait(key, row["intent"]) == update_operation._place(key, row["intent"]) == seconds


def test_a_unit_that_names_no_wait_or_cannot_be_read_has_the_same_turn_in_both():
    from claudlobby import update_operation
    key, row = _bot(FLEET, "lead", 6)
    intent = row["intent"]
    ran_before = {**{name: value for name, value in intent.items() if name != "candidate"},
                  "generated": intent["candidate"]}
    for unit, frozen, seconds in (
            (key, intent, 6), (key, ran_before, 6),
            ("gui/501/web-app-lead", intent, 0),  # a Mac's unit: none waits there
            (key, {**intent, "candidate": None}, 0), (key, {**intent, "candidate": {"content": {}}}, 0),
            (key, {**intent, "candidate": {"content": {"base64": "a"}}}, 0),  # no base64
            (key, {**intent, "candidate": _unit(b"\xff")}, 0)):  # no text
        assert updater._boot_wait(unit, frozen) == update_operation._place(unit, frozen) == seconds, (unit, frozen)


def test_the_list_is_in_the_order_in_which_the_restore_takes_the_bots():
    from claudlobby import update_operation
    consumers = units((("lead", 0), ("engineer", 3), ("reviewer", 6), ("analyst", 6), ("writer", None)))

    def turn(key):  # as `restore_operation` sorts the units
        intent = consumers[key]["intent"]
        return update_operation._restore_turn(intent), update_operation._place(key, intent), key

    taken = [consumers[key]["intent"]["declaration"]["bot"] for key in sorted(consumers, key=turn)
             if turn(key)[0] == update_operation._BOTS]
    assert [bot["bot"] for bot in browser_bots(restoring(consumers))] == taken
    assert taken == ["lead", "writer", "engineer", "analyst", "reviewer"]


# What the script makes of it.

def test_the_script_passes_the_list_on_only_when_it_is_asked(monkeypatch):
    module = payload()
    record = restoring(units(lead={"restore": "done"}, reviewer={"restore_error": "x"}))
    line = browser_status(record)
    plain, asked = through(monkeypatch, line), through(monkeypatch, line, bots=True)
    assert set(plain) == UPDATE_KEYS and plain == module.summary(record)
    assert asked == {**plain, "bots": listed("up", "not_yet", "failed")}
    # One form of a name and one set of states, in both files.
    assert module.BOT_NAME.pattern == updater._BROWSER_BOT_NAME.pattern
    assert {bot["state"] for bot in asked["bots"]} == module.BOT_STATES
    # No update on record, or no computer: no status, and so no list.
    assert through(monkeypatch, browser_status(None), bots=True) is None
    assert module.unrecorded({"bots_version": 1}, "absent") == module.unrecorded({}, "absent")


GOOD = {"fleet": FLEET, "bot": "lead", "state": "up"}
NO_LIST = {
    "a_state_of_a_later_updater": [GOOD, {**GOOD, "state": "stopped"}],
    "a_key_more": [{**GOOD, "name": "Dee"}],
    "a_key_less": [{"fleet": FLEET, "bot": "lead"}],
    "a_name_in_another_form": [{**GOOD, "bot": "Dee Park"}],
    "a_name_that_is_no_text": [{**GOOD, "fleet": 7}],
    "a_state_that_is_no_text": [{**GOOD, "state": ["up"]}],
    "a_row_that_is_no_object": [GOOD, ["lead"]],
    "a_count": 3, "an_object": {"lead": "up"}, "a_word": "up", "nothing": None,
}


@pytest.mark.parametrize("name", sorted(NO_LIST))
def test_a_list_in_another_form_reads_cannot_tell_and_costs_no_answer(name, monkeypatch):
    """The list stands or falls as a whole, and the rest of the status is read as without it."""
    reply = {**json.loads(browser_status(restoring(units()))), "bots": NO_LIST[name]}
    status = through(monkeypatch, json.dumps(reply), bots=True)
    assert status["bots"] is None and status["units"] == {"done": 0, "total": 4}
    assert through(monkeypatch, json.dumps({**reply, "bots": [GOOD]}), bots=True)["bots"] == [GOOD]


def test_every_read_of_one_answer_asks_for_the_list(tmp_path, monkeypatch):
    """Setup's look reads a start that was left off a second time, and that read is the one it answers with."""
    module = payload()
    (tmp_path / "state").mkdir()
    (tmp_path / "state/update.lock").touch()
    waiting = {"phase": "quiesce", "health_errors": [], "kind": "start", "dispatched": False, "request_id": REQUEST_ID}
    asked = []

    def read(*_a, **how):
        asked.append(how)
        return {**waiting, **({"bots": None} if how["bots"] else {})}

    monkeypatch.setattr(module.platform, "system", lambda: "Linux")
    monkeypatch.setattr(module, "Runner", lambda _deadline: types.SimpleNamespace(close=lambda: None, remaining=lambda: 10))
    monkeypatch.setattr(module, "account_profile", lambda _uid: tmp_path)
    monkeypatch.setattr(module, "independent_python", lambda: None)
    monkeypatch.setattr(module.shutil, "which", lambda *_a, **_k: None)
    monkeypatch.setattr(module, "installed", lambda *_a: {
        "head": "a" * 40, "source": None, "receipt": {"ref": "a" * 40}, "binding": "b" * 64, "setup": "in_use",
        "interpreter": "same", "data": tmp_path})
    monkeypatch.setattr(module, "read_record", read)
    monkeypatch.setattr(module, "ancestor", lambda *_a: True)
    answer = module.update_execute("update-status", {"expected_uid": 1, "detail_version": 1, "bots_version": 1}, 1e12)
    assert asked == [{"confirm": True, "bots": True}] * 2 and answer["update"] == {**waiting, "bots": None}
    asked.clear()
    answer = module.update_execute("update-status", {"expected_uid": 1, "detail_version": 1}, 1e12)
    assert asked == [{"confirm": True, "bots": False}] * 2 and answer["update"] == waiting


# The two versions that meet: the website's copy of the script and the updater on the computer.

def test_an_updater_from_before_the_list_reads_cannot_tell(monkeypatch):
    module = payload()
    record = restoring(units(lead={"restore": "done"}))
    # Its read has no list yet.
    older = {key: value for key, value in json.loads(browser_status(record)).items() if key != "bots"}
    status = through(monkeypatch, json.dumps(older), bots=True)
    assert status["bots"] is None and status["units"] == {"done": 1, "total": 4}
    # One from before that read prints the whole record. It is older still, and the script makes no list of its own.
    reads = []

    def read(*args, **_kwargs):
        reads.append(args[-3:])
        if "--browser-status" in args:
            return subprocess.CompletedProcess(args, 2, b"", b"usage: claudlobby-update ...\nclaudlobby-update: error: "
                                               b"unrecognized arguments: --browser-status\n")
        return subprocess.CompletedProcess(args, 0, json.dumps({"read_only": True, "update": record}).encode())

    monkeypatch.setattr(module, "launch", read)
    status = module.read_record(None, None, None, None, bots=True)
    assert status == {**module.summary(record), "bots": None} and status["units"] == {"done": 1, "total": 4}
    assert reads == [("status", "--browser-status", "--json"), ("status", "--full", "--json")]
    assert module.read_record(None, None, None, None) == module.summary(record)


def test_a_script_from_before_the_list_still_reads_the_updaters_answer(monkeypatch):
    """Such a script takes `read_only`, `update` and `units` from the updater's line and passes over any other key,
    as this one does when nobody asks for the list. So the list may add one key, and nothing else: the three are what
    they were, in a line within the same limit."""
    module = payload()
    record = restoring(units(lead={"restore": "done"}, reviewer={"restore_error": "x"}), health_errors={},
                       job_dispatch={"state": "entered", "attempt": 1})
    line = browser_status(record)
    value = json.loads(line)
    assert list(value) == ["read_only", "update", "units", "bots"]
    before = json.dumps({key: value[key] for key in ("read_only", "update", "units")}, separators=(",", ":"))
    with monkeypatch.context() as patch:
        patch.setattr(updater, "browser_bots", lambda _record: None)
        assert browser_status(record) == before  # an updater without the list prints exactly this
    assert len(line) + 1 <= updater._BROWSER_STATUS_BYTES == module.MAX_BROWSER_STATUS
    assert through(monkeypatch, line) == through(monkeypatch, before) == module.summary(record)
    assert through(monkeypatch, json.dumps({**value, "of_a_later_updater": [1]})) == module.summary(record)


# Room.

def test_a_list_longer_than_the_browsers_whole_answer_is_left_out_of_the_updaters_read():
    def size(record):
        return len(json.dumps(browser_bots(record), separators=(",", ":")))

    fits, over = restoring(crowd(48)), restoring(crowd(49))
    assert size(fits) <= updater._BROWSER_ANSWER_BYTES == 8192 < size(over)
    assert len(json.loads(browser_status(fits))["bots"]) == 48
    rest = json.loads(browser_status(over))
    assert set(rest) == {"read_only", "update", "units"} and rest["units"] == {"done": 0, "total": 49}


def test_the_list_never_takes_the_updaters_read_past_its_limit():
    """A read that had room before the list has it after: the list gives way, and the read is what it was."""
    limit, waiting = updater._BROWSER_STATUS_BYTES, listed("not_yet", "not_yet", "not_yet")
    record = restoring(units(), health_errors={"unit": "x"})
    with_list = browser_status(record)
    extra = len(',"bots":' + json.dumps(waiting, separators=(",", ":")))
    assert json.loads(with_list)["bots"] == waiting
    name = "unit" + "x" * (limit - (len(with_list) - extra) - 1)
    record["health_errors"] = {name: "x"}
    exact = browser_status(record)
    assert len(exact) + 1 == limit and set(json.loads(exact)) == {"read_only", "update", "units"}
    assert json.loads(exact)["update"]["health_errors"] == {name: None}
    record["health_errors"] = {name[:-extra]: "x"}
    whole = browser_status(record)
    assert len(whole) + 1 == limit and json.loads(whole)["bots"] == waiting
    record["health_errors"] = {name + "x": "x"}
    with pytest.raises(UpdateError, match="exceeds its output limit"):  # as before the list
        browser_status(record)


def _printed(module, monkeypatch, answer):
    """The exit of update-status and the line it prints, for what `update_execute` answers."""
    printed, mask = [], os.umask(0o077)  # the action sets its own
    try:
        with monkeypatch.context() as patch:
            patch.setattr(module, "signal", types.SimpleNamespace(
                signal=lambda *_a: None, setitimer=lambda *_a: None, SIGTERM=15, SIGINT=2, SIGALRM=14, ITIMER_REAL=0))
            patch.setattr(module, "request", lambda *_a: {"schema_version": 1, "expected_uid": os.getuid()})
            patch.setattr(module, "update_execute", lambda *_a: json.loads(json.dumps(answer)))
            patch.setattr(module.sys, "stdout", types.SimpleNamespace(buffer=types.SimpleNamespace(write=printed.append)))
            return module.update_main("update-status"), printed[0]
    finally:
        os.umask(mask)


def test_an_answer_with_no_room_for_the_list_says_cannot_tell_and_is_otherwise_whole(monkeypatch):
    module = payload()

    def line(answer):
        return (json.dumps({"schema_version": 1, "operation": "host-update-status-v1", **answer}, sort_keys=True,
                           separators=(",", ":")) + "\n").encode()

    update = {**module.summary(restoring({})), "bots": listed("up", "not_yet", "failed")}
    answer = {"state": "recorded", "setup": "", "update": update}
    answer["setup"] = "x" * (8192 - len(line(answer)))
    assert len(line(answer)) == 8192 and _printed(module, monkeypatch, answer) == (0, line(answer))
    answer["setup"] += "x"  # one byte more: the list gives way, and nothing else does
    assert _printed(module, monkeypatch, answer) == (0, line({**answer, "update": {**update, "bots": None}}))
    # An answer that is too long without the list is as it was before, and so is a long one that never had a list.
    unavailable = 6, line({"state": "unavailable", "code": "unavailable"})
    assert _printed(module, monkeypatch, {**answer, "setup": "x" * 8192}) == unavailable
    plain = {**answer, "update": {key: value for key, value in update.items() if key != "bots"}}
    plain["setup"] = "x" * (len(answer["setup"]) + len(line(answer)) - len(line(plain)))
    assert len(line(plain)) == 8193 and _printed(module, monkeypatch, plain) == unavailable
    plain["setup"] = plain["setup"][1:]
    assert _printed(module, monkeypatch, plain) == (0, line(plain))


# A computer.

def test_a_client_that_asks_is_told_which_bots_a_start_has_brought_up(tmp_path, local_install_source):  # noqa: F811
    """One computer through a team's start: at each point the same look with the key and without."""
    _remote, _wheels, revision = local_install_source
    home, _family = _prepared(tmp_path, local_install_source, setup="started")
    record = _record(home, revision, "first_team", phase="environment", job_dispatch={"state": "entered", "attempt": 1},
                     consumers=units())

    def ask(**asked):
        result, answer, _children = invoke_update(tmp_path, home, "update-status", update_frame(**asked))
        assert result.returncode == 0, answer
        return result.stdout, answer

    def both():
        """The status with the key. The answer without it is, to the byte, that answer without its list."""
        raw, plain = ask()
        _raw, answer = ask(bots_version=1)
        assert set(plain["update"]) == UPDATE_KEYS and set(answer["update"]) == UPDATE_KEYS | {"bots"}
        rest = {**answer, "update": {key: value for key, value in answer["update"].items() if key != "bots"}}
        assert raw == (json.dumps(rest, sort_keys=True, separators=(",", ":")) + "\n").encode()
        return answer["update"]

    update = both()
    assert (update["phase"], update["units"], update["bots"]) == ("environment", None, None)
    record = _rewrite(home, record, phase="restore", maintenance=False,
                      consumers=units(lead={"restore": "done"}, pulse={"restore": "done"}))
    update = both()
    assert (update["units"], update["bots"]) == ({"done": 2, "total": 4}, listed("up", "not_yet", "not_yet"))
    assert update["bots"] == browser_bots(record)
    _rewrite(home, record, phase="done", job_dispatch={"state": "finished", "attempt": 1},
             health_errors={FLEET + ".reviewer.service": "x"},
             consumers=units(lead={"restore": "done"}, engineer={"restore": "done"}, pulse={"restore": "done"},
                             reviewer={"restore": "pending", "restore_error": "x"}))
    update = both()
    assert update["bots"] == listed("up", "up", "failed")
    assert update["failed"] and update["health_errors"] == [FLEET + ".reviewer.service"]


def test_an_older_updater_and_a_team_too_large_for_one_answer_read_cannot_tell(tmp_path, local_install_source):  # noqa: F811
    _remote, _wheels, revision = local_install_source
    home, _family = _prepared(tmp_path, local_install_source, setup="started")
    record = _record(home, revision, "first_team", phase="restore", job_dispatch={"state": "entered", "attempt": 1},
                     consumers=units(lead={"restore": "done"}))
    # An updater from before `--browser-status`: the whole record has the rows, and the answer has no list.
    reads = [["status", "--browser-status", "--json"], ["status", "--full", "--json"]]
    older = {" ".join(reads[0]): [2, "", "usage: claudlobby-update ...\nclaudlobby-update: error: unrecognized "
                                  "arguments: --browser-status\n"],
             " ".join(reads[1]): [0, json.dumps({"read_only": True, "update": record}, sort_keys=True) + "\n"]}
    result, answer, children = invoke_update(tmp_path, home, "update-status", update_frame(bots_version=1), older)
    assert result.returncode == 0 and _launched(children, "status") == reads, answer
    assert answer["update"]["bots"] is None and answer["update"]["units"] == {"done": 1, "total": 4}
    # 64 bots with the longest names: too long for the updater's read. 48 of them: the read has the list, and the
    # answer has no room for it. Either way the answer is whole but for the list. 64 with names of 12 characters fit.
    for count, length, told in ((64, 64, False), (48, 64, False), (64, 12, True)):
        _rewrite(home, record, consumers=crowd(count, length))
        result, answer, _children = invoke_update(tmp_path, home, "update-status", update_frame(bots_version=1))
        assert result.returncode == 0 and answer["update"]["units"] == {"done": 0, "total": count}, answer
        assert answer["update"]["bots"] == ([{"fleet": "f" * length, "bot": f"{index:02d}".ljust(length, "b"),
                                              "state": "not_yet"} for index in range(count)] if told else None)


def test_the_carrier_document_names_what_a_client_can_be_told():
    text = (ROOT / "documentation/architecture/owner-ssh-carrier.md").read_text()
    section = text.split("### Asking which bots are up\n", 1)[1].split("\n#", 1)[0]
    words = {"bots_version", "bots", "fleet", "bot", "state", "units", "restore", "health_errors", "presence",
             *payload().BOT_STATES}
    assert {word for word in words if f"`{word}`" not in section} == set()
