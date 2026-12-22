"""#1721 — the scheduled vault door: does it run, record, and page ONCE?

Claudron's sync fires only at session boundaries, under a 2s hook budget,
reporting to a log inside the vault it is failing to sync. When a live host
wedged, every sync refused for twelve days printing success-shaped output and
nothing scheduled ever looked. This job is the thing that notices.

Every test drives the REAL `claudlobby/_runtime_scripts/vault-sync.sh` with a stubbed `claudron` whose
envelope the test controls — the script's contract is that it parses that
envelope and never the text, so the stub is the whole seam.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from claudlobby.plane.db import connect_ro, db_path
from tests.conftest import constructed_env
from tests.test_plane_events_door import _serving

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "claudlobby/_runtime_scripts" / "vault-sync.sh"


def _claudron_stub(bindir: Path, *, sync_json: str, sync_rc: int = 0,
                   check_json: str | None = None, check_rc: int | None = None) -> Path:
    """A `claudron` on PATH whose two subcommands answer what the test says.

    Default: no `--check` flag at all (rc 2, argparse's usage error) — the CLI
    contract's signal for an engine that predates the health door, which is
    every engine shipping today. A test wanting a verdict passes `check_json`.

    The payloads are shell-quoted, NOT json.dumps'd: the first version double-
    encoded them, so the stub printed an escaped JSON *string* where the script
    expected an object — and every envelope test failed against code that was
    correct. The tests caught a defect in the tests.
    """
    if check_rc is None:
        check_rc = 0 if check_json is not None else 2
    bindir.mkdir(parents=True, exist_ok=True)
    stub = bindir / "claudron"
    stub.write_text(
        "#!/bin/bash\n"
        'for a in "$@"; do\n'
        '  if [ "$a" = "--check" ]; then\n'
        f"    printf '%s' {shlex.quote(check_json or '')}\n"
        f"    exit {check_rc}\n"
        "  fi\n"
        "done\n"
        f"printf '%s' {shlex.quote(sync_json)}\n"
        f"exit {sync_rc}\n"
    )
    stub.chmod(0o755)
    return stub


def _root(tmp_path: Path, vaults: dict[str, str]) -> Path:
    """An install root whose bots declare the given {bot: vault_path}."""
    root = tmp_path / "install"
    (root / "state").mkdir(parents=True)
    (root / "lib").mkdir(parents=True, exist_ok=True)
    bots = root / "local" / "demo" / "runtime" / "bots"
    for bot, vault in vaults.items():
        d = bots / bot
        d.mkdir(parents=True)
        Path(vault).mkdir(parents=True, exist_ok=True)
        (d / "bot.conf").write_text(f'export CLAUDRON_VAULT_PATH="{vault}"\n')
    return root


# The identity vars a BOT SESSION exports, which this job must never inherit
# (review). vault-sync runs as a HOST job: it has no fleet, so `resolve_bots_dir`
# is supposed to land on the fleet-less root path and the recipient is supposed to
# come from the declaration. But that resolver's own fallback chain is
# `${CLAUDLOBBY_FLEET:-${FLEET_NAME:-}}`, so a run launched from inside a bot
# session silently substitutes the CALLING bot's fleet for the shape under test --
# measured by the reviewer, whose contaminated run anchored the event on their own
# fleet while the scrubbed run anchored it on the host. A test that inherits them
# passes by contamination.
_BOT_IDENTITY_VARS = (
    "FLEET_NAME",
    "CLAUDLOBBY_FLEET",
    "BOT_DIR",
    "BOT_ID",
    "CLAUDLOBBY_ALERT_MANAGER",
)


def _scrubbed_env(root: Path, bindir: Path, **env) -> dict:
    """Only the test may supply bot identity or an alert destination."""
    e = constructed_env(CLAUDLOBBY_ROOT=root)
    e["PATH"] = f"{bindir}:{e['PATH']}"
    e.update(env)
    return e


def _run(root: Path, bindir: Path, **env):
    return subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True,
                          env=_scrubbed_env(root, bindir, **env), timeout=120)


OK = json.dumps({"ok": True, "data": {"detail": "up to date", "ahead": 0,
                                      "behind": 0, "uncommitted": 0}})
REFUSED = json.dumps({"ok": False, "error":
                      "refusing to sync: a rebase is stopped part-way"})


class TestDiscoveryIsARead:
    def test_it_finds_the_vault_from_bot_conf_not_a_declaration(self, tmp_path):
        """The vault is ALREADY composed into every bot.conf. A host-level
        field would be a second copy of that fact, and a second copy is how
        the two drift."""
        vault = tmp_path / "vault-a"
        root = _root(tmp_path, {"worker": str(vault)})
        _claudron_stub(tmp_path / "bin", sync_json=OK)
        r = _run(root, tmp_path / "bin")
        assert r.returncode == 0, r.stderr
        log = (root / "state" / "vault-sync.log").read_text()
        assert "vault:vault-a" in log and "ok=1" in log

    def test_two_bots_on_ONE_vault_are_one_subject(self, tmp_path):
        """Deduped by real path: two fleets pointing at one vault must be one
        subject on the plane, not two half-populated ones."""
        vault = tmp_path / "shared-vault"
        root = _root(tmp_path, {"a": str(vault), "b": str(vault)})
        _claudron_stub(tmp_path / "bin", sync_json=OK)
        r = _run(root, tmp_path / "bin")
        assert r.returncode == 0, r.stderr
        log = (root / "state" / "vault-sync.log").read_text()
        assert log.count("vault:shared-vault: ok=") == 1, log

    def test_no_vault_anywhere_says_so_rather_than_passing_silently(self, tmp_path):
        """A silent zero reads exactly like a broken walk."""
        root = _root(tmp_path, {})
        _claudron_stub(tmp_path / "bin", sync_json=OK)
        r = _run(root, tmp_path / "bin")
        assert r.returncode == 0, r.stderr
        assert "no vault discovered" in (root / "state" / "vault-sync.log").read_text()

    def test_no_claudron_on_PATH_is_a_noop_not_a_failure(self, tmp_path):
        root = _root(tmp_path, {"worker": str(tmp_path / "v")})
        empty = tmp_path / "emptybin"
        empty.mkdir()
        e = dict(os.environ)
        # /usr/bin:/bin so `bash` itself still resolves — emptying PATH
        # entirely tests nothing but the harness. claudron is not in either.
        e.update({"CLAUDLOBBY_ROOT": str(root),
                  "PATH": f"{empty}:/usr/bin:/bin",
                  "PLANE_EMIT_DISABLED": "1"})
        r = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True,
                           env=e, timeout=120)
        assert r.returncode == 0
        assert "not on PATH" in (root / "state" / "vault-sync.log").read_text()


class TestTheEnvelopeIsParsedNeverGrepped:
    def test_a_refusal_is_recorded_as_not_ok(self, tmp_path):
        root = _root(tmp_path, {"w": str(tmp_path / "v")})
        _claudron_stub(tmp_path / "bin", sync_json=REFUSED, sync_rc=1)
        r = _run(root, tmp_path / "bin")
        assert r.returncode == 0, r.stderr
        log = (root / "state" / "vault-sync.log").read_text()
        assert "ok=0" in log and "claudron sync failed (rc=1)" in log

    def test_a_refusal_whose_envelope_says_ok_true_is_still_not_ok(self, tmp_path):
        """#1970: Claudron before 0.5.3 printed "ok": true for a refused sync,
        exiting 1 with the reason in data.detail. The job keyed on `ok` and
        recorded every refusal as a success, so nothing ever paged."""
        lying = json.dumps({"ok": True, "command": "sync", "errors": [], "warnings": [],
                            "data": {"pulled": False, "pushed": False, "committed": False,
                                     "quarantined": [],
                                     "detail": "refusing to sync: HEAD is on 'main' and the "
                                               "vault's default branch cannot be determined"}})
        root = _root(tmp_path, {"w": str(tmp_path / "v")})
        _claudron_stub(tmp_path / "bin", sync_json=lying, sync_rc=1)
        r = _run(root, tmp_path / "bin")
        assert r.returncode == 0, r.stderr
        log = (root / "state" / "vault-sync.log").read_text()
        assert "ok=0" in log and "claudron sync failed (rc=1)" in log

    def test_an_engine_without_check_records_unknown_and_STILL_SYNCS(self, tmp_path):
        """rc 2 is argparse's usage error — an older engine, not a failing
        vault. Recording a state this job invented would be the very
        success-shaped output the program exists to end."""
        root = _root(tmp_path, {"w": str(tmp_path / "v")})
        _claudron_stub(tmp_path / "bin", sync_json=OK, check_rc=2)
        r = _run(root, tmp_path / "bin")
        assert r.returncode == 0, r.stderr
        log = (root / "state" / "vault-sync.log").read_text()
        assert "no 'sync --check'" in log
        assert "state=unknown" in log
        assert "ok=1" in log, "the sync must still run — the verdict is a report, not a gate"

    def test_a_check_verdict_is_recorded_when_the_engine_has_one(self, tmp_path):
        root = _root(tmp_path, {"w": str(tmp_path / "v")})
        _claudron_stub(tmp_path / "bin", sync_json=OK,
                       check_json=json.dumps({"ok": True, "data": {"state": "clean"}}))
        r = _run(root, tmp_path / "bin")
        assert "state=clean" in (root / "state" / "vault-sync.log").read_text()

    def test_no_envelope_at_all_is_not_ok(self, tmp_path):
        """Absence of output is not success — the #142 shape."""
        root = _root(tmp_path, {"w": str(tmp_path / "v")})
        _claudron_stub(tmp_path / "bin", sync_json="", sync_rc=1)
        r = _run(root, tmp_path / "bin")
        log = (root / "state" / "vault-sync.log").read_text()
        assert "ok=0" in log and "no envelope" in log


class TestPagingIsDebouncedOnSTATECHANGE:
    """A wedged vault is wedged until somebody fixes it — it is not a burst.
    Paging every 15 minutes about a still-true condition is how an operator
    learns to mute the channel, and then the one that matters is muted too."""

    def _marker(self, root):
        d = root / "state" / "vault-sync"
        return sorted(d.glob("*.last")) if d.is_dir() else []

    def test_first_failure_arms_and_a_second_identical_one_does_not(self, tmp_path):
        root = _root(tmp_path, {"w": str(tmp_path / "v")})
        _claudron_stub(tmp_path / "bin", sync_json=REFUSED, sync_rc=1)
        _run(root, tmp_path / "bin")
        marks = self._marker(root)
        assert marks, "the first failure must record a state"
        first = marks[0].read_text()
        assert first == "bad:unknown"
        _run(root, tmp_path / "bin")
        assert marks[0].read_text() == first, "an unchanged state must not re-arm"

    def test_recovery_flips_the_marker_back(self, tmp_path):
        root = _root(tmp_path, {"w": str(tmp_path / "v")})
        _claudron_stub(tmp_path / "bin", sync_json=REFUSED, sync_rc=1)
        _run(root, tmp_path / "bin")
        assert self._marker(root)[0].read_text().startswith("bad:")
        _claudron_stub(tmp_path / "bin", sync_json=OK)
        _run(root, tmp_path / "bin")
        assert self._marker(root)[0].read_text() == "ok"

    def test_a_clean_run_from_scratch_records_ok_and_pages_nothing(self, tmp_path):
        """The positive control for the debounce: a healthy vault must not
        produce a recovery notice it never needed."""
        root = _root(tmp_path, {"w": str(tmp_path / "v")})
        _claudron_stub(tmp_path / "bin", sync_json=OK)
        r = _run(root, tmp_path / "bin")
        assert r.returncode == 0
        assert self._marker(root)[0].read_text() == "ok"


class TestItShipsDormant:
    def test_the_host_job_is_enroll_false(self):
        import yaml

        d = yaml.safe_load((REPO / "claudlobby" / "system.yaml").read_text())
        job = d["host"]["jobs"]["vault-sync"]
        assert job["enroll"] is False, (
            "armed, this job commits and pushes on every host it runs on")
        assert job["script"] == "$CLAUDLOBBY_NATIVE_DIR/vault-sync.sh"

    def test_the_switch_row_exists_so_doctor_can_SEE_the_off_door(self):
        """Without the row the switches rung cannot list it, and a door nobody
        can see is a door nobody has."""
        from claudlobby import switches as sw

        row = next(s for s in sw.SWITCHES if s.key == "vault-sync")
        assert row.polarity == sw.OPT_IN and row.job == "vault-sync"
        assert row.why_opt_in, "an opt-in must NAME what keeps it off"


# --- the env scrub is a BEHAVIOUR, so it gets a pin that can fail -------------
# The contaminants are set BY THE TEST, never read from the ambient environment.
# A test asserting "FLEET_NAME is absent" against a host that never exported it
# passes with the scrub deleted -- it would be green on every machine a developer
# used and blind in CI, which is #1169's exact shape. Setting them here is what
# makes the assertion capable of failing.
def test_the_subprocess_env_drops_ambient_bot_identity(monkeypatch, tmp_path):
    for var in _BOT_IDENTITY_VARS:
        monkeypatch.setenv(var, f"contaminant-{var.lower()}")

    e = _scrubbed_env(tmp_path / "root", tmp_path / "bin")

    leaked = {v: e[v] for v in _BOT_IDENTITY_VARS if v in e}
    assert not leaked, (
        f"a host job inherited the calling session's identity: {leaked}. "
        "resolve_bots_dir falls back through CLAUDLOBBY_FLEET/FLEET_NAME, so this "
        "run would exercise the caller's fleet instead of the fleet-less shape."
    )


def test_a_deliberate_override_still_wins_over_the_scrub(monkeypatch, tmp_path):
    # The scrub must remove AMBIENT identity without disarming a test that sets one
    # on purpose -- the routing tests declare CLAUDLOBBY_ALERT_MANAGER, and a scrub
    # applied after **env would silently drop it and quietly stop testing routing.
    monkeypatch.setenv("CLAUDLOBBY_ALERT_MANAGER", "ambient-should-lose")

    e = _scrubbed_env(tmp_path / "root", tmp_path / "bin",
                      CLAUDLOBBY_ALERT_MANAGER="declared-should-win")

    assert e["CLAUDLOBBY_ALERT_MANAGER"] == "declared-should-win"


def _discovery_stub(bindir: Path, calls: Path) -> Path:
    """A `claudron` that finds its vault the way 0.5.2+ does (#1993).

    `--vault <path>` (the global form or `sync`'s own) names the vault
    outright. Without it the engine walks up from its cwd, and walk-up
    binds a vault only when the committed `.claudron-vault` identity file is
    there (Claudron #183). Otherwise it exits 3 with nothing on stdout and
    the reason on stderr, which is what the job saw live on the Pi on
    2026-09-29. Each call appends `<cwd>\\t<argv>` to `calls`.
    """
    bindir.mkdir(parents=True, exist_ok=True)
    stub = bindir / "claudron"
    check = json.dumps({"ok": True, "data": {"state": "clean"}})
    stub.write_text(
        "#!/bin/bash\n"
        f'printf "%s\\t%s\\n" "$PWD" "$*" >> {shlex.quote(str(calls))}\n'
        'vault=""; prev=""\n'
        'for a in "$@"; do [ "$prev" = "--vault" ] && vault="$a"; prev="$a"; done\n'
        'if [ -z "$vault" ]; then\n'
        '  d="$PWD"\n'
        '  while [ -n "$d" ] && [ "$d" != "/" ]; do\n'
        '    [ -f "$d/.claudron-vault" ] && { vault="$d"; break; }\n'
        '    d="$(dirname "$d")"\n'
        '  done\n'
        'fi\n'
        'if [ -z "$vault" ]; then\n'
        '  echo "no vault found -- $PWD looks like a vault without its identity file (.claudron-vault), which walk-up now requires" >&2\n'
        '  exit 3\n'
        'fi\n'
        'for a in "$@"; do\n'
        f'  [ "$a" = "--check" ] && {{ printf "%s" {shlex.quote(check)}; exit 0; }}\n'
        'done\n'
        f"printf '%s' {shlex.quote(OK)}\n"
    )
    stub.chmod(0o755)
    return stub


class TestTheVaultIsNamedNotDiscovered:
    """#1993: the job already holds the vault's path (it read it from bot.conf),
    so it names it with `--vault`, and nothing about walk-up or the identity
    file can make it lose the vault. Under 0.5.2+'s strict cutover, walk-up
    missed the vault between the CLI upgrade and `doctor --fix`, and the job
    failed and paged for the whole gap."""

    def test_the_stub_models_the_engine(self, tmp_path):
        # The control: without it, a red run on main could be the stub's fault.
        vault = tmp_path / "v"; vault.mkdir()
        calls = tmp_path / "calls.txt"
        stub = _discovery_stub(tmp_path / "bin", calls)
        walk = subprocess.run([str(stub), "sync", "--check", "--json"], cwd=vault,
                              capture_output=True, text=True)
        assert walk.returncode == 3 and walk.stdout == "" and ".claudron-vault" in walk.stderr
        named = subprocess.run([str(stub), "sync", "--check", "--json", "--vault", str(vault)],
                               cwd=tmp_path, capture_output=True, text=True)
        assert named.returncode == 0 and json.loads(named.stdout)["data"]["state"] == "clean"
        (vault / ".claudron-vault").write_text("format: 2\n")
        found = subprocess.run([str(stub), "sync", "--json"], cwd=vault,
                               capture_output=True, text=True)
        assert found.returncode == 0, "walk-up binds a vault that has its identity file"

    def test_a_vault_without_its_identity_file_still_syncs(self, tmp_path):
        vault = tmp_path / "v"
        root = _root(tmp_path, {"w": str(vault)})
        assert not (vault / ".claudron-vault").exists(), "precondition: no identity file"
        calls = tmp_path / "calls.txt"
        _discovery_stub(tmp_path / "bin", calls)
        r = _run(root, tmp_path / "bin")
        assert r.returncode == 0, r.stderr
        log = (root / "state" / "vault-sync.log").read_text()
        assert "ok=1" in log and "state=clean" in log, log
        # Both calls name the vault: a fix to one of the two would still fail.
        argv = [line.split("\t", 1)[1] for line in calls.read_text().splitlines()]
        expect = f"--vault {vault.resolve()}"
        assert any("--check" in a and expect in a for a in argv), argv
        assert any("--check" not in a and expect in a for a in argv), argv


# --- #3308: a sync that succeeded can still have left work behind ------------
_CHECK_CLEAN = json.dumps({"ok": True, "data": {"state": "clean"}})


def _recorded_run(tmp_path, scratch_plane_env, *, sync_json, sync_rc=0,
                  check_json=_CHECK_CLEAN):
    """Run the real script against a serving scratch plane (the pattern of
    test_plane_host_probe.py). Returns (log text, {metric: decoded value} for
    the vault subject, the alert marker text or None)."""
    root = _root(tmp_path, {"w": str(tmp_path / "v")})
    samples, _ = _recorded_tick(root, scratch_plane_env, sync_json=sync_json,
                                sync_rc=sync_rc, check_json=check_json)
    log = (root / "state" / "vault-sync.log").read_text()
    marks = sorted((root / "state" / "vault-sync").glob("*.last"))
    return log, samples, (marks[0].read_text() if marks else None)


def _recorded_tick(root, scratch_plane_env, *, sync_json, sync_rc=0, check_json=None, **overrides):
    """One invocation on a possibly reused root. Samples and events share the ingest sequence."""
    scratch = scratch_plane_env(root, initialize=True)
    (root / "state" / "plane" / "capture.json").write_text('{"*": "full"}')
    bindir = root / "bin"
    _claudron_stub(bindir, sync_json=sync_json, sync_rc=sync_rc, check_json=check_json)
    env = _scrubbed_env(root, bindir, **scratch, **overrides)
    env.pop("PLANE_EMIT_DISABLED")      # validated scratch destination, default-on contract
    with closing(connect_ro(db_path(root))) as conn:
        before, = conn.execute("SELECT COALESCE(MAX(ingest_seq), 0) FROM ingest_ledger").fetchone()
    with _serving(root, scratch_plane_env) as socket:
        r = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True,
                           env={**env, "PLANE_SOCKET": str(socket)}, timeout=120)
    assert r.returncode == 0, r.stderr
    assert not list((root / "state/plane/staged").glob("*.batch")), "uncommitted tick"
    with closing(connect_ro(db_path(root))) as conn:
        rows = conn.execute("SELECT metric, value FROM metric_samples "
                            "WHERE subject_kind = 'vault' AND ingest_seq > ?", (before,)).fetchall()
    samples = {m: json.loads(v) for m, v in rows}
    assert len(samples) == len(rows), "duplicate samples for a single vault"
    return samples, before


