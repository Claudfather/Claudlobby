#!/usr/bin/env bash
# rehearse-debounce-recipient.sh — prove #831 on real tmux sessions: a debounced
# FLEET-PULSE alert must still reach a manager that restarted mid-episode.
#
# A marker changing shape is not the property. The property is a human-facing
# push arriving in the session that exists NOW, so this drives the real
# public fleet pulse against a real (throwaway) bot whose real condition is still
# unresolved, restarts the real manager session, and counts what that session
# was submitted.
#
# Red on the pre-fix code: step 4 finds nothing submitted, because the marker says
# "already told someone" and cannot say the someone is gone.
#
# Debounced is not silenced: inside the re-notify window an alert is pushed once
# (step 2), and once the window has passed it is pushed again (step 3). The run
# cannot wait out the shipped six hours, so step 3 dates the markers back past it.
#
# Isolation (#846): private tmux sockets under a throwaway TMUX_TMPDIR, a
# throwaway CLAUDLOBBY_ROOT, and a fake escalation chat id — the escalation leg
# posts to Telegram directly and would otherwise page the real operator.
# Nothing here touches a live fleet, and no live socket is opened.
#
# Usage: harness/rehearse-debounce-recipient.sh

set -uo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../claudlobby/_runtime_scripts" && pwd)"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

command -v tmux >/dev/null 2>&1 || { echo "SKIP: tmux not available"; exit 0; }
command -v python3 >/dev/null 2>&1 || { echo "SKIP: python3 not available"; exit 0; }
# The manager is the input-box stand-in, not a bare `sleep` pane: a push presses
# Enter only once the box shows it (#1236), and a pane that draws no box is,
# correctly, never submitted to.
MGR_BOX="$(printf '%q %q' "$(type -P python3)" "$REPO/tests/fixtures/input-box-stub.py")"
# Test seam: the stand-in's own INPUT_BOX_START_DELAY starts each manager N
# seconds late, so a pulse sent at once would reach its pane before the box is
# drawn (#2136).
if [ -n "${INPUT_BOX_START_DELAY:-}" ]; then
    echo "seam: each manager's stand-in starts $INPUT_BOX_START_DELAY s late (#2136)"
fi

# A root that cannot be made ends the run here, with nothing removed.
# scratch-dir.sh says what the two lines this replaces cost (2026-11-21).
# shellcheck source=harness/scratch-dir.sh
. "$REPO/harness/scratch-dir.sh" || exit 3
scratch_dir ROOT
FLEET="rdr$$"
MGR_SOCK="rdrm$$"
MGR="mgr$$"
BOTS="$ROOT/local/$FLEET/runtime/bots"
export TMUX_TMPDIR="$ROOT/tmx"
mkdir -p "$TMUX_TMPDIR" "$BOTS/w1"
printf '%s\n' "$ROOT" > "$ROOT/.claudlobby-harness-root"
mkdir -p "$ROOT/home"

pass=0; fail=0
check () { # <label> <expected> <actual>
    if [ "$2" = "$3" ]; then echo "  PASS: $1"; pass=$((pass+1))
    else echo "  FAIL: $1 (expected '$2', got '$3')"; fail=$((fail+1)); fi
}
cleanup () {
    tmux -L "$MGR_SOCK" kill-server 2>/dev/null || true
    scratch_remove "$ROOT" "$(dirname "$ROOT")/.harness-installation-${ROOT##*/}"
}
trap cleanup EXIT

# A worker whose tmux session does not exist -> Check 1 fires session_missing
# every tick, for as long as we leave it that way. That is the "episode". A
# second worker names a service with no installed unit and no stop record, so
# it raises unit_missing every tick (#2243): the second alert type, from its own
# fault, pushed to the same manager.
cat > "$BOTS/w1/bot.conf" <<EOF
export MANAGER_TMUX=$MGR
export MANAGER_TMUX_SOCKET=$MGR_SOCK
export TMUX_SOCKET=rdrw$$
EOF
mkdir -p "$BOTS/w2"
cat > "$BOTS/w2/bot.conf" <<EOF
export MANAGER_TMUX=$MGR
export MANAGER_TMUX_SOCKET=$MGR_SOCK
export TMUX_SOCKET=rdrv$$
export BOT_SERVICE=rdrv$$
EOF

