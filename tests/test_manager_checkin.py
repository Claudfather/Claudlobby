"""Python-wrapped bash test for claudlobby/_runtime_scripts/manager-checkin.sh (manager check-in PR 2,
chunk 2: the trigger). Spec: documentation/plans/2026-09-13-manager-checkin-design.md
section 5.

The composed `<prefix>.manager-checkin` FLEET timer runs
``manager-checkin.sh <fleet> [--min-gap-s N]``. For each bot the roster
declares in the named fleet, it fires `/checkin` into the bot's own session
through the slash-aware dispatch.sh when the bot is a MANAGER, is EQUIPPED
(the composed `checkin` skill symlink resolves), its session is ALIVE, it is
IDLE, and the plane shows no recent `checkin_triggered` row for it inside the
min-gap window -- recording `checkin_triggered` on a real send and
`checkin_skipped` (with a reason) on every gated skip except the two silent
ones (not a manager, not equipped) and the three a row would only repeat or
could not reach (rate limited, a trigger still queued for ingest,
unreachable). A beat held because the staged and spool queues could not be
read in full is recorded (`queue_deep`, `queue_unreadable`, #2445). Inside the
gap, a report its manager has not acknowledged whose one notice found no
receipt brings the beat early, once (#2842): the stub steers that read
(`--checkin-early`) apart, and the end-to-end tests run the shipped reader
over a real Plane. The scan
reads a stage the socket client did not finish (a dot name, which bash's `*`
passes over) and never the spool's own temps (#2448). It fails CLOSED: an
unreachable plane (rc 3) skips without firing and without a row. A manager held
by a usage limit gets no beat before the reset (`usage_limit`, #1598), except
one each time its last beat passes the quiet gate's ceiling.

The harness test runs the shipped timer and dispatch against a private tmux
input box and Plane. Like test_briefing_trigger.py, the unit tests copy the
script next to stub helpers to exercise its control flow without a tmux server or a
real plane db. `lib-common.sh` is stubbed down to the 14 helpers the script
calls; `bot_is_manager` / `bot_conf_get` read the REAL bot.conf files
`_run` writes (so the BOT_ID-vs-directory-name distinction is genuine, not
env-steered), and `dispatch.sh` / `plane-lookup.py` are stand-ins that capture
their inputs to files the assertions read.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[1]
TRIGGER = REPO / "claudlobby/_runtime_scripts" / "manager-checkin.sh"

DEFAULT_MIN_GAP_S = 2700

# Stub lib-common: every helper manager-checkin.sh sources. install_error_trap
# and the tmux/time/log primitives are no-ops or fixed values, exactly the
# test_briefing_trigger.py shape. bot_is_manager and bot_conf_get are REAL
# (minimal) reimplementations reading the bot.conf _run() writes, so the
# manager/worker and BOT_ID/directory-name distinctions are genuine rather
# than env-steered. declared_bots_strict, check_tmux_session, bot_is_busy and
# emit_fleet_event are steered by env / capture files, per test.
STUB_LIB_COMMON = """\
#!/bin/bash
install_error_trap() { :; }

declared_bots_strict() {
    local bad_out=""
    [ "${1:-}" = "--bad-out" ] && bad_out="${2:-}"
    if [ -s "$STUB_ROSTER_BAD_FILE" ]; then
        if [ -n "$bad_out" ]; then
            cat "$STUB_ROSTER_BAD_FILE" > "$bad_out"
        else
            cat "$STUB_ROSTER_BAD_FILE" >&2
        fi
    elif [ -n "$bad_out" ]; then
        : > "$bad_out"
    fi
    [ -s "$STUB_ROSTER_FILE" ] && cat "$STUB_ROSTER_FILE"
    if [ -s "$STUB_ROSTER_BAD_FILE" ]; then
        return 1
    fi
    return 0
}

bot_is_manager() {
    local bot_dir="$1" mgr bid
    mgr=$(grep '^MANAGER_TMUX=' "$bot_dir/bot.conf" 2>/dev/null | tail -1 | sed 's/^MANAGER_TMUX=//')
    bid=$(grep '^BOT_ID=' "$bot_dir/bot.conf" 2>/dev/null | tail -1 | sed 's/^BOT_ID=//')
    [ -n "$bid" ] && [ "$mgr" = "$bid" ]
}

bot_conf_get() {
    local bot_dir="$1" key="$2" default="$3" val
    val=$(grep "^$key=" "$bot_dir/bot.conf" 2>/dev/null | tail -1 | sed "s/^$key=//")
    if [ -n "$val" ]; then
        printf '%s' "$val"
    else
        printf '%s' "$default"
    fi
    return 0
}

tmux_socket_for_bot() { printf 'fakesock'; return 0; }
check_tmux_session() { return "${STUB_SESSION_RC:-0}"; }

