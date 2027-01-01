"""`host update apply` and `continue` at a terminal follow the update to its end. A pipe and `--json` get the record.

The first half gives the follow loop one moment of an update after the other. The second half runs the command: with an
answer of the test's own, and through one whole update on the test computer of tests/no_team_start.py.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace

import pytest

from claudlobby import git_update as updater
from claudlobby.git_update import NotContinuable, UpdateStore, read_update
from claudlobby.update_services import consumer_scope
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_git_update import REQUEST, _completed_coverage, _frame, _progress_record, update  # noqa: F401
from tests.test_git_update import _bound_native_job, install_launcher, prepare
from tests.test_update_common_wait import RAN_OUT, _answering, _run, clock, leads  # noqa: F401
from tests.test_update_operation import _recorded_source, _script

STATUS = "claudlobby host update status"
WATCH = f"{STATUS} --watch"
CONTINUE = "claudlobby host update continue"
ONLY_WATCHING = "Closing this terminal or Ctrl-C only ends the watching."


@pytest.fixture
def terminal(monkeypatch):
    """50 columns, and an updater that does not really wait. That the output is a terminal say `_follows` and
    `_host_update`: `capsys` gives the test another stdout than its fixtures had."""
    ticks = SimpleNamespace(**vars(time))
    ticks.waits = []
    ticks.sleep = ticks.waits.append
    monkeypatch.setattr(updater, "time", ticks)
    monkeypatch.setenv("COLUMNS", "51")
    monkeypatch.setenv("LINES", "25")
    return ticks


def _done(**changes):
    record = _progress_record()
    record = {**_completed_coverage(record, record["consumers"]), **changes}
    record["consumers"]["lead.service"]["times"] = {"stopping": 5000, "stopped": 5010, "starting": 5020, "ready": 5300}
    return record


def _at(phase, *done, field=None):
    """An update at work in `phase`, with these units through it."""
    record = _progress_record()
    record["phase"] = record["runner_progress"]["phase"] = phase
    record["runner_progress"].pop("wait")
    for name in ("sample.timer", "sample.service"):
        record["consumers"][name].pop("stop")
    for name in done:
        record["consumers"][name][field] = "done"
    return record


def _intent(record, name, **more):
    """What was planned for a unit, before the update froze it."""
    record["consumers"][name]["intent"].update(more)
    record["scope"] = consumer_scope([item["intent"] for item in record["consumers"].values()])


def _follows(monkeypatch, capsys, frames, record=None, root=Path("/nowhere"), *, final_json=False, settings=False):
    """What a person reads while the update goes through `frames`: (exit status, what is printed, what is on stderr)."""
    left = iter(frames)

    def read(_installation, _expected, _bind, *, settings=False):
        frame = next(left)
        if isinstance(frame, BaseException):
            raise frame
        return frame
    monkeypatch.setattr(updater, "_read_progress", read)
    monkeypatch.setattr(updater, "read_update", lambda _installation: record)
    monkeypatch.setattr(updater, "_status_now", lambda *_args: {})
    monkeypatch.setattr(updater.sys.stdout, "isatty", lambda: True)
    code = updater._follow_progress(SimpleNamespace(data_root=root), SimpleNamespace(
        expected_request=REQUEST, watch=True, json=final_json), stay=True, final_only=final_json or settings)
    return code, *capsys.readouterr()


def _lines(out):
    """The texts that replaced each other on the terminal, each in one line."""
    return [" ".join(part.split()) for part in re.split(r"\x1b\[\d+A\r\x1b\[J", out)]


# What a person reads while it goes on.

@pytest.mark.parametrize("record, worker, said", [
    (_progress_record(), "running", "Waiting for studio/lead to finish its turn, less than a minute so far."),
    (_at("quiesce", "sample.timer", field="stop"), "running", "Stopping: 0 of 1 bots, 1 of 2 jobs and services."),
    (_at("git"), "running", "Switching to the new files."),
    (_at("publish"), "running", "Switching to the new files."),
    (_at("restore", "lead.service", field="restore"), "running", "Starting: 1 of 1 bots, 0 of 2 jobs and services."),
    (_at("quiesce"), "starting", "The update's own job is starting."),
    ({**_at("quiesce"), "stage_error": {"stage": "quiesce", "detail": "PRIVATE"}}, "running", "The update is ending."),
], ids=["a busy bot", "stopping", "switching", "publishing", "starting", "the job starts", "it ends"])
def test_one_plain_line_says_what_the_update_does_now(record, worker, said):
    frame = _frame(record, worker)
    assert frame["state"] in ("waiting", "running", "starting", "resolving")
    assert updater._live_words(frame) == said


def test_an_update_that_checks_its_files_again_says_so_until_the_first_stop_begins():
    record, stops = _at("quiesce"), "Stopping: 0 of 1 bots, 0 of 2 jobs and services."
    assert updater._live_words(_frame(record)) == stops  # `host update apply` compares its files only
    record["update_intent"] = "settings"
    assert updater._live_words(_frame(record)) == "Checking everything once more before anything stops."
    # Its stop has begun, and nothing is down yet.
    record["consumers"]["sample.timer"]["stop"] = "pending"
    assert updater._live_words(_frame(record)) == stops


def test_a_bot_that_was_down_is_neither_stopped_nor_started():
    for disposition in ("stopped", "uninstalled"):
        stopping = _at("quiesce", "sample.timer", field="stop")
        starting = _at("restore", "lead.service", "sample.service", field="restore")
        for record, said in ((stopping, "Stopping: 1 of 2 jobs and services."),
                             (starting, "Starting: 1 of 2 jobs and services.")):
            _intent(record, "lead.service", disposition=disposition)
            frame = _frame(record)
            assert updater._live_words(frame) == said
            # Its units still have to be put back, and the browser is told of every one.
            assert (frame["units"]["bots_total"], frame["units"]["total"]) == (1, 3)
            assert set(updater._browser_status_v2(record, frame)["progress"]["units"]) == {
                "done", "total", "bots_done", "bots_total", "other_done", "other_total"}


def test_a_new_bot_has_nothing_to_stop_and_starts_like_the_others():
    for record, said in ((_at("quiesce", "sample.timer", field="stop"), "Stopping: 1 of 2 jobs and services."),
                         (_at("restore", "sample.service", field="restore"),
                          "Starting: 0 of 1 bots, 1 of 2 jobs and services.")):
        _intent(record, "lead.service", kind="added")
        assert updater._live_words(_frame(record)) == said


def test_a_long_wait_names_its_minutes_and_where_to_read_more():
    frame = _frame(_progress_record(), second=115 + 750)
    assert frame["sustained"]
    assert updater._live_words(frame) == ("Waiting for studio/lead to finish its turn, 12 minutes so far. "
                                          f"This takes longer than usual: {STATUS} says more.")


def test_a_repair_of_a_finished_update_reads_as_a_start_until_every_unit_is_up():
    """`continue` after a unit that did not come up: the phase stays "done" while it is started again."""
    frame = {**_frame(_at("restore", "lead.service", field="restore")), "phase": "done"}
    assert updater._live_words(frame) == "Starting: 1 of 1 bots, 0 of 2 jobs and services."
    every = _at("restore", "lead.service", "sample.timer", "sample.service", field="restore")
    assert updater._live_words({**_frame(every), "phase": "done"}) == "The update is ending."


def test_a_wait_for_running_commands_names_no_bot():
    frame = {**_frame(_at("git")), "wait": {"reason": "cutover", "seconds": 61, "limit_s": 900}}
    assert updater._live_words(frame) == "Waiting for running commands to end, 1 minute so far."


# How it ends.

def test_a_good_end_says_how_long_the_bots_were_away_and_exits_0(terminal, monkeypatch, capsys):
    record = _done()
    code, out, err = _follows(monkeypatch, capsys, [_frame(_progress_record()), _frame(record, "inactive")], record)
    assert (code, err, terminal.waits) == (0, "", [2])
    assert _lines(out) == [
        "Waiting for studio/lead to finish its turn, less than a minute so far.",
        f"The update to {record['target']} is done, and all that it had to start is running. "
        "1 bot was away about 5 minutes."]


@pytest.mark.parametrize("scope, name", [
    ({"addition_scope": {"bot": {"name": "helper"}}}, "The start of a new bot"),
    ({"addition_scope": {"bot": None}}, "The start of a new team"),
    ({"mission_edit": {"fleet": "studio"}}, "The change to a team"),
    ({"initialization_scope": {"manifests": []}}, "The first setup of this computer"),
    ({"conversion_scope": {}}, "The conversion of this installation")])
def test_another_kind_of_run_is_not_called_an_update(scope, name):
    assert updater._run_name({"target": "a" * 40, **scope}) == name


def test_a_good_end_also_says_what_was_left_behind(terminal, monkeypatch, capsys):
    record = _done(registry_scans={"studio": "the registry is locked"})
    code, out, _ = _follows(monkeypatch, capsys, [_frame(record, "inactive")], record)
    assert code == 0 and "was not brought up to date for studio: the registry is locked." in _lines(out)[-1]


def test_a_good_end_that_was_seen_is_told_even_when_the_record_cannot_be_read_again(terminal, monkeypatch, capsys):
    code, out, _ = _follows(monkeypatch, capsys, [_frame(_done(), "inactive")], record=None)
    assert code == 0 and _lines(out)[-1].startswith("The update is done, and all that it had to start is running.")


def test_settings_json_waits_without_printing_intermediate_frames(monkeypatch, capsys, terminal):
    frames = [_frame(_progress_record()), _frame(_done(), "inactive")]
    assert _follows(monkeypatch, capsys, frames, final_json=True) == (0, "", "")
    assert terminal.waits == [2]


def _bad(kind):
    """An update that ended badly, and the state that its frame has."""
    if kind == "health_issues":
        record = _done(health_errors={"lead.service": "it does not start"})
        record["consumers"]["lead.service"]["restore_error"] = "it does not start"
        return record
    record = _progress_record()
    record["runner_progress"].pop("wait")
    outcome = {"attempt": record["job_dispatch"]["attempt"], "at": 140,
               "result": "refused" if kind == "refused" else "unfinished"}
    record["job_outcome"] = record["runner_progress"]["outcome"] = outcome
    record["job_dispatch"]["state"] = "finished"
    record["stage_error"] = {"stage": "quiesce", "detail": "the disk is full"}
    return record


@pytest.mark.parametrize("kind", ["health_issues", "interrupted", "refused"])
def test_settings_recovery_names_the_request_the_updater_accepts(terminal, monkeypatch, capsys, kind):
    record = dict(_bad(kind), update_intent="settings")
    command = f"{CONTINUE} --expected-request {record['request_id']}"
    stopped = updater.stopped_view(record)
    assert stopped["next"] == command
    with pytest.raises(updater.NotContinuable):
        updater._check_selection(record, None, None, None, continuing=True)
    updater._check_selection(record, None, None, stopped["next"].split()[-1], continuing=True)
    if kind == "health_issues":
        assert command in stopped["message"]
    frame = _frame(record, "inactive", repeated=True)
    assert command in updater._progress_text(frame)
    code, out, _ = _follows(monkeypatch, capsys, [frame], record, settings=True)
    assert code == 6 and command in out
    assert _follows(monkeypatch, capsys, [frame], record, final_json=True) == (6, "", "")


@pytest.mark.parametrize("kind", ["health_issues", "refused", "interrupted"])
def test_a_bad_end_says_why_and_the_whole_command_and_exits_6(terminal, monkeypatch, capsys, kind):
    """The command is on one line even where the terminal is narrower, so that a person can copy it."""
    record = _bad(kind)
    frame = _frame(record, "inactive", repeated=True)
    assert frame["state"] == kind
    code, out, _ = _follows(monkeypatch, capsys, [frame], record)
    assert code == 6 and out.count(CONTINUE) == 1 and "is done, and all" not in out
    assert ("lead (team studio)" if kind == "health_issues" else "the disk is full") in out
    if kind != "health_issues":
        assert out.endswith(f"\nTo go on: {CONTINUE}\n")


@pytest.mark.parametrize("kind", ["health_issues", "interrupted"])
def test_a_run_that_left_no_reason_still_says_what_is_down_and_names_the_way_on(terminal, monkeypatch, capsys, kind):
    """Its process is gone, and nothing was saved of its end. A finished update names what it left down."""
    record = _bad(kind)
    for held in record, record["runner_progress"]:
        for name in "job_outcome", "outcome", "stage_error":
            held.pop(name, None)
    record["job_dispatch"]["state"] = "entered"
    frame = _frame(record, "inactive", repeated=True)
    assert (frame["state"], frame["stopped"]) == (kind, None)
    lost = updater._ended_silently(dict(record, update_intent="settings"))
    assert lost["next"] == f"{CONTINUE} --expected-request {record['request_id']}"
    code, out, _ = _follows(monkeypatch, capsys, [frame], record)
    assert code == 6 and out.count(CONTINUE) == 1
    if kind == "health_issues":
        assert "lead (team studio)" in out and "before the update was done" not in out
    else:
        assert out == ("The update's job has ended before the update was done, and left no reason.\n"
                       f"To go on: {CONTINUE}\n")


def test_an_update_whose_closing_stopped_part_way_names_one_command(terminal, monkeypatch, capsys, tmp_path):
    """It gave up before its first stop. The record alone still names `apply`, and `continue` finishes the closing."""
    record = _bad("interrupted")
    del record["stage_error"]
    for item in record["consumers"].values():
        for name in "stop", "checkpoint_state", "checkpoint_operation":
            item.pop(name, None)
    record.update(git_complete=False,
                  waited_out={"can_close": True, "busy": ["studio/lead"], "down": [], "limit_s": 1800})
    assert updater.stopped_view(record)["next"] == "claudlobby host update apply"
    closed = {"request_id": REQUEST, "at": 141, "reason": "studio/lead was still at work. The update was closed."}
    kept = tmp_path / "state/closed-updates" / f"{REQUEST}.json"
    kept.parent.mkdir(parents=True)
    kept.write_text(json.dumps(closed))
    view = updater._closing_view(closed)
    frame = {**_frame(record, "inactive", repeated=True), "stopped": view["message"]}
    code, out, _ = _follows(monkeypatch, capsys, [frame], record, root=tmp_path)
    assert (code, out) == (6, f"{closed['reason']} Run host update continue to finish closing it.\n")


def test_a_bad_end_whose_record_cannot_be_read_again_names_no_way_on_of_its_own(terminal, monkeypatch, capsys):
    """Only the record tells which command goes on, and `status` reads it."""
    frame = _frame(_bad("interrupted"), "inactive", repeated=True)
    code, out, _ = _follows(monkeypatch, capsys, [frame], record=None)
    assert (code, out) == (6, f"{frame['stopped']}\nTo see how to go on: {STATUS}\n")


def test_a_way_on_that_the_reason_names_itself_is_not_named_twice(terminal, monkeypatch, capsys):
    record = _bad("interrupted")
    said = "fleet.yaml changed after this update started. To take the change in, run host update apply again."
    monkeypatch.setattr(updater, "stopped_view", lambda _: {"message": said, "next": "claudlobby host update apply"})
    code, out, _ = _follows(monkeypatch, capsys, [_frame(record, "inactive", repeated=True)], record)
    assert (code, out) == (6, said + "\n")


@pytest.mark.parametrize("intent,end", [
    ("settings", "closed"), ("settings", "health_issues"), ("settings", "restore"),
    ("software", "health_issues"), ("software", "restore"), ("software", "restore_after_reboot"),
])
def test_command_json_reports_the_original_worker_result(tmp_path, monkeypatch, capsys, intent, end):
    from uuid import uuid4

    reboot = end == "restore_after_reboot"
    if reboot:
        end = "restore"
    record = None if end == "closed" else dict(_bad(end), update_intent=intent, target="a" * 40)
    if end == "restore":
        record["phase"] = record["runner_progress"]["phase"] = "restore"
        record["config_committed"] = True
        record["stage_error"] = {"stage": "restore", "detail": "private charter changed"}
        record["consumers"]["sample.timer"]["restore"] = "done"
        record["consumers"]["sample.service"].update(restore="done", restore_error="private error")
    monkeypatch.setattr(updater, "_generated_caller", lambda: False)
    monkeypatch.setattr(updater, "review_settings", lambda *a, **kw: {"target": "a" * 40})
    monkeypatch.setattr(updater, "apply_or_continue", lambda *a, **kw: {"job": True})
    monkeypatch.setattr(updater, "read_update", lambda *_: record)
    monkeypatch.setattr(updater, "UpdateStore", lambda *_: SimpleNamespace(state=tmp_path, load=lambda: record))
    monkeypatch.setattr(updater, "update_record_stamp", lambda *_: None)
    monkeypatch.setattr(updater, "_status_now", lambda *_: {})
    if reboot:
        # SIGTERM saved an unfinished result, so the observer probes just once.
        record["runner_progress"].update(boot=str(uuid4()), ended="SIGTERM")
        boot = str(uuid4())
        monkeypatch.setattr(updater, "_boot", lambda: boot)
    now = dict(at=9000, monotonic=2) if reboot else dict(at=145, monotonic=55)
    monkeypatch.setattr(updater, "_point", lambda: now)
    monkeypatch.setattr(updater, "_observe_progress", lambda store, rec: dict(
        key=updater._observation_key(rec), state="inactive", deadline=now["monotonic"] + 2, repeated=not reboot))
    if end == "closed":
        path = tmp_path / "closed-updates" / f"{REQUEST}.json"
        path.parent.mkdir()
        path.write_text(json.dumps(dict(request_id=REQUEST, at=141, reason="Still at work.", update_intent="settings")))
    args = ["--root", str(tmp_path), "host", "update", "continue", "--json",
            "--expected-request", REQUEST, "--approve", "b" * 64]
    installation = SimpleNamespace(data_root=tmp_path)
    if intent == "software":
        assert updater._software_cli(installation, ["--root", str(tmp_path), "update", "--json"]) == 6
    else:
        assert updater._settings_cli(installation, args, deciding=True) == 6
    reply = json.loads(capsys.readouterr().out)
    assert reply["request_id"] == REQUEST
    if intent == "software":
        assert reply["revision"] == record["target"]
    if end == "closed":
        assert (reply["outcome"], reply["next"]) == ("stale", "review")
    elif end == "restore":
        assert (reply["outcome"], reply["next"]) == ("incomplete", "continue")
        assert reply["committed"] is True and reply["outstanding"] == ["lead.service", "sample.service"]
        assert "private" not in json.dumps(reply)
    else:
        assert (reply["outcome"], reply["next"]) == ("health_issues", "repair")
        assert reply["committed"] is True and reply["outstanding"] == ["lead.service"]
        assert "it does not start" not in json.dumps(reply)


def test_an_update_that_closed_itself_exits_6_and_one_that_was_replaced_7(terminal, monkeypatch, capsys):
    said = f"Update {REQUEST} was closed: studio/lead was still at work."
    monkeypatch.setattr(updater, "_no_longer_current", lambda *_args: said)
    for closed, code in ({"at": 1}, 6), (None, 7):
        monkeypatch.setattr(updater, "_read_closed", lambda *_args, closed=closed: closed)
        monkeypatch.setattr(updater, "UpdateStore", lambda _installation: SimpleNamespace(state=None))
        got, out, _ = _follows(monkeypatch, capsys, [_frame(_progress_record()), NotContinuable("another one")])
        assert got == code
        assert _lines(out)[-1] == (said if closed else
                                   f"Another update has taken the place of this one. To see it: {STATUS}")


def test_a_computer_that_does_not_answer_is_asked_for_five_minutes(terminal, monkeypatch, capsys):
    record = _done()
    looks = [TimeoutError("PRIVATE")] * 19
    code, out, _ = _follows(monkeypatch, capsys, [*looks, _frame(record, "inactive")], record)
    assert code == 0 and _lines(out)[0] == "The update could not be looked at just now. Looking again."
    assert 240 <= sum(terminal.waits) <= 360
    code, out, _ = _follows(monkeypatch, capsys, [*looks, TimeoutError("PRIVATE")])
    assert code == 6 and "PRIVATE" not in out
    assert _lines(out)[-1] == ("This terminal has lost sight of the update: how it stands could not be read. That "
                               "alone does not stop it: an update that is at work goes on by itself. To look again: "
                               f"{STATUS}")


def test_ctrl_c_ends_only_the_watching(terminal, monkeypatch, capsys):
    code, _, err = _follows(monkeypatch, capsys, [_frame(_progress_record()), KeyboardInterrupt()])
    assert code == 130
    assert err == f"\nOnly the watching has ended. The update goes on by itself. To watch it again: {WATCH}\n"


# Which command stays.

@pytest.fixture
def installed(update):  # noqa: F811
    install_launcher(update[0], interpreter=Path(sys.executable).resolve())
    return SimpleNamespace(installation=update[0], root=update[0].data_root)


def _host_update(monkeypatch, capsys, computer, *argv, answer=None, follows=None, tty=True):
    """`claudlobby host update <argv>` as its entry runs it: (exit status, stdout, stderr). `tty=None`: started with its
    standard output closed."""
    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(updater, "__file__", str(computer.installation.bin / "claudlobby-update"))
        patch.setattr(updater.sys.stdout, "isatty", lambda: tty)
        if tty is None:
            patch.setattr(updater.sys, "stdout", None)  # as Python itself has it then
        if answer is not None:
            patch.setattr(updater, "apply_or_continue", lambda *_args, **_kwargs: answer)
        if follows is not None:
            patch.setattr(updater, "_follow_progress", follows)
        code = updater._entry(["--root", str(computer.root), "host", "update", *argv])
    return code, *capsys.readouterr()


def _answer(dispatch="started", attempt=1, **changes):
    record = {**_progress_record(), "job_dispatch": {"state": "pending", "attempt": attempt}, **changes}
    return {"update": record, "job": {"request_id": REQUEST, "dispatch": dispatch}}


@pytest.fixture
def followed():
    """Stands in for the loop: what it was asked to follow, and the exit status that it ends with."""
    def follow(_installation, args, *, stay=False):
        follow.asked.append((args.expected_request, args.watch, args.json, stay))
        return 6
    follow.asked = []
    return follow


@pytest.mark.parametrize("way", ["a pipe", "--json"])
@pytest.mark.parametrize("action", ["apply", "continue"])
def test_a_pipe_and_json_get_the_record_at_once(installed, monkeypatch, capsys, followed, action, way):
    """The website's setup script reads this line from a pipe, and gives no --json. Here is its own call."""
    answer, script, sent = _answer(), _script(), []
    argv = {"apply": ["apply", answer["update"]["target"]],
            "continue": ["continue", "--expected-request", REQUEST]}[action]
    script.launch(lambda command, **_: sent.append(command), {}, "python3",
                  {"install": installed.root, "data": installed.root}, *argv)
    assert sent[0][sent[0].index("--root"):] == ["--root", installed.root, "host", "update", *argv]
    monkeypatch.setattr(updater, "_require_continuable", lambda *_args: None)  # no record here: the answer is made up
    code, out, _ = _host_update(monkeypatch, capsys, installed, *argv, *([way] if way == "--json" else []),
                                answer=answer, follows=followed, tty=way == "--json")
    wanted = {**answer, "update": updater._legacy_record(answer["update"])}
    assert (code, out, followed.asked) == (0, json.dumps(wanted, sort_keys=True) + "\n", [])
    read = script.dispatched(SimpleNamespace(stdout=out.encode(), returncode=code), request_id=REQUEST)
    assert read == {"state": "updating", "request_id": REQUEST, "target": answer["update"]["target"]}


