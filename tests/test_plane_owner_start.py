"""Starting a paired, linked computer with no team, through `owner_start.start`.

The computer is tests/no_team_start.py's: the updater's own stages run, and only
the native layer is a stand-in. Consent is the typed guide's: an object whose
`approve` returns for yes and raises for no.
"""

from __future__ import annotations

from pathlib import Path
import time

import pytest

from claudlobby import git_update as updater
from claudlobby.command_result import CommandFailure
from claudlobby.git_update import UpdateError, UpdateStore, read_update
from claudlobby.paths import Paths
from claudlobby.plane.owner_access import PrincipalRef
from claudlobby.plane.owner_source import start_state
from claudlobby.plane.workspace_assertion import WorkspaceAttestation
from claudlobby.plane import owner_start
from tests.no_team_start import Case
from tests.fixtures.current_runtime import current_runtime  # noqa: F401

OWNER = PrincipalRef("tailscale:controlplane.tailscale.com", "1001")
ISSUER = "https://accounts.example.test"
ORIGIN = "https://plane.example.test"


class Consent:
    """The typed guide's consent: `approve` returns for yes and raises for no.

    `during` runs while the card waits, before the answer.
    """

    def __init__(self, answer=True, during=None):
        self.answer, self.during, self.calls = answer, during, []

    def approve(self, action, scope, *, expires_at=None, **_kwargs):
        self.calls.append((action, scope))
        if self.during is not None:
            self.during()
        if not self.answer:
            raise CommandFailure("conflict", "the start was declined")


WORKSPACE = "00000000-0000-4000-8000-000000000002"
WEBSITE_USER = "00000000-0000-4000-8000-000000000001"


def _paired(case, *, workspace=True):
    access = case.access
    pairing = access.begin_pairing(OWNER)
    owner = access.confirm_pairing(pairing.token, expected_principal=OWNER)
    if workspace:
        access.workspace().initialize(expected_owner=owner)
        _link(access, owner)
    return owner


def _link(access, owner, *, workspace=WORKSPACE, user=WEBSITE_USER):
    linked, principal = access.workspace(), owner.principal
    challenge = linked.begin(principal, issuer=ISSUER, operational_origin=ORIGIN)
    now = int(time.time())
    proposal = linked.stage(WorkspaceAttestation(
        ISSUER, user, workspace, owner.host_uid, challenge.nonce, ORIGIN, now, now + 120,
        "00000000-0000-4000-8000-000000000003"), principal)
    linked.confirm(expected_proposal=proposal)
    assert linked.status()[0] == "active"


def _computer(tmp_path, monkeypatch, *, owner=None, workspace=True, **kwargs):
    case = Case(tmp_path, monkeypatch, owner=owner, **kwargs)
    _paired(case, workspace=workspace)
    return case, Paths(case.root, package=case.package(case.target))


def _start(case, paths, consent, **kwargs):
    kwargs.setdefault("directory", case.directory)
    return owner_start.start(paths, case.access, None, consent=consent, **kwargs)


def _files(root):
    # A SQLite reader may leave its shared-memory sidecars; nothing else may change.
    return sorted((path, path.stat().st_mtime_ns) for path in root.rglob("*")
                  if path.is_file() and not path.name.endswith(("-shm", "-wal")))


def _settings(case):
    return case.settings.read_bytes() if case.settings.exists() else None


def _untouched(case, before, settings):
    """Nothing was written: no record, configuration, database, unit or settings change."""
    state = case.root / "state"
    assert _files(case.root) == before and _settings(case) == settings
    assert not (state / "update.json").exists() and not (state / "config.json").exists()
    assert not (state / "plane/plane.db").exists() and not list(case.directory.iterdir())
    assert start_state(case.root, case.installation) == "fresh"


def _owner_plan(case, **config):
    from claudlobby.commands.host_owner_setup import _owner_override_plan

    return _owner_override_plan(case.root, {
        "origin": "https://host.example.test", "tailscale": str(case.python), "tailscale_socket": None,
        "socket": str(case.root / "state/owner/owner.sock"),
        "workspace_issuer": ISSUER, "workspace_origin": ORIGIN, **config})