# bot_is_busy: a plain fixed rc for every existing caller (STUB_BUSY_RC,
# default 1 = idle). STUB_BUSY_RC_2 additionally steers the SECOND and every
# later call in the process (via a call-count file), for the gate-vs-send
# re-check (A4) -- idle at the gate, busy at the send.
bot_is_busy() {
    local n
    n=$(( $(cat "$STUB_BUSY_CALLS" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$STUB_BUSY_CALLS"
    if [ "$n" -ge 2 ] && [ -n "${STUB_BUSY_RC_2:-}" ]; then
        return "$STUB_BUSY_RC_2"
    fi
    return "${STUB_BUSY_RC:-1}"
}

# The shipped usage-limit rule, never a copy of it: the real lib-common.sh, read
# in a shell of its own, so nothing else of that file reaches these tests.
bot_is_usage_limited() {
    USAGE_LIMIT_UNTIL="$(bash -c '. "$1" && bot_is_usage_limited "$2" && printf "%s" "$USAGE_LIMIT_UNTIL"' _ "$REAL_LIB_COMMON" "$1")"
}

emit_fleet_event() {
    printf '%s\\t%s\\t%s\\t%s\\t%s\\t%s\\n' "$1" "$2" "${3:-}" "${4:-}" "${5:-}" "${FLEET_NAME:-}" >> "$EVENTS_CAPTURE"
}

epoch_to_iso_utc() {
    local epoch="$1"
    if date -u -r "$epoch" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null; then
        return 0
    fi
    date -u -d "@$epoch" +%Y-%m-%dT%H:%M:%SZ
}

safe_mktemp() { mktemp; }
ts_iso() { printf '%s' "2026-07-16T00:00:00Z"; }
setup_log_dir() { mkdir -p "$(dirname "$1")" 2>/dev/null || true; }
json_escape() { printf '%s' "$1" | sed 's/\\\\/\\\\\\\\/g; s/"/\\\\"/g'; }
"""

# Stub dispatch.sh: capture <session>\\t<message>, exit with the steered code
# (test_briefing_trigger.py's STUB_DISPATCH, verbatim).
STUB_DISPATCH = """\
#!/bin/bash
printf '%s\\t%s' "$1" "$2" > "$DISPATCH_CAPTURE"
exit "${STUB_DISPATCH_RC:-0}"
"""

# Stub plane-lookup.py: record the argv the trigger called it with (the
# rate-limit read's own assertions), print a hit when the test wants the
# min-gap window to suppress the beat, and exit with the steered code (3 =
# unreachable, per plane-lookup.py's real contract). The early read inside
# the gap (`--checkin-early`, #2842) is steered apart: its argv goes to its
# own capture, and it prints STUB_PLANE_EARLY and exits STUB_PLANE_EARLY_RC.
STUB_PLANE_LOOKUP = """\
#!/usr/bin/env python3
import os
import sys
import time
from datetime import datetime

if "--checkin-early" in sys.argv[1:]:
    capture = os.environ.get("STUB_PLANE_EARLY_ARGV_CAPTURE")
    if capture:
        with open(capture, "w") as f:
            f.write("\\t".join(sys.argv[1:]))
    sys.stdout.write(os.environ.get("STUB_PLANE_EARLY", ""))
    sys.exit(int(os.environ.get("STUB_PLANE_EARLY_RC", "0")))

# The quiet gate (`--checkin-quiet`) and its once-a-window row read
# (`--type checkin_skipped`) are steered apart too. Unsteered, the gate answers
# as a real Plane does for a manager with no beat recorded yet: fire.
if "--checkin-quiet" in sys.argv[1:]:
    capture = os.environ.get("STUB_PLANE_QUIET_ARGV_CAPTURE")
    if capture:
        with open(capture, "w") as f:
            f.write("\\t".join(sys.argv[1:]))
    sys.stdout.write(os.environ.get("STUB_PLANE_QUIET", "changed\\tno_trigger\\t-\\n"))
    sys.exit(int(os.environ.get("STUB_PLANE_QUIET_RC", "0")))
if "checkin_skipped" in sys.argv[1:]:
    sys.stdout.write(os.environ.get("STUB_PLANE_SKIPPED", ""))
    sys.exit(int(os.environ.get("STUB_PLANE_SKIPPED_RC", "0")))

argv_capture = os.environ.get("STUB_PLANE_ARGV_CAPTURE")
if argv_capture:
    with open(argv_capture, "w") as f:
        f.write("\\t".join(sys.argv[1:]))

hits = os.environ.get("STUB_PLANE_HITS", "")
# The newest beat, by its age: a read finds it when its window reaches back to it.
beat_ago = os.environ.get("STUB_PLANE_LAST_BEAT_AGO_S")
if beat_ago:
    since = datetime.fromisoformat(sys.argv[sys.argv.index("--since") + 1].replace("Z", "+00:00"))
    if since.timestamp() <= time.time() - int(beat_ago):
        hits = '{"type":"checkin_triggered"}\\n'
if hits:
    sys.stdout.write(hits)

# Ingest landing just after this committed read answered empty: the queued
# entry is committed, then deleted, so a later queue scan would find nothing.
ingested = os.environ.get("STUB_PLANE_INGEST_AFTER_READ")
if ingested and os.path.exists(ingested):
    os.unlink(ingested)

sys.exit(int(os.environ.get("STUB_PLANE_RC", "0")))
"""


def _run(
    tmp_path: Path,
    *,
    bots: list[dict],
    fleet: str | None = "f",
    extra_args: list[str] | None = None,
    env_extra: dict | None = None,
    roster_bad: list[str] | None = None,
    real_lookup: bool = False,
scratch_plane_env) -> tuple[int, str, str]:
    libdir = tmp_path / "lib"
    libdir.mkdir(exist_ok=True)
    (libdir / "lib-common.sh").write_text(STUB_LIB_COMMON)
    dispatch = libdir / "dispatch.sh"
    dispatch.write_text(STUB_DISPATCH)
    dispatch.chmod(0o755)
    plane_lookup = libdir / "plane-lookup.py"
    if plane_lookup.is_symlink() or plane_lookup.exists():
        plane_lookup.unlink()      # never write a stub through a link to the shipped reader
    if real_lookup:
        # The shipped reader, through a link: it loads plane-readers.py and the
        # report codec from beside its real path, as an install does.
        plane_lookup.symlink_to(REPO / "claudlobby/_runtime_scripts" / "plane-lookup.py")
    else:
        plane_lookup.write_text(STUB_PLANE_LOOKUP)
        plane_lookup.chmod(0o755)
    (libdir / "manager-checkin.sh").write_text(TRIGGER.read_text())

    bots_dir = tmp_path / "bots"
    roster_lines = []
    for spec in bots:
        dir_name = spec["dir"]
        bfleet = spec.get("fleet", "f")
        bot_id = spec.get("bot_id", dir_name)
        manager = spec.get("manager", True)
        equip = spec.get("equip", "equipped")

        bdir = bots_dir / dir_name
        bdir.mkdir(parents=True, exist_ok=True)
        mgr_value = bot_id if manager else "someone-else-entirely"
        (bdir / "bot.conf").write_text(f"BOT_ID={bot_id}\nMANAGER_TMUX={mgr_value}\n{spec.get('conf', '')}")

        if equip in ("equipped", "dangling"):
            skills = bdir / ".claude" / "skills"
            skills.mkdir(parents=True, exist_ok=True)
            link = skills / "checkin"
            # _run() may be called more than once against the same tmp_path
            # (the flag-vs-env min-gap test): drop any symlink a prior call
            # in this same test left behind before re-creating it.
            if link.is_symlink() or link.exists():
                link.unlink()
            if equip == "equipped":
                target = tmp_path / "skill-targets" / dir_name
                target.mkdir(parents=True, exist_ok=True)
                link.symlink_to(target)
            else:
                link.symlink_to(tmp_path / "no-such-target" / dir_name)
        elif equip != "none":
            raise ValueError(f"unknown equip mode: {equip!r}")

        roster_lines.append(f"{dir_name}\t{bfleet}\t{bdir}")

    roster_file = tmp_path / "roster_stdout"
    roster_file.write_text("\n".join(roster_lines) + ("\n" if roster_lines else ""))
    roster_bad_file = tmp_path / "roster_bad"
    roster_bad_file.write_text(
        "\n".join(roster_bad) + "\n" if roster_bad else ""
    )

    env = {
        **os.environ,
        "CLAUDLOBBY_ROOT": str(tmp_path),
        "MANAGER_CHECKIN_LOG": str(tmp_path / "checkin.log"),
        "DISPATCH_CAPTURE": str(tmp_path / "dispatch_capture"),
        "EVENTS_CAPTURE": str(tmp_path / "events_capture"),
        "STUB_ROSTER_FILE": str(roster_file),
        "STUB_ROSTER_BAD_FILE": str(roster_bad_file),
        "STUB_PLANE_ARGV_CAPTURE": str(tmp_path / "plane_argv_capture"),
        "STUB_PLANE_EARLY_ARGV_CAPTURE": str(tmp_path / "plane_early_argv_capture"),
        "STUB_PLANE_QUIET_ARGV_CAPTURE": str(tmp_path / "plane_quiet_argv_capture"),
        "STUB_BUSY_CALLS": str(tmp_path / "busy_calls"),
        "REAL_LIB_COMMON": str(TRIGGER.with_name("lib-common.sh")),
    }
    env.pop("CLAUDLOBBY_FLEET", None)
    env.pop("CHECKIN_MIN_GAP_S", None)
    env.pop("CHECKIN_MAX_QUIET_S", None)
    env.pop("FLEET_NAME", None)
    env.update(scratch_plane_env(tmp_path))
    if env_extra:
        env.update(env_extra)

    argv = ["bash", str(libdir / "manager-checkin.sh")]
    if fleet is not None:
        argv.append(fleet)
    if extra_args:
        argv.extend(extra_args)

    proc = subprocess.run(argv, env=env, capture_output=True, text=True)
    return proc.returncode, proc.stdout, proc.stderr


def _dispatched(tmp_path: Path) -> str:
    f = tmp_path / "dispatch_capture"
    return f.read_text() if f.exists() else ""


def _events(tmp_path: Path) -> list[dict]:
    f = tmp_path / "events_capture"
    if not f.exists():
        return []
    out = []
    for line in f.read_text().splitlines():
        if not line:
            continue
        parts = line.split("\t")
        parts += [""] * (6 - len(parts))
        event_type, source, data_json, bot_dir, bot_id, fleet_name_env = parts[:6]
        data = json.loads(data_json) if data_json else {}
        out.append(
            {
                "type": event_type,
                "source": source,
                "data": data,
                "bot_dir": bot_dir,
                "bot_id": bot_id,
                "fleet_name_env": fleet_name_env,
            }
        )
    return out


def _log(tmp_path: Path) -> str:
    f = tmp_path / "checkin.log"
    return f.read_text() if f.exists() else ""


def _plane_argv(tmp_path: Path) -> list[str]:
    f = tmp_path / "plane_argv_capture"
    return f.read_text().split("\t") if f.exists() else []


def _flag(argv: list[str], name: str) -> str | None:
    if name in argv:
        idx = argv.index(name)
        if idx + 1 < len(argv):
            return argv[idx + 1]
    return None


def _since_epoch(argv: list[str]) -> float:
    since = _flag(argv, "--since")
    assert since is not None, argv
    return (
        datetime.strptime(since, "%Y-%m-%dT%H:%M:%SZ")
        .replace(tzinfo=timezone.utc)
        .timestamp()
    )


def test_an_equipped_idle_manager_gets_slash_checkin_in_its_own_session(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}], scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == "mgr\t/checkin"
    events = _events(tmp_path)
    assert [e["type"] for e in events] == ["checkin_triggered"]


def test_the_plane_row_is_anchored_on_BOT_ID_not_the_directory_name(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(
        tmp_path, bots=[{"dir": "mgrdir", "fleet": "f", "bot_id": "lead"}]
    , scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    session, message = _dispatched(tmp_path).split("\t")
    assert session == "mgrdir"
    assert message == "/checkin"
    events = _events(tmp_path)
    assert len(events) == 1
    assert events[0]["type"] == "checkin_triggered"
    assert events[0]["bot_id"] == "lead"


def test_the_triggered_row_anchors_on_the_argv_fleet_not_an_ambient_one(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(
        tmp_path,
        bots=[{"dir": "mgr", "fleet": "f"}],
        env_extra={"FLEET_NAME": "otherfleet"},
    scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    events = _events(tmp_path)
    assert [e["type"] for e in events] == ["checkin_triggered"]
    assert events[0]["fleet_name_env"] == "f"


def test_a_worker_is_never_injected_into(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(
        tmp_path, bots=[{"dir": "w1", "fleet": "f", "manager": False}]
    , scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == []


def test_a_manager_without_the_composed_skill_symlink_is_skipped_silently(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(
        tmp_path, bots=[{"dir": "mgr", "fleet": "f", "equip": "none"}]
    , scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == []


def test_a_dangling_skill_symlink_counts_as_unequipped(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(
        tmp_path, bots=[{"dir": "mgr", "fleet": "f", "equip": "dangling"}]
    , scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == []


def test_a_manager_whose_session_is_down_is_recorded_not_injected(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(
        tmp_path,
        bots=[{"dir": "mgr", "fleet": "f"}],
        env_extra={"STUB_SESSION_RC": "1"},
    scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    events = _events(tmp_path)
    assert len(events) == 1
    assert events[0]["type"] == "checkin_skipped"
    assert events[0]["data"]["reason"] == "session_down"


def test_a_busy_manager_is_never_injected_into_mid_turn(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(
        tmp_path,
        bots=[{"dir": "mgr", "fleet": "f"}],
        env_extra={"STUB_BUSY_RC": "0"},
    scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    events = _events(tmp_path)
    assert len(events) == 1
    assert events[0]["type"] == "checkin_skipped"
    assert events[0]["data"]["reason"] == "busy"


def test_a_manager_idle_at_the_gate_but_busy_at_the_send_gets_no_dispatch(tmp_path, *, scratch_plane_env):
    # A4: the plane rate-limit read sits between the gate check and the send,
    # so a re-check immediately before dispatch.sh catches a manager that went
    # busy in that window -- idle on the first bot_is_busy call, busy on the
    # second.
    rc, _out, err = _run(
        tmp_path,
        bots=[{"dir": "mgr", "fleet": "f"}],
        env_extra={"STUB_BUSY_RC": "1", "STUB_BUSY_RC_2": "0"},
    scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    events = _events(tmp_path)
    assert [e["type"] for e in events] == ["checkin_skipped"]
    assert events[0]["data"]["reason"] == "busy"


def test_a_recent_trigger_inside_the_min_gap_suppresses_the_beat(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(
        tmp_path,
        bots=[{"dir": "mgr", "fleet": "f"}],
        env_extra={"STUB_PLANE_HITS": '{"ts":"2026-09-18T00:00:00Z"}\n'},
    scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == []


def test_the_rate_limit_read_names_the_manager_the_type_and_the_window(tmp_path, *, scratch_plane_env):
    before = time.time()
    rc, _out, err = _run(tmp_path, bots=[{"dir": "lead", "fleet": "f"}], scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    argv = _plane_argv(tmp_path)
    assert "--events" in argv
    assert _flag(argv, "--fleet") == "f"
    assert _flag(argv, "--bot") == "lead"
    assert _flag(argv, "--type") == "checkin_triggered"
    since_epoch = _since_epoch(argv)
    assert abs(since_epoch - (before - (DEFAULT_MIN_GAP_S - 120))) <= 2  # from tick to tick (#2341)


def test_the_min_gap_is_overridable_by_flag_and_by_env(tmp_path, *, scratch_plane_env):
    before_env = time.time()
    rc, _out, err = _run(
        tmp_path,
        bots=[{"dir": "lead", "fleet": "f"}],
        env_extra={"CHECKIN_MIN_GAP_S": "60"},
    scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    since_env = _since_epoch(_plane_argv(tmp_path))
    assert abs(since_env - (before_env - 60)) <= 2

    before_flag = time.time()
    rc, _out, err = _run(
        tmp_path,
        bots=[{"dir": "lead", "fleet": "f"}],
        extra_args=["--min-gap-s", "60"],
        env_extra={"CHECKIN_MIN_GAP_S": "9999"},
    scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    since_flag = _since_epoch(_plane_argv(tmp_path))
    assert abs(since_flag - (before_flag - 60)) <= 2


def test_a_min_gap_that_is_not_a_number_is_a_usage_refusal_at_rc_2(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[], extra_args=["--min-gap-s", "later"], scratch_plane_env=scratch_plane_env)
    assert rc == 2, err
    assert _dispatched(tmp_path) == ""


@pytest.mark.parametrize("value,fires", [("0120", False), ("090", True)])
def test_a_leading_zero_in_the_min_gap_is_read_in_base_10(tmp_path, value, fires, *, scratch_plane_env):
    """A last beat 100 s old is inside a 120 s gap and past a 90 s one."""
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}], extra_args=["--min-gap-s", value],
                         env_extra={"STUB_PLANE_LAST_BEAT_AGO_S": "100"}, scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ("mgr\t/checkin" if fires else "")
    if fires:  # the recorded gap is a JSON number, so it carries no leading zero either
        assert [e["data"]["min_gap_s"] for e in _events(tmp_path)] == [90]


def test_an_unreachable_plane_does_not_fire(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(
        tmp_path,
        bots=[{"dir": "mgr", "fleet": "f"}],
        env_extra={"STUB_PLANE_RC": "3"},
    scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == []
    assert "unreachable" in _log(tmp_path)


def _pending_trigger(tmp_path: Path, queue: str, name: str, subject: str) -> None:
    """A checkin_triggered batch a daemon outage left durable but unrecorded,
    in the shape emit_fleet_event stages it."""
    d = tmp_path / "state" / "plane" / queue
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(json.dumps({"events": [{
        "event_type": "system", "emitter": "manager-checkin", "fleet": "f",
        "payload": {"event": "checkin_triggered", "subject_kind": "actor",
                    "subject": subject, "data": {}}}]}))


def test_a_staged_trigger_during_an_outage_does_not_refire(tmp_path, *, scratch_plane_env):
    # S2-02: the committed read is empty while the last trigger sits staged;
    # pending is not recorded, but it is not absent either -- no second /checkin.
    _pending_trigger(tmp_path, "staged", "a.batch", "bot:f/mgr")
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == []
    assert "pending Plane ingest" in _log(tmp_path)


def test_ingest_between_the_two_reads_cannot_let_the_trigger_refire(tmp_path, *, scratch_plane_env):
    # Integration review: ingest commits a queued trigger, then deletes it. Had
    # the committed read run first (empty) and the queue scan second (entry
    # gone), both would miss it. The queue scan runs first, so the trigger is
    # seen while still queued and the committed read is never consulted.
    _pending_trigger(tmp_path, "staged", "a.batch", "bot:f/mgr")
    entry = tmp_path / "state" / "plane" / "staged" / "a.batch"
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         env_extra={"STUB_PLANE_INGEST_AFTER_READ": str(entry)},
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == []
    assert _plane_argv(tmp_path) == []      # skipped before the committed read
    assert entry.exists()
    assert "pending Plane ingest" in _log(tmp_path)


def test_a_spooled_trigger_for_another_manager_does_not_block_this_one(tmp_path, *, scratch_plane_env):
    _pending_trigger(tmp_path, "spool", "b.json", "bot:f/someone-else")
    _pending_trigger(tmp_path, "spool", "c.json", "bot:g/mgr")
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == "mgr\t/checkin"
    assert [e["type"] for e in _events(tmp_path)] == ["checkin_triggered"]


def _other_work(tmp_path: Path, count: int) -> None:
    """COUNT staged batches of a worker's tool calls, under the name and in the
    shape the socket client stages them while a socket miss has armed its
    cooldown: #2430's deep queue (fields as captured live, values fake). None
    holds a check-in trigger."""
    d = tmp_path / "state" / "plane" / "staged"
    d.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        event_id = f"ev_{i:032x}"
        (d / f"{1792621600000000000 + i}-{event_id}.batch").write_text(json.dumps({"events": [{
            "event_type": "system", "emitter": "vitals",
            "source_ref": f"fleet-events:sha:{i:064x}", "fleet": "f",
            "occurred_at": "2026-10-21T19:06:41Z",
            "payload": {"event": "tool_call", "subject_kind": "actor", "subject": "bot:f/worker",
                        "data": {"source": "vitals", "legacy_ts": "2026-10-21T15:06:41-04:00",
                                 "data": {"event": "pre", "session": "s1", "tool": "Bash"}}},
            "event_id": event_id}]}))


def _held(tmp_path: Path) -> list[tuple[str, str | None, str]]:
    return [(e["type"], e["data"].get("reason"), e["bot_id"]) for e in _events(tmp_path)]


def test_a_queue_too_deep_to_read_holds_the_beat_and_records_why(tmp_path, *, scratch_plane_env):
    # #2445: past the 256 entries the scan reads, a trigger in the rest cannot
    # be ruled out, so the beat is held (pending never licenses a second paid
    # /checkin), and the hold is a row a manager can read, not silence.
    _other_work(tmp_path, 257)
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _plane_argv(tmp_path) == []      # held before the committed read
    assert _held(tmp_path) == [("checkin_skipped", "queue_deep", "mgr")]
    assert "more than 256" in _log(tmp_path)


def test_the_same_work_within_the_bound_is_read_in_full_and_the_beat_fires(tmp_path, *, scratch_plane_env):
    # The control for the test above: one entry fewer is read in full, holds
    # no trigger, and the beat fires.
    _other_work(tmp_path, 256)
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == "mgr\t/checkin"
    assert [e["type"] for e in _events(tmp_path)] == ["checkin_triggered"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists a mode-000 directory")
def test_a_queue_that_cannot_be_listed_holds_the_beat_and_records_why(tmp_path, *, scratch_plane_env):
    _other_work(tmp_path, 1)
    staged = tmp_path / "state" / "plane" / "staged"
    staged.chmod(0)
    try:
        rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                             scratch_plane_env=scratch_plane_env)
    finally:
        staged.chmod(0o700)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _plane_argv(tmp_path) == []
    assert _held(tmp_path) == [("checkin_skipped", "queue_unreadable", "mgr")]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_an_entry_that_cannot_be_read_holds_the_beat_and_records_why(tmp_path, *, scratch_plane_env):
    _other_work(tmp_path, 1)
    entry = next((tmp_path / "state" / "plane" / "staged").iterdir())
    entry.chmod(0)
    try:
        rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                             scratch_plane_env=scratch_plane_env)
    finally:
        entry.chmod(0o600)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _plane_argv(tmp_path) == []
    assert _held(tmp_path) == [("checkin_skipped", "queue_unreadable", "mgr")]


def _stage_name(writer: int) -> str:
    """A stage's name before the rename that makes it a `.batch`, as the socket
    client writes it: `.<time_ns>-<lead event><tag>.batch.<pid>.tmp`."""
    return f".1792621600000000000-ev_{'b' * 32}.np.batch.{writer}.tmp"


def test_a_trigger_in_a_stage_the_client_did_not_finish_holds_the_beat(tmp_path, *, scratch_plane_env):
    # #2448: a stager reaped in its fsync leaves its batch under the temp's dot
    # name, which bash's * passes over, until the daemon replays it at an hour
    # old; a trigger in it is pending, not absent. The name is a running
    # process's, as a reused pid leaves an orphan: nothing tells it from a stage
    # still being written, so the scan never asks.
    _pending_trigger(tmp_path, "staged", _stage_name(os.getpid()), "bot:f/mgr")
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == []
    assert _plane_argv(tmp_path) == []      # held before the committed read
    assert "pending Plane ingest" in _log(tmp_path)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_a_stage_the_client_did_not_finish_that_cannot_be_read_holds_the_beat(tmp_path, *, scratch_plane_env):
    name = _stage_name(os.getpid())
    _pending_trigger(tmp_path, "staged", name, "bot:f/someone-else")
    entry = tmp_path / "state" / "plane" / "staged" / name
    entry.chmod(0)
    try:
        rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                             scratch_plane_env=scratch_plane_env)
    finally:
        entry.chmod(0o600)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _plane_argv(tmp_path) == []
    assert _held(tmp_path) == [("checkin_skipped", "queue_unreadable", "mgr")]


def test_a_stage_still_being_written_does_not_hold_the_beat(tmp_path, *, scratch_plane_env):
    # The control for the two above: a stage its writer has created and not yet
    # written is not held for being in flight (under load nearly every emit
    # stages), and it names no trigger, so the beat fires.
    d = tmp_path / "state" / "plane" / "staged"
    d.mkdir(parents=True, exist_ok=True)
    (d / _stage_name(os.getpid())).write_text("")
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == "mgr\t/checkin"
    assert [e["type"] for e in _events(tmp_path)] == ["checkin_triggered"]


def test_a_trigger_in_a_stage_named_with_two_leading_dots_holds_the_beat(tmp_path, *, scratch_plane_env):
    # The daemon replays any dot-named temp as an orphan, not only the
    # client's, and `.[!.]*` alone passes over a second leading dot.
    _pending_trigger(tmp_path, "staged", "..1792621600000000000-a.batch.1.tmp", "bot:f/mgr")
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == []
    assert _plane_argv(tmp_path) == []      # held before the committed read
    assert "pending Plane ingest" in _log(tmp_path)


def test_a_trigger_left_in_a_spool_temp_does_not_hold_the_beat(tmp_path, *, scratch_plane_env):
    # The spool's dot names are its writer's files before the rename that makes
    # them entries. Nothing replays or removes one, so a trigger in one is not
    # pending: read, it would hold this manager's beat for good, with no row.
    _pending_trigger(tmp_path, "spool", f".ev_{'b' * 32}.np.json.4242.0123456789ab.tmp", "bot:f/mgr")
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == "mgr\t/checkin"
    assert [e["type"] for e in _events(tmp_path)] == ["checkin_triggered"]


def test_a_disabled_plane_emit_warns_the_trigger_was_not_recorded(tmp_path, *, scratch_plane_env):
    # A2: PLANE_EMIT_DISABLED=1 is the one signal a real emit_fleet_event call
    # returns 0 without ever recording anything (plane_armed's early return) --
    # the only failure this door can actually see from outside emit_fleet_event,
    # since its own PLANE_EMIT_LAST_RC is restored to its pre-call value on
    # return and so never reflects this call's own outcome.
    rc, _out, err = _run(
        tmp_path,
        bots=[{"dir": "mgr", "fleet": "f"}],
        env_extra={"PLANE_EMIT_DISABLED": "1"},
    scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    log = _log(tmp_path)
    assert "WARN" in log
    assert "not recorded" in log


def test_a_clean_emit_writes_no_warn(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}], scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert "WARN" not in _log(tmp_path)


def test_a_failed_send_records_no_trigger_so_the_next_beat_retries(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(
        tmp_path,
        bots=[{"dir": "mgr", "fleet": "f"}],
        env_extra={"STUB_DISPATCH_RC": "1"},
    scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    events = _events(tmp_path)
    assert [e["type"] for e in events] == ["checkin_skipped"]
    assert events[0]["data"]["reason"] == "send_failed"


def test_a_bot_of_another_fleet_is_not_touched(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(
        tmp_path,
        bots=[
            {"dir": "w1", "fleet": "g"},
            {"dir": "lead", "fleet": "f"},
        ],
    scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == "lead\t/checkin"
    events = _events(tmp_path)
    assert len(events) == 1
    assert events[0]["type"] == "checkin_triggered"
    assert events[0]["bot_id"] == "lead"


def test_an_empty_roster_injects_nothing(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[], scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == []


def test_a_bad_sibling_manifest_is_disclosed_and_the_good_fleet_still_fires(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(
        tmp_path,
        bots=[{"dir": "mgr", "fleet": "f"}],
        roster_bad=["/nonexistent/other-fleet/fleet.yaml\tunreadable"],
    scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert "manager-checkin: roster:" in err
    assert "unreadable" in err
    assert _dispatched(tmp_path) == "mgr\t/checkin"


def test_no_fleet_named_is_a_usage_refusal_at_rc_2(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[], fleet=None, scratch_plane_env=scratch_plane_env)
    assert rc == 2, err
    assert _dispatched(tmp_path) == ""


def test_the_trigger_reads_the_plane_through_the_shipped_door_not_sqlite():
    text = TRIGGER.read_text()
    assert "plane-lookup.py" in text
    assert "sqlite3" not in text


def test_neither_nonzero_expecting_call_runs_in_a_command_substitution():
    text = TRIGGER.read_text()
    assert "$(declared_bots_strict" not in text
    assert "$(python3" not in text
    assert re.search(r"(?m)^\s*if declared_bots_strict\b", text)
    assert re.search(r"(?m)^\s*if python3 .*plane-lookup\.py", text)


# ---------------------------------------------------------------------------
# #2842: inside the minimum gap the beat comes early, once, for a report its
# manager has not acknowledged whose one notice found no receipt. HIT is a
# trigger inside the gap (the rate-limit read's stub answer); the early read
# (`--checkin-early`) is steered apart by STUB_PLANE_EARLY. The end-to-end
# tests run the shipped reader over a real Plane.
# ---------------------------------------------------------------------------

HIT = '{"ts":"2026-09-18T00:00:00Z"}\n'
LOST = "msg_" + "a" * 32


def _early_argv(tmp_path: Path) -> list[str]:
    f = tmp_path / "plane_early_argv_capture"
    return f.read_text().split("\t") if f.exists() else []


def _beat_log_tail(tmp_path: Path) -> str:
    lines = _log(tmp_path).rstrip("\n").splitlines()
    return lines[-1] if lines else ""


def test_an_unreceipted_report_brings_the_beat_early_with_the_same_keys(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgrdir", "fleet": "f", "bot_id": "lead"}],
                         env_extra={"STUB_PLANE_HITS": HIT, "STUB_PLANE_EARLY": LOST + "\n"},
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == "mgrdir\t/checkin"
    events = _events(tmp_path)
    assert [e["type"] for e in events] == ["checkin_triggered"]
    assert events[0]["data"] == {"bot": "lead", "min_gap_s": DEFAULT_MIN_GAP_S}
    argv = _early_argv(tmp_path)
    assert "--checkin-early" in argv
    assert (_flag(argv, "--fleet"), _flag(argv, "--bot")) == ("f", "lead")
    assert _beat_log_tail(tmp_path).endswith(
        f"DISPATCH f/lead -- /checkin sent early, inside the {DEFAULT_MIN_GAP_S}s gap: the notice"
        f" of report {LOST} has no receipt (1 unacknowledged report(s) since the last check-in)")


def test_with_every_notice_received_the_gap_holds(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         env_extra={"STUB_PLANE_HITS": HIT, "STUB_PLANE_EARLY": ""},
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == []
    assert "--checkin-early" in _early_argv(tmp_path)
    assert _beat_log_tail(tmp_path).endswith(f"SKIP f/mgr -- checked in within {DEFAULT_MIN_GAP_S}s")


def test_outside_the_gap_the_beat_fires_as_before_and_never_asks(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         env_extra={"STUB_PLANE_EARLY": LOST + "\n"},
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == "mgr\t/checkin"
    assert _early_argv(tmp_path) == []
    assert _beat_log_tail(tmp_path).endswith("DISPATCH f/mgr -- /checkin sent")


@pytest.mark.parametrize("busy", [{"STUB_BUSY_RC": "0"}, {"STUB_BUSY_RC": "1", "STUB_BUSY_RC_2": "0"}],
                         ids=["at-the-gate", "at-the-send"])
def test_a_busy_manager_still_refuses_the_early_beat(tmp_path, busy, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         env_extra={"STUB_PLANE_HITS": HIT, "STUB_PLANE_EARLY": LOST + "\n", **busy},
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert [(e["type"], e["data"]["reason"]) for e in _events(tmp_path)] == [("checkin_skipped", "busy")]


def test_a_held_box_or_an_open_menu_still_refuses_the_early_beat(tmp_path, *, scratch_plane_env):
    # dispatch.sh exits 1 when its send does not submit: the pane guard refuses
    # a box that holds text, or an open menu, before it types anything
    # (tests/test_pane_send_verified.sh). The early beat sends through that
    # same door, so the refusal records the miss and no trigger.
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         env_extra={"STUB_PLANE_HITS": HIT, "STUB_PLANE_EARLY": LOST + "\n",
                                    "STUB_DISPATCH_RC": "1"},
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == "mgr\t/checkin"
    assert [(e["type"], e["data"]["reason"]) for e in _events(tmp_path)] == [
        ("checkin_skipped", "send_failed")]


def _pending_receipt(tmp_path: Path, queue: str, name: str, dest: str) -> None:
    """A `received` batch for *dest* that the receipt hook left queued while
    the daemon could not take it, in the shape plane-dispatch-in.sh builds."""
    d = tmp_path / "state" / "plane" / queue
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(json.dumps({"events": [{
        "event_type": "transmission", "emitter": "dispatch-in-hook", "fleet": "f",
        "payload": {"msg_id": LOST, "attempt_no": 1, "carrier": "tmux", "destination": dest,
                    "state": "received", "received_bytes": 1,
                    "received_sha256": "sha256:" + "0" * 64}}]}))


def test_a_receipt_still_queued_for_ingest_is_pending_so_the_gap_holds(tmp_path, *, scratch_plane_env):
    _pending_receipt(tmp_path, "staged", f"1792621600000000000-ev_{'1' * 32}.m{'a' * 32}.batch", "mgr")
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         env_extra={"STUB_PLANE_HITS": HIT, "STUB_PLANE_EARLY": LOST + "\n"},
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == []
    assert _early_argv(tmp_path) == []
    assert _beat_log_tail(tmp_path).endswith(
        f"checked in within {DEFAULT_MIN_GAP_S}s; a receipt for this manager may be pending"
        " Plane ingest, so the gap holds")


def test_a_receipt_queued_for_another_bot_does_not_hold_the_early_beat(tmp_path, *, scratch_plane_env):
    _pending_receipt(tmp_path, "spool", f"ev_{'2' * 32}.m{'a' * 32}.json", "someone-else")
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         env_extra={"STUB_PLANE_HITS": HIT, "STUB_PLANE_EARLY": LOST + "\n"},
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == "mgr\t/checkin"
    assert "sent early" in _beat_log_tail(tmp_path)


def test_an_early_read_that_cannot_answer_holds_the_gap(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         env_extra={"STUB_PLANE_HITS": HIT, "STUB_PLANE_EARLY": LOST + "\n",
                                    "STUB_PLANE_EARLY_RC": "3"},
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == []
    assert _beat_log_tail(tmp_path).endswith(
        f"checked in within {DEFAULT_MIN_GAP_S}s; the read for unseen reports could not answer"
        " (rc 3), so the gap holds")


def _real_plane(tmp_path: Path) -> None:
    """A real Plane under the beat's root, written through the shipped emit door."""
    from tests.plane_setup import initialize_plane
    d = tmp_path / "state" / "plane"
    d.mkdir(parents=True, exist_ok=True)
    (d / "capture.json").write_text('{"*": "full"}')
    initialize_plane(tmp_path)


def _stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")      # emit_fleet_event's own form


def _lost_notice_scene(tmp_path: Path) -> str:
    """The manager received a message once, checked in ten minutes ago, and a
    report reached the Plane five minutes ago with no receipt for its notice."""
    from tests.plane_fixtures import _checkin_triggered, _receipt_history, _report_to
    _real_plane(tmp_path)
    now = datetime.now(timezone.utc)
    _receipt_history(tmp_path)
    _checkin_triggered(tmp_path, _stamp(now - timedelta(minutes=10)))
    return _report_to(tmp_path, 1, (now - timedelta(minutes=5)).isoformat())


def _tick(tmp_path: Path, scratch_plane_env, **env) -> tuple[str, list[str], str]:
    """One beat with the shipped reader: what it sent, the rows it recorded, its last log line."""
    for name in ("dispatch_capture", "events_capture"):
        (tmp_path / name).unlink(missing_ok=True)
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}], real_lookup=True,
                         env_extra=env or None, scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    return _dispatched(tmp_path), [e["type"] for e in _events(tmp_path)], _beat_log_tail(tmp_path)


def test_end_to_end_a_lost_notice_brings_one_early_beat_and_the_next_tick_waits(tmp_path, *, scratch_plane_env):
    from tests.plane_fixtures import _checkin_triggered
    lost = _lost_notice_scene(tmp_path)
    sent, rows, last = _tick(tmp_path, scratch_plane_env)
    assert (sent, rows) == ("mgr\t/checkin", ["checkin_triggered"])
    assert f"sent early, inside the {DEFAULT_MIN_GAP_S}s gap: the notice of report {lost} has no receipt" in last
    _checkin_triggered(tmp_path, _stamp(datetime.now(timezone.utc)))     # what that beat records
    sent, rows, last = _tick(tmp_path, scratch_plane_env)
    assert (sent, rows) == ("", [])
    assert last.endswith(f"SKIP f/mgr -- checked in within {DEFAULT_MIN_GAP_S}s")


@pytest.mark.parametrize("ticks, sent", [(3, "mgr\t/checkin"), (2, "")], ids=["fires", "waits"])
def test_end_to_end_the_third_tick_after_a_beat_ends_its_gap(tmp_path, ticks, sent, *, scratch_plane_env):
    """#2341. The timer ticks every 900 s, and a beat's row is written after its send, here 20 s
    after its tick. So the tick 45 minutes on finds a row 44 min 40 s old, and it fires; the one
    before it finds a row 29 min 40 s old, and it waits."""
    from tests.plane_fixtures import _checkin_triggered
    _real_plane(tmp_path)
    _checkin_triggered(tmp_path, _stamp(datetime.now(timezone.utc) - timedelta(seconds=ticks * 900 - 20)))
    assert _tick(tmp_path, scratch_plane_env)[0] == sent


def test_end_to_end_a_received_notice_leaves_the_gap_in_force(tmp_path, *, scratch_plane_env):
    from tests.plane_fixtures import _receipt
    _receipt(tmp_path, _lost_notice_scene(tmp_path))
    sent, rows, last = _tick(tmp_path, scratch_plane_env)
    assert (sent, rows) == ("", [])
    assert last.endswith(f"SKIP f/mgr -- checked in within {DEFAULT_MIN_GAP_S}s")


def test_end_to_end_a_refused_early_send_records_nothing_so_the_next_tick_tries_again(
        tmp_path, *, scratch_plane_env):
    _lost_notice_scene(tmp_path)
    sent, rows, _last = _tick(tmp_path, scratch_plane_env, STUB_DISPATCH_RC="1")
    assert (sent, rows) == ("mgr\t/checkin", ["checkin_skipped"])
    sent, rows, last = _tick(tmp_path, scratch_plane_env)
    assert (sent, rows) == ("mgr\t/checkin", ["checkin_triggered"])
    assert "sent early" in last


# ---------------------------------------------------------------------------
# PR 2 chunk 2 — the composed fleet job (system.yaml defaults.jobs) and its
# switch row (switches.py). These exercise the PYTHON composer, not the bash
# trigger above: real load_fleet + compose_fleet_timers against a throwaway
# fleet.yaml with the real claudlobby/_runtime_scripts/ symlinked in — never a hand-built FleetConfig
# or a stubbed env_tiers resolver — the test_switches.py `_root` shape, so
# what these prove is the shipped composer against the shipped system.yaml,
# not a copy of either.
# ---------------------------------------------------------------------------

#: `lead` manages `worker`, so `lead` is a leaf manager
#: (FleetConfig.leaf_manager_bots()) — PR4 task 3, #1569 gates
#: `manager-checkin`'s own composition on a fleet having at least one, so a
#: single-bot fleet (this file's PR2 shape) would compose no unit for these
#: tests to inspect at all. worker's `expertise:` names no real library file
#: on purpose — compose_fleet_timers never resolves it.
_CHECKIN_FLEET = """\
fleet:
  manager: lead
  name: checkin-fleet
  service_prefix: com.checkin
  teams:
    eng:
      manager: lead
      workers: [worker]
  bots:
    lead:
      expertise: [orchestration]
    worker:
      expertise: [software-engineering]
"""


def _checkin_timers(tmp_path: Path, extra: str = "") -> Path:
    """Compose a throwaway fleet's timers: real claudlobby/_runtime_scripts/, real load_fleet, real
    compose_fleet_timers. `extra` is raw YAML appended under `fleet:` at its
    own 2-space indent, for a `defaults.jobs.manager-checkin.enroll`
    override (the TestTaskRecheckTimer shape in tests/test_composer.py)."""
    from claudlobby.composer import compose_fleet_timers
    from claudlobby.config import load_fleet
    from tests.package_fixtures import git_package
    from claudlobby.paths import Paths

    root = tmp_path / "r"
    root.mkdir(parents=True, exist_ok=True)
    if not (root / "lib").exists():
        (root / "lib").symlink_to(REPO / "claudlobby/_runtime_scripts")
    (root / "fleet.yaml").write_text(_CHECKIN_FLEET + extra)
    fleet, merged = load_fleet(root / "fleet.yaml")
    paths = Paths(root=root, fleet_dir=root, package=git_package(root))
    return compose_fleet_timers(fleet, paths, merged)


def _checkin_command(service: str) -> tuple[str, ...]:
    from claudlobby.installation import parse_git_unit_argv

    command, = [line.removeprefix("ExecStart=") for line in service.splitlines()
                if line.startswith("ExecStart=")]
    return parse_git_unit_argv(shlex.split(command)).command


def _dormant_entries(timers_dir: Path) -> list[str]:
    manifest = timers_dir / "DORMANT"
    if not manifest.exists():
        return []
    return [
        ln for ln in manifest.read_text().splitlines()
        if ln and not ln.startswith("#")
    ]


def test_the_job_is_composed_but_dormant_on_a_fleet_that_did_not_ask(tmp_path):
    timers = _checkin_timers(tmp_path)
    assert (timers / "com.checkin.manager-checkin.service").is_file()
    assert (timers / "com.checkin.manager-checkin.timer").is_file()
    assert "com.checkin.manager-checkin" in _dormant_entries(timers)


def test_arming_the_job_takes_it_out_of_the_dormant_manifest(tmp_path):
    extra = (
        "  defaults:\n"
        "    jobs:\n"
        "      manager-checkin:\n"
        "        enroll: true\n"
    )
    timers = _checkin_timers(tmp_path, extra)
    service = timers / "com.checkin.manager-checkin.service"
    assert service.is_file()
    # Not just present: composed from the REAL system.yaml job (script +
    # fleet argument), not a fleet-only stub the override happened to create
    # with no script of its own.
    command = _checkin_command(service.read_text())
    assert len(command) == 2 and command[1] == "checkin-fleet"
    assert command[0].endswith("/claudlobby/_runtime_scripts/manager-checkin.sh")
    assert "com.checkin.manager-checkin" not in _dormant_entries(timers)


def test_the_unit_execs_the_trigger_with_the_fleet_as_its_argument(tmp_path):
    timers = _checkin_timers(tmp_path)
    service = (timers / "com.checkin.manager-checkin.service").read_text()
    command = _checkin_command(service)
    assert len(command) == 2 and command[1] == "checkin-fleet"
    assert command[0].endswith("/claudlobby/_runtime_scripts/manager-checkin.sh")


def test_the_beat_is_fifteen_minutes(tmp_path):
    timers = _checkin_timers(tmp_path)
    timer = (timers / "com.checkin.manager-checkin.timer").read_text()
    # Every quarter hour, anchored at minute 10, 615 s into each (#1654).
    assert "OnCalendar=*-*-* *:10/15:" in timer and "-- tick every 900s" in timer
    assert "OnUnitActiveSec" not in timer


def test_the_switch_row_is_opt_in_and_states_why():
    from claudlobby import switches as sw

    s = sw.by_key("manager-checkin")
    assert s.polarity == sw.OPT_IN
    assert s.why_opt_in
    assert "model spend" in s.why_opt_in


def test_the_arm_line_is_the_enroll_carrier():
    from claudlobby import switches as sw

    s = sw.by_key("manager-checkin")
    assert "defaults.jobs.manager-checkin.enroll: true" in s.arm
    assert "host update apply FULL_COMMIT_SHA" in s.arm


# ---------------------------------------------------------------------------
# The quiet gate: outside the gap, a beat skips the model call when nothing the
# check-in reads changed since the last beat (`--checkin-quiet`), still fires
# once the last beat is --max-quiet-s old, and fires whenever the read cannot
# answer. An early beat never asks. The stub steers the read apart
# (STUB_PLANE_QUIET); the end-to-end tests run the shipped reader over a real
# Plane.
# ---------------------------------------------------------------------------

QUIET = "unchanged\t2026-12-11T09:00:00+00:00\tck_" + "b" * 32 + "\n"


def _quiet_argv(tmp_path: Path) -> list[str]:
    f = tmp_path / "plane_quiet_argv_capture"
    return f.read_text().split("\t") if f.exists() else []


def test_an_unchanged_fleet_skips_the_model_call_and_records_why(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgrdir", "fleet": "f", "bot_id": "lead"}],
                         env_extra={"STUB_PLANE_QUIET": QUIET}, scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    events = _events(tmp_path)
    assert [(e["type"], e["bot_id"]) for e in events] == [("checkin_skipped", "lead")]
    assert events[0]["data"] == {"bot": "lead", "reason": "unchanged",
                                 "since": "2026-12-11T09:00:00+00:00",
                                 "checkin_id": "ck_" + "b" * 32, "max_quiet_s": 21600}
    argv = _quiet_argv(tmp_path)
    assert (_flag(argv, "--fleet"), _flag(argv, "--bot"), _flag(argv, "--max-quiet-s")) == (
        "f", "lead", "21600")
    assert _beat_log_tail(tmp_path).endswith(
        "SKIP f/lead -- unchanged since the beat at 2026-12-11T09:00:00+00:00 (check-in ck_"
        + "b" * 32 + "): no new or changed tasks, assignments, reports, requests or messages;"
        " a full check-in still runs once that beat is 21600s old")


def test_a_second_quiet_beat_in_the_same_window_logs_but_adds_no_row(tmp_path, *, scratch_plane_env):
    row = '{"bot":"mgr","type":"checkin_skipped","data":{"bot":"mgr","reason":"unchanged"}}\n'
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         env_extra={"STUB_PLANE_QUIET": QUIET, "STUB_PLANE_SKIPPED": row},
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == []
    assert "SKIP f/mgr -- unchanged since the beat at" in _beat_log_tail(tmp_path)


def test_another_skip_in_the_window_does_not_stand_for_an_unchanged_one(tmp_path, *, scratch_plane_env):
    row = '{"bot":"mgr","type":"checkin_skipped","data":{"bot":"mgr","reason":"busy"}}\n'
    for extra in ({"STUB_PLANE_SKIPPED": row}, {"STUB_PLANE_SKIPPED_RC": "3"}):
        (tmp_path / "events_capture").unlink(missing_ok=True)
        rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                             env_extra={"STUB_PLANE_QUIET": QUIET, **extra},
                             scratch_plane_env=scratch_plane_env)
        assert rc == 0, err
        assert [(e["type"], e["data"]["reason"]) for e in _events(tmp_path)] == [
            ("checkin_skipped", "unchanged")], extra


@pytest.mark.parametrize("answer,note", [
    ("changed\tmessages\t2\n", "changed since the last beat: messages (2)"),
    ("changed\ttasks\t1\n", "changed since the last beat: tasks (1)"),
    ("changed\tceiling\t21700s\n", "the last beat is 21700s old, at or past the 21600s ceiling"),
    ("changed\tunrecorded\t-\n", "the last beat has no check-in decision recorded after it"),
    ("changed\tno_trigger\t-\n", "no earlier beat is recorded"),
], ids=["messages", "tasks", "ceiling", "unrecorded", "first-beat"])
def test_a_changed_fleet_or_an_old_beat_fires_and_says_why(tmp_path, answer, note, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         env_extra={"STUB_PLANE_QUIET": answer}, scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == "mgr\t/checkin"
    assert [e["type"] for e in _events(tmp_path)] == ["checkin_triggered"]
    lines = _log(tmp_path).rstrip("\n").splitlines()
    assert lines[-2].endswith(f"FIRE f/mgr -- {note}")
    assert lines[-1].endswith("DISPATCH f/mgr -- /checkin sent")


@pytest.mark.parametrize("extra,note", [
    ({"STUB_PLANE_QUIET_RC": "3", "STUB_PLANE_QUIET": ""},
     "the read for changes could not answer (rc 3), so the beat fires"),
    ({"STUB_PLANE_QUIET_RC": "2", "STUB_PLANE_QUIET": QUIET},
     "the read for changes could not answer (rc 2), so the beat fires"),
    ({"STUB_PLANE_QUIET": ""}, "the read for changes gave no verdict, so the beat fires"),
    ({"STUB_PLANE_QUIET": "garbage\n"}, "the read for changes gave no verdict, so the beat fires"),
    ({"STUB_PLANE_QUIET": "unchanged\n"}, "the read for changes named no beat to rest on, so the beat fires"),
], ids=["unreachable", "usage", "empty", "garbage", "no-anchor"])
def test_a_quiet_read_that_cannot_answer_fires_never_skips(tmp_path, extra, note, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}], env_extra=extra,
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == "mgr\t/checkin"
    assert [e["type"] for e in _events(tmp_path)] == ["checkin_triggered"]
    assert _log(tmp_path).rstrip("\n").splitlines()[-2].endswith(f"FIRE f/mgr -- {note}")


def test_an_unseen_report_brings_the_beat_early_without_asking_the_quiet_gate(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         env_extra={"STUB_PLANE_HITS": HIT, "STUB_PLANE_EARLY": LOST + "\n",
                                    "STUB_PLANE_QUIET": QUIET},
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == "mgr\t/checkin"
    assert _quiet_argv(tmp_path) == []
    assert "sent early" in _beat_log_tail(tmp_path)


def test_a_max_quiet_of_zero_turns_the_gate_off(tmp_path, *, scratch_plane_env):
    for how in ({"extra_args": ["--max-quiet-s", "0"]},
                {"env_extra": {"CHECKIN_MAX_QUIET_S": "0", "STUB_PLANE_QUIET": QUIET}}):
        for name in ("dispatch_capture", "plane_quiet_argv_capture"):
            (tmp_path / name).unlink(missing_ok=True)
        env = {"STUB_PLANE_QUIET": QUIET, **how.get("env_extra", {})}
        rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                             extra_args=how.get("extra_args"), env_extra=env,
                             scratch_plane_env=scratch_plane_env)
        assert rc == 0, err
        assert _dispatched(tmp_path) == "mgr\t/checkin", how
        assert _quiet_argv(tmp_path) == [], how


def test_the_max_quiet_is_overridable_by_flag_and_by_env_and_refuses_a_non_number(
        tmp_path, *, scratch_plane_env):
    _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}], env_extra={"CHECKIN_MAX_QUIET_S": "3600"},
         scratch_plane_env=scratch_plane_env)
    assert _flag(_quiet_argv(tmp_path), "--max-quiet-s") == "3600"
    _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}], extra_args=["--max-quiet-s", "7200"],
         env_extra={"CHECKIN_MAX_QUIET_S": "3600"}, scratch_plane_env=scratch_plane_env)
    assert _flag(_quiet_argv(tmp_path), "--max-quiet-s") == "7200"
    for bad in (["--max-quiet-s", "6h"], ["--max-quiet-s"]):
        rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}], extra_args=bad,
                             scratch_plane_env=scratch_plane_env)
        assert rc == 2 and "--max-quiet-s" in err, (bad, err)