@pytest.mark.parametrize("action", ["apply", "continue"])
def test_a_command_with_its_output_closed_starts_the_update_and_says_nothing(
        installed, monkeypatch, capsys, followed, action):
    assert _host_update(monkeypatch, capsys, installed, action, answer=_answer(), follows=followed, tty=None) == (
        0, "", "")
    assert followed.asked == []


FILES = (" It works with the files as they were when it was prepared: after a later edit, run this again when it is "
         "done.")


@pytest.mark.parametrize("action", ["apply", "continue"])
def test_a_person_at_a_terminal_stays_with_the_update_that_was_started(
        installed, terminal, monkeypatch, capsys, followed, action):
    answer = _answer()
    code, out, _ = _host_update(monkeypatch, capsys, installed, action, answer=answer, follows=followed)
    assert (code, followed.asked) == (6, [(REQUEST, True, False, True)])
    assert out == (f"The update to {answer['update']['target']} has been started, as a job of its own. "
                   f"{ONLY_WATCHING}\n")


@pytest.mark.parametrize("action", ["apply", "continue"])
def test_an_update_that_stopped_before_is_not_called_a_new_one(
        installed, terminal, monkeypatch, capsys, followed, action):
    """After a bad end `apply` can go on with the same update, which knows nothing of a later edit."""
    answer = _answer(attempt=2)
    code, out, _ = _host_update(monkeypatch, capsys, installed, action, answer=answer, follows=followed)
    assert (code, followed.asked) == (6, [(REQUEST, True, False, True)])
    assert out == (f"The update to {answer['update']['target']} goes on, as a job of its own."
                   f"{FILES if action == 'apply' else ''} {ONLY_WATCHING}\n")


