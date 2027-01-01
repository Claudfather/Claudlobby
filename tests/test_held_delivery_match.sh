#!/bin/bash
# held_delivery_match (#2105): may one repair Enter submit this held delivery?
#
# The messaging operation owner asks it before each of its at most two repair
# Enters, after a receipt wait found no receipt for the message. It answers text
# or chip only when the box shows this delivery by the checks in lib-common.sh's
# verdict list (an envelope at the start and this message's trailer, the only one,
# at the end; or one lone chip after an empty read before the send), in a pane
# where pane_is_busy sees no running turn and no menu is open. It refuses every
# other frame with a reason. The frames are built here in the layout of the captured fixtures
# (tests/fixtures/pane-states/input-held-cr.txt: a rule above and below the box,
# the glyph and its NBSP, wrapped lines indented), and asked under the suite's
# locale and under LC_ALL=C.
#
# Usage: bash tests/test_held_delivery_match.sh
#   Exit 0 = all pass, exit 1 = failures.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
FIXTURE_DIR="$SCRIPT_DIR/fixtures/pane-states"

# Exercise the same pure reader as both the sender and the later watchdog look.
held_delivery_match() {
    printf '%s' "$1" | python3 -I -S -c '
import sys
sys.path.insert(0, sys.argv[1])
from standalone.pane_state import held_delivery
verdict, match = held_delivery(sys.stdin.buffer.read().decode(), sys.argv[2], sys.argv[3])
print(verdict)
sys.exit(match is None)
' "$REPO_DIR/claudlobby" "$2" "$3"
}
set +e

passed=0
failed=0
total=0

MSG="msg_0123456789abcdef0123456789abcdef"
OTHER="msg_fedcba9876543210fedcba9876543210"
NBSP=$(printf '\302\240')
RULE="────────────────────────────────────────────────────────────"
STATUS="  ⏵⏵ auto mode on (shift+tab to cycle)"

# box <line>... -- a frame: earlier output, the rule, the box lines (the first
# behind the glyph, the rest indented as the TUI wraps them), the rule, status.
box() {
    local first="$1"; shift
    printf '%s\n' "● Done. The earlier turn's last line." "" "$RULE" "❯${NBSP}${first}"
    local l
    for l in "$@"; do printf '  %s\n' "$l"; done
    printf '%s\n' "$RULE" "$STATUS"
}

# What the owner read in the box just before its send (read_box), the
# predicate's third argument: empty unless a check says otherwise.
BEFORE=empty

# check <label> <expected rc> <expected verdict> <pane text>
check() {
    local label="$1" want_rc="$2" want="$3" pane="$4" loc got rc
    for loc in "" C; do
        total=$((total + 1))
        if [ -n "$loc" ]; then
            got=$(LC_ALL="$loc" held_delivery_match "$pane" "$MSG" "$BEFORE"); rc=$?
        else
            got=$(held_delivery_match "$pane" "$MSG" "$BEFORE"); rc=$?
        fi
        if [ "$rc" = "$want_rc" ] && [ "$got" = "$want" ]; then
            passed=$((passed + 1))
            printf "  PASS  %-52s %s rc=%s%s\n" "$label" "$got" "$rc" "${loc:+ [LC_ALL=$loc]}"
        else
            failed=$((failed + 1))
            printf "  FAIL  %-52s got '%s' rc=%s, expected '%s' rc=%s%s\n" \
                "$label" "$got" "$rc" "$want" "$want_rc" "${loc:+ [LC_ALL=$loc]}"
        fi
    done
}

ENVELOPE="[Claudlobby ordinary message] Message: $MSG From: bot:f/dara To: bot:f/otis Kind: chat"
TRAILER="⟦plane:${MSG}⟧"

echo "=== held_delivery_match (#2105) ==="

# --- may submit -------------------------------------------------------------------
check "text: this delivery, wrapped, its trailer last" 0 text \
    "$(box "$ENVELOPE The body goes on past the box's" "width and wraps onto a second line." "$TRAILER")"
