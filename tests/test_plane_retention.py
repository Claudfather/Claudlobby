"""Metric-sample retention (chunk 3a) — the family-scoped, ledger-safe
30-day DELETE.

The load-bearing laws (spec §F20/§10): retention deletes metric_samples
and NOTHING else; the ingest_ledger is NEVER touched (it is the dedupe
horizon); aging is by ingested_at (the ledger's forward clock, skew-safe),
never occurred_at. The pure logic is pinned without a timer; one CLI pin
over the real db proves the door; two composition pins prove the dormant
host-job wiring.
"""

from __future__ import annotations

import sqlite3
import subprocess
import json
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from claudlobby.plane.db import connect, db_path
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.retention import prune_metric_samples
from tests.conftest import constructed_env
from tests.plane_setup import initialize_plane
from tests.test_runtime_admission import git_current  # noqa: F401 — private Git installation

REPO = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 9, 2, 12, 0, 0, tzinfo=timezone.utc)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    (root / "state" / "plane").mkdir(parents=True)
    (root / "state" / "plane" / "capture.json").write_text('{"*": "full"}')
    return root


def _sample(root: Path, subj_alias="bot:f/erlich", **extra):
    initialize_plane(root)
    return emit_batch(root, [{
        "event_type": "metric_sample", "emitter": "keepalive", "fleet": "f", **extra,
        "payload": {"subject_kind": "bot_instance", "subject": subj_alias,
                    "metric": "bot.heartbeat", "value": {"state": "IDLE"}}}])


def _backdate_all(root: Path, days_old: float):
    """Rewrite ingested_at to <days_old> in the past — the field retention
    ages by — in both places where an ingest stamps it."""
    db = connect(db_path(root))
    old = (NOW - timedelta(days=days_old)).isoformat()
    try:
        db.execute("UPDATE metric_samples SET ingested_at = ?", (old,))
        db.execute("UPDATE ingest_ledger SET ingested_at = ?", (old,))
    finally:
        db.close()


def _counts(root: Path):
    db = sqlite3.connect(db_path(root))
    try:
        s = db.execute("SELECT COUNT(*) FROM metric_samples").fetchone()[0]
        led = db.execute("SELECT COUNT(*) FROM ingest_ledger").fetchone()[0]
        return s, led
    finally:
        db.close()


def test_old_samples_age_out_by_ingested_at(tmp_path):
    root = _root(tmp_path)
    _sample(root)
    _backdate_all(root, days_old=40)         # older than the 30d window
    conn = connect(db_path(root))
    try:
        res = prune_metric_samples(conn, now=NOW)
    finally:
        conn.close()
    assert res.deleted == 1
    assert _counts(root)[0] == 0


def test_fresh_samples_are_kept(tmp_path):
    root = _root(tmp_path)
    _sample(root)
    _backdate_all(root, days_old=5)          # inside the window
    conn = connect(db_path(root))
    try:
        res = prune_metric_samples(conn, now=NOW)
    finally:
        conn.close()
    assert res.deleted == 0
    assert _counts(root)[0] == 1


def test_the_ledger_is_never_touched(tmp_path):
    """THE invariant: retention deletes family rows only. The ledger is the
    dedupe horizon and its rows outlive every family row — deleting one
    would let a replayed old event re-ingest as new."""
    root = _root(tmp_path)
    _sample(root)
    _sample(root)
    _backdate_all(root, days_old=99)
    _, led_before = _counts(root)
    conn = connect(db_path(root))
    try:
        prune_metric_samples(conn, now=NOW)
    finally:
        conn.close()
    samples_after, led_after = _counts(root)
    assert samples_after == 0                 # both aged out
    assert led_after == led_before            # ledger untouched
    assert led_after == 2


