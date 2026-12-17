#!/bin/bash
# rehearse-plane-durability.sh — the #1693 canary. THE INSTRUMENT, NOT THE FIX.
#
# vera's four checks, as adopted: loss-witness, WAL-bound, durability-window,
# service-time. It exists to GATE a change to the daemon's checkpoint
# behaviour, and its first job is to prove it can see the failure at all —
# which is why the control run against UNCHANGED code is the deliverable
# before any fix is written. A canary that has not demonstrated it can detect
# the failure is not evidence.
#
# TWO DESIGN POINTS ARE BINDING (dara, #1693), not advisory:
#
#   * THE WITNESS LIVES OUTSIDE THE PLANE. Loss is established from the
#     CLIENT's own log (harness/plane-durability-driver.py), written the instant a
#     reply arrives. Never a query asking the plane whether the plane lost
#     something: if the plane is what is lossy, its own answer is worthless.
#     The ledger is read afterwards, read-only, only to find which acknowledged
#     ids are ABSENT from it.
#   * THE TRAFFIC IS ACCEPTED. A refused request returns before
#     `emit_batch` ever calls connect(), so it cannot pay the checkpoint. The
#     issue's original p95 came from refusals and is struck; re-running it
#     after a fix would show success whether or not the fix worked.
#
# SAFETY IS STRUCTURAL AND ASSERTED, NOT INTENDED. This harness SIGKILLs a
# daemon and deliberately tries to lose data. Every path it touches derives
# from its own disposable root (the db and the socket are BOTH functions of
# `root`, so one private root isolates both), and `_assert_disposable` REFUSES
# rather than warns — checked against the real root's real db path, so the
# check is on the PATH rather than on the operator having remembered which
# instance they meant. A harness that silently fell back to the production
# plane would pass by coincidence and destroy the estate's only record; that is
# the one failure here with no recovery. Verify isolation before proceeding.
#
# Usage: CLAUDLOBBY_ROOT=<checkout> bash harness/rehearse-plane-durability.sh [--seconds N]
#        [--no-reader | --release-after S]   (run it from anywhere: it enters the checkout)
# Exit:  0 ran · 1 a check FAILED · 2 precondition/dep missing · 3 isolation refused
set -uo pipefail

CLAUDLOBBY_ROOT="${CLAUDLOBBY_ROOT:?set CLAUDLOBBY_ROOT to the checkout under test}"
SRC="$CLAUDLOBBY_ROOT"
SECONDS_SOAK=60
KILL_AFTER_ACKS=40
HOLD_READER=1
RELEASE_AFTER=0
while [ $# -gt 0 ]; do
    case "$1" in
        --seconds) SECONDS_SOAK="$2"; shift 2 ;;
        # #1905: the held reader lets go of its snapshot after N seconds, so
        # one run shows both halves -- whether anything REPORTS the WAL while
        # the reader holds it, and whether the WAL comes back under the
        # ceiling once it lets go. 0 (the default) holds for the whole soak.
        --release-after) RELEASE_AFTER="$2"; shift 2 ;;
        --kill-after) KILL_AFTER_ACKS="$2"; shift 2 ;;
        # dara §4 is an ATTRIBUTION question, so it needs two arms. With the
        # reader held, a WAL that never truncates could be the reader blocking
        # the checkpoint OR the daemon not checkpointing at all; one arm cannot
        # tell those apart, and they have opposite implications for a fix that
        # leans on passive auto-checkpointing.
        --no-reader) HOLD_READER=0; shift ;;
        *) echo "unknown arg: $1" >&2; exit 2 ;;
    esac
done
case "$RELEASE_AFTER" in ''|*[!0-9]*) echo "--release-after takes whole seconds" >&2; exit 2 ;; esac
if [ "$RELEASE_AFTER" -gt 0 ] && { [ "$HOLD_READER" -eq 0 ] || [ "$RELEASE_AFTER" -lt 6 ] || [ "$RELEASE_AFTER" -gt $((SECONDS_SOAK - 15)) ]; }; then
    echo "--release-after needs a held reader, at least 6s, and 15s of soak after it" >&2; exit 2