# The manager's stand-in logs each line it is submitted (--log), and each start
# empties the log, as a restarted manager is a new, empty session. The pane is
# no record of a submit: text there can sit unsubmitted in the box, or be the
# tty's echo of keys typed before the stand-in read them.
# A start waits for the box, through lib-common's harness_box_up, because the
# stand-in draws it only once in raw mode, and entering raw mode discards keys
# typed before it. A pulse sent earlier is never submitted, and the debounce then
# marks it sent (#2136). A restart stops the old manager through
# harness_box_down, which waits for its server to be gone: a start that reaches
# the exiting server fails (#2405). A manager that does not come up ends the run
# at that step, as its one failure. lib-common is sourced in a subshell only,
# since sourcing it arms set -e and its own EXIT trap.
MGR_LOG="$ROOT/mgr.log"
start_manager () {
    local got
    : > "$MGR_LOG"
    # shellcheck source=/dev/null
    got=$(. "$LIB_DIR/lib-common.sh" &&
        harness_box_up "$MGR_SOCK" "$MGR" "$MGR_BOX --log $(printf '%q' "$MGR_LOG")")
    check "the manager drew its box" drawn "$got"
    [ "$got" = drawn ] && return
    echo "STOPPED: the run ends at \"the manager drew its box\": every check after it needs that manager"
    echo
    echo "=== $pass passed, $fail failed ==="
    exit 1
}
# shellcheck source=/dev/null
stop_manager () { (. "$LIB_DIR/lib-common.sh" && harness_box_down "$MGR_SOCK" "$MGR") || true; }
# Counted PER ALERT TYPE: one tick legitimately pushes two here (one from each
# worker), so a bare total would conflate them.
push_count ()    { grep -c "\\[FLEET-PULSE\\].*$1" "$MGR_LOG" || true; }
# Dates one alert's debounce marker (state/pulse/<bot>.<suffix>) six hours and a
# minute back, past the shipped re-notify window, and prints "aged", or "missing"
# when there is no such marker to date.
age_marker ()    {
    if python3 -c 'import os, sys, time; t = time.time() - 21660; os.utime(sys.argv[1], (t, t))' \
        "$ROOT/state/pulse/$1" 2>/dev/null; then echo aged; else echo missing; fi
}

# Every sweep runs with the shipped re-notify window, whatever the caller's
# environment sets.
run_pulse () {
    env -u PLANE_EMIT_DISABLED -u PLANE_SOCKET -u FLEET_PULSE_RENOTIFY_AFTER_S \
        CLAUDLOBBY_ROOT="$ROOT" HOME="$ROOT/home" TMUX_TMPDIR="$TMUX_TMPDIR" \
        FLEET_PULSE_ESCALATION_CHAT_ID="-100999" \
        TELEGRAM_GROUP_CHAT_ID="" FLEET_PULSE_ESCALATION_STATE_DIR="$ROOT/tg" \
        python3 "$REPO/harness/compose.py" --root "$ROOT" --fleet "$FLEET" --record-plane --pulse \
        >"$ROOT/pulse.log" 2>&1 || true
}

echo "=== #831 rehearsal: does a FLEET-PULSE alert survive a manager restart? ==="

echo "--- 1. episode opens: manager is up, condition fires ---"
start_manager
run_pulse
check "  session_missing pushed once" 1 "$(push_count session_missing)"
check "  unit_missing pushed once"    1 "$(push_count unit_missing)"

echo "--- 2. control: same manager, same episode, inside the window -> debounce still debounces ---"
run_pulse
run_pulse
check "3 ticks inside the re-notify window: one session_missing to the SAME instance" 1 "$(push_count session_missing)"
check "3 ticks inside the re-notify window: one unit_missing to the SAME instance"    1 "$(push_count unit_missing)"

echo "--- 3. past the re-notify window: the same manager is pushed again ---"
check "session_missing's marker is dated past the window" aged "$(age_marker w1.session_alerted)"
check "unit_missing's marker is dated past the window"    aged "$(age_marker w2.unit_alerted)"
run_pulse
check "past the re-notify window, a second session_missing to the SAME instance" 2 "$(push_count session_missing)"
check "past the re-notify window, a second unit_missing to the SAME instance"    2 "$(push_count unit_missing)"

echo "--- 4. the bug: manager restarts, condition STILL unresolved ---"
stop_manager
start_manager
run_pulse
check "restarted manager receives session_missing (THE PROPERTY)" 1 "$(push_count session_missing)"
check "restarted manager receives unit_missing too"              1 "$(push_count unit_missing)"

echo "--- 5. resolution still re-arms: close the condition, then reopen it ---"
tmux -L "rdrw$$" new-session -d -s "w1" "sleep 600" 2>/dev/null || true
run_pulse                                   # condition resolved -> debounce_clear
tmux -L "rdrw$$" kill-server 2>/dev/null || true
run_pulse                                   # condition reopens -> must fire again
check "a resolved-then-reopened condition fires again" 2 "$(push_count session_missing)"

echo
echo "=== $pass passed, $fail failed ==="
[ "$fail" -eq 0 ] || exit 1
