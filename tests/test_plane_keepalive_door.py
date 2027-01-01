"""Keepalive-as-a-door: presence's RECORDED half (#1361, harvest item 1).

Every pin drives the REAL claudlobby/_runtime_scripts/keepalive.sh tick (real lib-common, real
shim, scratch Plane, stubbed start-bot.sh and usually stubbed tmux) — the door-test pattern from test_plane_gauntlet_doors. The
load-bearing laws: the tick's ALREADY-COMPUTED verdict is what gets
recorded (the sampler classifies nothing); the dead-session path records
session_up=false and NO heartbeat (no pane was classified — a fabricated
verdict is the lie this lane kills); the emit is always on (only
PLANE_EMIT_DISABLED=1 silences it — F18 closure R1); and the sample's
subject resolves to the SAME uid the registry keyframes use, so presence
joins equipment with no glue.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from claudlobby.plane.db import db_path
from claudlobby.plane.emit_api import emit_batch
from tests.conftest import replay_staged
from tests.fixtures.native_admission import admit_watchdog_fixture

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "claudlobby/_runtime_scripts"
CLI = Path(sys.executable).parent / "claudlobby"

DOOR_FILES = ("keepalive.sh", "lib-common.sh", "supervisor.sh", "plane-emit.sh",
              "plane-socket-client.py")


def _rig(tmp_path: Path, *, pane: str = "> ", has_session: bool = True,
         fresh_marker: bool = False, armed: bool = True, disabled: bool = False, scratch_plane_env):
    # pane default is the ASCII form of the idle glyph class — the ❯ glyph
    # byte-matches unreliably under the rig's minimal (C-locale) env
    libdir = tmp_path / "lib"
    libdir.mkdir()
    for name in DOOR_FILES:
        (libdir / name).symlink_to(LIB / name)
    admit_watchdog_fixture(libdir)
    sb = libdir / "start-bot.sh"
    sb.write_text("#!/bin/bash\necho started >> \"$1/start-stub.log\"\n"
                  "exit 0\n")
    sb.chmod(0o755)
    tmux = tmp_path / "tmux"
    hs = "exit 0" if has_session else "exit 1"
    tmux.write_text(
        "#!/bin/bash\ncase \"$*\" in\n"
        f"  *has-session*) {hs} ;;\n"
        f"  *capture-pane*) printf '%s\\n' {json.dumps(pane)} ;;\n"
        "  *) exit 0 ;;\nesac\n")
    tmux.chmod(0o755)
    bot = tmp_path / "bots" / "b1"
    (bot / "data").mkdir(parents=True)
    (bot / "bot.conf").write_text(
        'BOT_NAME="b1"\nFLEET_NAME="kfleet"\nBOT_SERVICE="com.k.b1"\n')
    # A supervised watchdog only restarts enrolled bots. Model the selected
    # unit and its native restart, rather than relying on the retired direct
    # start fallback (which would undo an explicit bot stop).
    for relative in (".config/systemd/user/com.k.b1.service",
                     "Library/LaunchAgents/com.k.b1.plist"):
        unit = tmp_path / relative
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.touch()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("systemctl", "launchctl"):
        native = bindir / name
        native.write_text(
            '#!/bin/bash\ncase "$1 $2" in\n'
            f'  "--user restart"|"kickstart -k") echo started >> "{bot}/start-stub.log" ;;\n'
            'esac\nexit 0\n')
        native.chmod(0o755)
    if fresh_marker:
        (bot / "data" / ".last-tool-call").touch()
    (tmp_path / "state" / "plane").mkdir(parents=True)
    (tmp_path / "state" / "plane" / "capture.json").write_text('{"*": "full"}')
    env = {
        **scratch_plane_env(tmp_path, initialize=not disabled),
        "TMUX_BIN": str(tmux),
        "HOME": str(tmp_path),


        "PATH": f"{bindir}:/usr/bin:/bin",
    }
    if armed:
        env["PLANE_EMIT_ENABLED"] = "1"     # ignored since R1; kept for the shape
    if not armed:
        env.pop("PLANE_EMIT_DISABLED")  # validated scratch destination, default-on contract
    if disabled:
        env["PLANE_EMIT_DISABLED"] = "1"
    return libdir, bot, env


def _tick(libdir: Path, bot: Path, env: dict):
    calls = libdir / "admission-fixture.calls"
    before = calls.read_text() if calls.exists() else ""
    result = subprocess.run(
        ["bash", str(libdir / "keepalive.sh"), str(bot)],
        capture_output=True, text=True, env=env, timeout=120)
    assert calls.read_text() == before + "keepalive\n", result.stderr
    return result


def _samples(root: Path):
    replay_staged(root)
    db = db_path(root)
    if not db.is_file():
        return []
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT subject_kind, subject_uid, metric, value"
            " FROM metric_samples ORDER BY ingest_seq")]
    except sqlite3.OperationalError:
        return []          # db mid-creation by the background emit
    finally:
        conn.close()


def _wait_samples(root: Path, n: int = 1, timeout: float = 20.0):
    """The emit is backgrounded; poll staging and replay before asserting."""
    deadline = time.monotonic() + timeout
    rows = _samples(root)
    while len(rows) < n and time.monotonic() < deadline:
        time.sleep(0.2)
        rows = _samples(root)
    return rows


@pytest.mark.harness
@pytest.mark.parametrize("case", ["enabled", "off", "no-token"])
def test_dark_bridge_restart_budget(tmp_path, scratch_plane_env, case):
    """#453. Real idle pane, private Plane and recording service managers."""
    from claudlobby.plane.db import connect_ro
    from tests.test_plane_events_door import _serving
    from tests.test_vault_sync import _manager_box

    lib, bot, env = _rig(tmp_path, scratch_plane_env=scratch_plane_env)
    sockets = scratch_plane_env.socket_dir()
    state = tmp_path / "telegram"
    state.mkdir()  # No poller pid.
    with (bot / "bot.conf").open("a") as out:
        out.write('BOT_ID=b1\nTMUX_SOCKET=b1\nTELEGRAM_BOT_HANDLE=example_bot\n'
                  f'TELEGRAM_STATE_DIR="{state}"\nTELEGRAM_TOKEN_ENV_NAME=EXAMPLE_TOKEN\n'
                  f'OBSERVABILITY_BRIDGE_HEAL={int(case != "off")}\n'
                  'OBSERVABILITY_BRIDGE_DOWN_GRACE=0\nBRIDGE_HEAL_MAX_ATTEMPTS=2\n')
    if case != "no-token":
        (bot / ".env").write_text("EXAMPLE_TOKEN=8888888:AAAAAAAAAAAAAAAAAAAA\n")
    # A fallback launch cannot count as the selected service restart.
    (lib / "start-bot.sh").write_text("#!/bin/bash\nexit 1\n")
    restarts = bot / "start-stub.log"
    # _manager_box supplies only the idle pane; no manager or vault is under test.
    with (_manager_box(tmp_path, sockets, "kfleet", "b1", tmp_path / "vault"),
          _serving(tmp_path, scratch_plane_env) as socket):
        env.update(TMUX_BIN=shutil.which("tmux"), TMUX_TMPDIR=str(sockets), PLANE_SOCKET=str(socket))
        counts = [1, 2, 2, 2] if case == "enabled" else [0]
        expected = ["poller dark, bounce attempt 1/2", "poller dark, bounce attempt 2/2",
                    "budget exhausted (2/2), escalated"] if case == "enabled" else []
        for tick, total in enumerate(counts, 1):
            result = _tick(lib, bot, env)
            assert result.returncode == 0, result.stderr
            calls = restarts.read_text().splitlines() if restarts.exists() else []
            assert calls == ["started"] * total
            with connect_ro(db_path(tmp_path)) as conn:
                heals = conn.execute("SELECT subject_alias, detail FROM events "
                                     "WHERE event = 'bridge_heal' ORDER BY ingest_seq").fetchall()
            assert [(bot_id, json.loads(detail)["data"]["detail"]) for bot_id, detail in heals] == [
                ("bot:kfleet/b1", detail) for detail in expected[:tick]]
            assert (bot / "data/.bridge-heal-escalated").is_file() == (tick >= 3)
    with connect_ro(db_path(tmp_path)) as conn:
        down = conn.execute("SELECT detail FROM events WHERE event = 'bridge_down'").fetchall()
    assert [json.loads(detail)["data"].get("bots") for (detail,) in down] == [["b1"]] * (case == "enabled")
    states = [json.loads(row["value"])["state"] for row in _wait_samples(tmp_path) if row["metric"] == "bot.heartbeat"]
    # Consecutive ticks can share an in-flight heartbeat writer.
    assert set(states) == {"IDLE"}


