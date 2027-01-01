#!/usr/bin/env bash
# tests/test_boot_capture.sh — the boot-capture recorder contract (#1265).
#
# What is under test is the property a single-pass recorder cannot have: that a
# bot is recorded at its FIRST OBSERVATION, so the perishable facts survive the
# keepalive restart that rewrites them ~60s later. Everything else here exists
# to stop that property being true by accident.
#
# Real tmux sessions on isolated sockets, real composed units carrying real
# rungs, a real scratch CLAUDLOBBY_ROOT. Only the boot instant is injected,
# because a reboot cannot be staged.
#
# Hermetic: scratch root, private tmux sockets, plane emission disabled — it can
# neither read the real estate nor be perturbed by one.
#
# Standalone bash (also driven by tests/test_boot_capture.py so CI collects it);
# runs under macOS /bin/bash (3.2).
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BC="$SCRIPT_DIR/../claudlobby/_runtime_scripts/boot-capture.sh"
LIBC="$SCRIPT_DIR/../claudlobby/_runtime_scripts/lib-common.sh"
PASS=0; FAIL=0; TOTAL=0
SOCKETS=""

assert_eq() {
    TOTAL=$((TOTAL + 1)); local d="$1" e="$2" a="$3"
    if [ "$e" = "$a" ]; then echo "  PASS: $d"; PASS=$((PASS + 1))
    else echo "  FAIL: $d (expected '$e', got '$a')"; FAIL=$((FAIL + 1)); fi
}
assert_contains() {
    TOTAL=$((TOTAL + 1)); local d="$1" n="$2" h="$3"
    case "$h" in *"$n"*) echo "  PASS: $d"; PASS=$((PASS + 1)) ;;
                 *) echo "  FAIL: $d (missing '$n')"; echo "    got: $h"
                    FAIL=$((FAIL + 1)) ;; esac
}
assert_absent() {
    TOTAL=$((TOTAL + 1)); local d="$1" n="$2" h="$3"
    case "$h" in *"$n"*) echo "  FAIL: $d (unexpected '$n')"; FAIL=$((FAIL + 1)) ;;
                 *) echo "  PASS: $d"; PASS=$((PASS + 1)) ;; esac
}

TMP="$(mktemp -d "${TMPDIR:-/tmp}/bccap.XXXXXX")" || exit 3
# Sockets get their OWN short-path dir, reaped in cleanup below. Two constraints
# that pull in opposite directions:
#
#   REAP — tmux defaults to /tmp/tmux-<uid>/, where kill-server leaves the file
#   behind, so repeated runs litter a directory several fleet tools enumerate to
#   find bots: a growing false-positive surface. Reap as a first-class verb, the
#   coldstart-harness.sh convention.
#
#   LENGTH — but this must NOT live under $TMP. An AF_UNIX path is capped near
#   104 bytes, and test_sh_suites.py runs every bash suite with TMPDIR set to a
#   pytest tmp_path; nesting the sockets under that blows the cap, every
#   new-session fails silently, and the harness reports bots that were never
#   captured. Measured: passes standalone (TMPDIR unset), fails under pytest.
#
# So: /tmp directly, which is also where tmux itself puts its sockets.
TMUX_TMPDIR="$(mktemp -d /tmp/bctmux.XXXXXX)" || exit 3
export TMUX_TMPDIR
cleanup() {
    for s in $SOCKETS; do tmux -L "$s" kill-server 2>/dev/null; done
    rm -rf "$TMP" "$TMUX_TMPDIR"
}
trap cleanup EXIT

