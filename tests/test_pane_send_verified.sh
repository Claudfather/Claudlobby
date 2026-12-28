#!/usr/bin/env bash
# tests/test_pane_send_verified.sh — verified-send helper tests (#763)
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
#
# RUN IT UNDER `/bin/bash`. tests/test_sh_suites.py drives every suite through
# `shutil.which("bash")`, which is the right default for Linux; on macOS the
# fleet's own doors run under `/bin/bash`, which is 3.2, and that is the shell
# whose parameter expansion and locale behaviour the byte-splitter below
# depends on. `/bin/bash tests/test_pane_send_verified.sh`.
set -euo pipefail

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
# also change them partway through (the poll-tick case below does).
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
# pane_send_verified call in this file can emit; with the destination inherited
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
                CHUNK_N=$((CHUNK_N + 1))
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
            local remaining fixture caller="${FUNCNAME[1]:-}"
            [ "$caller" = pane_capture ] && caller="${FUNCNAME[2]:-}"
            # NO_ATTRIBUTES=1: a tmux that cannot print attributes refuses -e.
            if [ -n "${NO_ATTRIBUTES:-}" ]; then
                case " $* " in *' -e '*) return 1 ;; esac
            fi
            # FAIL_LOCKED_CAPTURE=N: the first N looks under the send lock fail,
            # as when the pane went away after its box was drawn. One look is two
            # captures, with the attributes and then without: that one counts.
            if [ "$caller" = _pane_send_verified_locked ] &&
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
            if [ "$caller" = _pane_send_verified_locked ] &&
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