def test_a_backfilled_row_is_kept_by_ingestion_not_occurrence(tmp_path):
    """Aging is by ingested_at, never occurred_at: a sample with an ANCIENT
    occurred_at but a recent ingested_at (a backfill / RTC-skewed carrier)
    stays — it is in the join window from when we LEARNED it. Deleting by
    occurred_at would silently drop live data."""
    root = _root(tmp_path)
    _sample(root)
    db = connect(db_path(root))
    try:
        # ancient occurrence, fresh ingestion
        db.execute("UPDATE metric_samples SET occurred_at = ?, ingested_at = ?",
                   ((NOW - timedelta(days=400)).isoformat(),
                    (NOW - timedelta(days=1)).isoformat()))
    finally:
        db.close()
    conn = connect(db_path(root))
    try:
        res = prune_metric_samples(conn, now=NOW)
    finally:
        conn.close()
    assert res.deleted == 0                   # kept: learned yesterday
    assert _counts(root)[0] == 1


def test_dry_run_reports_without_deleting(tmp_path):
    root = _root(tmp_path)
    _sample(root)
    _backdate_all(root, days_old=40)
    conn = connect(db_path(root))
    try:
        res = prune_metric_samples(conn, now=NOW, dry_run=True)
    finally:
        conn.close()
    assert res.candidates == 1 and res.deleted == 0
    assert _counts(root)[0] == 1              # still there


def _stamp(root: Path, days_old: list[float]):
    """One sample per entry, in this order, each recorded so many days ago."""
    for _ in days_old:
        _sample(root)
    db = connect(db_path(root))
    try:
        for seq, days in enumerate(days_old, 1):
            for table in ("metric_samples", "ingest_ledger"):
                assert db.execute(f"UPDATE {table} SET ingested_at = ? WHERE ingest_seq = ?",
                                  ((NOW - timedelta(days=days)).isoformat(), seq)).rowcount == 1
    finally:
        db.close()