@pytest.mark.parametrize("owner", [None, "off"])
def test_a_declined_start_leaves_nothing(tmp_path, monkeypatch, owner):
    case, paths = _computer(tmp_path, monkeypatch, owner=owner)
    before, settings = _files(case.root), _settings(case)
    with pytest.raises(CommandFailure, match="declined"):
        _start(case, paths, Consent(answer=False))
    _untouched(case, before, settings)


@pytest.mark.parametrize("owner,stub_extras", [(None, True), ("on", True), ("off", True), ("on", False)])
def test_the_card_lists_everything_the_start_installs(tmp_path, monkeypatch, owner, stub_extras):
    """Unit for unit, with the updater's own job definition published as a start publishes it."""
    case, paths = _computer(tmp_path, monkeypatch, owner=owner, real_job=True, stub_extras=stub_extras)
    consent = Consent()
    state, ids = _start(case, paths, consent)
    assert state == "starting"
    ((action, scope),) = consent.calls
    assert action == "start_workspace"
    case.run_job()
    assert start_state(case.root, case.installation) == "started"
    listed = ({name + ".service" for name in scope["services"]}
              | {name + suffix for name in scope["jobs"] for suffix in (".service", ".timer")}
              | {Path(scope["updater_job"]).name, Path(scope["restart_notice_job"]).name})
    assert {path.name for path in case.directory.iterdir() if path.is_file() and not path.is_symlink()} == listed
    wanted = [path for path in case.directory.glob("*.wants/*")]
    assert wanted and all(path.is_symlink() and path.resolve().name in listed for path in wanted)
    assert Path(scope["updater_job"]).parent == Path(scope["restart_notice_job"]).parent == case.directory
    assert all(Path(path).is_file() for path in scope["installation_files"])
    assert (owner == "on") is ("claudlobby-plane-owner" in scope["services"])
    assert scope["native_directory"] == str(case.directory)
    assert scope["database"] == str(case.root / "state/plane/plane.db")
    assert (case.root / "state/plane/plane.db").is_file()
    assert scope["settings"]["path"] == str(case.settings)
    assert scope["settings"]["sha256"] == (owner_start._digest(case.settings) if owner else "absent")
    record = read_update(case.installation)
    assert ids == {"request_id": record["request_id"], "config_fingerprint": record["config_fingerprint"],
                   "target": case.target}
    assert record["restart_notice"] == {"on": True, "job": "in place"}
    assert record["initialization_scope"] == {"directory": str(case.directory), "manifests": []}


@pytest.mark.every_push(reason="it guards that nothing is written before a yes")
def test_a_planned_settings_change_is_on_the_card_and_written_only_after_approval(tmp_path, monkeypatch):
    from claudlobby.config import load_host_jobs

    case, paths = _computer(tmp_path, monkeypatch, owner="off", real_job=True)
    plan = _owner_plan(case)
    before = case.settings.read_bytes()
    with pytest.raises(CommandFailure, match="declined"):
        _start(case, paths, Consent(answer=False), owner_plan=plan)
    assert case.settings.read_bytes() == before and load_host_jobs()["plane-owner"]["enroll"] is False
    consent = Consent()
    assert _start(case, paths, consent, owner_plan=plan)[0] == "starting"
    ((_action, scope),) = consent.calls
    assert scope["settings"] == {"path": str(case.settings), "sha256": plan["binding"]["sha256"]}
    assert "claudlobby-plane-owner" in scope["services"]
    assert case.settings.read_bytes() == plan["content"]
    case.run_job()
    assert {path.name for path in case.directory.iterdir()} >= {
        name + ".service" for name in scope["services"]}


def test_settings_changed_while_the_card_waits_start_nothing(tmp_path, monkeypatch):
    case, paths = _computer(tmp_path, monkeypatch, owner="off")
    switched = b"host:\n  jobs:\n    disk-monitor:\n      enroll: false\n"
    with pytest.raises(CommandFailure, match="settings changed after approval"):
        _start(case, paths, Consent(during=lambda: case.settings.write_bytes(switched)))
    assert not (case.root / "state/update.json").exists() and not list(case.directory.iterdir())
    assert start_state(case.root, case.installation) == "fresh"


def test_a_start_under_way_returns_the_same_identifiers_and_asks_nothing(tmp_path, monkeypatch):
    case, paths = _computer(tmp_path, monkeypatch)
    state, ids = _start(case, paths, Consent())
    assert state == "starting"
    case.job_state = "running"
    again = Consent()
    assert _start(case, paths, again) == ("starting", ids)
    assert again.calls == [] and len(case.dispatches) == 1


