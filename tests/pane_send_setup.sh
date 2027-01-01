# shellcheck shell=bash
# tests/pane_send_setup.sh — what the suites of pane_send_verified share: the
# stubbed pane, its frames, and the counts. They source it; it runs no case.
#
#   test_pane_send_box.sh        whether the box holds the message, read from the
#                                screen, when the Enter goes, and when it
#                                goes again
#   test_pane_send_verified.sh   the waits before a send, the typing, when
#                                nothing is typed, and the start's send
#
# They are two so that each has the time limit of tests/test_sh_suites.py to
# itself. tests/linux_choice.py picks the suites of a change by the file names
# in their own text, so each names the scripts and fixtures it reaches from here.
#
# Hermetic: bot_tmux is stubbed after sourcing lib-common, so `send-keys` is
# recorded and `capture-pane` replays a fixture. No tmux server, no bot dir.
#
# The fixtures under tests/fixtures/pane-states/input-*.txt are REAL 80x24
# captures of a live Claude Code pane in each state (paths scrubbed, structure
# byte-preserved). That matters: the property under test is where the input line
# sits relative to the bottom of the pane, and a hand-drawn approximation that
# puts the prompt on the last line would pass while production fails — which is
# exactly how the previous `tail -3` verify shipped dead.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_DIR="$SCRIPT_DIR/../claudlobby/_runtime_scripts"
FIXTURES="$SCRIPT_DIR/fixtures/pane-states"
PASS=0; FAIL=0; TOTAL=0

assert_eq() {
    TOTAL=$((TOTAL + 1))
    local desc="$1" expected="$2" actual="$3"
    if [ "$expected" = "$actual" ]; then
        echo "  PASS: $desc"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: $desc (expected '$expected', got '$actual')"
        FAIL=$((FAIL + 1))
    fi
}

# Collapse the settle/poll windows so the suite runs fast — and exercise the env
# knobs while doing it. Read per call, not frozen at source time, so a test may
# also change them partway through (the poll-tick case does).
export PANE_SEND_SETTLE_S=0
export PANE_SEND_VERIFY_TICKS=1
# The inter-chunk settle (#1493) too. In production it is 0.15s between chunks,
# sized to let the pty reader drain; here every send is a stub, so the wall clock
# buys nothing — and setting it to 0 exercises the knob's read path while keeping
# the suite inside test_sh_suites.py's 120s bound.
export PANE_SEND_CHUNK_SETTLE_S=0

# shellcheck source=../claudlobby/_runtime_scripts/lib-common.sh
. "$LIB_DIR/lib-common.sh"

TMPD=$(mktemp -d)
trap 'rm -rf "$TMPD"' EXIT
SENT_LOG="$TMPD/sent.log"
PANE_SCRIPT="$TMPD/panes"   # newline-separated fixture paths, one per capture

# CONSTRUCTED event destination, suite-wide (#846 instance 3). Any
# pane_send_verified call in a suite can emit; with the destination inherited
# from the ambient session, those rows landed in real per-bot and fleet
# ledgers. Every emit now lands under $TMPD by construction.
# The dot makes the marker unholdable by a real bot: compose_bot_conf rejects
# ids outside [A-Za-z0-9_-] (claudlobby/composer.py _SAFE_NAME_RE).
SYNTH_ID="synthetic.paneprobe"
export BOT_DIR="$TMPD/synth-bot" BOT_ID="$SYNTH_ID"
export CLAUDLOBBY_ROOT="$TMPD/synth-root"
mkdir -p "$BOT_DIR/data"
mkdir -p "$CLAUDLOBBY_ROOT/state"
# F18 closure R1: emit_fleet_event writes no per-bot event file any more — every
# fleet event goes through claudlobby/_runtime_scripts/plane-emit.sh to the plane. The suite stays
# hermetic (no plane, no daemon): the dead socket causes the native shim to
# stage raw batches under the scratch root. The assertions read those batches.
# FLEET_NAME anchors the rows on the synthetic bot.
export FLEET_NAME="synthetic-fleet"
export PLANE_SOCKET="$TMPD/no-daemon.sock"
CAPTURE="$TMPD/plane-capture.jsonl"
: > "$CAPTURE"
export PLANE_EMIT_DISABLED=0
cap_reset() { rm -f "$CLAUDLOBBY_ROOT/state/plane/staged/"*.batch; : > "$CAPTURE"; }
cap_refresh() {
    python3 - "$CLAUDLOBBY_ROOT/state/plane/staged" "$CAPTURE" <<'PY'
import json, pathlib, sys
with open(sys.argv[2], "w") as out:
    for path in sorted(pathlib.Path(sys.argv[1]).glob("*.batch")):
        for event in json.loads(path.read_text())["events"]:
            out.write(json.dumps(event) + "\n")
PY
}

