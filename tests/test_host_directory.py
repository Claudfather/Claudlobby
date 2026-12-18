"""Account routes are offline. Published fleet references carry no authority."""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

from claudlobby import config, config_staging, context
from claudlobby.__main__ import main
from claudlobby.host_directory import HostDirectoryError, HostTarget, load_hosts
from tests.test_config_staging import _fleet, _write, staging_case
from tests.test_orientation_commands import _commit


LOCAL = {"host": "local", "connection": "this machine"}
MINI = {"host": "mini", "connection": "configured"}


def _hosts(text):
    return _write(Path.home() / ".config/claudlobby/hosts.yaml", text)


def _list(capsys, *flags, expected=0):
    assert main(["--json", *flags, "host", "list"]) == expected
    captured = capsys.readouterr()
    assert "PRIVATE" not in captured.out + captured.err
    result = json.loads(captured.out)
    assert result["command"] == "host.list" and result["schema_version"] == 1
    assert result["ok"] is (expected == 0)
    return result["data"].get("items")


def test_offline_list_without_an_installation(monkeypatch, capsys, tmp_path):
    def unexpected(*args, **kwargs):
        pytest.fail("offline list attempted command execution or local fleet discovery")

    monkeypatch.setattr(subprocess, "Popen", unexpected)
    monkeypatch.setattr(context, "resolve_paths", unexpected)
    monkeypatch.setenv("FLEET_NAME", "unrelated")
    monkeypatch.chdir(tmp_path)
    assert _list(capsys) == [LOCAL]
    assert not (Path.home() / ".config/claudlobby").exists()
    _hosts("""external_hosts:
  studio: {ssh: PRIVATE.example.org, cli: /opt/Team Tools/bin/claudlobby}
  mini: {}
""")
    assert load_hosts() == {
        "mini": HostTarget("mini"),
        "studio": HostTarget("PRIVATE.example.org", "/opt/Team Tools/bin/claudlobby"),
    }
    assert _list(capsys) == [LOCAL, MINI, {"host": "studio", "connection": "configured"}]
    assert main(["host", "list"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "HOST    CONNECTION", "local   this machine", "mini    configured", "studio  configured"]
    with pytest.raises(SystemExit) as help_exit:
        main(["host", "list", "--help"])
    assert help_exit.value.code == 0
    help_text = capsys.readouterr().out
    assert all(word in help_text for word in ("configured", "offline", "approval", "reachability"))
    _list(capsys, "--seed", expected=2)
    with pytest.raises(SystemExit) as exc:
        main(["host", "list", "--json", "--invalid"])
    assert exc.value.code == 2
    assert json.loads(capsys.readouterr().out)["command"] == "host.list"


@pytest.mark.parametrize("text", [
    "external_hosts: [PRIVATE", "external_hosts: {}\nexternal_hosts: {}",
    "external_hosts: {mini: {}, mini: {ssh: PRIVATE}}",
    "external_hosts: {mini: {ssh: PRIVATE, ssh: team}}",
    "external_hosts: {mini: {<<: {ssh: PRIVATE}}}",
    "external_hosts: {}\nother: PRIVATE", "external_hosts: [mini]", "",
    "external_hosts: {local: {}}", "external_hosts: {Mini: {}}",
    "external_hosts: {mini: PRIVATE}", "external_hosts: {mini: null}",
    "external_hosts: {mini: {root: /PRIVATE}}", "external_hosts: {mini: {token: PRIVATE}}",
    "external_hosts: {mini: {bots: [PRIVATE]}}", "external_hosts: {mini: {fleets: [PRIVATE]}}",
    "external_hosts: {mini: {ssh: --PRIVATE}}", "external_hosts: {mini: {ssh: PRIVATE@team}}",
    "external_hosts: {mini: {ssh: PRIVATE other}}", "external_hosts: {mini: {ssh: PRIVATE..org}}",
    "external_hosts: {mini: {ssh: PRIVATE;echo}}", "external_hosts: {mini: {ssh: null}}",
    "external_hosts: {mini: {cli: null}}", "external_hosts: {mini: {cli: bin/PRIVATE}}",
    "external_hosts: {mini: {cli: /opt/PRIVATE --flag}}", "!!map PRIVATE",
    "external_hosts: {mini: {cli: /opt/PRIVATE;echo}}", "external_hosts: {mini: {cli: /../PRIVATE}}",
])
def test_invalid_route_is_refused_without_printing_it(text, capsys):
    path = _hosts(text)
    with pytest.raises(HostDirectoryError) as exc:
        load_hosts(path)
    assert "PRIVATE" not in str(exc.value)
    assert _list(capsys, expected=4) is None


@pytest.mark.parametrize("invalid", [None, {}, "mini", ["local"], ["Mini"], ["mini", "mini"], [{"ssh": "mini"}]])
def test_fleet_requires_a_list_of_distinct_labels(staging_case, invalid):
    path = staging_case.paths.fleet_yaml
    doc = yaml.safe_load(path.read_text())
    doc["fleet"]["external_hosts"] = invalid
    path.write_text(yaml.safe_dump(doc))
    with pytest.raises(ValueError, match="external_hosts"):
        config.load_fleet(path)
    with pytest.raises(ValueError, match="external_hosts"):
        config.load_fleet_snapshot(path, path.read_bytes(), None)


def _author(case, names):
    path = case.paths.fleet_yaml
    doc = yaml.safe_load(path.read_text())
    doc["fleet"]["external_hosts"] = names
    path.write_text(yaml.safe_dump(doc))


def test_references_follow_publication_and_bind_per_account(staging_case, monkeypatch, capsys, tmp_path):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    flags = ["--root", str(case.root), "--fleet", "primary"]
    _commit(case)
    before = context.load_context(case.paths)
    assert before.fleet.external_hosts == []
    monkeypatch.setenv("FLEET_NAME", "")  # An explicit operator selection wins.
    _author(case, ["studio", "mini"])
    assert _list(capsys, *flags) == [LOCAL]
    _commit(case)
    for name in ("first", "second"):
        monkeypatch.setenv("HOME", str(tmp_path / name))
        _hosts(f"external_hosts: {{mini: {{ssh: {name}-PRIVATE}}, other: {{}}}}")
        assert load_hosts()["mini"].ssh == f"{name}-PRIVATE"
        assert _list(capsys, *flags) == [LOCAL, MINI, {"host": "studio", "connection": "unconfigured"}]
        assert _list(capsys) == [LOCAL, MINI, {"host": "other", "connection": "configured"}]
    _author(case, [])
    _commit(case)
    assert _list(capsys, *flags) == [LOCAL]
    assert load_hosts()["mini"].ssh == "second-PRIVATE"
    assert before.fleet == context.load_context(case.paths).fleet


def test_references_do_not_change_rendered_bots_permissions_or_services(staging_case):
    case = staging_case

    def render():
        plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
        # The compose receipt and manifest digest must follow the new source.
        # All generated runtime behavior should otherwise be identical.
        digest = hashlib.sha256(case.paths.fleet_yaml.read_bytes()).hexdigest().encode()
        outputs = {}
        for change in plan.changes:
            name = Path(change.target).name
            if name == "bot.conf":
                content = plan.content(change)
                assert digest in content
                outputs[change.target] = content.replace(digest, b"<manifest digest>")
            elif name != "composed.json":
                outputs[change.target] = change.after
        shutil.rmtree(plan.directory)
        return outputs

    baseline = render()
    _author(case, ["mini"])
    _hosts("external_hosts: {mini: {ssh: team-PRIVATE}}")
    assert render() == baseline


@pytest.mark.parametrize("bot", [False, True])
def test_generated_caller_sees_only_own_published_names(staging_case, monkeypatch, capsys, bot):
    case = staging_case
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    _author(case, ["mini"])
    _fleet(case.root, case.root / "local/other", "other", case.package)
    _commit(case)
    _hosts("external_hosts: {PRIVATE: {}}")
    _list(capsys, expected=4)
    assert main(["--root", str(case.root), "--fleet", "primary", "fleet", "show", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    from claudlobby.commands import host_list
    monkeypatch.setattr(host_list, "load_hosts", lambda: pytest.fail("generated caller read account routes"))
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(case.root))
    monkeypatch.setenv("FLEET_ROOT", str(case.root))
    monkeypatch.setenv("FLEET_NAME", "primary")
    if bot:
        monkeypatch.setenv("BOT_ID", "primary-manager")
        monkeypatch.setenv("BOT_DIR", str(case.paths.bot_runtime("primary-manager")))
    assert _list(capsys) == [LOCAL, {"host": "mini", "connection": "referenced"}]
    _list(capsys, "--fleet", "other", expected=4)
    monkeypatch.setenv("FLEET_ROOT", str(case.root / "local/other"))
    _list(capsys, expected=4)


@pytest.mark.parametrize("carrier", ["BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE",
                                      "FLEET_ROOT", "CLAUDLOBBY_TIMER_CONTEXT"])
def test_incomplete_carrier_never_falls_back_to_operator(carrier, monkeypatch, capsys):
    _hosts("external_hosts: {mini: {}}")
    monkeypatch.setenv(carrier, "incomplete")
    _list(capsys, expected=4)
