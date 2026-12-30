"""Tests for the `bridge_state` lib-common.sh helper (#453 Tier-1, PR1).

`bridge_state <bot_dir>` classifies a bot's Telegram inbound bridge — the
`bun server.ts` MCP child of its `claude` — into exactly one state:

    up | no_bridge | no_token | no_handle | unknown

These tests pin the two pieces of rigor the /ironclad cycle-1 review demanded:

  C1  The token VALUE is not in bot.conf (only the var NAME is); it lives in the
      .env chain, which keepalive/fleet-pulse never source. bridge_state must
      source_env_tiered or it misreads every bot as `no_token`. The C1 fixture
      below puts the token ONLY in the bot .env and asserts `no_bridge` (not
      `no_token`) — a naive implementation fails it.

  M4  `up` requires the poller to be OWNED by this bot (an exact, NUL-delimited
      TELEGRAM_STATE_DIR env match — no sibling-prefix collision) AND
      lineage-proven (parented by a live `claude`, not an orphan holding the
      single-consumer token slot while delivering nothing).
"""

import functools
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests.stand_in_fixtures import NODE, make_stand_ins

LIB_COMMON = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts" / "lib-common.sh"

# The Linux ownership read uses /proc/<pid>/environ; the macOS branch uses
# `ps eww`. These live-bridge tests spawn a real process tree, so they gate on
# Linux — where BOTH paths are exercisable: /proc natively, and the macOS
# `ps eww` path by forcing _OS=Darwin (ps surfaces a process's env on Linux too).
_LINUX = Path("/proc").is_dir()
requires_proc = pytest.mark.skipif(
    not _LINUX,
    reason="live-bridge ownership/lineage tests need Linux /proc + a spawnable tree",
)

# Every ownership/lineage assertion must hold IDENTICALLY on both OS branches.
# force_os=None exercises the native /proc read; force_os="Darwin" forces the
# macOS `ps eww` branch — run here on Linux against a real process, not a mock.
both_os_branches = pytest.mark.parametrize(
    "force_os", [None, "Darwin"], ids=["proc", "ps-eww"]
)


def _os_prefix(force_os) -> str:
    """Shell that overrides lib-common's _OS AFTER sourcing (detect_os has already
    run), so a Linux host can drive the macOS ownership branch. Empty = native
    detection. Only bridge_state's ownership read branches on _OS, so this does
    not perturb token/state_dir resolution."""
    return f"_OS={force_os}; " if force_os else ""