def test_idle_tick_records_the_heartbeat_only(tmp_path, *, scratch_plane_env):
    """One sample per live tick (r2 volume fold): session-up-ness is
    derivable from heartbeat presence, so the per-tick session_up=true row
    is gone — pinned, because its return would double the lane."""
    libdir, bot, env = _rig(tmp_path, scratch_plane_env=scratch_plane_env)
    r = _tick(libdir, bot, env)
    assert r.returncode == 0, r.stderr
    rows = _wait_samples(tmp_path)
    assert [s["metric"] for s in rows] == ["bot.heartbeat"]
    hb = json.loads(rows[0]["value"])
    assert hb["state"] == "IDLE"
    assert "marker_age_s" not in hb       # no marker -> no fabricated age
    assert rows[0]["subject_kind"] == "bot_instance"
    assert rows[0]["subject_uid"].startswith("boti_")


@pytest.mark.parametrize("fresh", [True, False], ids=["tool", "turn"])
def test_busy_tick_keeps_reload_pending(tmp_path, scratch_plane_env, fresh):
    """A fresh tool call or a visibly active turn alone must defer a reload."""
    libdir, bot, env = _rig(
        tmp_path, pane="> " if fresh else "Thinking... (esc to interrupt)",
        fresh_marker=fresh, scratch_plane_env=scratch_plane_env,
    )
    pending = bot / "data/.reload-pending"
    pending.touch()
    r = _tick(libdir, bot, env)
    assert r.returncode == 0, r.stderr
    hb = next(json.loads(s["value"]) for s in _wait_samples(tmp_path)
              if s["metric"] == "bot.heartbeat")
    assert hb["state"] == "BUSY"
    if fresh:
        assert isinstance(hb["marker_age_s"], int) and hb["marker_age_s"] >= 0
    else:
        assert "marker_age_s" not in hb
    assert pending.exists()
    assert not (bot / "data/.idle").exists()


