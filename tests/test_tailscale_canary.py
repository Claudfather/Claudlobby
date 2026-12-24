"""harness/tailscale-canary.py: the weekly canary's checks, against fixture answers."""
import importlib.util
import json
from pathlib import Path

import yaml

from claudlobby.plane import native_versions

ROOT = Path(__file__).resolve().parents[1]
LEAF = ROOT / "claudlobby/preinstall/linux-system-v1.sh"
WORKFLOW = ROOT / ".github/workflows/tailscale-canary.yml"
NEWEST = "1.106.6-1-t30c547a20-g232ccd588"  # a stable release whose stamp carries a change count


def canary():
    spec = importlib.util.spec_from_file_location("tailscale_canary", ROOT / "harness/tailscale-canary.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_status_checks_admit_a_newer_release_and_name_each_shape_change():
    check = canary().check_status
    status = {"Version": NEWEST, "BackendState": "NeedsLogin", "TUN": True}
    assert check(status, native_versions.qualified) == []
    assert check({**status, "Version": "1.98.0-t1a2b3c4d5-g6e7f8a9b0"}, native_versions.qualified) == [
        "version_not_admitted"]
    assert check({**status, "Version": "1.106.4"}, native_versions.qualified) == ["version_not_admitted"]
    assert check({"Version": NEWEST, "BackendState": 1, "TUN": "yes"}, native_versions.qualified) == [
        "backend_state_shape", "tun_shape"]
    assert check(None, native_versions.qualified) == ["status_shape"]


def test_serve_checks_require_the_etag_and_the_readers_schema():
    module = canary()
    leaf = module.sealed_leaf(LEAF)
    assert module.check_serve('"etag"', None, leaf.serve_schema) == []
    assert module.check_serve('"etag"', {"TCP": {}, "Web": {}}, leaf.serve_schema) == []
    assert module.check_serve(None, None, leaf.serve_schema) == ["serve_config_etag_missing"]
    assert module.check_serve("a\nb", None, leaf.serve_schema) == ["serve_config_etag_missing"]
    assert module.check_serve('"etag"', {"FutureField": {}}, leaf.serve_schema) == ["serve_config_schema"]


def test_root_mode_reads_through_the_sealed_artifacts_own_door(monkeypatch, capsys):
    module = canary()
    real = module.sealed_leaf
    reads = []

    def sealed(path):
        leaf = real(path)

        class Door:
            def __call__(self, method, endpoint, body=None, etag=None):
                reads.append((method, endpoint))
                answers = {"status": {"Version": NEWEST, "BackendState": "NeedsLogin", "TUN": True},
                           "profiles/current": {"ID": ""}, "serve-config": None}
                return 200, '"etag"' if endpoint == "serve-config" else None, answers[endpoint]
        leaf.LocalAPI = Door
        return leaf
    monkeypatch.setattr(module, "sealed_leaf", sealed)
    assert module.main(["canary", "root", str(LEAF)]) == 0
    assert json.loads(capsys.readouterr().out) == {"mode": "root", "version": NEWEST, "admitted": True,
                                                   "failures": []}
    assert reads == [("GET", "status"), ("GET", "profiles/current"), ("GET", "serve-config")]


def test_a_refusal_from_the_door_fails_the_canary(monkeypatch, capsys):
    module = canary()
    real = module.sealed_leaf

    def sealed(path):
        leaf = real(path)

        class Door:
            def __call__(self, method, endpoint, body=None, etag=None):
                raise leaf.Refusal("not_native_daemon")
        leaf.LocalAPI = Door
        return leaf
    monkeypatch.setattr(module, "sealed_leaf", sealed)
    assert module.main(["canary", "root", str(LEAF)]) == 1
    assert json.loads(capsys.readouterr().out)["failures"] == ["refused:not_native_daemon"]


def test_the_workflow_runs_both_modes_and_files_only_on_schedule():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    triggers = workflow[True]  # YAML reads the bare key on as true
    assert triggers["schedule"] == [{"cron": "17 6 * * 1"}] and "workflow_dispatch" in triggers
    runs = [step.get("run", "") for step in workflow["jobs"]["qualify"]["steps"]]
    assert any("https://tailscale.com/install.sh" in run for run in runs)
    assert any(run.startswith("sudo /usr/bin/python3 -I -B harness/tailscale-canary.py root "
                              "claudlobby/preinstall/linux-system-v1.sh") for run in runs)
    assert any(run.startswith(".venv/bin/python harness/tailscale-canary.py user") for run in runs)
    report = workflow["jobs"]["report"]
    assert report["if"] == "failure() && github.event_name == 'schedule'"
    assert report["permissions"] == {"issues": "write"} and workflow["permissions"] == {"contents": "read"}
    assert "--label tailscale-canary" in report["steps"][0]["run"]
