"""An update that ends with a bot, a service or a timed job down: what a person is told, and what runs meanwhile (#2737).

The rules are read from records made by hand. The last tests run whole updates on tests/no_team_start.py's computer.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby import git_update as updater, planned_restart, update_operation as operation
from claudlobby.supervision_runtime import RuntimeEvidenceError
from claudlobby.update_services import NoTelegramToken, service_is_back
from tests.test_update_operation import Store

REQUEST = "0b6c1d52-3f0e-4c51-9d7e-2f8f4f1f7a10"
SECRET = "/home/someone/.env says TOKEN=8888888:AAAAAAAAAAAAAAAAAAAA"
READY = {"restore": "pending", "service_back": True}
RETRY = "Put that right, then run: claudlobby host update continue"
ALL_BACK = "Everything else is back, with its checks and alerts."


def unit(target, *, team=None, bot=None, manager="Linux", scheduled=False, disposition=None, intent=None, **progress):
    """One row of an update's record, as the restore leaves it: (key, row)."""
    source = f"/data/{target}" if manager == "Linux" else f"/data/{target}.plist"
    row = {"target": target, "manager": manager, "scheduled": scheduled, "restore_native": "enabled loaded active",
           "disposition": disposition or ("running" if bot else "resident"), "installed": [{"path": source}],
           "bot_binding": [f"/data/{bot}", bot, "/tmp/private"] if bot else None,
           "declaration": {"source": source, "scope": "bot" if bot else "fleet" if team else "host",
                           "fleet": team, "bot": bot, "service": None}, **(intent or {})}
    return target, {"intent": row, "restore": None, **progress}


def bot(name, team="acme", **progress):
    return unit(f"com.example.{team}.{name}.service", team=team, bot=name, **{**READY, **progress})


def finished(*failed, back=(), **fields):
    """A finished update whose `failed` units are down, each with an error text nobody but `--full` may show."""
    rows = {key: {**row, "restore_error": SECRET} for key, row in failed}
    rows.update((key, {**row, "restore": "done"}) for key, row in back)
    return {"phase": "done", "request_id": REQUEST, "target": "a" * 40, "consumers": rows,
            "health_errors": {key: SECRET for key, _ in failed}, "scope": {},
            "job_dispatch": {"state": "finished", "attempt": 1},
            "job_outcome": {"attempt": 1, "at": 1_800_000_000, "result": "finished"}, **fields}


RECORDER = "claudlobby-plane-daemon.service"
FILES = {"restore": "files"}


@pytest.mark.parametrize("failed, words", [
    ([bot("ada")], ["ada (team acme) could not start: it did not report ready after its start."]),
    ([bot("ada", no_token=True)], ["ada (team acme) could not start: no Telegram bot token is set."]),
    ([bot("ada", restore="files")], ["ada (team acme) could not start: its service could not be put back."]),
    ([bot("ada", restore=None)], ["ada (team acme) could not start: its service could not be put back."]),
    ([bot("ada", service_back=False)], ["ada (team acme) could not start: its service was not loaded again."]),
    # Several, by team and by reason, and each of them named.
    ([bot("ada"), bot("bea"), bot("cleo"), bot("dora"), bot("eve", "birch"), bot("finn", restore="files")],
     ["ada, bea, cleo and dora (team acme) could not start: they did not report ready after their start.",
      "finn (team acme) could not start: its service could not be put back.",
      "eve (team birch) could not start: it did not report ready after its start."]),
    # A bot that nobody wants to run is not said to have failed its start.
    ([bot("ada", disposition="stopped", restore="files")],
     ["ada (team acme) stays stopped, but its service could not be put back."]),
    ([bot("ada", stop_asked=True, restore="files")],
     ["ada (team acme) stays stopped, but its service could not be put back."]),
    ([bot("ada", intent={"preserved_mask": True}, restore="done")],
     ["ada (team acme) is still paused: the update found it paused, and nobody has started or stopped it since."]),
    ([bot("ada", restore="done")],
     ["ada (team acme) is back, but it is not confirmed that it went on with its earlier session."]),
    # What is no bot, in plain words with its name beside them.
    ([unit(RECORDER, **FILES)],
     ["The recorder (plane-daemon) of this computer could not start: its service could not be put back."]),
    ([unit("other-prefix-plane-view.service", **READY)],
     ["The page that shows the teams' work (plane-view) of this computer could not start: its service does not run."]),
    ([unit("claudlobby-example.service", **READY)],
     ["The service example of this computer could not start: its service does not run."]),
    # A timed job: on Linux a service and its timer, which is one job, and on a Mac one unit.
    ([unit("com.example.acme.keepalive.service", team="acme", scheduled=True, **FILES),
      unit("com.example.acme.keepalive.timer", team="acme", **FILES)],
     ["The watchdog (keepalive) of team acme is off: its service could not be put back."]),
    ([unit("com.example.birch.creds-check.timer", team="birch", restore="pending")],
     ["The timed job creds-check of team birch is off: its timer was not loaded again."]),
    ([unit("com.example.acme.fleet-pulse", team="acme", manager="Darwin", scheduled=True, **READY)],
     ["The health check (fleet-pulse) of team acme is off: its timer does not run."]),
    ([unit("com.example.acme.nightly-keepalive.timer", team="acme", restore="pending")],  # a job of the team's own
     ["The timed job nightly-keepalive of team acme is off: its timer was not loaded again."]),
    # Bots first, whatever their names.
    ([unit("a.service", **READY), bot("zoe")],
     ["zoe (team acme) could not start: it did not report ready after its start.",
      "The service a of this computer could not start: its service does not run."]),
])
def test_each_unit_that_is_not_back_is_named_with_a_reason_from_the_record(failed, words):
    record = finished(*failed)
    assert updater.failed_words(record) == words
    assert updater.unhealthy_words(record).startswith(" ".join(words)) and SECRET not in " ".join(words)