class _Asked:
    """A connection that keeps what was asked of the samples, and how the database looks for it."""

    def __init__(self, conn):
        self.conn, self.plans = conn, []

    def execute(self, sql, params=()):
        if "metric_samples" in sql:
            self.plans += [row[3] for row in self.conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
        return self.conn.execute(sql, params)


@pytest.mark.parametrize("dry_run", [True, False])
def test_only_the_rows_before_the_first_young_one_are_looked_at(tmp_path, dry_run):
    root = _root(tmp_path)
    _stamp(root, [50, 45, 40, 35, 29, 20, 10, 1])
    conn = connect(db_path(root))
    asked = _Asked(conn)
    try:
        res = prune_metric_samples(asked, now=NOW, dry_run=dry_run)
        left = [row[0] for row in conn.execute("SELECT ingest_seq FROM metric_samples ORDER BY ingest_seq")]
    finally:
        conn.close()
    assert (res.candidates, res.deleted) == (4, 0 if dry_run else 4)
    assert left == ([1, 2, 3, 4] if dry_run else []) + [5, 6, 7, 8]
    assert len(asked.plans) == (1 if dry_run else 2)
    assert all("SEARCH metric_samples" in plan and "ingest_seq<?" in plan for plan in asked.plans), asked.plans


def test_an_old_time_behind_a_young_row_waits_for_its_place(tmp_path):
    """A clock that was wrong for a moment: the row goes once the rows around it are old."""
    root = _root(tmp_path)
    _stamp(root, [50, 45, 29, 400, 20, 10, 5, 1])
    conn = connect(db_path(root))
    try:
        assert prune_metric_samples(conn, now=NOW).deleted == 2
        assert prune_metric_samples(conn, now=NOW + timedelta(days=22)).deleted == 4
        left = [row[0] for row in conn.execute("SELECT ingest_seq FROM metric_samples ORDER BY ingest_seq")]
    finally:
        conn.close()
    assert left == [7, 8]


def test_custom_window_and_negative_refused(tmp_path):
    import pytest
    root = _root(tmp_path)
    _sample(root)
    _backdate_all(root, days_old=45)
    conn = connect(db_path(root))
    try:
        assert prune_metric_samples(conn, now=NOW, days=60).deleted == 0
        assert prune_metric_samples(conn, now=NOW, days=30).deleted == 1
        with pytest.raises(ValueError):
            prune_metric_samples(conn, now=NOW, days=-1)
    finally:
        conn.close()


# --- CLI door + composition ------------------------------------------------

def _cli(root: Path, *argv, cli, armed=True):
    env = constructed_env(CLAUDLOBBY_ROOT=root, CLAUDLOBBY_CLI=cli)
    # Opt-OUT since the defaults flip: absence RUNS, only an exact 0 stops it.
    env["PLANE_PRUNE_ENABLED"] = "1" if armed else "0"   # the launcher self-gate
    return subprocess.run(
        [str(cli), "--root", str(root),
         "plane", *argv], capture_output=True, text=True, timeout=120, env=env)


def test_cli_prune_dry_run_and_unselected_live_refusal(tmp_path, test_cli):
    root = _root(tmp_path)
    _sample(root)
    _backdate_all(root, days_old=40)
    dry = _cli(root, "prune", "--dry-run", cli=test_cli)
    assert dry.returncode == 0
    assert "would delete 1" in dry.stdout
    assert _counts(root)[0] == 1              # dry run kept it
    live = _cli(root, "prune", cli=test_cli)
    assert live.returncode == 7
    assert "prune refused" in live.stderr
    assert _counts(root)[0] == 1
    # Even the no-db live route requires an active selected release.
    empty = _cli(tmp_path / "nope", "prune", cli=test_cli)
    assert empty.returncode == 7


def test_selected_maintenance_refuses_stale_release_and_each_lane_stands_by_itself(git_current, test_cli, monkeypatch):
    from claudlobby.command_result import CommandFailure
    from claudlobby.commands.plane_maintenance import prune, spool
    from claudlobby.plane import retention
    from claudlobby.plane.spool import spool_dir

    installation, _snapshot = git_current
    root = installation.data_root
    (root / "state" / "plane").mkdir(parents=True, exist_ok=True)
    (root / "state" / "plane" / "capture.json").write_text('{"*": "full"}')
    _sample(root)
    _backdate_all(root, days_old=40)
    dry = _cli(root, "prune", "--dry-run", "--json", cli=test_cli)
    body = json.loads(dry.stdout)
    assert dry.returncode == 0 and body["data"]["metric_samples"] == 1
    assert body["data"]["dry_run"] is True and _counts(root)[0] == 1

    stale = "historical-identity"
    monkeypatch.setenv("CLAUDLOBBY_RELEASE_ID", stale)
    name = "ev_" + "c" * 32 + ".json"
    entry = spool_dir(root) / name
    entry.write_text("[]")
    for action in ("retry", "quarantine"):
        with pytest.raises(CommandFailure) as refused:
            spool(SimpleNamespace(root=root, fleet=None, seed=False,
                                  spool_action=action, name=name))
        assert refused.value.error.code == "release_mismatch"
        assert entry.exists()
    args = SimpleNamespace(root=root, fleet=None, seed=False, days=None, dry_run=False)
    with pytest.raises(CommandFailure) as refused:
        prune(args)
    assert refused.value.error.code == "release_mismatch"
    assert _counts(root)[0] == 1
    monkeypatch.delenv("CLAUDLOBBY_RELEASE_ID")

    with pytest.raises(CommandFailure) as drained:
        spool(SimpleNamespace(root=root, fleet=None, seed=False,
                              spool_action="retry", name=None))
    assert drained.value.error.code == "conflict"
    assert drained.value.data["quarantined"] == 1 and not entry.exists()
    next_name = "ev_" + "d" * 32 + ".json"
    next_entry = spool_dir(root) / next_name
    next_entry.write_text("{}")
    quarantined = spool(SimpleNamespace(root=root, fleet=None, seed=False,
                                        spool_action="quarantine", name=next_name))
    assert quarantined.data["quarantined"] is True and not next_entry.exists()

    original_system_lane = retention.prune_system_events
    def fail_system_lane(*_args, **_kwargs):
        raise sqlite3.OperationalError("forced second lane failure")
    monkeypatch.setattr(retention, "prune_system_events", fail_system_lane)
    with pytest.raises(CommandFailure) as failure:
        prune(args)
    assert failure.value.error.code == "commit_unknown"
    assert _counts(root)[0] == 0  # the samples had their own transaction before
    monkeypatch.setattr(retention, "prune_system_events", original_system_lane)
    committed = prune(args)
    assert committed.data["metric_samples"] == 0 and committed.data["first_pass_complete"] is True


def test_prune_job_ships_enrolled_and_reads_root():
    """Chunk N: retention ships ON. The rule says a door that DELETES DATA
    stays opt-in, and this is the one argued exception: what it deletes is raw
    per-minute SAMPLES past the 30-day incident-join window — the retention
    every metrics store does, and the reason the per-minute host probe is safe
    to ship on. The ledger is out of reach by construction (family-scoped
    DELETE, pinned elsewhere in this file), and the window stays the knob."""
    import yaml
    sysyaml = yaml.safe_load(
        (REPO / "claudlobby" / "system.yaml").read_text())
    job = sysyaml["host"]["jobs"]["plane-prune"]
    assert job.get("enroll", True) is True
    assert "plane-prune.sh" in job["script"]


def _launcher(root: Path, *argv, cli, armed):
    env = constructed_env(CLAUDLOBBY_ROOT=root, CLAUDLOBBY_CLI=cli)
    # Opt-OUT since the defaults flip: absence RUNS, only an exact 0 stops it.
    env["PLANE_PRUNE_ENABLED"] = "1" if armed else "0"
    return subprocess.run(
        ["bash", str(REPO / "claudlobby/_runtime_scripts" / "plane-prune.sh"), *argv],
        capture_output=True, text=True, timeout=120, env=env)


def test_launcher_runs_by_default_and_its_off_switch_is_LOUD(tmp_path, test_cli):
    """Opt-OUT since chunk N. The off half still deletes nothing AND says so:
    a plane growing without bound because a flag was set two months ago and
    forgotten is precisely what a silent skip buys."""
    root = _root(tmp_path)
    _sample(root)
    _backdate_all(root, days_old=40)
    off = _launcher(root, "--dry-run", cli=test_cli, armed=False)
    assert off.returncode == 0
    # REWRITTEN by the fold (F6): the loud line comes from the shared gate
    # (lib-common `switch_is_on`) now — same three facts, one definition.
    assert "plane-prune: OFF here" in off.stderr
    assert "PLANE_PRUNE_ENABLED=0" in off.stderr
    assert "accumulate without bound" in off.stderr
    assert _counts(root)[0] == 1              # off touched nothing
    on = _launcher(root, cli=test_cli, armed=True)
    assert on.returncode == 7
    assert "prune refused" in on.stderr
    assert _counts(root)[0] == 1              # unselected host is untouched


def test_launcher_prunes_with_no_flag_at_all(tmp_path, test_cli):
    """Absence is ON — the flip itself. Fails if `${FLAG:-0}` comes back."""
    root = _root(tmp_path)
    _sample(root)
    _backdate_all(root, days_old=40)
    env = constructed_env(CLAUDLOBBY_ROOT=root, CLAUDLOBBY_CLI=test_cli)
    r = subprocess.run(["bash", str(REPO / "claudlobby/_runtime_scripts" / "plane-prune.sh")],
                       capture_output=True, text=True, timeout=120, env=env)
    assert r.returncode == 7, r.stderr
    assert "prune refused" in r.stderr
    assert _counts(root)[0] == 1


@pytest.mark.parametrize("days", ["-1", "1000000"])
def test_cli_negative_window_is_a_clean_refusal(tmp_path, test_cli, days):
    """r-gauntlet: --days -1 (a future cutoff that would delete
    EVERYTHING) is a ContractViolation → rc 2, never a raw traceback."""
    root = _root(tmp_path)
    _sample(root)
    r = _cli(root, "prune", "--days", days, cli=test_cli)
    assert r.returncode == 2
    assert "Traceback" not in r.stderr
    assert _counts(root)[0] == 1              # nothing deleted


def test_prune_huge_window_refuses_before_any_storage_effect(tmp_path, monkeypatch):
    from claudlobby.command_result import CommandFailure
    from claudlobby.commands import plane_maintenance

    monkeypatch.setattr(plane_maintenance, "_root", lambda _args: tmp_path)
    args = SimpleNamespace(days=1000000, dry_run=True)
    with pytest.raises(CommandFailure) as failure:
        plane_maintenance.prune(args)
    assert failure.value.error.code == "invalid_argument"
    assert list(tmp_path.iterdir()) == []


def test_prune_launcher_is_thin_and_root_flag_precedes_subcommand():
    body = (REPO / "claudlobby/_runtime_scripts" / "plane-prune.sh").read_text()
    # --root is global and MUST precede the subcommand (the plane-daemon
    # smoke caught the inverted order as a real argparse refusal)
    assert 'exec "$CLAUDLOBBY_CLI" --root "$CLAUDLOBBY_ROOT" plane prune "$@"' in body
    assert "_claudlobby_require_cli" in body


def test_host_prune_timer_arms_from_the_host_tier(tmp_path, monkeypatch):
    """Closed timer environments carry the resolved host flag only to prune.

    Retention ships on: exact 0 disarms its script, and an absent flag leaves
    that default intact. Explicit enroll:false still suppresses the unit.
    """
    import shlex
    from tests.package_fixtures import git_package
    from claudlobby.paths import Paths
    from claudlobby.installation import parse_git_unit_argv
    import claudlobby.composer as comp
    import claudlobby.env_tiers as et

    root = tmp_path / "root"
    root.mkdir()
    paths = Paths(root=root, package=git_package(root))
    # Use shipped job definitions, not an ignored root/claudlobby/system.yaml.
    canonical = comp.load_host_jobs()
    jobs = {name: dict(canonical[name]) for name in ('plane-prune', 'claude-update')}
    assert jobs['plane-prune'].get('enroll', True) is True
    assert jobs['plane-prune']['script'] == '$CLAUDLOBBY_NATIVE_DIR/plane-prune.sh'
    monkeypatch.setattr(comp, 'load_host_jobs', lambda: jobs)
    host_env = tmp_path / 'host.env'
    def tiers(_paths, bot_name=None, fleet_name=None):
        assert _paths == paths and bot_name is fleet_name is None
        return [et.EnvTier('host', host_env, 'present'),
                et.EnvTier('root', root / '.env', 'absent')]
    monkeypatch.setattr(et, 'read_tiers', tiers)

    # Real dotenv/cascade parsing, over private explicit host-tier bytes.
    host_env.write_text('PLANE_PRUNE_ENABLED=1\n')
    out = comp.compose_host_timers(paths)
    svc = (out / 'claudlobby-plane-prune.service').read_text()
    assert 'Environment=PLANE_PRUNE_ENABLED=1' in svc
    executable = next(line.partition('=')[2] for line in svc.splitlines() if line.startswith('ExecStart='))
    entry = parse_git_unit_argv(shlex.split(executable))
    assert (entry.unit, entry.mode, entry.command) == ('claudlobby-plane-prune', 'oneshot',
        (str(paths.package.runtime_native / 'plane-prune.sh'),))
    assert 'PLANE_PRUNE_ENABLED' not in (out / 'claudlobby-claude-update.service').read_text()

    host_env.write_text('PLANE_PRUNE_ENABLED=0\n')
    out = comp.compose_host_timers(paths)
    assert 'Environment=PLANE_PRUNE_ENABLED=0' in (out / 'claudlobby-plane-prune.service').read_text()
    assert 'PLANE_PRUNE_ENABLED' not in (out / 'claudlobby-claude-update.service').read_text()

    host_env.write_text('')
    out = comp.compose_host_timers(paths)
    assert 'PLANE_PRUNE_ENABLED' not in (out / 'claudlobby-plane-prune.service').read_text()
    jobs['plane-prune']['enroll'] = False
    comp.compose_host_timers(paths)
    assert not any((out / ('claudlobby-plane-prune.' + suffix)).exists()
                   for suffix in ('service', 'timer', 'plist'))
    assert (out / 'claudlobby-claude-update.service').is_file()


# --- #1751: the metric_sample prune watermark ------------------------------

def test_a_replayed_sample_survives_its_own_prune(tmp_path):
    """An ack-lost retry resends a sample that was pruned since: the watermark
    lets it classify as a duplicate instead of refusing the batch."""
    root = _root(tmp_path)
    (first,) = _sample(root)
    _backdate_all(root, days_old=40)
    conn = connect(db_path(root))
    try:
        assert prune_metric_samples(conn, now=NOW).deleted == 1
    finally:
        conn.close()
    replay = _sample(root, event_id=first.event_id)
    assert [o.status for o in replay] == ["duplicate"]
