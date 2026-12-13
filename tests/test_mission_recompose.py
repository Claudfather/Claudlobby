"""The public mission workflow on a disposable installation with a stand-in user manager."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby.active_config import read_current_config
from tests.no_team_start import Case


def test_mission_grant_leaves_an_interrupted_team_start_intact(tmp_path, monkeypatch):
    from claudlobby import git_update
    from tests.test_update_addition import _computer, _stopped

    host = _computer(tmp_path, monkeypatch)
    record = _stopped(host, monkeypatch, "_write_team_file")
    assert git_update.unfinalized_addition(record)
    manifest = Path(next(iter(record["addition_scope"]["manifests"])))
    declaration = manifest.read_bytes()
    dispatches = list(host.dispatches)
    with git_update.UpdateStore(host.installation) as store:
        with pytest.raises(git_update.UpdateError, match="requires a new reviewed"):
            git_update._prepare_update_locked(
                store, target=host.target, mission_owner=True,
                reserve_mission=lambda: pytest.fail("a pending team start reached mission reservation"))
        assert store.load() == record
    assert manifest.read_bytes() == declaration and host.dispatches == dispatches


@pytest.mark.parametrize("carrier", ["cli", "owner", "connected"])
@pytest.mark.parametrize("target", [None, "bot:sample-manager", "bot:sample-worker", "team"])
def test_review_apply_and_reopen(tmp_path, monkeypatch, scratch_plane_env, capsys, carrier, target):
    from claudlobby import resources
    from claudlobby.__main__ import main
    from claudlobby.git_update import read_update
    from tests.test_config_staging import _fleet

    host = Case(tmp_path, monkeypatch)
    package = host.package(host.target)
    paths = _fleet(host.root, host.root / "local/sample", "sample", package)
    original = paths.fleet_yaml.read_bytes()
    worker = "sample-worker" if target else "engineer"
    original = original.replace(b"sample-worker:", worker.encode() + b":")
    names = {"sample-manager", worker}
    if target == "team":
        original = original.replace(b"fleet:\n", b"fleet:\n  mission: Check samples\n")
        affected = names
    else:
        name = target[4:] if target else worker
        member = b"    " + name.encode() + b":"
        original = original.replace(member, member + b"\n      mission: Check samples")
        affected = {name}
    paths.fleet_yaml.write_bytes(original)
    host.scope["manifests"] = [str(paths.fleet_yaml)]
    for key, val in scratch_plane_env(host.root).items():
        monkeypatch.setenv(key, str(val))
    host.start()
    first = read_update(host.installation)
    def instructions():
        return {name: (paths.bot_runtime(name) / "CLAUDE.md").read_bytes() for name in names}

    before = instructions()
    mission = "Review the sample results"
    get_resources = resources.get_resources
    monkeypatch.setattr(resources, "get_resources", lambda **kw: get_resources(**kw) if kw else package)

    def cli(action, *flags, success=True):
        capsys.readouterr()
        rc = main(["--fleet", "sample", "config", "mission", action, *flags, "--json"])
        result = json.loads(capsys.readouterr().out)
        assert result["command"] == "config.mission." + action
        assert (rc == 0) == result["ok"] == success, result
        return result["data"] if success else result["error"]

    def action(op, fields=None, *, success=True, selected=target):
        if op == "status":
            selected = None
        if carrier == "cli":
            flags = [part for key, value in (fields or {}).items()
                     for part in ("--" + key.replace("_", "-"), value)]
            if selected:
                flags += ["--team"] if selected == "team" else ["--bot", selected[4:]]
            return cli(op, *flags, success=success)
        body = {"room": "sample", **(fields or {})}
        if selected:
            body["target"] = selected
        route = "mission-" + op
        if carrier == "connected":
            response = post(gateway, route, body)
        else:
            response = gateway.client.post("/api/owner/actions/" + route, json=body, headers={
                "Origin": HOST, "X-Claudlobby-Owner": "1", "Cookie": COOKIE_NAME + "=" + session.token})
        assert response.status_code in ([200] if success else [403, 409]), response.text
        return response.json()

    if carrier != "cli":
        from claudlobby.operation_context import resolve_task_mutation_context
        from claudlobby.plane import owner_mission
        from claudlobby.plane.owner_browser import COOKIE_NAME
        from tests.test_message_write_cli import _human
        from tests.test_plane_owner_connected_actions_http import HOST, allow, connected_gateway, post
        from tests.test_plane_owner_workspace import OWNER

        _human(monkeypatch, host.installation)
        # The stand-in user manager supplies the enrolled browser process proof.
        monkeypatch.setattr(owner_mission, "enrolled_action_process", lambda root, pkg: root == host.root and pkg == package)
        ctx = resolve_task_mutation_context(root=host.root, fleet="sample", operator_alias="human:sample", package=package)
        gateway = connected_gateway(SimpleNamespace(root=host.root, package=package, access=host.access), ctx)
        session = host.access.open_session(OWNER)
        assert action("read", success=False)["state"] == "denied"
        grant = allow(gateway, "mission")

    assert action("read")["mission"] == "Check samples"
    if target:
        if carrier != "cli":
            action("read", selected=None, success=False)
        choices = action("read", selected=None if carrier == "cli" else "team")
        assert choices["target"] == "team"
        assert set(choices["targets"]) == {"team", "bot:sample-manager", "bot:sample-worker"}
    action("read", success=False, selected="bot:missing")
    preview = action("preview", {"mission": mission})
    assert preview["old"] == "Check samples" and preview["new"] == mission
    assert set(preview["restart_bots"]) == {"sample/" + name for name in names}
    assert set(preview["instruction_restart"]) == {"sample/" + name for name in affected}
    assert read_update(host.installation) == first
    assert paths.fleet_yaml.read_bytes() == original and instructions() == before
    paths.fleet_yaml.write_bytes(original + b"# a later edit\n")
    fields = {"mission": mission, "request_id": preview["request_id"], "review": preview["review"]}
    assert "edits" in action("recompose", fields, success=False)["message"]
    assert paths.fleet_yaml.read_bytes() == original + b"# a later edit\n"
    assert read_update(host.installation) == first
    paths.fleet_yaml.write_bytes(original)
    other = "bot:sample-manager" if target == "team" else "team"
    assert "changed" in action("recompose", fields, success=False, selected=other)["message"]
    assert read_update(host.installation) == first
    if carrier != "cli":
        host.access.revoke_mission(expected_owner=gateway.owner, fleet_uid=ctx.fleet_uid, expected_grant=grant)
        assert action("recompose", fields, success=False)["state"] == "denied"
        allow(gateway, "mission")
        assert "approval changed" in action("recompose", fields, success=False)["message"]
        assert read_update(host.installation) == first and paths.fleet_yaml.read_bytes() == original
        fresh = action("preview", {"mission": mission})
        fields.update(request_id=fresh["request_id"], review=fresh["review"])
    if carrier == "cli" and target == "bot:sample-manager":
        # A mission grant must never sweep up a local change on a different member.
        unselected = paths.bot_runtime(worker) / "CLAUDE.md"
        local = before[worker] + b"\nLocal draft\n"
        unselected.write_bytes(local)
        dispatches = list(host.dispatches)
        assert "local changes" in action("recompose", fields, success=False)["message"]
        assert host.dispatches == dispatches and paths.fleet_yaml.read_bytes() == original
        assert unselected.read_bytes() == local
        unselected.write_bytes(before[worker])
        fresh = action("preview", {"mission": mission})
        fields.update(request_id=fresh["request_id"], review=fresh["review"])
    request = fields["request_id"]
    result = action("recompose", fields)
    assert result["request_id"] == request and result["phase"] == "quiesce"
    assert paths.fleet_yaml.read_bytes() == original and instructions() == before
    if carrier == "owner":
        session = host.access.open_session(OWNER)
    host.run_job()
    completed = cli("status", "--request-id", request)
    assert completed["config_committed"] and not completed["failed_stage"] and not completed["health_errors"]
    assert action("status", {"request_id": request})["phase"] == "done"
    assert action("read")["mission"] == mission
    after = instructions()
    for name in affected:
        assert mission.encode() in after[name]
    assert {name for name in names if before[name] != after[name]} == affected
    assert completed.get("target") == target
    assert "another preview" in action("recompose", fields, success=False, selected=other)["message"]
    assert paths.fleet_yaml.read_bytes() == original.replace(b"Check samples", b'"Review the sample results"')
    assert read_current_config(host.root, installation=host.installation)["fleets"]["sample"]["fleet"].encode() == paths.fleet_yaml.read_bytes()
    assert action("recompose", fields)["phase"] == "done"
    assert "another preview" in action("recompose", {**fields, "mission": "Different text"}, success=False)["message"]
    assert host.dispatches.count(request) == 1