# Stub the single tmux chokepoint. send-keys appends its payload to SENT_LOG;
# capture-pane pops the next fixture from PANE_SCRIPT (repeating the last one),
# so a test can hand the poll loop a different pane on each tick.
# ORDER_LOG records the INTERLEAVING of captures and sends, which counting
# send-keys cannot express. #860 is an ordering defect — the payload was sent
# into a pane whose input box did not exist yet — so the property under test is
# "no send precedes a drawn capture", not "how many sends happened".
# Each line also names the frame a capture returned and whether a keystroke was
# text or the Enter (#1236): the send contract is a sequence too, since the
# Enter may go out only after a capture that showed the payload.
ORDER_LOG="$TMPD/order.log"
: > "$ORDER_LOG"

# The send's own waits are written down there and not waited: every pane they
# wait for is a stub, and test_sh_suites.py gives the whole file 120 s. Every
# other wait is real, and a value that sleep refuses is still refused.
write_waits_down() {
    sleep() {
        case "${1:-}" in
            ''|*[!0-9.]*) ;;
            *) case "${FUNCNAME[1]}" in
                   *pane_*|_startup_send) printf 'sleep:%s\n' "$1" >> "$ORDER_LOG"; return 0 ;;
               esac ;;
        esac
        command sleep "$@"
    }
}
write_waits_down

# Compress the #860 readiness budget suite-wide. In production it is 45s (0.5s x
# 90), sized off the 10-19s measured box draw; here every capture is a stub, so
# the wall-clock wait buys nothing and any glyph-less fixture would otherwise
# make the suite sit out the full budget before its assertion runs.
export PANE_READY_POLL_S=0.02 PANE_READY_TICKS=6
# And the recovery budget for a box that never drew (production 60 x 0.2s = 12s).
export PANE_RECOVER_TICKS=2
# And the wait for the box to show the typed payload before the Enter (#1236;
# production 50 x 0.2s = 10s).
export PANE_SEND_SHOWN_TICKS=3

# #1493: every send-keys INVOCATION, verbatim, and every keystroke chunk as its
# own file so a byte count and a first-byte inspection are exact. SENT_LOG keeps
# recording the payload alone — the `-l --` prefix is stripped below — so every
# assertion written before the chunking still reads what it always read, and the
# chunk-shaped assertions read CHUNK_DIR instead of re-parsing a text log.
RAW_LOG="$TMPD/raw.log"
CHUNK_DIR="$TMPD/chunks"
mkdir -p "$CHUNK_DIR"
CHUNK_N=0

