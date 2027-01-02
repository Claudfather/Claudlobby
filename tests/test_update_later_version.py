"""A later version changes what ships with it: a skill, the main template, a job's time, a new job."""

from __future__ import annotations

import hashlib
import json
import runpy
import shutil
import subprocess
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby import composer, config, git_update as updater, supervision
from claudlobby.active_config import read_current_config
from claudlobby.git_update import read_update
from claudlobby.update_operation import _require_published_declarations
from tests import no_team_start
from tests.package_fixtures import source_package
from tests.test_claude_file_lock import CONSENT, _bash
from tests.test_update_addition import _boots_again, _computer
from tests.test_update_operation import _reads_the_levels, _recorded_source

LINE = "A line that the later version brings."
SKILL, TEMPLATE, DEFAULTS = "library/skills/_decision-fork-examples.md", "templates/claude.md.j2", "claudlobby/system.yaml"
CHECK = """    creds-check:
      script: "$CLAUDLOBBY_CLI --root $CLAUDLOBBY_ROOT _creds-check-tick"
      interval: 3600
      startup_delay: 1530
      type: oneshot
"""


def _defaults_read_anew(monkeypatch):
    monkeypatch.setattr(config._load_system_defaults, "__defaults__", ({},))


@pytest.fixture
def case(tmp_path, monkeypatch):
    """A computer whose one team runs, with its version's own files in a folder that a test may change."""
    package = source_package()
    tree, root = tmp_path / "package", package.library.parent
    for name in ("library", "templates", "examples/teams", "claudlobby/_runtime_scripts"):
        shutil.copytree(root / name, tree / name, symlinks=True)
    shutil.copy2(root / DEFAULTS, tree / DEFAULTS)
    own = replace(package, library=tree / "library", voices=tree / "library/voices", templates=tree / "templates",
                  seeds=tree, native=tree / "claudlobby/_runtime_scripts", system_yaml=tree / DEFAULTS)
    monkeypatch.setattr(no_team_start, "source_package", lambda: own)
    monkeypatch.setattr(config, "__file__", str(tree / "claudlobby/config.py"))
    _defaults_read_anew(monkeypatch)
    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    case.later, _ = _recorded_source(case, tmp_path)
    assert updater._fetch_prepared_target(case.installation, case.later) == case.later
    case.tree = tree
    _stages_end_as_processes(monkeypatch)
    return case


def _stages_end_as_processes(monkeypatch):
    stage = updater._application_stage

    def as_its_own_process(store, name, **options):
        """A stage that refuses ends its process, and the updater reads only that and what it printed."""
        try:
            return stage(store, name, **options)
        except (ValueError, RuntimeError) as exc:
            record = store.load()
            if not updater._stage_owns(record, name):
                raise
            updater._keep_stage_error(store, record, name, f"{type(exc).__name__}: {exc}\n")
            raise updater.UpdateError(f"application stage {name} refused; continue the retained operation") from (
                subprocess.CalledProcessError(1, ["python3"], stderr=f"{exc}\n"))
    monkeypatch.setattr(updater, "_application_stage", as_its_own_process)


def _file(text):
    return {"kind": "file", "sha256": hashlib.sha256(text.encode()).hexdigest()}


def _later(case, monkeypatch, *whats):
    """What the later version ships, changed; each version's own files are read from the one folder."""
    for what in whats:
        if what == "unit":
            render = supervision.render_systemd_unit
            monkeypatch.setattr(composer, "render_systemd_unit", lambda *a, **k: render(*a, **k) + f"# {LINE}\n")
            continue
        path = case.tree / {"skill": SKILL, "template": TEMPLATE}.get(what, DEFAULTS)
        text = path.read_text()
        if what in ("time", "job"):
            assert text.count(CHECK) == 1
            text = text.replace(CHECK, CHECK.replace("3600", "7200") if what == "time"
                                else CHECK.replace("creds-check", "later-check", 1) + CHECK)
        else:
            text += f"\n{LINE}\n"
        path.write_text(text)
    _defaults_read_anew(monkeypatch)


