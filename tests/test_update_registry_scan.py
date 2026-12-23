"""What an ordinary update records in the plane registry, through the updater's own stages (#3768).

The computer is tests/no_team_start.py's, with the teams of tests/test_add_team_or_bot.py running on it. The
registry, its database and its scans are the real ones. The registry writes no second row for an entry that did not
change, so these tests count the finished scans as well.
"""

from __future__ import annotations

from collections import Counter
from contextlib import closing
import json
import signal

import pytest

from claudlobby import activation_identity, git_update as updater, resources, update_operation
from claudlobby.activation_state import ActivationRefusal
from claudlobby.commands.plane_registry import _verify
from claudlobby.git_update import read_update
from claudlobby.paths import Paths
from claudlobby.plane import emit_api
from claudlobby.plane.db import connect_ro, db_file
from claudlobby.plane.registry_read import entity_history
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import _Killed, _after, _in_use, _second
from tests.test_update_addition import _start
from tests.test_update_operation import Store, ended, record  # noqa: F401 (ended is a fixture)


def _plane(case):
    return closing(connect_ro(db_file(case.root)))


def _scans(case):
    """How many finished scans each team has."""
    with _plane(case) as conn:
        details = [json.loads(row[0]) for row in conn.execute(
            "SELECT detail FROM events WHERE kind = 'declaration' AND event = 'scan_completed'")]
    return Counter(detail["scope"].removeprefix("host+shared+fleet:") for detail in details if detail["complete"])


def _models(case):
    """The lead's model in each row the registry holds for that bot, oldest first."""
    with _plane(case) as conn:
        return [row["payload"]["model"] for row in entity_history(conn, "bot:web-app/lead")]


def _agrees(case, fleet="web-app"):
    """`plane registry --verify` for one team: it raises and names what differs."""
    package = resources.get_resources(installation=case.installation, limit=None)
    paths = Paths(case.root, package=package, fleet_dir=case.root / "local" / fleet)
    with _plane(case) as conn:
        return _verify(conn, paths).data["checked"] > 0


def _edit(case, old=b"model: opus", new=b"model: haiku"):
    """An edit of the first team's file, for the next update to take in."""
    path = case.root / "local/web-app/fleet.yaml"
    assert old in path.read_bytes()
    path.write_bytes(path.read_bytes().replace(old, new))


def _new_voice(case, text):
    """The next version changes a text of the shared library, which no team uses."""
    (case.installation.source / "library/voices/example.md").write_text(text)


def _status(done):
    return updater.status_view({**done, "job_outcome": {"attempt": 1, "at": 1, "result": "finished"}})


def _bots(case):
    return [case.native.states[f"com.claudlobby.web-app.{bot}.service"].rpartition(" ")[2]
            for bot in ("lead", "engineer", "reviewer")]