def _bridge_state(bot_dir: Path, home: Path, force_os=None) -> tuple[str, int]:
    """Source lib-common.sh and run `bridge_state <bot_dir>`; return (stdout, rc).

    HOME is pinned to an isolated dir so source_env_tiered cannot read the real
    ~/.env (hermetic; no real secrets, no cross-test bleed). force_os forces the
    OS branch of the ownership read (see _os_prefix).
    """
    env = {**os.environ, "HOME": str(home)}
    proc = subprocess.run(
        [
            "bash",
            "-c",
            f'. "$1"; {_os_prefix(force_os)}bridge_state "$2"',
            "_",
            str(LIB_COMMON),
            str(bot_dir),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    return proc.stdout.strip(), proc.returncode


def _write_bot_conf(bot_dir: Path, *, handle="b1", state_dir=None, token_env=None):
    """Write a minimal bot.conf. Note: the token VALUE is never written here —
    bot.conf only names the var via TELEGRAM_TOKEN_ENV_NAME (as composer does)."""
    bot_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        f"export CLAUDLOBBY_ROOT={bot_dir.parent}",
        "export FLEET_NAME=test-fleet",
        f'BOT_DIR="{bot_dir}"',
    ]
    if handle is not None:
        lines.append(f"export TELEGRAM_BOT_HANDLE={handle}")
    if state_dir is not None:
        lines.append(f'TELEGRAM_STATE_DIR="{state_dir}"')
    if token_env is not None:
        lines.append(f"export TELEGRAM_TOKEN_ENV_NAME={token_env}")
    (bot_dir / "bot.conf").write_text("\n".join(lines) + "\n")


def _fake_bins(tmp_path: Path) -> Path:
    """bash under the names `bun` and `claude`, so /proc/<pid>/comm reads as such."""
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    bash = shutil.which("bash")
    assert bash, "bash not found"
    return make_stand_ins(bindir, bash)


def _wait_pidfile(pidfile: Path, tries=100):
    for _ in range(tries):
        if pidfile.exists() and pidfile.read_text().strip():
            return
        time.sleep(0.05)
    raise AssertionError(f"pidfile never written: {pidfile}")


def _spawn_bridge(bindir, state_dir, *, owned=True, env_state_dir=None):
    """Spawn a fake `bun server.ts` poller that writes its pid to
    <state_dir>/bot.pid and stays alive.

    owned=True reproduces the PRODUCTION process tree, where `claude` is the
    poller's GRANDPARENT, not its direct parent:

        claude → bun (`bun … start`, the package.json start script bun runs in a
                 child bun) → bun server.ts   ← bot.pid

    The telegram plugin's MCP command is `bun … start`, so the leaf poller's
    direct parent is always a `bun` spawn-shim. A fixture that forked the poller
    directly under `claude` (claude == direct parent) hid a 100%-false-positive
    lineage bug — every healthy live bridge read `no_bridge`. The tree is built
    from script files (not nested `bash -c`) to dodge three-deep quote nesting;
    each level backgrounds the next and `wait`s, and the leaf ends on a builtin
    (`true`) so bash's last-command exec optimization can't replace comm=bun with
    `sleep`.

    owned=False spawns the leaf directly (orphan — its parent is the test
    runner, a non-`claude`/non-shim process). Returns the Popen heading the
    process group (kill via _kill_tree)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    env_sd = env_state_dir if env_state_dir is not None else str(state_dir)
    bun = bindir / "bun"
    pidfile = state_dir / "bot.pid"
    env = {**os.environ, "TELEGRAM_STATE_DIR": env_sd}
    leaf = bindir / "leaf.sh"
    leaf.write_text(f'echo $$ > "{pidfile}"\nsleep 60\ntrue\n')
    if owned:
        claude = bindir / "claude"
        wrapper = bindir / "wrapper.sh"  # the `bun … start` shim (comm=bun)
        wrapper.write_text(f'"{bun}" "{leaf}" server.ts &\nwait\n')
        tree = bindir / "tree.sh"  # run by claude — spawns the wrapper bun
        tree.write_text(f'"{bun}" "{wrapper}" start &\nwait\n')
        cmd = [str(claude), str(tree)]
    else:
        cmd = [str(bun), str(leaf), "server.ts"]
    proc = subprocess.Popen(cmd, env=env, start_new_session=True)
    _wait_pidfile(pidfile)
    return proc


def _kill_tree(proc):
    try:
        # Every fixture starts a new session: its PID remains the group ID
        # even if the leader exited before its children.
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


# --- classification (no live bridge needed) ---------------------------------


def test_no_handle(tmp_path):
    bot = tmp_path / "bots" / "b1"
    _write_bot_conf(bot, handle=None)
    out, rc = _bridge_state(bot, tmp_path)
    assert out == "no_handle"
    assert rc != 0


def test_no_token_when_token_absent_everywhere(tmp_path, monkeypatch):
    monkeypatch.delenv("B1_TG_TOKEN", raising=False)
    sd = tmp_path / "state"
    sd.mkdir()
    bot = tmp_path / "bots" / "b1"
    _write_bot_conf(bot, handle="b1", state_dir=sd, token_env="B1_TG_TOKEN")
    # #608. The exemption changes alerting only. Both bots classify alike.
    assert _bridge_state(bot, tmp_path) == ("no_token", 1)
    with (bot / "bot.conf").open("a") as config:
        config.write("EXPECT_NO_TOKEN=1\n")
    assert _bridge_state(bot, tmp_path) == ("no_token", 1)


def test_a_token_of_the_caller_is_not_the_bots(tmp_path, monkeypatch):
    sd = tmp_path / "state"
    sd.mkdir()
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / ".env").write_text("TELEGRAM_BOT_TOKEN=x\n")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("TELEGRAM_STATE_DIR", str(tmp_path / "other"))
    bot = tmp_path / "bots" / "b1"
    for state_dir in (sd, None):
        for token_env in ("B1_TG_TOKEN", "TELEGRAM_BOT_TOKEN", None):
            _write_bot_conf(bot, handle="b1", state_dir=state_dir, token_env=token_env)
            assert _bridge_state(bot, tmp_path) == ("no_token", 1)


def test_c1_token_in_env_not_bot_conf_reads_no_bridge(tmp_path):
    """C1 (critical): token VALUE only in the bot .env. bridge_state must
    source_env_tiered → token resolves → NOT no_token. Bridge is down (no
    bot.pid) → no_bridge. A naive helper reads no_token and FAILS here."""
    sd = tmp_path / "state"
    sd.mkdir()  # exists, but no bot.pid → bridge down
    bot = tmp_path / "bots" / "b1"
    _write_bot_conf(bot, handle="b1", state_dir=sd, token_env="B1_TG_TOKEN")
    (bot / ".env").write_text("B1_TG_TOKEN=8888888:AAAAAAAAAAAAAAAAAAAA\n")
    out, rc = _bridge_state(bot, tmp_path)
    assert out == "no_bridge", (
        f"expected no_bridge (token resolved from .env), got {out!r}"
    )
    assert rc != 0


def test_no_bridge_when_pid_dead(tmp_path):
    sd = tmp_path / "state"
    sd.mkdir()
    (sd / "bot.pid").write_text("2147483640\n")  # almost certainly not a live pid
    bot = tmp_path / "bots" / "b1"
    _write_bot_conf(bot, handle="b1", state_dir=sd, token_env="B1_TG_TOKEN")
    (bot / ".env").write_text("B1_TG_TOKEN=x\n")
    out, _ = _bridge_state(bot, tmp_path)
    assert out == "no_bridge"


def test_no_bridge_when_pid_alive_but_not_bun(tmp_path):
    """Footgun guard: a live non-bun process is not a bridge."""
    sd = tmp_path / "state"
    sd.mkdir()
    proc = subprocess.Popen(["sleep", "60"])
    try:
        (sd / "bot.pid").write_text(f"{proc.pid}\n")
        bot = tmp_path / "bots" / "b1"
        _write_bot_conf(bot, handle="b1", state_dir=sd, token_env="B1_TG_TOKEN")
        (bot / ".env").write_text("B1_TG_TOKEN=x\n")
        out, _ = _bridge_state(bot, tmp_path)
        assert out == "no_bridge"
    finally:
        proc.terminate()
        proc.wait()


# --- ownership + lineage (live fake bridge; Linux /proc) ---------------------


@requires_proc
@both_os_branches
def test_up_when_claude_is_grandparent_via_bun_shim(tmp_path, force_os):
    """M4 lineage (production shape): the poller's DIRECT parent is the
    `bun … start` shim and `claude` is the GRANDPARENT (see _spawn_bridge). The
    lineage check must walk past bun shims to find the live `claude` ancestor —
    a direct-parent-only check reads `no_bridge` for every healthy live bridge.
    Both OS branches must resolve this owned+live bridge to `up`."""
    bindir = _fake_bins(tmp_path)
    sd = tmp_path / "state"
    bot = tmp_path / "bots" / "b1"
    _write_bot_conf(bot, handle="b1", state_dir=sd, token_env="B1_TG_TOKEN")
    (bot / ".env").write_text("B1_TG_TOKEN=x\n")
    proc = _spawn_bridge(bindir, sd)
    try:
        out, rc = _bridge_state(bot, tmp_path, force_os=force_os)
        assert out == "up", f"got {out!r}"
        assert rc == 0
    finally:
        _kill_tree(proc)


def _token_in_the_channel_folder(sd, bot):
    sd.mkdir()
    (sd / ".env").write_text("TELEGRAM_BOT_TOKEN=x\n")


def _token_under_the_plugins_own_name(sd, bot):
    (bot / ".env").write_text("TELEGRAM_BOT_TOKEN=x\n")


PLUGINS_OWN_TOKEN = [_token_in_the_channel_folder, _token_under_the_plugins_own_name]


@pytest.mark.parametrize("token_env", ["TELEGRAM_BOT_TOKEN", "B1_TG_TOKEN", None])
@pytest.mark.parametrize("place", PLUGINS_OWN_TOKEN)
def test_a_token_the_plugin_finds_itself_is_not_no_token(tmp_path, token_env, place):
    """What the next test asks of a live bridge on Linux, asked on every host without one:
    the bot is down, and not for want of a token."""
    sd = tmp_path / "state"
    bot = tmp_path / "bots" / "b1"
    _write_bot_conf(bot, handle="b1", state_dir=sd, token_env=token_env)
    place(sd, bot)
    assert _bridge_state(bot, tmp_path) == ("no_bridge", 1)


@requires_proc
@both_os_branches
@pytest.mark.parametrize("token_env", ["TELEGRAM_BOT_TOKEN", "B1_TG_TOKEN", None])
@pytest.mark.parametrize("place", PLUGINS_OWN_TOKEN)
def test_up_when_the_plugin_found_its_token_itself(tmp_path, force_os, token_env, place):
    """start-bot.sh leaves these two places to the plugin: a bot whose token is only
    there works, and must not read no_token."""
    sd = tmp_path / "state"
    bot = tmp_path / "bots" / "b1"
    _write_bot_conf(bot, handle="b1", state_dir=sd, token_env=token_env)
    place(sd, bot)
    proc = _spawn_bridge(_fake_bins(tmp_path), sd)
    try:
        assert _bridge_state(bot, tmp_path, force_os=force_os) == ("up", 0)
    finally:
        _kill_tree(proc)


@requires_proc
@both_os_branches
def test_orphan_bun_without_claude_parent_is_not_up(tmp_path, force_os):
    """M4 lineage: a bun whose ancestry holds no live `claude` (orphaned →
    reparented to the session subreaper) holds the single-consumer slot but
    delivers nothing → must NOT read up. Doubles as the over-walk guard: the
    leaf's first non-shim ancestor is the test runner, so a walk that chased a
    distant unrelated `claude` (e.g. the pytest session's own) would wrongly
    read `up` here — it must stop at the first non-shim ancestor. The lineage
    walk is OS-agnostic, so both branches must reject the orphan."""
    bindir = _fake_bins(tmp_path)
    sd = tmp_path / "state"
    bot = tmp_path / "bots" / "b1"
    _write_bot_conf(bot, handle="b1", state_dir=sd, token_env="B1_TG_TOKEN")
    (bot / ".env").write_text("B1_TG_TOKEN=x\n")
    proc = _spawn_bridge(bindir, sd, owned=False)
    try:
        out, _ = _bridge_state(bot, tmp_path, force_os=force_os)
        assert out == "no_bridge", f"orphan must not be up; got {out!r}"
    finally:
        _kill_tree(proc)


@requires_proc
@both_os_branches
def test_sibling_prefix_env_does_not_match(tmp_path, force_os):
    """M4 ownership: a live owned-looking bun whose TELEGRAM_STATE_DIR is a
    PREFIX of ours (telegram-data vs telegram-data-eng) must NOT match — the env
    comparison is exact (a whole-token match), not a substring grep. The macOS
    branch tokenizes `ps eww` on whitespace, so it must preserve this exactness
    just as the Linux NUL-delimited /proc read does."""
    bindir = _fake_bins(tmp_path)
    sd_ours = tmp_path / "ch" / "telegram-data"
    sd_sibling = tmp_path / "ch" / "telegram-data-eng"
    bot = tmp_path / "bots" / "b1"
    _write_bot_conf(bot, handle="b1", state_dir=sd_ours, token_env="B1_TG_TOKEN")
    (bot / ".env").write_text("B1_TG_TOKEN=x\n")
    sd_ours.mkdir(parents=True)
    # bot.pid (under ours) points at a bun whose environ names the SIBLING dir.
    proc = _spawn_bridge(bindir, sd_ours, env_state_dir=str(sd_sibling))
    try:
        out, _ = _bridge_state(bot, tmp_path, force_os=force_os)
        assert out == "no_bridge", f"sibling-prefix must not match; got {out!r}"
    finally:
        _kill_tree(proc)


# --- the heal trigger: kill a live bridge, confirm it becomes actionable-down ---


@requires_proc
@both_os_branches
def test_killed_bridge_flips_to_no_bridge_and_actionable_down(tmp_path, force_os):
    """The #453 Phase 5 heal trigger. A live owned bridge reads `up`; once its
    poller is killed (a deterministic, Mode-A-shaped kill), bridge_state flips to
    `no_bridge` AND bridge_down_state (grace 0) returns the actionable `no_bridge`
    verdict that keepalive's _bridge_heal consumes to bounce the bot. This is the
    unit-level companion to the end-to-end heal proof in validate-bot-change.sh.
    Running it on the macOS branch proves the deaf-orphan heal path #710 restores
    is actionable on macOS, not stuck at the non-actionable `unknown`."""
    bindir = _fake_bins(tmp_path)
    sd = tmp_path / "state"
    bot = tmp_path / "bots" / "b1"
    _write_bot_conf(bot, handle="b1", state_dir=sd, token_env="B1_TG_TOKEN")
    (bot / ".env").write_text("B1_TG_TOKEN=x\n")
    proc = _spawn_bridge(bindir, sd)
    try:
        out, _ = _bridge_state(bot, tmp_path, force_os=force_os)
        assert out == "up", f"live bridge should read up; got {out!r}"
    finally:
        _kill_tree(proc)

    # Poller dead (bot.pid now points at a dead pid) → classifier flips to down.
    out2, rc2 = _bridge_state(bot, tmp_path, force_os=force_os)
    assert out2 == "no_bridge", f"killed bridge must read no_bridge; got {out2!r}"
    assert rc2 != 0

    # bridge_down_state with no grace surfaces it as the actionable heal trigger.
    env = {**os.environ, "HOME": str(tmp_path)}
    down = subprocess.run(
        [
            "bash",
            "-c",
            f'. "$1"; {_os_prefix(force_os)}bridge_down_state "$2" 0',
            "_",
            str(LIB_COMMON),
            str(bot),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert down.stdout.strip() == "no_bridge", f"got {down.stdout!r}"
    assert down.returncode == 0


# --- native-host live bridge: macOS ps column truncation (#973) ---------------
#
# Everything above is gated on Linux /proc and skips on macOS, and the
# force_os="Darwin" parametrisation only switches the ownership READ branch
# (ps eww vs /proc/<pid>/environ). Running that on Linux cannot reproduce
# another kernel's ps FORMATTING, so the macOS branch had never executed on
# macOS — which is exactly where #973 lived.
#
# Two obstacles had to be cleared to test natively:
#
#   1. _fake_bins stands in for /bin/bash, and off Linux a stand-in is a
#      copy (tests/stand_in_fixtures.py). macOS SIGKILLs (exit 137) copies
#      of Apple-signed binaries, so nothing spawns there. A copy of homebrew
#      python3 runs, but python3 re-execs the framework binary, so `comm`
#      reports .../Python and can never impersonate bun/claude. node is a
#      standalone binary whose copy reports its own path — and node is already
#      a documented claudlobby prereq.
#
#   2. The truncation is NOT MAXCOMLEN on the stored comm. `ps -o comm=` alone
#      returns the full path; `ps -ww -o comm=,ppid=,args=` — bridge_state's own
#      call — truncates the comm COLUMN to 16 chars, because -ww widens only the
#      FINAL field. The lineage walk asks for `ppid=,comm=`, where comm IS final
#      and therefore arrives intact; only the executable guard was affected.

# The `bun`/`claude` stand-ins are node, from tests/conftest.py's session
# fixture `native_stand_ins`: they run natively AND report their own path as
# `comm` (the note above says why bash and python3 cannot be used), and one
# set serves every native case.
requires_node = pytest.mark.skipif(
    NODE is None, reason="native live-bridge fixture needs node (a claudlobby prereq)"
)


# A parent in the native tree: start one child and wait for it, as the `start`
# shim and claude do, then write how it ended to the tree's stderr and exit
# with its status. Without this, a child that never started and one still
# starting leave the same trace: none (#2383).
_SPAWN_AND_RECORD = """\
const r = require('child_process').spawnSync(%(exe)r, [%(script)r, %(arg)r], {stdio: 'inherit'});
process.stderr.write(%(parent)r + ': ' + %(child)r + ' ' + (r.error ? 'did not start: ' + r.error.code
    : r.signal ? 'was killed by ' + r.signal : 'exited with status ' + r.status) + '\\n');
process.exitCode = r.status === null ? 1 : r.status;
"""


def _wait_leaf_started(started: Path, proc, hang=60):
    """Wait until the leaf has run its first line, which writes `started`.

    A tree that exits first never ran its leaf, and a leaf that has not run
    after `hang` seconds is hung: both fail here, at once, instead of on the
    pidfile wait, whose timer starts only once the leaf runs (#2383).
    """
    deadline = time.monotonic() + hang
    while not started.exists():
        if proc.poll() is not None and not started.exists():
            raise AssertionError("the leaf never ran its first line: the tree exited first")
        if time.monotonic() > deadline:
            raise AssertionError(f"the leaf did not run its first line within {hang} s")
        time.sleep(0.05)


def _tree_report(proc, stderr: Path, launched: float) -> str:
    """How the tree stood when the fixture gave up: its live processes, or how
    claude exited, and everything the tree wrote to stderr."""
    lines = [f"the tree {time.monotonic() - launched:.1f} s after launch:"]
    if proc.poll() is None:
        rows = subprocess.run(["ps", "-ww", "-axo", "pgid=,pid=,stat=,etime=,args="],
                              capture_output=True, text=True, errors="replace").stdout.splitlines()
        lines += [f"  running: {row.split(None, 1)[1]}" for row in rows
                  if row.split() and row.split()[0] == str(proc.pid)]
    elif proc.returncode < 0:
        lines.append(f"  claude was killed by signal {-proc.returncode}")
    else:
        lines.append(f"  claude exited with status {proc.returncode}")
    written = stderr.read_text(errors="replace").splitlines()
    lines.append("its stderr:" + ("".join(f"\n  {line}" for line in written) or " (empty)"))
    return "\n".join(lines)


def _spawn_bridge_native(bindir: Path, state_dir: Path, *, leaf_source=None):
    """Reproduce the production tree with native stand-ins:

        claude -> bun (`start` shim) -> bun server.ts   <- writes bot.pid

    so the lineage walk has real ancestors to traverse and `claude` is the
    GRANDPARENT, as in production.

    The wait for bot.pid starts once the leaf has run its first line, so a
    slow start cannot run it out (#2383). The tree's stderr is kept beside its
    scripts, and any failure here carries it.
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    bun, claude = bindir / "bun", bindir / "claude"
    pidfile = state_dir / "bot.pid"
    # The stand-ins are shared by the session; this case's scripts go beside
    # its state.
    scripts = state_dir.parent
    started, stderr = scripts / "leaf.started", scripts / "tree.stderr"

    leaf = scripts / "leaf.js"
    # The fixture's own first line marks the moment the leaf starts running.
    leaf.write_text("require('fs').writeFileSync(%r, String(process.pid));\n" % str(started)
        + (leaf_source if leaf_source is not None else
           "require('fs').writeFileSync(%r, String(process.pid));\n"
           "setTimeout(() => {}, 60000);\n" % str(pidfile))
    )
    wrapper = scripts / "wrapper.js"
    wrapper.write_text(_SPAWN_AND_RECORD % {
        "exe": str(bun), "script": str(leaf), "arg": "server.ts",
        "parent": "wrapper.js", "child": "the leaf"})
    tree = scripts / "tree.js"
    tree.write_text(_SPAWN_AND_RECORD % {
        "exe": str(bun), "script": str(wrapper), "arg": "start",
        "parent": "tree.js", "child": "the shim"})

    env = {**os.environ, "TELEGRAM_STATE_DIR": str(state_dir)}
    with open(stderr, "wb") as err:
        proc = subprocess.Popen(
            [str(claude), str(tree)], env=env, stderr=err, start_new_session=True
        )
    launched = time.monotonic()
    try:
        _wait_leaf_started(started, proc)
        _wait_pidfile(pidfile)
        assert proc.poll() is None, "native bridge exited before startup completed"
    except AssertionError as failure:
        try:
            failure.args = (f"{failure}\n{_tree_report(proc, stderr, launched)}",)
        finally:
            _kill_tree(proc)
        raise
    except BaseException:
        _kill_tree(proc)
        raise
    return proc


# A leaf that starts later than the fixture waits for its pidfile, as the
# session's first start of node did on a CI runner (#2383). NODE_OPTIONS
# carries this into every node of the tree; it holds only the leaf, the one
# started with `server.ts`, and only before the leaf's first line runs.
_SLOW_LEAF_PRELOAD = (
    "if (process.argv.includes('server.ts'))\n"
    "  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 1500);\n"
)


@requires_node
@pytest.mark.parametrize("failure,start", [
    ("no-pidfile", "prompt"), ("early-exit", "prompt"), ("pre-yield", "prompt"),
    ("no-pidfile", "slow"), ("early-exit", "slow"), ("pre-yield", "slow"),
], ids=["no-pidfile", "early-exit", "pre-yield",
        "no-pidfile-slow-start", "early-exit-slow-start", "pre-yield-slow-start"])
def test_native_bridge_startup_failure_reaps_tree(tmp_path, monkeypatch, failure, start,
                                                  native_stand_ins):
    processes = []
    real_popen = subprocess.Popen
    observed = tmp_path / "observed.pid"
    leaf_source = "require('fs').writeFileSync(%r, String(process.pid));\n" % str(observed)
    if failure == "pre-yield":
        leaf_source += "require('fs').writeFileSync(%r, String(process.pid));\n" % str(tmp_path / "state/bot.pid")
    leaf_source += "process.exit(1);\n" if failure == "early-exit" else "setTimeout(() => {}, 60000);\n"
    expected_failure = "pidfile never written"
    if start == "slow":
        preload = tmp_path / "slow-leaf.js"
        preload.write_text(_SLOW_LEAF_PRELOAD)
        monkeypatch.setenv("NODE_OPTIONS", f"--require={preload}")
        # Give up on the pidfile after 0.5 s, well inside the leaf's 1.5 s start.
        monkeypatch.setitem(globals(), "_wait_pidfile", functools.partial(_wait_pidfile, tries=10))
    if failure == "pre-yield":
        real_wait = _wait_pidfile

        def fail_after_readiness(pidfile):
            real_wait(pidfile)
            raise AssertionError("injected failure after readiness")

        monkeypatch.setitem(globals(), "_wait_pidfile", fail_after_readiness)
        expected_failure = "injected failure after readiness"

    def capture(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        processes.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", capture)
    try:
        with pytest.raises(AssertionError) as raised:
            _spawn_bridge_native(native_stand_ins, tmp_path / "state",
                                 leaf_source=leaf_source)
        assert observed.exists(), f"fixture failed before its leaf process executed\n{raised.value}"
        raised.match(expected_failure)
        if failure == "pre-yield":
            assert (tmp_path / "state/bot.pid").is_file(), "failure preceded readiness"
        proc = processes[0]
        assert proc.poll() is not None, "startup failure left the parent running"
        # Zombies can briefly remain after SIGKILL; no member may keep executing.
        for _ in range(100):
            rows = subprocess.check_output(["ps", "-axo", "pgid=,stat="], text=True)
            live = [r for r in rows.splitlines()
                    if r.split()[0] == str(proc.pid) and not r.split()[1].startswith("Z")]
            if not live:
                break
            time.sleep(0.05)
        assert not live, f"startup failure left process group {proc.pid}: {live}"
    finally:
        # Keep a deliberately broken cleanup mutation from leaking its tree.
        if processes:
            _kill_tree(processes[0])


@requires_node
@pytest.mark.parametrize("death", ["exit", "signal"])
def test_native_bridge_leaf_that_never_ran_says_how_it_ended(tmp_path, monkeypatch, death,
                                                            native_stand_ins):
    """A leaf that ends before its first line runs fails the fixture with how
    it ended and what the tree wrote to stderr, where a slow leaf would have
    read the same (#2383): `exit` writes a line and exits 70, `signal` dies
    silently by SIGKILL, as on the run that failed without a word."""
    preload = tmp_path / "leaf-ends.js"
    preload.write_text(
        "if (process.argv.includes('server.ts')) {\n"
        + ("  process.stderr.write('the leaf could not start\\n');\n  process.exit(70);\n"
           if death == "exit" else "  process.kill(process.pid, 'SIGKILL');\n")
        + "}\n"
    )
    monkeypatch.setenv("NODE_OPTIONS", f"--require={preload}")
    proc = None
    try:
        with pytest.raises(AssertionError) as raised:
            proc = _spawn_bridge_native(native_stand_ins, tmp_path / "state")
    finally:
        if proc is not None:
            _kill_tree(proc)
    message = str(raised.value)
    assert "the leaf never ran its first line" in message, message
    if death == "exit":
        assert "the leaf exited with status 70" in message, message
        assert "the leaf could not start" in message, message
    else:
        assert "the leaf was killed by SIGKILL" in message, message


@requires_node
def test_native_host_long_exec_path_reads_up(tmp_path, native_stand_ins):
    """A healthy, owned poller with a long exec path must read `up` on THIS
    host — the regression gate for #973.

    Before the fix, the executable guard matched the truncated comm column
    against `bun | */bun`, so every healthy macOS poller reported no_bridge
    forever and keepalive could never heal what was not broken. The assertion
    message reports the host's own comm split so a future failure self-explains.
    """
    bindir = native_stand_ins
    sd = tmp_path / "state"
    bot = tmp_path / "bots" / "b1"
    _write_bot_conf(bot, handle="b1", state_dir=sd, token_env="B1_TG_TOKEN")
    (bot / ".env").write_text("B1_TG_TOKEN=x\n")

    proc = _spawn_bridge_native(bindir, sd)
    try:
        pid = (sd / "bot.pid").read_text().strip()
        raw = subprocess.run(
            ["ps", "-ww", "-o", "comm=,ppid=,args=", "-p", pid],
            capture_output=True,
            text=True,
        ).stdout.strip()
        comm = raw.split()[0] if raw else ""
        out, rc = _bridge_state(bot, tmp_path)
        assert out == "up", (
            f"got {out!r} for a healthy owned poller.\n"
            f"  exec path : {bindir / 'bun'}\n"
            f"  ps comm   : {comm!r} (len {len(comm)}) <- truncated column\n"
            "  the executable guard must come from args, not comm."
        )
        assert rc == 0
    finally:
        _kill_tree(proc)


def _bridge_state_scoped(bot_dir: Path, home: Path, token: str, owner_pid, force_os=None):
    """`bridge_state <bot_dir> <token> <owner_pid>` — the three-arg, session-scoped
    form (#1530). owner_pid may be "" to exercise start-bot's unresolved-pane
    fallback, which must behave exactly like the unscoped call."""
    env = {**os.environ, "HOME": str(home)}
    proc = subprocess.run(
        ["bash", "-c", f'. "$1"; {_os_prefix(force_os)}bridge_state "$2" "$3" "$4"',
         "_", str(LIB_COMMON), str(bot_dir), token, str(owner_pid)],
        capture_output=True, text=True, env=env, timeout=20,
    )
    return proc.stdout.strip(), proc.returncode


def _scoped_fixture(tmp_path):
    """Owned production-shape tree; returns (bot_dir, proc). proc.pid IS the
    `claude` pid, because _spawn_bridge runs `claude tree.sh` as the Popen."""
    bindir = _fake_bins(tmp_path)
    sd = tmp_path / "state"
    bot = tmp_path / "bots" / "b1"
    _write_bot_conf(bot, handle="b1", state_dir=sd, token_env="B1_TG_TOKEN")
    (bot / ".env").write_text("B1_TG_TOKEN=x\n")
    return bot, _spawn_bridge(bindir, sd)


@requires_proc
@both_os_branches
def test_session_scope_rejects_another_sessions_poller(tmp_path, force_os):
    """#1530, THE CASE THAT MUST FLIP. A live, owned, lineage-proven poller that
    belongs to a DIFFERENT session must not read `up` to a session-scoped caller.

    This is the exact shape start-bot.sh met on 2026-09-10 at 19:38:02: the
    outgoing session's poller was alive and holding the slot, the gate asked the
    bot-scoped question, got `up`, and logged `READY — Telegram poller up after
    0s` for a bridge that was dark 3.7s later. Everything here is genuinely
    healthy except the owner, which is the whole point — no other predicate
    (pid alive, bun, server.ts, env ownership, claude ancestor) can separate
    these two cases."""
    bot, proc = _scoped_fixture(tmp_path)
    try:
        out, rc = _bridge_state_scoped(bot, tmp_path, "x", os.getpid(), force_os=force_os)
        assert out == "not_mine", f"another session's poller must not read up; got {out!r}"
        assert rc != 0
    finally:
        _kill_tree(proc)


@requires_proc
@both_os_branches
def test_session_scope_accepts_its_own_poller(tmp_path, force_os):
    """The other half — scoping must not reject a genuinely own poller, or the
    gate would TIMEOUT on every healthy boot.

    Doubles as the OFF-BY-ONE guard on the lineage walk. The walk advances its
    cursor to the matched claude's OWN parent before the loop breaks, so an
    implementation that compared that cursor would be comparing this session
    against the tmux server (or the test runner) and would return `not_mine`
    here for a correctly-owned bridge."""
    bot, proc = _scoped_fixture(tmp_path)
    try:
        out, rc = _bridge_state_scoped(bot, tmp_path, "x", proc.pid, force_os=force_os)
        assert out == "up", f"own poller must read up; got {out!r}"
        assert rc == 0
    finally:
        _kill_tree(proc)


@requires_proc
def test_unscoped_call_is_unchanged_by_session_scoping(tmp_path):
    """Regression guard for the OTHER callers. keepalive.sh, rolling-restart.sh
    and bridge_down_state ask the bot-scoped question deliberately — "does this
    bot have a live bridge" — and must keep getting `up` for a poller owned by
    any session. An empty third argument (start-bot's unresolved-pane fallback)
    must be identical to omitting it."""
    bot, proc = _scoped_fixture(tmp_path)
    try:
        two_arg, rc2 = _bridge_state(bot, tmp_path)
        empty_third, rc3 = _bridge_state_scoped(bot, tmp_path, "x", "")
        assert two_arg == "up", f"unscoped must stay up; got {two_arg!r}"
        assert (empty_third, rc3) == (two_arg, rc2), (
            f"empty owner must equal unscoped: {empty_third!r} vs {two_arg!r}"
        )
    finally:
        _kill_tree(proc)