fi

[ "$(uname -s)" = "Linux" ] || { echo "Linux only (/proc sampling)" >&2; exit 2; }

# Keep the same interpreter after entering the checkout, even with a
# relative checkout or PATH entry. A working venv needs no system Python.
[[ "$SRC" == /* ]] || SRC="$PWD/$SRC"
PY="$SRC/.venv/bin/python"
if [ ! -x "$PY" ]; then
    PY="$(type -P python3)" || { echo "python3 not found" >&2; exit 2; }
    [[ "$PY" == /* ]] || PY="$PWD/$PY"
fi

# A work folder that cannot be made ends the run here: with WORK empty the
# canary root was /root.
SCRATCH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/scratch_dir.py" || exit 3
WORK_RECEIPT="$("$PY" -I "$SCRATCH" make)" || exit 3
WORK="${WORK_RECEIPT#* }"
[[ "$WORK" == /*/tmp.?* ]] || exit 3
# Before the daemon trap is safe to install, a preflight refusal owns only WORK.
trap '"$PY" -I "$SCRATCH" remove "$WORK_RECEIPT"' EXIT
ROOT="$WORK/root"
PASS=0; FAIL=0
# The ARM is the checkout under test, and `python -m claudlobby` resolves the
# package from the working directory before the venv's editable install. Run
# from the checkout, and refuse if the interpreter still imports another one:
# two arms reading one tree report "no difference", which is the answer the
# mistake produces (#1905).
cd "$SRC" || { echo "cannot enter $SRC" >&2; exit 2; }
_prov="$("$PY" -c "import claudlobby, os; print(os.path.realpath(claudlobby.__file__))" 2>/dev/null)"
case "$_prov" in
    "$(pwd -P)"/*) : ;;
    *) echo "REFUSING: $PY imports claudlobby from '${_prov:-nothing}', not the checkout under test ($SRC)" >&2; exit 2 ;;
esac

say() { printf '%s\n' "$*"; }
ok()  { PASS=$((PASS+1)); printf '  PASS  %s\n' "$*"; }
bad() { FAIL=$((FAIL+1)); printf '  FAIL  %s\n' "$*"; }

mkdir -p "$ROOT"
CANARY_DB="$("$PY" -c "from claudlobby.plane.db import db_path;from pathlib import Path;print(db_path(Path('$ROOT')))" 2>/dev/null)"
CANARY_SOCK="$("$PY" -c "from claudlobby.plane.daemon import socket_path;from pathlib import Path;print(socket_path(Path('$ROOT')))" 2>/dev/null)"
REAL_DB="$("$PY" -c "from claudlobby.plane.db import db_file;from pathlib import Path;print(db_file(Path('$SRC')))" 2>/dev/null)"
[ -n "$CANARY_DB" ] && [ -n "$CANARY_SOCK" ] || { echo "cannot resolve canary paths" >&2; exit 2; }

# --- the refusal, on the PATH, before anything destructive ------------------
_assert_disposable() {
    case "$CANARY_DB" in "$WORK"/*) : ;;
        *) echo "REFUSING: canary db '$CANARY_DB' is not under the disposable work dir" >&2; exit 3 ;; esac
    case "$CANARY_SOCK" in "$WORK"/*) : ;;
        *) echo "REFUSING: canary socket '$CANARY_SOCK' is not under the disposable work dir" >&2; exit 3 ;; esac
    if [ -n "$REAL_DB" ] && [ "$CANARY_DB" = "$REAL_DB" ]; then
        echo "REFUSING: canary db is the REAL plane at '$REAL_DB'" >&2; exit 3
    fi
    # The estate's other roots, not just this checkout's: a harness that killed
    # a daemon serving ~/claudlobby would be just as unrecoverable.
    for _other in "$HOME/claudlobby" "${CLAUDLOBBY_ROOT:-}" /home/*/claudlobby; do
        [ -e "$_other/state/plane/plane.db" ] || continue
        if [ "$CANARY_DB" = "$_other/state/plane/plane.db" ]; then
            echo "REFUSING: canary db is a live plane at '$_other'" >&2; exit 3
        fi
    done
}
_assert_disposable