check "text: an assignment delivery's envelope" 0 text \
    "$(box "[Claudlobby assignment delivery] Task: wi_0 Assignment: asg_0 Message: $MSG" "Fix it." "$TRAILER")"
check "chip: one paste chip, +1 line (the trailer's)" 0 chip "$(box "[Pasted text #1 +1 lines]")"
check "chip: one paste chip, +2 lines (a swallowed Enter's CR)" 0 chip "$(box "[Pasted text #3 +2 lines]")"
check "chip: \"+1 line\", as Claude Code writes one" 0 chip "$(box "[Pasted text #1 +1 line]")"
check "chip: broken over two rows (#3309)" 0 chip "$(box "[Pasted" "text #3 +1 line]")"

# --- a turn is running, or no message is held ------------------------------------
busy_frame="$(printf '%s\n' "✻ Cogitating… (12s · esc to interrupt)")
$(box "$ENVELOPE body" "$TRAILER")"
check "busy: a turn is running, the delivery queued" 1 busy "$busy_frame"
check "not-held: an empty box" 1 not-held "$(box "")"
check "not-held: a menu, where an Enter would choose" 1 not-held "$(tail -10 "$FIXTURE_DIR/menu-option.txt")"
check "not-held: the queued-message hint" 1 not-held "$(tail -10 "$FIXTURE_DIR/input-queued-hint.txt")"
check "not-held: Esc to cancel under the box" 1 not-held \
    "$(box "$ENVELOPE body" "$TRAILER"; printf '%s\n' "  Enter to confirm · Esc to cancel")"

# A new-send refusal calls these frames held, safely refusing to append. Repair
# must instead veto any exit words, even when the footer shape is ambiguous.
for footer in 'Esc to cancel · Tab to amend' 'Enter to select · Esc to cancel' 'Esc to go back · Tab to amend'; do
    check "not-held: ambiguous repair footer $footer" 1 not-held \
        "$(box "$ENVELOPE body" "$TRAILER"; printf '%s\n' "  $footer")"
done
check "not-held: exit footer without a separating rule" 1 not-held \
    "$(printf '%s\n' "❯${NBSP}${ENVELOPE} body" '  Esc to cancel' "  $TRAILER")"
check "not-held: authored exit words cannot license repair Enter" 1 not-held \
    "$(box "$ENVELOPE Esc to cancel is literal body text" "$TRAILER")"

# --- the box holds something else, or more than this message ---------------------
check "not-shown: another message's delivery" 1 not-shown \
    "$(box "[Claudlobby ordinary message] Message: $OTHER body" "⟦plane:${OTHER}⟧")"
check "not-shown: someone's typed text" 1 not-shown "$(box "let me check the logs first")"
check "glued: text before this message's envelope" 1 glued \
    "$(box "notes I was typing $ENVELOPE body" "$TRAILER")"
check "glued: another delivery glued ahead of this one" 1 glued \
    "$(box "[Claudlobby ordinary message] Message: $OTHER first" "⟦plane:${OTHER}⟧" "$ENVELOPE second" "$TRAILER")"
check "chips: two paste chips" 1 chips "$(box "[Pasted text #1 +2 lines][Pasted text #2 +1 lines]")"
check "chips: a chip beside typed text" 1 chips "$(box "and also [Pasted text #2 +1 lines]")"
check "chip-lines: a chip with no newline (not a tracked wire)" 1 chip-lines "$(box "[Pasted text #4]")"
check "chip-lines: a chip with +3 lines" 1 chip-lines "$(box "[Pasted text #5 +3 lines]")"

# check_before <before> <label> <expected rc> <expected verdict> <pane text>
check_before() {
    local saved="$BEFORE"
    BEFORE="$1"; shift
    check "$@"
    BEFORE="$saved"
}

# --- #2105 review (vera, pullrequestreview-5399643896) ---------------------------

# The blocker's positive control: live frames of claude 2.1.285. A running turn
# draws its activity line and, mostly, no interrupt hint.
live_busy="$(sed "s#set +H; \[BOTCOMMAND\] mgr | task | CAPQ1:#$ENVELOPE#" "$FIXTURE_DIR/input-typed-busy.txt")"
check "busy: a turn runs with the delivery in the box and no interrupt hint (live frame)" 1 busy "$live_busy"
finished="$(printf '%s\n' '' '✻ Sautéed for 12s · done 9:59 PM' '' "$RULE" "❯${NBSP}" "$RULE" '' "$STATUS")"
check "not-held: a finished turn's summary line, empty box (live shape)" 1 not-held "$finished"

# Item 1: an earlier delivery cut off before its trailer, glued ahead of this one.
check "glued: a second envelope heading in the box" 1 glued "$(box "$ENVELOPE first, cut short" "$ENVELOPE second" "$TRAILER")"

# Option (c): a chip carries no message id, so it is this send's only when the
# box was empty just before the send. The text branch's trailer needs no read.
check_before held "chip-unproven: the box held text before the send" 1 chip-unproven "$(box "[Pasted text #3 +2 lines]")"
check_before unknown "chip-unproven: the box could not be read before the send" 1 chip-unproven "$(box "[Pasted text #3 +2 lines]")"
check_before "" "chip-unproven: no read of the box before the send" 1 chip-unproven "$(box "[Pasted text #3 +2 lines]")"
check_before held "text: the trailer names the message, whatever the box held" 0 text "$(box "$ENVELOPE body" "$TRAILER")"

# --- the box starts at the line whose glyph sits at column 0 (#3041) -------------
# A '>' or a quoted glyph that the wrap puts at the start of a row is not the
# box's first line (see pane_state._held_box).
check "text: a quoted '>' line the wrap puts at a row's start" 0 text \
    "$(box "$ENVELOPE Part 5 of 5. Your rule, quoted:" "> a pinned note is evidence, so nothing else is written into it." "$TRAILER")"
check "text: a quoted prompt glyph the wrap puts at a row's start" 0 text \
    "$(box "$ENVELOPE The prompt line read:" "❯ a pinned note is evidence." "$TRAILER")"
check "text: redirects and a diff line at the starts of rows" 0 text \
    "$(box "$ENVELOPE Run the check" "> run.out 2> run.err, then read" "> the RESULT line. A diff hunk:" "> old line, < new line." "$TRAILER")"
check "glued: text before the envelope, a '>' row under it" 1 glued \
    "$(box "notes I was typing $ENVELOPE quoted:" "> a pinned note" "$TRAILER")"
check "glued: another delivery ahead of this one, a '>' row between" 1 glued \
    "$(box "[Claudlobby ordinary message] Message: $OTHER first" "> quoted" "⟦plane:${OTHER}⟧" "$ENVELOPE second" "$TRAILER")"

# Frames whose pointer is indented read as before: the captured menus and
# slash-command pickers, and a menu drawn under a box that holds this delivery,
# where the box's glyph at column 0 sits above the menu's indented pointer.
check "not-held: the captured menu, its pointer indented" 1 not-held "$(cat "$FIXTURE_DIR/menu-option.txt")"
check "not-held: the captured usage-limit menu, a prompt line above it" 1 not-held "$(cat "$FIXTURE_DIR/usage-limit-menu.txt")"
check "not-shown: the captured slash-command picker" 1 not-shown "$(cat "$FIXTURE_DIR/compact-typed.txt")"
check "not-shown: the captured picker before a compaction" 1 not-shown "$(cat "$FIXTURE_DIR/compact-at-pre-compact.txt")"
check "not-held: a menu's indented pointer under this delivery" 1 not-held \
    "$(box "$ENVELOPE body" "$TRAILER"; printf '%s\n' "" "  ❯ 1. Yes, try it" "    2. Not now" "" "  Enter to confirm · Esc to cancel")"

# --- a box taller than the pane: its top border reads "↑ N more" (#3041) ----------
# The border replaces the box's first rows, the glyph line among them; the rows in
# view are the tail of the message, indented. tail needs this message's trailer as
# the only one, at the end, no envelope heading or chip in view, and an empty read
# before the send, the same rule as for a chip.
MARK="─── ↑ 22 more ──────────────────────────── NAME-20261126-1600 ─"
FOOT="  ⏵⏵ auto mode on · 3 shells"

# marked <row>... -- an idle frame: earlier output, the border, the rows in view
# (indented), the rule, a blank row, the footer.
marked() {
    printf '%s\n' "● Done. The earlier turn's last line." "" "$MARK"
    local l
    for l in "$@"; do printf '  %s\n' "$l"; done
    printf '%s\n' "$RULE" "" "$FOOT"
}

tail_frame="$(marked "xxxx xxxx xx xxx. xxxxx xx xxxx" "the rest of the message $TRAILER")"
check "tail: the rows in view end with this message's trailer" 0 tail "$tail_frame"
check_before held "tail-unproven: the box held text before the send" 1 tail-unproven "$tail_frame"
check_before unknown "tail-unproven: the box could not be read before the send" 1 tail-unproven "$tail_frame"
check_before "" "tail-unproven: no read of the box before the send" 1 tail-unproven "$tail_frame"
check "tail: an empty prompt line in the transcript above the border" 0 tail \
    "$(printf '%s\n' "❯${NBSP}" ""; marked "xxxx" "end $TRAILER")"
check "tail: an earlier prompt in the transcript above the border" 0 tail \
    "$(printf '%s\n' "❯ an earlier prompt" ""; marked "xxxx" "end $TRAILER")"
check "tail: a quoted '>' row in view" 0 tail "$(marked "> a quoted row" "end $TRAILER")"

check "chips: frame A, a chip broken across the last two rows" 1 chips \
    "$(marked "xxxxxxx xxxx xxxxx'x xxx xxxxxxxxx xxx xxxx xxxx.xx. - xx: xxxx \"xxxxxxx.\"" \
        "xx xxx xxxxxx xxx xxx xxxxxxx.xx xxxx xx xxx xxxxxxx. xxxx xxxx[Pasted text" "#474 +1 lines]")"
check "chips: frame B, a notice row above the border, the chip after a dash" 1 chips \
    "$(printf '%s\n' "  xxx'xx xxxx xx% xx xxxx xxxxxx xxxxx · xxxxxx xxx xx, xxx (xxxxxxx/xxx_xxxx…" "$MARK" \
        "  xxxxxxx-xxxxxx-xxxx-xxxx.xxxx xxxx" "  xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx - [Pasted" "  text #485 +1 lines]" \
        "$RULE" "" "$FOOT")"
check "not-shown: the box's last rows are out of view too (↓ N more)" 1 not-shown \
    "$(printf '%s\n' "● Done." "" "─── ↑ 5 more · ↓ 3 more ──────── NAME-20261126-1600 ─" "  xx $TRAILER" "$RULE" "" "$FOOT")"
check "glued: another message's trailer in view" 1 glued "$(marked "xx ⟦plane:${OTHER}⟧" "end $TRAILER")"
check "glued: an envelope heading in view" 1 glued "$(marked "[Claudlobby ordinary message] xx" "end $TRAILER")"
check "glued: text after this message's trailer" 1 glued "$(marked "end $TRAILER" "after")"
check "text: an old border in the transcript above a normal box" 0 text \
    "$(printf '%s\n' "$MARK" "  an old row" "$RULE" ""; box "$ENVELOPE body" "$TRAILER")"

echo ""
echo "=== $passed/$total passed ==="
[ "$failed" -eq 0 ]