def _apply(case, **named):
    return updater.apply_or_continue(case.installation, from_prepared_remote=True, **named)


def _update(case, monkeypatch, capsys, *words):
    """`claudlobby update`, whose job runs while the command follows it: its exit status and what it said."""
    follow = updater._follow_progress

    def finish(installation, args, **options):
        case.run_job()
        return follow(installation, args, **options)
    with monkeypatch.context() as patch:
        patch.setattr(updater, "_fetch_prepared_target", lambda *a, **k: case.later)
        patch.setattr(updater, "_follow_progress", finish)
        capsys.readouterr()
        code = updater._software_cli(case.installation, ["--root", str(case.root), "update", *words])
    return code, capsys.readouterr().out


def _has_the_texts(case):
    bots = list((case.root / "local/web-app/runtime/bots").iterdir())
    return bool(bots) and all(LINE in (bot / name).read_text() for bot in bots
                              for name in ("CLAUDE.md", ".claude/skills/_decision-fork-examples.md"))


def _new_job(case):
    return [unit for unit in read_current_config(case.root, installation=case.installation)["units"]
            if "later-check" in json.dumps(unit)]


@pytest.mark.parametrize("command", ["named", "software"])
def test_incoming_version_catches_lost_repo_trust_before_saving_a_render(case, monkeypatch, capsys, command):
    """An older coordinator runs the target render, but not the target worker."""
    alerts = []
    monkeypatch.setattr(updater, "_send_notice", lambda store, door, text:
                        alerts.append(text) or ("carrier_accepted", "test"))
    before, runs = read_update(case.installation), list(case.dispatches)
    account = Path.home() / "account/.claude.json"
    original = account.read_bytes()
    repo = case.root / "local"
    no_team_start._run(["git", "init", "-q"], repo)
    for attempt in (1, 2):
        if command == "named":
            with pytest.raises(updater.UpdateError, match="Claude trust"):
                _apply(case, target=case.later)
        else:
            code, said = _update(case, monkeypatch, capsys, "--json")
            assert code == 6 and json.loads(said)["reason"] == "claude_startup"
        assert len(alerts) == attempt and "Git root" in alerts[-1] and str(repo) not in alerts[-1]
        assert account.read_bytes() == original and case.dispatches == runs
        assert read_update(case.installation)["request_id"] == before["request_id"]
        assert not (case.root / "state/update-work/render").exists()


def test_named_restart_refuses_a_team_account_override_before_dispatch(tmp_path, monkeypatch):
    from tests.test_update_addition import _start, _team

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    home = Path.home()
    manifest, content = next(iter(_team(case).items()))
    content = content.replace(bytes(home / "account"), bytes(home / ".claude"))
    _start(case, files={manifest: content})
    assert case.run_job()["phase"] == "done"
    _recorded_source(case, tmp_path)
    implicit = (home / ".claude.json").read_bytes()
    assert json.loads(implicit)["hasCompletedOnboarding"]
    explicit = home / ".claude/.claude.json"
    explicit.parent.mkdir(exist_ok=True)
    explicit.write_text("{}")
    _stages_end_as_processes(monkeypatch)
    alerts = []
    monkeypatch.setattr(updater, "_send_notice", lambda store, door, text:
                        alerts.append(text) or ("carrier_accepted", "test"))
    before, runs = read_update(case.installation), list(case.dispatches)
    publication = read_current_config(case.root, installation=case.installation)
    level = case.root / "local/web-app/.env"
    override = f"export TEAM_LABEL=ops CLAUDE_CONFIG_DIR='{home}/.claude'\n"
    level.write_text(override)
    with pytest.raises(updater.UpdateError, match="CLAUDE_CONFIG_DIR"):
        _apply(case, target=before["target"])
    assert len(alerts) == 1 and "CLAUDE_CONFIG_DIR" in alerts[0] and str(Path.home()) not in alerts[0]
    # Preparation may retire the previous render. It must leave its completed request and publication in place.
    after = read_update(case.installation)
    assert after["request_id"] == before["request_id"] and after["phase"] == "done" and not after["maintenance"]
    assert read_current_config(case.root, installation=case.installation) == publication
    assert case.dispatches == runs and level.read_text() == override
    assert Path(manifest).read_bytes() == content
    assert explicit.read_text() == "{}" and (home / ".claude.json").read_bytes() == implicit


