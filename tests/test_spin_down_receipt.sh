#!/usr/bin/env bash
# tests/test_spin_down_receipt.sh — spin-down teardown-receipt contract.
# Real spin-down-bot.sh + stub systemctl/tmux: asserts every teardown leaves a
# durable record of WHO tore the bot down and WHY, in a ledger that survives the
# bot directory it documents (the --purge case), with absence recorded
# explicitly rather than left ambiguous. Also pins the rollout contract -- the
# whole thing is an opt-OUT since chunk N -- the receipt is the one record that
# outlives a --purge, so it ships on, and only an exact 0 disarms it (loudly,
# through lib-common's shared switch_is_on gate) -- and that a fault in the
# receipt can never cost the teardown. Runs hermetically under env -i so the real fleet's units, sockets
# and state can never be reached. Standalone bash (not pytest-collected); runs
# under macOS /bin/bash (3.2).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_DIR="$SCRIPT_DIR/../claudlobby/_runtime_scripts"
PASS=0; FAIL=0; TOTAL=0
assert_eq() {
    TOTAL=$((TOTAL + 1)); local d="$1" e="$2" a="$3"
    if [ "$e" = "$a" ]; then echo "  PASS: $d"; PASS=$((PASS + 1)); else echo "  FAIL: $d (expected '$e', got '$a')"; FAIL=$((FAIL + 1)); fi
}

# A UNIX socket is exercised below; pytest TMPDIR can exceed sun_path.
T="$(mktemp -d /tmp/clbrc.XXXXXX)"; trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin"
# Capture at the emission boundary. C3 has no cold CLI rung to intercept;
# this suite checks teardown's payload and ordering, not transport commitment
# (the real socket/staging contract is covered by test_plane_emit.sh).
CAPTURE="$T/plane-capture.jsonl"; : > "$CAPTURE"
SOURCE_LIB="$LIB_DIR"; LIB_DIR="$T/lib"; mkdir -p "$LIB_DIR"
for script in spin-down-bot.sh lib-common.sh supervisor.sh fleet-state-update.sh; do
    cp "$SOURCE_LIB/$script" "$LIB_DIR/$script"
done
cat > "$LIB_DIR/plane-emit.sh" <<'EOF'
#!/bin/bash
set -euo pipefail
batch="${PLANE_CAPTURE}.batch"
trap 'rm -f "$batch"' EXIT
cat > "$batch"
bash "$PLANE_CAPTURE_BATCH" "$batch"
EOF
chmod +x "$LIB_DIR/plane-emit.sh"
# Pin the supervision branch to Linux: the production Darwin reaper uses an
# absolute /bin/launchctl, which PATH cannot intercept. The dedicated lifecycle
# matrix covers Darwin through an explicit seam in a test-only script copy.
# No service operation may reach the host from this receipt-focused suite.
cat > "$T/bin/uname" <<'EOF'
#!/bin/bash
printf '%s\n' Linux
EOF
chmod +x "$T/bin/uname"
cat > "$T/bin/systemctl" <<'EOF'
#!/bin/bash
if [ "$*" = '--user show --property=UnitPath --value' ]; then
    printf '%s/.config/systemd/user\n' "$HOME"
elif [ "${1:-}" = --user ] && [ "${2:-}" = list-unit-files ] && [ "${NATIVE_OCCUPIED:-0}" = 1 ]; then
    printf '%s enabled\n' "${NATIVE_UNIT:?}"
fi
exit 0
EOF
cat > "$T/bin/systemd-analyze" <<'EOF'
#!/bin/bash
printf '%s/.config/systemd/user\n' "$HOME"
EOF
cat > "$T/bin/tmux" <<'EOF'
#!/bin/bash
if [ "${TMUX_STALE:-0}" = 1 ] && [ "${3:-}" = list-sessions ]; then
    printf 'no server running on %s/tmux-%s/%s\n' "$TMUX_TMPDIR" "$(id -u)" "$2" >&2
    exit 1
fi
exit 0
EOF
printf '#!/bin/bash\nexit 0\n' > "$T/bin/launchctl"
chmod +x "$T/bin/systemctl" "$T/bin/systemd-analyze" "$T/bin/tmux" "$T/bin/launchctl"

ROOT="$T/root"