def test_a_busy_manager_is_still_refused_after_a_changed_verdict(tmp_path, *, scratch_plane_env):
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         env_extra={"STUB_PLANE_QUIET": "changed\tmessages\t1\n",
                                    "STUB_BUSY_RC": "1", "STUB_BUSY_RC_2": "0"},
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    assert [(e["type"], e["data"]["reason"]) for e in _events(tmp_path)] == [("checkin_skipped", "busy")]


# --- the quiet gate end to end: the shipped reader over a real Plane ---------

def _quiet_tick(tmp_path: Path, scratch_plane_env, *args) -> tuple[str, list[str], list[str]]:
    for name in ("dispatch_capture", "events_capture"):
        (tmp_path / name).unlink(missing_ok=True)
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}], real_lookup=True,
                         extra_args=["--min-gap-s", "0", *args], scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    events = _events(tmp_path)
    return (_dispatched(tmp_path), [f'{e["type"]}:{e["data"].get("reason", "")}' for e in events],
            _log(tmp_path).rstrip("\n").splitlines())


@pytest.mark.harness
def test_end_to_end_a_quiet_fleet_skips_and_a_new_report_fires(tmp_path, *, scratch_plane_env):
    """#3070. Observe actual Enter submissions and committed rows across six ticks."""
    from tests.conftest import constructed_env, read_fleet_events
    from tests.plane_fixtures import _checkin_decision, _receipt_history, _report_to
    from tests.test_plane_events_door import _serving
    from tests.test_vault_sync import _manager_box

    _real_plane(tmp_path)
    _receipt_history(tmp_path)
    sockets = scratch_plane_env.socket_dir()
    with (_manager_box(tmp_path, sockets, "f", "mgr", tmp_path / "vault") as submitted,
          _serving(tmp_path, scratch_plane_env) as socket):
        fleet = tmp_path / "local/f"
        (fleet / "fleet.yaml").write_text(
            "fleet:\n  name: f\n  manager: mgr\n  bots:\n    mgr:\n      expertise: [orchestration]\n")
        bot = fleet / "runtime/bots/mgr"
        with (bot / "bot.conf").open("a") as conf:
            conf.write("BOT_ID=mgr\nFLEET_NAME=f\nBOT_SERVICE=mgr\n")
        shutil.copytree(REPO / "library/skills/checkin", bot / ".claude/skills/checkin")
        (bot / "data").mkdir()
        offline = tmp_path / "offline"
        shutil.copytree(tmp_path / "local", offline / "local")  # same pane, no Plane

        def tick(count, *args, root=tmp_path):
            env = constructed_env(TMUX_TMPDIR=sockets, **scratch_plane_env(
                root, socket=socket if root == tmp_path else None))
            log = root / "logs/manager-checkin.log"
            before = log.read_text() if log.exists() else ""
            result = subprocess.run(["bash", TRIGGER, "f", *args], env=env, capture_output=True,
                                    text=True, timeout=60)
            assert result.returncode == 0, result.stderr
            pane = subprocess.check_output(["tmux", "-L", "mgr", "capture-pane", "-p", "-t", "mgr"],
                                           env=env, text=True, timeout=10)
            assert pane.count("/checkin") == count, pane  # catch text left unsubmitted too
            assert submitted.read_text().splitlines() == ["/checkin"] * count, result.stderr
            return log.read_text()[len(before):].splitlines()

        def events():
            rows = map(json.loads, read_fleet_events(tmp_path).splitlines())
            return [(e["bot"], e["type"], e["data"].get("reason"))
                    for e in rows if e["type"].startswith("checkin_")]

        # The timer stamps whole seconds. Keep the seed message before its watermark.
        time.sleep(1)
        fired = ("mgr", "checkin_triggered", None)
        busy = ("mgr", "checkin_skipped", "busy")
        quiet = ("mgr", "checkin_skipped", "unchanged")
        assert tick(1)[-2].endswith("FIRE f/mgr -- no earlier beat is recorded")
        assert events() == [fired]
        assert f"checked in within {DEFAULT_MIN_GAP_S}s" in tick(1)[-1]
        assert events() == [fired]

        marker = bot / "data/.last-tool-call"
        marker.touch()
        tick(1, "--min-gap-s", "0")
        assert events() == [fired, busy]
        marker.unlink()
        assert "plane unreachable" in tick(1, root=offline)[-1]

        ck = _checkin_decision(tmp_path, 1)
        time.sleep(1)  # Even --min-gap-s 0 holds a trigger stamped in this same second.
        line = tick(1, "--min-gap-s", "0")[-1]
        assert "SKIP f/mgr -- unchanged since the beat at" in line and f"(check-in {ck})" in line
        assert events() == [fired, busy, quiet]
        _report_to(tmp_path, 1, datetime.now(timezone.utc).isoformat())
        log = tick(2, "--min-gap-s", "0")
        assert log[-2].endswith("FIRE f/mgr -- changed since the last beat: messages (1)")
        assert events() == [fired, busy, quiet, fired]


