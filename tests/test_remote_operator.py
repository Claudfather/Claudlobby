"""One local operator, a synthetic SSH channel and a fixture-owned destination."""

from dataclasses import asdict
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import sysconfig

import pytest

from claudlobby import remote_operator as remote
from claudlobby.stdio_json import wire
from claudlobby.__main__ import main
from claudlobby.command_result import CommandFailure, CommandResult
from claudlobby.commands import operator_stdio as adapter
from claudlobby.host_directory import HostTarget, hosts_path, load_hosts
from tests.conftest import constructed_env
from tests.test_package_resources import REPO, _run, _stable_launcher

IDENTITY = {"host_uid": "host_" + "1" * 32, "operator": "human:operator",
            "launcher": "/opt/Team Tools/claudlobby"}
STAMP = "2026-11-20T14:00:00+00:00"


def _request(**kwargs):
    return {"version": 1, "id": "a" * 32, "operation": "identity", "params": {}, "expected": None,
            **kwargs}


@pytest.fixture
def channel(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(remote, "confirm", lambda preview: True)
    monkeypatch.setattr(adapter, "current_identity", lambda root: IDENTITY.copy())
    calls = []

    def exchange(target, payload):
        frame = json.loads(payload)
        calls.append((target, frame))
        output = adapter.serve(tmp_path / "fixture", payload)
        result = CommandResult(True, "host.operator-stdio", None, None, output.data, None)
        return 0, wire(asdict(result))

    monkeypatch.setattr(remote, "_ssh", exchange)
    return calls


def _add(capsys, *options, code=0):
    assert main(["--json", "host", "add", "mini", *options]) == code
    result = json.loads(capsys.readouterr().out)
    assert result["command"] == "host.add"
    assert result["ok"] is (code == 0)
    return result


def test_add_review_precedes_writes_and_reuses_existing_route(channel, capsys, monkeypatch):
    previews = []
    monkeypatch.setattr(remote, "confirm", lambda preview: previews.append(preview))
    _add(capsys, code=4)
    assert not hosts_path().parent.exists()
    assert all(value in previews[0] for value in (*IDENTITY.values(), "bot.list", "mini"))
    path = hosts_path()
    path.parent.mkdir(parents=True)
    config = "# Keep this comment\nexternal_hosts:\n  mini: {ssh: team-mini}\n"
    path.write_text(config)
    with pytest.raises(CommandFailure, match="review"):
        remote.bound_host("mini")
    monkeypatch.setattr(remote, "confirm", lambda preview: True)
    _add(capsys)
    assert path.read_text() == config
    assert channel[-1][0] == HostTarget("team-mini")
    assert remote.bound_host("mini").identity == IDENTITY
    assert remote._approval_path("mini").stat().st_mode & 0o777 == 0o600


def test_concurrent_edit_during_preview_keeps_the_other_entry(channel, capsys, monkeypatch):
    def approve(preview):
        hosts_path().parent.mkdir(parents=True)
        hosts_path().write_text("external_hosts: {desk: {}}")
        return True

    monkeypatch.setattr(remote, "confirm", approve)
    _add(capsys, code=4)
    assert load_hosts() == {"desk": HostTarget("desk")}
    assert not remote._approval_path("mini").exists()


def test_remove_or_edit_route_prevents_contact(channel, capsys):
    _add(capsys, "--ssh", "team-mini", "--cli", IDENTITY["launcher"])
    assert load_hosts() == {"mini": HostTarget("team-mini", IDENTITY["launcher"])}
    for entry in ("{mini: {ssh: desk}}", "{mini: {ssh: team-mini}}", "{}"):
        hosts_path().write_text("external_hosts: " + entry)
        with pytest.raises(CommandFailure):
            remote.remote_operation("mini", "fleet.list", {"fleet": None})
    assert len(channel) == 1


@pytest.mark.parametrize("key", ["host_uid", "operator", "launcher"])
def test_changed_destination_refused_before_observation(channel, capsys, monkeypatch, key):
    _add(capsys)
    monkeypatch.setattr(adapter, "current_identity", lambda root: {**IDENTITY, key: "changed"})
    monkeypatch.setattr(adapter, "_invoke", lambda *_: pytest.fail("unreviewed destination"))
    with pytest.raises(CommandFailure, match="changed"):
        remote.remote_operation("mini", "fleet.list", {"fleet": None})
    assert len(channel) == 2


def _inventory():
    return {"directory_version": 1, "source": "committed", "observed_at": STAMP,
            "source_revision": "a" * 40, "config_fingerprint": "c" * 64, "warnings": [],
            "coverage": {"declared": 2, "unknown": 1, "absent": 0, "ready": 1},
            "items": [{"host": "local", "fleet": "support", "bot_id": "lead", "display_name": "Lead",
                       "role": "manager", "session": "ready", "activity": "unknown",
                       "last_heartbeat": None, "observed_at": STAMP}]}


def test_one_destination_preserves_partial_coverage_and_scope(channel, capsys, monkeypatch):
    _add(capsys)
    inventory = _inventory()
    inventory["items"][0]["display_name"] = "Team\u00a0Lead 👩‍💻"
    monkeypatch.setattr(adapter, "_invoke", lambda *_: inventory)
    params = {"running": True, "fleet": "support"}
    data = remote.remote_operation("mini", "bot.list", params)
    assert data["items"][0]["host"] == "mini"
    assert data["items"][0]["display_name"] == inventory["items"][0]["display_name"]
    assert data["coverage"]["unknown"] == 1 and data["observed_at"] == STAMP
    assert len(channel) == 2
    frame = channel[-1][1]
    assert frame["params"] == params and frame["expected"] == IDENTITY
    assert "root" not in frame


@pytest.mark.parametrize("change", [{"source": "authored"}, {"directory_version": 2},
                                    {"items": []}, {"coverage": {}}, {"items": [{"host": "elsewhere"}]}])
def test_reject_incompatible_or_unrelated_rows(channel, capsys, monkeypatch, change):
    _add(capsys)
    monkeypatch.setattr(adapter, "_invoke", lambda *_: {**_inventory(), **change})
    with pytest.raises(CommandFailure) as refused:
        remote.remote_operation("mini", "bot.list", {"fleet": "support", "running": True})
    assert refused.value.error.code == "release_mismatch"


@pytest.mark.parametrize("name, taken", [({}, True), ({"display_name": None}, True), ({"display_name": "Büro 🏢"}, True),
                                         ({"display_name": "Büro\x1b[2J"}, False), ({"display_name": 7}, False)])
def test_a_team_list_may_carry_the_name_people_see(channel, capsys, monkeypatch, name, taken):
    """A computer from before the field leaves it out."""
    _add(capsys)
    monkeypatch.setattr(adapter, "_invoke", lambda *_: {**_inventory(), "items": [
        {"host": "local", "fleet": "support", "manager": "lead", "bot_count": 2, **name}]})
    if taken:
        row, = remote.remote_operation("mini", "fleet.list", {"fleet": None})["items"]
        assert row.get("display_name") == name.get("display_name")
    else:
        with pytest.raises(CommandFailure) as refused:
            remote.remote_operation("mini", "fleet.list", {"fleet": None})
        assert refused.value.error.code == "release_mismatch"


@pytest.mark.parametrize("change", [{"version": 2}, {"operation": "bot.restart"}, {"root": "/elsewhere"},
                                    {"params": {"host": "another"}}, {"expected": IDENTITY},
                                    {"operation": "fleet.list", "params": {"fleet": "team"}}])
def test_adapter_rejects_unbound_or_unsupported_frames(channel, monkeypatch, change):
    monkeypatch.setattr(adapter, "_invoke", lambda *_: pytest.fail("unbound operation"))
    with pytest.raises(CommandFailure):
        adapter.serve(None, wire(_request(**change)))


@pytest.mark.parametrize("key", ["BOT_ID", "FLEET_ROOT", "CLAUDLOBBY_TIMER_CONTEXT"])
def test_generated_callers_never_contact_ssh(channel, monkeypatch, capsys, key):
    monkeypatch.setenv(key, "")
    _add(capsys, code=4)
    with pytest.raises(CommandFailure, match="operator"):
        remote.remote_operation("mini", "fleet.list", {"fleet": None})
    assert not channel


@pytest.mark.parametrize(("raw", "code"), [(b'{"schema_version":', "unavailable"),
                                           (b'{"schema_version":2}', "release_mismatch")])
def test_interrupted_and_incompatible_replies_are_not_empty_directories(monkeypatch, raw, code):
    monkeypatch.setattr(remote, "_ssh", lambda *_: (0, raw))
    with pytest.raises(CommandFailure) as refused:
        remote._exchange(HostTarget("mini"), "identity", {}, None)
    assert refused.value.error.code == code


@pytest.mark.parametrize(("script", "expected", "budget"), [
    ("import time; time.sleep(60)", "timeout", 0.2),
    ("import sys; sys.stderr.write('Connection timed out\\n' + 'x' * 200000); sys.exit(255)", "timeout", 5),
    ("import sys; sys.stdin.buffer.read(); print('x'*2048)", "unavailable", 5),
    ("import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())", None, 5),
])
def test_bounded_ssh_uses_one_fixed_destination(monkeypatch, script, expected, budget):
    real = subprocess.Popen
    seen = []

    def fake(argv, **options):
        seen.append(argv)
        options["env"] = constructed_env()
        return real([sys.executable, "-c", script], **options)

    monkeypatch.setattr(subprocess, "Popen", fake)
    monkeypatch.setattr(remote, "OUTPUT_LIMIT", 1024)
    monkeypatch.setattr(remote, "REPLY_SECONDS", budget)
    target = HostTarget("team-mini", IDENTITY["launcher"])
    if expected:
        with pytest.raises(CommandFailure) as refused:
            remote._ssh(target, b"x" * 250000)
        assert refused.value.error.code == expected
        if expected == "timeout":
            assert "reachability" in refused.value.error.hint
    else:
        assert remote._ssh(target, b"private input") == (0, b"private input")
    assert len(seen) == 1 and seen[0][-2] == target.ssh
    assert "-oStrictHostKeyChecking=yes" in seen[0] and "-oBatchMode=yes" in seen[0]
    assert shlex.split(seen[0][-1]) == ["exec", target.cli, "host", "operator-stdio", "--json"]


def test_stable_destination_launcher_supplies_root_and_existing_identity(tmp_path, monkeypatch, capsys):
    from claudlobby.active_config import snapshot_from_plan, publish_current_config
    from claudlobby.config_plan import ConfigPlanBuilder

    installation = _stable_launcher(tmp_path / "Team Tools")
    shutil.copytree(REPO / "claudlobby", installation.source / "claudlobby", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("_artifact.json", "_resources", "__pycache__"))
    _run(["git", "add", "."], installation.source)
    _run(["git", "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
          "commit", "--quiet", "-m", "Fixture operator"], installation.source)
    _run([sys.executable, "-m", "venv", "--without-pip", installation.environment], tmp_path)
    purelib = Path(_run([installation.environment / "bin/python", "-c",
                        "import sysconfig; print(sysconfig.get_path('purelib'))"], tmp_path).strip())
    (purelib / "test-dependencies.pth").write_text(sysconfig.get_path("purelib") + "\n")
    uid = installation.data_root / "state/host-uid"
    uid.parent.mkdir(exist_ok=True)
    uid.write_text(IDENTITY["host_uid"])
    uid.chmod(0o600)
    revision = installation.preflight()
    builder = ConfigPlanBuilder(installation.data_root, effects={"fleet_sources": {}, "units": []})
    snapshot = snapshot_from_plan(builder.freeze(revision), installation, revision)
    publish_current_config(snapshot, installation=installation, expected_previous=None)

    def launch(target, payload):
        assert target == HostTarget("mini")
        response = subprocess.run([str(installation.cli), "host", "operator-stdio", "--json"],
                                  input=payload, cwd=tmp_path, env=constructed_env(),
                                  capture_output=True, timeout=30)
        assert response.returncode == 0, (response.stdout, response.stderr)
        return response.returncode, response.stdout

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(remote, "confirm", lambda preview: True)
    monkeypatch.setattr(remote, "_ssh", launch)
    identity = _add(capsys)["data"]
    assert identity["host_uid"] == IDENTITY["host_uid"]
    assert identity["launcher"] == str(installation.cli)
    assert identity["operator"].startswith("human:")
    inventory = remote.remote_operation("mini", "fleet.list", {"fleet": None})
    assert inventory["items"] == []
    assert inventory["config_fingerprint"] == snapshot["fingerprint"]


@pytest.mark.parametrize("prefix", [("--host=mini",), ("--host", "mini"), ("--root", "/tmp", "--host=mini")])
def test_public_remote_list_keeps_partial_exit_and_never_forwards_root(channel, capsys, monkeypatch, prefix):
    _add(capsys)
    monkeypatch.setattr(adapter, "_invoke", lambda *_: _inventory())
    assert main([*prefix, "--fleet=support", "bot", "list", "--running", "--json"]) == 6
    result = json.loads(capsys.readouterr().out)
    assert result["command"] == "bot.list" and result["data"]["items"][0]["host"] == "mini"
    assert len(channel) == 2
    assert channel[-1][1]["params"] == {"fleet": "support", "running": True}


@pytest.mark.parametrize("marker", ["BOT_NAME", "BOT_DIR", "BOT_SERVICE", "FLEET_ROOT",
                                    "CLAUDLOBBY_TIMER_CONTEXT"])
def test_generated_remote_reads_stop_before_contact(channel, monkeypatch, marker):
    monkeypatch.setenv(marker, "")
    assert main(["--host", "mini", "fleet", "list"]) == 4
    assert not channel


def test_remote_receipt_redirects_to_the_request_without_contact(channel, capsys):
    assert main(["--json", "--host", "mini", "message", "receipt", "msg_12345678"]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert "request show UUID" in error["hint"]
    assert not channel


def test_remote_selector_is_finite_and_unique(channel, capsys):
    for suffix in (["--seed", "fleet", "list"], ["bot", "stop", "worker"],
                   ["host", "list"], ["host", "update", "siblings"]):
        assert main(["--host=mini", *suffix]) == 2
    assert main(["--json", "--root", "/wrong", "--host=mini", "--root=/tmp", "fleet", "list"]) == 2
    assert json.loads(capsys.readouterr().out)["command"] == "fleet.list"
    for other in (["--host=local"], ["--fleet", "a", "--fleet=b"]):
        with pytest.raises(SystemExit) as failure:
            main(["--json", "--host=mini", *other, "fleet", "list"])
        assert failure.value.code == 2
        assert json.loads(capsys.readouterr().out)["command"] == "fleet.list"
    assert not channel


@pytest.mark.parametrize("option", ["--ssh", "--cli"])
def test_duplicate_endpoint_flags_fail_before_discovery(channel, option):
    with pytest.raises(SystemExit) as failure:
        main(["host", "add", "mini", option, "one", option + "=two"])
    assert failure.value.code == 2 and not channel


def test_scoped_read_rejects_empty_fleet_and_wrong_filter(channel, capsys, monkeypatch):
    _add(capsys)
    monkeypatch.setattr(adapter, "_invoke", lambda *_: {**_inventory(), "items": []})
    with pytest.raises(CommandFailure, match="scope"):
        remote.remote_operation("mini", "fleet.list", {"fleet": "support"})
    exchange = remote._ssh

    def changed(target, payload):
        frame = json.loads(payload)
        frame["params"]["fleet"] = "different"
        return exchange(target, wire(frame))

    monkeypatch.setattr(remote, "_ssh", changed)
    with pytest.raises(CommandFailure, match="compatible"):
        remote.remote_operation("mini", "bot.list", {"fleet": "support", "running": True})


def test_retryable_read_refusal_retains_safe_hint(monkeypatch):
    error = {"schema_version": 1, "command": "host.operator-stdio", "ok": False,
             "error": {"code": "conflict", "retryable": True, "hint": "PRIVATE"}}
    monkeypatch.setattr(remote, "_ssh", lambda *args: (4, wire(error)))
    with pytest.raises(CommandFailure) as exc:
        remote._exchange(HostTarget("mini"), "fleet.list", {"fleet": None}, IDENTITY)
    assert exc.value.error.retryable and exc.value.error.hint == "retry the same inventory read"


@pytest.mark.parametrize(("status", "code"), [(2, "release_mismatch"), (127, "unavailable"), (255, "unavailable")])
def test_launcher_exits_without_a_frame(monkeypatch, status, code):
    monkeypatch.setattr(remote, "_ssh", lambda *_: (status, b""))
    with pytest.raises(CommandFailure) as refused:
        remote._exchange(HostTarget("mini"), "identity", {}, None)
    assert refused.value.error.code == code


def test_ssh_hostname_does_not_classify_the_error(monkeypatch):
    real = subprocess.Popen

    def refused(argv, **options):
        script = "import sys; sys.stderr.write('ssh: Could not resolve hostname timeout: unknown host'); sys.exit(255)"
        return real([sys.executable, "-c", script], **options)

    monkeypatch.setattr(subprocess, "Popen", refused)
    with pytest.raises(CommandFailure) as failure:
        remote._exchange(HostTarget("timeout"), "identity", {}, None)
    assert failure.value.error.code == "unavailable"


def test_offline_route_diagnoses_missing_or_changed_approval_without_contact(channel, capsys):
    path = hosts_path()
    path.parent.mkdir(parents=True)
    for entry, status, reason in (("{}", 3, "host list"), ("{mini: {}}", 4, "no private approval")):
        path.write_text("external_hosts: " + entry)
        assert main(["--json", "--host", "mini", "fleet", "list"]) == status
        error = json.loads(capsys.readouterr().out)["error"]
        assert reason in error["hint"] and "host add mini" in error["hint"]
    assert not channel
    _add(capsys)
    path.write_text("external_hosts: {mini: {ssh: changed}}")
    assert main(["--json", "--host", "mini", "fleet", "list"]) == 4
    hint = json.loads(capsys.readouterr().out)["error"]["hint"]
    assert "no longer matches" in hint and "original route" in hint
    assert len(channel) == 1


@pytest.mark.parametrize(("status", "reply", "exit_code", "remedy"), [
    (2, b"", 7, "stable launcher"),
    (126, b"", 6, "--cli"),
    (127, b"", 6, "--cli"),
    (255, b"PRIVATE", 6, "SSH access"),
    (0, b'{"PRIVATE":', 6, "incomplete"),
    (0, b'{"schema_version":2}', 7, "stable launcher"),
    (4, wire({"schema_version": 1, "ok": False, "command": "host.operator-stdio",
              "error": {"code": "conflict", "message": "PRIVATE", "hint": "PRIVATE"}}),
     4, "operator account"),
])
def test_refusal_gives_same_local_advice_on_review_and_read(
        channel, capsys, monkeypatch, status, reply, exit_code, remedy):
    _add(capsys)
    files = (hosts_path(), remote._approval_path("mini"))
    before = [p.read_bytes() for p in files]
    monkeypatch.setattr(remote, "_ssh", lambda *_: (status, reply))
    monkeypatch.setattr(remote, "confirm", lambda _: pytest.fail("no verified preview"))
    refusal = _add(capsys, "--ssh", "other", code=exit_code)
    assert [p.read_bytes() for p in files] == before
    assert main(["--host", "mini", "bot", "list", "--json"]) == exit_code
    read = json.loads(capsys.readouterr().out)
    for result in (refusal, read):
        assert result["data"] == {}
        assert "PRIVATE" not in json.dumps(result)
        assert remedy in result["error"]["hint"]
    assert refusal["error"]["hint"] == read["error"]["hint"]


def test_no_operator_terminal_never_saves(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(remote, "_exchange", lambda *_: {"identity": IDENTITY, "operations": ["identity"]})
    assert "terminal" in _add(capsys, code=4)["error"]["hint"]
    assert not hosts_path().parent.exists()