DAEMON_PID=""
RO_PID=""
cleanup() {
    [ -n "$DAEMON_PID" ] && kill -9 "$DAEMON_PID" 2>/dev/null
    [ -n "$RO_PID" ] && kill "$RO_PID" 2>/dev/null
    pkill -f "plane-durability-driver.py --socket $CANARY_SOCK" 2>/dev/null
    "$PY" -I "$SCRATCH" remove "$WORK_RECEIPT"
}
trap cleanup EXIT INT TERM

_start_daemon() {
    "$PY" -m claudlobby --root "$ROOT" plane serve >>"$WORK/daemon.log" 2>&1 &
    DAEMON_PID=$!
    local i
    for i in $(seq 80); do [ -S "$CANARY_SOCK" ] && return 0; sleep 0.25; done
    return 1
}

say "=== #1693 canary — CONTROL RUN (unchanged code) ==="
say "checkout : $SRC"
say "work dir : $WORK"
say "canary db: $CANARY_DB"
say "real db  : ${REAL_DB:-<none>}"

_start_daemon || { echo "daemon did not come up" >&2; tail -5 "$WORK/daemon.log" >&2; exit 2; }

# --- isolation ASSERTED against the running process, not assumed ------------
# /proc/PID/cmdline is what the kernel says this pid was started with; the
# pre-flight path check above proves the paths, this proves the process we are
# about to SIGKILL is the one using them.
_cmd="$(tr '\0' ' ' < "/proc/$DAEMON_PID/cmdline" 2>/dev/null)"
case "$_cmd" in
    *"--root $ROOT"*) ok "isolation: the daemon we will kill was started on the canary root" ;;
    *) bad "isolation: daemon cmdline does not name the canary root: $_cmd"
       echo "REFUSING to continue" >&2; exit 3 ;;
esac
if [ -n "$REAL_DB" ] && [ -e "$REAL_DB" ]; then
    _real_before="$(stat -c %Y "$REAL_DB" 2>/dev/null)"
fi

# dara §4: a read-only connection is held for the WHOLE soak, because SQLite's
# passive auto-checkpoint may skip while a reader holds a snapshot it needs to
# pass. If a fix comes to depend on passive checkpointing, a reader sitting in
# the way is a fleet-operational property, and it gets answered here rather
# than discovered later.
#
# WHAT THIS DOES AND DOES NOT CLAIM. A long-lived-reader hazard exists in
# SQLite and this harness reproduces it under DELIBERATE conditions that
# `plane view`'s actual connection-per-request pattern does NOT trigger. An
# earlier version of this comment asserted that `plane doctor`, `plane view`
# and `brief` each hold a connection during normal operation; vera settled the
# `plane view` half by reading `view.py` and it is WRONG -- every REST route
# goes through `_envelope()`, which opens a fresh mode=ro connection, runs one
# handler and closes it in a `finally`, and even the SSE stream calls
# `_envelope()` afresh on every ~1s tick. Its exposure window is milliseconds,
# which is what reconciles otis's 26 production truncations without needing any
# further distinction. `doctor.py` and `brief.py` were NOT checked by either of
# us, so their connection patterns are unverified in both directions -- named
# here rather than quietly folded into the plane-view correction.
if [ "$HOLD_READER" -eq 1 ]; then
"$PY" - "$CANARY_DB" "$RELEASE_AFTER" "$WORK/release.mono" "$WORK/reader.held" >>"$WORK/ro.log" 2>&1 <<'ROEOF' &
import sqlite3, sys, time
# The daemon may still be creating the db and its schema: a reader that raised
# here held nothing, and the run would measure an unblocked WAL as if a reader
# were in the way (#1905, seen at load 5). Retry until the snapshot is real.
deadline = time.monotonic() + 20
while True:
    conn = None
    try:
        conn = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=5)
        conn.execute("BEGIN")
        conn.execute("SELECT COUNT(*) FROM ingest_ledger").fetchone()   # hold a snapshot
        break
    except sqlite3.Error:
        if conn is not None:
            conn.close()
        if time.monotonic() > deadline:
            raise
        time.sleep(0.2)
