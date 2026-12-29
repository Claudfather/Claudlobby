#!/usr/bin/env bash
# tests/test_pane_send_verified.sh — verified-send helper tests (#763): the waits
# before a send, the typing, when nothing is typed, and the start's send
#
# Hermetic. tests/pane_send_setup.sh stubs the pane behind lib-common.sh, holds
# the frames both suites use (input-placeholder-hint.txt is the empty box), sends
# events through plane-emit.sh to a folder of its own, and says what the other
# suite has.
#
# RUN IT UNDER `/bin/bash`. tests/test_sh_suites.py drives every suite through
# `shutil.which("bash")`, which is the right default for Linux; on macOS the
# fleet's own doors run under `/bin/bash`, which is 3.2, and that is the shell
# whose parameter expansion and locale behaviour the byte-splitter below
# depends on. `/bin/bash tests/test_pane_send_verified.sh`.
set -euo pipefail

# shellcheck source=pane_send_setup.sh
. "$(dirname "${BASH_SOURCE[0]}")/pane_send_setup.sh"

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
# Zero the capture first: this assertion counts an exact total.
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