def test_an_update_records_one_scan_for_the_team_it_changed_and_none_for_another(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    _start(case, _second(case))
    assert case.run_job()["phase"] == "done"
    # A new team is recorded before it starts, and not once more at the end.
    assert _scans(case) == {"web-app": 1, "docs-site": 1} and _models(case) == ["opus"]
    _edit(case)
    _new_voice(case, "another voice\n")
    done = case.update(case.add_target())
    assert _scans(case) == {"web-app": 2, "docs-site": 1} and _models(case) == ["opus", "haiku"]
    assert _agrees(case) and _agrees(case, "docs-site")
    assert done["phase"] == "done" and done["registry_scans"] == {"web-app": "recorded"}
    assert _status(done)["update"]["registry_scans"] == {"web-app": "recorded"} and "finished" not in _status(done)
    # An update can only go forward. One that takes the change back is a change too.
    _edit(case, b"model: haiku", b"model: opus")
    case.update(case.add_target("Later source"))
    assert _scans(case) == {"web-app": 3, "docs-site": 1} and _models(case) == ["opus", "haiku", "opus"]


def test_a_change_that_no_team_uses_is_one_scan_in_all(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    _start(case, _second(case))
    assert case.run_job()["phase"] == "done"
    _new_voice(case, "another voice\n")
    done = case.update(case.add_target())
    assert _agrees(case) and _agrees(case, "docs-site")
    # The first team by name makes it, and it covers the others.
    assert _scans(case) == {"web-app": 1, "docs-site": 2} and done["registry_scans"] == {"docs-site": "recorded"}


def test_an_update_that_changes_no_row_records_none(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    _edit(case)
    case.update(case.add_target())
    assert _scans(case) == {"web-app": 2}  # that change is in, so nothing is behind
    done = case.update(case.add_target("Later source"))
    assert _scans(case) == {"web-app": 2} and "registry_scans" not in done and _agrees(case)


def test_a_scan_that_fails_is_reported_and_stops_nothing(tmp_path, monkeypatch, capsys):
    case = _in_use(tmp_path, monkeypatch)
    _edit(case)
    seen = []

    def refused(_context):
        seen.append(_bots(case))
        raise activation_identity.ActivationError("the database is away")
    with monkeypatch.context() as patch:
        patch.setattr(activation_identity, "_registry_scan", refused)
        done = case.update(case.add_target())
    assert seen == [["active"] * 3]  # every bot was back before the scan
    assert updater.healthy_done(done) and _models(case) == ["opus"]
    assert updater.apply_or_continue(case.installation)["dispatch"] == "nothing_pending"
    why = done["registry_scans"]["web-app"]
    assert "the database is away" in why
    message = _status(done)["finished"]["message"]
    assert message == (
        "The update is done and its bots are back, but `claudlobby plane registry` was not brought up to date for "
        f"web-app: {why}. What it shows there is from before the update; the bots run as updated. The next update tries again.")
    assert message in capsys.readouterr().err
    later = case.update(case.add_target("Later source"))
    assert later["registry_scans"] == {"web-app": "recorded"} and "finished" not in _status(later)
    assert _models(case) == ["opus", "haiku"] and _agrees(case)


def _cut_in_the_scan(patch):
    """The process ends between two of the scan's transactions: the team's own rows are in, the shared ones aren't."""
    real = emit_api.emit_batch

    def dying(root, events, **options):
        own = [event for event in events
               if (event.get("payload") or {}).get("entity_type") in ("fleet", "project", "bot")]
        if not own:
            return real(root, events, **options)
        real(root, own, **options)
        raise _Killed("emit_batch")
    patch.setattr(emit_api, "emit_batch", dying)


def _asked_to_end_in_the_scan(patch):
    """SIGTERM, as when the computer shuts down."""
    real = activation_identity._registry_scan

    def asked(context):
        signal.raise_signal(signal.SIGTERM)
        return real(context)
    patch.setattr(activation_identity, "_registry_scan", asked)


#: Where the run ends, and how many scans the team has by then: the new team's own, and this update's once it finished.
CUTS = {
    "before the scan": (lambda patch: _after(patch, update_operation, "_resume_restarted"), 1),
    "in the scan": (_cut_in_the_scan, 1),
    "asked to end in the scan": (_asked_to_end_in_the_scan, 2),
    "after the scan": (lambda patch: _after(patch, update_operation, "scan_registry"), 2),
}


@pytest.mark.parametrize("cut", CUTS)
def test_an_update_that_was_cut_off_and_goes_on_records_once(tmp_path, monkeypatch, ended, cut):  # noqa: F811
    case, (end, scans) = _in_use(tmp_path, monkeypatch), CUTS[cut]
    _edit(case)
    _new_voice(case, "another voice\n")
    told, tell = [], update_operation._resume_restarted
    monkeypatch.setattr(update_operation, "_resume_restarted", lambda *args: told.append(tell(*args)))
    with monkeypatch.context() as patch:
        end(patch)
        with pytest.raises((_Killed, ended)):
            case.update(case.add_target())
    assert read_update(case.installation)["phase"] == "restore" and _bots(case) == ["active"] * 3
    assert _scans(case) == {"web-app": scans}
    updater.apply_or_continue(case.installation)
    done = case.run_job()
    assert updater.healthy_done(done) and "finished" not in _status(done)
    assert _scans(case) == {"web-app": 2} and _models(case) == ["opus", "haiku"] and _agrees(case)
    # Held messages and the lead's notice go out once, unless the run ended in that very step.
    assert len(told) == (2 if cut == "before the scan" else 1)


def test_a_team_whose_recording_is_switched_off_keeps_its_rows(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    with (case.root / ".env").open("a") as settings:
        settings.write("PLANE_EMIT_ENABLED=0\n")
    _edit(case)
    done = case.update(case.add_target())
    assert updater.healthy_done(done) and "finished" not in _status(done)
    assert done["registry_scans"] == {"web-app": "switched off"}
    assert _scans(case) == {"web-app": 1} and _models(case) == ["opus"]


def test_a_refusal_worded_for_a_first_set_up_is_said_in_other_words(monkeypatch):
    store, record_now = Store(record()), record()

    def refused(*_args, **_kwargs):
        raise ActivationRefusal("no way to read the tiers that first-fleet setup needs; run host update continue")
    monkeypatch.setattr(update_operation, "read_rendered", lambda *_args: object())
    monkeypatch.setattr(resources, "get_resources", lambda **_kwargs: object())
    monkeypatch.setattr(update_operation, "registry_rows_behind", lambda *_args, **_kwargs: {"own"})
    monkeypatch.setattr(update_operation, "scan_registry", refused)
    update_operation._record_changed_teams(store, record_now, {"fleets": {"web-app": {}}})
    assert store.load()["registry_scans"] == {"web-app": "its .env files could not be read"}
