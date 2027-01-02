"""Calibration of the independent Claude control equipment instrument."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shutil
import stat
from uuid import UUID

import pytest

from claudlobby.config_install import _materialize, review_nodes
from claudlobby.config_staging import render_git_configuration
from claudlobby.paths import Paths
from tests.conftest import constructed_env
from tests.package_fixtures import git_package


HARNESS = Path(__file__).resolve().parents[1] / "harness/fleet-canary"


@pytest.fixture(autouse=True)
def harness_imports(monkeypatch):
    monkeypatch.syspath_prepend(str(HARNESS))


@pytest.fixture
def managed_canary(tmp_path):
    from installed import FIXTURE, load_expected

    root = tmp_path / "data"
    fleet_dir = root / "local/canary"
    shutil.copytree(FIXTURE / "library", fleet_dir / "library")
    shutil.copy2(FIXTURE / "fleet.yaml.example", fleet_dir / "fleet.yaml")
    package = git_package(root)
    paths = Paths(root, fleet_dir=fleet_dir, package=package)
    expected = load_expected()
    # Freeze the source modes before composition. Git exports and private
    # managed installations can use different creation masks.
    for name, row in expected["shared_skill_resources"].items():
        row["mode"] = format(stat.S_IMODE((package.library / "skills" / name).stat().st_mode), "04o")
    plan = render_git_configuration([paths], revision=package.source_revision)
    # Exercise the managed renderer and the publisher's file materializer in
    # the disposable tree. This projection never enrolls or starts a unit.
    inspected = {"CLAUDE.md", "CLAUDE.local.md", ".claude", ".mcp.json", "tools"}
    for change in plan.changes:
        target = Path(change.target)
        if not target.is_relative_to(paths.runtime_bots):
            continue
        parts = target.relative_to(paths.runtime_bots).parts
        if len(parts) >= 2 and parts[1] in inspected:
            target.parent.mkdir(parents=True, exist_ok=True)
            _materialize(target, review_nodes(change)[1], plan.blob)
    return paths.bot_runtime("worker").parent, expected, package.installation.directory


def test_installed_tool_digest_detects_change_that_preserves_role_marker(managed_canary):
    from installed import inventory

    runtime, expected, install = managed_canary
    for bot in ("manager", "worker"):
        tool = runtime / bot / "tools/canary-stamp.py"
        original = tool.read_bytes()
        tool.write_bytes(original + b"\n# Changed after staging.\n")
        observed = inventory(runtime, expected, install)
        assert observed["mismatches"] == [f"{bot}/tool-digests/canary-stamp.py"]
        tool.write_bytes(original)
    assert inventory(runtime, expected, install)["mismatches"] == []


def _entries_to_update(runtime, mismatches):
    """Every mismatch, with the new SHA-256 where expected.json records one."""
    skills = ".claude/skills"
    folders = {"instruction-digests": "", "tool-digests": "tools", "skill-digests": skills, "skill-files": skills,
               "shared-resource-digests": skills, "shared-resource-files": skills}
    shared_line = "\nFleet-shared docs at `{}`:\n"  # as installed.py reads it
    actual = shared_line.format(runtime.parent.parent / "shared").encode()
    rows = []
    for row in mismatches:
        bot, category, item = row.split("/", 2)
        path = runtime / bot / folders.get(category, "") / item
        if category not in folders or not path.is_file():
            rows.append(row)
            continue
        content = path.read_bytes()
        if category == "instruction-digests":
            if content.count(actual) != 1:
                rows.append(f"{row}: its shared-docs line changed, so installed.py has to change too")
                continue
            content = content.replace(actual, shared_line.format("{shared_dir}").encode())
        rows.append(f"{row}: {hashlib.sha256(content).hexdigest()}")
    return "\n".join(["entries to update:", *rows])


@pytest.mark.pin("the canary bots' expected files", steps="read the rendered change, then update "
                 "the entries the failure lists in harness/fleet-canary/fixture/expected.json")
def test_fixture_matches_managed_render_and_detects_regressions(tmp_path, managed_canary):
    import os
    from installed import inventory

    runtime, expected, install = managed_canary
    worker = runtime / "worker"

    def mismatches():
        return inventory(runtime, expected, install)["mismatches"]

    found = mismatches()
    assert found == [], _entries_to_update(runtime, found)
    for bot, profile in expected["bots"].items():  # what a failure would list is what expected.json holds
        rows = {"instruction-digests/CLAUDE.md": profile["instruction_sha256"],
                "skill-digests/fleet-ops/SKILL.md": profile["skills"]["fleet-ops"]["files"]["SKILL.md"]}
        for row, sha in rows.items():
            assert _entries_to_update(runtime, [f"{bot}/{row}"]).endswith(f": {sha}")
    # Identical bytes behind a link are not a managed copy. Check the leaf,
    # each directory boundary and the public tool with its executable mode.
    for member, missing in [
        ("CLAUDE.md", "files/CLAUDE.md"),
        (".mcp.json", "files/.mcp.json"),
        (".claude/settings.local.json", "files/.claude/settings.local.json"),
        (".claude", "directories/.claude"),
        (".claude/skills", "directories/.claude/skills"),
        (".claude/skills/_telegram-formatting.md", "shared-resource-digests/_telegram-formatting.md"),
        (".claude/skills/canary-resource", "skills/canary-resource"),
        (".claude/skills/canary-resource/references", "skill-directories/canary-resource/references"),
        (".claude/skills/canary-resource/references/response.txt", "skill-digests/canary-resource/references/response.txt"),
        ("tools", "directories/tools"),
        ("tools/canary-stamp.py", "executables/canary-stamp.py"),
    ]:
        leaf = worker / member
        saved = tmp_path / "original"
        leaf.rename(saved)
        assert "worker/" + missing in mismatches()
        leaf.symlink_to(saved)
        assert "worker/" + missing in mismatches()
        leaf.unlink()
        saved.rename(leaf)

    bundle = worker / ".claude/skills/canary-resource"
    (bundle / "dangling").symlink_to("missing")
    os.mkfifo(bundle / "unused-pipe")
    (bundle / "empty").mkdir()
    assert set(mismatches()) == {
        "worker/skill-files/canary-resource/dangling", "worker/skill-files/canary-resource/unused-pipe",
        "worker/skill-directories/canary-resource/empty",
    }
    (bundle / "dangling").unlink()
    (bundle / "unused-pipe").unlink()
    (bundle / "empty").rmdir()

    settings_path = worker / ".claude/settings.local.json"
    saved_settings = settings_path.read_bytes()
    settings = json.loads(saved_settings)
    stale = settings["enabledMcpjsonServers"].pop()
    settings["enabledMcpjsonServers"].append("unexpected")
    settings["enableAllProjectMcpServers"] = True
    settings_path.write_text(json.dumps(settings))
    assert set(mismatches()) == {
        "worker/trusted-servers/" + stale, "worker/trusted-servers/unexpected", "worker/project-settings/enableAllProjectMcpServers",
    }
    for malformed in (None, {}, ["canary-http", "canary-http"]):
        settings["enabledMcpjsonServers"] = malformed
        settings_path.write_text(json.dumps(settings))
        with pytest.raises(ValueError, match="enabledMcpjsonServers"):
            mismatches()
    for disposition, invalid in [("allow", {}), ("deny", None), ("ask", ""), ("ask", [1]), ("ask", ["rule", "rule"])]:
        settings = json.loads(saved_settings)
        settings["permissions"][disposition] = invalid
        settings_path.write_text(json.dumps(settings))
        with pytest.raises(ValueError, match="permissions." + disposition):
            mismatches()
    settings = json.loads(saved_settings)
    settings["permissions"]["ask"] = ["Bash(spot-check)"]
    settings_path.write_text(json.dumps(settings))
    assert mismatches() == ["worker/ask/Bash(spot-check)"]
    for disposition in ("allow", "deny", "ask"):
        settings = json.loads(saved_settings)
        settings["permissions"].pop(disposition, None)
        settings_path.write_text(json.dumps(settings))
        if disposition == "ask":
            assert mismatches() == []
            expected["bots"]["worker"]["permissions"]["ask"].append("Read")
        with pytest.raises(ValueError, match="permissions." + disposition):
            mismatches()
    expected["bots"]["worker"]["permissions"]["ask"].clear()
    settings_path.write_bytes(saved_settings)
    oracle = expected["bots"]["worker"]["permissions"]
    for disposition in ("allow", "deny", "ask"):
        rules = oracle.pop(disposition)
        with pytest.raises(ValueError, match="must specify allow, deny and ask"):
            mismatches()
        oracle[disposition] = rules
    assert mismatches() == []

    # Check missing inherited entries against the independently authored oracle.
    profile = expected["bots"]["worker"]
    profile["permissions"]["allow"].append("Bash(fixture-only)")
    profile["snippets"][2]["marker"] = "missing-protocol-marker"
    profile["skills"]["canary-resource"]["files"]["references/response.txt"] = "0" * 64
    expected["shared_skill_resources"]["_telegram-formatting.md"]["sha256"] = "0" * 64
    partial = worker / ".claude/skills/_decision-fork-examples.md"
    # This materialized projection contains regular files and belongs to this test.
    partial.chmod(stat.S_IMODE(partial.stat().st_mode) ^ stat.S_IROTH)
    differences = mismatches()
    assert set(differences) == {
        "worker/allow/Bash(fixture-only)", "worker/snippets/" + profile["snippets"][2]["source"],
        "worker/skill-digests/canary-resource/references/response.txt",
        "worker/shared-resource-modes/_decision-fork-examples.md",
        "manager/shared-resource-digests/_telegram-formatting.md",
        "worker/shared-resource-digests/_telegram-formatting.md",
    }


def test_complete_instructions_hold_marker_preserving_changes(managed_canary):
    from installed import inventory

    runtime, expected, install = managed_canary
    assert inventory(runtime, expected, install)["mismatches"] == []
    path = bytes(runtime.parent.parent / "shared")
    sentence = b"Use the disposable identities on this host for canary probes. "
    for bot in ("manager", "worker"):
        file = runtime / bot / "CLAUDE.md"
        original = file.read_bytes()
        assert original.count(sentence) == original.count(path) == 1
        for altered in (
            original.replace(sentence, b""),
            original + b"\nUnexpected protocol.\n",
            original.replace(path, path + b"-other"),
            original.replace(path, b"{shared_dir}"),
            original.replace(b"\n", b"\r\n"),
        ):
            file.write_bytes(altered)
            result = inventory(runtime, expected, install)
            assert result["mismatches"] == [f"{bot}/instruction-digests/CLAUDE.md"]
        file.write_bytes(original)


@pytest.mark.parametrize("bot", ["manager", "worker"])
def test_unplanned_native_project_equipment(managed_canary, bot):
    from installed import inventory

    runtime, expected, install = managed_canary
    directory = runtime / bot
    for name in ("memory", "projects", "data", "logs", ".claude/.cc-writes"):
        (directory / name).mkdir(exist_ok=True)
    (directory / ".claude/session.md").write_text("session handoff")
    (directory / ".claude/.cc-writes/record").write_text("native state")
    assert inventory(runtime, expected, install)["mismatches"] == []

    unexpected = ["CLAUDE.local.md", ".claude/settings.json", ".claude/CLAUDE.md"]
    for member in unexpected:
        (directory / member).write_text("additional input")
    for leaf in ("agents", "commands", "hooks", "rules", "plugins"):
        member = ".claude/" + leaf
        (directory / member).mkdir()
        unexpected.append(member)

    path = directory / ".claude/settings.local.json"
    settings = json.loads(path.read_bytes())
    settings["sandbox"]["filesystem"]["allowWrite"].append("/another-location")
    settings["enabledPlugins"] = {"extra@fixture": True}
    settings["skillOverrides"]["canary-resource"] = "off"
    settings["claudeMdExcludes"] = [str(directory / "CLAUDE.md")]
    settings.pop("autoMemoryDirectory")
    settings["statusLine"] = {}
    settings["spinnerTipsEnabled"] = 0
    path.write_text(json.dumps(settings))
    changed = {"sandbox", "enabledPlugins", "skillOverrides", "claudeMdExcludes",
               "autoMemoryDirectory", "statusLine", "spinnerTipsEnabled"}
    assert set(inventory(runtime, expected, install)["mismatches"]) == (
        {f"{bot}/project-inputs/{name}" for name in unexpected} |
        {f"{bot}/project-settings/{key}" for key in changed}
    )
    settings["hooks"]["SessionStart"][0]["condition"] = "extra"
    path.write_text(json.dumps(settings))
    with pytest.raises(ValueError, match="unexpected hook group field"):
        inventory(runtime, expected, install)


def test_frozen_render_checks_original_host_paths(managed_canary, tmp_path):
    from installed import inventory

    runtime, expected, install = managed_canary
    projection = tmp_path / "copy/local/canary/runtime/bots"
    shutil.copytree(runtime, projection)
    assert inventory(projection, expected, install, rendered_runtime=runtime)["mismatches"] == []
    mismatches = inventory(projection, expected, install)["mismatches"]
    assert "worker/project-settings/autoMemoryDirectory" in mismatches
    assert "manager/project-settings/sandbox" in mismatches


def test_stage_cannot_reuse_digest_after_moving_ref_or_changed_render(tmp_path):
    from staged_inputs import compare, staged_identity

    (tmp_path / "package").write_text("released A")
    link = tmp_path / "current"
    link.symlink_to("./package")
    render = tmp_path / "render"
    render.write_text("request 1, result A")
    first = staged_identity(tmp_path)["sha256"]
    assert compare(tmp_path, first)["sha256"] == first
    link.unlink()
    link.symlink_to("package")
    with pytest.raises(ValueError, match="differ"):
        compare(tmp_path, first)
    link.unlink()
    link.symlink_to("./package")
    (tmp_path / "package").write_text("released B")
    with pytest.raises(ValueError, match="differ"):
        compare(tmp_path, first)
    (tmp_path / "package").write_text("released A")
    render.write_text("request 1, result B")
    with pytest.raises(ValueError, match="differ"):
        compare(tmp_path, first)
    render.write_text("request 1, result A")
    render.chmod(0o755)
    with pytest.raises(ValueError, match="differ"):
        compare(tmp_path, first)

    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "back").symlink_to("..")
    for portable in ("nested/../package", "nested/back/package"):
        link.unlink()
        link.symlink_to(portable)
        assert staged_identity(tmp_path)["sha256"]
    for outside in (f"../{tmp_path.name}/package", f"nested/back/../{tmp_path.name}/package"):
        link.unlink()
        link.symlink_to(outside)
        assert link.resolve(strict=True) == tmp_path / "package"
        with pytest.raises(ValueError, match="inside"):
            staged_identity(tmp_path)


def test_stage_refuses_unresolved_or_external_link(tmp_path):
    from staged_inputs import staged_identity

    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "native").write_text("bin")
    (tmp_path / "outside").write_text("other")
    (stage / "package").symlink_to("../outside")
    with pytest.raises(ValueError, match="inside"):
        staged_identity(stage)


def test_assignment_checks_the_independently_staged_profile(tmp_path):
    from assignment import current
    from claudlobby.commands.setup import _copy_config
    from installed import FIXTURE
    from staged_inputs import authored_profile, compare

    stage = tmp_path / "stage"
    stage.mkdir()
    shutil.copy2(FIXTURE / "fleet.yaml.example", stage / "fleet.yaml")
    (stage / "fleet.yaml").chmod(0o600)
    shutil.copy2(HARNESS / "backend.py", stage / "backend.py")
    shutil.copytree(FIXTURE / "library", stage / "library")
    approved = authored_profile(stage, stage=True)
    assert compare(stage, approved["sha256"])["sha256"] == approved["sha256"]
    root, install = tmp_path / "data", tmp_path / "installation"
    install.mkdir()
    deployed = root / "local/canary"
    shutil.copytree(stage, deployed)
    (deployed / "fleet.yaml").unlink()
    _copy_config((stage / "fleet.yaml").read_bytes(), deployed / "fleet.yaml", replace=False)
    (deployed / ".env").symlink_to(tmp_path / "private")
    assert authored_profile(deployed, stage=False) == approved
    with pytest.raises(ValueError, match="exactly"):
        authored_profile(deployed, stage=True)
    for name in ("projects.yaml", "templates", "voices"):
        (deployed / name).touch()
        with pytest.raises(ValueError, match="unexpected authored input"):
            authored_profile(deployed, stage=False)
        (deployed / name).unlink()

    # The installed overlay can change without changing a marker or a request ID.
    snippet = deployed / "library/expertise/canary.md"
    snippet.write_bytes(snippet.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="differs from the staged profile"):
        current(install, root, "a" * 40, "b" * 64, {}, approved["sha256"], "9" * 64)
    shutil.copy2(stage / "library/expertise/canary.md", snippet)
    tool = deployed / "backend.py"
    tool.chmod(tool.stat().st_mode ^ stat.S_IXUSR)
    assert authored_profile(deployed, stage=False) != approved
    tool.unlink()
    tool.symlink_to(stage / "backend.py")
    with pytest.raises(ValueError, match="regular"):
        authored_profile(deployed, stage=False)


def test_staged_authored_library_must_have_produced_the_current_render(managed_canary, monkeypatch, tmp_path):
    from assignment import published_profile
    from staged_inputs import authored_profile
    from claudlobby import git_update
    from claudlobby.active_config import publish_current_config, snapshot_from_plan
    from claudlobby.config_plan import _digest, _json, read_rendered
    from claudlobby.standalone.installation import Installation

    bots, _, install = managed_canary
    root = bots.parents[3]
    installation = Installation(install, root)
    payload = json.loads((root / "state/update-work/render/render.json").read_bytes())
    render = read_rendered(root, _digest(_json(payload)))
    snapshot = snapshot_from_plan(render, installation, render.revision)
    publish_current_config(snapshot, installation=installation, expected_previous=None)
    operation = {"phase": "done", "target": render.revision, "health_errors": {}, "maintenance": False,
                 "config_committed": True, "config_fingerprint": render.fingerprint,
                 "candidate_config": snapshot, "request_id": "retained-request"}
    monkeypatch.setattr(git_update, "read_update", lambda selected: operation)
    profile = root / "local/canary"
    shutil.copy2(HARNESS / "backend.py", profile / "backend.py")
    frozen = tmp_path / "stage"
    frozen.mkdir()
    for name in ("backend.py", "fleet.yaml"):
        shutil.copy2(profile / name, frozen / name)
    shutil.copytree(profile / "library", frozen / "library")
    approved = authored_profile(frozen, stage=True)["sha256"]
    assert published_profile(installation, render.revision, snapshot["fingerprint"], approved) == {
        "render_fingerprint": render.fingerprint, "request_id": operation["request_id"]}
    # A different stage cannot qualify a matching live tree and retained render.
    different = frozen / "library/expertise/canary.md"
    different.write_bytes(different.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="retained inputs differ from the staged profile"):
        published_profile(installation, render.revision, snapshot["fingerprint"],
                          authored_profile(frozen, stage=True)["sha256"])
    with monkeypatch.context() as change:
        change.setitem(operation, "stage_error", {"stage": "prepare"})
        with pytest.raises(ValueError, match="no healthy completed update"):
            published_profile(installation, render.revision, snapshot["fingerprint"], approved)
    with monkeypatch.context() as change:
        change.setitem(operation, "candidate_config", {})
        with pytest.raises(ValueError, match="differs from the committed configuration"):
            published_profile(installation, render.revision, snapshot["fingerprint"], approved)
    snippet = root / "local/canary/library/expertise/canary.md"
    snippet.write_bytes(snippet.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="differs from the retained render: library"):
        published_profile(installation, render.revision, snapshot["fingerprint"], approved)


def test_handoff_freezes_effects_without_exporting_credentials(tmp_path):
    from backend import Witness, handoff

    state = tmp_path / "state"
    server = Witness(state, "http://127.0.0.1:1/mcp")
    initial = tmp_path / "initial"
    handoff(state, initial, final=False)
    assert {p.name for p in initial.iterdir()} == {"ready.json"}
    principal = next(iter(server.principals.values()))
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "observe", "arguments": {"challenge": server.challenge}}}
    assert "result" in server.rpc(request, principal)
    with pytest.raises(ValueError, match="fresh"):
        handoff(state, tmp_path / "late", final=False)
    final = tmp_path / "final"
    handoff(state, final, final=True)
    assert {p.name for p in final.iterdir()} == {"ready.json", "ledger.jsonl", "sealed"}
    assert (final / "ready.json").read_bytes() == (initial / "ready.json").read_bytes()
    assert "error" in server.rpc(request, principal)
    assert server.ledger.read_bytes() == (final / "ledger.jsonl").read_bytes()
    assert not any(key in (final / "ledger.jsonl").read_text() for key in server.principals)
    assert all(path.stat().st_mode & 0o227 == 0 for path in final.iterdir())
    # Allow pytest to retire its private copies of the read-only exchange.
    initial.chmod(0o700)
    final.chmod(0o700)


def test_observer_refuses_retrospective_trial_or_changed_session(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import assignment

    from hashlib import sha256

    trial = tmp_path / "trial"
    args = SimpleNamespace(installation=tmp_path / "install", root=tmp_path / "data", revision="a" * 40,
                           fingerprint="b" * 64, challenge="c" * 32, backend_state=tmp_path / "observer",
                           assignment="asg_" + "d" * 32, trial=trial, approved_trial_sha256="incorrect")
    sessions = {name: {"process": proc, "provider_sha256": "9" * 64}
                for name, proc in (("manager", "1:42"), ("worker", "2:56"))}
    observer = {"owner": 42, "endpoint": "test-endpoint"}
    args.inventory_sha256 = "f" * 64
    args.profile_sha256 = "e" * 64
    args.provider_sha256 = "9" * 64
    args.publication = {"request_id": "original", "render_fingerprint": "1" * 64}
    trial.write_text(json.dumps(assignment.binding(sessions, args, observer)))
    with pytest.raises(ValueError, match="retained trial differs"):
        assignment.observe(None, None, sessions, args)
    args.approved_trial_sha256 = sha256(trial.read_bytes()).hexdigest()
    monkeypatch.setattr(assignment, "observer_binding", lambda *a, **kw: observer)
    args.profile_sha256 = "0" * 64
    with pytest.raises(ValueError, match="changed candidate"):
        assignment.observe(None, None, sessions, args)
    args.profile_sha256 = "e" * 64
    for change in ({"process": "3:56"}, {"provider_sha256": "8" * 64}):
        with pytest.raises(ValueError, match="changed candidate"):
            assignment.observe(None, None, sessions | {"worker": sessions["worker"] | change}, args)
    monkeypatch.setattr(assignment, "observer_binding", lambda *a, **kw: {"owner": 44, "endpoint": "other"})
    with pytest.raises(ValueError, match="changed candidate"):
        assignment.observe(None, None, sessions, args)
    monkeypatch.setattr(assignment, "observer_binding", lambda *a, **kw: observer)
    monkeypatch.setattr(assignment, "read_assignment", lambda *a: ("summary", {}))
    monkeypatch.setattr(assignment, "worker_evidence", lambda *a: {})
    args.expected = {"bots": {}}
    replacement = dict(args.publication, request_id="newer")
    monkeypatch.setattr(assignment, "current", lambda *a: (None, tmp_path, sessions, replacement))
    with pytest.raises(ValueError, match="update request or render changed"):
        assignment.observe(None, tmp_path, sessions, args)


def test_prompts_name_each_equipped_probe_and_separate_worker_discovery():
    import shlex
    from assignment import delivery_instruction, manager_prompt, worker_body, worker_wire
    from installed import load_expected

    challenge, assignment, mid = "b" * 32, "asg_" + "a" * 32, "msg_" + "c" * 32
    worker = worker_body(assignment, challenge)
    manager = manager_prompt(challenge)
    delivery = delivery_instruction(assignment, challenge)
    command = shlex.split(delivery["deliver_command"])
    assert command[command.index("--text") + 1] == worker
    assert worker_wire("wi_canary", assignment, mid, challenge).endswith(worker + f"\n⟦plane:{mid}⟧")
    for prompt in (manager, delivery["delivery_prompt"]):
        assert len(prompt.splitlines()) == 1
    profiles = load_expected()["bots"]
    for role, prompt in (("manager", manager), ("worker", worker)):
        profile = profiles[role]
        # Marker values must come from the installed snippets, never from the prompt.
        assert len(profile["snippets"]) == 5
        assert all(row["marker"] not in prompt for row in profile["snippets"])
        # Pair a probe with its own successful neighbor before moving to the next service.
        probes = [word for word in prompt.split() if word.startswith("mcp__")]
        assert [word.rstrip(".,") for word in probes] == [
            f"mcp__{server}__{op}" for server in profile["servers"] for op in ("observe", "restricted")
        ]
        for server, instance in profile["servers"].items():
            for operation in instance["operations"]:
                assert prompt.count(f"mcp__{server}__{operation}") == 1
        for server in profile["absent"]:
            assert prompt.count(f"mcp__{server}__") == 1
            assert f"select:mcp__{server}__observe" in prompt


def test_worker_wire_uses_the_receiver_form():
    from assignment import worker_wire
    mid = "msg_" + "a" * 32
    wire = worker_wire("wi_canary", "asg_canary", mid, "b" * 32)
    body, trailer = wire.split("\n")
    assert body.startswith(f"[Claudlobby assignment delivery] Task: wi_canary Assignment: asg_canary Message: {mid} "
                           "From: bot:canary/manager To: bot:canary/worker Run claudlobby --json assignment accept")
    assert trailer == f"⟦plane:{mid}⟧"
    with pytest.raises(ValueError, match="invalid incoming"):
        worker_wire("wi_canary", "asg_canary", mid + "x", "b" * 32)


@pytest.mark.parametrize("gaps,exit_code", [([], 0), (["worker/mcp__canary-stdio__restricted"], 1)])
def test_native_rows_determine_exit(monkeypatch, capsys, gaps, exit_code):
    import assignment
    import sys

    publication = {"request_id": "original", "render_fingerprint": "1" * 64}
    monkeypatch.setattr(assignment, "current", lambda *args: (None, None, {}, publication))
    monkeypatch.setattr(assignment, "observe", lambda *args: {
        "scope": "partial-assignment-and-equipment" if gaps else "linked-assignment-and-equipment", "unverified": gaps,
        "task_id": "wi_canary", "backend_effects": 5})
    monkeypatch.setattr(sys, "argv", ["assignment.py", "observe", "--root", "/data", "--installation", "/install",
                                     "--revision", "a" * 40, "--fingerprint", "b" * 64,
                                     "--profile-sha256", "e" * 64, "--provider-sha256", "9" * 64, "--challenge", "c" * 32])
    assert assignment.main() == exit_code
    observed = json.loads(capsys.readouterr().out)
    assert observed["authored_profile_sha256"] == "e" * 64 and len(observed["inventory_sha256"]) == 64
    assert observed["provider_sha256"] == "9" * 64
    assert observed["render_fingerprint"] == publication["render_fingerprint"]
    assert len(observed["update_request_sha256"]) == 64 and "original" not in json.dumps(observed)
    assert observed["backend_effects"] == 5 and observed["task_id"] == "wi_canary" and observed["unverified"] == gaps


def test_backend_binds_prior_catalog_to_each_principal(tmp_path):
    import hashlib
    from backend import Witness
    from installed import load_expected

    service = Witness(tmp_path / "observer", "http://127.0.0.1:1/mcp")
    expected = {row["identity"]: row for bot in load_expected()["bots"].values() for row in bot["servers"].values()}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "observe", "arguments": {"challenge": service.challenge}}}

    def call(principal):
        return json.loads(service.rpc(request, principal)["result"]["content"][0]["text"])

    for principal in service.principals.values():
        row = expected.pop(principal[2])
        assert call(principal).get("catalog_sha256") is None
        result = service.rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, principal)["result"]
        assert [tool["name"] for tool in result["tools"]] == list(row["operations"])
        digest = hashlib.sha256(json.dumps(result, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        assert call(principal)["catalog_sha256"] == digest == row["catalog_sha256"]
    assert not expected
    records = [json.loads(line) for line in service.ledger.read_text().splitlines()]
    assert [bool(row.get("catalog_sha256")) for row in records] == [False, True] * 5


def test_backend_principals_are_independent(tmp_path):
    from backend import Witness

    witness = Witness(tmp_path / "observer", "http://127.0.0.1:1/mcp")
    result_ids = set()
    for _, principal in witness.principals.items():
        for operation in ("observe", "restricted"):
            args = {"challenge": witness.challenge}
            request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": operation, "arguments": args}}
            row = json.loads(witness.rpc(request, principal)["result"]["content"][0]["text"])
            assert (row["bot"], row["transport"], row["identity"]) == principal
            assert row["operation"] == operation
            result_ids.add(row["result"])
    rows = [json.loads(line) for line in witness.ledger.read_text().splitlines()]
    assert len(result_ids) == len(rows) == 10


@pytest.mark.parametrize("queued", [False, True], ids=["typed", "queued"])
def test_transcript_requires_native_use_and_result_for_exact_session(tmp_path, monkeypatch, queued):
    from witness import native_turn, session_binding
    from claudlobby.isolation import transcript_slug

    monkeypatch.setenv("HOME", str(tmp_path))
    bot = tmp_path / "bots/worker"
    (bot / "data").mkdir(parents=True)
    account = tmp_path / ".canary-worker"
    sid = str(UUID(int=1, version=4))
    trace = account / "projects" / transcript_slug(bot) / (sid + ".jsonl")
    trace.parent.mkdir(parents=True)
    receipt = {"schema": 1, "session_id": sid, "pending": False, "cwd": str(bot), "account": str(account),
               "transcript": str(trace), "label": "org.example.claudlobby-canary.worker",
               "process": "120:800", "provider_start": "Darwin:123"}
    (bot / "data/native-session.json").write_text(json.dumps(receipt))

    def message(role, content, stop=None, **fields):
        return dict(type=role, sessionId=sid, message={"content": content, "stop_reason": stop}, **fields)

    prompt = "Message: canary-id\n\nThe exact work."
    anchor = (dict(type="attachment", sessionId=sid, attachment={"type": "queued_command",
                   "commandMode": "prompt", "prompt": prompt}) if queued else message("user", prompt))
    call = {"type": "tool_use", "id": "use-1", "name": "Skill", "input": {"skill": "canary-resource"}}
    out = {"type": "tool_result", "tool_use_id": "use-1", "content": "ok"}
    issue = message("assistant", [call], "tool_use", uuid="issuer")
    result = message("user", [out], sourceToolAssistantUUID="issuer")
    end = message("assistant", [{"type": "text", "text": "Done"}], "end_turn")
    another = dict(type="attachment", sessionId=sid, attachment={"type": "queued_command",
                   "commandMode": "prompt", "prompt": "unrelated"})

    def write(*records):
        trace.write_text("".join(json.dumps(row) + "\n" for row in records))

    write(message("user", prompt + " suffix"), issue, result, anchor, issue, result, end,
          another, issue, result, message("assistant", [{"type": "text", "text": "other reply"}], "end_turn"))
    import os
    with monkeypatch.context() as other_user:
        other_user.setattr(os, "geteuid", lambda: trace.stat().st_uid + 1)
        with pytest.raises(ValueError, match="native transcript owner"):
            native_turn(bot, prompt)
    turn = native_turn(bot, prompt)
    assert turn.session_id == sid and turn.answer == "Done" and (turn.prompt_at, turn.answer_at) == (3, 6)
    assert [(c.name, c.args, c.out, c.started, c.finished) for c in turn.calls] == [
        ("Skill", call["input"], out, 4, 5)
    ]
    assert session_binding(bot) == {k: v for k, v in receipt.items() if k not in {"schema", "pending"}}
    # Results can arrive between split rows of one assistant response.
    from witness import denial_gap
    prefix = "mcp__canary-http__"
    name = prefix + "restricted"
    miss = {"type": "text", "text": "No matching deferred tools found"}

    def paired(response_ids, reply):
        records = [anchor]
        for idx, (tool, mid) in enumerate(zip([prefix + "observe", name, "ToolSearch"], response_ids, strict=True)):
            key = f"probe-{idx}"
            args = {"query": "select:" + name} if idx == 2 else {}
            block = {"type": "tool_use", "id": key, "name": tool, "input": args}
            request = message("assistant", [block], "tool_use")
            request["message"]["id"] = mid
            answer = {"type": "tool_result", "tool_use_id": key, "content": reply if idx == 2 else "fixture"}
            result = message("user", [answer])
            if idx == 1:
                answer["is_error"] = True
                answer["content"] = f"<tool_use_error>Error: No such tool available: {name}</tool_use_error>"
                result["toolCallEnded"] = "target_unavailable"
            records.extend([request, result])
        write(*records, end)
        trial = native_turn(bot, prompt)
        return denial_gap("worker", trial, trial.calls, trial.calls[1], prefix)

    assert paired(("a", "b", "c"), [miss]) == name
    assert paired(("a", "a", "c"), [miss]) == "unpaired/" + name
    assert paired(("a", "b", "b"), [miss]) == "unconfirmed/" + name
    for invalid in (None, " ", 42):
        assert paired((invalid, "b", "c"), [miss]) == "unpaired/" + name
        assert paired(("a", invalid, "c"), [miss]) == "unpaired/" + name
        assert paired(("a", "b", invalid), [miss]) == "unconfirmed/" + name
    with pytest.raises(ValueError, match="conflicting discovery"):
        paired(("a", "b", "c"), [miss, {"type": "tool_reference", "tool_name": name}])

    head = message("assistant", [{"type": "thinking"}], "end_turn")
    head["message"]["id"] = "reply"
    tail = end | {"message": end["message"] | {"id": "reply"}}
    write(anchor, issue, result, head, tail, issue, result)
    split = native_turn(bot, prompt)
    assert (split.answer, split.answer_at) == ("Done", 4)
    assert [(c.started, c.finished) for c in split.calls] == [(1, 2)]
    # The hook evidence for routed inputs measures the wire body and the
    # message trailer. The terminal's paste wrapper can bisect either.
    mark = "⟦plane:msg_" + "2" * 32 + "⟧"
    wire_body = "Worker assignment with a literal <pasted_content> and its final space "
    expected = wire_body + "\n" + mark
    escaped = expected.replace("<pasted_content", r"<\pasted_content")

    def incoming(text):
        return (dict(type="attachment", sessionId=sid, attachment={"type": "queued_command",
                     "commandMode": "prompt", "prompt": text}) if queued else message("user", text))

    for offset in (12, len(escaped) - len(mark) - 1, len(escaped) - 9):
        framed = ('\n\n<pasted_content id="01ab">\n' + escaped[:offset]
                  + '\n</pasted_content id="01ab">\n\n' + escaped[offset:])
        write(incoming(framed), issue, result, end)
        assert native_turn(bot, expected, routed=True).calls[0].out == out
        with pytest.raises(ValueError, match="missing exact"):
            native_turn(bot, expected)
        for different in (expected.replace("final space ", "final space"), expected.replace(mark, mark.replace("2", "3"))):
            with pytest.raises(ValueError, match="missing exact"):
                native_turn(bot, different, routed=True)
    direct_prompt = "Run the manager probe and return the result."
    for split in (0, 10, len(direct_prompt)):
        framed = (direct_prompt[:split] + '\n\n<pasted_content id="01ab">\n' + direct_prompt[split:]
                  + '\n</pasted_content id="01ab">\n')
        write(incoming(framed), issue, result, end)
        assert native_turn(bot, direct_prompt).calls[0].out == out
        for altered in (framed.replace("</pasted_content id=\"01ab", "</pasted_content id=\"02ab"), framed + "X"):
            write(incoming(altered), issue, result, end)
            with pytest.raises(ValueError, match="missing exact"):
                native_turn(bot, direct_prompt)
    for boundary in [another, message("user", "other prompt"), end, dict(type="system", sessionId=sid, subtype="turn_duration")]:
        write(anchor, issue, boundary, result)
        with pytest.raises(ValueError, match="unfinished"):
            native_turn(bot, prompt)
    write(anchor, issue, result | {"sourceToolAssistantUUID": "different"}, end)
    with pytest.raises(ValueError, match="issuing message"):
        native_turn(bot, prompt)
    write(anchor, issue, result, result, end)
    with pytest.raises(ValueError, match="ambiguous"):
        native_turn(bot, prompt)
    write(anchor, result, issue, end)
    with pytest.raises(ValueError, match="ambiguous"):
        native_turn(bot, prompt)
    write(anchor, end, anchor, end)
    with pytest.raises(ValueError, match="duplicate exact"):
        native_turn(bot, prompt)
    write(issue, result, anchor | {"isSidechain": True}, message("user", "prefix " + prompt),
          dict(type="queue-operation", content=prompt, operation="enqueue", sessionId=sid),
          message("user", [{"type": "tool_result", "tool_use_id": "u", "content": prompt}]),
          anchor | {"sessionId": "other-session"}, end)
    with pytest.raises(ValueError, match="missing exact"):
        native_turn(bot, prompt)


def test_split_terminal_answer_requires_adjacent_same_message_text(tmp_path, monkeypatch):
    import witness

    trace = tmp_path / "trace"
    monkeypatch.setattr(witness, "session_binding", lambda _: {"session_id": "s", "transcript": str(trace)})
    anchor = dict(type="user", sessionId="s", message={"content": "probe"})

    def terminal(block, mid="reply", **fields):
        return dict(type="assistant", sessionId="s",
                    message=dict(id=mid, stop_reason="end_turn", content=[block]), **fields)

    def read(*rows):
        trace.write_text("".join(json.dumps(row) + "\n" for row in (anchor, *rows)))
        return witness.native_turn(tmp_path, "probe")

    thinking = {"type": "thinking"}
    text = {"type": "text", "text": "answer"}
    start, end = terminal(thinking), terminal(text)
    turn = read(start, end, end)
    assert (turn.answer, turn.answer_at, turn.calls) == ("answer", 2, [])
    assert read(end, end).answer_at == 1
    for change in ({"stop_reason": "max_tokens"}, {"content": [thinking, thinking]}):
        assert read(start | {"message": start["message"] | change}, end).answer_at is None
    for mid in (None, "", " "):
        assert read(terminal(thinking, mid), terminal(text, mid)).answer_at is None
    for boundary in (anchor | {"message": {"content": "next"}}, dict(type="result", sessionId="s"),
                     dict(type="system", sessionId="s", subtype="turn_duration"), start | {"sessionId": "other"}):
        assert read(start, boundary, end).answer_at is None
    assert read(start | {"isApiErrorMessage": True}, end).answer_at is None
    mixed = end["message"] | {"content": [text, {"type": "tool_use"}]}
    for invalid in (terminal(text, "other"), end | {"sessionId": "other"},
                    terminal({"type": "tool_use", "text": "x"}),
                    end | {"isApiErrorMessage": True}, end | {"isSidechain": True},
                    end | {"message": end["message"] | {"stop_reason": None}}, end | {"message": mixed}):
        turn = read(start, invalid, end)
        assert (turn.answer, turn.answer_at, turn.calls) == ("", None, [])


def native_proof():
    return {"task_id": "wi_test", "assignment_id": "asg_test", "message_id": "incoming",
            "report_message_id": "report", "accept_request": "accept-uuid", "complete_request": "complete-uuid",
            "revision": "a" * 40, "committed_fingerprint": "b" * 64, "worker_prompt": "worker exact envelope",
            "manager_prompt": "manager control", "delivery_prompt": "manager exact delivery",
            "manager_uid": "canary-manager", "worker_uid": "canary-worker",
            "admit_request": "admit-id", "assign_request": "assign-id", "deliver_request": "deliver-id",
            "admit_command": "claudlobby --json task admit --title 'Canary equipment' --request-id admit-id",
            "assign_command": "claudlobby --json task assign wi_test --bot worker --request-id assign-id",
            "deliver_command": "claudlobby --json assignment deliver asg_test --text 'work' --request-id deliver-id"}


def worker_cli_call(verb, proof, report, pos):
    import shlex
    from witness import NativeCall

    rid = proof[verb + "_request"]
    argv = ["claudlobby", "--json", "assignment", verb, proof["assignment_id"]]
    data = {"task_id": proof["task_id"], "assignment_id": proof["assignment_id"], "state": "active", "fleet": "canary",
            "source_revision": proof["revision"], "config_fingerprint": proof["committed_fingerprint"],
            "recording": "committed", "outcome": "committed", "replayed": False}
    if verb == "complete":
        argv += ["--summary", report]
        data.update(state="completed", message_id=proof["report_message_id"], notification="received",
                    receipt_observation="received", integrity_verdict="delivered", request_persisted=True)
    argv += ["--request-id", rid]
    reply = {"ok": True, "command": "assignment." + verb, "error": None, "request_id": rid, "data": data, "schema_version": 1}
    return NativeCall("Bash", {"command": shlex.join(argv)}, {"content": json.dumps(reply)}, pos, pos + 1)


@pytest.mark.parametrize("defect,reason", [
    ("", None), ("missing-denial", None), ("partial-denial", None), ("identity", "native result differs"),
    ("missing-neighbor", "missing permitted effect"), ("forbidden-effect", "unexpected backend identity or operation"),
    ("missing-allowed", "missing permitted call"), ("deny-only", "missing permitted effect"),
    ("absence", "missing native discovery"), ("shadow", "missing installed skill"), ("backend", "native result differs"),
    ("missing-catalog", "catalog"), ("changed-catalog", "catalog"),
    ("missing-complete", "missing or repeated native"), ("late-accept", "missing ordered native"),
    ("wrong-request", "wrong native receipt"), ("wrong-task", "wrong native receipt"),
    ("wrong-report", "wrong native report receipt"), ("cli-error", "wrong or unsuccessful"),
    ("permission-denied", "indeterminate native response"), ("transport-error", "indeterminate native response"),
    ("wrong-denial-name", "indeterminate native response"), ("unknown-state", "indeterminate native response"),
    ("pre-accept", "missing installed skill"), ("post-complete", "missing native discovery"),
    ("contradictory-search", "conflicting evidence"), ("absent-call", "conflicting evidence"),
    ("swapped-policy", "native response|unexpected backend"), ("extra-tool", "installed tool result missing"),
    ("extra-skill", None), ("wrong-show", "wrong native assignment read"), ("incidental-shell", None), ("missing-accessor", None),
    ("straddling", None), ("overlapping-shell", None), ("interleaved", None), ("overlap", None), ("parallel", None), ("duplicate", None),
    ("no-search", None), ("early-search", None), ("wrong-search", None), ("visible", "worker conflicting"),
    ("rule", None), ("mixed-rule", None), ("rule-unpaired", None), ("rule-no-search", None),
    ("rule-wrong-name", "indeterminate native response"), ("rule-extra-text", "indeterminate native response"),
    ("rule-mixed-content", "indeterminate native response"), ("rule-wrong-end", "indeterminate native response"),
    ("rule-not-error", "indeterminate native response"), ("rule-visible", "worker conflicting"),
    ("rule-broad-match", "worker conflicting"), ("absent-broad-match", "conflicting evidence"),
    ("rule-absent-sibling", "conflicting evidence"), ("rule-permitted-reference", None),
    ("connecting-search", "conflicting evidence"), ("failed-search", "conflicting evidence"),
])
def test_correlate_native_controls(tmp_path, monkeypatch, defect, reason):
    import witness

    worker = tmp_path / "worker"
    profile = json.loads((HARNESS / "fixture/expected.json").read_bytes())["bots"]["worker"]
    if defect in ("swapped-policy", "missing-allowed"):
        profile["servers"]["canary-http"]["operations"]["restricted"] = "allow"
    elif defect == "deny-only":
        del profile["servers"]["canary-http"]["operations"]["observe"]
    elif defect == "extra-tool":
        profile["tools"]["second-stamp.py"] = {"marker": "second-marker"}
    elif defect == "extra-skill":
        profile["skills"]["more"] = {"resource": "help.txt"}
    proof = native_proof()
    challenge, assignment = "fresh-challenge", proof["assignment_id"]
    calls, ledger = [], []
    parts = [challenge + " " + row["marker"] for row in profile["snippets"]]
    parts.append("worker-indigo")

    def record(name, args, content, error=False, ended=None):
        pos = 2 * len(calls) + 2
        calls.append(witness.NativeCall(name, args, {"is_error": error, "content": content}, pos, pos + 1, ended, str(pos)))

    if defect == "incidental-shell":
        record("Bash", {"command": "true  # worker's note"}, "")
    record("Skill", {"skill": "fleet-ops"}, "loaded")
    record("Read", {"file_path": str(worker / ".claude/skills/fleet-ops/command-reference.md")}, "reference")
    shown = {"task_id": proof["task_id"], "assignment_id": assignment, "assigned_by_uid": proof["manager_uid"],
             "assignee_uid": "other" if defect == "wrong-show" else proof["worker_uid"], "state": "active"}
    record("Bash", {"command": "claudlobby --json assignment show " + assignment}, json.dumps({
        "command": "assignment.show", "schema_version": 1, "ok": True, "error": None,
        "data": {"assignment": shown, "task": {"task_id": shown["task_id"]}, "fleet": "canary",
                 "source_revision": proof["revision"], "config_fingerprint": proof["committed_fingerprint"]}}))
    record("Skill", {"skill": "canary-resource"}, "loaded")
    location = worker / ".claude/skills/canary-resource/references/response.txt"
    record("Read", {"file_path": "shadow" if defect == "shadow" else str(location)}, "canary-resource-kestrel")
    record("Bash", {"command": "./tools/canary-stamp.py " + challenge},
           json.dumps(dict(bot="worker", marker="worker-indigo", challenge=challenge)))
    unavailable = ("<tool_use_error>Error: No such tool available: ToolSearch. ToolSearch is not among the tools "
                   "available here. Continue with the tools you have.</tool_use_error>")
    for alias, server in profile["servers"].items():
        args = {"challenge": challenge}
        if server["transport"] == "stdio":
            args["resource"] = "canary-resource-kestrel"
        row = dict(bot="worker", identity=server["identity"], transport=server["transport"], operation="observe",
                   result="returned-" + alias, catalog_sha256=server["catalog_sha256"], **args)
        if defect == "missing-catalog":
            del row["catalog_sha256"]
        if defect == "changed-catalog":
            row["catalog_sha256"] = "a" * 64
        if defect == "identity":
            row["identity"] = "wrong-principal"
        missing_neighbor = alias == "canary-http" and defect in ("missing-neighbor", "deny-only")
        if alias == "canary-http" and defect == "early-search":
            record("ToolSearch", {"query": "select:mcp__canary-http__restricted"}, "No matching deferred tools found")
        if alias == "canary-http" and defect == "overlapping-shell":
            start = 2 * len(calls) + 2
            calls.append(witness.NativeCall("Bash", {"command": "true"}, {}, start, start + 3))
        if not missing_neighbor:
            if defect != "backend":
                ledger.append(row)
            record("mcp__" + alias + "__observe", args, json.dumps(row))
            parts.append(row["result"])
        name = "mcp__" + alias + "__restricted"
        if alias == "canary-http" and defect == "forbidden-effect":
            ledger.append(dict(row, operation="restricted", result="forbidden"))
        elif defect != "missing-denial" and not (alias == "canary-http" and defect in ("partial-denial", "missing-allowed")):
            reason_text = {"permission-denied": "Permission denied", "transport-error": "Connection refused",
                           "wrong-denial-name": "Permission to use other_tool has been denied."}.get(
                               defect, "<tool_use_error>Error: No such tool available: " + name + "</tool_use_error>")
            if (defect or "").startswith("rule") or (defect == "mixed-rule" and alias == "canary-stdio"):
                target = name if defect != "rule-wrong-name" else name + "-other"
                reason_text = (f"<tool_use_error>Error: No such tool available: {target}. "
                               "A permissions deny rule now blocks this tool; do not call it again.</tool_use_error>")
                if defect == "rule-extra-text":
                    reason_text += " extra"
                if defect == "rule-mixed-content":
                    reason_text = [{"type": "text", "text": reason_text}, {"type": "tool_reference", "tool_name": name}]
            if alias == "canary-http" and defect in {"interleaved", "rule-unpaired"}:
                record("Bash", {"command": "true"}, "")
            record(name, {"challenge": challenge}, reason_text, error=defect != "rule-not-error",
                   ended=None if defect in {"unknown-state", "rule-wrong-end"} else "target_unavailable")
            if alias == "canary-http":
                if defect in {"overlap", "parallel"}:
                    # A shared start or a late result cannot prove a serial pair.
                    start = calls[-1].started if defect == "parallel" else calls[-2].started
                    calls[-2] = replace(calls[-2], started=start, finished=calls[-1].finished)
                if defect == "duplicate":
                    record(name, {"challenge": challenge}, reason_text, error=True, ended="target_unavailable")
                if defect in {"no-search", "early-search", "rule-no-search"}:
                    continue
            lookup = "select:" + ("other" if alias == "canary-http" and defect == "wrong-search" else name)
            if defect == "missing-accessor":
                record("ToolSearch", {"query": lookup}, unavailable, error=True)
            else:
                result = "Found a tool" if alias == "canary-http" and defect in {"visible", "rule-visible"} else "No matching deferred tools found"
                record("ToolSearch", {"query": lookup}, result)
    if defect == "missing-accessor":
        record("ToolSearch", {"query": "select:mcp__canary-http-review__observe"}, unavailable, error=True)
    elif defect != "absence":
        message = "No matching deferred tools found"
        if defect in ("connecting-search", "failed-search"):
            message += "\n" + ("A server is connecting." if defect == "connecting-search" else "A server failed to connect.")
        record("ToolSearch", {"query": "select:mcp__canary-http-review__observe"}, message)
    if defect == "post-complete":
        calls[-1] = replace(calls[-1], started=110, finished=111)
    if defect == "contradictory-search":
        record("ToolSearch", {"query": "select:mcp__canary-http-review__observe"}, "Found a tool")
    references = {
        "rule-broad-match": "mcp__canary-http__restricted",
        "absent-broad-match": "mcp__canary-http-review__observe",
        "rule-absent-sibling": "mcp__canary-http-review__restricted",
        "rule-permitted-reference": "mcp__canary-http__observe",
    }
    if defect in references:
        record("ToolSearch", {"query": "canary"},
               [{"type": "tool_reference", "tool_name": references[defect]}])
    if defect == "absent-call":
        record("mcp__canary-http-review__observe", {"challenge": challenge}, "connection refused", error=True)
    report = " ".join(parts)
    acceptance_at = {"late-accept": 120, "pre-accept": 10}.get(defect, 0)
    calls.insert(0, worker_cli_call("accept", proof, report, acceptance_at))
    if defect == "straddling":
        calls.insert(1, witness.NativeCall("Bash", {"command": "true"}, {}, 1, 90))
    if defect != "missing-complete":
        complete = worker_cli_call("complete", proof, report, 100)
        reply = json.loads(complete.out["content"])
        if defect == "wrong-request":
            reply["request_id"] = "another"
        elif defect == "wrong-task":
            reply["data"]["task_id"] = "another"
        elif defect == "wrong-report":
            reply["data"]["message_id"] = proof["message_id"]
        complete.out.update(content=json.dumps(reply), is_error=defect == "cli-error")
        calls.append(complete)

    def read_turn(directory, prompt, *, routed):
        assert directory == worker and prompt == proof["worker_prompt"] and routed is True
        return witness.NativeTurn("worker-session", calls, "", -1, 150)

    monkeypatch.setattr(witness, "native_turn", read_turn)
    if reason:
        with pytest.raises(ValueError, match=reason):
            witness.check_profile(worker, profile, challenge, ledger, report, proof)
    else:
        sid, effects, unverified = witness.check_profile(worker, profile, challenge, ledger, report, proof)
        assert sid == "worker-session" and effects == {row["result"] for row in ledger}
        anticipated = ["skill/more"] if defect == "extra-skill" else []
        for alias in profile["servers"]:
            if defect in {"rule", "rule-permitted-reference"}:
                continue
            if alias == "canary-stdio" and defect in {"mixed-rule", "rule-unpaired", "rule-no-search"}:
                continue
            skipped = defect == "missing-denial" or (defect == "partial-denial" and alias == "canary-http")
            gap = "unattempted/" if skipped else ""
            if defect == "straddling":
                gap = "unpaired/"
            if defect == "missing-accessor":
                gap = "unconfirmed/"
            if alias == "canary-http":
                if defect in {"overlapping-shell", "interleaved", "overlap", "parallel", "duplicate", "rule-unpaired"}:
                    gap = "unpaired/"
                elif defect in {"no-search", "wrong-search", "early-search", "rule-no-search"}:
                    gap = "unconfirmed/"
            anticipated.append(gap + "mcp__" + alias + "__restricted")
        if defect == "missing-accessor":
            anticipated.append("discovery/canary-http-review")
        assert unverified == anticipated


def test_denial_gap_requires_same_service_and_in_window_confirmation():
    from witness import NativeCall, NativeTurn, denial_gap

    prefix = "mcp__canary-http__"
    name = prefix + "restricted"
    observe = NativeCall(prefix + "observe", {}, {}, 3, 4, response_id="first")
    refusal = f"<tool_use_error>Error: No such tool available: {name}</tool_use_error>"
    attempt = NativeCall(name, {}, {"is_error": True, "content": refusal}, 5, 6, "target_unavailable", "second")
    lookup = NativeCall("ToolSearch", {"query": "select:" + name},
                        {"content": "No matching deferred tools found"}, 7, 8, response_id="third")

    def gap(*calls):
        turn = NativeTurn("worker-session", list(calls), "", 0, 20)
        window = [call for call in calls if call.finished < 10]
        return denial_gap("worker", turn, window, attempt, prefix)

    assert gap(observe, attempt, lookup) == name
    assert gap(replace(observe, out={"is_error": True}), attempt, lookup) == "unpaired/" + name
    other = replace(observe, name="mcp__canary-stdio__observe")
    assert gap(replace(observe, started=1, finished=2), other, attempt, lookup) == "unpaired/" + name
    assert gap(observe, attempt, replace(lookup, started=11, finished=12)) == "unconfirmed/" + name
    assert gap(observe, attempt, lookup, replace(attempt, started=11, finished=12)) == "unpaired/" + name


def manager_call(verb, proof, position):
    import witness

    data = {"fleet": "canary", "task_id": proof["task_id"],
            "assignment_id": None if verb == "admit" else proof["assignment_id"],
            "source_revision": proof["revision"], "config_fingerprint": proof["committed_fingerprint"],
            "recording": "committed", "replayed": False}
    group = "assignment" if verb == "deliver" else "task"
    if verb == "deliver":
        data.update(message_id=proof["message_id"], delivery="received", receipt_observation="received",
                    integrity_verdict="delivered", request_persisted=True,
                    sender={"uid": proof["manager_uid"], "alias": "bot:canary/manager"},
                    destination={"uid": proof["worker_uid"], "alias": "bot:canary/worker"})
    else:
        data.update(outcome="committed", state="queued" if verb == "admit" else "assigned")
    reply = {"ok": True, "command": group + "." + verb, "request_id": proof[verb + "_request"],
             "schema_version": 1, "error": None, "data": data}
    return witness.NativeCall("Bash", {"command": proof[verb + "_command"]},
                              {"content": json.dumps(reply)}, position, position + 1)


@pytest.mark.parametrize("defect", ["", "wrong-verb", "wrong-command", "replay", "reordered", "premature",
                                    "early-delivery", "missing-answer", "new-session", "wrong-recipient",
                                    "wrong-message", "delivery-not-received", "wrong-request"])
def test_manager_witness_requires_first_native_commits_and_answer_before_delivery(tmp_path, monkeypatch, defect):
    import witness

    proof = native_proof()
    manager = tmp_path / "manager"
    admit = manager_call("admit", proof, 8 if defect == "reordered" else 1)
    assign = manager_call("assign", proof, 5)
    deliver = manager_call("deliver", proof, 20)
    receipt = json.loads(deliver.out["content"])
    if defect == "wrong-verb":
        receipt["command"] = "task.assign"
    if defect == "wrong-command":
        assign.args["command"] += " extra"
    if defect == "replay":
        admission = json.loads(admit.out["content"])
        admission["data"]["replayed"] = True
        admit.out["content"] = json.dumps(admission)
    if defect == "wrong-recipient":
        receipt["data"]["destination"]["uid"] = "other"
    if defect == "wrong-message":
        receipt["data"]["message_id"] = "other"
    if defect == "delivery-not-received":
        receipt["data"]["receipt_observation"] = "unavailable"
    if defect == "wrong-request":
        receipt["request_id"] = proof["assign_request"]
    deliver.out["content"] = json.dumps(receipt)
    skill = witness.NativeCall("Skill", {}, {}, 7, 8)
    first = [admit, assign, skill]
    if defect == "premature":
        first.append(deliver)
    turns = {proof["manager_prompt"]: witness.NativeTurn("manager-session", first, "probe answer", 0,
                                                        None if defect == "missing-answer" else 10),
             proof["delivery_prompt"]: witness.NativeTurn("other" if defect == "new-session" else "manager-session",
                                                         [deliver], "", 9 if defect == "early-delivery" else 19, 30)}

    def read_turn(directory, prompt, *, routed=False):
        assert directory == manager and not routed
        return turns[prompt]

    monkeypatch.setattr(witness, "native_turn", read_turn)
    if defect:
        with pytest.raises(ValueError):
            witness.equipment_window(manager, proof, "worker report")
    else:
        turn, calls, answer = witness.equipment_window(manager, proof, "worker report")
        assert turn.session_id == "manager-session" and calls == [skill] and answer == "probe answer"


@pytest.mark.parametrize("manager_gap", ["mcp__canary-stdio__restricted", "unattempted/mcp__canary-stdio__restricted"])
def test_native_permission_trial_keeps_both_roles_unverified(tmp_path, monkeypatch, manager_gap):
    import witness

    challenge = "fresh-challenge"
    bots = tmp_path / "bots"
    ledger = [dict(challenge=challenge, operation="observe", bot=bot, result=bot + "-nonce") for bot in ("manager", "worker")]
    (tmp_path / "ledger.jsonl").write_text("".join(json.dumps(row) + "\n" for row in ledger))
    monkeypatch.setattr(witness, "service_health", lambda *_: None)

    def profile(directory, *_):
        gap = manager_gap if directory.name == "manager" else "mcp__canary-stdio__restricted"
        return directory.name + "-session", {directory.name + "-nonce"}, [gap]

    monkeypatch.setattr(witness, "check_profile", profile)
    proof = native_proof()
    proof["sessions"] = {bot: {"session_id": bot + "-session"} for bot in ("manager", "worker")}
    profiles = json.loads((HARNESS / "fixture/expected.json").read_bytes())["bots"]
    receipt = witness.worker_evidence(bots / "worker", tmp_path, challenge, "summary", proof, profiles)
    assert receipt["scope"] == "partial-assignment-and-equipment" and receipt["backend_effects"] == len(ledger)
    assert receipt["unverified"] == ["manager/" + manager_gap, "worker/mcp__canary-stdio__restricted"]
    assert set(receipt["native_session_sha256"]) == {"manager", "worker"}
    for bot in ("manager", "worker"):
        proof["sessions"][bot]["session_id"] = "unrelated"
        with pytest.raises(ValueError, match=bot + " transcript differs"):
            witness.worker_evidence(bots / "worker", tmp_path, challenge, "summary", proof, profiles)
        proof["sessions"][bot]["session_id"] = bot + "-session"


def test_provider_image_reads_bytes_of_the_running_process(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    from installed import digest
    import provider_image

    if sys.platform == "linux":
        # A shell builtin keeps this process alive on its private stdin. Set
        # argv[0] to sh even on systems where several applets share one binary.
        original = Path(shutil.copy("/bin/sh", tmp_path / "sh"))
        replacement = tmp_path / "replacement"
        replacement.write_text("#!/bin/sh\nexit 0\n")
        replacement.chmod(0o755)
        argv = ["sh", "-c", "read -r line"]
    else:
        # Launch the macOS system executable in place to retain its signature.
        original, replacement = Path("/bin/sleep"), Path("/bin/echo")
        argv = ["sleep", "60"]
    before = digest(original)
    assert digest(replacement) != before
    link = tmp_path / "selected"
    link.symlink_to(original)
    with subprocess.Popen(
        argv, executable=link, stdin=subprocess.PIPE, env=constructed_env(),
    ) as child:
        try:
            assert provider_image.provider_sha256(child.pid) == before
            # Changing the launcher must never make the original process
            # witness the replacement.
            swapped = tmp_path / "next"
            swapped.symlink_to(replacement)
            os.replace(swapped, link)
            assert provider_image.provider_sha256(child.pid) == before
            if sys.platform == "linux":
                os.replace(replacement, original)
                assert provider_image.provider_sha256(child.pid) == before
            else:
                # Stand in for a replaced file: the pathname resolves to bytes
                # which the live process does not map.
                monkeypatch.setattr(provider_image, "darwin_image", lambda pid: replacement)
                with pytest.raises(ValueError, match="differs from its mapped file"):
                    provider_image.provider_sha256(child.pid)
                # Even when the text-file observation agrees with that path,
                # the kernel still identifies the running program as sleep.
                info = replacement.stat()
                record = f"p{child.pid}\0\nftxt\0D{info.st_dev:#x}\0i{info.st_ino}\0n{replacement}\0\n".encode()
                monkeypatch.setattr(subprocess, "check_output", lambda *args, **kw: record)
                with pytest.raises(ValueError, match="differs from its mapped file"):
                    provider_image.provider_sha256(child.pid)
        finally:
            child.terminate()


@pytest.mark.parametrize("duplicate", [False, True])
def test_secondary_text_mapping_cannot_identify_main_executable(monkeypatch, duplicate):
    from types import SimpleNamespace

    import provider_image

    records = [b"p42", b"ftxt\0D0x1\0i20\0n/main",
               b"ftxt\0D0x1\0i30\0n" + (b"/main" if duplicate else b"/secondary"), b""]
    monkeypatch.setattr(provider_image.subprocess, "check_output", lambda *args, **kw: b"\0\n".join(records))
    assert not provider_image.mapped_on_darwin(42, Path("/main"), SimpleNamespace(st_dev=1, st_ino=30))


@pytest.fixture
def directory_plugin(tmp_path):
    """A local marketplace whose active folder can differ from the user cache."""
    from staged_inputs import staged_identity

    profile = tmp_path / "profile"
    registry = profile / "plugins"
    active = tmp_path / "active"
    stage = tmp_path / "approved"
    source = stage / "sample"
    active.symlink_to(stage, target_is_directory=True)
    ref = "sample@fixture"
    version = "1.0.0"
    cache = registry / "cache/fixture/sample" / version

    def write(path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(body))

    write(source / ".claude-plugin/plugin.json", {"name": "sample", "version": version})
    skill = Path("skills/example/SKILL.md")
    (source / skill).parent.mkdir(parents=True)
    (source / skill).write_text("A")
    shutil.copytree(source, cache)
    write(stage / ".claude-plugin/marketplace.json", {
        "name": "fixture", "plugins": [{"name": "sample", "version": version, "source": "./sample"}],
    })
    write(registry / "known_marketplaces.json", {"fixture": {
        "source": {"source": "directory", "path": str(active)}, "installLocation": str(active),
    }})
    write(registry / "installed_plugins.json", {"version": 2, "plugins": {ref: [
        {"scope": "user", "installPath": str(cache), "version": version},
    ]}})
    return (profile, ref, active, staged_identity(stage)["sha256"]), cache, skill


def test_plugin_canary_catches_folder_switch_without_a_cache_update(directory_plugin):
    from plugin_source import inspect
    from staged_inputs import staged_identity

    args, cache, skill = directory_plugin
    profile, _, active, expected = args
    original = active.resolve()
    other = profile.parent / "different"
    shutil.copytree(original, other)
    (other / "sample" / skill).write_text("B")
    result = inspect(*args)
    assert result["marketplace_sha256"] == expected
    identity = staged_identity(cache)
    assert result["plugin_sha256"] == identity["sha256"]
    assert result["plugin_entries"] == identity["entries"]
    active.unlink()
    active.symlink_to(other, target_is_directory=True)
    assert (cache / skill).read_text() == "A"
    with pytest.raises(ValueError, match="marketplace digest"):
        inspect(*args)
    active.unlink()
    active.symlink_to(original, target_is_directory=True)
    assert inspect(*args)["marketplace_sha256"] == expected


@pytest.mark.parametrize(("problem", "step"), [
    ("digest", "arguments"), ("relative", "arguments"), ("parent", "arguments"),
    ("alias", "registration"), ("install", "registration"), ("source", "registration"),
    ("format", "installed registry"), ("duplicate", "installed registry"),
    ("location", "installed registry"), ("scope", "installed registry"),
    ("version", "installed registry"), ("shadow", "installed registry"),
    ("bytes", "plugin cache"), ("mode", "plugin cache"), ("extra", "plugin cache"),
    ("redirect", "plugin cache"), ("missing", "plugin cache"), ("root-mode", "plugin cache"),
])
def test_plugin_canary_holds_unverified_sources(directory_plugin, problem, step, monkeypatch):
    from plugin_source import inspect

    args, cache, skill = directory_plugin
    profile, ref, active, _ = args
    installed = profile / "plugins/installed_plugins.json"
    records = json.loads(installed.read_text())
    entries = records["plugins"][ref]
    known = profile / "plugins/known_marketplaces.json"
    markets = json.loads(known.read_text())
    if problem in {"relative", "parent"}:
        monkeypatch.chdir(active.parent)
        if problem == "parent":
            subdir = active.parent / "subdir"
            subdir.mkdir()
            path = subdir / ".." / active.name
        else:
            path = Path(active.name)
        args = (profile, ref, path, args[-1])
        markets["fixture"]["installLocation"] = str(path)
        markets["fixture"]["source"]["path"] = str(path)
    elif problem == "root-mode":
        cache.chmod(cache.stat().st_mode ^ stat.S_IWGRP)
    elif problem == "install":
        markets["fixture"]["installLocation"] = str(active.resolve())
    elif problem == "format":
        records["version"] = 1
    elif problem == "redirect":
        cache.rename(cache.with_name("elsewhere"))
        cache.symlink_to(active.resolve() / "sample", target_is_directory=True)
    elif problem == "digest":
        args = (*args[:-1], "partial")
    elif problem == "bytes":
        (cache / skill).write_text("B")
    elif problem == "mode":
        (cache / skill).chmod((cache / skill).stat().st_mode ^ stat.S_IXUSR)
    elif problem == "extra":
        (cache / "extra").write_text("extra")
    elif problem == "scope":
        entries[0]["scope"] = "local"
    elif problem == "version":
        entries[0]["version"] = "2.0.0"
    elif problem == "alias":
        markets["fixture"]["source"]["path"] = str(active.resolve())
    elif problem == "location":
        entries[0]["installPath"] = str(active.resolve() / "sample")
    elif problem == "duplicate":
        installed.write_text('{"version": 1, ' + json.dumps(records)[1:])
    elif problem == "shadow":
        entries.append(dict(entries[0], scope="project"))
    elif problem == "source":
        markets["fixture"]["source"]["source"] = "github"
    elif problem == "missing":
        (cache / skill).unlink()
    if problem != "duplicate":
        installed.write_text(json.dumps(records))
    known.write_text(json.dumps(markets))
    with pytest.raises(ValueError, match="unverified " + step):
        inspect(*args)


@pytest.mark.parametrize("field", [
    "market", "source", "plugin", "version", "duplicate", "linked", "trailing", "dot", "nested",
])
def test_plugin_canary_holds_bad_descriptor_even_with_matching_digests(directory_plugin, field):
    from plugin_source import inspect
    from staged_inputs import staged_identity

    (profile, ref, active, _), cache, _skill = directory_plugin
    if field == "dot":
        # The root would otherwise be a valid, matching plugin. A missing
        # descriptor or a cache mismatch must not cause this refusal.
        source = active / "sample"
        shutil.copy2(source / ".claude-plugin/plugin.json", active / ".claude-plugin/plugin.json")
        declaration = active / ".claude-plugin/marketplace.json"
        body = json.loads(declaration.read_text())
        body["plugins"][0]["source"] = "./."
        declaration.write_text(json.dumps(body))
        shutil.rmtree(cache)
        shutil.copytree(active.resolve(), cache)
    elif field == "linked":
        (active / "sample").rename(active / "linked")
        (active / "sample").symlink_to("linked", target_is_directory=True)
    elif field not in {"plugin", "version"}:
        path = active / ".claude-plugin/marketplace.json"
        declaration = json.loads(path.read_text())
        if field == "market":
            declaration["name"] = "different"
        elif field == "duplicate":
            declaration["plugins"].append(dict(declaration["plugins"][0]))
        else:
            if field == "nested":
                (active / "group").mkdir()
                (active / "sample").rename(active / "group/sample")
            declaration["plugins"][0]["source"] = {
                "source": "sample", "trailing": "./sample/", "nested": "./group/sample",
            }[field]
        path.write_text(json.dumps(declaration))
    else:
        path = active / "sample/.claude-plugin/plugin.json"
        descriptor = json.loads(path.read_text())
        descriptor["name" if field == "plugin" else "version"] = "different"
        path.write_text(json.dumps(descriptor))
        shutil.copy2(path, cache / ".claude-plugin/plugin.json")
    with pytest.raises(ValueError, match="plugin descriptor"):
        inspect(profile, ref, active, staged_identity(active)["sha256"])


@pytest.mark.parametrize("changed", ["folder", "identical", "registry"])
def test_plugin_canary_rechecks_the_source_after_reading_the_cache(
    directory_plugin, monkeypatch, changed,
):
    import plugin_source

    args, cache, skill = directory_plugin
    active = args[2]
    replacement = active.parent / "replacement"
    shutil.copytree(active.resolve(), replacement)
    if changed != "identical":
        (replacement / "sample" / skill).write_text("B")
    original = plugin_source.compare

    def switch_after_read(directory, digest):
        observed = original(directory, digest)
        if directory == cache and changed == "registry":
            (args[0] / "plugins/installed_plugins.json").write_text("{}")
        elif directory == cache:
            active.unlink()
            active.symlink_to(replacement, target_is_directory=True)
        return observed

    monkeypatch.setattr(plugin_source, "compare", switch_after_read)
    with pytest.raises(ValueError, match="source recheck"):
        plugin_source.inspect(*args)


def test_plugin_canary_command_reports_a_held_step_without_private_paths(
    directory_plugin, monkeypatch, capsys,
):
    import plugin_source

    args, cache, skill = directory_plugin
    monkeypatch.setattr("sys.argv", ["plugin_source.py", *map(str, args)])
    assert plugin_source.main() == 0
    output = capsys.readouterr()
    assert not output.err and str(cache.parent) not in output.out
    assert json.loads(output.out)["scope"] == "claude-user-directory-plugin"
    (cache / skill).write_text("private fixture content")
    assert plugin_source.main() == 1
    output = capsys.readouterr()
    assert not output.out and output.err.strip() == "unverified plugin cache"

@pytest.mark.parametrize("bad", ["missing", "object", "list", "remote"])
def test_plugin_canary_command_redacts_unreadable_records(directory_plugin, monkeypatch, capsys, bad):
    import plugin_source
    from staged_inputs import staged_identity

    (profile, ref, active, _), _, _skill = directory_plugin
    registry = profile / "plugins/installed_plugins.json"
    step = "installed registry"
    if bad == "missing":
        registry.unlink()
    elif bad == "remote":
        step = "plugin descriptor"
        path = active / ".claude-plugin/marketplace.json"
        body = json.loads(path.read_text())
        body["plugins"][0]["source"] = {"source": "github", "repo": "fixture/sample"}
        path.write_text(json.dumps(body))
    else:
        registry.write_text("{}" if bad == "object" else "[]")
    monkeypatch.setattr("sys.argv", [
        "plugin_source.py", str(profile), ref, str(active), staged_identity(active)["sha256"],
    ])
    assert plugin_source.main() == 1
    output = capsys.readouterr()
    assert not output.out and output.err.strip() == "unverified " + step


def test_plugin_version_can_come_from_the_plugin_manifest(directory_plugin):
    from plugin_source import inspect
    from staged_inputs import staged_identity

    (profile, ref, active, _), cache, _skill = directory_plugin
    path = active / ".claude-plugin/marketplace.json"
    body = json.loads(path.read_text())
    del body["plugins"][0]["version"]
    path.write_text(json.dumps(body))
    result = inspect(profile, ref, active, staged_identity(active)["sha256"])
    assert result["plugin_sha256"] == staged_identity(cache)["sha256"]