def test_software_refuses_launch_account_overrides_with_one_alert(case, monkeypatch, capsys):
    alerts = []
    monkeypatch.setattr(updater, "_send_notice", lambda store, door, text:
                        alerts.append(text) or ("carrier_accepted", "test"))
    before, runs = read_update(case.installation), list(case.dispatches)
    publication = read_current_config(case.root, installation=case.installation)
    level = case.root / "local/web-app/runtime/bots/engineer/.env"
    for key, override in [("CLAUDE_CONFIG_DIR", "export LABEL=ops CLAUDE_CONFIG_DIR=private-example\n"),
                          ("HOME", f"export HOME='{Path.home()}/private-example'\n")]:
        level.write_text(override)
        code, said = _update(case, monkeypatch, capsys, "--json")
        assert code == 6 and json.loads(said)["reason"] == "claude_startup"
        assert len(alerts) == 1 and key in alerts[0] and "private-example" not in alerts[0] + said
        assert read_update(case.installation)["request_id"] == before["request_id"]
        assert case.dispatches == runs and level.read_text() == override
        assert read_current_config(case.root, installation=case.installation) == publication
        assert not (case.root / "state/update-work/render").exists()
        alerts.clear()


def test_same_version_checks_only_an_actual_restart(case, monkeypatch, capsys):
    import yaml
    from tests.test_update_promotion import _settings_command

    alerts = []
    monkeypatch.setattr(updater, "_send_notice", lambda store, door, text:
                        alerts.append(text) or ("carrier_accepted", "test"))
    before, runs = read_update(case.installation), list(case.dispatches)
    publication = read_current_config(case.root, installation=case.installation)
    (Path.home() / "account/.claude.json").write_text("{}")
    code, result = _settings_command(case, monkeypatch, capsys, "config", "apply")
    assert code == 0 and not alerts
    with pytest.raises(updater.UpdateError, match="Claude setup"):
        _apply(case, target=before["target"])
    assert len(alerts) == 1
    manifest = case.root / "local/web-app/fleet.yaml"
    pending = yaml.safe_load(manifest.read_text())
    pending["fleet"]["bots"]["engineer"]["model"] = "haiku"
    manifest.write_text(yaml.safe_dump(pending))
    for choice in ("--decline", "--approve"):
        code, review = _settings_command(case, monkeypatch, capsys, "config", "apply")
        assert code == 6 and review["outcome"] == "review_needed" and len(alerts) == 1
        code, result = _settings_command(case, monkeypatch, capsys, "host", "update", "continue",
                                         "--expected-request", review["request_id"], choice, review["review"])
        if choice == "--decline":
            assert code == 6 and result["outcome"] == "declined"
            declined = read_update(case.installation)
            assert declined["declined_render"] == review["render"]
    assert code == 6 and result["reason"] == "claude_startup"
    assert len(alerts) == 2 and "Claude setup" in alerts[-1]
    assert case.dispatches == runs and yaml.safe_load(manifest.read_text()) == pending
    assert read_update(case.installation) == declined and not declined["maintenance"]
    assert read_current_config(case.root, installation=case.installation) == publication