def test_end_to_end_a_beat_with_no_decision_or_past_the_ceiling_fires(tmp_path, *, scratch_plane_env):
    from tests.plane_fixtures import _checkin_decision, _checkin_triggered, _receipt_history
    _real_plane(tmp_path)
    _receipt_history(tmp_path)
    _checkin_triggered(tmp_path, datetime.now(timezone.utc).isoformat())
    time.sleep(1.1)
    sent, _rows, log = _quiet_tick(tmp_path, scratch_plane_env)
    assert sent == "mgr\t/checkin"
    assert log[-2].endswith("FIRE f/mgr -- the last beat has no check-in decision recorded after it")
    # A beat that fired NOW and whose check-in recorded its decision.
    _checkin_triggered(tmp_path, datetime.now(timezone.utc).isoformat())
    _checkin_decision(tmp_path, 2)
    time.sleep(1.1)       # --min-gap-s 0 still holds a beat stamped in this same second
    sent, _rows, log = _quiet_tick(tmp_path, scratch_plane_env, "--max-quiet-s", "1")
    assert sent == "mgr\t/checkin"
    assert "at or past the 1s ceiling" in log[-2]


# ---------------------------------------------------------------------------
# The usage limit (#1598): a held manager gets no /checkin before the reset,
# except one each time its last beat passes the quiet gate's ceiling
# ---------------------------------------------------------------------------

