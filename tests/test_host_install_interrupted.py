"""A prepare that is killed partway is recovered by the next prepare, from its own evidence only."""
import json
import os
from pathlib import Path
import signal
import subprocess
import time

import pytest

from tests.conftest import constructed_env
from tests.test_host_install import (REVISION, add_setup_state, create_paths, frame, invoke_fixture,  # noqa: F401
                                     invoke_update, local_install_source, payload, profile, snapshot,
                                     update_frame)

# Where the kill lands, and what status then reads. Before publication the
# receipt is absent or incomplete; after it the preparation is complete and only
# its own folder in staging is left.
WINDOWS = [("created", "absent"), ("recording", "absent"), ("probe", "absent"), ("fetch", "absent"),
           ("download", "incomplete"), ("child", "incomplete"), ("published", "recorded_complete"),
           ("discarding", "recorded_complete"), ("emptied", "recorded_complete")]


def _killed(tmp_path, home, local_install_source, crash):
    import fcntl
    killed = invoke_fixture(tmp_path, home, local_install_source, "prepare", crash=crash)
    assert killed.returncode == -signal.SIGKILL, (killed.stdout, killed.stderr)
    # A child may hold the inherited lock a moment longer; wait for it, as the next request would.
    lock = os.open(home / ".local/share/claudlobby-browser/install/preparation.lock", os.O_RDWR)
    try:
        end = time.monotonic() + 10
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB); break
            except BlockingIOError:
                assert time.monotonic() < end; time.sleep(0.05)
    finally:
        os.close(lock)


def _commits(source):
    count = subprocess.run(["/usr/bin/git", "-C", str(source), "rev-list", "--count", "HEAD"],
                           env=constructed_env(), capture_output=True, check=True, timeout=15)
    return int(count.stdout)


@pytest.mark.parametrize("crash, reads", WINDOWS)
def test_a_prepare_killed_at_any_point_is_finished_by_the_next_one(tmp_path, local_install_source, crash, reads):
    home = tmp_path / "account"; home.mkdir(mode=0o700)
    _killed(tmp_path, home, local_install_source, crash)
    family = home / ".local/share/claudlobby-browser"
    staging = family / "staging"
    (folder,) = staging.iterdir()  # its children's temporary files stayed inside it
    assert payload().PREPARING.fullmatch(folder.name)
    if crash == "recording":  # killed after the record was created, before its bytes were written
        assert (folder / "request.json").read_bytes() == b""
    if (folder / "request.json").exists() and crash not in ("recording", "emptied"):
        info, record = folder.lstat(), json.loads((folder / "request.json").read_text())
        assert (record["device"], record["inode"], record["uid"]) == (info.st_dev, info.st_ino, os.geteuid())
        assert record["revision"] == local_install_source[2]
    if crash == "download":  # only the source that stays brings its history, which updates read, and only its env pip
        assert (_commits(folder / "source"), _commits(family / "install/src")) == (1, 2)
        assert [(path / "bin/pip").exists() for path in (folder / "probe", family / "install/env")] == [False, True]
    before = snapshot(home)
    status = invoke_fixture(tmp_path, home, local_install_source, "status")
    assert status.returncode == 0, (status.stdout, status.stderr)
    assert json.loads(status.stdout)["state"] == reads and snapshot(home) == before
    installation = snapshot(family / "install")
    prepared = invoke_fixture(tmp_path, home, local_install_source, "prepare")
    assert prepared.returncode == 0, (prepared.stdout, prepared.stderr)
    assert json.loads(prepared.stdout)["state"] == "prepared" and not list(staging.iterdir())
    if reads == "recorded_complete":
        assert snapshot(family / "install") == installation  # the real installation is kept as it was
    again = invoke_fixture(tmp_path, home, local_install_source, "status")
    assert json.loads(again.stdout)["state"] == "recorded_complete"


