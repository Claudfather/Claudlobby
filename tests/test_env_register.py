"""The derived credential register (#1214 F6 / #1226 stage 4).

The register earns its place only if it shows what was SHADOWED, not just what
resolved — so the shadowing tests here are the point of the file, and the
"reports what resolved" tests are the floor.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from textwrap import dedent

import pytest

from claudlobby import env_register as reg
from claudlobby.config import load_fleet
from tests.package_fixtures import source_package
from claudlobby.paths import Paths
from claudlobby.__main__ import main

REPO_ROOT = Path(__file__).resolve().parent.parent

FLEET = dedent("""\
    fleet:
      manager: solo
      name: acme
      service_prefix: com.acme
      defaults:
        expertise: [x]
        mcp: [github]
      bots:
        solo:
          expertise: [x]
    """)


@pytest.fixture
def world(tmp_path: Path, monkeypatch):
    """A root carrying the REAL resolver, so the register reads the real order."""
    for kind in ("expertise", "skills"):
        (tmp_path / "library" / kind).mkdir(parents=True)
    fleet_dir = tmp_path / "local" / "acme"
    (fleet_dir / "library" / "mcp").mkdir(parents=True)
    (tmp_path / "lib").mkdir()
    # supervisor.sh is a third required sibling: lib-common.sh unconditionally
    # sources it from its own directory (#1573 task 6).
    for f in ("lib-common.sh", "env-tiers.sh", "supervisor.sh"):
        (tmp_path / "lib" / f).write_bytes((REPO_ROOT / "claudlobby/_runtime_scripts" / f).read_bytes())
    (tmp_path / "library" / "expertise" / "x.md").write_text("---\ntitle: x\n---\n# x\n")
    (fleet_dir / "library" / "mcp" / "github.json").write_text(
        json.dumps(
            {
                "mcpServers": {"github": {"command": "x", "env": {"T": "${GITHUB_PAT}"}}},
                "_env_contract": {
                    "GITHUB_PAT": {
                        "description": "PAT",
                        "default_tier": "fleet",
                        "secret": True,
                    }
                },
            }
        )
    )
    # Real overlay layout: the fleet lives at local/<name>/, which is where the
    # runtime resolver looks. A fixture with root == fleet_dir makes the fleet
    # tier unreachable and would have tested a shape production never has.
    (fleet_dir / "fleet.yaml").write_text(FLEET)
    home = tmp_path / "fakehome"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    fleet, _ = load_fleet(fleet_dir / "fleet.yaml")
    package = replace(source_package(), library=tmp_path / "library", native=tmp_path / "lib")
    paths = Paths(root=tmp_path, fleet_dir=fleet_dir, package=package)
    paths.bot_runtime("solo").mkdir(parents=True)
    return fleet, paths, fleet_dir, home


def _row(r, name="GITHUB_PAT"):
    return next(x for x in r.rows if x.name == name)


def test_public_host_env_tiers_uses_runtime_order_without_values(world, capsys, monkeypatch):
    _fleet, paths, fleet_dir, home = world
    monkeypatch.setattr("claudlobby.context.resolve_paths", lambda **_kwargs: paths)
    (home / ".env").write_text("export GITHUB_PAT=secret\n")
    (fleet_dir / ".env").write_text("export GITHUB_PAT=\n")
    assert main(["--root", str(paths.root), "--fleet", "acme", "host", "env", "tiers",
                 "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["command"] == "host.env.tiers"
    assert [row["tier"] for row in result["data"]["tiers"]] == ["host", "root", "fleet", "bot"]
    assert [row["state"] for row in result["data"]["tiers"]] == ["present", "absent", "present", "unresolved"]
    assert "secret" not in json.dumps(result)


def test_public_config_explain_names_blanked_source_without_values(world, capsys, monkeypatch):
    _fleet, paths, fleet_dir, home = world
    monkeypatch.setattr("claudlobby.context.resolve_paths", lambda **_kwargs: paths)
    (home / ".env").write_text("export GITHUB_PAT=upstream-secret\n")
    (fleet_dir / ".env").write_text("export GITHUB_PAT=\n")
    argv = ["--root", str(paths.root), "--fleet", "acme", "--json",
            "config", "explain", "GITHUB_PAT", "--bot", "solo"]
    assert main(argv) == 4
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert result["command"] == "config.explain" and result["schema_version"] == 1
    assert result["data"]["items"][0]["blanked"] == ["host"]
    assert result["data"]["items"][0]["tier"] == "fleet"
    assert "upstream-secret" not in output.out + output.err
    (fleet_dir / ".env").write_text("export GITHUB_PAT=corrected-secret\n")
    assert main(argv) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)["data"]["items"][0]["state"] == "SET"
    assert "corrected-secret" not in output.out + output.err


def test_public_config_explain_resolves_undeclared_key_and_refuses_unknown_bot(world, capsys, monkeypatch):
    _fleet, paths, fleet_dir, _home = world
    monkeypatch.setattr("claudlobby.context.resolve_paths", lambda **_kwargs: paths)
    (fleet_dir / ".env").write_text("export LOCAL_SETTING=private-value\n")
    argv = ["--root", str(paths.root), "--fleet", "acme", "--json", "config", "explain"]
    assert main([*argv, "LOCAL_SETTING"]) == 0
    output = capsys.readouterr()
    row = json.loads(output.out)["data"]["items"][0]
    assert row["declared_by"] == "operator (undeclared)" and row["tier"] == "fleet"
    assert "private-value" not in output.out + output.err
    assert main([*argv, "UNKNOWN_SETTING"]) == 3
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "not_found"
    assert main([*argv, "LOCAL_SETTING", "--bot", "not-a-bot"]) == 3
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "not_found"


def test_config_parse_refusals_locate_selected_yaml_without_scalar_or_exception_text(world, capsys, monkeypatch):
    _fleet, paths, fleet_dir, _home = world
    monkeypatch.setattr("claudlobby.context.resolve_paths", lambda **_kwargs: paths)
    manifest = fleet_dir / "fleet.yaml"
    content = "fleet:\n  secret: SECRET-gate-scalar\n  bots: [\n"
    manifest.write_text(content)
    for route in (("config", "validate"), ("config", "explain", "GITHUB_PAT")):
        assert main(["--root", str(paths.root), "--fleet", "acme", "--json", *route]) == 4
        captured = capsys.readouterr()
        error = json.loads(captured.out)["error"]
        assert "SECRET-gate-scalar" not in captured.out + captured.err
        assert str(manifest) in error["hint"]
        assert "line 4, column 1" in error["hint"]
        assert "config validate" in error["hint"]
        assert manifest.read_text() == content
    manifest.write_text("fleet:\n  secret: SECRET-gate-model\n")
    for route in (("config", "validate"), ("config", "explain", "GITHUB_PAT")):
        assert main(["--root", str(paths.root), "--fleet", "acme", "--json", *route]) == 4
        captured = capsys.readouterr()
        assert "SECRET-gate-model" not in captured.out + captured.err
        assert str(manifest) in json.loads(captured.out)["error"]["hint"]


def test_config_explain_scalar_sources_follow_loader_without_values(world, capsys, monkeypatch):
    _fleet, paths, fleet_dir, _home = world
    monkeypatch.setattr("claudlobby.context.resolve_paths", lambda **_kwargs: paths)
    manifest = fleet_dir / "fleet.yaml"
    manifest.write_text(FLEET.replace("mcp: [github]", "mcp: [github]\n    model: fleet-private-model")
                        .replace("solo:\n      expertise: [x]", "solo:\n      expertise: [x]\n      model: bot-private-model"))
    argv = ["--root", str(paths.root), "--fleet", "acme", "--json", "config", "explain"]

    assert main([*argv, "fleet.manager"]) == 0
    fleet_result = json.loads(capsys.readouterr().out)["data"]
    assert (fleet_result["kind"], fleet_result["source"], fleet_result["declaration"]) == (
        "configuration", "fleet", "fleet.manager")

    assert main([*argv, "bot.model", "--bot", "solo"]) == 0
    output = capsys.readouterr()
    bot_result = json.loads(output.out)["data"]
    assert (bot_result["source"], bot_result["declaration"], bot_result["state"]) == (
        "bot", "fleet.bots.solo.model", "set")
    assert "private-model" not in output.out + output.err

    manifest.write_text(manifest.read_text().replace("      model: bot-private-model\n", ""))
    assert main([*argv, "model", "--bot", "solo"]) == 0
    inherited = json.loads(capsys.readouterr().out)["data"]
    assert (inherited["source"], inherited["declaration"]) == (
        "fleet.defaults", "fleet.defaults.model")

    manifest.write_text(manifest.read_text().replace("    model: fleet-private-model\n", ""))
    assert main([*argv, "bot.model", "--bot", "solo"]) == 0
    fallback = json.loads(capsys.readouterr().out)["data"]
    assert (fallback["source"], fallback["state"], fallback["declaration"]) == (
        "built_in", "unset", None)

    # #2145: `agent_cli` is an inherited scalar on effort's path; its built-in is set.
    assert main([*argv, "bot.agent_cli", "--bot", "solo"]) == 0
    agent_cli = json.loads(capsys.readouterr().out)["data"]
    assert (agent_cli["source"], agent_cli["state"], agent_cli["declaration"]) == (
        "built_in", "set", None)
    manifest.write_text(manifest.read_text().replace("mcp: [github]", "mcp: [github]\n    agent_cli: claude"))
    assert main([*argv, "bot.agent_cli", "--bot", "solo"]) == 0
    agent_cli = json.loads(capsys.readouterr().out)["data"]
    assert (agent_cli["source"], agent_cli["declaration"]) == ("fleet.defaults", "fleet.defaults.agent_cli")


def test_config_explain_names_the_role_default_of_remote_control(world, capsys, monkeypatch):
    """#2325: remote_control left unset follows the bot's role, so the source
    named for both the manager and a worker is the role default, with
    fleet.manager as the declaration that decides it."""
    _fleet, paths, fleet_dir, _home = world
    monkeypatch.setattr("claudlobby.context.resolve_paths", lambda **_kwargs: paths)
    manifest = fleet_dir / "fleet.yaml"
    two_bots = FLEET + "    helper:\n      expertise: [x]\n"
    manifest.write_text(two_bots)
    argv = ["--root", str(paths.root), "--fleet", "acme", "--json", "config", "explain"]
    for bot in ("solo", "helper"):
        assert main([*argv, "bot.remote_control", "--bot", bot]) == 0
        result = json.loads(capsys.readouterr().out)["data"]
        assert (result["source"], result["declaration"], result["state"]) == (
            "role_default", "fleet.manager", "set")
    text = ["--root", str(paths.root), "--fleet", "acme", "config", "explain"]
    assert main([*text, "bot.remote_control", "--bot", "helper"]) == 0
    assert "bot.remote_control: set from role default (fleet.manager)" in capsys.readouterr().out
    # The role a bot signs its GitHub posts with follows fleet.manager the same way.
    assert main([*argv, "bot.role", "--bot", "helper"]) == 0
    result = json.loads(capsys.readouterr().out)["data"]
    assert (result["source"], result["declaration"], result["state"]) == ("role_default", "fleet.manager", "set")

    manifest.write_text(two_bots + "      remote_control: true\n")
    assert main([*argv, "bot.remote_control", "--bot", "helper"]) == 0
    result = json.loads(capsys.readouterr().out)["data"]
    assert (result["source"], result["declaration"]) == (
        "bot", "fleet.bots.helper.remote_control")

    manifest.write_text(two_bots.replace("mcp: [github]", "mcp: [github]\n    remote_control: false"))
    assert main([*argv, "bot.remote_control", "--bot", "solo"]) == 0
    result = json.loads(capsys.readouterr().out)["data"]
    assert (result["source"], result["declaration"]) == (
        "fleet.defaults", "fleet.defaults.remote_control")


def test_config_explain_refuses_unsupported_or_unknown_config_paths(world, capsys, monkeypatch):
    _fleet, paths, _fleet_dir, _home = world
    monkeypatch.setattr("claudlobby.context.resolve_paths", lambda **_kwargs: paths)
    argv = ["--root", str(paths.root), "--fleet", "acme", "--json", "config", "explain"]
    assert main([*argv, "bot.env", "--bot", "solo"]) == 6
    assert "unsupported" in json.loads(capsys.readouterr().out)["error"]["message"]
    assert main([*argv, "fleet.defaults.env"]) == 6
    assert "unsupported" in json.loads(capsys.readouterr().out)["error"]["message"]
    assert main([*argv, "fleet.unknown_field"]) == 3
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "not_found"
    assert main([*argv, "bot.model"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_argument"


def test_a_var_set_once_reports_set(world) -> None:
    fleet, paths, root, _ = world
    (root / ".env").write_text("export GITHUB_PAT=real\n")
    r = reg.build(fleet, paths, bot="solo")
    assert _row(r).state == reg.SET
    assert _row(r).tier == "fleet"
    assert reg.exits_nonzero(r) is False


def test_a_var_no_tier_sets_reports_unset(world) -> None:
    fleet, paths, _, _ = world
    r = reg.build(fleet, paths, bot="solo")
    assert _row(r).state == reg.UNSET
    assert _row(r).tier == "-"
    # UNSET must not fail the command: an un-filled credential is ordinary, and
    # failing on it trains operators to ignore the tool, taking the real signal.
    assert reg.exits_nonzero(r) is False


def test_an_empty_win_over_a_real_value_is_BLANKED_and_names_the_loser(world) -> None:
    """The row the whole register exists for.

    Invisible to every other check: the key IS set, so nothing calls it
    missing; a value DOES exist, so nothing calls it unconfigured.
    """
    fleet, paths, root, home = world
    (home / ".env").write_text("export GITHUB_PAT=real_host_value\n")
    (root / ".env").write_text("export GITHUB_PAT=\n")
    r = reg.build(fleet, paths, bot="solo")
    row = _row(r)
    assert row.state == reg.BLANKED
    assert row.tier == "fleet"
    assert row.blanked == ("host",)
    assert reg.exits_nonzero(r) is True

    out = reg.format_report(r)
    assert "BLANKED" in out
    assert "overrides a real value at: host" in out


def test_an_empty_with_nothing_upstream_is_EMPTY_not_BLANKED(world) -> None:
    """Distinct states, opposite remedies — and conflating them would make the
    BLANKED count fire on every unfilled stub, burying the real rows."""
    fleet, paths, root, _ = world
    (root / ".env").write_text("export GITHUB_PAT=\n")
    r = reg.build(fleet, paths, bot="solo")
    assert _row(r).state == reg.EMPTY
    assert _row(r).blanked == ()
    assert reg.exits_nonzero(r) is False


def test_worst_rows_sort_first(world) -> None:
    fleet, paths, root, home = world
    (home / ".env").write_text("export GITHUB_PAT=real\n")
    (root / ".env").write_text("export GITHUB_PAT=\nexport OTHER=x\n")
    r = reg.build(fleet, paths, bot="solo")
    assert r.rows[0].state == reg.BLANKED


def test_no_credential_value_is_ever_emitted(world) -> None:
    """Rows carry a key, a tier and a state. The report is pasted into chat."""
    fleet, paths, root, home = world
    (home / ".env").write_text("export GITHUB_PAT=SUPERSECRETVALUE\n")
    (root / ".env").write_text("export GITHUB_PAT=\n")
    r = reg.build(fleet, paths, bot="solo")
    assert "SUPERSECRETVALUE" not in reg.format_report(r)
    assert "SUPERSECRETVALUE" not in json.dumps([x._asdict() for x in r.rows])


def test_undeclared_keys_are_reported_not_actioned(world) -> None:
    """Usually legitimate — but also what a renamed contract key leaves behind,
    and nothing else says so."""
    fleet, paths, root, _ = world
    (root / ".env").write_text("export GITHUB_PAT=v\nexport LEFTOVER_KEY=1\n")
    r = reg.build(fleet, paths, bot="solo")
    assert "LEFTOVER_KEY" in r.undeclared
    assert all(x.name != "LEFTOVER_KEY" for x in r.rows)


def test_the_bot_tier_is_reported_unresolved_without_a_bot(world) -> None:
    """Saying so beats silently answering a narrower question than was asked."""
    fleet, paths, _, _ = world
    r = reg.build(fleet, paths, bot=None)
    states = {t: st for t, _, st in r.tiers}
    assert states["bot"] == "unresolved"
    assert "not shown here" in reg.format_report(r)


def test_the_register_refuses_rather_than_guessing(world) -> None:
    """Its whole claim is that it reports what a boot would actually find."""
    fleet, paths, _, _ = world
    (paths.lib / "env-tiers.sh").unlink()
    with pytest.raises(reg.ResolverUnavailable):
        reg.build(fleet, paths, bot="solo")


def test_declarations_come_from_the_shipped_walk_not_a_private_scan(world) -> None:
    """A private scan would report vars the compositor does not believe in, or
    miss ones it does — the exact class of defect creds-reconcile already hit."""
    src = Path(reg.__file__).read_text()
    assert "collect_env_contracts" in src


def test_config_explain_claudna_mapping(world, capsys, monkeypatch):
    _fleet, paths, fleet_dir, _home = world
    monkeypatch.setattr("claudlobby.context.resolve_paths", lambda **kw: paths)
    p = fleet_dir / "fleet.yaml"
    p.write_text(
        FLEET.replace("mcp: [github]", "mcp: [github]\n    claudna: {harvest: true}")
    )
    argv = ["--root", str(paths.root), "--fleet", "acme", "--json", "config", "explain"]
    assert main([*argv, "bot.claudna.harvest", "--bot", "solo"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert (data["source"], data["declaration"]) == (
        "fleet.defaults",
        "fleet.defaults.claudna.harvest",
    )
    assert main([*argv, "bot.claudna", "--bot", "solo"]) == 2
    assert (
        "claudna is a mapping — name a sub-field: claudna."
        in json.loads(capsys.readouterr().out)["error"]["message"]
    )
    assert main([*argv, "bot.nonesuch.x", "--bot", "solo"]) == 3
    assert "configuration key is not a declared model field" in capsys.readouterr().out


def _explain(world, capsys, monkeypatch, *args, stanza="", defaults="", levels=None):
    """`config explain` on the made-up fleet, with *stanza* as the bot's own lines. Returns rc, JSON, text."""
    _fleet, paths, fleet_dir, home = world
    monkeypatch.setattr("claudlobby.context.resolve_paths", lambda **_kwargs: paths)
    (fleet_dir / "fleet.yaml").write_text(
        FLEET.replace("    mcp: [github]\n", "    mcp: [github]\n" + defaults)
        + stanza + "    other:\n      expertise: [x]\n")
    where = {"host": home, "fleet": fleet_dir, "bot": paths.bot_runtime("solo")}
    for level, text in (levels or {}).items():
        (where[level] / ".env").write_text(text)
    rc = main(["--root", str(paths.root), "--fleet", "acme", "--json", "config", "explain", *args])
    out = capsys.readouterr()
    assert "hidden-value" not in out.out + out.err
    return rc, json.loads(out.out), out.out


