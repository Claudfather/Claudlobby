"""The first team added to a computer started with no team, through the updater's own stages.

The computer is tests/no_team_start.py's. ``start_addition`` writes the addition's record before
its team file, checks the unfinalized render against the plan's inputs, then finalizes and
dispatches. A team start that stops part way never blocks a later update: every update entry
clears an unfinalized addition, and a finalized one is dispatched by its request id.
"""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path

import pytest

from claudlobby import git_update as updater
from claudlobby.activation_identity import ActivationRefusal
from claudlobby.active_config import read_current_config
from claudlobby.git_update import AdditionLapsed, NotContinuable, UpdateError, UpdateStore, read_update
from tests.no_team_start import Case, nobody_reads

GOAL = "Build a small page that lists my reading"


def _computer(tmp_path, monkeypatch, *, owner=None):
    """A started computer whose home holds the starter team's project folder."""
    home = tmp_path / "home"
    (home / "project").mkdir(parents=True)
    (home / "account").mkdir()
    monkeypatch.setenv("HOME", str(home))
    # The new team's registry scan runs at publication, as a first install's does.
    monkeypatch.delenv("PLANE_EMIT_DISABLED", raising=False)
    case = Case(tmp_path, monkeypatch, owner=owner)
    case.start()
    return case


def _team(case, goal=GOAL):
    """The starter team's file, as a team start writes it: {path: bytes}."""
    from claudlobby.commands.setup import _template_content
    home = Path(os.environ["HOME"])
    content = _template_content("local-project", "web-app", None, goal, project_directory=str(home / "project"),
                                account_directory=str(home / "account"), package=case.package(case.target))
    return {str(case.root / "local/web-app/fleet.yaml"): content}


def _settings(case):
    """The plan's digest of the host settings file, None while it is absent."""
    return updater._digest(case.settings.read_bytes()) if case.settings.exists() else None


def _start(case, files=None, **kwargs):
    kwargs.setdefault("previous_config", read_current_config(case.root, installation=case.installation)["fingerprint"])
    kwargs.setdefault("settings", _settings(case))
    kwargs.setdefault("package", case.package(updater._head(case.installation)))
    return updater.start_addition(case.installation, files=files or _team(case), **kwargs)


def _interrupt(*_args, **_kwargs):
    raise KeyboardInterrupt  # what SIGHUP becomes in the team run


def _stopped(case, monkeypatch, step=None, instead=None, **kwargs):
    """A team start that dies right after `step` runs (or `instead` of it), as a closed tab ends it:
    nothing it would have undone is undone. Returns the record it left."""
    with monkeypatch.context() as patch:
        patch.setattr(updater, "_clear_quietly", lambda store: None)
        if step is not None:
            run = instead or getattr(updater, step)

            def dying(*args, **step_kwargs):
                run(*args, **step_kwargs)
                _interrupt()
            patch.setattr(updater, step, dying)
        with pytest.raises(KeyboardInterrupt):
            _start(case, **kwargs)
    return read_update(case.installation)


def _local(case):
    local = case.root / "local"
    return sorted(str(path.relative_to(local)) for path in local.rglob("*")) if local.exists() else []


def _last_update_stands(case):
    """After a refusal, the finished update from before the start is the one on record again."""
    record = read_update(case.installation)
    return record["phase"] == "done" and "addition_scope" not in record and not list(
        (case.root / "state").glob("update-before-*"))


def _nothing_pending(case):
    return updater.apply_or_continue(case.installation)["dispatch"] == "nothing_pending" and _last_update_stands(case)


def _updates_again(case):
    """"Update this computer" still renders and reaches DONE, leaving the computer with no team."""
    done = case.update(case.add_target())
    assert done["phase"] == "done" and done["health_errors"] == {}
    assert read_current_config(case.root, installation=case.installation)["fleets"] == {}
    assert _local(case) == []


def _boots_again(case):
    """A later team start runs to DONE, and the team is committed."""
    _start(case)
    done = case.run_job()
    assert done["phase"] == "done" and done["health_errors"] == {}
    assert set(read_current_config(case.root, installation=case.installation)["fleets"]) == {"web-app"}


