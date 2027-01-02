"""Read orientation from real composition without claiming live enforcement."""

import builtins
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shlex
import sqlite3

import pytest
import yaml

from claudlobby import composer, context
from claudlobby.__main__ import main
from claudlobby.command_result import empty_fleet_conflict
from tests.test_active_config import no_team
from tests.test_config_staging import staging_case as source_staging_case, _fleet, _tree, _write


def _commit(case):
    """Publish real frozen inputs without native effects or a registry scan."""
    from claudlobby.active_config import publish_current_config, snapshot_from_plan
    from claudlobby.config import load_fleet
    from claudlobby.config_plan import ConfigPlanBuilder

    manifests = [case.root / "fleet.yaml", *sorted((case.root / "local").rglob("fleet.yaml"))]
    selected = {load_fleet(path)[0].name: path for path in manifests}
    builder = ConfigPlanBuilder(case.root, tuple(selected),
                                effects={"fleet_manifests": {}, "fleet_sources": {}, "units": []})
    for fleet, manifest in selected.items():
        projects = manifest.parent / "projects.yaml"
        builder.effects["fleet_manifests"][fleet] = str(manifest)
        builder.effects["fleet_sources"][fleet] = {
            "fleet": {"path": str(manifest), "sha256": builder.input_content(manifest)},
            "projects": {"path": str(projects), "sha256": builder.input_content(projects)}}
    rendered = builder.freeze(case.package.source_revision)
    path = case.root / "state/config.json"
    previous = json.loads(path.read_text())["fingerprint"] if path.exists() else None
    snapshot = snapshot_from_plan(rendered, case.package.installation, case.package.source_revision)
    publish_current_config(snapshot, installation=case.package.installation, expected_previous=previous)
    import shutil
    shutil.rmtree(rendered.directory)


@pytest.fixture
def staging_case(source_staging_case):
    _commit(source_staging_case)
    return source_staging_case


def _call(capsys, root, *operation, expected=0):
    assert main(["--root", str(root), "--json", *operation]) == expected
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert set(result) == {"schema_version", "ok", "command", "request_id", "release_id", "data", "error"}
    assert result["ok"] is (expected == 0) and result["request_id"] is None
    assert "SECRET-orientation" not in captured.out + captured.err
    return result["data"]