OWN = "      env: {OWN_SETTING: hidden-value-own, GITHUB_PAT: hidden-value-pat}\n      secret_files: {KEY_FILE: hidden-value/key}\n"


@pytest.mark.parametrize("name,part", [("OWN_SETTING", "env"), ("KEY_FILE", "secret_files")])
def test_config_explain_reads_what_the_bots_own_stanza_gives_it(world, capsys, monkeypatch, name, part):
    rc, got, _ = _explain(world, capsys, monkeypatch, name, "--bot", "solo", stanza=OWN)
    row = got["data"]["items"][0]
    assert (rc, row["state"], row["tier"]) == (0, "SET", part)


def test_config_explain_names_the_bots_own_value_over_a_level_file(world, capsys, monkeypatch):
    rc, got, _ = _explain(world, capsys, monkeypatch, "GITHUB_PAT", "--bot", "solo", stanza=OWN,
                          levels={"fleet": "export GITHUB_PAT=hidden-value-fleet\n"})
    row = got["data"]["items"][0]
    assert (rc, row["state"], row["tier"], row["shadowed"]) == (0, "SET", "env", ["fleet"])


@pytest.mark.parametrize("part,written", [("env", '{GITHUB_PAT: ""}'), ("env", "{GITHUB_PAT: }"),
                                          ("secret_files", '{GITHUB_PAT: ""}')])