def test_a_second_call_while_the_start_holds_its_lock_is_starting(tmp_path, monkeypatch):
    """Between preparation and dispatch a start holds the update lock; a second call waits for nothing."""
    case, paths = _computer(tmp_path, monkeypatch)
    with UpdateStore(case.installation) as store:
        record = updater._prepare_update_locked(store, target=case.target, initialization=case.scope,
                                                prepare_only=True)
        again = Consent()
        state, ids = _start(case, paths, again)
        assert (state, ids["request_id"]) == ("starting", record["request_id"])
        assert again.calls == [] and case.dispatches == []
    # With the lock free and no dispatch, that start died before dispatching.
    again = Consent()
    state, failure = _start(case, paths, again)
    assert (state, failure["request_id"]) == ("failed", record["request_id"])
    assert again.calls == [] and case.dispatches == []


def test_a_refused_dispatch_is_reported_with_its_request_and_then_reads_failed(tmp_path, monkeypatch):
    case, paths = _computer(tmp_path, monkeypatch)
    case.refuse_run = UpdateError("updater native launch was not acknowledged")
    with pytest.raises(CommandFailure, match="did not complete") as refused:
        _start(case, paths, Consent())
    record = read_update(case.installation)
    assert refused.value.data == {"request_id": record["request_id"]}
    assert "host update continue" in refused.value.error.hint
    assert record["job_dispatch"]["state"] == "pending" and case.dispatches == []
    again = Consent()
    state, failure = _start(case, paths, again)
    assert (state, failure["request_id"]) == ("failed", record["request_id"])
    assert again.calls == [] and case.dispatches == []


@pytest.mark.parametrize("job_state,expected", [("inactive", "failed"), ("failed", "failed"),
                                                ("running", "starting"), ("starting", "starting")])
def test_an_entered_job_is_read_from_its_native_state(tmp_path, monkeypatch, job_state, expected):
    case, paths = _computer(tmp_path, monkeypatch)
    _state, ids = _start(case, paths, Consent())
    with UpdateStore(case.installation) as store:
        record = store.load()
        record["job_dispatch"] = {**record["job_dispatch"], "state": "entered"}
        store.save(record)
    case.job_state = job_state
    state, detail = _start(case, paths, Consent())
    assert (state, detail["request_id"]) == (expected, ids["request_id"])
    assert len(case.dispatches) == 1


def test_a_second_card_approved_after_a_start_began_refuses_and_dispatches_nothing(tmp_path, monkeypatch):
    case, paths = _computer(tmp_path, monkeypatch)
    inner = []
    # While the first card waits, a second call is shown its own card, approved and run.
    first = Consent(during=lambda: inner.append(_start(case, paths, Consent())))
    with pytest.raises(CommandFailure, match="refuses an existing update operation"):
        _start(case, paths, first)
    ((state, ids),) = inner
    assert state == "starting" and case.dispatches == [ids["request_id"]]
    assert read_update(case.installation)["request_id"] == ids["request_id"]


def test_a_started_computer_returns_started_and_changes_nothing(tmp_path, monkeypatch):
    case, paths = _computer(tmp_path, monkeypatch)
    _start(case, paths, Consent())
    case.run_job()
    before = _files(case.root)
    again = Consent()
    assert _start(case, paths, again) == ("started", None)
    assert again.calls == [] and _files(case.root) == before


def test_a_start_that_finishes_after_the_unlocked_read_is_started(tmp_path, monkeypatch):
    from claudlobby.plane import owner_source

    case, paths = _computer(tmp_path, monkeypatch)
    _start(case, paths, Consent())
    read = owner_source.start_state

    def then_finished(root, installation):
        state = read(root, installation)
        case.run_job()
        return state
    monkeypatch.setattr(owner_source, "start_state", then_finished)
    assert _start(case, paths, Consent()) == ("started", None)