def test_after_publication_update_status_reads_untouched_until_setup_and_the_folder_is_kept(
        tmp_path, local_install_source):
    home = tmp_path / "account"; home.mkdir(mode=0o700)
    _killed(tmp_path, home, local_install_source, "published")
    family = home / ".local/share/claudlobby-browser"
    install, data, staging = (family / name for name in ("install", "data", "staging"))
    (folder,) = staging.iterdir()
    before = snapshot(home)
    _result, answer, _children = invoke_update(tmp_path, home, "update-status", update_frame())
    assert (answer["state"], answer["setup"]) == ("recorded", "untouched") and snapshot(home) == before
    add_setup_state(family)
    (staging / "app-temporary").unlink()  # setup's state alone, beside the proven folder
    assert payload().left_preparation(install, data, staging, local_install_source[2]) == folder
    before = snapshot(home)
    status = invoke_fixture(tmp_path, home, local_install_source, "status")
    assert json.loads(status.stdout)["state"] == "recorded_in_use" and snapshot(home) == before
    _result, answer, _children = invoke_update(tmp_path, home, "update-status", update_frame())
    assert answer["setup"] == "in_use" and snapshot(home) == before
    prepared = invoke_fixture(tmp_path, home, local_install_source, "prepare")
    assert prepared.returncode == 4 and json.loads(prepared.stdout)["code"] == "existing_installation"
    assert snapshot(home) == before and folder.is_dir()


def _receipt(module, install, data, python, revision=REVISION):
    expected = module.binding(install, data, revision, python)
    state = {**expected, "revision": None, "lock_sha256": None, "environment_owned": False, "complete": False}
    for path, value in [(install / "preparation.json", state),
                        (install / "installation.json", {"schema": 1, "data_root": str(data)})]:
        path.write_text(json.dumps(value)); path.chmod(0o600)


def _left(module, install, data, staging, name="prepare-k3x_9q0z", **changes):
    folder = staging / name; folder.mkdir(mode=0o700)
    for path in ("tmp", "probe", "source/.git"):
        (folder / path).mkdir(mode=0o700, parents=True)
    (folder / "probe/pyvenv.cfg").write_text("home = /usr/bin\n")
    (folder / "source/.git/HEAD").write_text("ref: refs/heads/main\n")
    info = folder.lstat()
    record = {"schema": 1, "purpose": "installation-preparation-staging", "uid": os.geteuid(),
              "installation": str(install), "data_root": str(data), "revision": REVISION,
              "device": info.st_dev, "inode": info.st_ino, **changes}
    (folder / "request.json").write_text(json.dumps(record, sort_keys=True)); (folder / "request.json").chmod(0o600)
    return folder


def _setup(tmp_path, monkeypatch, receipt=True):
    module = payload(); home, python = profile(module, tmp_path, monkeypatch)
    install, data, staging = create_paths(module, home)
    os.close(module.lock_open(install / "preparation.lock", True, True))
    if receipt:
        _receipt(module, install, data, python)
    return module, home, install, data, staging


def test_a_proven_folder_reads_as_the_preparation_it_interrupted(tmp_path, monkeypatch):
    module, home, install, data, staging = _setup(tmp_path, monkeypatch)
    folder = _left(module, install, data, staging)
    assert module.left_preparation(install, data, staging, REVISION) == folder
    before = snapshot(home)
    result = module.execute("status", json.loads(frame()), time.monotonic() + 15)
    assert result[:3] == ("incomplete", "preparation_incomplete", "resume_same") and snapshot(home) == before


def test_before_any_receipt_a_folder_from_an_earlier_pin_is_still_its_own(tmp_path, monkeypatch):
    module, home, install, data, staging = _setup(tmp_path, monkeypatch, receipt=False)
    folder = _left(module, install, data, staging, revision="b" * 40)
    assert module.left_preparation(install, data, staging, REVISION) == folder
    before = snapshot(home)
    assert module.execute("status", json.loads(frame()), time.monotonic() + 15)[0] == "absent"
    assert snapshot(home) == before
    _receipt(module, install, data, Path(module.independent_python()))
    assert module.left_preparation(install, data, staging, REVISION) is None  # once a receipt exists, its revision


