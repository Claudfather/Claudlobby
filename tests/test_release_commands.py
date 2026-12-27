"""Real CLI dispatch for preparation: private state, no native/service calls."""

import builtins
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby.__main__ import main
from claudlobby import context, freshbox
from claudlobby.standalone import resources
from claudlobby import releases as release_store
from claudlobby.commands import releases as commands
from claudlobby.config_plan import ConfigPlanBuilder
from claudlobby.plane.db import db_file
from claudlobby.plane.migrations import SCHEMA_USER_VERSION, migrate
from tests.test_activation_state import write_activation, write_selection
from tests.test_migration_apply import write_migration
from tests.release_fixtures import releases, _database, _snapshot
from tests.test_config_install import historical_config_install
from tests.test_config_plan import historical_plan
from tests.test_releases import historical_release, installed


def _call(capsys, argv, expected=0):
    assert main(argv) == expected
    capture = capsys.readouterr()
    lines = capture.out.splitlines()
    assert len(lines) == 1
    result = json.loads(lines[0])
    assert set(result) == {"schema_version", "ok", "command", "request_id", "release_id", "data", "error"}
    assert result["schema_version"] == 1 and result["ok"] is (expected == 0)
    if expected:
        assert set(result["error"]) == {"code", "message", "retryable", "hint"}
    else:
        assert result["error"] is None
    return result, capture


def test_json_syntax_and_scope_failures_preserve_legacy_help_and_hide_values(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("CLAUDLOBBY_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    for argv, command in ((["host", "repos", "pull", "--json"], "host.repos.pull"),
                          (["host", "releases", "--json", "--unknown", "SECRET-value"], "host.releases")):
        with pytest.raises(SystemExit) as exit:
            main(argv)
        assert exit.value.code == 2
        capture = capsys.readouterr()
        body = json.loads(capture.out)
        assert body["command"] == command and body["error"]["code"] == "invalid_argument"
        assert "SECRET-value" not in capture.out + capture.err
    missing, _ = _call(capsys, ["host", "releases", "--json"], 2)
    assert "explicit host data root" in missing["error"]["message"]
    for scope in (["--fleet", "misleading"], ["--seed"]):
        result, _ = _call(capsys, ["--root", str(tmp_path), *scope, "host", "releases", "--json"], 2)
        assert result["error"]["code"] == "invalid_argument"
    with pytest.raises(SystemExit) as exit:
        main(["config", "validate", "--json", "--unknown"])
    assert exit.value.code == 2
    assert json.loads(capsys.readouterr().out)["command"] == "config.validate"
    with pytest.raises(SystemExit) as exit:
        main(["config", "diff", "--help"])
    assert exit.value.code == 0 and "FINGERPRINT" in capsys.readouterr().out

    def broken(*_):
        raise RuntimeError("SECRET-value")

    monkeypatch.setattr(commands, "_host_releases", broken)
    failure, capture = _call(capsys, ["--root", str(tmp_path), "host", "releases", "--json"], 1)
    assert failure["error"]["code"] == "internal_error"
    assert "SECRET-value" not in capture.out + capture.err


def test_host_release_diagnosis_works_without_application_dependencies(installed, capsys, monkeypatch):
    root, inputs, paths, _, directory = installed
    release = historical_release(root, inputs, paths)
    before = _snapshot(root)
    original = builtins.__import__

    def without_optional(name, *args, **kwargs):
        if name.split(".")[0] in {"pydantic", "yaml", "jinja2", "claudron", "sqlite3"}:
            raise ImportError("optional application dependency unavailable")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_optional)
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(root))
    found, _ = _call(capsys, ["host", "releases", "--json"])
    assert found["request_id"] is None and found["release_id"] is None
    assert found["data"]["items"][0]["release_id"] == release.release_id
    assert found["data"]["items"][0]["verification"] == "verified"
    assert found["data"]["next_cursor"] is None
    assert _snapshot(root) == before
    # Journal-only fixture: the former selection is active, but a subsequent
    # interrupted host activation blocks mutation even while its bytes verify.
    plan_id = "p-" + "b" * 64
    write_activation(root, "previous", release_id=release.release_id, plan_id=plan_id)
    write_selection(root, "previous", release_id=release.release_id, plan_id=plan_id)
    write_activation(root, "interrupted", status="activating", pending="producers_paused",
                     release_id=release.release_id, plan_id=plan_id)
    before = _snapshot(root)
    interrupted, _ = _call(capsys, ["host", "releases", "--json"], 4)
    assert interrupted["data"]["selected_activation"]["status"] == "active"
    assert interrupted["data"]["unfinished_activations"] == [{
        "activation_id": "interrupted", "status": "activating",
        "pending_step": "producers_paused", "verification": "verified"}]
    assert main(["host", "releases"]) == 4
    human = capsys.readouterr().err
    assert "Selected activation previous: active" in human
    assert "interrupted (activating, pending producers_paused)" in human
    assert _snapshot(root) == before
    (root / "state/activations/interrupted/activation.json").write_text("unreadable record")
    invalid, _ = _call(capsys, ["host", "releases", "--json"], 4)
    assert invalid["data"]["selected_activation"]["status"] == "active"
    assert invalid["data"]["activation_errors"][0]["activation_id"] == "interrupted"
    assert invalid["data"]["items"][0]["verification"] == "verified"
    (directory / paths.native / "keepalive.sh").write_text("changed")
    failed, _ = _call(capsys, ["host", "releases", "--json"], 4)
    assert failed["data"]["items"][0]["verification"] == "failed"
    # Explicit root is authoritative over the environment, never cwd or a fleet.
    empty_root = root.parent / "empty"
    empty_root.mkdir()
    empty, _ = _call(capsys, ["--root", str(empty_root), "host", "releases", "--json"])
    assert empty["data"]["items"] == [] and not list(empty_root.iterdir())


