"""Synthetic installed reads and deterministic paired costs. No live targets."""
import json
from pathlib import Path
import subprocess
import sys
from time import perf_counter_ns

import pytest

from claudlobby.active_config import publish_current_config, snapshot_from_plan
from claudlobby.canary_fixture import commit_fixture, install_fixture
from claudlobby.config_plan import ConfigPlanBuilder
from claudlobby.installation import Installation
from claudlobby.resources import get_resources
from harness import cost_inventory as bench
from harness.cost_inventory_trace import _read_only
from tests.conftest import constructed_env


def scenario(**changes):
    return {"machine": "mac", "mode": "score", "case": "bots", "load": "loaded",
            "transport": "local", "scope": "alpha",
            "arms": [{"install": "/private/fixture", "home": "/private/home",
                      "revision": rev, "fingerprint": "b" * 64} for rev in bench.GATE_REVISIONS],
            "fleets": {name: {"manager": "chief", "sessions": {"chief": "ready", "peer": "absent"}}
                       for name in ("alpha", "beta")}, **changes}


def frame(spec):
    _, rows, coverage = bench.workload(spec)
    stamp = "2026-10-01T12:00:01+00:00"
    items = [dict(host="local", fleet=f, bot_id=b, role=r, session=s, observed_at=stamp)
             for f, b, r, s in rows]
    return dict(schema_version=1, command="bot.list", ok=True, error=None, data=dict(
        directory_version=1, source="committed", source_revision=spec["arms"][0]["revision"],
        config_fingerprint="b" * 64, observed_at=stamp, items=items, coverage=coverage, warnings=[]))


def test_installed_read_matches_trace_and_outer_clock(tmp_path):
    # Reuse the real offline install helper. No native placement or bot boot.
    install = Installation(tmp_path / "install", tmp_path / "data")
    install.data_root.mkdir()
    repo = Path(__file__).resolve().parents[1]
    install_fixture(install, get_resources(), repo / "claudlobby", repo / "requirements-runtime.lock")
    commit_fixture(install)
    rev = install.preflight()
    spec = scenario(case="fleet")
    builder = ConfigPlanBuilder(install.data_root, fleets=tuple(spec["fleets"]),
                                effects={"fleet_sources": {}, "fleet_manifests": {}, "units": []})
    for name in spec["fleets"]:
        manifest = install.data_root / "local" / name / "fleet.yaml"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(f"fleet:\n  name: {name}\n  manager: chief\n  bots:\n"
                            "    chief: {expertise: [orchestration]}\n    peer: {expertise: [testing]}\n")
        builder.effects["fleet_manifests"][name] = str(manifest)
        builder.effects["fleet_sources"][name] = {
            kind: {"path": str(path), "sha256": builder.input_content(path)}
            for kind, path in (("fleet", manifest), ("projects", manifest.parent / "projects.yaml"))}
    snapshot = snapshot_from_plan(builder.freeze(rev), install, rev)
    publish_current_config(snapshot, installation=install, expected_previous=None)
    arm = dict(install=str(install.directory), home=str(tmp_path), revision=rev,
               fingerprint=snapshot["fingerprint"])
    seen = set()
    start = perf_counter_ns()
    plain = bench.sample(arm, bench.workload(spec), "local", seen)
    outer = perf_counter_ns() - start
    assert plain["errors"] == [] and plain["rows"] == 2 and "timings" not in plain
    assert 0 < plain["wall_ms"] <= outer / 1e6
    timed = bench.sample(arm, bench.workload(spec), "local", seen, trace=True)
    assert timed["errors"] == [] and timed["identity"] and timed["rows"] == 2
    counters = timed["timings"]
    for phase in ("parser", "publication", "stamp", "emit"):
        assert counters["calls"][phase] == 1
    assert 0 < counters["runtime_ms"] <= timed["wall_ms"]
    assert len(json.dumps(counters)) < 4096 and "alpha" not in json.dumps(counters)


@pytest.mark.parametrize("case", ["bots", "running", "scoped", "scoped_running"])
def test_partial_peers_and_lost_rows(case):
    spec = scenario(mode="fault", case=case)
    spec["fleets"]["alpha"]["sessions"]["slow"] = "unknown"
    response = frame(spec)
    response.update(ok=False, error=dict(code="unavailable", message="/private/ignored"))
    seen = set()

    def audit():
        return bench.assess(json.dumps(response), 6, spec["arms"][0], bench.workload(spec), seen)

    assert audit()["errors"] == []
    assert audit()["errors"] == ["freshness"]
    response["data"]["items"].pop(0)
    failure = audit()
    assert failure["missing"] == [1] and not failure["identity"] and "rows" in failure["errors"]
    assert "private" not in json.dumps(failure)


def test_read_checks_role_scope_provenance_and_counts():
    spec = scenario()
    response = frame(spec)
    response["data"]["items"][0].update(role="worker", host="private")
    response["data"].update(source_revision="incorrect")
    response["data"]["coverage"]["ready"] += 1
    failed = bench.assess(json.dumps(response), 0, spec["arms"][0], bench.workload(spec), set())
    assert failed["errors"] == ["publication", "coverage", "rows"]
    assert "private" not in json.dumps(failed)