def _outside(folder):
    return folder.parents[5]  # beside the account's home, never inside it


def _hard_link(folder):
    os.link(folder / "request.json", _outside(folder) / "request-copy")


UNPROVEN = {
    "no record": lambda f: (f / "request.json").unlink(),
    "empty record beside its contents": lambda f: (f / "request.json").write_text(""),
    "malformed record": lambda f: (f / "request.json").write_text("{"),
    "repeated key": lambda f: (f / "request.json").write_text(
        (f / "request.json").read_text()[:-1] + ', "uid": ' + str(os.geteuid()) + "}"),
    "same values, other bytes": lambda f: (f / "request.json").write_text(
        json.dumps(json.loads((f / "request.json").read_text()), sort_keys=True, indent=1)),
    "a number written as a float": lambda f: _rewrite(f, uid=float(os.geteuid())),
    "extra key": lambda f: _rewrite(f, other=1),
    "another installation": lambda f: _rewrite(f, installation=str(f) + "-elsewhere"),
    "another data root": lambda f: _rewrite(f, data_root="/elsewhere"),
    "another account": lambda f: _rewrite(f, uid=os.geteuid() + 1),
    "another folder": lambda f: _rewrite(f, inode=f.lstat().st_ino + 1),
    "another device": lambda f: _rewrite(f, device=f.lstat().st_dev + 1),
    "another revision": lambda f: _rewrite(f, revision="b" * 40),
    "not a commit": lambda f: _rewrite(f, revision="main"),
    "shared record": lambda f: (f / "request.json").chmod(0o644),
    "linked record": lambda f: _link_record(f),
    "record with two names": _hard_link,
    "shared folder": lambda f: f.chmod(0o755),
    "something beside it": lambda f: (f.parent / "pip-unpacked").write_text("retained"),
    "a second folder": lambda f: (f.parent / "prepare-0000aaaa").mkdir(mode=0o700),
    "linked folder": lambda f: _link_folder(f),
    "a copy of the folder": lambda f: _copy_folder(f),
    "not a mkdtemp name": lambda f: f.rename(f.parent / "prepare-Retained"),
}


def _rewrite(folder, **changes):
    record = folder / "request.json"
    record.write_text(json.dumps({**json.loads(record.read_text()), **changes}, sort_keys=True))


def _link_record(folder):
    real = _outside(folder) / "request-real.json"
    (folder / "request.json").rename(real); (folder / "request.json").symlink_to(real)


def _copy_folder(folder):
    import shutil
    shutil.copytree(folder, folder.parent / "prepare-c0py0f1t"); shutil.rmtree(folder)
    (folder.parent / "prepare-c0py0f1t").chmod(0o700)


def _link_folder(folder):
    real = _outside(folder) / "prepare-real"
    folder.rename(real); folder.symlink_to(real)


@pytest.mark.parametrize("defect", sorted(UNPROVEN))
def test_a_folder_without_its_own_evidence_is_retained_and_refused(tmp_path, monkeypatch, defect):
    module, home, install, data, staging = _setup(tmp_path, monkeypatch)
    folder = _left(module, install, data, staging)
    UNPROVEN[defect](folder)
    assert module.left_preparation(install, data, staging, REVISION) is None
    before = snapshot(home)
    for action in ("status", "prepare"):
        with pytest.raises(module.Refusal) as error:
            module.execute(action, json.loads(frame()), time.monotonic() + 15)
        assert (error.value.code, error.value.next_step) == ("existing_installation", "inspect")
        assert snapshot(home) == before