def test_config_validate_runtime_keeps_audit_severities_and_hides_details(fleet_dir, capsys, monkeypatch):
    from tests.package_fixtures import source_package

    monkeypatch.setattr(context, "get_resources", source_package)
    monkeypatch.setenv("TELEGRAM_TOKEN_LEAD", "123:abc")
    monkeypatch.setenv("TELEGRAM_TOKEN_WORKER1", "456:def")

    def call(*options, expected=0):
        return _call(capsys, ["--root", str(fleet_dir), "config", "validate",
                              "--runtime", *options, "--json"], expected)[0]

    monkeypatch.setattr(freshbox, "audit_fleet", lambda *_args, **_kwargs: [
        freshbox.Finding("lead", "external_ref", freshbox.INFO, "SECRET-info-value")])
    info = call("--strict")
    assert info["data"]["mode"] == "runtime" and info["data"]["info_count"] == 1
    assert "SECRET-info-value" not in json.dumps(info)

    monkeypatch.setattr(freshbox, "audit_fleet", lambda *_args, **_kwargs: [
        freshbox.Finding("lead", "unused_declaration", freshbox.WARN, "SECRET-warn-value")])
    assert call()["data"]["warning_count"] == 1
    blocked = call("--strict", expected=4)
    assert blocked["error"]["code"] == "conflict"
    assert "SECRET-warn-value" not in json.dumps(blocked)

    monkeypatch.setattr(freshbox, "audit_fleet", lambda *_args, **_kwargs: [
        freshbox.Finding("lead", "orphan_grant", freshbox.FAIL, "SECRET-fail-value")])
    assert call(expected=4)["data"]["fail_count"] == 1
    monkeypatch.setattr(freshbox, "audit_fleet", lambda *_args, **_kwargs: [
        freshbox.Finding("lead", "orphan_unit", freshbox.WARN,
                         "worker.plist — stale supervision unit; SECRET-path")])
    orphan = call()
    assert orphan["data"]["findings"][0]["unit"] == "worker.plist"
    assert "reap-orphans" in orphan["data"]["findings"][0]["remedy"]
    assert "SECRET-path" not in json.dumps(orphan)
    selected = []
    monkeypatch.setattr(freshbox, "audit_bot", lambda bot, *_args, **_kwargs:
                        selected.append(bot.bot_id) or [])
    assert call("--bot", "lead")["data"]["bot"] == "lead"
    assert selected == ["lead"]
    assert call("--bot", "missing", expected=3)["error"]["code"] == "not_found"
    assert call("--warn-baseline", str(fleet_dir / "warnings.json"), expected=2)["error"]["code"] == "invalid_argument"
    with pytest.raises(SystemExit) as exit:
        main(["--root", str(fleet_dir), "freshbox"])
    assert exit.value.code == 2
    capsys.readouterr()