def test_apply_takes_a_version_with_its_texts_defaults_and_jobs(case, monkeypatch):
    bots = read_update(case.installation)["consumers"]
    _later(case, monkeypatch, "skill", "template", "unit", "job", "time")
    assert not _has_the_texts(case) and not _new_job(case)
    _apply(case, target=case.later)
    record = read_update(case.installation)
    assert "update_intent" not in record and record["require_clean"] is True
    done = case.run_job()
    assert updater.healthy_done(done) and done["target"] == updater._head(case.installation) == case.later
    assert _has_the_texts(case) and _new_job(case)
    assert {key for key, row in done["consumers"].items() if row["intent"]["bot_binding"]} == {
        key for key, row in bots.items() if row["intent"]["bot_binding"]}


def test_update_takes_the_texts_and_leaves_the_persons_edits(case, monkeypatch, capsys):
    before = read_current_config(case.root, installation=case.installation)
    manifest = Path(before["fleets"]["web-app"]["manifest"])
    pending = manifest.read_bytes() + b"\n# still pending\n"
    manifest.write_bytes(pending)
    _later(case, monkeypatch, "skill", "template", "unit")
    code, said = _update(case, monkeypatch, capsys, "--json")
    result = json.loads(said)
    assert (code, result["outcome"], result["revision"], result["pending_files"]) == (0, "updated", case.later, 1)
    after = read_current_config(case.root, installation=case.installation)
    assert _has_the_texts(case) and manifest.read_bytes() == pending
    assert all(after[key] == before[key] for key in ("fleets", "identities"))
    assert after["units"] != before["units"] and len(after["units"]) == len(before["units"])


@pytest.mark.parametrize("what", ["time", "job"])
def test_update_stops_at_a_changed_default_and_apply_takes_it(case, monkeypatch, capsys, what):
    stood, runs = read_update(case.installation), list(case.dispatches)
    _later(case, monkeypatch, what)
    code, said = _update(case, monkeypatch, capsys)
    assert code == 6 and said.startswith("Some settings would change with this version")
    assert "run claudlobby host update apply. Edits that are not published yet go in before it" in said
    # Nothing stands in the way of the next one, and the closing says the way on once.
    assert read_update(case.installation)["request_id"] == stood["request_id"] and case.dispatches == runs
    closed = updater._read_closed(case.installation.data_root / "state", said.split()[-1])
    said = updater._closed_words(closed)
    assert "cannot preserve published settings: schedules changed. To take this version" in said
    assert said.count("claudlobby host update apply") == 1 and "Retry the software update" not in said
    _apply(case, target=case.later)
    assert updater.healthy_done(case.run_job()) and updater._head(case.installation) == case.later


@pytest.mark.parametrize("source,installed", [
    (TEMPLATE, "CLAUDE.md"), (SKILL, ".claude/skills/_decision-fork-examples.md"),
])
def test_apply_after_a_changed_default_leaves_local_edits_for_review(case, monkeypatch, capsys, source, installed):
    before, runs = read_update(case.installation), list(case.dispatches)
    published = read_current_config(case.root, installation=case.installation)
    team = Path(published["fleets"]["web-app"]["manifest"]).parent
    files = {bot / installed: (bot / installed).read_bytes() for bot in (team / "runtime/bots").iterdir()}
    local = team / source
    local.parent.mkdir(parents=True, exist_ok=True)
    edit = (case.tree / source).read_bytes() + b"\nAn unpublished local change.\n"
    local.write_bytes(edit)
    assert files and updater._pending_files(published) == 0
    _later(case, monkeypatch, "time")
    code, said = _update(case, monkeypatch, capsys, "--json")
    assert code == 6 and json.loads(said)["outcome"] == "refused"
    with pytest.raises(updater.UpdateError, match="local files.*claudlobby config apply"):
        _apply(case, target=case.later)
    assert case.dispatches == runs and read_update(case.installation)["request_id"] == before["request_id"]
    assert read_current_config(case.root, installation=case.installation) == published
    assert local.read_bytes() == edit and all(path.read_bytes() == content for path, content in files.items())