# ── Fixture builders ────────────────────────────────────────────────────────
# A fleet whose bots carry a REAL composed unit with a REAL rung: the ladder end
# has to be read from these, never assumed, so the fixtures are what make a
# hardcoded stagger fail.
mkroot() {
    local root="$1"; shift
    mkdir -p "$root/local/testfleet/runtime/bots"
    { echo "fleet:"; echo "  name: testfleet"; echo "bots:"; } > "$root/local/testfleet/fleet.yaml"
    while [ $# -gt 0 ]; do
        local bot="${1%%:*}" rung="${1##*:}"; shift
        echo "  $bot:" >> "$root/local/testfleet/fleet.yaml"
        echo "    role: worker" >> "$root/local/testfleet/fleet.yaml"
        local d="$root/local/testfleet/runtime/bots/$bot"
        mkdir -p "$d/data"
        printf 'BOT_SERVICE=%s\nBOT_NAME=%s\nFLEET_NAME=testfleet\n' "bc-$$-$bot" "$bot" > "$d/bot.conf"
        if [ "$rung" != "none" ]; then
            { echo "[Service]"; echo "ExecStartPre=/bin/sleep $rung"; } > "$d/claudlobby.$bot.service"
        fi
    done
}
session_up() {   # session_up <root> <bot>
    local d="$1/local/testfleet/runtime/bots/$2" sock="bc-$$-$2"
    tmux -L "$sock" new-session -d -s "$2" 'sleep 300' 2>/dev/null
    SOCKETS="$SOCKETS $sock"
    touch "$d/data/.spawn"
}
tick() {         # tick <root> <boot_epoch> [bound_s]
    CLAUDLOBBY_ROOT="$1" CLAUDLOBBY_BOOT_EPOCH="$2" \
        BOOT_CAPTURE_BOUND_S="${3:-600}" PLANE_EMIT_DISABLED=1 \
        TMUX_TMPDIR="$TMUX_TMPDIR" \
        FLEET_NAME=ambient-should-not-leak bash "$BC" 2>&1
}
statedir() { printf '%s/runtime/_host/boot-capture/%s\n' "$1" "$2"; }

echo "== 1. first observation, and the overwrite it survives =="
R1="$TMP/r1"; mkroot "$R1" alpha:6 beta:21
B1=$(( $(date +%s) - 100 ))
session_up "$R1" alpha
tick "$R1" "$B1" > /dev/null
D1="$(statedir "$R1" "$B1")"
assert_eq "a bot with a session is captured" "alpha" "$(cut -f1 "$D1/observed.tsv" | tr '\n' ' ' | sed 's/ *$//')"
assert_eq "a bot with no session is NOT captured yet" "" "$(awk -F'\t' '$1=="beta"' "$D1/observed.tsv")"
assert_eq "the boot is not closed while a declared bot is unseen" "no" "$([ -f "$D1/closed" ] && echo yes || echo no)"
SPAWN_FIRST="$(awk -F'\t' '$1=="alpha"{print $4}' "$D1/observed.tsv")"
assert_eq "spawn_read_at is recorded beside the mtime" "1" \
    "$(awk -F'\t' '$1=="alpha" && $5 ~ /^[0-9]+$/ {print 1}' "$D1/observed.tsv")"

sleep 2
touch "$R1/local/testfleet/runtime/bots/alpha/data/.spawn"   # the keepalive restart
SPAWN_ONDISK="$(stat -c %Y "$R1/local/testfleet/runtime/bots/alpha/data/.spawn" 2>/dev/null \
                || stat -f %m "$R1/local/testfleet/runtime/bots/alpha/data/.spawn")"
session_up "$R1" beta
tick "$R1" "$B1" > /dev/null
SPAWN_AFTER="$(awk -F'\t' '$1=="alpha"{print $4}' "$D1/observed.tsv")"
# THE PROPERTY. A single-pass recorder reading at close would report
# SPAWN_ONDISK here, which describes the restart and not the boot.
assert_eq "the first observation survives a .spawn rewrite" "$SPAWN_FIRST" "$SPAWN_AFTER"
assert_absent "and it is not the post-restart value" "$SPAWN_ONDISK" "$SPAWN_AFTER"
assert_eq "the late bot is captured on the tick its session appears" "1" \
    "$(awk -F'\t' '$1=="beta"{print 1}' "$D1/observed.tsv")"
assert_contains "the boot closes complete once every declared bot is seen" "reason=complete" "$(cat "$D1/closed")"
assert_eq "no bot is recorded twice" "2" "$(wc -l < "$D1/observed.tsv" | tr -d ' ')"

echo "== 1b. a real injection stamp lands in the row =="
# Without this the stamp parser is only ever exercised on a MISSING file, and a
# reader that returns "-" for everything passes that test perfectly.
R1B="$TMP/r1b"; mkroot "$R1B" stamped:9
B1B=$(( $(date +%s) - 100 ))
printf 'state=done kind=startup at=2026-09-07T19:00:00-04:00 epoch=1788820000 boot=%s rc=0 dur=7\n' \
    "$B1B" > "$R1B/local/testfleet/runtime/bots/stamped/data/.inject"
session_up "$R1B" stamped
tick "$R1B" "$B1B" > /dev/null
D1B="$(statedir "$R1B" "$B1B")"
assert_eq "the send state is recorded"      "done"       "$(awk -F'\t' '$1=="stamped"{print $7}' "$D1B/observed.tsv")"
assert_eq "and which payload it was"        "startup"    "$(awk -F'\t' '$1=="stamped"{print $8}' "$D1B/observed.tsv")"
assert_eq "and the send instant"            "1788820000" "$(awk -F'\t' '$1=="stamped"{print $9}' "$D1B/observed.tsv")"
assert_eq "and the boot it belongs to"      "$B1B"       "$(awk -F'\t' '$1=="stamped"{print $10}' "$D1B/observed.tsv")"
assert_eq "and how long the send took"      "7"          "$(awk -F'\t' '$1=="stamped"{print $11}' "$D1B/observed.tsv")"

echo "== 2. the ladder end is DERIVED from the composed rungs =="
assert_contains "ladder end is the max composed rung, not a constant" "ladder_end=21" "$(cat "$D1/closed")"
assert_contains "and it says so" "ladder_derived=true" "$(cat "$D1/closed")"
R2="$TMP/r2"; mkroot "$R2" solo:45
B2=$(( $(date +%s) - 100 )); session_up "$R2" solo
tick "$R2" "$B2" > /dev/null
assert_contains "a different rung moves the ladder end" "ladder_end=45" "$(cat "$(statedir "$R2" "$B2")/closed")"

echo "== 3. an unreadable rung is not a zero-length ladder =="
R3="$TMP/r3"; mkroot "$R3" nounit:none
B3=$(( $(date +%s) - 100 )); session_up "$R3" nounit
tick "$R3" "$B3" > /dev/null
D3="$(statedir "$R3" "$B3")"
assert_contains "no readable rung is DISCLOSED, never asserted as 0" "ladder_derived=false" "$(cat "$D3/closed")"
assert_eq "and the per-bot rung reads -1, not 0" "-1" "$(awk -F'\t' '$1=="nounit"{print $6}' "$D3/observed.tsv")"

echo "== 4. the bound closes the boot and NAMES the shortfall =="
R4="$TMP/r4"; mkroot "$R4" up:3 down:6
B4=$(( $(date +%s) - 500 )); session_up "$R4" up
tick "$R4" "$B4" 1 > /dev/null
D4="$(statedir "$R4" "$B4")"
assert_contains "closed at the bound" "reason=bound" "$(cat "$D4/closed")"
assert_contains "the unaccounted bot is named, not merely counted" "unaccounted=down" "$(cat "$D4/closed")"
assert_contains "the denominator is stated" "declared=2 observed=1" "$(cat "$D4/closed")"

echo "== 4b. a bound with a leading zero is read in base 10 =="
R4C="$TMP/r4c"; mkroot "$R4C" upc:3 downc:6
B4C=$(( $(date +%s) - 100 )); session_up "$R4C" upc
tick "$R4C" "$B4C" 0120 > /dev/null
assert_eq "0120 is 120 s: still open 100 s after the boot" "no" \
    "$([ -f "$(statedir "$R4C" "$B4C")/closed" ] && echo yes || echo no)"
R4D="$TMP/r4d"; mkroot "$R4D" upd:3 downd:6
B4D=$(( $(date +%s) - 200 )); session_up "$R4D" upd
tick "$R4D" "$B4D" 090 > /dev/null
assert_contains "090 is 90 s: closed at the bound" " bound_s=90 " \
    "$(cat "$(statedir "$R4D" "$B4D")/closed" 2>/dev/null)"

echo "== 5. an empty roster loses a boot, so it refuses rather than closing =="
R5="$TMP/r5"; mkdir -p "$R5/local"
B5=$(( $(date +%s) - 100 ))
OUT5="$(tick "$R5" "$B5")"; RC5=$?
assert_eq "exit 2 on an untrustworthy denominator" "2" "$RC5"
assert_contains "and it says why" "no bots declared" "$OUT5"
assert_eq "the boot is NOT closed, so a later tick can still capture it" "no" \
    "$([ -f "$(statedir "$R5" "$B5")/closed" ] && echo yes || echo no)"

echo "== 6. a closed boot is emitted once, and a later tick is a no-op =="
assert_eq "the closed boot was emitted" "yes" "$([ -f "$D4/emitted" ] && echo yes || echo no)"
EM_BEFORE="$(cat "$D4/emitted")"; sleep 1
tick "$R4" "$B4" 1 > /dev/null
assert_eq "a tick after close does not re-emit" "$EM_BEFORE" "$(cat "$D4/emitted")"
assert_eq "and does not duplicate rows" "1" "$(wc -l < "$D4/observed.tsv" | tr -d ' ')"

echo "== 7. a boot that closed but never emitted is flushed later =="
rm -f "$D4/emitted"
R4B=$(( B4 + 1 )); session_up "$R4" down
tick "$R4" "$R4B" 1 > /dev/null
assert_eq "the stranded prior boot is picked up on a later tick" "yes" \
    "$([ -f "$D4/emitted" ] && echo yes || echo no)"

echo "== 8. the injection stamp =="
IB="$R1/local/testfleet/runtime/bots/alpha"
rm -f "$IB/data/.inject"
bash -c ". '$LIBC'; t0=\$(inject_stamp '$IB' startup sending); inject_stamp '$IB' startup done 0 \"\$t0\" >/dev/null" 2>/dev/null
assert_eq "unarmed, the stamp writes nothing" "no" "$([ -f "$IB/data/.inject" ] && echo yes || echo no)"
bash -c "export BOOT_CAPTURE_ENABLED=1; . '$LIBC'; inject_stamp '$IB' startup sending >/dev/null" 2>/dev/null
assert_contains "armed, a send in flight is on disk as sending" "state=sending" "$(cat "$IB/data/.inject" 2>/dev/null)"
assert_contains "carrying the boot it belongs to" "boot=" "$(cat "$IB/data/.inject" 2>/dev/null)"
bash -c "export BOOT_CAPTURE_ENABLED=1; . '$LIBC'; t0=\$(inject_stamp '$IB' startup sending); sleep 1; inject_stamp '$IB' startup done 0 \"\$t0\" >/dev/null" 2>/dev/null
assert_contains "a completed send is stamped done" "state=done" "$(cat "$IB/data/.inject" 2>/dev/null)"
# #1581: `dur` is `date +%s` arithmetic (lib-common.sh:3659), so it counts
# second BOUNDARIES CROSSED, not elapsed time. After a `sleep 1` it reads 1
# when the fractional offset is lucky and 2 when overhead pushes past the next
# boundary -- the old `dur=1` held only while `overhead < 1 - frac(t0)`, a
# sub-second margin. Measured on a loaded host: 3 of 70 runs produced `dur=2`,
# and it reds unrelated PRs (#1576, #1688 -- two review cycles spent tracing a
# failure with no route to the diff). So assert the PROPERTY the field must
# satisfy rather than an exact value across a truncation boundary. The upper
# bound is not decoration: it is what still catches an arithmetic regression
# that loses its anchor (a `begin` of 0 makes `dur` the raw epoch, ~1.8e9).
# 60 is ~60x nominal, so the margin goes from under a second to 59 of them; a
# `sleep 1` that ever takes a minute is pathological and a red there carries
# information rather than noise.
_dur_val="$(sed -n 's/.*[[:space:]]dur=\([^[:space:]]*\).*/\1/p' "$IB/data/.inject" 2>/dev/null)"
case "$_dur_val" in
    ''|*[!0-9]*) _dur_verdict="not-a-whole-number:'$_dur_val'" ;;
    *) if [ "$_dur_val" -ge 1 ] && [ "$_dur_val" -le 60 ]; then _dur_verdict="ok"
       else _dur_verdict="out-of-range:$_dur_val"; fi ;;
