"""A first team whose start was refused stays refused, and one that stopped at registration goes on."""

from __future__ import annotations

import sqlite3

import pytest

from claudlobby import activation_identity, git_update as updater, update_operation
from claudlobby.active_config import read_current_config
from claudlobby.git_update import read_update
from tests.test_update_addition import _boots_again, _computer, _local, _start, _updates_again


@pytest.mark.parametrize("check", ["publication", "dependencies"])
def test_a_start_refused_by_the_last_checks_stays_refused(tmp_path, monkeypatch, check):
    """These run after the render and scope are frozen. The person is told the team did not start, so
    no later `continue` starts it; asking for the team again does."""
    case = _computer(tmp_path, monkeypatch)
    states = dict(case.native.states)

    ready = updater.UpdateStore.prepare_dependencies

    def refused(*_args, **_kwargs):
        raise updater.UpdateError("the last check refused")

    def refused_late(store, **options):  # it also runs before the render, where a refusal already clears
        return refused() if store.load().get("finalized", True) else ready(store, **options)
    with monkeypatch.context() as patch:
        if check == "publication":
            patch.setattr(update_operation, "prepare_publication", refused)
        else:
            patch.setattr(updater.UpdateStore, "prepare_dependencies", refused_late)
        with pytest.raises(updater.UpdateError, match="the last check refused"):
            _start(case)
    assert updater.apply_or_continue(case.installation) == {"update": None, "dispatch": "nothing_pending"}
    assert _local(case) == [] and len(case.dispatches) == 1 and case.native.states == states
    _updates_again(case)
    _boots_again(case)


def test_a_start_interrupted_in_the_last_checks_is_cleared_by_the_next_entry(tmp_path, monkeypatch):
    """The same when the start died there, so nothing cleaned up after it."""
    case = _computer(tmp_path, monkeypatch)

    def interrupted(*_args, **_kwargs):
        raise KeyboardInterrupt
    with monkeypatch.context() as patch:
        patch.setattr(updater, "_clear_quietly", lambda store: None)
        patch.setattr(update_operation, "prepare_publication", interrupted)
        with pytest.raises(KeyboardInterrupt):
            _start(case)
    record = read_update(case.installation)
    assert record["phase"] == "prepare" and record["finalized"] and updater.unfinalized_addition(record)
    assert updater.apply_or_continue(case.installation) == {"update": None, "dispatch": "nothing_pending"}
    assert _local(case) == [] and len(case.dispatches) == 1
    _boots_again(case)


def _registered(case):
    """Every current entry the registry holds, by kind and name, with how often it was written."""
    connection = sqlite3.connect(case.root / "state/plane/plane.db")
    try:
        return dict(((kind, alias), count) for kind, alias, count in connection.execute(
            "SELECT entity_type, entity_alias, COUNT(*) FROM registry_snapshots GROUP BY entity_type, entity_alias"))
    finally:
        connection.close()


def _scans(case):
    """How many scans the registry holds whole: each ends with its own completion."""
    from claudlobby.plane.db import connect_ro, db_file
    connection = connect_ro(db_file(case.root))
    try:
        return connection.execute("SELECT COUNT(*) FROM events WHERE kind = 'declaration'"
                                  " AND event = 'scan_completed'").fetchone()[0]
    finally:
        connection.close()


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_failed_registration_is_finished_by_continue(tmp_path, monkeypatch, when):
    """It fails with everything stopped, whether or not its entries reached the database."""
    case = _computer(tmp_path, monkeypatch)
    _start(case)
    request_id = read_update(case.installation)["request_id"]
    real = activation_identity._registry_scan

    def failing(context):
        if when == "after":
            real(context)
        raise activation_identity.ActivationError("the database went away")
    with monkeypatch.context() as patch:
        patch.setattr(activation_identity, "_registry_scan", failing)
        with pytest.raises(activation_identity.ActivationError, match="went away"):
            case.run_job()
        if when == "before":
            # While the cause lasts, continue says it again rather than a dead end.
            updater.apply_or_continue(case.installation, expected_request_id=request_id)
            with pytest.raises(activation_identity.ActivationError, match="went away"):
                case.run_job()
    updater.apply_or_continue(case.installation, expected_request_id=request_id)
    done = case.run_job()
    assert (done["request_id"], done["phase"], done["health_errors"]) == (request_id, "done", {})
    after = read_current_config(case.root, installation=case.installation)
    assert set(after["identities"]["fleets"]["web-app"]["bots"]) == {"lead", "engineer", "reviewer"}
    entries = _registered(case)
    assert {name for kind, name in entries if kind == "bot"} == {
        f"bot:web-app/{bot}" for bot in ("lead", "engineer", "reviewer")}
    assert entries[("fleet", "web-app")] == 1


@pytest.mark.parametrize("kept", ["three entries", "all but the end"])
def test_a_registration_cut_short_is_finished_and_not_written_twice(tmp_path, monkeypatch, kept):
    """Part of it reached the database, with or without every name: continue adds the rest, and no
    entry appears twice."""
    from claudlobby.plane import emit_api
    case = _computer(tmp_path, monkeypatch)
    _start(case)
    request_id = read_update(case.installation)["request_id"]
    real, sent = emit_api.emit_batch, []

    def cut(root, batch, **kwargs):
        if sent:
            raise sqlite3.OperationalError("disk is full")
        sent.append(len(batch))
        real(root, batch[:3] if kept == "three entries" else batch[:-1], **kwargs)
        raise sqlite3.OperationalError("disk is full")
    with monkeypatch.context() as patch:
        patch.setattr(emit_api, "emit_batch", cut)
        with pytest.raises(Exception):
            case.run_job()
    part = _registered(case)
    assert sent and part and _scans(case) == 0
    assert (len([1 for kind, _ in part if kind == "bot"]) == 3) == (kept == "all but the end")
    updater.apply_or_continue(case.installation, expected_request_id=request_id)
    assert case.run_job()["phase"] == "done"
    entries = _registered(case)
    assert _scans(case) == 1 and set(part) <= set(entries)
    assert all(count == 1 for count in entries.values())