def test_first_upgrade_requires_consent_to_the_command_even_without_a_cleanup_timer(capsys):
    script = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/first-upgrade.py"))
    review = script["review_retention"]
    # The old host timer is off. A fleet job or operator can still call plane prune.
    basis = {"event_retention_change": None}
    args = SimpleNamespace(apply=True, accept_event_retention=False)
    with pytest.raises(ValueError, match="--accept-event-retention"):
        review(basis, args)
    notice = capsys.readouterr().out
    assert "plane prune" in notice and "tool_call" in notice and "wip_uncommitted" in notice
    assert "30 days" in notice and "--days" in notice and "backlog" in notice
    assert basis["event_retention_change"] is None
    args.accept_event_retention = True
    review(basis, args)
    assert basis["event_retention_change"] == notice.strip()
    record = dict(update_intent="software", publication_basis=basis, source_receipt={}, service_order=[])
    effects = updater._review_effects(record, "render", {})
    assert updater._review_effects(dict(record, publication_basis={}), "render", {}) != effects
    # An earlier closed request can leave the old basis in place. A fresh apply still needs consent.
    args.accept_event_retention = False
    with pytest.raises(ValueError, match="--accept-event-retention"):
        review(basis, args)


def test_website_upgrade_keeps_the_existing_event_retention_policy(capsys):
    script = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/first-upgrade.py"))
    basis = dict(revision=updater._WEBSITE_PREDECESSOR, resources={}, host_defaults={"disk-monitor": {"interval": 3600}})
    args = SimpleNamespace(apply=True, accept_event_retention=False)
    script["review_retention"](basis, args)
    assert "event_retention_change" not in basis and capsys.readouterr().out == ""
    assert updater._website_translation(basis)
    basis["event_retention_change"] = script["EVENT_RETENTION_CHANGE"]
    assert not updater._website_translation(basis)
    with pytest.raises(ValueError, match="Unexpected retention"):
        script["review_retention"](basis, args)


def test_first_upgrade_refusal_does_not_recommend_the_old_apply(case, monkeypatch):
    previous, runs = read_update(case.installation), list(case.dispatches)
    monkeypatch.setattr(updater, "_FIRST_UPGRADE_PREDECESSOR", previous["target"])
    _later(case, monkeypatch, "time")
    with pytest.raises(updater.UpdateError, match="schedules changed") as refused:
        updater.apply_or_continue(case.installation, target=case.later, update_intent="software")
    assert "host update apply" not in str(refused.value)
    assert "pending edits" in str(refused.value)
    assert case.dispatches == runs and read_update(case.installation)["request_id"] == previous["request_id"]


def test_preserved_schedule_keeps_an_explicit_override_and_does_not_enable_a_new_job(tmp_path, monkeypatch):
    path = tmp_path / "system.yaml"
    jobs = {"report": {"script": "report", "schedule": "hourly"}, "update-restart-notice": {}}
    monkeypatch.setattr(config, "_load_system_defaults", lambda: {"host": {"jobs": jobs}})
    original = {"report": {"interval": 600, "startup_delay": 30}, "update-restart-notice": None}
    policy = b"host:\n  jobs:\n    report:\n      interval: 900\n"
    selected, _ = config.host_jobs_snapshot(path, policy, published_times=original)
    assert selected == {"report": {"script": "report", "interval": 900, "startup_delay": 30}}
    assert config.host_jobs_snapshot(path, None)[0] == jobs
    with pytest.raises(RuntimeError, match="published host schedules"):
        config.host_jobs_snapshot(path, policy, published_times={"report": {"script": "other"}})