esac
assert_eq "with its duration (a whole number of seconds, 1..60 after a sleep 1)" "ok" "$_dur_verdict"
assert_eq "the epoch is returned even when unarmed, so callers do not branch" "1" \
    "$(bash -c ". '$LIBC'; v=\$(inject_stamp '$IB' startup sending); case \"\$v\" in ''|*[!0-9]*) echo 0;; *) echo 1;; esac" 2>/dev/null)"

echo "== 8b. a failing stamp must never cost a boot =="
# start-bot.sh reaches inject_stamp through `_inject_t0="$(inject_stamp ...)"`
# under `set -euo pipefail`, with no guard at the call site, so any nonzero
# return from this function aborts the boot (#1496 review).
#
# What is asserted is the RETURN, not a downstream symptom. The review predicted
# an abort from the epoch printf; measured, that does not reproduce — bash does
# not exit on a failing command inside a function when further statements follow
# it, so the printf was never the reachable hazard. The reachable one is the
# function returning nonzero at all, which is what this pins.
#
# Positive control included: the write must genuinely fail, or a green result
# here means only that nothing was tested.
RO="$TMP/rodir"; mkdir -p "$RO/data"; chmod a-w "$RO/data"
_stamp_rc() {
    bash -c "
        . '$LIBC'
        export BOOT_CAPTURE_ENABLED=1
        inject_stamp '$RO' startup $1 >/dev/null 2>&1
        echo \$?
    " 2>/dev/null
}
assert_eq "control: the stamp really could not be written" "no" \
    "$([ -f "$RO/data/.inject" ] && echo yes || echo no)"