def test_unknown_pane_records_unknown(tmp_path, *, scratch_plane_env):
    libdir, bot, env = _rig(tmp_path, pane="#### garbage ####", scratch_plane_env=scratch_plane_env)
    r = _tick(libdir, bot, env)
    assert r.returncode == 0, r.stderr
    hb = next(json.loads(s["value"]) for s in _wait_samples(tmp_path)
              if s["metric"] == "bot.heartbeat")
    assert hb["state"] == "UNKNOWN"



def test_held_pane_records_held_and_types_nothing(tmp_path, *, scratch_plane_env):
    """#2070: a box holding text that was never submitted, with no turn running,
    is HELD. The heartbeat says so, data/.held carries the time it was first
    seen, .idle is not written, and no key goes into the box: a pending reload
    stays pending. The rig runs with no locale set, where the idle pattern
    matched this frame's border bytes and called it IDLE."""
    libdir, bot, env = _rig(tmp_path, scratch_plane_env=scratch_plane_env)
    frame = tmp_path / "held-frame.txt"
    frame.write_bytes(
        (REPO / "tests/fixtures/pane-states/input-held-cr.txt").read_bytes())
    sends = tmp_path / "sends.log"
    (tmp_path / "tmux").write_text(
        "#!/bin/bash\ncase \"$*\" in\n"
        "  *has-session*) exit 0 ;;\n"
        f"  *capture-pane*) cat {json.dumps(str(frame))} ;;\n"
        f"  *send-keys*) printf '%s\\n' \"$*\" >> {json.dumps(str(sends))} ;;\n"
        "  *) exit 0 ;;\nesac\n")
    (bot / "data" / ".reload-pending").touch()
    r = _tick(libdir, bot, env)
    assert r.returncode == 0, r.stderr
    hb = next(json.loads(s["value"]) for s in _wait_samples(tmp_path)
              if s["metric"] == "bot.heartbeat")
    assert hb["state"] == "HELD"
    held = bot / "data" / ".held"
    assert held.is_file() and held.read_text().strip().isdigit()
    assert not (bot / "data" / ".idle").exists()
    assert (bot / "data" / ".reload-pending").exists()
    assert not sends.exists() or not sends.read_text().strip(), sends.read_text()
    assert " HELD " in (bot / "keepalive.log").read_text()