@pytest.mark.parametrize("action", ["apply", "continue"])
def test_the_same_command_joins_the_update_that_runs(
        installed, terminal, monkeypatch, capsys, followed, action):
    """`apply` was asked to take in the files as they are now, and says that this update does not."""
    answer = _answer("attached")
    code, out, _ = _host_update(monkeypatch, capsys, installed, action, answer=answer, follows=followed)
    files = FILES if action == "apply" else ""
    assert (code, followed.asked) == (6, [(REQUEST, True, False, True)])
    assert out == f"The update to {answer['update']['target']} is running already.{files} {ONLY_WATCHING}\n"


def test_apply_does_not_take_the_start_of_a_team_for_an_update(
        installed, terminal, monkeypatch, capsys, followed):
    answer = _answer("attached", addition_scope={"bot": None})
    code, out, err = _host_update(monkeypatch, capsys, installed, "apply", answer=answer, follows=followed)
    assert (code, out, followed.asked) == (6, "", [])
    assert err == ("claudlobby update: The start of a new team is running, so no update was started. To watch it: "
                   f"{WATCH}. When it is done, run this again.\n")
    _, out, _ = _host_update(monkeypatch, capsys, installed, "continue", answer=answer, follows=followed)
    assert out == f"The start of a new team is running already. {ONLY_WATCHING}\n" and len(followed.asked) == 1