# What keepalive adds to the printed reset before it calls a limit over: 60 s
# (the print drops the seconds) and the default KEEPALIVE_LIMIT_RESUME_GRACE_S.
MARGIN_S = 60 + 120


def _limit(tmp_path: Path, reset: int | str, *, stamped_ago_s: int = 0) -> None:
    """data/.limit as a LIMIT tick of keepalive writes it: first seen, reset
    epoch, screen, Claude Code's own continue and the hit; then the limit's name
    and its reset text. `stamped_ago_s` is the age of that tick."""
    marker = tmp_path / "bots" / "mgr" / "data" / ".limit"
    marker.parent.mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    marker.write_text(f"{now - 900} {reset} prompt off {now - 900}\nweekly limit\n9am\n")
    os.utime(marker, (now - stamped_ago_s, now - stamped_ago_s))


def _limit_beat(tmp_path: Path, scratch_plane_env, *, conf: str = "", **env) -> str:
    """One tick, with the last beat an hour old: past the gap, within the ceiling."""
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f", "conf": conf}],
                         env_extra={"STUB_PLANE_LAST_BEAT_AGO_S": "3600", **env},
                         scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    return _dispatched(tmp_path)


@pytest.mark.parametrize("env", [{}, {"STUB_PLANE_HITS": HIT, "STUB_PLANE_EARLY": LOST + "\n"}],
                         ids=["outside-the-gap", "unseen-report-inside-the-gap"])
