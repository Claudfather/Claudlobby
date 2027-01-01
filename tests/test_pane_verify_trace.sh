#!/usr/bin/env bash
# tests/test_pane_verify_trace.sh — per-tick verify instrumentation (#1236).
#
# INSTRUMENT ONLY. pane_send_verified reproduces the strand at ~1-in-3 under
# load but does not explain it: we know the verify loop exits clean on the first
# tick where pane_holds_unsubmitted returns false, and we do NOT know why the
# predicate returned false. Three candidates, none eliminated: render lag at
# tick 1, the visible match length floor, chrome the NBSP stripper misses.
#
# These tests pin two things. First, that the trace records enough per tick to
# TELL THOSE THREE APART. Second, and load-bearing given the hazard that
# instrumenting a race can move it, that the trace changes NOTHING about the
# decisions and costs nothing when it is off.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_DIR="$SCRIPT_DIR/../claudlobby/_runtime_scripts"
FIXTURES="$SCRIPT_DIR/fixtures/pane-states"
PASS=0; FAIL=0; TOTAL=0

assert_eq() {
    TOTAL=$((TOTAL + 1))
    local desc="$1" expected="$2" actual="$3"
    if [ "$expected" = "$actual" ]; then echo "  PASS: $desc"; PASS=$((PASS + 1));
    else echo "  FAIL: $desc (expected '$expected', got '$actual')"; FAIL=$((FAIL + 1)); fi
}

export PANE_SEND_SETTLE_S=0 PANE_SEND_VERIFY_TICKS=2
export PANE_READY_POLL_S=0.02 PANE_READY_TICKS=6 PANE_RECOVER_TICKS=2
# The wait for the box to show the payload before the Enter (#1236; 10s in
# production). A traced send needs a frame that shows its payload before the
# verify ticks it records, or its Enter is withheld and there is nothing to trace.
export PANE_SEND_SHOWN_TICKS=2
export _PANE_VERIFY_POLL_S=0

# shellcheck source=../claudlobby/_runtime_scripts/lib-common.sh
. "$LIB_DIR/lib-common.sh"

TMPD=$(mktemp -d); trap 'rm -rf "$TMPD"' EXIT
SENT_LOG="$TMPD/sent.log"; PANE_SCRIPT="$TMPD/panes"
export BOT_DIR="$TMPD/synth-bot" BOT_ID="synthetic.traceprobe"
export CLAUDLOBBY_ROOT="$TMPD/synth-root"
mkdir -p "$BOT_DIR/data"
TYPED="$TMPD/typed.txt"; printf '%s\n' "> hello world payload" > "$TYPED"

bot_tmux() {
    shift
    case "${1:-}" in
        # #3301: the copy-mode look (pane_in_mode, session_attached): in no mode.
        display-message) case "${*: -1}" in '#{pane_in_mode}') echo 0 ;; *) echo "0 0" ;; esac ;;
        send-keys) shift 3; printf '%s\n' "$*" >> "$SENT_LOG" ;;
        capture-pane)
            local remaining fixture
            # Readiness reads plain text. The final check before typing asks for
            # attributes first and can then fall back to the same plain frame.
            if [ "${*: -1}" = -e ] && [ ! -s "$SENT_LOG" ]; then : > "$TMPD/preflight"; fi
            # The pre-write look observes the last readiness frame. Future
            # frames describe the authored payload after send-keys, not input
            # that existed before it. Keep this snapshot across subshells.
            if [ -e "$TMPD/preflight" ] &&
                [ ! -s "$SENT_LOG" ] && [ -s "$TMPD/last-ready" ]; then
                fixture=$(cat "$TMPD/last-ready")
                cat "$fixture"; return 0
            fi
            remaining=$(cat "$PANE_SCRIPT")
            fixture=$(printf '%s\n' "$remaining" | head -1)
            printf '%s\n' "$remaining" | tail -n +2 > "$PANE_SCRIPT.tmp"
            [ -s "$PANE_SCRIPT.tmp" ] && mv "$PANE_SCRIPT.tmp" "$PANE_SCRIPT" || rm -f "$PANE_SCRIPT.tmp"
            printf '%s' "$fixture" > "$TMPD/last-ready"
            cat "$fixture"
            ;;
        *) return 0 ;;
    esac
}

# The Python writer runs the same fake tmux in a child process.
export SENT_LOG TMPD PANE_SCRIPT
_TMUX_BIN="$TMPD/tmux"
{
    echo '#!/bin/bash'
    declare -f bot_tmux
    echo '[ "$1" = -L ] || exit 2'
    echo 'shift; bot_tmux "$@"'
} > "$_TMUX_BIN"
chmod 700 "$_TMUX_BIN"