def _recorded_events(root, *, after=0):
    """[(event, decoded detail or raw text)] for new system events on the scratch plane."""
    with closing(connect_ro(db_path(root))) as conn:
        rows = conn.execute("SELECT event, detail FROM events WHERE kind = 'system' "
                            "AND ingest_seq > ? ORDER BY ingest_seq", (after,)).fetchall()
    out = []
    for event, detail in rows:
        try:
            out.append((event, json.loads(detail)))
        except (TypeError, ValueError):
            out.append((event, detail))
    return out


@contextmanager
def _manager_box(root, sockets, fleet, name, vault):
    """A private tmux server per manager. Only Enter submissions reach its log."""
    bot = root / "local" / fleet / "runtime/bots" / name
    bot.mkdir(parents=True)
    (bot / "bot.conf").write_text(
        f"CLAUDRON_VAULT_PATH={shlex.quote(str(vault))}\n"
        f"MANAGER_TMUX={name}\nMANAGER_TMUX_SOCKET={name}\n")
    log = root / f"{name}.submitted"
    log.touch()
    box = REPO / "tests/fixtures/input-box-stub.py"
    env = constructed_env(TMUX_TMPDIR=sockets)

    def tmux(*args):
        return subprocess.run(["tmux", "-L", name, "-f", os.devnull, *args], env=env,
                              capture_output=True, text=True, timeout=10, check=True).stdout

    tmux("new-session", "-d", "-s", name, sys.executable, box, "--log", log)
    try:
        # The stand-in discards keys received before it enters raw mode.
        deadline = time.monotonic() + 10
        while tmux("capture-pane", "-p", "-t", name).strip() != ">":
            assert time.monotonic() < deadline, f"{name} never drew its input box"
            time.sleep(0.02)
        yield log
    finally:
        tmux("kill-server")


