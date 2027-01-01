"""A repeated command still knows its own notice after an update (#4142).

A linked report records its task transition first, then sends its manager one notice, and keeps
the route it took: who sends, who receives, the target pane, and the version and the settings
fingerprint of that moment. An update changes the last two and nobody's place. A repeat under the
same request ID therefore finds its notice as before: a plain one says what became of it, and one
allowed retry sends it once. Another manager, another pane or another text is still refused, and a
notice that may have gone in is never sent again. A nudge, a feedback and a recheck digest only look.

The update is a real one on a made-up installation: a new commit, new settings, published by their
owner. The manager's pane is the stand-in of the retry tests.
"""
import json
import subprocess
from dataclasses import replace
from uuid import uuid4

import pytest

from claudlobby import active_config, context, message_context, message_operations, operation_context
from claudlobby import runtime_admission as admission
from claudlobby.standalone.resources import get_resources
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 (short private root)
from tests.test_message_outlives_lead import _leads
from tests.test_report_retry_uncertain import _MENU, _REFUSED, _SUBMITTED, _Pane, _attempts, _run, _worker_assignment
from tests.test_releases import installed  # noqa: F401 (cold dependency)
from tests.test_task_read_cli import active  # noqa: F401 (active private Plane)
from tests.test_task_write_cli import _counts


def _new_settings(monkeypatch, root, host):
    """The same version with other settings, published over the ones before."""
    before = active_config.read_current_config(root, installation=host.installation)
    after = json.loads(json.dumps(before))
    after["fleets"]["example"]["fleet"] += "\n# another setting\n"
    after["fingerprint"] = active_config._fingerprint(after)
    active_config.publish_current_config(after, installation=host.installation,
                                         expected_previous=before["fingerprint"])


def _new_version(monkeypatch, root, host):
    """The next version of the installed code, with its settings published over the ones before."""
    installation = host.installation
    before = active_config.read_current_config(root, installation=installation)
    subprocess.run(["git", "-C", str(installation.source), "-c", "user.name=Example", "-c",
                    "user.email=example@example.invalid", "commit", "--quiet", "--allow-empty", "-m", "Next version"],
                   check=True, timeout=30)
    revision = installation.preflight()
    assert revision != before["revision"]
    after = {**json.loads(json.dumps(before)), "revision": revision}
    after["fingerprint"] = active_config._fingerprint(after)
    active_config.publish_current_config(after, installation=installation, expected_previous=before["fingerprint"])
    package = get_resources(installation=installation)
    monkeypatch.setattr(context, "get_resources", lambda: package)
    monkeypatch.setattr(admission.RuntimeIdentity, "current", classmethod(lambda cls: cls(
        installation.cli, installation.native, "", installation, revision)))


_UPDATES = pytest.mark.parametrize("update", [_new_settings, _new_version], ids=["other-settings", "other-version"])


def _report(monkeypatch, capsys, root, host, *outcomes, expected, **options):
    """One worker's report whose notice met the first outcome: the pane, its command and its answer."""
    assignment = _worker_assignment(monkeypatch, root, host)
    pane = _Pane(monkeypatch, *outcomes, **options)
    pane.native(monkeypatch, message_operations, "send_committed_native_attempt")
    command = ("assignment", "complete", assignment, "--summary", "Finished", "--request-id", str(uuid4()))
    return pane, command, _run(capsys, root, *command, expected=expected)


@_UPDATES
def test_after_an_update_a_refused_notice_goes_in_once_without_a_second_report(update, active, monkeypatch, capsys):
    root, host = active
    pane, command, first = _report(monkeypatch, capsys, root, host, _REFUSED, _SUBMITTED, expected=5)
    recorded = _counts(root)
    update(monkeypatch, root, host)

    plain = _run(capsys, root, *command, expected=5)["data"]
    assert (plain["replayed"], plain["notification"], plain["transport_reason"]) == (True, "failed", _MENU)
    assert len(pane.sends) == 1, "a plain repeat sends nothing"

    retried = _run(capsys, root, *command, "--retry-uncertain", expected=0)["data"]
    assert (retried["replayed"], retried["notification"]) == (True, "received")
    assert pane.sends == [first["data"]["message_id"]] * 2
    assert _counts(root) == recorded, "the retry wrote no second report"
    again = _run(capsys, root, *command, "--retry-uncertain", expected=4)
    assert again["error"]["code"] == "conflict" and len(pane.sends) == 2
    assert _attempts(capsys, root, command[-1]) == [("failed", _MENU), ("submitted", None)]


@_UPDATES
def test_after_an_update_a_plain_repeat_makes_the_first_try_that_never_was(update, active, monkeypatch, capsys):
    root, host = active
    assignment = _worker_assignment(monkeypatch, root, host)
    pane = _Pane(monkeypatch, _SUBMITTED)
    pane.native(monkeypatch, message_operations, "send_committed_native_attempt")
    command = ("assignment", "complete", assignment, "--summary", "Finished", "--request-id", str(uuid4()))

    def ends(*_args, **_options):
        raise RuntimeError("the command ends between its record and its notice")
    with monkeypatch.context() as cut:
        cut.setattr(message_operations, "send_committed_native_attempt", ends)
        first = _run(capsys, root, *command, expected=5)["data"]
    recorded = _counts(root)
    assert pane.sends == [] and first["recording"] == "committed"
    update(monkeypatch, root, host)
    for _again in range(2):
        repeated = _run(capsys, root, *command, expected=0)["data"]
        assert (repeated["replayed"], repeated["notification"]) == (True, "received")
        assert pane.sends == [first["message_id"]] and _counts(root) == recorded