bot_tmux() {
    shift  # socket
    case "${1:-}" in
        send-keys)
            printf '%s\n' "$*" >> "$RAW_LOG"
            shift 2  # send-keys -t
            shift    # session
            # The chunked keystroke form. Recorded raw (printf %s, no newline)
            # so a chunk's byte count is the file's byte count.
            if [ "${1:-}" = "-l" ] && [ "${2:-}" = "--" ]; then
                shift 2
                CHUNK_N=$(($(find "$CHUNK_DIR" -type f | wc -l) + 1))
                printf '%s' "${1:-}" > "$CHUNK_DIR/$(printf '%03d' "$CHUNK_N")"
            fi
            printf '%s\n' "$*" >> "$SENT_LOG"
            if [ "$#" -eq 1 ] && [ "$1" = "Enter" ]; then
                printf 'send:Enter\n' >> "$ORDER_LOG"
            else
                printf 'send:text\n' >> "$ORDER_LOG"
            fi
            # A tmux that fails MID-PAYLOAD (chunk O fold, F6). Recorded first,
            # so the failing chunk is still visible in the log; the caller sees
            # the non-zero exit a dying pane would give it.
            if [ -n "${FAIL_ON_CHUNK:-}" ] && [ "$CHUNK_N" = "$FAIL_ON_CHUNK" ]; then
                return 1
            fi
            ;;
        display-message)
            # #3301: the copy-mode look, "#{pane_in_mode} #{session_attached}",
            # then (after a cancel) "#{pane_in_mode}" alone. Each call pops the
            # next answer of DISPLAY_ANSWERS (a line "<mode> <attached>"); an
            # exhausted list answers "0 0", a pane in no mode with no client.
            local answer
            answer=$(head -1 "$DISPLAY_SCRIPT" 2>/dev/null || true)
            [ -n "$answer" ] || answer="0 0"
            tail -n +2 "$DISPLAY_SCRIPT" > "$DISPLAY_SCRIPT.tmp" 2>/dev/null && mv "$DISPLAY_SCRIPT.tmp" "$DISPLAY_SCRIPT"
            printf 'display\n' >> "$ORDER_LOG"
            if [ "${*: -1}" = '#{pane_in_mode}' ]; then printf '%s\n' "${answer%% *}"; else printf '%s\n' "$answer"; fi
            ;;
        capture-pane)
            local remaining fixture
            # Readiness reads plain text. The final check before typing asks for
            # attributes first and can then fall back to the same plain frame.
            if [ "${*: -1}" = -e ] && [ ! -s "$SENT_LOG" ]; then : > "$TMPD/preflight"; fi
            # NO_ATTRIBUTES=1: a tmux that cannot print attributes refuses -e.
            if [ -n "${NO_ATTRIBUTES:-}" ]; then
                case " $* " in *' -e '*) return 1 ;; esac
            fi
            # FAIL_LOCKED_CAPTURE=N: the first N looks under the send lock fail,
            # as when the pane went away after its box was drawn. One look is two
            # captures, with the attributes and then without: that one counts.
            if [ -e "$TMPD/preflight" ] &&
                [ "$(wc -l < "$TMPD/failed-looks")" -lt "${FAIL_LOCKED_CAPTURE:-0}" ]; then
                case " $* " in
                    *' -e '*) ;;
                    *) echo >> "$TMPD/failed-looks"; printf 'capture:failed\n' >> "$ORDER_LOG" ;;
                esac
                return 1
            fi
            # The pre-write look observes the last readiness frame. Future
            # frames describe the authored payload after send-keys, not input
            # that existed before it. Keep this snapshot across subshells.
            if [ -e "$TMPD/preflight" ] &&
                [ ! -s "$SENT_LOG" ] && [ -s "$TMPD/last-ready" ]; then
                fixture=$(cat "$TMPD/last-ready")
            else
                remaining=$(cat "$PANE_SCRIPT")
                fixture=$(printf '%s\n' "$remaining" | head -1)
                printf '%s\n' "$remaining" | tail -n +2 > "$PANE_SCRIPT.tmp"
                [ -s "$PANE_SCRIPT.tmp" ] && mv "$PANE_SCRIPT.tmp" "$PANE_SCRIPT" || rm -f "$PANE_SCRIPT.tmp"
                printf '%s' "$fixture" > "$TMPD/last-ready"
            fi
            # Classify for the order log by the same signal the gate uses, so the
            # log cannot disagree with the code about what "drawn" means.
            if [ -n "$(pane_input_region "$(cat "$fixture")")" ]; then
                printf 'capture:drawn:%s\n' "${fixture##*/}" >> "$ORDER_LOG"
            else
                printf 'capture:predraw:%s\n' "${fixture##*/}" >> "$ORDER_LOG"
            fi
            # A capture without -e prints a frame without its attributes.
            case " $* " in
                *' -e '*) cat "$fixture" ;;
                *) LC_ALL=C sed $'s/\033\\[[0-9;]*m//g' "$fixture" ;;
            esac
            ;;
    esac
}

# The Python writer runs the same fake tmux in a child process.
export RAW_LOG SENT_LOG ORDER_LOG CHUNK_DIR TMPD PANE_SCRIPT _LIB_COMMON_DIR
_TMUX_BIN="$TMPD/tmux"
{
    echo '#!/bin/bash'
    declare -f bot_tmux pane_input_region
    echo '[ "$1" = -L ] || exit 2'
    echo 'shift; bot_tmux "$@"'
} > "$_TMUX_BIN"
chmod 700 "$_TMUX_BIN"