@pytest.mark.parametrize("dispatch, message, code, said", [
    ("nothing_pending", None, 0, "No update is open, so there is nothing to go on with."),
    ("nothing_pending", "A later update was closed.", 0, "A later update was closed."),
    ("prepared", "The team is prepared.", 0, "The team is prepared."),
    ("closed", "It was refused.", 6, "It was refused.")])
def test_a_command_that_started_nothing_says_so(
        installed, terminal, monkeypatch, capsys, followed, dispatch, message, code, said):
    answer = {"update": None, "dispatch": dispatch, **({"message": message} if message else {})}
    assert _host_update(monkeypatch, capsys, installed, "continue", answer=answer, follows=followed) == (
        code, said + "\n", "")
    assert followed.asked == []


OTHER_COMMIT = "another frozen target is running; continue its original operation"


@pytest.mark.parametrize("state, commit, said, script", [
    ("running", "f" * 40, f"is running, so no other update was started. To watch it: {WATCH}. When it is done, run "
     "this again.", OTHER_COMMIT),
    ("inactive", None, "Another terminal or program is at work on an update. Nothing was changed.",
     "update lock is occupied; native attachment is not established"),
    ("inactive", "f" * 40, "Another terminal or program is at work on an update. Nothing was changed.", OTHER_COMMIT)])
