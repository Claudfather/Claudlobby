"""The installer's opt-in read follows the installed updater's bounded verdict."""
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

from claudlobby import git_update as updater
from tests.conftest import constructed_env
from tests.test_git_update import _frame, _progress_record
from tests.test_host_install import (  # noqa: F401 — real, private local installation fixture
    REQUEST_ID, STATUS_KEYS, _launched, _prepared, _record, invoke_update, local_install_source,
    payload, snapshot, update_frame,
)
from tests.test_host_install_ingress import _read


OPT_IN = {"browser_status_version": 2}
BINDING = {"request_id": REQUEST_ID, "target": "a" * 40}
PIN = {**BINDING, "attempt": 2, "entry_seq": 1}
READ = ("status", "--browser-status-v2", "--json")


def test_progress_opt_in_is_read_only_and_pins_one_operation():
    host = payload()
    for expected in (BINDING, PIN):
        raw = update_frame(**OPT_IN, expected_update=expected)
        assert _read(host, raw, "update-status") == json.loads(raw)
    for wrong in ({"expected_update": BINDING}, {"browser_status_version": 2.0}, {"browser_status_version": 1},
                  *({**OPT_IN, "expected_update": pin} for pin in
                    (None, {}, {**BINDING, "attempt": 1}, {**PIN, "attempt": 0}, {**PIN, "entry_seq": True},
                     {**PIN, "request_id": "bad"}, {**PIN, "target": "bad"}, {**PIN, "extra": "bad"}))):
        with pytest.raises(host.Refusal, match="invalid_request"):
            _read(host, update_frame(**wrong), "update-status")
    for action, values in (("update", {"expected_installed_revision": "a" * 40, "target_revision": "b" * 40}),
                           ("update-continue", {"request_id": REQUEST_ID})):
        with pytest.raises(host.Refusal, match="invalid_request"):
            _read(host, update_frame(**values, **OPT_IN), action)


def test_opt_in_reads_the_installed_launcher_and_refuses_a_changed_request(tmp_path, local_install_source):
    home, family = _prepared(tmp_path, local_install_source, setup="started")
    def inspect(**options):
        return invoke_update(tmp_path, home, "update-status", update_frame(**OPT_IN, **options))
    result, answer, children = inspect()
    assert result.returncode == 0 and _launched(children) == [list(READ)]
    assert set(answer) == STATUS_KEYS - {"update"} | {"browser_status"}
    assert answer["browser_status"] == {**OPT_IN, "read_only": True, "binding": None, "progress": None}
    record = _record(home, local_install_source[-1], "first_team")
    before = snapshot(home)
    expected = {key: record[key] for key in BINDING}
    result, answer, children = inspect(expected_update=expected)
    assert result.returncode == 0 and _launched(children) == [
        ["status", "--browser-status-v2", "--expected-request", expected["request_id"], "--json"]]
    view = answer["browser_status"]
    assert view["binding"] == expected
    assert (view["progress"]["kind"], view["progress"]["next"]) == ("first_team", "return_to_setup")
    result, answer, children = inspect(expected_update={**expected, "request_id": "10000000" + REQUEST_ID[8:]})
    assert result.returncode == 6 and answer["state"] == "unavailable"
    assert len(_launched(children)) == 1 and snapshot(home) == before
    # Observe argparse on the actual stable launcher. No guessed exit code
    # or unrelated option refusal may license a downgrade.
    host = payload()
    found = {"install": family / "install", "data": family / "data"}
    runner = host.Runner(time.monotonic() + 20)
    try:
        result = host.launch(runner, constructed_env(), Path(sys._base_executable).resolve(), found,
                             "status", "--unknown-status", "--json")
        assert host.unsupported_status_option(result, "--unknown-status")
        assert not host.unsupported_status_option(result, "--browser-status-v2")
    finally:
        runner.close()