def test_only_verified_resource_bytes_replace_pending_text_in_the_render(tmp_path):
    from claudlobby.config_evidence import _input_digest
    from claudlobby.config_plan import ConfigInputChanged, ConfigPlanBuilder
    from claudlobby.config_staging import _published_resources
    from claudlobby.loader import load_library_items_overlay
    from claudlobby.paths import Paths
    from claudlobby.validator import ValidationReport, _validate_library_frontmatter

    paths = Paths(tmp_path, package=source_package())
    resource = paths.overlay_library / "resources/team/guide.md"
    resource.parent.mkdir(parents=True)
    direct = paths.overlay_library / "resources/brief.md"
    direct.write_text("Published.\n")
    resource.write_text("Published.\n")
    no_team_start._run(["git", "init", "-q"], paths.root)
    no_team_start._run(["git", "add", "."], paths.root)
    no_team_start._run(["git", "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
                        "commit", "-qm", "Published"], paths.root)
    commit = no_team_start._run(["git", "rev-parse", "--short", "HEAD"], paths.root).strip()
    row = {"sha256": _file("Published.\n")["sha256"], "commit": commit}

    def observed():
        builder = ConfigPlanBuilder(paths.root, effects={"bot_paths": {}})
        builder.input(paths.overlay_library)
        return builder

    original = observed()
    before = _input_digest(original, paths.package, set())
    resource.write_text("Unpublished.\n")
    draft = b"---\ntitle: Unfinished\n"
    direct.write_bytes(draft)
    pending = observed()
    discover = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/first-upgrade.py"))["changed_resources"]
    library = original.inputs[str(paths.overlay_library)]["state"]["node"]
    resources = dict(discover(paths.overlay_library / "resources", library["entries"]["resources"]["entries"],
                              {"commit": commit}))
    assert resources == {str(resource): row, str(direct): row}
    selected, = _published_resources([paths], resources)
    authored, published = ValidationReport(), ValidationReport()
    _validate_library_frontmatter(paths, authored)
    _validate_library_frontmatter(selected, published)
    assert any("brief.md" in error for error in authored.errors)
    assert not published.errors and direct.read_bytes() == draft
    assert load_library_items_overlay(["brief"], selected, "resources")[0].body == "Published."
    assert load_library_items_overlay(["team/"], selected, "resources")[0].body == "Published."
    assert load_library_items_overlay(["team/guide"], paths, "resources")[0].body == "Unpublished."
    assert before and _input_digest(pending, paths.package, set(), [SimpleNamespace(paths=selected)]) == before
    assert pending.inputs == observed().inputs and resource.read_text() == "Unpublished.\n"
    with pytest.raises(ConfigInputChanged, match="cannot recover"):
        _published_resources([paths], {str(resource): dict(row, sha256="0" * 64)})


def _different_coordinator(case):
    # Two real Git revisions with different coordinators. A change only to
    # package text would keep the current private operation contract.
    installed = updater._head(case.installation)
    with (case.installation.source / "claudlobby/git_update.py").open("a") as source:
        source.write("\n# Later coordinator\n")
    later = no_team_start._commit(case.installation, "Change the coordinator")
    no_team_start._run(["git", "-C", case.installation.source, "checkout", "--quiet", installed], case.root)
    return later


def test_old_website_apply_needs_the_original_render_even_on_a_clean_team(case, monkeypatch):
    later = _different_coordinator(case)
    previous, runs = read_update(case.installation), list(case.dispatches)
    current = read_current_config(case.root, installation=case.installation)
    assert updater._pending_files(current) == 0
    monkeypatch.setattr(updater, "_WEBSITE_PREDECESSOR", current["revision"])
    with pytest.raises(updater.UpdateError, match="2502c6a6.*first upgrade.*Ignore.*retry.*snapshot"):
        updater.apply_or_continue(case.installation, target=later)
    assert case.dispatches == runs and read_update(case.installation)["request_id"] == previous["request_id"]
    assert read_current_config(case.root, installation=case.installation) == current