def test_dead_session_records_session_down_and_no_heartbeat(tmp_path, *, scratch_plane_env):
    """The dead path records the one fact it observed (session_up=false)
    and NO heartbeat — no pane was classified, and a fabricated verdict is
    the lie this lane exists to kill. The restart still runs (stub)."""
    libdir, bot, env = _rig(tmp_path, has_session=False, scratch_plane_env=scratch_plane_env)
    r = _tick(libdir, bot, env)
    assert r.returncode == 0, r.stderr
    rows = _wait_samples(tmp_path)
    assert [s["metric"] for s in rows] == ["bot.session_up"]
    assert json.loads(rows[0]["value"]) is False
    assert (bot / "start-stub.log").exists()   # the restart ladder ran


def test_records_without_any_flag_and_disabled_emits_nothing(tmp_path, *, scratch_plane_env):
    """The always-on contract (F18 closure R1): a tick with NO plane flag in
    its environment records its heartbeat; PLANE_EMIT_DISABLED=1 records
    nothing (the tick itself still runs, rc 0)."""
    libdir, bot, env = _rig(tmp_path, armed=False, scratch_plane_env=scratch_plane_env)
    r = _tick(libdir, bot, env)
    assert r.returncode == 0, r.stderr
    rows = _wait_samples(tmp_path)
    assert "bot.heartbeat" in [s["metric"] for s in rows]
    d = tmp_path / "disabled"
    d.mkdir()
    libdir2, bot2, env2 = _rig(d, disabled=True, scratch_plane_env=scratch_plane_env)
    r = _tick(libdir2, bot2, env2)
    assert r.returncode == 0, r.stderr
    time.sleep(2)                       # the emit is backgrounded; give a silenced one nothing to do
    assert not db_path(d).is_file()


def test_heartbeat_subject_joins_the_registry_keyframe(tmp_path, *, scratch_plane_env):
    """THE join pin: identity resolution lands the sample on the SAME uid
    the registry keyframes use for this instance — presence joins
    equipment/history with no glue. (bot entity_type -> bot_instance kind,
    same alias, one identity.)"""
    libdir, bot, env = _rig(tmp_path, scratch_plane_env=scratch_plane_env)
    emit_batch(tmp_path, [{
        "event_type": "registry_snapshot", "emitter": "t", "fleet": "kfleet",
        "payload": {"entity_type": "bot", "entity_alias": "bot:kfleet/b1",
                    "cause": "generate", "scan_id": "s1",
                    "payload": {"alias": "bot:kfleet/b1", "account": "a",
                                "service": "s", "model": "opus",
                                "posture": {"permissions_mode": "plan"},
                                "composed_hashes": {}, "declared_hash": "d",
                                "schema_version": "1"}}}])
    r = _tick(libdir, bot, env)
    assert r.returncode == 0, r.stderr
    assert len(_wait_samples(tmp_path, n=1)) >= 1
    conn = sqlite3.connect(db_path(tmp_path))
    key_uid = conn.execute(
        "SELECT entity_uid FROM registry_snapshots").fetchone()[0]
    hb_uid = conn.execute(
        "SELECT subject_uid FROM metric_samples"
        " WHERE metric='bot.heartbeat'").fetchone()[0]
    conn.close()
    assert hb_uid == key_uid