def test_a_start_record_gone_after_the_unlocked_read_reads_as_start_state_now_does(tmp_path, monkeypatch):
    from claudlobby.plane import owner_source

    case, paths = _computer(tmp_path, monkeypatch)
    _start(case, paths, Consent())
    read, calls = owner_source.start_state, []

    def then_gone(root, installation):
        calls.append(1)
        state = read(root, installation)
        if len(calls) == 1:
            assert state == "starting"
            (case.root / "state/update.json").unlink()
        return state
    monkeypatch.setattr(owner_source, "start_state", then_gone)
    again = Consent()
    assert _start(case, paths, again) == (read(case.root, case.installation), None)
    assert again.calls == [] and len(calls) == 2


@pytest.mark.parametrize("job_state,expected", [("running", "starting"), ("inactive", "failed")])
def test_reading_a_start_in_progress_writes_nothing(tmp_path, monkeypatch, job_state, expected):
    case, paths = _computer(tmp_path, monkeypatch)
    _start(case, paths, Consent())
    with UpdateStore(case.installation) as store:
        record = store.load()
        record["job_dispatch"] = {**record["job_dispatch"], "state": "entered"}
        store.save(record)
    case.job_state = job_state
    before = _files(case.root)
    assert _start(case, paths, Consent())[0] == expected
    assert _files(case.root) == before


def test_a_started_computer_with_an_ordinary_update_pending_returns_started(tmp_path, monkeypatch):
    case, paths = _computer(tmp_path, monkeypatch)
    _start(case, paths, Consent())
    case.run_job()
    later = case.add_target()
    assert updater.apply_or_continue(case.installation, target=later)["job"] == {"dispatch": "started"}
    record = read_update(case.installation)
    assert record["phase"] != "done" and "initialization_scope" not in record
    for when in ("in flight", "done with health errors"):
        if when != "in flight":
            case.run_job()
            with UpdateStore(case.installation) as store:
                record = store.load()
                assert record["phase"] == "done"
                record["health_errors"] = {"claudlobby-plane-daemon.service": "unit failed to start"}
                store.save(record)
        before, dispatched, again = _files(case.root), len(case.dispatches), Consent()
        assert _start(case, paths, again) == ("started", None), when
        assert again.calls == [] and _files(case.root) == before and len(case.dispatches) == dispatched


def test_a_stopped_start_returns_failed_with_its_request(tmp_path, monkeypatch):
    case, paths = _computer(tmp_path, monkeypatch)
    _state, ids = _start(case, paths, Consent())
    case.run_job()
    with UpdateStore(case.installation) as store:
        record = store.load()
        record["health_errors"] = {"claudlobby-plane-daemon.service": "unit failed to start"}
        store.save(record)
    again = Consent()
    state, failure = _start(case, paths, again)
    assert state == "failed" and failure["request_id"] == ids["request_id"]
    assert "The recorder (plane-daemon) of this computer was started, but it does not answer" in failure["line"]
    assert f"host update continue --expected-request {ids['request_id']}" in failure["line"]
    assert again.calls == [] and len(case.dispatches) == 1


def test_the_updater_continues_a_start_only_by_its_own_request(tmp_path, monkeypatch):
    """Phase 2's `host update continue --expected-request` reaches apply_or_continue."""
    case, paths = _computer(tmp_path, monkeypatch)
    _state, ids = _start(case, paths, Consent())
    with pytest.raises(UpdateError, match="no longer current"):
        updater.apply_or_continue(case.installation, expected_request_id="00000000-0000-4000-8000-0000000000ff")
    result = updater.apply_or_continue(case.installation, expected_request_id=ids["request_id"])
    assert result["update"]["request_id"] == ids["request_id"]
    case.run_job()
    assert start_state(case.root, case.installation) == "started"


@pytest.mark.parametrize("missing", ["pairing", "workspace", "revoked pairing", "inactive workspace"])
def test_a_start_needs_an_active_pairing_and_linked_workspace(tmp_path, monkeypatch, missing):
    case = Case(tmp_path, monkeypatch)
    if missing != "pairing":
        owner = _paired(case, workspace=missing != "workspace")
        if missing == "revoked pairing":
            case.access.revoke_owner(expected_revision=owner.revision)
        elif missing == "inactive workspace":
            _state, binding = case.access.workspace().status()
            case.access.workspace().revoke(expected_binding=binding, expected_owner=owner)
            assert case.access.workspace().status()[0] != "active"
    paths = Paths(case.root, package=case.package(case.target))
    before, consent = _files(case.root), Consent()
    with pytest.raises(CommandFailure, match="pairing and linked workspace"):
        _start(case, paths, consent)
    assert consent.calls == [] and _files(case.root) == before