@_UPDATES
def test_after_an_update_a_repeat_answers_with_the_receipt_of_a_notice_that_arrived(update, active, monkeypatch,
                                                                                    capsys):
    root, host = active
    pane, command, first = _report(monkeypatch, capsys, root, host, _SUBMITTED, expected=0)
    update(monkeypatch, root, host)
    again = _run(capsys, root, *command, expected=0)["data"]
    assert again["replayed"] and again["message_id"] == first["data"]["message_id"]
    assert (again["notification"], again["receipt_observation"], again["integrity_verdict"]) == (
        "received", "received", "delivered")
    assert len(pane.sends) == 1


@_UPDATES
def test_after_an_update_a_notice_that_may_have_gone_in_is_not_sent_again(update, active, monkeypatch, capsys):
    root, host = active
    pane, command, _first = _report(monkeypatch, capsys, root, host, _SUBMITTED, _SUBMITTED, expected=5,
                                    receives=False)
    update(monkeypatch, root, host)
    assert _run(capsys, root, *command, expected=5)["data"]["notification"] == "submitted"
    refused = _run(capsys, root, *command, "--retry-uncertain", expected=4)
    assert refused["error"]["code"] == "conflict" and len(pane.sends) == 1


@_UPDATES
def test_after_an_update_a_proof_still_on_its_way_permits_no_retry(update, active, monkeypatch, capsys):
    root, host = active
    pane, command, _first = _report(monkeypatch, capsys, root, host, _REFUSED, _SUBMITTED, expected=5)
    update(monkeypatch, root, host)
    monkeypatch.setattr(message_operations, "pending_transmission_proof", lambda root, message_id: "pending")
    refused = _run(capsys, root, *command, "--retry-uncertain", expected=4)
    assert refused["error"]["code"] == "conflict" and len(pane.sends) == 1


def _another_manager(monkeypatch, root, command):
    _leads(root, context.get_resources(), "relief")
    return command


def _another_destination(monkeypatch, root, command):
    resolve = message_context.resolve_message_route

    def elsewhere(*args, **options):
        route = resolve(*args, **options)
        return replace(route, peer_destination=replace(route.peer_destination, session="another"),
                       manager_destination=replace(route.manager_destination, session="another"))
    monkeypatch.setattr(message_context, "resolve_message_route", elsewhere)
    return command


def _another_text(monkeypatch, root, command):
    return tuple("Finished, and more" if word == "Finished" else word for word in command)


@pytest.mark.parametrize("cold", [{"relief": "testing"}], indirect=True, ids=["three-bots"])
@_UPDATES
@pytest.mark.parametrize("change", [_another_manager, _another_destination, _another_text],
                         ids=["another-manager", "another-destination", "another-text"])
def test_after_an_update_anything_else_that_differs_is_still_refused(change, update, active, monkeypatch, capsys):
    root, host = active
    pane, command, _first = _report(monkeypatch, capsys, root, host, _REFUSED, _SUBMITTED, expected=5)
    update(monkeypatch, root, host)
    command = change(monkeypatch, root, command)
    for more in ((), ("--retry-uncertain",)):
        refused = _run(capsys, root, *command, *more, expected=4)
        assert refused["error"]["code"] == "conflict" and len(pane.sends) == 1


_ONLY_LOOK = {
    "nudge": ("task", "nudge", "TASK", "--reason", "Please decide"),
    "feedback": ("task", "feedback", "TASK", "--actor", "human:operator", "--expected-assignment", "none",
                 "--text", "Looks good"),
    "recheck": ("task", "recheck", "--max-age-h", "0")}


@_UPDATES
@pytest.mark.parametrize("words", _ONLY_LOOK.values(), ids=_ONLY_LOOK)
def test_after_an_update_a_repeat_that_only_looks_says_what_became_of_its_notice(words, update, active, monkeypatch,
                                                                                 capsys):
    root, host = active
    monkeypatch.setattr(operation_context, "_local_operator_alias", lambda: "human:operator")
    pane = _Pane(monkeypatch, _REFUSED, _SUBMITTED)
    pane.native(monkeypatch, message_operations, "send_committed_native_attempt")
    task = _run(capsys, root, "task", "admit", "--title", "Look at this", "--request-id", str(uuid4()),
                expected=0)["data"]["task_id"]
    command = (*(task if word == "TASK" else word for word in words), "--request-id", str(uuid4()))
    _run(capsys, root, *command, expected=5)
    update(monkeypatch, root, host)
    again = _run(capsys, root, *command, expected=5)["data"]
    assert (again["replayed"], again["notification"], again["transport_reason"]) == (True, "failed", _MENU)
    assert len(pane.sends) == 1