def test_a_command_that_cannot_join_says_what_is_in_its_way(  # noqa: F811
        update, monkeypatch, state, commit, said, script):
    """A person at a terminal reads it in plain words, and a script the words that it always got."""
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record.update(phase="quiesce", consumers={})
        store.save(record)
        jobs, _ = _bound_native_job(store, state)
        adapter = SimpleNamespace(call=lambda *_args, **_kwargs: SimpleNamespace(returncode=0))
        monkeypatch.setattr(updater, "_retained_job", lambda _: (jobs, installation, adapter))
        with pytest.raises(updater.UpdateError) as refused:
            updater.apply_or_continue(installation, target=commit, plain=True)
        with pytest.raises(updater.UpdateError) as refused_script:
            updater.apply_or_continue(installation, target=commit)
    assert said in str(refused.value) and str(refused_script.value) == script
    assert read_update(installation)["request_id"] == record["request_id"]


# A whole update.

@pytest.mark.parametrize("bot", ["idle", "busy", "busy-short", "busy-json"])
def test_one_apply_shows_a_whole_update_until_its_end(
        clock, leads, terminal, tmp_path, monkeypatch, capsys, bot):  # noqa: F811
    """The job runs while the command waits for its next look. Only what the service manager says of it is made up.
    No bot has a session here, so the end can't say how long one was away."""
    from tests.test_update_operation import _switched_team
    case, _ = _switched_team(tmp_path, monkeypatch)
    _answering(case, monkeypatch, clock, leads)
    terminal.waits.clear()  # exclude setup
    # A look compares the two clocks of the record, so the test computer's counted seconds would read as unknown.
    monkeypatch.setattr(updater, "_epoch", lambda: int(time.time()))
    later, _ = _recorded_source(case, tmp_path)
    if bot == "idle":
        case.busy.clear()

    looked = []  # since the last wait of the watching

    def look(_store, record):
        looked.append(record["phase"])
        state = "inactive" if record.get("job_outcome") else "running"
        return {"key": updater._observation_key(record), "state": state, "repeated": True,
                "deadline": updater._point()["monotonic"] + 1}

    def wait(seconds):
        """The updater's other waits, such as the one for Git's index, are short, and real here."""
        if not looked:
            return time.sleep(seconds)
        looked.clear()
        terminal.waits.append(seconds)
        assert len(terminal.waits) == 1
        _run(case)
    monkeypatch.setattr(updater, "_observe_progress", look)
    terminal.sleep = wait
    if bot.startswith("busy-"):
        assert updater._fetch_prepared_target(case.installation, later) == later
        request = updater.apply_or_continue(case.installation, target=later, update_intent="software")["update"]
        capsys.readouterr()
        args = ["--root", str(case.root), "update"]
        if bot == "busy-json":
            args.append("--json")
        assert updater._software_cli(case.installation, args) == 6
        out = capsys.readouterr().out
        if bot == "busy-json":
            result = json.loads(out)
            assert result["request_id"] == request["request_id"]
            assert result["outcome"] == "refused" and result["reason"] == "closed"
            assert result["next"] == "retry_after_resolution"
        else:
            assert RAN_OUT in out and "Retry the software update after resolving the cause." in out
        return
    code, out, err = _host_update(monkeypatch, capsys, case, "apply", later)
    started, *lines = _lines(out.replace("\n", "\x1b[1A\r\x1b[J", 1))
    assert started == f"The update to {later} has been started, as a job of its own. {ONLY_WATCHING}", err
    assert lines[0] == "The update's own job is starting." and len(terminal.waits) == 1
    if bot == "idle":
        assert code == 0 and read_update(case.installation)["target"] == later
        assert lines[-1] == f"The update to {later} is done, and all that it had to start is running."
    else:
        assert code == 6 and RAN_OUT in lines[-1] and "Run host update apply to start again." in lines[-1]