@pytest.mark.parametrize("retained", ["legacy_recovery_required", "allowed", "expired", "revoked", "launched"])
def test_a_computer_todays_guide_is_part_way_through_is_not_started(tmp_path, monkeypatch, retained):
    from claudlobby.plane.owner_setup import OwnerSetup, RetainedSetupState

    case, paths = _computer(tmp_path, monkeypatch)
    state = (RetainedSetupState("allowed", None, "00000000-0000-4000-8000-000000000009", "a" * 64)
             if retained == "launched" else RetainedSetupState(retained))
    monkeypatch.setattr(OwnerSetup, "retained_state", lambda self: state)
    before, consent = _files(case.root), Consent()
    with pytest.raises(CommandFailure, match="guided first-team setup is retained"):
        _start(case, paths, consent)
    assert consent.calls == [] and _files(case.root) == before


def test_planned_settings_for_another_workspace_or_file_are_refused(tmp_path, monkeypatch):
    case, paths = _computer(tmp_path, monkeypatch, owner="off")
    before, settings = _files(case.root), _settings(case)
    consent = Consent()
    with pytest.raises(CommandFailure, match="different workspace"):
        _start(case, paths, consent, owner_plan=_owner_plan(case, workspace_origin="https://other.example.test"))
    plan = _owner_plan(case)
    elsewhere = {**plan, "binding": {**plan["binding"], "override": str(case.settings.parent / "other.yaml")}}
    with pytest.raises(CommandFailure, match="not this computer's settings file"):
        _start(case, paths, consent, owner_plan=elsewhere)
    assert consent.calls == []
    _untouched(case, before, settings)


@pytest.mark.parametrize("where", ["outside the catalog", "a symlink"])
def test_the_native_directory_is_checked_before_the_card(tmp_path, monkeypatch, where):
    case, paths = _computer(tmp_path, monkeypatch)
    directory = case.directory
    if where == "a symlink":
        real = tmp_path / "real-units"
        real.mkdir()
        case.directory.rmdir()
        case.directory.symlink_to(real)
    else:
        directory = tmp_path / "elsewhere"
        directory.mkdir()
    before, settings, consent = _files(case.root), _settings(case), Consent()
    with pytest.raises(CommandFailure, match="native directory"):
        _start(case, paths, consent, directory=directory)
    assert consent.calls == [] and _files(case.root) == before and _settings(case) == settings
    assert not (case.root / "state/update.json").exists()


def test_an_absent_native_directory_is_created_only_after_approval(tmp_path, monkeypatch):
    """A fresh account often has no user unit directory yet; the card says the start creates it."""
    case, paths = _computer(tmp_path, monkeypatch)
    case.directory.rmdir()
    declined = Consent(answer=False)
    with pytest.raises(CommandFailure, match="declined"):
        _start(case, paths, declined)
    ((_action, scope),) = declined.calls
    assert scope["native_directory_created"] is True and not case.directory.exists()
    assert not (case.root / "state/update.json").exists()
    consent = Consent()
    state, _ids = _start(case, paths, consent)
    assert state == "starting" and case.directory.is_dir() and not case.directory.is_symlink()
    case.run_job()
    assert start_state(case.root, case.installation) == "started"


def test_an_existing_native_directory_is_not_created(tmp_path, monkeypatch):
    case, paths = _computer(tmp_path, monkeypatch)
    consent = Consent(answer=False)
    with pytest.raises(CommandFailure, match="declined"):
        _start(case, paths, consent)
    assert consent.calls[0][1]["native_directory_created"] is False


def test_a_start_refuses_while_another_update_holds_the_lock(tmp_path, monkeypatch):
    case, paths = _computer(tmp_path, monkeypatch)
    with UpdateStore(case.installation):
        with pytest.raises(CommandFailure, match="another update is running; nothing was changed") as refused:
            _start(case, paths, Consent())
    assert refused.value.data == {}
    assert not (case.root / "state/update.json").exists() and case.dispatches == []