def test_a_team_is_added_to_a_started_computer(tmp_path, monkeypatch):
    """From a process holding the reader lease: the record before the team file, then every stage to DONE."""
    from claudlobby.installation import _runtime_lock
    case = _computer(tmp_path, monkeypatch, owner="on")
    before = read_current_config(case.root, installation=case.installation)
    lease = _runtime_lock(case.installation)  # the team run's reader lease
    files = _team(case)
    seen = []

    def recorded(record):
        # The request id exists before the team file does.
        seen.append((record["request_id"], record["phase"], record.get("finalized"),
                     os.path.lexists(next(iter(files)))))
    dispatched = _start(case, files, recorded=recorded)
    record = dispatched["update"]
    assert dispatched["job"] == {"dispatch": "started"} and case.dispatches[1:] == [record["request_id"]]
    assert seen == [(record["request_id"], "prepare", False, False)]
    path, content = next(iter(files.items()))
    assert record["addition_scope"] == {"manifests": {path: hashlib.sha256(content).hexdigest()}}
    assert record["phase"] == "quiesce" and record["previous_config"] == before["fingerprint"]
    assert Path(path).read_bytes() == content and not record.get("initialize")
    assert json.loads(updater.browser_status(record))["update"]["addition_scope"] == {}
    result = case.run_job(at={3: lambda: os.close(lease)})
    assert result["phase"] == "done" and result["health_errors"] == {}
    after = read_current_config(case.root, installation=case.installation)
    assert set(after["fleets"]) == {"web-app"} and after["fleets"]["web-app"]["manifest"] == path
    # The new team's identities exist; the computer's own were never identities.
    assert before["identities"] is None and after["identities"]
    # Every unit the start installed came back (the lasting service among them), and the new
    # team's bots and schedules were added beside them.
    assert all(item["restore"] == "done" for item in result["consumers"].values())
    assert "claudlobby-plane-owner.service" in result["consumers"]
    bots = {f"com.claudlobby.web-app.{bot}.service" for bot in ("lead", "engineer", "reviewer")}
    assert bots <= set(result["consumers"]) and all(case.native.states[key].endswith(" active") for key in bots)
    assert len(after["units"]) > len(before["units"])
    # The same team under another folder is refused, and nothing of it stays.
    with pytest.raises((UpdateError, ValueError), match="requested fleet|must be unique"):
        _start(case, {str(case.root / "local/other/fleet.yaml"): content})
    assert not (case.root / "local/other").exists()


def test_the_record_and_its_scope_are_checked(tmp_path, monkeypatch):
    case = _computer(tmp_path, monkeypatch)
    path = str(case.root / "local/web-app/fleet.yaml")
    assert updater._addition_scope({"manifests": {path: "a" * 64}}) == {"manifests": {path: "a" * 64}}
    for scope in ({}, {"manifests": {}}, {"manifests": [path]}, {"manifests": {path: "x"}},
                  {"manifests": {"local/web-app/fleet.yaml": "a" * 64}},
                  {"manifests": {path.replace("fleet.yaml", "team.yaml"): "a" * 64}},
                  {"manifests": {path: "a" * 64}, "extra": 1}):
        with pytest.raises(UpdateError):
            updater._addition_scope(scope)
    with UpdateStore(case.installation) as store:
        with pytest.raises(UpdateError, match="distinct scopes"):
            store.prepare_target(case.target, request_id="00000000-0000-4000-8000-0000000000aa",
                                 addition_scope={"manifests": {path: "a" * 64}},
                                 initialization_scope={"directory": str(case.directory), "manifests": []})
        store.prepare_target(case.target, request_id="00000000-0000-4000-8000-0000000000aa",
                             addition_scope={"manifests": {path: "a" * 64}})
        record = store.load()
        with pytest.raises(UpdateError, match="frozen initialization intent"):
            store.save({**record, "addition_scope": {"manifests": {path: "b" * 64}}})
    raw = json.loads((case.root / "state/update.json").read_bytes())
    (case.root / "state/update.json").write_text(json.dumps({**raw, "addition_scope": {"anything": True}}))
    with pytest.raises(UpdateError, match="invalid"):
        read_update(case.installation)