@pytest.mark.parametrize("declaration", [True, False])
def test_a_version_request_without_a_clean_marker_cannot_publish_edits(case, declaration):
    later = _different_coordinator(case)
    before, runs = read_update(case.installation), list(case.dispatches)
    current = read_current_config(case.root, installation=case.installation)
    manifest = Path(current["fleets"]["web-app"]["manifest"])
    path = manifest if declaration else manifest.parent / TEMPLATE
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (manifest if declaration else case.tree / TEMPLATE).read_bytes() + b"\n# still pending\n"
    path.write_bytes(content)
    # A preselected target reserves the same untyped operation as a legacy
    # coordinator after fetching either a named commit or the tracking ref.
    reason = "pending declarations" if declaration else "cannot verify local inputs"
    with pytest.raises(updater.UpdateError, match=reason):
        updater.apply_or_continue(case.installation, target=later)
    assert case.dispatches == runs and read_update(case.installation)["request_id"] == before["request_id"]
    assert read_current_config(case.root, installation=case.installation) == current
    assert path.read_bytes() == content


@pytest.mark.parametrize("file,content,reason", [
    (".gitconfig", "[user]\n    name = Example\n", r"config apply.*\.gitconfig"),
    ("account/settings.json", '{"theme":"dark"}', r"selected Claude account.*settings\.json"),
    (".claude/settings.json", '{"theme":"dark"}', None),
])
def test_named_apply_distinguishes_the_selected_account_from_an_unrelated_one(case, tmp_path, file, content, reason):
    # This team selects ~/account, not ~/.claude.
    path = tmp_path / "home" / file
    path.parent.mkdir(exist_ok=True)
    assert not path.exists()
    path.write_text(content)
    previous, runs = read_update(case.installation), list(case.dispatches)
    current = read_current_config(case.root, installation=case.installation)
    assert updater._pending_files(current) == 0
    if reason:
        with pytest.raises(updater.UpdateError, match=reason) as refused:
            _apply(case, target=case.later)
        assert content.strip() not in str(refused.value)
        assert case.dispatches == runs and read_update(case.installation)["request_id"] == previous["request_id"]
        assert read_current_config(case.root, installation=case.installation) == current
    else:
        _apply(case, target=case.later)
        assert updater.healthy_done(case.run_job()) and updater._head(case.installation) == case.later
    assert path.read_text() == content


def _a_bot_starts(account):
    """What the start script itself enters in the account, by its own function."""
    assert _bash(account.parent, CONSENT, CLAUDE_CONFIG_DIR=account).returncode == 0
    return account / "settings.json"


@pytest.mark.parametrize("off, command", [(False, "host update apply"), (True, "host update apply"), (False, "update")])
def test_the_first_start_of_a_bot_is_no_edit_of_the_account(case, tmp_path, monkeypatch, capsys, off, command):
    """A new computer is published before any bot has started, and its first bot's start answers two questions of
    Claude's in the account's settings. ``off``: somebody took an answer back, and the next start gives it again."""
    settings = tmp_path / "home/account/settings.json"
    assert not settings.exists()
    assert set(json.loads(_a_bot_starts(settings.parent).read_text())) == {
        "skipAutoPermissionPrompt", "skipDangerousModePermissionPrompt"}
    if off:
        settings.write_text(settings.read_text().replace("true", "false", 1))
    held = settings.read_bytes()
    if command == "update":
        assert _update(case, monkeypatch, capsys)[0] == 0
    else:
        _apply(case, target=case.later)
        assert updater.healthy_done(case.run_job())
    assert updater._head(case.installation) == case.later and settings.read_bytes() == held


@pytest.mark.parametrize("change", [
    {"permissions": {"allow": ["Bash(ls)"]}}, {"enabledPlugins": {"one@market": True}}, {"theme": "dark"}])
def test_any_other_change_after_that_start_still_refuses(case, tmp_path, change):
    settings = _a_bot_starts(tmp_path / "home/account")
    settings.write_text(json.dumps({**json.loads(settings.read_text()), **change}))
    previous, runs = read_update(case.installation), list(case.dispatches)
    with pytest.raises(updater.UpdateError, match=r"selected Claude account.*settings\.json"):
        _apply(case, target=case.later)
    assert case.dispatches == runs and read_update(case.installation)["request_id"] == previous["request_id"]