def _reply(frame):
    return subprocess.CompletedProcess([], 0, (updater._browser_line(frame) + "\n").encode(), b"")


def _reader(monkeypatch, *replies):
    host, calls = payload(), []
    def launch(*args):
        calls.append(args[4:])
        return replies[len(calls) - 1]
    monkeypatch.setattr(host, "launch", launch)
    return host, calls


def test_busy_turn_uses_the_same_live_wait_and_history_as_the_terminal(monkeypatch):
    record = _progress_record()
    terminal = _frame(record)
    frame = updater._browser_status_v2(record, terminal)
    host, calls = _reader(monkeypatch, _reply(frame))
    display = host.read_browser_status(None, None, None, None, PIN)["progress"]
    assert display == frame["progress"]
    assert display["state"] == "waiting" and display["prior_error"] and display["next"] == "wait"
    assert display["wait"] == {"reason": "native_idle", "seconds": 30, "limit_s": 900}
    assert display["schedules"] == {"held": 1, "restored": 0, "success_after_restore": None}
    assert not any(private in json.dumps(display) for private in (REQUEST_ID, record["target"], "studio", "lead"))
    assert len(calls) == 1


def test_progress_preserves_setup_review_and_inconclusive_worker_evidence(monkeypatch):
    record = _progress_record()
    def check(expected_state, action, **fields):
        current = {**record, **fields}
        view = updater._browser_status_v2(current, updater.progress_view(current, None, updater._point()))
        host, _calls = _reader(monkeypatch, _reply(view))
        display = host.read_browser_status(None, None, None, None, BINDING)["progress"]
        assert (display["state"], display["next"], display["worker"]) == (expected_state, action, "unknown")
    record["runner_progress"]["attempt"] += 1
    check("unknown", "inspect")
    record.pop("job_dispatch")
    record.pop("runner_progress")
    check("setup", "return_to_setup", addition_scope={})
    check("setup", "return_to_setup", initialization_scope={"manifests": []})
    check("preparing", "inspect", phase="prepare")
    check("awaiting_review", "review", conversion_scope={"review": True})
    check("refused", "review", phase="done", mission_refused=True)


def test_committed_health_and_interruption_keep_the_terminal_verdict(monkeypatch):
    record = _progress_record()
    record["job_dispatch"]["state"] = "finished"
    record["job_outcome"] = record["runner_progress"]["outcome"] = {"attempt": 2, "at": 135, "result": "finished"}
    record["runner_progress"].pop("wait")
    def check(state, action, count=None):
        frame = updater._browser_status_v2(record, _frame(record, "inactive"))
        host, _calls = _reader(monkeypatch, _reply(frame))
        display = host.read_browser_status(None, None, None, None, PIN)["progress"]
        assert (display["state"], display["next"], display["unhealthy_units"]) == (state, action, count)
        assert "PRIVATE" not in json.dumps(display) and "sample.timer" not in json.dumps(display)
    check("interrupted", "continue")
    def require_clocks():
        frame = updater._browser_status_v2(record, _frame(record, "inactive"))
        frame["progress"].update(entry_elapsed_s=None, stage_inactive_s=None, since_unit_s=None)
        host, calls = _reader(monkeypatch, _reply(frame))
        with pytest.raises(host.Refusal, match="unavailable"):
            host.read_browser_status(None, None, None, None, PIN)
        assert len(calls) == 1
    require_clocks()
    record["phase"] = record["runner_progress"]["phase"] = "done"
    record.update(config_committed=True, git_complete=True, health_errors={})
    for row in record["consumers"].values():
        row.update(stop="done", restore="done")
    check("healthy", "verify_schedules", 0)
    require_clocks()
    frame = updater._browser_status_v2(record, _frame(record, "inactive"))
    frame["progress"]["schedules"]["held"] = 1
    host, calls = _reader(monkeypatch, _reply(frame))
    with pytest.raises(host.Refusal, match="unavailable"):
        host.read_browser_status(None, None, None, None, PIN)
    assert len(calls) == 1
    record["consumers"]["sample.timer"]["restore_error"] = "PRIVATE"
    check("unknown", "inspect")
    record["health_errors"] = {"sample.timer": "PRIVATE"}
    check("health_issues", "repair", 1)
    # Repair requires at least one unfinished unit, even with a clipped count.
    inconsistent = updater._browser_status_v2(record, _frame(record, "inactive"))
    display = inconsistent["progress"]
    display["unhealthy_units"] = None
    display["units"].update(done=display["units"]["total"], other_done=display["units"]["other_total"])
    host, calls = _reader(monkeypatch, _reply(inconsistent))
    with pytest.raises(host.Refusal, match="unavailable"):
        host.read_browser_status(None, None, None, None, PIN)
    assert len(calls) == 1