with open(sys.argv[4], "w") as f:
    f.write("held")
if float(sys.argv[2]) > 0:
    time.sleep(float(sys.argv[2]))
    conn.commit()                    # the snapshot is released; the connection stays open
    with open(sys.argv[3], "w") as f:
        f.write(str(time.monotonic_ns()))   # CLOCK_MONOTONIC: the sampler's clock too
while True:
    time.sleep(1)
ROEOF
RO_PID=$!
# A precondition, checked rather than assumed: every reader-arm number below is
# read as "with a snapshot held", so a reader that never took one must stop the
# run, not score it.
for _i in $(seq 250); do [ -e "$WORK/reader.held" ] && break; sleep 0.1; done
if [ ! -e "$WORK/reader.held" ]; then
    echo "the held reader never took its snapshot, so nothing here would be measured against one:" >&2
    tail -5 "$WORK/ro.log" >&2
    exit 2
fi
# Kept apart from RO_PID, which cleanup blanks before the verdicts: Check 2
# must match the doctor's rung against THIS pid, and an empty one would make
# "names the held reader" match any pid at all.
READER_PID=$RO_PID
if [ "$RELEASE_AFTER" -gt 0 ]; then
say "  reader arm: a mode=ro snapshot is HELD for ${RELEASE_AFTER}s, then released (#1905)"
else
say "  reader arm: a mode=ro snapshot is HELD for the whole soak (dara §4)"
fi
else
say "  reader arm: NO reader held (control arm for the §4 attribution)"
fi

# --- Checks 2 and 4: ONE passive sampler, at a rate it can actually hold -----
# A shell loop spawning `date` and `cut` per iteration achieved 25 samples in
# 45s where 50Hz wants ~2250 -- it reported a p95 off one busy run and looked
# like a result. The sampler now reports its ACHIEVED rate so a starved run
# cannot be read as a measurement.
"$PY" "$SRC/harness/plane-canary-sampler.py" --pid "$DAEMON_PID" \
    --wal "${CANARY_DB}-wal" --out "$WORK/samples.json" \
    --hz 50 --seconds "$SECONDS_SOAK" > "$WORK/sampler.json" 2>"$WORK/sampler.err" &
SYS_PID=$!
WAL_PID=""

say ""
say "--- soak: ${SECONDS_SOAK}s of ACCEPTED traffic (refusals cannot pay the checkpoint) ---"
"$PY" "$SRC/harness/plane-durability-driver.py" --socket "$CANARY_SOCK" \
    --witness "$WORK/witness.log" --seconds "$SECONDS_SOAK" > "$WORK/driver.json" 2>"$WORK/driver.err" &
DRIVER_PID=$!

# --- Check 1 + 3: kill just after an ack ------------------------------------
# vera: land the kill AFTER a batch was acknowledged and BEFORE the next
# checkpoint would be expected. Against per-batch-close code every ack is
# already checkpointed, so this should show ZERO loss -- that expectation is
# the control, and a nonzero result here means the harness is wrong OR the
# guarantee does not hold, which need opposite responses.
# The kill lands LATE in the soak, not after the first N acks: killing early
# truncates the very soak Checks 2 and 4 depend on, and the first build did
# exactly that (45s requested, ~4s measured). It still lands "just after an
# ack" -- the driver is mid-stream and acking continuously at this point.
_kill_at=$(awk "BEGIN{d=$SECONDS_SOAK-3; if(d<1)d=1; print d}")
# #1905: while the reader still holds its snapshot, ask the operator's door
# what it sees -- the WAL's size at that instant, and the doctor's wal rung.
_doctor_wal=""
if [ "$HOLD_READER" -eq 1 ]; then
    if [ "$RELEASE_AFTER" -gt 0 ]; then _doctor_at=$((RELEASE_AFTER - 5)); else _doctor_at=$((SECONDS_SOAK - 10)); fi
    [ "$_doctor_at" -ge 1 ] || _doctor_at=1
    sleep "$_doctor_at"
    _doctor_wal="$(stat -c %s "${CANARY_DB}-wal" 2>/dev/null)"
    # PLANE_SOCKET pinned to the canary's: the doctor honours it, and an
    # inherited one would point its daemon probe at a live plane.
    PLANE_SOCKET="$CANARY_SOCK" "$PY" -m claudlobby --root "$ROOT" plane doctor >"$WORK/doctor.txt" 2>&1
    _kill_at=$(awk "BEGIN{d=$_kill_at-$_doctor_at; if(d<1)d=1; print d}")