def test_a_pairing_revoked_while_the_card_waits_is_refused_with_nothing_written(tmp_path, monkeypatch):
    case, paths = _computer(tmp_path, monkeypatch, owner="off")
    before, settings = _files(case.root), _settings(case)

    def revoke():
        case.access.revoke_owner(expected_revision=case.access.current_grant().revision)
        before[:] = _files(case.root)  # the revocation's own write
    with pytest.raises(CommandFailure, match="pairing and linked workspace"):
        _start(case, paths, Consent(during=revoke), owner_plan=_owner_plan(case))
    # Taking the update lock may create its lock file; nothing else is written.
    assert [row for row in _files(case.root) if row[0].name != "update.lock"] == before
    assert _settings(case) == settings
    assert not (case.root / "state/update.json").exists() and case.dispatches == []


def test_the_card_names_the_owner_the_workspace_and_the_website_user(tmp_path, monkeypatch):
    case, paths = _computer(tmp_path, monkeypatch)
    consent = Consent()
    _start(case, paths, consent)
    ((_action, scope),) = consent.calls
    named = {"principal": {"namespace": OWNER.namespace, "subject": OWNER.subject},
             "host_uid": case.access.current_grant().host_uid, "workspace_id": WORKSPACE,
             "app_user_id": WEBSITE_USER, "issuer": ISSUER, "operational_origin": ORIGIN}
    assert {key: scope[key] for key in named} == named
    assert scope["effects"] == [
        f"start Claudlobby on this computer for owner 1001 (tailscale:controlplane.tailscale.com), "
        f"workspace {WORKSPACE} and website user {WEBSITE_USER}; no team or messages"]


@pytest.mark.parametrize("change", ["owner", "workspace", "website user", "the same link again"])
def test_another_owner_or_link_while_the_card_waits_starts_nothing(tmp_path, monkeypatch, change):
    """A yes counts for the owner and the link on the card. After a change, the next start asks with the new names."""
    case, paths = _computer(tmp_path, monkeypatch, owner="off")
    before, settings = _files(case.root), _settings(case)
    other = "00000000-0000-4000-8000-000000000009"

    def changed():
        access = case.access
        owner, binding = access.current_grant(), access.workspace().status()[1]
        access.workspace().revoke(expected_binding=binding, expected_owner=owner)
        if change == "owner":
            access.revoke_owner(expected_revision=owner.revision)
            principal = PrincipalRef(OWNER.namespace, "1002")
            owner = access.confirm_pairing(access.begin_pairing(principal).token, expected_principal=principal)
        _link(access, owner, **({"workspace": other} if change == "workspace" else
                                {"user": other} if change == "website user" else {}))
        before[:] = _files(case.root)  # the change's own writes
    with pytest.raises(CommandFailure, match="owner or workspace link changed after approval; nothing was started"):
        _start(case, paths, Consent(during=changed), owner_plan=_owner_plan(case))
    assert [row for row in _files(case.root) if row[0].name != "update.lock"] == before
    assert _settings(case) == settings
    assert not (case.root / "state/update.json").exists() and case.dispatches == []

    asked = Consent()
    _start(case, paths, asked, owner_plan=_owner_plan(case))
    ((_action, scope),) = asked.calls
    assert (scope["principal"]["subject"], scope["workspace_id"], scope["app_user_id"]) == (
        "1002" if change == "owner" else OWNER.subject, other if change == "workspace" else WORKSPACE,
        other if change == "website user" else WEBSITE_USER)


@pytest.mark.parametrize("error", [OSError("disk"), KeyError("render"), TypeError("value"), "sqlite"])
def test_a_preparation_that_fails_after_its_record_reports_the_record(tmp_path, monkeypatch, error):
    """`prepare_target` writes the record before the render and prepare stages run."""
    import sqlite3

    case, paths = _computer(tmp_path, monkeypatch)
    raised = sqlite3.OperationalError("database is locked") if error == "sqlite" else error

    def refuse(*_args, **_kwargs):
        raise raised
    monkeypatch.setattr(updater, "prepare_application_operation", refuse)
    with pytest.raises(CommandFailure, match="retained state requires inspection") as refused:
        _start(case, paths, Consent())
    record = read_update(case.installation)
    assert record is not None and refused.value.data == {"request_id": record["request_id"]}
    assert "host update continue" in refused.value.error.hint and refused.value.__cause__ is raised
    assert case.dispatches == []