assert_eq "an unwritable stamp still returns 0"      "0" "$(_stamp_rc sending)"
assert_eq "and so does the second stamp of the pair" "0" "$(_stamp_rc done)"
chmod u+w "$RO/data"

echo "== 9. a host-scoped sweep carries no fleet identity of its own =="
# tick() exports a misleading FLEET_NAME on purpose: run by hand from inside a
# bot session, an ambient fleet would stamp every row on every fleet with it.
assert_eq "the row keeps the bot own fleet" "testfleet" "$(awk -F'\t' '$1=="alpha"{print $2}' "$D1/observed.tsv")"

echo "== 10. what the events carry =="
# The recorder and all it sources are the shipped files; only the plane's door
# beside them is a stand-in, which writes each event as one line.
LIBX="$TMP/lib"; mkdir -p "$LIBX"
cp "$SCRIPT_DIR/../claudlobby/_runtime_scripts/"*.sh "$LIBX/"
cat > "$LIBX/plane-emit.sh" <<'EOF'
#!/bin/bash
cat > "$PLANE_CAPTURE.batch"
bash "$PLANE_CAPTURE_BATCH" "$PLANE_CAPTURE.batch"
EOF
chmod +x "$LIBX/plane-emit.sh"
EVENTS="$TMP/events.jsonl"; : > "$EVENTS"
tick_seen() {    # tick_seen <root> <boot_epoch>: a tick whose events can be read
    CLAUDLOBBY_ROOT="$1" CLAUDLOBBY_BOOT_EPOCH="$2" BOOT_CAPTURE_BOUND_S=600 \
        PLANE_EMIT_DISABLED=0 PLANE_CAPTURE="$EVENTS" \
        PLANE_CAPTURE_BATCH="$SCRIPT_DIR/plane_capture_cli.sh" \
        TMUX_TMPDIR="$TMUX_TMPDIR" bash "$LIBX/boot-capture.sh" 2>&1
}
events() {       # events <type> <boot_epoch> <field, or "keys">: "<bot> <value>" per event
    EVENTS="$EVENTS" python3 - "$@" <<'PY'
import json, os, sys
kind, boot, field = sys.argv[1:]
for line in open(os.environ["EVENTS"]):
    row = json.loads(line)
    if row.get("type") == kind and row["data"].get("boot_epoch") == int(boot):
        print(row["bot"], ",".join(sorted(row["data"])) if field == "keys" else row["data"].get(field))
PY
}
FACTS="boot_epoch,close_reason,fleet,inject_boot_epoch,inject_dur_s,inject_epoch,inject_kind,inject_state"
FACTS="$FACTS,journal_started,rung_s,session_created,spawn_mtime,spawn_read_at"
SUMMARY="bad_manifests,boot_epoch,bound_s,close_reason,declared,ladder_derived,ladder_end_s,observed,unaccounted"
R10="$TMP/r10"; mkroot "$R10" one:3 two:6
B10=$(( $(date +%s) - 100 )); session_up "$R10" one; session_up "$R10" two
tick_seen "$R10" "$B10" > /dev/null
D10="$(statedir "$R10" "$B10")"
assert_eq "each declared bot has one event, with the recorder's own facts" \
    "$(printf 'one %s\ntwo %s' "$FACTS" "$FACTS")" "$(events boot_capture "$B10" keys)"