def test_an_error_whose_unit_the_record_does_not_hold_is_named_too():
    record = {**finished(), "health_errors": {"example.service": SECRET}}
    assert updater.failed_words(record) == ["The service example of this computer could not start: "
                                            "the reason is in claudlobby host update status --full."]


def test_nothing_is_said_of_an_update_that_left_nothing_down():
    assert updater.unhealthy_words(None) == updater.unhealthy_words(finished()) == ""
    assert updater.unhealthy_words({**finished(bot("ada")), "phase": "restore"}) == ""
    assert updater.stopped_view(finished()) is None


def test_every_report_opens_with_the_same_sentence(monkeypatch, tmp_path):
    """Plain status and its JSON, the progress line, the alert, the event and the updater's closing line."""
    record = finished(bot("ada"), unit(RECORDER, **FILES))
    said = ("ada (team acme) could not start: it did not report ready after its start. "
            "The recorder (plane-daemon) of this computer could not start: its service could not be put back. ")
    sentence = updater.unhealthy_words(record)
    assert sentence.startswith(said) and sentence.endswith(RETRY)
    view = updater.status_view(record)
    assert next(iter(view)) == "stopped"
    assert view["stopped"] == {"message": sentence, "next": "claudlobby host update continue"}
    assert view["update"]["health_errors"] == record["health_errors"], "programs read it as before"
    alert = updater._unfinished_text(tmp_path, record, None)
    assert alert.startswith(f"FLEET ALERT: {said}")
    assert f"{RETRY} --expected-request {REQUEST} from a shell outside any bot session." in alert
    events, printed = [], []
    monkeypatch.setattr(updater, "_record_event", lambda subject, store, record, reason: events.append(reason))
    monkeypatch.setattr(updater, "_say", printed.append)
    monkeypatch.setattr(updater, "_drop_replaced", lambda store: None)
    monkeypatch.setattr(updater, "cleanup_candidate", lambda store: store.load())
    updater._record_stopped_run(Store(record), None)
    updater._finish(Store(record))
    assert events == [sentence] and printed == [f"claudlobby update: {sentence}"]
    for text in (json.dumps(view["stopped"]), alert, *events, *printed):
        assert SECRET not in text and "TOKEN" not in text