def test_future_marker_age_clamps_at_zero(tmp_path, *, scratch_plane_env):
    """r2 (probed): an RTC-skewed future mtime recorded a gigantic
    negative marker_age_s verbatim. Age has floor semantics — clamp at 0,
    never a signed delta."""
    libdir, bot, env = _rig(tmp_path, scratch_plane_env=scratch_plane_env)
    marker = bot / "data" / ".last-tool-call"
    marker.touch()
    import os
    future = time.time() + 86400 * 30
    os.utime(marker, (future, future))
    r = _tick(libdir, bot, env)
    assert r.returncode == 0, r.stderr
    hb = next(json.loads(s["value"]) for s in _wait_samples(tmp_path)
              if s["metric"] == "bot.heartbeat")
    assert hb["state"] == "BUSY"          # pre-existing marker_age_within
    assert hb["marker_age_s"] == 0


def _wedge_client(libdir, seconds):
    """Stall only the Plane client. The pane reads also use Python."""
    client = libdir / "plane-socket-client.py"
    client.unlink()  # Replace the fixture link, never its target.
    client.write_text(f"import time\ntime.sleep({seconds})\n")
    return client


def test_wedged_emit_never_stalls_the_tick(tmp_path, *, scratch_plane_env):
    """The fold's load-bearing property, pinned by TIME: with the emit
    rung wedged (a 60s-sleeping native client, no daemon), the tick must return
    promptly — the watchdog can never wait on a record. The row pins
    cannot see this (a synchronous emit passes them too — caught when the
    unbackground mutation came back green)."""
    libdir, bot, env = _rig(tmp_path, scratch_plane_env=scratch_plane_env)
    _wedge_client(libdir, 60)
    t0 = time.monotonic()
    r = _tick(libdir, bot, env)
    elapsed = time.monotonic() - t0
    assert r.returncode == 0, r.stderr
    assert elapsed < 15, f"tick stalled {elapsed:.1f}s behind a wedged emit"


def test_pid_guard_honors_fresh_claims_and_ignores_stale_ones(tmp_path, *, scratch_plane_env):
    """Live-found within minutes of deploy: kill -0 alone let a RE-USED
    pid block a bot's emissions indefinitely (takahashi, pid 1543 held by
    an unrelated long-lived process). The claim is honored only while
    FRESH; a stale pidfile — wedge or reuse alike — admits one new emit."""
    import os
    libdir, bot, env = _rig(tmp_path, scratch_plane_env=scratch_plane_env)
    holder = subprocess.Popen(["sleep", "300"])
    try:
        pidf = bot / "data" / ".plane-presence.pid"
        pidf.write_text(str(holder.pid))
        r = _tick(libdir, bot, env)          # fresh claim + live pid: skip
        assert r.returncode == 0, r.stderr
        time.sleep(2)
        assert _samples(tmp_path) == []
        old = time.time() - 600
        os.utime(pidf, (old, old))           # stale claim, same live pid
        r2 = _tick(libdir, bot, env)
        assert r2.returncode == 0, r2.stderr
        rows = _wait_samples(tmp_path)
        assert [s["metric"] for s in rows] == ["bot.heartbeat"]
    finally:
        holder.kill()


@pytest.mark.parametrize("timeout, claim_age, emits", [("01750", 1100, False), ("090", 110, True)])
def test_a_leading_zero_in_the_emit_timeout_is_read_in_base_10(
    tmp_path, timeout, claim_age, emits, *, scratch_plane_env
):
    """A running emit's claim holds for the timeout plus 10 s; a tick that emits takes it over."""
    import os
    libdir, bot, env = _rig(tmp_path, scratch_plane_env=scratch_plane_env)
    env["KEEPALIVE_EMIT_TIMEOUT_S"] = timeout
    holder = subprocess.Popen(["sleep", "300"])
    try:
        pidf = bot / "data" / ".plane-presence.pid"
        pidf.write_text(str(holder.pid))
        os.utime(pidf, (time.time() - claim_age,) * 2)
        r = _tick(libdir, bot, env)
        assert r.returncode == 0, r.stderr
        assert (pidf.read_text() != str(holder.pid)) is emits
    finally:
        holder.kill()