echo "== trace is off by default =="
rm -f "$TMPD/last-ready" "$TMPD/preflight"; : > "$SENT_LOG"; printf '%s\n' "$FIXTURES/input-placeholder-hint.txt" "$TYPED" "$FIXTURES/input-clean-submit.txt" > "$PANE_SCRIPT"
unset PANE_VERIFY_TRACE
pane_send_verified sock sess "hello world payload" >/dev/null 2>&1 || true
assert_eq "nothing is written when the knob is unset" "0" "$(find "$TMPD" -name 'tick-*.pane' | wc -l | tr -d ' ')"

echo "== decisions are identical with the trace on =="
# The payload the frame really holds, so both runs reach the verify and its
# retry: text, Enter and the retry Enter, the trace on or off. Two Enters in
# all: the bound is not under test here, only that the trace changes nothing.
export PANE_SEND_ENTER_TRIES=2
rm -f "$TMPD/last-ready" "$TMPD/preflight"; : > "$SENT_LOG"; printf '%s\n' "$FIXTURES/input-placeholder-hint.txt" "$FIXTURES/input-stuck-literal.txt" > "$PANE_SCRIPT"
pane_send_verified sock sess "/claudna:session resume --auto" >/dev/null 2>&1 || true
sends_off=$(wc -l < "$SENT_LOG" | tr -d ' ')
rm -f "$TMPD/last-ready" "$TMPD/preflight"; : > "$SENT_LOG"; printf '%s\n' "$FIXTURES/input-placeholder-hint.txt" "$FIXTURES/input-stuck-literal.txt" > "$PANE_SCRIPT"
export PANE_VERIFY_TRACE="$TMPD/trace1.jsonl"
pane_send_verified sock sess "/claudna:session resume --auto" >/dev/null 2>&1 || true
sends_on=$(wc -l < "$SENT_LOG" | tr -d ' ')
assert_eq "the send reached the verify and its retry" "3" "$sends_off"
assert_eq "the same keystrokes are sent with the trace on as off" "$sends_off" "$sends_on"
unset PANE_VERIFY_TRACE PANE_SEND_ENTER_TRIES

# Capture the raw tick under the same send conditions.
rm -f "$TMPD/last-ready" "$TMPD/preflight"; : > "$SENT_LOG"; printf '%s\n' "$FIXTURES/input-placeholder-hint.txt" "$TYPED" "$FIXTURES/input-clean-submit.txt" > "$PANE_SCRIPT"
TRACE_DIR="$TMPD/trace2"; export PANE_VERIFY_TRACE="$TRACE_DIR"
pane_send_verified sock sess "hello world payload" >/dev/null 2>&1 || true
unset PANE_VERIFY_TRACE
echo "== the hot path stores RAW frames, so the analysis really is offline =="
# The first design analysed inline and cost 202ms per tick against a 200ms poll
# -- it more than doubled the very interval under investigation. The tick must
# therefore write bytes and nothing else; if a tick file is ever anything but a
# byte-identical copy of the frame, the cost has crept back onto the hot path.
assert_eq "the first tick records its index and box" "$(printf '1\t%s' "$_PANE_BOX_DRAWN")" \
    "$(head -1 "$TRACE_DIR/ticks.tsv")"
assert_eq "the trace retains the probe for replay" "hello world payload" "$(cat "$TRACE_DIR/payload")"
first_pane=$(cat "$TRACE_DIR/tick-1.pane" 2>/dev/null || printf 'MISSING')
expected_pane=$(cat "$FIXTURES/input-clean-submit.txt")
assert_eq "tick-1.pane is the frame verbatim, not a derived record" \
    "$(printf '%s' "$expected_pane" | cksum)" "$(printf '%s' "$first_pane" | cksum)"
derived=no
if [[ "$first_pane" == *candidate* || "$first_pane" == *ge_floor* || "$first_pane" == *substr* ]]; then
    derived=yes
fi
assert_eq "the tick file holds no derived fields" "no" "$derived"

echo "== each candidate classifies distinctly =="
# no-region: pre-draw pane, no glyph at all -> the render-lag shape
printf 'starting up\nno box yet\n' > "$TMPD/predraw.txt"
assert_eq "a pane with no input box classifies no-region" "no-region" \
    "$(_pane_trace_candidate "$(cat "$TMPD/predraw.txt")" "hello world payload")"
# below-floor: a box holding fewer than 12 characters of payload
printf '%s\n' "> hel" > "$TMPD/short.txt"
assert_eq "a box below the 12-char floor classifies below-floor" "below-floor" \
    "$(_pane_trace_candidate "$(cat "$TMPD/short.txt")" "hello world payload")"