# _send_prep <fixture...>: a clean slate for one send (empty logs and chunk
# dir) and the frames the stub's captures return, in order.
export DISPLAY_SCRIPT="$TMPD/display-answers"
_send_prep() {
    rm -f "$TMPD/last-ready" "$TMPD/preflight"; : > "$TMPD/failed-looks"
    printf '%s' "${DISPLAY_ANSWERS:-}" > "$DISPLAY_SCRIPT"
    : > "$SENT_LOG"; : > "$ORDER_LOG"; : > "$RAW_LOG"
    rm -f "$CHUNK_DIR"/*; CHUNK_N=0
    printf '%s\n' "$@" > "$PANE_SCRIPT"
}

# run_send <text> <fixture...> -> echoes the number of send-keys calls made.
# 2 = text + Enter (clean submit). 3 = text + Enter + one retry Enter.
run_send() {
    local text="$1"; shift
    _send_prep "$@"
    pane_send_verified sock "$SYNTH_ID" "$text"
    cap_refresh
    wc -l < "$SENT_LOG" | tr -d ' '
}

# run_send_rc <text> <fixture...> -> "<send-keys calls> <rc>". The send's own
# status is part of the contract once it can decline to submit (#1236), and
# run_send above drops it. Its stderr is kept in SEND_ERR for the assertions.
SEND_ERR="$TMPD/send.err"
run_send_rc() {
    local text="$1"; shift
    _send_prep "$@"
    local rc=0
    pane_send_verified sock "$SYNTH_ID" "$text" 2>"$SEND_ERR" || rc=$?
    cap_refresh
    printf '%s %s\n' "$(wc -l < "$SENT_LOG" | tr -d ' ')" "$rc"
}

# enter_follows <fixture-basename> -> "yes" when the first Enter went out after
# a capture that returned that frame, "no" when it went out before one, and
# "no-enter" when no Enter was sent at all.
enter_follows() {
    awk -v want="$1" '
        /^capture:/ { f = $0; sub(/^capture:[a-z]+:/, "", f); if (f == want) seen = 1 }
        $0 == "send:Enter" { found = 1; print (seen ? "yes" : "no"); exit }
        END { if (!found) print "no-enter" }' "$ORDER_LOG"
}

# The send waits for the box to show the payload before its Enter (#1236), so a
# clean submit is TYPED, then GONE, and a case needs the frame the TUI draws once
# it has read the keystrokes. HINT is the live frame of a drawn, empty box (its
# placeholder hint showing). typed_frame <base> <payload> prints the path of a
# frame DERIVED from a live one: the same pane with <payload> typed into its
# input line (the LAST line with a prompt, as pane_input_region
# finds it) after the glyph and the NBSP the TUI draws there. One rendered
# line, so for short payloads, which is every caller here.
HINT="$FIXTURES/input-placeholder-hint.txt"
typed_frame() {
    local out
    out=$(mktemp "$TMPD/typed.XXXXXX")
    _TF_PAYLOAD="$2" LC_ALL=C awk -v re='^[[:space:]]*(>|❯)' '
        { line[NR] = $0; if (match($0, re)) { last = NR; glyph = substr($0, 1, RLENGTH) } }
        END { for (i = 1; i <= NR; i++)
                  print (i == last ? glyph "\302\240" ENVIRON["_TF_PAYLOAD"] : line[i]) }' \
        "$1" > "$out"
    printf '%s\n' "$out"
}

# sent_frames <payload> [after] [base] -> the frames of a clean send of
# <payload>, one per line, for an unquoted argument list: the drawn box, the box
# once it shows the payload, and the box after the submit (by default the empty
# box of a clean submit, the payload echoed above it).
sent_frames() {
    local base="${3:-$HINT}"
    printf '%s\n' "$base" "$(typed_frame "$base" "$1")" "${2:-$FIXTURES/input-clean-submit.txt}"
}

# stuck_then_gone <frame>: a box still holding the payload one verify window
# after the Enter, then empty once the retry Enter took it. The frames: the
# readiness wait, the wait for the payload to show, the verify after the Enter,
# the verify after the retry. A box that holds it for good is no submit at all
# (#1236; the bounded Enters of test_pane_send_box.sh).
stuck_then_gone() { printf '%s\n' "$HINT" "$1" "$1" "$FIXTURES/input-clean-submit.txt"; }

rep() { local n="$1" f="$2"; while [ "$n" -gt 0 ]; do printf '%s\n' "$f"; n=$((n - 1)); done; }

# Did any send happen before the first capture that showed a drawn input box?
# "none" is the healthy answer; "sent-blind" is #860.
send_before_draw() {
    awk '/^send:/ { print "sent-blind"; exit }
         /^capture:drawn:/ { print "none"; exit }
         END { if (!NR) print "none" }' "$ORDER_LOG"
}

# emit_fleet_event stages raw events through the real shim while the daemon is
# down. Count without a zero-match grep aborting the
# suite under pipefail — a missing event must report FAIL, not kill the run.
# The batch carries the event name as payload.event and the caller's data
# verbatim inside payload.data.data, spacing per the re-serialization.
count_events() { cap_refresh; grep -cE "$1" "$CAPTURE" || true; }
