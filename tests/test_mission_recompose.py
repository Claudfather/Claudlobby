"""The public mission workflow on a disposable installation with a stand-in user manager."""

import json
from pathlib import Path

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


@pytest.mark.parametrize("target", [None, "bot:sample-manager", "bot:sample-worker", "team"])
def test_review_apply_and_reopen(tmp_path, monkeypatch, scratch_plane_env, capsys, target):
    from claudlobby.standalone import resources
    from claudlobby.__main__ import main
    from claudlobby.git_update import read_update
    from tests.test_config_staging import _fleet

    monkeypatch.setenv("HOME", str(tmp_path))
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
        flags = [part for key, value in (fields or {}).items()
                 for part in ("--" + key.replace("_", "-"), value)]
        if selected and op != "status":
            flags += ["--team"] if selected == "team" else ["--bot", selected[4:]]
        return cli(op, *flags, success=success)

    assert action("read")["mission"] == "Check samples"
    if target:
        choices = action("read", selected=None)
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
    if target == "bot:sample-manager":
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