def test_config_reads_report_unbuilt_resources_as_unavailable(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(context, "get_resources", lambda: (_ for _ in ()).throw(
        RuntimeError("private build detail")))
    for command in (["config", "validate"], ["config", "explain", "fleet.name"]):
        result, capture = _call(capsys, ["--root", str(tmp_path), *command, "--json"], 6)
        assert result["error"]["code"] == "unavailable"
        assert result["error"]["hint"] == "Run the installed claudlobby command."
        assert "private build detail" not in capture.out + capture.err


def test_config_validate_without_a_library_after_path_resolution_says_what_to_run(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(context, "load_context", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        RuntimeError("private build detail")))
    result, capture = _call(capsys, ["--root", str(tmp_path), "config", "validate", "--json"], 6)
    assert result["error"]["hint"] == "Run the installed claudlobby command."
    assert "private build detail" not in capture.out + capture.err


def test_workstream_import_failure_keeps_owner_text_out_of_the_result(monkeypatch):
    import logging
    from types import SimpleNamespace
    from claudlobby.command_result import CommandFailure
    from claudlobby.commands import migration_converters

    def owner(_args):
        logging.getLogger("claudlobby").error("registry row rejected: SECRET-source-bytes")
        return 3

    monkeypatch.setattr(migration_converters, "import_module",
                        lambda *_: SimpleNamespace(cmd_plane_import_workstreams=owner))
    args = SimpleNamespace(migration_command="workstreams", archive=False, apply=True)
    with pytest.raises(CommandFailure) as failure:
        migration_converters.dispatch(args)
    assert failure.value.error.code == "unavailable"
    assert failure.value.data == {"mode": "apply", "converter": "workstreams",
                                  "backup_path": None, "diagnostics": [], "failure_count": 0}
    assert "SECRET-source-bytes" not in str(failure.value.data) + str(failure.value.error)


def test_migration_status_reads_historical_progress_without_execution(releases, capsys):
    root, _, release = releases
    _database(root).close()
    before = _snapshot(root)
    status_argv = ["--root", str(root), "migration", "status", "--json"]
    old, _ = _call(capsys, status_argv, 4)
    assert old["data"]["database"]["user_version"] == 1
    assert old["data"]["items"] == [] and _snapshot(root) == before

    # Fixture setup only: directly authored historical evidence (no journal
    # writer, apply or service call); the database is advanced by its own runner.
    write_activation(root, "upgrade", status="activating", completed=["migration_applied"],
                     release_id=release.release_id)
    write_migration(root, "upgrade")
    with sqlite3.connect(db_file(root)) as conn:
        migrate(conn)
    for name, owner in (("units-" + "d" * 64, "activation-units-v1"),
                        ("enrollment-" + "e" * 64, "activation-enrollment-v1")):
        journal_plan = historical_plan(
            ConfigPlanBuilder(root, (), effects={"owner": owner, "activation_id": "upgrade"}),
            release_id=release.release_id, release_seal=release.seal_sha256)
        historical_config_install(journal_plan, name)
    before = _snapshot(root)
    complete, _ = _call(capsys, status_argv)
    assert complete["data"]["database"]["user_version"] == SCHEMA_USER_VERSION
    assert complete["data"]["items"][0]["recorded"]["result"]["user_version"] == 2
    assert complete["data"]["items"][0]["migration_step_completed"]
    assert complete["data"]["items"][0]["activation_status"] == "activating"
    after = _snapshot(root)
    assert all(after[path] == content for path, content in before.items())
    # SQLite mode=ro can initialize its empty WAL and shared-memory index when
    # the last writer left neither. No existing WAL bytes may be waived here.
    extra = set(after) - set(before)
    assert extra <= {"state/plane/plane.db-wal", "state/plane/plane.db-shm"}
    if "state/plane/plane.db-wal" in extra:
        assert after["state/plane/plane.db-wal"] == b""
    broken = root / "state/activations" / ("units-" + "f" * 64)
    broken.mkdir()
    blocked, _ = _call(capsys, status_argv, 4)
    assert {item["activation_id"] for item in blocked["data"]["items"]} == {"upgrade", broken.name}
    assert blocked["data"]["blockers"] == [
        f"activation migration evidence cannot be verified: {broken.name}"]


@pytest.mark.parametrize('argv', [
    ['host', 'activate'], ['host', 'repair-start'], ['host', 'repair-after-reset'],
    ['host', 'abort-adoption'], ['host', 'abort-upgrade'],
    ['config', 'plan', '--release', 'r-' + 'a' * 64],
    ['migration', 'plan', '--source-release', 'r-' + 'a' * 64],
])
def test_removed_sealed_write_routes_refuse_at_parser(tmp_path, capsys, argv):
    with pytest.raises(SystemExit) as refused:
        main(['--root', str(tmp_path), *argv])
    assert refused.value.code == 2
    capsys.readouterr()
    assert list(tmp_path.iterdir()) == []


def test_committed_git_diff_uses_owned_snapshot_and_hides_authored_values(tmp_path, monkeypatch):
    from claudlobby import active_config
    from claudlobby.config_plan import path_state
    from claudlobby.standalone.resources import get_resources
    from claudlobby.standalone.installation import Installation
    root = tmp_path / 'data'
    root.mkdir()
    target = root / 'generated.conf'
    target.write_text('SECRET actual bytes')
    directory = root / 'mutable'
    directory.mkdir()
    (directory / 'private').write_text('SECRET mutable data')
    installation = Installation(tmp_path / 'installation', root)
    package = SimpleNamespace(installation=installation, source_revision='a' * 40)
    snapshot = {'revision': package.source_revision, 'fingerprint': 'b' * 64,
                'owned_outputs': [{'target': str(target), 'state': {'kind': 'file', 'mode': 0o600, 'sha256': 'c' * 64}},
                                  {'target': str(directory), 'state': {'kind': 'directory', 'mode': directory.stat().st_mode & 0o777}}]}
    monkeypatch.setattr(resources, 'get_resources', lambda: package)
    monkeypatch.setattr(active_config, 'read_current_config', lambda *_a, **_k: snapshot)
    checks = []
    monkeypatch.setattr(active_config, 'runtime_read_stamp', lambda *_a, **_k:
                        SimpleNamespace(check=lambda *_a, **_k: checks.append('checked')))
    result = commands._config_current_drift(SimpleNamespace(root=root, fleet=None, bot=None, seed=False))
    assert result.release_id is None and result.data['config_fingerprint'] == snapshot['fingerprint']
    changes = {item['path']: item for item in result.data['changes']}
    assert changes[str(target)]['change'] == 'content'
    assert changes[str(directory)]['change'] == 'unchanged'
    assert checks == ['checked'] and 'SECRET' not in json.dumps(result.data)
    assert (directory / 'private').read_text() == 'SECRET mutable data'


def test_pending_git_diff_reads_canonical_render_without_new_planning(tmp_path, monkeypatch):
    from claudlobby import config_plan
    from claudlobby.standalone.installation import Installation
    installation = Installation(tmp_path / 'installation', tmp_path / 'data')
    package = SimpleNamespace(installation=installation)
    rendered = SimpleNamespace(fingerprint='a' * 64, revision='b' * 40, fleets=('example',), changes=(), effects={})
    calls = []
    monkeypatch.setattr(resources, 'get_resources', lambda: package)
    monkeypatch.setattr(config_plan, 'read_rendered', lambda root, fingerprint:
                        calls.append((root, fingerprint)) or rendered)
    result = commands._config_diff(SimpleNamespace(bot=None, fingerprint=rendered.fingerprint), installation.data_root)
    assert calls == [(installation.data_root, rendered.fingerprint)]
    assert result.release_id is None and result.data['source_revision'] == rendered.revision
    assert 'plan_id' not in result.data and 'release_seal' not in result.data
    assert result.data['claude_md'] is None
    assert ("How much each bot's CLAUDE.md grows is not known, since this plan records no bot paths."
            in result.lines)


def _md(*parts):
    return "".join(f"{heading}\n{text}\n" for heading, text in parts)


OLD = _md(("# ada", "Engineer."), ("## Protocols", ""), ("### Dispatch", "Ask first."),
          ("### Reports", "Say what you did, in full."), ("## Lessons", "Read the log. " * 6_000))
NEW = _md(("# ada", "Engineer."), ("## Protocols", ""), ("### Dispatch", "Ask first, then go."),
          ("### Reports", "Say it."), ("### Merges", "Wait for a second look."),
          ("## Lessons", "Read the log. " * 6_000))


@pytest.fixture
def held(tmp_path, monkeypatch):
    """Hold a render for these bots, bot=(installed CLAUDE.md or None, new one), and ask `config diff` for it."""
    from claudlobby.standalone.installation import Installation
    root = tmp_path / "data"
    package = SimpleNamespace(installation=Installation(tmp_path / "installation", root))
    monkeypatch.setattr(resources, "get_resources", lambda: package)

    def keep(meanwhile=lambda folder: None, **bots):
        folders = {f"team/{bot}": root / "runtime/bots" / bot for bot in bots}
        builder = ConfigPlanBuilder(root, ("team",), effects={
            "bot_paths": {bot: [str(folder)] for bot, folder in folders.items()}})
        for (old, new), folder in zip(bots.values(), folders.values()):
            folder.mkdir(parents=True)
            if old is not None:
                (folder / "CLAUDE.md").write_text(old, encoding="utf-8")
            builder.file(folder / "CLAUDE.md", new.encode())
        rendered = builder.freeze("a" * 40)
        meanwhile(root / "runtime/bots")
        return commands._config_diff(SimpleNamespace(bot=None, fingerprint=rendered.fingerprint), root)

    return keep


def _about_claude_md(result):
    """The lines between the bots that the change reaches and the restarts."""
    start, = (at for at, line in enumerate(result.lines) if line.startswith("Content changes reach "))
    end, = (at for at, line in enumerate(result.lines) if line.startswith("Declared restart scope: "))
    return list(result.lines[start + 1:end])


def test_a_pending_render_shows_whose_claude_md_grows_and_in_which_parts(held):
    result = held(ada=(OLD, NEW), ben=(None, NEW), cleo=(NEW, NEW), dan=(NEW, OLD))
    assert _about_claude_md(result) == [
        "CLAUDE.md grows for 2 of 4 bots:",
        "  team/ada: 84,105 -> 84,130 characters (+25)",
        "    +35 Protocols: Merges (new)",
        "    +9 Protocols: Dispatch",
        "    -19 in other parts",
        "  team/ben: new, 84,130 characters"]
    ada, ben, cleo, dan = result.data["claude_md"]
    assert ada == {"bot": "team/ada", "before": 84_105, "after": 84_130, "reason": None, "grew": [
        {"part": "Protocols: Merges", "before": None, "after": 35},
        {"part": "Protocols: Dispatch", "before": 24, "after": 33}]}
    assert ben == {"bot": "team/ben", "before": None, "after": 84_130, "reason": None, "grew": []}
    assert cleo == {"bot": "team/cleo", "before": 84_130, "after": 84_130, "reason": None, "grew": []}
    # The file as a whole gets shorter, so it is no bot whose CLAUDE.md grows; the answer still names the part.
    assert dan["after"] < dan["before"] and [row["part"] for row in dan["grew"]] == ["Protocols: Reports"]


@pytest.mark.parametrize("lost, others", [(0, "+10"), (10, "0"), (15, "-5")])
def test_a_pending_render_names_the_five_parts_that_grew_most(held, lost, others):
    def doc(more, lessons):
        return _md(("## Rules", ""), *((f"### Rule {n}", "Text." + "y" * more * n) for n in range(1, 7)),
                   ("## Lessons", "x" * lessons))

    before, after = doc(0, 100), doc(10, 100 - lost)
    result = held(ada=(before, after))
    assert _about_claude_md(result) == [
        "CLAUDE.md grows for 1 of 1 bots:",
        f"  team/ada: {len(before)} -> {len(after)} characters (+{210 - lost})",
        "    +60 Rules: Rule 6", "    +50 Rules: Rule 5", "    +40 Rules: Rule 4", "    +30 Rules: Rule 3",
        "    +20 Rules: Rule 2",
        f"    {others} in other parts"]
    assert [row["part"] for row in result.data["claude_md"][0]["grew"]] == [f"Rules: Rule {n}" for n in range(6, 0, -1)]


def test_a_pending_render_names_a_part_without_hidden_characters(held):
    result = held(ada=(_md(("## Rules", "One.")), _md(("## \x1bRu\N{ZERO WIDTH SPACE}les\b", "One, two."))))
    assert _about_claude_md(result)[2:] == ["    +8 Rules"]
    assert [row["part"] for row in result.data["claude_md"][0]["grew"]] == ["Rules"]


def test_a_pending_render_says_that_no_claude_md_grows(held):
    assert _about_claude_md(held(ada=(OLD, OLD), dan=(NEW, OLD))) == ["No bot's CLAUDE.md grows."]


def _unlinked(path):
    path.unlink()


def _rewritten(path):
    path.write_text(OLD + "edited", encoding="utf-8")


def _updated(path):
    path.write_text(NEW, encoding="utf-8")


def _a_link(path):
    path.rename(path.with_name("moved"))
    path.symlink_to(path.with_name("moved"))


def _a_folder(path):
    path.unlink()
    path.mkdir()


@pytest.mark.parametrize("change, reason", [
    (_unlinked, "the installed file is gone"),
    (_rewritten, "the installed file changed after this render was made"),
    (_updated, "the new file is already installed"),
    (_a_link, "the installed file changed after this render was made"),
    (_a_folder, "the installed file changed after this render was made")])
def test_a_claude_md_that_is_gone_or_changed_reads_not_known(held, change, reason):
    result = held(lambda bots: change(bots / "ada/CLAUDE.md"), ada=(OLD, NEW), ben=(OLD, NEW))
    assert _about_claude_md(result) == [
        "CLAUDE.md grows for 1 of 2 bots, not known for 1:",
        f"  team/ada: how much it grows is not known ({reason})",
        "  team/ben: 84,105 -> 84,130 characters (+25)",
        "    +35 Protocols: Merges (new)",
        "    +9 Protocols: Dispatch",
        "    -19 in other parts"]
    assert result.data["claude_md"][0] == {
        "bot": "team/ada", "before": None, "after": 84_130, "grew": [], "reason": reason}


def test_a_claude_md_put_there_after_the_render_reads_not_known(held):
    result = held(lambda bots: (bots / "ben/CLAUDE.md").write_text(OLD), ben=(None, NEW))
    assert _about_claude_md(result) == [
        "CLAUDE.md grows for 0 of 1 bots, not known for 1:",
        "  team/ben: how much it grows is not known (the installed file changed after this render was made)"]


def test_a_claude_md_that_cannot_be_read_reads_not_known(held, monkeypatch):
    read = Path.read_bytes

    def refuse(path):
        if path.name == "CLAUDE.md":
            raise PermissionError(13, "Permission denied", str(path))
        return read(path)

    def shut(bots):
        monkeypatch.setattr(Path, "read_bytes", refuse)

    result = held(shut, ada=(OLD, NEW))
    assert _about_claude_md(result)[1] == (
        "  team/ada: how much it grows is not known (the installed file cannot be read: Permission denied)")


def test_a_claude_md_that_was_no_text_or_no_plain_file_reads_not_known(tmp_path):
    folders = [tmp_path / name for name in ("ada", "ben", "cleo")]
    for folder in folders:
        folder.mkdir()
    (folders[0] / "CLAUDE.md").write_bytes(b"\xff\xfe")
    (folders[1] / "CLAUDE.md").symlink_to(folders[0] / "CLAUDE.md")
    builder = ConfigPlanBuilder(tmp_path, ("team",), effects={
        "bot_paths": {f"team/{folder.name}": [str(folder)] for folder in folders}})
    for folder in folders[:2]:
        builder.file(folder / "CLAUDE.md", NEW.encode())
    rows = commands._render_data(builder.freeze("a" * 40))["claude_md"]
    assert [(row["bot"], row["after"], row["reason"]) for row in rows] == [
        ("team/ada", 84_130, "the installed file is not UTF-8 text"),
        ("team/ben", 84_130, "the installed CLAUDE.md is not a plain file"),
        ("team/cleo", None, "this render has no CLAUDE.md for it")]