def test_wedged_emit_is_reaped_at_the_timeout(tmp_path, *, scratch_plane_env):
    """Retro round: under a PERMANENTLY wedged rung the unbounded emit
    made pileup a rate, not a ceiling (~720 stuck procs/day on the
    documented D-state mode). The reaper kills the emit at
    KEEPALIVE_EMIT_TIMEOUT_S; the pin runs a 3s bound against a 300s
    wedge and asserts the wedge process is GONE shortly after."""
    libdir, bot, env = _rig(tmp_path, scratch_plane_env=scratch_plane_env)
    wedge = _wedge_client(libdir, 300)
    # 8s, not 3: under battery load the reaper can win the race against
    # the native-client SPAWN itself, failing
    # phase 1 vacuously — measured as a battery-only flake
    env["KEEPALIVE_EMIT_TIMEOUT_S"] = "8"
    r = _tick(libdir, bot, env)
    assert r.returncode == 0, r.stderr

    def _wedge_alive() -> bool:
        p = subprocess.run(["pgrep", "-f", str(wedge)],
                           capture_output=True, text=True)
        return bool(p.stdout.strip())

    # phase 1: the wedge must APPEAR first — asserting absence from t=0
    # passes vacuously before the native client has spawned it (caught
    # when the remove-the-reaper mutation came back green)
    deadline = time.monotonic() + 15
    while not _wedge_alive() and time.monotonic() < deadline:
        time.sleep(0.5)
    assert _wedge_alive(), "wedge never spawned — cannot exercise the reaper"
    # phase 2: the reaper removes it well before its 300s sleep
    deadline = time.monotonic() + 30
    while _wedge_alive() and time.monotonic() < deadline:
        time.sleep(1)
    assert not _wedge_alive(), "the wedged emit survived its reaper"


def _reload_rig(tmp_path: Path, *, scratch_plane_env, shows_typed: bool):
    """An IDLE bot with a reload pending, and a tmux that remembers what was
    typed into the box. shows_typed=False is a TUI that never draws it."""
    libdir, bot, env = _rig(tmp_path, scratch_plane_env=scratch_plane_env)
    from tests.conftest import fake_tmux_input_box
    fake_tmux_input_box(tmp_path / "tmux", tmp_path / "pane-state", echoes=shows_typed)
    (bot / "data" / ".reload-pending").touch()
    env.update({"PANE_SEND_SETTLE_S": "0", "PANE_SEND_SHOWN_TICKS": "2",
                "PANE_SEND_VERIFY_TICKS": "1"})
    return libdir, bot, env


def test_reload_is_left_pending_when_its_command_never_shows(tmp_path, *, scratch_plane_env):
    """#1236: the send withholds its Enter when the box never shows the typed
    command, and keepalive must neither abort on that nor clear the marker:
    the next idle tick tries again. The tick still ends 0, with no Enter sent
    blind into the box."""
    libdir, bot, env = _reload_rig(tmp_path, scratch_plane_env=scratch_plane_env,
                                   shows_typed=False)
    r = _tick(libdir, bot, env)
    assert r.returncode == 0, r.stderr
    assert (bot / "data" / ".reload-pending").exists()
    log = (bot / "keepalive.log").read_text()
    assert "RELOAD — not submitted; left pending for the next idle tick" in log
    assert "RELOAD — sent" not in log
    assert "Enter was withheld" in r.stderr


def test_reload_clears_the_marker_once_both_commands_submit(tmp_path, *, scratch_plane_env):
    """The positive control for the case above: a box that shows each typed
    command gets its Enter, and the marker is cleared."""
    libdir, bot, env = _reload_rig(tmp_path, scratch_plane_env=scratch_plane_env,
                                   shows_typed=True)
    r = _tick(libdir, bot, env)
    assert r.returncode == 0, r.stderr
    assert not (bot / "data" / ".reload-pending").exists()
    log = (bot / "keepalive.log").read_text()
    assert "RELOAD — sent /reload-plugins + /reload-skills (live update)" in log