fi
sleep "$_kill_at"
_acks=$(grep -c ' ok ' "$WORK/witness.log" 2>/dev/null | tr -d '\n ' || printf 0)
[ -n "$_acks" ] || _acks=0
KILL_NS=$(date +%s%N)
kill -9 "$DAEMON_PID" 2>/dev/null
say "  SIGKILL sent after $_acks acknowledged events"
wait "$DRIVER_PID" 2>/dev/null
# WAIT for the sampler, never kill it: it exits on its own the moment the
# daemon's procfs entry disappears, and it writes its samples on the way out.
# Killing it raced that write and left a TRUNCATED samples.json -- which the
# analysis below then failed to parse while the harness still printed FAIL=0.
wait "$SYS_PID" 2>/dev/null
kill ${WAL_PID:+"$WAL_PID"} ${RO_PID:+"$RO_PID"} 2>/dev/null; RO_PID=""

# --- verdicts ---------------------------------------------------------------
say ""
say "--- Check 1: loss witness (client's log vs the ledger, read-only) ---"
"$PY" "$SRC/harness/plane-canary-compare.py" --db "$CANARY_DB" \
    --witness "$WORK/witness.log" --samples "$WORK/samples.json" > "$WORK/verdict.json"
cat "$WORK/verdict.json"
# The detector is proven to FIRE before anything it reports is believed. Under
# per-batch-close `lost == 0` is guaranteed before the harness runs, so the
# control validates NO FALSE POSITIVES and says nothing about false negatives
# -- a comparator that always answers "not lost" is byte-identical here. The
# injection is at the COMPARATOR (a witness with a known acked id against a
# ledger set minus that id), never a second SIGKILL.
_fires=$("$PY" -c "import json;print(json.load(open('$WORK/verdict.json'))['comparator_fires'])")
_fdetail=$("$PY" -c "import json;print(json.load(open('$WORK/verdict.json'))['comparator_detail'])")
if [ "$_fires" = "True" ]; then
    ok "Check 1 detector: $_fdetail"
else
    bad "Check 1 detector did NOT fire on an injected loss ($_fdetail) — every number below is unproven"
fi
LOST=$("$PY" -c "import json;print(json.load(open('$WORK/verdict.json'))['lost'])")
ACKED=$("$PY" -c "import json;print(json.load(open('$WORK/verdict.json'))['acked'])")
if [ "$ACKED" -eq 0 ]; then
    bad "Check 1: the witness recorded ZERO acknowledgments — the harness saw nothing, so it proves nothing"
elif [ "$LOST" -eq 0 ]; then
    ok "Check 1: $ACKED acknowledged, 0 absent from the ledger (the current guarantee holds)"
else
    bad "Check 1: $LOST of $ACKED acknowledged events are ABSENT from the ledger"
fi

say ""
say "--- Check 4: service time, daemon-side, ACCEPTED traffic ---"
if ! "$PY" - "$WORK/samples.json" "$WORK/sampler.json" <<'SEOF'
import json, sys
rows = json.load(open(sys.argv[1]))["samples"]
try:
    rate = json.load(open(sys.argv[2]))
    print(f"  achieved rate: {rate['achieved_hz']} Hz over {rate['seconds']}s "
          f"({rate['n_samples']} samples)")
    if rate["achieved_hz"] < 25:
        print("  *** SAMPLER STARVED -- below half the requested 50Hz. These")
        print("  *** numbers are NOT a measurement; re-run on a quieter host.")
except Exception:
    print("  achieved rate: UNKNOWN (sampler wrote no summary)")