def test_config_explain_a_blank_written_in_fleet_yaml_reads_blanked_and_passes(world, capsys, monkeypatch,
                                                                              part, written):
    rc, got, _ = _explain(world, capsys, monkeypatch, "GITHUB_PAT", "--bot", "solo",
                          stanza=f"      {part}: {written}\n", levels={"fleet": "export GITHUB_PAT=hidden-value-fleet\n"})
    row = got["data"]["items"][0]
    assert (rc, row["state"], row["tier"], row["blanked"]) == (0, "BLANKED", part, ["fleet"])


def test_config_explain_a_blank_from_a_level_file_still_fails(world, capsys, monkeypatch):
    rc, got, _ = _explain(world, capsys, monkeypatch, "GITHUB_PAT", "--bot", "solo",
                          levels={"fleet": "export GITHUB_PAT=hidden-value-fleet\n", "bot": "export GITHUB_PAT=\n"})
    assert rc != 0 and got["error"]["code"] == "conflict"


def test_config_explain_a_blanked_level_that_the_bots_env_fills_reads_set(world, capsys, monkeypatch):
    rc, got, _ = _explain(world, capsys, monkeypatch, "GITHUB_PAT", "--bot", "solo", stanza=OWN,
                          levels={"host": "export GITHUB_PAT=hidden-value-host\n", "fleet": "export GITHUB_PAT=\n"})
    row = got["data"]["items"][0]
    assert (rc, row["state"], row["tier"]) == (0, "SET", "env")


def test_config_explain_without_a_bot_names_the_bots_that_set_a_key(world, capsys, monkeypatch):
    rc, got, _ = _explain(world, capsys, monkeypatch, "OWN_SETTING", stanza=OWN)
    row = got["data"]["items"][0]
    assert (rc, row["state"], row["set_by_bots"]) == (0, "UNSET", ["solo"])


def test_config_explain_says_that_defaults_env_gives_a_bot_nothing(world, capsys, monkeypatch):
    rc, got, out = _explain(world, capsys, monkeypatch, "FROM_DEFAULTS", "--bot", "solo",
                            defaults="    env: {FROM_DEFAULTS: hidden-value-default}\n")
    assert rc == 3 and got["error"]["code"] == "not_found" and "defaults.env" in out