def test_legacy_repair_refused_before_its_first_entry(monkeypatch):
    record = _progress_record()
    del record["runner_progress"]
    for row in record["consumers"].values():
        row.update(stop="done", restore="done")
    record["consumers"]["sample.timer"]["restore_error"] = "PRIVATE"
    record.update(phase="done", config_committed=True, git_complete=True,
                  health_errors={"sample.timer": "PRIVATE"},
                  job_dispatch={"attempt": 2, "state": "pending"}, job_clock={"pending_at": 120})
    updater._begin_progress(record, entering=False)
    record["job_outcome"] = record["runner_progress"]["outcome"] = {"attempt": 2, "at": 125, "result": "refused"}
    frame = updater._browser_status_v2(record, _frame(record, "inactive"))
    view = frame["progress"]
    assert view["state"] == "health_issues" and view["entry_seq"] == 0
    assert view["entry_elapsed_s"] is None and view["stage_inactive_s"] is None
    host, calls = _reader(monkeypatch, _reply(frame))
    pin = {**PIN, "entry_seq": 0}
    assert host.read_browser_status(None, None, None, None, pin)["progress"]["next"] == "repair"
    assert len(calls) == 1
    view.update(entry_elapsed_s=3, stage_inactive_s=1)
    host, calls = _reader(monkeypatch, _reply(frame))
    with pytest.raises(host.Refusal, match="unavailable"):
        host.read_browser_status(None, None, None, None, pin)
    assert len(calls) == 1


def test_corrupt_or_stale_progress_never_retries_or_discloses_details(monkeypatch):
    record = _progress_record()
    frame = updater._browser_status_v2(record, _frame(record))
    display = frame["progress"]
    malformed = [
        {**frame, "browser_status_version": 2.0}, {**frame, "read_only": 1}, {**frame, "binding": None},
        {**frame, "binding": {**BINDING, "target": "b" * 40}},
        {**frame, "binding": {**BINDING, "request_id": "10000000" + REQUEST_ID[8:]}},
        {**frame, "progress": {key: item for key, item in display.items() if key != "schedules"}},
    ]
    for change in ({"attempt": 3}, {"entry_seq": 2}, {"attempt": True}, {"worker": "inactive"},
                   {"next": "continue"}, {"next": "repair"}, {"state": "healthy"}, {"observed_at": "PRIVATE"},
                   {"stage": "PRIVATE"}, {"wait": {**display["wait"], "bot": "PRIVATE"}},
                   {"wait": None}, {"prior_error": 1}, {"since_unit_s": -1}, {"unhealthy_units": "unknown"},
                   {"maintenance": True}, {"entry_elapsed_s": None}, {"stage_inactive_s": None},
                   {"entry_elapsed_s": 1}, {"stage_inactive_s": 1, "since_unit_s": None},
                   {"since_unit_s": display["stage_inactive_s"] + 1},
                   {"schedules": {**display["schedules"], "held": display["units"]["done"] + 1}},
                   {"units": {**display["units"], "done": 3}}, {"schedules": {**display["schedules"], "held": -1}}):
        malformed.append({**frame, "progress": {**display, **change}})
    reply = _reply(frame).stdout
    for result in [*map(_reply, malformed), *(subprocess.CompletedProcess([], code, raw, error) for code, raw, error in (
            (0, b" " * 32768 + reply, b""), (0, reply + b"\n", b""), (0, b'{"read_only":true,' + reply[1:], b""),
            (2, b"", b""), (2, b"", b"error: other option"), (7, b"", b""), (6, reply, b"PRIVATE")))]:
        host, calls = _reader(monkeypatch, result)
        with pytest.raises(host.Refusal, match="unavailable"):
            host.read_browser_status(None, None, None, None, PIN)
        assert len(calls) == 1