# A "busy run" is a maximal stretch where the sampler saw the SAME syscall
# continuously -- otis's structure. -1 is "could not read", excluded rather
# than counted as a stall.
runs, cur, start = [], None, None
for ts, sc in rows:
    if sc != cur:
        if cur is not None and cur >= 0 and start is not None:
            runs.append((cur, (ts - start) / 1e6))
        cur, start = sc, ts
runs = [r for r in runs if r[1] >= 50]          # >=50ms, otis's busy-run floor
runs.sort(key=lambda r: r[1])
n = len(runs)
p95 = runs[int(n * 0.95)][1] if n else 0.0
print(f"  samples      : {len(rows)}")
print(f"  busy runs    : {n}  (>=50ms)")
print(f"  p95 duration : {p95:.0f} ms")
print(f"  max duration : {runs[-1][1]:.0f} ms" if n else "  max duration : n/a")
SEOF
then
    # A check that CRASHED must not leave the harness reporting FAIL=0. The
    # first build did exactly that -- a JSONDecodeError traceback printed above
    # a clean PASS=3 FAIL=0 -- which is a gate scoring clean on its own failure.
    bad "Check 4: the service-time analysis did not complete (see traceback above)"
else
    ok "Check 4: the service-time analysis completed"
fi

say ""
say "--- Check 2: WAL bound ---"
# 4 MiB is the ceiling accepted on #1693 (issuecomment-5768778429); it is
# written here rather than imported so the same harness runs against a
# checkout that predates `claudlobby.plane.wal` (#1905's before arm).
if [ "$HOLD_READER" -eq 1 ]; then
    _wal_rung="$(grep -E '^\[(ok|ATTENTION)\] wal' "$WORK/doctor.txt" 2>/dev/null || true)"
    say "  doctor read   : WAL ${_doctor_wal:-unreadable} bytes, reader pid $READER_PID holding, daemon pid $DAEMON_PID"
    say "  doctor says   : ${_wal_rung:-<no wal rung>}"
    if [ -z "$_doctor_wal" ] || [ "$_doctor_wal" -le 4194304 ]; then
        bad "Check 2 (#1905): the WAL had not passed the 4 MiB ceiling when the doctor read it, so the read proves nothing"
    elif [ -z "$_wal_rung" ]; then
        bad "Check 2 (#1905): nothing reports the WAL -- plane doctor has no wal rung"
    else
        # The pid is bounded on the right, or pid 12 would match pid 123.
        case "$_wal_rung" in
            *"pid $DAEMON_PID,"*|*"pid $DAEMON_PID:"*) bad "Check 2 (#1905): plane doctor names the DAEMON (pid $DAEMON_PID) as a holder" ;;
            "[ATTENTION] wal"*"pid $READER_PID,"*|"[ATTENTION] wal"*"pid $READER_PID:"*) ok "Check 2 (#1905): plane doctor flags the WAL and names the held reader (pid $READER_PID), not the daemon" ;;
            "[ATTENTION] wal"*) bad "Check 2 (#1905): plane doctor flags the WAL but does not name the held reader (pid $READER_PID)" ;;
            *) bad "Check 2 (#1905): plane doctor reads a ${_doctor_wal}-byte WAL as ok" ;;
        esac
    fi
fi
if [ "$RELEASE_AFTER" -gt 0 ]; then
    if "$PY" - "$WORK/samples.json" "$WORK/release.mono" <<'REOF'
import json, sys
CEIL = 4 * 1024 * 1024
doc = json.load(open(sys.argv[1]))
wal, calls = doc["wal"], doc["samples"]
try:
    rel = int(open(sys.argv[2]).read())
except (OSError, ValueError):
    print("  release      : the reader never recorded letting go"); sys.exit(1)
held = [s for t, s in wal if t < rel]
after = [(t, s) for t, s in wal if t >= rel]
back = next(((t - rel) / 1e9 for t, s in after if s <= CEIL), None)
print(f"  at release   : {held[-1] if held else 'n/a'} bytes after {len(held)}s held")
if back is None:
    print(f"  after release: never back under the ceiling in {len(after)} samples"); sys.exit(1)