def test_composed_manager_worker_project_orientation_never_claims_running_permissions(staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    doc = yaml.safe_load(case.paths.fleet_yaml.read_text())
    worker = doc["fleet"]["bots"]["primary-worker"]
    worker["tool_permissions"]["allow"].append("Bash(echo SECRET-orientation-grant)")
    worker["env"] = {"PRIVATE_VALUE": "SECRET-orientation-env"}
    case.paths.fleet_yaml.write_text(yaml.safe_dump(doc))
    _write(case.root / "projects.yaml", """projects:
  delivery:
    title: Delivery
    repos: [example/delivery]
    mission_file: missions/delivery.md
    validation: {tier: preview}
""")
    _write(case.root / "missions/delivery.md", "# Mission\nShip a reviewed change.\n")
    loaded = context.load_context(case.paths)
    for bot in loaded.fleet.bots.values():
        # Actual renderer, copied into this private test's composed destinations;
        # no registration, enrollment, daemon, OS startup or agent process.
        rendered = composer.render_bot_files(bot, loaded.fleet, case.paths,
                                             boot_delay_s=0, cascade={})
        for name in ("CLAUDE.md", "bot.conf", ".mcp.json", ".claude/settings.local.json"):
            _write(case.paths.bot_runtime(bot.bot_id) / name, rendered[name].content)
    composer.write_manifest_provenance(loaded.fleet, case.paths)
    worker_dir = case.paths.bot_runtime("primary-worker")
    _write(worker_dir / ".mcp.json", '{"mcpServers":{"private":{"env":{"TOKEN":"SECRET-orientation-mcp"}}}}')
    _commit(case)
    before = _tree(case.root)

    shown = _call(capsys, case.root, "context", "show", "--bot", "primary-worker")["context"]
    assert (shown["fleet"], shown["bot"], shown["manager"]) == ("primary", "primary-worker", "primary-manager")
    assert shown["composition"]["manifest_inputs_match"] is True
    assert shown["composition"]["equipment_freshness"] == "not_checked"
    assert shown["release"]["running_release"] == "unknown"
    assert shown["registry"]["state"] == "unavailable"
    assert shown["registry"]["entity_count"] is None
    assert shown["registry"]["entity_counts_by_type"] is None
    assert "items" not in shown["registry"]

    listed = _call(capsys, case.root, "config", "bots")
    assert {row["agent_cli"] for row in listed["items"]} == {"claude"}
    assert [(item["bot_id"], item["role"]) for item in listed["items"]] == [
        ("primary-manager", "manager"), ("primary-worker", "worker")]
    detail = _call(capsys, case.root, "bot", "show", "primary-worker")["bot"]
    assert detail["effective_configuration"]["equipment"]["skills"] == ["fleet-ops", "stage-skill"]
    capabilities = _call(capsys, case.root, "bot", "capabilities", "primary-worker")["bot"]
    assert capabilities["permissions"]["enforcement"] == "unknown"
    assert capabilities["runtime_observed"]["session"] == "not_probed"
    perms = capabilities["permissions"]["composed"]
    assert perms["state"] == "present"
    assert "Write" not in [item["tool"] for item in perms["allow"]]
    assert "Write" in [item["tool"] for item in perms["deny"]]
    assert hashlib.sha256(b"Bash(echo SECRET-orientation-grant)").hexdigest() in [item["sha256"] for item in perms["allow"]]
    assert any(item["kind"] == "unsourced_grant" for item in perms["provenance_findings"])
    fleet = _call(capsys, case.root, "fleet", "show")["fleet"]
    assert fleet["manager"] == "primary-manager" and fleet["workers"] == ["primary-worker"]
    projects = _call(capsys, case.root, "project", "list")
    project = _call(capsys, case.root, "project", "show", "delivery")["project"]
    assert projects["items"] == [project]
    assert project["mission_file"] == "missions/delivery.md"
    assert project["validation"] == {
        "tier": "preview", "source": "projects_yaml_or_loader_default",
        "source_path": str(case.paths.projects_yaml), "checks_observed": "unknown",
        "executed_by_this_command": False}
    assert _tree(case.root) == before
    assert main(["--root", str(case.root), "bot", "capabilities", "primary-worker"]) == 0
    assert "runtime permission enforcement unknown" in capsys.readouterr().out

    (worker_dir / ".claude/settings.local.json").unlink()
    absent = _call(capsys, case.root, "bot", "capabilities", "primary-worker")["bot"]
    assert absent["permissions"]["composed"]["state"] == "absent"
    assert absent["permissions"]["enforcement"] == "unknown"
    case.paths.fleet_yaml.write_text(case.paths.fleet_yaml.read_text() + "# changed after compose\n")
    drift = _call(capsys, case.root, "context", "show")["context"]["composition"]
    assert drift["manifest_inputs_match"] is False and "fleet.yaml" in drift["changed_inputs"]
    # A YAML syntax error names its position, never the quoted source line.
    case.paths.fleet_yaml.write_text(case.paths.fleet_yaml.read_text()
                                     + "broken: [SECRET-orientation-yaml\n")
    assert main(["--root", str(case.root), "--json", "context", "show"]) == 4
    captured = capsys.readouterr()
    assert "SECRET-orientation" not in captured.out + captured.err
    assert "line " in json.loads(captured.out)["error"]["hint"]


_ASKED = "Bash(echo SECRET-orientation-ask)"
_ASKED_DIGEST = hashlib.sha256(_ASKED.encode()).hexdigest()


def _stage_skill_asking(case, *rules):
    """Rewrite the staged skill so that it declares ``rules`` as ask_grants (#2476)."""
    asks = ("ask_grants:\n" + "".join(f'  - "{rule}"\n' for rule in rules)) if rules else ""
    _write(case.root / "library/skills/stage-skill/SKILL.md",
           f"---\nname: stage-skill\n{asks}---\n# Stage skill\nUse the attached instructions.\n")


def _worker_composed(case, capsys):
    """Compose the worker's settings as the first test does, then read its `bot capabilities`."""
    loaded = context.load_context(case.paths)
    worker = loaded.fleet.bots["primary-worker"]
    rendered = composer.render_bot_files(worker, loaded.fleet, case.paths,
                                         boot_delay_s=0, cascade={})
    _write(case.paths.bot_runtime("primary-worker") / ".claude/settings.local.json",
           rendered[".claude/settings.local.json"].content)
    _commit(case)
    return _call(capsys, case.root, "bot", "capabilities",
                 "primary-worker")["bot"]["permissions"]["composed"]


def test_capabilities_lists_the_composed_ask_rules_as_digests_beside_allow_and_deny(
        staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    _stage_skill_asking(case, _ASKED)

    composed = _worker_composed(case, capsys)

    assert composed["ask"] == [{"tool": "Bash", "sha256": _ASKED_DIGEST}]
    assert _ASKED_DIGEST not in [item["sha256"] for item in composed["allow"]]
    assert "SECRET-orientation" not in json.dumps(composed)  # the arguments stay withheld

    # The text view counts the ask rules and names their tools, as it does the deny rules.
    assert main(["--root", str(case.root), "bot", "capabilities", "primary-worker"]) == 0
    text = capsys.readouterr().out
    assert f"allow rules, 1 ask rules, {len(composed['deny'])} deny rules." in text
    assert "Composed ask tools: Bash" in text
    assert "SECRET-orientation" not in text


def test_capabilities_ask_is_empty_when_the_settings_hold_no_ask_key(staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)

    composed = _worker_composed(case, capsys)

    settings = json.loads((case.paths.bot_runtime("primary-worker")
                           / ".claude/settings.local.json").read_text())
    assert "ask" not in settings["permissions"]
    assert composed["ask"] == []
    assert composed["allow"] and composed["deny"]  # a composed file, not an absent one


def test_capabilities_does_not_flag_a_fleet_grant_of_a_rule_a_skill_asks_about(
        staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    doc = yaml.safe_load(case.paths.fleet_yaml.read_text())
    doc["fleet"]["bots"]["primary-worker"]["tool_permissions"]["allow"].append(_ASKED)
    case.paths.fleet_yaml.write_text(yaml.safe_dump(doc))

    def finding_kinds(composed):
        return [item["kind"] for item in composed["provenance_findings"]
                if item["rule"]["sha256"] == _ASKED_DIGEST]

    # No skill asks about the rule: the fleet's grant is drift, as before.
    _stage_skill_asking(case)
    composed = _worker_composed(case, capsys)
    assert finding_kinds(composed) == ["unsourced_grant"]
    # A skill asks about it: the fleet's grant is how it is granted. The rule is
    # allowed, no longer asked, and nothing is flagged.
    _stage_skill_asking(case, _ASKED)
    composed = _worker_composed(case, capsys)
    assert finding_kinds(composed) == []
    assert composed["ask"] == []
    assert _ASKED_DIGEST in [item["sha256"] for item in composed["allow"]]


def test_generated_context_defaults_are_explicit_and_never_replace_bad_identity(staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    assert main(["--root", str(case.root), "--fleet", "../SECRET-orientation",
                 "context", "show", "--json"]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out)["error"]["code"] == "invalid_argument"
    assert "SECRET-orientation" not in captured.out + captured.err
    paths = _fleet(case.root, case.root / "local/system/local-fleet", "local-fleet", case.package)
    _commit(case)
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(case.root))
    monkeypatch.setenv("FLEET_NAME", "local-fleet")
    monkeypatch.setenv("BOT_ID", "local-fleet-worker")
    monkeypatch.setenv("BOT_NAME", "unrelated-display-name")
    assert main(["context", "show", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)["data"]["context"]
    assert shown["source"]["fleet_yaml"] == str(paths.fleet_yaml)
    assert shown["bot"] == "local-fleet-worker" and shown["manager"] == "local-fleet-manager"
    monkeypatch.setenv("BOT_ID", "")
    with pytest.raises(ValueError, match="BOT_ID"):
        context.generated_selectors(include_bot=True)
    assert context.generated_selectors(fleet="primary", bot="primary-manager", include_bot=True) == (
        "primary", "primary-manager")
    monkeypatch.setenv("FLEET_NAME", "../primary")
    with pytest.raises(ValueError, match="FLEET_NAME"):
        context.generated_selectors()
    # Explicit seed selection never inherits a running bot/fleet identity.
    assert context.generated_selectors(include_bot=True, seed=True) == (None, None)
    _call(capsys, case.root, "context", "show", expected=4)
    _call(capsys, case.root, "--fleet", "primary", "context", "show", "--bot", "primary-manager")


def test_orientation_help_is_lazy_and_syntax_errors_do_not_echo_values(monkeypatch, capsys, staging_case):
    original = builtins.__import__

    def broken(name, *args, **kwargs):
        if name.split(".")[0] in {"yaml", "jinja2", "pydantic"} or name.endswith(".orientation"):
            raise ImportError("SECRET-orientation-import")
        return original(name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "__import__", broken)
        with pytest.raises(SystemExit) as exited:
            main(["bot", "capabilities", "--help"])
        assert exited.value.code == 0
        assert "BOT" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exited:
        main(["--json", "bot", "show", "--secret=SECRET-orientation-syntax"])
    captured = capsys.readouterr()
    assert exited.value.code == 2 and "SECRET-orientation" not in captured.out + captured.err
    result = json.loads(captured.out)
    assert result["command"] == "bot.show" and result["error"]["code"] == "invalid_argument"
    monkeypatch.setattr(context, "get_resources", lambda: staging_case.package)
    _call(capsys, staging_case.root, "project", "show", "not-declared", expected=3)
    assert main(["--root", str(staging_case.root), "bot", "show", "not-declared", "--json"]) == 3
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "not_found" and "config bots" in error["hint"]


def test_project_show_names_a_folder_project_and_its_source(staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    folder = case.root.parent / "claudfather-projects" / "first-team"
    folder.mkdir(parents=True)
    doc = yaml.safe_load(case.paths.fleet_yaml.read_text())
    for bot in doc["fleet"]["bots"].values():
        bot["mounts"] = {"project": str(folder)}
    case.paths.fleet_yaml.write_text(yaml.safe_dump(doc))
    _commit(case)
    project = _call(capsys, case.root, "project", "show", "first-team")["project"]
    assert (project["title"], project["repos"], project["directory"]) == (str(folder), [], str(folder))
    assert project["validation"]["source"] == "derived_from_bot_mounts"
    assert project["validation"]["source_path"] == str(case.paths.fleet_yaml)
    assert _call(capsys, case.root, "project", "list")["items"] == [project]
    assert main(["--root", str(case.root), "project", "show", "first-team"]) == 0
    assert f"folder: {folder}" in capsys.readouterr().out.splitlines()


def _said(capsys, root, *operation):
    """A read as text, after its first line, which names the team that is read."""
    assert main(["--root", str(root), *operation]) == 0
    first, *rest = capsys.readouterr().out.splitlines()
    assert first == f"Fleet primary; manager primary-manager; data {root}."
    return rest


def _shown(capsys, root, key):
    """What ``project show`` says before its last line, which is on the work: these teams have no record of it."""
    *said, last = _said(capsys, root, "project", "show", key)
    assert last.startswith("How it stands can't be read: ")
    return said


def _declare(case, change):
    doc = yaml.safe_load(case.paths.fleet_yaml.read_text())
    change(doc["fleet"])
    case.paths.fleet_yaml.write_text(yaml.safe_dump(doc))


def test_project_reads_as_text_say_the_title_the_repositories_and_what_closes_work(staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    _write(case.root / "projects.yaml", """projects:
  website:
    title: Website
    repos: [example-org/site, example-org/docs]
    mission_file: projects/website.md
  billing:
    title: "Billing\\nAPI"
    repos: [example-org/billing]
    validation: {tier: auto}
  ledger:
    repos: [example-org/ledger]
    validation: {tier: human}
  shop:
    title: Shop
    repos: [example-org/shop]
    validation: {tier: preview}
  notes:
    title: Notes
    validation: {tier: made-up}
""")
    _write(case.root / "projects/website.md", "# Website\n")
    website = "website\tWebsite\texample-org/docs, example-org/site\tcloses on a reviewer's approval"

    assert _said(capsys, case.root, "project", "list") == [
        "billing\tBilling API\texample-org/billing\tcloses on green CI",
        "ledger\tledger\texample-org/ledger\tcloses on the operator's approval",
        "notes\tNotes\tno repository\tcloses on made-up, an unknown tier",
        "shop\tShop\texample-org/shop\tcloses on a preview link the operator has approved",
        website]
    assert _shown(capsys, case.root, "website") == [
        website, f"mission file: projects/website.md (under {case.root})", "declared in projects.yaml"]


def test_project_reads_as_text_for_no_project_a_folder_and_a_git_project(staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    assert _said(capsys, case.root, "project", "list") == ["Fleet primary has no project."]

    folder = case.root.parent / "notes"
    folder.mkdir()
    _declare(case, lambda fleet: fleet["bots"]["primary-worker"].update(mounts={"project": str(folder)}))
    line = f"notes\tfolder {folder}\tno repository\tcloses on a reviewer's approval"
    assert _said(capsys, case.root, "project", "list") == [line]
    assert _shown(capsys, case.root, "notes") == [line, "from fleet.yaml", f"folder: {folder}"]

    origin = Path.home().resolve() / "shared" / "shop.git"  # the loader takes a local origin inside the home only

    def git(fleet):
        del fleet["bots"]["primary-worker"]["mounts"]
        fleet["bots"]["primary-worker"]["projects"] = [
            {"name": "shop", "origin": {"local": str(origin)}},
            {"name": "site", "origin": {"github": "example-org/site"}}]
    _declare(case, git)
    assert _said(capsys, case.root, "project", "list") == [
        "shop\tshop\ta local repository\tcloses on a reviewer's approval",
        "site\tsite\texample-org/site\tcloses on a reviewer's approval"]
    assert _shown(capsys, case.root, "shop") == [
        "shop\tshop\ta local repository\tcloses on a reviewer's approval", "from fleet.yaml",
        f"origin: {origin} (each bot's copy: projects/shop); a merge asks the owner"]
    assert _shown(capsys, case.root, "site") == [
        "site\tsite\texample-org/site\tcloses on a reviewer's approval", "from fleet.yaml",
        "origin: example-org/site on GitHub (each bot's copy: projects/site); a merge asks the owner"]


def test_fleet_context_and_bot_reads_as_text(staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    _write(case.root / "missions/fleet.md", "# Mission\n")

    def declare(fleet):
        fleet.update(mission="Ship the product.\nKeep it working.\n", mission_file="missions/fleet.md")
        fleet["bots"]["primary-worker"].update(role="site engineer", mission="Own the checkout\npage.\n")
        fleet["bots"]["primary-manager"].update(role="manager")
    _declare(case, declare)

    assert _said(capsys, case.root, "fleet", "show") == [
        "Declared bots: primary-manager, primary-worker.",
        "Declared mission: Ship the product. Keep it working.", "Mission pointer: missions/fleet.md"]
    assert _said(capsys, case.root, "context", "show") == ["Bot: not selected.", "Install: managed."]
    assert _said(capsys, case.root, "context", "show", "--bot", "primary-worker") == [
        "Bot: primary-worker.", "Install: managed."]
    for read in ("show", "capabilities"):
        assert _said(capsys, case.root, "bot", read, "primary-worker")[:3] == [
            "primary-worker  worker  agent_cli=claude  runtime permission enforcement unknown.",
            "role: site engineer", "mission: Own the checkout page."]
    assert _said(capsys, case.root, "bot", "show", "primary-manager")[:3] == [
        "primary-manager  manager  agent_cli=claude  runtime permission enforcement unknown.",
        "mission: none of its own; fleet show has the team's.", "Effective expertise: stage-role"]

    # A mission that is no text loads today, and the read still answers.
    _declare(case, lambda fleet: fleet["bots"]["primary-manager"].update(mission=["Ship it."]))
    assert _said(capsys, case.root, "bot", "show", "primary-manager")[1] == "mission: not a text; see fleet.yaml."

    monkeypatch.setattr(context, "get_resources", lambda: replace(case.package, installation=None))
    assert _said(capsys, case.root, "context", "show") == [
        "Bot: not selected.", "Install: not managed; see claudlobby host setup."]


def test_a_bot_is_sent_to_fleet_show_only_for_a_mission_the_team_has(staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    _write(case.root / "missions/fleet.md", "# Mission\n")

    def neither(fleet):
        fleet.pop("mission", None)
        fleet.pop("mission_file", None)
    _declare(case, neither)
    assert "mission: none of its own." in _said(capsys, case.root, "bot", "show", "primary-manager")

    # A mission file alone is the team's mission: fleet show names it.
    _declare(case, lambda fleet: fleet.update(mission_file="missions/fleet.md"))
    assert "mission: none of its own; fleet show has the team's." in _said(
        capsys, case.root, "bot", "show", "primary-manager")


def test_reads_say_what_changed_since_the_bots_files_were_written(staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    _write(case.root / "missions/fleet.md", "# Mission\n")
    _write(case.root / "projects.yaml", "projects:\n  website:\n    repos: [example-org/site]\n")
    _declare(case, lambda fleet: fleet.update(mission="Ship it.", mission_file="missions/fleet.md"))
    reads = (("context", "show"), ("fleet", "show"), ("bot", "show", "primary-worker"),
             ("bot", "capabilities", "primary-worker"), ("project", "list"), ("project", "show", "website"))
    said = "Changed since the bots' files were written: "
    for read in reads:  # no record of what was written: nothing is said
        assert not [line for line in _said(capsys, case.root, *read) if line.startswith(said)], read
    composer.write_manifest_provenance(context.load_context(case.paths).fleet, case.paths)
    for read in reads:
        assert not [line for line in _said(capsys, case.root, *read) if line.startswith(said)], read

    case.paths.fleet_yaml.write_text(case.paths.fleet_yaml.read_text() + "# edited\n")
    for read in reads:
        assert _said(capsys, case.root, *read)[-1] == said + "fleet.yaml.", read
    _write(case.root / "missions/fleet.md", "# Another mission\n")
    assert _said(capsys, case.root, "context", "show")[-1] == said + "fleet.yaml, missions/fleet.md."


def test_registry_freshness_names_selected_fleet_and_incomplete_scan(staging_case, monkeypatch, capsys):
    from claudlobby.plane import registry_read
    from claudlobby.plane.registry_read import last_scan
    from tests.plane_setup import initialize_plane

    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    database = initialize_plane(case.root)
    # Stored observations exercise the real read owner and orientation output;
    # no emit/daemon/native process is needed to test freshness selection.
    with sqlite3.connect(database) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        for sequence, fleet, complete in ((1, "primary", True), (2, "primary", False), (3, "other", True)):
            timestamp = f"2026-09-28T00:00:0{sequence}+00:00"
            scan_id = f"scan-{sequence}"
            detail = json.dumps({"scan_id": scan_id, "scope": f"host+shared+fleet:{fleet}",
                                 "counts": {}, "complete": complete})
            conn.execute("INSERT INTO ingest_ledger VALUES (?, ?, 'events', ?)",
                         (sequence, scan_id, timestamp))
            conn.execute("""INSERT INTO events
                (ingest_seq, event_id, schema_version, occurred_at, ingested_at, host_uid,
                 emitter, kind, event, subject_kind, subject_uid, detail)
                VALUES (?, ?, '1', ?, ?, 'host', 'generate', 'declaration',
                        'scan_completed', 'host', 'host', ?)""",
                         (sequence, scan_id, timestamp, timestamp, detail))
        assert last_scan(conn)["scope"] == "host+shared+fleet:other"
        assert last_scan(conn, fleet="never-scanned") is None
    shown = _call(capsys, case.root, "context", "show")["context"]["registry"]
    assert shown["state"] == "read"
    assert shown["last_scan_at"] == "2026-09-28T00:00:02+00:00"
    assert shown["last_scan_id"] == "scan-2"
    assert shown["last_scan_scope"] == "host+shared+fleet:primary"
    assert shown["last_scan_complete"] is False
    assert shown["entity_count"] == 0 and shown["entity_counts_by_type"] == {}
    assert "items" not in shown

    rows = ([{"entity_type": "bot", "entity_alias": f"SECRET-orientation-{n}"}
             for n in range(100)] + [{"entity_type": "fleet", "entity_alias": "primary"}])
    monkeypatch.setattr(registry_read, "current_entities", lambda *_args, **_kwargs: rows)
    summary = _call(capsys, case.root, "context", "show")["context"]["registry"]
    assert summary["entity_count"] == 101
    assert summary["entity_counts_by_type"] == {"bot": 100, "fleet": 1}
    assert "items" not in summary and "SECRET-orientation" not in json.dumps(summary)

    def unreadable(*_args, **_kwargs):
        raise ValueError("cannot read registry")

    monkeypatch.setattr(registry_read, "current_entities", unreadable)
    unknown = _call(capsys, case.root, "context", "show")["context"]["registry"]
    assert unknown["state"] == "unreadable"
    assert unknown["entity_count"] is None and unknown["entity_counts_by_type"] is None


_REFUSING = (("config", "validate"),
             ("context", "show", "--bot", "secondary-manager"))


@pytest.mark.parametrize("content, says", [
    (b"", "(0 bytes)"),
    (b"\n \t\n", "holds no YAML document"),
    (b"# retired fleet\n", "holds no YAML document"),
], ids=["zero-bytes", "whitespace-only", "comment-only"])
def test_empty_fleet_manifest_is_named_by_every_refusing_command(staging_case, monkeypatch, capsys,
                                                                 content, says):
    # #2267: an empty manifest names the file and why, at the same rc, and is left untouched.
    monkeypatch.setattr(context, "get_resources", lambda: staging_case.package)
    manifest = _fleet(staging_case.root, staging_case.root / "local/secondary", "secondary",
                      staging_case.package).fleet_yaml
    _commit(staging_case)
    manifest.write_bytes(content)
    for operation in _REFUSING:
        assert main(["--root", str(staging_case.root), "--json", "--fleet", "secondary", *operation]) == 4
        error = json.loads(capsys.readouterr().out)["error"]
        assert error["code"] == "conflict"
        assert str(manifest) in error["message"] and says in error["message"]
        if content:
            assert f"({len(content)} bytes" in error["message"]
        assert "last good copy" in error["hint"]
        assert (f"git -C {shlex.quote(str(manifest.parent))} log -- fleet.yaml"
                in error["hint"])
    assert manifest.read_bytes() == content
    status = _call(capsys, staging_case.root, "--fleet", "secondary", "fleet", "status")
    assert {row["name"] for row in status["bots"]} == {"secondary-manager", "secondary-worker"}
    # A root with a space stays one argument in the suggested command.
    spaced = Path("/tmp/data team/local/secondary/fleet.yaml")
    assert "git -C '/tmp/data team/local/secondary' log -- fleet.yaml" in str(
        empty_fleet_conflict(spaced, len(content)).error.hint)
    odd = Path("/tmp/data/local/secondary/fleet copy.yaml")
    assert "log -- 'fleet copy.yaml'" in str(empty_fleet_conflict(odd, 0).error.hint)


@pytest.mark.parametrize("content", [
    b"fleets:\n  token: SECRET-orientation-planted\n",
    b"--- # SECRET-orientation-planted\n",
    b"fleet:\n  name: \xff\xfeSECRET-orientation-planted\n",
], ids=["malformed-mapping", "null-document", "invalid-encoding"])
def test_non_empty_invalid_manifest_keeps_the_generic_refusal(staging_case, monkeypatch, capsys, content):
    monkeypatch.setattr(context, "get_resources", lambda: staging_case.package)
    manifest = _fleet(staging_case.root, staging_case.root / "local/secondary", "secondary",
                      staging_case.package).fleet_yaml
    _commit(staging_case)
    manifest.write_bytes(content)
    generic = {"config": "selected fleet configuration is invalid",
               "fleet": "context selectors or fleet configuration are invalid",
               "context": "context selectors or fleet configuration are invalid"}
    for operation in _REFUSING:
        assert main(["--root", str(staging_case.root), "--json", "--fleet", "secondary", *operation]) == 4
        captured = capsys.readouterr()
        assert "SECRET-orientation" not in captured.out + captured.err
        error = json.loads(captured.out)["error"]
        assert error["code"] == "conflict" and error["message"] == generic[operation[0]]
        assert "last good copy" not in str(error["hint"])
    assert manifest.read_bytes() == content
    status = _call(capsys, staging_case.root, "--fleet", "secondary", "fleet", "status")
    assert {row["name"] for row in status["bots"]} == {"secondary-manager", "secondary-worker"}


@pytest.mark.parametrize("selector", [("--fleet", "primary"), ("--seed",)])
def test_authored_roster_migration(staging_case, monkeypatch, capsys, selector):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    authored = _call(capsys, case.root, *selector, "config", "bots")
    assert authored["items"]
    (case.root / "state/config.json").unlink()
    assert _call(capsys, case.root, *selector, "config", "bots") == authored


def test_fleet_inventory_uses_published_generation_only(staging_case, monkeypatch, capsys):
    import subprocess
    from claudlobby import active_config
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    second = _fleet(case.root, case.root / "local/second", "second", case.package)
    second.fleet_yaml.write_text(second.fleet_yaml.read_text().replace("second-worker", "primary-worker"))
    _commit(case)
    _fleet(case.root, case.root / "local/other", "other", case.package)
    second.fleet_yaml.write_text("pending: changes")
    monkeypatch.setenv("FLEET_NAME", "second")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("native probe"))
    data = _call(capsys, case.root, "fleet", "list")
    assert data["items"] == [{"host": "local", "fleet": name, "display_name": None, "manager": name + "-manager",
                             "bot_count": 2} for name in ("primary", "second")]
    assert main(["--root", str(case.root), "fleet", "list"]) == 0
    assert [line.split()[1] for line in capsys.readouterr().out.splitlines()[1:]] == ["primary", "second"]
    assert _call(capsys, case.root, "--fleet", "second", "fleet", "list")["items"] == data["items"][1:]
    _call(capsys, case.root, "--fleet", "other", "fleet", "list", expected=3)
    _call(capsys, case.root, "--fleet", "../other", "fleet", "list", expected=2)
    _call(capsys, case.root, "--seed", "fleet", "list", expected=2)
    monkeypatch.setattr(active_config, "runtime_read_stamp", lambda *a, **kw: None)
    assert "items" not in _call(capsys, case.root, "fleet", "list", expected=4)
    (case.root / "state/config.json").unlink()
    _call(capsys, case.root, "fleet", "list", expected=6)


def test_the_names_people_see_are_beside_the_names_commands_use(staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    doc = yaml.safe_load(case.paths.fleet_yaml.read_text())
    doc["fleet"]["display_name"] = "Büro am Markt"
    doc["fleet"]["bots"]["primary-worker"].update(display_name="Zoë", made_from="cast.kay")
    case.paths.fleet_yaml.write_text(yaml.safe_dump(doc, allow_unicode=True))
    _commit(case)
    team, = _call(capsys, case.root, "fleet", "list")["items"]
    assert (team["fleet"], team["display_name"]) == ("primary", "Büro am Markt")
    assert _call(capsys, case.root, "fleet", "show")["fleet"]["display_name"] == "Büro am Markt"
    for bot, name in (("primary-worker", "Zoë"), ("primary-manager", None)):
        shown = _call(capsys, case.root, "bot", "show", bot)["bot"]
        assert (shown["display_name"], shown["made_from"]) == (name, name and "cast.kay")
        assert main(["--root", str(case.root), "bot", "show", bot]) == 0
        assert ("Shown as: Zoë" in capsys.readouterr().out) is (name is not None)


def test_a_shown_name_and_a_mark_change_nothing_a_bot_may_do(staging_case):
    """What it was made from is never where its rules, permissions or job come from, and nothing says so. Its shown
    name is told to each bot of the team, in its instructions and nowhere else. The checksum of an edited team file
    differs too, as after any edit."""
    fleet = context.load_context(staging_case.paths).fleet
    bot = fleet.bots["primary-worker"]

    def given():
        files = {(one.bot_id, name): file for one in fleet.bots.values() for name, file in composer.render_bot_files(
            one, fleet, staging_case.paths, boot_delay_s=0, cascade={}).items()}
        return {name: file and file.content for name, file in files.items()}

    before = given()
    bot.made_from = "store.lead"
    assert given() == before
    bot.display_name = "Zoë"
    after = given()
    assert {name for name in after if after[name] != before[name]} == {(one, "CLAUDE.md") for one in fleet.bots}
    for name in fleet.bots:
        own, was = after[name, "CLAUDE.md"], before[name, "CLAUDE.md"]
        own, was = (text.decode() if isinstance(text, bytes) else text for text in (own, was))
        added = [line for line in own.splitlines() if line not in was.splitlines()]
        assert len(added) == 2 and added[1] == f"  - {'You (`primary-worker`)' if name == 'primary-worker' else '`primary-worker`'}: Zoë"


def test_published_empty_host(no_team, monkeypatch, capsys):
    from claudlobby import active_config
    root, plan, installation, package = no_team
    monkeypatch.setattr(context, "get_resources", lambda: package)
    snapshot = active_config.snapshot_from_plan(plan, installation, package.source_revision)
    active_config.publish_current_config(snapshot, installation=installation, expected_previous=None)
    assert _call(capsys, root, "fleet", "list")["items"] == []


@pytest.mark.parametrize("carrier", ["operator", "bot", "timer"])
def test_operational_scope(staging_case, monkeypatch, capsys, carrier):
    from claudlobby import directory_observations
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    monkeypatch.setattr(directory_observations, "_sessions", lambda *args: {})
    second = _fleet(case.root, case.root / "local/second", "second", case.package)
    _commit(case)
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(case.root))
    monkeypatch.setenv("FLEET_NAME", "second")
    if carrier != "operator":
        monkeypatch.setenv("FLEET_ROOT", str(second.fleet_config_dir))
    if carrier == "bot":
        monkeypatch.setenv("BOT_ID", "second-worker")
    data = _call(capsys, case.root, "bot", "list", expected=6)
    expected = ["primary", "primary", "second", "second"] if carrier == "operator" else ["second", "second"]
    assert [row["fleet"] for row in data["items"]] == expected
    assert _call(capsys, case.root, "--fleet", "second", "bot", "list", expected=6)["coverage"]["declared"] == 2
    _call(capsys, case.root, "--seed", "bot", "list", expected=2)
    if carrier != "operator":
        for verb in ("bot", "fleet"):
            _call(capsys, case.root, "--fleet", "primary", verb, "list", expected=4)
            monkeypatch.setenv("FLEET_ROOT", " ")
            _call(capsys, case.root, verb, "list", expected=4)
            monkeypatch.setenv("FLEET_ROOT", str(second.fleet_config_dir))


@pytest.mark.parametrize("marker", ["BOT_SERVICE", "CLAUDLOBBY_TIMER_CONTEXT"])
def test_incomplete_carrier_cannot_list_published_fleets(staging_case, monkeypatch, capsys, marker):
    monkeypatch.setattr(context, "get_resources", lambda: staging_case.package)
    monkeypatch.setenv(marker, "incomplete")
    assert "items" not in _call(capsys, staging_case.root, "fleet", "list", expected=4)


@pytest.mark.parametrize("bot", [True, False])
def test_scoped_fleet_list_uses_origin(staging_case, monkeypatch, capsys, bot):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    second = _fleet(case.root, case.root / "local/second", "second", case.package)
    _commit(case)
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(case.root))
    monkeypatch.setenv("FLEET_NAME", "second")
    monkeypatch.setenv("FLEET_ROOT", str(second.fleet_config_dir))
    if bot:
        monkeypatch.setenv("BOT_ID", "second-worker")
    else:
        monkeypatch.setenv("CLAUDLOBBY_TIMER_CONTEXT", "1")

    data = _call(capsys, case.root, "fleet", "list")
    assert [row["fleet"] for row in data["items"]] == ["second"]
    _call(capsys, case.root, "--fleet", "primary", "fleet", "list", expected=4)


def test_caller_cannot_borrow_membership_from_another_publication(staging_case, monkeypatch, capsys):
    from claudlobby import active_config, directory

    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(case.root))
    monkeypatch.setenv("FLEET_NAME", "primary")
    monkeypatch.setenv("BOT_ID", "temporary-worker")
    read = active_config.read_current_snapshot

    def snapshot():
        return read(case.root, installation=case.package.installation, revision=case.package.source_revision)

    initial = snapshot()
    manifest = case.paths.fleet_yaml
    manifest.write_text(manifest.read_text() + "    temporary-worker:\n      expertise: [stage-role]\n")
    _commit(case)
    changed = snapshot()
    # A second lookup for origin or destination could see a temporary publication.
    publications = iter([initial, changed, changed, initial])
    monkeypatch.setattr(directory, "read_current_snapshot", lambda *a, **kw: next(publications))
    monkeypatch.setattr(active_config, "read_current_snapshot", lambda *a, **kw: next(publications))
    assert "items" not in _call(capsys, case.root, "fleet", "list", expected=4)


def test_bot_show_reports_the_claude_md_size_and_lists_parts_only_with_the_flag(staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)

    size = _call(capsys, case.root, "bot", "show", "primary-worker")["bot"]["claude_md_size"]
    assert size["state"] == "measured" and size["installed_matches"] is None
    assert size["unattributed"] == 0 and "parts" not in size
    full = _call(capsys, case.root, "bot", "show", "primary-worker", "--parts")["bot"]["claude_md_size"]
    listed = sum(row[full["columns"].index("chars")] for row in full["parts"])
    assert listed + full["rest"] + full["unattributed"] == full["chars"]
    assert "claude_md_size" not in _call(capsys, case.root, "bot", "capabilities", "primary-worker")["bot"]
    assert main(["--root", str(case.root), "bot", "show", "primary-worker", "--parts"]) == 0
    text = capsys.readouterr().out
    assert "CLAUDE.md: " in text and "expertise stage-role (fleet library/expertise/stage-role.md)" in text


def test_bot_show_still_answers_when_the_claude_md_render_fails(staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    _write(case.root / "templates/claude.md.j2", "{% if %}\n")

    detail = _call(capsys, case.root, "bot", "show", "primary-worker")["bot"]

    assert detail["claude_md_size"]["state"] == "unknown"
    assert detail["claude_md_size"]["reason"].startswith("TemplateSyntaxError: ")
    assert detail["composed"]["files"]["CLAUDE.md"]["state"] == "absent"


@pytest.mark.parametrize("applied", ["from another revision", "not there", "damaged"])
def test_overview_reads_say_that_the_configuration_cannot_be_read(staging_case, monkeypatch, capsys, applied):
    case = staging_case
    package, path = case.package, case.root / "state/config.json"
    if applied == "from another revision":
        package = replace(package, source_revision="b" * 40)
    elif applied == "not there":
        path.unlink()
    else:
        path.write_bytes(b"not json")
    monkeypatch.setattr(context, "get_resources", lambda: package)
    said = "current configuration cannot be read; see claudlobby host update status"

    for read in (("context", "show"), ("fleet", "show"), ("bot", "show", "primary-worker"),
                 ("bot", "capabilities", "primary-worker"), ("project", "list"), ("project", "show", "any")):
        assert main(["--root", str(case.root), "--json", *read]) == 4, read
        result = json.loads(capsys.readouterr().out)
        assert result["error"] == {"code": "conflict", "message": said, "retryable": False, "hint": None}, read
    assert main(["--root", str(case.root), "fleet", "show"]) == 4
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", said + "\n")


def test_authored_runtime_selection_does_not_attribute_old_claude_files(staging_case, monkeypatch, capsys):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    manifest = case.paths.fleet_yaml
    doc = yaml.safe_load(manifest.read_text())
    fleet = doc["fleet"]
    fleet["defaults"]["agent_cli"] = "codex"
    fleet["bots"]["primary-manager"]["agent_cli"] = "claude"
    manifest.write_text(yaml.safe_dump(doc))
    directory = case.paths.bot_runtime("primary-worker")
    _write(directory / "CLAUDE.md", "old instructions")
    _write(directory / ".claude/settings.local.json", '{"permissions":{"allow":["Write"]}}')
    before = _tree(case.root)
    roster = _call(capsys, case.root, "config", "bots")["items"]
    assert [(row["bot_id"], row["agent_cli"]) for row in roster] == [
        ("primary-manager", "claude"), ("primary-worker", "codex")]
    assert "CLAUDE.md" in roster[0]["composed"]["files"]
    assert main(["--root", str(case.root), "config", "bots"]) == 0
    assert "primary-worker  worker  agent_cli=codex  session not probed" in capsys.readouterr().out
    for action in ("show", "capabilities"):
        args = ["bot", action, "primary-worker"]
        worker = _call(capsys, case.root, *args)["bot"]
        assert worker["agent_cli"] == "codex"
        assert worker["composed"]["files"] == {}
        assert worker["effective_configuration"]["precompact"] is None
        assert "claude_md_size" not in worker
        if action == "capabilities":
            permissions = worker["permissions"]
            assert permissions["composed"] == {"state": "unsupported"}
            assert permissions["declared_overrides"]["deny"][0]["tool"] == "Write"
            assert permissions["enforcement"] == "unknown"
        assert main(["--root", str(case.root), *args]) == 0
        text = capsys.readouterr().out
        assert "agent_cli=codex" in text and "cannot inspect" in text
        assert "CLAUDE.md" not in text and "allow rules" not in text
    assert _tree(case.root) == before