@pytest.mark.harness
def test_vault_alerts_follow_state_changes_and_the_declared_manager(tmp_path, scratch_plane_env):
    """#3070 offline integration. Keep both managers live across the entire episode."""
    root = _root(tmp_path, {})
    vault = tmp_path / "v"
    vault.mkdir()
    sockets = scratch_plane_env.socket_dir()

    def tick(envelope, expected_events, *, manager="", check_json=None):
        failed = envelope == REFUSED
        samples, before = _recorded_tick(root, scratch_plane_env, sync_json=envelope,
                                         sync_rc=int(failed), check_json=check_json,
                                         TMUX_TMPDIR=sockets,
                                         CLAUDLOBBY_ALERT_MANAGER=manager)
        # Even a suppressed repeat must record a new sync. --check reads the verdict first.
        assert samples["vault.sync_ok"] == int(not failed)
        assert samples["vault.sync_result"] == ("failed" if failed else "ok")
        state = "unknown" if check_json is None else "clean"
        assert samples["vault.state"] == state
        marker, = (root / "state" / "vault-sync").glob("*.last")
        assert marker.read_text() == (f"bad:{state}" if failed else "ok")
        events = _recorded_events(root, after=before)
        assert [e for e, _ in events if e.startswith("vault_sync")] == expected_events
        return [detail["data"] for e, detail in events if e == "alert_recipient_resolved"]

    def submissions(log, expected):
        deadline = time.monotonic() + 5
        while True:
            text = log.read_text()
            if text.count("\n") >= len(expected):
                break
            assert time.monotonic() < deadline, (log, text, expected)
            time.sleep(0.02)
        assert [line.partition(":")[0] for line in text.splitlines()] == expected

    failure = ["vault_sync", "vault_sync_failed"]
    alert = "[FLEET-ALERT] vault_sync_failed"
    notice = "[FLEET-NOTICE] vault_sync_recovered"
    with (_manager_box(root, sockets, "aaa-decoy", "decoy", vault) as decoy,
          _manager_box(root, sockets, "zzz-target", "target", vault) as target):
        assert tick(OK, []) == []
        submissions(decoy, [])
        submissions(target, [])

        # With no declaration, the first fleet really can receive a submission.
        resolution, = tick(REFUSED, failure)
        assert resolution["origin"] == "discovered"
        assert resolution["manager_fleet"] == "aaa-decoy"
        assert resolution["candidate_fleets"] == 2
        submissions(decoy, [alert])
        submissions(target, [])

        assert tick(REFUSED, []) == []
        submissions(decoy, [alert])
        submissions(target, [])

        tick(OK, ["vault_sync_recovered"])
        submissions(decoy, [alert, notice])
        submissions(target, [])

        # Recovery must re-arm the same failure. A declaration overrides lexical
        # order and clears the disclosure, even with older rows on this Plane.
        assert tick(REFUSED, failure, manager="target") == []
        submissions(target, [alert])
        submissions(decoy, [alert, notice])

        # A different pre-sync verdict must re-arm an ongoing failure, even
        # without recovery or a marker reset. Repeating it stays quiet.
        assert tick(REFUSED, failure, manager="target", check_json=_CHECK_CLEAN) == []
        submissions(target, [alert, alert])
        assert tick(REFUSED, [], manager="target", check_json=_CHECK_CLEAN) == []
        assert tick(OK, ["vault_sync_recovered"], manager="target", check_json=_CHECK_CLEAN) == []
        submissions(target, [alert, alert, notice])
        submissions(decoy, [alert, notice])


