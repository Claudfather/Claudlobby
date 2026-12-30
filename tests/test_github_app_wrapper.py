"""App-auth P2 (#1272): claudlobby/_runtime_scripts/github-app-mcp-wrapper.py behavioral battery.

Real wrapper under subprocess; the mint CLI and the npx child are stubs on a
private PATH (Lane-A). The child stub appends the token it received per
spawn, so respawn behavior is observable as a log; a sleep keeps it alive so
the refresh path runs for real. The mint stub counts calls in a file, which
doubles as the mint-rate observable for the crash-loop pin.

Pins the plan's contracts:
- D10 helper-direct: a booby-trapped `git` on PATH is never invoked (the
  wrapper consumes the mint CLI, which is helper-direct by construction).
- D12 first-mint resilience: mint-fails-then-succeeds boots the child LATE,
  never dead; a failed REFRESH keeps the live child serving.
- Refresh rotates the token (the second child sees a NEW ghs_).
- E2: a crash-looping child reuses the young token — no mint-per-crash.
- The respawn pause throttles a crash loop (observed via elapsed time).
- #3399, 1a: no path starts the server on GITHUB_PAT. A failed App login
  waits, names the fix once, and never hands the decoy to the child.
- #3399, 1e: the child is exactly the command the connector launcher hands
  the wrapper (the dated copy, or npx as of the date); with none, it says so.
"""

import os
import signal
import subprocess
import time
from pathlib import Path

from tests.conftest import _write_exec, booby_trap_git, constructed_env

REPO_ROOT = Path(__file__).resolve().parents[1]
WRAPPER = REPO_ROOT / "claudlobby/_runtime_scripts" / "github-app-mcp-wrapper.py"

#: The server command the connector launcher hands the wrapper (#3399, 1e):
#: here its dated fall back to npx, which the stub on PATH stands in for.
SERVER = ["npx", "--before=2026-05-09T23:59:59Z", "-y", "@modelcontextprotocol/server-github@2025.4.8"]


def _stub_mint(bindir: Path) -> Path:
    """Counting mint-CLI stub: prints ghs_MINT<n> bare on stdout.

    FAIL_FIRST=<k>: calls 1..k fail (rc 1, empty stdout — the D9 shape).
    FAIL_AFTER=<k>: every call AFTER the k-th fails.
    FAIL_UNTIL=<path>: every call fails until <path> is a non-empty file.
    """
    mint = bindir / "mint-stub"
    _write_exec(
        mint,
        """#!/bin/bash
n=0
[ -f "$STUB_DIR/mint-count" ] && n=$(cat "$STUB_DIR/mint-count")
n=$((n + 1))
printf '%s' "$n" > "$STUB_DIR/mint-count.tmp.$$" && mv -f "$STUB_DIR/mint-count.tmp.$$" "$STUB_DIR/mint-count"
if [ "$n" -le "${FAIL_FIRST:-0}" ]; then
  printf 'mint-stub: simulated failure %s\\n' "$n" >&2
  exit 1
fi
if [ "${FAIL_AFTER:-0}" -gt 0 ] && [ "$n" -gt "${FAIL_AFTER}" ]; then
  printf 'mint-stub: simulated failure %s\\n' "$n" >&2
  exit 1
fi
if [ -n "${FAIL_UNTIL:-}" ] && [ ! -s "$FAIL_UNTIL" ]; then
  printf 'mint-stub: simulated failure %s\\n' "$n" >&2
  exit 1
fi
printf 'ghs_MINT%s' "$n"
""",
    )
    return mint


def _stub_npx(bindir: Path, behavior: str = "sleep") -> None:
    """Child stub: logs the token it received and any GITHUB_PAT it inherited,
    then sleeps or exits."""
    _write_exec(
        bindir / "npx",
        f"""#!/bin/bash
printf '%s\\n' "${{GITHUB_PAT:-}}" >> "$STUB_DIR/child-pat.log"
printf '%s\\n' "$GITHUB_PERSONAL_ACCESS_TOKEN" >> "$STUB_DIR/spawns.log"
printf '%s\\n' "$*" >> "$STUB_DIR/argv.log"
case "{behavior}" in
  sleep) printf '%s\\n' "$$" >> "$STUB_DIR/pids.log"; exec sleep 300 ;;
  exit0) exit 0 ;;
  exit3) exit 3 ;;
esac
""",
    )