tail = [s for t, s in after if (t - rel) / 1e9 >= back]
print(f"  after release: under the ceiling within {back:.1f}s (1 Hz samples); max after that {max(tail)} bytes")
# the catch-up checkpoint: the longest single-syscall run in the 10s after release
runs, cur, start = [], None, None
for t, sc in calls:
    if sc != cur:
        if cur is not None and cur >= 0 and start is not None and start >= rel and start - rel <= 10e9:
            runs.append((t - start) / 1e6)
        cur, start = sc, t
print(f"  catch-up     : longest busy run in the 10s after release {max(runs) if runs else 0:.0f} ms")
sys.exit(0 if back <= 10 and max(tail) <= CEIL else 1)
REOF
    then ok "Check 2b (#1905): the WAL came back under the ceiling once the reader let go"
    else bad "Check 2b (#1905): the WAL did not come back under the ceiling within 10s of the release"
    fi
fi
if "$PY" -c "
import json,sys; v=json.load(open('$WORK/verdict.json'))
if not v['wal_readable']:
    print('  UNREADABLE — the WAL samples could not be parsed:', v['wal_error'])
    print('  This is NOT \'the WAL stayed at 0\'. No bound is measured.')
    sys.exit(1)
print(f\"  wal max      : {v['wal_max']} bytes\")
print(f\"  wal final    : {v['wal_final']} bytes\")
print(f\"  collapses->0 : {v['wal_collapses_to_zero']}  (TRUNCATE checkpoint fingerprint)\")
"; then ok "Check 2: WAL samples measured"; else bad "Check 2: WAL samples unreadable — nothing measured"; fi
say ""
say "  INCOMPLETE against unchanged code, deliberately, and in the same sense"
say "  Check 3 is. This MEASURES the WAL; it does not BOUND it. Neither of the"
say "  two specified failure shapes is asserted -- never returns to baseline,"
say "  and crosses a ceiling before returning. The ceiling is not invented here"
say "  on purpose: the method derives it from an acceptable loss WINDOW times"
say "  the measured ingest rate, and nobody has set that policy number. Under"
say "  per-batch-close the cadence is one checkpoint per batch, so there is no"
say "  interesting bound to assert yet. The fix PR is where the cadence becomes"
say "  a choice, and that is where the assertion belongs."

say ""
say "--- Check 3: durability window ---"
say "  Against per-batch-close code the window is expected to be ZERO: the"
say "  checkpoint happens inside the call that produces the outcomes, so an"
say "  ok:True is already fsync'd. Check 1's loss count IS this measurement."
say "  A fix that widens it must state the worst case in wall-clock terms."
say ""
say "  BOUND — what SIGKILL can and cannot establish. Killing the daemon tests"
say "  durability against DAEMON death: the WAL is a file, and its contents"
say "  survive the process regardless of whether anything was fsync'd. The"
say "  ruling on this issue is about ok:True surviving HOST death, which is"
say "  what an fsync buys and what this harness does NOT simulate. So a zero"
say "  in Check 1 means NO ACKNOWLEDGED EVENT IS LOST WHEN THE DAEMON DIES."
say "  It is not evidence about power loss, and must not be cited as if it"
say "  were. Testing that needs a host-level fault (power cut or a VM snapshot"
say "  discarding the page cache) and is named here as a gap, not guessed past."
say ""
say "  BOUND — traffic shape. This control is ONE synthetic client, batch size"
say "  1, no concurrent load. That is a property of the harness, not a claim"
say "  about production checkpoint frequency under real mixed batch sizes and"
say "  21 bots. It does not touch Check 1, which is binary regardless of"
say "  traffic; it bounds how far the events-per-second figure travels."

# --- the isolation held, asserted after the fact ---------------------------
say ""
if [ -n "${_real_before:-}" ]; then
    _real_after="$(stat -c %Y "$REAL_DB" 2>/dev/null)"
    if [ "$_real_before" = "$_real_after" ]; then
        ok "isolation: the real plane's mtime is unchanged ($REAL_DB)"
    else
        bad "isolation: the REAL plane was written during this run"
    fi
else
    ok "isolation: no real plane exists at this checkout to disturb"
fi

say ""
say "PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ] || exit 1
exit 0