# empty-box: a drawn box with nothing after the glyph. Split from below-floor
# on purpose -- this is render-lag-or-submitted, NOT the floor candidate.
printf '%s\n' "> " > "$TMPD/empty.txt"
assert_eq "a drawn but empty box classifies empty-box" "empty-box" \
    "$(_pane_trace_candidate "$(cat "$TMPD/empty.txt")" "hello world payload")"
# not-substring: a long line in the box that is not part of the payload
printf '%s\n' "> totally unrelated chrome text here" > "$TMPD/chrome.txt"
assert_eq "a long non-payload line classifies not-substring" "not-substring" \
    "$(_pane_trace_candidate "$(cat "$TMPD/chrome.txt")" "hello world payload")"
# held: the payload really is there
printf '%s\n' "> hello world payload" > "$TMPD/held.txt"
assert_eq "a box holding the payload classifies held" "held" \
    "$(_pane_trace_candidate "$(cat "$TMPD/held.txt")" "hello world payload")"

echo "== pending payloads across the captured panes =="
# Both callers now share one reader. Use the original fixture outcomes as
# the control. A collapsed paste hides the text, so any probe matches it.
mismatch=0; checked=0
for fx in "$FIXTURES"/*.txt; do
    pane=$(cat "$fx")
    for payload in "hello world payload" "/claudna:session resume --auto" "short"; do
        checked=$((checked + 1))
        case "${fx##*/}:$payload" in
            input-stuck-collapsed-paste.txt:*|'input-stuck-literal.txt:/claudna:session resume --auto') want=0 ;;
            *) want=1 ;;
        esac
        rc=0
        pane_holds_unsubmitted "$pane" "$payload" || rc=$?
        if [ "$rc" -ne "$want" ]; then
            mismatch=$((mismatch + 1))
            echo "    ${fx##*/} / $payload: expected rc=$want, got $rc"
        fi
    done
done
assert_eq "pending verdict matches the control on all $checked pane/payload pairs" "0" "$mismatch"
# A box taller than the pane has no prompt line in view (#2669): its payload's
# end right above the rule is held, as pane_holds_unsubmitted reads it.
printf '%s\n' "  line two of a tall payload" "  TALL2669 END" "$(printf '\342\224\200%.0s' 1 2 3 4 5 6 7 8)" "  footer" > "$TMPD/tall.txt"
assert_eq "a tall box showing the payload's end above its rule classifies held" "held" \
    "$(_pane_trace_candidate "$(cat "$TMPD/tall.txt")" "line one"$'\n'"line two of a tall payload"$'\n'"TALL2669 END")"
assert_eq "...and one showing another payload's end does not" "no-region" \
    "$(_pane_trace_candidate "$(cat "$TMPD/tall.txt")" "some other payload")"
# A paste placeholder broken over two rows, and one that ends a tall box (#3309).
printf '%s\n' "> line one[Pasted" "  text #1 +1 line]" > "$TMPD/fold-wrapped.txt"
printf '%s\n' "  line two of a tall payload[Pasted text #1 +1 line]" "$(printf '\342\224\200%.0s' 1 2 3 4 5 6 7 8)" "  footer" > "$TMPD/fold-tall.txt"
for f in fold-wrapped.txt fold-tall.txt; do
    pane=$(cat "$TMPD/$f"); payload="line one"$'\n'"line two of a tall payload"$'\n'"TALL2669 END"
    if pane_holds_unsubmitted "$pane" "$payload"; then real=held; else real=not-held; fi
    assert_eq "$f: held, for the trace and for the predicate" "held held" \
        "$(_pane_trace_candidate "$pane" "$payload") $real"
done
# An empty box holds nothing, whatever its hint or the line under it says. Text
# typed in the form of a hint is held.
rule=$(printf '\342\224\200%.0s' 1 2 3 4 5 6 7 8)
printf '%s\n' '> Try "fix the short tests"' "$rule" "  footer" > "$TMPD/hint.txt"
printf '%s\n' "> " "$rule" "  fix the short tests" > "$TMPD/under.txt"
while IFS='|' read -r f payload want; do
    pane=$(cat "$TMPD/$f")
    if pane_holds_unsubmitted "$pane" "$payload"; then real=held; else real=not-held; fi
    assert_eq "$f, $payload: $want, for the trace and for the predicate" "$want" \
        "$(_pane_trace_candidate "$pane" "$payload") $real"
done <<'EOF'
hint.txt|fix the short tests|empty-box not-held
under.txt|fix the short tests|empty-box not-held
hint.txt|Try "fix the short tests"|held held
EOF

echo
echo "TOTAL=$TOTAL PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ]