def test_counterbalanced_rounds_tail_and_redaction(tmp_path, capsys, monkeypatch):
    calls = []

    def observe(arm, *_):
        calls.append("AB"[bench.GATE_REVISIONS.index(arm["revision"])])
        return {"wall_ms": 2222 if len(calls) > 60 else 1900 if calls[-1] == "A" else 1800,
                "errors": []}
    monkeypatch.setattr(bench, "sample", observe)
    path = tmp_path / "fixture"
    path.write_text(json.dumps(scenario()))
    assert bench.benchmark(path) == 0
    assert "".join(calls) == "AB" + "ABBA" * 7 + "AB" + "BAAB" * 7 + "BA"
    lines = capsys.readouterr().out
    assert all(marker not in lines for marker in ("private", "alpha", "chief", "fingerprint"))
    summary = json.loads(lines.splitlines()[-1])
    assert summary["A"] == dict(n=30, timed=30, failures=0, median_ms=1900, max_ms=2222,
                                p95_ms=1900, target="met")
    assert summary["paired_threshold"] is True


def test_errors_are_retained_in_tail_and_cancel_claims(tmp_path, capsys, monkeypatch):
    # Last two pairs are AB then BA. Both long samples belong to A.
    values = iter([1] * 58 + [2300, 1, 1, 3200])

    def observe(*args):
        value = next(values)
        return {"wall_ms": value, "errors": ["rows"] if value == 2300 else []}
    monkeypatch.setattr(bench, "sample", observe)
    path = tmp_path / "fixture"
    path.write_text(json.dumps(scenario()))
    assert bench.benchmark(path) == 1
    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert summary["A"]["p95_ms"] == 2300 and summary["A"]["failures"] == 1
    assert summary["A"]["target"] == "missed" and not summary["paired_threshold"]


@pytest.mark.parametrize("ok", [True, False])
def test_zero_gate_calls_need_both_controls(ok, tmp_path, capsys, monkeypatch):
    def observe(arm, expected, transport, seen, trace, control):
        bad = control and not ok and arm["revision"] == bench.GATE_REVISIONS[1]
        row = {"errors": ["positive_control"] if bad else [], "wall_ms": 110}
        if trace:
            row["timings"] = {"calls": {"gate": int(control and not bad)}}
        return row
    monkeypatch.setattr(bench, "sample", observe)
    side = tmp_path / "private"
    path = tmp_path / "fixture"
    path.write_text(json.dumps(scenario(mode="screen", timings=str(side))))
    assert bench.benchmark(path) == int(not ok)
    lines = capsys.readouterr().out
    assert "p95" not in lines and "calls" not in lines
    verdict = json.loads(lines.splitlines()[-1])
    assert verdict["gate_screen"] == ("no_demonstrated_effect" if ok else "invalid")
    assert verdict["B"]["n"] == 5
    assert len(side.read_text().splitlines()) == 12 and side.stat().st_mode & 0o777 == 0o600
    assert bench.benchmark(path) == 2  # never overwrite evidence


def test_inventory_entry_cannot_start_default_lifecycle(tmp_path):
    path = tmp_path / "private"
    path.write_text('{"case":"secret_value"}')
    run = subprocess.run([sys.executable, bench.TRACE.with_name("cost_baseline.py"), "--inventory", path],
                         env=constructed_env(), text=True, capture_output=True, timeout=30)
    assert run.returncode == 2 and not run.stdout
    assert "Invalid inventory scenario" in run.stderr and "secret_value" not in run.stderr


def test_failed_master_or_fresh_fallback_cannot_count_as_reuse(tmp_path, monkeypatch):
    home = tmp_path / ".config/claudlobby"
    home.mkdir(parents=True)
    (home / "hosts.yaml").write_text("external_hosts: {desk: {ssh: dedicated}}")
    env = bench.environment(tmp_path, tmp_path)
    arm = {"host": "desk"}
    settings = "controlmaster false\n"
    attempts = []

    def fake_ssh(argv, **kwargs):
        attempts.append(argv)
        assert argv[0] == "ssh" and argv[-2:] == ["--", "dedicated"]
        assert kwargs["stderr"] is subprocess.DEVNULL
        if argv[1] == "-G":
            return subprocess.CompletedProcess(argv, 0, settings)
        assert argv[1:3] == ["-O", "check"]
        raise subprocess.CalledProcessError(255, argv)

    monkeypatch.setattr(subprocess, "run", fake_ssh)
    assert bench.transport_check("fresh", arm, env)
    settings += "controlpath /private/socket\n"
    assert not bench.transport_check("fresh", arm, env)
    assert not bench.transport_check("reused", arm, env)
    assert len(attempts) == 3
    settings += "proxycommand false\n"
    assert not bench.transport_check("reused", arm, env)
    assert len(attempts) == 5


def test_wrapper_only_takes_inventory_routes():
    assert _read_only(["--host", "desk", "--json", "--fleet", "office", "bot", "list", "--running"])
    assert _read_only(["host", "operator-stdio", "--json"])
    assert not _read_only(["--json", "message", "send"])
    assert not _read_only(["--json", "bot", "stop"])


def test_gate_control_needs_catalog_and_positive_count(tmp_path, monkeypatch):
    from types import SimpleNamespace
    install = SimpleNamespace(cli=tmp_path / "cli", environment=tmp_path, data_root=tmp_path)
    install.cli.touch()
    monkeypatch.setattr(bench, "read_installation", lambda *_: install)
    arm = {"install": str(tmp_path), "home": str(tmp_path)}
    counters = {}
    def control(argv, env, cwd):
        Path(argv[-2]).write_text(json.dumps({"calls": counters}))
        return 1, 0, b""

    monkeypatch.setattr(bench, "measure", control)
    for expected in (["positive_control"], ["positive_control"], []):
        row = bench.sample(arm, None, "local", set(), trace=True, control=True)
        assert row["errors"] == expected
        counters["catalog_initial" if counters else "gate"] = 1