def _left_behind_run(**data):
    return json.dumps({"ok": True, "data": {"detail": "", "left_behind": [],
                                            "left_behind_count": 0,
                                            "commit_error": "", **data}})


class TestAWarningIsNeitherOkNorFailed:
    """#3308: in current Claudron releases a sync with ok true and exit 0 can leave files
    uncommitted or have a commit that did not take. The job reads that as a warning."""

    def test_1_files_left_behind_read_as_a_warning_not_ok(self, tmp_path, scratch_plane_env):
        """#3308: left_behind_count above 0 is a warning, counted but never named."""
        sync = _left_behind_run(left_behind=["notes/alpha-left.md", "notes/beta-left.md"],
                                left_behind_count=2)
        log, samples, marker = _recorded_run(tmp_path, scratch_plane_env, sync_json=sync)
        assert "result=warning" in log
        assert "2 file(s) left behind" in log
        assert "claudron sync --check" in log
        assert "alpha-left" not in log and "beta-left" not in log
        assert samples["vault.sync_result"] == "warning"
        assert samples["vault.sync_ok"] == 1
        assert marker == "ok", "a warning must not page"

    def test_2_an_empty_left_behind_reads_ok_as_today(self, tmp_path, scratch_plane_env):
        """#3308: an empty left_behind is the old success; passes on the old script too."""
        log, samples, _ = _recorded_run(tmp_path, scratch_plane_env,
                                        sync_json=_left_behind_run())
        assert "ok=1" in log
        assert "warning=" not in log
        assert samples["vault.sync_ok"] == 1

    def test_3_no_left_behind_field_reads_ok_as_today(self, tmp_path, scratch_plane_env):
        """#3308: an engine without the field reads as before; passes on the old script too."""
        log, samples, _ = _recorded_run(tmp_path, scratch_plane_env, sync_json=OK)
        assert "ok=1" in log
        assert "warning=" not in log
        assert samples["vault.sync_ok"] == 1

    def test_4_ok_false_with_files_left_behind_stays_the_failure_path(
            self, tmp_path, scratch_plane_env):
        """#3308: ok false wins over left_behind; it is still a failure and still pages."""
        sync = json.dumps({"ok": False, "data": {
            "detail": "rebase is stopped part-way",
            "left_behind": ["notes/alpha-left.md", "notes/beta-left.md"],
            "left_behind_count": 2, "commit_error": ""}})
        log, samples, marker = _recorded_run(tmp_path, scratch_plane_env,
                                             sync_json=sync, sync_rc=1)
        assert "ok=0" in log
        assert "claudron sync failed (rc=1)" in log
        assert "warning=" not in log
        assert samples["vault.sync_ok"] == 0
        assert marker is not None and marker.startswith("bad:")

    @pytest.mark.parametrize("commit_error, said", [
        ("gpg failed to sign GIT-MESSAGE-SENTINEL; 2 staged file(s) stay staged for the next sync: "
         "notes/STAGED-NAME-A.md, notes/STAGED-NAME-B.md",
         "commit failed, 2 file(s) not committed; see 'claudron sync --check"),
        ("hook refused GIT-MESSAGE-SENTINEL; 3 opted-in file(s) not committed, left behind: "
         "notes/STAGED-NAME-A.md, notes/STAGED-NAME-B.md, notes/STAGED-NAME-C.md",
         "commit failed, 3 file(s) not committed; see 'claudron sync --check"),
        ("GIT-MESSAGE-SENTINEL could not commit notes/STAGED-NAME-A.md\nSECOND-LINE-SENTINEL",
         "commit failed; see 'claudron sync --check"),
    ], ids=["staged", "opted-in", "no-count"])
    def test_5_a_failed_commit_reads_as_a_warning_naming_no_file(
            self, tmp_path, scratch_plane_env, commit_error, said):
        """#3308: a failed commit is a warning; the log gets the count, never the error's text or a file."""
        sync = _left_behind_run(commit_error=commit_error)
        log, samples, marker = _recorded_run(tmp_path, scratch_plane_env, sync_json=sync)
        assert "result=warning" in log
        assert said in log
        for text in ("STAGED-NAME", "GIT-MESSAGE-SENTINEL", "SECOND-LINE-SENTINEL"):
            assert text not in log, f"{text} reached the log"
            assert not any(text in str(v) for v in samples.values()), f"{text} reached a sample"
        assert samples["vault.sync_result"] == "warning"
        assert samples["vault.sync_ok"] == 1
        assert marker == "ok", "a warning must not page"

    def test_6_ahead_behind_uncommitted_come_from_the_check_output(
            self, tmp_path, scratch_plane_env):
        """#3308: the run result carries no counts; they come from the --check output."""
        check = json.dumps({"ok": True, "data": {"state": "ahead", "ahead": 1,
                                                 "behind": 2, "uncommitted": 3}})
        _, samples, _ = _recorded_run(tmp_path, scratch_plane_env,
                                      sync_json=_left_behind_run(), check_json=check)
        assert samples["vault.ahead"] == 1
        assert samples["vault.behind"] == 2
        assert samples["vault.uncommitted"] == 3

    @pytest.mark.parametrize(("sync_json", "sync_rc", "want"),
                             [(OK, 0, "ok"), (REFUSED, 1, "failed")])
    def test_7_sync_result_is_recorded_on_every_run(self, tmp_path, scratch_plane_env,
                                                    sync_json, sync_rc, want):
        """#3308: every run records vault.sync_result, and the registry names it."""
        from claudlobby.plane.registries import METRIC_NAMES

        assert "vault.sync_result" in METRIC_NAMES
        _, samples, _ = _recorded_run(tmp_path, scratch_plane_env,
                                      sync_json=sync_json, sync_rc=sync_rc)
        assert samples["vault.sync_result"] == want

    def test_8_a_warning_run_logs_no_engine_detail(self, tmp_path, scratch_plane_env):
        """The engine's detail on a warning run is never appended to the log line."""
        sync = _left_behind_run(detail="notes/example-private-note.md",
                                left_behind=["notes/example-private-note.md"],
                                left_behind_count=1)
        log, _, marker = _recorded_run(tmp_path, scratch_plane_env, sync_json=sync)
        assert "result=warning" in log
        assert "example-private-note" not in log
        assert "detail=" not in log
        assert marker == "ok", "a warning must not page"

    @pytest.mark.parametrize("envelope", [
        {"ok": False, "data": {"detail": "refusing to sync: conflict in notes/example-private-note.md"}},
        {"ok": False, "error": "refusing to sync: conflict in notes/example-private-note.md",
         "data": {"detail": ""}},
    ], ids=["detail", "error"])
    def test_9_a_failed_run_carries_the_exit_code_never_the_engine_text(
            self, tmp_path, scratch_plane_env, envelope):
        """The log, the recorded vault_sync event and the alert name no file of the refusal."""
        log, _, marker = _recorded_run(tmp_path, scratch_plane_env,
                                       sync_json=json.dumps(envelope), sync_rc=1)
        events = _recorded_events(tmp_path / "install")
        assert "example-private-note" not in log
        assert "detail=claudron sync failed (rc=1)" in log
        assert marker is not None and marker.startswith("bad:")
        synced = [d for e, d in events if e == "vault_sync"]
        assert len(synced) == 1
        assert synced[0]["detail"] == "claudron sync failed (rc=1)"
        alerts = [d for e, d in events if e == "vault_sync_failed"]
        assert alerts, "the alert must be recorded"
        for _, detail in events:
            assert "example-private-note" not in json.dumps(detail)