# _send_prep <fixture...>: a clean slate for one send (empty logs and chunk
# dir) and the frames the stub's captures return, in order.
DISPLAY_SCRIPT="$TMPD/display-answers"
_send_prep() {
    rm -f "$TMPD/last-ready"; : > "$TMPD/failed-looks"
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
# input line (the LAST line matching _PANE_INPUT_GLYPH_RE, as pane_input_region
# finds it) after the glyph and the NBSP the TUI draws there. One rendered
# line, so for short payloads, which is every caller here.
HINT="$FIXTURES/input-placeholder-hint.txt"
typed_frame() {
    local out
    out=$(mktemp "$TMPD/typed.XXXXXX")
    _TF_PAYLOAD="$2" LC_ALL=C awk -v re="$_PANE_INPUT_GLYPH_RE" '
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

# Did any send happen before the first capture that showed a drawn input box?
# "none" is the healthy answer; "sent-blind" is #860.
send_before_draw() {
    awk '/^send:/ { print "sent-blind"; exit }
         /^capture:drawn:/ { print "none"; exit }
         END { if (!NR) print "none" }' "$ORDER_LOG"
}

echo "=== pane_input_region: anchors to the input line, not a fixed depth ==="

# The whole bug in one assertion. The literal command IS sitting unsubmitted at
# the input line, and the shipped `tail -3 | grep -F` cannot see it, because the
# box border, hint line and mode footer sit below the input line.
stuck=$(cat "$FIXTURES/input-stuck-literal.txt")
r=$(printf '%s\n' "$stuck" | tail -3 | grep -qF '/claudna:session resume --auto' && echo yes || echo no)
assert_eq "tail -3 does NOT reach the input line (the dead pre-#763 verify)" "no" "$r"
r=$(pane_holds_unsubmitted "$stuck" '/claudna:session resume --auto' && echo yes || echo no)
assert_eq "region-anchored verify DOES reach the input line" "yes" "$r"
# #2484: before bash 5.1 (BASH_COMPAT=5.0) a here-document is a temporary file.
r=$(trap '' XFSZ; ulimit -S -f 0; BASH_COMPAT=5.0
    pane_holds_unsubmitted "$stuck" '/claudna:session resume --auto' && echo yes || echo no)
assert_eq "... also when no byte gets into a file" "yes" "$r"

# A submitted message is echoed into the transcript with the same glyph, so the
# anchor must take the LAST glyph line. A tail deep enough to reach the input
# line would also reach that echo and retry on a clean submit.
clean=$(cat "$FIXTURES/input-clean-submit.txt")
r=$(printf '%s\n' "$clean" | grep -cE '^[[:space:]]*(>|❯)')
assert_eq "clean-submit pane has a transcript glyph line as well as the input line" "2" "$r"
r=$(pane_input_region "$clean" | grep -cF 'PROBE763TRANSCRIPT' || true)
assert_eq "region excludes the transcript echo of a submitted command" "0" "$r"

# No prompt at all (mid-turn) means nothing is sitting unsubmitted.
r=$(pane_input_region "$(cat "$FIXTURES/busy-spinner.txt")" | wc -c | tr -d ' ')
assert_eq "pane with no prompt glyph yields an empty region" "0" "$r"

echo "=== pane_send_verified: retry fires only on positive evidence ==="

# stuck_then_gone <frame>: a box still holding the payload one verify window
# after the Enter, then empty once the retry Enter took it. The frames: the
# readiness wait, the wait for the payload to show, the verify after the Enter,
# the verify after the retry. A box that holds it for good is no submit at all
# (#1236; the bounded Enters below).
stuck_then_gone() { printf '%s\n' "$HINT" "$1" "$1" "$FIXTURES/input-clean-submit.txt"; }
r=$(run_send_rc '/claudna:session resume --auto' $(stuck_then_gone "$FIXTURES/input-stuck-literal.txt"))
assert_eq "literal text stuck at the input line -> Enter resent, then submitted" "3 0" "$r"

# worker-2's failure: a large payload renders as a collapsed placeholder, so the
# literal text is nowhere in the pane and no text probe can match it.
big="set +H; [BOTCOMMAND] ari | task | $(printf 'filler %.0s' $(seq 1 60))"
r=$(printf '%s\n' "$(cat "$FIXTURES/input-stuck-collapsed-paste.txt")" | grep -cF "${big:0:60}" || true)
assert_eq "collapsed-paste pane contains none of the payload text" "0" "$r"
# One chunk, as this placeholder case was built: an explicit 900, whatever the default.
r=$(PANE_SEND_CHUNK_BYTES=900 run_send_rc "$big" $(stuck_then_gone "$FIXTURES/input-stuck-collapsed-paste.txt"))
assert_eq "collapsed paste stuck at the input line -> Enter resent, then submitted" "3 0" "$r"
# The same in a long pane (#2428). The marker check piped the pane into
# grep -q, which exits at the marker; the rest of the pane then met a closed
# pipe, and pipefail read the marker as absent, so the held paste read as
# submitted and the retry Enter never went out ("2 0"). One 2 MiB line below
# the box outlasts any pipe; one line, not many, because the fallback that runs
# when the marker is missed forks once per line.
long_frame="$TMPD/input-stuck-collapsed-paste-long.txt"
{ cat "$FIXTURES/input-stuck-collapsed-paste.txt"
  awk 'BEGIN { s = "x"; while (length(s) < 2097152) s = s s; print s }'; } > "$long_frame"
r=$(PANE_SEND_CHUNK_BYTES=900 run_send_rc "$big" $(stuck_then_gone "$long_frame"))
assert_eq "collapsed paste stuck in a 2 MiB pane -> Enter resent, then submitted" "3 0" "$r"

r=$(run_send 'PROBE763TRANSCRIPT reply ok' $(sent_frames 'PROBE763TRANSCRIPT reply ok'))
assert_eq "clean submit (text visible in transcript) -> NO spurious Enter" "2" "$r"

r=$(run_send 'QUEUEDPAYLOAD763 follow-up' $(sent_frames 'QUEUEDPAYLOAD763 follow-up' "$FIXTURES/input-queued-hint.txt"))
assert_eq "send queued against a busy pane (TUI hint in box) -> NO spurious Enter" "2" "$r"

r=$(run_send 'anything' $(sent_frames 'anything' "$FIXTURES/busy-spinner.txt"))
assert_eq "no prompt glyph AFTER the Enter (mid-turn) -> NO spurious Enter" "2" "$r"

# BEFORE the Enter, a pane with no input box cannot show the payload, so the
# Enter is withheld. This used to read as "nothing unsubmitted" and, with an
# Enter already sent blind, as a clean submit (#1236).
r=$(run_send_rc 'anything' "$FIXTURES/busy-spinner.txt")
assert_eq "no prompt glyph BEFORE the Enter -> the text alone, Enter withheld (rc 3)" "1 3" "$r"

echo "=== pane_send_verified: never sends into a pane with no input box (#860) ==="

# #837 closed the POST-draw swallow and left the PRE-draw loss uncovered. The
# two are not the same failure: post-draw the text IS in the box and only Enter
# was eaten, so resending Enter repairs it; pre-draw the text never arrived at
# all, and no amount of Enter helps. Worse, the verify REPORTS SUCCESS —
# pane_holds_unsubmitted reads a glyph-less pane as "nothing unsubmitted", so
# the poll returns 0 on its first tick and the boot looks clean.
#
# The discriminator is the input box itself; the alternatives were measured and
# rejected beside the verdict constants in lib-common.sh. predraw-empty.txt is
# suite-owned rather than reusing unknown-blank.txt, which belongs to
# test_keepalive_classify's UNKNOWN cases — an edit made to serve classify_pane
# would silently change what these assertions mean.
r=$(run_send 'STARTUP860 payload' \
    "$FIXTURES/predraw-empty.txt" "$FIXTURES/predraw-empty.txt" $(sent_frames 'STARTUP860 payload' "$FIXTURES/idle-prompt.txt" "$FIXTURES/idle-prompt.txt"))
assert_eq "pre-draw pane: payload is NOT sent before the box is drawn" "none" "$(send_before_draw)"
assert_eq "pre-draw pane: payload still lands once the box appears" "2" "$r"

# A drawn pane must not pay for the gate: one capture, then send.
r=$(run_send 'PROBE763TRANSCRIPT reply ok' $(sent_frames 'PROBE763TRANSCRIPT reply ok'))
assert_eq "already-drawn pane: no send precedes the draw check" "none" "$(send_before_draw)"
assert_eq "already-drawn pane: still exactly two sends" "2" "$r"

# The gate is best-effort, never a block: a pane that never draws must still get
# the payload rather than hanging start-bot or silently dropping it. No box ever
# shows it, so its Enter is withheld (#1236) and the send says so (rc 3).
# Zero the capture first — earlier glyph-less cases in this file exhaust the same
# budget and emit too, and this assertion counts an exact total.
cap_reset
r=$(run_send_rc 'NEVERDRAWN860' "$FIXTURES/predraw-empty.txt")
assert_eq "box never drawn: payload is still typed (best-effort), its Enter withheld" "1 3" "$r"
r=$(grep -cE '"reason": ?"input-box-never-drawn"' "$CAPTURE" || true)
assert_eq "box never drawn: emits evidence rather than failing silently" "1" "$r"

# The wait is OPT-IN, which splits the contract in two and both halves need
# pinning. Default-off keeps it off the paths where it is a hazard rather than a
# safeguard: defaulting it ON put a 45s block on report-back.sh (via
# bot_tmux_send) and blew through pre-stop-handoff's documented 30s bound,
# serially, on a fleet-wide restart. And an opt-in that a caller must REMEMBER is
# the failure mode #844 was, so the one caller that needs it is asserted here
# rather than trusted — a cold-boot injector that silently stops arming this is
# #860 all over again, and nothing else in the suite would notice.
# Ask the FUNCTION, not the expansion. The earlier form here echoed
# "${PANE_READY_TICKS:-0}" from a subshell, which is 0 by definition — it never
# called pane_await_input_box, so it could not have noticed the default flipping
# inside it, which is the only thing that matters.
r=$(env -u PANE_READY_TICKS bash -c '
    . "$1"/lib-common.sh
    printf "%s\n" "$(pane_await_input_box sock nosuchsession)"' _ "$LIB_DIR")
assert_eq "unarmed: the wait is off inside the function, not just in the env" "unwaited" "$r"

# The launcher passes its boot budget into the shared injection owner. The
# owner must scope that value to the pane send, preserving the caller value.
r=$(grep -cF 'startup_inject "$BOT_DIR" "$TMUX_SOCKET" "$TMUX_SESSION" "$LOG" "$_PANE_READY_TICKS_BOOT"' \
    "$SCRIPT_DIR/../claudlobby/_runtime_scripts/start-bot.sh" || true)
assert_eq "start-bot passes its boot budget to the shared injector" "1" "$r"
r=$(bash -c '
    . "$1/lib-common.sh"
    pane_send_verified() { printf "%s/" "$PANE_READY_TICKS"; }
    inject_stamp() { printf stamp; }
    boot_send_settled() { :; }
    PANE_READY_TICKS=200
    _startup_send unused sock session unused 37 startup STARTUP payload
    printf "%s" "$PANE_READY_TICKS"' _ "$LIB_DIR")
assert_eq "shared startup send arms the wait per call and preserves inherited value" "37/200" "$r"
r=$(grep -cE '^[[:space:]]*export[[:space:]]+PANE_READY_TICKS' "$SCRIPT_DIR/../claudlobby/_runtime_scripts/start-bot.sh" || true)
assert_eq "start-bot never exports it process-wide (it would leak past the sends)" "0" "$r"

echo "=== the readiness verdict: what was observed, not just pass/fail (#860) ==="

# The gate above is a PRE-condition, and a pre-condition can only sidestep the
# ambiguity on the one path that arms it. The verify downstream still has to
# classify a glyph-less pane, and that is what these assertions cover.
#
# Why a verdict at all: "box present" and "budget expired" and "looked and could
# not tell" and "never looked" are four different observations, and the original
# gate collapsed them into rc 0/1. A pass/fail cannot carry which — so the verify
# had nothing to read, and fell back to the assumption that an empty box means a
# submitted payload. Assert the classifier directly rather than only its side
# effects: an oracle whose output is never inspected is how the mid-turn
# assumption survived two fix attempts wearing a passing test.
rep() { local n="$1" f="$2"; while [ "$n" -gt 0 ]; do printf '%s\n' "$f"; n=$((n - 1)); done; }
verdict() { printf '%s\n' "$@" > "$PANE_SCRIPT"; pane_await_input_box sock "$SYNTH_ID"; }

assert_eq "a drawn box reports 'drawn'" "drawn" "$(verdict "$FIXTURES/idle-prompt.txt")"
assert_eq "an empty pane through the whole budget reports 'never-drawn'" \
    "never-drawn" "$(verdict "$FIXTURES/predraw-empty.txt")"
# Content without a glyph is NOT pre-draw and NOT confirmed-drawn. A TUI caught
# mid-paint looks like this, and so does a dead shell; one capture cannot tell
# them apart, so the verdict says so instead of guessing.
assert_eq "content but no glyph reports 'unverified'" \
    "unverified" "$(verdict "$FIXTURES/busy-spinner.txt")"
assert_eq "an unarmed caller reports 'unwaited' (no observation, no opinion)" \
    "unwaited" "$(PANE_READY_TICKS=0 verdict "$FIXTURES/predraw-empty.txt")"

echo "=== glyph-less at verify: the latch decides, not the frame (#860) ==="

# THE defect, stated as a pair. Both runs below hand the verify a pane with no
# input glyph. Pre-fix they were indistinguishable — pane_holds_unsubmitted reads
# a glyph-less pane as "nothing unsubmitted" and the poll returns SUCCESS on its
# first tick — so the code took the mid-turn reading in both cases, and the suite
# asserted that reading as correct ("no prompt glyph (mid-turn) -> NO spurious
# Enter"). That assertion is true. It is also what locked the bug in, which is why
# more coverage of it could never have found this.
#
# The two causes have opposite correct responses, so no single predicate over the
# current frame can serve. What separates them is a second signal with the
# opposite blind spot: the frame knows only the present, the latch knows only
# whether a box was EVER confirmed. Since #1236 a third signal settles case (a):
# the send SAW the payload in the box before its Enter, so a glyph-less frame
# after it is a submit. The latch still decides the pre-draw repair, case (b).

# (a) Box confirmed, then glyph-less at verify -> mid-turn. The payload was SEEN
# in a box that demonstrably existed before its Enter (#1236), so its absence
# now means submitted. No resend.
r=$(run_send 'MIDTURN860 payload' $(sent_frames 'MIDTURN860 payload' "$FIXTURES/busy-spinner.txt" "$FIXTURES/idle-prompt.txt"))
assert_eq "drawn box then glyph-less verify -> submitted, no resend" "2" "$r"

# (b) Box never drawn, then a box appears holding nothing -> the keystrokes were
# typed at a TUI that did not exist and are gone. Resending Enter repairs nothing
# (there is no text in the box to submit), so the PAYLOAD goes again, and its one
# Enter waits for the box to show it (#1236): three sends, the first Enter never
# having gone out blind.
# Pre-fix this returned success on tick 1 and the prompt was lost silently.
cap_reset
r=$(run_send 'LOSTPAYLOAD860' \
    $(rep "$PANE_READY_TICKS" "$FIXTURES/predraw-empty.txt") $(sent_frames 'LOSTPAYLOAD860' "$FIXTURES/idle-prompt.txt" "$FIXTURES/idle-prompt.txt"))
assert_eq "never-drawn then a box appears empty -> full payload resent, then one Enter" "3" "$r"
r=$(grep -cE '"reason": ?"resent-after-box-drew"' "$CAPTURE" || true)
assert_eq "the recovery is staged for Plane replay (an invisible repair is how this hid)" "1" "$r"

# The resend must be the payload, not a bare Enter: a lost send has nothing in the
# box for an Enter to submit. Distinguishes this repair from #837's.
r=$(grep -c '^LOSTPAYLOAD860$' "$SENT_LOG" || true)
assert_eq "the resend carries the payload itself, twice in total" "2" "$r"

echo "=== the recovery needs positive evidence too (#860) ==="

# Symmetric discipline to pane_holds_unsubmitted: never act on an absence. If the
# payload is visible ANYWHERE in the frame, typing it again could double it, so
# it is not resent. Before any Enter, though, a copy in the transcript cannot be
# this send's own, and the box holds nothing to submit: the Enter is withheld,
# never sent blind, and the send says so (#1236).
r=$(run_send_rc 'PROBE763TRANSCRIPT reply ok' \
    $(rep "$PANE_READY_TICKS" "$FIXTURES/predraw-empty.txt") "$FIXTURES/input-clean-submit.txt")
assert_eq "never-drawn but the payload shows in the transcript -> NOT resent, Enter withheld" "1 3" "$r"

# A payload past the paste threshold renders as [Pasted text #N], so its literal
# text is nowhere in the pane even when it landed perfectly. Matching on text
# alone would read every landed paste as a vanished one and resend it.
#
# This case also keeps the two repairs from blurring. The paste DID arrive and is
# sitting in the box unsubmitted, so the correct repair is #837's — one more Enter
# — even though the box was never confirmed before the send. Three sends, not
# four: the Enter fires, the payload does not go again.
big="set +H; [BOTCOMMAND] ari | task | $(printf 'filler %.0s' $(seq 1 60))"
r=$(PANE_SEND_CHUNK_BYTES=900 run_send "$big" \
    $(rep "$PANE_READY_TICKS" "$FIXTURES/predraw-empty.txt") "$FIXTURES/input-stuck-collapsed-paste.txt" \
    "$FIXTURES/input-stuck-collapsed-paste.txt" "$FIXTURES/input-clean-submit.txt")
assert_eq "never-drawn but a collapsed paste landed -> Enter resent, not the payload" "3" "$r"
r=$(grep -cF "$big" "$SENT_LOG" || true)
assert_eq "the collapsed payload is sent exactly once (no double-delivery)" "1" "$r"

# A box that never appears at all: nothing to recover and nothing to submit. No
# Enter may fire — it would spend a send on a pane that cannot receive it, and a
# retry would file a send_retry, misattributing a pre-draw loss as a post-draw
# swallow. fleet-pulse reads those rows; the two must not blur.
cap_reset
r=$(run_send_rc 'NEVERAPPEARS860' "$FIXTURES/predraw-empty.txt")
assert_eq "box never appears -> no Enter at all, and the send says so (rc 3)" "1 3" "$r"
r=$(grep -cE '"event": ?"send_unsubmitted"' "$CAPTURE" || true)
assert_eq "box never appears -> the withheld Enter is recorded as send_unsubmitted" "1" "$r"
r=$(grep -cE '"reason": ?"enter-swallowed"' "$CAPTURE" || true)
assert_eq "box never appears -> no send_retry misattribution" "0" "$r"
r=$(grep -cE '"reason": ?"input-box-never-drawn"' "$CAPTURE" || true)
assert_eq "box never appears -> the loss IS recorded as send_blind" "1" "$r"

echo "=== #1236: the Enter waits for the box to SHOW the payload; a submit is seen, then gone ==="

# The defect, reproduced live (20 of 20 holds, 0 of 4 controls). When the TUI
# has not yet read the typed text, the Enter reaches it in the SAME read, and
# Claude Code keeps that CR in the box as an invisible character: the prompt is
# held, and the next Enter only strips the CR and stops for review. Meanwhile
# the verify read its first frame, drawn before the text, as a submit. The two
# frames are live captures from that reproduction (claude 2.1.285; identifiers
# scrubbed, geometry kept): the drawn box still showing its placeholder hint,
# and the same box once the typed text is drawn, before any Enter. The literal
# six-character escape is in the capture; keeping it keeps the real wrap point.
typed='set +H; You just started up. Read your CLAUDE.md. You are Unit — post a brief ready message to Telegram, then remain running. Wait for task assignments via Telegram or tmux. PROBE1236A'
shown="$FIXTURES/input-typed-unsubmitted.txt"
r=$(pane_holds_unsubmitted "$(cat "$shown")" "$typed" && echo yes || echo no)
assert_eq "fixture: the typed frame shows the payload" "yes" "$r"
r=$(pane_holds_unsubmitted "$(cat "$HINT")" "$typed" && echo yes || echo no)
assert_eq "fixture: the placeholder frame does not" "no" "$r"

# (a) Render lag: the first frame after the keystrokes still predates them.
r=$(run_send_rc "$typed" "$HINT" "$HINT" "$shown" "$HINT")
assert_eq "render lag: the Enter goes out only after a frame shows the payload" \
    "yes" "$(enter_follows input-typed-unsubmitted.txt)"
assert_eq "render lag: the text and one Enter, reported submitted" "2 0" "$r"

# (b) A payload the box never shows gets NO Enter. A blind one is the defect: it
# is read together with the text and kept as a CR. The text still lands, typed
# and unsubmitted, which one later Enter clears; the caller is told.
cap_reset
r=$(run_send_rc "$typed" "$HINT")
assert_eq "never shown: no Enter is sent" "no-enter" "$(enter_follows input-typed-unsubmitted.txt)"
assert_eq "never shown: the text alone, and the send reports no submit (rc 3)" "1 3" "$r"
r=$(grep -cE '"event": ?"send_unsubmitted"' "$CAPTURE" || true)
assert_eq "never shown: recorded as send_unsubmitted" "1" "$r"
r=$(grep -cE '"reason": ?"payload-not-shown"' "$CAPTURE" || true)
assert_eq "never shown: the event names the reason" "1" "$r"
r=$(grep -c 'Enter was withheld' "$SEND_ERR" || true)
assert_eq "never shown: stderr says the Enter was withheld" "1" "$r"

# (c) The END must show, not merely some part. The first chunk of a chunked
# payload can be drawn while the last is still unread, and an Enter then is read
# with that last chunk: the same kept CR. The partial frame is DERIVED from the
# live one (its last content line removed, a blank row added on top so it stays
# 24 rows), so it keeps the real geometry. Any-part matching reads it as held.
partial="$TMPD/input-typed-partial.txt"
{ printf '\n'; grep -vF 'PROBE1236A' "$shown"; } > "$partial"
assert_eq "fixture: the partial frame keeps 24 rows" "24" "$(wc -l < "$partial" | tr -d ' ')"
r=$(pane_holds_unsubmitted "$(cat "$partial")" "$typed" && echo yes || echo no)
assert_eq "fixture: the partial frame still holds part of the payload" "yes" "$r"
r=$(PANE_SEND_CHUNK_BYTES=100 run_send_rc "$typed" "$HINT" "$partial" "$shown" "$HINT")
assert_eq "chunked: the Enter waits for the payload's END, not its first chunk" \
    "yes" "$(enter_follows input-typed-unsubmitted.txt)"
assert_eq "chunked: two chunks and one Enter, reported submitted" "3 0" "$r"

# (d) With the verify off (the message door, bot compact) the one Enter still
# waits: the CR is kept whoever presses it.
r=$(PANE_SEND_VERIFY_TICKS=0 run_send_rc "$typed" "$HINT" "$HINT" "$shown")
assert_eq "verify off: the one Enter still waits for the payload to show" \
    "yes" "$(enter_follows input-typed-unsubmitted.txt)"
assert_eq "verify off: the text and one Enter, no repair" "2 0" "$r"

# (e) The pre-draw repair (#860) types the payload again; that Enter waits too.
cap_reset
r=$(run_send_rc "$typed" \
    $(rep "$PANE_READY_TICKS" "$FIXTURES/predraw-empty.txt") "$HINT" "$shown" "$HINT")
assert_eq "pre-draw repair: the resend's Enter waits for the payload to show" \
    "yes" "$(enter_follows input-typed-unsubmitted.txt)"
assert_eq "pre-draw repair: the text, the resend, one Enter" "3 0" "$r"
r=$(grep -cE '"reason": ?"resent-after-box-drew"' "$CAPTURE" || true)
assert_eq "pre-draw repair: the resend is still recorded" "1" "$r"

# (f) A paste-framed payload. A busy TUI that reads the chunks together, past its
# 800-byte paste threshold, frames them as a paste: the box then shows only the
# placeholder, never the payload's bytes. The placeholder IS the payload shown,
# so the Enter follows it (a live frame). Bound, said in the source: a TUI that
# framed only the FIRST chunks and has not read the rest shows the same
# placeholder, and that Enter can still meet the unread tail.
paste="$FIXTURES/input-stuck-collapsed-paste.txt"
r=$(pane_shows_payload_end "$(pane_input_region "$(cat "$paste")")" "$big" && echo yes || echo no)
assert_eq "paste-framed: the placeholder counts as the payload shown" "yes" "$r"
r=$(run_send_rc "$big" "$HINT" "$paste" "$FIXTURES/input-clean-submit.txt")
assert_eq "paste-framed: the Enter follows the placeholder" \
    "yes" "$(enter_follows input-stuck-collapsed-paste.txt)"
assert_eq "paste-framed: two chunks and one Enter, reported submitted" "3 0" "$r"

# (g) An Enter that leaves the text in the box gets another, bounded. A box keeps
# the text past an Enter that met a CR already held there: that Enter strips it
# and stops for review, and the next sends (20 of 20 in the reproduction). Each
# further Enter follows a verify window in which the box still showed the text,
# and past PANE_SEND_ENTER_TRIES (4) Enters the send reports the text
# unsubmitted, never sent.
cap_reset
r=$(run_send_rc "$typed" "$HINT" "$shown" "$shown" "$HINT")
assert_eq "held past one Enter: a second Enter, then submitted" "3 0" "$r"
r=$(grep -cE '"reason": ?"enter-swallowed"' "$CAPTURE" || true)
assert_eq "held past one Enter: the retry is recorded" "1" "$r"
cap_reset
r=$(run_send_rc "$typed" "$HINT" "$shown")
assert_eq "held past every Enter: four Enters in all, and no submit (rc 3)" "5 3" "$r"
r=$(grep -cE '"event": ?"send_retry"' "$CAPTURE" || true)
assert_eq "held past every Enter: each retry recorded" "3" "$r"
r=$(grep -cE '"reason": ?"payload-still-in-box"' "$CAPTURE" || true)
assert_eq "held past every Enter: recorded as unsubmitted, still in the box" "1" "$r"
r=$(grep -cF 'still showed the payload after every Enter (4 in all)' "$SEND_ERR" || true)
assert_eq "held past every Enter: stderr says it was not submitted" "1" "$r"
r=$(PANE_SEND_ENTER_TRIES=2 run_send_rc "$typed" "$HINT" "$shown")
assert_eq "PANE_SEND_ENTER_TRIES=2: two Enters, then no submit" "3 3" "$r"
r=$(PANE_SEND_ENTER_TRIES=junk run_send_rc "$typed" "$HINT" "$shown")
assert_eq "a malformed PANE_SEND_ENTER_TRIES falls back to four Enters" "5 3" "$r"
# The verify window is read in base 10: the second Enter gets a whole window too.
# Short windows, as each tick is a capture and this suite has 120 s in all.
for t in 012 09; do
    r=$(sleep() { :; }; PANE_SEND_ENTER_TRIES=2 PANE_SEND_VERIFY_TICKS=$t run_send_rc "$typed" "$HINT" "$shown") || true
    assert_eq "PANE_SEND_VERIFY_TICKS=$t: two Enters, then no submit" "3 3" "$r"
    r=$(awk '/^send:Enter$/ { n++; next } n == 2 && /^capture:/ { c++ } END { print c + 0 }' "$ORDER_LOG")
    assert_eq "PANE_SEND_VERIFY_TICKS=$t: a whole window after the second Enter" "$((10#$t))" "$r"
done

# (h) A receiver mid-turn: the Enter queues the message. Live frames (claude
# 2.1.285, a turn held open by a local stand-in API): the box holding a tracked
# payload while the turn runs, then, after one Enter, the message queued above
# the spinner and the box showing only "Press up to edit queued messages". That
# counts as gone, so the one Enter is the only one.
busy_payload=$(printf 'set +H; [BOTCOMMAND] mgr | task | CAPQ1: the shape of an assignment delivery, a few hundred bytes of prose with an id and a pointer, sent while the receiver is in a long turn, so that the queue path is what gets measured here and not the idle one. Read the issue and the plan first, then report back. CAPQ1\n\342\237\246plane:msg_0123456789abcdef0123456789abcdef\342\237\247')
cap_reset
r=$(run_send_rc "$busy_payload" "$HINT" "$FIXTURES/input-typed-busy.txt" "$FIXTURES/input-queued-turn.txt")
assert_eq "mid-turn: the Enter follows the box showing the payload" \
    "yes" "$(enter_follows input-typed-busy.txt)"
# Read off ORDER_LOG, not the send count: this payload carries a newline (the
# receipt line's own), so its one send takes two lines in SENT_LOG.
assert_eq "mid-turn: the queued frame counts as submitted (rc 0)" "0" "${r#* }"
assert_eq "mid-turn: the text and one Enter" "send:text send:Enter" \
    "$(grep '^send:' "$ORDER_LOG" | tr '\n' ' ' | sed 's/ $//')"
r=$(grep -cE '"event": ?"send_retry"' "$CAPTURE" || true)
assert_eq "mid-turn: no retry Enter into the queue hint" "0" "$r"

echo "=== #2669: a box taller than the pane shows the payload's end above its rule ==="

# The one-prompt bootstrap is taller than the 80x24 pane start-bot creates.
# Claude Code draws in the alternate screen, so the top of such a box, prompt
# line included, is gone, and what stays in view is its last lines, its bottom
# rule and the footer (measured, claude 2.1.316 at 80x24). These frames have
# that shape, built from the payload: TALL shows its last 21 lines, PARTIAL an
# interior window whose end is still unread.
tall_payload='set +H; FLEET_STARTUP_BOOTSTRAP_V1'
for i in $(seq 2 29); do
    tall_payload="$tall_payload"$'\n'"line $i of a startup prompt taller than the pane"
done
tall_payload="$tall_payload"$'\n'"FLEET_STARTUP_INSTRUCTIONS_END Z2669"
RULE=$(printf '\342\224\200%.0s' $(seq 80))
FOOTER=$(printf '%s\n' "  $(printf '\342\217\265\342\217\265') auto mode on (shift+tab to cycle)" \
    "                                                    Not logged in")
tall_frame() {  # <out> <lines of the payload, from the top> <lines shown>
    { printf '%s\n' "$tall_payload" | head -n "$2" | tail -n "$3" | sed 's/^/  /'
      printf '%s\n%s\n' "$RULE" "$FOOTER"; } > "$1"
}
TALL="$TMPD/tall-shown.txt"; tall_frame "$TALL" 30 21
PARTIAL="$TMPD/tall-partial.txt"; tall_frame "$PARTIAL" 25 21
assert_eq "fixture: the tall frame has no prompt line" "" "$(pane_input_region "$(cat "$TALL")")"
r=$(pane_box_end_shows_payload "$(cat "$TALL")" "$tall_payload" && echo yes || echo no)
assert_eq "fixture: the tall frame shows the payload's end above its rule" "yes" "$r"
r=$(pane_box_end_shows_payload "$(cat "$PARTIAL")" "$tall_payload" && echo yes || echo no)
assert_eq "fixture: the partial frame does not" "no" "$r"
r=$(pane_box_end_shows_payload "$(cat "$HINT")" "$tall_payload" && echo yes || echo no)
assert_eq "a frame with a prompt line is pane_input_region's, not the box end's" "no" "$r"
enters() { grep -c '^send:Enter$' "$ORDER_LOG" || true; }

# (a) The end shows above the rule: one Enter, and the box seen empty after it.
cap_reset
r=$(run_send_rc "$tall_payload" "$HINT" "$TALL" "$FIXTURES/input-clean-submit.txt")
assert_eq "tall box: the Enter follows the frame showing the end" "yes" "$(enter_follows tall-shown.txt)"
assert_eq "tall box: one Enter, reported submitted (rc 0)" "1 0" "$(enters) ${r#* }"

# (b) An interior window is not the end: no Enter, rc 3, as #1236 (c).
cap_reset
r=$(run_send_rc "$tall_payload" "$HINT" "$PARTIAL")
assert_eq "tall box, end unread: no Enter, no submit (rc 3)" "0 3" "$(enters) ${r#* }"
r=$(grep -cE '"reason": ?"payload-not-shown"' "$CAPTURE" || true)
assert_eq "tall box, end unread: recorded as payload-not-shown" "1" "$r"

# (c) The box still shows the end after the Enter: retried, then rc 3, never a
# submit. Before #2669 the verify read a glyph-less frame as gone.
cap_reset
r=$(run_send_rc "$tall_payload" "$HINT" "$TALL")
assert_eq "tall box held past every Enter: four Enters, no submit (rc 3)" "4 3" "$(enters) ${r#* }"
r=$(grep -cE '"reason": ?"payload-still-in-box"' "$CAPTURE" || true)
assert_eq "tall box held past every Enter: recorded as still in the box" "1" "$r"

# (d) Controls: the payload's end in view, but not as a box's last lines. No
# rule under it (a shell's echo), or other lines between it and the rule (a
# transcript above a dialog's rule): no Enter.
grep -vF "$RULE" "$TALL" > "$TMPD/tall-norule.txt"
{ printf '%s\n' "$tall_payload" | tail -n 17 | sed 's/^/  /'
  printf '%s\n' "" "$(printf '\342\217\272') Skill(provider:session)" "$RULE" \
      " Do you want to proceed?" "   Yes" "   No"; } > "$TMPD/tall-notedge.txt"
for f in tall-norule.txt tall-notedge.txt; do
    cap_reset
    r=$(run_send_rc "$tall_payload" "$HINT" "$TMPD/$f")
    assert_eq "control $f: the end not at a box's bottom edge, no Enter (rc 3)" "0 3" "$(enters) ${r#* }"
done

# (e) A tall box that already holds text, as a withheld bootstrap leaves it,
# takes no new payload: its end would show the new payload's end, and the Enter
# would submit both.
r=$(pane_box_end_held "$(cat "$TALL")" && echo yes || echo no)
assert_eq "fixture: a tall box holding text reads as held" "yes" "$r"
r=$(pane_box_end_held "$(cat "$HINT")" && echo yes || echo no)
assert_eq "fixture: a drawn empty box does not" "no" "$r"
cap_reset
r=$(run_send_rc "short payload Z2669" "$TALL")
assert_eq "tall box holding text: nothing typed, no Enter (rc 4)" "0 4" "$r"
r=$(grep -cE '"reason": ?"recipient-input-held"' "$CAPTURE" || true)
assert_eq "tall box holding text: recorded as recipient-input-held" "1" "$r"

# (f) A box taller than the pane can draw its top border as "--- (up arrow) N more
# --- label -" in place of its first rows, the prompt line among them (#3041). It
# reads held from that border down, whatever line that looks like a prompt sits
# above it (an empty prompt line in the transcript) or in its tail (a quoted "> "
# row), and a second send types nothing into it.
MARK="$(printf '\342\224\200%.0s' 1 2 3) $(printf '\342\206\221') 22 more $(printf '\342\224\200%.0s' $(seq 40)) NAME-20261126-1600 $(printf '\342\224\200')"
marked_frame() {  # <out> <the line above the border> <the rows in view>...
    local out="$1" above="$2"; shift 2
    { printf '%s\n' "$above" "" "$MARK"
      printf '  %s\n' "$@"
      printf '%s\n' "$RULE" "" "$FOOTER"; } > "$out"
}
marked_frame "$TMPD/marked-under-empty-prompt.txt" "$(printf '\342\235\257\302\240')" "xxxx" "end of the message Z3041"
marked_frame "$TMPD/marked-quoted-row.txt" "$(printf '\342\227\217') Done." "> a quoted row" "end of the message Z3041"
for f in marked-under-empty-prompt.txt marked-quoted-row.txt; do
    r=$(pane_box_end_held "$(cat "$TMPD/$f")" && echo yes || echo no)
    assert_eq "box under its N-more border, $f: reads as held" "yes" "$r"
    cap_reset
    r=$(run_send_rc "short payload Z3041" "$TMPD/$f")
    assert_eq "box under its N-more border, $f: nothing typed, no Enter (rc 4)" "0 4" "$r"
    r=$(grep -cE '"reason": ?"recipient-input-held"' "$CAPTURE" || true)
    assert_eq "box under its N-more border, $f: recorded as recipient-input-held" "1" "$r"
done

echo "=== #3309: a paste placeholder that ends the box stands for the message's end ==="

# Claude Code folds chunks it reads together into one placeholder, so a box can
# show the start of a message as text and the rest only as "[Pasted text #1 +1
# line]", glued to that text or wrapped over two rows (the live frames A and B in
# test_held_delivery_match.sh). None of the bytes behind it are drawn.
folded='set +H; the first row of a message taller than its box'
for i in $(seq 2 9); do folded="$folded row $i of the text that was typed before the rest"; done
folded="$folded"$'\n'"$(printf '\342\237\246')plane:msg_0123456789abcdef0123456789abcdef$(printf '\342\237\247')"
DONE="$(printf '\342\227\217') Done."
ROW8="row 8 of the text that was typed before the rest"

marked_frame "$TMPD/fold-end.txt" "$DONE" "$ROW8" "row 9 of the text[Pasted text #1 +1 line]"
marked_frame "$TMPD/fold-middle.txt" "$DONE" "row 8 of the[Pasted text #1 +1 line]" "row 9 of the text"

# (a) No prompt line in view and the placeholder last: the Enter goes, and the
# verify reads the box the same way, so an Enter that left it there gets another.
assert_eq "fixture fold-end.txt: no prompt line in view" "" "$(pane_input_region "$(cat "$TMPD/fold-end.txt")")"
r=$(run_send_rc "$folded" "$HINT" "$TMPD/fold-end.txt" "$TMPD/fold-end.txt" "$FIXTURES/input-clean-submit.txt")
assert_eq "tall box ending in a placeholder: Enter, again while it stays, then submitted (rc 0)" "2 0" "$(enters) ${r#* }"

# (b) Other text after the placeholder: no Enter.
r=$(PANE_SEND_SHOWN_TICKS=1 run_send_rc "$folded" "$HINT" "$TMPD/fold-middle.txt")
assert_eq "tall box, other text after a placeholder: no Enter, no submit (rc 3)" "0 3" "$(enters) ${r#* }"

# (c) The look before typing is as it was: such a box holds text, so a send types
# nothing into it.
r=$(run_send_rc "short payload Z3309" "$TMPD/fold-end.txt")
assert_eq "tall box ending in a placeholder: nothing typed, no Enter (rc 4)" "0 4" "$r"

# (d) A box with its prompt line in view, its placeholder broken over two rows:
# the gate before the Enter and the verify after it both see it.
{ printf '%s\n' "$DONE" "" "$RULE" "$(printf '\342\235\257\302\240')row 9 of the text that was typed[Pasted" \
      "  text #1 +1 line]" "$RULE"
  printf '%s\n' "$FOOTER"; } > "$TMPD/prompt-wrapped.txt"
r=$(run_send_rc "$folded" "$HINT" "$TMPD/prompt-wrapped.txt" "$TMPD/prompt-wrapped.txt" "$FIXTURES/input-clean-submit.txt")
assert_eq "wrapped placeholder: Enter, again while it stays, then submitted (rc 0)" "2 0" "$(enters) ${r#* }"

# (e) Which boxes end in this message, asked of the predicate itself. Yes: after
# an earlier placeholder, without a line count, wrapped, with no text in view at
# all, with a last few characters drawn after it, and in a box that lost its top
# with no border drawn. No: this message's text so far, and a placeholder after
# text that is not this message's (another message in the same box, this one
# still unread), also when a second placeholder or text of this message follows.
box_end() {  # <yes|no> <name> <the rows in view>...
    local want="$1" name="$2"; shift 2
    marked_frame "$TMPD/fold.txt" "$DONE" "$@"
    r=$(pane_box_end_shows_payload "$(cat "$TMPD/fold.txt")" "$folded" && echo yes || echo no)
    assert_eq "tall box, $name: this message's end? $want" "$want" "$r"
}
other="the words of an earlier message[Pasted text #1 +1 line]"
box_end yes "an earlier placeholder" "row 8 of the[Pasted text #1 +30 lines]" "row 9 of the text[Pasted text #12]"
box_end yes "a wrapped placeholder" "$ROW8" "row 9 of the text[Pasted" "text #1 +1 line]"
box_end yes "placeholders and no text" "[Pasted text #1 +30 lines]" "[Pasted text #2 +1 line]"
box_end yes "a few last characters after it" "$ROW8" "row 9 of the text[Pasted text #1 +1 line]${folded: -5}"
box_end no "this message's text so far" "$ROW8" "row 9 of the text"
box_end no "another message's placeholder" "$other"
box_end no "another message's, then a second one" "$other[Pasted text #2]"
box_end no "another message's, then this one's" "$other" "row 9 of the text[Pasted text #2 +1 line]"
{ printf '  %s\n' "$ROW8" "row 9 of the text[Pasted text #1 +2 lines]"; printf '%s\n%s\n' "$RULE" "$FOOTER"; } > "$TMPD/fold.txt"
r=$(pane_box_end_shows_payload "$(cat "$TMPD/fold.txt")" "$folded" && echo yes || echo no)
assert_eq "tall box, no border drawn: this message's end? yes" "yes" "$r"

echo "=== an empty box shows no text: its hint and the lines under it are not the message ==="

# empty_frame <out> <hint> <the line under the box>: an empty box as Claude Code
# draws it, the hint faint behind the cursor cell. No <hint> gives a bare box.
empty_frame() {
    local hint=""
    [ -z "$2" ] || hint=$'\033[7m'"${2:0:1}"$'\033[0;2m'"${2:1}"$'\033[0m'
    { printf '%s\n' "$DONE" "" "$RULE" "$(printf '\342\235\257\302\240')$hint" "$RULE"
      printf '  %s\n' "$3"; } > "$1"
}
# typed_rows <out> <row>...: the same box with typed text in it, its rows after
# the first one indented.
typed_rows() {
    local out="$1" first="$2"; shift 2
    { printf '%s\n' "$DONE" "" "$RULE" "$(printf '\342\235\257\302\240')$first"
      [ "$#" -eq 0 ] || printf '  %s\n' "$@"
      printf '%s\n' "$RULE" "$FOOTER"; } > "$out"
}
cmd=/reload-plugins
CLEAN="$FIXTURES/input-clean-submit.txt"
typed_rows "$TMPD/cmd-typed.txt" "$cmd"
empty_frame "$TMPD/hint-names-it.txt" "Run $cmd to load the new ones" "auto mode on"
empty_frame "$TMPD/hint-is-it.txt" "$cmd" "auto mode on"
empty_frame "$TMPD/footer-names-it.txt" "" "Run $cmd to load the new ones"
empty_frame "$TMPD/footer-is-it.txt" "" "$cmd"

for f in hint-names-it hint-is-it footer-names-it footer-is-it; do
    # (a) The text never arrives: no Enter, which could send the hint.
    r=$(run_send_rc "$cmd" "$TMPD/$f.txt")
    assert_eq "$f, the text never arrives: no Enter, not submitted (rc 3)" "0 3" "$(enters) ${r#* }"
    # (b) It arrives late: the Enter waits for it.
    r=$(run_send_rc "$cmd" "$TMPD/$f.txt" "$TMPD/$f.txt" "$TMPD/cmd-typed.txt" "$CLEAN")
    assert_eq "$f, the text arrives late: the Enter follows it" "yes" "$(enter_follows cmd-typed.txt)"
    assert_eq "$f, the text arrives late: one Enter, submitted (rc 0)" "1 0" "$(enters) ${r#* }"
    # (c) The box is empty again after the Enter: submitted, and no second Enter.
    r=$(run_send_rc "$cmd" "$HINT" "$TMPD/cmd-typed.txt" "$TMPD/$f.txt")
    assert_eq "$f after the Enter: one Enter, submitted (rc 0)" "1 0" "$(enters) ${r#* }"
done

# (d) A message that is itself written as a hint is text, and so is one that
# begins with a blank line and a rule of its own: shown before the Enter, and
# still there after it, so it gets another.
as_hint='Try "fix the short tests"'
typed_rows "$TMPD/as-hint.txt" "$as_hint"
blank_first=$'\n'"$RULE"$'\n'"the words under a rule"
typed_rows "$TMPD/blank-first.txt" "" "$RULE" "the words under a rule"
r=$(run_send_rc "$as_hint" "$HINT" "$TMPD/as-hint.txt" "$TMPD/as-hint.txt" "$CLEAN")
assert_eq "a message written as a hint: Enter, again while it stays, submitted (rc 0)" "2 0" "$(enters) ${r#* }"
r=$(run_send_rc "$blank_first" "$HINT" "$TMPD/blank-first.txt" "$TMPD/blank-first.txt" "$CLEAN")
assert_eq "a message with a blank first line: Enter, again while it stays, submitted (rc 0)" "2 0" "$(enters) ${r#* }"

# A message of ">" signs alone is text too, not a second prompt sign.
typed_rows "$TMPD/signs.txt" ">>"
r=$(run_send_rc ">>" "$HINT" "$TMPD/signs.txt" "$CLEAN")
assert_eq "a message of prompt signs: one Enter, submitted (rc 0)" "1 0" "$(enters) ${r#* }"

# (e) Attributes that cannot be read: the plain frame decides, where a hint is
# known by its form, Try "...".
empty_frame "$TMPD/hint-try.txt" "Try \"$cmd\"" "auto mode on"
r=$(NO_ATTRIBUTES=1 run_send_rc "$cmd" "$TMPD/hint-try.txt")
assert_eq "no attributes, a hint in its known form: no Enter, not submitted (rc 3)" "0 3" "$(enters) ${r#* }"
r=$(NO_ATTRIBUTES=1 run_send_rc "$cmd" "$TMPD/hint-try.txt" "$TMPD/cmd-typed.txt" "$TMPD/hint-try.txt")
assert_eq "no attributes, the text typed: one Enter, submitted (rc 0)" "1 0" "$(enters) ${r#* }"

# (f) A pane that cannot be read: no Enter before the text was seen, and nothing
# more after it.
cap_reset
r=$(run_send_rc "$cmd" "$HINT" "$TMPD/no-such-frame.txt")
assert_eq "no read before the Enter: no Enter (rc 3)" "0 3" "$(enters) ${r#* }"
assert_eq "...and that is what it says" "pane_send: recipient-unreadable; payload typed, Enter not pressed" \
    "$(grep '^pane_send:' "$SEND_ERR" || true)"
r=$(grep -oE '"reason": ?"(recipient-unreadable|payload-not-shown)"' "$CAPTURE" | tr -d ' ' || true)
assert_eq "...and what it records" '"reason":"recipient-unreadable"' "$r"
r=$(run_send_rc "$cmd" "$HINT" "$TMPD/cmd-typed.txt" "$TMPD/no-such-frame.txt")
assert_eq "no read after the Enter: one Enter (rc 0)" "1 0" "$(enters) ${r#* }"
r=$(grep -c '^pane_send: .* could not be read after the Enter, so whether it took the text is not known$' "$SEND_ERR" || true)
assert_eq "...and it says that nobody saw the end" "1" "$r"
# A look is two captures. The first look after the Enter fails and the next one
# still finds the text, so it gets another Enter.
r=$(PANE_SEND_VERIFY_TICKS=2 run_send_rc "$cmd" "$HINT" "$TMPD/cmd-typed.txt" \
    "$TMPD/no-such-frame.txt" "$TMPD/no-such-frame.txt" "$TMPD/cmd-typed.txt" "$CLEAN")
assert_eq "one failed look after the Enter is no answer: the next one counts" "2 0" "$(enters) ${r#* }"

# (g) A wrap can put a prompt sign and a quoted hint at the start of a row. That
# row is indented, so it is a row of the message and not the box's own line.
for sign in '>' '❯'; do
    wrapped="the note on this page still says $sign Try \"fix the short tests\""
    typed_rows "$TMPD/wrapped-hint.txt" "the note on this page still says" "$sign Try \"fix the short tests\""
    r=$(run_send_rc "$wrapped" "$HINT" "$TMPD/wrapped-hint.txt" "$TMPD/wrapped-hint.txt" "$CLEAN")
    assert_eq "a message that wraps before '$sign Try \"': Enter, again while it stays, submitted (rc 0)" "2 0" "$(enters) ${r#* }"
done

echo "=== pane_send_verified: the poll gives a slow render time to settle ==="

# Two ticks: still stuck on the first capture, cleared by the second. The old
# fixed post-Enter sleep either waited too long or fired a needless retry.
# Frames: the readiness wait, the wait for the payload to show, then the two
# verify ticks. This case used to hand over two frames and never reach a second
# tick, because the readiness wait took the first; the order is asserted now.
export PANE_SEND_VERIFY_TICKS=3
r=$(run_send '/claudna:session resume --auto' \
        "$HINT" "$FIXTURES/input-stuck-literal.txt" \
        "$FIXTURES/input-stuck-literal.txt" "$FIXTURES/input-clean-submit.txt")
assert_eq "box clears on a later poll tick -> NO retry" "2" "$r"
r=$(awk '/^send:Enter$/ { e = 1; next }
         e && /^capture:/ { sub(/^capture:[a-z]+:/, ""); printf "%s%s", sep, $0; sep = "," }' "$ORDER_LOG")
assert_eq "...and it was the SECOND verify tick that cleared" \
    "input-stuck-literal.txt,input-clean-submit.txt" "$r"
export PANE_SEND_VERIFY_TICKS=1

# A zero budget must mean "no verification", not "resend blind". Getting this
# backwards would make the cheap setting the most wasteful one AND fire a ghost
# Enter into an idle pane on every send.
export PANE_SEND_VERIFY_TICKS=0
r=$(run_send '/claudna:session resume --auto' "$HINT" "$FIXTURES/input-stuck-literal.txt")
assert_eq "PANE_SEND_VERIFY_TICKS=0 disables the verify (no blind resend)" "2" "$r"
export PANE_SEND_VERIFY_TICKS=1

echo "=== the retry is observable (a silent retry is how the old one hid) ==="

# emit_fleet_event stages raw events through the real shim while the daemon is
# down. Count without a zero-match grep aborting the
# suite under pipefail — a missing event must report FAIL, not kill the run.
# The batch carries the event name as payload.event and the caller's data
# verbatim inside payload.data.data, spacing per the re-serialization.
count_events() { cap_refresh; grep -cE "$1" "$CAPTURE" || true; }
# Zero the capture: earlier run_send calls already emitted retries into it and
# the counts below assert exact totals.
cap_reset
run_send_rc '/claudna:session resume --auto' $(stuck_then_gone "$FIXTURES/input-stuck-literal.txt") >/dev/null
r=$(count_events '"event": ?"send_retry"')
assert_eq "a fired retry emits a send_retry event" "1" "$r"
r=$(count_events '"reason": ?"enter-swallowed"')
assert_eq "the event names the reason" "1" "$r"

# A clean submit must stay silent — otherwise the plane fills with non-events.
run_send_rc 'PROBE763TRANSCRIPT reply ok' $(sent_frames 'PROBE763TRANSCRIPT reply ok') >/dev/null
r=$(count_events '"event": ?"send_retry"')
assert_eq "a clean submit emits NO send_retry event" "1" "$r"

echo "=== wrapped payloads are detected regardless of WHERE the box breaks (#1082) ==="

# The STARTUP_PROMPT shape — too long for one rendered line, wrapped across the
# input box but not long enough to collapse into a placeholder.
wrapped='set +H; PROBE763WRAP You just started up. Read your CLAUDE.md, then post a brief ready message and wait for task assignments.'
wpane=$(cat "$FIXTURES/input-stuck-wrapped.txt")
r=$(printf '%s\n' "$wpane" | grep -qF "$wrapped" && echo yes || echo no)
assert_eq "the full payload matches no single rendered line (it is wrapped)" "no" "$r"
r=$(pane_holds_unsubmitted "$wpane" "$wrapped" && echo yes || echo no)
assert_eq "reversed containment still detects it (late wrap)" "yes" "$r"
r=$(run_send "$wrapped" $(stuck_then_gone "$FIXTURES/input-stuck-wrapped.txt"))
assert_eq "wrapped payload stuck at the input line -> Enter resent" "3" "$r"

# THE REGRESSION THIS FILE PREVIOUSLY MISSED, and the reason it missed it.
# The block above passed under the retired 60-char prefix probe — but only
# because its fixture happens to wrap LATE: that glyph line carries 76 chars, so
# a 60-char prefix fits on it. The box WORD-wraps, so the break point is a
# property of the text, not a constant. This fixture wraps at 47 chars, which is
# the ordinary case for a real dispatch, and the prefix probe cannot see it.
#
# A test named for the right property, exercising the right mechanism, on a
# fixture structurally incapable of exhibiting the failure. Keep BOTH fixtures:
# the pair is the evidence that the wrap point moves.
# The payload carries an EM-DASH (U+2014), deliberately. Every fixture em-dash
# before this one sat in pane chrome, never on a payload line, and no test
# payload contained one at all — so the matcher's handling of a multibyte
# character INSIDE the string it compares was entirely unexercised. This code
# territory is exactly where that bites: the predicate strips U+276F and U+00A0
# and compares bytes, and a detector was corrupted this week by gsub-ing the
# box-drawing U+2500 while the live payload carried U+2014. ASCII-only fixtures
# cannot catch that class. Keep the em-dash.
early='set +H; PROBE1082EARLY Confirm the counts — then report DEAD/ALIVE/UNDECIDED with evidence classes attached'
epane=$(cat "$FIXTURES/input-stuck-wrapped-early.txt")
r=$(printf '%s\n' "$epane" | grep -qF "${early:0:60}" && echo yes || echo no)
assert_eq "a 60-char prefix probe does NOT match an early wrap (the bug)" "no" "$r"
r=$(pane_holds_unsubmitted "$epane" "$early" && echo yes || echo no)
assert_eq "reversed containment DOES detect it (early wrap)" "yes" "$r"
r=$(run_send "$early" $(stuck_then_gone "$FIXTURES/input-stuck-wrapped-early.txt"))
assert_eq "early-wrapped payload stuck -> Enter resent" "3" "$r"

# The direction that must never regress: an EMPTY box is not evidence of a held
# payload. The empty string is a substring of everything, so reversed
# containment without a floor would fire a ghost Enter into an idle pane.
r=$(pane_holds_unsubmitted "$(printf '❯ \n────\n  auto mode on\n')" "$early" && echo yes || echo no)
assert_eq "an EMPTY box is NOT held (no ghost Enter)" "no" "$r"

echo "=== the payload crosses the pty in chunks, never in one write (#1493) ==="

# THE defect, in one property. A single send-keys hands the whole payload to the
# pane's pty in one go; the macOS input queue holds 1024 bytes and, with IMAXBEL
# cleared by cfmakeraw, FLUSHES on overflow rather than dropping the incoming
# byte — so a reader that has not drained the first 1 KB loses it. Measured on
# the estate: under 1 KB, 182 of 182 sends arrived whole; over 1 KB, 86 of 180,
# with 85 arriving TAIL ONLY. Every one recorded pane_submitted.
#
# What is asserted is the SHAPE of the crossing, because that is the only half a
# stub can see. That the shape fixes the loss is measured by
# harness/send-size-probe.sh against a real `claude` on a real pty; a hermetic suite
# cannot reproduce a tty race and must not pretend to.

# Byte counts under LC_ALL=C throughout: the cap is a BYTE cap, and a character
# count would agree with it only for ASCII.
chunk_bytes() { LC_ALL=C wc -c < "$1" | tr -d ' '; }
chunk_count() { ls "$CHUNK_DIR" 2>/dev/null | wc -l | tr -d ' '; }
# First byte of a chunk as a decimal, for the character-boundary assertion.
chunk_first_byte() { od -An -tu1 -N1 < "$1" | tr -d ' '; }

# The DEFAULT cap stays at or under the receiving TUI's paste threshold: a
# read of more than 800 bytes is framed as <pasted_content>, which costs a
# dispatch its authority (#1876). 900, the default before, fails this.
r=$([ "$_PANE_SEND_CHUNK_BYTES_DEFAULT" -le 800 ] && echo under || echo over)
assert_eq "the default chunk cap is at most 800 bytes (#1876)" "under" "$r"

payload2500=$(printf 'x%.0s' $(seq 1 2500))
# A clean send of a big payload, as frames: the readiness wait, the box once it
# shows the payload (the live capture of a big payload in the box), then the
# empty box after the submit. The send waits for the middle one before its
# Enter (#1236). These cases assert the shape of the crossing, not rendering.
BIG_SENT=("$HINT" "$FIXTURES/input-stuck-collapsed-paste.txt" "$FIXTURES/input-clean-submit.txt")
r=$(run_send "$payload2500" "${BIG_SENT[@]}")
# At the default 400: 400, 399, 400, 399, 400, 399, 103 (the tie-break shortens
# each chunk that would repeat the one before it), then exactly one Enter.
assert_eq "a 2500-byte payload becomes 7 keystroke chunks" "7" "$(chunk_count)"
assert_eq "a 2500-byte payload is 7 chunks + 1 Enter, no more" "8" "$r"
r=$(grep -c '^Enter$' "$SENT_LOG" || true)
assert_eq "exactly one Enter, after the last chunk (not one per chunk)" "1" "$r"
# Every chunk goes as `-l --`: -l because a chunk that spells a tmux key name
# would otherwise be sent as that key, -- because one starting with `-` would be
# read as a flag.
r=$(grep -c -- '-l --' "$RAW_LOG" || true)
assert_eq "every keystroke chunk is sent literally (-l --)" "7" "$r"
r=$(grep -c -- '-l' "$RAW_LOG" || true)
assert_eq "the Enter is NOT sent with -l (it must stay a key name)" "7" "$r"

over=0
for f in "$CHUNK_DIR"/*; do
    [ "$(chunk_bytes "$f")" -le 400 ] || over=$((over + 1))
done
assert_eq "no chunk exceeds the 400-byte default cap" "0" "$over"

# The property that makes the whole thing safe: the pane receives exactly what
# the caller passed, byte for byte. A chunker that drops or duplicates a byte
# trades a truncation for a corruption.
cat "$CHUNK_DIR"/* > "$TMPD/rejoined"
printf '%s' "$payload2500" > "$TMPD/original"
r=$(cmp -s "$TMPD/original" "$TMPD/rejoined" && echo same || echo differs)
assert_eq "the chunks concatenate back to the payload, byte for byte" "same" "$r"

echo "=== a multibyte character is never split across chunks (#1493) ==="

# Dispatch bodies carry em dashes, arrows and check marks routinely, and a byte
# cap lands mid-character whenever the boundary is not lucky. 899 ASCII bytes
# then em dashes puts the 900th byte on the SECOND byte of a 3-byte character —
# the case a naive byte slice corrupts.
pad899=$(printf 'x%.0s' $(seq 1 899))
dashes=""
i=0; while [ $i -lt 800 ]; do dashes="${dashes}—"; i=$((i + 1)); done
mbpayload="${pad899}${dashes}"
# An explicit 900: this payload is built around byte 900, whatever the default.
r=$(PANE_SEND_CHUNK_BYTES=900 run_send "$mbpayload" "${BIG_SENT[@]}")

# A continuation byte is 0x80-0xBF (128-191). No chunk may START with one: given
# the byte-exact rejoin below, that is exactly "no chunk ENDS mid-character".
split=0
for f in "$CHUNK_DIR"/*; do
    b=$(chunk_first_byte "$f")
    if [ "$b" -ge 128 ] && [ "$b" -le 191 ]; then split=$((split + 1)); fi
done
assert_eq "no chunk begins on a UTF-8 continuation byte" "0" "$split"

# And the back-off actually fired rather than the cap happening to align: the
# first chunk is 899, one short of the cap, because byte 900 was mid-character.
# Without this the assertion above would also pass on a splitter that never backs
# off and was simply handed an aligned payload.
r=$(chunk_bytes "$CHUNK_DIR/001")
assert_eq "the boundary backs off the partial character (899, not 900)" "899" "$r"

# THE CAP, RE-ASSERTED ON MULTIBYTE (chunk O fold, F5). The cap loop above runs
# on the ASCII payload only, and the two are not the same test: the cap is a
# BYTE cap, and everything that could make it a character cap by mistake —
# dropping `local LC_ALL=C` from the splitter, comparing with ${#s} outside it —
# is invisible on ASCII and doubles or triples the chunk on multibyte. Measured:
# with `local LC_ALL=C` removed, an all-em-dash payload comes out as 2 chunks of
# 2700 bytes, which the assertions above catch only by accident.
over=0
for f in "$CHUNK_DIR"/*; do
    [ "$(chunk_bytes "$f")" -le 900 ] || over=$((over + 1))
done
assert_eq "no chunk exceeds the cap on a MULTIBYTE payload either" "0" "$over"

cat "$CHUNK_DIR"/* > "$TMPD/rejoined"
printf '%s' "$mbpayload" > "$TMPD/original"
r=$(cmp -s "$TMPD/original" "$TMPD/rejoined" && echo same || echo differs)
assert_eq "the multibyte payload rejoins byte for byte" "same" "$r"

echo "=== PANE_SEND_CHUNK_BYTES=0 restores the legacy single send (#1493) ==="

# The probe's control arm, and nothing else. It must reproduce the pre-fix shape
# EXACTLY — one send-keys, no -l — or the A/B measures two things at once and
# attributes the difference to the wrong one.
export PANE_SEND_CHUNK_BYTES=0
r=$(run_send "$payload2500" "${BIG_SENT[@]}")
assert_eq "unchunked arm: one payload send + one Enter" "2" "$r"
assert_eq "unchunked arm: no -l chunks recorded at all" "0" "$(chunk_count)"
r=$(grep -c -- '-l' "$RAW_LOG" || true)
assert_eq "unchunked arm: the legacy shape carries no -l" "0" "$r"
unset PANE_SEND_CHUNK_BYTES

# A malformed knob must fall back to the default, not abort a send: this runs
# inside startup and watchdog paths and a typo in an env file must not strand a
# bot.
export PANE_SEND_CHUNK_BYTES=notanumber
r=$(run_send "$payload2500" "${BIG_SENT[@]}")
assert_eq "a malformed cap falls back to the default (7 chunks at 400)" "7" "$(chunk_count)"
unset PANE_SEND_CHUNK_BYTES

# The cap is read in base 10: 090 is 90 bytes, so 200 bytes go as 90, 89 and 21.
r=$(PANE_SEND_CHUNK_BYTES=090 run_send "${payload2500:0:200}" "${BIG_SENT[@]}") || true
assert_eq "PANE_SEND_CHUNK_BYTES=090: three chunks and one Enter" "4" "$r"
assert_eq "PANE_SEND_CHUNK_BYTES=090: the first chunk is 90 bytes" "90" "$(chunk_bytes "$CHUNK_DIR/001" 2>/dev/null)"

# A malformed SETTLE must not be able to strand a bot either, and this one is
# sharper than the cap: `sleep` rejects its argument with a non-zero status, and
# `[ "$idx" -eq 0 ] || sleep "$settle"` is a compound whose failure ABORTS the
# caller under set -e — half a payload delivered, no Enter, no error anybody
# reads. Asserted through a real multi-chunk send, since a single-chunk one
# never reaches the sleep at all and would pass on a broken guard.
export PANE_SEND_CHUNK_SETTLE_S=not-a-number
r=$(run_send "$payload2500" "${BIG_SENT[@]}")
assert_eq "a malformed settle falls back to the default (send completes)" "8" "$r"
export PANE_SEND_CHUNK_SETTLE_S=0

echo "=== the pre-draw repair resends CHUNKED too (#1493) ==="

# The wait for the payload to show resends the whole payload when the box was
# never confirmed and appears empty. Sending that one unchunked would repair a
# pre-draw loss by committing a 1 KB one — and it is the path that carries the
# BIGGEST payloads, since start-bot's STARTUP_PROMPT is what arms the wait. The
# one Enter follows the resend, once the box shows it (#1236).
cap_reset
r=$(PANE_SEND_CHUNK_BYTES=900 run_send "$payload2500" \
    $(rep "$PANE_READY_TICKS" "$FIXTURES/predraw-empty.txt") "$FIXTURES/idle-prompt.txt" \
    "$FIXTURES/input-stuck-collapsed-paste.txt" "$FIXTURES/input-clean-submit.txt")
assert_eq "repair path: 3 chunks, twice over, then one Enter" "7" "$r"
assert_eq "repair path: six keystroke chunks in total, all -l" "6" "$(chunk_count)"
r=$(grep -c '^Enter$' "$SENT_LOG" || true)
assert_eq "repair path: one Enter in all, never one per chunk" "1" "$r"
r=$(grep -cE '"reason": ?"resent-after-box-drew"' "$CAPTURE" || true)
assert_eq "repair path: still staged for Plane replay" "1" "$r"

echo "=== a trailing ';' survives tmux (chunk O fold, F1) ==="

# THE defect. tmux parses its argv as a COMMAND LIST, so a `;` that ENDS an
# argument is a separator rather than a character: `send-keys -l -- 'A;'` types
# `A` and exits 0. Measured on tmux 3.6a against a real pane running `cat` —
# `A;` -> `A`, `B;;` -> `B;`, a lone `;` -> nothing — and reproduced end to end,
# a 2100-byte payload whose byte 900 is a `;` arriving 2099 bytes long.
#
# The single-send era risked only the payload's LAST byte. Chunking puts one
# boundary every 900 bytes, so the exposure is per boundary now.

_pane_send_keys_arg 'ends-with-one;'
assert_eq "a trailing ';' is escaped for tmux" 'ends-with-one\;' "$_PANE_SEND_ARG"
_pane_send_keys_arg 'ends-with-two;;'
assert_eq "only the LAST ';' is escaped (the others are already literal)" \
    'ends-with-two;\;' "$_PANE_SEND_ARG"
_pane_send_keys_arg ';'
assert_eq "a lone ';' would vanish entirely without the escape" '\;' "$_PANE_SEND_ARG"
# The shape the RAW send already corrupted: tmux unescapes a trailing `\;`, so a
# payload genuinely ending in backslash-semicolon arrived as a bare `;`. Doubling
# the backslash round-trips it, which the pre-fix send never did.
_pane_send_keys_arg 'ends-with-esc\;'
assert_eq "a payload ending in a literal backslash-';' round-trips too" \
    'ends-with-esc\\;' "$_PANE_SEND_ARG"
_pane_send_keys_arg 'mid;string'
assert_eq "a ';' anywhere else is untouched" 'mid;string' "$_PANE_SEND_ARG"
_pane_send_keys_arg 'no semicolon at all'
assert_eq "a chunk with no ';' is passed through byte for byte" \
    'no semicolon at all' "$_PANE_SEND_ARG"

# ...and the door actually uses it: the ARGV tmux receives, not just the helper.
r=$(run_send 'a payload that ends in a semicolon;' $(sent_frames 'a payload that ends in a semicolon;'))
assert_eq "the door sends the ESCAPED argument, not the raw chunk" \
    'a payload that ends in a semicolon\;' "$(cat "$CHUNK_DIR/001")"

echo "=== ...and a real tmux agrees (F1, live) ==="

# A stub can only show the shape. Whether tmux delivers what the shape claims is
# a property of tmux, so this leg drives the REAL binary — a throwaway server, a
# pane reading in raw mode (canonical mode line-buffers and caps a line at
# MAX_CANON, which is a different mechanism and would swallow the answer).
if command -v tmux >/dev/null 2>&1; then
    RT_SOCK="panefoldrt$$"
    RT_DIR="$TMPD/roundtrip"
    mkdir -p "$RT_DIR"
    # kill-server leaves the SOCKET FILE behind, and a directory of dead
    # harness sockets is litter an operator then has to tell apart from a live
    # bot's — send-size-probe.sh's probe_cleanup rule, same reason.
    rt_reap() {
        tmux -L "$RT_SOCK" kill-server 2>/dev/null || true
        rm -f "${TMUX_TMPDIR:-/tmp}/tmux-$(id -u)/$RT_SOCK" 2>/dev/null || true
    }
    trap 'rt_reap; rm -rf "$TMPD"' EXIT
    rt_out="$RT_DIR/received"
    tmux -L "$RT_SOCK" new-session -d -s rt -x 200 -y 50 "stty raw -echo; cat > $rt_out"
    sleep 1
    for probe in 'x;' 'x;;' ';' 'plain'; do
        : > "$rt_out"
        _pane_send_keys_arg "$probe"
        tmux -L "$RT_SOCK" send-keys -t rt -l -- "$_PANE_SEND_ARG"
        sleep 0.7
        assert_eq "real tmux: '$probe' arrives byte-exact" "$probe" "$(cat "$rt_out")"
    done
    rt_reap
    trap 'rm -rf "$TMPD"' EXIT
else
    echo "  SKIP: no tmux on PATH — the live round trip needs one"
fi

echo "=== no two adjacent chunks are ever byte-identical (F2) ==="

# Measured on claude 2.1.263 / macOS: two identical 900-byte blocks of ORDINARY
# numbered-line text arrived 900 bytes SHORT, one block gone from the middle;
# 1200 identical bytes plus a varied tail arrived whole; thirty identical 60-byte
# lines whose phase did not align with the cap arrived whole. So the trigger is
# `chunk[i] == chunk[i-1]` and nothing about how long the identical run is — the
# probe's old note ("needs ~1800 identical bytes") described one instance of it.
# 31 identical 60-byte log lines starting on a boundary is enough, which a
# dispatch quoting a log reaches without trying.
split_report() {   # <payload> <cap> -> "<n> <adjacent-equal> <over-cap> <total>"
    local LC_ALL=C
    _pane_split_bytes "$1" "$2"
    local k=0 prev="" dup=0 over=0 total=0 c
    while [ "$k" -lt "$_PANE_CHUNK_N" ]; do
        c=${_PANE_CHUNKS[$k]}
        [ "$c" = "$prev" ] && dup=$((dup + 1))
        [ "${#c}" -le "$2" ] || over=$((over + 1))
        total=$((total + ${#c}))
        prev=$c
        k=$((k + 1))
    done
    printf '%s %s %s %s' "$_PANE_CHUNK_N" "$dup" "$over" "$total"
}

ident3600=$(printf 'a%.0s' $(seq 1 3600))
r=$(split_report "$ident3600" 900)
assert_eq "3600 identical bytes: no adjacent pair equal, none over cap, all bytes kept" \
    "0 0 3600" "$(printf '%s' "$r" | cut -d' ' -f2-4)"

# The realistic shape: 60-byte lines, phase-aligned with the 900 cap so that
# chunk boundaries land on line boundaries and consecutive chunks are identical.
period60=""
i=0; while [ $i -lt 80 ]; do period60="${period60}$(printf 'L%.0s' $(seq 1 59))
"; i=$((i + 1)); done
r=$(split_report "$period60" 900)
assert_eq "a 60-byte-period payload: no adjacent pair equal, none over cap" \
    "0 0" "$(printf '%s' "$r" | cut -d' ' -f2-3)"
LC_ALL=C p60len=${#period60}
assert_eq "the 60-byte-period payload rejoins to its full length" \
    "$p60len" "$(printf '%s' "$r" | cut -d' ' -f4)"

# The degenerate cap keeps its STATED bound rather than looping: at cap 1 there
# is no shorter chunk to take, so adjacent 1-byte chunks may repeat and progress
# is what matters. Asserted so the floor is a decision, not an accident.
r=$(split_report "aaaa" 1)
assert_eq "cap 1: still terminates and keeps every byte (adjacent dups allowed)" \
    "4 0 4" "$(printf '%s' "$r" | cut -d' ' -f1,3,4)"

echo "=== the inter-chunk settle is real (F3) ==="

# A mutant replacing `[ "$idx" -eq 0 ] || sleep "$settle"` with `:` passed the
# whole suite. The settle is half the mechanism — the cap stops a chunk FILLING
# the 1 KB pty queue, and this is what gives the reader time to empty it — so
# the calls are counted, not assumed.
SLEEP_LOG="$TMPD/sleeps.log"
: > "$SLEEP_LOG"
# Stubbed rather than shortened: the values are what identify which sleep is
# which, and the real thing would only cost wall clock.
sleep() { printf '%s\n' "${1:-}" >> "$SLEEP_LOG"; }
count_sleeps() { grep -cx "$1" "$SLEEP_LOG" || true; }

export PANE_SEND_CHUNK_SETTLE_S=0.3
export PANE_SEND_SETTLE_S=0.7          # distinct, so the pre-Enter settle is countable
export PANE_SEND_CHUNK_BYTES=900       # three chunks, as this block counts them
: > "$SLEEP_LOG"
r=$(run_send "$payload2500" "${BIG_SENT[@]}")
assert_eq "a 3-chunk payload still sends 3 chunks + 1 Enter" "4" "$r"
assert_eq "...and settles exactly twice BETWEEN the three chunks" "2" "$(count_sleeps 0.3)"
assert_eq "...at the configured inter-chunk value, not the default" "0" "$(count_sleeps 0.15)"
assert_eq "...and the pre-Enter settle is its own, separate, single sleep" \
    "1" "$(count_sleeps 0.7)"

# One chunk, no boundary, no settle: the common send pays nothing for this.
: > "$SLEEP_LOG"
run_send_rc 'short payload' $(sent_frames 'short payload') >/dev/null
assert_eq "a single-chunk payload sleeps between no chunks at all" "0" "$(count_sleeps 0.3)"

# A malformed value falls back to the DEFAULT, and the fallback is what runs —
# the existing pin proves the send completes, this one proves it still settles.
export PANE_SEND_CHUNK_SETTLE_S=not-a-number
: > "$SLEEP_LOG"
run_send_rc "$payload2500" "${BIG_SENT[@]}" >/dev/null
assert_eq "a malformed settle still settles, at the default value" \
    "2" "$(count_sleeps 0.15)"

unset -f count_sleeps
write_waits_down
unset PANE_SEND_CHUNK_BYTES
export PANE_SEND_CHUNK_SETTLE_S=0
export PANE_SEND_SETTLE_S=0

echo "=== a mid-payload chunk failure is DISCLOSED (F6) ==="

# When send-keys fails at chunk k>0 the door returns 1 with k chunks already
# typed and no Enter — so a partial payload is sitting in the input box and the
# NEXT send concatenates onto it. It is not repaired here on purpose: the
# obvious clear is a C-c, and a second Ctrl-C in Claude Code exits the session,
# which is a failure path that can kill a bot. So it is said, and recorded.
# run_send_failing <text> <fixture...> -> the send's rc alone (stderr in SEND_ERR).
run_send_failing() {
    local r
    r=$(run_send_rc "$@")
    printf '%s' "${r#* }"
}

cap_reset
r=$(PANE_SEND_CHUNK_BYTES=900 FAIL_ON_CHUNK=2 run_send_failing "$payload2500" "$FIXTURES/input-clean-submit.txt")
assert_eq "a chunk that fails mid-payload fails the send (never a silent partial)" "1" "$r"
r=$(grep -c 'chunk 2 of 3 failed' "$SEND_ERR" || true)
assert_eq "the door says WHICH chunk failed" "1" "$r"
r=$(grep -c '900 bytes left unsubmitted in the box' "$SEND_ERR" || true)
assert_eq "...and how many bytes it left in the box for the next send to run into" "1" "$r"
r=$(grep -cE '"event": ?"send_miss"' "$CAPTURE" || true)
assert_eq "the partial is staged as a send_miss (the send did NOT land)" "1" "$r"
r=$(grep -cE '"partial": ?"2/3"' "$CAPTURE" || true)
assert_eq "the event carries which chunk of how many" "1" "$r"
r=$(grep -cE '"reason": ?"chunk-send-failed"' "$CAPTURE" || true)
assert_eq "...named apart from an enter-swallowed retry, which routes differently" "1" "$r"
# No Enter went out: there is nothing submitted to verify, and firing one would
# submit the truncated head of a dispatch as if it were the whole thing.
r=$(grep -c '^Enter$' "$SENT_LOG" || true)
assert_eq "a failed partial never submits what did arrive" "0" "$r"

echo "=== chunking off is a NAMED, LOUD switch (F8) ==="

# PANE_SEND_CHUNK_BYTES=0 reaches a bot through `fleet.yaml env:` -> bot.conf
# like any other session knob, so it can restore the pre-fix send on a live
# fleet. It is registered in claudlobby/switches.py (pinned in
# tests/test_switches.py) and the door says so every time it runs unchunked: a
# silent no-op is indistinguishable from a working send.
export PANE_SEND_CHUNK_BYTES=0
run_send_failing "$payload2500" "$FIXTURES/input-clean-submit.txt" >/dev/null
r=$(grep -c 'chunking OFF (PANE_SEND_CHUNK_BYTES=0)' "$SEND_ERR" || true)
assert_eq "the unchunked door names itself and its variable on stderr" "1" "$r"
r=$(grep -c 'lose their head' "$SEND_ERR" || true)
assert_eq "...and says what it costs" "1" "$r"
# The trailing-';' guard applies to the legacy shape too: the pre-fix primitive
# had the same defect on the payload's last byte, and leaving it in would make
# the probe's control arm measure a ';' as well as the pty queue.
run_send_failing 'legacy shape with a trailing semicolon;' \
    "$FIXTURES/input-clean-submit.txt" >/dev/null
r=$(grep -c -- 'legacy shape with a trailing semicolon\\;' "$RAW_LOG" || true)
assert_eq "the unchunked path escapes a trailing ';' as well" "1" "$r"
unset PANE_SEND_CHUNK_BYTES

echo "=== the split does not stay resident after the send (F7) ==="

# _PANE_CHUNKS has to be a global — bash 3.2 cannot return an array — so without
# a reset the bytes of the last thing a bot sent live for the whole life of the
# shell, and keepalive's runs for the life of the host.
_pane_send_payload sock "$SYNTH_ID" "$payload2500" >/dev/null 2>&1
assert_eq "the chunk count is reset after a send" "0" "$_PANE_CHUNK_N"
assert_eq "the payload is not still resident in the chunk array" "" "${_PANE_CHUNKS[0]:-}"

echo "=== chunk P (#1501): the plane routing trailer rides bot_tmux_send ==="

# bot_tmux_send is the ONE place the trailer is appended. run_bot_send drives it
# exactly as a door does (the has-session precheck passes on the stub, which
# returns 0 for any verb it does not special-case), so these assertions cover
# the real sanitize -> append -> chunk path, not a re-derivation.
run_bot_send() {
    local text="$1"; shift
    _send_prep "$@"
    BOT_SEND_RC=0
    bot_tmux_send sock "$SYNTH_ID" "$text" || BOT_SEND_RC=$?
}
VALID_MSGID="msg_0123456789abcdef0123456789abcdef"

export PLANE_MSG_ID="$VALID_MSGID"
run_bot_send "[BOTCOMMAND] mgr | task | do the thing" $(sent_frames "$(printf '%s\n%s' "[BOTCOMMAND] mgr | task | do the thing" "⟦plane:${VALID_MSGID}⟧")")
cat "$CHUNK_DIR"/[0-9]* > "$TMPD/joined"
joined=$(cat "$TMPD/joined")
r=$(grep -c "⟦plane:$VALID_MSGID⟧" "$TMPD/joined" || true)
assert_eq "a minted PLANE_MSG_ID appends the trailer exactly once" "1" "$r"
case "$joined" in *$'\n'"⟦plane:$VALID_MSGID⟧") r=yes ;; *) r=no ;; esac
assert_eq "the trailer is the payload's OWN final line" "yes" "$r"
lastchunk=$(ls "$CHUNK_DIR"/[0-9]* | sort | tail -1)
case "$(cat "$lastchunk")" in *"⟦plane:$VALID_MSGID⟧") r=yes ;; *) r=no ;; esac
assert_eq "the trailer is intact in the LAST chunk" "yes" "$r"
assert_eq "...and the send completed: the box showed the payload, trailer last" "0" "$BOT_SEND_RC"
unset PLANE_MSG_ID

# The load-bearing survival property: a 2.5KB tokened dispatch chunks (chunk O),
# and the concatenation of the chunks is byte-identical to what bot_tmux_send
# built — the multibyte trailer included — so the join key survives the head
# loss that #1493 measured, riding the last chunk.
export PLANE_MSG_ID="$VALID_MSGID"
run_bot_send "$payload2500" "${BIG_SENT[@]}"
chunk_count=$(ls "$CHUNK_DIR"/[0-9]* | wc -l | tr -d ' ')
[ "$chunk_count" -gt 1 ] && r=yes || r=no
assert_eq "a 2.5KB tokened payload is chunked (more than one chunk)" "yes" "$r"
cat "$CHUNK_DIR"/[0-9]* > "$TMPD/joined"
joined=$(cat "$TMPD/joined")
expected="$(sanitize_tmux_input "$payload2500")"$'\n'"⟦plane:$VALID_MSGID⟧"
assert_eq "the chunks rejoin byte-identical to sanitize(body)+trailer" "$expected" "$joined"
r=$(grep -c "⟦plane:$VALID_MSGID⟧" "$TMPD/joined" || true)
assert_eq "the trailer appears exactly once across a multi-chunk send" "1" "$r"
unset PLANE_MSG_ID

# No PLANE_MSG_ID -> no trailer (a raw human prompt / keepalive reload is
# untracked and must stay byte-for-byte what was asked).
run_bot_send "plain dispatch with no plane id" $(sent_frames "plain dispatch with no plane id")
cat "$CHUNK_DIR"/[0-9]* > "$TMPD/joined"
r=$(grep -c "plane:msg_" "$TMPD/joined" || true)
assert_eq "no PLANE_MSG_ID -> no trailer appended" "0" "$r"

# An empty PLANE_MSG_ID is how the sender says that no recorded message exists,
# so it must read exactly as unset: no trailer, no wire proof, nothing disclosed.
export PLANE_MSG_ID=""
PLANE_WIRE_SHA256=stale
run_bot_send "dispatch with an empty plane id" $(sent_frames "dispatch with an empty plane id") 2>"$TMPD/bt-empty.log"
cat "$CHUNK_DIR"/[0-9]* > "$TMPD/joined"
r=$(grep -c "⟦plane:" "$TMPD/joined" || true)
assert_eq "an empty PLANE_MSG_ID appends NO trailer" "0" "$r"
[ -z "${PLANE_WIRE_SHA256:-}" ] && r=yes || r=no
assert_eq "an empty PLANE_MSG_ID records NO wire proof" "yes" "$r"
r=$(grep -c 'not a minted id' "$TMPD/bt-empty.log" || true)
assert_eq "...and discloses nothing on stderr" "0" "$r"
assert_eq "...and the send succeeds" "0" "$BOT_SEND_RC"
unset PLANE_MSG_ID

# A non-minted PLANE_MSG_ID must never inject a newline or a stray glyph — it is
# refused and disclosed, the send proceeds untagged.
export PLANE_MSG_ID="not-a-minted-id; rm -rf /"
run_bot_send "dispatch with a garbage id" $(sent_frames "dispatch with a garbage id") 2>"$TMPD/bt-stderr.log"
cat "$CHUNK_DIR"/[0-9]* > "$TMPD/joined"
r=$(grep -c "⟦plane:" "$TMPD/joined" || true)
assert_eq "a non-minted PLANE_MSG_ID appends NO trailer" "0" "$r"
r=$(grep -c 'not a minted id' "$TMPD/bt-stderr.log" || true)
assert_eq "...and discloses why on stderr" "1" "$r"
unset PLANE_MSG_ID

# F6 (fold): the bash `=~ $` anchor matches BEFORE a trailing newline, so the id
# grammar alone would accept "msg_<32hex>\n" and inject a newline into the
# payload. The added embedded-newline guard must refuse it: no trailer, no wire
# proof, disclosed on stderr.
export PLANE_MSG_ID="$VALID_MSGID"$'\n'
run_bot_send "dispatch with a newline-suffixed id" $(sent_frames "dispatch with a newline-suffixed id") 2>"$TMPD/bt-nl.log"
cat "$CHUNK_DIR"/[0-9]* > "$TMPD/joined"
r=$(grep -c "⟦plane:" "$TMPD/joined" || true)
assert_eq "a newline-suffixed PLANE_MSG_ID appends NO trailer (F6)" "0" "$r"
r=$(grep -c 'not a minted id' "$TMPD/bt-nl.log" || true)
assert_eq "...and discloses why (F6)" "1" "$r"
[ -z "${PLANE_WIRE_SHA256:-}" ] && r=yes || r=no
assert_eq "a refused id records NO wire proof (F6)" "yes" "$r"
unset PLANE_MSG_ID

echo "=== chunk P fold F1: bot_tmux_send records the SENDER's wire proof ==="
# The delivery JOIN's basis: the sha256 + byte length of the EXACT bytes on the
# wire for the message proper (safe, AFTER sanitize and BEFORE the trailer).
# Assert the door's computation IS sanitize + sha256_prefixed, and that it
# EXCLUDES the trailer (the receiver hashes arrival-minus-trailer, so both ends
# must span the same bytes).
export PLANE_MSG_ID="$VALID_MSGID"
run_bot_send "[BOTCOMMAND] mgr | task | do the thing" $(sent_frames "$(printf '%s\n%s' "[BOTCOMMAND] mgr | task | do the thing" "⟦plane:${VALID_MSGID}⟧")")
_expect_safe="$(sanitize_tmux_input "[BOTCOMMAND] mgr | task | do the thing")"
assert_eq "the wire proof sha is sha256_prefixed(sanitize(payload))" \
    "$(sha256_prefixed "$_expect_safe")" "${PLANE_WIRE_SHA256:-}"
assert_eq "the wire proof byte length is len(safe), trailer EXCLUDED" \
    "$(printf '%s' "$_expect_safe" | wc -c | tr -d ' ')" "${PLANE_WIRE_BYTES:-}"
# Globals and the cross-process proof file describe sent bytes only. A held
# preflight prepares proof but must erase it in the caller after the refusal.
export PLANE_WIRE_OUT="$TMPD/refused-wire"
printf 'stale proof\n' > "$PLANE_WIRE_OUT"
run_bot_send "NEW BODY" "$FIXTURES/input-stuck-literal.txt"
assert_eq "held bot send preserves its rc4 contract" "4" "$BOT_SEND_RC"
assert_eq "held bot send clears prepared digest" "" "${PLANE_WIRE_SHA256:-}"
assert_eq "held bot send clears prepared length" "" "${PLANE_WIRE_BYTES:-}"
assert_eq "held bot send clears cross-process wire proof" "0" "$(wc -c < "$PLANE_WIRE_OUT" | tr -d ' ')"
assert_eq "held bot send types nothing" "0" "$(wc -l < "$SENT_LOG" | tr -d ' ')"
unset PLANE_WIRE_OUT
unset PLANE_MSG_ID

echo ""
echo "=== start-bot: a withheld boot Enter is logged and the boot goes on (#1236) ==="

# start-bot runs under set -e and an error trap, so an unguarded rc 3 would end
# the boot, with a critical script_error, over a prompt that merely was not
# submitted. boot_send_settled says so in the startup log and lets the boot go
# on; any other failure is returned, so it still ends the boot as before.
blog="$TMPD/startup.log"; : > "$blog"
r=$(boot_send_settled STARTUP 3 "$blog"; echo "rc=$?")
assert_eq "rc 3: the boot goes on" "rc=0" "$r"
r=$(grep -c 'STARTUP — NOT SUBMITTED' "$blog" || true)
assert_eq "rc 3: the startup log says the prompt was not submitted" "1" "$r"
r=$(boot_send_settled RESUME 0 "$blog"; echo "rc=$?")
assert_eq "rc 0: the boot goes on" "rc=0" "$r"
r=$(boot_send_settled RESUME 1 "$blog"; echo "rc=$?")
assert_eq "rc 1: returned, so set -e still ends the boot" "rc=1" "$r"
r=$(boot_send_settled STARTUP 4 "$blog"; echo "rc=$?")
assert_eq "rc 4: a held resume does not abort the following startup" "rc=0" "$r"
r=$(grep -c 'STARTUP — NOT SENT: the input box already held text' "$blog" || true)
assert_eq "rc 4: the startup log distinguishes no new input" "1" "$r"
assert_eq "both withheld and refused boot sends are logged" "2" "$(wc -l < "$blog" | tr -d ' ')"
# The shared send owner passes the actual send status to the settlement owner.
# A withheld Enter must be recorded as NOT SUBMITTED, without aborting startup.
r=$(bash -c '
    . "$1/lib-common.sh"
    pane_send_verified() { return 3; }
    inject_stamp() { printf stamp; }
    _startup_send unused sock session "$2" 37 bootstrap BOOTSTRAP payload
    printf "rc=%s" "$?"' _ "$LIB_DIR" "$TMPD/shared-startup.log")
assert_eq "shared startup send settles a withheld Enter without aborting" "rc=0" "$r"
r=$(grep -c 'BOOTSTRAP — NOT SUBMITTED' "$TMPD/shared-startup.log" || true)
assert_eq "shared startup send preserves the actual send outcome in its log" "1" "$r"

echo "=== fresh occupied input refuses every new payload, including while busy ==="
for held in input-stuck-literal.txt input-stuck-wrapped.txt input-stuck-collapsed-paste.txt input-typed-busy.txt; do
    r=$(run_send_rc 'NEW PAYLOAD' "$FIXTURES/$held")
    assert_eq "$held: no keystrokes and definite refusal" "0 4" "$r"
done
r=$(grep -cF 'pane_send: recipient-input-held; no payload or Enter was sent' "$SEND_ERR" || true)
assert_eq "the refusal says that nothing was sent" "1" "$r"
# Empty input during a running turn remains usable; its queue hint is chrome,
# not an authored input hold. The payload disappearing into that queue submits.
r=$(run_send_rc 'ordinary queued message' $(sent_frames 'ordinary queued message' "$FIXTURES/input-queued-hint.txt" "$FIXTURES/input-queued-hint.txt"))
assert_eq "queued hint remains writable and is not mistaken for held input" "2 0" "$r"
# The words of a hint change from release to release, but a hint is always faint.
# The look under the lock asks for the attributes, so a faint line no list knows
# is an empty box, and typed text with a faint suggestion behind it is not.
faint_hint="$TMPD/faint-hint.txt"
sed $'s/Try ".*"/\033[2mAsk for anything\033[0m/' "$HINT" > "$faint_hint"
r=$(run_send_rc 'NEW PAYLOAD' $(sent_frames 'NEW PAYLOAD' '' "$faint_hint"))
assert_eq "a faint hint no list knows: typed and submitted" "2 0" "$r"
sed $'s/Try ".*"/fix\033[2m typecheck errors\033[0m/' "$HINT" > "$TMPD/typed-then-faint.txt"
r=$(run_send_rc 'NEW PAYLOAD' "$TMPD/typed-then-faint.txt")
assert_eq "typed text with a faint suggestion behind it: no keystrokes and definite refusal" "0 4" "$r"

echo "=== a menu on screen refuses every new payload: nothing is typed into it ==="
# A menu reads typed keys as choices: a digit can choose an option by its number
# and a line feed can confirm the one under the pointer. The usage-limit menu is
# a live capture; a server flag can list usage credits first, built here from it
# the way tests/test_usage_limit_reader.py builds that layout.
credits_first="$TMPD/usage-limit-menu-credits-first.txt"
sed -e 's/❯ 1\. Stop and wait for limit to reset/❯ 1. Switch to usage credits/' \
    -e 's/^\(  *\)3\. Switch to usage credits/\13. Stop and wait for limit to reset/' \
    "$FIXTURES/usage-limit-menu.txt" > "$credits_first"
r=$(grep -c -e '❯ 1\. Switch to usage credits' -e '3\. Stop and wait for limit to reset' "$credits_first" || true)
assert_eq "the credits-first frame was built (both lines swapped)" "2" "$r"
cap_reset
for menu in "$FIXTURES/menu-option.txt" "$FIXTURES/usage-limit-menu.txt" "$credits_first"; do
    r=$(run_send_rc $'Reply 3 when the review is done\nthanks' "$menu")
    assert_eq "${menu##*/}: no keystrokes and definite refusal" "0 4" "$r"
done
r=$(grep -cF 'pane_send: recipient-menu-open; no payload or Enter was sent' "$SEND_ERR" || true)
assert_eq "the menu refusal says that nothing was sent" "1" "$r"
r=$(count_events '"reason": ?"recipient-menu-open"')
assert_eq "each menu refusal is recorded as a send_miss" "3" "$r"
r=$(boot_send_settled STARTUP 4 "$blog"; echo "rc=$?")
assert_eq "rc 4 at boot: a menu does not abort the boot either" "rc=0" "$r"
r=$(grep -c 'STARTUP — NOT SENT: the input box already held text, or a menu held the screen' "$blog" || true)
assert_eq "the boot log names both reasons a send takes no input" "2" "$r"

echo "=== an idle-only send refuses a running turn under the lock ==="
# PANE_SEND_IDLE_ONLY=1 is a sender that types only into an idle pane (a report's
# uncertain retry). It looked before it waited for the pane's send lock, so the
# capture taken under the lock, the last look before the first keystroke, refuses a
# turn that started meanwhile. Without the flag the same pane is typed into.
for busy in input-queued-turn.txt hooks-running-turn.txt; do
    r=$(export PANE_SEND_IDLE_ONLY=1; run_send_rc 'NEW PAYLOAD' "$FIXTURES/$busy")
    assert_eq "$busy: idle-only, no keystrokes and definite refusal" "0 4" "$r"
    r=$(grep -cF 'pane_send: recipient-busy; no payload or Enter was sent' "$SEND_ERR" || true)
    assert_eq "$busy: the busy refusal says that nothing was sent" "1" "$r"
    r=$(run_send_rc 'NEW PAYLOAD' $(sent_frames 'NEW PAYLOAD' '' "$FIXTURES/$busy"))
    assert_eq "$busy: without the flag, typed and submitted as before" "2 0" "$r"
done
r=$(export PANE_SEND_IDLE_ONLY=1; run_send_rc 'idle payload' $(sent_frames 'idle payload'))
assert_eq "idle-only into an idle box: typed and submitted" "2 0" "$r"

echo "=== a pane in tmux copy mode takes no keystroke from a send (#3301) ==="
# Copy mode gives every key to the copy-mode key table, so a payload or an Enter
# sent into one is lost. The look is "#{pane_in_mode} #{session_attached}": a pane
# in a mode with a client attached is refused (someone may be reading it); with no
# client the send cancels the mode with `send-keys -X cancel`, reads again, and
# goes on only when the pane left it.
CM_PAYLOAD='copy mode probe payload'
r=$(export DISPLAY_ANSWERS=$'1 1'; run_send_rc "$CM_PAYLOAD" $(sent_frames "$CM_PAYLOAD"))
assert_eq "copy mode with a client attached: no key of any kind, definite refusal" "0 4" "$r"
r=$(grep -cF 'pane_send: recipient-copy-mode; no payload or Enter was sent' "$SEND_ERR" || true)
assert_eq "the copy-mode refusal says that nothing was sent" "1" "$r"
r=$(wc -l < "$RAW_LOG" | tr -d ' ')
assert_eq "the refusal sent no send-keys at all" "0" "$r"
cap_reset
r=$(export DISPLAY_ANSWERS=$'1 1'; run_send_rc "$CM_PAYLOAD" $(sent_frames "$CM_PAYLOAD") >/dev/null; count_events '"reason": ?"recipient-copy-mode"')
assert_eq "the copy-mode refusal is recorded as a send_miss" "1" "$r"

r=$(export DISPLAY_ANSWERS=$'1 0\n0'; run_send_rc "$CM_PAYLOAD" $(sent_frames "$CM_PAYLOAD"))
assert_eq "copy mode, no client: cancelled, then the payload and the Enter go" "3 0" "$r"
r=$(grep -c -e '-X cancel' "$SENT_LOG" || true)
assert_eq "exactly one cancel was sent" "1" "$r"
r=$(head -1 "$SENT_LOG")
assert_eq "the cancel is the first key sent" "-X cancel" "$r"

r=$(export DISPLAY_ANSWERS=$'0 0\n1 1'; run_send_rc "$CM_PAYLOAD" $(sent_frames "$CM_PAYLOAD"))
assert_eq "copy mode entered after the typing, client attached: payload typed, no Enter" "1 3" "$r"
r=$(grep -cx 'Enter' "$SENT_LOG" || true)
assert_eq "no Enter was pressed" "0" "$r"
r=$(grep -cF 'pane_send: recipient-copy-mode; payload typed, Enter not pressed' "$SEND_ERR" || true)
assert_eq "the unsubmitted line names the reason" "1" "$r"
cap_reset
r=$(export DISPLAY_ANSWERS=$'0 0\n1 1'; run_send_rc "$CM_PAYLOAD" $(sent_frames "$CM_PAYLOAD") >/dev/null; count_events '"event": ?"send_unsubmitted".*"reason": ?"recipient-copy-mode"')
assert_eq "the Enter kept back is recorded as send_unsubmitted with the reason" "1" "$r"

r=$(export DISPLAY_ANSWERS=$'1 0\n1'; run_send_rc "$CM_PAYLOAD" $(sent_frames "$CM_PAYLOAD"))
assert_eq "a cancel that leaves the pane in its mode: one cancel, no payload, definite refusal" "1 4" "$r"
r=$(grep -cF 'pane_send: recipient-mode-not-left; no payload or Enter was sent' "$SEND_ERR" || true)
assert_eq "the refusal names the mode that stayed" "1" "$r"
r=$(grep -cF "$CM_PAYLOAD" "$SENT_LOG" || true)
assert_eq "the payload was not typed" "0" "$r"

# Stacked modes: "#{pane_in_mode}" counts the modes on a pane, so a tree chooser
# opened over copy mode reads 2, and a cancel goes to the chooser, which takes
# none, so the count stays 2. Any count above 0 is a mode, so no key is typed.
r=$(export DISPLAY_ANSWERS=$'2 1'; run_send_rc "$CM_PAYLOAD" $(sent_frames "$CM_PAYLOAD"))
assert_eq "two stacked modes, a client attached: no key of any kind, definite refusal" "0 4" "$r"
r=$(grep -cF 'pane_send: recipient-copy-mode; no payload or Enter was sent' "$SEND_ERR" || true)
assert_eq "the stacked-mode refusal says that nothing was sent" "1" "$r"
r=$(export DISPLAY_ANSWERS=$'2 0\n2'; run_send_rc "$CM_PAYLOAD" $(sent_frames "$CM_PAYLOAD"))
assert_eq "two stacked modes, no client, still 2 after the cancel: one cancel, no payload, definite refusal" "1 4" "$r"
r=$(grep -cF 'pane_send: recipient-mode-not-left; no payload or Enter was sent' "$SEND_ERR" || true)
assert_eq "the stacked-mode refusal names the mode that stayed" "1" "$r"
r=$(grep -cF "$CM_PAYLOAD" "$SENT_LOG" || true)
assert_eq "two stacked modes: the payload was not typed" "0" "$r"
r=$(grep -cx 'Enter' "$SENT_LOG" || true)
assert_eq "two stacked modes: no Enter was pressed" "0" "$r"

# H5: the pane enters copy mode after the first Enter did not clear the box. The
# looks read "0 0" before typing and before the first Enter, "1 1" before the retry.
cap_reset
r=$(export DISPLAY_ANSWERS=$'0 0\n0 0\n1 1'; run_send_rc '/claudna:session resume --auto' $(stuck_then_gone "$FIXTURES/input-stuck-literal.txt"))
assert_eq "copy mode before a retry Enter: the first Enter only, no submit (rc 3)" "2 3" "$r"
r=$(grep -cx 'Enter' "$SENT_LOG" || true)
assert_eq "copy mode before a retry Enter: exactly one Enter was sent" "1" "$r"
r=$(grep -cF 'pane_send: recipient-copy-mode; payload typed, Enter not pressed' "$SEND_ERR" || true)
assert_eq "copy mode before a retry Enter: the line names the reason" "1" "$r"
r=$(count_events '"event": ?"send_unsubmitted".*"reason": ?"recipient-copy-mode"')
assert_eq "copy mode before a retry Enter: one send_unsubmitted with the reason" "1" "$r"
r=$(count_events '"event": ?"send_retry"')
assert_eq "copy mode before a retry Enter: no send_retry event" "0" "$r"

# H6: the box never drew, then drew empty; the pane is in copy mode when the one
# resend is due. The looks read "0 0" before typing, "1 1" before the resend.
cap_reset
r=$(export DISPLAY_ANSWERS=$'0 0\n1 1'; run_send_rc 'LOSTPAYLOAD860' \
    $(rep "$PANE_READY_TICKS" "$FIXTURES/predraw-empty.txt") "$FIXTURES/idle-prompt.txt")
assert_eq "copy mode before the resend: no resend and no Enter, not submitted (rc 3)" "1 3" "$r"
r=$(grep -c '^LOSTPAYLOAD860$' "$SENT_LOG" || true)
assert_eq "copy mode before the resend: the payload was typed once only" "1" "$r"
r=$(grep -cx 'Enter' "$SENT_LOG" || true)
assert_eq "copy mode before the resend: no Enter was pressed" "0" "$r"
r=$(count_events '"event": ?"send_blind_recovered"')
assert_eq "copy mode before the resend: no send_blind_recovered event" "0" "$r"

echo "=== a send that cannot read the screen looks once more, then types nothing ==="
# Text may stand in the box, or a menu may be open, so a send types only after a
# look that could read the screen. A look that fails is taken once more after one
# tick; when that one fails too, nothing is typed, whoever sends.
#
# sent <text> <fixture...> -> "<send-keys calls> <rc> [<reason>]"; before_typing N
# -> the last N things done before the typing, or before the end without one.
sent() { run_send_rc "$@" > "$TMPD/sent"; printf '%s [%s]\n' "$(cat "$TMPD/sent")" "${_PANE_SEND_WHY-unset}"; }
before_typing() { sed '/^send:text$/,$d' "$ORDER_LOG" | sed 's/^\(capture:[a-z]*\):.*/\1/' | tail -"$1" | tr '\n' ' '; }
said() { grep '^pane_send:' "$SEND_ERR" || true; }
misses() { count_events '"event": ?"send_miss".*"reason": ?"recipient-unreadable"'; }
UNREAD='pane_send: recipient-unreadable; no payload or Enter was sent'
FREE=$(sent_frames 'NEW PAYLOAD')
cap_reset
r=$(FAIL_LOCKED_CAPTURE=1 sent 'NEW PAYLOAD' $FREE); assert_eq "one look fails: typed and submitted" "2 0 []" "$r"
assert_eq "...one tick, then the look that counts" "capture:failed sleep:0.2 capture:drawn display " "$(before_typing 4)"
r=$(FAIL_LOCKED_CAPTURE=2 sent 'NEW PAYLOAD' $FREE); assert_eq "two looks fail: no keystroke, and it says why" "0 4 [recipient-unreadable]" "$r"
assert_eq "...nothing is asked after them" "capture:failed sleep:0.2 capture:failed " "$(before_typing 3)"
assert_eq "...the line says that nothing was sent" "$UNREAD" "$(said)"
r=$(DISPLAY_ANSWERS=$'x\n0 0' sent 'NEW PAYLOAD' $FREE); assert_eq "one mode look fails: typed and submitted" "2 0 []" "$r"
assert_eq "...one tick between the two" "display sleep:0.2 display " "$(before_typing 3)"
r=$(DISPLAY_ANSWERS=$'x\nx' sent 'NEW PAYLOAD' $FREE); assert_eq "two mode looks fail: refused the same way" "0 4 [recipient-unreadable]" "$r"
assert_eq "...with the same line" "$UNREAD" "$(said)"
assert_eq "each of the two refusals is recorded as a send_miss" "2" "$(misses)"
# An idle-only sender keeps its own record of a send it did not make.
r=$(PANE_SEND_IDLE_ONLY=1 FAIL_LOCKED_CAPTURE=2 sent 'NEW PAYLOAD' $FREE)
assert_eq "idle-only, two looks fail: refused, and no send_miss" "0 4 [recipient-unreadable] 2" "$r $(misses)"
# A tmux that cannot print attributes is no pane that cannot be read.
r=$(NO_ATTRIBUTES=1 sent 'NEW PAYLOAD' $FREE); assert_eq "no attributes: typed and submitted" "2 0 []" "$r"
assert_eq "...after one look, with no tick" "capture:drawn display " "$(before_typing 9 | sed 's/^\(capture:drawn \)*/capture:drawn /')"

echo "=== a refused send says why, and no other send does ==="
# _PANE_SEND_WHY is for the caller of a refused send, which need not look again.
r=$(PANE_SEND_IDLE_ONLY=1 sent 'NEW PAYLOAD' "$FIXTURES/hooks-running-turn.txt"); assert_eq "busy" "0 4 [recipient-busy]" "$r"
r=$(sent 'NEW PAYLOAD' "$FIXTURES/first-use-security-notes.txt"); assert_eq "first use" "0 4 [recipient-first-use]" "$r"
r=$(sent 'NEW PAYLOAD' "$FIXTURES/input-stuck-literal.txt"); assert_eq "held" "0 4 [recipient-input-held]" "$r"
r=$(DISPLAY_ANSWERS=$'x\n1 1' sent 'NEW PAYLOAD' $FREE); assert_eq "copy mode, seen by the second look" "0 4 [recipient-copy-mode]" "$r"
r=$(DISPLAY_ANSWERS=$'1 0\n1' sent 'NEW PAYLOAD' $FREE); assert_eq "a mode that stays" "1 4 [recipient-mode-not-left]" "$r"
mkdir -p "$CLAUDLOBBY_ROOT/state/stop-requests"; echo '{}' > "$CLAUDLOBBY_ROOT/state/stop-requests/sock.json"
r=$(sent 'NEW PAYLOAD' $FREE); assert_eq "stopping" "0 4 [recipient-stopping]" "$r"
rm "$CLAUDLOBBY_ROOT/state/stop-requests/sock.json"
r=$(sent 'NEW PAYLOAD' "$FIXTURES/menu-option.txt"; DISPLAY_ANSWERS=$'0 0\nx' sent 'NEW PAYLOAD' $FREE)
assert_eq "a menu, then a send that is typed and not submitted: no reason is left" $'0 4 [recipient-menu-open]\n1 3 []' "$r"

echo "=== a start whose screen cannot be read looks again, then goes on without its prompt ==="
# start <fixture...> -> "<send-keys calls> <rc>", then what the start's alert will
# name, then its log, then whether it looked for a first-use screen: only a send
# that met one says so. waits -> how often it waited a second to look again.
waits() { grep -c '^sleep:1$' "$ORDER_LOG" || true; }
start() {
    local log="$TMPD/started.log"
    : > "$log"; rm -f "$TMPD/asked"; _send_prep "$@"
    ( ts_iso() { printf t; }; first_use_note() { : > "$TMPD/asked"; return 1; }
      rc=0; _startup_send "$TMPD" sock "$SYNTH_ID" "$log" "$PANE_READY_TICKS" startup STARTUP 'NEW PAYLOAD' 2>/dev/null || rc=$?
      printf '%s %s\n' "$(wc -l < "$SENT_LOG" | tr -d ' ')" "$rc"
      [ -z "$_START_UNREAD" ] || printf 'alert: %s\n' "$_START_UNREAD" )
    cat "$log"; [ ! -e "$TMPD/asked" ] || echo asked
}
HELD_LINE='t STARTUP — NOT SENT: the input box already held text, or a menu held the screen; no payload or Enter was sent'
r=$(FAIL_LOCKED_CAPTURE=2 start "$HINT" "$HINT" $FREE)
assert_eq "two looks fail, the next is good: the prompt is typed and submitted" "2 0" "$r"
assert_eq "...after one wait" "1" "$(waits)"
r=$(DISPLAY_ANSWERS=$'x\nx' start "$HINT" "$HINT" $FREE)
assert_eq "two mode looks fail, the next is good: the same" "2 0 1" "$r $(waits)"
r=$(FAIL_LOCKED_CAPTURE=99 start "$HINT")
assert_eq "every send finds it unreadable: nothing is typed, the log says so, and the start goes on" \
    $'0 0\nalert: its startup prompt\nt STARTUP — NOT SENT: the screen could not be read; nothing was typed' "$r"
assert_eq "...after ten waits" "10" "$(waits)"
r=$(start $(rep "$PANE_READY_TICKS" "$FIXTURES/predraw-empty.txt") | head -1)
assert_eq "a blank screen is a good look: the prompt is typed" "1 0" "$r"
r=$(start "$FIXTURES/input-stuck-literal.txt"); assert_eq "a held box: the start goes on, as before" $'0 0\n'"$HELD_LINE" "$r"
r=$(start "$FIXTURES/first-use-security-notes.txt"); assert_eq "a first-use screen: its note is asked for" $'0 0\n'"$HELD_LINE"$'\nasked' "$r"
unset -f sent before_typing said misses start waits

echo "=== $PASS/$TOTAL passed, $FAIL failed ==="
[ "$FAIL" -eq 0 ]
