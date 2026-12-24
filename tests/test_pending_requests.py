"""Recovery references survive client loss and never route a message."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Barrier
from uuid import uuid4

import pytest

from claudlobby import pending_requests as pending, remote_operator as remote
from claudlobby.__main__ import main
from claudlobby.command_result import CommandFailure
from claudlobby.host_directory import HostTarget, hosts_path
from tests.conftest import constructed_env


@pytest.fixture
def scope(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return dict(host="local", binding="a" * 64, host_uid="host_" + "1" * 32, operator="human:operator",
                fleet="team", recipient="bot:team/worker", request_id=str(uuid4()), implicit=False)


def _reserve(**scope):
    return pending.reserve(**scope)[0]


def _call(capsys, *args, expected=0):
    assert main(["--json", "request", "pending", *args]) == expected
    result = json.loads(capsys.readouterr().out)
    assert result["command"] == "request.pending"
    return result["data"]


def test_private_atomic_pointer_preserves_identity_and_refuses_conflicting_peer(scope, capsys):
    assert _call(capsys)["items"] == []
    assert not pending._store().exists()
    pointer = _reserve(**scope)
    path = pending._store() / "local" / (pointer.ref + ".json")
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_bytes()) == {**{k: v for k, v in scope.items() if k != "implicit"},
                                            "created_at": pointer.created_at, "launcher": None}
    assert pointer.request_id in pointer.ref
    assert _reserve(**scope) == pointer
    with pytest.raises(CommandFailure, match="already belongs"):
        _reserve(**{**scope, "recipient": "bot:team/other"})
    assert _call(capsys)["items"][0]["command"] == pointer.command
    assert pending.lookup("local", scope["binding"], "team", pointer.request_id) == pointer
    assert pending.complete(pointer)
    assert not pending.complete(pointer)
    assert not path.exists()


@pytest.mark.parametrize("implicit", [False, True])
def test_concurrent_distinct_sends_remain_recoverable(scope, implicit):
    start = Barrier(2)

    def reserve(request_id):
        start.wait(timeout=10)
        try:
            return _reserve(**{**scope, "request_id": request_id, "implicit": implicit})
        except CommandFailure as exc:
            assert exc.error.code == "conflict"
            return exc.error.hint

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, [str(uuid4()), str(uuid4())]))
    saved = pending._all()
    assert len(saved) == (1 if implicit else 2)
    assert all(pointer in results for pointer in saved)
    if implicit:
        assert any(isinstance(result, str) and saved[0].command in result for result in results)
        with pytest.raises(CommandFailure, match="unresolved"):
            pending.check_implicit(scope["host_uid"], scope["recipient"])


def test_full_scope_only_and_stale_dismissal_cannot_delete_a_new_reference(scope, capsys, monkeypatch):
    first = _reserve(**scope)
    second = _reserve(**{**scope, "fleet": "other", "recipient": "bot:other/worker"})
    assert first.ref != second.ref
    _call(capsys, "--dismiss", first.request_id, expected=3)
    assert pending.complete(first)
    replacement = _reserve(**scope)
    assert not pending.complete(first)
    assert set(pending._all()) == {replacement, second}
    monkeypatch.setattr(remote, "confirm", lambda _: False)
    _call(capsys, "--dismiss", first.ref, expected=4)
    assert set(pending._all()) == {replacement, second}


def test_orphaned_binding_can_be_dismissed_offline_only(scope, capsys, monkeypatch):
    alias = remote.HostBinding("mini", HostTarget("mini"), scope["host_uid"], scope["operator"],
                               "/opt/tools/claudlobby")
    remote._save(alias, (None, None), {})
    args = {**scope, "host": alias.host, "binding": alias.fingerprint}
    pointer = _reserve(**args)
    pending.check_rebind(alias.host, alias.fingerprint)
    before = (hosts_path().read_bytes(), remote._approval_path(alias.host).read_bytes())
    changed = replace(alias, operator="human:other")
    with pytest.raises(CommandFailure, match="another destination"):
        remote._save(changed, before, {alias.host: alias.target})
    assert remote.bound_host(alias.host) == alias
    with pytest.raises(CommandFailure, match="changed"):
        _reserve(**{**args, "binding": changed.fingerprint})
    with pytest.raises(CommandFailure, match="original"):
        pending.lookup(alias.host, "b" * 64, "team", pointer.request_id)
    monkeypatch.setattr(remote, "_ssh", lambda *_: pytest.fail("unexpected contact"))
    assert _call(capsys)["items"][0]["command"] == (
        f"claudlobby --host mini --fleet team request show {pointer.request_id}")
    hosts_path().unlink()
    row = _call(capsys)["items"][0]
    assert row["command"] is None and "Restore" in row["hint"]
    with pytest.raises(CommandFailure):
        _reserve(**args)
    prompts = []
    monkeypatch.setattr(remote, "confirm", lambda prompt: prompts.append(prompt) or True)
    result = _call(capsys, "--dismiss", pointer.ref)
    assert result == {"dismissed": pointer.ref, "outcome": "unknown"}
    assert all(part in prompts[0] for part in (pointer.host_uid, pointer.operator, pointer.created_at))
    assert not pending._all()


def test_storage_unavailable_or_untrusted_prevents_reservation(scope, monkeypatch, tmp_path):
    def fail(*args, **kwargs):
        raise OSError("injected")

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", fail)
        with pytest.raises(CommandFailure) as error:
            _reserve(**scope)
        assert error.value.error.code == "unavailable"
    assert not pending._all()
    directory = pending._store() / "local"
    directory.rmdir()
    directory.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(CommandFailure) as error:
        _reserve(**scope)
    assert error.value.error.code == "unavailable"


def test_process_exit_before_output_recovers_in_fresh_shell(scope):
    # The store owner is invoked in a separate process with a private HOME.
    env = constructed_env(HOME=str(Path.home()))
    source = ("import json, os, sys\nfrom claudlobby.pending_requests import reserve\n"
              "reserve(**json.loads(sys.argv[1]))\nos._exit(23)")
    child = subprocess.run([sys.executable, "-c", source, json.dumps(scope)], env=env,
                           capture_output=True, timeout=20)
    assert child.returncode == 23, child.stderr
    assert not child.stdout
    listing = subprocess.run([sys.executable, "-m", "claudlobby", "request", "pending", "--json"],
                             env=env, capture_output=True, check=True, timeout=20)
    row, = json.loads(listing.stdout)["data"]["items"]
    assert row["command"] == f'claudlobby --host local --fleet team request show {scope["request_id"]}'


@pytest.mark.parametrize("key", ["BOT_ID", "FLEET_ROOT", "CLAUDLOBBY_TIMER_CONTEXT"])
def test_generated_callers_cannot_read_recovery_records(scope, monkeypatch, capsys, key):
    pointer = _reserve(**scope)
    monkeypatch.setenv(key, "generated")
    assert _call(capsys, expected=2) == {}
    assert pending._all() == [pointer]


def test_local_installations_preserve_same_uuid_and_peer_across_scopes(scope):
    first = _reserve(**scope, launcher="/opt/first/bin/claudlobby")
    uid = "host_" + "2" * 32
    changed = {**scope, "binding": uid, "host_uid": uid}
    with pytest.raises(CommandFailure, match="identity changed"):
        _reserve(**changed, launcher=first.launcher)
    second = _reserve(**changed, launcher="/opt/other/bin/claudlobby")
    assert first.ref != second.ref and first.command != second.command
    same_path = replace(second, launcher=first.launcher)
    for expected in (uid, first.host_uid):
        with pytest.raises(CommandFailure, match="identity changed"):
            pending._check_launcher([first, same_path], first.launcher, expected, first.fleet, first.request_id)
    for pointer in (first, second):
        assert pending.lookup("local", pointer.binding, pointer.fleet, pointer.request_id) == pointer
    with pytest.raises(CommandFailure, match="unresolved"):
        _reserve(**{**scope, "fleet": "other", "implicit": True, "request_id": str(uuid4())})
    assert pending.complete(first)
    assert pending._all() == [second]