def test_a_start_whose_plan_lapsed_starts_nothing(tmp_path, monkeypatch, capsys):
    case = _computer(tmp_path, monkeypatch)
    finished = read_update(case.installation)
    # The committed configuration is checked first, under the lock: nothing is written.
    with pytest.raises(AdditionLapsed, match="configuration changed"):
        _start(case, previous_config="0" * 64)
    assert read_update(case.installation) == finished and _local(case) == []
    # The host settings file the render reads itself must be the one the plan read, and the addition
    # is cleared. The start's finished record, which its own had replaced, stands again.
    with pytest.raises(AdditionLapsed, match="setting"):
        _start(case, settings="0" * 64)
    assert _last_update_stands(case) and _local(case) == []
    assert not (case.root / "state/update-work/render").exists() and len(case.dispatches) == 1
    _updates_again(case)
    # A team file whose bytes are not the approved ones (torn, or changed under the start) renders
    # differently from the plan; it is never deleted, but kept beside itself.
    seen = []
    with monkeypatch.context() as patch:
        write = updater._write_team_file
        patch.setattr(updater, "_write_team_file", lambda path, content, rid: write(path, content[:-1], rid))
        with pytest.raises(AdditionLapsed, match="differs from its plan"):
            _start(case, recorded=lambda record: seen.append(record["request_id"]))
    aside = updater.set_aside_path(case.root / "local/web-app/fleet.yaml", seen[0])
    assert _local(case) == ["web-app", str(aside.relative_to(case.root / "local"))]
    assert _last_update_stands(case)
    assert f"a changed team file was kept at {aside}" in capsys.readouterr().err