@pytest.mark.parametrize("contents", ["nothing", "an empty record"])
def test_a_folder_killed_before_its_record_was_written_holds_nothing_and_is_its_own(tmp_path, monkeypatch, contents):
    module, home, install, data, staging = _setup(tmp_path, monkeypatch)
    folder = staging / "prepare-0a1b2c3d"; folder.mkdir(mode=0o700)
    if contents == "an empty record":
        (folder / "request.json").touch(mode=0o600)
    assert module.left_preparation(install, data, staging, REVISION) == folder
    (folder / "tmp").mkdir(mode=0o700)
    assert module.left_preparation(install, data, staging, REVISION) is None


@pytest.mark.parametrize("refusal", ["existing_installation", "identity_changed"])
def test_a_refused_prepare_removes_nothing_even_beside_a_proven_folder(tmp_path, monkeypatch, refusal):
    module, home, install, data, staging = _setup(tmp_path, monkeypatch)
    _left(module, install, data, staging)
    if refusal == "existing_installation":
        (data / "local").mkdir(mode=0o700)  # foreign data, refused by the contents check
    else:
        (install / "installation.json").write_text(json.dumps({"schema": 1, "data_root": "/elsewhere"}))
    before = snapshot(home)
    with pytest.raises(module.Refusal) as error:
        module.execute("prepare", json.loads(frame()), time.monotonic() + 15)
    assert error.value.code == refusal and snapshot(home) == before


def test_removal_takes_the_record_last(tmp_path, monkeypatch):
    module, home, install, data, staging = _setup(tmp_path, monkeypatch)
    folder = _left(module, install, data, staging)
    outside = tmp_path / "outside"; outside.mkdir(); (outside / "kept").write_text("kept")
    (folder / "tmp/link").symlink_to(outside)
    removed = []
    real = module.shutil.rmtree
    def rmtree(path):
        assert (folder / "request.json").exists(); removed.append(path.name); real(path)
    monkeypatch.setattr(module.shutil, "rmtree", rmtree)
    module.discard(folder)
    assert sorted(removed) == ["probe", "source", "tmp"] and not folder.exists()
    assert (outside / "kept").read_text() == "kept"


def test_a_prepares_children_write_their_temporary_files_inside_its_folder(tmp_path):
    module = payload()
    runner = module.Runner(time.monotonic() + 15)
    try:
        runner.tmpdir = str(tmp_path)
        inside = runner(["/usr/bin/env"], env={"PATH": "/usr/bin:/bin", "TMPDIR": "/elsewhere"})
        runner.tmpdir = None
        outside = runner(["/usr/bin/env"], env={"PATH": "/usr/bin:/bin", "TMPDIR": "/elsewhere"})
    finally:
        runner.close()
    assert ("TMPDIR=" + str(tmp_path)).encode() in inside.stdout.splitlines()
    assert b"TMPDIR=/elsewhere" in outside.stdout.splitlines()


def test_a_change_beside_the_folder_during_inspection_stops_before_any_removal(tmp_path, monkeypatch):
    module, home, install, data, staging = _setup(tmp_path, monkeypatch)
    folder = _left(module, install, data, staging)
    real = module.inspect
    def inspect(*args, **kwargs):
        state = real(*args, **kwargs); (staging / "pip-appeared").write_text("retained"); return state
    monkeypatch.setattr(module, "inspect", inspect)
    with pytest.raises(module.Refusal) as error:
        module.execute("prepare", json.loads(frame()), time.monotonic() + 15)
    assert error.value.code == "existing_installation"
    assert (folder / "request.json").exists() and (staging / "pip-appeared").read_text() == "retained"


def test_the_deadline_still_ends_a_run_that_is_reading_a_left_folder(tmp_path, monkeypatch):
    module, home, install, data, staging = _setup(tmp_path, monkeypatch)
    _left(module, install, data, staging)
    def expired(*_args, **_kwargs):
        raise module.unavailable()
    monkeypatch.setattr(module, "plain_file", expired)
    with pytest.raises(module.Refusal) as error:
        module.left_preparation(install, data, staging, REVISION)
    assert error.value.state == "unavailable"
