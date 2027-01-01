#!/usr/bin/env bash
# tests/test_pane_send_box.sh — verified-send helper tests (#763): whether the
# box holds the message, read from the screen, when the Enter goes, and when it
# goes again
#
# Hermetic. tests/pane_send_setup.sh stubs the pane behind lib-common.sh, holds
# the frames both suites use (input-placeholder-hint.txt is the empty box), sends
# events through plane-emit.sh to a folder of its own, and says what the other
# suite has.
#
# RUN IT UNDER `/bin/bash` on macOS (bash 3.2), the shell of the fleet's own doors:
# `/bin/bash tests/test_pane_send_box.sh`.
set -euo pipefail

# shellcheck source=pane_send_setup.sh
. "$(dirname "${BASH_SOURCE[0]}")/pane_send_setup.sh"

# The same last-byte and paste checks as the CLI. A NUL separates the
# capture and payload on stdin. Neither can contain NUL in a shell variable.
_pane_payload_draw() {
    printf '%s\0%s' "$1" "$2" | python3 -I -S "$_LIB_COMMON_DIR/../standalone/pane_state.py" "$3"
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
r=$(_pane_payload_draw "$(cat "$paste")" "$big" draw)
assert_eq "paste-framed: the placeholder counts as the payload shown" "shown" "$r"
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
r=$([ "$(_pane_payload_draw "$(cat "$TALL")" "$tall_payload" draw)" = shown ] && echo yes || echo no)
assert_eq "fixture: the tall frame shows the payload's end above its rule" "yes" "$r"
r=$([ "$(_pane_payload_draw "$(cat "$PARTIAL")" "$tall_payload" draw)" = shown ] && echo yes || echo no)
assert_eq "fixture: the partial frame does not" "no" "$r"
r=$([ "$(_pane_payload_draw "$(cat "$HINT")" "$tall_payload" draw)" = shown ] && echo yes || echo no)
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
r=$([ "$(pane_input_state "$(cat "$TALL")")" = held ] && echo yes || echo no)
assert_eq "fixture: a tall box holding text reads as held" "yes" "$r"
r=$([ "$(pane_input_state "$(cat "$HINT")")" = held ] && echo yes || echo no)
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
    r=$([ "$(pane_input_state "$(cat "$TMPD/$f")")" = held ] && echo yes || echo no)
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
    r=$([ "$(_pane_payload_draw "$(cat "$TMPD/fold.txt")" "$folded" draw)" = shown ] && echo yes || echo no)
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
r=$([ "$(_pane_payload_draw "$(cat "$TMPD/fold.txt")" "$folded" draw)" = shown ] && echo yes || echo no)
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

echo "=== $PASS/$TOTAL passed, $FAIL failed ==="
[ "$FAIL" -eq 0 ]