# spin_down <bot> [script flags...] → run a real teardown of a freshly made bot
# dir. Flags go to the SCRIPT; set SPINDOWN_ACTOR in the caller's environment to
# exercise the actor override. Each call rebuilds the bot so cases cannot leak.
spin_down() {
    local bot="$1"; shift
    local bdir="$ROOT/local/f1/runtime/bots/$bot"
    mkdir -p "$bdir"
    printf 'export BOT_NAME=%s\nexport BOT_SERVICE=t.p.%s\nexport TMUX_SOCKET=t.p.%s\nexport FLEET_STATE_PATH=%s\n' \
        "$bot" "$bot" "$bot" "$ROOT/state/fleet-state.json" > "$bdir/bot.conf"
    env -i PATH="$T/bin:/usr/bin:/bin" HOME="$T" TMPDIR="$T" CLAUDLOBBY_ROOT="$ROOT" USER=testuser \
        CLAUDLOBBY_INSTALLATION="$T/installation" CLAUDLOBBY_CLI="$T/bin/claudlobby" \
        CLAUDLOBBY_NATIVE_DIR="$LIB_DIR" CLAUDLOBBY_LIBRARY_DIR="$T/library" \
        FLEET_NAME=f1 SPINDOWN_ACTOR="${SPINDOWN_ACTOR:-}" \
        SPINDOWN_RECEIPT_ENABLED="${SPINDOWN_RECEIPT_ENABLED-1}" \
        NATIVE_OCCUPIED="${NATIVE_OCCUPIED:-0}" NATIVE_UNIT="t.p.$bot.service" TMUX_STALE="${TMUX_STALE:-0}" \
        PLANE_EMIT_DISABLED=0 PLANE_CAPTURE_BATCH="$SCRIPT_DIR/plane_capture_cli.sh" PLANE_CAPTURE="$CAPTURE" PLANE_SOCKET="$T/no.sock" \
        bash "$LIB_DIR/spin-down-bot.sh" "$bdir" "$@" 2>&1 || { rc=$?; [ -z "${SPINDOWN_SHOW_RC:-}" ] || echo "spin-down rc=$rc"; }
}

# The LAST teardown row the plane received. Deliberately NOT anything under
# the bot dir — the record surviving the bot is the property under test.
receipt_row() {
    grep -h '"type":"bot_teardown_started"' "$CAPTURE" 2>/dev/null | tail -1
}
# field <row> <key> — a real JSON parse, so key order in the emitted payload is
# never load-bearing and an escaped quote in free text cannot truncate a read.
field() { ROW="$1" K="$2" python3 -c 'import json,os;d=json.loads(os.environ["ROW"]);print(d.get(os.environ["K"], d.get("data",{}).get(os.environ["K"],"")))' 2>/dev/null || true; }
reset() { rm -rf "$ROOT"; : > "$CAPTURE"; }

echo "=== spin-down teardown-receipt contract ==="

# A retained bot is eligible only after activation retired its native label.
# A new occupant of that label is never reaped or recorded as a teardown.
reset
NATIVE_OCCUPIED=1 spin_down retired --retired-service t.p.retired --purge >/dev/null
assert_eq "retired label collision preserves bot directory" "yes" \
    "$([ -d "$ROOT/local/f1/runtime/bots/retired" ] && echo yes || echo no)"
assert_eq "retired label collision emits no teardown receipt" "" "$(receipt_row)"
reset
spin_down retiredclean --retired-service t.p.retiredclean --expected-return none --purge >/dev/null
assert_eq "retired cleanup removes only its directory" "no" \
    "$([ -d "$ROOT/local/f1/runtime/bots/retiredclean" ] && echo yes || echo no)"
assert_eq "retired cleanup records permanent removal" "none" "$(field "$(receipt_row)" expected_return)"

# A socket file plus tmux's exact no-server text can also mean a live server
# with a full backlog. Retain the directory on explicit purge for inspection.
reset
mkdir -p "$T/tmux-$(id -u)"
python3 - "$T/tmux-$(id -u)/t.p.stale" <<'PY'
import socket, sys
sock = socket.socket(socket.AF_UNIX)
sock.bind(sys.argv[1])
sock.close()
PY
out="$(TMUX_STALE=1 spin_down stale --retired-service t.p.stale --purge)"
assert_eq "ambiguous retired socket refuses purge with inspection hint" yes \
    "$(printf '%s\n' "$out" | grep -q 'liveness is unverified; inspect' && echo yes || echo no)"
assert_eq "ambiguous retired socket retains the bot directory" yes \
    "$([ -d "$ROOT/local/f1/runtime/bots/stale" ] && echo yes || echo no)"