def test_settings_saved_then_refused_authorization_says_so_and_names_no_operation(tmp_path, monkeypatch):
    case, paths = _computer(tmp_path, monkeypatch, owner="off")
    plan = _owner_plan(case)
    stage = updater._application_stage

    def refuse(store, name, **kwargs):
        if name == "authorize":
            raise UpdateError("operator authorization refused")
        return stage(store, name, **kwargs)
    monkeypatch.setattr(updater, "_application_stage", refuse)
    with pytest.raises(CommandFailure, match="settings were saved and nothing was started") as refused:
        _start(case, paths, Consent(), owner_plan=plan)
    assert "build the settings plan again" in str(refused.value.error.message)
    assert refused.value.data in ({}, None) and not refused.value.error.hint
    assert case.settings.read_bytes() == plan["content"]
    assert not (case.root / "state/update.json").exists()
    assert start_state(case.root, case.installation) == "fresh"


def test_a_computer_with_a_team_is_not_started(current_runtime):
    root, installation, _, _host = current_runtime
    from claudlobby.standalone.resources import get_resources
    from dataclasses import replace

    paths = Paths(root, package=replace(get_resources(), installation=installation))
    consent = Consent()
    with pytest.raises(CommandFailure, match="only a fresh computer"):
        owner_start.start(paths, None, None, consent=consent, directory=root / "units")
    assert consent.calls == []


def test_todays_guide_still_refuses_a_computer_it_did_not_start(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from claudlobby.standalone import resources
    from claudlobby.commands import host_owner_setup

    case, paths = _computer(tmp_path, monkeypatch)
    _start(case, paths, Consent())
    case.run_job()
    monkeypatch.setattr(resources, "get_resources", lambda **_kwargs: paths.package)
    with pytest.raises(CommandFailure) as refused:
        host_owner_setup.run(SimpleNamespace(), paths, case.access, None)
    assert refused.value.error.code == "conflict"
    assert str(refused.value.error.message) == (
        "a first-team operation is retained; inspect its original receipt and continue locally")
    assert refused.value.data == {"request_id": read_update(case.installation)["request_id"]}


def _job_ended(case):
    """What the updater job's own wrapper records when its run ends, finished or not."""
    with UpdateStore(case.installation) as store:
        record = store.load()
        record["job_dispatch"] = {**record["job_dispatch"], "state": "finished"}
        store.save(record)


def test_a_start_interrupted_after_its_database_is_continued_by_its_request(tmp_path, monkeypatch):
    from claudlobby import update_operation

    case, paths = _computer(tmp_path, monkeypatch)
    _state, ids = _start(case, paths, Consent())
    identities = update_operation._initialize_identities
    calls = []

    def interrupted(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("synthetic interruption after the database is published")
        return identities(*args, **kwargs)

    monkeypatch.setattr(update_operation, "_initialize_identities", interrupted)
    with pytest.raises(OSError, match="synthetic interruption"):
        case.run_job()
    _job_ended(case)
    database = case.root / "state/plane/plane.db"
    published = database.stat().st_ino
    assert start_state(case.root, case.installation) == "starting"
    again = Consent()
    state, failure = _start(case, paths, again)
    assert (state, failure["request_id"]) == ("failed", ids["request_id"])
    assert again.calls == [] and len(case.dispatches) == 1
    # Phase 2's `host update continue --expected-request <id>`, with no card.
    updater.apply_or_continue(case.installation, expected_request_id=ids["request_id"])
    case.run_job()
    assert start_state(case.root, case.installation) == "started"
    assert database.stat().st_ino == published and len(calls) == 2
    assert read_update(case.installation)["request_id"] == ids["request_id"]


def test_a_start_done_with_health_errors_is_cleared_by_its_request(tmp_path, monkeypatch):
    case, paths = _computer(tmp_path, monkeypatch)
    _state, ids = _start(case, paths, Consent())
    case.run_job()
    with UpdateStore(case.installation) as store:
        record = store.load()
        record["health_errors"] = {"claudlobby-plane-daemon.service": "unit failed to start"}
        store.save(record)
    assert _start(case, paths, Consent())[0] == "failed"
    updater.apply_or_continue(case.installation, expected_request_id=ids["request_id"])
    case.run_job()
    assert start_state(case.root, case.installation) == "started"
    assert _start(case, paths, Consent()) == ("started", None)