def test_a_manager_held_by_a_usage_limit_gets_no_checkin(tmp_path, env, *, scratch_plane_env):
    reset = int(time.time()) + 3600
    _limit(tmp_path, reset)
    assert _limit_beat(tmp_path, scratch_plane_env, **env) == ""
    assert _held(tmp_path) == [("checkin_skipped", "usage_limit", "mgr")]
    until = datetime.fromtimestamp(reset + MARGIN_S, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert f"SKIP f/mgr -- held by a usage limit until {until}" in _beat_log_tail(tmp_path)


def test_a_second_held_beat_in_the_same_window_logs_but_adds_no_row(tmp_path, *, scratch_plane_env):
    _limit(tmp_path, int(time.time()) + 3600)
    row = '{"bot":"mgr","type":"checkin_skipped","data":{"bot":"mgr","reason":"usage_limit"}}\n'
    assert _limit_beat(tmp_path, scratch_plane_env, STUB_PLANE_SKIPPED=row) == ""
    assert _events(tmp_path) == []
    assert "SKIP f/mgr -- held by a usage limit until" in _beat_log_tail(tmp_path)


def test_only_a_usage_limit_row_in_the_window_stands_for_a_held_beat(tmp_path, *, scratch_plane_env):
    _limit(tmp_path, int(time.time()) + 3600)
    row = '{"bot":"mgr","type":"checkin_skipped","data":{"bot":"mgr","reason":"unchanged"}}\n'
    assert _limit_beat(tmp_path, scratch_plane_env, STUB_PLANE_SKIPPED=row) == ""
    assert _held(tmp_path) == [("checkin_skipped", "usage_limit", "mgr")]


def test_a_held_beat_while_the_plane_cannot_be_read_writes_its_log_line_only(tmp_path, *, scratch_plane_env):
    _limit(tmp_path, int(time.time()) + 3600)
    for _tick in range(2):
        assert _limit_beat(tmp_path, scratch_plane_env, STUB_PLANE_RC="3", STUB_PLANE_SKIPPED_RC="3") == ""
    assert _events(tmp_path) == []
    lines = [line for line in _log(tmp_path).splitlines() if "held by a usage limit until" in line]
    assert len(lines) == 2, _log(tmp_path)
    # Readable again, with no row of this hold in the window: the row is recorded then.
    assert _limit_beat(tmp_path, scratch_plane_env) == ""
    assert _held(tmp_path) == [("checkin_skipped", "usage_limit", "mgr")]


@pytest.mark.parametrize("reset_in_s,stamped_ago_s,conf", [
    (60 - MARGIN_S, 0, ""),
    (3600, 200, ""),
    (-400, 0, "KEEPALIVE_LIMIT_RESUME_GRACE_S=600\n"),
    (60 - MARGIN_S, 0, "KEEPALIVE_LIMIT_RESUME_GRACE_S=soon\n"),
    (-160, 0, "KEEPALIVE_LIMIT_RESUME_GRACE_S=0120\n"),  # 20 s left at 120; octal 80 ended it 20 s ago
    (-110, 0, "KEEPALIVE_LIMIT_RESUME_GRACE_S=090\n"),  # 40 s left at 90; octal could not read it
], ids=["inside-the-margin", "stamped-within-300s", "a-longer-grace", "a-grace-that-is-no-number",
        "a-grace-of-0120", "a-grace-of-090"])
def test_the_hold_lasts_as_long_as_keepalive_counts_it(
        tmp_path, reset_in_s, stamped_ago_s, conf, *, scratch_plane_env):
    _limit(tmp_path, int(time.time()) + reset_in_s, stamped_ago_s=stamped_ago_s)
    assert _limit_beat(tmp_path, scratch_plane_env, conf=conf) == ""
    assert _held(tmp_path) == [("checkin_skipped", "usage_limit", "mgr")]


@pytest.mark.parametrize("value,sends", [("0120", False), ("090", True)])
def test_a_leading_zero_in_the_max_quiet_is_read_in_base_10(tmp_path, value, sends, *, scratch_plane_env):
    """A held manager whose last beat is 100 s old is past a 90 s ceiling and within a 120 s one."""
    _limit(tmp_path, int(time.time()) + 3600)
    rc, _out, err = _run(tmp_path, bots=[{"dir": "mgr", "fleet": "f"}],
                         extra_args=["--min-gap-s", "0", "--max-quiet-s", value],
                         env_extra={"STUB_PLANE_LAST_BEAT_AGO_S": "100"}, scratch_plane_env=scratch_plane_env)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ("mgr\t/checkin" if sends else "")


@pytest.mark.parametrize("reset_in_s,stamped_ago_s,conf", [
    (-MARGIN_S, 0, ""),
    (-61, 0, "KEEPALIVE_LIMIT_RESUME_GRACE_S=0\n"),
    (None, 0, ""),
    (3600, 600, ""),
], ids=["reset-passed", "reset-passed-with-no-grace", "no-readable-reset", "stale-file"])
def test_a_limit_that_holds_no_longer_lets_the_beat_send(
        tmp_path, reset_in_s, stamped_ago_s, conf, *, scratch_plane_env):
    reset = "-" if reset_in_s is None else int(time.time()) + reset_in_s
    _limit(tmp_path, reset, stamped_ago_s=stamped_ago_s)
    assert _limit_beat(tmp_path, scratch_plane_env, conf=conf) == "mgr\t/checkin"
    assert [e["type"] for e in _events(tmp_path)] == ["checkin_triggered"]


def test_end_to_end_a_held_manager_gets_one_beat_once_the_last_is_past_the_ceiling(
        tmp_path, *, scratch_plane_env):
    from tests.plane_fixtures import _checkin_decision, _checkin_triggered, _receipt_history
    _real_plane(tmp_path)
    _receipt_history(tmp_path)
    _limit(tmp_path, int(time.time()) + 3600)
    _checkin_triggered(tmp_path, (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())
    _checkin_decision(tmp_path, 1)
    held = ("", ["checkin_skipped:usage_limit"])
    assert _quiet_tick(tmp_path, scratch_plane_env)[:2] == held
    sent, rows, log = _quiet_tick(tmp_path, scratch_plane_env, "--max-quiet-s", "1800")
    assert (sent, rows) == ("mgr\t/checkin", ["checkin_triggered:"])
    assert "at or past the 1800s ceiling" in log[-2]
    # 0 turns the quiet gate off, so there is no ceiling: the hold runs to the reset.
    assert _quiet_tick(tmp_path, scratch_plane_env, "--max-quiet-s", "0")[:2] == held