# --- a plain teardown records actor, action, and explicit absences ------------
reset
spin_down bot1 >/dev/null
row="$(receipt_row)"
assert_eq "receipt records the door invoked" "spin-down"   "$(field "$row" action)"
assert_eq "actor falls back to user@host"    "testuser"    "$(field "$row" actor | cut -d@ -f1)"
assert_eq "receipt records the fleet"        "f1"          "$(field "$row" fleet)"
# Absence is recorded, never omitted: a missing field cannot be told apart from
# a field nobody set, and "none" is a positive decommission claim a default
# must not make on the operator's behalf.
assert_eq "unset reason is explicit"          "unspecified" "$(field "$row" reason)"
assert_eq "unset expected_return is explicit" "unspecified" "$(field "$row" expected_return)"

# --- supplied intent is carried verbatim -------------------------------------
reset
spin_down bot2 --reason "RAM pressure" --expected-return "2026-07-29T09:00:00-04:00" >/dev/null
row="$(receipt_row)"
assert_eq "reason recorded"          "RAM pressure"              "$(field "$row" reason)"
assert_eq "expected_return recorded" "2026-07-29T09:00:00-04:00" "$(field "$row" expected_return)"

# --- SPINDOWN_ACTOR lets a bot-driven teardown name itself -------------------
reset
SPINDOWN_ACTOR=clog spin_down bot3 >/dev/null
assert_eq "actor override wins over user@host" "clog" "$(field "$(receipt_row)" actor)"

# --- the door is the intent: --purge is a different door and says so ---------
reset
spin_down bot4 --purge >/dev/null
row="$(receipt_row)"
assert_eq "purge recorded as its own action" "spin-down --purge" "$(field "$row" action)"
# The whole point of the fleet ledger: --purge deletes the bot dir, so a receipt
# written under it would die with the transaction it documents.
assert_eq "bot dir is gone" "gone" \
    "$([ -d "$ROOT/local/f1/runtime/bots/bot4" ] && echo present || echo gone)"
assert_eq "receipt outlived the purged bot dir" "bot4" "$(field "$row" bot)"

# --- ordering: the receipt precedes the teardown legs ------------------------
# A crash mid-teardown must still leave a record. Asserted on the real stdout
# ordering, since the receipt and the legs are logged by the same script.
reset
out="$(spin_down bot5)"
# The script's OWN first line (the plane shim discloses its rung fallbacks on
# stderr ahead of it under 2>&1; those are not legs).
assert_eq "receipt is logged before any teardown leg" "yes" \
    "$(printf '%s\n' "$out" | grep 'spin-down\[' | head -1 | grep -q 'receipt:' && echo yes || echo no)"

# --- a bot with no bot.conf is already reaped: no phantom receipt ------------
reset
mkdir -p "$ROOT/local/f1/runtime/bots/ghost"
env -i PATH="$T/bin:/usr/bin:/bin" HOME="$T" CLAUDLOBBY_ROOT="$ROOT" USER=testuser \
    bash "$LIB_DIR/spin-down-bot.sh" "$ROOT/local/f1/runtime/bots/ghost" >/dev/null 2>&1 || true
assert_eq "no receipt for a bot that was never there" "" "$(receipt_row)"

# --- the rollout contract: an opt-OUT since chunk N -------------------------
# REWRITTEN: this block pinned the OPPOSITE polarity (dormant until a fleet
# armed it, because claudlobby/_runtime_scripts/ is a shared install and a root-pull must not activate
# new behavior on a destructive door). Chunk N flipped it and left the pin
# behind. The argument that moved: the door is no longer new, and the receipt
# is the part of a destructive teardown an operator most needs -- it is the
# ONLY record that outlives a --purge. It records, it destroys nothing, and it
# costs one plane event. What still holds, and is pinned below, is that the
# off switch is exact, that it is LOUD, and that the record can never cost the
# teardown.
reset
spin_down bot6 --reason "recorded by default" >/dev/null
assert_eq "a fleet that says nothing STILL gets a receipt" "bot6" \
    "$(field "$(receipt_row)" bot)"

# Only an exact "0" disarms -- via the shared `switch_is_on` gate, whose
# polarity is the shell twin of env_tiers.resolves_to: an EMPTY assignment
# wins at its tier (#1213) and is NOT a 0, so it leaves the door on.
for v in yes true ""; do
    reset
    SPINDOWN_RECEIPT_ENABLED="$v" spin_down bot8 >/dev/null
    assert_eq "SPINDOWN_RECEIPT_ENABLED='$v' is not an off switch" "bot8" \
        "$(field "$(receipt_row)" bot)"
done
reset
SPINDOWN_RECEIPT_ENABLED=0 spin_down bot7 --reason "should not be recorded" >/dev/null
assert_eq "SPINDOWN_RECEIPT_ENABLED=0 writes NO receipt" "" "$(receipt_row)"
assert_eq "...and does not even touch the plane" "no" \
    "$([ -s "$CAPTURE" ] && echo yes || echo no)"