def _torn_temporary(path, content, request_id):
    """The write died before its rename: a torn hidden file, and no team file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    updater._addition_temporary(path, request_id).write_bytes(content[:10])


def _torn_checkout(store, **kwargs):
    """The render ran, then its checkout lost a tracked file, as a hard stop mid-checkout leaves one."""
    _real_render(store, **kwargs)
    (Path(store.load()["candidate_source"]) / "templates/candidate.txt").unlink()


_real_render = updater.prepare_candidate_render
_real_git = updater._git


def _adding_dies(installation, *args, **kwargs):
    """A hard stop during `git worktree add`: Git leaves the checkout locked "initializing", which a
    single `--force` does not remove."""
    result = _real_git(installation, *args, **kwargs)
    if args[:2] == ("worktree", "add"):
        _real_git(installation, "worktree", "lock", "--reason", "initializing", args[3])
        _interrupt()
    return result


@pytest.mark.parametrize("step", ["recorded", "temporary", "file", "render", "torn checkout", "locked checkout"])
def test_a_start_stopped_before_its_consent_is_frozen_is_cleared_by_the_next_entry(tmp_path, monkeypatch, step):
    """A start stopped at any point before it finalizes leaves an unfinalized addition, which nothing
    consented to: a plain `continue` clears it and finds nothing to do, and updates and starts go on."""
    case = _computer(tmp_path, monkeypatch)
    if step == "recorded":
        record = _stopped(case, monkeypatch, recorded=_interrupt)
    elif step == "temporary":
        record = _stopped(case, monkeypatch, "_write_team_file", instead=_torn_temporary)
    elif step == "torn checkout":
        record = _stopped(case, monkeypatch, "prepare_candidate_render", instead=_torn_checkout)
    elif step == "locked checkout":
        with monkeypatch.context() as patch:
            patch.setattr(updater, "_git", _adding_dies)
            record = _stopped(case, monkeypatch)
        assert (Path(record["candidate_source"]) / ".git").exists()
    else:
        record = _stopped(case, monkeypatch, {"file": "_write_team_file", "render": "prepare_candidate_render"}[step])
    assert updater.unfinalized_addition(record) and len(case.dispatches) == 1
    assert bool(record.get("candidate_render")) == (step in ("render", "torn checkout"))
    assert _nothing_pending(case)
    assert _local(case) == [] and len(case.dispatches) == 1
    assert not (case.root / f"state/update-work/candidate-{record['request_id']}").exists()
    _updates_again(case)
    _boots_again(case)


def test_a_caller_the_operator_gate_refuses_clears_nothing(tmp_path, monkeypatch):
    case = _computer(tmp_path, monkeypatch)
    record = _stopped(case, monkeypatch, "_write_team_file")
    before = _local(case)
    with monkeypatch.context() as patch:
        def refused(*_args, **_kwargs):
            raise UpdateError("operator context refused")
        patch.setattr(updater, "_authorize_operator", refused)
        for entry in (lambda: updater.apply_or_continue(case.installation), lambda: _start(case)):
            with pytest.raises(UpdateError, match="operator context refused"):
                entry()
    assert read_update(case.installation) == record and _local(case) == before
    assert updater.apply_or_continue(case.installation)["dispatch"] == "nothing_pending" and _local(case) == []


def test_a_team_file_that_appears_under_a_start_is_never_overwritten(tmp_path, monkeypatch):
    case = _computer(tmp_path, monkeypatch)
    path = case.root / "local/web-app/fleet.yaml"
    seen = []

    def appears(record):
        seen.append(record["request_id"])
        path.parent.mkdir(parents=True)
        path.write_bytes(b"fleet: {name: mine}\n")
    with pytest.raises(UpdateError, match="appeared"):
        _start(case, recorded=appears)
    aside = updater.set_aside_path(path, seen[0])
    assert not path.exists() and aside.read_bytes() == b"fleet: {name: mine}\n"
    assert _last_update_stands(case)


@pytest.mark.parametrize("read", [True, False], ids=["told", "nobody reads"])
def test_a_team_file_changed_by_hand_after_a_stop_is_kept_beside_and_never_deleted(tmp_path, monkeypatch, capsys, read):
    case = _computer(tmp_path, monkeypatch)
    request_id = _stopped(case, monkeypatch, "_write_team_file")["request_id"]
    path = case.root / "local/web-app/fleet.yaml"
    edited = path.read_bytes() + b"# my own line\n"
    path.write_bytes(edited)
    with nullcontext() if read else nobody_reads():
        done = case.update(case.add_target())
    assert done["phase"] == "done" and done["health_errors"] == {}
    aside = updater.set_aside_path(path, request_id)
    assert not path.exists() and aside.read_bytes() == edited
    assert (f"a changed team file was kept at {aside}" in capsys.readouterr().err) is read
    assert read_current_config(case.root, installation=case.installation)["fleets"] == {}


@pytest.mark.parametrize("route", ["request id", "plain continue"])
def test_a_finalized_start_is_dispatched_by_its_request_id_or_a_plain_continue(tmp_path, monkeypatch, route):
    """A start that stopped after it finalized and before dispatch: only an approved start finalizes,
    after its render matched its plan, so nothing clears it and it is dispatched as it stands."""
    case = _computer(tmp_path, monkeypatch)
    record = _stopped(case, monkeypatch, "_dispatch_locked", instead=lambda store, record: None)
    assert record["phase"] == "quiesce" and record.get("job_dispatch") is None
    assert not updater.unfinalized_addition(record) and len(case.dispatches) == 1
    # As for a prepared first team: `continue --expected-request` refuses it, and so does any later entry
    # that names another request or target. Nothing is cleared.
    with pytest.raises(NotContinuable):
        updater._require_continuable(record, record["request_id"])
    with pytest.raises(UpdateError, match="no longer current"):
        updater.apply_or_continue(case.installation, expected_request_id="00000000-0000-4000-8000-0000000000bb")
    with pytest.raises(UpdateError, match="existing frozen target"):
        updater.apply_or_continue(case.installation, target=case.add_target())
    assert read_update(case.installation) == record
    # The team start dispatches it by its request id; a plain `continue` at the terminal dispatches it too.
    resumed = updater.apply_or_continue(case.installation, **(
        {"expected_request_id": record["request_id"]} if route == "request id" else {}))
    assert resumed["job"] == {"dispatch": "started"} and case.dispatches[-1] == record["request_id"]
    assert case.run_job()["phase"] == "done"
    assert set(read_current_config(case.root, installation=case.installation)["fleets"]) == {"web-app"}


def test_a_dispatched_start_is_continued_by_its_request_id_and_never_cleared(tmp_path, monkeypatch):
    """The start stopped after dispatch: nothing clears it, and the updater's job carries it to DONE."""
    case = _computer(tmp_path, monkeypatch)
    record = _start(case)["update"]
    with UpdateStore(case.installation) as store:
        assert updater.clear_unfinalized_addition(store)["request_id"] == record["request_id"]
    assert read_update(case.installation)["request_id"] == record["request_id"]
    updater.apply_or_continue(case.installation, expected_request_id=record["request_id"])
    assert case.run_job()["phase"] == "done"
    assert set(read_current_config(case.root, installation=case.installation)["fleets"]) == {"web-app"}