def test_a_last_run_that_was_cut_off_is_told_after_what_is_down(tmp_path):
    outcome = {"attempt": 2, "at": 1_800_000_000, "result": "refused"}
    record = finished(bot("ada"), job_outcome=outcome, stage_error={"stage": "restore", "detail": "the lock was held"})
    for text in (updater.stopped_view(record)["message"], updater._unfinished_text(tmp_path, record, None)):
        down, last = text.index("ada (team acme) could not start"), text.index("The last run stopped too")
        assert down < last < text.index("the lock was held") < text.index("Put that right")


def test_nothing_is_said_to_be_down_while_a_run_is_at_work():
    """A `continue` tries the unit again: the sentence of the run before it is no longer known to be true."""
    record = finished(bot("ada"), job_dispatch={"state": "entered", "attempt": 2})
    del record["job_outcome"]
    assert updater.stopped_view(record) is None
    assert next(iter(updater.status_view(record))) == "update"


@pytest.mark.parametrize("failure, said", [(NoTelegramToken("no token"), {"no_token": True, "service_back": True}),
                                           (updater.UpdateError("late"), {"no_token": False, "service_back": True})])
def test_the_restore_keeps_what_the_sentence_is_made_from(monkeypatch, failure, said):
    key, row = bot("ada", service_back=None)
    store = Store(finished((key, row)))
    adapter = SimpleNamespace(call=None)

    def restore(*_args):
        raise failure
    monkeypatch.setattr(operation, "restore_consumer", restore)
    monkeypatch.setattr(operation, "service_is_back", lambda *_: True)
    operation._restore_one(store, key, adapter, None, row)
    kept = store.record["consumers"][key]
    assert {name: kept[name] for name in said} == said and kept["restore_error"] == str(failure)
    # The next pass brings it back, and nothing of the failure is left.
    monkeypatch.setattr(operation, "restore_consumer", lambda *_args: None)
    operation._restore_one(store, key, adapter, None, row)
    assert not {"no_token", "service_back", "restore_error"} & set(store.record["consumers"][key])


@pytest.mark.parametrize("restore, state, back", [
    ("pending", "enabled loaded failed", True), ("pending", "enabled loaded activating", True),
    ("pending", "masked-runtime masked inactive", False), ("pending", "not-found not-found inactive", False),
    ("pending", None, False), ("files", "enabled loaded inactive", False), (None, "enabled loaded inactive", False)])
def test_a_service_is_back_once_the_service_manager_has_it_loaded(monkeypatch, restore, state, back):
    from claudlobby import update_services

    def answer(*_args, **_kwargs):
        if state is None:
            raise RuntimeEvidenceError("svc_inventory_state", "unit", "no answer")
        return state
    monkeypatch.setattr(update_services, "_native", answer)
    assert service_is_back(None, bot("ada", restore=restore)[1]) is back


def test_a_lead_is_told_of_its_own_team_only():
    record = finished(bot("ada"), bot("bea", "birch"), unit(RECORDER, **FILES))
    down = " ".join(updater.failed_words(record, team="acme"))
    assert down == "ada (team acme) could not start: it did not report ready after its start."
    text = planned_restart.lead_notice(1, 0, reason="update", down=down)
    assert text == (f"Your team restarted for an update. {down} The rest of the team is back. The operator puts that "
                    "right, then runs: claudlobby host update continue. 1 message sent during the restart reached its "
                    "teammate. Carry on with your work.")
    assert updater.failed_words(record, team="cedar") == []


def test_the_restore_gives_each_lead_the_sentence_of_its_team(monkeypatch):
    record = finished(bot("ada"), bot("bea", "birch", restore="done"))
    del record["health_errors"]["com.example.birch.bea.service"]
    teams = {name: SimpleNamespace(fleet=SimpleNamespace(name=name, manager="lead")) for name in ("acme", "birch")}
    told = {}
    monkeypatch.setattr(operation, "_restarting", lambda record: [])
    monkeypatch.setattr(operation, "_fleets", lambda *_args: teams)
    monkeypatch.setattr(planned_restart, "deliver_held", lambda root, package: {})
    monkeypatch.setattr(operation, "_notify_lead",
                        lambda context, package, notice, request: told.update({context.fleet.name: notice}))
    operation._resume_restarted(Store(record), record, None)
    assert "ada (team acme) could not start" in told["acme"] and "and is back" not in told["acme"]
    assert told["birch"] == "Your team restarted for an update and is back. Carry on with your work."