# ...and it says so. A silent skip is indistinguishable from a broken door,
# which is the whole reason the defaults rule insists on a loud no-op.
reset
assert_eq "...and says so out loud" "yes" \
    "$(SPINDOWN_RECEIPT_ENABLED=0 spin_down bot7 | grep -q 'spindown-receipt: OFF here' && echo yes || echo no)"
reset
SPINDOWN_RECEIPT_ENABLED=1 spin_down bot9 >/dev/null
assert_eq "an explicit 1 records too" "bot9" "$(field "$(receipt_row)" bot)"

echo ""
# --- the record must never cost the teardown --------------------------------
# emit_teardown_receipt runs BEFORE the destructive legs, so under set -e any
# non-zero command inside it aborts the script and leaves standing a bot the
# operator asked to tear down. Fault-injected on the one surface with no
# fallback behind it: hostname, absent on a trimmed PATH or a minimal env.
reset
printf '#!/bin/bash\nexit 127\n' > "$T/bin/hostname"; chmod +x "$T/bin/hostname"
out="$(spin_down bot10)"
# The supervision leg names ITS OWN supervisor, so the assertion has to accept
# either: the systemd wording alone made this permanently red on macOS, where
# it is the launchd leg that runs -- a red assertion nobody can make green is
# where a real regression goes to hide.
assert_eq "a broken hostname still tears the bot down" "yes" \
    "$(printf '%s\n' "$out" | grep -qE 'stopped \+ disabled \+ removed|booted out \+ plist removed' && echo yes || echo no)"
assert_eq "and the receipt degrades rather than failing" "unknown" \
    "$(field "$(receipt_row)" actor | cut -d@ -f2)"
rm -f "$T/bin/hostname"

# Purge checks nested repositories after the native stop and refuses local
# commits that a clean `git status --porcelain` does not reveal.
reset
repo="$ROOT/local/f1/runtime/bots/worker/projects/org/repo"
mkdir -p "$repo"
git -C "$repo" init -q
git -C "$repo" config user.name Test
git -C "$repo" config user.email test@example.invalid
printf 'local work\n' > "$repo/work.txt"
git -C "$repo" add work.txt
git -C "$repo" commit -qm local-only
out="$(spin_down worker --purge)"
assert_eq "purge refuses a nested repo with an unpushed commit" yes \
    "$(printf '%s\n' "$out" | grep -q 'purge refused: unpushed commits' && echo yes || echo no)"
assert_eq "refused purge retains the local commit" yes \
    "$([ -f "$repo/work.txt" ] && echo yes || echo no)"

# #3276: the purge guard read each nested repo with a plain `git status`, which
# creates .git/index.lock on every run even when the index is current, so a
# refused purge still wrote in the repo it refused to delete. It reads with
# --no-optional-locks now. The .git mtime is set back an hour first, so a coarse
# clock cannot hide a write; the repo is dirty so the guard reaches its verdict.
reset
repo="$ROOT/local/f1/runtime/bots/worker2/projects/org/repo"
mkdir -p "$repo"
git -C "$repo" init -q
git -C "$repo" config user.name Test
git -C "$repo" config user.email test@example.invalid
printf 'local work\n' > "$repo/work.txt"
git -C "$repo" add work.txt
git -C "$repo" commit -qm local-only
printf 'edited\n' > "$repo/work.txt"
python3 -c 'import os,sys,time;t=time.time()-3600;os.utime(sys.argv[1],(t,t))' "$repo/.git"
mtime_ns() { python3 -c 'import os,sys;print(os.stat(sys.argv[1]).st_mtime_ns)' "$1"; }
before="$(mtime_ns "$repo/.git")"
out="$(SPINDOWN_SHOW_RC=1 spin_down worker2 --purge)"
assert_eq "purge refuses a nested repo with a tracked edit, exit 3" yes \
    "$(printf '%s\n' "$out" | grep -q 'spin-down rc=3' && printf '%s\n' "$out" | grep -q 'purge refused: dirty' && echo yes || echo no)"
assert_eq "refused purge retains the bot folder" yes \
    "$([ -f "$repo/work.txt" ] && echo yes || echo no)"
assert_eq "the purge guard leaves no index.lock" no \
    "$([ -e "$repo/.git/index.lock" ] && echo yes || echo no)"
assert_eq "the purge guard leaves the .git mtime alone" "$before" "$(mtime_ns "$repo/.git")"

echo ""
echo "=== $PASS/$TOTAL passed ==="
[ "$FAIL" -eq 0 ] || exit 1