def test_only_an_unsupported_option_can_fall_back_and_legacy_liveness_stays_unknown(monkeypatch):
    record = _progress_record()
    record["health_errors"] = {"private.service": "PRIVATE"}
    unsupported = subprocess.CompletedProcess([], 2, b"", b"usage: claudlobby-update ...\n"
                                              b"claudlobby-update: error: unrecognized arguments: --browser-status-v2\n")
    legacy = subprocess.CompletedProcess([], 0, (updater.browser_status(record) + "\n").encode(), b"")
    host, calls = _reader(monkeypatch, unsupported, legacy)
    view = host.read_browser_status(None, None, None, None, BINDING)
    assert calls[1:] == [("status", "--browser-status", "--json")]
    assert view["browser_status_version"] == 1 and view["binding"] == BINDING
    assert view["progress"]["worker"] == "unknown" and view["progress"]["next"] == "inspect"
    assert view["progress"]["units"] == {"done": 2, "total": 3}
    assert "private.service" not in json.dumps(view)
    # An updater predating both flags rejects them together.
    def old_result(request):
        suffix = b" --expected-request" + (b" " + request.encode("ascii") if request else b"") + b"\n"
        return subprocess.CompletedProcess([], 2, b"", unsupported.stderr.rstrip() + suffix)

    for token in (REQUEST_ID, None):
        host, calls = _reader(monkeypatch, old_result(token), legacy)
        assert host.read_browser_status(None, None, None, None, BINDING) == view
    for pin, request in ((PIN, REQUEST_ID), (BINDING, "another"), (None, REQUEST_ID)):
        host, calls = _reader(monkeypatch, old_result(request))
        with pytest.raises(host.Refusal, match="unavailable"):
            host.read_browser_status(None, None, None, None, pin)
        assert len(calls) == 1
    for expected in (PIN, {**BINDING, "target": "b" * 40}):
        host, _calls = _reader(monkeypatch, unsupported, legacy)
        with pytest.raises(host.Refusal, match="unavailable"):
            host.read_browser_status(None, None, None, None, expected)
    for result in (subprocess.CompletedProcess([], 2, b"", b""), unsupported):
        host, calls = _reader(monkeypatch, unsupported, result)
        with pytest.raises(host.Refusal, match="unavailable"):
            host.read_browser_status(None, None, None, None, None)
        assert calls == [READ, ("status", "--browser-status", "--json")]


@pytest.mark.parametrize("option", ["--browser-status", "--browser-status-v2"])
def test_projection_output_is_bounded_while_reading_the_launcher(tmp_path, option):
    host = payload()
    (tmp_path / "bin").mkdir()
    child = tmp_path / "bin/claudlobby"
    child.write_text("import sys; sys.stdout.buffer.write(b'x' * 32769)")
    runner = host.Runner(time.monotonic() + 10)
    found = {"install": tmp_path, "data": tmp_path}
    with pytest.raises(host.Refusal):
        host.launch(runner, constructed_env(), sys.executable, found, "status", option, "--json")
    assert runner.drained and not runner.active
    full = host.launch(runner, constructed_env(), sys.executable, found, "status", "--full", "--json")
    assert len(full.stdout) == 32769