@pytest.mark.parametrize("lost", ["basis", "publication", "revision", "inputs"])
def test_apply_needs_local_input_evidence_for_this_publication(case, lost):
    runs = list(case.dispatches)
    with updater.UpdateStore(case.installation) as store:
        case.stage(store, "retire-render")
        previous = store.load()
        basis = previous["retired_basis"]
        if lost == "basis":
            del previous["retired_basis"]
        elif lost == "inputs":
            del basis["settings"]["inputs"]
        else:
            basis[lost] = "0" * len(basis[lost])
        store.save(previous)
    with pytest.raises(updater.UpdateError, match="cannot verify local inputs"):
        _apply(case, target=case.later)
    assert read_update(case.installation)["request_id"] == previous["request_id"] and case.dispatches == runs


def test_an_update_cut_off_before_a_changed_default_does_not_stand_in_the_way(case, monkeypatch):
    _later(case, monkeypatch, "time")
    stage = updater._application_stage

    def cut(store, name, **options):
        if name == "render":
            raise KeyboardInterrupt
        return stage(store, name, **options)
    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(updater, "_application_stage", cut)
        updater.apply_or_continue(case.installation, target=case.later, update_intent="software")
    stuck = read_update(case.installation)
    assert (stuck["phase"], stuck["update_intent"]) == ("prepare", "software")
    with pytest.raises(updater.UpdateError, match="run claudlobby host update apply"):
        updater.apply_or_continue(case.installation, expected_request_id=stuck["request_id"])
    _apply(case, target=case.later)
    assert updater.healthy_done(case.run_job()) and updater._head(case.installation) == case.later


@pytest.mark.parametrize("linked", ["fleet", "projects"])
def test_apply_reads_a_linked_team_file(case, monkeypatch, linked):
    """A team's file may be a link to one that the person keeps elsewhere."""
    team = Path(read_current_config(case.root, installation=case.installation)["fleets"]["web-app"]["manifest"]).parent
    kept, path = case.root.parent / "kept.yaml", team / f"{linked}.yaml"
    if linked == "projects" and not path.exists():
        path.symlink_to(kept)  # to nothing: as good as no file
    else:
        path.rename(kept)
        path.symlink_to(kept)
    _later(case, monkeypatch, "skill")
    _apply(case, target=case.later)
    assert updater.healthy_done(case.run_job()) and path.is_symlink()


@pytest.mark.parametrize("disk, clean", [
    ({}, True),
    ({"one/fleet": _file("another text")}, False),
    ({"one/fleet": {"kind": "symlink", "content": _file("one")}}, True),
    ({"one/fleet": {"kind": "symlink", "content": _file("another text")}}, False),
    ({"one/fleet": {"kind": "absent"}}, False),
    ({"one/projects": _file("projects: {}")}, False),
    ({"two/projects": {"kind": "absent"}}, False),
    ({"one/projects": {"kind": "directory"}}, False),
    ({"three/fleet": _file("three"), "three/projects": {"kind": "absent"}}, False),
])
def test_what_the_preparation_read_must_be_what_is_published(disk, clean):
    published = {"one": {"fleet": "one", "projects": None}, "two": {"fleet": "two", "projects": "two's"}}
    read = {f"{team}/{key}": {"kind": "absent"} if text is None else _file(text)
            for team, files in published.items() for key, text in files.items()} | disk
    sources = {}
    for path in read:
        team, key = path.split("/")
        sources.setdefault(team, {})[key] = {"path": path}
    rendered = SimpleNamespace(effects={"fleet_sources": sources}, inputs={
        path: {"state": {"node": node}} for path, node in read.items()})
    with nullcontext() if clean else pytest.raises(updater.UpdateError, match="config apply"):
        _require_published_declarations(rendered, {"fleets": published})