assert_eq "the boot has one summary" "host $SUMMARY" "$(events boot_capture_summary "$B10" keys)"
assert_eq "which names no bot as missing" "host -" "$(events boot_capture_summary "$B10" unaccounted)"
assert_eq "a bot's event has the start of its session" \
    "one $(awk -F'\t' '$1=="one"{print $3}' "$D10/observed.tsv")" \
    "$(events boot_capture "$B10" session_created | head -1)"

echo "== 11. a boot that closed under an older version is still sent =="
# That version kept three more files in the boot's folder.
rm -f "$D10/emitted"; : > "$EVENTS"
printf 'one\ttestfleet\tSELF-STARTED\t-\t-\t-\t-\tunaided\n' > "$D10/rows"
echo 6 > "$D10/snapshot.rc"; echo "a printed page" > "$D10/snapshot.txt"
B11=$(( B10 + 1 ))
tick_seen "$R10" "$B11" > /dev/null
assert_eq "its bots have their events" "$(printf 'one %s\ntwo %s' "$FACTS" "$FACTS")" \
    "$(events boot_capture "$B10" keys)"
assert_eq "and it has its summary" "host $SUMMARY" "$(events boot_capture_summary "$B10" keys)"
assert_eq "it counts as sent" "yes" "$([ -f "$D10/emitted" ] && echo yes || echo no)"
assert_eq "the boot of this tick has its own" "host 2" "$(events boot_capture_summary "$B11" observed)"

echo
echo "---- $PASS/$TOTAL passed, $FAIL failed ----"
[ "$FAIL" -eq 0 ]
