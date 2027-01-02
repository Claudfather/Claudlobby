"""Mechanical update recovery against real disposable Git repositories."""

from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from claudlobby import git_update
from claudlobby.standalone.installation import install_launcher, install_updater
from claudlobby.git_update import UpdateError, UpdateStore, read_update
from tests.conftest import constructed_env
from tests.test_package_resources import _run, _source_installation


LOCK = b"example==1.0 --hash=sha256:" + b"a" * 64 + b"\n"
SHA = "b" * 64


@pytest.fixture
def update(tmp_path):
    installation = _source_installation(tmp_path)
    (installation.source / "requirements-runtime.lock").write_bytes(LOCK)
    def commit(message):
        _run(["git", "-C", installation.source, "add", "."], tmp_path)
        _run(["git", "-C", installation.source, "-c", "user.name=Example", "-c",
              "user.email=example@example.invalid", "commit", "--quiet", "-m", message], tmp_path)
        return installation.preflight()
    before = commit("Current dependencies")
    (installation.source / "templates/candidate.txt").write_text("target bytes\n")
    target = commit("Target source")
    _run(["git", "-C", installation.source, "checkout", "--quiet", before], tmp_path)
    return installation, before, target, commit


def prepare(store, target, *, consumers=None, initialization=None, addition=None):
    from claudlobby.git_update import _digest
    request = "00000000-0000-4000-8000-000000000001"
    if initialization is not None or addition is not None:
        store.prepare_target(target, request_id=request, initialization_scope=initialization,
                             addition_scope=addition)
    scope = {"example.service": SHA}
    if consumers is not None:
        consumers = deepcopy(consumers)
        for key, item in consumers.items():
            item["intent"]["target"] = key
        scope = {key: _digest(json.dumps(item["intent"], sort_keys=True, separators=(",", ":")).encode())
                 for key, item in consumers.items()}
    record = store.prepare(target, config_fingerprint=SHA, scope=scope, request_id=request)
    if consumers is not None:
        record["consumers"] = consumers
        store.save(record)
    return record


def _parses(monkeypatch):
    """The whole records parsed from here on: not the small rest that a save keeps."""
    from claudlobby import git_update as updater
    seen, loads = [], json.loads

    def spy(raw, **options):
        if isinstance(raw, bytes):
            seen.append(raw)
        return loads(raw, **options)
    monkeypatch.setattr(updater, "json", SimpleNamespace(**{**vars(json), "loads": spy}))
    return seen


def test_a_save_does_not_parse_what_the_same_lock_wrote_last(update, monkeypatch):
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        parsed = _parses(monkeypatch)
        for phase in ("quiesce", "git"):
            record.update(phase=phase, maintenance=phase == "git")
            store.save(record)
        assert parsed == []
        assert store.load() == record and len(parsed) == 1  # a read is a read
    # Another holder of the lock, or this one again, knows nothing of the file.
    for again in (UpdateStore(installation), store):
        with again:
            again.save(record)
    assert len(parsed) == 3 and read_update(installation) == record


_ENTERED = {"request_id": "x", "attempt": 2, "entry_seq": 2, "phase": "prepare"}


@pytest.mark.parametrize("known", [True, False], ids=["own-bytes", "fresh"])
@pytest.mark.parametrize("saved,change,why", [
    *(({}, {key: value}, "frozen") for key, value in (
        ("before", "f" * 40), ("target", "f" * 40), ("request_id", "00000000-0000-4000-8000-000000000009"),
        ("config_fingerprint", "f" * 64), ("scope", {"other.service": SHA}), ("finalized", False),
        ("dependencies", {"path": "requirements-runtime.lock", "before": "f" * 64, "target": SHA}))),
    # Given later, or taken away again.
    *((saved, change, "frozen") for key in ("mission_edit", "settled_before", "conversion_scope", "initialization_scope",
                                            "addition_scope")
      for saved, change in (({}, {key: {"kind": "projects"}}), ({key: {"kind": "projects"}}, {key: None}))),
    ({"initialize": False}, {"initialize": True}, "frozen"),
    ({"finalized": False}, {"finalized": True, "phase": "quiesce"}, "only finalize during preparation"),
    ({"phase": "done", "health_errors": {"x": "y"}}, {"phase": "prepare"}, "must be reconciled"),
    ({"runner_progress": _ENTERED}, {"runner_progress": {**_ENTERED, "attempt": 1}}, "runner entry changed"),
    ({"runner_progress": _ENTERED}, {"runner_progress": {**_ENTERED, "phase": "git"}}, "runner phase changed"),
])
def test_every_save_refuses_what_must_not_change(update, monkeypatch, saved, change, why, known):
    """With the bytes of its own last save it refuses in the same words as after a read of the whole file."""
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    monkeypatch.setattr(updater, "_validate", lambda _, record: record)  # only what `save` compares is asked here
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        (store.state / "update.json").unlink()
        record.update(saved)
        store.save(record)
        kept = (store.state / "update.json").read_bytes()
        assert store._written[0] == kept
        if not known:
            store._written = None
        with pytest.raises(UpdateError, match=why):
            store.save({**deepcopy(record), **deepcopy(change)})
        assert (store.state / "update.json").read_bytes() == kept


def test_a_record_changed_while_it_is_written_does_not_change_what_is_known(update, monkeypatch):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record, write = prepare(store, target), updater._write

        def changing(*args, **options):
            write(*args, **options)
            record["config_fingerprint"] = "f" * 64
        with monkeypatch.context() as patch:
            patch.setattr(updater, "_write", changing)
            store.save(record)
        with pytest.raises(UpdateError, match="frozen update consent changed"):
            store.save(record)


def test_a_save_sees_what_somebody_else_wrote_since_its_last_one(update, monkeypatch):
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        path, own = store.state / "update.json", (store.state / "update.json").read_bytes()
        parsed = _parses(monkeypatch)
        # A frozen field changed on disk, in as many bytes and at the same time as before.
        info = path.stat()
        theirs = own.replace(record["config_fingerprint"].encode(), b"e" * 64)
        assert len(theirs) == len(own) and theirs != own
        path.write_bytes(theirs)
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        with pytest.raises(UpdateError, match="frozen update consent changed"):
            store.save(record)
        for raw in (theirs[:-1], own.replace(b'"schema":1', b'"schema":2'), own[:-1] + b',"phase":"prepare"}'):
            path.write_bytes(raw)
            with pytest.raises(UpdateError, match="current update record"):
                store.save(record)
            assert path.read_bytes() == raw
        assert len(parsed) == 4
        path.unlink()
        path.symlink_to(store.state / "elsewhere.json")
        (store.state / "elsewhere.json").write_bytes(own)
        with pytest.raises(UpdateError):
            store.save(record)


def test_a_save_without_the_lock_refuses_whatever_it_wrote_before(update):
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
    kept = (store.state / "update.json").read_bytes()
    with pytest.raises(UpdateError, match="process lock is required"):
        store.save({**record, "phase": "quiesce"})
    assert store._written is None and (store.state / "update.json").read_bytes() == kept


@pytest.mark.parametrize("replaced", [False, True], ids=["before-the-rename", "after-it"])
def test_a_cut_in_the_middle_of_a_save_leaves_the_next_one_to_read_the_file(update, monkeypatch, replaced):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        before = deepcopy(record)
        after = {**deepcopy(record), "phase": "quiesce"}
        write = updater._write

        def cut(*args, **options):
            if replaced:
                write(*args, **options)
            raise OSError("cut")
        with monkeypatch.context() as patch:
            patch.setattr(updater, "_write", cut)
            with pytest.raises(OSError, match="cut"):
                store.save(after)
        parsed = _parses(monkeypatch)
        assert store.load() == (after if replaced else before)
        store.save(after)  # what is on disk decides: its own older bytes need no parse, the newer ones do
        assert len(parsed) == (2 if replaced else 1) and store.load() == after


def test_a_record_that_a_read_would_refuse_is_never_taken_as_known(update):
    """A tuple passes the check in memory and comes back as a list."""
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        assert store._written is not None
        assert store._kept(b"{}", {**record, "schema": 2}) is None
        assert store._kept(b"{}", {**record, "quiet": {"\ud83d\ude00": 1, "\U0001f600": 2}}) is None  # one key twice
        listed = store._kept(b"{}", {**record, "settled": (1, 2)})[1]
        assert listed["settled"] == [1, 2] and not {"candidate_config", "consumers", "publication"} & set(listed)


def test_every_read_checks_the_whole_record_even_under_the_lock_that_wrote_it(update):
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        # Two names that JSON writes as one: only a read of the whole file can tell.
        store.save({**record, "consumers": {"\ud83d\ude00": {}, "\U0001f600": {}}})
        assert store._written[0] == (store.state / "update.json").read_bytes()
        for read in (store.load, lambda: read_update(installation)):
            with pytest.raises(UpdateError, match="current update record cannot be read"):
                read()
    with UpdateStore(installation) as later, pytest.raises(UpdateError, match="current update record cannot be read"):
        later.save(record)


def quiet(store):
    record = store.load()
    record["phase"] = "quiesce"
    record["quiet"] = {key: {"identity": identity, "evidence_sha256": "c" * 64}
                       for key, identity in record["scope"].items()}
    store.save(record)
    store.begin_cutover()


def test_application_stage_recovery_clears_only_the_matching_successful_error(update, monkeypatch):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        original = prepare(store, target)
        outcomes = iter([
            subprocess.CompletedProcess([], 6, "", "render refused"),
            subprocess.TimeoutExpired("render", 900),
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 0, "", ""),
        ])
        def stage(*_args, **_kwargs):
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        monkeypatch.setattr(updater, "_run_stage", stage)
        interpreter = Path(sys.executable).resolve()
        with pytest.raises(UpdateError, match="render refused"):
            updater._application_stage(store, "render", python=interpreter)
        error = {"stage": "render", "detail": "render refused"}
        assert store.load()["stage_error"] == error
        with pytest.raises(UpdateError, match="render interrupted"):
            updater._application_stage(store, "render", python=interpreter)
        # The stage's newest failure is the one that stands, an interruption included (#2702).
        error = {"stage": "render", "detail": "interrupted: no result within 900 s; the stage process was stopped"}
        assert store.load()["stage_error"] == error
        assert updater._application_stage(store, "prepare", python=interpreter)["stage_error"] == error
        recovered = updater._application_stage(store, "render", python=interpreter)
        assert "stage_error" not in recovered and store.load() == original


@pytest.mark.parametrize("interruption, detail", [
    (subprocess.TimeoutExpired("restore", 900, stderr=b"restoring example.service\n"),
     "restoring example.service\ninterrupted: no unit finished within 900 s; the stage process was stopped"),
    (OSError(12, "Cannot allocate memory"),
     "interrupted: the stage process could not run: [Errno 12] Cannot allocate memory"),
], ids=["timeout", "oserror"])
def test_an_interrupted_stage_keeps_why_until_the_same_stage_succeeds(update, monkeypatch, interruption, detail):
    """#2702: an interruption records its cause in the retained record, as a refusal does."""
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        original = prepare(store, target)
        outcomes = iter([interruption, subprocess.CompletedProcess([], 0, "", "")])
        def stage(*_args, **_kwargs):
            outcome = next(outcomes)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        monkeypatch.setattr(updater, "_run_stage", stage)
        interpreter = Path(sys.executable).resolve()
        with pytest.raises(UpdateError, match="^application stage restore interrupted; continue the same operation$"):
            updater._application_stage(store, "restore", python=interpreter)
        # What `host update status` prints is this record.
        assert read_update(installation)["stage_error"] == {"stage": "restore", "detail": detail}
        recovered = updater._application_stage(store, "restore", python=interpreter)
        assert "stage_error" not in recovered and store.load() == original


@pytest.mark.parametrize("exported", [None, "1"])
def test_application_stage_runs_under_its_callers_silencer_and_adds_none(update, monkeypatch, exported):
    # First-fleet setup refuses under PLANE_EMIT_DISABLED=1 (#2611). The stage must see
    # exactly what its caller exported: an operator's switch still reaches the refusal,
    # and a caller without one (the owner guide) gets a stage without one.
    from claudlobby import git_update as updater
    installation, _before, target, _ = update
    seen = {}
    def stage(_store, _stage, _command, **options):
        seen.update(options["env"])
        return subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(updater, "_run_stage", stage)
    if exported is None:
        monkeypatch.delenv("PLANE_EMIT_DISABLED", raising=False)
    else:
        monkeypatch.setenv("PLANE_EMIT_DISABLED", exported)
    with UpdateStore(installation) as store:
        prepare(store, target)
        updater._application_stage(store, "prepare", python=Path(sys.executable).resolve())
    assert seen["CLAUDLOBBY_ROOT"] == str(installation.data_root)
    assert seen.get("PLANE_EMIT_DISABLED") == exported


def test_invalid_authorization_response_keeps_original_stage_error(update, monkeypatch):
    from claudlobby import git_update as updater
    installation, before, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record["stage_error"] = {"stage": "authorize", "detail": "original authorization refusal"}
        store.save(record)
        outcomes = iter(["invalid-json", json.dumps({"directory": "/native", "revision": before})])
        monkeypatch.setattr(updater, "_run_stage", lambda *_args, **_kwargs:
                            subprocess.CompletedProcess([], 0, next(outcomes), ""))
        interpreter = Path(sys.executable).resolve()
        with pytest.raises(UpdateError, match="no bound installation context"):
            updater._application_stage(store, "authorize", python=interpreter)
        assert store.load() == record
        authorized = updater._application_stage(store, "authorize", python=interpreter)
        assert authorized == {"directory": "/native", "revision": before, "interpreter": str(interpreter)}
        assert "stage_error" not in store.load()


def test_update_freezes_target_and_resumes_after_git_effect_before_receipt(update, monkeypatch):
    installation, before, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        assert record["before"] == before and record["target"] == target
        assert record["dependencies"]["prepared"] is True
        assert record["maintenance"] is False
        quiet(store)
        save = store.save
        monkeypatch.setattr(store, "save", lambda _record: (_ for _ in ()).throw(OSError("interrupted save")))
        with pytest.raises(OSError, match="interrupted"):
            store.cutover_git()
        assert installation.preflight() == target
        monkeypatch.setattr(store, "save", save)
    with UpdateStore(installation) as resumed:
        assert prepare(resumed, target)["target"] == target
        resumed.cutover_git()
        assert resumed.load()["git_complete"] is True
        assert resumed.load()["maintenance"] is True


def test_update_rejects_dirty_wrong_and_non_fast_forward_source(update):
    installation, before, target, commit = update
    (installation.source / "untracked.txt").write_text("keep local work\n")
    with UpdateStore(installation) as store:
        with pytest.raises(UpdateError, match="dirty"):
            prepare(store, target)
    assert not (installation.data_root / "state/update.json").exists()
    (installation.source / "untracked.txt").unlink()
    (installation.source / "different.txt").write_text("divergent source\n")
    other = commit("Other branch")
    with UpdateStore(installation) as store:
        with pytest.raises(UpdateError, match="fast-forward"):
            prepare(store, target)
    assert installation.preflight() == other


def test_update_cutover_requires_exact_quiet_scope_and_unchanged_preview(update):
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record["phase"] = "quiesce"
        store.save(record)
        with pytest.raises(UpdateError, match="quiet"):
            store.begin_cutover()
        changed = deepcopy(record)
        changed["config_fingerprint"] = "d" * 64
        with pytest.raises(UpdateError, match="frozen"):
            store.save(changed)
        changed = deepcopy(record)
        changed["quiet"] = {"example.service": {"identity": "d" * 64, "evidence_sha256": "c" * 64}}
        store.save(changed)
        with pytest.raises(UpdateError, match="quiet"):
            store.begin_cutover()
        quiet(store)
        (installation.source / "templates/candidate.txt").write_text("foreign edit\n")
        with pytest.raises(UpdateError, match="dirty"):
            store.cutover_git()
        assert (installation.source / "templates/candidate.txt").read_text() == "foreign edit\n"


def test_changed_dependencies_are_not_claimed_prepared_or_installed(update):
    installation, before, _, commit = update
    (installation.source / "requirements-runtime.lock").write_bytes(LOCK.replace(b"1.0", b"2.0"))
    target = commit("Changed dependencies")
    _run(["git", "-C", installation.source, "checkout", "--quiet", before], installation.data_root)
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        assert record["dependencies"]["prepared"] is False
        with pytest.raises(UpdateError, match="dependencies"):
            quiet(store)
        assert installation.preflight() == before
        assert "example==" not in (installation.data_root / "state/update.json").read_text()


def test_update_lock_and_changed_frozen_files_refuse(update):
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        prepare(store, target)
        with pytest.raises(UpdateError, match="running"):
            with UpdateStore(installation):
                pass
        quiet(store)
        (store.work / "dependencies-target.lock").write_bytes(b"changed frozen input")
        with pytest.raises(UpdateError, match="dependency"):
            store.cutover_git()


def test_update_never_changes_git_without_lock_or_at_unexpected_head(update):
    installation, _, target, commit = update
    with pytest.raises(UpdateError, match="lock"):
        UpdateStore(installation).cutover_git()
    with UpdateStore(installation) as store:
        prepare(store, target)
        quiet(store)
        (installation.source / "unexpected.txt").write_text("foreign committed work\n")
        other = commit("Unexpected HEAD")
        with pytest.raises(UpdateError, match="actual Git HEAD"):
            store.cutover_git()
        assert installation.preflight() == other


def test_completed_update_does_not_become_a_historical_global_gate(update):
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record.update(phase="done", maintenance=False)
        store.save(record)
        next_record = store.prepare(target, config_fingerprint=SHA, scope={"example.service": SHA},
                                    request_id="00000000-0000-4000-8000-000000000002")
        assert next_record["phase"] == "prepare" and not next_record["quiet"]
        assert next_record["request_id"] != record["request_id"]


def test_standalone_update_status_needs_neither_source_nor_runtime(update):
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        prepare(store, target)
    interpreter = Path(sys.executable).resolve()
    install_launcher(installation, interpreter=interpreter)
    install_updater(installation, interpreter=interpreter)
    shutil.rmtree(installation.source)
    outcome = subprocess.run([str(installation.cli), "--json", "host", "update", "status"],
                             env=constructed_env(), cwd=installation.data_root,
                             capture_output=True, text=True, timeout=10)
    assert outcome.returncode == 0, outcome.stderr
    assert json.loads(outcome.stdout)["update"]["target"] == target
    assert read_update(installation)["phase"] == "prepare"
    default_status = subprocess.run([str(installation.cli), "host", "update"], env=constructed_env(),
                                    cwd=installation.data_root, capture_output=True, text=True, timeout=10)
    assert default_status.returncode == 0, default_status.stderr
    assert json.loads(default_status.stdout)["read_only"] is True
    assert json.loads(default_status.stdout)["update"]["target"] == target


#: The collections a compact status leaves out (#2783, #2915), named here apart from the code's own list.
BULKY = ("candidate_config", "consumers", "health_errors", "publication", "quiet", "render_warnings", "scope")
#: Small fields, the diagnostics among them.
STATUS_RECORD = {
    "schema": 1, "phase": "restore", "target": "a" * 40, "before": "b" * 40, "maintenance": False,
    "request_id": "00000000-0000-4000-8000-000000000001", "config_fingerprint": SHA, "finalized": True,
    "stage_error": {"stage": "restore", "detail": "interrupted: no unit finished within 1200 s"},
    "runtime_wait": {"gate": "cutover", "holders": ["example.service (python3 pid 7, running 400 s)"]},
    "job_dispatch": {"state": "entered", "attempt": 2},
}


def _with_units(record, units):
    """`record` with each bulky collection holding `units` units, as a large host's record does.

    Every unit has a health error, the most `health_errors` can hold (#2915), and one consumer carries
    its `restore_error`, so the count of them is pinned above 0.
    """
    names = [f"unit-{index:04d}.service" for index in range(units)]
    error = "restore refused: " + "e" * 300
    return {**record,
            "consumers": {name: {"intent": {"properties": "x" * 2000, "target": name}, "park": "done",
                                 "stop": "done" if index % 2 else "pending", "restore": "pending",
                                 "publication_complete": index % 2 == 1,
                                 **({"session_gone": True} if index == 0 else {}),
                                 **({"restore_error": error} if index == 1 else {}),
                                 **({"checkpoint_state": "waiting_for_native_idle"} if index < 2 else {})}
                          for index, name in enumerate(names)},
            "health_errors": {name: error for name in names},
            "scope": {name: SHA for name in names},
            "quiet": {name: {"identity": SHA, "evidence_sha256": "c" * 64} for name in names},
            "candidate_config": {"units": [{"bot": name, "source": "y" * 500} for name in names],
                                 "owned_outputs": [{"target": name} for name in names],
                                 "fleets": {"example": {"fleet": "z" * 1000}}, "revision": record["target"]},
            "publication": {"rows": [{"target": name, "status": "applied"} for name in names], "blobs": [],
                            "status": "applied"},
            "render_warnings": [{"category": "env-unset", "meaning": "m" * 80, "team": "example", "bots": [name],
                                 "key": None} for name in names]}


def _bytes(value):
    return len(json.dumps(value, sort_keys=True).encode())


def test_status_view_leads_with_phase_and_target_and_leaves_out_what_grows_with_the_units():
    """#2783: 1.57 MB put `phase` past character 1.29 million; the default now leads with it.

    #2915: a health error for each unit grows with the units too, so the default counts them.
    """
    from claudlobby.git_update import status_view
    small, large = _with_units(STATUS_RECORD, 3), _with_units(STATUS_RECORD, 1000)
    texts = [json.dumps(status_view(record, written_at="2026-11-07T18:54:55Z")) for record in (small, large)]
    for text, record, errors in zip(texts, (small, large), (dict.fromkeys(small["health_errors"]), 1000)):
        assert text.startswith('{"update": {"phase": "restore", "target": "' + "a" * 40 + '", ')
        view = json.loads(text)
        assert view["update"] == {**{key: value for key, value in record.items() if key not in BULKY},
                                  "health_errors": errors}
        assert view["record_written_at"] == "2026-11-07T18:54:55Z" and view["read_only"] is True
        assert view["full_record"] == "claudlobby host update status --full"
    # 1,000 units make 3 MB of record, a health error each 0.3 MB of it, and add only the digits of
    # their counts to the status.
    assert _bytes(large) > 3_000_000 and _bytes(large["health_errors"]) > 300_000
    assert len(texts[1].encode()) < 6000
    assert abs(len(texts[1]) - len(texts[0])) < 100
    omitted = json.loads(texts[1])["omitted"]
    assert omitted == {
        "candidate_config": {"bytes": _bytes(large["candidate_config"]), "fleets": 1, "owned_outputs": 1000,
                             "units": 1000},
        "consumers": {"bytes": _bytes(large["consumers"]), "units": 1000, "park": {"done": 1000},
                      "stop": {"done": 500, "pending": 500}, "restore": {"pending": 1000},
                      "checkpoint_state": {"waiting_for_native_idle": 2},
                      "publication_complete": 500, "session_gone": 1, "restore_error": 1},
        "health_errors": {"bytes": _bytes(large["health_errors"]), "units": 1000},
        "publication": {"bytes": _bytes(large["publication"]), "blobs": 0, "rows": 1000, "status": "applied"},
        "quiet": {"bytes": _bytes(large["quiet"]), "units": 1000},
        "render_warnings": {"bytes": _bytes(large["render_warnings"])},
        "scope": {"bytes": _bytes(large["scope"]), "units": 1000},
    }
    assert json.loads(json.dumps(status_view(large, action="recovery")))["full_record"] == (
        "claudlobby host update recovery --full")
    assert status_view(STATUS_RECORD) == {"update": {key: STATUS_RECORD[key] for key in (
        "phase", "target", *sorted(set(STATUS_RECORD) - {"phase", "target"}))},
        "stopped": {"message": "The update stopped during restore: interrupted: no unit finished within 1200 s",
                    "next": "claudlobby host update continue"},
        "record_written_at": None, "read_only": True}
    assert status_view(None) == {"read_only": True, "update": None}


def test_compact_health_preserves_exact_maps_or_names_at_its_byte_limit():
    from claudlobby.git_update import status_view
    def compact(errors):
        return status_view({**STATUS_RECORD, "health_errors": errors})["update"]["health_errors"]
    name = "example-é.service"
    detail = "x" * (1024 - _bytes({name: ""}))
    assert compact({name: detail}) == {name: detail}
    assert compact({name: detail + "x"}) == {name: None}
    name += "x" * (1024 - _bytes({name: None}))
    assert compact({name: detail}) == {name: None}
    assert compact({name + "x": detail}) == 1


def test_browser_status_counts_serialized_bytes_and_refuses_an_incomplete_error_list():
    from claudlobby.git_update import _BROWSER_STATUS_BYTES, browser_status
    record = {**STATUS_RECORD, "health_errors": {"unit-é": "detail"}}
    space = _BROWSER_STATUS_BYTES - len(browser_status(record).encode()) - 1
    name = "unit-é" + "x" * space
    record["health_errors"] = {name: "detail"}
    exact = browser_status(record).encode() + b"\n"
    assert len(exact) == _BROWSER_STATUS_BYTES and json.loads(exact)["update"]["health_errors"] == {name: None}
    record["health_errors"] = {name + "x": "detail"}
    with pytest.raises(UpdateError, match="exceeds its output limit"):
        browser_status(record)


def test_status_time_is_the_record_save_only_when_the_record_held_still(update, monkeypatch):
    """`record_written_at` is the record's save time, left out if the record changed during the read."""
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        prepare(store, target)
    for stamps, expected in (([(1, 2, 3_999_999_999)] * 2, "1970-01-01T00:00:03Z"),
                             ([(1, 2, 3_999_999_999), (4, 2, 3_999_999_999)], None)):
        observed = iter(stamps)
        monkeypatch.setattr(updater, "_record_stamp", lambda _path: next(observed))
        view = updater._status(installation, "status")
        assert view["record_written_at"] == expected and view["update"]["target"] == target


# The `.env` switches (#3401) in an update whose stages and render are stand-ins. Whole updates that compare them are in
# tests/test_update_operation.py, and the comparison itself is in tests/test_config_staging.py.


_UNOPENED = object()


def _answers(*rounds):
    """A comparison that finds these lines, one round after the other, or a file that cannot be opened."""
    from claudlobby import git_update as updater
    left = list(rounds)

    def compares(*_args, **_kwargs):
        lines = left.pop(0)  # a round too many is an answer that cannot be read, and ends the renders
        if lines is _UNOPENED:
            raise subprocess.CalledProcessError(updater._LEVEL_UNOPENED_EXIT, "switches", stderr="it cannot be opened")
        return lines
    return compares


def _candidate_render(store, target, monkeypatch, compares):
    """Prepare a candidate with `compares` in place of the comparison; the names of the stages that ran, in order."""
    from claudlobby import git_update as updater
    ran = []

    def stage(store, name, **_options):
        ran.append(name)
        record = store.load()
        record.pop("candidate_render", None)
        if name == "render":
            record["candidate_render"] = SHA
        store.save(record)
        return record
    monkeypatch.setattr(updater, "_fresh_index", lambda *_args: None)  # it waits for the end of the index's second
    monkeypatch.setattr(updater, "_application_stage", stage)
    monkeypatch.setattr(updater, "_install_connectors", lambda *_args, **_kwargs: bool(ran.append("connectors")))
    monkeypatch.setattr(updater, "_changed_switches", compares)
    store.prepare_target(target, request_id="00000000-0000-4000-8000-000000000001")
    updater.prepare_candidate_render(store, interpreter=Path(sys.executable).resolve())
    return ran


def test_a_level_that_opens_again_before_the_second_render_lets_the_update_go_on(update, monkeypatch, capsys):
    """It is compared once more after that render, which refuses only while the file is still shut."""
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        assert _candidate_render(store, target, monkeypatch, _answers(_UNOPENED, [])) == [
            "render", "connectors", "retire-render", "render"]
        assert store.load()["candidate_render"] == SHA
    assert capsys.readouterr().err == "update: a .env file cannot be opened: rendering again\n"


_ONE = "ONE_ENABLED for this computer was 0 and is now 1 in /data/.env"
_TWO = "TWO_ENABLED for team web-app was 1 and no .env file sets it now"
_KEPT = "and a new render still has the old value"


@pytest.mark.parametrize("rounds, told", [
    ([[_ONE], [_ONE]], [f"{_ONE}: rendering again", f"{_ONE}, {_KEPT}, so the update goes on with it as it is"]),
    ([[_ONE, _TWO], [_TWO]], [f"{_ONE}: rendering again", f"{_TWO}: rendering again",
                              f"{_TWO}, {_KEPT}, so the update goes on with it as it is"]),
    ([[_ONE], [_ONE, _TWO], [_ONE]], [f"{_ONE}: rendering again", f"{_TWO}: rendering again",
                                      f"{_ONE}, {_KEPT}, so the update goes on with it as it is"]),
    ([_UNOPENED, _UNOPENED], ["a .env file cannot be opened: rendering again",
                              "a .env file cannot be opened, but a new render opened each of them, so the update goes on "
                              "with it as it is"]),
], ids=["the same one", "one of two", "a new one beside it", "a file that cannot be opened"])
def test_what_a_new_render_left_as_it_was_brings_no_further_one(update, monkeypatch, capsys, rounds, told):
    """The comparison and the render are two processes, so they can read the files differently for ever. A switch that
    somebody keeps changing says another line each time: tests/test_update_operation.py has three in a row."""
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        ran = _candidate_render(store, target, monkeypatch, _answers(*rounds))
        assert ran == ["render", "connectors"] + ["retire-render", "render"] * (len(rounds) - 1)
        record = store.finalize_prepare(config_fingerprint=store.load()["candidate_render"], scope={})
    assert record["finalized"] and "stage_error" not in record  # the update goes on with that render
    assert capsys.readouterr().err.splitlines() == [f"update: {line}" for line in told]


def test_a_checkout_that_cannot_compare_the_switches_stops_nothing(update, monkeypatch, capsys):
    """One from before the comparison: its entry refuses the name, as argparse does. The run says why once and goes on
    with the render it has, and status shows the rest."""
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    asks = updater._changed_switches
    monkeypatch.setattr(updater, "_STAGE_IMPORT", (
        "import argparse, sys\nparser = argparse.ArgumentParser(prog='update_entry')\n"
        "parser.add_argument('installation'); parser.add_argument('stage', choices=['render', 'prepare'])\n"
        "parser.parse_args(sys.argv[2:4])\n"))

    def compares(installation, fingerprint, *, source, python, timeout=None):
        return asks(installation, fingerprint, source=source, python=Path(sys.executable).resolve(), timeout=timeout)
    why = "update_entry: error: argument stage: invalid choice: 'switches'"
    with UpdateStore(installation) as store:
        assert _candidate_render(store, target, monkeypatch, compares) == ["render", "connectors"]
        [told] = capsys.readouterr().err.splitlines()
        assert told.startswith("update: the switches in the .env files could not be compared with this render, so the "
                               f"update goes on with it as it is: {why}")
        store.finalize_prepare(config_fingerprint=SHA, scope={})
        (store.work / "render").mkdir()
    view = updater._status(installation, "status")
    assert view["update"]["target"] == target and view["switches"]["message"].startswith(
        f"The switches in the .env files could not be compared with this configuration: {why}")


def test_status_asks_the_candidate_s_checkout_only_until_the_update_moves_the_installed_one(update, monkeypatch):
    """A folder that a clean-up left behind, in part, never answers for a finished update."""
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    asked = []
    monkeypatch.setattr(updater, "_changed_switches",
                        lambda *_args, source, python, timeout=None: asked.append((source, python)) or [])

    def asks():
        asked.clear()
        assert "switches" not in updater._status(installation, "status")
        return asked
    installed = installation.source, installation.environment / "bin/python"
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        candidate = store.work / ("candidate-" + record["request_id"]), store.work / "dependency-check/bin/python"
        for folder in (candidate[0], store.work / "render"):
            folder.mkdir()
        store.save({**record, "candidate_source": str(candidate[0]), "candidate_python": str(candidate[1])})
        assert asks() == [candidate]
        quiet(store)
        assert asks() == [candidate]
        store.cutover_git()
        assert asks() == [installed]
        store.save({**store.load(), "phase": "done", "maintenance": False, "config_committed": True, "health_errors": {}})
        assert asks() == [installed] and candidate[0].is_dir()


def test_only_a_plain_status_of_an_approved_update_that_nobody_runs_asks_the_levels(update, monkeypatch, capsys):
    """Each level costs a shell. `--full` is also read by programs, in a loop, with an exact set of fields."""
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    monkeypatch.setattr(updater, "__file__", str(installation.bin / "update.py"))
    for key in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE", "FLEET_ROOT", "CLAUDLOBBY_TIMER_CONTEXT"):
        monkeypatch.delenv(key, raising=False)  # `--progress` refuses inside a bot
    asked = []
    monkeypatch.setattr(updater, "_changed_switches", lambda *_args, **_kwargs: asked.append(1) or ["X changed"])

    def asks(*flags):
        asked.clear()
        capsys.readouterr()
        updater.main(["--root", str(installation.data_root), "host", "update", "status", *flags])
        return len(asked), json.loads(capsys.readouterr().out)

    def saved(**fields):
        with UpdateStore(installation) as store:
            store.save({**store.load(), **fields})
    with UpdateStore(installation) as store:
        store.prepare_target(target, request_id="00000000-0000-4000-8000-000000000001")
        (store.work / "render").mkdir()
    assert asks()[0] == 0  # nobody has approved it, so there is nothing to compare
    with UpdateStore(installation) as store:
        store.finalize_prepare(config_fingerprint=SHA, scope={})
    saved(phase="quiesce")
    count, answer = asks()
    assert count == 1 and answer["switches"]["message"].startswith("X changed. ")
    count, answer = asks("--full", "--json")
    assert count == 0 and set(answer) == {"update", "read_only"}
    assert asks("--browser-status")[0] == asks("--progress", "--json")[0] == 0
    saved(job_dispatch={"state": "pending", "attempt": 1})
    assert asks()[0] == 0  # its run is about to begin
    saved(job_dispatch={"state": "finished", "attempt": 1}, job_outcome={"attempt": 1, "at": 1, "result": "unfinished"},
          stage_error={"stage": "publish", "detail": "fixture job failure"})
    count, answer = asks()
    assert count == 1 and "stopped" in answer  # a person decides what is next
    with monkeypatch.context() as patch:
        patch.setattr(updater, "job_now", lambda *_args: {"running": {"message": "at work", "can_end": True}})
        assert asks()[0] == 0
    saved(phase="done", config_committed=True, health_errors={}, stage_error=None)
    assert asks()[0] == 1


def _installed_door(installation):
    """`claudlobby --json host update ...` through the installed stable launcher and updater."""
    interpreter = Path(sys.executable).resolve()
    install_launcher(installation, interpreter=interpreter)
    install_updater(installation, interpreter=interpreter)

    def door(*arguments):
        return subprocess.run([str(installation.cli), "--json", "host", "update", *arguments],
                              env=constructed_env(), cwd=installation.data_root, capture_output=True,
                              text=True, timeout=30)
    return door


def test_status_through_the_stable_cli_is_compact_and_full_prints_the_whole_record(update):
    """#2783: the door's default stays small, and `--full` prints exactly what the door printed before."""
    installation, _, target, _ = update
    door = _installed_door(installation)
    absent = door("status")
    assert absent.returncode == 0 and absent.stdout == '{"read_only": true, "update": null}\n', absent.stderr
    errors = {f"unit-{index:03d}.service": "restore refused: example" for index in range(2)}
    with UpdateStore(installation) as store:
        prepared = prepare(store, target, consumers={f"unit-{index:03d}.service": {"intent": {
            "installed": [], "bot_binding": None, "properties": "x" * 4000}} for index in range(200)})
        store.save({**prepared, "health_errors": errors})
    record = read_update(installation)
    compact, full, recovery = door("status"), door("status", "--full"), door("recovery")
    for outcome in (compact, full, recovery):
        assert outcome.returncode == 0, outcome.stderr
    assert full.stdout == json.dumps({"update": record, "read_only": True}, sort_keys=True) + "\n"
    assert len(full.stdout.encode()) > 800_000 and len(compact.stdout.encode()) < 4096
    assert compact.stdout.startswith('{"update": {"phase": "prepare", "target": "' + target + '", ')
    view = json.loads(compact.stdout)
    assert view["update"] == {**{key: value for key, value in record.items() if key not in BULKY},
                              "health_errors": errors}
    assert view["omitted"]["consumers"]["units"] == view["omitted"]["scope"]["units"] == 200
    assert view["omitted"]["health_errors"] == {"bytes": _bytes(errors), "units": 2}
    saved = (installation.data_root / "state/update.json").stat().st_mtime_ns // 1_000_000_000
    assert view["record_written_at"] == time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(saved))
    assert json.loads(recovery.stdout) == {**view, "full_record": "claudlobby host update recovery --full"}
    refused = door("apply", "--full")
    assert refused.returncode == 6 and refused.stdout == ""
    assert refused.stderr.endswith("claudlobby update: --full applies only to read-only update inspection\n")
    for arguments in (("apply",), ("continue",), ("recovery",), ("status", "--full")):
        refused = door(*arguments, "--browser-status")
        assert refused.returncode == 6 and not refused.stdout
        assert "--browser-status applies only to status without --full" in refused.stderr
    assert read_update(installation) == record


@pytest.mark.parametrize("flags", [(), ("--browser-status",), ("--full",)], ids=["compact", "browser", "full"])
def test_status_refuses_duplicate_retained_fields(update, flags):
    installation, _, target, _ = update
    door = _installed_door(installation)
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record.update(phase="done", maintenance=False, config_committed=True,
                      health_errors={"example.service": "failed"})
        store.save(record)
    unique = door("status", *flags)
    assert unique.returncode == 0, unique.stderr
    assert list(json.loads(unique.stdout)["update"]["health_errors"]) == ["example.service"]

    path = installation.data_root / "state/update.json"
    original = path.read_bytes()
    for corrupt in (original[:-1] + b',"health_errors":{}}',
                    original.replace(b'"example.service":"failed"', b'"example.service":"failed","example.service":""')):
        assert corrupt != original
        path.write_bytes(corrupt)
        refused = door("status", *flags)
        assert refused.returncode == 6 and refused.stdout == ""
        assert refused.stderr == "claudlobby update: current update record cannot be read\n"
        assert path.read_bytes() == corrupt


def test_recovery_full_prints_the_whole_record_through_the_stable_cli(update):
    """#2915: `recovery --full` prints the whole record, as `status --full` does, not the compact view."""
    installation, _, target, _ = update
    door = _installed_door(installation)
    with UpdateStore(installation) as store:
        prepare(store, target, consumers={f"unit-{index}.service": {"intent": {
            "installed": [], "bot_binding": None, "properties": "x" * 100}} for index in range(3)})
    record = read_update(installation)
    full, status_full = door("recovery", "--full"), door("status", "--full")
    assert full.returncode == 0 and status_full.returncode == 0, full.stderr + status_full.stderr
    assert full.stdout == json.dumps({"update": record, "read_only": True}, sort_keys=True) + "\n"
    assert full.stdout == status_full.stdout and "omitted" not in json.loads(full.stdout)


def test_continue_full_is_refused_before_the_update_continues(update):
    """#2915: `continue --full` is refused as `apply --full` is, and the pending update is not touched."""
    installation, _, target, _ = update
    door = _installed_door(installation)
    with UpdateStore(installation) as store:
        prepare(store, target)
    path = installation.data_root / "state/update.json"
    record, saved = read_update(installation), path.stat()
    refused = door("continue", "--full")
    assert refused.returncode == 6 and refused.stdout == "", refused.stderr
    assert refused.stderr.endswith("claudlobby update: --full applies only to read-only update inspection\n")
    # The record is saved through a new file each time, so the same inode and time mean no save.
    after = path.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (saved.st_ino, saved.st_size, saved.st_mtime_ns)
    assert read_update(installation) == record


def _tiny_wheel(directory, version):
    """A real, dependency-free wheel, built locally without a build backend."""
    import base64
    import csv
    import hashlib
    import io
    import zipfile
    stem = f"example-{version}.dist-info"
    files = {"example.py": f"VERSION = {version!r}\n".encode(),
             f"{stem}/METADATA": f"Metadata-Version: 2.1\nName: example\nVersion: {version}\n".encode(),
             f"{stem}/WHEEL": b"Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    rows = [[name, "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("="),
             str(len(content))] for name, content in files.items()]
    rows.append([f"{stem}/RECORD", "", ""])
    record = io.StringIO()
    csv.writer(record).writerows(rows)
    files[f"{stem}/RECORD"] = record.getvalue().encode()
    wheel = directory / f"example-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return f"example=={version} --hash=sha256:{hashlib.sha256(wheel.read_bytes()).hexdigest()}\n".encode()


def test_unchanged_dependencies_perform_no_install_or_python_observation(update, monkeypatch):
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        prepare(store, target)
        monkeypatch.setattr(store, "_dependency_run", lambda _: pytest.fail("unchanged lock ran Python/pip"))
        assert store.prepare_dependencies(interpreter=Path("/unavailable"))["dependencies"]["prepared"]
        quiet(store)
        store.cutover_git()
        record = store.load()
        record["phase"] = "environment"
        store.save(record)
        store.cutover_environment()
        assert store.load()["dependencies"]["environment_complete"]


def test_dependency_wheels_preflight_and_offline_final_path_interruption(update, tmp_path, monkeypatch):
    installation, _, _, commit = update
    wheels = tmp_path / "fixture-wheels"
    wheels.mkdir()
    old_lock = _tiny_wheel(wheels, "1.0")
    new_lock = _tiny_wheel(wheels, "2.0")
    (installation.source / "requirements-runtime.lock").write_bytes(old_lock)
    before = commit("Real wheel baseline")
    (installation.source / "requirements-runtime.lock").write_bytes(new_lock)
    target = commit("Real wheel target")
    _run(["git", "-C", installation.source, "checkout", "--quiet", before], tmp_path)
    with UpdateStore(installation) as store:
        prepare(store, target)
        run = store._dependency_run
        def local_download(arguments):
            if "download" in arguments:
                arguments = [*arguments, "--no-index", "--find-links", wheels]
            return run(arguments)
        monkeypatch.setattr(store, "_dependency_run", local_download)
        prepared = store.prepare_dependencies(interpreter=Path(sys.executable).resolve())
        assert prepared["maintenance"] is False
        assert installation.preflight() == before
        assert not installation.environment.exists()
        foreign = deepcopy(prepared)
        foreign["dependencies"]["proof"]["binding"]["request_id"] = "00000000-0000-4000-8000-000000000099"
        store.save(foreign)
        with pytest.raises(UpdateError, match="proof"):
            store.verify_dependencies()
        store.save(prepared)
        quiet(store)
        store.cutover_git()
        record = store.load()
        record["phase"] = "environment"
        store.save(record)
        install = store._install_dependencies
        def interrupted(python, name):
            # Venv exists at its final path when the process is interrupted.
            assert python == installation.environment / "bin/python"
            raise OSError("interrupted environment install")
        monkeypatch.setattr(store, "_install_dependencies", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            store.cutover_environment()
        assert (installation.environment / "bin/python").exists()
        monkeypatch.setattr(store, "_install_dependencies", install)
    with UpdateStore(installation) as resumed:
        resumed.cutover_environment()  # No network, application imports, or temporary-env rename.
        assert resumed.load()["dependencies"]["environment_complete"] is True
        output = _run([installation.environment / "bin/python", "-I", "-c",
                       "import example; print(example.VERSION)"], tmp_path)
        assert "2.0" in output
        cached = next((resumed.work / "wheels-target").glob("*.whl"))
        cached.write_bytes(b"changed immutable wheel")
        with pytest.raises(UpdateError, match="immutable"):
            resumed.verify_dependencies()


def test_target_and_dependencies_prepare_before_immutable_render_scope(update):
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        staged = store.prepare_target(target, request_id="00000000-0000-4000-8000-000000000001")
        assert staged["config_fingerprint"] is None and staged["scope"] == {}
        assert not staged["finalized"]
        with pytest.raises(UpdateError):
            changed = deepcopy(staged)
            changed["phase"] = "quiesce"
            store.save(changed)
        frozen = store.finalize_prepare(config_fingerprint=SHA, scope={"example.service": SHA})
        assert frozen["finalized"]
        with pytest.raises(UpdateError, match="frozen"):
            store.finalize_prepare(config_fingerprint="d" * 64, scope={})
        changed = deepcopy(frozen)
        changed["finalized"] = False
        changed["config_fingerprint"] = None
        changed["scope"] = {}
        with pytest.raises(UpdateError, match="frozen"):
            store.save(changed)


def test_completed_health_errors_keep_unknown_effect_evidence(update):
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record.update(phase="done", health_errors={"example.service": "unknown native start"})
        store.save(record)
        with pytest.raises(UpdateError, match="evidence"):
            store.prepare_target(target, request_id="00000000-0000-4000-8000-000000000002")
        assert store.load()["request_id"] == record["request_id"]


def test_application_preparation_finalizes_the_original_staged_target(update, monkeypatch):
    from types import SimpleNamespace
    from claudlobby import update_operation
    installation, _, target, _ = update
    current = {"identities": {}, "fingerprint": "c" * 64, "units": []}
    rendered = SimpleNamespace(revision=target, fingerprint=SHA, check_inputs=lambda: None)
    monkeypatch.setattr(update_operation, "read_current_config", lambda *_a, **_k: current)
    monkeypatch.setattr(update_operation, "read_registry_identity_bindings", lambda *_a, **_k: {})
    monkeypatch.setattr(update_operation, "snapshot_from_plan", lambda *_a, **_k: current)
    monkeypatch.setattr(update_operation, "validate_candidate_consumers", lambda *_, baseline, leaves: None if baseline is leaves is None else pytest.fail("unexpected conversion baseline"))
    monkeypatch.setattr(update_operation, "_schema", lambda *_: 14)
    monkeypatch.setattr(update_operation, "_catalog", lambda *_: (update_operation.platform.system(), "", [], set(), {}))
    monkeypatch.setattr(update_operation, "freeze_service_intent", lambda *_a, **_k: [])
    monkeypatch.setattr(update_operation, "prepare_publication", lambda *_: None)
    with UpdateStore(installation) as store:
        staged = store.prepare_target(target, request_id="00000000-0000-4000-8000-000000000001")
        result = update_operation.prepare_operation(
            store, rendered, SimpleNamespace(package=None, catalog=lambda: "catalog"), installation.data_root,
            Path(sys.executable), staged["request_id"])
        assert result["request_id"] == staged["request_id"]
        assert result["finalized"] and result["phase"] == "quiesce"
        assert result["config_fingerprint"] == SHA


def test_inherited_update_lock_validates_parent_and_remains_owned(update):
    import os
    installation, _, target, _ = update
    module = Path(__file__).resolve().parents[1] / "claudlobby/git_update.py"
    script = """import importlib.util,pathlib,sys,types
spec=importlib.util.spec_from_file_location('independent_update',sys.argv[1])
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
installation=types.SimpleNamespace(directory=pathlib.Path(sys.argv[2]),data_root=pathlib.Path(sys.argv[3]))
store=module.UpdateStore.from_parent(installation,fd=int(sys.argv[4]),parent_pid=int(sys.argv[5]),request_id=sys.argv[6])
store.__exit__()
"""
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        arguments = [sys.executable, "-I", "-B", "-c", script, str(module), str(installation.directory),
                     str(installation.data_root), str(store._fd), str(os.getpid()), record["request_id"]]
        outcome = subprocess.run(arguments, pass_fds=(store._fd,), capture_output=True, text=True, timeout=10)
        assert outcome.returncode == 0, outcome.stderr
        with pytest.raises(UpdateError, match="running"):
            with UpdateStore(installation):
                pass
        arguments[-2] = str(os.getpid() + 999999)
        outcome = subprocess.run(arguments, pass_fds=(store._fd,), capture_output=True, text=True, timeout=10)
        assert outcome.returncode != 0 and "parent" in outcome.stderr


def _runner_source(installation, commit, *, entry=None, dormant=True):
    root = Path(__file__).resolve().parents[1]
    package = installation.source / "claudlobby"
    shutil.copy2(root / "claudlobby/git_update.py", package / "git_update.py")
    (package / "_runtime_scripts/supervisor.sh").write_text("svc_activation_quiet() { return 99; }\n")
    if dormant:
        # The default lock fixture has one dormant Linux service, even on a Mac.
        # Interruptions use the actual manager reader with a held command below.
        with (package / "standalone/supervisor.py").open("a") as fixture:
            fixture.write("""
class InactiveService:
    def quiet(self, unit, known_group, settle_s):
        assert unit.target == "example.service"
        return Quiet.EMPTY

def select(read):
    return InactiveService()
""")
    entry = entry or '''import json,pathlib,sys
from .git_update import UpdateStore,_verify_inherited_lock
from .standalone.installation import read_installation
VERSION = "OLD"
def main(args):
    directory,stage,fd,parent,request,*runtime=args
    installation=read_installation(pathlib.Path(directory))
    store=UpdateStore.from_parent(installation,fd=int(fd),parent_pid=int(parent),request_id=request)
    record=store.load()
    record.setdefault("trace",[]).append([stage,VERSION])
    if stage in {"quiet","publish"}:
        _verify_inherited_lock(store.state/"runtime-use.lock",int(runtime[0]))
    if stage=="quiesce":
        record["consumers"]["example.service"]["stop"]="done"
    elif stage=="quiet":
        record["quiet"]={key:{"identity":value,"evidence_sha256":"c"*64} for key,value in record["scope"].items()}
    elif stage=="publish":
        record.update(phase="restore",maintenance=False,config_committed=True)
    elif stage=="restore":
        record.update(phase="done")
    store.save(record)
    store.__exit__()
    return 0
'''
    (package / "update_entry.py").write_text(entry)
    before = commit("Independent runner fixture current")
    (package / "update_entry.py").write_text(entry.replace('VERSION = "OLD"', 'VERSION = "TARGET"'))
    target = commit("Independent runner fixture target")
    _run(["git", "-C", installation.source, "checkout", "--quiet", before], installation.data_root)
    python = installation.environment / "bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(Path(sys.executable).resolve())
    return before, target


def test_runner_uses_old_then_fresh_target_process_under_shared_parent_lock(update):
    from claudlobby.git_update import run_prepared_update
    installation, _, _, commit = update
    before, target = _runner_source(installation, commit)
    with UpdateStore(installation) as store:
        record = prepare(store, target, consumers={"example.service": {"intent": {
            "installed": [{"path": str(installation.data_root / "example.service")}], "bot_binding": None}}})
        record["phase"] = "quiesce"
        store.save(record)
        (store.state / "runtime-use.lock").touch()
        result = run_prepared_update(store)
        assert result["phase"] == "done" and result["config_committed"]
        assert installation.preflight() == target
        assert result["trace"] == [["quiesce", "OLD"], ["quiet", "OLD"],
                                    ["publish", "TARGET"], ["restore", "TARGET"]]


@pytest.mark.parametrize("interrupted", [False, True])
def test_revert_keeps_the_request_updater_through_restore_and_health_retry(update, interrupted):
    import runpy
    from tests.test_package_resources import _pre_move_launcher

    installation, _, _, commit = update
    _runner_source(installation, commit)
    package = installation.source / "claudlobby"
    # The retained observer sees the inactive job built by _bound_native_job.
    with (package / "standalone/update_job.py").open("a") as fixture:
        fixture.write("""
def _definition(installation, adapter, directory, *, native_target):
    return UpdateJob("Linux", native_target, installation.bin / native_target, directory / native_target, b"fixed native job")
def observe_update_job(*args, native_target):
    return {"target": native_target, "state": "inactive"}
""")
    with (package / "standalone/supervision_inventory.py").open("a") as fixture:
        fixture.write("\nAdapter.caller_statuses = lambda self, caller, units: (0,) * len(units)\n")
    before = commit("Retain offline job observations")
    interpreter = Path(sys.executable).resolve()
    door = _installed_door(installation)
    updater = installation.bin / "claudlobby-update"
    original = updater.read_bytes()

    # A revert is a descendant, with the old publisher's imports and install order.
    _pre_move_launcher(package)
    shutil.rmtree(package / "standalone")
    for module in ("supervision_runtime.py", "resources.py", "_runtime_scripts/supervisor-caller.py"):
        (package / module).write_text("")
    (package / "update_job.py").write_text(
        "from .git_update import UpdateError\n"
        "def prepare_update_job(*args): raise UpdateError('offline job boundary')\n")
    (package / "supervision_inventory.py").write_text("class Adapter:\n    def __init__(self, package): self.package = package\n")
    (package / "update_operation.py").write_text("from .installation import install_launcher, install_updater\n")
    entry = package / "update_entry.py"
    entry.write_text(entry.read_text().replace("from .standalone.installation", "from .installation")
                     .replace('    elif stage=="publish":', '''    elif stage=="publish":
        from . import update_operation
        host = pathlib.Path(record["host_interpreter"])
        update_operation.install_launcher(installation, interpreter=host)
        update_operation.install_updater(installation, interpreter=host)''')
                     .replace('record.update(phase="done")', 'record.update(phase="done", health_errors={})')
                     .replace('    if stage=="quiesce":', '    if stage=="authorize": print("{}"); return 0\n    if stage=="quiesce":'))
    flat = package / "git_update.py"
    flat.write_text(flat.read_text().replace("from .standalone import UpdateError", "class UpdateError(ValueError): pass")
                    .replace(".standalone.installation", ".installation"))
    target = commit("Revert the standalone package move")
    _run(["git", "-C", installation.source, "checkout", "--quiet", before], installation.data_root)
    with UpdateStore(installation) as store:
        record = prepare(store, target, consumers={})
        record.update(phase="quiesce", host_interpreter=str(interpreter))
        store.save(record)
        git_update._prepare_job_support(store)
        quiet(store)
        store.cutover_git()
        record = store.load()
        record["phase"] = "publish"
        store.save(record)
        with git_update._exclusive_runtime(store, "cutover") as fd:
            git_update._application_stage(store, "publish", runtime_fd=fd)
        assert store.load()["phase"] == "restore"

    # Lose the coordinator. The installed entry must still load the frozen job.
    assert updater.read_bytes() == original
    resumed = runpy.run_path(str(updater))
    with resumed["UpdateStore"](installation) as store:
        resumed["_retained_job"](store)
        record = store.load()
        record.update(phase="done", health_errors={"example.service": "still down"})
        store.save(record)
        resumed["_finish"](store)
        assert updater.read_bytes() == original
        if interrupted:
            # The target saved its healthy result but the coordinator never ran cleanup.
            resumed["_application_stage"](store, "restore")
        else:
            resumed["run_prepared_update"](store)
        _bound_native_job(store)
        record = store.load()
        assert resumed["healthy_done"](record)
        record["job_dispatch"] = {"state": "finished", "attempt": 1}
        git_update._begin_progress(record, entering=True)
        now = record["runner_progress"]["entered"]["at"]
        record["job_clock"] = {"entered_at": now}
        record["job_outcome"] = record["runner_progress"]["outcome"] = {"attempt": 1, "at": now, "result": "finished"}
        store.save(record)

    continued = door("continue")
    assert continued.returncode == 0 and json.loads(continued.stdout)["dispatch"] == "nothing_pending", continued.stderr
    progress = door("status", "--progress")
    assert json.loads(progress.stdout)["state"] == "healthy", (progress.stdout, progress.stderr)
    assert updater.read_bytes() == original

    # Both completion verification and software-only selection have to recognize
    # the coordinator kept for this request, but never a modified copy of it.
    authorized = {"revision": target, "publication": SHA, "interpreter": str(interpreter)}
    with UpdateStore(installation) as store:
        record = store.load()
        record["candidate_config"] = {"revision": target, "fingerprint": SHA}
        verify = resumed["_installed_software"]
        assert verify(store, record, authorized) == target
        if interrupted:
            # Declining a settings change leaves the restored publication and
            # its updater in place, even as the latest request changes.
            authorized["restart_notice"] = False
            record["retired_basis"] = {"revision": target, "publication": SHA, "render": SHA,
                                       "request_id": record["request_id"], "settings": {"fleet": SHA},
                                       "restart_notice": False}
            store.save(record)
            declined = "00000000-0000-4000-8000-000000000003"
            git_update._keep_replaced(store, record, declined, require_basis="settings")
            record = store.prepare_target(target, request_id=declined, update_intent="settings", source_receipt=SHA)
            record["awaiting_review"] = SHA
            with pytest.raises(git_update.SettingsDeclined):
                git_update._decline_promotion(store, record)
            record = store.load()
            assert verify(store, record, authorized) == target
        updater.write_bytes(original + b"# changed\n")
        with pytest.raises(resumed["UpdateError"], match="launcher or updater differs"):
            verify(store, record, authorized)
        updater.write_bytes(original)

    # The next request starts on the flat revision, using the retained coordinator.
    (installation.source / "templates/candidate.txt").write_text("next version\n")
    forward = commit("Apply the next revision")
    _run(["git", "-C", installation.source, "checkout", "--quiet", target], installation.data_root)
    with UpdateStore(installation) as store:
        next_record = store.prepare(forward, config_fingerprint=SHA, scope={},
                                    request_id="00000000-0000-4000-8000-000000000002")
        next_record.update(phase="quiesce", native_install_directory=str(store.root / "native"))
        store.save(next_record)
    applied = door("apply", forward)
    assert applied.returncode == 6 and "offline job boundary" in applied.stderr, applied.stderr
    saved = read_update(installation)
    assert saved["request_id"] == next_record["request_id"] != record["request_id"]
    assert "supervision_runtime.py" in saved["quiet_support"] and "update_job.py" in saved["job_support"]

    # Finish the second publication but lose the runner before cleanup. A flat
    # updater can read this request and must already match the installed source.
    with resumed["UpdateStore"](installation) as store:
        saved.update(host_interpreter=str(interpreter), consumers={})
        store.save(saved)
        quiet(store)
        store.cutover_git()
        request = store.load()
        request["phase"] = "publish"
        store.save(request)
        with resumed["_exclusive_runtime"](store, "cutover") as fd:
            resumed["_application_stage"](store, "publish", runtime_fd=fd)
        resumed["_application_stage"](store, "restore")
        done = store.load()
        assert resumed["healthy_done"](done)
        done["candidate_config"] = {"revision": forward, "fingerprint": SHA}
        assert verify(store, done, dict(authorized, revision=forward)) == forward


def test_a_library_file_that_moves_is_there_whenever_a_bot_that_names_it_runs(update):
    """A bot's composed text names a library file by its path (vercel's guide does, #3402). The file moves only once
    the bot is stopped, and the bot starts again only on the text that names the new place."""
    from claudlobby.git_update import run_prepared_update
    installation, _, _, commit = update
    old, new = installation.source / "library/integrations/gate.sh", installation.source / "library/connectors/v/gate.sh"
    text, up = installation.data_root / "composed.txt", installation.data_root / "bot-is-up"
    old.parent.mkdir(parents=True), old.write_text("exit 0\n"), text.write_text(str(old)), up.touch()
    entry = f'''import json,pathlib,sys
from .git_update import UpdateStore,_verify_inherited_lock
from .standalone.installation import read_installation
VERSION = "OLD"
TEXT,UP,NEW=pathlib.Path({str(text)!r}),pathlib.Path({str(up)!r}),{str(new)!r}
def main(args):
    directory,stage,fd,parent,request,*runtime=args
    installation=read_installation(pathlib.Path(directory))
    store=UpdateStore.from_parent(installation,fd=int(fd),parent_pid=int(parent),request_id=request)
    record=store.load()
    if stage=="quiesce":
        UP.unlink()
        record["consumers"]["example.service"]["stop"]="done"
    elif stage=="quiet":
        record["quiet"]={{key:{{"identity":value,"evidence_sha256":"c"*64}} for key,value in record["scope"].items()}}
    record.setdefault("trace",[]).append([stage,VERSION,UP.exists(),pathlib.Path(TEXT.read_text()).is_file()])
    if stage=="publish":
        TEXT.write_text(NEW)
        record.update(phase="restore",maintenance=False,config_committed=True)
    elif stage=="restore":
        UP.touch()
        record.update(phase="done")
    store.save(record)
    store.__exit__()
    return 0
'''
    before, _ = _runner_source(installation, commit, entry=entry)
    new.parent.mkdir(parents=True), old.rename(new)
    (installation.source / "claudlobby/update_entry.py").write_text(entry.replace('VERSION = "OLD"', 'VERSION = "TARGET"'))
    target = commit("The file moves")
    _run(["git", "-C", installation.source, "checkout", "--quiet", before], installation.data_root)
    assert old.is_file() and not new.exists()
    with UpdateStore(installation) as store:
        record = prepare(store, target, consumers={"example.service": {"intent": {
            "installed": [{"path": str(installation.data_root / "example.service")}], "bot_binding": None}}})
        record["phase"] = "quiesce"
        store.save(record)
        (store.state / "runtime-use.lock").touch()
        result = run_prepared_update(store)
    # Stage, whose code, whether the bot is up, and whether the file that its text names is there.
    assert result["trace"] == [["quiesce", "OLD", False, True], ["quiet", "OLD", False, True],
                               ["publish", "TARGET", False, False], ["restore", "TARGET", False, True]]
    assert up.exists() and text.read_text() == str(new) and new.is_file() and not old.exists()


def test_runner_reobserves_quiet_after_git_effect_before_environment_resume(update):
    from claudlobby.git_update import run_prepared_update, _prepare_quiet_support
    installation, _, _, commit = update
    _, target = _runner_source(installation, commit)
    with UpdateStore(installation) as store:
        record = prepare(store, target, consumers={"example.service": {"intent": {
            "installed": [{"path": str(installation.data_root / "example.service")}], "bot_binding": None}}})
        record["phase"] = "quiesce"
        store.save(record)
        (store.state / "runtime-use.lock").touch()
        _prepare_quiet_support(store)
        quiet(store)
        store.cutover_git()  # Interrupted with record still at git, actual target.
        support = store.work / ("quiet-" + record["request_id"]) / "_runtime_scripts" / "supervisor.sh"
        support.write_text('svc_activation_quiet() { return 3; }\n')
        with pytest.raises(UpdateError, match="quiet implementation changed"):
            run_prepared_update(store)
        assert store.load()["phase"] == "git"


def _retained_systemd(monkeypatch, installation, *, masked=False):
    """Supply only the state read in the independent Linux quiet observer."""
    from tests.conftest import _write_exec
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("PATH", str(installation.bin) + os.pathsep + os.environ["PATH"])
    _write_exec(installation.bin / "systemctl", f"""#!/bin/sh
set -eu
if [ "$3" = --property=UnitPath ]; then echo {shlex.quote(str(installation.data_root / "units"))}; exit; fi
case "$2" in list-unit-files|list-units) exit 0 ;; esac
[ "$2" = show ] && [ "$4" = example.service ] || exit 3
{"" if masked else "sleep 1.5"}
echo "Id=example.service
LoadState={'masked' if masked else 'not-found'}
ActiveState=inactive
SubState=dead
UnitFileState={'masked-runtime' if masked else ''}
FragmentPath={'/dev/null' if masked else ''}
ControlGroup=
MainPID=0
ControlPID=0"
""")


@pytest.mark.parametrize("occupied", [False, True])
def test_independent_quiet_rechecks_added_consumer_absence(update, monkeypatch, occupied):
    """Uninstalled additions must still be absent after an interrupted cutover."""
    import shlex
    from claudlobby.git_update import _prepare_quiet_support, _independent_quiet
    installation, _, _, commit = update
    units = installation.data_root / "units"
    units.mkdir()
    package = installation.source / "claudlobby"
    (package / "_runtime_scripts/supervisor.sh").write_text(
        "svc_activation_quiet() { return 99; }\n")
    target = commit("Retained read-only absence observer")
    _retained_systemd(monkeypatch, installation)
    with UpdateStore(installation) as store:
        record = prepare(store, target, consumers={"example.service": {"intent": {
            "kind": "added", "installed": [], "bot_binding": None,
            "manager": "Linux", "domain": "", "destination": str(units / "example.service"),
            "search_directories": [str(units)]}}})
        record["phase"] = "quiesce"
        store.save(record)
        _prepare_quiet_support(store)
        if occupied:
            (units / "example.service").write_text("foreign service")
            with pytest.raises(RuntimeError, match="already exists"):
                _independent_quiet(store)
            assert store.load()["quiet"] == {}
        else:
            seen = _limits(monkeypatch)
            _independent_quiet(store)
            assert store.load()["quiet"]["example.service"]["identity"] == record["scope"]["example.service"]
            # The bots are down here: a slow native read must not end the run (#3529). This one outlived a wait.
            assert {limit for _, limit in seen} == {1} and len(seen) > len({id(command) for command, _ in seen})


# The independent quiet observer looks at all the new units of an update at once.

_SYSTEMD_FOR_MANY = r"""#!{python} -IS
import json, os, sys
base, words = os.environ["MANAGER"], sys.argv[2:]
names = [word for word in words[1:] if not word.startswith("-")]
with open(base + "/calls", "a") as log:
    log.write(json.dumps([words[0], *names]) + "\n")
with open(base + "/state.json") as file:
    state = json.load(file)
if "--property=UnitPath" in words:
    print(state["units"])
elif words[0] == "show":
    trouble = state["trouble"] if len(names) > 1 else None
    if trouble == "fails":
        sys.exit(1)
    print("\n\n".join("\n".join([
        "Id=" + ("another." if name == trouble else "") + name, "LoadState=not-found",
        "ActiveState=" + state["active"].get(name, "inactive"), "SubState=dead", "UnitFileState=", "FragmentPath=",
        *(["ControlGroup=", "MainPID=0", "ControlPID=0"] if name.endswith(".service") else [])])
        for name in (names[:-1] if trouble == "short" else names)))
"""
NEW_UNITS = ("example.service", "example.timer", "other.service")
#: What systemd is asked for one read of its folders and of the names of its units.
CATALOG = [["show"], ["list-unit-files"], ["list-units"]]


@contextmanager
def _last_look_at_new_units(update, monkeypatch, **manager):
    """An update that adds NEW_UNITS, at its independent quiet check, on a stand-in for systemd that answers for many
    units at once: (its store, its record, the units' folder, what systemd was asked for). `manager`: the units that
    systemd says are `active`, and the `trouble` of an answer for many: it fails, is one unit short, or gives the unit
    of this name another one's."""
    from tests.conftest import _write_exec
    installation, _, _, commit = update
    units, base = installation.data_root / "units", installation.data_root / "manager"
    units.mkdir()
    base.mkdir()
    (base / "state.json").write_text(json.dumps({"units": str(units), "active": {}, "trouble": None, **manager}))
    (installation.source / "claudlobby/_runtime_scripts/supervisor.sh").write_text("svc_activation_quiet() { return 99; }\n")
    target = commit("Retained read-only absence observer")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("MANAGER", str(base))
    monkeypatch.setenv("PATH", str(installation.bin) + os.pathsep + os.environ["PATH"])
    _write_exec(installation.bin / "systemctl", _SYSTEMD_FOR_MANY.replace("{python}", os.path.realpath(sys.executable)))
    with UpdateStore(installation) as store:
        record = prepare(store, target, consumers={name: {"intent": {
            "kind": "added", "installed": [], "bot_binding": None, "manager": "Linux", "domain": "",
            "destination": str(units / name), "search_directories": [str(units)]}} for name in NEW_UNITS})
        record["phase"] = "quiesce"
        store.save(record)
        git_update._prepare_quiet_support(store)
        yield store, record, units, lambda: [json.loads(line) for line in (base / "calls").read_text().splitlines()]


def _proved_absent(record, units):
    """What the quiet check writes down of NEW_UNITS when each one is absent, however systemd was asked."""
    return {name: {"identity": record["scope"][name], "evidence_sha256": git_update._digest(json.dumps({
        "manager": "Linux", "target": name, "destination": str(units / name), "absent": True,
        "native": "not-found not-found inactive"}, sort_keys=True).encode())} for name in NEW_UNITS}


def test_independent_quiet_proves_new_units_absent_after_one_look_at_all_of_them(update, monkeypatch):
    """systemd is asked once for all of them, and its folders and names are read once. Before, both were asked for each
    unit. What is written down of each unit is the same."""
    with _last_look_at_new_units(update, monkeypatch) as (store, record, units, asked):
        git_update._independent_quiet(store)
        assert asked() == [["show", *NEW_UNITS], *CATALOG]
        assert store.load()["quiet"] == _proved_absent(record, units)


def test_the_new_units_are_proven_first_each_kind_in_its_own_order():
    """Their answers were read before the loop, so nothing slow comes between that read and their proof."""
    kinds = {"old.service": None, "a.timer": "added", "older.service": "installed", "b.service": "added"}
    consumers = {name: {"intent": {**({"kind": kind} if kind else {})}} for name, kind in kinds.items()}
    assert [name for name, _ in git_update._new_first(consumers)] == ["a.timer", "b.service", "old.service", "older.service"]


@pytest.mark.parametrize("how", ["runs", "file"])
@pytest.mark.parametrize("name", NEW_UNITS, ids=["first", "middle", "last"])
def test_independent_quiet_refuses_a_new_unit_that_is_there_as_it_did(update, monkeypatch, name, how):
    manager = {"active": {name: "active"}} if how == "runs" else {}  # systemd has it and no file says so, or a file is there
    with _last_look_at_new_units(update, monkeypatch, **manager) as (store, _record, units, asked):
        if how == "file":
            (units / name).write_text("foreign service")
        refusal = "target absence is unproved" if how == "runs" else "definition already exists"
        with pytest.raises(RuntimeError, match=f"^absence {re.escape(name)}: added native {refusal}$"):
            git_update._independent_quiet(store)
        assert asked() == [["show", *NEW_UNITS], *CATALOG], "the look's own answer refuses: no unit was asked for again"
        assert store.load()["quiet"] == {}


@pytest.mark.parametrize("trouble", ["fails", "short", NEW_UNITS[1]], ids=["fails", "another-number", "none-for-one"])
def test_independent_quiet_asks_alone_for_each_new_unit_the_look_at_all_has_no_answer_for(update, monkeypatch, trouble):
    with _last_look_at_new_units(update, monkeypatch, trouble=trouble) as (store, record, units, asked):
        git_update._independent_quiet(store)
        alone = [trouble] if trouble in NEW_UNITS else NEW_UNITS
        assert asked() == [["show", *NEW_UNITS], *CATALOG, *(["show", name] for name in alone)]
        assert store.load()["quiet"] == _proved_absent(record, units)


class _Retained:
    """A retained adapter as the quiet check uses one: what it answers for many units, and what it was asked for."""

    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def observe_units(self, asks):
        self.asked.append(["many", *(target for _, _, target in asks)])
        if isinstance(self.answers, Exception):
            raise self.answers
        return self.answers

    def catalog(self):
        self.asked.append(["catalog"])
        return "the catalog"

    def unit_state(self, file, target):
        self.asked.append(["one", target])
        return "asked alone"


def _added(names, manager="Linux"):
    return {name: {"intent": {"kind": "added", "manager": manager, "destination": f"/units/{name}"}} for name in names}


@pytest.mark.parametrize("answers, alone", [
    (("a", "b", "c"), []), (("a", None, "c"), [1]), (("a", "b"), [0, 1, 2]), (("a", "b", "c", "d"), [0, 1, 2]),
    (OSError("no systemctl"), [0, 1, 2]), (subprocess.TimeoutExpired("systemctl", 30), [0, 1, 2]),
    (LookupError("refused"), [0, 1, 2]),
], ids=["all", "none-for-one", "fewer", "more", "no-command", "cut-off", "refused"])
def test_the_look_at_new_units_asks_alone_for_each_one_without_a_verified_answer(answers, alone):
    names = ("a.service", "b.timer", "c.service")
    retained = _Retained(answers)
    look = git_update._new_units_look(retained, _added(names), LookupError)
    assert look is not retained and retained.asked == [["many", *names]]
    states = [look.unit_state(Path("/units") / name, name) for name in names]
    assert states == ["asked alone" if index in alone else answers[index] for index in range(3)]
    assert look.catalog() == look.catalog() == "the catalog"
    assert retained.asked == [["many", *names], *(["one", names[index]] for index in alone), ["catalog"]]
    assert look.unit_state(Path("/units/a.service"), "a.service") == "asked alone", "an answer stands for one read"


def test_the_look_at_new_units_is_for_linux_units_with_a_state_and_an_adapter_that_reads_many():
    """A Mac has no read of many units, a template has no state, one unit gains nothing, and an adapter retained from
    a version before the read of many has none: each unit is then asked for by itself, as before."""
    names = ("a.service", "b.service")
    retained = _Retained(("a", "b"))
    for consumers in (_added(names, "Darwin"), _added(names[:1]), _added(("a.service", "job-failed@.service")),
                      {**_added(names[:1]), "b.service": {"intent": {"installed": [], "manager": "Linux"}}}):
        assert git_update._new_units_look(retained, consumers, LookupError) is retained
    older = SimpleNamespace(catalog=retained.catalog, unit_state=retained.unit_state)
    assert git_update._new_units_look(older, _added(names), LookupError) is older
    assert retained.asked == []


def test_runner_waits_for_previously_admitted_start_before_quiescing(update, monkeypatch):
    import fcntl
    from claudlobby import git_update as updater
    monkeypatch.setattr(updater, "_RUNTIME_STOP", 0)
    from claudlobby.git_update import run_prepared_update
    installation, _, _, commit = update
    _, target = _runner_source(installation, commit)
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record["phase"] = "quiesce"
        store.save(record)
        with (store.state / "runtime-use.lock").open("w") as reader:
            fcntl.flock(reader.fileno(), fcntl.LOCK_SH)
            with pytest.raises(UpdateError, match="still in use"):
                run_prepared_update(store)
            assert "trace" not in store.load()
            assert "quiet_support" not in store.load()


_HOLD = '''import fcntl, os, subprocess, sys
fd = os.open(sys.argv[1], os.O_RDONLY)
fcntl.flock(fd, fcntl.LOCK_SH)
if sys.argv[2:] == ["child"]:
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], pass_fds=(fd,))
    print("ready", child.pid, flush=True)
    raise SystemExit
print("ready", os.getpid(), flush=True)
sys.stdin.read()
'''


class _Holder:
    """A real child process holding LOCK_SH on a lock file until released."""

    def __init__(self, lock, *arguments, env=None):
        self.process = subprocess.Popen(
            [sys.executable, "-c", _HOLD, str(lock), *arguments], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, text=True, env={**os.environ, **(env or {})})
        ready = self.process.stdout.readline().split()
        assert ready[:1] == ["ready"], ready
        self.pid = int(ready[1])

    def release(self):
        if not self.process.stdin.closed:
            self.process.stdin.close()
        self.process.wait(timeout=10)

    def close(self):
        if self.process.stdin and not self.process.stdin.closed:
            self.process.stdin.close()
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=10)
        self.process.stdout.close()


@pytest.fixture
def holders():
    started = []

    def start(lock, *arguments, env=None):
        holder = _Holder(lock, *arguments, env=env)
        started.append(holder)
        return holder
    yield start
    for holder in started:
        holder.close()


@pytest.fixture
def polls(monkeypatch):
    """Counts the updater's own lock polls and runs `at[n]` on the n-th, so no test orders events by sleeping."""
    import types
    from claudlobby import git_update as updater
    real = time.sleep
    state = types.SimpleNamespace(count=0, at={})

    def sleep(seconds):
        if seconds == updater._RUNTIME_POLL:
            state.count += 1
            action = state.at.pop(state.count, None)
            if action is not None:
                action()
        real(seconds)
    monkeypatch.setattr(updater, "_RUNTIME_POLL", 0.01)
    monkeypatch.setattr(updater, "_RUNTIME_STOP", 20)
    monkeypatch.setattr(time, "sleep", sleep)
    return state


def _quiesced(installation, store, target):
    record = prepare(store, target, consumers={"example.service": {"intent": {
        "installed": [{"path": str(installation.data_root / "example.service")}], "bot_binding": None}}})
    record["phase"] = "quiesce"
    store.save(record)
    lock = store.state / "runtime-use.lock"
    lock.touch()
    return record, lock


def _notices(monkeypatch, store=None, seen=None, polls=None):
    """Stub the alert door; each text is kept, with what the record and the poll count read when it was sent."""
    from claudlobby import git_update as updater
    texts = []

    def send(_store, _door, text):
        texts.append(text)
        if store is not None:
            seen.append((store.load().get("runtime_wait"), polls.count if polls is not None else None))
        return "carrier_accepted", "stub"
    monkeypatch.setattr(updater, "_send_notice", send)
    return texts


def test_runner_waits_through_a_reader_and_records_both_gates(update, holders, polls, monkeypatch):
    from claudlobby import git_update as updater
    installation, _, _, commit = update
    _, target = _runner_source(installation, commit)
    with UpdateStore(installation) as store:
        _, lock = _quiesced(installation, store, target)
        reader = holders(lock)
        polls.at[3] = reader.release
        # Three polls must read above 0.0 s at the record's 0.1 s rounding.
        monkeypatch.setattr(updater, "_RUNTIME_POLL", 0.05)
        result = updater.run_prepared_update(store)
        assert result["phase"] == "done"
        drain, cutover = result["runtime_waits"]
        assert drain["gate"] == "drain" and drain["outcome"] == "taken" and drain["told"] is False
        assert drain["seconds"] > 0 and reader.pid in [row["pid"] for row in drain["holders"]]
        assert cutover["gate"] == "cutover" and cutover["outcome"] == "taken" and cutover["holders"] == []
        assert "runtime_wait" not in result


def test_runner_goes_on_only_after_the_last_of_two_overlapping_readers(update, holders, polls):
    """#2734: the lock is taken at the first free moment between readers, and only then."""
    from claudlobby import git_update as updater
    installation, _, _, commit = update
    _, target = _runner_source(installation, commit)
    with UpdateStore(installation) as store:
        _, lock = _quiesced(installation, store, target)
        first, second = holders(lock), holders(lock)
        before_last = []

        def last():
            before_last.extend(row["gate"] for row in store.load().get("runtime_waits", []))
            second.release()
        polls.at[3], polls.at[9] = first.release, last
        result = updater.run_prepared_update(store)
        assert result["phase"] == "done"
        assert before_last == []  # no gate went on while the second reader held the lock
        drain, cutover = result["runtime_waits"]
        named = {row["pid"] for row in drain["holders"]}
        assert drain["gate"] == "drain" and named and named <= {first.pid, second.pid}
        assert cutover["gate"] == "cutover" and cutover["holders"] == []


def test_runner_tells_once_past_the_tell_bound_and_keeps_waiting(update, holders, polls, monkeypatch):
    from claudlobby import git_update as updater
    installation, _, _, commit = update
    _, target = _runner_source(installation, commit)
    monkeypatch.setattr(updater, "_RUNTIME_TELL", 0.05)
    with UpdateStore(installation) as store:
        record, lock = _quiesced(installation, store, target)
        reader = holders(lock)
        polls.at[30] = reader.release
        seen = []
        texts = _notices(monkeypatch, store, seen, polls)
        result = updater.run_prepared_update(store)
        assert len(texts) == 1
        waiting, at_notice = seen[0]
        assert reader.pid in [row["pid"] for row in waiting["holders"]]
        assert polls.count - at_notice >= 3  # it kept polling after it told
        assert texts[0].startswith(f"FLEET ALERT: host update {record['request_id']} is waiting for the "
                                   f"runtime lock (root {store.root}, phase quiesce): held after ")
        assert texts[0].endswith("It goes on by itself when they finish; nothing needs running.")
        assert result["phase"] == "done" and "runtime_wait" not in result
        assert result["runtime_waits"][0]["told"] is True


def test_runner_refuses_at_the_stop_bound_naming_the_holder_then_continues(update, holders, polls, monkeypatch):
    from claudlobby import git_update as updater
    installation, _, _, commit = update
    _, target = _runner_source(installation, commit)
    monkeypatch.setattr(updater, "_RUNTIME_STOP", 0.05)
    with UpdateStore(installation) as store:
        _, lock = _quiesced(installation, store, target)
        reader = holders(lock)
        with pytest.raises(UpdateError, match="still in use") as refused:
            updater.run_prepared_update(store)
        assert f"pid {reader.pid}" in str(refused.value)
        assert store.load()["runtime_waits"][-1]["outcome"] == "refused"
        assert store.load()["phase"] == "quiesce"
        reader.release()
        monkeypatch.setattr(updater, "_RUNTIME_STOP", 20)
        assert updater.run_prepared_update(store)["phase"] == "done"


def test_a_holders_arguments_and_environment_reach_no_text_or_record(update, holders, polls, monkeypatch):
    from claudlobby import git_update as updater
    installation, _, _, commit = update
    _, target = _runner_source(installation, commit)
    token = "ghp_" + "A1b2C3d4" * 4
    # Exercise both messages even when the first holder scan is slow.
    monkeypatch.setattr(updater, "_RUNTIME_TELL", 0)
    polls.at[1] = lambda: monkeypatch.setattr(updater, "_RUNTIME_STOP", 0)
    with UpdateStore(installation) as store:
        _, lock = _quiesced(installation, store, target)
        reader = holders(lock, token, env={"EXAMPLE_API_TOKEN": token})
        texts = _notices(monkeypatch)
        with pytest.raises(UpdateError, match="still in use") as refused:
            updater.run_prepared_update(store)
        assert len(texts) == 1 and f"pid {reader.pid}" in texts[0] and f"pid {reader.pid}" in str(refused.value)
        for text in (*texts, str(refused.value), (store.state / "update.json").read_text()):
            assert token not in text and token[-8:] not in text


def test_a_child_that_inherited_the_lock_is_named_after_its_taker_exited(tmp_path, holders):
    from claudlobby import git_update as updater
    lock = tmp_path / "runtime-use.lock"
    lock.touch()
    taker = holders(lock, "child")
    taker.process.wait(timeout=10)  # the taker is gone; its child still holds the lock
    pids = [row["pid"] for row in updater._lock_holders(lock)]
    assert taker.pid in pids
    assert taker.process.pid not in pids


def test_a_failing_notice_does_not_end_the_wait(update, holders, polls, monkeypatch, capsys):
    from claudlobby import git_update as updater
    installation, _, _, commit = update
    _, target = _runner_source(installation, commit)
    monkeypatch.setattr(updater, "_RUNTIME_TELL", 0.05)

    def broken(*_):
        raise RuntimeError("door down")
    monkeypatch.setattr(updater, "_send_notice", broken)
    with UpdateStore(installation) as store:
        _, lock = _quiesced(installation, store, target)
        polls.at[30] = holders(lock).release
        assert updater.run_prepared_update(store)["phase"] == "done"
    assert "nobody was told that this update is waiting for the runtime lock" in capsys.readouterr().err


def test_lsof_output_parses_into_holders_and_a_missing_lsof_reads_as_none(tmp_path, monkeypatch):
    from claudlobby import git_update as updater
    fake = tmp_path / "lsof"
    fake.write_text(f"#!/bin/sh\nprintf 'p111\\ncfoo\\nf3\\np222\\ncbar baz\\nf4\\np{os.getpid()}\\ncself\\nf5\\n'\n")
    fake.chmod(0o755)
    monkeypatch.setattr(updater, "_LSOF", str(fake))
    assert updater._lsof_holders(tmp_path / "lock") == [
        {"unit": None, "comm": "foo", "pid": 111, "running_s": None},
        {"unit": None, "comm": "bar baz", "pid": 222, "running_s": None}]
    monkeypatch.setattr(updater, "_LSOF", str(tmp_path / "absent"))
    monkeypatch.setattr(updater.sys, "platform", "darwin")
    assert updater._lock_holders(tmp_path / "lock") == []
    assert updater._holder_text([]) == "a holder that could not be named"


def test_proc_holders_fold_a_unit_to_its_oldest_and_skip_what_does_not_hold_the_lock(tmp_path, monkeypatch):
    from claudlobby import git_update as updater
    proc, lock = tmp_path / "proc", tmp_path / "runtime-use.lock"
    proc.mkdir()
    (proc / "uptime").write_text("1000.00 500.00\n")
    ticks = os.sysconf("SC_CLK_TCK")

    def process(pid, comm, cgroup, age=None, links=str(lock)):
        directory = proc / str(pid)
        directory.mkdir()
        (directory / "comm").write_text(comm + "\n")
        (directory / "cgroup").write_text(cgroup + "\n")
        started = int((1000 - (age or 0)) * ticks)
        (directory / "stat").write_text(f"{pid} ({comm}) S " + " ".join(["0"] * 18) + f" {started} 0 0\n")
        if links is not None:
            (directory / "fd").mkdir()
            (directory / "fd" / "3").symlink_to(links)
    process(101, "young", "0::/user.slice/app-a.service", 100)
    process(102, "old", "0::/user.slice/app-a.service", 300)
    process(103, "we) ird", "0::/", 10)
    process(104, "nofd", "0::/user.slice/app-b.service", 50, links=None)
    process(105, "elsewhere", "0::/user.slice/app-c.service", 50, links="/elsewhere")
    monkeypatch.setattr(updater, "_PROC", proc)
    listdir = os.listdir
    expected = [{"unit": "app-a.service", "comm": "old", "pid": 102, "running_s": 300},
                {"unit": None, "comm": "we) ird", "pid": 103, "running_s": 10}]
    for reverse in (False, True):  # whichever process of a unit is read first, its oldest is named
        monkeypatch.setattr(updater.os, "listdir", lambda path, reverse=reverse: sorted(
            listdir(path), reverse=reverse) if Path(path) == proc else listdir(path))
        assert sorted(updater._proc_holders(lock), key=lambda row: row["pid"]) == expected


def test_holder_text_names_the_longest_running_and_counts_the_rest():
    from claudlobby import git_update as updater
    rows = [updater._holder(None, "c", pid, running) for pid, running in
            ((1, 10), (2, 50), (3, 30), (4, 20), (5, 40))]
    assert updater._holder_text(rows) == ("c pid 2, running 50 s, c pid 5, running 40 s, "
                                          "c pid 3, running 30 s, and 2 more")
    assert updater._holder_text([updater._holder(None, "comm", 1, None)]) == "comm pid 1"
    assert updater._holder_text([updater._holder("u.service", "comm", 1, 5)]) == "u.service (comm pid 1, running 5 s)"


def test_waiting_text_adds_the_stays_down_sentence_only_at_the_cutover():
    from claudlobby import git_update as updater
    record, rows = {"request_id": "r1", "phase": "git"}, [updater._holder(None, "c", 1, 5)]
    sentence = "Whatever it stopped stays down until then."
    assert updater._waiting_text("/root", record, "cutover", 12.4, rows).endswith(sentence)
    drain = updater._waiting_text("/root", record, "drain", 12.4, rows)
    assert sentence not in drain and drain.endswith("nothing needs running.")
    token = "ghp_" + "A1b2C3d4" * 4
    named = updater._waiting_text("/root", record, "drain", 12.4, [updater._holder(token, "c", 1, 5)])
    assert token not in named and "by [redacted] (c pid 1, running 5 s)." in named


def test_the_record_keeps_a_holder_seen_at_any_scan_at_its_longest_running(update, holders, polls, monkeypatch):
    from claudlobby import git_update as updater
    installation, _, _, commit = update
    _, target = _runner_source(installation, commit)
    monkeypatch.setattr(updater, "_RUNTIME_SCAN", 0)
    answers = [[updater._holder("a", "c", 1, 1)],
               [updater._holder("a", "c", 1, 5), updater._holder("b", "c", 2, 1)], []]
    monkeypatch.setattr(updater, "_lock_holders", lambda lock: answers.pop(0) if answers else [])
    with UpdateStore(installation) as store:
        _, lock = _quiesced(installation, store, target)
        polls.at[3] = holders(lock).release
        result = updater.run_prepared_update(store)
        assert {(row["unit"], row["running_s"]) for row in result["runtime_waits"][0]["holders"]} == {
            ("a", 5), ("b", 1)}


def test_completed_candidate_cleanup_preserves_dirty_work_then_removes_owned_checkout(update):
    from claudlobby.git_update import cleanup_candidate
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        source = store.work / ("candidate-" + record["request_id"])
        _run(["git", "-C", installation.source, "worktree", "add", "--detach", source, target], store.root)
        record.update(phase="done", candidate_source=str(source))
        store.save(record)
        foreign = source / "foreign.txt"
        foreign.write_text("retain")
        with pytest.raises(UpdateError, match="changed"):
            cleanup_candidate(store)
        assert foreign.read_text() == "retain"
        foreign.unlink()
        assert cleanup_candidate(store)["candidate_cleaned"]
        assert not source.exists()
        listing = _run(["git", "-C", installation.source, "worktree", "list", "--porcelain"], store.root)
        assert str(source) not in listing


def test_retained_job_support_loads_canonical_owners_without_source_or_environment(update):
    from claudlobby import git_update as updater
    installation, _, _, commit = update
    root = Path(__file__).resolve().parents[1] / "claudlobby"
    shutil.copy2(root / "_runtime_scripts/supervisor.sh", installation.native / "supervisor.sh")
    (installation.source / "claudlobby/standalone/extra.py").write_text("VALUE = 42\n")
    before = commit("Current fixed native updater support")
    (installation.source / "templates/candidate.txt").write_text("next fixed support\n")
    target = commit("Target fixed native updater support")
    _run(["git", "-C", installation.source, "checkout", "--quiet", before], installation.data_root)
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record["phase"] = "quiesce"
        store.save(record)
        updater._prepare_job_support(store)
        installation.source.rename(installation.directory / "source-unavailable")
        jobs, independent, adapter = updater._retained_job(store)
        assert independent.data_root == installation.data_root
        package = Path(jobs.__file__).parent
        assert package == adapter.package.native.parent / "standalone"
        assert (package / "extra.py").read_text() == "VALUE = 42\n"
        assert jobs.__package__ + ".git_update" not in sys.modules
        assert hasattr(jobs, "verify_update_job_runner")
        from types import SimpleNamespace
        foreign = SimpleNamespace(directory=installation.directory,
                                  data_root=installation.data_root / "another-host")
        with pytest.raises(UpdateError, match="installation record differs"):
            jobs.update_job_definition(foreign, manager="Linux", domain="", install_directory=store.root)
        assert not installation.environment.exists()
        unexpected = package / "unexpected.py"
        unexpected.write_text("")
        with pytest.raises(UpdateError, match="support is incomplete"):
            updater._retained_job(store)
        unexpected.unlink()
        support = package / "extra.py"
        support.write_text("VALUE = 43")
        with pytest.raises(UpdateError, match="support changed"):
            updater._retained_job(store)


def _bound_native_job(store, state="inactive"):
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    record = store.load()
    directory = store.root / "native"
    directory.mkdir(exist_ok=True)
    job = SimpleNamespace(manager="Linux", target="example-updater.service",
                          source=store.installation.bin / "example-updater.service",
                          installed=directory / "example-updater.service", content=b"fixed native job")
    record.update(native_install_directory=str(directory), updater_job={
        "manager": job.manager, "target": job.target, "source": str(job.source),
        "installed": str(job.installed), "sha256": updater._digest(job.content)})
    store.save(record)
    jobs = SimpleNamespace(_definition=lambda *_args, **_kwargs: job,
        observe_update_job=lambda *_args, **_kwargs: {"target": job.target, "state": state})
    return jobs, job


@pytest.mark.parametrize("state", ["running", "starting", "inactive", "failed"])
def test_dispatch_reconciles_same_job_and_retains_original_request(update, monkeypatch, state):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record.update(phase="quiesce", job_dispatch={"state": "pending", "attempt": 1})
        store.save(record)
        jobs, job = _bound_native_job(store, state)
        monkeypatch.setattr(updater, "_retained_job", lambda _: (jobs, installation, object()))
        observed, dispatch = updater._dispatch_update_job(store)
        assert store.load()["request_id"] == record["request_id"]
        if state in {"running", "starting"}:
            assert observed["dispatch"] == "attached" and dispatch is None
            assert store.load()["job_dispatch"]["attempt"] == 1
        else:
            # Native inactivity permits resuming the same coordinator, whose
            # canonical operation reconciles original business-effect receipts.
            assert observed is None and dispatch[0] is jobs
            assert store.load()["job_dispatch"] == {"state": "pending", "attempt": 2}


def test_unknown_job_observation_does_not_dispatch_or_replace_receipt(update, monkeypatch):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record.update(phase="quiesce", job_dispatch={"state": "pending", "attempt": 1})
        store.save(record)
        jobs, _ = _bound_native_job(store)
        jobs.observe_update_job = lambda *_args, **_kwargs: (_ for _ in ()).throw(UpdateError("unknown native state"))
        monkeypatch.setattr(updater, "_retained_job", lambda _: (jobs, installation, object()))
        original = store.load()
        with pytest.raises(UpdateError, match="unknown native"):
            updater._dispatch_update_job(store)
        assert store.load() == original


def test_public_apply_authorizes_before_record_candidate_or_native_effects(update, monkeypatch):
    from claudlobby import git_update as updater
    installation, before, target, _ = update
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    calls = []
    def refused(_store, stage, **_kwargs):
        calls.append(stage)
        raise UpdateError("operator ancestry refused")
    monkeypatch.setattr(updater, "_application_stage", refused)
    monkeypatch.setattr(updater, "prepare_candidate_render", lambda *_args, **_kwargs: pytest.fail("candidate effect before authority"))
    with pytest.raises(UpdateError, match="operator ancestry"):
        updater.apply_or_continue(installation, target=target)
    assert calls == ["authorize"] and read_update(installation) is None
    assert installation.preflight() == before


def test_native_runner_checks_membership_before_operation_and_uses_waiting_lock(update, monkeypatch):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record.update(phase="quiesce", job_dispatch={"state": "pending", "attempt": 1})
        store.save(record)
        jobs, _ = _bound_native_job(store)
    jobs.verify_update_job_runner = lambda *_args, **_kwargs: (_ for _ in ()).throw(UpdateError("external native caller"))
    monkeypatch.setattr(updater, "_retained_job", lambda _: (jobs, installation, object()))
    monkeypatch.setattr(updater, "run_prepared_update", lambda *_: pytest.fail("external caller reached coordinator"))
    waits = []
    def store_factory(current, *, wait=False):
        waits.append(wait)
        return UpdateStore(current, wait=wait)
    monkeypatch.setattr(updater, "UpdateStore", store_factory)
    with pytest.raises(UpdateError, match="external native"):
        updater._run_native_update(installation)
    assert waits == [True]
    assert read_update(installation)["job_dispatch"]["state"] == "pending"


CHAT = "-1001234567890"
TOKEN = "8888888:AAAAAAAAAAAAAAAAAAAA"
# Every attempt is logged. A sender with no channel dir has no token (tg-post's exit 1);
# a refusal, the host's or one sender's, is the carrier's (exit 3).
TELEGRAM_STUB = """#!/bin/bash
printf '%s|%s\\n' "$TELEGRAM_GROUP_CHAT_ID" "$TELEGRAM_STATE_DIR" >> "$CLAUDLOBBY_ROOT/telegram-attempts"
[ -n "$TELEGRAM_STATE_DIR" ] && [ -d "$TELEGRAM_STATE_DIR" ] || exit 1
[ ! -e "$CLAUDLOBBY_ROOT/telegram-refuses" ] && [ ! -e "$TELEGRAM_STATE_DIR/refuses" ] || exit 3
printf '%s|%s|%s|%s\\n' "$TELEGRAM_GROUP_CHAT_ID" "$TELEGRAM_STATE_DIR" "${TELEGRAM_BOT_TOKEN:-<none>}" "$1" \\
    >> "$CLAUDLOBBY_ROOT/telegram-capture"
"""


def _notice_job(update, monkeypatch, restore, *, real_carrier=False, python=None, retained=False, damaged=(),
                units=("example.service",), consumers=None):
    """An update in phase restore whose job runs `restore` as the target's restore stage.

    The target checkout carries the real alert door (lib-common.sh and the
    supervisor.sh it sources) beside a tg-post.sh: a stub that records what it
    is handed, or the real one. The alert chat is a bot of another fleet's tree,
    as on a multi-fleet host, where a host job finds it. `python`, when given,
    replaces the environment's interpreter with that script. `retained` puts the
    same door in the previous release, whose quiet support retains it at
    quiesce, as a real update does (#2715); `damaged` names the door's scripts
    that the target breaks. `units` names its consumers.
    """
    from claudlobby import git_update as updater
    installation, before, _, commit = update
    repository = Path(__file__).resolve().parents[1]
    package = installation.source / "claudlobby"
    def door():
        for name in ("lib-common.sh", "supervisor.sh", "cli-context.sh", *(("tg-post.sh",) if real_carrier else ())):
            shutil.copy2(repository / "claudlobby/_runtime_scripts" / name, package / "_runtime_scripts" / name)
        # The Plane door, and what it needs to keep an event in the queue (#3529).
        for name in ("_runtime_scripts/plane-emit.sh", "_runtime_scripts/plane-socket-client.py", "plane/__init__.py",
                     "plane/capture_policy.py", "plane/registries.py", "plane/queue_names.py", "runtime_versions.py"):
            (package / name).parent.mkdir(exist_ok=True)
            shutil.copy2(repository / "claudlobby" / name, package / name)
        if not real_carrier:
            (package / "_runtime_scripts/tg-post.sh").write_text(TELEGRAM_STUB)
            (package / "_runtime_scripts/tg-post.sh").chmod(0o755)
    if retained:
        door()
        before = commit("Notice fixture previous release")
    shutil.copy2(repository / "claudlobby/git_update.py", package / "git_update.py")
    door()
    for name in damaged:
        (package / "_runtime_scripts" / name).write_text("exit 9 (\n")
    (package / "update_entry.py").write_text(
        "import pathlib,sys,time\n"
        "from .git_update import UpdateStore\n"
        "from .standalone.installation import read_installation\n"
        "def main(args):\n"
        "    directory,stage,fd,parent,request,*_=args\n"
        "    store=UpdateStore.from_parent(read_installation(pathlib.Path(directory)),fd=int(fd),\n"
        "                                  parent_pid=int(parent),request_id=request)\n"
        "    record=store.load()\n"
        f"    {restore}\n"
        "    store.save(record)\n"
        "    store.__exit__()\n"
        "    return 0\n")
    target = commit("Notice fixture target")
    _run(["git", "-C", installation.source, "checkout", "--quiet", before], installation.data_root)
    interpreter = installation.environment / "bin/python"
    interpreter.parent.mkdir(parents=True)
    if python is None:
        interpreter.symlink_to(Path(sys.executable).resolve())
    else:
        interpreter.write_text(python)
        interpreter.chmod(0o755)
    bot = installation.data_root / "local/example/runtime/bots/worker"
    bot.mkdir(parents=True)
    channel = installation.data_root / "channel"
    channel.mkdir()
    (channel / ".env").write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\n")
    (bot / "bot.conf").write_text(f'export TELEGRAM_BOT_HANDLE="worker"\n'
                                  f'export TELEGRAM_GROUP_CHAT_ID="{CHAT}"\n'
                                  f'export TELEGRAM_STATE_DIR="{channel}"\n')
    with UpdateStore(installation) as store:
        prepare(store, target, consumers=consumers or {unit: {"intent": {
            "installed": [{"path": str(installation.data_root / unit)}], "bot_binding": None}} for unit in units})
        if retained:
            record = store.load()
            record["phase"] = "quiesce"
            store.save(record)
            updater._prepare_quiet_support(store)
        _run(["git", "-C", installation.source, "checkout", "--quiet", target], installation.data_root)
        record = store.load()
        record.update(phase="restore", maintenance=False, config_committed=True,
                      job_dispatch={"state": "pending", "attempt": 1})
        store.save(record)
        jobs, _ = _bound_native_job(store)
    jobs.verify_update_job_runner = lambda *_args, **_kwargs: {"native_member": True}
    monkeypatch.setattr(updater, "_retained_job", lambda _: (jobs, installation, object()))
    # A short limit only for a stage that hangs: a busy computer can take seconds to start one.
    monkeypatch.setattr(updater, "_STAGE_TIMEOUT", 3 if HANG in restore else 60)
    monkeypatch.setattr(updater, "_STAGE_POLL", 0.05)
    monkeypatch.setenv("PLANE_EMIT_DISABLED", "0")  # no daemon: this root's own queue keeps its events
    (installation.source / ".git/info").mkdir(exist_ok=True)
    (installation.source / ".git/info/exclude").write_text("__pycache__/\n")  # as this repository's .gitignore says
    return installation, channel


def _events(installation):
    """The payloads waiting in the Plane's queue, oldest first."""
    queue = installation.data_root / "state/plane/staged"
    rows = [event for batch in sorted(queue.glob("*.batch")) for event in json.loads(batch.read_text())["events"]]
    assert all(row["fleet"] == "_host" and row["payload"]["event"] == "host_update_stopped" for row in rows)
    return [row["payload"]["data"]["data"] for row in rows]


def _posted(installation):
    capture = installation.data_root / "telegram-capture"
    return [line.split("|", 3) for line in capture.read_text().splitlines()] if capture.exists() else []


def test_schedule_pause_notice_groups_once_across_attempts_but_keeps_each_incident(update, monkeypatch):
    from claudlobby import git_update as updater
    rows = _progress_record()["consumers"]
    rows["second.timer"] = deepcopy(rows["sample.timer"])
    rows["idle.timer"] = deepcopy(rows["sample.timer"])
    rows["idle.timer"]["intent"]["restore_native"] = "disabled loaded inactive"
    installation, _ = _notice_job(update, monkeypatch, "", retained=True, damaged=("tg-post.sh",), consumers=rows)
    with UpdateStore(installation) as store:
        record = store.load()
        record.update(phase="quiesce", config_committed=False)
        updater.record_coverage(record, "fenced")
        store.save(record)

    def interrupted(store):
        record = store.load()
        attempt = record["job_dispatch"]["attempt"]
        if attempt == 1:
            for key in ("sample.timer", "second.timer", "sample.service", "idle.timer", "sample.timer"):
                updater.record_coverage(record, "pausing", key)
                record["quiet"][key] = {"identity": record["scope"][key], "evidence_sha256": SHA}
                updater.record_coverage(record, "quiet", key)
            store.save(record)
        if attempt == 3:
            record.update(phase="done", health_errors={"lead.service": "restore failed"})
            store.save(record)
            return
        raise UpdateError(f"incident {attempt}")

    monkeypatch.setattr(updater, "run_prepared_update", interrupted)
    refusal = installation.data_root / "telegram-refuses"
    refusal.touch()
    with pytest.raises(UpdateError, match="incident 1"):
        updater._run_native_update(installation)
    assert not _posted(installation)
    assert "carrier_accepted" not in read_update(installation)["schedule_pause_notice"]
    refusal.unlink()
    with UpdateStore(installation) as store:
        updater._dispatch_update_job(store)
    with pytest.raises(UpdateError, match="incident 2"):
        updater._run_native_update(installation)
    record = read_update(installation)
    notice = record["schedule_pause_notice"]
    assert notice["carrier_accepted"] is True and notice["count"] == 2
    assert (notice["request_id"], notice["reason"], notice["audience"]) == (
        record["request_id"], "scheduled_pause", "host")
    assert "schedule_pause_notice" not in updater.status_view(record)["update"]
    with UpdateStore(installation) as store:
        updater._dispatch_update_job(store)
    updater._run_native_update(installation)
    first, second = [row[-1] for row in _posted(installation)]
    assert "incident 2" in first and "planned pause for 2 schedules" in first and "sample.timer" not in first
    assert "lead (team studio) could not start: its service could not be put back" in second
    assert "planned pause" not in second
    assert "restore failed" not in second, "an error's own text stays in the record"
    assert all(f"host update continue --expected-request {record['request_id']}" in text for text in (first, second))
    with UpdateStore(installation) as store:
        record = store.load()
        record["health_errors"] = {}
        store.save(record)
        replacement = store.prepare(record["target"], request_id="00000000-0000-4000-8000-000000000002",
                                    config_fingerprint=SHA, scope=record["scope"])
        assert "schedule_pause_notice" not in replacement


def test_schedule_pause_notice_needs_exact_proof_and_never_replaces_a_failure(monkeypatch, capsys):
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    record = _progress_record()
    record["job_dispatch"]["state"] = "finished"
    record["runner_progress"]["outcome"] = record["job_outcome"] = {"attempt": 2, "at": 110, "result": "unfinished"}
    key = "sample.timer"
    record["quiet"] = {key: {"identity": record["scope"][key], "evidence_sha256": SHA}}
    monkeypatch.setattr(updater, "_point", lambda: {"at": 94, "monotonic": 4})
    updater.record_coverage(record, "fenced")
    monkeypatch.setattr(updater, "_point", lambda: {"at": 110, "monotonic": 20})
    updater.record_coverage(record, "pausing", key)
    updater.record_coverage(record, "quiet", key)
    texts = _notices(monkeypatch)
    store = SimpleNamespace(root="/root", installation=SimpleNamespace(native="/native"),
                            _runner_entry=updater._entry_identity(record))
    failure = UpdateError("real failure")
    for defect in (
        lambda r: r.pop("coverage"),
        lambda r: r.pop("job_outcome"),
        lambda r: r["coverage"].update(request_id="foreign"),
        lambda r: r["consumers"][key]["intent"].update(target="other.timer"),
        lambda r: r["quiet"][key].update(identity="a" * 64),
        lambda r: r["quiet"].clear(),
        lambda r: r["consumers"][key].update(stop="pending"),
        lambda r: r["coverage"]["units"][key].pop("pausing"),
        lambda r: r["coverage"]["units"][key]["quiet"].update(entry_seq=99),
        lambda r: r["coverage"]["units"][key]["quiet"].update(monotonic=1),
    ):
        changed = deepcopy(record)
        defect(changed)
        store.load = lambda: changed
        updater._notify_unfinished(store, failure)
        assert texts.pop() == updater._unfinished_text(store.root, changed, failure)
        assert "schedule_pause_notice" not in changed
    store.load = lambda: deepcopy(record)
    store.save = lambda _: (_ for _ in ()).throw(OSError("unavailable"))
    updater._notify_unfinished(store, failure)
    assert "real failure" in texts[0] and "planned pause for 1 schedule." in texts[0]
    assert "schedule pause notice was not recorded" in capsys.readouterr().err
    saved = []
    snapshots = iter((deepcopy(record), {**record, "stage_error": {"stage": "quiesce"}}))
    store.load, store.save = lambda: next(snapshots), saved.append
    updater._notify_unfinished(store, failure)
    assert not saved


def _attempts(installation):
    attempts = installation.data_root / "telegram-attempts"
    return [tuple(line.split("|", 1)) for line in attempts.read_text().splitlines()] if attempts.exists() else []


def _alert_bot(bots, name, chat):
    """A channel bot with an alert chat, and a sender of its own beside its fleet's bots."""
    channel = bots.parent / f"{name}-channel"
    channel.mkdir(parents=True)
    (channel / ".env").write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\n")
    (bots / name).mkdir(parents=True)
    (bots / name / "bot.conf").write_text(f'export TELEGRAM_BOT_HANDLE="{name}"\n'
                                          f'export TELEGRAM_GROUP_CHAT_ID="{chat}"\n'
                                          f'export TELEGRAM_STATE_DIR="{channel}"\n')
    return channel


HANG = 'print("restoring example.service", file=sys.stderr, flush=True); time.sleep(60)'


@pytest.mark.parametrize("ending", ["interrupted", "cannot_start", "health_error", "carrier_refused", "done"])
def test_an_update_job_that_ends_unfinished_tells_the_alert_chat_once(update, monkeypatch, capsys, ending):
    """#2702: the job posts one notice through Telegram when its run leaves the update unfinished.

    Every timer that would page someone is among what the update stopped, so
    the job itself tells the host's alert chat, as a host job's FLEET ALERT
    does. A run that finishes posts nothing, and a refused post never replaces
    the run's own outcome.
    """
    from claudlobby import git_update as updater
    restore = {"interrupted": HANG, "cannot_start": HANG, "carrier_refused": HANG,
               "health_error": 'record.update(phase="done", health_errors={"example.service": "unit failed to start"})',
               "done": 'record.update(phase="done")'}[ending]
    # A broken environment: the stage process cannot start at all.
    broken = "#!/nonexistent/interpreter\n" if ending == "cannot_start" else None
    installation, channel = _notice_job(update, monkeypatch, restore, python=broken)
    if ending == "carrier_refused":
        (installation.data_root / "telegram-refuses").touch()
    if ending in {"interrupted", "cannot_start", "carrier_refused"}:
        with pytest.raises(UpdateError, match="^application stage restore interrupted; continue the same operation$"):
            updater._run_native_update(installation)
    else:
        updater._run_native_update(installation)
    record = read_update(installation)
    assert record["job_dispatch"]["state"] == "finished"
    posted = _posted(installation)
    stderr = capsys.readouterr().err
    if ending == "done":
        assert posted == [] and "this update did not finish" not in stderr
        return
    if ending == "carrier_refused":
        assert posted == []
        assert "nobody was told that this update did not finish: failed: tg-post.sh exit 3" in stderr
        return
    assert len(posted) == 1
    chat, state, token, text = posted[0]
    # The pair resolve_alert_target found for a host-scoped alert; tg-post reads the token itself.
    assert (chat, state, token) == (CHAT, str(channel), "<none>")
    assert "posted that this update did not finish (scan:bot:worker)" in stderr
    again = f"claudlobby host update continue --expected-request {record['request_id']} from a shell outside any bot session."
    if ending == "health_error":  # it did finish, with a unit down: that comes first (#2737)
        assert text == ("FLEET ALERT: The service example of this computer could not start: its service could not be put "
                        f"back. Everything else is back, with its checks and alerts. Put that right, then run: {again} "
                        f"Every detail: claudlobby host update status --full (root {installation.data_root}).")
        assert "The service example of this computer could not start" in stderr, "the run's own last line says it too"
        return
    assert text.startswith(f"FLEET ALERT: host update {record['request_id']} did not finish "
                           f"(root {installation.data_root}, phase {record['phase']}): ")
    assert text.endswith(f"read claudlobby host update status, then run {again}")
    if ending == "interrupted":
        assert record["stage_error"] == {"stage": "restore", "detail":
            "restoring example.service\ninterrupted: no unit finished within 3 s; the stage process was stopped"}
        assert ("application stage restore interrupted; continue the same operation "
                "(interrupted: no unit finished within 3 s; the stage process was stopped)") in text
    else:
        assert record["stage_error"]["stage"] == "restore"
        assert record["stage_error"]["detail"].startswith("interrupted: the stage process could not run: ")
        assert ("application stage restore interrupted; continue the same operation "
                "(interrupted: the stage process could not run: ") in text


def _lines(*lines):
    """Statements for `_notice_job`'s restore slot: the later lines sit at the entry's own indent."""
    return "\n    ".join(lines)


def _each_unit(field, value, pause, *more):
    return _lines('for unit in sorted(record["consumers"]):',
                  f'    record["consumers"][unit][{field!r}] = {value!r}', '    store.save(record)',
                  f'    time.sleep({pause})', *more)


UNITS = ("example.service", "b.service", "c.service")


def test_a_restore_that_keeps_finishing_units_runs_past_the_stage_limit(update, monkeypatch):
    """#2734: the limit is time without a finished unit; 3 s of work under a 2.5 s limit is healthy."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, _each_unit("restore", "done", 1.0, 'record.update(phase="done")'),
                                  units=UNITS)
    monkeypatch.setattr(updater, "_STAGE_TIMEOUT", 2.5)
    updater._run_native_update(installation)
    record = read_update(installation)
    assert record["phase"] == "done" and "stage_error" not in record


def test_a_quiesce_that_keeps_stopping_units_runs_past_the_stage_limit(update, monkeypatch):
    """#2734: quiesce counts finished units too, by its own field."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, _each_unit("stop", "done", 1.0), units=UNITS)
    monkeypatch.setattr(updater, "_STAGE_TIMEOUT", 2.5)
    with UpdateStore(installation) as store:
        updater._application_stage(store, "quiesce")
        assert "stage_error" not in store.load()


def test_a_restore_failing_one_unit_again_and_again_is_stopped_at_the_limit(update, monkeypatch, tmp_path):
    """#2737: a unit that failed counts once a run, so neither its next failure nor a save is progress (#2734)."""
    from claudlobby import git_update as updater
    reached = tmp_path / "reached-the-end"
    restore = _lines("from .git_update import this_run",
                     'unit = sorted(record["consumers"])[0]',
                     "for _again in range(60):",
                     '    record["consumers"][unit].update(restore="pending", restore_error="unit failed", tried=this_run(record))',
                     "    store.save(record)",
                     "    time.sleep(0.2)",
                     f"pathlib.Path({str(reached)!r}).touch()")
    installation, _ = _notice_job(update, monkeypatch, restore, units=UNITS)
    monkeypatch.setattr(updater, "_STAGE_TIMEOUT", 1.5)
    with pytest.raises(UpdateError, match="^application stage restore interrupted; continue the same operation$"):
        updater._run_native_update(installation)
    detail = read_update(installation)["stage_error"]["detail"]
    assert detail.endswith("interrupted: no unit finished within 1.5 s; the stage process was stopped")
    assert not reached.exists()


def _limit_starts_at(monkeypatch, ready):
    """A stage's limit counts from the moment its process has made `ready`, however slowly this computer started it.
    Returns that moment, in a list."""
    at = []
    class Started(subprocess.Popen):
        def __init__(self, command, **options):
            super().__init__(command, **options)
            if Path(command[0]).name.startswith("python"):
                until = time.monotonic() + 60
                while not ready.exists() and time.monotonic() < until:
                    time.sleep(0.01)
                at.append(time.monotonic())
    monkeypatch.setattr(subprocess, "Popen", Started)
    return at


def test_a_hanging_stage_is_stopped_at_the_limit_with_what_it_wrote(update, monkeypatch, tmp_path):
    """#2734: the timeout carries the stage limit, not the poll, and the process is gone."""
    from claudlobby import git_update as updater
    monkeypatch.setattr(updater, "_STAGE_POLL", 0.05)
    monkeypatch.setattr(updater, "_STAGE_TIMEOUT", 1.5)
    pidfile = tmp_path / "pid"
    script = ("import os,sys,time\n"
              "sys.stderr.write('restoring example.service\\n'); sys.stderr.flush()\n"
              f"with open({str(tmp_path / 'pid.new')!r},'w') as new: new.write(str(os.getpid()))\n"
              f"os.rename(new.name, {str(pidfile)!r})\n"
              "time.sleep(30)\n")
    installation = update[0]
    started = _limit_starts_at(monkeypatch, pidfile)
    with UpdateStore(installation) as store:
        with pytest.raises(subprocess.TimeoutExpired) as raised:
            updater._run_stage(store, "restore", [sys.executable, "-c", script])
    assert time.monotonic() - started[0] < 10
    assert raised.value.timeout == updater._STAGE_TIMEOUT
    errors = raised.value.stderr
    assert "restoring example.service" in (errors.decode() if isinstance(errors, bytes) else errors)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


def test_an_ended_run_waits_for_a_stuck_stage_no_longer_than_its_limit(update, monkeypatch, tmp_path):
    """#3529: a stage finishes its unit first, but one that never does must not hold the lock and the alert back."""
    import signal
    import threading
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, _lines(
        "import signal", "signal.signal(signal.SIGTERM, signal.SIG_IGN)",
        f"pathlib.Path({str(tmp_path / 'stuck')!r}).touch()", "time.sleep(90)"))
    monkeypatch.setattr(updater, "_STAGE_TIMEOUT", 3)
    began = _limit_starts_at(monkeypatch, tmp_path / "stuck")

    def person():
        until = time.monotonic() + 90
        while not began and time.monotonic() < until:
            time.sleep(0.05)
        for _ in range(2):  # a second one does not lift the limit
            time.sleep(0.5)
            os.kill(os.getpid(), signal.SIGTERM)
    previous = signal.signal(signal.SIGTERM, lambda *_: None)  # a late signal must not end the test run itself
    asked = threading.Thread(target=person)
    asked.start()
    try:
        with pytest.raises(SystemExit) as ended:
            updater._run_native_update(installation)
    finally:
        asked.join()
        signal.signal(signal.SIGTERM, previous)
    assert ended.value.code == 143 and 2.9 < time.monotonic() - began[0] < 45
    assert "the run was ended from outside (SIGTERM)" in read_update(installation)["stage_error"]["detail"]
    assert len(_posted(installation)) == 1
    with UpdateStore(installation):  # the lock is free
        pass


def test_a_stage_without_units_keeps_a_plain_limit(update, monkeypatch):
    """#2734: no unit to finish, so no look at the record resets the limit."""
    from claudlobby import git_update as updater
    monkeypatch.setattr(updater, "_STAGE_POLL", 0.05)
    monkeypatch.setattr(updater, "_STAGE_TIMEOUT", 1)
    started = time.monotonic()
    with UpdateStore(update[0]) as store:
        with pytest.raises(subprocess.TimeoutExpired) as raised:
            updater._run_stage(store, "render", [sys.executable, "-c", "import time; time.sleep(10)"])
    assert time.monotonic() - started < 5
    assert updater._interruption(raised.value, "render") == \
        "interrupted: no result within 1 s; the stage process was stopped"
    assert updater._interruption(raised.value, "restore") == \
        "interrupted: no unit finished within 1 s; the stage process was stopped"


@pytest.mark.parametrize("call, said", [
    ("read_update(installation)", "UpdateError: current update record cannot be read"),
    ("_check_maintenance(installation)", "InstallationError: maintenance record cannot be verified"),
])
def test_an_update_record_that_is_no_plain_file_is_refused_at_once(update, call, said):
    """The record is read as a plain file: a named pipe with no writer never makes its reader wait."""
    from claudlobby.standalone.installation import _check_maintenance
    installation = update[0]
    assert read_update(installation) is None and _check_maintenance(installation) is None  # no record yet
    record = installation.data_root / "state/update.json"
    record.parent.mkdir(exist_ok=True)
    os.mkfifo(record)
    answer = subprocess.run([sys.executable, "-c", "import sys\nfrom pathlib import Path\n"
        "from claudlobby.git_update import read_update\n"
        "from claudlobby.standalone.installation import _check_maintenance, read_installation\n"
        "installation = read_installation(Path(sys.argv[1]))\n"
        f"try: {call}\nexcept ValueError as exc: print(f'{{type(exc).__name__}}: {{exc}}')", str(installation.directory)],
        capture_output=True, text=True, timeout=30)
    assert answer.stdout.strip() == said, answer.stderr


def test_an_unreadable_record_counts_no_units_and_stops_nothing(update, monkeypatch, tmp_path):
    """#2734: no news is not bad news; the stage runs on while the record cannot be read."""
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    monkeypatch.setattr(updater, "_STAGE_POLL", 0.05)
    monkeypatch.setattr(updater, "_STAGE_TIMEOUT", 3)
    with UpdateStore(installation) as store:
        prepare(store, target)
        path = installation.data_root / "state/update.json"
        good = path.read_bytes()
        path.write_bytes(b"{not json")
        try:
            assert updater._finished_units(store, "restore") == 0
        finally:
            path.write_bytes(good)
        odd = store.load()
        for consumers in (None, {"example.service": "done"}):  # consumers nothing validates
            odd["consumers"] = consumers
            store.save(odd)
            assert updater._finished_units(store, "restore") == 0
        path.write_bytes(good)
        script = ("import pathlib,time\n"
                  f"path=pathlib.Path({str(path)!r}); good=path.read_bytes()\n"
                  "path.write_bytes(b'{not json'); time.sleep(0.6); path.write_bytes(good)\n")
        result = updater._run_stage(store, "restore", [sys.executable, "-c", script])
        assert result.returncode == 0 and path.read_bytes() == good


def test_a_stage_that_exits_nonzero_hands_its_text_to_the_refusal_path(update, monkeypatch):
    """#2734: the pipes still reach the caller as text, and a refusal keeps the stage's stderr."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, 'sys.exit("restore refused unit")')
    with UpdateStore(installation) as store:
        result = updater._run_stage(store, "render", [sys.executable, "-c",
                                    "import sys; print('out'); print('err', file=sys.stderr); sys.exit(6)"])
        assert (result.returncode, result.stdout, result.stderr) == (6, "out\n", "err\n")
        with pytest.raises(UpdateError, match="^application stage restore refused; continue the retained operation$"):
            updater._application_stage(store, "restore")
        assert store.load()["stage_error"] == {"stage": "restore", "detail": "restore refused unit\n"}


def test_the_notice_rides_the_real_tg_post_under_the_jobs_own_environment(update, monkeypatch, capsys, tmp_path):
    """#2702: the real carrier works from the job's constructed environment, token read from its file."""
    from claudlobby import git_update as updater
    installation, channel = _notice_job(update, monkeypatch, HANG, real_carrier=True)
    fake = tmp_path / "fake-bin"
    fake.mkdir()
    (fake / "curl").write_text(
        "#!/bin/bash\n"
        "while [ $# -gt 0 ]; do\n"
        '  case "$1" in\n'
        '    --config) cat "$2" >> "$CLAUDLOBBY_ROOT/curl-capture"; shift 2 ;;\n'
        '    -d|--data-urlencode) printf "%s\\n" "$2" >> "$CLAUDLOBBY_ROOT/curl-capture"; shift 2 ;;\n'
        "    *) shift ;;\n"
        "  esac\n"
        "done\n"
        "printf '%s' '{\"ok\":true,\"result\":{\"message_id\":42}}'\n")
    (fake / "curl").chmod(0o755)
    monkeypatch.setattr(updater, "_NOTICE_PATH", f"{fake}:{updater._NOTICE_PATH}")
    with pytest.raises(UpdateError, match="restore interrupted"):
        updater._run_native_update(installation)
    sent = (installation.data_root / "curl-capture").read_text()
    assert f"https://api.telegram.org/bot{TOKEN}/sendMessage" in sent
    assert f"chat_id={CHAT}" in sent
    assert "text=FLEET ALERT: host update " in sent and "restore interrupted" in sent
    assert "posted that this update did not finish (scan:bot:worker)" in capsys.readouterr().err


FINISHED_UNHEALTHY = 'record.update(phase="done", health_errors={"example.service": "unit failed to start"})'


def test_the_notice_walks_on_to_the_next_alert_recipient_until_one_accepts(update, monkeypatch, capsys):
    """#2715: a recipient that refuses does not end the notice.

    The resolver's pair is tried first: a bot whose conf was cut mid-write, with
    a stray quote in its chat and no sender. The worker's sender refuses at the
    carrier. The next bot with an alert chat, in the resolver's own order, takes it.
    """
    from claudlobby import git_update as updater
    installation, channel = _notice_job(update, monkeypatch, FINISHED_UNHEALTHY)
    bots = installation.data_root / "local/example/runtime/bots"
    (bots / "alpha").mkdir()
    (bots / "alpha/bot.conf").write_text(f'export TELEGRAM_BOT_HANDLE="alpha"\nexport TELEGRAM_GROUP_CHAT_ID="{CHAT}')
    (channel / "refuses").touch()
    sender = _alert_bot(bots, "zeta", CHAT)
    updater._run_native_update(installation)
    assert _attempts(installation) == [(f'"{CHAT}', ""), (CHAT, str(channel)), (CHAT, str(sender))]
    posted = _posted(installation)
    assert len(posted) == 1 and posted[0][:3] == [CHAT, str(sender), "<none>"]
    assert "posted that this update did not finish (scan:bot:zeta, after 2 refused)" in capsys.readouterr().err


def test_the_notice_tries_each_alert_recipient_once_in_the_resolvers_own_order(update, monkeypatch, capsys, tmp_path):
    """#2715: the walk is resolve_alert_target's own, not a second copy of it.

    Every recipient refuses. The notice tries each pair once, in the order the
    resolver itself gives when each bot it picks loses its chat in turn: the
    root's bots, then each fleet's, a nested fleet's last.
    """
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, FINISHED_UNHEALTHY)
    root = installation.data_root
    (root / "telegram-refuses").touch()
    _alert_bot(root / "runtime/bots", "root-bot", CHAT)
    (root / "local/alpha/runtime/bots/no-chat").mkdir(parents=True)
    _alert_bot(root / "local/alpha/runtime/bots", "alpha-bot", "-1009999999999")
    _alert_bot(root / "local/system/inner/runtime/bots", "nested-bot", CHAT)
    updater._run_native_update(installation)
    attempts = _attempts(installation)
    assert len(attempts) == len(set(attempts)) == 4
    assert "nobody was told that this update did not finish: failed: tg-post.sh exit 3, the last of 4 recipients" \
        in capsys.readouterr().err
    script = ('. "$1/lib-common.sh" >/dev/null 2>&1 || exit 9; resolve_alert_target "$2" any >/dev/null 2>&1; '
              'printf "%s|%s" "${_alert_chat_id:-}" "${_alert_state_dir:-}"')
    environment = {"PATH": updater._NOTICE_PATH, "LC_ALL": "C", "HOME": str(Path.home()), "TMPDIR": str(tmp_path),
                   "CLAUDLOBBY_ROOT": str(root), "PLANE_EMIT_DISABLED": "1"}
    resolved = []
    while True:
        pick = subprocess.run(["/bin/bash", "-c", script, "resolve", str(installation.native), str(root / "runtime/bots")],
                              env=environment, capture_output=True, text=True, check=True).stdout
        if pick == "|":
            break
        resolved.append(tuple(pick.split("|", 1)))
        confs = [conf for conf in root.glob("**/runtime/bots/*/bot.conf")
                 if f'TELEGRAM_STATE_DIR="{resolved[-1][1]}"' in conf.read_text()]
        assert len(confs) == 1 and len(resolved) <= 4
        confs[0].write_text("".join(line for line in confs[0].read_text().splitlines(keepends=True)
                                    if "TELEGRAM_GROUP_CHAT_ID" not in line))
    assert attempts == resolved


def test_the_notice_runs_the_alert_door_retained_before_the_cutover(update, monkeypatch, capsys):
    """#2715: the scripts a failed update installed are not the ones that tell someone.

    The previous release's lib-common.sh, cli-context.sh and tg-post.sh are
    retained beside the quiet support at quiesce. The target breaks two of them,
    and the notice still goes out, through the retained copies.
    """
    from claudlobby import git_update as updater
    installation, channel = _notice_job(update, monkeypatch, FINISHED_UNHEALTHY, retained=True,
                                        damaged=("lib-common.sh", "tg-post.sh"))
    record = read_update(installation)
    retained = installation.data_root / "state/update-work" / ("quiet-" + record["request_id"]) / "_runtime_scripts"
    assert set(record["notice_support"]) == {"lib-common.sh", "cli-context.sh", "tg-post.sh"}
    for name, digest in record["notice_support"].items():
        assert updater._digest((retained / name).read_bytes()) == digest
    updater._run_native_update(installation)
    posted = _posted(installation)
    assert len(posted) == 1 and posted[0][:2] == [CHAT, str(channel)]
    assert "posted that this update did not finish (scan:bot:worker)" in capsys.readouterr().err


def test_the_notice_never_runs_a_retained_alert_door_that_changed(update, monkeypatch, capsys):
    """#2715: a retained copy that no longer matches its digest is not run; the live door is, and the job says so."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, FINISHED_UNHEALTHY, retained=True)
    record = read_update(installation)
    retained = installation.data_root / "state/update-work" / ("quiet-" + record["request_id"]) / "_runtime_scripts" / "tg-post.sh"
    retained.write_text("#!/bin/bash\nexit 0\n")  # it would claim a post it never made
    updater._run_native_update(installation)
    assert len(_posted(installation)) == 1
    assert ("posted that this update did not finish (scan:bot:worker; its retained alert scripts changed, "
            "so the live checkout's ran)") in capsys.readouterr().err


def test_quiet_support_never_waits_for_an_alert_door_the_previous_release_lacks(update):
    """#2715: retaining the alert door is best effort; without it the update goes on, and the notice runs the live one."""
    from claudlobby import git_update as updater
    installation, _, _, commit = update
    package = installation.source / "claudlobby"
    (package / "_runtime_scripts/supervisor.sh").write_text("svc_activation_quiet() { return 3; }\n")
    before = commit("Previous release without an alert door")
    (installation.source / "templates/candidate.txt").write_text("next release\n")
    target = commit("Target")
    _run(["git", "-C", installation.source, "checkout", "--quiet", before], installation.data_root)
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record["phase"] = "quiesce"
        store.save(record)
        updater._prepare_quiet_support(store)
        record = store.load()
        assert set(record["quiet_support"]) == {"supervisor.sh", "standalone"}
        assert "supervisor_systemd.py" in record["quiet_support"]["standalone"]
        assert "notice_support" not in record
        assert updater._notice_door(store, record) == (installation.native, None)


REFUSALS = {
    "retained_support": "retained independent updater support changed",
    "bound_job": "native updater differs from retained operation binding/domain",
    "dispatch_intent": "native updater lacks its original dispatch intent",
    "membership": "updater caller is external to its exact native job or membership is unknown",
    "binding": "independent native job has no retained binding",
}


@pytest.mark.parametrize("refusal", sorted(REFUSALS))
def test_a_job_run_refused_before_the_update_tells_the_alert_chat_unless_it_may_not_be_the_job(
        update, monkeypatch, capsys, refusal):
    """#2715: a refusal that leaves the update unfinished is told, as a run that ends is.

    A run refused for its retained support, its bound unit or its dispatch intent
    posts one notice naming the refusal. A process that has not shown it is the
    job (no binding, or membership refused or unknown) may be a hand-run `_run`
    that took the lock while the job waits for it: it posts nothing, and the job
    reports its own run. No refused run enters the dispatch.
    """
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, 'record.update(phase="done")')
    message = REFUSALS[refusal]
    def refuse(*_args, **_kwargs):
        raise UpdateError(message)
    if refusal == "retained_support":
        monkeypatch.setattr(updater, "_retained_job", refuse)
    elif refusal == "bound_job":
        monkeypatch.setattr(updater, "_check_bound_job", refuse)
    elif refusal == "membership":
        updater._retained_job(None)[0].verify_update_job_runner = refuse
    else:
        with UpdateStore(installation) as store:
            record = store.load()
            record.pop("job_dispatch" if refusal == "dispatch_intent" else "updater_job")
            store.save(record)
    with pytest.raises(UpdateError, match=f"^{re.escape(message)}$"):
        updater._run_native_update(installation)
    record = read_update(installation)
    assert record["phase"] == "restore"
    assert record.get("job_dispatch") == (None if refusal == "dispatch_intent" else {"state": "pending", "attempt": 1})
    # Only a process that has shown it is the job records an outcome, and only for
    # a dispatch: a refusal before membership may be a hand-run `_run`.
    assert record.get("job_outcome") == ({"attempt": 1, "at": record["job_outcome"]["at"], "result": "refused"}
                                         if refusal == "bound_job" else None)
    posted, stderr = _posted(installation), capsys.readouterr().err
    if refusal in {"membership", "binding"}:
        assert posted == [] and "did not finish" not in stderr
        assert "stage_error" not in record and _events(installation) == []
        return
    event, = _events(installation)
    assert event["reason"] == updater.stopped_view(record)["message"] and message in event["reason"]
    # The refusal is kept with the phase it was in, though it entered nothing (#3529).
    assert record["stage_error"]["stage"] == "restore" and record["stage_error"]["detail"].startswith(message)
    assert len(posted) == 1
    assert posted[0][3].startswith(f"FLEET ALERT: host update {record['request_id']} did not finish "
                                   f"(root {installation.data_root}, phase restore): {message}. ")
    assert "posted that this update did not finish (scan:bot:worker)" in stderr


def _saves(monkeypatch):
    """Every record this process saves, in order."""
    saved, original = [], UpdateStore.save
    def save(store, record):
        original(store, record)
        saved.append(deepcopy(record))
    monkeypatch.setattr(UpdateStore, "save", save)
    return saved


@pytest.mark.parametrize("ending", ["done", "health_error", "stage_refused", "refused_before_entering", "not_the_job"])
def test_an_update_job_records_how_its_run_ended_in_one_write(update, monkeypatch, ending):
    """The job's outcome and its finished dispatch are one save, the last it makes.

    A run refused before it entered the update records `refused` against the
    dispatch it was given, which stays pending; a process that has not shown it
    is the job records nothing.
    """
    from claudlobby import git_update as updater
    restore = {"done": 'record.update(phase="done")', "health_error": FINISHED_UNHEALTHY,
               "stage_refused": 'print("restore refused", file=sys.stderr); raise SystemExit(6)'}.get(
                   ending, 'record.update(phase="done")')
    installation, _ = _notice_job(update, monkeypatch, restore)
    monkeypatch.setattr(updater, "_epoch", lambda: 1_800_000_000)
    if ending == "refused_before_entering":
        monkeypatch.setattr(updater, "_check_bound_job", lambda *_a: (_ for _ in ()).throw(UpdateError("bound job")))
    elif ending == "not_the_job":
        updater._retained_job(None)[0].verify_update_job_runner = (
            lambda *_a, **_k: (_ for _ in ()).throw(UpdateError("external")))
    saved = _saves(monkeypatch)
    if ending in {"done", "health_error"}:
        updater._run_native_update(installation)
    else:
        with pytest.raises(UpdateError):
            updater._run_native_update(installation)
    record = read_update(installation)
    if ending == "not_the_job":
        assert saved == [] and "job_outcome" not in record and record["job_dispatch"]["state"] == "pending"
        return
    result = {"done": "finished", "health_error": "finished", "stage_refused": "unfinished",
              "refused_before_entering": "refused"}[ending]
    assert record["job_outcome"] == {"attempt": 1, "at": 1_800_000_000, "result": result}
    assert saved[-1] == record and [save for save in saved if "job_outcome" in save] == [record]
    if ending == "refused_before_entering":
        assert record["job_dispatch"] == {"state": "pending", "attempt": 1} and "job_clock" not in record
        return
    assert record["job_dispatch"]["state"] == "finished"
    assert [save["job_dispatch"]["state"] for save in saved].count("finished") == 1
    assert record["job_clock"] == {"entered_at": 1_800_000_000}


def test_a_run_again_on_the_same_dispatch_drops_the_outcome_before_it(update, monkeypatch, tmp_path):
    """A job started again on a dispatch that already finished is a new run: the
    earlier `unfinished` no longer speaks once it enters, and its own end does."""
    from claudlobby import git_update as updater
    seen = tmp_path / "outcome-seen-by-stage"
    installation, _ = _notice_job(update, monkeypatch, _lines(
        f'pathlib.Path({str(seen)!r}).write_text(str("job_outcome" in record))', 'record.update(phase="done")'))
    with UpdateStore(installation) as store:
        record = store.load()
        record.update(job_dispatch={"state": "finished", "attempt": 1},
                      job_outcome={"attempt": 1, "at": 5, "result": "unfinished"})
        store.save(record)
    monkeypatch.setattr(updater, "_epoch", lambda: 1_800_000_000)
    updater._run_native_update(installation)
    assert seen.read_text() == "False"
    assert read_update(installation)["job_outcome"] == {"attempt": 1, "at": 1_800_000_000, "result": "finished"}


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
def test_a_run_cut_short_records_unfinished(update, monkeypatch, capsys, interruption):
    """A run that did not return is never `finished`, whatever stopped it, and the interruption goes on unchanged."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, 'record.update(phase="done")')
    def cut(_store):
        raise interruption()
    monkeypatch.setattr(updater, "run_prepared_update", cut)
    with pytest.raises(interruption):
        updater._run_native_update(installation)
    record = read_update(installation)
    assert record["job_dispatch"]["state"] == "finished" and record["job_outcome"]["result"] == "unfinished"
    assert len(_posted(installation)) == 1


def test_a_run_that_returns_but_cannot_save_its_outcome_still_tells_and_raises(update, monkeypatch, capsys):
    """The notice sits inside the inner finally: a returned run whose save fails still posts, then raises."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, FINISHED_UNHEALTHY)
    original = UpdateStore.save
    def save(store, record):
        if "job_outcome" in record:
            raise OSError("the disk is full")
        original(store, record)
    monkeypatch.setattr(UpdateStore, "save", save)
    with pytest.raises(OSError, match="the disk is full"):
        updater._run_native_update(installation)
    record = read_update(installation)
    assert "job_outcome" not in record and record["job_dispatch"]["state"] == "entered"
    (posted,), (event,) = _posted(installation), _events(installation)
    for words in (posted[3], event["reason"]):
        assert "The service example of this computer could not start" in words
    assert "this run's outcome was not recorded: OSError" in capsys.readouterr().err


@pytest.mark.parametrize("ending", ["stage_refused", "refused_before_entering"])
def test_the_notice_is_sent_when_the_outcome_cannot_be_saved(update, monkeypatch, capsys, ending):
    """A save of the outcome that fails never stops the notice, nor replaces the run's own error."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, 'print("restore refused", file=sys.stderr); raise SystemExit(6)')
    message = "application stage restore refused; continue the retained operation"
    if ending == "refused_before_entering":
        message = "bound job refused"
        monkeypatch.setattr(updater, "_check_bound_job", lambda *_a: (_ for _ in ()).throw(UpdateError(message)))
    original = UpdateStore.save
    def save(store, record):
        if "job_outcome" in record or record["job_dispatch"]["state"] == "finished":
            raise OSError("the disk is full")
        original(store, record)
    monkeypatch.setattr(UpdateStore, "save", save)
    with pytest.raises(UpdateError, match=f"^{re.escape(message)}$"):
        updater._run_native_update(installation)
    record = read_update(installation)
    assert "job_outcome" not in record
    assert record["job_dispatch"]["state"] == ("pending" if ending == "refused_before_entering" else "entered")
    (posted,) = _posted(installation)
    assert posted[3].startswith(f"FLEET ALERT: host update {record['request_id']} did not finish ")
    stderr = capsys.readouterr().err
    # The reason the record could not take is told where it still can be (#3529).
    assert f"this run's outcome was not recorded: OSError; it stopped for: {message}" in stderr
    assert "posted that this update did not finish" in stderr


@pytest.mark.parametrize("lost", ['sys.exit("lost")', "time.sleep(300)"], ids=["exited", "stopped"])
def test_a_restore_that_finished_the_update_leaves_no_error_when_its_reply_is_lost(
        update, monkeypatch, capsys, tmp_path, lost):
    """#3529: kept, that error stayed for good, for `continue` then finds nothing pending."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, _lines(
        'for row in record["consumers"].values(): row["restore"]="done"',
        'record.update(phase="done", health_errors={})', "store.save(record)",
        f"pathlib.Path({str(tmp_path / 'saved')!r}).touch()", lost))
    monkeypatch.setattr(updater, "_STAGE_TIMEOUT", 1)
    _limit_starts_at(monkeypatch, tmp_path / "saved")
    assert updater._run_native_update(installation)["phase"] == "done"
    record = read_update(installation)
    assert updater.healthy_done(record) and record["job_outcome"]["result"] == "finished"
    assert "stage_error" not in record and _posted(installation) == []
    assert "claudlobby update: the restore stage finished the update, then " in capsys.readouterr().err


def test_a_restore_that_left_a_unit_down_keeps_its_error(update, monkeypatch):
    """The other side: done with a health error is still pending, so `continue` can clear the error."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, _lines(
        'record.update(phase="done", health_errors={"example.service": "not ready"})',
        "store.save(record)", 'sys.exit("lost")'))
    with pytest.raises(UpdateError, match="application stage restore refused"):
        updater._run_native_update(installation)
    record = read_update(installation)
    assert record["phase"] == "done" and record["stage_error"] == {"stage": "restore", "detail": "lost\n"}


def test_a_stages_reason_outlives_a_failed_save_of_it(update, monkeypatch, capsys):
    """#3529: the save fails once. The stage's own failure still ends the run, and its last words stay."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, 'sys.exit("the unit file changed")')
    save, failed = UpdateStore.save, []
    def once(store, record):
        if "stage_error" in record and not failed:
            failed.append(record["stage_error"]["stage"])
            raise OSError(28, "No space left on device")
        return save(store, record)
    monkeypatch.setattr(UpdateStore, "save", once)
    with pytest.raises(UpdateError, match="application stage restore refused"):
        updater._run_native_update(installation)
    assert failed == ["restore"]
    assert ("why stage restore stopped was not recorded: OSError; it stopped for: the unit file changed"
            in capsys.readouterr().err)
    assert "exited 1: the unit file changed" in read_update(installation)["stage_error"]["detail"]


@pytest.mark.parametrize("rows, said", [
    ([("running", "done", None), ("running", "done", "files")], "The team is stopped"),
    ([("running", "done", None), ("running", "done", "done")], "1 of 2 bots are stopped"),
    ([("running", "done", None), ("stopped", "done", None)], "The team is stopped"),  # the second never ran
    ([("running", "done", "pending"), ("running", "done", "pending")],
     "2 of 2 bots were told to start, and nobody has looked yet whether they run"),
    ([("running", "done", None), ("running", "done", "pending"), ("running", "done", "done")],
     "1 of 3 bots are stopped. 1 of 3 bots were told to start, and nobody has looked yet whether they run"),
    ([("running", "done", "failed"), ("running", "done", "done")], "1 of 2 bots are stopped"),  # asked for, and not ready
    ([("running", "done", "done"), ("running", "done", "done")], ""),
    ([("running", None, None)], ""),
], ids=["all", "some", "one-was-paused", "all-asked", "some-of-each", "asked-and-failed", "back", "before-the-stop"])
def test_an_update_that_holds_bots_stopped_says_so_and_what_starts_them(rows, said):
    """#3529: in status after a refusal and after a killed run, and in the notice."""
    from claudlobby import git_update as updater
    record = _progress_record()
    record["consumers"] = {f"bot-{index}": {
        "intent": {"bot_binding": ["/data/bot", "bot", "/data"], "disposition": disposition},
        **{key: value for key, value in (("stop", stop), ("restore", restore)) if value},
        **({"restore": "pending", "restore_error": "it did not report ready"} if restore == "failed" else {})}
        for index, (disposition, stop, restore) in enumerate(rows)}
    record["consumers"]["example.timer"] = {"intent": {"bot_binding": None, "disposition": "resident"}, "stop": "done"}
    end = f"{said}: claudlobby host update continue finishes the update and starts what it stopped."
    killed = updater._ended_silently(record)["message"]
    record["stage_error"] = {"stage": "quiet", "detail": "KeyError: 'scope' (at _head:1)"}
    refused = updater.stopped_view(record)["message"]
    notice = updater._unfinished_text("/data", record, UpdateError("refused"))
    if said:
        assert killed.endswith(f"could save one. {end}") and refused.endswith(f"(at _head:1). {end}")
        assert f": refused. {said}. Whatever it stopped and has not restored stays down: " in notice
    else:
        assert "stopped:" not in killed + refused and ": refused. Whatever it stopped" in notice
    long = updater._long_command_text("/data", {**record, "updater_job": {"manager": "Linux", "target": "a.service"}},
                                      "git", 900, True)
    assert "run until then" not in long and all(words in long for words in said.split(". ") if words)


def _refusing_git(monkeypatch, line):
    """Git as it is, except that `git status` fails and writes `line`."""
    start = subprocess.Popen
    class Refusing(start):
        def __init__(self, command, *args, **options):
            refused = Path(str(command[0])).name == "git" and "status" in command
            super().__init__(["/bin/sh", "-c", 'printf %s "$1" >&2; exit 128', "git", line] if refused else command,
                             *args, **options)
            self.args = command
    monkeypatch.setattr(subprocess, "Popen", Refusing)
    return start


def test_an_error_between_two_stages_keeps_its_reason_until_the_next_run(update, monkeypatch, capsys):
    """#3529: the updater's own Git check fails just before the restore stage, where no stage keeps why."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, 'record.update(phase="done", health_errors={})')
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    install_updater(installation, interpreter=Path(sys.executable).resolve())
    monkeypatch.setattr(updater, "_epoch", lambda: 1_800_000_000)
    monkeypatch.setenv("HOME", str(installation.directory.parent))
    start = _refusing_git(monkeypatch, "warning: slow\nfatal: cannot read "
                          f"{installation.directory.parent}/.gitconfig with ghp_xxxxxxxxxxxxxxxxxxxx\n")
    saved = _saves(monkeypatch)
    with pytest.raises(UpdateError, match="^explicit installation Git checkout is unavailable$"):
        updater._run_native_update(installation)
    monkeypatch.setattr(subprocess, "Popen", start)
    record = read_update(installation)
    # One write holds the outcome, in the only shape older updaters read, and the reason.
    assert [save for save in saved if "job_outcome" in save] == [record]
    assert record["job_outcome"] == {"attempt": 1, "at": 1_800_000_000, "result": "unfinished"}
    assert set(record["stage_error"]) == {"stage", "detail"} and record["stage_error"]["stage"] == "restore"
    detail = record["stage_error"]["detail"]
    assert detail.startswith("explicit installation Git checkout is unavailable; caused by git status --porcelain=v1 ")
    assert " exited 128: fatal: cannot read <home>/.gitconfig with [redacted] (at " in detail
    assert re.search(r"_run_prepared_update:\d+, _head:\d+\)$", detail)
    assert str(installation.directory.parent) not in detail
    stopped = {"message": f"The update stopped during restore at 2027-01-15T08:00:00Z: {detail}",
               "next": "claudlobby host update continue"}
    assert _update_status(installation)["stopped"] == stopped
    # `--full` is the record alone, which the installer and a waiting setup read within a limit of their own.
    assert _update_status(installation, "--full") == {"read_only": True, "update": record}
    # One Plane event a run, kept in the queue while the update has the Plane stopped.
    assert _events(installation) == [{"reason": stopped["message"], "request_id": record["request_id"],
                                      "phase": "restore", "attempt": 1}]
    # What a page quotes later, from the record alone.
    assert "explicit installation Git checkout is unavailable" in updater._unfinished_text("/data", record, None)
    updater._run_native_update(installation)
    record = read_update(installation)
    assert updater.healthy_done(record) and "stage_error" not in record
    assert "stopped" not in updater.status_view(record) and len(_events(installation)) == 1


@pytest.mark.parametrize("raised, said", [
    (KeyError("scope"), "KeyError: 'scope' (at "), (MemoryError(), "MemoryError (at "),
    (KeyboardInterrupt(), "KeyboardInterrupt (at "), (SystemExit(3), "SystemExit: 3 (at "),
], ids=lambda value: type(value).__name__ if isinstance(value, BaseException) else "")
def test_whatever_stops_a_run_is_its_reason(update, monkeypatch, raised, said):
    """#3529: an error of a kind nobody expected is kept too, and goes on unchanged."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, 'record.update(phase="done")')
    def stop(_installation):
        raise raised
    monkeypatch.setattr(updater, "_head", stop)
    with pytest.raises(type(raised)) as caught:
        updater._run_native_update(installation)
    assert caught.value is raised
    record = read_update(installation)
    assert record["job_outcome"]["result"] == "unfinished"
    assert record["stage_error"]["detail"].startswith(said)


def test_an_error_that_cannot_be_read_never_costs_the_run_its_outcome(update, monkeypatch):
    from claudlobby import git_update as updater
    class Unreadable(Exception):
        def __str__(self):
            raise ValueError("no text")
    installation, _ = _notice_job(update, monkeypatch, 'record.update(phase="done")')
    def stop(_installation):
        raise Unreadable()
    monkeypatch.setattr(updater, "_head", stop)
    with pytest.raises(Unreadable):
        updater._run_native_update(installation)
    record = read_update(installation)
    assert record["job_outcome"]["result"] == "unfinished"
    assert record["stage_error"] == {"stage": "restore", "detail": "Unreadable"}


def _done_with_candidate(update, monkeypatch):
    """A job whose restore stage finishes the update, with the update's temporary checkout still there."""
    installation, _ = _notice_job(update, monkeypatch, _lines(
        'for row in record["consumers"].values(): row["restore"]="done"',
        'record.update(phase="done", health_errors={},',
        '              candidate_source=str(store.work / ("candidate-" + record["request_id"])))'))
    with UpdateStore(installation) as store:
        record = store.load()
        source = store.work / ("candidate-" + record["request_id"])
    _run(["git", "-C", installation.source, "worktree", "add", "--detach", source, record["target"]],
         installation.data_root)
    return installation, source


@pytest.mark.parametrize("cause", ["changed", "SIGTERM"])
def test_a_clean_up_that_cannot_be_done_leaves_the_update_finished(update, monkeypatch, capsys, cause):
    """#3529: the team runs by then, so no reader may call the update unfinished or the team stopped."""
    import signal
    from claudlobby import git_update as updater
    installation, source = _done_with_candidate(update, monkeypatch)
    said = ": candidate checkout has changed; leave its files intact"
    if cause == "changed":
        (source / "foreign.txt").write_text("retain")
    else:
        said = "."
        def ended(*_args):
            if signal.getsignal(signal.SIGTERM) in (signal.SIG_DFL, signal.SIG_IGN, None):
                raise UpdateError("no handler")  # the signal would end the test run itself
            os.kill(os.getpid(), signal.SIGTERM)
        monkeypatch.setattr(updater, "_candidate_revision", ended)
    assert updater.healthy_done(updater._run_native_update(installation))
    record = read_update(installation)
    assert record["job_outcome"]["result"] == "finished" and "stage_error" not in record
    assert _events(installation) == _posted(installation) == [] and source.is_dir()
    shown = updater.status_view(record)
    assert "stopped" not in shown and set(shown["update"]) <= updater._LEGACY_FIELDS
    message = shown["finished"]["message"]
    assert message.startswith("The update is done and has started the team again. Its temporary folder, <data root>/")
    assert f"/{source.name}, is still there{said}" in message and message in capsys.readouterr().err
    monkeypatch.undo()
    if cause == "changed":  # the next update refuses too, as it does before it prepares, until a person runs the command
        with UpdateStore(installation) as store, pytest.raises(UpdateError, match="candidate checkout has changed"):
            updater.cleanup_candidate(store)
        assert (source / "foreign.txt").exists()
        assert "The next update refuses for the same reason until the folder is gone." in message
        subprocess.run(shlex.split(message.split("To remove it with all that is in it: ")[1]), check=True,
                       capture_output=True, timeout=30)
        assert not source.exists() and "finished" not in updater.status_view(read_update(installation))
    else:
        assert message.endswith("is still there. The next update removes it first.")
    with UpdateStore(installation) as store:
        assert updater.cleanup_candidate(store)["candidate_cleaned"]
    assert not source.exists() and "finished" not in updater.status_view(read_update(installation))


def test_a_run_cut_off_after_its_update_finished_leaves_it_finished(update, monkeypatch):
    """#3529: nothing is left to go on with, so nothing would clear a reason, and no one needs an alert."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, 'record.update(phase="done", health_errors={})')
    def cut(_store):
        raise KeyboardInterrupt()
    monkeypatch.setattr(updater, "_finish", cut)
    with pytest.raises(KeyboardInterrupt):
        updater._run_native_update(installation)
    record = read_update(installation)
    assert updater.healthy_done(record) and record["job_outcome"]["result"] == "finished"
    assert _events(installation) == _posted(installation) == []


def test_a_finished_update_whose_run_failed_later_never_reads_as_stopped(tmp_path):
    """#3529: a record an older updater left: `done`, every unit restored, and yet an `unfinished` outcome."""
    from claudlobby import git_update as updater
    record = _progress_record()
    for row in record["consumers"].values():
        row.update(stop="done", restore="done")
    record["runner_progress"].pop("wait")
    record.update(phase="done", health_errors={}, maintenance=False, config_committed=True, git_complete=True,
                  data_root=str(tmp_path), candidate_source=str(tmp_path / "candidate-1"), job_outcome={
                      "attempt": 2, "at": 135, "result": "unfinished"})
    (tmp_path / "candidate-1").mkdir()
    record["job_dispatch"]["state"] = "finished"
    assert updater.stopped_view(record) is None and updater._bots_down(record) == ""
    assert updater._unfinished_text("/data", record, UpdateError("Git observation or cutover did not complete")) is None
    shown = updater.status_view(record)
    assert "stopped" not in shown and shown["finished"] == {"message": (
        "The update is done and has started the team again. Its temporary folder, <data root>/candidate-1, "
        "is still there. The next update removes it first.")}


def test_a_run_that_left_a_unit_down_is_one_plane_event(update, monkeypatch):
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch,
                                  'record.update(phase="done", health_errors={"example.service": "/home/x: not ready"})')
    record_event, told = updater._record_event, []
    monkeypatch.setattr(updater, "_record_event",
                        lambda *args: (told.append(len(_posted(installation))), record_event(*args)))
    updater._run_native_update(installation)
    assert told == [1]  # the alert goes out first: the computer may be shutting down
    # In the words of the alert and of status, and without the error's own text.
    assert [event["reason"] for event in _events(installation)] == [
        "The service example of this computer could not start: its service could not be put back. Everything else is "
        "back, with its checks and alerts. Put that right, then run: claudlobby host update continue"]


@pytest.mark.parametrize("silenced", [False, True], ids=["no-door", "silenced"])
def test_an_event_the_plane_cannot_keep_never_replaces_the_runs_error(update, monkeypatch, capsys, silenced):
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, 'sys.exit("not ready")')
    if silenced:
        monkeypatch.setenv("PLANE_EMIT_DISABLED", "1")
    else:
        monkeypatch.setattr(updater, "_EVENT", "exit 3")
    with pytest.raises(UpdateError, match="application stage restore refused"):
        updater._run_native_update(installation)
    assert _events(installation) == [] and len(_posted(installation)) == 1
    said = "the Plane has no event for this stopped run: the Plane door exited 3" in capsys.readouterr().err
    assert said is not silenced


def test_the_dispatch_after_a_killed_run_records_its_one_event(update, monkeypatch):
    """#3529: a killed run could tell no one, so `continue` does, once."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, "")
    with UpdateStore(installation) as store:
        assert updater._dispatch_update_job(store)[0] is None and _events(installation) == []
        record = store.load()
        record["job_dispatch"]["state"] = "entered"
        updater._begin_progress(record, entering=True)
        store.save(record)
        for _ in range(2):
            updater._dispatch_update_job(store)
            event, = _events(installation)
        assert "without giving a reason: its process ended before it could save one." in event["reason"]
        assert event["attempt"] == 2 and store.load()["job_dispatch"]["attempt"] == 4
        assert store.load()["runner_progress"]["prior_error"]["attempt"] == 2


def _limits(monkeypatch):
    """Every command started from now on, with the time limit it was given."""
    seen = []
    class Recorded(subprocess.Popen):
        def communicate(self, input=None, timeout=None):
            seen.append((self.args, timeout))
            return super().communicate(input, timeout)
    monkeypatch.setattr(subprocess, "Popen", Recorded)
    return seen


def test_checkout_and_update_use_the_original_git_objects(update, monkeypatch):
    installation, before, _, _ = update
    monkeypatch.setenv("GIT_NO_REPLACE_OBJECTS", "0")
    started = []
    launch = subprocess.Popen

    def observe(*args, **kwargs):
        started.append(kwargs["env"]["GIT_NO_REPLACE_OBJECTS"])
        return launch(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", observe)
    assert installation.preflight() == git_update._head(installation) == before
    assert git_update._git(installation, "rev-parse", "HEAD").stdout.decode().strip() == before
    assert set(started) == {"1"}


def test_the_updaters_local_commands_run_to_their_end(update, monkeypatch):
    """#3529: a slow computer is not a broken checkout. Every Git command shares one set of flags."""
    from claudlobby import git_update as updater
    from claudlobby.standalone.installation import _GIT_FLAGS, _managed_git_flags
    installation, _, _, _ = update
    seen = _limits(monkeypatch)
    updater._head(installation)
    updater._git(installation, "rev-parse", "HEAD")
    assert updater.run_dependency_command(
        [sys.executable, "-c", "import time; print(1, flush=True); time.sleep(2.5); print(2)"]) == b"1\n2\n"
    # Each wait of a second is one more look, never a limit: the last command outlived one.
    assert len(seen) > 6 and {limit for _, limit in seen} == {1}
    assert len({id(command) for command, _ in seen}) == 6
    assert all(tuple(command[1:len(_GIT_FLAGS) + 1]) == _GIT_FLAGS for command, _ in seen[:5])
    assert "core.fsmonitor=false" in _GIT_FLAGS and tuple(_managed_git_flags()[:len(_GIT_FLAGS)]) == _GIT_FLAGS


def test_an_ordinary_command_ends_a_stuck_git_after_15_s(update, monkeypatch):
    """#3529: it holds the runtime lock while it runs, and the updater waits for that lock."""
    from claudlobby.standalone.installation import InstallationError
    from claudlobby.standalone.resources import get_resources
    installation, _, _, _ = update
    limits = []
    def stuck(command, **options):
        limits.append(options.get("timeout"))
        raise subprocess.TimeoutExpired(command, options.get("timeout"))
    monkeypatch.setattr(subprocess, "run", stuck)
    for check in (installation.preflight, lambda: get_resources(installation=installation),
                  lambda: get_resources(installation=installation, limit=None)):  # the last as a stage calls it
        with pytest.raises(InstallationError, match="^explicit installation Git checkout is unavailable$"):
            check()
    assert limits == [15, 15, None]


def test_a_reason_in_several_lines_is_kept_whole(update):
    """A checkout with changed files names them below its first line, and a person needs the names."""
    from claudlobby import git_update as updater
    installation, _, _, _ = update
    (installation.source / "left.txt").write_text("not the update's\n")
    with pytest.raises(UpdateError) as refused:
        updater._head(installation)
    said = updater._reason({}, refused.value)
    assert said.startswith("managed source is dirty; leave these paths unchanged: ?? left.txt") and said.count("dirty") == 1


def test_a_failed_pip_keeps_its_own_error():
    from claudlobby import git_update as updater
    wrote = "Looking in links\nERROR: No access to https://user:hunter2@example.invalid/simple\nnote: read the log"
    with pytest.raises(UpdateError, match="dependency preparation or rebuild refused") as refused:
        updater.run_dependency_command([sys.executable, "-c", f"raise SystemExit({wrote!r})", "-m", "pip", "install"])
    assert ("; caused by pip exited 1: ERROR: No access to https://[redacted]@example.invalid/simple (at "
            in updater._reason({}, refused.value))


def test_a_refused_git_command_keeps_what_git_wrote(update):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    (installation.source / ".git/index.lock").touch()  # what a Git stopped midway leaves
    with pytest.raises(UpdateError, match="Git observation or cutover refused") as refused:
        updater._git(installation, "merge", "--ff-only", "--no-edit", target)
    said = updater._reason({"installation": str(installation.directory)}, refused.value)
    assert f"caused by git merge --ff-only --no-edit {target} exited " in said
    assert "Unable to create '<installation>/src/.git/index.lock': File exists." in said


def _hold_git(installation, directory):
    """A clean filter that holds each Git command that reads one file of the checkout, until `release` exists."""
    release, hold = directory / "release", directory / "hold.sh"
    hold.write_text(f'#!/bin/sh\nwhile [ -d "{directory}" ] && [ ! -e "{release}" ]; do sleep 0.05; done\ncat\n')
    hold.chmod(0o755)
    _run(["git", "-C", installation.source, "config", "filter.hold.clean", str(hold)], directory)
    (installation.source / ".git/info").mkdir(exist_ok=True)
    (installation.source / ".git/info/attributes").write_text("claudlobby/__init__.py filter=hold\n")
    os.utime(installation.source / "claudlobby/__init__.py", (1, 1))
    return release


def _held_systemd(installation, directory, monkeypatch, *, pause):
    """A real child of the retained reader. The release file ends the held show command."""
    from tests.conftest import _write_exec
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("PATH", str(installation.bin) + os.pathsep + os.environ["PATH"])
    release = directory / "release"
    installation.bin.mkdir(parents=True, exist_ok=True)
    _write_exec(installation.bin / "systemctl", f"""#!/bin/bash
set -eu
[ "$2" = show ] && [ "$4" = bot.service ] || exit 3
if {str(pause).lower()}; then
    echo "$$" > "{directory}/held"
    while [ -d "{directory}" ] && [ ! -e "{release}" ]; do sleep 0.05; done
fi
echo 'Id=bot.service
LoadState=not-found
ActiveState=inactive
SubState=dead
UnitFileState=
FragmentPath=
ControlGroup=
MainPID=0
ControlPID=0'
""")
    return release


def _hold_native_read(installation, directory, monkeypatch):
    with UpdateStore(installation) as store:
        record = store.load()
        record.update(phase="publish", maintenance=True)
        store.save(record)
        (store.state / "runtime-use.lock").touch()
    return _held_systemd(installation, directory, monkeypatch, pause=True)


def _started(top):
    """Every process that process `top` has started, and theirs, as pid: parent.

    No names: `ps` calls a script by its file name on Linux and by its shell on macOS."""
    from claudlobby import git_update as updater
    rows, found = updater._process_rows(), {}
    below = {top}
    while below:
        below = {pid for pid, row in rows.items() if row[0] in below}
        found.update({pid: rows[pid][0] for pid in below})
    return found


def _all_gone(pids):
    """An ended process that lost its parent is gone once the system has collected it."""
    for _ in range(100):
        left = []
        for pid in pids:
            try:
                os.kill(pid, 0)
                left.append(pid)
            except ProcessLookupError:
                pass
        if not left:
            return True
        time.sleep(0.1)
    return False


_HELD_ENTRY = '''import pathlib,time
from .git_update import UpdateStore,undivided
from .standalone.installation import read_installation
HOLD=pathlib.Path("@HOLD@")
VERSION = "OLD"
def held(name):
    if (HOLD/"at").read_text()==name:
        (HOLD/"held").touch()
        while HOLD.is_dir() and not (HOLD/"release").exists():
            time.sleep(0.02)
def main(args):
    directory,stage,fd,parent,request,*_=args
    store=UpdateStore.from_parent(read_installation(pathlib.Path(directory)),fd=int(fd),parent_pid=int(parent),request_id=request)
    record=store.load(); row=record["consumers"]["bot.service"]; bot=HOLD/"bot"
    field={"quiesce":"stop","restore":"restore"}.get(stage)
    if field is None:
        held(stage)
    elif row.get(field)!="done":
        with undivided():  # as the real stages do: a pending row is only looked at again
            if row.get(field) is None:
                row[field]="pending"; store.save(record)
                held(stage)
                bot.unlink() if stage=="quiesce" else bot.touch()
            if bot.exists() is (stage=="quiesce"):
                raise SystemExit("the bot's "+stage+" is still pending")
            row[field]="done"; store.save(record)
    if stage=="quiet":
        record["quiet"]={key:{"identity":value,"evidence_sha256":"c"*64} for key,value in record["scope"].items()}
    elif stage=="publish":
        record.update(phase="restore",maintenance=False,config_committed=True)
    elif stage=="restore":
        record.update(phase="done",health_errors={})
    store.save(record)
    store.__exit__()
    return 0
'''


def _held_update(update, monkeypatch, tmp_path, at):
    """A whole update of one running bot, whose job waits at `at`: a stage, the quiet check's native read, or one of
    the updater's Git commands. `held` says that it is there, `release` lets it go on, `bot` is there while the bot runs.
    """
    from claudlobby import git_update as updater
    installation, _, _, commit = update
    hold = tmp_path / "hold"
    hold.mkdir()
    (hold / "at").write_text(at)
    (hold / "bot").touch()
    (installation.source / "claudlobby/_runtime_scripts").mkdir(parents=True, exist_ok=True)
    _, target = _runner_source(installation, commit, entry=_HELD_ENTRY.replace("@HOLD@", str(hold)), dormant=False)
    _held_systemd(installation, hold, monkeypatch, pause=at == "svc_activation_quiet")
    with UpdateStore(installation) as store:
        record = prepare(store, target, consumers={"bot.service": {"intent": {
            "installed": [{"path": str(installation.data_root / "bot.service")}], "disposition": "running",
            "bot_binding": ["/example/bot", "worker", "/example"]}}})
        record.update(phase="quiesce", job_dispatch={"state": "pending", "attempt": 1})
        store.save(record)
        (store.state / "runtime-use.lock").touch()
        jobs, _ = _bound_native_job(store)
    jobs.verify_update_job_runner = lambda *_args, **_kwargs: {"native_member": True}
    monkeypatch.setattr(updater, "_retained_job", lambda _: (jobs, installation, object()))
    monkeypatch.setattr(updater, "_send_notice", lambda *_args: ("carrier_accepted", "1"))
    if at.startswith("git "):
        script = hold / "hold.sh"
        script.write_text(f'#!/bin/sh\n: > "{hold}/held"\n'
                          f'while [ -d "{hold}" ] && [ ! -e "{hold}/release" ]; do sleep 0.05; done\ncat\n')
        script.chmod(0o755)
        # The merge writes the stage entry; the refresh reads a file that changed since the index was written.
        side, path = ("smudge", "update_entry.py") if at == "git merge" else ("clean", "__init__.py")
        _run(["git", "-C", installation.source, "config", f"filter.hold.{side}", str(script)], tmp_path)
        (installation.source / ".git/info").mkdir(exist_ok=True)
        (installation.source / ".git/info/attributes").write_text(f"claudlobby/{path} filter=hold\n")
        if side == "clean":
            os.utime(installation.source / "claudlobby" / path, (1, 1))
    return installation, hold


def _continue(installation):
    from claudlobby import git_update as updater
    with UpdateStore(installation) as store:  # the lock is free
        record = store.load()
        record["job_dispatch"] = {"state": "pending", "attempt": 2}
        store.save(record)
    return updater._run_native_update(installation)


def _index_files(installation):
    return sorted(path.name for path in (installation.source / ".git").glob("index*"))


#: The stages before any bot is stopped: those of the command that starts an update, and a sealed host's
#: conversion-check. The job runs every other, a new one too. Ending `connectors`, which can run long, is in
#: tests/test_update_connectors.py.
_BEFORE_THE_JOB = {"authorize", "retire-render", "render", "connectors", "prepare", "conversion-check", "check-inputs"}


@pytest.mark.parametrize("at", ["git update-index", "svc_activation_quiet", "git merge",
                                *sorted(git_update._STAGES - _BEFORE_THE_JOB)])
def test_a_run_ended_at_any_point_goes_on_later_and_brings_the_bot_up(update, monkeypatch, tmp_path, at):
    """#3529: SIGTERM while the job waits at `at`. What only counts whole, a stop, a start or the merge, is finished
    first. Fixture native observations only."""
    import signal
    import threading
    from claudlobby import git_update as updater
    installation, hold = _held_update(update, monkeypatch, tmp_path, at)
    whole, seen, over = at in {"quiesce", "restore", "git merge"}, {}, threading.Event()

    def person():
        until = time.monotonic() + 30
        while not (hold / "held").exists() and not over.is_set() and time.monotonic() < until:
            time.sleep(0.05)
        seen["held"] = (hold / "held").exists()
        for _ in range(2):  # a second one changes nothing
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.3)
        if whole:
            seen["waited"] = read_update(installation).get("job_outcome") is None
        else:
            over.wait(30)
        (hold / "release").touch()

    def nothing(*_):
        """What the test run itself does on SIGTERM meanwhile."""
    previous = signal.signal(signal.SIGTERM, nothing)
    asked = threading.Thread(target=person)
    asked.start()
    try:
        with pytest.raises(SystemExit) as ended:
            updater._run_native_update(installation)
        assert signal.getsignal(signal.SIGTERM) is nothing
    finally:
        over.set()
        asked.join()
        signal.signal(signal.SIGTERM, previous)
    assert ended.value.code == 143 and seen == {"held": True, **({"waited": True} if whole else {})}
    record = read_update(installation)
    assert "the run was ended from outside (SIGTERM)" in record["stage_error"]["detail"]
    assert record["job_outcome"]["result"] == "unfinished" and _index_files(installation) == ["index"]
    if at == "git merge":
        assert installation.preflight() == record["target"]
    assert updater.healthy_done(_continue(installation))
    assert (hold / "bot").exists() and read_update(installation)["job_outcome"]["result"] == "finished"


def test_a_run_killed_during_the_refresh_leaves_no_lock_and_goes_on_later(update, monkeypatch, tmp_path):
    """#3529: SIGKILL of the job and of all it had started, as a crash or a power cut ends them."""
    import signal
    from claudlobby import git_update as updater
    installation, hold = _held_update(update, monkeypatch, tmp_path, "git update-index")
    job = os.fork()
    if not job:
        try:
            os.setsid()
            updater._run_native_update(installation)
        finally:
            os._exit(1)
    for _ in range(300):
        if (hold / "held").exists():
            break
        time.sleep(0.1)
    os.killpg(job, signal.SIGKILL)
    assert os.waitstatus_to_exitcode(os.waitpid(job, 0)[1]) == -signal.SIGKILL and (hold / "held").exists()
    left = _index_files(installation)
    assert "index.lock" not in left and len([name for name in left if name.startswith("index.claudlobby-")]) == 2
    (hold / "release").touch()
    assert updater.healthy_done(_continue(installation))
    assert (hold / "bot").exists() and _index_files(installation) == ["index"]


@pytest.mark.parametrize("down", [False, True], ids=["team-up", "team-stopped"])
def test_a_leftover_index_lock_is_told_before_any_bot_stops(update, monkeypatch, tmp_path, down):
    """#3529: the merge cannot succeed then. The file is never removed: the Git that made it may be at work."""
    from claudlobby import git_update as updater
    installation, hold = _held_update(update, monkeypatch, tmp_path, "nothing")
    lock = installation.source / ".git/index.lock"
    if down:  # it appears after the check in quiesce
        checked = updater._prepare_quiet_support
        monkeypatch.setattr(updater, "_prepare_quiet_support", lambda store: (checked(store), lock.touch()))
    else:
        lock.touch()
    with pytest.raises(UpdateError, match="Git's index is locked by "):
        updater._run_native_update(installation)
    record = read_update(installation)
    message = updater.stopped_view(record)["message"]
    assert (record["phase"], (hold / "bot").exists()) == (("git", False) if down else ("quiesce", True))
    assert "/src/.git/index.lock, so the update cannot change the checkout." in message
    assert "If `pgrep -x git` prints nothing, no Git is at work: remove the file, then run claudlobby host update continue" in message
    assert ("The team is stopped" in message) is down
    assert _index_files(installation) == ["index", "index.lock"]


@pytest.mark.parametrize("of", ["any-command", "the-look-at-the-checkout", "the-look-at-the-switches"])
def test_a_signal_that_another_thread_takes_still_ends_the_held_command(update, tmp_path, monkeypatch, of):
    """Linux can give a SIGTERM to any thread of the updater. Here the main thread blocks it, so another one always
    takes it, and nothing interrupts the main thread's wait."""
    import signal
    import threading
    from claudlobby import git_update as updater
    installation, _, _, _ = update
    started, slept, tools = tmp_path / "started", tmp_path / "slept", tmp_path / "tools"
    tools.mkdir()
    (tools / "git").write_text(  # it would inherit the block
        f"#!{sys.executable}\nimport pathlib, signal, time\n"
        "signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})\n"
        f"pathlib.Path({str(started)!r}).touch()\ntime.sleep(20)\npathlib.Path({str(slept)!r}).touch()\n")
    (tools / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")

    def person():
        until = time.monotonic() + 15
        while not started.exists() and time.monotonic() < until:
            time.sleep(0.05)
        os.kill(os.getpid(), signal.SIGTERM)

    sender = threading.Thread(target=person)
    with pytest.raises(SystemExit) as ended, updater._ending_with_a_reason():
        assert callable(signal.getsignal(signal.SIGTERM))  # or the signal would end the test run itself
        sender.start()
        blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            if of == "any-command":
                updater._run_local(["git"], env=dict(os.environ))
            elif of == "the-look-at-the-switches":
                updater._changed_switches(installation, "a-render", source=installation.source, python=tools / "git")
            else:
                updater._head(installation)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
            sender.join()
    assert ended.value.code == 143 and started.exists()
    assert not slept.exists(), "the held command ended by itself, not by the signal"


@pytest.mark.parametrize("held, stopped", [("git", False), ("git", True), ("native read", True)],
                         ids=["git-team-up", "git-team-stopped", "native-read"])
def test_a_held_command_is_told_once_and_ending_it_lets_the_update_go_on_later(
        update, tmp_path, monkeypatch, held, stopped):
    """#3529: the notice, then a person's SIGTERM while a command of the job is held, then `continue`."""
    import signal
    import threading
    from claudlobby import git_update as updater
    bot = {"intent": {"installed": [{"path": "/example/bot.service"}], "disposition": "running",
                      "bot_binding": ["/example/bot", "worker", "/example"]}, **({"stop": "done"} if stopped else {})}
    installation, _ = _notice_job(update, monkeypatch, _lines(
        'for row in record["consumers"].values(): row["restore"]="done"',
        'record.update(phase="done", health_errors={}, maintenance=False)'), consumers={"bot.service": bot},
        retained=held != "git")
    monkeypatch.setattr(updater, "_RUNTIME_TELL", 1)
    monkeypatch.setattr(updater, "_COMMAND_LOOK", 0.1)
    # The job is this test run itself, which may still have a child from before: the updater would name the oldest.
    look = updater._process_rows
    before = {pid for pid, row in (look() or {}).items() if row[0] == os.getpid()}
    monkeypatch.setattr(updater, "_process_rows", lambda: {
        pid: row for pid, row in (look() or {}).items() if pid not in before})
    release, ran = (_hold_git(installation, tmp_path) if held == "git" else
                    _hold_native_read(installation, tmp_path, monkeypatch)), []
    name, phase = ("git update-index", "restore") if held == "git" else (r"(?:bash|systemctl)", "publish")

    def waiting():
        return [line for line in _posted(installation) if re.search(rf"is waiting for {name}, ", line[-1])]

    def person():
        try:
            until = time.monotonic() + 30
            while not waiting() and time.monotonic() < until:
                time.sleep(0.1)
            time.sleep(1)  # later looks tell nothing more
            started = _started(os.getpid())
            if held == "native read":
                # systemctl is now a direct child. Between polls it has no sleep child.
                pid = int((tmp_path / "held").read_text())
                if started.get(pid) == os.getpid():
                    ran.append(pid)
            else:
                # The held Git command has a filter running under it.
                ran.extend(pid for pid, parent in started.items() if parent == os.getpid() and pid in started.values())
        finally:
            if not ran or signal.getsignal(signal.SIGTERM) in (signal.SIG_DFL, signal.SIG_IGN, None):
                release.touch()  # no handler: a signal would end the test run itself
            else:
                os.kill(os.getpid(), signal.SIGTERM)

    asked = threading.Thread(target=person)
    asked.start()
    try:
        with pytest.raises(SystemExit) as ended:
            updater._run_native_update(installation)
        assert ended.value.code == 143
        # What it had started itself is left to the service manager, which clears the job's process group.
        assert len(ran) == 1 and _all_gone(ran) and _index_files(installation) == ["index"]
    finally:
        release.touch()
        asked.join()
    told, = waiting()
    assert re.search(rf"is waiting for {name}, running since \S+Z \(root .*, phase {phase}\)\. "
                     r"It goes on by itself when that ends\. ", told[-1])
    assert told[-1].endswith("A command that waits for the disk ends only when the disk answers.")
    assert ("The team is stopped until then. " in told[-1]) is stopped
    assert ("To end it instead, run systemctl --user kill --kill-who=main -s SIGTERM example-updater.service, "
            "then claudlobby host update continue") in told[-1]
    message = updater.stopped_view(read_update(installation))["message"]
    assert "the run was ended from outside (SIGTERM)" in message
    assert ("The team is stopped: claudlobby host update continue" in message) is stopped
    with UpdateStore(installation) as store:  # the lock is free
        record = store.load()
        record["job_dispatch"] = {"state": "pending", "attempt": 2}
        store.save(record)
    assert updater.healthy_done(updater._run_native_update(installation))
    record = read_update(installation)
    assert record["consumers"]["bot.service"]["restore"] == "done" and "stage_error" not in record
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


def _update_status(installation, *flags):
    shown = subprocess.run([str(installation.cli), "host", "update", "status", *flags], env=constructed_env(),
                           cwd=installation.data_root, capture_output=True, text=True, timeout=30)
    assert shown.returncode == 0, shown.stderr
    return json.loads(shown.stdout)


@pytest.mark.parametrize("ending", ["SIGTERM", "SIGKILL"])
def test_status_names_what_a_run_waits_for_and_a_killed_run_goes_on_later(update, tmp_path, monkeypatch, ending):
    """#3529, with a real job process held inside a real Git command. Fixture native observations only.

    SIGTERM is what `launchctl kill` and `systemctl stop` send first."""
    import signal
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    installation, _, _, commit = update
    directory = _fixture_native_runner(installation)
    before = commit("Retained fixture native observation provider")
    (installation.source / "templates/candidate.txt").write_text("changed by the update\n")
    target = commit("Candidate fixture update")
    _run(["git", "-C", installation.source, "checkout", "--quiet", before], installation.data_root)
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    install_updater(installation, interpreter=Path(sys.executable).resolve())
    with UpdateStore(installation) as store:
        record = prepare(store, target, consumers={})
        record["phase"] = "quiesce"
        store.save(record)
        _bind_fixture_job(store, directory)
        record = store.load()
        record.update(job_dispatch={"state": "pending", "attempt": 1}, native_install_directory=str(directory))
        store.save(record)
    release = _hold_git(installation, tmp_path)
    command = [str(installation.bin / "claudlobby-update"), "_run"]
    job = subprocess.Popen(command, env=constructed_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    held = r"The updater's job is running, in quiesce: git update-index, since \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\."
    try:
        for _ in range(100):  # a short Git command before the held one is named too, while it runs
            now = _update_status(installation).get("running", {}).get("message", "")
            if re.fullmatch(held, now):
                break
            time.sleep(0.1)
        assert re.fullmatch(held, now), now
        assert set(_update_status(installation, "--full")) == {"read_only", "update"}
        job.send_signal(getattr(signal, ending))
        # On SIGTERM the job stops its Git and says so. SIGKILL gives it no time to.
        code, message = {
            "SIGTERM": (143, r"The update stopped during quiesce at \S+Z: the run was ended from outside \(SIGTERM\), .*"),
            "SIGKILL": (-9, r"The update stopped during quiesce, at or after \S+Z, without giving a reason: "
                            r"its process ended before it could save one\.")}[ending]
        assert job.wait(timeout=30) == code
        saved = (installation.data_root / "state/update.json").read_bytes()
        shown = _update_status(installation)
        assert "running" not in shown and shown["stopped"]["next"] == "claudlobby host update continue"
        assert re.fullmatch(message, shown["stopped"]["message"])
        assert set(_update_status(installation, "--full")) == {"read_only", "update"}
        assert (installation.data_root / "state/update.json").read_bytes() == saved
    finally:
        release.touch()
        job.kill()
        job.wait(timeout=10)
    inactive = SimpleNamespace(observe_update_job=lambda *_a, **_k: {"target": "example", "state": "inactive"})
    with monkeypatch.context() as patch:
        patch.setattr(updater, "_retained_job", lambda _store: (inactive, None, None))
        patch.setattr(updater, "_check_bound_job", lambda *_a: None)
        with UpdateStore(installation) as store:
            assert updater._dispatch_update_job(store)[0] is None
    again = subprocess.run(command, env=constructed_env(), capture_output=True, text=True, timeout=60)
    # The next run passes the Git check, and stops only where this fixture has no environment.
    assert again.returncode == 6 and "application stage interpreter is unavailable" in again.stderr
    record = read_update(installation)
    assert record["job_dispatch"]["attempt"] == 2 and record["job_outcome"]["result"] == "unfinished"
    assert record["stage_error"]["detail"].startswith("application stage interpreter is unavailable")


def _entered_record(monkeypatch, rows, birth="same"):
    """A record whose job entered 100 s ago as process 4242, on a computer that runs `rows`."""
    from claudlobby import git_update as updater
    record = _progress_record()
    record["runner_progress"].update(pid=4242, birth="same")
    now = {"at": record["runner_progress"]["entered"]["at"] + 100,
           "monotonic": record["runner_progress"]["entered"]["monotonic"] + 100}
    monkeypatch.setattr(updater, "_process_rows", lambda: rows)
    monkeypatch.setattr(updater, "_runner_birth", lambda *_args: birth)
    monkeypatch.setattr(updater, "_point", lambda: now)
    monkeypatch.setattr(updater, "read_update", lambda _installation: deepcopy(record))
    return updater, record, now


@pytest.mark.parametrize("rows, birth, expected", [
    (None, "same", None),                                       # `ps` cannot say
    ({4242: (1, 101, "python3", False)}, "other", None),         # as old as the runner, yet not it
    ({4242: (1, 101, "python3", False)}, "same", "running"),
    ({}, "same", "stopped"),
    ({4242: (1, 40, "python3", False)}, "other", "stopped"),     # a younger process has its number
    ({4242: (1, 40, "python3", False)}, "same", "running"),      # the clock was set back since
    ({4242: (1, 40, "python3", False)}, None, "stopped"),        # no start time saved, none read: the age decides
    ({4242: (1, 101, "python3", False)}, None, None),
], ids=["no-list", "unproved", "running", "gone", "reused", "clock-set-back", "no-birth-reused", "no-birth"])
def test_only_a_process_that_is_surely_gone_reads_as_a_killed_run(monkeypatch, rows, birth, expected):
    updater, record, now = _entered_record(monkeypatch, rows, birth)
    if birth is None:
        record["runner_progress"]["birth"] = None
    assert set(updater.job_now(None, record)) == ({expected} if expected else set())
    # After a reboot the monotonic clock is behind the entry's, whatever has the number now.
    if rows is not None:
        now["monotonic"] = record["runner_progress"]["entered"]["monotonic"] - 1
        assert set(updater.job_now(None, record)) == {"stopped"}


@pytest.mark.parametrize("age, seconds", [
    ("09", 9), ("01:41", 101), ("02:03:04", 7384), ("3-02:03:04", 266584),
    ("00:-5", -5), ("-1:-10", -70), ("-2:-3:-4", -7384), ("-3--2:-3:-4", -266584),   # a Mac's clock was set back
])
def test_a_process_keeps_its_row_whatever_the_clock_did(monkeypatch, age, seconds):
    from claudlobby import git_update as updater
    monkeypatch.setattr(subprocess, "run", lambda command, **_: subprocess.CompletedProcess(
        command, 0, f"  {os.getpid()}     1    {age} S    python3\n 4242     1    {age} Ss   /usr/bin/python3\n".encode(), b""))
    assert updater._process_rows()[4242] == (1, seconds, "python3", False)


@pytest.mark.parametrize("state, waits", [("U", True), ("Ds", True), ("S+", False), ("R", False)])
def test_status_says_when_an_ended_run_still_waits_for_the_disk(monkeypatch, state, waits):
    """#3529: no signal ends that wait, so a person who has ended the run reads here why it is still there."""
    from claudlobby import git_update as updater
    look, run = updater._process_rows, subprocess.run
    def listed(command, **options):
        if "-axo" not in command:
            return run(command, **options)
        return subprocess.CompletedProcess(command, 0, (
            f"  {os.getpid()}     1       09 S    python3\n 4242     1    01:41 Ss   /usr/bin/python3\n"
            f" 4243  4242    01:30 {state:4} /usr/bin/git\n").encode(), b"")
    updater, record, _ = _entered_record(monkeypatch, {})
    monkeypatch.setattr(updater, "_process_rows", look)
    monkeypatch.setattr(updater, "_child_name", lambda _pid, program: f"{program} status")
    monkeypatch.setattr(subprocess, "run", listed)
    message = updater.job_now(None, record)["running"]["message"]
    assert "in quiesce: git status, since " in message
    assert message.endswith(". That command is waiting for the disk. If you have ended this run, it stops as soon "
                            "as the disk answers.") is waits


def test_status_names_the_clean_up_of_a_finished_update(monkeypatch):
    """#3529: that clean-up reads the temporary checkout, so it can be long. Cut off, it leaves nothing to go on with."""
    updater, record, _ = _entered_record(monkeypatch, {4242: (1, 101, "python3", False), 4243: (4242, 90, "git", False)})
    record.update(phase="done", health_errors={})
    monkeypatch.setattr(updater, "_child_name", lambda _pid, program: f"{program} status")
    message = updater.job_now(None, record)["running"]["message"]
    assert message.startswith("The update is done and the updater's job is cleaning up: git status, since ")
    monkeypatch.setattr(updater, "_process_rows", lambda: {})
    assert updater.job_now(None, record) == {}


def test_a_run_that_ended_while_status_looked_is_never_called_killed(monkeypatch):
    updater, record, _ = _entered_record(monkeypatch, {})
    monkeypatch.setattr(updater, "read_update", lambda _installation: {**record, "job_outcome": {"attempt": 2}})
    assert updater.job_now(None, record) == {}


@pytest.mark.parametrize("manager, target, command", [
    ("Linux", "example.service", "systemctl --user kill --kill-who=main -s SIGTERM example.service"),
    ("Darwin", "gui/501/example", "launchctl kill SIGTERM gui/501/example")])
def test_a_long_wait_says_what_runs_and_how_to_end_it(monkeypatch, manager, target, command):
    updater, record, _ = _entered_record(monkeypatch, {4242: (1, 101, "python3", False), 4243: (4242, 90, "lsof", False)})
    record["updater_job"] = {"manager": manager, "target": target}
    frame = updater.progress_view(None, None, {"at": 1, "monotonic": 1})
    frame.update(request_id=record["request_id"], next="wait")
    updater._add_now(None, frame)
    assert frame["running"].startswith(f"The updater's job is running, in {record['phase']}: lsof, since ")
    assert frame["end"] is None and frame["running"] in updater._progress_text(frame)
    frame["next"] = "investigate"
    updater._add_now(None, frame)
    assert frame["end"] == command and command in updater._progress_text(frame)


@pytest.mark.parametrize("rows, name, safe", [
    ([("git", "git status")], "git status", True),
    ([("git", "git merge")], "git merge", False),
    ([("git", "git worktree")], "git worktree", False),
    ([("bash", "bash svc_activation_quiet")], "bash svc_activation_quiet", True),  # the updater's own reads
    ([("python3", "the quiesce stage")], "the quiesce stage", False),
    ([("python3", "the quiesce stage"), ("bash", "bash svc_activation_pause")], "the quiesce stage", False),
    ([("python3", "the restore stage"), ("git", "git status")], "git status in the restore stage", True),
], ids=lambda value: value if isinstance(value, str) else None)
def test_a_run_is_offered_to_be_ended_only_while_that_leaves_nothing_half_done(monkeypatch, rows, name, safe):
    """#3529: decided by the command. Each row here is a child of the one before it."""
    listed = {4242: (1, 101, "python3", False)}
    names = {}
    for pid, (program, said) in enumerate(rows, 4243):
        listed[pid], names[pid] = (pid - 1, 95, program, False), said
    updater, record, _ = _entered_record(monkeypatch, listed)
    monkeypatch.setattr(updater, "_child_name", lambda pid, _program: names[pid])
    record["updater_job"] = {"manager": "Darwin", "target": "gui/501/example"}
    frame = updater.progress_view(None, None, {"at": 1, "monotonic": 1})
    frame.update(request_id=record["request_id"], next="investigate")
    updater._add_now(None, frame)
    text = updater._progress_text(frame)
    assert f": {name}, since " in text and ("launchctl kill SIGTERM gui/501/example" in text) is safe
    assert ("It goes on by itself. Let it finish: it is changing something that must not stop halfway." in text) is not safe
    notice = updater._long_command_text("/data", record, name, 400, safe)
    assert ("launchctl kill" in notice) is safe and "It goes on by itself when that ends. " in notice


def test_progress_says_why_the_last_run_stopped():
    from claudlobby import git_update as updater
    record = _progress_record()
    record["job_dispatch"]["state"] = "finished"
    record["job_outcome"] = record["runner_progress"]["outcome"] = {"attempt": 2, "at": 135, "result": "unfinished"}
    record["runner_progress"].pop("wait")
    assert _frame(record, "inactive")["stopped"] == (
        "The update stopped during quiesce at 1970-01-01T00:02:15Z. That run kept no reason.")
    record["stage_error"] = {"stage": "quiesce", "detail": "KeyError: 'scope' (at _head:1)"}
    frame = _frame(record, "inactive")
    assert "at 1970-01-01T00:02:15Z: KeyError: 'scope' (at _head:1)  Resolve the cause first" in updater._progress_text(frame)
    # The installer's page gets the stage's name alone, as before.
    assert "scope" not in json.dumps(updater._browser_status_v2(record, frame)) + updater.browser_status(record)


def test_each_dispatch_starts_its_own_clock_and_drops_an_earlier_outcome(update, monkeypatch):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    monkeypatch.setattr(updater, "_epoch", lambda: 1_800_000_000)
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record.update(phase="quiesce", job_dispatch={"state": "finished", "attempt": 1},
                      job_clock={"pending_at": 5, "entered_at": 6},
                      job_outcome={"attempt": 1, "at": 7, "result": "refused"})
        store.save(record)
        jobs, _ = _bound_native_job(store, "inactive")
        monkeypatch.setattr(updater, "_retained_job", lambda _: (jobs, installation, object()))
        _observed, dispatch = updater._dispatch_update_job(store)
        assert dispatch is not None
        record = store.load()
        assert record["job_dispatch"] == {"state": "pending", "attempt": 2}
        assert record["job_clock"] == {"pending_at": 1_800_000_000} and "job_outcome" not in record


@pytest.mark.parametrize("key, value", [
    ("job_clock", {"pending_at": "soon"}), ("job_clock", {"pending_at": -1}), ("job_clock", {"pending_at": True}),
    ("job_clock", {"started_at": 1}), ("job_clock", [1]),
    ("job_outcome", {"attempt": 1, "at": 1, "result": "stopped"}), ("job_outcome", {"attempt": 0, "at": 1, "result": "finished"}),
    ("job_outcome", {"attempt": 1, "at": 1, "result": "finished", "detail": "x"}), ("job_outcome", "finished"),
    ("job_outcome", {"attempt": None, "at": 1, "result": "refused"}),
])
def test_the_record_refuses_an_outcome_or_clock_of_another_shape(update, key, value):
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        with pytest.raises(UpdateError, match="invalid or unsupported"):
            store.save({**record, key: value})
        store.save({**record, "job_clock": {"pending_at": 1, "entered_at": 2},
                    "job_outcome": {"attempt": 1, "at": 3, "result": "refused"}})


@pytest.mark.parametrize("carrier", ["stalls", "stalls_ignoring_sigterm"])
def test_a_notice_that_hangs_is_stopped_at_its_limit_and_leaves_no_token_behind(update, monkeypatch, capsys, tmp_path,
                                                                                carrier):
    """#2702, #2715: the notice's time limit holds, and stopping it leaves no token-bearing file.

    The real tg-post.sh hands curl the address, which holds the token, through a
    pipe, so there is no file to leave. The door gets SIGTERM first, and SIGKILL
    after a grace for whatever ignores it.
    """
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, FINISHED_UNHEALTHY, real_carrier=True)
    fake = tmp_path / "fake-bin"
    fake.mkdir()
    (fake / "curl").write_text(
        "#!/bin/bash\n"
        "while [ $# -gt 0 ]; do\n"
        '  case "$1" in --config) [ -p "$2" ] && echo pipe > "$CLAUDLOBBY_ROOT/curl-config"; shift 2 ;; *) shift ;; esac\n'
        "done\n"
        'printf "%s\\n" "$$" > "$CLAUDLOBBY_ROOT/curl-pid"\n'
        + ("trap '' TERM\n" if carrier == "stalls_ignoring_sigterm" else "")
        + "exec sleep 60\n")
    (fake / "curl").chmod(0o755)
    monkeypatch.setattr(updater, "_NOTICE_PATH", f"{fake}:{updater._NOTICE_PATH}")
    monkeypatch.setattr(updater, "_NOTICE_TIMEOUT", 8)  # the door gets as far as its carrier on a busy computer too
    monkeypatch.setattr(updater, "_NOTICE_GRACE", 1)
    started = time.monotonic()
    updater._run_native_update(installation)
    elapsed = time.monotonic() - started
    config = installation.data_root / "curl-config"
    assert config.exists() and config.read_text() == "pipe\n", "the carrier got the token in a file"
    assert elapsed < 30
    assert "nobody was told that this update did not finish: failed: no answer within 8 s" in capsys.readouterr().err
    pid, deadline = int((installation.data_root / "curl-pid").read_text()), time.monotonic() + 10
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < deadline, "the carrier outlived the notice's limit"
        time.sleep(0.1)


def test_a_notice_that_raises_never_replaces_the_runs_own_error(update, monkeypatch, capsys):
    """#2702: whatever the notice raises, the run raises its own error."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, HANG)
    def explode(*_args, **_kwargs):
        raise RuntimeError("the alert door exploded")
    monkeypatch.setattr(updater, "_send_notice", explode)
    with pytest.raises(UpdateError, match="^application stage restore interrupted; continue the same operation$"):
        updater._run_native_update(installation)
    assert "nobody was told that this update did not finish: failed: RuntimeError" in capsys.readouterr().err
    assert _posted(installation) == []


def test_the_notice_never_quotes_text_shaped_like_a_credential(update, monkeypatch):
    """#2715: the chat never gets what a refused stage printed in a credential's shape.

    The record keeps the stage's whole last line, for `host update status`.
    """
    from claudlobby import git_update as updater
    line = ("restore refused: POST https://api.telegram.org/bot8888888:AAAAAAAAAAAAAAAAAAAA/sendMessage with "
            "ghp_xxxxxxxxxxxxxxxxxxxx and API_PASSWORD=hunter2 for example.service at "
            "b486af4a7f9eb656c772083457f3a407d2b992e0")
    installation, _ = _notice_job(update, monkeypatch, f"print({line!r}, file=sys.stderr); raise SystemExit(6)")
    with pytest.raises(UpdateError, match="^application stage restore refused; continue the retained operation$"):
        updater._run_native_update(installation)
    assert read_update(installation)["stage_error"]["detail"].strip().splitlines()[-1] == line
    (posted,) = _posted(installation)
    for secret in ("AAAAAAAAAAAAAAAAAAAA", "ghp_xxxxxxxxxxxxxxxxxxxx", "hunter2"):
        assert secret not in posted[3]
    assert ("api.telegram.org/bot[redacted]/sendMessage with [redacted] and API_PASSWORD=[redacted] "
            "for example.service at b486af4a7f9eb656c772083457f3a407d2b992e0") in posted[3]


@pytest.mark.parametrize("text, shown", [
    ("token rejected: 8888888:AAAAAAAAAAAAAAAAAAAA", "token rejected: [redacted]"),
    ("export TELEGRAM_BOT_TOKEN='8888888:AAAAAAAAAAAAAAAAAAAA'", "export TELEGRAM_BOT_TOKEN='[redacted]'"),
    ('{"password": "hunter2"}', '{"password": "[redacted]"}'),
    ("url:password=hunter2", "url:password=[redacted]"),
    ("api-key: abc123", "api-key: [redacted]"),
    ("//registry.example/:_auth=abc123", "//registry.example/:_auth=[redacted]"),
    ("gh_auth_status: ok", None),
    ("Authorization: Bearer abcdefgh12345678", "Authorization: [redacted]"),
    ("fetch https://user:hunter2@example.invalid/repo.git", "fetch https://[redacted]@example.invalid/repo.git"),
    ("fetch https://user:hunter@2@example.invalid/repo.git", "fetch https://[redacted]@example.invalid/repo.git"),
    ("//user:hunter@2@example.invalid/npm/", "//[redacted]@example.invalid/npm/"),
    ("https_proxy=user:hunter@2@example.invalid:3128", "https_proxy=[redacted]@example.invalid:3128"),
    ("proxy `user:hunter2@example.invalid:3128`", "proxy `[redacted]@example.invalid:3128`"),
    ("proxies [user:hunter2@example.invalid:3128]", "proxies [[redacted]@example.invalid:3128]"),
    ("proxy <user:hunter2@example.invalid:3128>", "proxy <[redacted]@example.invalid:3128>"),
    ("no_proxy,user:hunter2@example.invalid:3128", "no_proxy,[redacted]@example.invalid:3128"),
    ("push refused for ghp_xxxxxxxxxxxxxxxxxxxx", "push refused for [redacted]"),
    ("github_pat_" + "x" * 30, "[redacted]"),
    ("xoxb-0000000000-xxxxxxxxxxxx", "[redacted]"),
    ("sk-" + "x" * 30, "[redacted]"),
    ("key sk-" + "x" * 30, "key [redacted]"),
    ('key "sk-' + "x" * 30 + '"', 'key "[redacted]"'),
    ("key=sk-" + "x" * 30, "key=[redacted]"),
    ("key:sk-" + "x" * 30, "key:[redacted]"),
    ("GET /v1/keys/sk-" + "x" * 30, "GET /v1/keys/[redacted]"),
    ("AKIA" + "X" * 16, "[redacted]"),
    ("key Q2xhdWRsb2JieUV4YW1wbGVLZXkx ok", "key [redacted] ok"),
    # what a notice needs, which no credential shape takes
    ("?? notes/fix-disk-alert-on-a-full-disk.md", None),
    ("?? task-list-for-the-next-week.md", None),
    ("commit b486af4a7f9eb656c772083457f3a407d2b992e0", None),
    ("request 00000000-0000-4000-8000-000000000001", None),
    ("sha256 " + "4e5a6562" * 8, None),
    ("/opt/example/claudlobby/local/example/runtime/bots/worker/bot.conf", None),
    ("restoring com.claudlobby.update.0123456789abcdef.service", None),
    ("interrupted: no result within 900 s; the stage process was stopped", None),
    ("fatal: git@example.invalid:org/repo.git and git@example.invalid:22 refused", None),
    ("mail ops@example.invalid: closed, mailto:ops@example.invalid", None),
    ("//registry.example:8080/npm/left-pad@1.3.0", None),
    ("npm:left-pad@1.3.0 in node:22@sha256:" + "4e5a6562" * 8, None),
])
def test_the_notice_redacts_each_credential_shape_and_keeps_what_it_needs(text, shown):
    """#2715: the shapes the redaction takes, and what it leaves for the reader."""
    from claudlobby.git_update import _redacted
    assert _redacted(text) == (text if shown is None else shown)


def test_a_long_line_of_almost_credentials_is_read_once():
    """The updater redacts between two steps of an update. Without a longest length this line takes over 30 s."""
    from claudlobby.git_update import _redacted
    line, started = "=a:" * 50_000, time.monotonic()
    assert _redacted(line) == line and time.monotonic() - started < 10


def test_the_notice_redacts_before_it_clips():
    """#2715: a token cut by the 300-character clip is redacted whole, never left as a prefix."""
    from claudlobby.git_update import _unfinished_text
    failure = UpdateError("x" * 290 + " 8888888:AAAAAAAAAAAAAAAAAAAA")
    text = _unfinished_text("/root", {"request_id": "request", "phase": "restore"}, failure)
    assert "8888888" not in text
    assert "x" * 290 + " [redacted. Whatever it stopped" in text

@pytest.mark.parametrize("initialize", [False, True])
def test_public_continue_attaches_original_operation_without_mutable_application(update, monkeypatch, initialize):
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        scope = {"directory": str(store.root / "native"),
                 "manifests": [str(store.root / "fleet.yaml")]} if initialize else None
        record = prepare(store, target, initialization=scope)
        record.update(phase="environment", maintenance=True, job_support={}, consumers={"example.service": {"intent": {
            "installed": [{"path": str(store.root / "example.service")}], "bot_binding": None}}})
        store.save(record)
        jobs, _ = _bound_native_job(store, "running")
    installation.source.rename(installation.directory / "source-unavailable")
    monkeypatch.setattr(updater, "_application_stage", lambda *_args, **_kwargs: pytest.fail("continuation imported mutable app"))
    adapter = SimpleNamespace(call=lambda *_args, **_kwargs: SimpleNamespace(returncode=0))
    monkeypatch.setattr(updater, "_retained_job", lambda _: (jobs, installation, adapter))
    result = updater.apply_or_continue(installation)
    assert result["job"]["dispatch"] == "attached"
    assert result["update"]["request_id"] == record["request_id"]
    assert result["update"]["target"] == target and result["update"]["maintenance"]
    assert result["update"].get("initialization_scope") == scope


def _fixture_native_runner(installation):
    """Put the job's support in the source and answer its native observations from a fixture.

    Returns the native directory. No live native manager is called."""
    import hashlib
    root = Path(__file__).resolve().parents[1] / "claudlobby"
    directory = installation.data_root / "native"
    directory.mkdir()
    label = "com.claudlobby.update." + hashlib.sha256(str(installation.directory).encode()).hexdigest()[:16]
    target = label + ".service"
    values = {"Id": target, "LoadState": "loaded", "ActiveState": "active", "UnitFileState": "static",
        "FragmentPath": str(directory / target), "DropInPaths": "", "NeedDaemonReload": "no",
        "Triggers": "", "TriggeredBy": "", "WorkingDirectory": str(installation.directory),
        "Environment": "", "ExecStart": "fixture D-Bus command; exact argv is typed separately"}
    properties = "\n".join(f"{key}={value}" for key, value in values.items())
    executable = str(installation.bin / "claudlobby-update")
    (installation.native / "supervisor.sh").write_text("exit 99\n")
    # The copied runner starts in its own interpreter, even on a Mac. Freeze
    # its Linux job state beside the other fixture observations.
    with (installation.source / "claudlobby/standalone/supervisor.py").open("a") as fixture:
        fixture.write(f"""
class FixtureManager:
    def callers(self, caller, units):
        assert units == (UnitRef({str(directory / target)!r}, {target!r}),)
        return (Caller.MEMBER,)

    def update_job_exec(self, unit):
        assert unit == UnitRef({str(directory / target)!r}, {target!r})
        return ExecStart({executable!r}, ({executable!r}, "_run"), False)

    def properties(self, names):
        assert names == ({target!r},)
        return PropertyRead(0, {properties!r}, "")

    def catalog(self, names):
        return Catalog("Linux", ({str(directory)!r},))

    def state(self, unit):
        return UnitState("static", "loaded", "active")

def select(read):
    return FixtureManager()
""")
    return directory


def _bind_fixture_job(store, directory):
    """Retain the job's support and bind its definition, as a dispatch does at quiesce."""
    from claudlobby import git_update as updater
    jobs, independent, adapter = updater._prepare_job_support(store)
    job = jobs.update_job_definition(independent, manager="Linux", domain="", install_directory=directory)
    for path in (job.source, job.installed):
        path.write_bytes(job.content)
        path.chmod(0o644)
    assert type(independent) is not type(store.installation)
    jobs.bind_update_job(store, adapter, directory)


def test_copied_native_runner_verifies_retained_binding_without_src_or_env(update):
    """Fixture native observations only; no live native manager is called."""
    installation, _, _, commit = update
    directory = _fixture_native_runner(installation)
    before = commit("Retained fixture native observation provider")
    (installation.source / "templates/candidate.txt").write_text("candidate fixture\n")
    target_commit = commit("Candidate fixture update")
    _run(["git", "-C", installation.source, "checkout", "--quiet", before], installation.data_root)
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    install_updater(installation, interpreter=Path(sys.executable).resolve())
    with UpdateStore(installation) as store:
        record = prepare(store, target_commit)
        record.update(phase="quiesce", consumers={})
        store.save(record)
        _bind_fixture_job(store, directory)
        record = store.load()
        # A mechanical recovery can positively admit its native job without
        # src/env. Missing Git source then refuses safely before publication.
        record.update(phase="environment", maintenance=True, git_complete=True,
                      job_dispatch={"state": "pending", "attempt": 1}, native_install_directory=str(directory))
        store.save(record)
    installation.source.rename(installation.directory / "source-unavailable")
    assert not installation.environment.exists()
    result = subprocess.run([str(installation.bin / "claudlobby-update"), "_run"],
        env=constructed_env(), capture_output=True, text=True, timeout=30)
    assert result.returncode == 6
    assert "ModuleNotFoundError" not in result.stderr and "Traceback" not in result.stderr
    retained = read_update(installation)
    assert retained["request_id"] == record["request_id"]
    assert retained["job_dispatch"]["state"] == "finished"  # Membership gate was passed.
    assert retained["phase"] == "environment" and retained["maintenance"]


def _shared_write(top):
    """Each directory and regular file under top that group or other can write, with its mode."""
    found = {}
    for parent, directories, files in os.walk(top):
        for path in [Path(parent)] + [Path(parent) / name for name in files]:
            info = path.lstat()
            if (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)) and info.st_mode & 0o022:
                found[str(path.relative_to(top))] = oct(stat.S_IMODE(info.st_mode))
    return found


def _written(path):
    """The second a file carries. The clock can show another one, even right before or after the write."""
    return int(path.stat().st_mtime)


def _index(checkout):
    return checkout / _run(["git", "-C", checkout, "rev-parse", "--git-path", "index"], checkout).strip()


def _racy(checkout):
    """The files Git reads again on every look: its index holds them with the index's own second or a later one."""
    second = _written(_index(checkout))
    listed = _run(["git", "-C", checkout, "ls-files", "--debug"], checkout)
    return [name for name, seconds in re.findall(r"^(\S.*)\n(?:  .*\n)*?  mtime: (\d+):", listed, re.MULTILINE)
            if int(seconds) >= second]


@pytest.mark.parametrize("worktree", [False, True], ids=["installation", "candidate"])
def test_a_refreshed_index_leaves_git_no_file_to_read_again(update, monkeypatch, tmp_path, worktree):
    """#3529: refreshed in the second the files were written, the index stays racy. The updater waits it out.

    The files and the index get a second that is over, and the updater a clock that still shows it."""
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    checkout = tmp_path / "candidate" if worktree else installation.source
    if worktree:
        _run(["git", "-C", installation.source, "worktree", "add", "--detach", checkout, target], tmp_path)
    second, done, git = int(time.time()) - 10, [], updater._git
    files = _run(["git", "-C", checkout, "ls-files"], checkout).splitlines()
    for name in files:
        os.utime(checkout / name, (second, second), follow_symlinks=False)
    _run(["git", "-C", checkout, "update-index", "-q", "--refresh", "--force-write-index"], tmp_path)
    os.utime(_index(checkout), (second, second))
    assert files and _racy(checkout) == files
    monkeypatch.setattr(updater, "time", SimpleNamespace(**{**vars(time), "time": lambda: second + 0.25, "sleep": done.append}))
    monkeypatch.setattr(updater, "_git", lambda *args, **options: (
        done.append("refresh") if "update-index" in args else None, git(*args, **options))[1])
    updater._fresh_index(installation, checkout)
    assert done == [0.75, "refresh"], "the refresh began in the index's own second"
    assert _racy(checkout) == [] and "" == _run(["git", "-C", checkout, "status", "--porcelain"], tmp_path)


def test_a_refresh_never_hides_a_change_nor_another_gits_index(update, monkeypatch, tmp_path):
    """#3529: a change of the same size, made in the index's own second, shows only while the index keeps its time."""
    from claudlobby import git_update as updater
    installation, _, _, _ = update
    path, index = installation.source / "templates/changed.txt", installation.source / ".git/index"
    for _ in range(10):
        time.sleep(1 - time.time() % 1)
        path.write_text("one\n")
        first = _written(path)
        _run(["git", "-C", installation.source, "add", path], tmp_path)
        path.write_text("two\n")
        if first == _written(index) == _written(path):
            break
    else:
        pytest.skip("this computer cannot stage a file and change it within one second")
    updater._fresh_index(installation, installation.source)
    assert _run(["git", "-C", installation.source, "status", "--porcelain"], tmp_path) == "AM templates/changed.txt\n"
    # Another Git's index, written while the copy was refreshed, stays.
    path.write_text("one\n")
    git = updater._git
    def meanwhile(installation, *args, **options):
        result = git(installation, *args, **options)
        if "update-index" in args:
            (installation.source / "templates/other.txt").write_text("staged by a person\n")
            _run(["git", "-C", installation.source, "add", "templates/other.txt"], tmp_path)
        return result
    monkeypatch.setattr(updater, "_git", meanwhile)
    updater._fresh_index(installation, installation.source)
    assert "templates/other.txt" in _run(["git", "-C", installation.source, "diff", "--cached", "--name-only"], tmp_path)
    assert _index_files(installation) == ["index"] and index.is_file()
    # So does the index of a Git that ends just as the refresh looks for its lock.
    monkeypatch.setattr(updater, "_git", git)
    theirs, exists = index.with_name("theirs"), os.path.lexists
    shutil.copy2(index, theirs)
    inode = theirs.stat().st_ino
    def ending(path):
        if Path(path).name == "index.lock" and theirs.exists():
            os.replace(theirs, index)
        return exists(path)
    monkeypatch.setattr(os.path, "lexists", ending)
    updater._fresh_index(installation, installation.source)
    assert index.stat().st_ino == inode and _index_files(installation) == ["index"]


@pytest.mark.parametrize("phase", ["quiesce", "git", "environment", "publish", "restore"])
def test_a_run_that_goes_on_refreshes_the_index_before_its_first_look(update, monkeypatch, phase):
    """#3529: whichever updater left the record, and with the team already stopped."""
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    calls = []
    def look(_installation):
        calls.append("look")
        raise UpdateError("the first look")
    monkeypatch.setattr(updater, "_fresh_index", lambda _installation, checkout: calls.append(checkout))
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record.update(phase=phase, maintenance=phase in {"git", "environment", "publish"})
        store.save(record)
        monkeypatch.setattr(updater, "_head", look)
        with pytest.raises(UpdateError, match="the first look"):
            updater._run_prepared_update(store)
    assert calls == [installation.source, "look"]


@pytest.mark.parametrize("cause", ["another Git changes it, or was cut off", "Permission denied"],
                         ids=["leftover-lock", "read-only"])
def test_a_failed_index_refresh_is_one_line_and_the_update_goes_on(update, monkeypatch, capsys, cause):
    """A run past its merge: no lock on the index can stop it any more."""
    from claudlobby import git_update as updater
    installation, _ = _notice_job(update, monkeypatch, 'record.update(phase="done", health_errors={})')
    git = installation.source / ".git"
    if cause.startswith("another Git"):
        (git / "index.lock").touch()
    else:
        git.chmod(0o500)
    try:
        assert updater.healthy_done(updater._run_native_update(installation))
    finally:
        git.chmod(0o700)
    line, = [line for line in capsys.readouterr().err.splitlines() if "index" in line]
    assert line.startswith("claudlobby update: Git's index was not refreshed, so its checks stay slow: ")
    assert cause in line and ("/.git/index.lock" in line) is cause.startswith("another Git")
    assert not [name for name in _index_files(installation) if name.startswith("index.claudlobby-")]
    assert "stage_error" not in read_update(installation) and _posted(installation) == _events(installation) == []


def test_native_runner_writes_its_cutover_private_under_a_group_umask(update):
    """The job inherits its manager's umask, 002 for an Ubuntu account in a group of its own.

    Under it the Git cutover once wrote each changed file 664 and each new directory 775,
    and the owner guide refused that source. Fixture native observations only."""
    installation, _, _, commit = update
    directory = _fixture_native_runner(installation)
    before = commit("Retained fixture native observation provider")
    (installation.source / "templates/candidate.txt").write_text("changed by the update\n")
    (installation.source / "templates/added").mkdir()
    (installation.source / "templates/added/new.txt").write_text("added by the update\n")
    target_commit = commit("Candidate fixture update")
    _run(["git", "-C", installation.source, "checkout", "--quiet", before], installation.data_root)
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    install_updater(installation, interpreter=Path(sys.executable).resolve())
    with UpdateStore(installation) as store:
        record = prepare(store, target_commit, consumers={})
        record["phase"] = "quiesce"
        store.save(record)
        _bind_fixture_job(store, directory)
        record = store.load()
        # Quiet holds for an empty roster: the job runs the cutover itself.
        record.update(phase="git", maintenance=True, job_dispatch={"state": "pending", "attempt": 1},
                      native_install_directory=str(directory))
        store.save(record)
    # The fixture's own modes follow the test's umask: start from a tree with no shared write.
    for parent, _, files in os.walk(installation.source):
        for path in [Path(parent)] + [Path(parent) / name for name in files]:
            if not path.is_symlink():
                path.chmod(stat.S_IMODE(path.lstat().st_mode) & ~0o022)
    assert not installation.environment.exists()
    result = subprocess.run([str(installation.bin / "claudlobby-update"), "_run"],
        env=constructed_env(), capture_output=True, text=True, timeout=60, umask=0o002)
    # With no environment, publication refuses after the cutover has run.
    assert result.returncode == 6, result.stderr
    assert "application stage interpreter is unavailable" in result.stderr
    retained = read_update(installation)
    assert retained["git_complete"] and retained["phase"] == "environment"
    assert _run(["git", "-C", installation.source, "rev-parse", "HEAD"], installation.data_root).strip() == target_commit
    assert (installation.source / "templates/candidate.txt").read_text() == "changed by the update\n"
    assert (installation.source / "templates/added/new.txt").read_text() == "added by the update\n"
    assert _shared_write(installation.source) == {}
    # The cutover wrote its files in the index's own second: the refresh after it left none to read again (#3529).
    assert _racy(installation.source) == []


def test_public_continue_attaches_while_native_runner_holds_update_lock(update, monkeypatch):
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record.update(phase="quiesce", consumers={})
        store.save(record)
        jobs, _ = _bound_native_job(store, "running")
        adapter = SimpleNamespace(call=lambda *_args, **_kwargs: SimpleNamespace(returncode=0))
        monkeypatch.setattr(updater, "_retained_job", lambda _: (jobs, installation, adapter))
        result = updater.apply_or_continue(installation, target=target)
        assert result["job"]["dispatch"] == "attached"
        assert result["update"]["request_id"] == record["request_id"]
        with pytest.raises(UpdateError, match="frozen target"):
            updater.apply_or_continue(installation, target="f" * 40)


@pytest.mark.parametrize('changed', [False, True])
def test_explicit_same_commit_apply_renders_config_but_continue_retains_completed_receipt(update, monkeypatch, changed):
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    installation, before, _, _ = update
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    authored = installation.data_root / 'authored-fleet.yaml'
    authored.write_text('original configuration')
    with UpdateStore(installation) as store:
        original = prepare(store, before)
        original.update(phase='done', maintenance=False)
        store.save(original)
    calls = []
    def application(store, stage, **kwargs):
        calls.append(stage)
        assert stage in {'authorize', 'retire-render'}
        if stage == 'authorize':
            return {'interpreter': sys.executable, 'directory': str(store.root / 'units')}
        assert store.load()['request_id'] == original['request_id']
    monkeypatch.setattr(updater, '_application_stage', application)
    def render(store, **kwargs):
        calls.append(('render', authored.read_text()))
        row = store.load()
        assert row['request_id'] != original['request_id'] and row['before'] == row['target'] == before
        row['candidate_render'] = 'd' * 64
        store.save(row)
    monkeypatch.setattr(updater, 'prepare_candidate_render', render)
    def prepare_application(store, **kwargs):
        calls.append('prepare')
        row = store.finalize_prepare(config_fingerprint='d' * 64, scope={})
        row.update(phase='quiesce', native_install_directory=str(kwargs['install_directory']),
                   previous_config='e' * 64, candidate_config={'fingerprint': ('f' if changed else 'e') * 64})
        store.save(row)
    monkeypatch.setattr(updater, 'prepare_application_operation', prepare_application)
    def bind(store, *_args):
        calls.append('bind-job')
        row = store.load(); row['updater_job'] = {}; store.save(row)
    jobs = SimpleNamespace(prepare_update_job=lambda *_a: calls.append('prepare-job'), bind_update_job=bind)
    monkeypatch.setattr(updater, '_prepare_job_support', lambda _store: (jobs, installation, None))
    monkeypatch.setattr(updater, '_dispatch_update_job', lambda _store: ({'dispatch': 'prepared'}, None))
    continued = updater.apply_or_continue(installation)
    assert continued['dispatch'] == 'nothing_pending' and continued['update'] == original
    assert calls == ['authorize']
    calls.clear()
    if changed:
        authored.write_text('reviewed configuration change')
    else:
        # Equal desired snapshot does not prove owned generated bytes are intact.
        (installation.data_root / 'generated.txt').write_text('edited generated bytes')
    result = updater.apply_or_continue(installation, target=before)
    assert calls[:4] == ['authorize', 'retire-render', ('render', authored.read_text()), 'prepare']
    assert result['update']['request_id'] != original['request_id']
    assert result['job']['dispatch'] == 'prepared' and calls[4:] == ['prepare-job', 'bind-job']
    assert result['update']['phase'] == 'quiesce'


def _completed_render(store, before):
    from claudlobby.config_plan import ConfigPlanBuilder
    builder = ConfigPlanBuilder(store.root, effects={})
    builder.file(store.root / "generated.txt", b"owned generated bytes")
    rendered = builder.freeze(before)
    record = store.prepare(before, config_fingerprint=rendered.fingerprint, scope={},
                           request_id="00000000-0000-4000-8000-000000000001")
    record.update(phase="done", maintenance=False, config_committed=True, health_errors={})
    store.save(record)
    return rendered, record


@pytest.fixture
def rollover(update, monkeypatch):
    """A completed operation. Run retirement in process, keeping the coordinator's error handling."""
    from claudlobby import git_update as updater
    from claudlobby.update_entry import _retire_completed_render
    installation, before, _, _ = update
    _stage_python(installation)
    with UpdateStore(installation) as store:
        rendered, done = _completed_render(store, before)

    def run_stage(store, stage, command, **kwargs):
        if stage == "authorize":
            reply = {"directory": str(installation.data_root), "revision": before}
            return subprocess.CompletedProcess(command, 0, json.dumps(reply), "")
        assert stage == "retire-render"
        _retire_completed_render(store)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(updater, "_run_stage", run_stage)
    monkeypatch.setattr(updater, "_dispatch_locked", lambda *_: pytest.fail("unexpected dispatch"))
    return rendered, done, _saves(monkeypatch)


@pytest.mark.parametrize("stage", ["authorize", "retire-render"])
def test_failure_before_retirement_never_records_a_successor(update, rollover, monkeypatch, stage):
    from claudlobby import git_update as updater
    from claudlobby.config_plan import path_state
    installation, _, target, _ = update
    rendered, done, saves = rollover
    original = path_state(rendered.directory)
    receipt = installation.data_root / "state/update.json"
    prior = receipt.read_bytes()
    run_stage = updater._run_stage

    def interrupt(store, name, *args, **kwargs):
        if name == stage:
            raise subprocess.TimeoutExpired(name, 1200)
        return run_stage(store, name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(updater, "_run_stage", interrupt)
        said = ("stage authorize interrupted before an update operation was recorded" if stage == "authorize"
                else f"^The update stopped during {stage}: interrupted: .* Run host update continue to go on.$")
        with pytest.raises(UpdateError, match=said):
            updater.apply_or_continue(installation, target=target)
    retained = read_update(installation)
    if stage == "authorize":
        assert not saves and receipt.read_bytes() == prior
        assert retained == done
    else:
        assert saves == [retained] and retained["stage_error"]["stage"] == stage
        assert retained == {**done, "stage_error": retained["stage_error"]}
    assert updater.apply_or_continue(installation) == {"dispatch": "nothing_pending", "update": retained}
    assert path_state(rendered.directory) == original


def test_failed_publication_proof_leaves_the_predecessor_healthy(update, rollover, monkeypatch):
    from claudlobby import git_update as updater

    installation, _, _, _ = update
    rendered, done, saves = rollover
    with UpdateStore(installation) as store:
        with monkeypatch.context() as patch:
            patch.setattr(updater, "_run_stage", lambda *args, **kwargs:
                          subprocess.CompletedProcess([], 1, "", "notice observation unavailable"))
            with pytest.raises(UpdateError, match="notice observation unavailable"):
                updater._application_stage(store, "retire-render", require_basis="software")
        assert store.load() == done and not saves and rendered.directory.exists()
        updater._application_stage(store, "retire-render", require_basis="software")
        assert updater.healthy_done(store.load()) and not rendered.directory.exists()


@pytest.mark.parametrize("lost_reply", [False, True], ids=["before-save", "lost-reply"])
def test_only_the_first_successor_save_binds_the_next_request(update, rollover, monkeypatch, lost_reply):
    from claudlobby import git_update as updater
    installation, before, target, _ = update
    rendered, done, saves = rollover
    door = _installed_door(installation)
    attempts, save = [], UpdateStore.save

    def interrupt(store, record):
        if record["phase"] != "prepare":
            return save(store, record)
        attempts.append(deepcopy(record))
        if lost_reply:
            save(store, record)
        raise InterruptedError("successor save")

    with monkeypatch.context() as patch:
        patch.setattr(UpdateStore, "save", interrupt)
        with pytest.raises(InterruptedError, match="successor save"):
            updater.apply_or_continue(installation, target=target)
    successor, = attempts
    request = successor["request_id"]
    assert request != done["request_id"] and successor["target"] == target
    assert not successor["finalized"] and not successor["maintenance"]
    assert "render_retirement" not in successor and "job_dispatch" not in successor
    retired = saves[0]
    journal = retired["render_retirement"]
    assert retired == {**done, "render_retirement": journal} and not rendered.directory.exists()
    assert set(journal) == {"directories", "files", "fingerprint"} and journal["fingerprint"] == rendered.fingerprint
    assert saves == ([retired, successor] if lost_reply else [retired])
    # Read the surviving record through a fresh process before attempting recovery.
    status = door("status", "--full")
    assert status.returncode == 0, status.stderr
    assert json.loads(status.stdout)["update"] == saves[-1]
    if not lost_reply:
        assert updater.apply_or_continue(installation) == {"dispatch": "nothing_pending", "update": retired}
        # The journal describes deleted files only. Even a different revision and UUID can still win.
        with UpdateStore(installation) as store:
            alternate = store.prepare_target(before, request_id="00000000-0000-4000-8000-000000000002")
            assert saves == [retired, alternate] and alternate["target"] == before
    else:
        with UpdateStore(installation) as store:
            assert store.prepare_target(target, request_id=request) == successor
            with pytest.raises(UpdateError, match="current operation differs"):
                store.prepare_target(target, request_id=done["request_id"])
            with pytest.raises(UpdateError, match="current operation differs"):
                store.prepare_target(before, request_id=request)
            assert store.load() == successor and saves == [retired, successor]
    assert installation.preflight() == before


@pytest.mark.parametrize('defect', [None, 'foreign', 'foreign-blob', 'changed', 'pending', 'health-errors'])
def test_completed_render_retirement_preserves_unknown_or_pending_scratch(update, defect):
    from claudlobby.config_plan import PlanError
    from claudlobby.update_entry import _retire_completed_render
    installation, before, _, _ = update
    with UpdateStore(installation) as store:
        rendered, record = _completed_render(store, before)
        if defect == 'pending':
            record['phase'] = 'quiesce'
            store.save(record)
        if defect == 'health-errors':
            record['health_errors'] = ['unknown stop']
            store.save(record)
        if defect == 'foreign':
            (rendered.directory / 'foreign.txt').write_text('retain')
        if defect == 'foreign-blob':
            (rendered.directory / 'files' / ('f' * 64)).write_text('retain')
        if defect == 'changed':
            (rendered.directory / 'render.json').write_text('{}')
        if defect is not None:
            with pytest.raises((UpdateError, PlanError)):
                _retire_completed_render(store)
            assert rendered.directory.exists() and store.load() == record
        else:
            _retire_completed_render(store)
            retired = store.load()
            assert not rendered.directory.exists() and retired['request_id'] == record['request_id']
            assert retired['render_retirement']['fingerprint'] == rendered.fingerprint
            _retire_completed_render(store)  # Crash after retirement, before new preparation.
            assert store.load() == retired


@pytest.mark.parametrize('remaining_change', [None, 'foreign', 'bytes', 'mode', 'link', 'lost-journal', 'wrong-journal'])
def test_completed_render_retirement_resumes_partial_deletion_without_deleting_foreign_paths(update, monkeypatch,
                                                                                           remaining_change):
    from claudlobby.config_plan import PlanError
    from claudlobby.update_entry import _retire_completed_render
    installation, before, _, _ = update
    with UpdateStore(installation) as store:
        rendered, record = _completed_render(store, before)
        unlink = Path.unlink
        def interrupted(path, *args, **kwargs):
            unlink(path, *args, **kwargs)
            if path.parent == rendered.directory / 'files':
                raise OSError('interrupted after first owned blob deletion')
        with monkeypatch.context() as patch:
            patch.setattr(Path, 'unlink', interrupted)
            with pytest.raises(OSError, match='interrupted'):
                _retire_completed_render(store)
        retained = store.load()
        assert retained['render_retirement']['fingerprint'] == rendered.fingerprint
        assert not list((rendered.directory / 'files').iterdir())
        manifest = rendered.directory / 'render.json'
        if remaining_change == 'foreign':
            (rendered.directory / 'foreign.txt').write_text('retain foreign bytes')
        elif remaining_change == 'bytes':
            manifest.write_text('{}')
        elif remaining_change == 'mode':
            manifest.chmod(0o644)
        elif remaining_change == 'link':
            manifest.unlink()
            manifest.symlink_to(store.root / 'generated.txt')
        elif remaining_change == 'lost-journal':
            retained.pop('render_retirement')
            store.save(retained)
        elif remaining_change == 'wrong-journal':
            retained['render_retirement']['fingerprint'] = SHA
            store.save(retained)
        if remaining_change is not None:
            with pytest.raises(PlanError if remaining_change == 'lost-journal' else UpdateError):
                _retire_completed_render(store)
            assert manifest.exists() or manifest.is_symlink()
            assert store.load() == retained
            if remaining_change == 'foreign':
                assert (rendered.directory / 'foreign.txt').read_text() == 'retain foreign bytes'
        else:
            _retire_completed_render(store)
            assert not rendered.directory.exists() and store.load() == retained


@pytest.mark.parametrize("defect", ["missing", "extra", "target", "intent"])
def test_independent_quiet_refuses_changed_consumer_consent_before_native_reads(update, monkeypatch, defect):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target, consumers={"example.service": {"intent": {
            "installed": [], "bot_binding": None}}})
        if defect == "missing":
            record["consumers"].clear()
        elif defect == "extra":
            record["consumers"]["foreign.service"] = {"intent": {"target": "foreign.service"}}
        elif defect == "target":
            record["consumers"]["example.service"]["intent"]["target"] = "foreign.service"
        else:
            record["consumers"]["example.service"]["intent"]["installed"] = [{"path": "/foreign.service"}]
        store.save(record)
        monkeypatch.setattr(updater.subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("native read"))
        with pytest.raises(UpdateError, match="original consent"):
            updater._independent_quiet(store)
        assert store.load()["quiet"] == {}


def test_initialization_scope_is_frozen_before_configuration_finalization(update):
    installation, _, target, _ = update
    scope = {"directory": str(installation.data_root / "native"),
             "manifests": [str(installation.data_root / "fleet.yaml")]}
    with UpdateStore(installation) as store:
        staged = store.prepare_target(target, request_id="00000000-0000-4000-8000-000000000001",
                                      initialization_scope=scope)
        assert staged["initialization_scope"] == scope and not staged["finalized"]
        other = {**scope, "manifests": [str(store.root / "other/fleet.yaml")]}
        with pytest.raises(UpdateError, match="original frozen"):
            store.prepare_target(target, request_id=staged["request_id"], initialization_scope=other)
        changed = store.load()
        changed["initialization_scope"] = other
        with pytest.raises(UpdateError, match="frozen initialization"):
            store.save(changed)
        store.finalize_prepare(config_fingerprint=SHA, scope={})
        changed = store.load()
        changed["initialize"] = False
        with pytest.raises(UpdateError, match="invalid or unsupported"):
            store.save(changed)
        assert store.load()["initialization_scope"] == scope
        assert store.load()["request_id"] == staged["request_id"]


@pytest.mark.parametrize("defect", ["relative", "duplicate", "not-manifest", "mixed-fields"])
def test_initialization_rejects_malformed_scope_before_record_or_native_effects(update, monkeypatch, defect):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    scope = {"directory": str(installation.data_root / "native"),
             "manifests": [str(installation.data_root / "fleet.yaml")]}
    if defect == "relative":
        scope["directory"] = "relative"
    elif defect == "duplicate":
        scope["manifests"] *= 2
    elif defect == "not-manifest":
        scope["manifests"] = [str(installation.data_root / "projects.yaml")]
    else:
        scope["release_id"] = "r-" + "a" * 64
    monkeypatch.setattr(updater, "_application_stage", lambda *_args, **_kwargs: pytest.fail("authorize"))
    with pytest.raises(UpdateError, match="initialization"):
        updater.apply_or_continue(installation, target=target, initialization=scope)
    assert read_update(installation) is None


def test_initialization_scope_may_name_no_team_files(update):
    """A computer may be started with no team: an empty list is a scope, and every other check stays."""
    from claudlobby.git_update import _initialization_scope
    installation, _, target, _ = update
    scope = {"directory": str(installation.data_root.parent / "native"), "manifests": []}
    assert _initialization_scope(scope) == scope
    for defect in ({**scope, "directory": "relative"}, {**scope, "manifests": ()},
                   {**scope, "release_id": "r-" + "a" * 64}, {"directory": scope["directory"]}):
        with pytest.raises(UpdateError, match="initialization"):
            _initialization_scope(defect)
    with UpdateStore(installation) as store:
        staged = store.prepare_target(target, request_id="00000000-0000-4000-8000-000000000001",
                                      initialization_scope=scope)
        assert staged["initialization_scope"] == scope
        with pytest.raises(UpdateError, match="original frozen"):
            store.prepare_target(target, request_id=staged["request_id"], initialization_scope={
                **scope, "manifests": [str(installation.data_root / "fleet.yaml")]})


@pytest.mark.parametrize("defect", [None, "bot", "active-config", "unobserved-directory"])
def test_initial_authority_uses_cold_operator_gate_and_observed_native_placement(update, monkeypatch, defect):
    import platform
    from types import SimpleNamespace
    from claudlobby import update_entry, supervision_inventory
    from claudlobby.commands import operator_context
    from claudlobby.command_result import CommandFailure
    installation, before, _, _ = update
    manifest = installation.data_root / "fleet.yaml"
    manifest.write_text("fleet: {name: example}\n")
    directory = installation.data_root.parent / "native-units"
    scope = {"directory": str(directory), "manifests": [str(manifest)]}
    events = []
    package = SimpleNamespace(source_revision=before)
    if defect == "bot":
        monkeypatch.setenv("BOT_ID", "worker")
    else:
        monkeypatch.setattr(operator_context, "require_operator_context", lambda root=None:
                            events.append(("operator", root)))
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    observed = directory if defect != "unobserved-directory" else directory.parent / "other-native"
    def catalog():
        events.append("svc_inventory_catalog")
        return f"manager\tLinux\ndirectory\t{observed}\n"
    monkeypatch.setattr(supervision_inventory, "Adapter", lambda _: SimpleNamespace(catalog=catalog))
    with UpdateStore(installation) as store:
        if defect == "active-config":
            (store.state / "config.json").write_text("unrelated active evidence")
        if defect is None:
            assert update_entry._authorize_initialization(store, scope, package) == {
                "directory": str(directory), "revision": before}
            assert events == [("operator", None), "svc_inventory_catalog"]
        elif defect == "bot":
            with pytest.raises(CommandFailure, match="operator shell"):
                update_entry._authorize_initialization(store, scope, package)
            assert events == []
        elif defect == "active-config":
            with pytest.raises(UpdateError, match="existing active"):
                update_entry._authorize_initialization(store, scope, package)
            assert events == [("operator", None)]
        else:
            with pytest.raises(UpdateError, match="not observed"):
                update_entry._authorize_initialization(store, scope, package)
        assert store.load() is None
        assert not (store.root / "state/plane/plane.db").exists()


def test_initial_apply_authorizes_before_effects_and_continue_retains_same_scope_request(update, monkeypatch):
    from claudlobby import git_update as updater
    installation, before, target, _ = update
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    manifest = installation.data_root / "fleet.yaml"
    manifest.write_text("fleet: {name: example}\n")
    scope = {"directory": str(installation.data_root.parent / "native"), "manifests": [str(manifest)]}
    calls = []
    def authorize(store, stage, **kwargs):
        assert stage == "authorize" and kwargs == {"initialization": scope}
        calls.append("authorize")
        if store.load() is not None:
            assert store.load()["initialization_scope"] == scope
        return {"directory": scope["directory"], "interpreter": str(Path(sys.executable).resolve()),
                "revision": before}
    monkeypatch.setattr(updater, "_application_stage", authorize)
    def interrupt(store, **_kwargs):
        assert calls[-1] == "authorize"
        assert store.load()["initialization_scope"] == scope
        calls.append("candidate")
        raise OSError("preparation interrupted before dependencies")
    monkeypatch.setattr(updater, "prepare_candidate_render", interrupt)
    with pytest.raises(OSError, match="preparation interrupted"):
        updater.apply_or_continue(installation, target=target, initialization=scope)
    original = read_update(installation)
    with pytest.raises(OSError, match="preparation interrupted"):
        updater.apply_or_continue(installation)
    assert read_update(installation)["request_id"] == original["request_id"]
    assert read_update(installation)["initialization_scope"] == scope
    with pytest.raises(UpdateError, match="original frozen"):
        updater.apply_or_continue(installation, initialization={**scope, "directory": scope["directory"] + "-other"})
    assert calls == ["authorize", "candidate", "authorize", "candidate"]
    assert installation.preflight() == before


@pytest.mark.parametrize("replace_after_dispatch", [False, True])
def test_first_install_preview_retains_original_operation_for_continue(update, monkeypatch, replace_after_dispatch):
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    installation, before, target, _ = update
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    scope = {"directory": str(installation.data_root / "native"),
             "manifests": [str(installation.data_root / "fleet.yaml")]}
    calls = []
    def authorize(_store, stage, **kwargs):
        assert stage == "authorize" and kwargs == {"initialization": scope}
        return {"directory": scope["directory"], "interpreter": str(Path(sys.executable).resolve())}
    def render(store, **_kwargs):
        calls.append("render")
        record = store.load(); record["candidate_render"] = SHA; store.save(record)
    def finalize(store, **_kwargs):
        calls.append("finalize")
        record = store.load()
        store.prepare(target, config_fingerprint=SHA, scope={}, request_id=record["request_id"])
        record = store.load()
        record.update(phase="quiesce", native_install_directory=scope["directory"])
        store.save(record)
    def support(store):
        calls.append("native")
        jobs, job = _bound_native_job(store)
        jobs.prepare_update_job = lambda *_: None
        jobs.bind_update_job = lambda *_: None
        def run(*_args, **_kwargs):
            if replace_after_dispatch:
                replacement = read_update(installation)
                replacement["request_id"] = "00000000-0000-4000-8000-000000000099"
                updater._write(store.state / "update.json", json.dumps(replacement).encode())
            return {"dispatch": "started"}
        jobs.run_update_job = run
        return jobs, installation, SimpleNamespace()
    monkeypatch.setattr(updater, "_application_stage", authorize)
    monkeypatch.setattr(updater, "prepare_candidate_render", render)
    monkeypatch.setattr(updater, "prepare_application_operation", finalize)
    monkeypatch.setattr(updater, "_prepare_job_support", support)
    monkeypatch.setattr(updater, "_retained_job", lambda store: support(store))
    result = updater.apply_or_continue(installation, target=target, initialization=scope, prepare_only=True)
    with UpdateStore(installation) as borrowed:
        prepared = updater._prepare_update_locked(borrowed, target=target, initialization=scope, prepare_only=True)
        assert prepared == result["update"]
        with pytest.raises(updater.UpdateBusyError):
            with UpdateStore(installation):
                pytest.fail("first preparation released its authoring lock")
    assert result["dispatch"] == "prepared" and calls == ["render", "finalize"]
    original = result["update"]
    assert original["phase"] == "quiesce" and original["initialization_scope"] == scope
    assert "updater_job" not in original and installation.preflight() == before
    if replace_after_dispatch:
        with pytest.raises(UpdateError, match=original["request_id"]):
            updater.apply_or_continue(installation, expected_request_id=original["request_id"])
        assert read_update(installation)["request_id"] == "00000000-0000-4000-8000-000000000099"
        return
    resumed = updater.apply_or_continue(installation, expected_request_id=original["request_id"])
    assert resumed["job"]["dispatch"] == "started" and "native" in calls
    assert resumed["update"]["request_id"] == original["request_id"]
    assert resumed["update"]["initialization_scope"] == scope
    assert calls.count("render") == calls.count("finalize") == 1
    with pytest.raises(UpdateError, match="undispatched first-install"):
        updater.apply_or_continue(installation, prepare_only=True)


def test_preview_refuses_noninitial_or_busy_operations_without_effects(update, monkeypatch):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with pytest.raises(UpdateError, match="process lock"):
        updater._prepare_update_locked(UpdateStore(installation), target=target, prepare_only=True)
    with pytest.raises(UpdateError, match="undispatched first-install"):
        updater.apply_or_continue(installation, target=target, prepare_only=True)
    assert read_update(installation) is None
    with UpdateStore(installation) as store:
        original = prepare(store, target)
        with pytest.raises(updater.UpdateBusyError, match="original operation"):
            updater.apply_or_continue(installation, prepare_only=True)
        assert store.load() == original
    with pytest.raises(UpdateError, match="explicit boolean"):
        updater.apply_or_continue(installation, prepare_only="yes")
    assert read_update(installation) == original


@pytest.mark.parametrize("busy", [False, True])
def test_expected_request_refuses_replacement_before_effects(update, monkeypatch, busy):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    def no_effect(*_args, **_kwargs):
        pytest.fail("replacement operation must not be authorized, prepared or dispatched")
    monkeypatch.setattr(updater, "_application_stage", no_effect)
    monkeypatch.setattr(updater, "_retained_job", no_effect)
    monkeypatch.setattr(updater, "_prepare_job_support", no_effect)
    with UpdateStore(installation) as store:
        original = prepare(store, target)
        replacement = deepcopy(original)
        replacement["request_id"] = "00000000-0000-4000-8000-000000000099"
        updater._write(store.state / "update.json", json.dumps(replacement).encode())
        if busy:
            with pytest.raises(UpdateError, match=original["request_id"]):
                updater.apply_or_continue(installation, expected_request_id=original["request_id"])
    if not busy:
        with pytest.raises(UpdateError, match=original["request_id"]):
            updater.apply_or_continue(installation, expected_request_id=original["request_id"])
    assert read_update(installation) == replacement


def test_initial_render_uses_original_manifests_and_candidate_resources_with_final_runtime_paths(update, monkeypatch):
    from claudlobby import update_entry, active_config
    from claudlobby.standalone.resources import get_resources
    installation, _, target, _ = update
    root_manifest = installation.data_root / "fleet.yaml"
    root_manifest.write_text("fleet: {name: example}\n")
    overlay = installation.data_root / "local/second"
    overlay.mkdir(parents=True)
    (overlay / "fleet.yaml").write_text("fleet: {name: second}\n")
    scope = {"directory": str(installation.data_root.parent / "native"),
             "manifests": [str(root_manifest), str(overlay / "fleet.yaml")]}
    with UpdateStore(installation) as store:
        record = store.prepare_target(target, request_id="00000000-0000-4000-8000-000000000001",
                                      initialization_scope=scope)
        source = store.work / "candidate"
        _run(["git", "-C", installation.source, "worktree", "add", "--detach", source, target], store.root)
        package = get_resources(installation=installation, checkout=source)
        monkeypatch.setattr(active_config, "read_current_config", lambda *_args, **_kwargs:
                            pytest.fail("initial render cannot read sealed/current configuration"))
        paths = update_entry._render_paths(store, record, package)
        assert {str(path.fleet_yaml) for path in paths} == set(scope["manifests"])
        assert all(path.package.library == source / "library" for path in paths)
        assert all(path.package.source_revision == target for path in paths)
        assert all(path.package.runtime_native == installation.native for path in paths)
        assert all(path.package.runtime_library == installation.source / "library" for path in paths)
        assert store.load()["request_id"] == record["request_id"]


def _prepared_update_remote(update, tmp_path):
    """A new commit exists only in an explicit local Git remote, never fetched yet."""
    from claudlobby.git_update import _digest
    installation, before, _, _ = update
    remote = tmp_path / "trusted-remote"
    _run(["git", "clone", "--quiet", "--no-hardlinks", installation.source, remote], tmp_path)
    _run(["git", "-C", remote, "checkout", "--quiet", "-b", "updates", update[2]], tmp_path)
    (remote / "templates/day-two.txt").write_text("new upstream source\n")
    _run(["git", "-C", remote, "add", "."], tmp_path)
    _run(["git", "-C", remote, "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
          "commit", "--quiet", "-m", "Day-two update"], tmp_path)
    target = _run(["git", "-C", remote, "rev-parse", "HEAD"], tmp_path).strip()
    interpreter = Path(sys.executable).resolve()
    receipt = {"schema": 1, "purpose": "installation-preparation-only",
        "installation": str(installation.directory), "data_root": str(installation.data_root),
        "remote": str(remote), "ref": "refs/heads/updates", "interpreter": str(interpreter),
        "interpreter_sha256": _digest(interpreter.read_bytes()), "revision": before,
        "lock_sha256": _digest(LOCK), "environment_owned": True, "complete": True}
    (installation.directory / "preparation.json").write_text(json.dumps(receipt))
    install_launcher(installation, interpreter=interpreter)
    return installation, before, target, receipt


def _stop_after_public_target(monkeypatch):
    """Substitute authorization/candidate boundaries, retaining real Git/UpdateStore."""
    from claudlobby import git_update as updater
    calls = []
    def application(store, stage, **kwargs):
        calls.append(stage)
        assert stage == "authorize"
        return {"directory": str(store.root / "native"), "interpreter": str(Path(sys.executable).resolve())}
    monkeypatch.setattr(updater, "_application_stage", application)
    def render(store, **kwargs):
        raise UpdateError("target frozen before candidate effects") from InterruptedError("the test ends it here")
    monkeypatch.setattr(updater, "prepare_candidate_render", render)
    return calls


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("after_update", [False, True])
def test_public_apply_fetches_missing_commit_only_from_prepared_source(
        update, tmp_path, monkeypatch, explicit, after_update):
    from claudlobby import git_update as updater
    installation, before, target, receipt = _prepared_update_remote(update, tmp_path)
    if after_update:
        _run(["git", "-C", installation.source, "checkout", "--quiet", update[2]], tmp_path)
        before = update[2]  # The completed bootstrap receipt intentionally keeps its initial revision.
    assert updater._git(installation, "cat-file", "-e", target, check=False).returncode != 0
    calls = _stop_after_public_target(monkeypatch)
    actual_git, fetches = updater._git, []
    def git(current, *args, **kwargs):
        if "fetch" in args:
            assert calls == ["authorize"] and read_update(installation) is None
            fetches.append(args)
        return actual_git(current, *args, **kwargs)
    monkeypatch.setattr(updater, "_git", git)
    # Ambient Git selectors cannot redirect either preflight or fetch.
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "foreign.git"))
    with pytest.raises(UpdateError, match="target frozen before candidate"):
        updater.apply_or_continue(installation, target=target if explicit else None, from_prepared_remote=True)
    record = read_update(installation)
    assert record["before"] == before and record["target"] == target
    assert record["phase"] == "prepare" and record["maintenance"] is False
    # Git's own rule ends a transfer in which nothing moves: this command has no time limit (#3529).
    assert fetches == [("-c", "http.lowSpeedLimit=1", "-c", "http.lowSpeedTime=60",
                        "fetch", "--no-tags", "--no-recurse-submodules", "--",
                        receipt["remote"], target if explicit else receipt["ref"])]
    assert installation.preflight() == before
    assert not (installation.source / "templates/day-two.txt").exists()


OWN_SOURCE = "https://github.com/Claudfather/Claudlobby.git"
OWN_SOURCES = [
    OWN_SOURCE, "https://github.com/claudfather/claudlobby", "https://GitHub.com/Claudfather/Claudlobby/",
    "https://someone@github.com:443/Claudfather/Claudlobby.git", "git@github.com:Claudfather/Claudlobby.git",
    "github.com:Claudfather/Claudlobby", "ssh://git@github.com/Claudfather/Claudlobby.git",
    "ssh://ssh.github.com:443/Claudfather/Claudlobby.git"]
OTHER_SOURCES = [
    "/some/folder/Claudfather/Claudlobby", "file:///some/folder/github.com/Claudfather/Claudlobby",
    "https://elsewhere.example/Claudfather/Claudlobby", "https://elsewhere.example/github.com/Claudfather/Claudlobby",
    "https://github.com@elsewhere.example/Claudfather/Claudlobby", "https://github.com.example/Claudfather/Claudlobby",
    "https://notgithub.com/Claudfather/Claudlobby", "https://github.com/someone/Claudlobby.git",
    "https://github.com/Claudfather/Claudlobby-fork", "https://github.com/x/Claudfather/Claudlobby",
    "git@elsewhere.example:Claudfather/Claudlobby.git", "git@github.com:someone/Claudlobby",
    "https://g\u0131thub.com/Claudfather/Claudlobby"]


def test_only_claudlobbys_own_repository_is_asked_for_a_tested_version():
    from claudlobby import git_update as updater
    assert [url for url in OWN_SOURCES if not updater._OWN_SOURCE.fullmatch(url)] == []
    assert [url for url in OTHER_SOURCES if updater._OWN_SOURCE.fullmatch(url)] == []


def _own_source(update, tmp_path, monkeypatch):
    """The prepared remote under Claudlobby's own address: `first`, a merge of a branch's `inner`, `last`.
    `name(content)` writes what the release run writes; None leaves the branch out."""
    from claudlobby import git_update as updater
    installation, before, first, receipt = _prepared_update_remote(update, tmp_path)
    remote = receipt["remote"]

    def git(*args, **options):
        return _run(["git", "-C", remote, "-c", "user.name=Example", "-c", "user.email=example@example.invalid", *args],
                    tmp_path, **options).strip()

    git("checkout", "--quiet", "-b", "topic"); git("commit", "--quiet", "--allow-empty", "-m", "inner")
    inner = git("rev-parse", "HEAD")
    git("checkout", "--quiet", "updates"); git("merge", "--quiet", "--no-ff", "-m", "merge", "topic")
    merge = git("rev-parse", "HEAD")
    git("commit", "--quiet", "--allow-empty", "-m", "last")
    commits = {"before": before, "first": first, "inner": inner, "merge": merge, "last": git("rev-parse", "HEAD")}

    def name(content, file="version"):
        source = tmp_path / "named"; source.write_text(content)
        blob = git("hash-object", "-w", str(source))
        index = tmp_path / "tree"; index.write_text(f"100644 blob {blob}\t{file}\n")
        with index.open() as entries:
            tree = subprocess.run(["git", "-C", remote, "mktree"], stdin=entries, check=True, capture_output=True,
                                  text=True, env=constructed_env()).stdout.strip()
        git("update-ref", "refs/heads/tested", git("commit-tree", tree, "-m", "named"))

    receipt["remote"] = OWN_SOURCE
    (installation.directory / "preparation.json").write_text(json.dumps(receipt))
    actual, fetches = updater._git, []

    def redirected(current, *args, **kwargs):
        if "fetch" in args:
            fetches.append(args[-1])
            assert args[-2] == OWN_SOURCE
            args = (*args[:-2], remote, args[-1])
        return actual(current, *args, **kwargs)

    monkeypatch.setattr(updater, "_git", redirected)
    _stop_after_public_target(monkeypatch)
    return installation, commits, name, fetches


def _apply_without_a_commit(installation, target=None):
    from claudlobby import git_update as updater
    with pytest.raises(UpdateError, match="target frozen before candidate"):
        updater.apply_or_continue(installation, target=target, from_prepared_remote=True)
    return read_update(installation)["target"]


@pytest.mark.parametrize("passed,waiting", [
    ("last", ""), ("merge", " 1 newer one has not passed yet."), ("first", " 2 newer ones have not passed yet.")])
def test_an_update_without_a_commit_takes_the_newest_version_that_passed(
        update, tmp_path, monkeypatch, capsys, passed, waiting):
    installation, commits, name, _ = _own_source(update, tmp_path, monkeypatch)
    name(commits[passed] + "\n")
    assert _apply_without_a_commit(installation) == commits[passed]
    said = capsys.readouterr().err
    assert re.search(rf"^Taking {commits[passed]} of \d{{4}}-\d\d-\d\d, the newest version that passed every test\."
                     rf"{re.escape(waiting)}$", said, re.M), said


def test_software_selection_requires_a_verified_main_line_pointer(update, tmp_path, monkeypatch):
    from claudlobby import git_update as updater

    installation, commits, name, _ = _own_source(update, tmp_path, monkeypatch)
    for marker in ("", "invalid", commits["inner"], "0" * 40):
        name(marker + "\n")
        with pytest.raises(UpdateError, match="tested version"):
            updater._fetch_prepared_target(installation, None, tested_only=True)
    name(commits["merge"] + "\n")
    assert updater._fetch_prepared_target(installation, None, tested_only=True) == commits["merge"]


@pytest.mark.parametrize("website,software", [(False, False), (True, False), (True, True)])
def test_first_upgrade_from_the_old_updater_does_not_advise_continue(update, monkeypatch, website, software):
    from claudlobby.update_entry import _render_candidate

    installation, _, _, commit = update
    before = git_update._head(installation)
    (installation.source / "claudlobby/git_update.py").write_text("# changed coordinator\n")
    target = commit("New coordinator")
    monkeypatch.setattr(git_update, "_WEBSITE_PREDECESSOR" if website else "_FIRST_UPGRADE_PREDECESSOR", before)
    record = dict(before=before, target=target, phase="prepare", maintenance=False, git_complete=False)
    if software:
        # An older internal software request can carry the untranslated input proof.
        record.update(update_intent="software", publication_basis={"revision": before, "settings": {}})
    with pytest.raises(UpdateError, match="Do not run host update continue.*pre-update snapshot") as refused:
        _render_candidate(SimpleNamespace(installation=installation), record, None)
    # The old coordinator can append its own advice when it closes a refused request.
    reason = str(refused.value)
    message = git_update._closed_words(dict(record, reason=reason, refused=True, addition=False))
    assert "first-upgrade installer" in reason
    assert "Ignore any retry advice below." in reason
    assert message.startswith(reason)


def test_first_upgrade_checks_its_own_checkout_despite_git_environment(update, tmp_path, monkeypatch):
    import runpy

    check = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/first-upgrade.py"))["require_release"]
    installation, before, target, receipt = _prepared_update_remote(update, tmp_path)
    release = Path(receipt["remote"])
    worker = release / "claudlobby/git_update.py"
    worker.write_bytes(b"# fixture updater\n")
    _run(["git", "add", "claudlobby/git_update.py"], release)
    _run(["git", "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
          "commit", "--quiet", "-m", "Include the updater"], release)
    target = _run(["git", "rev-parse", "HEAD"], release).strip()
    monkeypatch.setenv("GIT_DIR", str(installation.source / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(installation.source))
    assert check(release, target) == worker.read_bytes()
    # Even with a clean status, the bytes read for installation must match the reviewed blob.
    read = Path.read_bytes
    with monkeypatch.context() as changed:
        changed.setattr(Path, "read_bytes", lambda p: b"# changed\n" if p == worker else read(p))
        with pytest.raises(ValueError, match="Updater differs"):
            check(release, target)
    with pytest.raises(ValueError, match="exact clean release"):
        check(release, before)
    (release / "unexpected.py").write_text("# local file")
    with pytest.raises(ValueError, match="exact clean release"):
        check(release, target)


def _prepared_with(update, tmp_path, monkeypatch, start):
    """`_own_source` as an installation that was prepared with the full commit `start` and still runs it."""
    installation, commits, name, fetches = _own_source(update, tmp_path, monkeypatch)
    remote = tmp_path / "trusted-remote"
    _run(["git", "-C", remote, "update-ref", "refs/heads/main", commits["last"]], tmp_path)
    _run(["git", "-C", installation.source, "fetch", "--quiet", remote, "updates"], tmp_path)
    _run(["git", "-C", installation.source, "checkout", "--quiet", commits[start]], tmp_path)
    path = installation.directory / "preparation.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"ref": commits[start], "revision": commits[start]}))
    return installation, commits, name, fetches


def _software(installation):
    return git_update._fetch_prepared_target(installation, None, tested_only=True)


@pytest.mark.parametrize("take", [_software, _apply_without_a_commit], ids=["update", "host-update-apply"])
@pytest.mark.parametrize("runs,passed", [("first", "merge"), ("merge", "last")])
def test_an_installation_prepared_with_a_fixed_commit_moves_to_the_newest_tested_version(
        update, tmp_path, monkeypatch, take, runs, passed):
    """Also when it moved before. While `merge` is named, `last` waits for its tests or failed them."""
    installation, commits, name, fetches = _prepared_with(update, tmp_path, monkeypatch, "first")
    _run(["git", "-C", installation.source, "checkout", "--quiet", commits[runs]], tmp_path)
    receipt = (installation.directory / "preparation.json").read_bytes()
    name(commits[passed] + "\n")
    assert take(installation) == commits[passed] and fetches[-1] == "refs/heads/main"
    assert (installation.directory / "preparation.json").read_bytes() == receipt


def test_a_fixed_commit_never_moves_back_or_to_a_version_that_did_not_pass(update, tmp_path, monkeypatch, capsys):
    installation, commits, name, _ = _prepared_with(update, tmp_path, monkeypatch, "merge")
    name(commits["first"] + "\n")
    assert _software(installation) == commits["merge"] == git_update._fetch_prepared_target(installation, None)
    assert "Your version is newer than the last one that passed every test." in capsys.readouterr().err
    for passed in ("", commits["inner"], "f" * 40):
        name(passed + "\n")
        with pytest.raises(UpdateError, match="tested version"):
            _software(installation)
        assert git_update._fetch_prepared_target(installation, None) == commits["merge"]
    assert "is not on the main line of refs/heads/main, which this installation follows." in capsys.readouterr().err


@pytest.mark.parametrize("runs", ["inner", "merge"])
def test_a_first_commit_that_is_not_one_of_mains_own_stays(update, tmp_path, monkeypatch, capsys, runs):
    installation, commits, name, _ = _prepared_with(update, tmp_path, monkeypatch, "inner")
    _run(["git", "-C", installation.source, "checkout", "--quiet", commits[runs]], tmp_path)
    name(commits["last"] + "\n")
    with pytest.raises(UpdateError, match="main line"):
        _software(installation)
    assert git_update._fetch_prepared_target(installation, None) == commits[runs]
    assert f"is not on the main line of {commits['inner']}, which this installation follows." in capsys.readouterr().err


def test_another_source_prepared_with_a_fixed_commit_stays(update, tmp_path, monkeypatch):
    installation, commits, name, fetches = _prepared_with(update, tmp_path, monkeypatch, "first")
    name(commits["last"] + "\n")
    monkeypatch.setattr(git_update, "_OWN_SOURCE", re.compile("another source"))
    with pytest.raises(UpdateError, match="custom source"):
        _software(installation)
    assert git_update._fetch_prepared_target(installation, None) == commits["first"] and fetches == [commits["first"]]


NO_BRANCH = "Which version passed every test could not be read from the source."
NONE_NAMED = "No newer version is known to have passed every test."


@pytest.mark.parametrize("named", [
    None, "", "\n", "{inner}\n", "{last} \n", "{last}\n\n", " {last}", "{last}\n{first}\n", "{short}\n", "refs/heads/updates",
    "{upper}\n", "f" * 40, "x" * 5000, "other-file"],
    ids=["no-branch", "empty", "a-line-end", "not-a-main-line-commit", "a-space", "two-line-ends", "a-space-before",
         "two", "short", "a-ref", "capitals", "unknown", "long", "no-such-file"])
def test_a_version_not_known_to_have_passed_is_never_taken_and_settings_still_are(
        update, tmp_path, monkeypatch, capsys, named):
    installation, commits, name, _ = _own_source(update, tmp_path, monkeypatch)
    if named == "other-file":
        name(commits["last"] + "\n", file="other")
    elif named is not None:
        name(named.format(**commits, short=commits["last"][:12], upper=commits["last"].upper()))
    assert _apply_without_a_commit(installation) == commits["before"]  # the same version: its settings are rendered
    said = capsys.readouterr().err
    why = {None: NO_BRANCH, "{inner}\n": f"The version named as tested, {commits['inner']}, is not on the main line of",
           "f" * 40: "is not on the main line of refs/heads/updates, which this installation follows."}
    assert why.get(named, NONE_NAMED) in said and "Your version stays " in said, said


@pytest.mark.parametrize("installed,passed,why", [
    ("merge", "merge", "You already have the newest version that passed every test."),
    ("last", "first", "Your version is newer than the last one that passed every test.")])
def test_a_computer_that_has_the_tested_version_or_a_newer_one_keeps_its_own(
        update, tmp_path, monkeypatch, capsys, installed, passed, why):
    installation, commits, name, _ = _own_source(update, tmp_path, monkeypatch)
    _run(["git", "-C", installation.source, "fetch", "--quiet", tmp_path / "trusted-remote", "updates"], tmp_path)
    _run(["git", "-C", installation.source, "checkout", "--quiet", commits[installed]], tmp_path)
    name(commits[passed] + "\n")
    assert _apply_without_a_commit(installation) == commits[installed]
    assert why in capsys.readouterr().err


def test_a_version_the_prepared_ref_does_not_have_is_not_taken(update, tmp_path, monkeypatch, capsys):
    """An installation prepared from another ref, such as a release tag, stays on it."""
    installation, commits, name, _ = _own_source(update, tmp_path, monkeypatch)
    _run(["git", "-C", tmp_path / "trusted-remote", "tag", "0.1.0", commits["before"]], tmp_path)
    receipt = json.loads((installation.directory / "preparation.json").read_text())
    receipt["ref"] = "0.1.0"
    (installation.directory / "preparation.json").write_text(json.dumps(receipt))
    name(commits["last"] + "\n")
    assert _apply_without_a_commit(installation) == commits["before"]
    assert (f"The version named as tested, {commits['last']}, is not on the main line of 0.1.0, which this "
            "installation follows.") in capsys.readouterr().err


def test_a_source_that_cannot_be_reached_changes_nothing(update, tmp_path, monkeypatch):
    from claudlobby import git_update as updater
    installation, commits, name, _ = _own_source(update, tmp_path, monkeypatch)
    name(commits["last"] + "\n")
    (tmp_path / "trusted-remote").rename(tmp_path / "away")
    with pytest.raises(UpdateError, match="Git observation or cutover refused"):
        updater.apply_or_continue(installation, from_prepared_remote=True)
    assert read_update(installation) is None and installation.preflight() == commits["before"]


def test_a_full_commit_stays_the_operators_choice(update, tmp_path, monkeypatch, capsys):
    installation, commits, name, fetches = _own_source(update, tmp_path, monkeypatch)
    name(commits["first"] + "\n")
    assert _apply_without_a_commit(installation, commits["last"]) == commits["last"]
    assert fetches == [commits["last"]] and "passed every test" not in capsys.readouterr().err


def test_another_source_gives_its_newest_version_and_says_that_it_was_not_checked(
        update, tmp_path, monkeypatch, capsys):
    installation, _, target, _ = _prepared_update_remote(update, tmp_path)
    _stop_after_public_target(monkeypatch)
    assert _apply_without_a_commit(installation) == target
    assert (f"Taking {target}, the newest version of this source. The source has no test results, so this version was "
            "not checked.") in capsys.readouterr().err


def test_public_apply_pending_uses_original_request_without_receipt_or_refetch(update, tmp_path, monkeypatch):
    from claudlobby import git_update as updater
    installation, _, _, receipt = _prepared_update_remote(update, tmp_path)
    target = update[2]
    with UpdateStore(installation) as store:
        record = prepare(store, target)
    # A moved/unavailable preparation source cannot alter an already frozen operation.
    (installation.directory / "preparation.json").unlink()
    calls = _stop_after_public_target(monkeypatch)
    monkeypatch.setattr(updater, "_fetch_prepared_target", lambda *_: pytest.fail("pending operation refetched"))
    with pytest.raises(UpdateError, match="target frozen before candidate"):
        updater.apply_or_continue(installation, from_prepared_remote=True,
                                  expected_request_id=record["request_id"])
    assert read_update(installation) == record and calls == ["authorize"]
    with pytest.raises(UpdateError, match="existing frozen target"):
        updater.apply_or_continue(installation, target="f" * 40, from_prepared_remote=True)
    assert read_update(installation) == record


@pytest.mark.parametrize("defect", ["root", "alias", "incomplete", "redirected", "dirty"])
def test_public_fetch_refuses_changed_preparation_or_dirty_source_before_network(
        update, tmp_path, monkeypatch, defect):
    from claudlobby import git_update as updater
    installation, before, target, receipt = _prepared_update_remote(update, tmp_path)
    path = installation.directory / "preparation.json"
    if defect == "root":
        receipt["data_root"] = str(tmp_path / "another-root")
    elif defect == "alias":
        receipt["remote"] = "origin"
    elif defect == "incomplete":
        receipt["complete"] = False
    elif defect == "redirected":
        path.rename(tmp_path / "foreign-preparation.json")
        path.symlink_to(tmp_path / "foreign-preparation.json")
    elif defect == "dirty":
        (installation.source / "untracked.txt").write_text("keep operator work\n")
    if defect != "redirected":
        path.write_text(json.dumps(receipt))
    _stop_after_public_target(monkeypatch)
    actual_git = updater._git
    def git(current, *args, **kwargs):
        assert "fetch" not in args, "refused inputs reached fetch"
        return actual_git(current, *args, **kwargs)
    monkeypatch.setattr(updater, "_git", git)
    with pytest.raises(UpdateError):
        updater.apply_or_continue(installation, target=target, from_prepared_remote=True)
    assert read_update(installation) is None
    if defect == "dirty":
        assert (installation.source / "untracked.txt").read_text() == "keep operator work\n"
    else:
        assert installation.preflight() == before


def test_public_fetch_operator_refusal_precedes_remote_resolution(update, tmp_path, monkeypatch):
    from claudlobby import git_update as updater
    installation, _, target, _ = _prepared_update_remote(update, tmp_path)
    def refused(*_args, **_kwargs):
        raise UpdateError("operator ancestry refused")
    monkeypatch.setattr(updater, "_application_stage", refused)
    monkeypatch.setattr(updater, "_fetch_prepared_target", lambda *_: pytest.fail("fetch preceded authority"))
    with pytest.raises(UpdateError, match="operator ancestry"):
        updater.apply_or_continue(installation, target=target, from_prepared_remote=True)
    assert read_update(installation) is None


@pytest.mark.parametrize("arguments, target, fetch", [
    (["apply"], None, True), (["apply", "a" * 40], "a" * 40, True),
    (["continue"], None, False),
])
def test_public_update_parser_opts_only_apply_into_prepared_remote(update, monkeypatch, capsys,
                                                                  arguments, target, fetch):
    from claudlobby import git_update as updater
    installation = update[0]
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    monkeypatch.setattr(updater, "__file__", str(installation.bin / "update.py"))
    seen = []
    def apply(current, **kwargs):
        seen.append((current.directory, current.data_root, kwargs))
        return {"update": None}
    monkeypatch.setattr(updater, "apply_or_continue", apply)
    assert updater.main(["--root", str(installation.data_root), "host", "update", *arguments]) == 0
    assert seen == [(installation.directory, installation.data_root,
                     {"target": target, "from_prepared_remote": fetch, "convert_sealed": False, "prepare_only": False})]
    assert json.loads(capsys.readouterr().out) == {"update": None}


def test_public_remote_fetch_failure_does_not_prepare_or_cutover(update, tmp_path, monkeypatch):
    from claudlobby import git_update as updater
    installation, before, _, receipt = _prepared_update_remote(update, tmp_path)
    receipt["remote"] = str(tmp_path / "unavailable-remote")
    (installation.directory / "preparation.json").write_text(json.dumps(receipt))
    calls = _stop_after_public_target(monkeypatch)
    with pytest.raises(UpdateError, match="Git observation or cutover refused"):
        updater.apply_or_continue(installation, from_prepared_remote=True)
    assert calls == ["authorize"] and read_update(installation) is None
    assert installation.preflight() == before


@pytest.mark.parametrize("interrupt", [False, True])
def test_conversion_retires_selector_before_effect_and_resumes_rename_without_new_request(update, monkeypatch, interrupt):
    import hashlib
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    selection = {"schema": 1, "activation_id": "original", "release_id": "r-" + "a" * 64,
                 "plan_id": "p-" + "b" * 64}
    raw = json.dumps(selection).encode()
    scope = {"selection": selection, "selector_sha256": hashlib.sha256(raw).hexdigest(),
             "evidence": {str(installation.data_root / "historical.json"): SHA}}
    monkeypatch.setattr(updater, "_application_stage", lambda store, stage: None)
    with UpdateStore(installation) as store:
        store.prepare_target(target, request_id="00000000-0000-4000-8000-000000000001", conversion_scope=scope)
        selected = store.state / "selected-release.json"
        selected.write_bytes(raw)
        (store.state / "activation.lock").touch()
        save = store.save
        if interrupt:
            def interrupted(record):
                if record.get("conversion_selector", {}).get("retired"):
                    raise OSError("death after rename")
                save(record)
            monkeypatch.setattr(store, "save", interrupted)
            with pytest.raises(OSError, match="death after rename"):
                with updater._conversion_fence(store):
                    pytest.fail("no effect may precede retirement receipt")
            assert not selected.exists()
            monkeypatch.setattr(store, "save", save)
        with updater._conversion_fence(store):
            archive = updater.assert_conversion_retired(store)
            assert not selected.exists()
            assert Path(archive["path"]).read_bytes() == raw
            assert store.load()["request_id"] == "00000000-0000-4000-8000-000000000001"
        assert Path(archive["path"]).read_bytes() == raw
        selected.write_bytes(raw)  # Reopened old authority is never silently adopted.
        with pytest.raises(UpdateError):
            updater.assert_conversion_retired(store)


def test_conversion_drains_legacy_admission_before_retiring_selector(update, monkeypatch):
    import fcntl
    import hashlib
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    selection = {"schema": 1, "activation_id": "original", "release_id": "r-" + "a" * 64,
                 "plan_id": "p-" + "b" * 64}
    raw = json.dumps(selection).encode()
    scope = {"selection": selection, "selector_sha256": hashlib.sha256(raw).hexdigest(),
             "evidence": {str(installation.data_root / "historical.json"): SHA}}
    monkeypatch.setattr(updater, "_application_stage", lambda store, stage: None)
    with UpdateStore(installation) as store:
        store.prepare_target(target, request_id="00000000-0000-4000-8000-000000000001", conversion_scope=scope)
        selected = store.state / "selected-release.json"
        selected.write_bytes(raw)
        with (store.state / "activation.lock").open("w") as admitted:
            fcntl.flock(admitted.fileno(), fcntl.LOCK_SH)
            with pytest.raises(UpdateError, match="old activation or admitted work"):
                with updater._conversion_fence(store):
                    pytest.fail("old admitted work must drain first")
            assert selected.read_bytes() == raw
            assert store.load().get("conversion_selector") is None
        with updater._conversion_fence(store):
            updater.assert_conversion_retired(store)


def test_conversion_requires_explicit_preview_before_any_effect(update):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with pytest.raises(UpdateError, match="prepare-only"):
        updater.apply_or_continue(installation, target=target, convert_sealed=True)
    assert read_update(installation) is None


def test_conversion_preview_freezes_original_evidence_before_candidate_and_continue_reuses_it(update, monkeypatch):
    from claudlobby import git_update as updater
    installation, before, target, _ = update
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    scope = {"selection": {"schema": 1, "activation_id": "original", "release_id": "r-" + "a" * 64,
                           "plan_id": "p-" + "b" * 64}, "selector_sha256": SHA,
             "evidence": {str(installation.data_root / "original.json"): SHA}}
    calls = []
    def authorize(store, stage, **kwargs):
        assert stage == "authorize" and kwargs == {"convert_sealed": True}
        calls.append("authorize")
        return {"directory": str(installation.directory / "native"), "revision": before,
                "interpreter": str(Path(sys.executable).resolve()), "conversion_scope": scope}
    monkeypatch.setattr(updater, "_application_stage", authorize)
    def interrupt(store, **kwargs):
        assert store.load()["conversion_scope"] == scope
        calls.append("candidate")
        raise OSError("candidate interruption")
    monkeypatch.setattr(updater, "prepare_candidate_render", interrupt)
    with pytest.raises(OSError, match="candidate interruption"):
        updater.apply_or_continue(installation, target=target, convert_sealed=True, prepare_only=True)
    original = read_update(installation)
    with pytest.raises(OSError, match="candidate interruption"):
        updater.apply_or_continue(installation)
    assert read_update(installation)["request_id"] == original["request_id"]
    assert read_update(installation)["conversion_scope"] == scope
    assert calls == ["authorize", "candidate", "authorize", "candidate"]



def test_conversion_changed_history_under_legacy_ex_preserves_original_selector(update, monkeypatch):
    import fcntl
    import hashlib
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    selection = {"schema": 1, "activation_id": "original", "release_id": "r-" + "a" * 64,
                 "plan_id": "p-" + "b" * 64}
    raw = json.dumps(selection).encode()
    scope = {"selection": selection, "selector_sha256": hashlib.sha256(raw).hexdigest(),
             "evidence": {str(installation.data_root / "historical.json"): SHA}}
    with UpdateStore(installation) as store:
        store.prepare_target(target, request_id="00000000-0000-4000-8000-000000000001", conversion_scope=scope)
        selected = store.state / "selected-release.json"
        selected.write_bytes(raw)
        (store.state / "activation.lock").touch()
        def check(held, stage):
            assert held is store and stage == "conversion-check"
            assert selected.read_bytes() == raw
            for name in ("activation-pending.lock", "activation.lock"):
                with (store.state / name).open("r") as other:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(other.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            raise UpdateError("another sealed lifecycle is unfinished")
        monkeypatch.setattr(updater, "_application_stage", check)
        with pytest.raises(UpdateError, match="unfinished"):
            with updater._conversion_fence(store):
                pytest.fail("no retirement or quiescence after changed history")
        assert selected.read_bytes() == raw
        assert store.load().get("conversion_selector") is None
        assert not list(store.work.glob("sealed-selector-*"))


@pytest.mark.parametrize("wrong_head", [False, True])
def test_candidate_retirement_entry_runs_at_before_for_an_unfinalized_operation(update, monkeypatch, wrong_head):
    """The real stage entry: a prepare-phase retire-render runs the unconsented retirement at `before`."""
    import os
    from claudlobby import update_entry as entry
    installation, before, target, _ = update
    assert before != target
    with UpdateStore(installation) as parent:
        record = parent.prepare_target(target, request_id="00000000-0000-4000-8000-000000000001")
        assert record["phase"] == "prepare" and record["finalized"] is False
        monkeypatch.setattr(entry, "__file__", str(installation.source / "claudlobby/update_entry.py"))
        monkeypatch.setattr(entry.sys, "executable", str(installation.environment / "bin/python"))
        def inherited(cls, actual, *, fd, parent_pid, request_id):
            assert actual == installation and fd == parent._fd
            assert parent_pid == os.getpid() and request_id == record["request_id"]
            borrowed = UpdateStore(actual)
            borrowed._fd = os.dup(fd)
            return borrowed
        monkeypatch.setattr(UpdateStore, "from_parent", classmethod(inherited))
        calls = []
        monkeypatch.setattr(entry, "_retire_unconsented_render", lambda store: calls.append(store.load()["request_id"]))
        monkeypatch.setattr(entry, "_retire_completed_render", lambda store: pytest.fail("completed retirement"))
        if wrong_head:
            _run(["git", "-C", installation.source, "checkout", "--quiet", target], installation.source.parent)
        args = [str(installation.directory), "retire-render", str(parent._fd), str(os.getpid()), record["request_id"]]
        if wrong_head:
            with pytest.raises(UpdateError, match="required Git revision"):
                entry.main(args)
            assert calls == []
        else:
            assert entry.main(args) == 0
            assert calls == [record["request_id"]]
        parent._assert_locked()


@pytest.mark.parametrize("wrong_head", [False, True])
def test_conversion_check_entry_requires_original_before_revision(update, monkeypatch, wrong_head):
    import os
    from claudlobby import update_entry as entry, update_operation, supervision_inventory
    from claudlobby.standalone import resources
    installation, before, target, _ = update
    assert before != target
    with UpdateStore(installation) as parent:
        record = prepare(parent, target)
        # Exercise main's real stage/source/revision routing against the fixture
        # Git checkout; only process-origin and package/native boundaries differ.
        monkeypatch.setattr(entry, "__file__", str(installation.source / "claudlobby/update_entry.py"))
        monkeypatch.setattr(entry.sys, "executable", str(installation.environment / "bin/python"))
        def inherited(cls, actual, *, fd, parent_pid, request_id):
            assert actual == installation and fd == parent._fd
            assert parent_pid == os.getpid() and request_id == record["request_id"]
            borrowed = UpdateStore(actual)
            borrowed._fd = os.dup(fd)
            return borrowed
        monkeypatch.setattr(UpdateStore, "from_parent", classmethod(inherited))
        package, adapter, calls = object(), object(), []
        monkeypatch.setattr(resources, "get_resources", lambda **kwargs: package)
        monkeypatch.setattr(supervision_inventory, "Adapter", lambda actual: adapter if actual is package else None)
        monkeypatch.setattr(update_operation, "check_conversion_before_retirement",
                            lambda store, actual: calls.append((store.load()["request_id"], actual)))
        if wrong_head:
            _run(["git", "-C", installation.source, "checkout", "--quiet", target], installation.source.parent)
        args = [str(installation.directory), "conversion-check", str(parent._fd), str(os.getpid()), record["request_id"]]
        if wrong_head:
            with pytest.raises(UpdateError, match="required Git revision"):
                entry.main(args)
            assert calls == []
        else:
            assert entry.main(args) == 0
            assert calls == [(record["request_id"], adapter)]
        parent._assert_locked()


@pytest.mark.parametrize("case", ["retained_gui", "initial", "foreign_uid", "wrong_label", "unknown_gui", "background_from_gui"])
def test_retained_job_uses_only_its_frozen_same_uid_gui_domain_without_application(update, monkeypatch, case):
    import base64
    import os
    from claudlobby import git_update as updater
    installation, _, _, commit = update
    source = Path(__file__).resolve().parents[1] / "claudlobby"
    shutil.copy2(source / "_runtime_scripts/supervisor.sh", installation.native / "supervisor.sh")
    before = commit("Retain exact native updater support")
    (installation.source / "templates/candidate.txt").write_text("next support\n")
    target = commit("Next support")
    _run(["git", "-C", installation.source, "checkout", "--quiet", before], installation.data_root)
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        record["phase"] = "quiesce"
        store.save(record)
        jobs, _, _ = updater._prepare_job_support(store)
        native_directory = store.root / "native"
        native_directory.mkdir()
        if case != "initial":
            executable = installation.bin / "claudlobby-update"
            executable.write_text("#!/bin/sh\nexit 0\n")
            executable.chmod(0o755)
            domain = f"user/{os.getuid()}" if case == "background_from_gui" else f"gui/{os.getuid()}"
            job = jobs.update_job_definition(installation, manager="Darwin", domain=domain,
                                             install_directory=native_directory)
            binding = {"manager": "Darwin", "target": job.target, "source": str(job.source),
                "installed": str(job.installed), "sha256": updater._digest(job.content),
                "content_base64": base64.b64encode(job.content).decode("ascii")}
            if case == "foreign_uid":
                binding["target"] = f"gui/{os.getuid() + 1}/" + job.target.rsplit("/", 1)[1]
            elif case == "wrong_label":
                binding["target"] += "-foreign"
            record = store.load()
            record.update(updater_job=binding, native_install_directory=str(native_directory))
            store.save(record)
        original = store.load()
        installation.source.rename(installation.directory / "source-unavailable")
        calls = []
        def native_runner(argv, **kwargs):
            # Exercise the real Adapter's command construction; no native binary runs.
            selected = argv[:3] == ["/bin/launchctl", "asuser", str(os.getuid())]
            assert argv[-2] == "launchctl"
            if argv[-1] == "manageruid":
                calls.append(selected)
                if selected and case == "unknown_gui":
                    return subprocess.CompletedProcess(argv, 3, b"", b"unavailable")
            manager = "Aqua" if selected or case == "background_from_gui" else "Background"
            output = {"manageruid": str(os.getuid()), "managername": manager, "list": "PID\tStatus\tLabel\n"}
            return subprocess.CompletedProcess(argv, 0, output[argv[-1]].encode(), b"")
        monkeypatch.setattr(sys, "platform", "darwin")
        import_module = updater.importlib.import_module
        def copied_module(name, *args, **kwargs):
            module = import_module(name, *args, **kwargs)
            if name.endswith(".supervision_inventory"):
                monkeypatch.setattr(module.Adapter, "_run", staticmethod(native_runner))
            return module
        monkeypatch.setattr(updater.importlib, "import_module", copied_module)
        if case in {"foreign_uid", "wrong_label", "unknown_gui", "background_from_gui"}:
            with pytest.raises(UpdateError, match="retained updater|retained updater job"):
                updater._retained_job(store)
        else:
            _, retained, adapter = updater._retained_job(store)
            assert retained.data_root == installation.data_root
            assert adapter._selected_gui_uid == (os.getuid() if case == "retained_gui" else None)
        assert calls == ({"retained_gui": [False, True], "unknown_gui": [False, True],
                          "background_from_gui": [False]}.get(case, []))
        assert store.load() == original and not installation.environment.exists()


@pytest.mark.parametrize("defect", [None, "removed_mask", "new_definition", "live_socket"])
def test_independent_quiet_rechecks_preserved_mask_before_cutover(update, defect, monkeypatch):
    """Retained checks cannot skip a quiet mask because installed definitions are absent."""
    import hashlib
    import os
    import socket
    import tempfile
    from claudlobby.git_update import _prepare_quiet_support, _independent_quiet

    installation, _, _, commit = update
    package = installation.source / "claudlobby"
    (package / "_runtime_scripts/supervisor.sh").write_text(
        "svc_activation_quiet() { printf 'inactive\\tno-cgroup-witness\\n'; }\n")
    target = commit("Retained masked quiet observer")
    _retained_systemd(monkeypatch, installation, masked=True)
    installed = installation.data_root / "example.service"
    mask = installation.data_root / "runtime-mask" / "example.service"
    mask.parent.mkdir()
    mask.symlink_to("/dev/null")
    saved = {"path": str(mask), "resolved": "/dev/null", "mode": mask.lstat().st_mode & 0o777,
             "link": "/dev/null", "content": {"base64": ""}, "sha256": hashlib.sha256(b"").hexdigest()}
    with tempfile.TemporaryDirectory(prefix="mask-", dir="/tmp") as temporary:
        tmpdir = Path(temporary).resolve()
        endpoint = tmpdir / f"tmux-{os.getuid()}" / "example"
        endpoint.parent.mkdir()
        server = None
        try:
            with UpdateStore(installation) as store:
                record = prepare(store, target, consumers={"example.service": {"intent": {
                    "installed": [], "bot_binding": [str(installation.data_root), "example", str(tmpdir)],
                    "preserved_mask": {"snapshot": saved, "installed_path": str(installed)}}}})
                record["phase"] = "quiesce"
                store.save(record)
                _prepare_quiet_support(store)
                if defect == "removed_mask":
                    mask.unlink()
                elif defect == "new_definition":
                    installed.write_text("foreign native definition")
                elif defect == "live_socket":
                    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    server.bind(str(endpoint)); server.listen(1)
                if defect:
                    with pytest.raises(UpdateError if defect != "live_socket" else RuntimeError,
                                       match="mask" if defect != "live_socket" else "socket"):
                        _independent_quiet(store)
                    assert store.load()["quiet"] == {} and store.load()["phase"] == "quiesce"
                else:
                    _independent_quiet(store)
                    assert store.load()["quiet"]["example.service"]["identity"] == record["scope"]["example.service"]
                    assert mask.is_symlink() and not installed.exists()
        finally:
            if server is not None:
                server.close()


@pytest.mark.parametrize("failure", ["refusal", "interrupted"])
def test_application_authorization_failure_without_record_reports_actual_boundary(update, monkeypatch, failure):
    from claudlobby import git_update as updater
    installation, before, _, _ = update
    with UpdateStore(installation) as store:
        assert store.load() is None
        def refused(*_args, **_kwargs):
            if failure == "interrupted":
                raise subprocess.TimeoutExpired("authorize", 900)
            return subprocess.CompletedProcess([], 6, "", "earlier traceback\n  inventory refused unknown native state\x00  \n")
        monkeypatch.setattr(updater, "_run_stage", refused)
        with pytest.raises(UpdateError) as raised:
            updater._application_stage(store, "authorize", python=Path(sys.executable).resolve())
        message = str(raised.value)
        assert "no update operation was recorded" in message or "before an update operation was recorded" in message
        assert "continue" not in message and "retained operation" not in message
        if failure == "refusal":
            assert "exit 6" in message and "inventory refused unknown native state" in message
            assert "traceback" not in message and "\x00" not in message
        assert store.load() is None
    monkeypatch.undo()
    assert installation.preflight() == before


_CATALOG_MOVED = "incomplete enrollment inventory: installed/loaded catalog changed during inventory"


@pytest.mark.parametrize("gate", ["settles", "never_settles", "other_refusal"])
def test_the_update_authorize_reads_its_gate_again_only_while_the_catalog_moves(update, monkeypatch, gate):
    """The authorize stage's operator gate meets a unit catalog that changed during its inventory: read
    again, whole, after 1, 2, 4, 8 and then 15 s, for at most 120 s, as the setup finish does; then
    today's refusal stands. Any other refusal stands at once, read once."""
    from types import SimpleNamespace
    from claudlobby import active_config, update_entry
    from claudlobby.command_result import CommandFailure
    from claudlobby.commands import operator_context
    from claudlobby.supervision_inventory import CatalogChanged, InventoryError
    from tests.settle_clock import settle_clock
    installation, before, _, _ = update
    calls, waits = [], settle_clock(monkeypatch)

    def gate_read(root=None, **_kwargs):
        calls.append(root)
        if gate == "other_refusal":
            cause = "incomplete enrollment inventory: worker.service: loaded data/fleet/release identity differs"
            raise CommandFailure("unavailable", "operator ancestry could not be verified: " + cause) \
                from InventoryError(cause)
        if gate == "never_settles" or len(calls) == 1:
            raise CommandFailure("unavailable", "operator ancestry could not be verified: " + _CATALOG_MOVED) \
                from CatalogChanged(_CATALOG_MOVED)
    monkeypatch.setattr(operator_context, "_read_operator_context", gate_read)
    monkeypatch.setattr(active_config, "read_current_config", lambda *_a, **_k: {
        "supervision": {"directory": "/native"}, "revision": before, "fingerprint": "a" * 64, "fleets": {}})
    with UpdateStore(installation) as store:
        package = SimpleNamespace(installation=installation, source_revision=before)
        if gate == "settles":
            assert update_entry._authorize_current(store, installation, package) == {
                "directory": "/native", "revision": before, "publication": "a" * 64, "has_fleets": False}
            assert len(calls) == 2 and waits == [1.0]
        else:
            with pytest.raises(CommandFailure) as refused:
                update_entry._authorize_current(store, installation, package)
            if gate == "never_settles":
                assert refused.value.error.message.endswith(_CATALOG_MOVED)
                assert sum(waits) == 120 and waits[:5] == [1.0, 2.0, 4.0, 8.0, 15.0]
                assert len(calls) == len(waits) + 1
            else:
                assert "identity differs" in refused.value.error.message
                assert len(calls) == 1 and waits == []
        assert set(calls) == {store.root}
        assert store.load() is None


def test_a_refused_operator_check_says_what_to_do_before_a_long_list_of_names(update, monkeypatch):
    """The updater shows one line of the authorize stage's refusal, cut to 500 characters."""
    from types import SimpleNamespace
    from claudlobby import git_update as updater, update_entry
    from claudlobby.command_result import CommandFailure
    from claudlobby.commands import operator_context
    from claudlobby.supervision_inventory import CatalogChanged
    from tests.settle_clock import settle_clock
    installation, before, _, _ = update
    settle_clock(monkeypatch)
    moved = "loaded launchd jobs changed: appeared " + ", ".join(f"com.example.application{n}" for n in range(40))

    def gate_read(root=None, *, puts_back):
        assert puts_back  # as asked for below
        raise CommandFailure("unavailable", "operator ancestry could not be verified: " + moved) from CatalogChanged(moved)

    def run_stage(store, stage, command, **_kwargs):
        with pytest.raises(UpdateError) as refused:
            update_entry._authorize(store, installation, SimpleNamespace(source_revision=before), None, None,
                                    SimpleNamespace(convert_sealed=False, mission_owner=False, settings="--settings" in command))
        return subprocess.CompletedProcess(command, 6, "", f"{refused.value}\n")
    monkeypatch.setattr(operator_context, "_read_operator_context", gate_read)
    monkeypatch.setattr(updater, "_run_stage", run_stage)
    with UpdateStore(installation) as store, pytest.raises(UpdateError) as shown:
        updater._application_stage(store, "authorize", python=Path(sys.executable).resolve(), settings=True)
    message = str(shown.value)
    assert message.startswith("application stage authorize refused (exit 6): services or apps kept starting or stopping")
    assert "): run the command again; operator ancestry could not be verified: " + moved[:60] in message
    assert message.endswith("; no update operation was recorded") and "application39" not in message


def _stage_python(installation):
    interpreter = Path(sys.executable).resolve()
    install_launcher(installation, interpreter=interpreter)
    environment_python = installation.environment / "bin/python"
    environment_python.parent.mkdir(parents=True)
    environment_python.symlink_to(interpreter)
    return interpreter


@pytest.mark.parametrize("failure", ["refusal", "interrupted"])
def test_an_authorize_refusal_over_a_finished_update_leaves_it_a_plain_done_record(update, monkeypatch, failure):
    """Authorization comes before any new operation. Over a finished record it decides only whether a new
    one may start, so its refusal goes to the caller, reason and all, and the finished record stays as it
    ended: healthy, its browser status a plain done record with no stage error. A later update starts."""
    from claudlobby import git_update as updater
    installation, before, target, _ = update
    _stage_python(installation)
    refusal = "operator ancestry could not be verified: " + _CATALOG_MOVED
    stages = []

    def run_stage(store, stage, command, **kwargs):
        stages.append(stage)
        if stages == ["authorize"]:
            if failure == "interrupted":
                raise subprocess.TimeoutExpired(command, 1200)
            return subprocess.CompletedProcess(command, 6, "", refusal + "\n")
        if stage == "authorize":
            return subprocess.CompletedProcess(command, 0, json.dumps(
                {"directory": str(installation.data_root), "revision": before}), "")
        assert stage == "retire-render"
        return subprocess.CompletedProcess(command, 0, "", "")

    def candidate(store, **_kwargs):
        raise UpdateError("the test stops at the candidate render") from InterruptedError("the test ends it here")
    monkeypatch.setattr(updater, "_run_stage", run_stage)
    monkeypatch.setattr(updater, "prepare_candidate_render", candidate)
    with UpdateStore(installation) as store:
        done = prepare(store, before)
        done.update(phase="done", maintenance=False, config_committed=True, health_errors={})
        store.save(done)
        with pytest.raises(UpdateError) as refused:
            updater._prepare_update_locked(store, target=target)
        message = str(refused.value)
        assert "update operation was recorded" in message and "continue" not in message
        if failure == "refusal":
            assert message.startswith(f"application stage authorize refused (exit 6): {refusal};")
        assert store.load() == done and updater.healthy_done(store.load())
        visible = json.loads(updater.browser_status(store.load()))["update"]
        assert visible == {"phase": "done", "target": before, "request_id": done["request_id"],
                           "maintenance": False, "health_errors": {}}
        with pytest.raises(UpdateError, match="the test stops at the candidate render"):
            updater._prepare_update_locked(store, target=target)
        started = store.load()
        assert started["phase"] == "prepare" and started["target"] == target
        assert started["request_id"] != done["request_id"] and "stage_error" not in started
    assert stages == ["authorize", "authorize", "retire-render"]


@pytest.mark.parametrize("pending", ["prepare", "done_unhealthy"])
def test_an_authorize_refusal_continuing_a_pending_update_stays_on_its_record(update, monkeypatch, pending):
    """An update not over (unfinished, or done with health errors) is what authorize continues: the
    refusal stays on its record, as every stage's does, until the same stage succeeds."""
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        if pending == "done_unhealthy":
            record.update(phase="done", maintenance=False, health_errors={"example.service": "failed"})
            store.save(record)
        monkeypatch.setattr(updater, "_run_stage", lambda *_a, **_k: subprocess.CompletedProcess(
            [], 6, "", "operator ancestry could not be verified\n"))
        with pytest.raises(UpdateError, match="^application stage authorize refused; continue the retained operation$"):
            updater._application_stage(store, "authorize", python=Path(sys.executable).resolve())
        assert store.load() == {**record, "stage_error": {
            "stage": "authorize", "detail": "operator ancestry could not be verified\n"}}


def test_exact_darwin_browser_preflight_and_update_reestablish_verified_git_environment(tmp_path, monkeypatch):
    from claudlobby import git_update as updater, bootstrap
    from claudlobby.standalone import installation as locations
    from tests.test_host_install import _darwin_policy_fixture
    home = tmp_path / "account"; home.mkdir(mode=0o700)
    profile, _policy, environment = _darwin_policy_fixture(locations, home, monkeypatch)
    family = home / ".local/share/claudlobby-browser"
    installation = locations.Installation(family / "install", family / "data")
    monkeypatch.setenv("GIT_EXEC_PATH", "FOREIGN-HELPER")
    monkeypatch.setenv("GIT_SSL_CAINFO", "FOREIGN-CA")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("DYLD_LIBRARY_PATH", "FOREIGN-LOADER")
    monkeypatch.setenv("HTTPS_PROXY", "FOREIGN-PROXY")
    seen = []
    def run(args, **kwargs):
        seen.append((args, kwargs))
        text = kwargs.get("text")
        answer = "" if "status" in args else str(installation.source) if "--show-toplevel" in args else "a" * 40
        return subprocess.CompletedProcess(args, 0, answer if text else answer.encode(), "" if text else b"")
    monkeypatch.setattr(locations.subprocess, "run", run)
    monkeypatch.setattr(updater, "_run_local", run)
    assert installation.preflight() == "a" * 40
    updater._git(installation, "rev-parse", "HEAD")
    for args, options in seen:
        assert args[0] == str(profile.git)
        assert "core.hooksPath=/dev/null" in args and "credential.helper=" in args
        assert "core.askPass=/usr/bin/false" in args
        assert all(options["env"][key] == value for key, value in environment.items())
        assert not {"GIT_CONFIG_COUNT", "DYLD_LIBRARY_PATH", "HTTPS_PROXY"} & options["env"].keys()
    assert locations.managed_browser_runtime(locations.Installation(tmp_path / "generic", tmp_path / "data")) is None
    other_installation = locations.Installation(family / "install", tmp_path / "other-data")
    assert locations.managed_browser_runtime(other_installation) is None
    assert other_installation.preflight() == "a" * 40
    assert seen[-1][0][0] == "git"
    assert locations.managed_browser_environment(installation) == environment
    assert bootstrap._browser_environment(installation)["GIT_EXEC_PATH"] == environment["GIT_EXEC_PATH"]
    profile.python.parent.mkdir(exist_ok=True)
    profile.python.write_text("fixed fixture"); profile.python.chmod(0o700)
    other = home / "other-python"; other.write_text("other fixture"); other.chmod(0o700)
    with pytest.raises(bootstrap.BundleError, match="exact managed Darwin Python"):
        bootstrap.prepare_git_installation(installation.directory, installation.data_root,
            remote="https://example.invalid/public.git", ref="a" * 40, interpreter=other)
    assert not installation.directory.exists()
    with pytest.raises(bootstrap.BundleError, match="fixed public remote"):
        bootstrap.prepare_git_installation(installation.directory, installation.data_root,
            remote="https://example.invalid/public.git", ref="a" * 40, interpreter=profile.python)
    store = object.__new__(updater.UpdateStore)
    store.installation = installation
    dependency_calls = []
    monkeypatch.setattr(updater, "run_dependency_command", lambda args, **options:
        dependency_calls.append((args, options)) or b"fixture dependency result")
    assert store._dependency_run([profile.python, "-I", "-m", "pip", "download"]) == b"fixture dependency result"
    assert dependency_calls == [([str(profile.python), "-I", "-m", "pip", "--cert",
        str(profile.ca_bundle), "download"], {"_managed_environment": environment})]
    with pytest.raises(updater.UpdateError, match="exact managed Darwin Python"):
        store._dependency_binding({}, other)
    assert not installation.directory.exists()
    installation.bin.mkdir(mode=0o700, parents=True)
    installation.cli.write_bytes(("#!" + str(other) + "\nfixture body\n").encode())
    installation.cli.chmod(0o700)
    with pytest.raises(locations.InstallationError, match="exact managed Darwin Python"):
        locations._entry_python(installation)


def test_darwin_update_runtime_refusal_has_no_git_or_receipt_effect(tmp_path, monkeypatch):
    from claudlobby import git_update as updater
    from claudlobby.standalone import installation as locations
    from tests.test_host_install import _darwin_policy_fixture
    home = tmp_path / "account"; home.mkdir(mode=0o700)
    _profile, policy, _environment = _darwin_policy_fixture(locations, home, monkeypatch)
    family = home / ".local/share/claudlobby-browser"
    installation = locations.Installation(family / "install", family / "data")
    def refuse(**_values): raise policy.RuntimeRefusal("runtime_identity_changed")
    policy.admit_profile = refuse
    monkeypatch.setattr(updater.subprocess, "Popen", lambda *_a, **_kw: pytest.fail("Git ran before runtime admission"))
    with pytest.raises(updater.UpdateError, match="runtime_identity_changed"):
        updater._git(installation, "status")
    assert not installation.directory.exists()


# `host update continue --expected-request` (phase 2, step 8): the preparation
# script's update-continue holds the updater to the record a client read.

REQUEST = "00000000-0000-4000-8000-000000000001"


def _held_record(installation, target, kind, *, dispatched=False):
    """A pending record of `kind` at quiesce: `start`, `first_team`, `addition` or `update`."""
    with UpdateStore(installation) as store:
        initialization = None
        if kind in {"start", "first_team"}:
            initialization = {"directory": str(installation.data_root.parent / "native"),
                              "manifests": [] if kind == "start" else [str(installation.data_root / "fleet.yaml")]}
        addition = ({"manifests": {str(installation.data_root / "local/team/fleet.yaml"): "0" * 64}}
                    if kind == "addition" else None)
        record = prepare(store, target, initialization=initialization, addition=addition)
        record["phase"] = "quiesce"
        if dispatched:
            record["job_dispatch"] = {"state": "pending", "attempt": 1}
        store.save(record)
    return read_update(installation)


def _main_continue(installation, monkeypatch, *argv):
    from claudlobby import git_update as updater
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    monkeypatch.setattr(updater, "__file__", str(installation.bin / "update.py"))
    seen = []

    def apply(current, **kwargs):
        seen.append(kwargs)
        return {"update": read_update(current)}
    monkeypatch.setattr(updater, "apply_or_continue", apply)
    return updater.main(["--root", str(installation.data_root), "host", "update", *argv]), seen


@pytest.mark.parametrize("kind, dispatched", [("start", False), ("update", False), ("start", True),
                                              ("first_team", True), ("addition", True)])
def test_continue_held_to_the_current_request_is_served(update, monkeypatch, capsys, kind, dispatched):
    installation, _, target, _ = update
    _held_record(installation, target, kind, dispatched=dispatched)
    code, seen = _main_continue(installation, monkeypatch, "continue", "--expected-request", REQUEST)
    assert code == 0 and seen == [{"target": None, "from_prepared_remote": False, "convert_sealed": False,
                                   "prepare_only": False, "expected_request_id": REQUEST}]
    assert json.loads(capsys.readouterr().out)["update"]["request_id"] == REQUEST


def test_continue_held_to_another_request_is_refused(update, monkeypatch):
    installation, _, target, _ = update
    _held_record(installation, target, "update")
    raw = (installation.data_root / "state/update.json").read_bytes()
    for other in ("00000000-0000-4000-8000-0000000000ff", "not-a-uuid", "00000000-0000-4000-8000-0000000000AB"):
        with pytest.raises(UpdateError):
            _main_continue(installation, monkeypatch, "continue", "--expected-request", other)
    assert (installation.data_root / "state/update.json").read_bytes() == raw


@pytest.mark.parametrize("kind", ["first_team", "addition"])
def test_continue_held_never_dispatches_an_undispatched_team(update, monkeypatch, kind):
    from claudlobby.git_update import NotContinuable
    installation, _, target, _ = update
    _held_record(installation, target, kind)
    path = installation.data_root / "state/update.json"
    raw = path.read_bytes()
    with pytest.raises(NotContinuable):
        _main_continue(installation, monkeypatch, "continue", "--expected-request", REQUEST)
    assert path.read_bytes() == raw
    # The installed updater's own exit status for it, before anything is dispatched.
    install_updater(installation, interpreter=Path(sys.executable).resolve())
    result = subprocess.run([str(installation.bin / "claudlobby-update"), "--root", str(installation.data_root),
                             "host", "update", "continue", "--expected-request", REQUEST],
                            env=constructed_env(), capture_output=True, text=True, timeout=60)
    assert result.returncode == 7 and "never dispatched" in result.stderr and result.stdout == ""
    assert path.read_bytes() == raw


def test_the_expected_request_is_accepted_only_by_continue(update, monkeypatch):
    installation, _, target, _ = update
    _held_record(installation, target, "update")
    for argv in (["apply", "--expected-request", REQUEST], ["status", "--expected-request", REQUEST]):
        with pytest.raises(UpdateError, match="only by continue"):
            _main_continue(installation, monkeypatch, *argv)


@pytest.mark.parametrize("kind", ["first_team", "addition"])
def test_apply_never_dispatches_an_undispatched_team_for_its_own_target(update, monkeypatch, kind):
    """A Preview for target T made after a client read the record: `apply T`
    refuses it under the lock, before authorization or any dispatch."""
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    _held_record(installation, target, kind)
    path = installation.data_root / "state/update.json"
    raw = path.read_bytes()
    monkeypatch.setattr(updater, "_dispatch_locked", lambda *_a: pytest.fail("dispatched"))
    monkeypatch.setattr(updater, "_application_stage", lambda *_a, **_k: pytest.fail("authorized"))
    with pytest.raises(updater.NotContinuable, match="never dispatched"):
        updater.apply_or_continue(installation, target=target, from_prepared_remote=True)
    assert path.read_bytes() == raw
    # The installed updater's own exit status for it.
    install_launcher(installation, interpreter=Path(sys.executable).resolve())
    install_updater(installation, interpreter=Path(sys.executable).resolve())
    result = subprocess.run([str(installation.bin / "claudlobby-update"), "--root", str(installation.data_root),
                             "host", "update", "apply", target],
                            env=constructed_env(), capture_output=True, text=True, timeout=60)
    assert result.returncode == 7 and "never dispatched" in result.stderr and result.stdout == ""
    assert path.read_bytes() == raw


def test_a_launch_still_dispatches_its_own_prepared_team(update, monkeypatch):
    """A Launch resolves no prepared remote: its call passes the new refusal."""
    import types
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    _held_record(installation, target, "first_team")
    monkeypatch.setattr(updater, "runpy", types.SimpleNamespace(run_path=lambda *_a, **_k: (_ for _ in ()).throw(
        RuntimeError("past the refusal"))))
    with pytest.raises(RuntimeError, match="past the refusal"):
        updater.apply_or_continue(installation, expected_request_id=REQUEST)


def _progress_record():
    """One ready-to-read synthetic entry, with one timer, one service and one busy manager."""
    from claudlobby import git_update as updater
    from claudlobby.update_services import consumer_scope
    rows = {}
    for name in ("sample.timer", "sample.service", "lead.service"):
        bot = name.startswith("lead")
        rows[name] = {"intent": {"target": name, "manager": "Linux",
                      "installed": [{"path": "/native/" + name}], "scheduled": name == "sample.service",
                      "restore_native": "enabled loaded active", "declaration": {"fleet": "studio", "bot": "lead"},
                      "disposition": "running" if bot else "resident",
                      "bot_binding": ["/private/lead", "lead", "/private"] if bot else None}}
        if not bot:
            rows[name]["stop"] = "done"
    record = {**deepcopy(STATUS_RECORD), "phase": "quiesce", "request_id": REQUEST, "consumers": rows,
              "job_clock": {"pending_at": 95, "entered_at": 100},
              "updater_job": {"target": "example.service"},
              "scope": consumer_scope([item["intent"] for item in rows.values()])}
    updater._begin_progress(record, entering=True)
    rows["lead.service"].update(checkpoint_state="waiting_for_native_idle", checkpoint_operation=REQUEST)
    facts = record["runner_progress"]
    facts["entered"] = facts["stage_started"] = {"at": 100, "monotonic": 10}
    updater.record_progress_wait(record, "native_idle", unit="lead.service", limit=900)
    facts["wait"]["started"] = {"at": 115, "monotonic": 25}
    return record


def _frame(record, state="running", second=145, **extra):
    from claudlobby import git_update as updater
    now = {"at": second, "monotonic": second - 90}
    observation = {"key": updater._observation_key(record), "state": state, "deadline": second - 88, **extra}
    return updater.progress_view(record, observation, now)


def test_progress_reentry_and_save_without_progress(update, monkeypatch):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target, consumers=_progress_record()["consumers"])
        record.update(phase="quiesce", job_dispatch={"state": "pending", "attempt": 2},
                      job_clock={"pending_at": 95}, stage_error={"stage": "quiesce", "detail": "PRIVATE"})
        store.save(record)
        jobs, _ = _bound_native_job(store, "running")
    jobs.verify_update_job_runner = lambda *_a, **_kw: None
    monkeypatch.setattr(updater, "_retained_job", lambda *_a, **_kw: (jobs, installation, None))
    monkeypatch.setattr(updater, "_notify_unfinished", lambda *_: None)
    monkeypatch.setattr(updater, "_epoch", lambda: 100)
    monkeypatch.setattr(updater, "_point", lambda: {"at": 100, "monotonic": 10})
    entries = []

    def run(store):
        record = store.load()
        entries.append(deepcopy(record))
        assert "stage_error" not in record
        if len(entries) == 1:
            record["stage_error"] = {"stage": "quiesce", "detail": "PRIVATE"}
            store.save(record)
            raise UpdateError("interrupted")
        with pytest.raises(UpdateError, match="runner entry changed"):
            store.save(entries[0])
        assert _frame(record)["stage_inactive_s"] == 45
        monkeypatch.setattr(updater, "_point", lambda: {"at": 130, "monotonic": 40})
        item = record["consumers"]["lead.service"]
        item["checkpoint_state"] = "native_session_verified"
        store.save(record)
        assert _frame(record)["stage_inactive_s"] == 45
        item["stop"] = "done"
        store.save(record)
        assert _frame(record)["since_unit_s"] == _frame(record)["stage_inactive_s"] == 15
        assert _frame(record)["prior_error"] is True
        assert _frame(record, "inactive")["state"] == "unknown"
        assert _frame(record, "inactive", repeated=True)["state"] == "interrupted"
        assert _frame(record, key=updater._observation_key(entries[0]))["worker"] == "unknown"

    monkeypatch.setattr(updater, "run_prepared_update", run)
    with pytest.raises(UpdateError, match="interrupted"):
        updater._run_native_update(installation)
    updater._run_native_update(installation)
    assert [row["runner_progress"]["entry_seq"] for row in entries] == [1, 2]
    assert [row["job_clock"]["entered_at"] for row in entries] == [100, 100]


def test_progress_keeps_uninstrumented_phases_unknown_and_refuses_a_late_stage():
    from claudlobby import git_update as updater
    current = _progress_record()
    stale = deepcopy(current)
    current["phase"] = "restore"
    # A previous version has moved the actual phase without emitting clocks.
    updater._save_progress(current, deepcopy(current), updater._entry_identity(current))
    assert _frame(current)["state"] == "unknown"
    # A fresh writer which did see the transition owns that new stage.
    updater._save_progress(stale, current, updater._entry_identity(current))
    with pytest.raises(UpdateError, match="runner phase changed"):
        updater._save_progress(current, stale, updater._entry_identity(stale))


def test_browser_status_v2_shares_the_live_verdict_and_separates_private_binding():
    from claudlobby import git_update as updater
    record = _progress_record()
    frame = _frame(record)
    frame["private"] = frame["units"]["labels"] = frame["schedules"]["jobs"] = "PRIVATE"
    result = updater._browser_status_v2(record, frame)
    assert result["binding"] == {"request_id": REQUEST, "target": record["target"]}
    display = result["progress"]
    assert display["prior_error"] and display["wait"] == {"reason": "native_idle", "seconds": 30, "limit_s": 900}
    assert display["schedules"] == {"held": 1, "restored": 0, "success_after_restore": None}
    for key in ("attempt", "entry_seq", "worker", "phase", "state", "next", "automatic", "entry_elapsed_s"):
        assert display[key] == frame[key]
    assert display["state"] == "waiting" and display["next"] == "wait"
    for private in (REQUEST, record["target"], "PRIVATE", "studio", "lead", "sample.timer"):
        assert private not in json.dumps(display)
    record["runner_progress"]["attempt"] += 1
    stale = updater._browser_status_v2(record, _frame(record))["progress"]
    assert stale["state"] == "unknown" and stale["next"] == "inspect" and not stale["wait"]


def test_browser_status_v2_requires_a_representable_attempt():
    from claudlobby import git_update as updater
    record = _progress_record()
    frame = _frame(record)
    frame["attempt"] = 2**63 - 1
    assert updater._browser_status_v2(record, frame)["progress"]["attempt"] == 2**63 - 1
    frame["attempt"] += 1
    with pytest.raises(updater.UpdateError, match="binding unavailable"):
        updater._browser_status_v2(record, frame)


def test_browser_status_v2_reads_only_the_expected_request_even_under_lock(update):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    door = _installed_door(installation)
    option = "--browser-status-v2"
    empty = door("status", option)
    assert empty.returncode == 0 and json.loads(empty.stdout) == {
        "browser_status_version": 2, "read_only": True, "binding": None, "progress": None}
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        result = door("status", option, "--expected-request", REQUEST)
        assert result.returncode == 0 and not result.stderr
        assert len(result.stdout.encode()) <= updater._BROWSER_STATUS_BYTES
        view = json.loads(result.stdout)
        assert view["binding"] == {"request_id": REQUEST, "target": target}
        assert view["progress"]["state"] == "preparing"
        assert door("status", "--browser-status").stdout == updater.browser_status(record) + "\n"
        lost = door("status", option, "--expected-request", "00000000-0000-4000-8000-000000000099")
        assert lost.returncode == 7 and not lost.stdout
        for args in (("apply",), ("continue",), ("status", "--browser-status"), ("status", "--watch"),
                     ("status", "--progress"), ("status", "--full"), ("status", "--expected-request", "bad")):
            assert door(*args, option).returncode == 2
        assert store.load() == record
    (installation.data_root / "state/update.json").write_text('{"malformed":"PRIVATE"}')
    bad = door("status", option)
    assert bad.returncode == 6 and not bad.stdout and "PRIVATE" not in bad.stderr


def test_progress_only_reports_a_current_proved_wait():
    from claudlobby import git_update as updater
    record = _progress_record()
    frame = _frame(record)
    assert (frame["state"], frame["worker"], frame["automatic"], frame["next"]) == ("waiting", "running", True, "wait")
    assert frame["wait"] == {"reason": "native_idle", "seconds": 30, "limit_s": 900, "fleet": "studio", "bot": "lead"}
    assert frame["units"] == {"done": 2, "total": 3, "bots_done": 0, "bots_total": 1, "running_done": 0,
                              "running_total": 1, "checking": False, "other_done": 2, "other_total": 2}
    assert frame["schedules"] == {"held": 1, "restored": 0, "success_after_restore": None}
    assert frame["prior_error"] and frame["since_unit_s"] is None
    assert "studio/lead" in updater._progress_text(frame)
    assert not _frame(record, second=1020)["automatic"]
    assert _frame(record, second=1020)["next"] == "investigate"
    for variant in (_frame(record, "unloaded"), _frame(record, second=80), _frame(record, deadline=53),
                    _frame(record, "inactive"), _frame(record, key=("different",))):
        assert (variant["state"], variant["wait"], variant["automatic"], variant["next"]) == (
            "unknown", None, False, "inspect")
    assert _frame(record, "starting")["state"] == "starting"
    record["stage_error"] = {"stage": "quiesce", "detail": "private"}
    assert _frame(record)["state"] == "resolving"
    record.pop("stage_error")
    record["runner_progress"]["wait"]["unit"] = "sample.timer"
    assert _frame(record)["state"] == "unknown"
    record.pop("runner_progress")
    assert _frame(record)["state"] == "unknown"


@pytest.mark.parametrize("newer", ["stage_started", "unit", "advanced"])
def test_progress_refuses_a_wait_older_than_the_stage_or_its_progress(newer):
    record = _progress_record()
    # The UTC second can be identical even when monotonic ordering contradicts it.
    record["runner_progress"][newer] = {"at": 115, "monotonic": 25.25}
    frame = _frame(record)
    assert (frame["state"], frame["wait"], frame["automatic"]) == ("unknown", None, False)


@pytest.mark.parametrize("defect", ["missing", "different", "no_unit", "empty_unit", "bool_unit", "bool_advance", "bool_wait"])
def test_progress_requires_matching_unit_and_advance_clocks_during_a_live_wait(defect):
    record = _progress_record()
    facts = record["runner_progress"]
    # Simulate entry near boot. True compares equal to 1, but isn't a clock.
    record["job_clock"].update(pending_at=90, entered_at=90)
    facts["entered"] = facts["stage_started"] = {"at": 90, "monotonic": 0}
    facts["unit"] = {"at": 91, "monotonic": 1}
    facts["advanced"] = dict(facts["unit"])
    facts["wait"]["started"] = dict(facts["unit"])
    assert _frame(record)["state"] == "waiting"
    if defect == "missing":
        facts.pop("advanced")
    elif defect == "no_unit":
        facts.pop("unit")
    elif defect == "different":
        facts["advanced"]["monotonic"] = 0.75
    elif defect == "empty_unit":
        facts["unit"] = {}
    else:
        point = {"bool_unit": facts["unit"], "bool_advance": facts["advanced"],
                 "bool_wait": facts["wait"]["started"]}[defect]
        point["monotonic"] = True
    frame = _frame(record)
    assert (frame["state"], frame["wait"], frame["automatic"], frame["next"]) == ("unknown", None, False, "inspect")


@pytest.mark.parametrize("reason, phase", [("drain", "restore"), ("drain", "git"),
                                          ("cutover", "restore"), ("cutover", "done")])
def test_progress_refuses_a_reader_gate_outside_its_phase(reason, phase):
    record = _progress_record()
    record["phase"] = record["runner_progress"]["phase"] = phase
    record["runner_progress"]["wait"].update(reason=reason, unit=None)
    frame = _frame(record)
    assert (frame["state"], frame["wait"], frame["automatic"]) == ("unknown", None, False)


def test_progress_evidence_is_bound_to_dispatch_outcome_and_health():
    from claudlobby import git_update as updater
    record = _progress_record()
    record["job_dispatch"].update(state="pending", attempt=3)
    record["job_clock"] = {"pending_at": 101}
    updater._begin_progress(record, entering=False)
    assert _frame(record)["state"] == "starting"
    assert not _frame(record)["automatic"]
    assert _frame(record, "inactive", repeated=True)["state"] == "unknown"
    record["job_outcome"] = record["runner_progress"]["outcome"] = {"attempt": 3, "at": 135, "result": "refused"}
    assert _frame(record, "inactive")["state"] == "refused"
    record = _progress_record()
    record["job_dispatch"]["state"] = "finished"
    record["job_outcome"] = record["runner_progress"]["outcome"] = {"attempt": 2, "at": 135, "result": "finished"}
    record["runner_progress"].pop("wait")
    assert _frame(record)["state"] == "resolving"
    assert _frame(record, "failed")["next"] == "continue"
    record["phase"] = record["runner_progress"]["phase"] = "done"
    for row in record["consumers"].values():
        row.update(stop="done", restore="done")
    record.update(health_errors={}, config_committed=True, git_complete=True)
    assert _frame(record, "inactive")["state"] == "healthy"
    assert _frame(record, "inactive")["schedules"]["restored"] == 1
    assert _frame(record, "failed")["state"] == "unknown"
    record["consumers"]["sample.timer"]["restore_error"] = "PRIVATE"
    stale = _frame(record, "inactive")
    assert stale["state"] == "unknown"
    assert updater._browser_status_v2(record, stale)["progress"]["unhealthy_units"] is None
    record["health_errors"] = {"sample.timer": "PRIVATE"}
    frame = _frame(record, "inactive")
    assert frame["state"] == "health_issues" and frame["units"]["done"] == 2
    assert frame["schedules"]["restored"] == 0 and "PRIVATE" not in json.dumps(frame)
    # The line of a progress read opens with what is down, and says the way on once (#2737).
    line = updater._progress_text(frame)
    assert line.startswith("The timed job sample of team studio is off: ") and line.count("host update continue") == 1
    assert "health error" in line and "PRIVATE" not in line
    display = updater._browser_status_v2(record, frame)["progress"]
    assert display["state"] == "health_issues" and display["next"] == "repair"
    assert display["unhealthy_units"] == 1 and "sample.timer" not in json.dumps(display)
    record["job_outcome"]["attempt"] = 1
    assert _frame(record, "inactive")["state"] == "unknown"


def test_the_progress_line_opens_with_what_is_down_after_a_killed_run_too(monkeypatch):
    """A run that was killed saved no outcome, and `status` finds that out by looking at its process."""
    from claudlobby import git_update as updater
    record = _progress_record()
    record["runner_progress"].pop("wait")
    record["phase"] = record["runner_progress"]["phase"] = "done"
    for row in record["consumers"].values():
        row.update(stop="done", restore="done")
    record["consumers"]["sample.timer"]["restore_error"] = "PRIVATE"
    record.update(health_errors={"sample.timer": "PRIVATE"}, config_committed=True, git_complete=True)
    frame = _frame(record, "inactive", repeated=True)
    assert (frame["state"], frame["next"]) == ("health_issues", "repair")
    monkeypatch.setattr(updater, "read_update", lambda _installation: record)
    monkeypatch.setattr(updater, "job_now", lambda _installation, _record: {"stopped": updater._ended_silently(record)})
    updater._add_now(None, frame)
    line = updater._progress_text(frame)
    assert line.startswith("The timed job sample of team studio is off: ") and "The last run stopped too" in line
    assert line.count("host update continue") == 1 and "PRIVATE" not in line


def test_progress_coverage_follows_one_entry_without_claiming_work(monkeypatch):
    from claudlobby import git_update as updater
    record = _progress_record()
    assert _frame(record)["coverage"] is None
    key = "sample.timer"
    timer = record["consumers"][key]

    def stamp(at, event, name=None):
        monkeypatch.setattr(updater, "_point", lambda: {"at": at, "monotonic": at - 90})
        updater.record_coverage(record, event, name)

    stamp(94, "fenced")
    stamp(101, "pausing", key)
    stamp(103, "quiet", key)
    first = _frame(record)["coverage"]
    assert first["fenced_at"] == updater._utc(94) and first["committed_at"] is None
    assert first["schedules"]["quieted"] == 1 and first["schedules"]["longest_quiet_s"] is None
    assert first["schedules"]["release_unconfirmed"] == 0
    assert "coverage" not in updater.status_view(record)["update"]
    assert "sample.timer" not in json.dumps(first)

    record["phase"] = record["runner_progress"]["phase"] = "restore"
    record["runner_progress"].pop("wait")
    record["config_committed"] = True
    stamp(117, "committing")
    stamp(118, "committed")
    timer["restore"] = "pending"
    stamp(120, "installing_hold", key)
    stamp(121, "hold_loaded", key)
    stamp(122, "resuming", key)
    frame = _frame(record)
    assert frame["coverage"]["schedules"]["release_unconfirmed"] == 1
    assert "unconfirmed" in updater._progress_text(frame)
    # A fresh runner may have installed the hold after an earlier runner committed.
    from copy import deepcopy
    retry = deepcopy(record)
    retry["runner_progress"]["entry_seq"] += 1
    for edge in ("installing_hold", "hold_loaded", "resuming"):
        retry["coverage"]["units"][key][edge]["entry_seq"] += 1
    interrupted = _frame(retry)
    counts = interrupted["coverage"]["schedules"]
    assert counts["release_unconfirmed"] == 1 and counts["longest_quiet_s"] is None
    assert "unconfirmed" in updater._progress_text(interrupted)
    retry["coverage"]["fenced"]["monotonic"] = 5000  # A reboot reset the worker clock.
    rebooted = _frame(retry)["coverage"]
    assert rebooted["fenced_at"] is None and rebooted["schedules"] == counts
    stamp(125, "hold_marked", key)
    stamp(126, "releasing", key)
    stamp(127, "released", key)
    stamp(129, "restored", key)
    timer["restore"] = "done"
    frame = _frame(record)
    assert frame["coverage"]["committed_at"] == updater._utc(118)
    assert frame["coverage"]["schedules"] == {
        "quieted": 1, "restored": 1, "uncertain": 0, "longest_quiet_s": 19, "release_unconfirmed": 0}
    assert frame["schedules"]["success_after_restore"] is None
    assert "Pause history incomplete" not in updater._progress_text(frame)

    premature = deepcopy(record)
    premature["coverage"]["committing"].update(at=102, monotonic=12)
    refused = _frame(premature)
    assert refused["coverage"] is None and refused["next"] == frame["next"]

    lost = deepcopy(record)
    del lost["coverage"]["units"][key]
    for step, expected in (("done", 1), ("pending", 1), ("files", 0)):
        lost["consumers"][key]["restore"] = step
        assert _frame(lost)["coverage"]["schedules"]["release_unconfirmed"] == expected

    missing = deepcopy(record)
    del missing["coverage"]["units"][key]["installing_hold"]
    incomplete = _frame(missing)
    assert incomplete["coverage"]["schedules"]["release_unconfirmed"] == 1
    assert incomplete["coverage"]["schedules"]["restored"] == 0
    assert "unconfirmed" in updater._progress_text(incomplete)
    assert incomplete["next"] == frame["next"]

    timer["restore_error"] = "PRIVATE"
    assert _frame(record)["coverage"]["schedules"]["restored"] == 0
    del timer["restore_error"]
    # A new entry can see prior evidence but cannot join the two into a duration.
    record["runner_progress"]["entry_seq"] += 1
    record["job_clock"]["entered_at"] = 135
    record["runner_progress"]["entered"] = record["runner_progress"]["stage_started"] = {"at": 135, "monotonic": 45}
    resumed = _frame(record)
    summary = updater._progress_text(resumed)
    assert "1 restored" in summary and "Pause history incomplete for 1 schedule." in summary
    assert key not in summary and "unconfirmed" not in summary
    partial = resumed["coverage"]
    assert partial["committed_at"] is None and partial["schedules"]["longest_quiet_s"] is None
    assert partial["schedules"]["uncertain"] == 1 and partial["schedules"]["restored"] == 0
    assert partial["schedules"]["release_unconfirmed"] == 0
    # UTC alone cannot order a prior hold and a boundary in the same second.
    for edge, at, monotonic in (("installing_hold", 94, 3.75), ("released", 135, 45.25)):
        skewed = deepcopy(record)
        skewed["coverage"]["units"][key][edge].update(at=at, monotonic=monotonic)
        assert _frame(skewed)["coverage"]["schedules"]["release_unconfirmed"] == 1
    rebooted = deepcopy(record)
    rebooted["coverage"]["fenced"]["monotonic"] += 5000
    for event in rebooted["coverage"]["units"][key].values():
        event["monotonic"] += 5000
    assert _frame(rebooted)["coverage"]["schedules"]["release_unconfirmed"] == 0
    for edge, at in (("installing_hold", 94), ("released", 135)):
        ambiguous = deepcopy(rebooted)
        ambiguous["coverage"]["units"][key][edge].update(at=at, monotonic=5000 + at - 90)
        assert _frame(ambiguous)["coverage"]["schedules"]["release_unconfirmed"] == 1
    record["coverage"]["units"][key]["hold_marked"]["entry_seq"] += 1
    assert _frame(record)["coverage"]["schedules"]["release_unconfirmed"] == 1


def test_progress_coverage_rejects_foreign_or_broken_clocks_without_changing_actions():
    from claudlobby import git_update as updater
    record = _progress_record()
    for fence, request in (({"at": 94, "monotonic": 4}, "different"),
                           ({"at": 94, "monotonic": 40}, REQUEST),
                           ({"at": 104, "monotonic": 14}, REQUEST)):
        record["coverage"] = {"request_id": request, "fenced": fence, "units": {}}
        frame = _frame(record)
        assert frame["coverage"] is None
        assert (frame["state"], frame["next"]) == ("waiting", "wait")
    record["coverage"]["fenced"] = {"at": 94, "monotonic": 4}
    for invalid in ("PRIVATE", {"sample.timer": "PRIVATE"}, {"sample.timer": {"pausing": "PRIVATE"}}):
        record["coverage"]["units"] = invalid
        updater.record_coverage(record, "pausing", "sample.timer")
        frame = _frame(record)
        assert frame["coverage"] is None and "PRIVATE" not in json.dumps(frame)
        assert (frame["state"], frame["next"]) == ("waiting", "wait")


def _completed_coverage(record, consumers):
    """Synthetic single-entry receipts, seconds 94–140, reused by the uptime route."""
    from claudlobby.update_services import consumer_scope

    def point(at):
        return {"at": at, "monotonic": at - 90}

    def event(at):
        return dict(point(at), attempt=2, entry_seq=3)

    scope = consumer_scope([item["intent"] for item in consumers.values()])
    outcome = {"attempt": 2, "result": "finished", "at": 140}
    facts = dict(request_id=record["request_id"], phase="done", attempt=2, entry_seq=3,
                 entered=point(100), stage_started=point(135), advanced=point(135), outcome=outcome)
    coverage = dict(request_id=record["request_id"], fenced=point(94), committing=event(110),
                    committed=event(115), units={})
    for name, item in consumers.items():
        item.update(stop="done", restore="done")
        if name.endswith(".timer"):
            edges = dict(pausing=101, quiet=105, installing_hold=120, hold_loaded=121,
                         resuming=125, hold_marked=126, releasing=127, released=128, restored=129)
        elif item["intent"].get("phase") == "ingest":
            edges = dict(pausing=107, quiet=108, resuming=119, restored=120)
        elif item["intent"]["manager"] == "Darwin" and item["intent"]["scheduled"]:
            edges = dict(pausing=101, quiet=105, resuming=125, restored=129)
        else:
            continue
        coverage["units"][name] = {edge: event(at) for edge, at in edges.items()}
    quiet = {key: {"identity": value, "evidence_sha256": SHA} for key, value in scope.items()}
    return dict(record, phase="done", git_complete=True, config_committed=True, health_errors={},
                job_clock=dict(pending_at=95, entered_at=100), job_dispatch=dict(state="finished", attempt=2),
                runner_progress=facts, job_outcome=outcome, consumers=consumers, scope=scope, quiet=quiet,
                coverage=coverage)


@pytest.mark.parametrize("manager", ["Linux", "Darwin"])
@pytest.mark.parametrize("added", [False, True])
def test_progress_observes_only_complete_work_of_the_restored_publication(tmp_path, manager, added, monkeypatch):
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    from claudlobby.standalone import installation as native
    from claudlobby.active_config import _fingerprint

    root = tmp_path.resolve() / "data"
    installation = native.Installation(tmp_path.resolve() / "app", root)
    (root / "state").mkdir(parents=True)
    cli = [str(installation.cli), "--root", str(root)]
    commands = {"keepalive": [str(installation.native / "keepalive-all.sh"), "studio"],
                "fleet-pulse": [*cli, "--fleet", "studio", "fleet", "pulse"],
                "session-export": [*cli, "_session-export-tick", "studio"]}
    rows, consumers, jobs = [], {}, {}
    for name, command in commands.items():
        for suffix in ([".plist"] if manager == "Darwin" else [".service", ".timer"]):
            key = ("gui/123/" + name) if manager == "Darwin" else name + suffix
            source = str(root / (name + suffix))
            timer = suffix == ".timer"
            service = name + ".service" if timer else None
            row = dict(fleet="studio", scope="fleet", platform=manager, source=source, enroll=True,
                       service=service, admission=None if timer else dict(command=command, mode="oneshot"))
            rows.append(row)
            if not timer:
                jobs[name] = row
            consumers[key] = {"intent": dict(target=key, manager=manager, installed=[{}], scheduled=not timer,
                declaration=dict(source=source, fleet="studio", service=service), bot_binding=None,
                restore_native="enabled loaded active")}
            if added and name == "keepalive":
                intent = consumers[key]["intent"]
                del intent["restore_native"]
                intent.update(kind="added", installed=[], enroll=True, enabled=True, scheduled=True)
    stopped = root / "off/data/.stopped"
    stopped.parent.mkdir(parents=True)
    stopped.write_text("unchanged since the validated stop")
    consumers["off"] = {"intent": dict(target="off", manager=manager, scheduled=False, installed=[],
        bot_binding=[str(stopped.parent.parent), "team.off", "/tmp"], declaration=dict(source="/example/off", fleet="studio", bot="off"))}
    consumers["lead"] = {"intent": dict(target="lead", manager=manager, scheduled=False, installed=[{}],
        bot_binding=[str(root / "lead"), "team.lead", "/tmp"], declaration=dict(source="/example/lead", fleet="studio", bot="lead"))}
    record = _completed_coverage(_progress_record(), consumers)
    record["coverage"]["stops"] = {"off": [stopped.stat().st_ino, stopped.stat().st_ctime_ns]}
    snapshot = dict(schema=1, installation=str(installation.directory), data_root=str(root),
                    source=str(installation.source), revision=record["target"], units=rows,
                    supervision=dict(directory=str(root / "units"), manager=manager),
                    identities=dict(fleets=dict(studio=dict(bots=dict(lead="one", off="two")))))
    snapshot["fingerprint"] = _fingerprint(snapshot)
    record["candidate_config"] = snapshot
    (root / "state/config.json").write_text(json.dumps(snapshot))
    now = dict(at=150, monotonic=60)
    monkeypatch.setattr(native, "time", SimpleNamespace(time=lambda: 143, monotonic=lambda: 53))

    def counts():
        return updater._job_summary(installation, record, now)

    def observe(name, body, **override):
        job = jobs[name]
        fd = native._job_observation(installation, job, snapshot, {**record, **override})
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
        path = native.recovery_file(root, job)
        os.utime(path, (145, 145))
        return path

    assert native._job_observation(installation, jobs["keepalive"], snapshot, dict(record, phase="restore")) is None
    # Health repair stays in done. A job whose own schedule is not back leaves no result, and every other does (#2737).
    schedule = "keepalive.timer" if manager == "Linux" else "gui/123/keepalive"
    repair = deepcopy(dict(record, health_errors={schedule: "not restored"}))
    repair["consumers"][schedule]["restore_error"] = "not restored"
    assert native._job_observation(installation, jobs["keepalive"], snapshot, repair) is None
    os.close(native._job_observation(installation, jobs["fleet-pulse"], snapshot, repair))
    native.recovery_file(root, jobs["fleet-pulse"]).unlink()
    assert all(item == dict(expected=1, verified=0, empty=0) for item in counts().values())
    observe("keepalive", b"lead\ndone\n")
    assert {job: item["verified"] for job, item in counts().items()} == {
        "keepalive": 1, "fleet-pulse": 0, "session-export": 0}
    # A daily job that ran before `continue` need not run again: an earlier entry's result counts, a later one's not.
    for (attempt, entry), verified in {(2, 2): 1, (1, 9): 1, (2, 4): 0, (3, 1): 0}.items():
        facts = {**record["runner_progress"], "attempt": attempt, "entry_seq": entry}
        observe("keepalive", b"lead\ndone\n", runner_progress=facts, health_errors={"other.service": "down"})
        assert counts()["keepalive"]["verified"] == verified, (attempt, entry)
    observe("keepalive", b"lead\ndone\n")
    # A failed lookup cannot establish that a stopped bot has no unit.
    (root / "units").touch()
    assert counts()["keepalive"]["verified"] == 0
    (root / "units").unlink()
    pulse = b"lead:team.lead:/tmp\noff:team.off:stopped\ndone\nexit-ok\n"
    for bad in (pulse.removesuffix(b"exit-ok\n"), pulse.replace(b"done\n", b""),
                pulse.replace(b":stopped", b":/tmp"), pulse.replace(b":/tmp", b":/peer"),
                b"lead:team.lead:/tmp\ndone\nexit-ok\n", pulse.replace(b"off:team.off:stopped", b"lead:team.lead:/tmp"),
                pulse.replace(b"team.off", b"other.off"), pulse[:-5], pulse[:-1], b"x"*40000):
        observe("fleet-pulse", bad)
        assert counts()["fleet-pulse"]["verified"] == 0
    observe("session-export", b"lead\noff\ndone\n")
    assert counts()["session-export"] == dict(expected=1, verified=0, empty=1)
    observe("session-export", b"+lead\noff\ndone\n")
    late = native._job_observation(installation, jobs["fleet-pulse"], snapshot, record)
    assert late >= 10 and os.get_inheritable(late)  # keep the shell's runtime-use lock on 9
    observe("fleet-pulse", pulse, request_id="previous")
    with os.fdopen(late, "wb") as stream:
        stream.write(pulse)
    assert counts()["fleet-pulse"]["verified"] == 0
    path = observe("fleet-pulse", pulse)
    with monkeypatch.context() as m:
        m.delitem(record["coverage"], "stops")
        assert counts()["fleet-pulse"]["verified"] == 0
    with monkeypatch.context() as m:  # The jobs look after a bot that the update left running as well.
        m.setitem(record, "stays", {"lead": {"intent": record["consumers"]["lead"]["intent"]}})
        for part in ("consumers", "scope", "quiet"):
            m.delitem(record[part], "lead")
        assert counts()["fleet-pulse"]["verified"] == 1
    assert all(item["verified"] == 1 for item in counts().values())
    frame = _frame(record, "inactive")
    frame["schedules"]["jobs"] = counts()
    assert "keepalive 1/1" in updater._progress_text(frame)
    assert "jobs" not in updater._browser_status_v2(record, frame)["progress"]["schedules"]

    # A continuation can restore a committed update without owning its pause.
    record["job_clock"].update(pending_at=116, entered_at=117)
    record["runner_progress"]["entered"] = dict(at=117, monotonic=27)
    for edge in ("committing", "committed"):
        record["coverage"][edge].update(attempt=1, entry_seq=2)
    for events in record["coverage"]["units"].values():
        for edge in ("pausing", "quiet"):
            events[edge].update(attempt=1, entry_seq=2)
    assert updater.closed_update_pauses(record, now) == {}
    resumed = _frame(record, "inactive")
    resumed["schedules"]["jobs"] = counts()
    assert resumed["state"] == "healthy"
    assert all(item["verified"] == 1 for item in resumed["schedules"]["jobs"].values())
    summary = updater._progress_text(resumed)
    assert f"Pause history incomplete for {2 if added else 3} schedules." in summary
    assert "keepalive 1/1" in summary
    with monkeypatch.context() as m:
        schedule = "keepalive.timer" if manager == "Linux" else "gui/123/keepalive"
        if added:
            with monkeypatch.context() as disabled:
                disabled.setitem(record["consumers"][schedule]["intent"], "enabled", False)
                assert counts()["keepalive"]["verified"] == 0
        m.setitem(record["consumers"][schedule], "restore", "pending")
        assert counts()["keepalive"]["verified"] == 0

    def full(*args, **kwargs):
        raise OSError("no space left")

    with monkeypatch.context() as m:
        m.setattr(os, "open", full)
        with pytest.raises(OSError, match="no space left"):
            native._job_observation(installation, jobs["session-export"], snapshot, record)
    assert counts()["session-export"] == dict(expected=1, verified=0, empty=0)
    (root / "units").mkdir()
    (root / "units/off").touch()
    stopped.unlink()
    assert counts()["keepalive"]["verified"] == 0
    assert counts()["fleet-pulse"]["verified"] == 0
    path = observe("fleet-pulse", pulse.replace(b":stopped", b":/tmp"))
    assert counts()["fleet-pulse"]["verified"] == 1
    observe("keepalive", b"lead\noff\ndone\n")
    assert counts()["keepalive"]["verified"] == 1
    path.unlink()
    os.mkfifo(path)
    assert counts()["fleet-pulse"]["verified"] == 0
    record["candidate_config"]["revision"] = "changed"
    assert counts() is None


def test_historical_pause_requires_one_closed_attempt_and_checks_both_clocks(monkeypatch):
    from claudlobby import git_update as updater

    record = _progress_record()
    record = _completed_coverage(record, record["consumers"])
    now = {"at": 150, "monotonic": 60}
    monkeypatch.setattr(updater, "_observe_progress", lambda *_: pytest.fail("native observation"))
    assert updater.closed_update_pauses(record, now) == {"sample.timer": (106, 125)}
    frame = updater.progress_view(record, None, now)
    assert frame["worker"] == "unknown" and frame["next"] == "inspect"
    assert frame["coverage"]["schedules"] is None
    for edge in ("pausing", "quiet", "installing_hold", "hold_loaded", "resuming", "hold_marked",
                 "releasing", "released", "restored"):
        changed = deepcopy(record)
        del changed["coverage"]["units"]["sample.timer"][edge]
        assert updater.closed_update_pauses(changed, now) == {}
    for path, value in (
        (("coverage", "request_id"), "another"),
        (("runner_progress", "entry_seq"), 4),
        (("job_clock", "pending_at"), 90),
        (("coverage", "committed", "attempt"), 1),
        (("coverage", "units", "sample.timer", "quiet", "entry_seq"), 2),
        (("coverage", "units", "sample.timer", "quiet", "monotonic"), 17),
        (("job_clock", "entered_at"), 99),
        (("consumers", "sample.timer", "restore_error"), "private"),
        (("job_outcome", "result"), "unfinished"),
    ):
        changed = deepcopy(record)
        cursor = changed
        for name in path[:-1]:
            cursor = cursor[name]
        cursor[path[-1]] = value
        assert updater.closed_update_pauses(changed, now) == {}
    for change in ({"monotonic": 200}, {"at": 130}, {"monotonic": 8}):
        changed = deepcopy(record)
        changed["coverage"]["units"]["sample.timer"]["quiet"].update(change)
        with pytest.raises(UpdateError):
            updater.closed_update_pauses(changed, now)
    with pytest.raises(UpdateError):
        updater.closed_update_pauses(record, {"at": 150, "monotonic": 3})


def test_progress_reconciliation_advances_on_an_actual_repair_without_rewinding_done(monkeypatch):
    from claudlobby import git_update as updater
    record = _progress_record()
    record.update(phase="done", config_committed=True, health_errors={"sample.timer": "failed"})
    for item in record["consumers"].values():
        item.update(stop="done", restore="done")
    record["consumers"]["sample.timer"]["restore_error"] = "failed"
    monkeypatch.setattr(updater, "_point", lambda: {"at": 100, "monotonic": 10})
    updater._begin_progress(record, entering=True)
    original = deepcopy(record)
    assert _frame(record)["units"]["done"] == 2
    assert _frame(record)["since_unit_s"] is None
    monkeypatch.setattr(updater, "_point", lambda: {"at": 130, "monotonic": 40})
    record["consumers"]["sample.timer"].pop("restore_error")
    updater._save_progress(original, record, updater._entry_identity(original))
    frame = _frame(record)
    assert frame["phase"] == "done" and frame["state"] == "running"
    assert frame["omitted"]["restore_errors"] == 0 and "health_errors" not in frame["omitted"]
    assert "health errors" not in updater._progress_text(frame)
    assert frame["units"]["done"] == 3 and frame["since_unit_s"] == 15
    assert updater._browser_status_v2(record, frame)["progress"]["unhealthy_units"] is None


def test_progress_counts_a_failed_unit_as_work_and_not_as_done(monkeypatch):
    """#2737: the stage's watch goes on past it, so the record's clock must too, or the frame calls the run stuck."""
    from claudlobby import git_update as updater
    record = _progress_record()
    record.update(phase="restore", git_complete=True, config_committed=True)
    monkeypatch.setattr(updater, "_point", lambda: {"at": 100, "monotonic": 10})
    updater._begin_progress(record, entering=True)
    before = deepcopy(record)
    done = _frame(record)["units"]
    monkeypatch.setattr(updater, "_point", lambda: {"at": 130, "monotonic": 40})
    record["consumers"]["lead.service"].update(restore="pending", restore_error="PRIVATE", tried=updater.this_run(record))
    updater._save_progress(before, record, updater._entry_identity(before))
    frame = _frame(record)
    assert frame["units"] == done and frame["since_unit_s"] == frame["stage_inactive_s"] == 15
    assert "Last unit done or given up 15s ago." in updater._progress_text(frame)


@pytest.mark.parametrize("defect", ["stage_after_outcome", "unit_after_outcome", "wrong_advance",
                                   "incomplete_git", "wait", "error"])
def test_progress_rejects_inconsistent_completion(defect):
    record = _progress_record()
    record.update(phase="done", git_complete=True, config_committed=True, health_errors={})
    for row in record["consumers"].values():
        row.update(stop="done", restore="done")
    record["consumers"]["lead.service"]["checkpoint_state"] = "native_session_verified"
    record["job_dispatch"]["state"] = "finished"
    facts = record["runner_progress"]
    facts.pop("wait")
    facts.update(phase="done", best=3, stage_started={"at": 125, "monotonic": 35})
    facts["advanced"] = facts["stage_started"]
    record["job_outcome"] = facts["outcome"] = {"attempt": 2, "at": 135, "result": "finished"}
    assert _frame(record, "inactive")["state"] == "healthy"

    # A reboot changes the origin of the current monotonic clock.
    from claudlobby import git_update as updater
    now = {"at": 9000, "monotonic": 2}
    fresh = {"key": updater._observation_key(record), "state": "inactive", "deadline": 3}
    assert updater.progress_view(record, fresh, now)["state"] == "healthy"
    assert updater.progress_view(record, {**fresh, "state": "running"}, now)["state"] == "unknown"

    if defect == "stage_after_outcome":
        facts["stage_started"] = {"at": 140, "monotonic": 50}
    elif defect == "unit_after_outcome":
        facts["unit"] = {"at": 140, "monotonic": 50}
    elif defect == "wrong_advance":
        facts["advanced"] = {"at": 125, "monotonic": 34.75}
    elif defect == "incomplete_git":
        record["git_complete"] = False
    elif defect == "wait":
        facts["wait"] = {"reason": "drain", "unit": None, "started": facts["entered"], "limit_s": 600}
    else:
        facts["error"] = "restore"
    frame = _frame(record, "inactive")
    assert (frame["state"], frame["automatic"], frame["next"]) == ("unknown", False, "inspect")


def test_progress_after_reboot_uses_the_later_reader_gate_clock(monkeypatch):
    from uuid import uuid4
    from claudlobby import git_update as updater

    record = _progress_record()
    facts = record["runner_progress"]
    facts.pop("wait")
    facts.update(boot=str(uuid4()), advanced=dict(at=110, monotonic=20),
                 stage_started=dict(at=120, monotonic=30), reader_gate="taken")
    record["runtime_waits"] = [{"gate": "drain", "outcome": "taken"}]
    boot = str(uuid4())
    monkeypatch.setattr(updater, "_boot", lambda: boot)
    observed = dict(key=updater._observation_key(record), state="inactive", deadline=3, repeated=True)
    now = dict(at=9000, monotonic=2)
    frame = updater.progress_view(record, observed, now)
    assert frame["state"] == "interrupted" and frame["next"] == "continue"
    assert frame["stage_inactive_s"] is None
    facts["advanced"]["at"] = 130
    assert updater.progress_view(record, observed, now)["state"] == "unknown"


def test_progress_reports_partial_restore_errors_before_the_final_health_map(monkeypatch):
    from claudlobby import git_update as updater
    record = _progress_record()
    record.update(phase="restore", git_complete=True, config_committed=True)
    record["runner_progress"].update(phase="restore")
    record["runner_progress"].pop("wait")
    timer = record["consumers"]["sample.timer"]
    timer.update(restore="files", restore_error="PRIVATE")
    frame = _frame(record, "inactive", repeated=True)
    assert frame["state"] == "interrupted" and frame["omitted"]["restore_errors"] == 1
    assert "1 restore" in updater._progress_text(frame)
    assert "PRIVATE" not in json.dumps(frame) + updater._progress_text(frame)
    assert frame["schedules"]["success_after_restore"] is None

    now = {"at": 9000, "monotonic": 2}
    observed = {"key": updater._observation_key(record), "state": "inactive", "deadline": 3, "repeated": True}
    monkeypatch.setattr(updater, "_boot", lambda: None)
    assert updater.progress_view(record, observed, now)["state"] == "unknown"
    from uuid import uuid4
    record["runner_progress"]["boot"] = str(uuid4())
    boot = str(uuid4())
    monkeypatch.setattr(updater, "_boot", lambda: boot)
    after = updater.progress_view(record, observed, now)
    assert after["state"] == "interrupted" and after["next"] == "continue"
    assert after["request_id"] == frame["request_id"] and after["entry_elapsed_s"] is None
    assert updater.progress_view(record, {**observed, "repeated": False}, now)["next"] == "inspect"

    monkeypatch.setattr(updater, "_point", lambda: {"at": 130, "monotonic": 40})
    updater._begin_progress(record, entering=True)
    record["job_clock"]["entered_at"] = 130
    timer.pop("restore_error")
    timer["restore"] = "done"
    resumed = _frame(record)
    assert resumed["request_id"] == frame["request_id"] and resumed["state"] == "running"
    assert resumed["omitted"]["restore_errors"] == 0 and resumed["schedules"]["restored"] == 1


def test_progress_keeps_active_timer_held_when_service_restore_blocks_it(monkeypatch):
    from claudlobby import git_update as updater, update_operation, update_services
    from tests.test_update_operation import Store

    record = _progress_record()
    record.update(phase="restore", git_complete=True, config_committed=True, candidate_config={"fleets": {}})
    record["runner_progress"].update(phase="restore")
    record["runner_progress"].pop("wait")
    rows = record["consumers"]
    rows.pop("lead.service")
    rows["sample.service"]["intent"]["phase"] = "producers"
    record["scope"] = update_services.consumer_scope([item["intent"] for item in rows.values()])
    monkeypatch.setattr(update_operation, "read_current_config", lambda *_a, **_kw: {"fleets": {}})
    # A missing service declaration blocks the timer before any native resume.
    monkeypatch.setattr(update_services, "current_git_declarations", lambda *_: [])
    result = update_operation.restore_operation(Store(record), None)
    assert set(result["health_errors"]) == {"sample.service", "sample.timer"}
    timer = result["consumers"]["sample.timer"]
    assert "restore" not in timer and "restore_error" in timer
    monkeypatch.setattr(updater, "_point", lambda: {"at": 130, "monotonic": 40})
    updater._save_progress(record, result, updater._entry_identity(record))
    frame = _frame(result, "inactive", repeated=True)
    assert frame["state"] == "health_issues"
    assert frame["schedules"] == {"held": 1, "restored": 0, "success_after_restore": None}
    # Preparing files still precedes the first possible native resume.
    timer["restore"] = "files"
    assert _frame(result)["schedules"] == frame["schedules"]
    # Same error still retained during retry, but a resume may now have happened.
    for marker in ("pending", None):  # An invalid explicit value also proves nothing.
        timer["restore"] = marker
        assert _frame(result)["schedules"] == {"held": 0, "restored": 0, "success_after_restore": None}


def test_progress_undispatched_preparations_have_no_continue_action():
    from claudlobby import git_update as updater
    record = _progress_record()
    record.pop("job_dispatch")
    record.pop("runner_progress")
    now = updater._point()
    for kind, scope in (("start", {"initialization_scope": {"manifests": []}}),
                        ("first_team", {"initialization_scope": {"manifests": ["private"]}}),
                        ("addition", {"addition_scope": {}})):
        prepared = {**record, **scope}
        frame = updater.progress_view(prepared, None, now)
        display = updater._browser_status_v2(prepared, frame)["progress"]
        assert display["kind"] == kind and display["next"] == "return_to_setup"
        assert frame["state"] == "setup" and frame["next"] == "return_to_setup"
    frame = updater.progress_view({**record, "conversion_scope": {"review": True}}, None, now)
    assert frame["state"] == "awaiting_review" and frame["next"] == "review"


def test_progress_read_checks_native_binding_deadline_and_record_again(update, monkeypatch):
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        record = prepare(store, target, consumers=_progress_record()["consumers"])
        record.update(phase="quiesce", job_dispatch={"state": "entered", "attempt": 1})
        updater._begin_progress(record, entering=True)
        record["job_clock"] = {"entered_at": record["runner_progress"]["entered"]["at"]}
        store.save(record)
        jobs, job = _bound_native_job(store, "running")
        membership = SimpleNamespace(returncode=1)
        adapter = SimpleNamespace(call=lambda *_: membership)

        def support(_store, *, deadline):
            assert 0 < deadline - time.monotonic() <= 5
            _store.load()
            return jobs, installation, adapter
        monkeypatch.setattr(updater, "_retained_job", support)
        monkeypatch.setattr(updater, "_authorize_retained_operator", lambda snapshot, *_a, **_kw: snapshot.load())
        def read():
            return updater._read_progress(installation, REQUEST)
        with monkeypatch.context() as patch:
            reads, verifications = [], []
            load, validate = updater.read_update, updater._frozen_consumers
            patch.setattr(updater, "read_update", lambda *a: reads.append(1) or load(*a))
            patch.setattr(updater, "_frozen_consumers", lambda *a: verifications.append(1) or validate(*a))
            assert read()["state"] == "running"
            assert len(reads) == 2 and len(verifications) == 1
        # Previous entry died without an outcome and a replacement has started
        # on the exact same target. The record is stable until its entry save.
        for code in (0, 3):
            membership.returncode = code
            frame = read()
            assert (frame["state"], frame["worker"], frame["automatic"]) == ("unknown", "unknown", False)
        membership.returncode = 1
        with monkeypatch.context() as patch:
            for birth in (None, "different process using the same pid"):
                patch.setattr(updater, "_runner_birth", lambda *_, birth=birth: birth)
                assert read()["state"] == "unknown"
        jobs.observe_update_job = lambda *_a, **_kw: {"target": "elsewhere", "state": "running"}
        assert read()["state"] == "unknown"
        jobs.observe_update_job = lambda *_a, **_kw: {"target": job.target, "state": "unloaded"}
        assert read()["state"] == "unknown"
        states = iter(["inactive", "running", "inactive", "inactive"])
        jobs.observe_update_job = lambda *_a, **_kw: {"target": job.target, "state": next(states)}
        assert read()["state"] == "unknown"
        assert read()["state"] == "interrupted"
        # An updater writes after each unit. A look that takes as long counts all the same, with what stands there by
        # then, and only for the same update, attempt and process.
        path = installation.data_root / "state/update.json"
        saved = path.read_bytes()
        def write(change):
            current = json.loads(path.read_bytes())
            change(current)
            path.write_text(json.dumps(current))
        def meanwhile(change, state="running"):
            def observe(*_a, **_kw):
                write(change)
                return {"target": job.target, "state": state}
            jobs.observe_update_job = observe
        def one_less(current):
            next(row for row in current["consumers"].values() if row.get("stop") == "done").pop("stop")
        def look(change, state="running"):
            path.write_bytes(saved)
            meanwhile(change, state)
            return read()
        frame = look(one_less)
        assert (frame["state"], frame["worker"], frame["units"]["done"]) == ("running", "running", 1)
        with monkeypatch.context() as patch:
            # It writes once more, after the look at its process.
            view, writes = updater.progress_view, [one_less]
            def viewed(record, *args, **kwargs):
                if writes:
                    write(writes.pop())
                return view(record, *args, **kwargs)
            patch.setattr(updater, "progress_view", viewed)
            frame = look(lambda _current: None)
            assert (frame["state"], frame["units"]["done"], writes) == ("running", 1, [])
            # Its job had ended by the look: then no later write counts.
            writes.append(one_less)
            assert (look(lambda _current: None, "inactive")["state"], writes) == ("unknown", [])
        def another_attempt(current):
            current["job_dispatch"]["attempt"] += 1
            current["runner_progress"]["attempt"] += 1
        for change in (another_attempt, lambda current: current["runner_progress"].update(pid=os.getpid() + 1),
                       lambda current: current["runner_progress"].update(birth="another process")):
            frame = look(change)
            assert (frame["state"], frame["worker"], frame["next"]) == ("unknown", "unknown", "inspect")
            path.write_bytes(saved)
            with pytest.raises(UpdateError, match="update changed or observation expired"):
                updater._observe_progress(store, store.load())
        with pytest.raises(updater.NotContinuable):
            look(lambda current: current.update(request_id="00000000-0000-4000-8000-000000000099"))
        with monkeypatch.context() as patch:
            # A watch lives through a record that is written during every single look.
            waits, shown = [], []
            def there_and_back(current):
                row = current["consumers"]["sample.timer"]
                row.pop("stop") if row.get("stop") else row.update(stop="done")
            def rests(seconds):
                waits.append(seconds)
                if len(waits) == 6:
                    raise KeyboardInterrupt
            path.write_bytes(saved)
            meanwhile(there_and_back)
            patch.setattr(updater, "time", SimpleNamespace(**{**vars(time), "sleep": rests}))
            patch.setattr(updater, "print", lambda line, **_kw: shown.append(line), raising=False)
            args = SimpleNamespace(expected_request=REQUEST, watch=True, json=True)
            assert updater._follow_progress(installation, args) == 130
            assert waits == [2] * 6 and [json.loads(line)["state"] for line in shown] == ["running"] * 6
        # One that ended has written its last word: a record that still changes proves nothing.
        assert look(one_less, "inactive")["state"] == "unknown"
        path.write_bytes(saved)
        def reenter(*_a, **_kw):
            current = store.load()
            updater._begin_progress(current, entering=True)
            current["job_clock"]["entered_at"] = current["runner_progress"]["entered"]["at"]
            store.save(current)
            return {"target": job.target, "state": "running"}
        jobs.observe_update_job = reenter
        assert read()["worker"] == "unknown"
        changed = updater._read_progress(installation, REQUEST, browser=True)["progress"]
        assert changed["entry_seq"] == store.load()["runner_progress"]["entry_seq"]
        assert changed["worker"] == "unknown" and changed["next"] == "inspect"
        monkeypatch.setattr(updater, "_retained_job", lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError()))
        assert read()["state"] == "unknown"


@pytest.mark.parametrize("worker", ["running", "inactive"])
def test_a_look_speaks_only_for_the_run_that_it_was_made_of(tmp_path, monkeypatch, worker):
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    def a_unit_less(record):
        record["consumers"]["sample.timer"].pop("stop")
    def another_phase(record):
        record["phase"] = record["runner_progress"]["phase"] = "restore"
        record["runner_progress"].pop("wait")
    def another_entry(record):
        record["runner_progress"]["entry_seq"] += 1
    def ended(record):
        record["job_dispatch"]["state"] = "finished"
        record["runner_progress"].pop("wait")
        record["job_outcome"] = record["runner_progress"]["outcome"] = {
            "attempt": record["job_dispatch"]["attempt"], "at": 144, "result": "finished"}
    record = _progress_record()
    monkeypatch.setattr(updater, "_point", lambda: dict(at=145, monotonic=55))
    monkeypatch.setattr(updater, "_observe_progress", lambda *_: dict(
        key=updater._observation_key(record), state=worker, repeated=True, deadline=57))
    for change in (a_unit_less, another_phase, another_entry, ended):
        # The record was written after the look.
        later = deepcopy(record)
        change(later)
        reads, stamps = iter([record, later]), iter([None, "written since"])
        monkeypatch.setattr(updater.UpdateStore, "load", lambda _, reads=reads: next(reads))
        monkeypatch.setattr(updater, "update_record_stamp", lambda _, stamps=stamps: next(stamps))
        frame = updater._read_progress(SimpleNamespace(data_root=tmp_path), REQUEST)
        told = change is a_unit_less and worker == "running"
        assert (frame["state"], frame["worker"]) == (("waiting", "running") if told else ("unknown", "unknown")), change


def test_progress_cli_is_independent_bounded_and_keeps_private_evidence_local(update, monkeypatch, capsys):
    from claudlobby import git_update as updater
    installation, _, target, _ = update
    door = _installed_door(installation)
    with UpdateStore(installation) as store:
        record = prepare(store, target, consumers=_progress_record()["consumers"])
        record.update(phase="quiesce", job_dispatch={"state": "entered", "attempt": 1})
        updater._begin_progress(record, entering=True)
        record["runner_progress"]["prior_error"] = {"stage": "PRIVATE"}
        record["restarted_notified"] = True
        record["job_clock"] = {"entered_at": record["runner_progress"]["entered"]["at"]}
        store.save(record)
    path = installation.data_root / "state/update.json"
    original = path.read_bytes()
    assert b"PRIVATE" in original
    code, seen = _main_continue(installation, monkeypatch, "continue")
    assert code == 0 and seen
    for response in (json.loads(capsys.readouterr().out), updater.status_view(record),
                     updater.status_view(record, action="recovery")):
        assert response["update"]["restarted_notified"] is True
        assert "runner_progress" not in response["update"] and "PRIVATE" not in json.dumps(response)
    browser = updater.browser_status(record)
    assert "PRIVATE" not in browser and "restarted_notified" not in browser
    installation.source.rename(installation.source.with_name("unavailable"))
    result = door("status", "--progress", "--expected-request", REQUEST)
    assert result.returncode == 6 and json.loads(result.stdout)["state"] == "unknown"
    assert "PRIVATE" not in result.stdout and len(result.stdout.encode()) <= 32768
    assert "PRIVATE" in door("status", "--full").stdout
    for marker in ("FLEET_ROOT", "CLAUDLOBBY_TIMER_CONTEXT"):
        refused = subprocess.run([str(installation.cli), "host", "update", "status", "--watch"],
                                 env=constructed_env(**{marker: "1"}), cwd=installation.data_root,
                                 capture_output=True, text=True, timeout=15)
        assert refused.returncode == 6 and not refused.stdout and "operator" in refused.stderr
    other = door("status", "--watch", "--expected-request", "00000000-0000-4000-8000-000000000099")
    assert other.returncode == 7 and json.loads(other.stdout)["state"] == "request_changed"
    for argv in (("apply", "--watch"), ("recovery", "--progress"), ("status", "--watch", "--full"),
                 ("status", "--watch", "--progress"), ("status", "--progress", "--browser-status")):
        assert door(*argv).returncode == 2
    assert path.read_bytes() == original


@pytest.fixture
def progress_clock(monkeypatch):
    """Replace only the updater's clock. Subprocess polling and pytest use real time."""
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    clock = SimpleNamespace(**vars(time))
    monkeypatch.setattr(updater, "time", clock)
    return clock


@pytest.mark.parametrize("mode", ["cancel", "lost", "pipe", "broken", "unavailable"])
def test_progress_watch_binds_one_request_and_only_stops_observation(tmp_path, monkeypatch, capsys, progress_clock, mode):
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    args = SimpleNamespace(expected_request=None, watch=True, json=mode not in ("pipe", "broken"))
    ticks, waits = [], []
    record = _progress_record()
    def read(_, expected, bind):
        ticks.append(expected)
        if mode == "unavailable":
            raise TimeoutError("PRIVATE")
        if expected is None:
            bind(REQUEST)
        if len(ticks) == 4:
            raise NotContinuable("replacement") if mode == "lost" else KeyboardInterrupt()
        frame = _frame(record, second=150 + len(ticks))
        if mode == "broken":
            raise BrokenPipeError()
        return frame
    from claudlobby.git_update import NotContinuable
    monkeypatch.setattr(updater, "_read_progress", read)
    progress_clock.sleep = waits.append
    progress_clock.monotonic = lambda: len(ticks) * 15
    monkeypatch.setattr(updater.sys.stdout, "isatty", lambda: False)
    if mode == "broken":
        monkeypatch.setattr(updater, "print", lambda *a, **kw: (_ for _ in ()).throw(BrokenPipeError()), raising=False)
    result = updater._follow_progress(SimpleNamespace(data_root=tmp_path), args)
    out = capsys.readouterr().out
    assert "PRIVATE" not in out and "\x1b" not in out
    if mode == "unavailable":
        assert result == 6 and waits == [4, 8] and len(out.splitlines()) == 3
    elif mode == "broken":
        assert result == 6 and not out
    else:
        assert ticks == [None, REQUEST, REQUEST, REQUEST] and waits == [2, 2, 2]
        assert result == (7 if mode == "lost" else 130)
        if mode == "pipe":
            assert len(out.splitlines()) == 2 and "studio/lead" in out
        else:
            assert len(out.splitlines()) == (4 if mode == "lost" else 3)
            assert all(json.loads(line)["progress_version"] == 1 for line in out.splitlines())


@pytest.mark.parametrize("another_error", [False, True])
def test_progress_watch_binds_before_first_timeout_and_never_observes_replacement(
        tmp_path, monkeypatch, capsys, progress_clock, another_error):
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    first = _progress_record()
    other = "00000000-0000-4000-8000-000000000099"
    replacement = {**first, "request_id": other}
    reads = iter([first, *([OSError()] if another_error else []), replacement])
    observed = []

    def load(_):
        result = next(reads)
        if isinstance(result, OSError):
            raise result
        return result

    def expire(_, record):
        observed.append(record["request_id"])
        raise updater._ObservationExpired()

    monkeypatch.setattr(updater.UpdateStore, "load", load)
    monkeypatch.setattr(updater, "_observe_progress", expire)
    progress_clock.sleep = lambda *_: None
    args = SimpleNamespace(expected_request=None, watch=True, json=True)
    assert updater._follow_progress(SimpleNamespace(data_root=tmp_path), args) == 7
    out = capsys.readouterr().out
    frames = [json.loads(line) for line in out.splitlines()]
    assert all(frame["request_id"] == REQUEST for frame in frames)
    assert [f["state"] for f in frames] == ["unknown"] * (1 + another_error) + ["request_changed"]
    assert observed == [REQUEST] and other not in out and not (tmp_path / "state").exists()


@pytest.mark.parametrize("gate", ["drain", "cutover"])
def test_progress_reader_wait_starts_on_contention_before_notices(monkeypatch, progress_clock, gate):
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    record = _progress_record()
    record["runner_progress"].pop("wait")
    steps = iter((False, True))
    def lock(*args):
        if not next(steps):
            raise BlockingIOError()
    def poll(*args):
        frame = _frame(record)
        assert frame["state"] == "waiting" and frame["wait"]["reason"] == gate
        assert "runtime_wait" not in record
    monkeypatch.setattr(updater, "fcntl", SimpleNamespace(flock=lock, LOCK_EX=1, LOCK_NB=2))
    monkeypatch.setattr(updater, "_lock_holders", lambda _: [])
    monkeypatch.setattr(updater, "_point", lambda: {"at": 115, "monotonic": 25})
    progress_clock.sleep = poll
    store = SimpleNamespace(load=lambda: deepcopy(record), save=lambda value: record.update(value))
    updater._wait_for_readers(store, 3, None, gate)
    assert "wait" not in record["runner_progress"]
    assert record["runtime_waits"][-1]["told"] is False
    assert _frame(record)["state"] == "running"
    updater.record_progress_wait(record, "native_idle", unit="lead.service", limit=900)
    frame = _frame(record)
    assert frame["state"] == "waiting" and frame["automatic"]
    assert frame["stage_inactive_s"] == 30 and frame["last_progress_at"] is None


def test_progress_reader_refusal_resets_inactivity_without_claiming_forward_progress(monkeypatch):
    from types import SimpleNamespace
    from claudlobby import git_update as updater

    monkeypatch.setattr(updater, "_runner_birth", lambda pid, timeout: "a" * 64)
    record = _progress_record()
    facts = record["runner_progress"]
    facts["advanced"] = facts["unit"] = {"at": 110, "monotonic": 20}
    monkeypatch.setattr(updater, "_point", lambda: {"at": 130, "monotonic": 40})

    def save(value):
        updater._save_progress(record, value, updater._entry_identity(record))
        record.update(value)

    store = SimpleNamespace(load=lambda: deepcopy(record), save=save)
    updater._record_wait(store, {"gate": "drain", "outcome": "refused"})
    ending = _frame(record)
    assert ending["state"] == "resolving" and not ending["automatic"]
    monkeypatch.setattr(updater, "_epoch", lambda: 135)
    updater._record_outcome(store, returned=False, entered=True, proven=True, failure=UpdateError("refused"))
    frame = _frame(record, "inactive")
    assert frame["state"] == "interrupted" and frame["stage_inactive_s"] == 15
    assert frame["last_progress_at"] == updater._utc(110) and frame["since_unit_s"] is None

    # Historical gate refusals do not belong to a new runner entry.
    record["job_dispatch"].update(state="entered", attempt=3)
    record["job_clock"] = {"pending_at": 135, "entered_at": 140}
    monkeypatch.setattr(updater, "_point", lambda: {"at": 140, "monotonic": 50})
    updater._begin_progress(record, entering=True)
    assert _frame(record)["state"] == "running"


def test_optional_job_timeout_preserves_update_and_rechecks_request(monkeypatch, capsys):
    import signal
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    record = _progress_record()
    record = _completed_coverage(record, record["consumers"])
    monkeypatch.setattr(updater, "UpdateStore", lambda _: SimpleNamespace(load=lambda: record))
    monkeypatch.setattr(updater, "_point", lambda: dict(at=145, monotonic=55))
    monkeypatch.setattr(updater, "_observe_progress", lambda *_: dict(
        key=updater._observation_key(record), state="inactive", deadline=55.1))
    reads = []

    def stalled(*_):
        reads.append("jobs")
        # Check the reserved budget, then expire this read before the outer deadline.
        assert 0 < signal.getitimer(signal.ITIMER_REAL)[0] <= updater._PROGRESS_DEADLINE - 0.25
        raise updater._ObservationExpired()

    monkeypatch.setattr(updater, "_job_summary", stalled)
    stamps = iter([None, None])
    monkeypatch.setattr(updater, "update_record_stamp", lambda _: next(stamps))
    args = SimpleNamespace(expected_request=REQUEST, watch=False, json=True)
    assert updater._follow_progress(None, args) == 0
    frame = json.loads(capsys.readouterr().out)
    assert frame["state"] == "healthy" and "jobs" not in frame["schedules"]
    assert reads == ["jobs"] and list(stamps) == []


def test_progress_read_deadline_returns_unknown_if_the_entry_read_stalls(monkeypatch, capsys):
    import signal
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    previous = signal.getsignal(signal.SIGALRM)
    monkeypatch.setattr(updater, "_PROGRESS_DEADLINE", 0.05)
    monkeypatch.setattr(updater, "_read_progress", lambda *_: time.sleep(5))
    args = SimpleNamespace(expected_request=REQUEST, watch=False, json=True)
    assert updater._follow_progress(None, args) == 6
    frame = json.loads(capsys.readouterr().out)
    assert frame["state"] == frame["worker"] == "unknown" and frame["next"] == "inspect"
    assert signal.getsignal(signal.SIGALRM) == previous and not signal.getitimer(signal.ITIMER_REAL)[0]


def test_progress_tty_removes_the_entire_previous_frame(monkeypatch, capsys, progress_clock):
    from types import SimpleNamespace
    from claudlobby import git_update as updater
    frames = iter([_frame(_progress_record()), _frame(_progress_record(), "failed", repeated=True)])
    monkeypatch.setattr(updater, "_read_progress", lambda *_: next(frames))
    progress_clock.sleep = lambda *_: None
    monkeypatch.setattr(updater.sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setenv("LINES", "25")
    args = SimpleNamespace(expected_request=REQUEST, watch=True, json=False)
    assert updater._follow_progress(None, args) == 6
    output = capsys.readouterr().out
    first = output.split("\x1b")[0]
    assert "studio/lead" in first
    assert f"\x1b[{len(first.splitlines())}A\r\x1b[J" in output


def test_progress_large_records_keep_a_small_public_frame():
    from claudlobby.update_services import consumer_scope
    record = _progress_record()
    rows = record["consumers"]
    for index in range(1000):
        name = f"unit-{index:04d}.service"
        rows[name] = deepcopy(rows["sample.service"])
        rows[name]["intent"].update(target=name, properties="PRIVATE" * 300)
    record["scope"] = consumer_scope([item["intent"] for item in rows.values()])
    frame = _frame(record)
    line = json.dumps(frame) + "\n"
    assert frame["omitted"]["consumers"] == 1003 and frame["units"]["total"] == 1003
    assert len(line.encode()) <= 32 * 1024 and "PRIVATE" not in line
    rows["sample.service"]["intent"]["target"] = "changed"
    assert _frame(record)["state"] == "unknown"


@pytest.mark.parametrize("selector", [{}, {"target": "team"}, {"target": "bot:sample-lead"}])
def test_stable_mission_status_reads_one_request_during_cutover_and_after_rollover(update, selector):
    installation, revision, other, _ = update
    from uuid import uuid4

    request_id = str(uuid4())
    mission = {**selector, "fleet": "example", "authority": "operator", "mission": "Example mission",
               **dict.fromkeys(("snapshot", "source", "proposed", "instructions", "review"), SHA)}
    interpreter = Path(sys.executable).resolve()
    install_launcher(installation, interpreter=interpreter)
    install_updater(installation, interpreter=interpreter)

    def status(fleet, request):
        return subprocess.run(
            [str(installation.cli), "--fleet", fleet, "config", "mission", "status",
             "--request-id", request, "--json"],
            env=constructed_env(), cwd=installation.data_root, capture_output=True, text=True, timeout=10)

    with UpdateStore(installation) as store:
        store.prepare_target(revision, request_id=request_id, mission_edit=mission)
        store.finalize_prepare(config_fingerprint=SHA, scope={})
        quiet(store)
        result = status("example", request_id)
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload["command"] == "config.mission.status"
        assert payload["request_id"] == request_id
        assert payload["data"] == {
            **selector, "request_id": request_id, "fleet": "example", "phase": "git",
            "config_committed": False, "dispatch": None, "failed_stage": None, "health_errors": 0}
        for fleet, request in [("other-fleet", request_id), ("example", str(uuid4())), ("example", "invalid")]:
            result = status(fleet, request)
            assert result.returncode == 4
            payload = json.loads(result.stdout)
            assert payload["data"] == {} and payload["error"]["code"] == "conflict"
        done = store.load()
        done.update(phase="done", config_committed=True, maintenance=False)
        store.save(done)
        store.prepare(other, config_fingerprint=SHA, scope={}, request_id=str(uuid4()))
    shutil.rmtree(installation.source)
    result = status("example", request_id)
    assert result.returncode == 0, result.stderr
    archived = json.loads(result.stdout)["data"]
    assert archived["phase"] == "done" and archived["config_committed"] is True
    assert archived.get("target") == selector.get("target")
    assert "review" not in archived and "mission" not in archived


@pytest.mark.parametrize("drift_after_render", [False, True])
def test_refused_mission_preserves_its_receipt_and_releases_the_update_lane(update, monkeypatch, drift_after_render):
    from contextlib import nullcontext
    from uuid import uuid4

    from claudlobby import git_update as updater, update_entry, update_operation
    from claudlobby.config_plan import ConfigPlanBuilder, read_rendered

    installation, revision, other, _ = update
    interpreter = _stage_python(installation)
    request_id = str(uuid4())
    mission = {"fleet": "example", "authority": "operator", "mission": "Example mission",
               **dict.fromkeys(("snapshot", "source", "proposed", "instructions", "review"), SHA)}
    root = installation.data_root
    manager_voice = root / "local/manager.md"
    manager_voice.parent.mkdir()
    manager_voice.write_text("unpublished manager change\n")
    manifest = root / "fleet.yaml"
    manifest.write_text("original declaration\n")
    stages = []

    def candidate(store, *, interpreter):
        record = store.load()
        builder = ConfigPlanBuilder(root, effects={})
        builder.input(manager_voice)
        record["candidate_render"] = builder.freeze(record["target"]).fingerprint
        store.save(record)

    def run_stage(store, stage, command, **kwargs):
        stages.append(stage)
        if stage == "authorize":
            return subprocess.CompletedProcess(command, 0, json.dumps({"directory": str(root), "revision": revision}), "")
        current = store.load()
        if stage == "prepare":
            if current.get("mission_edit"):
                if not drift_after_render:
                    return subprocess.CompletedProcess(
                        command, updater._MISSION_CONFLICT_EXIT, "", "other generated settings changed")
                rendered = read_rendered(root, current["candidate_render"])
                manager_voice.write_text("saved after the render\n")
                try:
                    update_operation.prepare_operation(
                        store, rendered, None, root, interpreter, current["request_id"])
                except updater.MissionConflict as exc:
                    return subprocess.CompletedProcess(command, updater._MISSION_CONFLICT_EXIT, "", str(exc))
                pytest.fail("the stale render reached native preparation")
            final = store.finalize_prepare(config_fingerprint=current["candidate_render"], scope={})
            final["phase"] = "quiesce"
            store.save(final)
        else:
            assert stage == "retire-render"
            if current["phase"] == "prepare":
                update_entry._retire_unconsented_render(store)
            else:
                update_entry._retire_completed_render(store)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(updater, "_run_stage", run_stage)
    monkeypatch.setattr(updater, "prepare_candidate_render", candidate)
    with UpdateStore(installation) as store:
        with pytest.raises(updater.MissionConflict, match="Review the local edits"):
            updater._prepare_update_locked(store, target=revision, reserve_mission=lambda: nullcontext({
                "request_id": request_id, "mission_edit": mission}))
        assert stages == ["authorize", "prepare", "retire-render"]
        refused = store.load()
        assert refused["phase"] == "done" and refused["mission_refused"] is True
        assert refused["finalized"] is False and refused["maintenance"] is False
        assert "job_dispatch" not in refused and "consumers" not in refused
        assert refused["health_errors"] == {} and not updater.healthy_done(refused)
        # Through the real stage handling: its reason stays, and nothing settled was there before it.
        assert refused["stage_error"]["stage"] == "prepare" and refused["settled_before"] is False
        assert not updater.settled_update(refused)
        assert updater.settled_update({**refused, "settled_before": True})
        visible = json.loads(updater.browser_status(refused))["update"]
        assert visible["stage_error"] == {"stage": "prepare"} and visible["health_errors"] == {}
        assert not (store.work / "render").exists()
        ret = updater._prepare_update_locked(store, expected_request_id=request_id)
        assert ret == refused and updater.mission_receipt(installation, "example", request_id)["phase"] == "refused"

        new = updater._prepare_update_locked(store, target=other)
        assert new["phase"] == "quiesce" and new["request_id"] != request_id
        assert new["target"] == other and "mission_edit" not in new
        assert stages[-3:] == ["authorize", "retire-render", "prepare"]
    archived = updater.mission_receipt(installation, "example", request_id)
    assert archived["phase"] == "refused" and archived["config_committed"] is False
    assert archived["failed_stage"] == "prepare"
    expected_voice = "saved after the render\n" if drift_after_render else "unpublished manager change\n"
    assert manager_voice.read_text() == expected_voice
    assert manifest.read_text() == "original declaration\n"


_PROJECTS_EDIT = {"kind": "projects", "fleet": "example", "authority": "workspace-card:" + "0" * 64,
                  "change": {"op": "add", "name": "second-project",
                             "origin": {"local": "/home/example/claudfather-projects/second-project.git"}},
                  **dict.fromkeys(("snapshot", "source", "proposed", "review"), SHA)}
_MISSION_EDIT = {"fleet": "example", "authority": "operator", "mission": "Example mission",
                 **dict.fromkeys(("snapshot", "source", "proposed", "instructions", "review"), SHA)}


@pytest.mark.parametrize("edit", [
    {**_PROJECTS_EDIT, "mission": "Example mission"},
    {**_PROJECTS_EDIT, "instructions": SHA},
    {**_PROJECTS_EDIT, "target": "team"},
    {key: value for key, value in _PROJECTS_EDIT.items() if key != "change"},
    {**_PROJECTS_EDIT, "kind": "project"},
    {**_PROJECTS_EDIT, "source": "not a digest"},
    {**_PROJECTS_EDIT, "authority": ""},
    {**_PROJECTS_EDIT, "change": {**_PROJECTS_EDIT["change"], "op": "rename"}},
    {**_PROJECTS_EDIT, "change": {**_PROJECTS_EDIT["change"], "name": "Second Project"}},
    {**_PROJECTS_EDIT, "change": {**_PROJECTS_EDIT["change"], "merge": "ask"}},
    {**_PROJECTS_EDIT, "change": {**_PROJECTS_EDIT["change"], "origin": {"local": "relative.git"}}},
    {**_PROJECTS_EDIT, "change": {**_PROJECTS_EDIT["change"], "origin": {"github": "not a repository"}}},
    # A GitHub project is shown, never changed: no preview produces either.
    {**_PROJECTS_EDIT, "change": {**_PROJECTS_EDIT["change"], "origin": {"github": "example-org/site"}}},
    {**_PROJECTS_EDIT, "change": {"op": "remove", "name": "site", "origin": {"github": "example-org/site"}}},
    {**_PROJECTS_EDIT, "change": {**_PROJECTS_EDIT["change"],
                                  "origin": {"local": "/home/example/a.git", "github": "example-org/a"}}},
    {**_MISSION_EDIT, "kind": "projects"},
    {**_MISSION_EDIT, "kind": "mission"},
    {**_MISSION_EDIT, "change": _PROJECTS_EDIT["change"]},
])
def test_a_forged_reviewed_edit_is_never_recorded(update, edit):
    from uuid import uuid4

    installation, revision, _, _ = update
    with UpdateStore(installation) as store:
        with pytest.raises(UpdateError):
            store.prepare_target(revision, request_id=str(uuid4()), mission_edit=edit)
        assert store.load() is None


@pytest.mark.parametrize("edit", [_MISSION_EDIT, _PROJECTS_EDIT,
                                  {**_PROJECTS_EDIT, "change": {**_PROJECTS_EDIT["change"], "op": "remove"}}])
def test_both_reviewed_edit_shapes_keep_their_receipts(update, edit):
    from uuid import uuid4
    from claudlobby import git_update as updater

    installation, revision, other, _ = update
    interpreter = Path(sys.executable).resolve()
    install_launcher(installation, interpreter=interpreter)
    install_updater(installation, interpreter=interpreter)
    request_id = str(uuid4())
    projects = edit.get("kind") == "projects"
    with UpdateStore(installation) as store:
        store.prepare_target(revision, request_id=request_id, mission_edit=edit)
        assert store.load()["mission_edit"] == edit
        store.finalize_prepare(config_fingerprint=SHA, scope={})
        done = store.load()
        done.update(phase="done", config_committed=True)
        store.save(done)
        store.prepare(other, config_fingerprint=SHA, scope={}, request_id=str(uuid4()))
    archived = updater.mission_receipt(installation, "example", request_id)
    public = updater.public_mission_outcome(archived)
    assert archived["phase"] == "done" and public["config_committed"] is True
    if projects:
        assert public["kind"] == "projects" and public["change"] == edit["change"]
        assert "mission_digest" not in archived and "target" not in public
    else:
        # The archived mission receipt keeps its original keys, in their original order.
        assert list(archived) == ["request_id", "fleet", "review", "phase", "mission_digest", "config_committed",
                                  "dispatch", "failed_stage", "health_errors"]
    # The mission status command shows mission operations only.
    result = subprocess.run(
        [str(installation.cli), "--fleet", "example", "config", "mission", "status", "--request-id", request_id,
         "--json"], env=constructed_env(), cwd=installation.data_root, capture_output=True, text=True, timeout=10)
    assert result.returncode == (4 if projects else 0), result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is not projects


def test_a_reviewed_edit_never_reserves_over_a_pending_update(update):
    from uuid import uuid4
    from claudlobby import git_update as updater

    installation, revision, _, _ = update
    with UpdateStore(installation) as store:
        store.prepare_target(revision, request_id=str(uuid4()))
        pending = store.load()
        with pytest.raises(UpdateError, match="requires a new operation"):
            updater._prepare_update_locked(store, target=revision, reserve_mission=lambda: pytest.fail(
                "a pending update reached a reviewed edit's reservation"))
        assert store.load() == pending


def test_the_written_out_project_patterns_are_configs():
    from claudlobby import config, git_update

    assert git_update._PROJECT_NAME.pattern == config.PROJECT_NAME_RE.pattern
    assert git_update._PROJECT_PATH.pattern == config._PROJECT_PATH_RE.pattern


def test_settings_are_local_only_and_take_no_revision_or_implicit_consent(tmp_path, monkeypatch, capsys):
    from claudlobby.standalone.installation import Installation, _local_update_args, _update_route

    installation = Installation(tmp_path / "install", tmp_path / "data")
    prefix = ["--root", str(installation.data_root)]
    route = ["config", "apply"]
    assert _update_route([*prefix, *route]) == "settings"
    assert _update_route([*prefix, "config", "mission", "status"]) == "mission"
    assert _update_route([*prefix, "config", "diff"]) is None
    assert _local_update_args([*prefix, "--host", "elsewhere", *route]) is None
    for args in (["--fleet", "team", *route], ["--seed", *route], [*route, "--yes"], [*route, "a" * 40],
                 [*route, "--approve", "a" * 64], ["host", "update", "continue", "--approve", "f" * 64]):
        with pytest.raises(SystemExit) as error:
            git_update._settings_cli(installation, [*prefix, *args], deciding="continue" in args)
        assert error.value.code == 2
    monkeypatch.setenv("BOT_ID", "engineer")
    assert git_update._settings_cli(installation, [*prefix, *route, "--json"], deciding=False) == 6
    assert not installation.data_root.exists()


def test_plan_parser_accepts_only_a_single_local_forecast(tmp_path, monkeypatch, capsys):
    from claudlobby import git_update as updater
    from claudlobby.standalone.installation import Installation, InstallationError, _bound_arguments, _local_update_args

    installation = Installation(tmp_path / "install", tmp_path / "data")
    prefix = ["--root", str(installation.data_root)]
    route = ["host", "update", "plan"]
    target = "a" * 40
    calls = []

    def inspect(current, revision, inputs):
        calls.append((revision, inputs))
        return {"plan_version": 1, "read_only": True, "blockers": ["effective_settings_unknown"]}

    monkeypatch.setattr(updater, "_inspect_update", inspect)
    for invalid in ([], ["abc"], [target, "--seed"], [target, "--fleet", "alpha"], [target, "--prepare-only"],
                    [target, "--convert-sealed"], [target, "--expected-request", "123"], [target, "--full"],
                    [target, "--inputs", "authored", "--inputs=published"], [target, "--inputs", "other"],
                    ["--inputs", "published", target], [target, "--json", "--json"], [target, "--inp=authored"]):
        with pytest.raises(SystemExit) as failure:
            updater._plan_cli(installation, [*prefix, *route, *invalid])
        assert failure.value.code == 2
    for option in (["--fleet", "alpha"], ["--json"], ["--seed"], prefix):
        with pytest.raises(SystemExit):
            updater._plan_cli(installation, [*prefix, *option, *route, target])
    assert _local_update_args([*prefix, "--host", "elsewhere", *route, target]) is None
    assert _local_update_args([*prefix, *route, target, "--host=local"]) is None
    for options in ([*prefix, *prefix, *route, target], [*route, *prefix, target]):
        with pytest.raises(InstallationError):
            _bound_arguments(installation, options)
    assert not calls
    for options in ([], ["--inputs=published"], ["--inputs", "authored", "--json"]):
        assert updater._plan_cli(installation, [*prefix, *route, target, *options]) == 6
    assert calls == [(target, None), (target, "published"), (target, "authored")]
    assert "effective settings unknown" in capsys.readouterr().out


def test_prepared_source_reads_receipt_without_git(update, tmp_path, monkeypatch):
    from claudlobby.git_update import prepared_source

    installation, _, _, receipt = _prepared_update_remote(update, tmp_path)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("receipt reader ran a command"))
    assert prepared_source(installation) == receipt
    assert read_update(installation) is None


@pytest.mark.parametrize("defect", ["duplicate_key", "wrong_lock", "not_ancestor"])
def test_plan_and_apply_refuse_bad_preparation_before_fetch(update, tmp_path, monkeypatch, defect):
    from claudlobby import git_update, update_plan

    installation, before, target, receipt = _prepared_update_remote(update, tmp_path)
    if defect == "wrong_lock":
        receipt["lock_sha256"] = SHA
    elif defect == "not_ancestor":
        receipt["revision"] = update[2]  # A local descendant with the same lock.
    content = json.dumps(receipt)
    if defect == "duplicate_key":
        content = content[:-1] + ', "complete": true}'
    (installation.directory / "preparation.json").write_text(content)
    actual = subprocess.Popen

    def no_fetch(command, **kwargs):
        assert "fetch" not in command
        return actual(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", no_fetch)
    plan = update_plan.inspect_target(installation, before, update[2], time.monotonic() + 30)
    assert plan == ("unknown", "unknown", ["preparation_unverified"])
    assert read_update(installation) is None
    calls = _stop_after_public_target(monkeypatch)
    with pytest.raises(UpdateError, match="preparation receipt|prepared source history"):
        git_update.apply_or_continue(installation, target=target, from_prepared_remote=True)
    assert calls == ["authorize"] and read_update(installation) is None
    assert not (installation.source / ".git/FETCH_HEAD").exists()


def test_plan_target_reads_only_local_git_and_refuses_invalid_history(update, tmp_path, monkeypatch):
    from claudlobby import git_update, update_plan

    installation, before, missing, receipt = _prepared_update_remote(update, tmp_path)
    target = update[2]
    deadline = time.monotonic() + 30
    actual_run, calls = subprocess.run, []

    def observed(command, **opts):
        if "-C" in command:
            calls.append(command[command.index("-C") + 2])
            assert opts["env"]["GIT_NO_LAZY_FETCH"] == "1"
            assert opts["env"]["GIT_CONFIG_GLOBAL"] == os.devnull
            assert opts["env"]["GIT_CONFIG_NOSYSTEM"] == "1"
            assert "--no-optional-locks" in command and "core.hooksPath=/dev/null" in command
            assert 0 < opts["timeout"] <= 30
        return actual_run(command, **opts)

    policy = git_update._installation_policy()
    admit = policy.managed_browser_runtime
    admissions = []

    def count_admission(current):
        admissions.append(current)
        return admit(current)

    monkeypatch.setattr(policy, "managed_browser_runtime", count_admission)
    monkeypatch.setattr(git_update.subprocess, "run", observed)
    assert update_plan.inspect_target(installation, before, target, deadline) == ("local", "unchanged", [])
    # One admission per Git batch and one independent receipt check.
    assert admissions == [installation, installation]
    assert update_plan.inspect_target(installation, before, missing, deadline)[2] == ["target_unavailable_locally"]
    assert update_plan.inspect_target(installation, target, before, deadline)[2] == ["not_fast_forward"]
    path = installation.directory / "preparation.json"
    path.write_text(json.dumps({**receipt, "data_root": str(tmp_path / "elsewhere")}))
    assert update_plan.inspect_target(installation, before, target, deadline)[2] == ["preparation_unverified"]
    assert set(calls) == {"merge-base", "cat-file"}
    assert not (installation.source / ".git/FETCH_HEAD").exists()


def _inspection_fixture(update, tmp_path):
    """A copied launcher, coordinator and installed application. Stub the native gate only."""
    installation, _, _, _ = _prepared_update_remote(update, tmp_path)
    python = _stage_python(installation)
    install_updater(installation, interpreter=python)
    package = installation.source / "claudlobby"
    for name in ("git_update", "update_entry", "update_plan", "command_result", "reference_hints",
                 "paths", "stop_record", "stdio_json", "supervision_inventory"):
        shutil.copy2(Path(__file__).parents[1] / "claudlobby" / (name + ".py"), package)
    (package / "commands").mkdir()
    (package / "commands/operator_context.py").write_text("""
import os
import time
from types import SimpleNamespace
from ..command_result import CommandFailure

def _read_operator_context(root, *, adapter):
    mode = os.environ.get('FIXTURE_GATE')
    if mode == 'slow':
        time.sleep(60)
    if mode == 'native_slow':
        import sys
        code = ("import fcntl,os,time; f = open(os.environ['FIXTURE_MARK'], 'w'); "
                "fcntl.flock(f, fcntl.LOCK_EX); f.write('ready'); f.flush(); time.sleep(60)")
        adapter.runner([sys.executable, '-I', '-B', '-c', code], timeout=60, env=dict(os.environ),
                       capture_output=True, text=True)
    if mode == 'denied':
        raise CommandFailure('conflict', 'private gate detail')
    snapshot = {'data_root': str(root), 'identities': None, 'supervision': {
        'directory': str(root.parent / 'units'), 'manager': 'Linux', 'domain': ''},
        'fleets': {'studio': {'manifest': str(root / 'fleet.yaml'), 'fleet': 'old', 'projects': None}}}
    catalog = 'manager\\tLinux\\ndirectory\\t' + str(root.parent / 'units') + '\\n'
    return snapshot, SimpleNamespace(units=(), catalog=catalog)
""")
    head = update[3]("Installed inspection fixture")
    (installation.data_root / "fleet.yaml").write_text("private model edit")
    (installation.data_root / "state/update.lock").touch(mode=0o600)
    return installation, head


def test_installed_plan_read_only_even_on_refusal_or_pending_request(update, tmp_path):
    from tests.test_package_resources import _launch

    installation, head = _inspection_fixture(update, tmp_path)
    root = installation.data_root

    def evidence():
        return {path: (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes())
                for base in (root, installation.directory) for path in base.rglob("*") if path.is_file()}

    def plan(**env):
        original = evidence()
        result = _launch(installation, "--host", "local", "host", "update", "plan", head,
                         "--inputs", "published", "--json", **env)
        assert result.returncode == 6 and not result.stderr
        assert original == evidence()
        assert "private" not in result.stdout and str(tmp_path) not in result.stdout
        report = json.loads(result.stdout)
        assert report["plan_version"] == 1 and report["read_only"] and "plan_id" not in report
        return report

    report = plan()
    assert report["fleets"] == [{"name": "studio", "fleet": "changed", "projects": "absent"}]
    assert {"pending_edits", "effective_settings_unknown"} <= set(report["blockers"])
    assert report["availability"] == "local" and report["inputs"] == "published"
    config = ["git", "-C", str(installation.source), "config"]
    for key in ("filter.fixture.clean", "filter.fixture.process", "remote.fixture.promisor"):
        subprocess.run([*config, key, "true"], check=True)
        assert plan()["blockers"] == ["inspection_unavailable"]
        subprocess.run([*config, "--unset", key], check=True)
    for marker in ("BOT_ID", "FLEET_ROOT", "CLAUDLOBBY_TIMER_CONTEXT"):
        assert plan(**{marker: "worker"})["blockers"] == ["operator_required"]
    with UpdateStore(installation) as store:
        assert plan()["blockers"] == ["inspection_unavailable"]
        original = prepare(store, head)
    assert plan()["request_id"] == original["request_id"]
    assert plan(FIXTURE_GATE="denied")["blockers"] == ["operator_required"]
    assert read_update(installation) == original
    with UpdateStore(installation) as store:
        original.update(phase="done", config_committed=True)
        store.save(original)
    assert plan()["scope"] == "current_only"
    start = time.monotonic()
    assert plan(FIXTURE_GATE="slow")["blockers"] == ["inspection_unavailable"]
    assert time.monotonic() - start < 12
    import fcntl

    probe = tmp_path / "probe"
    assert plan(FIXTURE_GATE="native_slow", FIXTURE_MARK=str(probe))["blockers"] == ["inspection_unavailable"]
    with probe.open("rb") as handle:
        assert handle.read() == b"ready"
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    # A timed-out application cannot retain either of the inherited read gates.
    for name in ("update.lock", "runtime-use.lock"):
        with (root / "state" / name).open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    (root / "state/update.lock").unlink()
    assert plan()["blockers"] == ["inspection_unavailable"]
    assert not (root / "state/update.lock").exists()
    shutil.rmtree(installation.source)
    assert _launch(installation, "host", "update", "status").returncode == 0


def test_plan_rejects_an_oversized_lock_before_reading_the_blob():
    from types import SimpleNamespace
    from claudlobby import git_update

    def git(op, flag, path):
        assert op == "cat-file" and flag in ("-s", "-t")
        return SimpleNamespace(stdout=b"blob" if flag == "-t" else b"4194305")

    with pytest.raises(git_update.UpdateError, match="lock unavailable"):
        git_update._lock_bytes(None, "a" * 40, "requirements-runtime.lock", inspect_git=git)


def test_plan_outer_deadline_includes_slow_admission(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace
    from claudlobby import git_update

    monkeypatch.setattr(git_update, "_PLAN_SECONDS", 0.1)
    monkeypatch.setattr(git_update, "_inspect_update", lambda *_: time.sleep(10))
    start = time.monotonic()
    args = ["--root", str(tmp_path), "host", "update", "plan", "a" * 40, "--json"]
    assert git_update._plan_cli(SimpleNamespace(data_root=tmp_path), args) == 6
    assert json.loads(capsys.readouterr().out)["blockers"] == ["inspection_unavailable"]
    assert time.monotonic() - start < 3


def test_browser_progress_uses_the_request_that_appeared_during_the_read(update, monkeypatch):
    from claudlobby import git_update as updater

    installation, _, target, _ = update
    snapshots = iter((None, dict(request_id=REQUEST, target=target, phase="prepare", maintenance=False)))
    stamps = iter((None, (1, 2, 3)))
    monkeypatch.setattr(UpdateStore, "load", lambda _: next(snapshots))
    monkeypatch.setattr(updater, "update_record_stamp", lambda _: next(stamps))
    result = updater._read_progress(installation, None, browser=True)
    assert result["binding"] == {"request_id": REQUEST, "target": target}
    assert result["progress"]["state"] == "preparing"
    assert result["progress"]["worker"] == "unknown"