def test_an_addition_refuses_a_pending_update_or_an_existing_team_file(tmp_path, monkeypatch):
    case = _computer(tmp_path, monkeypatch)
    path = case.root / "local/web-app/fleet.yaml"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"fleet: {}\n")
    with pytest.raises(UpdateError, match="already exists"):
        _start(case)
    assert path.read_bytes() == b"fleet: {}\n" and read_update(case.installation)["phase"] == "done"


@pytest.mark.parametrize("at", ["finalized", "dispatched", "stopped"])
def test_a_scan_switched_off_after_the_approval_never_strands_the_first_team(tmp_path, monkeypatch, at):
    """PLANE_EMIT_ENABLED=0 refuses the start before its approval, and is the next update's after it (#3401)."""
    case = _computer(tmp_path, monkeypatch)
    finished = read_update(case.installation)["request_id"]
    level = case.root / ".env"
    level.write_text("export PLANE_EMIT_ENABLED=0\n")
    with pytest.raises(ActivationRefusal, match="remove that line, then run host update continue"):
        _start(case)
    assert read_update(case.installation)["request_id"] == finished and not (case.root / "local/web-app").exists()
    level.unlink()
    finalize = UpdateStore.finalize_prepare

    def switched_off(*args, **kwargs):
        finalize(*args, **kwargs)
        level.write_text("export PLANE_EMIT_ENABLED=0\n")
        raise InterruptedError("cut")
    if at == "finalized":
        with monkeypatch.context() as patch:
            patch.setattr(UpdateStore, "finalize_prepare", switched_off)
            with pytest.raises(InterruptedError, match="cut"):
                _start(case)
        assert read_update(case.installation)["phase"] == "prepare"
        assert updater.apply_or_continue(case.installation)["job"] == {"dispatch": "started"}
    else:
        _start(case)
    if at == "dispatched":
        level.write_text("export PLANE_EMIT_ENABLED=0\n")
    elif at == "stopped":
        monkeypatch.setattr(updater, "_application_stage", lambda store, stage, **kwargs: (
            level.write_text("export PLANE_EMIT_ENABLED=0\n") if stage == "publish" else None,
            case.stage(store, stage, **kwargs))[1])
    done = case.run_job()
    assert (done["phase"], done["health_errors"]) == ("done", {}) and level.exists()
    assert read_current_config(case.root, installation=case.installation)["identities"]["fleets"]["web-app"]


def test_an_addition_of_the_older_version_that_stopped_is_cleared_whatever_its_env_file_says(tmp_path, monkeypatch):
    """Its render lists the `.env` files; clearing it asks nothing of them, and the next start goes through."""
    from tests.test_update_operation import _as_the_older_version
    case = _computer(tmp_path, monkeypatch)
    level = case.root / ".env"
    level.write_text("export PLANE_PRUNE_ENABLED=1\n")
    with monkeypatch.context() as patch:
        _as_the_older_version(patch, level)
        record = _stopped(case, monkeypatch, "prepare_candidate_render")
    assert updater.unfinalized_addition(record) and record["candidate_render"]
    level.write_text("export PLANE_PRUNE_ENABLED=0\n")
    _updates_again(case)
    _boots_again(case)