def _env(bindir: Path, mint: Path, **overrides):
    return constructed_env(
        **{
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "STUB_DIR": str(bindir),
            "GITHUB_APP_MINT_CLI": str(mint),
            "GITHUB_MCP_POLL_SECONDS": "0.05",
            "GITHUB_MCP_RETRY_BASE_SECONDS": "0.1",
            "GITHUB_MCP_RETRY_MAX_SECONDS": "0.2",
            "GITHUB_MCP_RESPAWN_PAUSE_SECONDS": "0.1",
            **overrides,
        }
    )


def _log_lines(bindir: Path, name: str):
    log = bindir / name
    return log.read_text().splitlines() if log.exists() else []


def _spawns(bindir: Path):
    return _log_lines(bindir, "spawns.log")


def _child_pats(bindir: Path):
    """The GITHUB_PAT each spawned child inherited: '' when it had none."""
    return _log_lines(bindir, "child-pat.log")


def _pids(bindir: Path):
    """The child pids the npx stub logged. Its `>>` creates the file before it
    writes the pid, so a file that exists can still be empty: wait on this,
    never on the file (the int('') race _mints had)."""
    log = bindir / "pids.log"
    return [int(x) for x in log.read_text().split()] if log.exists() else []


def _mints(bindir: Path) -> int:
    f = bindir / "mint-count"
    return int(f.read_text()) if f.exists() else 0


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _start(env):
    return subprocess.Popen(
        ["python3", str(WRAPPER), *SERVER],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )


def _stop(proc):
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


class TestOneShot:
    def test_execs_child_with_minted_token(self, tmp_path):
        mint = _stub_mint(tmp_path)
        _stub_npx(tmp_path, behavior="exit3")
        env = _env(tmp_path, mint, GITHUB_MCP_ONE_SHOT="1", GITHUB_PAT="ghp_DECOYOWNERTOKEN")
        r = subprocess.run(
            ["python3", str(WRAPPER), *SERVER], env=env, capture_output=True, text=True, timeout=30
        )
        # execvp replaces the wrapper: the child's exit code IS the result.
        assert r.returncode == 3
        assert _spawns(tmp_path) == ["ghs_MINT1"]
        assert _child_pats(tmp_path) == [""], "GITHUB_PAT reached the server"
        # #3399, 1e: exactly the command the launcher resolved, nothing of its own.
        assert _log_lines(tmp_path, "argv.log") == [" ".join(SERVER[1:])]

    def test_with_no_server_command_it_says_so_and_mints_nothing(self, tmp_path):
        """An entry composed before 1e starts the wrapper with no command: it
        no longer knows a package, so it says what to do instead of guessing."""
        mint = _stub_mint(tmp_path)
        _stub_npx(tmp_path)
        env = _env(tmp_path, mint, GITHUB_MCP_ONE_SHOT="1")
        r = subprocess.run(
            ["python3", str(WRAPPER)], env=env, capture_output=True, text=True, timeout=30
        )
        assert r.returncode == 2
        assert "no server command" in r.stderr and "_wrapper" in r.stderr
        assert _mints(tmp_path) == 0 and _spawns(tmp_path) == []


class TestRefreshLoop:
    def test_refresh_rotates_the_token_and_respawns(self, tmp_path):
        mint = _stub_mint(tmp_path)
        _stub_npx(tmp_path)
        env = _env(tmp_path, mint, GITHUB_MCP_REFRESH_SECONDS="0.4")
        proc = _start(env)
        try:
            assert _wait_for(lambda: len(_spawns(tmp_path)) >= 2, timeout=15)
            spawns = _spawns(tmp_path)
            assert spawns[0] == "ghs_MINT1"
            assert spawns[1] != spawns[0], "respawn must carry a FRESH token"
        finally:
            _stop(proc)

    def test_first_mint_failure_boots_the_child_late_never_dead(self, tmp_path):
        mint = _stub_mint(tmp_path)
        _stub_npx(tmp_path)
        env = _env(tmp_path, mint, FAIL_FIRST="2", GITHUB_MCP_REFRESH_SECONDS="600")
        proc = _start(env)
        try:
            assert _wait_for(lambda: _spawns(tmp_path) != [], timeout=15), (
                "D12: the wrapper must stay alive and boot the child after "
                "the mint starts succeeding"
            )
            # Two failures were consumed first: the child got the THIRD mint.
            assert _spawns(tmp_path) == ["ghs_MINT3"]
            assert proc.poll() is None
        finally:
            _stop(proc)

    def test_failed_refresh_keeps_the_live_child(self, tmp_path):
        mint = _stub_mint(tmp_path)
        _stub_npx(tmp_path)
        # Mint 1 succeeds; every later mint fails — several refresh cycles
        # must all keep the ORIGINAL child serving (D12). The decoy pins the
        # #1283 finding, measured before the fix: with GITHUB_PAT set, a failed
        # refresh KILLED the healthy App child every cycle and respawned it as
        # the owner. No path reads GITHUB_PAT any more (#3399, 1a).
        env = _env(
            tmp_path,
            mint,
            FAIL_AFTER="1",
            GITHUB_PAT="ghp_DECOYOWNERTOKEN",
            GITHUB_MCP_REFRESH_SECONDS="0.3",
            GITHUB_MCP_REFRESH_RETRY_SECONDS="0.2",
        )
        proc = _start(env)
        try:
            assert _wait_for(lambda: _spawns(tmp_path) != [], timeout=15)
            assert _wait_for(lambda: _mints(tmp_path) >= 3, timeout=15)
            assert _spawns(tmp_path) == ["ghs_MINT1"], (
                "a failed refresh must keep the LIVE child, not kill or respawn it"
            )
            assert proc.poll() is None
        finally:
            _stop(proc)

    def test_crash_loop_is_paced_and_reuses_the_young_token(self, tmp_path):
        mint = _stub_mint(tmp_path)
        _stub_npx(tmp_path, behavior="exit3")
        env = _env(
            tmp_path,
            mint,
            GITHUB_MCP_REFRESH_SECONDS="600",
            GITHUB_MCP_RESPAWN_PAUSE_SECONDS="0.3",
        )
        t0 = time.monotonic()
        proc = _start(env)
        try:
            assert _wait_for(lambda: len(_spawns(tmp_path)) >= 3, timeout=15)
            elapsed = time.monotonic() - t0
            # The pause throttles the loop: spawns 2 and 3 each cost >= ~0.3s.
            assert elapsed >= 0.45, f"crash loop not paced (elapsed {elapsed:.2f}s)"
            # E2: the token is minutes young — respawns must REUSE it, never
            # mint per crash (~1800 redundant GitHub mints/hour otherwise).
            assert _mints(tmp_path) == 1
            assert set(_spawns(tmp_path)) == {"ghs_MINT1"}
        finally:
            _stop(proc)

    def test_a_failed_app_login_waits_and_never_starts_as_the_owner(self, tmp_path):
        # #3399, 1a: a failed App login used to start the server on GITHUB_PAT,
        # so the bot posted as the owner. Now the server waits for the App
        # login, says how to fix it once, and starts as the App when it works.
        # The decoy never reaches the server.
        heal = tmp_path / "heal"
        mint = _stub_mint(tmp_path)
        _stub_npx(tmp_path)
        env = _env(
            tmp_path,
            mint,
            FAIL_UNTIL=str(heal),
            GITHUB_PAT="ghp_DECOYOWNERTOKEN",
            GITHUB_MCP_REFRESH_SECONDS="600",
        )
        proc = _start(env)
        try:
            assert _wait_for(lambda: _mints(tmp_path) >= 3, timeout=15)
            assert _spawns(tmp_path) == [], "no server may start while the App login fails"
            assert proc.poll() is None
            heal.write_text("ok")
            assert _wait_for(lambda: _spawns(tmp_path) != [], timeout=15)
            assert _spawns(tmp_path) == [f"ghs_MINT{_mints(tmp_path)}"]
            assert set(_child_pats(tmp_path)) == {""}, "GITHUB_PAT reached the server"
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=10)
            err = proc.stderr.read()
            assert err.count("restart this bot") == 1, err
            assert "ghp_DECOYOWNERTOKEN" not in err
        finally:
            _stop(proc)

    def test_a_crashed_child_with_an_aged_token_never_respawns_as_the_owner(self, tmp_path):
        # The other path that used to reach GITHUB_PAT: a child dies after its
        # token aged out and the fresh mint fails. The wrapper now waits for
        # the App login rather than respawning on the decoy.
        mint = _stub_mint(tmp_path)
        _stub_npx(tmp_path, behavior="exit3")
        env = _env(
            tmp_path,
            mint,
            FAIL_AFTER="1",
            GITHUB_PAT="ghp_DECOYOWNERTOKEN",
            GITHUB_MCP_REFRESH_SECONDS="1",  # the floor: the token ages out fast
        )
        proc = _start(env)
        try:
            assert _wait_for(lambda: _mints(tmp_path) >= 3, timeout=15)
            assert set(_spawns(tmp_path)) == {"ghs_MINT1"}, _spawns(tmp_path)
            assert set(_child_pats(tmp_path)) == {""}
        finally:
            _stop(proc)

    def test_client_close_exits_instead_of_spawn_looping(self, tmp_path):
        # Adversarial demo pre-fix: child rc=0 on stdin EOF read as a crash →
        # 23 spawns in 4s, forever, invisible to the orphan reaper. rc=0
        # means the client closed the stream: exit with it.
        mint = _stub_mint(tmp_path)
        _stub_npx(tmp_path, behavior="exit0")
        env = _env(tmp_path, mint, GITHUB_MCP_REFRESH_SECONDS="600")
        proc = _start(env)
        try:
            proc.wait(timeout=15)
            assert proc.returncode == 0
            assert len(_spawns(tmp_path)) == 1
        finally:
            if proc.poll() is None:
                _stop(proc)

    def test_spawn_failure_retries_until_npx_exists(self, tmp_path, sysbin_excluding):
        # Fork ENOMEM / missing npx at a boundary must not crash the wrapper
        # (demonstrated uncaught FileNotFoundError pre-fix). No npx at start;
        # it appears later; the wrapper must still be alive to use it.
        # PATH is CONSTRAINED for this test: with the normal tail the REAL
        # npx resolves and launches the real pinned server (measured), so
        # "npx absent" would never actually happen.
        mint = _stub_mint(tmp_path)
        env = _env(tmp_path, mint, GITHUB_MCP_REFRESH_SECONDS="600")
        env["PATH"] = f"{tmp_path}:{sysbin_excluding('npx')}"
        proc = _start(env)
        try:
            time.sleep(0.6)
            assert proc.poll() is None, "spawn failure must not kill the wrapper"
            _stub_npx(tmp_path)
            assert _wait_for(lambda: _spawns(tmp_path) != [], timeout=15)
        finally:
            _stop(proc)

    def test_sigterm_reaps_the_child(self, tmp_path):
        mint = _stub_mint(tmp_path)
        _stub_npx(tmp_path)
        env = _env(tmp_path, mint, GITHUB_MCP_REFRESH_SECONDS="600")
        proc = _start(env)
        try:
            assert _wait_for(lambda: _pids(tmp_path), timeout=15)
            child_pid = _pids(tmp_path)[0]
            _stop(proc)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                raise AssertionError(f"child {child_pid} survived wrapper SIGTERM")
        finally:
            if proc.poll() is None:
                _stop(proc)

    def test_never_shells_to_git(self, tmp_path):
        mint = _stub_mint(tmp_path)
        _stub_npx(tmp_path)
        sentinel = booby_trap_git(tmp_path)
        env = _env(tmp_path, mint, GITHUB_MCP_REFRESH_SECONDS="600")
        proc = _start(env)
        try:
            assert _wait_for(lambda: _spawns(tmp_path) != [], timeout=15)
            assert not sentinel.exists()
        finally:
            _stop(proc)

    def test_malformed_knob_falls_back_instead_of_dying(self, tmp_path):
        # A3: knob parse errors must not produce the dead server D12 bans.
        mint = _stub_mint(tmp_path)
        _stub_npx(tmp_path)
        env = _env(tmp_path, mint, GITHUB_MCP_REFRESH_SECONDS="fifty-minutes")
        proc = _start(env)
        try:
            assert _wait_for(lambda: _spawns(tmp_path) != [], timeout=15)
            assert proc.poll() is None
        finally:
            _stop(proc)
