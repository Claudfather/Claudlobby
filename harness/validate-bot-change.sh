#!/bin/bash
# validate-bot-change.sh — the Deliver → Add config → Recompose → Observe loop,
# made runnable for the observability/trust-loop behaviors.
#
# Unit tests prove COMPOSITION (the env var lands in bot.conf). Only running the
# code proves BEHAVIOR (the event actually fires). This harness stands up a
# throwaway bot + tmux sessions in a temp root, drives the observability sweep,
# and ASSERTS that activity_stuck + overdue_dispatch events are emitted and that
# the manager is notified — no Claude auth or real fleet required.
#
# Use it as the "Observe" step when changing observability behavior, and as the
# worked example of the loop for other bot-behavior changes (see
# documentation/validating-bot-changes.md).
#
# Usage: PLANE_EMIT_CLI=/selected/venv/bin/claudlobby bash harness/validate-bot-change.sh
#   Exit 0 = all observations matched intent, 1 = a behavior did not fire.
set -euo pipefail
# A host override is operator state, never input to disposable scenarios (#2145 B9).
export CLAUDLOBBY_HOST_SYSTEM_YAML=/nonexistent/claudlobby-harness-host.yaml

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../claudlobby/_runtime_scripts" && pwd)"
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"

if ! command -v tmux >/dev/null 2>&1; then
    echo "validate-bot-change: tmux required (it backs the observe step)" >&2
    exit 2
fi
if ! command -v node >/dev/null 2>&1; then
    echo "validate-bot-change: node required for native bridge process fixtures" >&2
    exit 2
fi

# --- Per-bot socket isolation (mirror production) ----------------------------
# Each bot now runs its OWN tmux server. The scripts under test resolve a bot's
# socket via tmux_socket_for_bot(); for these hand-written bot.confs (BOT_SERVICE
# left empty) that resolves to the F2 test-harness fallback "tmux-<dir-slug>",
# which only applies when FLEET_NAME is unset — so unset it here. Then shadow
# `tmux` so every session op in THIS harness lands on that session's private
# server (-L tmux-<name>), matching what the scripts resolve. The scripts call
# "$_TMUX_BIN" in their own subprocesses, so this function never affects them.
unset FLEET_NAME
# Also drop an ambient CLAUDE_FLAGS: the fixture bot.confs deliberately omit it
# (minimal composed-looking confs), so a dev's exported CLAUDE_FLAGS would leak
# into the start-bot.sh boots and MASK a regression that CI (clean env) exposes.
unset CLAUDE_FLAGS

# Compress the pane-send budgets. Every pane a send must LAND in is a stand-in
# that draws an input box and consumes what is typed (VAL_BOX below): since
# #1236 a send presses Enter only once the box SHOWS the payload, so a `cat` or
# `sleep` pane, which draws none, is correctly never submitted to. The budgets
# bound the waits for a box or a payload a stand-in will never draw: the 12s
# recovery poll a never-drawn send earns, and the 10s wait for the payload to
# show, which a pane left without a box would pay on every send before failing;
# compressed, such a send fails in a second instead of slowing the run (the
# 45s readiness budget timed out this harness at 120s when only it was
# compressed). PANE_READY_TICKS is deliberately NOT set: start-bot arms its own
# per-call value, and every other caller runs at the production default.
# Nothing about the behaviour under test changes; only the waits. The real
# budgets are exercised against real boots in harness/boot-strand-sampler.sh,
# and the unit contract is pinned in tests/test_pane_send_verified.sh.
export PANE_READY_POLL_S=0.05 PANE_RECOVER_TICKS=2 PANE_SEND_SHOWN_TICKS=5 PANE_SEND_SETTLE_S=0
# Pin the escalation chat id for the WHOLE run (#846). fleet-pulse's critical
# alerts do NOT travel through MANAGER_TMUX — the isolation this harness provides
# by shadowing tmux — they go straight out via tg-post.sh, keyed on this var. So
# every fleet-pulse invocation below inherits the real fleet chat unless it is
# overridden, and the send is `2>/dev/null || true`, so a harness run that reaches
# production succeeds silently. It has: a two-throwaway-bot scenario crosses the
# session_missing threshold of 2 and paged a human.
#
# Run-wide, not per call site: the harness drives fleet-pulse from ten places and
# only the one scenario that deliberately tests escalation used to set this.
# Isolation is the default here; that scenario re-exports the same fake id
# explicitly, which is the shape it should have had from the start.
export FLEET_PULSE_ESCALATION_CHAT_ID="-100999"
# ...and its declared sender (#1771): an escalation chat with no partner is
# refused, so without this no alert in the harness would even be attempted.
export FLEET_PULSE_ESCALATION_STATE_DIR="/nonexistent/escalation-sender"
vsock() { if [ "$1" = valrb ] || [ "$1" = valmp ]; then printf 'tmux.%s' "$1"; else printf 'tmux-%s' "$1"; fi; }
tmux() {
    local i sock=""
    local -a a=("$@")
    for ((i = 0; i < ${#a[@]}; i++)); do
        case "${a[i]}" in
            -t | -s) [ $((i + 1)) -lt ${#a[@]} ] && sock="$(vsock "${a[i + 1]}")"; break ;;
        esac
    done
    if [ -n "$sock" ]; then
        command tmux -L "$sock" "$@"
    else
        command tmux "$@"
    fi
}

FLEET="valfleet"
BOT="valbot"
MGR="valmgr"
IBOT="validle"
BUSY="valbusy"
SBOT="valsubmit"
MBOT="valmarker"
ROOT="$(mktemp -d "${TMPDIR:-/tmp}/claudlobby-validate.XXXXXX")"
ROOT="$(cd "$ROOT" && pwd -P)"
# #586: a per-run tmux namespace. Concurrent runs (parallel reviews, pytest)
# otherwise share ${TMUX_TMPDIR:-/tmp}/tmux-<uid>/ and collide on the fixed
# per-session socket names (tmux-<name>) — duplicate-session aborts, and one
# run's cleanup kill-server tears down the other's live sessions. Exporting
# TMUX_TMPDIR moves every socket — the harness's own clients AND the scripts
# under test, which inherit the env when resolving the same names — into a
# run-private dir. Literal /tmp, not $TMPDIR: socket paths must stay within
# sun_path (108 bytes) on hosts with long TMPDIRs (macOS /var/folders,
# per-session scratch dirs). Contract for the fixture bot.confs below: they
# must NOT carry the composed "export TMUX_TMPDIR=/tmp" pin (composer.py) —
# keepalive/start-bot SOURCE bot.conf, and a sourced pin would yank the
# scripts under test back into the shared namespace mid-run.
TMUX_TMPDIR="$(mktemp -d /tmp/claudlobby-validate-sock.XXXXXX)"
export TMUX_TMPDIR
# fleet-pulse resolves bots via resolve_bots_dir <fleet> = local/<fleet>/runtime/bots.
BOT_DIR="$ROOT/local/$FLEET/runtime/bots/$BOT"
install_error_trap "$BOT_DIR"
EVENTS="$BOT_DIR/data/events"   # the marker/idle files still live under data/; no event file does (F18 R1)

# ---------------------------------------------------------------------------
# The plane is the ONLY record every claudlobby/_runtime_scripts/ door writes (F18 closure, R1). No
# door appends a JSONL row any more, so every observation this harness makes
# of a fleet event, a dispatch or a report is read back FROM THE PLANE, and
# every ledger row it used to seed is seeded AS PLANE ROWS instead.
#
# Every door emits through claudlobby/_runtime_scripts/plane-emit.sh to its root's private daemon.
# Each throwaway root gets its own db and short socket (sun_path is 104 bytes
# on macOS). The CLI remains selected for fixture seeding and Plane reads.
# ---------------------------------------------------------------------------
VAL_REPO="$(cd "$LIB_DIR/../.." && pwd)"
# The stand-in for every pane a send must land in (the budgets above): an input
# box that echoes what is typed and submits it on the Enter. `--chrome` draws
# Claude Code's border and footer below the prompt line. An absolute python3, so
# a stub claude run by start-bot, which rebuilds PATH, still finds it.
VAL_BOX="$(printf '%q %q' "$(type -P python3)" "$VAL_REPO/tests/fixtures/input-box-stub.py")"
# val_box_up <session> "<stub option>..." [<new-session option>...]: start a
# stand-in on its own server, through lib-common's harness_box_up, which returns
# once its box is drawn: keys typed into the pane before that are lost (#2139).
# One that does not come up is a setup read that could not run, so every check
# after it in its scenario is refused, naming it (harness_refuse).
val_box_up() {
    local session="$1" opts="$2" got
    shift 2
    got=$(harness_box_up "$(vsock "$session")" "$session" "$VAL_BOX${opts:+ $opts}" "$@") \
        || harness_refuse "the $session stand-in did not come up: $got"
}
# The pytest wrapper supplies its preflighted CLI. Hand callers must also select
# one explicitly; neither PATH nor a nearby checkout chooses this harness's code.
VAL_CLI="${PLANE_EMIT_CLI:-${CLAUDLOBBY_CLI:-}}"
if [[ "$VAL_CLI" != /* ]] || [ ! -x "$VAL_CLI" ]; then
    echo "validate-bot-change: set PLANE_EMIT_CLI to an executable absolute test CLI path" >&2
    exit 2
fi
VAL_PY="$(dirname "$VAL_CLI")/python"
if [ ! -x "$VAL_PY" ]; then
    echo "validate-bot-change: selected test CLI has no sibling Python: $VAL_PY" >&2
    exit 2
fi
export PLANE_EMIT_CLI="$VAL_CLI" CLAUDLOBBY_CLI="$VAL_CLI"
# The source-only helper commits this run's authored fixture before the public
# pulse owner admits it. No native service is installed by fixture preparation.
val_pulse() {  # <private-native-collaborators> <fleet>
    local native="$1" fleet="$2" root="$CLAUDLOBBY_ROOT"
    printf '%s\n' "$(cd "$root" && pwd -P)" > "$root/.claudlobby-harness-root"
    "$VAL_PY" "$VAL_REPO/harness/compose.py" --root "$root" --fleet "$fleet" \
        --record-plane --pulse --native-dir "$native"
}
# This is a source harness: these selected assets belong to its isolated export.
export CLAUDLOBBY_NATIVE_DIR="$LIB_DIR" CLAUDLOBBY_LIBRARY_DIR="$VAL_REPO/library"
# This directory was just allocated by mktemp and belongs to this run. A
# PID-derived name directly under /tmp could already name another listener.
export PLANE_SOCKET="$TMUX_TMPDIR/plane.sock"
[ ! -e "$PLANE_SOCKET" ] || { echo "validate-bot-change: scratch Plane socket already exists" >&2; exit 2; }
# Every door reads its root from the environment (the shim defaults to its own
# parent dir otherwise — a stub lib dir sourced from this shell would land rows
# in the checkout). Scenarios with their own root pass theirs inline.
export CLAUDLOBBY_ROOT="$ROOT"
# The fleet anchor for the doors. Production's timer units stamp
# CLAUDLOBBY_FLEET and a session's bot.conf carries FLEET_NAME; a hand-run
# script carries neither, and a fleet event with no fleet is NOT recorded.
# The harness plays the unit: CLAUDLOBBY_FLEET, never FLEET_NAME (the
# socket-fallback contract above needs FLEET_NAME unset).
export CLAUDLOBBY_FLEET="$FLEET"

# Only this source harness initializes its private recording databases.
# Ordinary emitters and daemon startup require an already applied schema.
# Keep this after CLI validation so a refused selection creates no database.
val_initialize_plane() {
    "$VAL_PY" -I -B - "$VAL_REPO" "$1" <<'VALINITPY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tests.plane_setup import initialize_plane
initialize_plane(Path(sys.argv[2]))
VALINITPY
}
val_initialize_plane "$ROOT"

# These legacy behavioral fixtures do not activate a sealed release. Exercise
# real start/watchdog bodies with an explicit, private admission collaborator;
# tests/test_native_admission.py and test_unit_admission.py own real refusal.
# Never overwrite the checked-out or installed guard, even in a source export.
# The stdlib native readers accept only claudlobby/_runtime_scripts/ inside
# their selected package, found through realpath. Link every source script so
# they bind to the exact source tree; only the admission guard is a private,
# writable file for this fixture's override.
mkdir "$ROOT/lib"
for _val_script in "$LIB_DIR"/*; do
    [ "${_val_script##*/}" = runtime-admission.sh ] && continue
    ln -s "$_val_script" "$ROOT/lib/${_val_script##*/}"
done
LIB_DIR="$ROOT/lib"
# The private admission collaborator still supplies the selected interpreter
# that start-bot's boot timer uses after admission. The real adapter binds the
# same variable after proving its sealed CLI; this source fixture already
# preflighted PLANE_EMIT_CLI and deliberately bypasses only that release gate.
printf '%s\n' 'native_admission() { _NATIVE_ADMISSION_PYTHON="${PLANE_EMIT_CLI%/*}/python"; [ -x "$_NATIVE_ADMISSION_PYTHON" ]; }' \
    > "$LIB_DIR/runtime-admission.sh"
export CLAUDLOBBY_NATIVE_DIR="$LIB_DIR"

# Every plane read below goes through the shipped stdlib doors, and a read that
# cannot run is REFUSED rather than read as empty: its reason lands in the
# refusal ledger, and every check after it in its scenario fails naming it
# (harness_check). Empty output from a read that ran means nothing was
# recorded; from a read that could not run it means nothing at all, and a check
# expecting ABSENCE would pass on it (#1777). So every plane read goes through
# val_read, directly or through a reader below, and no read is consumed past
# the next val_scenario (both ratcheted in tests/test_validate_harness_reads.py).
# Readers always return 0: `set -e` is armed here.
HARNESS_REFUSALS="$ROOT/.harness-refusals"
: > "$HARNESS_REFUSALS"
VAL_READ_ERR="$ROOT/.harness-read.err"
# val_read <what> <cmd...>: run one read, stdout passed through; on a non-zero
# exit, refuse with <what> and the end of the reader's own stderr, where a
# traceback keeps its exception. VAL_READ_QUIET=1 drops the refusal. A caller
# that checks the reader's stderr itself points VAL_READ_ERR at its own file.
val_read() {
    local what="$1" rc=0
    shift
    "$@" 2> "$VAL_READ_ERR" || rc=$?
    if [ "$rc" -ne 0 ] && [ -z "${VAL_READ_QUIET:-}" ]; then
        harness_refuse "$what (rc $rc): $(tail -c 400 "$VAL_READ_ERR")"
    fi
    return 0
}
# val_poll <tries> <pause> <read...>: repeat a read quietly until it prints a
# count of at least 1, for a row that lands in the background. Its misses are
# not refusals; when the tries run out, one more read is the one scored.
val_poll() {
    local tries="$1" pause="$2" got i=0
    shift 2
    while [ "$i" -lt "$tries" ]; do
        got=$(VAL_READ_QUIET=1 "$@")
        if [ "${got:-0}" -ge 1 ] 2>/dev/null; then
            printf '%s\n' "$got"
            return 0
        fi
        sleep "$pause"
        i=$((i + 1))
    done
    "$@"
}
# val_probe <cmd...>: a call whose refusal IS the answer (a door called the
# wrong way on purpose), so nothing is recorded. Sets PROBE_RC and PROBE_OUT,
# and leaves its stderr in $VAL_READ_ERR.
val_probe() {
    PROBE_RC=0
    PROBE_OUT=$("$@" 2> "$VAL_READ_ERR") || PROBE_RC=$?
}
# val_scenario "<title>": a scenario's header, and its boundary for the refusal
# ledger (harness_scenario). A refusal ends with the scenario whose checks
# reported it, so every check that consumes a read comes before the next
# val_scenario: a section that goes on reading an earlier scenario's rows is
# part of that scenario and prints a plain header.
val_scenario() {
    harness_scenario
    echo ""
    echo "=== $1 ==="
}
# val_diag <read...>: a DIAGNOSTIC read (val_events, val_sql), dumped after a
# check failed and scored by no check. It prints the rows, indented, then what
# the reader said on stderr, which is why it could not run if it could not. It
# records no refusal: nothing is scored on it, and a refusal no check reports
# carries into the next scenario, onto checks that never read it.
val_diag() {
    VAL_READ_QUIET=1 "$@" | sed 's/^/    /'
    sed 's/^/    [stderr] /' "$VAL_READ_ERR" 2>/dev/null || true
}

# val_replayed <root>: hold a read until <root>'s daemon has replayed every
# batch staged there before it. An emit is staged, not committed, when its send
# misses the socket's deadline and for the 60 s cooldown after a miss, and the
# daemon replays the staged queue about once a second: a read that does not
# wait misses a row its writer recorded, and an absence check passes on it
# (#2274). It waits for the batches present at the call, never for an empty
# queue, which a root with live writers may not reach. It gives up once no batch
# has left the stage for VAL_REPLAY_STALL_S. The daemon's loop is serial: a
# socket request or a replay holds it for at most six lock retries at the 5 s
# busy timeout (about 32 s) before its batch is committed or spooled, and a
# failed replay is tried again after 30 s, so a stage where nothing moves for
# 70 s is not being replayed. It never waits for a row the daemon holds for
# later: a spooled batch (replayed at its next drain) or a stage whose writer
# died before renaming it (an hour on). Those, a batch given up on and a queue
# it cannot list refuse this read and every later read of the root, at once.
# VAL_READ_QUIET=1 drops the refusal.
VAL_REPLAY_STALL_S="${VAL_REPLAY_STALL_S:-70}"
VAL_UNREPLAYED="$ROOT/.harness-unreplayed"
val_replayed() {
    local q="$1/state/plane" f p pending="" left n was=-1 since held=0 first="" why=""
    for f in "$q"/staged/*.batch; do
        [ -e "$f" ] || continue
        if [ -s "$VAL_UNREPLAYED" ] && grep -qxF "$f" "$VAL_UNREPLAYED"; then
            held=$((held + 1)); first="${first:-${f##*/}}"; why="given up on at an earlier read"
        else
            pending="$pending$f"$'\n'
        fi
    done
    # A batch given up on is still staged: nothing is replaying, so no newer one moves.
    [ "$held" -eq 0 ] || pending=""
    while [ -n "$pending" ]; do
        left="" n=0
        while IFS= read -r f; do
            [ -n "$f" ] && [ -e "$f" ] || continue
            left="$left$f"$'\n'
            n=$((n + 1))
        done <<< "$pending"
        pending="$left"
        [ "$n" -eq "$was" ] || { was=$n; since=$SECONDS; }
        if [ -n "$pending" ] && [ $((SECONDS - since)) -ge "$VAL_REPLAY_STALL_S" ]; then
            printf '%s' "$pending" >> "$VAL_UNREPLAYED"
            IFS= read -r f <<< "$pending"
            held=$((held + n)) first="${f##*/}" why="nothing left the stage in ${VAL_REPLAY_STALL_S}s"
            break
        fi
        [ -z "$pending" ] || sleep 0.2
    done
    for f in "$q/staged" "$q/spool" "$q"/spool/*.json "$q"/spool/*.json.inflight.* "$q"/staged/.*.tmp; do
        [ -e "$f" ] || continue
        if [ "$f" = "$q/staged" ] || [ "$f" = "$q/spool" ]; then
            if [ -d "$f" ] && [ -r "$f" ] && [ -x "$f" ]; then continue; fi
            p="its queue cannot be listed"
        else
            p="${f%.tmp}"   # a temp stage ends in its writer's pid: a live writer is still writing it
            if [ "$p" != "$f" ] && kill -0 "${p##*.}" 2>/dev/null; then continue; fi
            p="held for a later drain or replay"
        fi
        held=$((held + 1)); first="${first:-${f##*/}}"; why="${why:-$p}"
    done
    if [ "$held" -gt 0 ] && [ -z "${VAL_READ_QUIET:-}" ]; then
        [ "$held" -eq 1 ] && f=entry || f=entries
        harness_refuse "$held $f under $q not replayed, $why (first: $first)"
    fi
    return 0
}

# val_events <root> <fleet> [bot|fleet|""] [type] [since-iso]: the fleet's
# events rendered as the legacy JSONL rows, oldest first, from the plane — so
# every grep this harness ever made on a fleet-<day>.jsonl works unchanged on
# the output. A bot's own events by name; the fleet-level receipts (the old
# fleet-anchored plane row) as "fleet"; empty = nothing recorded. It reads
# once the batches staged under its root are replayed (val_replayed).
val_events() {
    local root="$1" fleet="$2" bot="${3:-}" type="${4:-}" since="${5:-}"
    val_replayed "$root"
    set -- --root "$root" --events --fleet "$fleet"
    [ -n "$bot" ] && set -- "$@" --bot "$bot"
    [ -n "$type" ] && set -- "$@" --type "$type"
    [ -n "$since" ] && set -- "$@" --since "$since"
    val_read "events of $fleet${bot:+/$bot}${type:+ ($type)}" \
        python3 -S -E "$LIB_DIR/plane-lookup.py" "$@"
}
# The harness programs open a throwaway root's plane the way every stdlib
# reader does (plane-readers.connect: read-only, the schema probed), never
# through the sqlite3 CLI, which a host need not have. read(query) runs one
# query on it; a failure exits nonzero with one line naming it, never a
# stand-in answer. Argv: <lib dir> <root> <query args...>.
VAL_PLANE_PY='import importlib.util, sys
spec = importlib.util.spec_from_file_location("plane_readers", sys.argv[1] + "/plane-readers.py")
readers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(readers)
def read(query):
    try:
        return query(readers.connect(sys.argv[2]))
    except Exception as exc:
        sys.exit("%s: %s" % (type(exc).__name__, exc))
'
# val_restarts <root> <fleet> <bot>: the RESTARTs in a bot's keepalive
# entries, through plane-readers.keepalive_entries, the reader `claudlobby
# uptime` consumes.
VAL_RESTARTS_PY="$VAL_PLANE_PY"'print(read(lambda conn: sum(
    1 for _, state in readers.keepalive_entries(conn, sys.argv[3], sys.argv[4], None)
    if state == "RESTART")))'
val_restarts() {
    val_read "keepalive entries of $2/$3" python3 -S -E -c "$VAL_RESTARTS_PY" "$LIB_DIR" "$1" "$2" "$3"
}
# val_sql <root> <sql>: one read of a throwaway root's plane. Rows print as the
# sqlite3 CLI's list mode printed them, columns joined by "|" and NULL as
# empty, so every caller parses them unchanged.
VAL_SQL_PY="$VAL_PLANE_PY"'for row in read(lambda conn: conn.execute(sys.argv[3]).fetchall()):
    print("|".join("" if v is None else str(v) for v in row))'
val_sql() {
    val_read "plane read" python3 -S -E -c "$VAL_SQL_PY" "$LIB_DIR" "$1" "$2"
}
# val_iso <epoch>: the instant as the doors stamp it.
val_iso() { epoch_to_iso_utc "$1"; }

# val_backdate <file> <seconds-ago>: set a file mtime N seconds into the past,
# portably, creating the file if absent.
#
# The spec for #934 cites a `touch -d "25 hours ago"` idiom as already in use in
# this harness. It is not: grep -c "touch -d" returns 0. That form is GNU-only.
# The one place this repo does backdate (tests/test_idle_markers.sh) uses
# `date -v-10M`, which is BSD-only and degrades to `touch -t ""` on Linux.
# Neither form is portable and this repo targets macOS /bin/bash 3.2 as well.
#
# `touch -t CCYYMMDDhhmm.SS` is POSIX, so only the epoch-to-stamp conversion
# needs a branch: date -d @EPOCH on GNU, date -r EPOCH on BSD. Failing loudly
# beats returning a wrong mtime, because every caller here is asserting on an
# age and a silent no-op would make the assertion pass for the wrong reason.
val_backdate() {
    local f="${1:?val_backdate: <file> required}"
    local secs="${2:?val_backdate: <seconds-ago> required}"
    local target stamp
    target=$(( $(date +%s) - secs ))
    stamp=$(date -d "@$target" +%Y%m%d%H%M.%S 2>/dev/null) \
        || stamp=$(date -r "$target" +%Y%m%d%H%M.%S 2>/dev/null) \
        || { echo "val_backdate: neither GNU nor BSD date branch worked" >&2; return 1; }
    [ -e "$f" ] || : > "$f"
    touch -t "$stamp" "$f"
}
# val_plane_ready <root> <fleet>: initialize a private plane, then seed its
# first fleet-level receipt through the real door, and return once the plane
# holds it (val_replayed). A fleet with no manifest gets a
# deliberately EMPTY low-level fixture (not a loadable FleetConfig):
# parse_fleet_bots reads an empty bots map exactly like a missing
# file — every dir is scanned, as before). Nothing is declared: since the F18
# closure (R3) every reader reads the plane alone, no flag, no declaration.
val_plane_ready() {
    local root="$1" fleet="$2" fdir
    val_initialize_plane "$root"
    fdir="$(CLAUDLOBBY_ROOT="$root" resolve_fleet_dir "$fleet" 2>/dev/null || true)"
    [ -n "$fdir" ] || fdir="$root/local/$fleet"
    mkdir -p "$fdir"
    [ -f "$fdir/fleet.yaml" ] || printf 'fleet:\n  name: %s\n  bots: {}\n' "$fleet" > "$fdir/fleet.yaml"
    CLAUDLOBBY_ROOT="$root" CLAUDLOBBY_FLEET="$fleet" emit_fleet_event validate_started harness '{}' "" >/dev/null 2>&1 || true
    val_replayed "$root"
    mkdir -p "$root/state" "$fdir/runtime"
}
# val_link_plane_shim <libdir>: a stub lib dir that carries a symlinked or
# copied lib-common.sh reaches the shim by ITS OWN path, so the shim and the
# stdlib readers the doors consult must sit beside it.
val_link_plane_shim() {
    local d="$1" f
    for f in plane-emit.sh plane-socket-client.py plane-lookup.py plane-readers.py dispatch-overdue.py; do
        [ -e "$d/$f" ] || ln -s "$LIB_DIR/$f" "$d/$f"
    done
}
# val_seed_dispatch <root> <fleet> <manager> <bot> <task_id> <dispatched_epoch> [expected_epoch] [body]:
# the construct triple + transmission the REAL dispatch door emits, at the
# instants given — the plane's twin of the ledger row this harness used to
# printf (the ids derive from the row, so a re-seed is a duplicate, never a
# second dispatch).
val_seed_dispatch() {
    local root="$1" fleet="$2" mgr="$3" bot="$4" tid="$5" at="$6" exp="${7:-}" body="${8:-task $5}"
    local wi asg msg iso f deadline="" safe_body
    wi="wi_$(sha256_hex32 "wi:$fleet:$bot:$tid:$at")"
    asg="asg_$(sha256_hex32 "asg:$fleet:$bot:$tid:$at")"
    msg="msg_$(sha256_hex32 "msg:$fleet:$bot:$tid:$at")"
    iso="$(val_iso "$at")"
    safe_body="$(json_escape "$body")"
    [ -n "$exp" ] && deadline=",\"expected_by\":\"$(val_iso "$exp")\""
    f="$(safe_mktemp)"
    cat > "$f" <<JSON
{"events":[
{"event_type":"work_item","emitter":"dispatch-task","source_ref":"dispatch-log:$tid","fleet":"$fleet","occurred_at":"$iso","payload":{"work_item_id":"$wi","title":"$safe_body","created_by":"bot:$fleet/$mgr","workstream_id":"ws-test"}},
{"event_type":"assignment","emitter":"dispatch-task","source_ref":"dispatch-log:$tid","fleet":"$fleet","occurred_at":"$iso","payload":{"assignment_id":"$asg","work_item_id":"$wi","assignee":"bot:$fleet/$bot","assigned_by":"bot:$fleet/$mgr"$deadline,"dispatch_msg_id":"$msg"}},
{"event_type":"communication","emitter":"dispatch-task","source_ref":"dispatch-log:$tid","fleet":"$fleet","occurred_at":"$iso","payload":{"msg_id":"$msg","sender":"bot:$fleet/$mgr","recipient_raw":"$bot","message_class":"task_request","command_type":"task","work_item_id":"$wi","assignment_id":"$asg","body":"$safe_body"}},
{"event_type":"transmission","emitter":"dispatch-task","fleet":"$fleet","occurred_at":"$iso","payload":{"msg_id":"$msg","attempt_no":1,"carrier":"tmux","destination":"$bot","state":"pane_submitted"}}
]}
JSON
    "$VAL_CLI" --root "$root" plane emit-batch --require-commit --file "$f" >/dev/null 2>&1 \
        || harness_refuse "seeding dispatch $tid for $bot was not committed"
    rm -f "$f"
}
# val_seed_report <root> <fleet> <bot> <task_id|""> <status> <epoch> [summary] [manager]:
# the report communication + what the REAL report door lands with it — the
# task event on the assignment carrying <task_id> for <bot> when the plane
# holds one, else the report_status marker a report that resolved nothing
# carries (the idle-worker check reads either) — the twin of a report ledger row.
val_seed_report() {
    local root="$1" fleet="$2" bot="$3" tid="$4" status="$5" at="$6" summary="${7:-x}" mgr="${8:-$MGR}"
    local msg iso ids wi asg link="" ev="" f ref safe_summary
    msg="msg_$(sha256_hex32 "rmsg:$fleet:$bot:$tid:$at:$status")"
    iso="$(val_iso "$at")"; ref="report-back:$msg"; safe_summary="$(json_escape "$summary")"
    if [ -n "$tid" ]; then
        ids=$(val_read "task-id lookup of $tid" python3 -S -E "$LIB_DIR/plane-lookup.py" \
            --root "$root" --task-id "$tid" --assignee "bot:$fleet/$bot")
        if [ -n "$ids" ]; then
            wi=${ids%% *}; ids=${ids#* }; asg=${ids%% *}
            link="\"work_item_id\":\"$wi\",\"assignment_id\":\"$asg\","
        fi
    fi
    case "$status" in
        completed) ev=completed ;; failed) ev=failed ;; blocked) ev=returned_blocked ;; progress) ev=progress ;;
    esac
    f="$(safe_mktemp)"
    {
        printf '{"events":[{"event_type":"communication","emitter":"report-back","source_ref":"%s","fleet":"%s","occurred_at":"%s","payload":{"msg_id":"%s","sender":"bot:%s/%s","recipient":"bot:%s/%s","recipient_raw":"%s","message_class":"report",%s"body":"%s"}}' \
            "$ref" "$fleet" "$iso" "$msg" "$fleet" "$bot" "$fleet" "$mgr" "$mgr" "$link" "$safe_summary"
        if [ -n "$link" ] && [ -n "$ev" ]; then
            printf ',{"event_type":"task","emitter":"report-back","source_ref":"%s","fleet":"%s","occurred_at":"%s","payload":{%s"event":"%s","actor":"bot:%s/%s","summary":"%s"}}' \
                "$ref" "$fleet" "$iso" "$link" "$ev" "$fleet" "$bot" "$safe_summary"
        elif [ -n "$ev" ] && [ "$ev" != progress ]; then
            printf ',{"event_type":"system","emitter":"report-back","source_ref":"%s","fleet":"%s","occurred_at":"%s","payload":{"event":"report_status","subject_kind":"actor","subject":"bot:%s/%s","data":{"status":"%s","msg_id":"%s"}}}' \
                "$ref" "$fleet" "$iso" "$fleet" "$bot" "$status" "$msg"
        fi
        printf ']}\n'
    } > "$f"
    "$VAL_CLI" --root "$root" plane emit-batch --require-commit --file "$f" >/dev/null 2>&1 \
        || harness_refuse "seeding a $status report by $bot was not committed"
    rm -f "$f"
}

cleanup() {
    local rc=$?
    # Every line below must run, whatever fails. A killed parent leaves stdout
    # a broken pipe, so the first write below fails: SIGPIPE would end this
    # trap there, and, with that ignored, so would the run's set -e. Either way
    # not one server was torn down: how a killed run left its tmux servers and
    # plane daemons behind.
    set +e
    trap '' PIPE
    # set -e ends the run at a failed command, before the summary line, and the
    # ERR trap records that on the plane alone, which may be what could not be
    # read. So the output says it, and how far the run got.
    if [ -z "${VAL_SUMMARY_PRINTED:-}" ]; then
        printf '=== ABORTED (rc %s) after %s checks, before the summary: the command after the last line above failed ===\n' \
            "$rc" "$((${pass:-0} + ${fail:-0}))"
    fi
    # Per-bot servers must be torn down with kill-server, or empty servers leak.
    for _s in "$BOT" "$MGR" "$IBOT" "$BUSY" "$SBOT" "$MBOT" "${HBOT:-}" "${RB_SESSION:-}" "${MP_SESSION:-}" "${IDLEK:-}" "${SOCKB:-}" "${BUSYM:-}" "${BUSYP:-}" "${BRIEF:-}" "${BRIEFBUSY:-}" "${BRIEFNOSKILL:-}" "${BRIEFWAIT:-}" "${SINK:-}" "${TR_MGR:-}" "${CK2_BOT:-}" "${LK:-}"; do
        [ -n "$_s" ] && command tmux -L "$(vsock "$_s")" kill-server 2>/dev/null || true
    done
    # And every server whose socket is in this run's private dir (#586), named
    # in the list above or not: a session a later scenario starts under a name
    # the list does not carry would otherwise outlive the run.
    for _sock in "$TMUX_TMPDIR"/tmux-*/*; do
        [ -S "$_sock" ] && command tmux -S "$_sock" kill-server 2>/dev/null || true
    done
    # Bridge-hijack pollers are plain bun processes, not tmux panes — TERM any
    # still-alive ones so a mid-scenario abort never leaks a poller.
    # shellcheck disable=SC2086
    for _p in ${BH_PIDS:-}; do kill -TERM "$_p" 2>/dev/null || true; done
    # The #1002 boot probe installs a REAL systemd user unit. Torn down from the
    # trap and ONLY the trap, so an abort mid-scenario cannot leave an enabled
    # throwaway unit behind on a production host.
    if [ -n "${BP_SVC:-}" ]; then
        # BP_LOOP_SVCS: the #1769 crash-loop + long-stagger probes, started and
        # stopped on the SAME invocations as the boot probe (fixed-shape unit
        # names, no spaces). A crash-looping unit left behind would restart
        # forever, so stopping it here is the load-bearing line.
        if [ -n "${LB_SAMPLER_PID:-}" ]; then kill "$LB_SAMPLER_PID" 2>/dev/null || true; fi
        # shellcheck disable=SC2086
        systemctl --user stop "$BP_SVC" ${BP_LOOP_SVCS:-} >/dev/null 2>&1 || true
        rm -f "$HOME/.config/systemd/user/$BP_SVC.service"
        for _u in ${BP_LOOP_SVCS:-}; do rm -f "$HOME/.config/systemd/user/$_u.service"; done
        systemctl --user daemon-reload >/dev/null 2>&1 || true
        # shellcheck disable=SC2086
        systemctl --user reset-failed "$BP_SVC" ${BP_LOOP_SVCS:-} >/dev/null 2>&1 || true
        command tmux -L "$BP_SVC" kill-server 2>/dev/null || true
        for _u in ${BP_LOOP_SVCS:-}; do command tmux -L "$_u" kill-server 2>/dev/null || true; done
    fi
    # The plane leg's daemon is a plain background process (never a unit, so
    # it can never self-boot) — but an abort between its start and its inline
    # kill would leak it until reboot. Trap-owned teardown, same rule as the
    # boot probe above: the trap and ONLY the trap guarantees it.
    if [ -n "${PL_DPID:-}" ]; then
        # CONT first: the #1693 legs stop it, and a stopped process holds a
        # SIGTERM until it runs again.
        kill -CONT "$PL_DPID" 2>/dev/null || true
        kill "$PL_DPID" 2>/dev/null || true
    fi
    # Same rule for the #1485 fake stale daemon: a plain background python
    # holding a unix socket, leaked until reboot if an abort lands between
    # its start and its inline kill.
    if [ -n "${PL_STALE_PID:-}" ]; then
        kill "$PL_STALE_PID" 2>/dev/null || true
    fi
    for _p in ${VAL_PRIVATE_PLANE_PIDS:-}; do kill "$_p" 2>/dev/null || true; wait "$_p" 2>/dev/null || true; done
    for _d in ${VAL_PRIVATE_PLANE_SOCKDIRS:-}; do rm -rf "$_d" 2>/dev/null || true; done
    [ -n "${PL_ROOT:-}" ] && rm -rf "$PL_ROOT" 2>/dev/null
    [ -n "${PL_SOCKDIR:-}" ] && rm -rf "$PL_SOCKDIR" 2>/dev/null
    for _root in "$ROOT" "${RB_ROOT:-}" "${BP_ROOT:-}"; do
        [ -n "$_root" ] && rm -rf "$(dirname "$_root")/.harness-installation-${_root##*/}"
    done
    rm -rf "$ROOT" "${RB_ROOT:-}" "${WR_ROOT:-}" "${BP_ROOT:-}" "${SC_ROOT:-}" "${CK2_ROOT2:-}" "$TMUX_TMPDIR"
}
trap cleanup EXIT
# A signal ends the run through the EXIT trap, so a TERM (an operator stopping
# the run on a loaded host) tears it down too. A parent killed outright is seen
# at the run's next write, as the SIGPIPE of a pipe nobody reads, and ends it
# the same way. A SIGKILL to the run itself, which is what the pytest wrapper's
# timeout sends, reaches no trap: that path still leaks.
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 141' PIPE
trap 'exit 143' TERM

# One real daemon per fixture root. Keep the process IDs in this shell for the
# existing EXIT trap; no root may accidentally send to another root's Plane.
val_start_fixture_daemon() {  # <initialized-root> [already-owned-short-socket]
    local _root="$1" _sock="${2:-}" _dir="" _pid _i=0
    if [ -z "$_sock" ]; then
        _dir="$(mktemp -d /tmp/vbc-fixture-plane.XXXXXX)"
        _sock="$_dir/s"
        VAL_PRIVATE_PLANE_SOCKDIRS="${VAL_PRIVATE_PLANE_SOCKDIRS:-} $_dir"
    fi
    "$VAL_CLI" --root "$_root" plane serve --socket "$_sock" \
        >> "$_root/state/plane/fixture-daemon.log" 2>&1 &
    _pid=$!
    VAL_PRIVATE_PLANE_PIDS="${VAL_PRIVATE_PLANE_PIDS:-} $_pid"
    while [ "$_i" -lt 100 ] && [ ! -S "$_sock" ] && kill -0 "$_pid" 2>/dev/null; do
        sleep 0.1; _i=$((_i + 1))
    done
    [ -S "$_sock" ] || { echo "validate-bot-change: private Plane daemon did not bind for $_root" >&2; return 1; }
    VAL_LAST_PLANE_SOCKET="$_sock"
}
val_start_fixture_daemon "$ROOT" "$PLANE_SOCKET"

mkdir -p "$BOT_DIR/data" "$ROOT/state"

# --- Add config: a composed-looking bot.conf with low thresholds for a fast loop ---
cat > "$BOT_DIR/bot.conf" <<CONF
BOT_NAME="$BOT"
BOT_ID="$BOT"
BOT_SERVICE=""
MANAGER_TMUX="$MGR"
OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD=1
TELEGRAM_BOT_HANDLE="$BOT"
OBSERVABILITY_BRIDGE_DOWN_GRACE=0
CONF

# --- Run: stand up a non-idle worker pane + a manager session to receive alerts ---
# The manager receives many injected notices across this harness. It is the box
# stand-in: a sleeping process never drains its tty input, and after the
# canonical input queue fills, tmux reports successful sends that never appear
# in capture-pane, while the stand-in reads everything (raw mode) and leaves each
# submitted notice on its own line for the pane assertions below.
val_box_up "$MGR" ""
tmux new-session -d -s "$BOT" 'printf "\n⠹ Cogitating (esc to interrupt)\n"; sleep 600'
sleep 1  # let panes render

# Worker made a tool call a moment ago, then went silent (gap will exceed 1s),
# while keepalive watched its pane: activity_stuck is judged only on a bot
# whose data/.observed is fresh (#2862), and no keepalive runs here.
touch "$BOT_DIR/data/.last-tool-call" "$BOT_DIR/data/.observed"

# A task was dispatched and is already past its deadline, with no report —
# on the plane, where the watchdog now reads it (the fleet declared first).
now=$(date +%s)
val_plane_ready "$ROOT" "$FLEET"
val_seed_dispatch "$ROOT" "$FLEET" "$MGR" "$BOT" t-1-aaaa "$((now - 600))" "$((now - 10))" "do x"

sleep 2  # ensure activity gap > threshold (1s)

# TWO real checkouts for the wip_uncommitted assertions below (#1728). The
# harness had NO coverage of this event at all, which is part of why it shipped
# a bare count for so long: nothing end-to-end ever read its payload.
#   wip-mixed      one tracked modification + one untracked artifact
#   wip-untracked  untracked ONLY -- the shape that must still be reported,
#                  because a brand-new source file looks exactly like it
for _wip_repo in wip-mixed wip-untracked; do
    _wr="$BOT_DIR/projects/$_wip_repo"
    mkdir -p "$_wr"
    git -C "$_wr" init -q -b main >/dev/null 2>&1
    git -C "$_wr" config user.email harness@example.invalid
    git -C "$_wr" config user.name harness
    printf 'original\n' > "$_wr/tracked.md"
    git -C "$_wr" add -A >/dev/null 2>&1
    git -C "$_wr" commit -qm seed >/dev/null 2>&1
done
printf 'edited\n' > "$BOT_DIR/projects/wip-mixed/tracked.md"
mkdir -p "$BOT_DIR/projects/wip-mixed/.venv"
printf 'x\n' > "$BOT_DIR/projects/wip-mixed/.venv/pyvenv.cfg"
mkdir -p "$BOT_DIR/projects/wip-untracked/node_modules"
printf 'x\n' > "$BOT_DIR/projects/wip-untracked/node_modules/x.js"

# --- Observe: run the real pulse against the scratch fleet ---
CLAUDLOBBY_ROOT="$ROOT" val_pulse "$LIB_DIR" "$FLEET" >/dev/null 2>&1 || true

# --- Assert ---
pass=0; fail=0; refused=0
val_scenario "validate-bot-change: observe the trust-loop behaviors"
events_rows="$(val_events "$ROOT" "$FLEET" "$BOT")"
# -J joins the lines the pane wrapped, so a long page reads as one line
mgr_pane=$(tmux capture-pane -J -t "$MGR" -p 2>/dev/null || true)

printf '%s' "$events_rows" | grep -q '"type":"activity_stuck"' && r=yes || r=no
harness_check "activity_stuck event emitted (animated-but-hung worker)" "$r"
printf '%s' "$events_rows" | grep -q '"type":"overdue_dispatch"' && r=yes || r=no
harness_check "overdue_dispatch event emitted (deadline passed, no report)" "$r"
printf '%s' "$mgr_pane" | grep -q '\[FLEET-PULSE\]' && r=yes || r=no
harness_check "manager notified via [FLEET-PULSE] push" "$r"
printf '%s' "$events_rows" | grep -q '"type":"bridge_down"' && r=yes || r=no
harness_check "bridge_down event emitted (live session, Telegram poller not delivering)" "$r"
# #2892: this worker's pane runs on a tmux server this harness started with plain
# tmux, outside any bot-subreaper, so on Linux the real sweep reads the session as
# having lost it: it records bot_subreaper_missing and pushes it to the manager.
# The record is the control #2226's rollout check reads beside a clean production
# read. The whole scrollback, since later pushes in this sweep may scroll the line.
# Run from inside a bot session on a host that starts sessions under a subreaper,
# the server is adopted by that session's own bot-subreaper and reads as kept, so
# the check is skipped there. That is read from the server's parent with ps, not
# from the helper under test, so a helper that never fires still fails it in CI.
if [ "$_OS" = Linux ]; then
    _w_server=$(tmux display-message -p -t "$BOT" '#{pid}' 2>/dev/null || true)
    _w_ppid=$(ps -o ppid= -p "${_w_server:-0}" 2>/dev/null | tr -d ' ' || true)
    _w_parent=$(ps -o comm= -p "${_w_ppid:-0}" 2>/dev/null || true)
    if [ "$_w_parent" = bot-subreaper ]; then
        echo "  SKIP  bot_subreaper_missing checks: the worker's tmux server runs under a bot-subreaper (this run is inside a bot session)"
    else
        printf '%s' "$events_rows" | grep -q '"type":"bot_subreaper_missing"' && r=yes || r=no
        harness_check "bot_subreaper_missing event emitted (Linux: a live session outside its subreaper)" "$r"
        mgr_scroll=$(tmux capture-pane -J -t "$MGR" -p -S - 2>/dev/null || true)
        printf '%s\n' "$mgr_scroll" | grep -qF "[FLEET-PULSE] $BOT bot_subreaper_missing" && r=yes || r=no
        harness_check "manager notified of bot_subreaper_missing via [FLEET-PULSE] push" "$r"
    fi
fi
ls "$EVENTS"/*.jsonl >/dev/null 2>&1 && r=no || r=yes
harness_check "no legacy event file was written by the sweep (the plane is the only record — F18 R1)" "$r"

# #1728: the row that guards work-in-flight must say WHAT IT SAW. A count cannot
# separate a mid-edit from a virtualenv, and the composed table tells a manager
# "Do NOT restart" on it -- so at thousands of firings the rule became
# unfollowable and two managers independently stopped obeying it.
# `|| true` on every grep in an assignment (ratcheted): with nothing to match,
# grep exits 1, and under pipefail and set -e a bare assignment ends the run.
_wip_mixed="$(printf '%s\n' "$events_rows" | grep '"type":"wip_uncommitted"' | grep '"repo":"wip-mixed"' | tail -1 || true)"
_wip_untr="$(printf '%s\n' "$events_rows" | grep '"type":"wip_uncommitted"' | grep '"repo":"wip-untracked"' | tail -1 || true)"
[ -n "$_wip_mixed" ] && r=yes || r=no
harness_check "#1728 wip_uncommitted emitted for a dirty checkout" "$r"
printf '%s' "$_wip_mixed" | grep -q '"dirty_tracked":1' && printf '%s' "$_wip_mixed" | grep -q '"dirty_untracked":1' && r=yes || r=no
harness_check "#1728   ...with the tracked/untracked SPLIT, not one number" "$r"
printf '%s' "$_wip_mixed" | grep -q 'tracked\.md' && r=yes || r=no
harness_check "#1728   ...naming the PATH it saw (the fact, not a proxy)" "$r"
printf '%s' "$_wip_mixed" | grep -q '"paths_shown":2' && printf '%s' "$_wip_mixed" | grep -q '"paths_total":2' && r=yes || r=no
harness_check "#1728   ...stating its bound: paths_shown beside paths_total" "$r"
printf '%s' "$_wip_mixed" | grep -q '"unchanged_for_s":' && r=yes || r=no
harness_check "#1728   ...and how long that exact status has held" "$r"
# THE REFUSED FIX, pinned end to end: excluding untracked paths would silence the
# alert on a brand-new source file, whose loss is unrecoverable.
[ -n "$_wip_untr" ] && printf '%s' "$_wip_untr" | grep -q '"dirty_tracked":0' && r=yes || r=no
harness_check "#1728 an UNTRACKED-ONLY checkout is still reported (never filtered)" "$r"

# #460: a never-closing dispatch must age out of the overdue set so fleet-pulse
# stops re-emitting overdue_dispatch every cycle. Drive the real matcher (the CLI
# fleet-pulse consumes) with a 25h-old, never-reported dispatch: it is still
# listed as past due (#2457), with the expiry cap's verdict, never `overdue`.
# The #835 scenario below gives its bot a bot dir, so the pulse sweeps the row
# there and the check after that sweep reads what the pulse records for it.
# The retired ledgers' paths survive only as the #1187 shape probe's junk
# inputs below (a path in the bot slot); the matcher answers from the plane.
VAL_REPORT_LEDGER="$ROOT/local/$FLEET/runtime/report-back.jsonl"
VAL_DISPATCH_LOG="$ROOT/state/dispatch-log.jsonl"
val_seed_dispatch "$ROOT" "$FLEET" "$MGR" valaged t-aged-0000 "$((now - 90000))" "$((now - 89400))" "x"
aged=$(val_read "overdue --all" python3 "$LIB_DIR/dispatch-overdue.py" --all "$(date +%s)" \
    --fleet "$FLEET" --root "$ROOT" | grep "^valaged " || true)
[ "$(printf '%s\n' "$aged" | awk '{print $6}')" = max_age_cap ] && r=yes || r=no
harness_check "overdue_dispatch expires past max age (#460 — a 25h-old dispatch is max_age_cap, never overdue)" "$r"

# ===========================================================================
# Task-id end-to-end (goal-aware plan P4) — the dispatch row seeded above
# carries task_id t-1-aaaa; the REAL fleet-pulse run consumed it. Assert the
# id made it through the pipeline: into the emitted overdue event, and into
# the manager nudge, one page that says how far past its deadline the task is
# and names the assignment with its task id. (Join-matrix unit
# semantics live in tests/test_dispatch_overdue.py — not re-run here.)
# A plain header, not val_scenario: these checks read the first scenario's
# events_rows, so they belong to its refusal scope.
echo ""
echo "=== validate task-id end-to-end (P4: event + nudge carry the id) ==="
printf '%s' "$events_rows" | grep '"type":"overdue_dispatch"' | grep -q '"task_id":"t-1-aaaa"' && r=yes || r=no
harness_check "overdue_dispatch event carries the dispatch task_id" "$r"
printf '%s' "$mgr_pane" | grep -qE 'a dispatched task is [0-9]+s past its deadline with no terminal linked report: asg_[0-9a-f]{32} \(task t-1-aaaa\)' && r=yes || r=no
harness_check "manager nudge names the open id (for the manager to act on)" "$r"

# ===========================================================================
# #835: the pulse must distinguish a respawn orphan from an overdue task.
# The historical dispatch remains a direct Plane fixture; the retired report
# writer's implicit task-link behavior is covered by canonical report tests.
# ===========================================================================
val_scenario "validate #835 and #460: a respawn orphan and a capped row go quiet"

# --- Half 2: a respawn orphan must stop reaching the pulse's overdue path. ---
# Same bot dir, but .spawn is now NEWER than the dispatch: the session that
# received the id is gone, so it can never be echoed.
OR_BOT="valor835"
OR_DIR="$ROOT/local/$FLEET/runtime/bots/$OR_BOT"
# valaged holds the 25h-old row seeded for #460 above; a bot dir puts it in
# this sweep too.
for b in "$OR_BOT" valaged; do
    mkdir -p "$ROOT/local/$FLEET/runtime/bots/$b/data/events"
    cat > "$ROOT/local/$FLEET/runtime/bots/$b/bot.conf" <<CONF
BOT_NAME="$b"
BOT_ID="$b"
BOT_SERVICE=""
MANAGER_TMUX="$MGR"
CONF
done
val_seed_dispatch "$ROOT" "$FLEET" "$MGR" "$OR_BOT" t-835-0002 "$((now - 600))" "$((now - 10))" "do z"
touch "$OR_DIR/data/.spawn"   # respawned just now, i.e. after the dispatch
# valaged is up, so the sweep raises nothing else about it, and it has one
# plainly overdue row: recorded, that row shows the sweep read valaged's rows.
tmux new-session -d -s valaged 'sleep 600'
val_seed_dispatch "$ROOT" "$FLEET" "$MGR" valaged t-aged-0001 "$((now - 600))" "$((now - 10))" "y"

CLAUDLOBBY_ROOT="$ROOT" val_pulse "$LIB_DIR" "$FLEET" >/dev/null 2>&1 || true

# Scope the match to overdue_dispatch specifically: the orphan DOES get a
# dispatch_orphaned event in this same file, and a bare task-id grep would
# match that and read a correctly-silenced alarm as a firing one.
or_overdue=$(val_events "$ROOT" "$FLEET" "$OR_BOT" overdue_dispatch | grep -c 't-835-0002' || true)
[ "${or_overdue:-1}" -eq 0 ] && r=yes || r=no
harness_check "#835 respawn orphan emits NO overdue_dispatch from the real pulse" "$r"

# #460: the reader lists a capped row past due (#2457), so the pulse is what
# keeps its critical overdue_dispatch off the plane. Recorded every sweep until
# the assignment expires, it would reach the worker's brief and every
# --critical read. valaged's overdue row is the control: this sweep records it.
aged_ev=$(val_events "$ROOT" "$FLEET" valaged overdue_dispatch)
printf '%s' "$aged_ev" | grep -q '"task_id":"t-aged-0001"' && ! printf '%s' "$aged_ev" | grep -q 't-aged-0000' && r=yes || r=no
harness_check "#460 a 25h-old row emits NO overdue_dispatch from the real pulse (its bot's overdue row does)" "$r"

or_listed=$(val_read "overdue --orphans" python3 "$LIB_DIR/dispatch-overdue.py" --orphans "$(date +%s)" \
    --bots-dir "$ROOT/local/$FLEET/runtime/bots" --fleet "$FLEET" --root "$ROOT" | grep -c 't-835-0002' || true)
[ "${or_listed:-0}" -ge 1 ] && r=yes || r=no
harness_check "#835 the orphan is still listable (evidence kept, not reaped away)" "$r"

# Inert for the ALARM, but recorded once — a task lost to a restart is
# actionable, and silence would trade this issue's noise for #826/#831/#833's.
or_ev=$(val_events "$ROOT" "$FLEET" "$OR_BOT" dispatch_orphaned | grep -c 't-835-0002' || true)
[ "${or_ev:-0}" -eq 1 ] && r=yes || r=no
harness_check "#835 the orphan is recorded once as dispatch_orphaned" "$r"

# Latched on id-set membership, so a second sweep must not re-record it.
CLAUDLOBBY_ROOT="$ROOT" val_pulse "$LIB_DIR" "$FLEET" >/dev/null 2>&1 || true
or_ev2=$(val_events "$ROOT" "$FLEET" "$OR_BOT" dispatch_orphaned | grep -c 't-835-0002' || true)
[ "${or_ev2:-0}" -eq 1 ] && r=yes || r=no
harness_check "#835 a second sweep does NOT re-record the same orphan (latch holds)" "$r"

# ===========================================================================
# ===========================================================================
# ===========================================================================
# #1187 — a read door whose misuse was indistinguishable from "nothing open".
#
# --open and single-bot mode each name ONE bot and take it first;
# --all/--orphans/--unassigned name none. Calling a bot-slot mode with the
# every-bot grammar keeps the ARITY valid, so a path lands in the bot slot,
# nothing matches, and it exits 0 printing nothing -- byte-identical to a real
# empty result. Wrong COUNT was always loud; only wrong ORDER was silent.
# Single-bot mode has the same grammar and is NOT gated; see the module docstring.
#
# Unit tests pin the matcher. What only running the real scripts can prove is
# the shared native reader must keep scope disclosure on stderr, while stdout
# remains rows only for its existing shell consumers.
# ===========================================================================
val_scenario "validate #1187: --open refuses a mis-ordered call and states its scope"

T1187_BOT="val1187"
T1187_DIR="$ROOT/local/$FLEET/runtime/bots/$T1187_BOT"
mkdir -p "$T1187_DIR/data"
cat > "$T1187_DIR/bot.conf" <<CONF
BOT_NAME="$T1187_BOT"
BOT_ID="$T1187_BOT"
BOT_SERVICE=""
MANAGER_TMUX="$MGR"
CONF
val_seed_dispatch "$ROOT" "$FLEET" "$MGR" "$T1187_BOT" t-1187-0001 "$((now - 600))" "$((now - 10))" "do w"

# THE defect: --all's grammar passed to --open. Three positionals, so the arity
# check passes and a ledger path is read as the bot name.
val_probe python3 "$LIB_DIR/dispatch-overdue.py" --open \
    "$VAL_DISPATCH_LOG" "$VAL_REPORT_LEDGER" "$now"
[ "$PROBE_RC" -eq 2 ] && [ -z "$PROBE_OUT" ] && r=yes || r=no
harness_check "#1187 mis-ordered --open is REFUSED (rc 2), not a silent empty result" "$r"

# The refusal has to name the remedy: the operator error is not knowing the two
# grammars differ, so "invalid argument" alone would leave them stuck.
grep -q "expects <bot_id> first" "$VAL_READ_ERR" && r=yes || r=no
harness_check "#1187   ...and names the grammar split, not merely that it refused" "$r"

# Wrong COUNT was already loud before this change. Pinned so the shape gate is
# never mistaken for the thing that made misuse loud -- measuring THIS shape is
# what makes the real defect read as unreproducible.
val_probe python3 "$LIB_DIR/dispatch-overdue.py" --open \
    "$VAL_DISPATCH_LOG" "$VAL_REPORT_LEDGER"
[ "$PROBE_RC" -eq 2 ] && r=yes || r=no
harness_check "#1187 wrong ARITY was already loud and stays loud (the gate is about SHAPE)" "$r"

# STDOUT stays rows-only for the native shell consumers.
t1187_stdout=$(val_read "open rows of $T1187_BOT" python3 "$LIB_DIR/dispatch-overdue.py" --open \
    "$T1187_BOT" --fleet "$FLEET" --root "$ROOT")
printf '%s' "$t1187_stdout" | grep -q 't-1187-0001' \
    && ! printf '%s' "$t1187_stdout" | grep -q -- '--open:' && r=yes || r=no
harness_check "#1187 --open STDOUT is rows only (no scope header for awk to eat)" "$r"

# ...and the scope reaches a human, on stderr, even with ZERO rows -- the case
# the shape gate cannot reach (a typo, or another fleet's bot under #526).
VAL_READ_ERR="$ROOT/t1187b.err" val_read "open rows of nosuchbot-1187" \
    python3 "$LIB_DIR/dispatch-overdue.py" --open "nosuchbot-1187" --fleet "$FLEET" --root "$ROOT" >/dev/null
grep -q "nosuchbot-1187" "$ROOT/t1187b.err" && grep -q "0 open" "$ROOT/t1187b.err" && r=yes || r=no
harness_check "#1187 an EMPTY result names the bot it filtered on (cannot read as nothing-exists)" "$r"

# ===========================================================================
# #1024 — the MIRROR watchdog: reported, then never re-dispatched.
#
# Unit tests prove the join. What only running the real pulse can prove is that
# the knob actually gates, that the manager exclusion actually excludes, and
# that a re-dispatched worker actually goes quiet — three places where a check
# that "works" in isolation still ships useless or noisy.
#
# The six-dispatch case below is the one that decides whether this design is
# right at all. It is a real pattern, not a contrived edge: a manager amending a
# task re-dispatches repeatedly, the worker answers only the last id, and every
# earlier row stays open forever. Any check keyed on open-dispatch-exists breaks
# on it in one of two directions.
# ===========================================================================
val_scenario "validate #1024: reported-but-never-re-dispatched (mirror watchdog)"

ua_iso() { python3 -c "import datetime,sys;print(datetime.datetime.fromtimestamp(int(sys.argv[1]),datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))" "$1"; }

# ua_bot <name> <check:1|0> <manager_tmux> [trailing_comment]
# Only the manager fixture gets the trailing comment: it is the line shape an
# older compose left on the MANAGER_TMUX line of a manager, and bot_conf_get
# must read it back as the bare name for bot_is_manager to keep that bot quiet.
ua_bot() {
    local n="$1" chk="$2" mgr="$3" cmt="${4:-}" d="$ROOT/local/$FLEET/runtime/bots/$1"
    mkdir -p "$d/data/events"
    cat > "$d/bot.conf" <<CONF
BOT_NAME="$n"
BOT_ID="$n"
BOT_SERVICE=""
export MANAGER_TMUX=$mgr$cmt
OBSERVABILITY_UNASSIGNED_CHECK=$chk
OBSERVABILITY_UNASSIGNED_THRESHOLD=7200
OBSERVABILITY_UNASSIGNED_MAX_AGE=86400
CONF
}
# ua_report <bot> <reported_at_epoch> <status> [task_id] — the report on the plane
ua_report()   { val_seed_report "$ROOT" "$FLEET" "$1" "${4:-}" "$3" "$2" "x"; }
# ua_dispatch <bot> <dispatched_at_epoch> [task_id] — the dispatch on the plane.
# Ids are t-<digits>-<4 hex>: the plane link accepts only the minted grammar.
ua_dispatch() { val_seed_dispatch "$ROOT" "$FLEET" "$MGR" "$1" "${3:-t-1024-0000}" "$2" "$(($2 + 600))" "x"; }

ua_bot valunfire 1 "$MGR"      # armed, stranded  -> MUST fire
ua_bot valunret  1 "$MGR"      # armed, re-tasked -> must stay quiet
ua_bot valunoff  0 "$MGR"      # DEFAULT OFF      -> must stay quiet
ua_bot valunmgr  1 valunmgr "  # this bot is a manager"   # -> must stay quiet
ua_bot valunold  1 "$MGR"      # stale past cap   -> must stay quiet
ua_bot valunsix  1 "$MGR"      # the six-dispatch case -> MUST fire

# Stranded: dispatched 4h ago, reported terminal 3h ago, nothing since.
ua_dispatch valunfire "$((now - 14400))"; ua_report valunfire "$((now - 10800))" completed t-1024-0f1e
# Re-tasked AFTER reporting — the loop is intact, so this must NOT alarm. This is
# the positive control: without it, a check that fires on every terminal report
# would pass every other assertion here.
ua_dispatch valunret "$((now - 14400))"; ua_report valunret "$((now - 10800))" completed t-1024-0ae7
ua_dispatch valunret "$((now - 3600))"
# Default-off: identical stranded shape, knob absent.
ua_dispatch valunoff "$((now - 14400))"; ua_report valunoff "$((now - 10800))" completed t-1024-0aff
# Manager: no assigner exists, so this is its resting state, not a strand.
ua_dispatch valunmgr "$((now - 14400))"; ua_report valunmgr "$((now - 10800))" completed t-1024-0a9c
# Stale past the 24h cap: a known state, not an event.
ua_dispatch valunold "$((now - 111600))"; ua_report valunold "$((now - 108000))" completed t-1024-0a1d
# THE SIX-DISPATCH CASE. One logical task, amended six times in 35 minutes. The
# worker answers only the last id, so five rows stay open forever. It IS stranded
# and must be reported — while a check keyed on those open rows would either page
# about a healthy re-dispatching manager or read them as "still busy" and never
# fire at all, which is #1024 recurring inside its own watchdog.
ua_i=0
while [ "$ua_i" -lt 6 ]; do
    ua_dispatch valunsix "$((now - 14400 + ua_i * 300))" "t-1024-060$ua_i"
    ua_i=$((ua_i + 1))
done
ua_report valunsix "$((now - 10800))" completed t-1024-0605

CLAUDLOBBY_ROOT="$ROOT" val_pulse "$LIB_DIR" "$FLEET" >/dev/null 2>&1 || true
ua_fired() { val_events "$ROOT" "$FLEET" "$1" worker_unassigned | grep -q '"type":"worker_unassigned"'; }

ua_fired valunfire && r=yes || r=no
harness_check "#1024 a worker reported-and-never-re-dispatched emits worker_unassigned" "$r"
ua_fired valunsix && r=yes || r=no
harness_check "#1024 fires through five stale OPEN dispatches (re-dispatch case, the common one)" "$r"
ua_fired valunret && r=no || r=yes
harness_check "#1024 a worker re-tasked after reporting stays quiet (positive control)" "$r"
ua_fired valunoff && r=no || r=yes
harness_check "#1024 DEFAULT OFF — no event without the composed knob" "$r"
ua_fired valunmgr && r=no || r=yes
harness_check "#1024 a manager is excluded (bot_is_manager, trailing comment and all)" "$r"
ua_fired valunold && r=no || r=yes
harness_check "#1024 a strand past max_age stops being reported — and so goes silent, the deliberate half of the trade" "$r"
mgr_pane2=$(tmux capture-pane -t "$MGR" -p 2>/dev/null || true)
printf '%s' "$mgr_pane2" | grep -q 'worker_unassigned' && r=yes || r=no
harness_check "#1024 the manager is actually pushed the strand via [FLEET-PULSE]" "$r"

# ===========================================================================
# Mechanism 1 (fleet update lifecycle) — daily plugin/skill live reload.
# Drive the selected native callback with the frozen scope a public fleet
# reload supplies. Stubs claude on PATH, so this needs no auth or composition.
# ===========================================================================
val_scenario "validate reload-fleet (Mechanism 1: daily live reload)"

STUB_BIN="$ROOT/stubbin"
mkdir -p "$STUB_BIN"
printf '#!/bin/bash\nexit 0\n' > "$STUB_BIN/claude"
printf '#!/bin/bash\nexit 0\n' > "$STUB_BIN/claudlobby"
chmod +x "$STUB_BIN/claude" "$STUB_BIN/claudlobby"
cp "$BOT_DIR/bot.conf" "$ROOT/reload-original-bot.conf"
sed "s/^BOT_SERVICE=\"\"$/BOT_SERVICE=\"tmux-$BOT\"/" "$BOT_DIR/bot.conf" > "$ROOT/reload-bot.conf"
grep -qx "BOT_SERVICE=\"tmux-$BOT\"" "$ROOT/reload-bot.conf"
mv "$ROOT/reload-bot.conf" "$BOT_DIR/bot.conf"
# This scene selects the one bot its old frozen callback scope named. Other
# scenes have deliberately incomplete hand-written bot.confs; they are outside
# this reload's authored roster.
cp "$ROOT/local/$FLEET/fleet.yaml" "$ROOT/reload-original-fleet.yaml"
printf 'fleet:\n  name: %s\n  manager: %s\n  bots:\n    %s: {expertise: [testing], channels: []}\n' \
    "$FLEET" "$BOT" "$BOT" > "$ROOT/local/$FLEET/fleet.yaml"
# Cache availability was an always-successful collaborator of this plugin
# reload scene. Keep it private when the public owner supplies its real CLI.
RF_LIB="$ROOT/reload-lib"
mkdir -p "$RF_LIB"
for _rf_script in "$LIB_DIR"/*; do
    [ "${_rf_script##*/}" = check-npx-cache.sh ] || ln -s "$_rf_script" "$RF_LIB/${_rf_script##*/}"
done
printf '#!/bin/bash\nexit 0\n' > "$RF_LIB/check-npx-cache.sh"
chmod +x "$RF_LIB/check-npx-cache.sh"
RF_CLI="$("$VAL_PY" "$VAL_REPO/harness/compose.py" --root "$ROOT" --fleet "$FLEET" --prepare-runtime --record-plane --native-dir "$RF_LIB")"
RF_ARGS=(--root "$ROOT" --fleet "$FLEET" fleet reload)

# Happy path: plugin refresh succeeds -> .reload-pending marks the running bot.
rm -f "$BOT_DIR/data/.reload-pending"
CLAUDLOBBY_ROOT="$ROOT" CLAUDE_BIN="$STUB_BIN/claude" \
    CLAUDLOBBY_FLEET="$FLEET" PATH="$STUB_BIN:$PATH" \
    "$RF_CLI" "${RF_ARGS[@]}" >/dev/null 2>&1 || true
[ -f "$BOT_DIR/data/.reload-pending" ] && r=yes || r=no
harness_check "reload-fleet marks a running bot with .reload-pending (happy path)" "$r"

# Loud-fail: a failing 'claude plugin update' must be LOUD, never silent.
printf '#!/bin/bash\necho boom >&2; exit 1\n' > "$STUB_BIN/claude"
chmod +x "$STUB_BIN/claude"
rm -f "$BOT_DIR/data/.reload-pending"
CLAUDLOBBY_ROOT="$ROOT" CLAUDE_BIN="$STUB_BIN/claude" \
    CLAUDLOBBY_FLEET="$FLEET" PATH="$STUB_BIN:$PATH" \
    "$RF_CLI" "${RF_ARGS[@]}" >/dev/null 2>&1 || true
val_events "$ROOT" "$FLEET" fleet reload_failed | grep -q '"type":"reload_failed"' && r=yes || r=no
harness_check "reload-fleet emits reload_failed event on failure (loud, not silent)" "$r"
mgr_pane=$(tmux capture-pane -t "$MGR" -p 2>/dev/null || true)
printf '%s' "$mgr_pane" | grep -q 'reload_failed' && r=yes || r=no
harness_check "reload-fleet alerts the manager on failure (shared emit_failure_alert)" "$r"
[ ! -f "$BOT_DIR/data/.reload-pending" ] && r=yes || r=no
harness_check "reload-fleet does not half-reload (no marker when download fails)" "$r"

# #1924: a run KILLED mid-step never returns to loud_fail, so the check above
# cannot see it. Its own EXIT trap must raise it, naming the step, while that
# step is still going. The Python launcher gives the run its own group, so
# the step it orphans is reaped as one afterwards on both macOS and Linux.
printf '#!/bin/bash\nexit 0\n' > "$STUB_BIN/claude"
printf '#!/bin/bash\ncase " $* " in *" plugin update "*) echo "plugin update: refreshing"; exec sleep 30 ;; esac\nexit 0\n' > "$STUB_BIN/claude"
chmod +x "$STUB_BIN/claude" "$STUB_BIN/claudlobby"
CLAUDLOBBY_ROOT="$ROOT" CLAUDE_BIN="$STUB_BIN/claude" \
    CLAUDLOBBY_FLEET="$FLEET" PATH="$STUB_BIN:$PATH" \
    "$VAL_PY" -I -B -c 'import os, sys; os.setsid(); os.execv(sys.argv[1], sys.argv[1:])' \
    "$RF_CLI" "${RF_ARGS[@]}" >/dev/null 2>&1 &
RF_PID=$!
for _i in $(seq 1 150); do
    grep -q 'plugin update: refreshing' "$ROOT/state/reload-fleet.log" 2>/dev/null && break
    sleep 0.2
done
# Interrupt the same native callback this scene tested before the public
# owner was introduced. Keep its collecting parent alive while the callback's
# EXIT trap records and delivers the failure; then reap its orphaned step.
RF_NATIVE_PID="$(sed -n 's/.*reload-fleet\[[^]]*\] pid \([0-9][0-9]*\) step: claude plugin update.*/\1/p' "$ROOT/state/reload-fleet.log" | tail -1)"
kill -TERM "${RF_NATIVE_PID:?native reload step did not record its pid}" 2>/dev/null || true
for _i in $(seq 1 100); do
    [ -e "$ROOT/state/reload-fleet.inflight/$FLEET.$RF_NATIVE_PID" ] || break
    sleep 0.1
done
kill -KILL -- "-$RF_PID" 2>/dev/null || true
wait "$RF_PID" 2>/dev/null || true
val_events "$ROOT" "$FLEET" fleet reload_failed | grep -q 'killed during step: claude plugin update' && r=yes || r=no
harness_check "#1924 reload-fleet killed mid-step raises reload_failed naming the step" "$r"
mgr_pane=$(tmux capture-pane -J -t "$MGR" -p 2>/dev/null || true)
printf '%s' "$mgr_pane" | grep -q 'killed during step' && r=yes || r=no
harness_check "#1924 reload-fleet killed mid-step alerts the manager" "$r"
printf '#!/bin/bash\nexit 0\n' > "$STUB_BIN/claudlobby"
printf '#!/bin/bash\nexit 0\n' > "$STUB_BIN/claude"
mv "$ROOT/reload-original-bot.conf" "$BOT_DIR/bot.conf"
mv "$ROOT/reload-original-fleet.yaml" "$ROOT/local/$FLEET/fleet.yaml"

# ===========================================================================
# F2(b) consolidated activation — keepalive performs the live reload at idle.
# ===========================================================================
val_scenario "validate keepalive reload consumer (idle-gated activation)"

IBOT_DIR="$ROOT/local/$FLEET/runtime/bots/$IBOT"
mkdir -p "$IBOT_DIR/data"
cat > "$IBOT_DIR/bot.conf" <<CONF
BOT_NAME="$IBOT"
BOT_ID="$IBOT"
BOT_SERVICE=""
MANAGER_TMUX="$MGR"
CONF
# Idle pane: the prompt line ends in a glyph '>' (matches the idle base pattern).
# Draw the prompt with chrome BELOW it, as Claude Code does (the box stand-in's
# --chrome) — this is the pane that exercises keepalive's send_reload_command, so
# a prompt-as-last-line shape here would validate the reload path against a
# geometry production never has. It consumes each command, as the TUI does: a
# pane that only echoes keeps the first command in its box, and the send then
# rightly reports it unsubmitted. classify_pane captures the whole pane (not a
# tail), so idle detection is unaffected by the extra lines.
val_box_up "$IBOT" "--chrome"
touch "$IBOT_DIR/data/.reload-pending"
CLAUDLOBBY_ROOT="$ROOT" "$LIB_DIR/keepalive.sh" "$IBOT_DIR" >/dev/null 2>&1 || true
sleep 1
ibot_pane=$(tmux capture-pane -t "$IBOT" -p 2>/dev/null || true)
printf '%s' "$ibot_pane" | grep -q '/reload-plugins' && r=yes || r=no
harness_check "keepalive sends /reload-plugins to an idle bot with .reload-pending" "$r"
printf '%s' "$ibot_pane" | grep -q '/reload-skills' && r=yes || r=no
harness_check "keepalive sends /reload-skills to an idle bot with .reload-pending" "$r"
[ ! -f "$IBOT_DIR/data/.reload-pending" ] && r=yes || r=no
harness_check "keepalive clears .reload-pending after firing the reload" "$r"

# WS-1 (#7) long-think path: a bot mid-thought (or a long single tool call) with
# NO recent tool-call marker — the pane's "esc to interrupt" active-turn affordance
# is the only active signal. classify_pane must read it BUSY so the reload is NOT
# injected (ghost-text into a working bot). No .last-tool-call → exercises the
# pane fallback, not the marker.
BUSY_DIR="$ROOT/local/$FLEET/runtime/bots/$BUSY"
mkdir -p "$BUSY_DIR/data"
cat > "$BUSY_DIR/bot.conf" <<CONF
BOT_NAME="$BUSY"
BOT_ID="$BUSY"
BOT_SERVICE=""
MANAGER_TMUX="$MGR"
CONF
tmux new-session -d -s "$BUSY" 'printf "⠋ Thinking… (esc to interrupt)\n"; sleep 600'
sleep 1
touch "$BUSY_DIR/data/.reload-pending"
CLAUDLOBBY_ROOT="$ROOT" "$LIB_DIR/keepalive.sh" "$BUSY_DIR" >/dev/null 2>&1 || true
[ -f "$BUSY_DIR/data/.reload-pending" ] && r=yes || r=no
harness_check "keepalive long-think: esc-to-interrupt pane (no recent marker) → BUSY, NOT reloaded (#7)" "$r"

# WS-1 (#7) marker path: a bot whose pane looks IDLE (a bare prompt glyph, no
# active-turn affordance) but made a tool call moments ago — a long op between
# calls. Only the fresh data/.last-tool-call says active; pane parsing alone would
# call it IDLE and inject reload keystrokes. The marker must classify it BUSY.
MBOT_DIR="$ROOT/local/$FLEET/runtime/bots/$MBOT"
mkdir -p "$MBOT_DIR/data"
cat > "$MBOT_DIR/bot.conf" <<CONF
BOT_NAME="$MBOT"
BOT_ID="$MBOT"
BOT_SERVICE=""
MANAGER_TMUX="$MGR"
CONF
# Identical idle-looking pane to the idle bot above — the ONLY difference is the
# fresh marker, isolating the marker's effect.
tmux new-session -d -s "$MBOT" 'printf "\n❯ \n"; sleep 600'
sleep 1
touch "$MBOT_DIR/data/.reload-pending"
touch "$MBOT_DIR/data/.last-tool-call"   # fresh marker = active recently
CLAUDLOBBY_ROOT="$ROOT" "$LIB_DIR/keepalive.sh" "$MBOT_DIR" >/dev/null 2>&1 || true
[ -f "$MBOT_DIR/data/.reload-pending" ] && r=yes || r=no
harness_check "keepalive marker path: idle-looking pane + fresh .last-tool-call → BUSY, NOT reloaded (#7)" "$r"
[ ! -f "$MBOT_DIR/data/.idle" ] && r=yes || r=no
harness_check "keepalive marker path: .idle marker not set (fleet-pulse stays consistent)" "$r"

# ===========================================================================
# #2070 — a held input box is named, and its page says Enter, not restart.
#   keepalive reads a box holding text that was never submitted, with no turn
#   running, as HELD: it writes data/.held, writes no .idle, and types nothing
#   into the box (a pending reload stays pending). fleet-pulse then pages
#   input_held instead of activity_stuck's "likely hung mid-task", and the
#   manager's push names the remedy. Its own fleet, so these sweeps touch no
#   earlier scenario's bots.
# ===========================================================================
val_scenario "validate #2070: a held input box reads HELD and pages input_held"

F2070="valf2070"
F2070_BOTS="$ROOT/local/$F2070/runtime/bots"
HELDB="valheld"
mkdir -p "$F2070_BOTS/$HELDB/data"
cat > "$ROOT/local/$F2070/fleet.yaml" <<YAML
fleet:
  name: $F2070
  manager: $MGR
  bots:
    $MGR:
      expertise: [orchestration]
    $HELDB:
      expertise: [software-engineering]
YAML
cat > "$F2070_BOTS/$HELDB/bot.conf" <<CONF
BOT_NAME="$HELDB"
BOT_ID="$HELDB"
BOT_SERVICE=""
MANAGER_TMUX="$MGR"
OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD=1
OBSERVABILITY_INPUT_HELD_THRESHOLD=1
CONF
# The held box in a live capture's shape (claude 2.1.285; the fixture
# tests/fixtures/pane-states/input-held-cr.txt): the glyph and a no-break space,
# the text, the swallowed Enter's empty line, border and footer. No "esc to
# interrupt": no turn is running.
_held_frame='\n\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\n\342\235\257\302\240set +H; PROBE2070 read your brief, then continue your open\n  rows and report when done.\n\n\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\342\224\200\n  \342\217\265\342\217\265 auto mode on (shift+tab to cycle)\n'
tmux new-session -d -s "$HELDB" "printf -- '$_held_frame'; sleep 600"
sleep 1
# The last tool call long ago, and a reload waiting for an idle pane.
touch -t 202001010000 "$F2070_BOTS/$HELDB/data/.last-tool-call"
touch "$F2070_BOTS/$HELDB/data/.reload-pending"
CLAUDLOBBY_ROOT="$ROOT" "$LIB_DIR/keepalive.sh" "$F2070_BOTS/$HELDB" >/dev/null 2>&1 || true
[ -f "$F2070_BOTS/$HELDB/data/.held" ] && r=yes || r=no
harness_check "#2070 keepalive reads the held box as HELD (data/.held written)" "$r"
grep -q ' HELD ' "$F2070_BOTS/$HELDB/keepalive.log" 2>/dev/null && r=yes || r=no
harness_check "#2070 keepalive logs HELD, not UNKNOWN" "$r"
[ ! -f "$F2070_BOTS/$HELDB/data/.idle" ] && [ -f "$F2070_BOTS/$HELDB/data/.reload-pending" ] && r=yes || r=no
harness_check "#2070 keepalive writes no .idle and leaves the reload pending" "$r"
heldb_pane=$(tmux capture-pane -t "$HELDB" -p 2>/dev/null || true)
printf '%s' "$heldb_pane" | grep -q '/reload' && r=no || r=yes
harness_check "#2070 no /reload keystroke went into the held box" "$r"

# The page waits for the threshold, 1 s here (0 turns it off, #2854).
sleep 1
val_plane_ready "$ROOT" "$F2070"
CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$F2070" val_pulse "$LIB_DIR" "$F2070" >/dev/null 2>&1 || true
heldb_ev=$(val_events "$ROOT" "$F2070" "$HELDB")
printf '%s' "$heldb_ev" | grep -q '"type":"input_held"' && r=yes || r=no
harness_check "#2070 fleet-pulse emits input_held for the held bot" "$r"
printf '%s' "$heldb_ev" | grep -q '"type":"activity_stuck"' && r=no || r=yes
harness_check "#2070 ...and no activity_stuck (no 'likely hung mid-task')" "$r"
mgr_pane=$(tmux capture-pane -J -t "$MGR" -p -S - 2>/dev/null || true)
printf '%s\n' "$mgr_pane" | grep -F "$HELDB input_held" | grep -q 'Enter' && r=yes || r=no
harness_check "#2070 the manager's push names the held box and the Enter remedy" "$r"
printf '%s\n' "$mgr_pane" | grep -F "$HELDB input_held" | grep -q 'do not restart' && r=yes || r=no
harness_check "#2070 ...and says not to restart" "$r"

# ===========================================================================
# #997 — a pane keepalive cannot read pages pane_unknown, and an alert about the
#   fleet manager pages its fleet's channel once an episode. After an IDLE tick,
#   keepalive's UNKNOWN verdict keeps data/.idle, which keeps activity_stuck
#   quiet; the UNKNOWN tick writes data/.unknown with the run's first epoch, and
#   the sweep raises pane_unknown past its threshold (0 here). The bot is its
#   fleet's manager, so the push lands in its own pane, and the fleet's channel
#   (a tg-post.sh that records the page) gets one page; a second sweep, with the
#   alert still open, pages nothing more. Its own fleet, like #2070's.
# ===========================================================================
val_scenario "validate #997: an unreadable manager pane pages pane_unknown to its fleet's channel once"

F997="valf997"
F997_BOTS="$ROOT/local/$F997/runtime/bots"
M997="valmgr997"
mkdir -p "$F997_BOTS/$M997/data"
cat > "$ROOT/local/$F997/fleet.yaml" <<YAML
fleet:
  name: $F997
  manager: $M997
  bots:
    $M997:
      expertise: [orchestration]
YAML
cat > "$F997_BOTS/$M997/bot.conf" <<CONF
BOT_NAME="$M997"
BOT_ID="$M997"
BOT_SERVICE=""
MANAGER_TMUX="$M997"
OBSERVABILITY_PANE_UNKNOWN_THRESHOLD=0
CONF
# An idle prompt first, then a pane with neither a prompt nor a running turn.
tmux new-session -d -s "$M997" "printf '\n  Done.\n\n> \n'; sleep 600"
sleep 1
touch -t 202001010000 "$F997_BOTS/$M997/data/.last-tool-call"
CLAUDLOBBY_ROOT="$ROOT" "$LIB_DIR/keepalive.sh" "$F997_BOTS/$M997" >/dev/null 2>&1 || true
[ -f "$F997_BOTS/$M997/data/.idle" ] && r=yes || r=no
harness_check "#997 keepalive reads the idle pane IDLE (data/.idle written)" "$r"
tmux respawn-pane -k -t "$M997" "printf '\n  error: pathspec did not match any file\n'; sleep 600"
sleep 1
CLAUDLOBBY_ROOT="$ROOT" "$LIB_DIR/keepalive.sh" "$F997_BOTS/$M997" >/dev/null 2>&1 || true
[ -s "$F997_BOTS/$M997/data/.unknown" ] && [ -f "$F997_BOTS/$M997/data/.idle" ] && r=yes || r=no
harness_check "#997 keepalive reads the unreadable pane UNKNOWN: data/.unknown written, data/.idle kept" "$r"

_f997_lib="$ROOT/lib997"
mkdir -p "$_f997_lib"
for _f997_script in "$LIB_DIR"/*; do
    [ "${_f997_script##*/}" = tg-post.sh ] || ln -s "$_f997_script" "$_f997_lib/${_f997_script##*/}"
done
_f997_pages="$ROOT/f997-pages.log"
: > "$_f997_pages"
cat > "$_f997_lib/tg-post.sh" <<STUB
#!/bin/bash
printf '%s\n' "\$1" >> "$_f997_pages"
STUB
chmod +x "$_f997_lib/tg-post.sh"
f997_sweep() {
    CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$F997" FLEET_PULSE_PUSH_BOX_TICKS=1 \
        val_pulse "$_f997_lib" "$F997" >/dev/null 2>&1 || true
}
val_plane_ready "$ROOT" "$F997"
f997_sweep
f997_ev=$(val_events "$ROOT" "$F997" "$M997")
grep -q '"type":"pane_unknown"' <<<"$f997_ev" && r=yes || r=no
harness_check "#997 fleet-pulse emits pane_unknown for the unreadable pane" "$r"
grep -q '"type":"activity_stuck"' <<<"$f997_ev" && r=no || r=yes
harness_check "#997 ...and no activity_stuck (data/.idle keeps it quiet)" "$r"
[ "$(grep -c "$M997 pane_unknown" "$_f997_pages")" = 1 ] && r=yes || r=no
harness_check "#997 the manager's own alert pages its fleet's channel once" "$r"
f997_sweep
[ "$(grep -c "$M997 pane_unknown" "$_f997_pages")" = 1 ] && r=yes || r=no
harness_check "#997 ...and a second sweep, the alert still open, pages nothing more" "$r"

# ===========================================================================
# #453 Phase 5 — Telegram bridge auto-heal (Tier-2, flag-gated F6b). Proves the
# heal ladder in keepalive.sh end-to-end: a DARK poller (no bot.pid → no_bridge)
# on an IDLE bot, with the heal flag on, triggers the restart ladder — the ONLY
# respawn (a claude bounce; the bun poller is an MCP stdio child of claude). The
# selected native restart is recorded by a fake user manager, so nothing is
# really restarted. Also asserts the gates: flag-off is a no-op; no_token never bounces;
# the attempt budget caps then escalates (F3 escalate-only).
# CAVEAT: this exercises the heal MACHINERY on a deterministically-dark bridge.
# Recovery from genuine upstream nondeterministic non-spawn is measured by the
# production bounce→recovery telemetry that gates Tier-2 rollout (F6b), not here.
val_scenario "validate bridge heal (#453 Phase 5: keepalive respawns a dark poller)"
HBOT="valheal"
HDIR="$ROOT/local/$FLEET/runtime/bots/$HBOT"
HSTATE="$ROOT/ch/telegram-$HBOT"   # TELEGRAM_STATE_DIR — no bot.pid ⇒ bridge_state=no_bridge
HREC="$HDIR/data/.heal-restart-count"
mkdir -p "$HDIR/data" "$HSTATE"

# The selected private socket and a throwaway installed unit share one label.
_heal_conf() {   # $1 = OBSERVABILITY_BRIDGE_HEAL (0/1)   $2 = token present (y/n)
    cat > "$HDIR/bot.conf" <<CONF
BOT_NAME="$HBOT"
BOT_ID="$HBOT"
BOT_SERVICE="tmux-$HBOT"
MANAGER_TMUX="$MGR"
TELEGRAM_BOT_HANDLE="$HBOT"
TELEGRAM_STATE_DIR="$HSTATE"
TELEGRAM_TOKEN_ENV_NAME=VALHEAL_TG_TOKEN
OBSERVABILITY_BRIDGE_DOWN_GRACE=0
OBSERVABILITY_BRIDGE_HEAL=$1
BRIDGE_HEAL_MAX_ATTEMPTS=2
CONF
    if [ "$2" = "y" ]; then
        printf 'VALHEAL_TG_TOKEN=8888888:AAAAAAAAAAAAAAAAAAAA\n' > "$HDIR/.env"
    else
        rm -f "$HDIR/.env"
    fi
}

# Stub lib dir: real keepalive/native code. Fake user managers record only
# the selected restart; no real systemd or launchd unit is started.
HLIB="$ROOT/stublib"
mkdir -p "$HLIB"
ln -sf "$LIB_DIR/keepalive.sh" "$HLIB/keepalive.sh"
ln -sf "$LIB_DIR/lib-common.sh" "$HLIB/lib-common.sh"
ln -sf "$LIB_DIR/supervisor.sh" "$HLIB/supervisor.sh"
ln -sf "$LIB_DIR/runtime-admission.sh" "$HLIB/runtime-admission.sh"
val_link_plane_shim "$HLIB"
mkdir -p "$HOME/.config/systemd/user"
: > "$HOME/.config/systemd/user/tmux-$HBOT.service"
mkdir -p "$HOME/Library/LaunchAgents"
: > "$HOME/Library/LaunchAgents/tmux-$HBOT.plist"
cat > "$STUB_BIN/systemctl" <<'REC'
#!/bin/bash
if [ "$1" = --user ] && [ "$2" = restart ]; then
    c=0
    [ -f "$VAL_KEEPALIVE_RESTART_COUNT" ] && c=$(cat "$VAL_KEEPALIVE_RESTART_COUNT")
    printf '%s' "$((c + 1))" > "$VAL_KEEPALIVE_RESTART_COUNT"
fi
exit 0
REC
chmod +x "$STUB_BIN/systemctl"
cat > "$STUB_BIN/launchctl" <<'REC'
#!/bin/bash
if [ "$1" = kickstart ] && [ "$2" = -k ]; then
    c=0
    [ -f "$VAL_KEEPALIVE_RESTART_COUNT" ] && c=$(cat "$VAL_KEEPALIVE_RESTART_COUNT")
    printf '%s' "$((c + 1))" > "$VAL_KEEPALIVE_RESTART_COUNT"
fi
exit 0
REC
chmod +x "$STUB_BIN/launchctl"

# Idle pane (bare prompt glyph) so keepalive reaches the IDLE branch where the heal
# runs — the BUSY-gate is implicit in that placement.
tmux new-session -d -s "$HBOT" 'printf "\n> \n"; sleep 600'
sleep 1
_heal_reset() {   # clear the recorder + heal-ladder state between phases
    printf '%s' "0" > "$HREC"
    rm -f "$HDIR/data/.bridge-heal" "$HDIR/data/.bridge-heal-escalated"
}
run_heal() {
    CLAUDLOBBY_ROOT="$ROOT" VAL_KEEPALIVE_RESTART_COUNT="$HREC" PATH="$STUB_BIN:$PATH" \
        "$HLIB/keepalive.sh" "$HDIR" >/dev/null 2>&1 || true
}

# --- Phase A: flag ON, token present, dark poller → bounce, retry, cap, escalate ---
_heal_conf 1 y
_heal_reset
run_heal   # tick 1 → bounce #1
[ "$(cat "$HREC" 2>/dev/null || echo 0)" = "1" ] && r=yes || r=no
harness_check "heal bounces a dark poller on an idle bot (restart ladder invoked)" "$r"
val_events "$ROOT" "$FLEET" "$HBOT" bridge_heal | grep -q '"type":"bridge_heal"' && r=yes || r=no
harness_check "heal emits a bridge_heal fleet event (the BRIDGE_HEAL transition, on the plane)" "$r"
run_heal   # tick 2 → bounce #2 (reaches the cap of 2)
[ "$(cat "$HREC" 2>/dev/null || echo 0)" = "2" ] && r=yes || r=no
harness_check "heal retries up to the attempt cap (2nd bounce)" "$r"
run_heal   # tick 3 → budget exhausted → escalate-only, NO 3rd bounce
[ "$(cat "$HREC" 2>/dev/null || echo 0)" = "2" ] && r=yes || r=no
harness_check "heal stops bouncing at the cap (no 3rd bounce — F3 escalate-only)" "$r"
[ -f "$HDIR/data/.bridge-heal-escalated" ] && r=yes || r=no
harness_check "heal escalates once when the budget is exhausted" "$r"
val_events "$ROOT" "$FLEET" "$HBOT" bridge_heal | grep -q 'budget exhausted' && r=yes || r=no
harness_check "heal logs budget-exhausted escalation" "$r"

# --- Phase B: flag OFF, same dark poller → never bounces (the F6b gate) ---
_heal_conf 0 y
_heal_reset
run_heal
[ "$(cat "$HREC" 2>/dev/null || echo 0)" = "0" ] && r=yes || r=no
harness_check "heal is a no-op when OBSERVABILITY_BRIDGE_HEAL!=1 (F6b gate holds)" "$r"

# --- Phase C: flag ON but token unresolvable → no_token, never bounce (F2/5e) ---
_heal_conf 1 n
_heal_reset
run_heal
[ "$(cat "$HREC" 2>/dev/null || echo 0)" = "0" ] && r=yes || r=no
harness_check "heal never bounces on no_token (a bounce cannot conjure a missing token)" "$r"

# ===========================================================================
# #608 — a tokenless canary/throwaway (EXPECT_NO_TOKEN=1) must NOT fire the
# no_token alert at BRING-UP or via FLEET-PULSE; a REAL bot with no token still
# MUST. Both hit the SAME classification (handle set, token unresolvable →
# no_token); the ONLY difference is the marker, so any divergence below IS the
# exemption. Drive the REAL bringup + down-state deciders (the exact functions
# that choose to alert), so the fix is OBSERVED end-to-end — not just composed.
val_scenario "validate no_token canary exemption (#608: EXPECT_NO_TOKEN gates the alert)"
NTBOTS="$ROOT/local/$FLEET/runtime/bots"
NTC="$NTBOTS/valcanary"   # EXPECT_NO_TOKEN=1 → exempt throwaway
NTR="$NTBOTS/valreal"     # no marker → real bot, a missing token is a fault
# The bring-up alerts are fleet-level receipts (the old state/events/ file).
nt_events() { val_events "$ROOT" "$FLEET" fleet; }
_nt_conf() {   # $1 = bot dir   $2 = y|n (carry the canary marker?). Handle set, token absent.
    local d="$1" b; b="$(basename "$1")"
    mkdir -p "$d/data"
    cat > "$d/bot.conf" <<CONF
BOT_NAME="$b"
BOT_ID="$b"
BOT_SERVICE=""
MANAGER_TMUX="$MGR"
TELEGRAM_BOT_HANDLE="$b"
TELEGRAM_TOKEN_ENV_NAME=NT_ABSENT_TOKEN
CONF
    [ "$2" = y ] && printf 'EXPECT_NO_TOKEN=1\n' >> "$d/bot.conf" || true
}
_nt_conf "$NTC" y
_nt_conf "$NTR" n

# Sanity: identical token-absent input — both classify as no_token.
{ [ "$(bridge_state "$NTC" 2>/dev/null || true)" = "no_token" ] \
  && [ "$(bridge_state "$NTR" 2>/dev/null || true)" = "no_token" ]; } && r=yes || r=no
harness_check "#608 canary + real both classify no_token (same token-absent input)" "$r"

# --- Bring-up path (bridge_bringup_verify): canary silent, real escalates ---
ntv="$(CLAUDLOBBY_ROOT="$ROOT" bridge_bringup_verify "$NTC" "$(dirname "$NTC")" 0 2>/dev/null || true)"
[ "$ntv" = "expected:no_token" ] && r=yes || r=no
harness_check "#608 canary bring-up verdict is expected:no_token (marker exempts)" "$r"
nt_events | grep -q 'valcanary Telegram bridge no_token' && r=no || r=yes
harness_check "#608 canary bring-up emits NO bridge_down alert (no fleet event)" "$r"

ntv="$(CLAUDLOBBY_ROOT="$ROOT" bridge_bringup_verify "$NTR" "$(dirname "$NTR")" 0 2>/dev/null || true)"
[ "$ntv" = "missing:no_token" ] && r=yes || r=no
harness_check "#608 real-bot bring-up verdict is missing:no_token (still a fault)" "$r"
nt_events | grep -q 'valreal Telegram bridge no_token at bring-up' && r=yes || r=no
harness_check "#608 real-bot bring-up DOES emit the no_token bridge_down alert" "$r"

# --- Fleet-pulse path (bridge_down_state, grace 0): canary not-down, real down ---
CLAUDLOBBY_ROOT="$ROOT" bridge_down_state "$NTC" 0 >/dev/null 2>&1 && r=no || r=yes  # rc 0 = down
harness_check "#608 canary is NOT actionably down for fleet-pulse (no pulse alert)" "$r"
[ "$(CLAUDLOBBY_ROOT="$ROOT" bridge_down_state "$NTR" 0 2>/dev/null || true)" = "no_token" ] && r=yes || r=no
harness_check "#608 real bot IS actionably down (no_token) for fleet-pulse" "$r"

# ===========================================================================
# The no_bridge bring-up alert must tell the truth about auto-heal. keepalive's
# _bridge_heal is gated OFF fleet-wide (OBSERVABILITY_BRIDGE_HEAL != 1), so an
# alert that promises "keepalive will heal" lies whenever the gate is off — and
# even when on, the poller is an MCP stdio child of claude, so the only lever is
# a full bot bounce, never a gentle in-place respawn. Reuse the #453 dark-bridge
# fixture (valheal: no bot.pid -> no_bridge) and drive the REAL
# bridge_bringup_verify in both gate states — the verify reads the gate from the
# env, so one fixture serves both. Assert the emitted alert text tracks reality.
val_scenario "validate bridge_down heal-honesty (OBSERVABILITY_BRIDGE_HEAL gates the wording)"
_heal_conf 0 y   # token present, dark poller -> no_bridge (gate in bot.conf is inert here; verify reads the env)

# Sanity: token resolves + poller absent classifies no_bridge (not no_token/no_handle).
[ "$(bridge_state "$HDIR" 2>/dev/null || true)" = "no_bridge" ] && r=yes || r=no
harness_check "heal-honesty fixture classifies no_bridge (token set, poller absent)" "$r"

# --- Gate OFF (fleet default): the alert must NOT promise a heal that never runs ---
bhv="$(CLAUDLOBBY_ROOT="$ROOT" OBSERVABILITY_BRIDGE_HEAL=0 \
    bridge_bringup_verify "$HDIR" "$(dirname "$HDIR")" 0 2>/dev/null || true)"
[ "$bhv" = "missing:no_bridge" ] && r=yes || r=no
harness_check "gate-off bring-up verdict is missing:no_bridge (unchanged)" "$r"
bhoff="$(nt_events | grep 'valheal Telegram bridge down at bring-up' | tail -n1 || true)"
printf '%s' "$bhoff" | grep -q 'dark until restart' && r=yes || r=no
harness_check "gate-off alert states inbound dark until restart (honest, mirrors no_token)" "$r"
printf '%s' "$bhoff" | grep -q 'keepalive will heal' && r=no || r=yes
harness_check "gate-off alert drops the false 'keepalive will heal' promise" "$r"

# --- Gate ON: the alert states a bounce (full claude restart), not a respawn ---
CLAUDLOBBY_ROOT="$ROOT" OBSERVABILITY_BRIDGE_HEAL=1 \
    bridge_bringup_verify "$HDIR" "$(dirname "$HDIR")" 0 >/dev/null 2>&1 || true
nt_events | grep -q 'valheal Telegram bridge down at bring-up.*bounce' && r=yes || r=no
harness_check "gate-on alert states keepalive will bounce to recover" "$r"

# ===========================================================================
# #579 — the dead-session path must emit a RESTART line the uptime parser reads.
# The #577 review: test_uptime.py only feeds the PARSER a hand-written sample;
# nothing drove keepalive's real dead-session branch to prove it EMITS a line the
# parser recognizes — so the #577 restart_bot_service extraction left that wording
# one refactor from silently drifting out of uptime.py's _LOG_LINE_RE. Drive the
# real path (a session-less bot with an installed throwaway unit and fake
# systemctl) and assert the REAL parser extracts a RESTART from the emitted log.
val_scenario "validate dead-session RESTART line (#579: keepalive emitter ⇄ uptime parser)"
DBOT="valdead"
DDIR="$ROOT/local/$FLEET/runtime/bots/$DBOT"
mkdir -p "$DDIR/data"
# A COMPOSED bot's shape: FLEET_NAME + BOT_SERVICE (the private tmux socket). Both
# are load-bearing for what this scenario asserts — with no FLEET_NAME keepalive
# anchors the restart on the HOST sentinel and records no per-bot fact, and with
# FLEET_NAME but no BOT_SERVICE the socket resolver refuses before the dead-session
# branch is reached (both probed on a throwaway rig, F18 R2b). The unit below
# exists only in the harness HOME, so the native action reaches no real service.
cat > "$DDIR/bot.conf" <<CONF
BOT_NAME="$DBOT"
BOT_ID="$DBOT"
BOT_SERVICE="com.val.$DBOT"
FLEET_NAME="$FLEET"
MANAGER_TMUX="$MGR"
CONF
# No tmux session for valdead on its socket → keepalive takes the dead-session
# branch. The RESTART log line is echoed before the restart action fires, so it
# lands regardless of the (stubbed) restart.
: > "$HOME/.config/systemd/user/com.val.$DBOT.service"
: > "$HOME/Library/LaunchAgents/com.val.$DBOT.plist"
CLAUDLOBBY_ROOT="$ROOT" VAL_KEEPALIVE_RESTART_COUNT="$HREC" PATH="$STUB_BIN:$PATH" \
    "$HLIB/keepalive.sh" "$DDIR" >/dev/null 2>&1 || true
grep -qE 'RESTART.*session dead' "$DDIR/keepalive.log" 2>/dev/null && r=yes || r=no
harness_check "keepalive dead-session path emits a RESTART … session dead log line" "$r"
# Load-bearing assertion: the READER the fleet consumes must see that restart.
# F18 closure R2b: the keepalive.log parser is gone with the file; `claudlobby
# uptime` reads the plane's keepalive entries — the RESTART is the
# keepalive_restart fleet event the real tick landed. The tick's emission is
# detached (the native shim reaches the private daemon in the background), so poll, bounded.
dead_restarts=$(val_poll 40 0.5 val_restarts "$ROOT" "$FLEET" "$DBOT")
[ "${dead_restarts:-0}" -ge 1 ] && r=yes || r=no
harness_check "the plane's keepalive entries yield the RESTART the real tick landed (#579, F18 R2b)" "$r"

# Regression guard: send_reload_command must resend Enter ONLY when the TUI
# swallowed it (command still on the input line), never after a clean submit.
# This fixture consumes each submitted line and redraws a fresh prompt below it,
# mimicking Claude Code — where a submitted command scrolls up into the transcript
# but stays visible in the pane. A verify scoped to the whole pane matches that
# scrolled-up text and fires a spurious empty Enter at the idle prompt; one scoped
# to the bottom input line does not. Assert exactly one submission per reload
# command (2 total) — i.e. zero spurious Enters. The idle checks above only assert
# the commands appear, so without this a widened/deleted verify regresses silently.
SBOT_DIR="$ROOT/local/$FLEET/runtime/bots/$SBOT"
mkdir -p "$SBOT_DIR/data"
cat > "$SBOT_DIR/bot.conf" <<CONF
BOT_NAME="$SBOT"
BOT_ID="$SBOT"
BOT_SERVICE=""
MANAGER_TMUX="$MGR"
CONF
SUBMIT_LOG="$SBOT_DIR/submits.log"
: > "$SUBMIT_LOG"
# Idle prompt so keepalive takes the reload branch; each read logs the submission,
# then prints it and pushes it well above the bottom input line, so only a
# genuinely-unsubmitted command is still at the prompt for the verify to match.
#
# The prompt is drawn inside a bordered box with footer lines BELOW it, because
# that is where Claude Code puts it — the input line is never the last line of
# the pane. A fixture that put the prompt last would let a verify that only ever
# reads the last few lines pass here while never once reaching the input line in
# production, which is exactly how the pre-#763 `tail -3` verify shipped dead.
cat > "$SBOT_DIR/fixture.sh" <<FIX
#!/bin/bash
draw_prompt() {
    printf -- '--------\n> \n--------\n\n  auto mode on\n'
}
draw_prompt
while IFS= read -r l; do
    printf '%s\n' "\$l" >> "$SUBMIT_LOG"
    printf 'sent[%s]\n\n\n\n\n\n\n' "\$l"
    draw_prompt
done
FIX
tmux new-session -d -s "$SBOT" "bash '$SBOT_DIR/fixture.sh'"
sleep 1
touch "$SBOT_DIR/data/.reload-pending"
CLAUDLOBBY_ROOT="$ROOT" "$LIB_DIR/keepalive.sh" "$SBOT_DIR" >/dev/null 2>&1 || true
sleep 1
submits=$(wc -l < "$SUBMIT_LOG")
[ "$submits" -eq 2 ] && r=yes || r=no
harness_check "send_reload_command fires no spurious Enter on clean submit (verify scoped to prompt)" "$r"

# === Scenario 2: fresh native startup with authored startup prompt ===
# Drive the REAL start-bot.sh against a throwaway bot whose `claude` is a stub
# injected via CLAUDE_BIN (prints the readiness string, then `cat` so send-keys
# echo into the pane), with plugin management off (empty FLEET_PLUGINS_REQUIRED)
# so the start is hermetic and fast — no real auth, MCP, or plugin network call.
# The stub is a fresh provider session; native continuation is covered by the
# exact-session lifecycle tests and never sends a model-written handoff.
RB_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/claudlobby-validate-rb.XXXXXX")"
RB_ROOT="$(cd "$RB_ROOT" && pwd -P)"
val_initialize_plane "$RB_ROOT"
val_start_fixture_daemon "$RB_ROOT"
RB_PLANE_SOCKET="$VAL_LAST_PLANE_SOCKET"
RB_DIR="$RB_ROOT/local/$FLEET/runtime/bots/valrb"
mkdir -p "$RB_DIR/.claude" "$RB_DIR/logs" "$RB_ROOT/bin" "$RB_ROOT/tmp"
# Controlled HOME with consent pre-accepted. start-bot.sh's consent block runs
# with_lock on $HOME/.claude/settings.json.lock, which fails on a fresh HOME (no
# .claude dir yet) under set -e — a CI runner's empty HOME would abort start-bot.sh
# before the resume injection ever fires. Pinning HOME keeps the scenario hermetic.
RB_HOME="$RB_ROOT/home"
mkdir -p "$RB_HOME/.claude"
printf '{"skipAutoPermissionPrompt":true,"skipDangerousModePermissionPrompt":true}\n' > "$RB_HOME/.claude/settings.json"
cat > "$RB_ROOT/bin/claude" <<STUB
#!/bin/bash
if [ "\${1:-}" = --version ]; then echo '2.1.281 (Claude Code)'; exit 0; fi
exec $VAL_BOX
STUB
chmod +x "$RB_ROOT/bin/claude"
printf '%s\n' "$RB_ROOT" > "$RB_ROOT/.claudlobby-harness-root"
# Render the real unit declarations into the private committed fixture, without
# enrolling them. start-bot's native-session door reads those exact bindings.
printf 'fleet:\n  name: %s\n  manager: valrb\n  service_prefix: tmux\n  bots:\n    valrb: {expertise: [testing]}\n' "$FLEET" > "$RB_ROOT/local/$FLEET/fleet.yaml"
RB_CLI="$("$VAL_PY" "$VAL_REPO/harness/compose.py" --root "$RB_ROOT" --fleet "$FLEET" --bot valrb --prepare-runtime --record-plane)"
cat > "$RB_DIR/bot.conf" <<CONF
CLAUDLOBBY_CLI="$RB_CLI"
CLAUDLOBBY_INSTALLATION="$(dirname "$(dirname "$RB_CLI")")"
CLAUDLOBBY_NATIVE_DIR="$LIB_DIR"
CLAUDLOBBY_LIBRARY_DIR="$VAL_REPO/library"
FLEET_ROOT="$RB_ROOT/local/$FLEET"
BOT_NAME="valrb"
BOT_ID="valrb"
BOT_LABEL="valrb"
BOT_SERVICE="tmux.valrb"
MANAGER_TMUX="$MGR"
STARTUP_PROMPT="ZZZ_STARTUPMARK"
FLEET_PLUGINS_REQUIRED=""
CONF
RB_SESSION="$(tmux_session_name "$RB_DIR")"
_run_startbot() {  # <fresh|stale> compatibility labels for captured evidence
    tmux kill-session -t "$RB_SESSION" 2>/dev/null || true
    sleep 0.3
    TMPDIR="$RB_ROOT/tmp" BOOT_LOCK_HOLD_S=0 CLAUDE_BIN="$RB_ROOT/bin/claude" \
        HOME="$RB_HOME" PATH="$RB_ROOT/bin:$PATH" CLAUDLOBBY_ROOT="$RB_ROOT" PLANE_SOCKET="$RB_PLANE_SOCKET" \
        "$LIB_DIR/start-bot.sh" "$RB_DIR" >"$RB_ROOT/startbot.$1.out" 2>&1 || true
    sleep 1
    tmux capture-pane -t "$RB_SESSION" -p 2>/dev/null || true
}
val_scenario "validate-bot-change: fresh native startup"
mkdir -p "$RB_DIR/data"
for _m997 in .held .unknown .limit; do printf '1700000000\n' > "$RB_DIR/data/$_m997"; done
pane_fresh="$(_run_startbot fresh)"
[ ! -e "$RB_DIR/data/.held" ] && [ ! -e "$RB_DIR/data/.unknown" ] && [ -e "$RB_DIR/data/.limit" ] && r=yes || r=no
harness_check "#997 start-bot.sh starts a session without the last one's pane markers (.held, .unknown), keeping .limit" "$r"
rm -f "$RB_DIR/data/.limit"
printf '%s' "$pane_fresh" | grep -q 'ZZZ_STARTUPMARK' && r=yes || r=no
harness_check "fresh native session receives the authored STARTUP_PROMPT" "$r"
# #2158: on Linux the real start-bot.sh starts the session under the bot's own
# child subreaper, which adopts the tmux server, and leaves with the session.
if [ "$_OS" = Linux ]; then
    _sr_line="$(grep ' SUBREAPER ' "$RB_DIR/logs/startup.log" 2>/dev/null | tail -1 || true)"
    _sr_pid="$(sed -n 's/.* subreaper=\([0-9][0-9]*\) .*/\1/p' <<<"$_sr_line")"
    _sr_srv="$(sed -n 's/.* server=\([0-9][0-9]*\) .*/\1/p' <<<"$_sr_line")"
    { [ -n "$_sr_pid" ] && [ -n "$_sr_srv" ] \
        && [ "$(ps -o comm= -p "$_sr_pid" 2>/dev/null)" = bot-subreaper ] \
        && [ "$(ps -o ppid= -p "$_sr_srv" 2>/dev/null | tr -d ' ')" = "$_sr_pid" ]; } && r=yes || r=no
    harness_check "start-bot.sh starts the session under the bot's own subreaper (#2158)" "$r"
fi
pane_stale="$(_run_startbot stale)"
if [ "$_OS" = Linux ]; then
    r=no
    if [ -n "${_sr_pid:-}" ]; then
        _sr_state="$(ps -o stat= -p "$_sr_pid" 2>/dev/null || true)"
        case "$_sr_state" in ""|Z*) r=yes ;; esac
    fi
    harness_check "the subreaper leaves once its session is gone (#2158)" "$r"
fi
# === Scenario 2a: the staged fleet link is what start-bot launches (#1768) ===
# The REAL start-bot.sh with NO CLAUDE_BIN, and the link an armed claude-update
# leaves at $CLAUDLOBBY_ROOT/state/bin/claude. The session AND the plugin step
# (plugin_ensure is handed start-bot's resolved binary) must both go through it.
# start-bot rebuilds PATH, so no harness stub dir can stand in for the link: the
# link's stub announces itself in the pane and logs its plugin calls.
val_scenario "validate-bot-change: staged fleet link launched (#1768)"
RB_STAGED="$RB_ROOT/staged/claude.exe"
mkdir -p "$RB_ROOT/staged" "$RB_ROOT/state/bin"
cat > "$RB_STAGED" <<STUB
#!/bin/bash
if [ "\${1:-}" = --version ]; then echo '2.1.281 (Claude Code)'; exit 0; fi
if [ "\${1:-}" = plugin ]; then echo "\$*" >> "$RB_ROOT/staged-plugin-argv.log"; exit 0; fi
echo ZZZ_STAGED_LINK_LAUNCHED
exec $VAL_BOX
STUB
chmod +x "$RB_STAGED"
ln -sfn "$RB_STAGED" "$RB_ROOT/state/bin/claude"
_rb_conf_saved="$(cat "$RB_DIR/bot.conf")"
printf 'FLEET_PLUGINS_REQUIRED="valstaged@ValMarketplace"\n' >> "$RB_DIR/bot.conf"
rm -f "$RB_ROOT/staged-plugin-argv.log"
tmux kill-session -t "$RB_SESSION" 2>/dev/null || true
sleep 0.3
TMPDIR="$RB_ROOT/tmp" BOOT_LOCK_HOLD_S=0 \
    HOME="$RB_HOME" PATH="$RB_ROOT/bin:$PATH" CLAUDLOBBY_ROOT="$RB_ROOT" PLANE_SOCKET="$RB_PLANE_SOCKET" \
    env -u CLAUDE_BIN "$LIB_DIR/start-bot.sh" "$RB_DIR" >"$RB_ROOT/startbot.staged.out" 2>&1 || true
sleep 1
pane_staged="$(tmux capture-pane -t "$RB_SESSION" -p 2>/dev/null || true)"
printf '%s' "$pane_staged" | grep -q ZZZ_STAGED_LINK_LAUNCHED && r=yes || r=no
harness_check "no CLAUDE_BIN: start-bot launches the staged fleet link" "$r"
grep -q '^plugin ' "$RB_ROOT/staged-plugin-argv.log" 2>/dev/null && r=yes || r=no
harness_check "  ...and plugin_ensure runs the plugin step through the same link" "$r"
printf '%s\n' "$_rb_conf_saved" > "$RB_DIR/bot.conf"
rm -f "$RB_ROOT/state/bin/claude"
tmux kill-session -t "$RB_SESSION" 2>/dev/null || true

# === Scenario 2b: readiness probe — READY vs TIMEOUT + rc_timeout event (#533/#751) ===
# Same REAL start-bot.sh. The probe now asserts bridge_state ground truth, not a
# bring-up pane string (#751: the old `remote-control is active` grep drifted out of
# current builds and false-fired rc_timeout on every start). Positive path first
# (the fresh/stale valrb above has no TELEGRAM_BOT_HANDLE -> bridge_state no_handle
# -> ready, no poller to await): READY logged, NO rc_timeout. Then the negative
# path: a CHANNEL bot whose poller never wrote a live bot.pid -> bridge_state
# no_bridge -> the probe must TIMEOUT and emit the (now true-positive) rc_timeout
# event fleet-pulse escalates. Empirical proof of #533 items 3-4 + the #751 fix
# (unit tests prove composition; only running start-bot proves the event fires —
# and, for #751, that a ready bot no longer FALSELY fires). RC_READY_TIMEOUT_S=1
# keeps the negative run fast — the 90s default is untestable in a harness (poll 2
# is a single check now, so there is no second timeout to shorten).
val_scenario "validate-bot-change: readiness alerting (#533 items 3-4, #751)"
_rc_fail_before=$fail
grep -q 'READY —' "$RB_DIR/logs/startup.log" 2>/dev/null && r=yes || r=no
harness_check "bridge_state ready (no_handle bot) -> READY recorded in startup.log" "$r"
val_events "$RB_ROOT" "$FLEET" valrb rc_timeout | grep -q '"type":"rc_timeout"' && r=no || r=yes
harness_check "ready verdict -> no rc_timeout event (no false alarm, #751)" "$r"

# Negative: reconfigure valrb as a CHANNEL bot (handle + a resolvable token) whose
# poller never came up — no bot.pid under TELEGRAM_STATE_DIR -> bridge_state stays
# no_bridge -> the probe times out and emits the now-true-positive rc_timeout.
cat > "$RB_ROOT/bin/claude" <<STUB
#!/bin/bash
if [ "\${1:-}" = --version ]; then echo '2.1.281 (Claude Code)'; exit 0; fi
exec $VAL_BOX
STUB
chmod +x "$RB_ROOT/bin/claude"
cat >> "$RB_DIR/bot.conf" <<CONF
TELEGRAM_BOT_HANDLE="valrb"
TELEGRAM_TOKEN_ENV_NAME="VALRB_TOKEN"
TELEGRAM_STATE_DIR="$RB_DIR/state"
CONF
printf 'VALRB_TOKEN=8888888:AAAAAAAAAAAAAAAAAAAA\n' > "$RB_DIR/.env"
mkdir -p "$RB_DIR/state"   # exists, but no bot.pid -> bridge_state no_bridge
tmux kill-session -t "$RB_SESSION" 2>/dev/null || true
sleep 0.3
# A 2020 handoff keeps the fresh start clean. The gate reads .claude/session.md
# here: no renewal recorded a replaced session, whose own
# R/sessions/<ID>/handoff.md it would read instead (#2924).
printf -- '---\ncwd: %s\nlast_updated: %s\nschema_version: 2\n---\n' "$RB_DIR" "2020-01-01T00:00:00Z" \
    > "$RB_DIR/.claude/session.md"
# CLAUDE_CONFIG_DIR= is load-bearing, not tidiness (#1358): HOME is already
# pinned, but an operator with that variable exported would send start-bot to
# their REAL ~/.claude cache, and the #1358 negative control below would then be
# asserting an absence in a file this harness does not own. Empty, not unset, is
# the same thing to the ${VAR:-default} the helper uses, and says so explicitly.
TMPDIR="$RB_ROOT/tmp" BOOT_LOCK_HOLD_S=0 RC_READY_TIMEOUT_S=1 \
    CLAUDE_BIN="$RB_ROOT/bin/claude" CLAUDE_CONFIG_DIR='' \
    HOME="$RB_HOME" PATH="$RB_ROOT/bin:$PATH" CLAUDLOBBY_ROOT="$RB_ROOT" PLANE_SOCKET="$RB_PLANE_SOCKET" \
    "$LIB_DIR/start-bot.sh" "$RB_DIR" >"$RB_ROOT/startbot.timeout.out" 2>&1 || true
sleep 1
grep -q 'TIMEOUT' "$RB_DIR/logs/startup.log" 2>/dev/null && r=yes || r=no
harness_check "no RC string -> TIMEOUT recorded in startup.log" "$r"
_rcev="$(val_events "$RB_ROOT" "$FLEET" valrb rc_timeout | head -1 || true)"
[ -n "$_rcev" ] && r=yes || r=no
harness_check "TIMEOUT emits an rc_timeout fleet event (fleet-pulse escalation input)" "$r"
if [ -n "$_rcev" ]; then
    printf '%s' "$_rcev" | python3 -c "import sys,json; e=json.loads(sys.stdin.readline()); sys.exit(0 if e['type']=='rc_timeout' and e['ts'] else 1)" 2>/dev/null && r=yes || r=no
else r=no; fi
harness_check "rc_timeout event is valid JSON with ts+type (fleet-pulse-readable)" "$r"

# --- #1358: a host-global MCP auth-cache skip must be VISIBLE at TIMEOUT ------
# The TIMEOUT above is accurate and tells an operator nothing. When Claude Code
# holds the channel plugin in <config>/mcp-needs-auth-cache.json it does not
# START the poller and fail -- it SKIPS SPAWNING it, so every instrument reads
# "poller dead" and none reads "poller never attempted". That is restart-immune
# BY DESIGN: 35 minutes and four restarts by two operators here (2026-08-25),
# and a stalled fleet-wide rolling restart another fleet reports (2026-09-19,
# relayed onto #1358, unverified on this host).
#
# The run just above is the NEGATIVE CONTROL and its position is deliberate: it
# timed out with an UNARMED cache, so the absence asserted here is an absence
# this instrument is demonstrably capable of breaking -- proven by the armed
# re-run immediately below. A silence never shown to be breakable is worth
# nothing, and asserting one is how a dead check passes forever.
grep -q 'AUTH_CACHE_ARMED —' "$RB_DIR/logs/startup.log" 2>/dev/null && r=no || r=yes
harness_check "#1358 unarmed cache -> no AUTH_CACHE_ARMED line (the silence is the control)" "$r"

# Arm it. HOME is pinned to $RB_HOME for every start-bot call in this scenario,
# so this exercises the PRODUCTION resolution ($HOME/.claude) rather than a
# per-bot CLAUDE_CONFIG_DIR override, and cannot reach the operator cache. The
# payload is a real recorded entry, copied byte-for-byte from a live armed host
# cache (2026-09-20T09:49:01-04:00) rather than invented, so the parse is
# exercised against the shape the defect actually produces.
printf '{"plugin:telegram:telegram":{"timestamp":1789912141541,"id":"3eaf116ce58465c5"}}' \
    > "$RB_HOME/.claude/mcp-needs-auth-cache.json"
tmux kill-session -t "$RB_SESSION" 2>/dev/null || true
sleep 0.3
TMPDIR="$RB_ROOT/tmp" BOOT_LOCK_HOLD_S=0 RC_READY_TIMEOUT_S=1 \
    CLAUDE_BIN="$RB_ROOT/bin/claude" CLAUDE_CONFIG_DIR='' \
    HOME="$RB_HOME" PATH="$RB_ROOT/bin:$PATH" CLAUDLOBBY_ROOT="$RB_ROOT" PLANE_SOCKET="$RB_PLANE_SOCKET" \
    "$LIB_DIR/start-bot.sh" "$RB_DIR" >"$RB_ROOT/startbot.authcache.out" 2>&1 || true
sleep 1
# Select on "AUTH_CACHE_ARMED —", not the bare token: the BRIDGE_MISSING line
# below deliberately POINTS at this one by name ("see the AUTH_CACHE_ARMED line
# above"), so a bare-token `tail -1` picks the pointer instead of the note. That
# is not hypothetical -- it is what the first run of this block did, and it
# failed five content assertions while the behaviour under test was entirely
# correct. The em dash is what the helper emits directly after the token.
_acline="$(grep 'AUTH_CACHE_ARMED —' "$RB_DIR/logs/startup.log" 2>/dev/null | tail -1 || true)"
[ -n "$_acline" ] && r=yes || r=no
harness_check "#1358 armed cache -> AUTH_CACHE_ARMED recorded at TIMEOUT" "$r"
# Isolation asserted from the artifact itself, not merely arranged above: a run
# that silently fell back to the operator cache would otherwise pass here by
# coincidence on any host that happened to be armed.
case "$_acline" in *"Cache: $RB_HOME/"*) r=yes ;; *) r=no ;; esac
harness_check "#1358 the line names the THROWAWAY cache, never the operator's" "$r"
case "$_acline" in *"plugin:telegram:telegram"*) r=yes ;; *) r=no ;; esac
harness_check "#1358 the line names the SKIPPED mcp server" "$r"
# Year only: the entry renders in the harness host local time, and pinning the
# clock face would make this fail by timezone rather than by defect.
case "$_acline" in *"recorded 2026-"*) r=yes ;; *) r=no ;; esac
harness_check "#1358 the line names WHEN the entry was recorded" "$r"
case "$_acline" in *"NOT evidence about this bot"*) r=yes ;; *) r=no ;; esac
harness_check "#1358 the line states the cache is not this bot's own credential" "$r"
case "$_acline" in *"printf '{}' > $RB_HOME/"*) r=yes ;; *) r=no ;; esac
harness_check "#1358 the line carries the remedy, addressed at the file it read" "$r"
# The heal advice further down the same boot must not contradict the line above
# it. "keepalive owns heal" is right for every other cause and precisely wrong
# for this one, because the restart it prescribes re-reads the same cache.
_bmline="$(grep 'BRIDGE_MISSING' "$RB_DIR/logs/startup.log" 2>/dev/null | tail -1 || true)"
case "$_bmline" in *"keepalive CANNOT heal this one"*) r=yes ;; *) r=no ;; esac
harness_check "#1358 armed cache -> BRIDGE_MISSING withdraws the keepalive remedy" "$r"
# ...and the unarmed boot earlier in this same log still carries it, so the
# withdrawal is conditional rather than a blanket rewrite of the advice.
case "$(grep 'BRIDGE_MISSING' "$RB_DIR/logs/startup.log" | head -1)" in
    *"keepalive owns heal"*) r=yes ;; *) r=no ;;
esac
harness_check "#1358 unarmed cache -> BRIDGE_MISSING keeps the normal keepalive remedy" "$r"

# The same read, carried onto the event: an rc_timeout that reaches fleet-pulse
# escalation should arrive already naming its most likely cause.
_acev="$(val_events "$RB_ROOT" "$FLEET" valrb rc_timeout | tail -1 || true)"
case "$_acev" in *'"auth_cache_armed":true'*) r=yes ;; *) r=no ;; esac
harness_check "#1358 rc_timeout event carries auth_cache_armed (escalation sees the cause)" "$r"

# --- #1358: a cache we could NOT read must not answer as a cache that is CLEAR
# The third state. The first revision of this change collapsed it: six silent
# conditions, only two of which meant "nothing there", all landing as
# auth_cache_armed:false on the plane -- a cannot-look published as a
# nothing-found, in the direction nobody audits.
#
# Malformed JSON is the likeliest real trigger rather than an exotic one: the
# cache is host-global and written by Claude Code at arbitrary moments, so a read
# concurrent with a write lands exactly here.
printf 'not json {{{' > "$RB_HOME/.claude/mcp-needs-auth-cache.json"
tmux kill-session -t "$RB_SESSION" 2>/dev/null || true
sleep 0.3
TMPDIR="$RB_ROOT/tmp" BOOT_LOCK_HOLD_S=0 RC_READY_TIMEOUT_S=1 \
    CLAUDE_BIN="$RB_ROOT/bin/claude" CLAUDE_CONFIG_DIR='' \
    HOME="$RB_HOME" PATH="$RB_ROOT/bin:$PATH" CLAUDLOBBY_ROOT="$RB_ROOT" PLANE_SOCKET="$RB_PLANE_SOCKET" \
    "$LIB_DIR/start-bot.sh" "$RB_DIR" >"$RB_ROOT/startbot.authunknown.out" 2>&1 || true
sleep 1
_acunk="$(grep 'AUTH_CACHE_UNKNOWN —' "$RB_DIR/logs/startup.log" 2>/dev/null | tail -1 || true)"
[ -n "$_acunk" ] && r=yes || r=no
harness_check "#1358 an unreadable cache -> AUTH_CACHE_UNKNOWN, never silence" "$r"
case "$_acunk" in *"NOT evidence the cache is clear"*) r=yes ;; *) r=no ;; esac
harness_check "#1358   ...and the line says so, so it cannot be read as an all-clear" "$r"
# The plane row is the part that matters: `false` there reads as measured, and
# nothing downstream can recover that it was never looked up.
_acev_unk="$(val_events "$RB_ROOT" "$FLEET" valrb rc_timeout | tail -1 || true)"
case "$_acev_unk" in *'"auth_cache_armed":null'*) r=yes ;; *) r=no ;; esac
harness_check "#1358 an undetermined cache rides the event as null, never false" "$r"
_bmunk="$(grep 'BRIDGE_MISSING' "$RB_DIR/logs/startup.log" 2>/dev/null | tail -1 || true)"
case "$_bmunk" in *"could NOT be determined"*) r=yes ;; *) r=no ;; esac
harness_check "#1358 undetermined cache -> BRIDGE_MISSING withholds the keepalive promise" "$r"

# --- #2927: the resume gate reads the handoff in both layouts #2924 names ---
# The runs above seeded the per-directory .claude/session.md (2020), and with
# no renewal recorded the gate read it there. Here a renewal has recorded the
# session this start replaces, as `bot restart --fresh` does, and that
# session's own handoff under the bot's clauDNA state directory
# (data/claudna/sessions/<ID>/handoff.md) is saved now, beside the 2020 file.
# The harness composes no session provider, so a fresh handoff makes the gate
# name the file it read and send nothing, where the 2020 file makes it start
# clean: the two layouts read differently.
grep -q 'RESUME SKIP — fresh session; handoff older than' "$RB_DIR/logs/startup.log" 2>/dev/null && r=yes || r=no
harness_check "#2927 no renewal recorded -> the gate read the per-directory 2020 handoff and started clean" "$r"
_rs_lines="$(wc -l < "$RB_DIR/logs/startup.log" 2>/dev/null || echo 0)"
_rs_sid="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["session_id"])' \
    "$RB_DIR/data/native-session.json" 2>/dev/null || true)"
_rs_prev="11111111-1111-4111-8111-111111111111"  # a placeholder: the replaced session's ID
_rs_own="$RB_DIR/data/claudna/sessions/$_rs_prev/handoff.md"
mkdir -p "$RB_DIR/data/claudna/sessions/$_rs_prev"
printf '{"schema":1,"session_id":"%s","predecessor":"%s"}\n' "$_rs_sid" "$_rs_prev" \
    > "$RB_DIR/data/native-session-predecessor.json"
printf -- '---\ncwd: %s\nlast_updated: %s\nschema_version: 2\n---\n' "$RB_DIR" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    > "$_rs_own"
tmux kill-session -t "$RB_SESSION" 2>/dev/null || true
sleep 0.3
TMPDIR="$RB_ROOT/tmp" BOOT_LOCK_HOLD_S=0 RC_READY_TIMEOUT_S=1 \
    CLAUDE_BIN="$RB_ROOT/bin/claude" CLAUDE_CONFIG_DIR='' \
    HOME="$RB_HOME" PATH="$RB_ROOT/bin:$PATH" CLAUDLOBBY_ROOT="$RB_ROOT" PLANE_SOCKET="$RB_PLANE_SOCKET" \
    "$LIB_DIR/start-bot.sh" "$RB_DIR" >"$RB_ROOT/startbot.ownhandoff.out" 2>&1 || true
sleep 1
_rs_line="$(tail -n "+$((_rs_lines + 1))" "$RB_DIR/logs/startup.log" 2>/dev/null | grep 'RESUME SKIP' | tail -1 || true)"
case "$_rs_line" in *"no resume command"*"it stays at $_rs_own") r=yes ;; *) r=no ;; esac
harness_check "#2927 a renewal recorded -> the gate read the replaced session's own handoff, not the 2020 file beside it" "$r"
rm -rf "$RB_DIR/data/native-session-predecessor.json" "$RB_DIR/data/claudna"

if [ "$fail" -gt "$_rc_fail_before" ]; then
    echo "  --- DIAGNOSTIC: RC readiness checks failed ---"
    echo "  [startup.log]"; sed 's/^/    /' "$RB_DIR/logs/startup.log" 2>/dev/null || echo "    (none)"
    echo "  [events]"; val_diag val_events "$RB_ROOT" "$FLEET" valrb; echo "    (end of plane events)"
    echo "  [start-bot timeout stdout+stderr]"; sed 's/^/    /' "$RB_ROOT/startbot.timeout.out" 2>/dev/null || echo "    (none)"
    echo "  [start-bot own-handoff stdout+stderr]"; sed 's/^/    /' "$RB_ROOT/startbot.ownhandoff.out" 2>/dev/null || echo "    (none)"
fi

# === Scenario 2b-bis: readiness is SESSION-scoped, not bot-scoped (#1530) ===
# 2b proved the gate TIMEOUTs when NO poller came up. The defect #1530 fixes is the
# other shape entirely, and it is the one that reads as success: a poller that is
# alive, owned by this bot, lineage-proven under a live `claude` -- and belonging to
# the OUTGOING session. Every predicate the gate had said `up`, so it logged
# `READY — Telegram poller up after 0s`, and the bridge was dark 3.7s later when
# that holder exited and removed its own pidfile.
#
# Only a real boot can prove this. The unit tests pin bridge_state's third argument;
# they cannot show that start-bot RESOLVES its own pane pid and threads it in, which
# is where the bug actually lived.
#
# The foreign tree is the production shape -- claude -> bun (`bun ... start`) -> bun
# server.ts -- because a poller forked directly under `claude` would skip the shim
# walk. Its bins live in a SEPARATE dir: $RB_ROOT/bin/claude is start-bot's own stub
# and must not be replaced.
val_scenario "validate-bot-change: session-scoped readiness (#1530)"
_scope_fail_before=$fail
_SC_BIN="$RB_ROOT/scopebin"
mkdir -p "$_SC_BIN"
# The tests' native stand-ins (tests/stand_in_fixtures.py) are node: framework
# Python re-execs as Python on macOS, so not even a symlink named bun passes
# the real classifier there, while node keeps its stand-in's name and exposes
# its launch environment. On Linux each stand-in is a short bash script that
# runs node under the stand-in's own name (`exec -a`), with a preload that
# writes that name back to /proc/self/comm: from Node 24 on, node names its
# main thread `MainThread` as it starts, and a link to node ran as that (#2930).
"$VAL_PY" -I -B - "$VAL_REPO" "$(command -v node)" "$_SC_BIN" <<'BINS'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tests.stand_in_fixtures import make_stand_ins
make_stand_ins(Path(sys.argv[3]), sys.argv[2])
BINS
cat > "$_SC_BIN/leaf.js" <<'LEAF'
require('fs').writeFileSync(require('path').join(process.env.TELEGRAM_STATE_DIR, 'bot.pid'), String(process.pid));
setTimeout(() => {}, 90000);
LEAF
cat > "$_SC_BIN/wrapper.js" <<'WRAPPER'
require('child_process').spawnSync(__dirname + '/bun', [__dirname + '/leaf.js', 'server.ts'], {stdio: 'inherit'});
WRAPPER
cat > "$_SC_BIN/tree.js" <<'TREE'
require('child_process').spawnSync(__dirname + '/bun', [__dirname + '/wrapper.js', 'start'], {stdio: 'inherit'});
TREE
# _sc_await_slot <root pid> <pid file> <bound s>: wait until <pid file> names a
# live process, the foreign poller holding the slot. Prints "held after N s"
# and returns 0. Otherwise prints why not and returns 1: at once when the tree
# has exited, else at <bound> seconds, naming the processes the tree still
# runs, so a slow start reads as slow and a dead tree as dead. The tree is
# three node processes, each started by the one before, in a process group of
# its own (setsid below), which is how its processes are found.
_sc_await_slot() {
    local root="$1" pidfile="$2" bound="$3" start=$SECONDS holder tree listing
    # shellcheck disable=SC2016  # an awk program, not shell
    listing='$2 == g { s = $1; for (i = 3; i <= NF; i++) { sub(/.*\//, "", $i); s = s " " $i }; out = out (out == "" ? "" : "; ") s } END { print out }'
    while :; do
        holder=""
        if [ -s "$pidfile" ]; then holder="$(tr -cd '0-9' < "$pidfile" 2>/dev/null)" || holder=""; fi
        if [ -n "$holder" ] && kill -0 "$holder" 2>/dev/null; then
            printf 'held after %s s\n' "$((SECONDS - start))"
            return 0
        fi
        if ! kill -0 "$root" 2>/dev/null; then
            printf 'its tree (pid %s) exited after %s s, and no live process holds %s\n' \
                "$root" "$((SECONDS - start))" "$pidfile"
            return 1
        fi
        if [ "$((SECONDS - start))" -ge "$bound" ]; then
            tree="$(ps -A -o pid=,pgid=,args= 2>/dev/null | awk -v g="$root" "$listing")" || tree=""
            printf 'no live process held %s within %s s; its tree still runs: %s\n' \
                "$pidfile" "$bound" "${tree:-nothing in its process group}"
            return 1
        fi
        sleep 0.1
    done
}
rm -f "$RB_DIR/state/bot.pid"
# macOS has no `setsid` utility. The selected test interpreter creates the
# owned process group before exec, so cleanup below still targets this fixture
# and the process names/lineage seen by bridge_state remain unchanged.
# Give this fake tree only its intended process identity. The real classifier
# reads TELEGRAM_STATE_DIR through macOS `ps eww`; unrelated inherited test
# variables are not part of the poller fixture.
env -i PATH="/usr/bin:/bin" TELEGRAM_STATE_DIR="$RB_DIR/state" "$VAL_PY" -I -B -c \
    'import os, sys; os.setsid(); os.execv(sys.argv[1], sys.argv[1:])' \
    "$_SC_BIN/claude" "$_SC_BIN/tree.js" >/dev/null 2>&1 &
_SC_ROOT_PID=$!
# Wait for the foreign poller to hold the slot before the boot. Without the
# wait the boot meets an empty slot, which is scenario 2b again, and the flip
# check below passes for the wrong reason. The old wait was a fixed 100 polls
# of 0.05 s, and on CI the tree once took longer than that, so the boot ran
# with no poller (#2716). Bounded at 30 s. A tree that never holds the slot
# refuses every check in this scenario, naming why, instead of scoring them.
_sc_ok=no
if _sc_slot="$(_sc_await_slot "$_SC_ROOT_PID" "$RB_DIR/state/bot.pid" 30)"; then
    _sc_ok=yes
else
    harness_refuse "the foreign-session poller fixture did not hold the slot: $_sc_slot"
fi
harness_check "foreign-session poller holds the slot before the boot (fixture precondition)" "$_sc_ok"
# The bot-scoped question must answer `up` here -- that is exactly what misled the
# gate. If this reads anything else the scenario is not reproducing #1530 and the
# assertions below would pass vacuously.
[ "$(bridge_state "$RB_DIR" 2>/dev/null || true)" = "up" ] && r=yes || r=no
harness_check "  ...and bot-scoped bridge_state still reads up (the misleading answer)" "$r"

rm -f "$RB_DIR/logs/startup.log"
tmux kill-session -t "$RB_SESSION" 2>/dev/null || true
sleep 0.3
TMPDIR="$RB_ROOT/tmp" BOOT_LOCK_HOLD_S=0 RC_READY_TIMEOUT_S=1 \
    CLAUDE_BIN="$RB_ROOT/bin/claude" \
    HOME="$RB_HOME" PATH="$RB_ROOT/bin:$PATH" CLAUDLOBBY_ROOT="$RB_ROOT" PLANE_SOCKET="$RB_PLANE_SOCKET" \
    "$LIB_DIR/start-bot.sh" "$RB_DIR" >"$RB_ROOT/startbot.scope.out" 2>&1 || true
sleep 1

# THE CASE THAT MUST FLIP.
grep -q 'READY — Telegram poller up' "$RB_DIR/logs/startup.log" 2>/dev/null && r=no || r=yes
harness_check "another session's live poller does NOT log READY (#1530 flip)" "$r"
grep -q 'owned by another session' "$RB_DIR/logs/startup.log" 2>/dev/null && r=yes || r=no
harness_check "  ...and the TIMEOUT names WHY (not-ours, distinct from no-poller)" "$r"
grep -q 'BRIDGE_MISSING' "$RB_DIR/logs/startup.log" 2>/dev/null && r=yes || r=no
harness_check "  ...and bring-up still escalates BRIDGE_MISSING (no regression)" "$r"

if [ "$fail" -gt "$_scope_fail_before" ]; then
    echo "  --- DIAGNOSTIC: #1530 session-scope checks failed ---"
    echo "  [fixture wait] ${_sc_slot:-no answer}"
    if [ -s "$RB_DIR/state/bot.pid" ]; then
        _sc_pid="$(cat "$RB_DIR/state/bot.pid")"
        echo "  [foreign poller process]"
        ps -ww -o comm=,ppid=,args= -p "$_sc_pid" 2>/dev/null || echo "    (not visible)"
        if ps eww -p "$_sc_pid" 2>/dev/null | tr '[:space:]' '\n' | grep -qxF "TELEGRAM_STATE_DIR=$RB_DIR/state"; then
            echo "    exact TELEGRAM_STATE_DIR visible=yes"
        else
            echo "    exact TELEGRAM_STATE_DIR visible=no"
        fi
        _sc_parent="$(ps -o ppid= -p "$_sc_pid" 2>/dev/null | tr -d '[:space:]')" || _sc_parent=""
        for _sc_hop in 1 2 3; do
            case "$_sc_parent" in ''|*[!0-9]*) break ;; esac
            echo "    ancestor $_sc_hop: $(ps -o ppid=,comm= -p "$_sc_parent" 2>/dev/null || true)"
            _sc_parent="$(ps -o ppid= -p "$_sc_parent" 2>/dev/null | tr -d '[:space:]')" || _sc_parent=""
        done
    fi
    echo "  [startup.log]"; sed 's/^/    /' "$RB_DIR/logs/startup.log" 2>/dev/null || echo "    (none)"
    echo "  [start-bot scope stdout+stderr]"; sed 's/^/    /' "$RB_ROOT/startbot.scope.out" 2>/dev/null || echo "    (none)"
fi
kill -9 -"$_SC_ROOT_PID" 2>/dev/null || kill -9 "$_SC_ROOT_PID" 2>/dev/null || true
rm -f "$RB_DIR/state/bot.pid"

# === Scenario 2b-ter: a channel Claude Code refused is not ready (#2423) ===
# The other shape that reads as success: the poller is up, ours, under our own
# session's claude, so every process predicate says `up`, and Claude Code has
# refused the channel, so no inbound message reaches the session. The only
# record is the channel plugin's MCP log. Boot the real start-bot.sh with a
# claude stand-in that does what Claude Code does on disk (the log, named for
# the session's UTC start, holding the decision) and runs the production-shaped
# poller tree under itself; then read startup.log, the restart gate, the plane
# and real keepalive ticks. The log's place comes from claudlobby.isolation's
# transcript_slug, not from the shell helper under test.
val_scenario "validate-bot-change: a refused Telegram channel is not ready (#2423)"
_ch_fail_before=$fail
_CH_BIN="$RB_ROOT/chanbin"
mkdir -p "$_CH_BIN"
_CH_SLUG="$("$VAL_PY" -I -B -c 'import os, sys; sys.path.insert(0, sys.argv[1]); from claudlobby.isolation import transcript_slug; print(transcript_slug(os.path.realpath(sys.argv[2])))' "$VAL_REPO" "$RB_DIR")"
case "$_OS" in Darwin) _CH_CACHE="$RB_HOME/Library/Caches" ;; *) _CH_CACHE="$RB_HOME/.cache" ;; esac
_CH_LOGDIR="$_CH_CACHE/claude-cli-nodejs/$_CH_SLUG/mcp-logs-plugin-telegram-telegram"
# One second in, as a real session names its log seconds after the spawn; the
# decision file says which fixture this boot's log holds (none: no log at all).
# Then 2b-bis's production-shaped poller tree, under this process.
cat > "$_CH_BIN/claude" <<STUB
#!/bin/bash
if [ "\${1:-}" = --version ]; then echo '2.1.281 (Claude Code)'; exit 0; fi
sleep 1
_d="\$(cat "$_CH_BIN/decision" 2>/dev/null || true)"
if [ "\$_d" != none ]; then
    mkdir -p "$_CH_LOGDIR"
    cp "$VAL_REPO/tests/fixtures/channel-mcp-log/\$_d.jsonl" "$_CH_LOGDIR/\$(date -u +%Y-%m-%dT%H-%M-%S)-000Z.jsonl"
fi
exec "$_SC_BIN/claude" "$_SC_BIN/tree.js"
STUB
chmod +x "$_CH_BIN/claude"
# No startup send: the pane is the poller tree, not an input box.
cp "$RB_DIR/bot.conf" "$RB_ROOT/bot.conf.pre2423"
printf 'STARTUP_PROMPT=""\n' >> "$RB_DIR/bot.conf"

_ch_boot() {  # <refused|registered|none> -> boots valrb once; prints the boot's fence token
    local tok newest
    printf '%s\n' "$1" > "$_CH_BIN/decision"
    rm -f "$RB_DIR/logs/startup.log" "$RB_DIR/state/bot.pid"
    tmux kill-session -t "$RB_SESSION" 2>/dev/null || true
    sleep 0.3
    # The reader tells a previous session's log from this one's by whole
    # seconds, so a boot started in the second the boot before it named its log
    # reads that log as its own (#2450). A boot's checks take any log already on
    # disk as a previous session's, so each boot starts only once the clock is
    # past the second the newest one is named for.
    newest="$(ls "$_CH_LOGDIR" 2>/dev/null | tail -n 1 || true)"
    newest="${newest:0:19}"
    newest="${newest//[!0-9]/}"
    until [ "$(date -u +%Y%m%d%H%M%S)" -gt "${newest:-0}" ]; do sleep 0.1; done
    tok="$(bridge_fence_write "$RB_DIR")"
    TMPDIR="$RB_ROOT/tmp" BOOT_LOCK_HOLD_S=0 RC_READY_TIMEOUT_S=20 \
        CLAUDE_BIN="$_CH_BIN/claude" CLAUDE_CONFIG_DIR='' XDG_CACHE_HOME="$RB_HOME/.cache" \
        HOME="$RB_HOME" PATH="$RB_ROOT/bin:$PATH" CLAUDLOBBY_ROOT="$RB_ROOT" PLANE_SOCKET="$RB_PLANE_SOCKET" \
        "$LIB_DIR/start-bot.sh" "$RB_DIR" >"$RB_ROOT/startbot.channel-$1.out" 2>&1 || true
    printf '%s' "$tok"
}
_ch_gate() {  # <fence token> -> "<rc> <outcome> <seconds>" from the real restart gate
    local t0 rc=0
    t0=$(date +%s)
    wait_bridge_ready "$RB_DIR" 30 "$1" || rc=$?
    printf '%s %s %s' "$rc" "${WAIT_BRIDGE_READY_OUTCOME:-none}" "$(( $(date +%s) - t0 ))"
}
_ch_tick() {  # one real keepalive tick, the bridge grace off so a young session is read
    OBSERVABILITY_BRIDGE_DOWN_GRACE=0 XDG_CACHE_HOME="$RB_HOME/.cache" HOME="$RB_HOME" \
        CLAUDLOBBY_ROOT="$RB_ROOT" PLANE_SOCKET="$RB_PLANE_SOCKET" \
        "$LIB_DIR/keepalive.sh" "$RB_DIR" >>"$RB_ROOT/keepalive.channel.out" 2>&1 || true
}
_ch_alerts() {  # <bring-up|keepalive>: the channel_refused alerts the plane holds from that caller
    { val_events "$RB_ROOT" "$FLEET" fleet channel_refused || true; } | grep -c "Telegram channel refused by Claude Code ($1)" || true
}

# --- A refused channel: not BRIDGE_READY, an alert, and the gate answers at once ---
_ch_tok="$(_ch_boot refused)"
grep -q 'BRIDGE_REFUSED — Telegram poller up, but Claude Code refused the channel at connect' "$RB_DIR/logs/startup.log" 2>/dev/null && r=yes || r=no
harness_check "refused channel, poller up and ours -> BRIDGE_REFUSED in startup.log" "$r"
grep -q 'BRIDGE_READY' "$RB_DIR/logs/startup.log" 2>/dev/null && r=no || r=yes
harness_check "  ...and never BRIDGE_READY (the #2423 false all-clear)" "$r"
grep -q 'not on the approved channels allowlist' "$RB_DIR/logs/startup.log" 2>/dev/null && r=yes || r=no
harness_check "  ...naming the reason Claude Code gave" "$r"
read -r _ch_rc _ch_out _ch_s <<<"$(_ch_gate "$_ch_tok")"
{ [ "$_ch_rc" = 1 ] && [ "$_ch_out" = refused ] && [ "$_ch_s" -lt 5 ]; } && r=yes || r=no
harness_check "  ...and the restart gate reads that boot as refused at once ($_ch_rc $_ch_out ${_ch_s}s)" "$r"
_ch_n="$(val_poll 20 0.5 _ch_alerts bring-up)"
_ch_ev="$({ val_events "$RB_ROOT" "$FLEET" fleet channel_refused || true; } | grep 'valrb Telegram channel refused by Claude Code (bring-up)' | tail -n 1 || true)"
{ [ "${_ch_n:-0}" -ge 1 ] && [ -n "$_ch_ev" ]; } && r=yes || r=no
harness_check "bring-up records a channel_refused alert on the plane naming the bot" "$r"
printf '%s' "$_ch_ev" | grep -q 'a restart on the same login comes up refused again' && r=yes || r=no
harness_check "  ...whose remedy says a restart on the same login is refused again" "$r"

# --- keepalive: the same session raises nothing twice; a reconnect's decision is read ---
# keepalive records in the background, so each count is polled; the absence check
# gives a would-be alert a few seconds to land before it scores none.
_ch_tick
_ch_n="$(val_poll 6 0.5 _ch_alerts keepalive)"
[ "${_ch_n:-0}" = 0 ] && r=yes || r=no
harness_check "keepalive on the refused session bring-up reported raises no second alert" "$r"
_ch_log="$(ls "$_CH_LOGDIR" | tail -n 1 || true)"
tail -n 1 "$VAL_REPO/tests/fixtures/channel-mcp-log/registered.jsonl" >> "$_CH_LOGDIR/$_ch_log"
_ch_tick
{ [ ! -e "$RB_DIR/data/.channel-refused" ] && grep -q 'registered the Telegram channel again' "$RB_DIR/keepalive.log"; } && r=yes || r=no
harness_check "keepalive clears the refusal once a reconnect registers the channel" "$r"
tail -n 1 "$VAL_REPO/tests/fixtures/channel-mcp-log/refused.jsonl" >> "$_CH_LOGDIR/$_ch_log"
_ch_tick
grep -q 'CHANNEL_REFUSED' "$RB_DIR/keepalive.log" 2>/dev/null && r=yes || r=no
harness_check "keepalive reads a refusal a reconnect brought into a running session" "$r"
_ch_n="$(val_poll 20 0.5 _ch_alerts keepalive)"
[ "${_ch_n:-0}" -ge 1 ] && r=yes || r=no
harness_check "  ...and records its own channel_refused alert" "$r"

# --- A registered channel stays ready; no decision at all is never ready ---
_ch_tok="$(_ch_boot registered)"
grep -q 'BRIDGE_READY — Telegram poller up' "$RB_DIR/logs/startup.log" 2>/dev/null && r=yes || r=no
harness_check "registered channel -> BRIDGE_READY, as before" "$r"
read -r _ch_rc _ch_out _ch_s <<<"$(_ch_gate "$_ch_tok")"
{ [ "$_ch_rc" = 0 ] && [ "$_ch_out" = bridge ]; } && r=yes || r=no
harness_check "  ...and the restart gate passes it ($_ch_rc $_ch_out)" "$r"
_ch_tok="$(_ch_boot none)"
grep -q 'BRIDGE_UNVERIFIED — Telegram poller up, but the channel decision could not be read' "$RB_DIR/logs/startup.log" 2>/dev/null && r=yes || r=no
harness_check "no log for this session (the last one is the previous boot's) -> BRIDGE_UNVERIFIED" "$r"
grep -q 'BRIDGE_READY' "$RB_DIR/logs/startup.log" 2>/dev/null && r=no || r=yes
harness_check "  ...never BRIDGE_READY" "$r"
read -r _ch_rc _ch_out _ch_s <<<"$(_ch_gate "$_ch_tok")"
{ [ "$_ch_rc" = 1 ] && [ "$_ch_out" = unknown ] && [ "$_ch_s" -lt 5 ]; } && r=yes || r=no
harness_check "  ...and the restart gate reads it as unknown at once ($_ch_rc $_ch_out ${_ch_s}s)" "$r"

if [ "$fail" -gt "$_ch_fail_before" ]; then
    echo "  --- DIAGNOSTIC: #2423 channel checks failed ---"
    echo "  [log dir $_CH_LOGDIR]"; ls -la "$_CH_LOGDIR" 2>/dev/null | sed 's/^/    /' || echo "    (none)"
    echo "  [startup.log]"; sed 's/^/    /' "$RB_DIR/logs/startup.log" 2>/dev/null || echo "    (none)"
    echo "  [keepalive.log, last 8]"; tail -n 8 "$RB_DIR/keepalive.log" 2>/dev/null | sed 's/^/    /' || echo "    (none)"
    for _ch_f in refused registered none; do
        echo "  [start-bot $_ch_f]"; sed 's/^/    /' "$RB_ROOT/startbot.channel-$_ch_f.out" 2>/dev/null || echo "    (none)"
    done
fi
tmux kill-session -t "$RB_SESSION" 2>/dev/null || true
cp "$RB_ROOT/bot.conf.pre2423" "$RB_DIR/bot.conf"
rm -f "$RB_DIR/state/bot.pid" "$RB_DIR/data/.channel-refused"

# === Scenario 2c: RC readiness ESCALATION — fleet-pulse pages on an rc_timeout burst (#533) ===
# 2b proved start-bot EMITS rc_timeout. This proves the downstream half: fleet-pulse reads
# that event from >= threshold bots within the window and FIRES the escalation page. The real
# fleet-pulse runs from a stub lib dir whose tg-post.sh RECORDS the page instead of sending it,
# so the assertion is the alert message the burst-detector actually produced. A single bot
# (below threshold) must stay silent. 2b + 2c together cover #533 items 3-4 end-to-end: emit
# then escalate. The sandbox bots have no installed unit and no stop record, so the same
# sweep also counts them as unit_missing, and every cause over its threshold shares one
# page (#2243); the assertions target the page's rc_timeout part.
val_scenario "validate-bot-change: RC readiness ESCALATION page (#533 items 3-4)"
_esc_fail_before=$fail
_esc_fleet="valesc"
_esc_lib="$ROOT/esclib"
mkdir -p "$_esc_lib"
ln -s "$LIB_DIR/fleet-pulse.sh" "$_esc_lib/fleet-pulse.sh"
ln -s "$LIB_DIR/lib-common.sh"  "$_esc_lib/lib-common.sh"
ln -s "$LIB_DIR/supervisor.sh"  "$_esc_lib/supervisor.sh"
val_link_plane_shim "$_esc_lib"
_esc_pages="$ROOT/esc-pages.log"
: > "$_esc_pages"
cat > "$_esc_lib/tg-post.sh" <<STUB
#!/bin/bash
if [ "\${1:-}" = --version ]; then echo '2.1.281 (Claude Code)'; exit 0; fi
printf '%s\n' "\$1" >> "$_esc_pages"
STUB
chmod +x "$_esc_lib/tg-post.sh"
_esc_bots="$ROOT/local/$_esc_fleet/runtime/bots"
# The events flip for the sandbox fleet: the sweep's escalation reads the plane
# (a plane row cannot be deleted between the two halves the way a file could,
# so the below-threshold half runs under a SECOND sandbox fleet).
val_plane_ready "$ROOT" "$_esc_fleet"

esc_seed() {  # <fleet> <bot> <emit rc_timeout: yes|no> — seed a sandbox bot, optionally with a timeout event
    local bots="$ROOT/local/$1/runtime/bots"
    mkdir -p "$bots/$2"
    printf 'BOT_SERVICE=%s\n' "$2" > "$bots/$2/bot.conf"
    # Route the seed through the SAME door start-bot.sh emits rc_timeout with, so the
    # seeded row can never drift from the real emitter (it anchors the event on the
    # bot, stamps the instant and the provenance the sweep then reads from the plane).
    if [ "$3" = yes ]; then
        CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$1" emit_fleet_event rc_timeout startup '{}' "$bots/$2" "$2"
    fi
    return 0
}
esc_run() {  # <fleet>
    val_replayed "$ROOT"   # the sweep reads the rows written before it from the plane
    CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$1" FLEET_PULSE_ESCALATION_CHAT_ID="-100999" \
        FLEET_PULSE_ESCALATION_STATE_DIR="$ROOT/escalation-sender" \
        val_pulse "$_esc_lib" "$1" >/dev/null 2>&1 || true
}

# Positive: 2 bots TIMEOUT within the window (== default threshold) -> page fires.
esc_seed "$_esc_fleet" escone yes
esc_seed "$_esc_fleet" esctwo yes
esc_run "$_esc_fleet"
grep -q '^FLEET ALERT: .*rc_timeout on 2 bots' "$_esc_pages" && r=yes || r=no
harness_check "rc_timeout burst on >= threshold bots FIRES the escalation page" "$r"

# Negative: only 1 bot with rc_timeout -> below threshold -> no rc_timeout page.
_esc_fleet2="valesc2"
val_plane_ready "$ROOT" "$_esc_fleet2"
: > "$_esc_pages"
esc_seed "$_esc_fleet2" escone yes
esc_seed "$_esc_fleet2" esctwo no
esc_run "$_esc_fleet2"
grep -q 'rc_timeout' "$_esc_pages" && r=no || r=yes
harness_check "a single rc_timeout (below threshold) does NOT page (no false alarm)" "$r"

if [ "$fail" -gt "$_esc_fail_before" ]; then
    echo "  --- DIAGNOSTIC: escalation pages recorded ---"
    sed 's/^/    /' "$_esc_pages" 2>/dev/null || echo "    (none)"
fi

# === Scenario 2c': a stopped bot is silent; a lost unit and a dead one page (#2243) ===
# The REAL sweep on a fleet of its own. svc_is_registered reads the unit file
# under $HOME, so the sweep runs with this scenario's HOME and reads or writes
# no unit outside this run; a `systemctl` stub answers from per-unit state files;
# the pushes land in this scenario's own manager pane, whose --log records each
# one submitted, and tg-post.sh records the fleet page. Four bots:
#   vsbench no unit file, a stop record (what bot stop leaves)  -> silent
#   vslost  no unit file and no record (a botched disenroll)    -> unit_missing
#   vsdead  its unit installed and failed (a death)              -> service_down
#   vsleft  its unit installed again (spin-up-bot.sh clears no record) beside
#           an hour-old record: the sweep removes the record, so when the unit
#           is later lost, that loss pages too
# vsbench sweeps first, so the rows and pushes that later bots land prove the
# sweep got past it. Then the escalation: the two unit_missing bots are ONE
# page, sent once.
val_scenario "validate #2243: a stopped bot is silent; a lost unit and a dead one page"
if [ "$_OS" != Linux ]; then
    echo "  SKIP: this scenario drives the systemd branch; the launchd branch is unit-tested"
else
_st_fail_before=$fail
_st_fleet="valstop"
_st_mgr="valstopmgr"
_st_home="$ROOT/stop-home"
_st_units="$ROOT/stop-units"
_st_bin="$ROOT/stop-bin"
_st_lib="$ROOT/stoplib"
_st_pages="$ROOT/stop-pages.log"
_st_pushes="$ROOT/stop-pushes.log"
_st_bots="$ROOT/local/$_st_fleet/runtime/bots"
mkdir -p "$_st_home/.config/systemd/user" "$_st_units" "$_st_bin" "$_st_lib" "$_st_bots"
for _st_f in fleet-pulse.sh lib-common.sh supervisor.sh; do ln -s "$LIB_DIR/$_st_f" "$_st_lib/$_st_f"; done
val_link_plane_shim "$_st_lib"
: > "$_st_pages"
cat > "$_st_lib/tg-post.sh" <<STUB
#!/bin/bash
if [ "\${1:-}" = --version ]; then echo '2.1.281 (Claude Code)'; exit 0; fi
printf '%s\n' "\$1" >> "$_st_pages"
STUB
# A unit's state is $ST_UNITS/<label> (ACTIVE=, SUB=); a unit with no state
# file reads as one systemd cannot find. is-active and show are all the sweep asks.
cat > "$_st_bin/systemctl" <<'STUB'
#!/bin/bash
if [ "\${1:-}" = --version ]; then echo '2.1.281 (Claude Code)'; exit 0; fi
a=("$@"); [ "${a[0]:-}" = "--user" ] && a=("${a[@]:1}")
verb="${a[0]:-}"; a=("${a[@]:1}")
props=","; value=0; unit=""
while [ "${#a[@]}" -gt 0 ]; do
  case "${a[0]}" in
    -p) props="$props${a[1]},"; a=("${a[@]:2}") ;;
    --property=*) props="$props${a[0]#--property=},"; a=("${a[@]:1}") ;;
    --value) value=1; a=("${a[@]:1}") ;;
    -*) a=("${a[@]:1}") ;;
    *) unit="${a[0]%.service}"; a=("${a[@]:1}") ;;
  esac
done
st="${ST_UNITS:?}/$unit"
if [ -n "$unit" ] && [ -f "$st" ]; then
  load=loaded; active=$(sed -n 's/^ACTIVE=//p' "$st"); sub=$(sed -n 's/^SUB=//p' "$st")
else
  load=not-found; active=inactive; sub=dead
fi
case "$verb" in
  is-active) echo "$active"; [ "$active" = active ]; exit $? ;;
  show)
    enter=$(awk '{printf "%.0f", ($1 - 5000) * 1000000}' /proc/uptime)
    for kv in "Id=$unit.service" "LoadState=$load" "ActiveState=$active" "SubState=$sub" \
              "NRestarts=0" "ExecMainStartTimestampMonotonic=$enter" \
              "InactiveExitTimestampMonotonic=$enter"; do
      k="${kv%%=*}"
      if [ "$props" = "," ] || [[ "$props" == *",$k,"* ]]; then
        if [ "$value" = 1 ]; then echo "${kv#*=}"; else echo "$kv"; fi
      fi
    done ;;
esac
exit 0
STUB
chmod +x "$_st_lib/tg-post.sh" "$_st_bin/systemctl"
val_plane_ready "$ROOT" "$_st_fleet"
val_box_up "$_st_mgr" "--log '$_st_pushes'" -x 250 -y 60

st_bot() {  # <bot> <unit: none|active|failed> <stop record: none|seconds ago>
    local d="$_st_bots/$1" label="com.valstop.$1" at
    mkdir -p "$d/data"
    printf 'BOT_ID=%s\nBOT_NAME=%s\nBOT_SERVICE=%s\nMANAGER_TMUX=%s\nMANAGER_TMUX_SOCKET=%s\n' \
        "$1" "$1" "$label" "$_st_mgr" "$(vsock "$_st_mgr")" > "$d/bot.conf"
    if [ "$2" != none ]; then
        printf '[Service]\n' > "$_st_home/.config/systemd/user/$label.service"
        printf 'ACTIVE=%s\nSUB=%s\n' "$2" "$([ "$2" = active ] && echo running || echo failed)" > "$_st_units/$label"
    fi
    if [ "$3" != none ]; then
        at=$(( $(date +%s) - $3 ))
        printf '{"by": "operator", "reason": "parked by the harness", "request_id": "r-2243", "stopped_at": "%s", "stopped_epoch": %s}\n' \
            "$(val_iso "$at")" "$at" > "$d/data/.stopped"
    fi
    return 0
}
st_run() {
    val_replayed "$ROOT"   # the sweep reads the rows written before it from the plane
    CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$_st_fleet" HOME="$_st_home" ST_UNITS="$_st_units" \
        PATH="$_st_bin:$PATH" FLEET_PULSE_ESCALATION_CHAT_ID="-100999" \
        FLEET_PULSE_ESCALATION_STATE_DIR="$ROOT/escalation-sender" \
        val_pulse "$_st_lib" "$_st_fleet" >/dev/null 2>&1 || true
}
st_count() {  # <bot> <type>: how many of the bot's rows are of that type
    val_events "$ROOT" "$_st_fleet" "$1" "$2" | grep -c "\"type\":\"$2\"" || true
}

st_bot vsbench none 3600
st_bot vslost none none
st_bot vsdead failed none
st_bot vsleft active 3600
st_run
# The positive rows first, polled (a row can land in the background), so the
# absence checks below read a plane the sweep is known to have reached.
_st_lost=$(val_poll 20 0.5 st_count vslost unit_missing)
[ "${_st_lost:-0}" -ge 1 ] && r=yes || r=no
harness_check "#2243 a unit lost with no stop recorded is unit_missing" "$r"
_st_dead=$(val_poll 20 0.5 st_count vsdead service_down)
_st_dead_rows="$(val_events "$ROOT" "$_st_fleet" vsdead)"
[ "${_st_dead:-0}" -ge 1 ] && printf '%s' "$_st_dead_rows" | grep '"type":"service_down"' | grep -q '"session":"missing"' && r=yes || r=no
harness_check "#2243 a unit that dies on its own still pages: service_down, carrying the session" "$r"
printf '%s' "$_st_dead_rows" | grep -q '"type":"session_missing"' && r=no || r=yes
harness_check "#2243   ...as ONE alert: no session_missing beside it" "$r"
_st_stop_rows="$(val_events "$ROOT" "$_st_fleet" vsbench)"
printf '%s' "$_st_stop_rows" | grep -Eq '"type":"(unit_missing|service_down|session_missing|crash_loop)"' && r=no || r=yes
harness_check "#2243 a recorded stop raises no row" "$r"
grep -qF '[FLEET-PULSE] vslost unit_missing' "$_st_pushes" 2>/dev/null && r=yes || r=no
harness_check "#2243 the manager is pushed the lost unit" "$r"
grep -qF '[FLEET-PULSE] vsdead service_down' "$_st_pushes" 2>/dev/null && r=yes || r=no
harness_check "#2243 the manager is pushed the dead unit" "$r"
grep -qF '[FLEET-PULSE] vsbench' "$_st_pushes" 2>/dev/null && r=no || r=yes
harness_check "#2243 the manager is pushed nothing for the recorded stop" "$r"
grep -Eq '^vsbench[[:space:]]+stopped[[:space:]]+stopped' "$ROOT/state/pulse/$_st_fleet.pulse-summary.txt" 2>/dev/null && r=yes || r=no
harness_check "#2243 the summary reads the recorded stop as stopped" "$r"
[ ! -e "$_st_bots/vsleft/data/.stopped" ] && r=yes || r=no
harness_check "#2243 a stop record left beside an installed unit is removed" "$r"

# vsleft's unit is lost too, without bot stop: with its old record gone, the
# loss pages. Two sweeps, so the escalation page has the window it needs even
# when a sweep's own row lands after that sweep read the window.
rm -f "$_st_home/.config/systemd/user/com.valstop.vsleft.service" "$_st_units/com.valstop.vsleft"
st_run
st_run
_st_left=$(val_poll 20 0.5 st_count vsleft unit_missing)
[ "${_st_left:-0}" -ge 1 ] && r=yes || r=no
harness_check "#2243 ...so a later loss of that unit is unit_missing, not silence" "$r"
grep -qF '[FLEET-PULSE] vsleft unit_missing' "$_st_pushes" 2>/dev/null && r=yes || r=no
harness_check "#2243   ...and the manager is pushed it" "$r"
# one line, both bots, in either order
_st_esc=$(grep -c 'unit_missing on 2 bots (' "$_st_pages" || true)
_st_esc_line=$(grep 'unit_missing on 2 bots (' "$_st_pages" || true)
[ "${_st_esc:-0}" -eq 1 ] && printf '%s' "$_st_esc_line" | grep -q 'vsleft' \
    && printf '%s' "$_st_esc_line" | grep -q 'vslost' && r=yes || r=no
harness_check "#2243 two unit_missing bots are ONE fleet page, sent once" "$r"

if [ "$fail" -gt "$_st_fail_before" ]; then
    echo "  --- DIAGNOSTIC: #2243 rows, pages and pushes ---"
    val_diag val_events "$ROOT" "$_st_fleet"
    sed 's/^/    [page] /' "$_st_pages" 2>/dev/null || true
    sed 's/^/    [push] /' "$_st_pushes" 2>/dev/null || true
fi
fi

# === Scenario 2d: plugin marketplace registration — positional add, verified, loud on failure (#596) ===
# Same REAL start-bot.sh, plugin management ON (non-empty FLEET_PLUGINS_REQUIRED)
# with `claude` stubbed via the CLAUDE_BIN seam (the PATH rebuild inside
# start-bot discards a stub dir, so the seam is the only hermetic route; the
# same stub serves the pane). ONE run covers both paths: valmarket registers
# (the stub writes the registry like the real CLI), valmarketbad fails (stub
# exits 1, registers nothing). start-bot must use the positional
# `plugin marketplace add <owner>/<repo>` form (dead flags are how a fleet
# silently lands on the wrong plugin), verify + log valmarket, and for
# valmarketbad log PLUGIN ERROR + emit a plugin_marketplace_failed fleet
# event — loud, but never startup-blocking.
val_scenario "validate-bot-change: marketplace registration (#596: positional + verified + loud)"
_mp_fail_before=$fail
MP_DIR="$RB_ROOT/local/$FLEET/runtime/bots/valmp"
mkdir -p "$MP_DIR/.claude" "$MP_DIR/logs" "$MP_DIR/data"
printf '    valmp: {expertise: [testing]}\n' >> "$RB_ROOT/local/$FLEET/fleet.yaml"
"$VAL_PY" "$VAL_REPO/harness/compose.py" --root "$RB_ROOT" --fleet "$FLEET" --bot valmp --prepare-runtime --record-plane >/dev/null
cat > "$MP_DIR/bot.conf" <<CONF
CLAUDLOBBY_CLI="$RB_CLI"
CLAUDLOBBY_INSTALLATION="$(dirname "$(dirname "$RB_CLI")")"
CLAUDLOBBY_NATIVE_DIR="$LIB_DIR"
CLAUDLOBBY_LIBRARY_DIR="$VAL_REPO/library"
FLEET_ROOT="$RB_ROOT/local/$FLEET"
BOT_NAME="valmp"
BOT_ID="valmp"
BOT_LABEL="valmp"
BOT_SERVICE="tmux.valmp"
MANAGER_TMUX="$MGR"
FLEET_PLUGINS_REQUIRED="demo@valmarket"
FLEET_PLUGINS_MARKETPLACES="valmarket=github:ExampleOrg/example-plugins valmarketbad=github:ExampleOrg/does-not-exist"
CONF
MP_SESSION="$(tmux_session_name "$MP_DIR")"
cat > "$RB_ROOT/bin/claude" <<STUB
#!/bin/bash
if [ "\${1:-}" = --version ]; then echo '2.1.281 (Claude Code)'; exit 0; fi
if [ "\$1" = plugin ]; then
    printf '%s\n' "\$*" >> "$RB_ROOT/plugin-argv.log"
    if [ "\$2" = marketplace ] && [ "\$3" = add ]; then
        [ "\$4" = ExampleOrg/does-not-exist ] && exit 1
        mkdir -p "\$HOME/.claude/plugins"
        printf '{"valmarket":{}}\n' > "\$HOME/.claude/plugins/known_marketplaces.json"
    fi
    exit 0
fi
exec $VAL_BOX
STUB
chmod +x "$RB_ROOT/bin/claude"
TMPDIR="$RB_ROOT/tmp" BOOT_LOCK_HOLD_S=0 RC_READY_TIMEOUT_S=10 CLAUDE_BIN="$RB_ROOT/bin/claude" \
    HOME="$RB_HOME" PATH="$RB_ROOT/bin:$PATH" CLAUDLOBBY_ROOT="$RB_ROOT" PLANE_SOCKET="$RB_PLANE_SOCKET" \
    "$LIB_DIR/start-bot.sh" "$MP_DIR" >"$RB_ROOT/startbot.mp.out" 2>&1 || true
grep -qx 'plugin marketplace add ExampleOrg/example-plugins' "$RB_ROOT/plugin-argv.log" 2>/dev/null && r=yes || r=no
harness_check "marketplace add uses the positional owner/repo form (no dead flags)" "$r"
grep -q 'PLUGIN marketplace valmarket registered' "$MP_DIR/logs/startup.log" 2>/dev/null && r=yes || r=no
harness_check "registration verified against known_marketplaces.json + logged" "$r"
grep -q 'PLUGIN ERROR marketplace valmarketbad' "$MP_DIR/logs/startup.log" 2>/dev/null && r=yes || r=no
harness_check "failed registration logs PLUGIN ERROR (not swallowed)" "$r"
_mpev="$(val_events "$RB_ROOT" "$FLEET" valmp plugin_marketplace_failed || true)"
[ -n "$_mpev" ] && r=yes || r=no
harness_check "failed registration emits plugin_marketplace_failed fleet event (loud, not silent)" "$r"
if [ -n "$_mpev" ]; then
    printf '%s\n' "$_mpev" | python3 -c "import sys,json; evs=[json.loads(l) for l in sys.stdin if 'plugin_marketplace_failed' in l]; sys.exit(0 if len(evs)==1 and evs[0]['data']['marketplace']=='valmarketbad' else 1)" 2>/dev/null && r=yes || r=no
else r=no; fi
harness_check "exactly one failure event, and it names valmarketbad (success stays quiet)" "$r"
grep -q 'READY —' "$MP_DIR/logs/startup.log" 2>/dev/null && r=yes || r=no
harness_check "registration failure does NOT block startup (session still comes up)" "$r"

if [ "$fail" -gt "$_mp_fail_before" ]; then
    echo "  --- DIAGNOSTIC: marketplace registration checks failed ---"
    echo "  [plugin argv]"; sed 's/^/    /' "$RB_ROOT/plugin-argv.log" 2>/dev/null || echo "    (none)"
    echo "  [valmp startup.log]"; sed 's/^/    /' "$MP_DIR/logs/startup.log" 2>/dev/null || echo "    (none)"
    echo "  [valmp events]"; val_diag val_events "$RB_ROOT" "$FLEET" valmp; echo "    (end of plane events)"
fi

# === Scenario 3: weekly worker-only restart — manager skip + loud failure ===
# Run weekly-worker-restart.sh from a stub lib dir (selected bot restart FAILS,
# so the loud emit_failure_alert path is exercised too). The manager (MANAGER_TMUX==BOT_ID)
# must be skipped; the worker must be processed.
val_scenario "validate-bot-change: weekly worker-only restart"
WR_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/claudlobby-validate-wr.XXXXXX")"
val_initialize_plane "$WR_ROOT"
val_start_fixture_daemon "$WR_ROOT"
WR_PLANE_SOCKET="$VAL_LAST_PLANE_SOCKET"
PLANE_SOCKET="$WR_PLANE_SOCKET" val_plane_ready "$WR_ROOT" "$FLEET"
WR_LIB="$WR_ROOT/lib"
mkdir -p "$WR_LIB"
cp "$LIB_DIR/lib-common.sh" "$LIB_DIR/supervisor.sh" "$LIB_DIR/cli-context.sh" \
    "$LIB_DIR/weekly-worker-restart.sh" "$WR_LIB/"
val_link_plane_shim "$WR_LIB"
WR_CLI="$WR_ROOT/selected-claudlobby"
WR_CALLS="$WR_ROOT/restart-calls"
cat > "$WR_CLI" <<'REC'
#!/bin/bash
printf '%s\n' "$*" >> "$WR_CALLS"
exit 7
REC
chmod +x "$WR_CLI"
export WR_CALLS
WR_BOTS="$WR_ROOT/local/$FLEET/runtime/bots"
mkdir -p "$WR_BOTS/wmgr/data" "$WR_BOTS/wworker/data"
printf 'fleet:\n  name: %s\n  manager: wmgr\n  bots:\n    wmgr: {}\n    wworker: {}\n' "$FLEET" > "$WR_ROOT/local/$FLEET/fleet.yaml"
printf 'BOT_ID=wmgr\nMANAGER_TMUX=wmgr  # this bot is a manager\n' > "$WR_BOTS/wmgr/bot.conf"
printf 'BOT_ID=wworker\nBOT_SERVICE=wr-wworker\nMANAGER_TMUX=wmgr\n' > "$WR_BOTS/wworker/bot.conf"
WR_HOME="$WR_ROOT/home"
mkdir -p "$WR_HOME/.config/systemd/user" "$WR_HOME/Library/LaunchAgents"
touch "$WR_HOME/.config/systemd/user/wr-wworker.service" "$WR_HOME/Library/LaunchAgents/wr-wworker.plist"
HOME="$WR_HOME" CLAUDLOBBY_ROOT="$WR_ROOT" PLANE_SOCKET="$WR_PLANE_SOCKET" CLAUDLOBBY_CLI="$WR_CLI" "$WR_LIB/weekly-worker-restart.sh" "$FLEET" >/dev/null 2>&1 || true
wr_log="$WR_ROOT/state/weekly-worker-restart.log"
wr_events="$(val_events "$WR_ROOT" "$FLEET" fleet restart_failed || true)"

grep -q 'skip (manager): wmgr' "$wr_log" 2>/dev/null && r=yes || r=no
harness_check "weekly restart SKIPS the manager (MANAGER_TMUX==BOT_ID)" "$r"
grep -q 'worker: wworker' "$wr_log" 2>/dev/null && r=yes || r=no
harness_check "weekly restart PROCESSES the worker" "$r"
grep -q 'worker: wmgr' "$wr_log" 2>/dev/null && r=no || r=yes
harness_check "manager never entered the worker restart path" "$r"
grep -q ' bot restart wworker --ceiling ' "$WR_CALLS" 2>/dev/null && r=yes || r=no
harness_check "weekly restart uses selected bot restart for the worker" "$r"
printf '%s' "$wr_events" | grep -q '"type":"restart_failed"' && r=yes || r=no
harness_check "worker restart failure raises a restart_failed alert (shared emit_failure_alert)" "$r"

# The next automatic tick must leave a deliberately de-enrolled worker down.
rm -f "$WR_HOME/.config/systemd/user/wr-wworker.service" "$WR_HOME/Library/LaunchAgents/wr-wworker.plist"
HOME="$WR_HOME" CLAUDLOBBY_ROOT="$WR_ROOT" PLANE_SOCKET="$WR_PLANE_SOCKET" CLAUDLOBBY_CLI="$WR_CLI" "$WR_LIB/weekly-worker-restart.sh" "$FLEET" >/dev/null 2>&1 || true
grep -q 'skip (de-enrolled): wworker' "$wr_log" 2>/dev/null && r=yes || r=no
harness_check "weekly restart skips a de-enrolled worker" "$r"

# === Scenario 4: daily bounce retired from update-claude-code.sh (static) ===
val_scenario "validate-bot-change: daily bounce retired (download-only)"
grep -Eq 'BOUNCE|spin-up-bot\.sh' "$LIB_DIR/update-claude-code.sh" && r=no || r=yes
harness_check "update-claude-code.sh no longer bounces the fleet" "$r"
grep -q 'npm install -g @anthropic-ai/claude-code@latest' "$LIB_DIR/update-claude-code.sh" && r=yes || r=no
harness_check "update-claude-code.sh still downloads the binary daily" "$r"

# ===========================================================================
# #415 — fleet.yaml-authoritative discovery + pane_stuck idle-guard.
#   (1) An UNDECLARED runtime dir (stale/cross-fleet residue — e.g. a bot moved
#       to another fleet, leaving its old dir behind) must be SKIPPED: zero pulse
#       events. RED before #415 — the filesystem-glob loop health-checked every
#       dir and emitted session_missing/service_down/pane_stuck for orphans
#       (the #415 bug).
#   (2) pane_stuck must honor the .idle marker like activity_stuck does: a bot
#       parked at an idle prompt has a stable pane — that is idle, not stuck.
# ===========================================================================
val_scenario "validate #415: fleet.yaml discovery filter + pane_stuck idle-guard"

F2="valf415"
F2_BOTS="$ROOT/local/$F2/runtime/bots"
KEEP="valkeep"; ORPH="valorphan"; IDLEK="validlek"
mkdir -p "$ROOT/local/$F2" "$F2_BOTS/$KEEP/data" "$F2_BOTS/$ORPH/data" "$F2_BOTS/$IDLEK/data"

# fleet.yaml declares KEEP + IDLEK but NOT ORPH (the residue analogue).
cat > "$ROOT/local/$F2/fleet.yaml" <<YAML
fleet:
  name: $F2
  manager: $MGR
  bots:
    $MGR:
      expertise: [orchestration]
    $KEEP:
      expertise: [software-engineering]
    $IDLEK:
      expertise: [software-engineering]
YAML
for b in "$KEEP" "$ORPH" "$IDLEK"; do
    cat > "$F2_BOTS/$b/bot.conf" <<CONF
BOT_NAME="$b"
BOT_SERVICE=""
MANAGER_TMUX="$MGR"
CONF
done

# IDLEK gets a live idle pane so its pane-hash state can seed; KEEP + ORPH get no
# session, so the old glob loop would emit session_missing for BOTH.
tmux new-session -d -s "$IDLEK" 'printf "\n> \n"; sleep 600'
sleep 1

val_plane_ready "$ROOT" "$F2"   # the readers declared for this fleet too (its manifest is kept)
# Run 1: seeds IDLEK pane hash/ts; health-checks declared bots.
CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$F2" val_pulse "$LIB_DIR" "$F2" >/dev/null 2>&1 || true

# Make IDLEK idle (.idle newer than .last-tool-call) and backdate its pane ts so
# the next sweep sees elapsed >= 300 without a real 5-minute wait.
touch "$F2_BOTS/$IDLEK/data/.last-tool-call"; sleep 1; touch "$F2_BOTS/$IDLEK/data/.idle"
_now415=$(date +%s); printf '%s' "$((_now415 - 400))" > "$ROOT/state/pulse/$IDLEK.pane_ts"

# Run 2: IDLEK pane unchanged + elapsed 400 would trip pane_stuck — idle-guard must suppress.
CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$F2" val_pulse "$LIB_DIR" "$F2" >/dev/null 2>&1 || true

# Each read sits right before its own check. A refusal holds for the rest of
# the scenario, so a check that comes before a read that could not run is
# still scored on its own read.
keep_ev=$(val_events "$ROOT" "$F2" "$KEEP")
printf '%s' "$keep_ev" | grep -q '"type":"session_missing"' && r=yes || r=no
harness_check "#415 declared bot is still health-checked (session_missing fired for $KEEP)" "$r"

orph_ev=$(val_events "$ROOT" "$F2" "$ORPH")
if [ -z "$orph_ev" ]; then r=yes
elif printf '%s' "$orph_ev" | grep -qE '"type":"(session_missing|service_down|pane_stuck)"'; then r=no
else r=yes; fi
harness_check "#415 undeclared orphan dir emits ZERO pulse events (filtered via fleet.yaml)" "$r"

idlek_ev=$(val_events "$ROOT" "$F2" "$IDLEK")
printf '%s' "$idlek_ev" | grep -q '"type":"pane_stuck"' && r=no || r=yes
harness_check "#415 pane_stuck suppressed for an idle-at-prompt bot (.idle guard)" "$r"

# ===========================================================================
# #611 summary socket resolution + pane_stuck busy-guard (this PR).
#   (a) #611: the SUMMARY must resolve the tmux socket the SAME way the main loop
#       does (tmux_socket_for_bot), else a bot whose TMUX_SOCKET != BOT_SERVICE
#       shows a false SESSION DOWN in the summary while the main loop sees it up.
#   (b) pane_stuck must NOT fire on a WORKING bot: a fresh data/.last-tool-call
#       (mid-tool-call) or an "esc to interrupt" pane (active turn / waiting on a
#       subagent) is busy, not stuck.
# ===========================================================================
val_scenario "validate #611 summary socket + pane_stuck busy-guard (this PR)"

# (a) #611 repro: TMUX_SOCKET points at the live server, BOT_SERVICE is a
#     DIFFERENT string. The shadow tmux() puts the session on tmux-valsock.
SOCKB="valsock"
mkdir -p "$F2_BOTS/$SOCKB/data"
cat > "$F2_BOTS/$SOCKB/bot.conf" <<CONF
BOT_NAME="$SOCKB"
BOT_SERVICE="com.diverge.$SOCKB"
TMUX_SOCKET="tmux-$SOCKB"
MANAGER_TMUX="$MGR"
CONF
tmux new-session -d -s "$SOCKB" 'printf "\n> \n"; sleep 600'

# (b) pane_stuck busy repros: BUSYM = fresh .last-tool-call (mid-tool-call),
#     BUSYP = "esc to interrupt" pane (active turn). Both static + backdated.
BUSYM="valbusym"; BUSYP="valbusyp"
mkdir -p "$F2_BOTS/$BUSYM/data" "$F2_BOTS/$BUSYP/data"
for b in "$BUSYM" "$BUSYP"; do
    cat > "$F2_BOTS/$b/bot.conf" <<CONF
BOT_NAME="$b"
BOT_SERVICE=""
MANAGER_TMUX="$MGR"
CONF
done
tmux new-session -d -s "$BUSYM" 'printf "\n> \n"; sleep 600'
tmux new-session -d -s "$BUSYP" 'printf "\nWorking (esc to interrupt)\n"; sleep 600'
sleep 1

# Declare the three new bots so fleet-pulse does not filter them as orphans (#415).
cat > "$ROOT/local/$F2/fleet.yaml" <<YAML
fleet:
  name: $F2
  manager: $MGR
  bots:
    $MGR:
      expertise: [orchestration]
    $KEEP:
      expertise: [software-engineering]
    $IDLEK:
      expertise: [software-engineering]
    $SOCKB:
      expertise: [software-engineering]
    $BUSYM:
      expertise: [software-engineering]
    $BUSYP:
      expertise: [software-engineering]
YAML

# Run 3: seed pane hashes/ts for the new bots.
CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$F2" val_pulse "$LIB_DIR" "$F2" >/dev/null 2>&1 || true

# Mark BUSYM "working" (fresh marker, no .idle) and backdate both busy bots past
# the 300s pane threshold; BUSYP stays marker-less (its esc-to-interrupt pane is
# the only busy signal).
_n611=$(date +%s)
touch "$F2_BOTS/$BUSYM/data/.last-tool-call"
printf '%s' "$((_n611 - 400))" > "$ROOT/state/pulse/$BUSYM.pane_ts"
printf '%s' "$((_n611 - 400))" > "$ROOT/state/pulse/$BUSYP.pane_ts"

# Run 4: the sweep where pane_stuck would trip for the busy bots + the summary runs.
CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$F2" val_pulse "$LIB_DIR" "$F2" >/dev/null 2>&1 || true

val_events "$ROOT" "$F2" "$BUSYM" pane_stuck | grep -q '"type":"pane_stuck"' && r=no || r=yes
harness_check "pane_stuck NOT fired for a working bot (fresh .last-tool-call, mid-tool-call)" "$r"
val_events "$ROOT" "$F2" "$BUSYP" pane_stuck | grep -q '"type":"pane_stuck"' && r=no || r=yes
harness_check "pane_stuck NOT fired for a working bot (esc-to-interrupt pane, active turn)" "$r"

# #611: the summary must show the TMUX_SOCKET-only bot as up, not a false DOWN.
_sumfile="$ROOT/state/pulse/${F2}.pulse-summary.txt"
printf '%s' "$(grep "^$SOCKB " "$_sumfile" 2>/dev/null || true)" | awk '{print $2}' | grep -qx up && r=yes || r=no
harness_check "#611 summary session=up for a bot whose TMUX_SOCKET != BOT_SERVICE" "$r"
# related: a BOT_SERVICE-less bot must not show a false SERVICE DOWN in the summary.
printf '%s' "$(grep "^$IDLEK " "$_sumfile" 2>/dev/null || true)" | awk '{print $3}' | grep -qx ok && r=yes || r=no
harness_check "#611 summary service=ok (not false DOWN) for a BOT_SERVICE-less bot" "$r"

# ===========================================================================
# Per-bot socket isolation (#414) — blast radius = 1 + observable misses.
# valmgr + valbot are up on DISTINCT private servers (tmux-valmgr/tmux-valbot),
# so a single server's death can no longer drop the whole fleet at once.
# ===========================================================================
val_scenario "validate #414: per-bot socket isolation (blast radius + send-miss)"

command tmux -L "$(vsock "$MGR")" has-session -t "$MGR" 2>/dev/null && r=yes || r=no
harness_check "#414 precondition: manager is up on its own private server" "$r"
command tmux -L "$(vsock "$BOT")" has-session -t "$BOT" 2>/dev/null && r=yes || r=no
harness_check "#414 precondition: worker is up on a DISTINCT private server" "$r"

# Crown jewel: kill ONE bot's whole server; only that bot dies.
command tmux -L "$(vsock "$BOT")" kill-server 2>/dev/null || true
sleep 0.3
command tmux -L "$(vsock "$BOT")" has-session -t "$BOT" 2>/dev/null && r=no || r=yes
harness_check "#414 blast radius: the killed bot's server is gone" "$r"
command tmux -L "$(vsock "$MGR")" has-session -t "$MGR" 2>/dev/null && r=yes || r=no
harness_check "#414 blast radius = 1: a peer SURVIVES the kill (shared-server SPOF removed)" "$r"

# Observable miss: a cross-socket send to a dead target lands a send_miss event
# in the caller's ledger — the silent `|| true` is gone.
BOT_DIR="$BOT_DIR" BOT_ID="$BOT" bash -c \
    '. "'"$LIB_DIR"'/lib-common.sh"; bot_tmux_send "tmux-valgone" "valgone" "ping"' \
    >/dev/null 2>&1 || true
val_events "$ROOT" "$FLEET" "$BOT" send_miss | grep -q '"type":"send_miss"' && r=yes || r=no
harness_check "#414 send-miss: a cross-socket send to a dead target is logged, not silently dropped" "$r"

# ===========================================================================
# #591 Phase 1 — Telegram bridge poller-hijack mechanism (the regression gate
# for the poller-hijack fix plan). Proves, against the REAL installed plugin,
# that the boot-time reap in server.ts is last-writer-wins: a second instance
# started in the same state dir SIGTERMs the LIVE holder, takes the single
# getUpdates slot, and abandons it on exit (ownership-checked unlink) — the
# confirmed root cause of the permanent dark-bridge incidents. Promoted from
# the bot-local repro (17/17 x3 at root-cause time) onto the scaffolding it
# shares with the scenarios above: per-run private dirs, the check counters,
# the cleanup trap.
#
# Fake token only — the env prefix on each spawn also shields any real
# TELEGRAM_BOT_TOKEN in the caller's environment, so the pollers never reach
# a real bot. No tmux: pollers are raw bun processes held open on fifos,
# mirroring how claude runs the MCP (stdin EOF = the graceful
# client-disconnect path). No bot.conf either — keepalive is not involved
# (the heal half of the incident is the #453 scenario above). If this
# scenario ever grows a throwaway bot.conf: tmux_socket_for_bot refuses an
# empty BOT_SERVICE while FLEET_NAME is set — the harness-wide unset at the
# top is what makes the empty-BOT_SERVICE fixtures work.
#
# When the plugin learns to defer to a live holder (#591 Phases 3/4), the
# anchor probe below FAILS loudly — flip this scenario's expectations to
# "defer occurs" in the same change that adopts the fixed plugin.
val_scenario "validate bridge-hijack mechanism (#591 Phase 1: last-writer-wins reap)"

# Newest installed plugin version, never a pinned one (#591 P1 step 2). The
# cache root honors CLAUDE_CONFIG_DIR — multi-account bots keep their plugin
# cache under the account dir, same seam as start-bot.sh. A missing or empty
# cache just yields a path whose server.ts fails the probe below → SKIP.
BH_BASE="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/plugins/cache/claude-plugins-official/telegram"
BH_PLUGIN="$BH_BASE/$(ls -1 "$BH_BASE" 2>/dev/null | sort -V | tail -n1 || true)"
BH_SKIP=""
command -v bun >/dev/null 2>&1 || BH_SKIP="bun not installed"
[ -n "$BH_SKIP" ] || [ -f "$BH_PLUGIN/server.ts" ] || BH_SKIP="telegram plugin not installed under $BH_BASE"

if [ -n "$BH_SKIP" ]; then
    # Dep-absent hosts (CI runners) skip clean with a reason — mirroring the
    # pytest skipif contract. Hosts WITH the deps are the enforcement point.
    echo "  SKIP  bridge-hijack scenario: $BH_SKIP (needs bun + the installed telegram plugin)"
else
    BH_DIR="$ROOT/bh"
    BH_STATE="$BH_DIR/state"
    mkdir -p "$BH_STATE"
    BH_TOKEN="8888888:AAAAAAAAAAAAAAAAAAAA"
    _bh_fail_before=$fail

    # Anchor probe — the promoted patch-anchor assertion (#591 P1 step 3).
    # The checks below encode EXACTLY this reap block. On drift, fail loud
    # and skip the spawns: a changed reap makes them meaningless, and
    # cascading FAILs would bury the real message. Deliberately a FAIL, not
    # a SKIP — a present-but-different plugin must never read as "covered".
    python3 - "$BH_PLUGIN/server.ts" 2>/dev/null <<'PY' && r=yes || r=no
import sys
src = open(sys.argv[1]).read()
block = """    process.kill(stale, 0)
    process.stderr.write(`telegram channel: replacing stale poller pid=${stale}\\n`)
    process.kill(stale, 'SIGTERM')"""
sys.exit(0 if src.count(block) == 1 else 1)
PY
    harness_check "plugin reap anchor present exactly once (drift fails loud, never tests nothing)" "$r"

    if [ "$r" != "yes" ]; then
        echo "  NOTE  plugin at $BH_PLUGIN no longer matches the hijack expectations — update this scenario alongside the plugin (#591 Phase 4)"
    else
        # spawn_poller <label> <fd-number> [prev_pid] — start the plugin the
        # way claude does (bun run ... start), stdin held open on a fifo so
        # the poller lives until its fd closes. MUST run in the main shell —
        # a subshell would take the fifo writer fd down with it. Fixed fd
        # numbers via eval keep this parseable by bash 3.2 (macOS /bin/bash;
        # exec {var}> auto-allocation is bash 4.1+). Sets BH_PID from
        # bot.pid, waiting for a value different from prev_pid.
        BH_PIDS=""
        spawn_poller() {
            local label="$1" fd="$2" prev="${3:-}" fifo i cur
            fifo="$BH_DIR/$label.fifo"
            mkfifo "$fifo"
            ( TELEGRAM_STATE_DIR="$BH_STATE" TELEGRAM_BOT_TOKEN="$BH_TOKEN" \
                bun run --cwd "$BH_PLUGIN" --shell=bun --silent start \
                < "$fifo" > "$BH_DIR/$label.out" 2> "$BH_DIR/$label.err" ) &
            eval "exec $fd>\"\$fifo\""
            BH_PID=""
            for i in $(seq 1 60); do
                cur="$(cat "$BH_STATE/bot.pid" 2>/dev/null || true)"
                if [ -n "$cur" ] && [ "$cur" != "$prev" ]; then BH_PID="$cur"; break; fi
                sleep 0.25
            done
            [ -n "$BH_PID" ] && BH_PIDS="$BH_PIDS $BH_PID"
            return 0
        }
        bh_until() { # <max_s> <cmd...> — poll at 0.25s ticks; yes on success
            local i n=$(( $1 * 4 ))
            shift
            for i in $(seq 1 "$n"); do
                "$@" 2>/dev/null && { echo yes; return; }
                sleep 0.25
            done
            echo no
        }
        bh_gone() { ! ps -p "$1" >/dev/null 2>&1; }

        spawn_poller A 8
        BH_A="$BH_PID"
        { [ -n "$BH_A" ] && ps -p "$BH_A" >/dev/null 2>&1; } && r=yes || r=no
        harness_check "victim poller A up and holding bot.pid (real plugin, fake token)" "$r"

        spawn_poller B 9 "$BH_A"
        BH_B="$BH_PID"
        [ "$(bh_until 6 grep -q "replacing stale poller pid=$BH_A" "$BH_DIR/B.err")" = "yes" ] && r=yes || r=no
        harness_check "newcomer B SIGTERMs the LIVE holder (last-writer-wins reap fired)" "$r"

        { [ "$(bh_until 5 bh_gone "$BH_A")" = "yes" ] && [ "$(bh_until 5 grep -q "shutting down" "$BH_DIR/A.err")" = "yes" ]; } && r=yes || r=no
        harness_check "victim A exits via the graceful shutdown path" "$r"

        { [ -n "$BH_B" ] && [ "$(cat "$BH_STATE/bot.pid" 2>/dev/null)" = "$BH_B" ]; } && r=yes || r=no
        harness_check "slot taken over: bot.pid now = newcomer B" "$r"

        exec 9>&-   # transient B loses its client: stdin EOF
        [ "$(bh_until 6 bh_gone "$BH_B")" = "yes" ] && r=yes || r=no
        harness_check "transient B exits when its client goes away (stdin EOF)" "$r"

        [ ! -f "$BH_STATE/bot.pid" ] && r=yes || r=no
        harness_check "B unlinks bot.pid on exit — slot ABANDONED" "$r"

        sleep 1   # settle window for the negative assertion below
        { [ ! -f "$BH_STATE/bot.pid" ] && bh_gone "${BH_A:-0}" && bh_gone "${BH_B:-0}"; } && r=yes || r=no
        harness_check "victim never returns: slot stays dark after settle (no respawn, no reclaim)" "$r"

        exec 8>&-   # release the dead victim's writer fd

        if [ "$fail" -gt "$_bh_fail_before" ]; then
            echo "  --- DIAGNOSTIC: bridge-hijack poller stderr ---"
            for _f in "$BH_DIR"/*.err; do
                [ -s "$_f" ] || continue
                echo "  [$(basename "$_f")]"
                sed 's/^/    /' "$_f" | tail -6
            done
        fi
    fi
fi

# ===========================================================================
# Nested-fleet supervision (#602 P2 slice 2). The recursive-containment vault
# may nest a fleet one level under a system container:
#     flat    local/<fleet>/...            (the live Pi today — must stay identical)
#     nested  local/<system>/<fleet>/...   (opt-in; the container has no fleet.yaml)
# This proves the bash supervision layer resolves + health-checks a NESTED bot
# end-to-end, WITHOUT disturbing the flat path (the byte-identical invariant).
# ===========================================================================
val_scenario "validate #602 P2: nested-fleet resolution + supervision"

NSYS="valsys"; NF="valnest"; NBOT="valnestbot"
NF_DIR="$ROOT/local/$NSYS/$NF"
NF_BOTS="$NF_DIR/runtime/bots"
mkdir -p "$NF_BOTS/$NBOT/data"
cat > "$NF_DIR/fleet.yaml" <<YAML
fleet:
  name: $NF
  manager: $MGR
  bots:
    $MGR:
      expertise: [orchestration]
    $NBOT:
      expertise: [software-engineering]
YAML
cat > "$NF_BOTS/$NBOT/bot.conf" <<CONF
BOT_NAME="$NBOT"
BOT_SERVICE=""
MANAGER_TMUX="$MGR"
CONF

# Direct resolver assertions run in THIS shell (lib-common sourced at the top),
# so point CLAUDLOBBY_ROOT at the throwaway root for the duration, then restore.
_prev_root="${CLAUDLOBBY_ROOT:-}"
CLAUDLOBBY_ROOT="$ROOT"

[ "$(resolve_fleet_dir "$NF")" = "$NF_DIR" ] && r=yes || r=no
harness_check "#602 resolve_fleet_dir finds a fleet nested under a system container" "$r"

[ "$(resolve_bots_dir "$NF")" = "$NF_BOTS" ] && r=yes || r=no
harness_check "#602 resolve_bots_dir returns the nested runtime/bots" "$r"

host_bots_dirs | grep -qxF "$NF_BOTS" && r=yes || r=no
harness_check "#602 host_bots_dirs enumerates the nested bots dir" "$r"

# Byte-identical invariant: the FLAT valfleet must STILL resolve flat, unchanged.
[ "$(resolve_fleet_dir "$FLEET")" = "$ROOT/local/$FLEET" ] && r=yes || r=no
harness_check "#602 flat fleet STILL resolves flat (byte-identical invariant holds)" "$r"

CLAUDLOBBY_ROOT="$_prev_root"

# End-to-end: the REAL fleet-pulse supervision script must find + health-check
# the nested bot (no live session -> session_missing), proving resolve_bots_dir
# and the nested fleet.yaml discovery both fire through a production script.
val_plane_ready "$ROOT" "$NF"   # resolves the NESTED fleet dir; its manifest is kept
CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$NF" val_pulse "$LIB_DIR" "$NF" >/dev/null 2>&1 || true
val_events "$ROOT" "$NF" "$NBOT" session_missing | grep -q '"type":"session_missing"' && r=yes || r=no
harness_check "#602 fleet-pulse health-checks a bot in a NESTED fleet (session_missing fired)" "$r"

# ===========================================================================
# Scenario: equippable briefing trigger (#627 P3/P4/P6). The timer-fired
# /briefing dispatch must (a) fire a briefing_dispatched event, (b) land as a
# REAL bare slash command — NOT set +H; prose (the F6 regression canary) — and
# (c) defer on a busy bot, give up after the retry window with ONE
# briefing_missed FLEET NOTICE to the manager, and send on the retry when the
# bot goes idle inside the window (#1826); the shared dispatch.sh classifier must keep the
# set +H; guard on (d) prose, (e) file-path prose + a leading-whitespace slash;
# and (f) the /briefing skill's documented env-read must resolve the CONFIGURED
# sections, not the canonical default; (g) a bot with no composed briefing
# skill gets NO send and a loud briefing_failed (#1819: Claude Code would
# reject the command locally while the box cleared). This is BEHAVIOR a unit
# test cannot prove. The composed-timer plumbing (compose -> enroll -> journal
# fire -> reconcile prune, incl. the launchd .plist prune) is the sibling
# harness/rehearse-briefing-timer.sh (real systemd timer, ~2 min, run separately).
# ===========================================================================
val_scenario "validate-bot-change: equippable briefing trigger (#627 P6)"

BRIEF="valbrief"; BRIEFBUSY="valbriefbusy"; BRIEFNOSKILL="valbriefnoskill"; BRIEFWAIT="valbriefwait"; SINK="valsink"
BRIEF_DIR="$ROOT/local/$FLEET/runtime/bots/$BRIEF"
BRIEFBUSY_DIR="$ROOT/local/$FLEET/runtime/bots/$BRIEFBUSY"
BRIEFNOSKILL_DIR="$ROOT/local/$FLEET/runtime/bots/$BRIEFNOSKILL"
BRIEFWAIT_DIR="$ROOT/local/$FLEET/runtime/bots/$BRIEFWAIT"
# data/ holds the busy bot's .last-tool-call marker and is where the trigger
# emits events; briefing-trigger.sh + emit_fleet_event land on the plane (logs/ still)
# on demand. SINK is a pure classifier sink (pane-only) — no dir needed; its
# socket resolves by the basename fallback.
mkdir -p "$BRIEF_DIR/data" "$BRIEFBUSY_DIR/data" "$BRIEFNOSKILL_DIR/data" "$BRIEFWAIT_DIR/data"

# Composed-SHAPE bot.conf: BOT_SERVICE empty so tmux_socket_for_bot resolves the
# harness fallback tmux-<name> (the socket the tmux() shim targets). BRIEFING_*
# mirror the composer emission (compose_bot_conf); BRIEFING_SECTIONS_MORNING is
# UPPER-CASED exactly as composer.py emits it — the var the /briefing skill reads
# by upper-casing the dispatched slot — with a NON-default section list so (f)
# can tell config-tracking from the canonical morning default. (Emission case is
# unit-tested in tests/test_briefing.py; this scenario proves the read-side.)
for _d in "$BRIEF_DIR" "$BRIEFBUSY_DIR" "$BRIEFNOSKILL_DIR" "$BRIEFWAIT_DIR"; do
    _n="$(basename "$_d")"
    cat > "$_d/bot.conf" <<CONF
BOT_NAME="$_n"
BOT_ID="$_n"
BOT_SERVICE=""
MANAGER_TMUX="$MGR"
BRIEFING_SLOTS="morning"
BRIEFING_SOURCES="github"
BRIEFING_SECTIONS_MORNING="wrap tomorrow overnight"
CONF
done
# The skill link the briefing: stanza composes, on every briefing bot but
# BRIEFNOSKILL, which has the briefing env and no link (a hand-built timer, a
# lost link). BRIEFWAIT needs it too: its retry must reach the send.
for _d in "$BRIEF_DIR" "$BRIEFBUSY_DIR" "$BRIEFWAIT_DIR"; do
    mkdir -p "$_d/.claude/skills"
    ln -s "$CLAUDLOBBY_LIBRARY_DIR/skills/briefing" "$_d/.claude/skills/briefing"
done

# Every pane here is the box stand-in (VAL_BOX): the trigger's send lands only
# in a box that shows it.
# Idle briefing bot: a box, no esc-to-interrupt, no fresh .last-tool-call
# -> bot_is_busy reads not-busy -> the trigger dispatches.
val_box_up "$BRIEF" ""
# Busy briefing bot: a fresh data/.last-tool-call -> bot_is_busy reads BUSY via
# the rendering-immune marker branch (no pane-render race) -> the trigger defers.
val_box_up "$BRIEFBUSY" ""
touch "$BRIEFBUSY_DIR/data/.last-tool-call"
# Retry bot: busy the same way, until its marker is removed mid-window below.
val_box_up "$BRIEFWAIT" ""
touch "$BRIEFWAIT_DIR/data/.last-tool-call"
# Every bot here names $MGR, so the FLEET NOTICE must land in its pane. Reopen
# the draining fixture if an earlier scenario stopped its private server.
tmux has-session -t "$MGR" 2>/dev/null || val_box_up "$MGR" ""
# Idle briefing bot with no composed skill: the trigger must refuse it.
val_box_up "$BRIEFNOSKILL" ""
# Classifier sink: an idle pane that receives direct dispatch.sh sends, so the
# computed PAYLOAD (bare vs set +H;) is observable verbatim in the captured pane.
val_box_up "$SINK" ""

# --- Observe: the real trigger against the idle, busy + skill-less bots --------
CLAUDLOBBY_ROOT="$ROOT" "$LIB_DIR/briefing-trigger.sh" "$FLEET" "$BRIEF" morning >/dev/null 2>&1 || true
# The busy bot stays busy through a 3s retry window, so it gives up; the retry
# bot goes idle 2s into a 20s window, so its retry sends.
BRIEFING_RETRY_WINDOW_S=3 BRIEFING_RETRY_POLL_S=1 CLAUDLOBBY_ROOT="$ROOT" \
    "$LIB_DIR/briefing-trigger.sh" "$FLEET" "$BRIEFBUSY" morning >/dev/null 2>&1 || true
( sleep 2; rm -f "$BRIEFWAIT_DIR/data/.last-tool-call" ) &
BRIEFING_RETRY_WINDOW_S=20 BRIEFING_RETRY_POLL_S=1 CLAUDLOBBY_ROOT="$ROOT" \
    "$LIB_DIR/briefing-trigger.sh" "$FLEET" "$BRIEFWAIT" morning >/dev/null 2>&1 || true
noskill_rc=0
CLAUDLOBBY_ROOT="$ROOT" "$LIB_DIR/briefing-trigger.sh" "$FLEET" "$BRIEFNOSKILL" morning >/dev/null 2>&1 || noskill_rc=$?
# Prose + classifier-edge payloads straight through dispatch.sh: prose with a
# bang, file-path prose, and a leading-whitespace slash must ALL keep set +H;.
CLAUDLOBBY_ROOT="$ROOT" "$LIB_DIR/dispatch.sh" "$SINK" "deploy failed alert !!" >/dev/null 2>&1 || true
CLAUDLOBBY_ROOT="$ROOT" "$LIB_DIR/dispatch.sh" "$SINK" "/home/user/x is broken" >/dev/null 2>&1 || true
CLAUDLOBBY_ROOT="$ROOT" "$LIB_DIR/dispatch.sh" "$SINK" " /leading-space-prose" >/dev/null 2>&1 || true
sleep 1  # let the sends render into the panes

# --- Assert ---
brief_events=$(val_events "$ROOT" "$FLEET" "$BRIEF")
briefbusy_events=$(val_events "$ROOT" "$FLEET" "$BRIEFBUSY")
briefwait_events=$(val_events "$ROOT" "$FLEET" "$BRIEFWAIT")
missed_events=$(val_events "$ROOT" "$FLEET" fleet briefing_missed)
wait_pane=$(tmux capture-pane -t "$BRIEFWAIT" -p 2>/dev/null || true)
mgr_pane=$(tmux capture-pane -t "$MGR" -p -S - 2>/dev/null || true)
brief_pane=$(tmux capture-pane -t "$BRIEF" -p 2>/dev/null || true)
busy_pane=$(tmux capture-pane -t "$BRIEFBUSY" -p 2>/dev/null || true)
sink_pane=$(tmux capture-pane -t "$SINK" -p 2>/dev/null || true)

# (a) the trigger fires — briefing_dispatched on the idle bot's ledger
printf '%s' "$brief_events" | grep -q '"type":"briefing_dispatched"' && r=yes || r=no
harness_check "briefing trigger fires: briefing_dispatched event emitted (idle bot)" "$r"

# (b) bare-slash lands — /briefing morning present, NO set +H; prefix (F6 canary)
{ printf '%s' "$brief_pane" | grep -q '/briefing morning' \
    && ! printf '%s' "$brief_pane" | grep -q 'set +H'; } && r=yes || r=no
harness_check "briefing dispatch lands as a BARE slash command (no set +H; — F6 regression canary)" "$r"

# (c) busy-defer — briefing_deferred/bot_busy, and NOTHING sent to the busy pane
printf '%s' "$busy_pane" | grep -q '/briefing' && _sent=yes || _sent=no
{ printf '%s' "$briefbusy_events" | grep -q '"type":"briefing_deferred".*"reason":"bot_busy"' \
    && [ "$_sent" = no ]; } && r=yes || r=no
harness_check "briefing defers on a busy bot: briefing_deferred/bot_busy, no dispatch" "$r"

# (c1) still busy after the retry window: briefing_failed/bot_busy, exactly ONE
# briefing_missed notice recorded, and its line in the manager pane (#1826)
_n=$(printf '%s' "$missed_events" | grep -c "$BRIEFBUSY morning (bot_busy)" || true)
{ printf '%s' "$briefbusy_events" | grep -q '"type":"briefing_failed".*"reason":"bot_busy"' \
    && [ "$_n" = 1 ] \
    && printf '%s' "$mgr_pane" | grep -qF "[FLEET-NOTICE] briefing_missed: $BRIEFBUSY morning (bot_busy)"; } && r=yes || r=no
harness_check "briefing gives up after its retry window: briefing_failed/bot_busy + ONE briefing_missed notice in the manager pane" "$r"

# (c2) idle inside the window: the retry sends /briefing, no notice (#1826)
{ printf '%s' "$briefwait_events" | grep -q '"type":"briefing_deferred".*"reason":"bot_busy"' \
    && printf '%s' "$briefwait_events" | grep -q '"type":"briefing_dispatched"' \
    && printf '%s' "$wait_pane" | grep -q '/briefing morning' \
    && ! printf '%s' "$missed_events" | grep -q "$BRIEFWAIT"; } && r=yes || r=no
harness_check "briefing retry sends when the bot goes idle inside the window, and notices nobody" "$r"

# (d) prose control — a non-slash payload keeps the set +H; guard
printf '%s' "$sink_pane" | grep -qE 'set \+H; deploy failed alert' && r=yes || r=no
harness_check "dispatch classifier keeps set +H; on prose (deploy failed !!)" "$r"

# (e) classifier edges — file-path prose + leading-whitespace slash keep the guard
printf '%s' "$sink_pane" | grep -qE 'set \+H; /home/user/x is broken' && r=yes || r=no
harness_check "dispatch classifier keeps set +H; on file-path prose (/home/... not a slash cmd)" "$r"
printf '%s' "$sink_pane" | grep -qE 'set \+H; +/leading-space-prose' && r=yes || r=no
harness_check "dispatch classifier keeps set +H; on a leading-whitespace slash (not anchored ^/)" "$r"

# (f) skill env-consumption (F4). The /briefing skill must actually CONSUME the
# configured sections — the F4 "silently-ignored section list" risk. SKILL.md is
# model-facing prose with no runnable artifact in this model-free harness, so
# prove the consumption CONTRACT lives in the REAL library skill file: its
# actionable "## Instructions" must READ BRIEFING_SECTIONS_<SLOT> and RENDER the
# configured sections (a mention in a reference table is not consumption). TEETH:
# gutting SKILL.md's BRIEFING_SECTIONS handling makes this go RED (mutation-
# verified). A live model honoring the instruction is the P7 human canary; this
# is the deterministic file-contract gate. NOTE: the prior version re-read a
# bot.conf var the test itself wrote and never touched SKILL.md, so a gutted
# skill stayed green — hollow (#640 request-changes).
_skill="$CLAUDLOBBY_LIBRARY_DIR/skills/briefing/SKILL.md"
_instr=$(awk '/^## Instructions/{f=1; next} /^## /{f=0} f' "$_skill" 2>/dev/null)
{ [ -f "$_skill" ] \
    && printf '%s\n' "$_instr" | grep -q 'BRIEFING_SECTIONS' \
    && printf '%s\n' "$_instr" | grep -qi 'configured section'; } && r=yes || r=no
harness_check "briefing SKILL.md Instructions consume BRIEFING_SECTIONS_<SLOT> (read the var + render the configured sections)" "$r"

# (g) no composed skill — briefing_failed/skill_absent, nonzero, NOTHING sent (#1819)
noskill_events=$(val_events "$ROOT" "$FLEET" "$BRIEFNOSKILL")
noskill_pane=$(tmux capture-pane -t "$BRIEFNOSKILL" -p 2>/dev/null || true)
printf '%s' "$noskill_pane" | grep -q '/briefing' && _sent=yes || _sent=no
{ printf '%s' "$noskill_events" | grep -q '"type":"briefing_failed".*"reason":"skill_absent"' \
    && [ "$noskill_rc" -ne 0 ] && [ "$_sent" = no ]; } && r=yes || r=no
harness_check "briefing refuses a bot with no composed skill: briefing_failed/skill_absent, nonzero, no dispatch" "$r"
_n=$(printf '%s' "$missed_events" | grep -c "$BRIEFNOSKILL morning (skill_absent)" || true)
{ [ "$_n" = 1 ] \
    && printf '%s' "$mgr_pane" | grep -qF "[FLEET-NOTICE] briefing_missed: $BRIEFNOSKILL morning (skill_absent)"; } && r=yes || r=no
harness_check "  ...and pages ONCE like any other terminal miss: one briefing_missed notice (skill_absent) in the manager pane" "$r"

# ===========================================================================
# #1002 — the boot window. A bot whose unit is mid-start has no tmux session
# yet, which by state alone is indistinguishable from a dead one: fleet-pulse
# alarmed on it (service_down carrying state=activating, self-proving false)
# and keepalive restarted it, killing the very boot that would have produced
# the session.
#
# Only running this proves it. A stubbed systemctl would let the predicate
# assert whatever it likes about a state machine it never met, so this drives a
# REAL systemd user unit built to the composed shape (Type=simple +
# RemainAfterExit=yes + a spawner ExecStart that exits) through all three of its
# states, and drives the REAL keepalive.sh and fleet-pulse.sh against it.
#
# The control at the end is the load-bearing half: a settled unit with a dead
# session MUST still restart. Without it, a predicate that simply returned
# "starting" always — permanently disabling the watchdog while every surface
# reads healthy — would pass every other assertion here.
# ===========================================================================
val_scenario "validate #1002: the boot window is not down, and not a restart trigger"

# Gated: needs a real systemd --user bus. macOS and CI containers without a
# user manager skip rather than fail — a harness that cannot run the mechanism
# must not report a verdict about it (coverage honesty).
if ! systemd_user_bus_available; then
    echo "  SKIP  #1002 boot-window scenario — no systemd --user bus (needs Linux + linger)"
    echo "        NOT a pass: the activating / active-running / active-exited"
    echo "        transitions and both consumers went unexercised on this host."
else
    BP_SVC="claudlobby-vbc-bootprobe-$$"
    BP_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/claudlobby-validate-bp.XXXXXX")"
    val_initialize_plane "$BP_ROOT"
    val_start_fixture_daemon "$BP_ROOT"
    BP_PLANE_SOCKET="$VAL_LAST_PLANE_SOCKET"
    BP_FLEET="bpfleet"
    BP_BOT="bootprobe"
    BP_DIR="$BP_ROOT/local/$BP_FLEET/runtime/bots/$BP_BOT"
    BP_UNIT="$HOME/.config/systemd/user/$BP_SVC.service"
    BP_EVENTS="$BP_DIR/data/events"
    mkdir -p "$BP_DIR/data" "$BP_ROOT/state" "$HOME/.config/systemd/user"

    # Each boot phase ends when the harness touches <phase>.open, never on a
    # clock (#1778). The 600s bound only frees a unit whose harness died before
    # its trap.
    cat > "$BP_ROOT/gate.sh" <<'BPGATE'
#!/bin/bash
for _ in $(seq 1 3000); do [ -e "${0%/*}/$1.open" ] && exit 0; sleep 0.2; done
BPGATE
    chmod +x "$BP_ROOT/gate.sh"

    # Mirror start-bot.sh: do slow pre-session work (there, plugin install), THEN
    # create the session, THEN exit. The gap between "unit went active" and
    # "session exists" is the window that stranded a bot for 35-178s.
    cat > "$BP_ROOT/spawner.sh" <<BPSPAWN
#!/bin/bash
"$BP_ROOT/gate.sh" spawn
tmux -L "$BP_SVC" new-session -d -s "$BP_BOT" 'sleep 600'
BPSPAWN
    chmod +x "$BP_ROOT/spawner.sh"

    # Environment=TMUX_TMPDIR: the composed unit's line, pointed at the
    # harness's dir, where keepalive and every kill-server here look; a unit
    # inherits nothing from this shell. TimeoutStartSec: the start timeout also
    # ends ExecStartPre, so its 90s default would be the one clock left that
    # could end the held stagger.
    cat > "$BP_UNIT" <<BPUNIT
[Unit]
Description=claudlobby validate-bot-change boot-window probe
[Service]
Type=simple
RemainAfterExit=yes
KillMode=process
Environment=TMUX_TMPDIR=$TMUX_TMPDIR
TimeoutStartSec=infinity
ExecStartPre=$BP_ROOT/gate.sh stagger
ExecStart=$BP_ROOT/spawner.sh
BPUNIT

    cat > "$BP_DIR/bot.conf" <<BPCONF
BOT_NAME=$BP_BOT
BOT_SERVICE=$BP_SVC
TMUX_SESSION=$BP_BOT
BPCONF

    # --- #1769 probes, started beside the boot probe (same fleet, same plane) ---
    # CL: a launcher that fails EVERY start -- the 2026-09-23 shape, where all
    #     21 bots failed 30,316 starts in 23 h and read "boot in flight" the
    #     whole time. StartLimitIntervalSec=0 is deliberate: production cycles
    #     every 12s+, which the default 5-in-10s limiter can never trip; this
    #     probe cycles every ~2s and WOULD trip it, landing in failed/failed --
    #     the "given up" state, not the loop under test. Disabling the limiter
    #     reproduces production never-trips at test speed.
    # LB: the NEGATIVE control -- a healthy boot through the 60s stagger the
    #     composed ladder already reaches on this estate's last rung (#1002).
    #     A time-based bound would call this a loop; an attempt count must not.
    CL_SVC="claudlobby-vbc-crashloop-$$"
    LB_SVC="claudlobby-vbc-longboot-$$"
    BP_LOOP_SVCS="$CL_SVC $LB_SVC"
    # Their OWN fleet, never BP_FLEET, so the #1002 pulses below walk the boot
    # probe alone.
    CL_FLEET="loopfleet"
    CL_DIR="$BP_ROOT/local/$CL_FLEET/runtime/bots/crashprobe"
    LB_DIR="$BP_ROOT/local/$CL_FLEET/runtime/bots/longboot"
    mkdir -p "$CL_DIR/data" "$LB_DIR/data"
    cat > "$HOME/.config/systemd/user/$CL_SVC.service" <<CLUNIT
[Unit]
Description=claudlobby validate-bot-change crash-loop probe (#1769)
StartLimitIntervalSec=0
[Service]
Type=simple
RemainAfterExit=yes
KillMode=process
Restart=on-failure
RestartSec=1
ExecStartPre=/bin/sleep 1
ExecStart=/bin/false
CLUNIT
    cat > "$BP_ROOT/longboot-spawner.sh" <<LBSPAWN
#!/bin/bash
tmux -L "$LB_SVC" new-session -d -s longboot 'sleep 600'
LBSPAWN
    chmod +x "$BP_ROOT/longboot-spawner.sh"
    cat > "$HOME/.config/systemd/user/$LB_SVC.service" <<LBUNIT
[Unit]
Description=claudlobby validate-bot-change long-stagger boot probe (#1769 negative control)
[Service]
Type=simple
RemainAfterExit=yes
KillMode=process
Environment=TMUX_TMPDIR=$TMUX_TMPDIR
Restart=on-failure
RestartSec=5
ExecStartPre=/bin/sleep 60
ExecStart=$BP_ROOT/longboot-spawner.sh
LBUNIT
    printf 'BOT_NAME=crashprobe\nBOT_SERVICE=%s\nTMUX_SESSION=crashprobe\n' "$CL_SVC" > "$CL_DIR/bot.conf"
    printf 'BOT_NAME=longboot\nBOT_SERVICE=%s\nTMUX_SESSION=longboot\n' "$LB_SVC" > "$LB_DIR/bot.conf"

    # The plane setup (five reader declarations through the CLI: seconds) must
    # run BEFORE the units start — placed after, it would outlast the crash
    # probe's 1s first attempt, which is sampled below.
    PLANE_SOCKET="$BP_PLANE_SOCKET" val_plane_ready "$BP_ROOT" "$BP_FLEET"
    PLANE_SOCKET="$BP_PLANE_SOCKET" val_plane_ready "$BP_ROOT" "$CL_FLEET"
    systemctl --user daemon-reload >/dev/null 2>&1 || true
    # shellcheck disable=SC2086
    systemctl --user start --no-block "$BP_SVC" $BP_LOOP_SVCS >/dev/null 2>&1 || true

    bp_starting() { service_is_starting "$BP_SVC"; }
    bp_session() { check_tmux_session "$BP_BOT" "$BP_SVC"; }
    # bp_await <state>: poll (bounded) until the unit's ActiveState/SubState is
    # <state>, leaving the last read in _USF_* for the caller's check.
    bp_await() {
        for _i in $(seq 1 100); do
            _unit_start_facts "$BP_SVC"
            [ "$_USF_ACTIVE/$_USF_SUB" = "$1" ] && return
            sleep 0.2
        done
    }

    # #1769: the crash probe's FIRST attempt, sampled before it can have failed
    # twice. The same unit must read "not a loop" here and "a loop" later --
    # which is what makes the later verdict about the attempt COUNT rather
    # than about the state (both samples are start states). Read through the
    # library reader, never a direct unit query of this harness's own.
    _cl_first_state="" _cl_first_nr="" _cl_first_loop=unsampled
    for _i in $(seq 1 30); do
        _unit_start_facts "$CL_SVC"
        if [ "$_USF_ACTIVE/$_USF_SUB" = "activating/start-pre" ] && [ "$_USF_NRESTARTS" = "0" ]; then
            _cl_first_state="$_USF_ACTIVE/$_USF_SUB" _cl_first_nr=$_USF_NRESTARTS
            service_is_crash_looping "$CL_SVC" && _cl_first_loop=yes || _cl_first_loop=no
            break
        fi
        sleep 0.05
    done

    # #1769 negative control, sampled from its FIRST SECOND in the background:
    # the scenarios before the assertions take 45-60s on a loaded host, which
    # is most of the stagger, so sampling only at the end would cover a sliver
    # of it -- or none, once it settled. One line per sample, until settled
    # (bounded at 150s): epoch state NRestarts starting? loop?
    LB_SAMPLES="$BP_ROOT/longboot-samples.txt"
    cl_pulse() {
        CLAUDLOBBY_ROOT="$BP_ROOT" PLANE_SOCKET="$BP_PLANE_SOCKET" CLAUDLOBBY_FLEET="$CL_FLEET" FLEET_PULSE_ESCALATE_CHAT_ID="" \
            val_pulse "$LIB_DIR" "$CL_FLEET" >/dev/null 2>&1 || true
    }
    # The loop fleet's ONE pulse runs from this sampler, at >=20s: late enough
    # that the crash probe has looped (it restarts every ~2s), early enough that
    # the long boot is still in its 60s stagger -- so one pulse is both the
    # positive and the negative observation, and the PULSE line records the
    # state of each at that instant rather than assuming it.
    (
        _lb_t0=$(date +%s)
        _lb_end=$((_lb_t0 + 150))
        _lb_pulsed=0
        while [ "$(date +%s)" -lt "$_lb_end" ]; do
            _unit_start_facts "$LB_SVC"
            _lb_st="$_USF_ACTIVE/$_USF_SUB"
            _lb_s=no; service_is_starting "$LB_SVC" && _lb_s=yes
            _lb_l=no; service_is_crash_looping "$LB_SVC" && _lb_l=yes
            printf '%s %s %s %s %s\n' "$(date +%s)" "$_lb_st" "${_USF_NRESTARTS:-?}" "$_lb_s" "$_lb_l" >>"$LB_SAMPLES"
            if [ "$_lb_pulsed" -eq 0 ] && [ $(($(date +%s) - _lb_t0)) -ge 20 ]; then
                _unit_start_facts "$CL_SVC"
                printf 'PULSE %s %s %s\n' "$(date +%s)" "$_lb_st" "${_USF_NRESTARTS:-?}" >>"$LB_SAMPLES"
                cl_pulse
                _lb_pulsed=1
            fi
            [ "$_lb_st" = "active/exited" ] && break
            sleep 2
        done
    ) &
    LB_SAMPLER_PID=$!

    bp_pulse() {
        CLAUDLOBBY_ROOT="$BP_ROOT" PLANE_SOCKET="$BP_PLANE_SOCKET" CLAUDLOBBY_FLEET="$BP_FLEET" FLEET_PULSE_ESCALATE_CHAT_ID="" \
            val_pulse "$LIB_DIR" "$BP_FLEET" >/dev/null 2>&1 || true
    }

    # --- State 1: activating (ExecStartPre — the boot stagger, held by its gate) ---
    bp_await activating/start-pre
    _s1="$_USF_ACTIVE/$_USF_SUB"
    bp_starting && r=yes || r=no
    harness_check "activating unit reads as mid-start (observed $_s1)" "$r"
    [ "$_s1" = "activating/start-pre" ] && r=yes || r=no
    harness_check "  ...and that state really was activating, not assumed" "$r"

    # Pulse HERE, in the activating window. This is the only state where
    # service_is_active reports not-active, so it is the only state that can
    # reach the service_down branch — the finding-B false positive
    # (service_down state=activating) lives here and nowhere else. Sampling the
    # pulse only in the later active/running window would leave finding B
    # entirely unexercised while reading green.
    bp_pulse
    : > "$BP_ROOT/stagger.open"

    # --- State 2: active/running (spawner executing, session not up yet) ---
    # The state ActiveState alone cannot see, and where all 3 restarts landed.
    bp_await active/running
    _s2="$_USF_ACTIVE/$_USF_SUB" _x2=$_USF_EXEC_US
    _sess2=no; bp_session && _sess2=yes
    [ "$_s2" = "active/running" ] && [ "$_sess2" = no ] && r=yes || r=no
    harness_check "mid-boot window reached: unit active/running with NO session (observed $_s2, session=$_sess2)" "$r"
    bp_starting && r=yes || r=no
    harness_check "  ...and service_is_starting still reads mid-start there" "$r"

    # Consumer C: the real keepalive must NOT restart this boot.
    CLAUDLOBBY_ROOT="$BP_ROOT" PLANE_SOCKET="$BP_PLANE_SOCKET" "$LIB_DIR/keepalive.sh" "$BP_DIR" >/dev/null 2>&1 || true
    _kl="$BP_DIR/keepalive.log"
    grep -q 'boot in flight' "$_kl" 2>/dev/null && r=yes || r=no
    harness_check "keepalive SKIPs a boot in flight instead of restarting it" "$r"
    grep -q 'RESTART' "$_kl" 2>/dev/null && r=no || r=yes
    harness_check "  ...and emitted no RESTART line for it" "$r"

    # Consumer B: the real fleet-pulse must not alarm anywhere in the boot. The
    # ledger below accumulates BOTH pulse runs — the activating one above and
    # this active/running one — so the assertions cover the whole window rather
    # than whichever state happened to be sampled.
    bp_pulse
    _bpev=$(val_events "$BP_ROOT" "$BP_FLEET" "$BP_BOT")
    printf '%s' "$_bpev" | grep -q '"type":"service_down"' && r=no || r=yes
    harness_check "fleet-pulse emits no service_down across the boot (incl. the activating window, where it is reachable)" "$r"
    printf '%s' "$_bpev" | grep -q '"type":"session_missing"' && r=no || r=yes
    harness_check "  ...and no session_missing either (same tick, same non-problem)" "$r"

    # Both consumers must have judged THIS boot, still unfinished. If the phase
    # ends under them, every verdict above is about a settled unit (#1778); a
    # restart shows as a new ExecStart stamp.
    _unit_start_facts "$BP_SVC"
    _sess2b=no; bp_session && _sess2b=yes
    [ "$_USF_ACTIVE/$_USF_SUB" = "active/running" ] && [ -n "$_x2" ] && [ "$_USF_EXEC_US" = "$_x2" ] && [ "$_sess2b" = no ] && r=yes || r=no
    harness_check "#1778 the boot window held while both consumers judged it: the same start, still active/running, no session (observed $_USF_ACTIVE/$_USF_SUB, session=$_sess2b)" "$r"
    : > "$BP_ROOT/spawn.open"

    # --- State 3: active/exited — settled. The assumption the predicate rests on. ---
    bp_await active/exited
    _s3="$_USF_ACTIVE/$_USF_SUB"
    [ "$_s3" = "active/exited" ] && r=yes || r=no
    harness_check "a SETTLED bot unit reads active/exited (observed $_s3) — if this ever reads active/running, SubState stops meaning mid-boot and the watchdog silently dies" "$r"
    bp_starting && r=no || r=yes
    harness_check "  ...and service_is_starting stops suppressing once settled" "$r"

    # --- CONTROL: settled unit + dead session MUST still restart. ---
    # This is what distinguishes the fix from "disable the watchdog". Genuinely
    # dead means it was up where keepalive looks before the kill.
    _sess3=no; bp_session && _sess3=yes
    command tmux -L "$BP_SVC" kill-server 2>/dev/null || true
    : > "$_kl"
    CLAUDLOBBY_ROOT="$BP_ROOT" PLANE_SOCKET="$BP_PLANE_SOCKET" "$LIB_DIR/keepalive.sh" "$BP_DIR" >/dev/null 2>&1 || true
    grep -q 'RESTART' "$_kl" 2>/dev/null && [ "$_sess3" = yes ] && r=yes || r=no
    harness_check "CONTROL: a genuinely dead session on a settled unit still restarts (session up before the kill: $_sess3)" "$r"

    # =======================================================================
    # #1769 — a unit that fails EVERY start is a crash loop, not a boot.
    # service_is_starting ages the current phase, and a Restart= loop starts a
    # fresh phase on every attempt, so on its own it read a 23 h outage as
    # "boot in flight" 28,977 times and paged nobody. These run on REAL units
    # through the REAL keepalive.sh and fleet-pulse.sh.
    # =======================================================================
    val_scenario "validate #1769: a crash loop reads as a loop, and a long boot still reads as a boot"

    [ "$_cl_first_loop" = "no" ] && r=yes || r=no
    harness_check "#1769 first attempt of the failing unit is NOT a loop yet (observed ${_cl_first_state:-unobserved} NRestarts=${_cl_first_nr:-?}, read $_cl_first_loop)" "$r"

    # Positive control. Wait for the loop to be real (>=2 automatic restarts),
    # then sample a START state -- the states the old gate was suppressing in.
    _cl_state="" _cl_nr=""
    for _i in $(seq 1 60); do
        _unit_start_facts "$CL_SVC"
        case "$_USF_ACTIVE/$_USF_SUB" in
        activating/* | active/running)
            if [ -n "$_USF_NRESTARTS" ] && [ "$_USF_NRESTARTS" -ge 2 ] 2>/dev/null; then
                _cl_state="$_USF_ACTIVE/$_USF_SUB" _cl_nr=$_USF_NRESTARTS
                break
            fi
            ;;
        esac
        sleep 0.25
    done
    [ -n "$_cl_state" ] && r=yes || r=no
    harness_check "#1769 the probe really is failing and being retried by systemd (observed ${_cl_state:-no start state} NRestarts=${_cl_nr:-?})" "$r"
    service_is_starting "$CL_SVC" && r=yes || r=no
    harness_check "  ...and the per-phase boot gate STILL reads it as mid-start -- the defect precondition; without it this section proves nothing" "$r"
    service_is_crash_looping "$CL_SVC" && r=yes || r=no
    harness_check "  ...and service_is_crash_looping reads it as a loop (verdict ${CRASH_LOOP_VERDICT:-?}, ${CRASH_LOOP_RESTARTS:-?} automatic restarts)" "$r"

    # Consumer: keepalive -- a distinct SKIP, and still no restart of its own.
    CLAUDLOBBY_ROOT="$BP_ROOT" PLANE_SOCKET="$BP_PLANE_SOCKET" "$LIB_DIR/keepalive.sh" "$CL_DIR" >/dev/null 2>&1 || true
    _clkl="$CL_DIR/keepalive.log"
    grep -q 'SKIP — crash loop' "$_clkl" 2>/dev/null && r=yes || r=no
    harness_check "keepalive names the crash loop instead of calling it a boot in flight" "$r"
    grep -q 'RESTART' "$_clkl" 2>/dev/null && r=no || r=yes
    harness_check "  ...and still stacks no restart of its own on top of systemd" "$r"

    # Consumer: fleet-pulse -- from the loop fleet's one pulse, which the
    # sampler runs at >=20s (see it above). Read after the sampler is done.
    wait "$LB_SAMPLER_PID" 2>/dev/null || true
    _pl_line=$(grep '^PULSE ' "$LB_SAMPLES" 2>/dev/null | head -1 || true)
    _pl_lbst=$(printf '%s' "$_pl_line" | awk '{print $3}')
    _pl_clnr=$(printf '%s' "$_pl_line" | awk '{print $4}')
    case "$_pl_lbst" in activating/* | active/running) _pl_mid=yes ;; *) _pl_mid=no ;; esac
    [ -n "$_pl_line" ] && [ "$_pl_mid" = yes ] && [ "${_pl_clnr:-0}" -ge 2 ] 2>/dev/null && r=yes || r=no
    harness_check "#1769 the loop fleet was pulsed with the loop LIVE and the long boot MID-STAGGER (crash probe NRestarts=${_pl_clnr:-?}, long boot ${_pl_lbst:-unpulsed})" "$r"
    _clev=$(val_events "$BP_ROOT" "$CL_FLEET" "crashprobe")
    printf '%s' "$_clev" | grep -q '"type":"crash_loop"' && r=yes || r=no
    harness_check "fleet-pulse emits crash_loop for the looping unit" "$r"
    printf '%s' "$_clev" | grep -qE '"type":"(service_down|session_missing)"' && r=no || r=yes
    harness_check "  ...and not service_down / session_missing, whose remedies (restart, re-enroll) are wrong for it" "$r"

    # Negative control: the long boot, from the sampler started beside it.
    # No START-state sample may read a loop, and the samples must cover the
    # stagger. The same pulse saw it mid-stagger (the check above says so or fails).
    _lb_samples=0 _lb_loop=0 _lb_first="" _lb_last=""
    while read -r _t _st _ _ _l; do
        [ "$_t" = PULSE ] && continue
        case "$_st" in
        activating/* | active/running)
            _lb_samples=$((_lb_samples + 1))
            [ -z "$_lb_first" ] && _lb_first=$_t
            _lb_last=$_t
            [ "$_l" = yes ] && _lb_loop=$((_lb_loop + 1))
            ;;
        esac
    done <"$LB_SAMPLES"
    _lb_span=$((${_lb_last:-0} - ${_lb_first:-0}))
    [ "$_lb_samples" -gt 0 ] && [ "$_lb_loop" -eq 0 ] && r=yes || r=no
    harness_check "#1769 NEGATIVE CONTROL: a healthy boot through the 60s stagger never reads as a loop ($_lb_loop of $_lb_samples start-state samples over ${_lb_span}s)" "$r"
    [ "$_lb_span" -ge 50 ] && r=yes || r=no
    harness_check "  ...and the samples really covered the 60s stagger, not its first seconds (${_lb_span}s)" "$r"
    _lbev=$(val_events "$BP_ROOT" "$CL_FLEET" "longboot")
    printf '%s' "$_lbev" | grep -q '"type":"crash_loop"' && r=no || r=yes
    harness_check "  ...and fleet-pulse emitted no crash_loop for it, from the pulse that saw it mid-stagger" "$r"

fi

# ===========================================================================
# #1019 — the GitHub mention guard. Bots wrote @teammate in PR comments;
# every fleet bot name is also a real GitHub account, and one of those people
# asked us to stop. Composition cannot prove this: what matters is whether a
# real gh invocation is actually rewritten before it runs, and whether Telegram
# is genuinely left alone.
# ===========================================================================
val_scenario "validate #1019: GitHub mention guard rewrites, and spares Telegram"

GM_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/claudlobby-validate-gm.XXXXXX")"
mkdir -p "$GM_ROOT/runtime/_host"
printf 'worker-1\nworker-2\nworker-3\nworker-4\n' > "$GM_ROOT/runtime/_host/bot-handles"

gm_run() {  # gm_run <payload-json> -> stdout of the hook
    GH_MENTION_HANDLES_FILE="$GM_ROOT/runtime/_host/bot-handles" \
    CLAUDLOBBY_ROOT="$GM_ROOT" bash "$LIB_DIR/gh-mention-guard.sh" <<<"$1" 2>/dev/null
}

# --- the exact shape that caused the incident ---
_gm=$(gm_run '{"tool_name":"Bash","tool_input":{"command":"gh pr comment 1018 --body \"thanks @worker-2\""}}')
printf '%s' "$_gm" | grep -q '"updatedInput"' && r=yes || r=no
harness_check "a real \`gh pr comment\` carrying @worker-2 is rewritten before it runs" "$r"
printf '%s' "$_gm" | grep -q '@worker-2' && r=no || r=yes
harness_check "  ...and the @ sigil is gone from the command GitHub would see" "$r"

# The Bash surface must NOT gain backticks: a comment body sits inside a
# double-quoted shell string, where a backtick is command substitution. The
# naive fix would turn a notification bug into arbitrary execution.
printf '%s' "$_gm" | grep -q '`' && r=no || r=yes
harness_check "  ...with NO backticks injected into the shell command (would be command substitution)" "$r"

# --- MCP writers, the half a Bash-only hook would miss entirely ---
_gm=$(gm_run '{"tool_name":"mcp__github__add_issue_comment","tool_input":{"owner":"o","repo":"r","body":"@worker-2 and @worker-1 found it"}}')
printf '%s' "$_gm" | grep -q '`worker-2`' && r=yes || r=no
harness_check "an mcp__github__* body is rewritten too (backticks are safe in JSON)" "$r"
printf '%s' "$_gm" | grep -q '@worker-2' && r=no || r=yes
harness_check "  ...no @mention survives in the MCP payload" "$r"
# #3399, 1a: the App's own server is named github-app, and the guard once
# matched only mcp__github__, so its posts went out untouched.
_gm=$(gm_run '{"tool_name":"mcp__github-app__add_issue_comment","tool_input":{"owner":"o","repo":"r","body":"@worker-2 found it"}}')
printf '%s' "$_gm" | grep -q '`worker-2`' && r=yes || r=no
harness_check "the App's mcp__github-app__* body is rewritten too" "$r"
_gm=$(gm_run '{"tool_name":"Bash","tool_input":{"command":"echo \"mcp__github-app__x\"; gh pr comment 1 --body \"thanks @worker-2\""}}')
printf '%s' "$_gm" | grep -q 'thanks worker-2' && r=yes || r=no
harness_check "  ...and a Bash gh write whose text names a GitHub server is still rewritten as Bash" "$r"

# --- what must NOT be touched ---
[ -z "$(gm_run '{"tool_name":"Bash","tool_input":{"command":"tg-post.sh \"done @worker-3\""}}')" ] && r=yes || r=no
harness_check "TELEGRAM is untouched — tagging there is correct and load-bearing" "$r"
[ -z "$(gm_run '{"tool_name":"mcp__plugin_telegram_telegram__reply","tool_input":{"chat_id":"1","text":"@worker-3 done"}}')" ] && r=yes || r=no
harness_check "  ...including the Telegram MCP tool" "$r"
# POLICY CHANGE, deliberate: the merged denylist guard let any non-bot handle
# through, so this asserted @chrisrogers37 was untouched. Under the inversion
# nothing notifies unless DECLARED — which is the whole point, since Botfather,
# latest and 216 were all non-bot handles that emailed real people. The
# declared-handle case is asserted below, once an allowlist exists.
[ -n "$(gm_run '{"tool_name":"Bash","tool_input":{"command":"gh pr comment 1 --body \"cc @chrisrogers37\""}}')" ] && r=yes || r=no
harness_check "an UNDECLARED handle is rewritten (default-deny; was allowed pre-inversion)" "$r"
[ -z "$(gm_run '{"tool_name":"Bash","tool_input":{"command":"gh pr view 1018 --json body"}}')" ] && r=yes || r=no
harness_check "a gh READ is not rewritten (only writes can notify)" "$r"

# --- fails open, loudly, rather than blocking every GitHub write ---
_gm=$(GH_MENTION_HANDLES_FILE=/nonexistent CLAUDLOBBY_ROOT="$GM_ROOT" \
    bash "$LIB_DIR/gh-mention-guard.sh" <<<'{"tool_name":"Bash","tool_input":{"command":"gh pr comment 1 -b \"@worker-2\""}}' 2>/dev/null; echo "rc=$?")
printf '%s' "$_gm" | grep -q 'rc=0' && r=yes || r=no
harness_check "a missing handle manifest FAILS OPEN (never blocks the whole fleet from GitHub)" "$r"

# --- the inversion: the three real accounts the denylist guard misses --------
# Botfather, latest and 216 are actual GitHub users we notified. None is a fleet
# bot, so none would ever appear on the composed bot-handle list.
printf 'chrisrogers37\n' > "$GM_ROOT/runtime/_host/mention-allowlist"
gm_inv() {
    GH_MENTION_HANDLES_FILE="$GM_ROOT/runtime/_host/bot-handles" \
    GH_MENTION_ALLOWLIST_FILE="$GM_ROOT/runtime/_host/mention-allowlist" \
    CLAUDLOBBY_ROOT="$GM_ROOT" bash "$LIB_DIR/gh-mention-guard.sh" <<<"$1" 2>/dev/null
}

_inv=$(gm_inv '{"tool_name":"mcp__github__add_issue_comment","tool_input":{"body":"see @Botfather @latest @216"}}')
for h in Botfather latest 216; do
    printf '%s' "$_inv" | grep -q "\`$h\`" && r=yes || r=no
    harness_check "  INVERSION: @$h (a real account, not a bot) is rewritten" "$r"
done
printf '%s' "$_inv" | grep -q '@Botfather\|@latest\|@216' && r=no || r=yes
harness_check "  ...and no @ survives for any of the three" "$r"

_inv=$(gm_inv '{"tool_name":"mcp__github__add_issue_comment","tool_input":{"body":"cc @chrisrogers37"}}')
[ -z "$_inv" ] && r=yes || r=no
harness_check "  a DECLARED handle is left alone (the allowlist works)" "$r"

# Fail-toward-rewriting, driven through the composed hook rather than the module.
_inv=$(gm_inv '{"tool_name":"mcp__github__add_issue_comment","tool_input":{"body":"a\n```\n@worker-2 after an UNCLOSED fence"}}')
printf '%s' "$_inv" | grep -q 'worker-2' && r=yes || r=no
harness_check "  INVARIANT: an unclosed fence does NOT protect a mention" "$r"

_inv=$(gm_inv '{"tool_name":"mcp__github__add_issue_comment","tool_input":{"body":"x\n```\n@worker-2 in a closed fence\n```\ny"}}')
[ -z "$_inv" ] && r=yes || r=no
harness_check "  ...but a CLOSED fence is respected (GitHub does not linkify it)" "$r"

# --- by-reference content: the bypass #1019 exposed ----------------------------
# gh can take the body from a FILE, so the hook sees only a filename and the
# command carries no mention at all. #1019 — the issue filed ABOUT us spamming
# a stranger — was itself filed this way and re-notified her.
GM_CLEAN="$GM_ROOT/clean.md"; printf 'an ordinary body\nno mentions\n' > "$GM_CLEAN"
GM_DIRTY="$GM_ROOT/dirty.md"; printf 'intro\nthanks worker-2 and @latest\n' > "$GM_DIRTY"
# An ALLOW is empty output, not JSON — jq on empty stdin prints nothing, so the
# empty case must be named here rather than left to a jq default that never runs.
_dec() {
    local o; o="$(gm_inv "$1")"
    [ -z "$o" ] && { printf 'none'; return; }
    printf '%s' "$o" | jq -r '.hookSpecificOutput.permissionDecision // "rewrite"' 2>/dev/null
}

[ "$(_dec '{"tool_name":"Bash","tool_input":{"command":"gh issue comment 1 --body-file '"$GM_CLEAN"'"}}')" = none ] && r=yes || r=no
harness_check "  BY-REF: a body FILE with no mention passes untouched (common path costs nothing)" "$r"

for _shape in "--body-file $GM_DIRTY" "--body-file=$GM_DIRTY" "--notes-file $GM_DIRTY"; do
    [ "$(_dec '{"tool_name":"Bash","tool_input":{"command":"gh issue comment 1 '"$_shape"'"}}')" = deny ] && r=yes || r=no
    harness_check "  BY-REF: a body FILE with a mention is REFUSED ($_shape)" "$r"
done

[ "$(_dec '{"tool_name":"Bash","tool_input":{"command":"cat x | gh issue comment 1 --body-file -"}}')" = deny ] && r=yes || r=no
harness_check "  BY-REF: STDIN is refused — unreadable, so unverifiable" "$r"

# The whole reason this refuses rather than rewrites: the file is the author's.
grep -q 'worker-2' "$GM_DIRTY" && r=yes || r=no
harness_check "  BY-REF: the refused file is NOT modified on disk (it is the author's)" "$r"

# --- gh api --input: the review and comment POSTs the same-identity protocol
# teaches (#1537). The request body is JSON, read with each string decoded, so a
# handle at a body line's start (`\n@name` in the raw text) counts too. A body
# the hook cannot read before the post (stdin, a file this same command writes,
# a file that does not exist yet) is refused, never allowed unread.
GM_JDIRTY="$GM_ROOT/dirty.json"; jq -Rs '{event: "COMMENT", body: .}' "$GM_DIRTY" > "$GM_JDIRTY"
GM_JCLEAN="$GM_ROOT/clean.json"; jq -Rs '{event: "COMMENT", body: .}' "$GM_CLEAN" > "$GM_JCLEAN"
GM_JSTART="$GM_ROOT/linestart.json"
printf 'verdict\n@worker-2 please re-run\n' | jq -Rs '{event: "COMMENT", body: .}' > "$GM_JSTART"
for _shape in "-X POST repos/o/r/pulls/1/reviews --input $GM_JDIRTY" \
              "-X POST repos/o/r/issues/1/comments --input $GM_JDIRTY" \
              "-X POST repos/o/r/pulls/1/reviews --input=$GM_JDIRTY" \
              "-X POST repos/o/r/pulls/1/reviews --input $GM_JSTART" \
              "-X POST repos/o/r/pulls/1/reviews --input $GM_ROOT/missing.json"; do
    [ "$(_dec '{"tool_name":"Bash","tool_input":{"command":"gh api '"$_shape"'"}}')" = deny ] && r=yes || r=no
    harness_check "  BY-REF: gh api --input with a mention or unreadable is REFUSED ($_shape)" "$r"
done
[ "$(_dec '{"tool_name":"Bash","tool_input":{"command":"gh api -X POST repos/o/r/pulls/1/reviews --input '"$GM_JCLEAN"'"}}')" = none ] && r=yes || r=no
harness_check "  BY-REF: gh api --input with a clean body passes untouched" "$r"
[ "$(_dec '{"tool_name":"Bash","tool_input":{"command":"jq -Rs . x.md | gh api -X POST repos/o/r/issues/1/comments --input -"}}')" = deny ] && r=yes || r=no
harness_check "  BY-REF: gh api --input - (STDIN) is refused" "$r"
[ "$(_dec '{"tool_name":"Bash","tool_input":{"command":"jq -Rs . x.md > '"$GM_JCLEAN"'; gh api -X POST repos/o/r/pulls/1/reviews --input '"$GM_JCLEAN"'"}}')" = deny ] && r=yes || r=no
harness_check "  BY-REF: gh api --input of a file the same command writes is refused" "$r"
grep -q 'worker-2' "$GM_JDIRTY" && r=yes || r=no
harness_check "  BY-REF: the refused --input file is NOT modified on disk" "$r"

# --- a path the hook cannot pin to the file gh sends (#1537's review) ---------
# The hook runs BEFORE the command, in the Bash tool's current directory, so it
# reads a relative path from where the command STARTS. A `cd` earlier in the same
# command sends gh a different file, and with a clean twin where the hook runs a
# dirty body would pass. So the hook never guesses: --input reads a relative path
# only when gh is the whole command (the taught route), the body-file forms
# refuse one in a command that can change directory, and a path built when the
# command runs ($VAR, ~, a glob) is refused as such. An absolute path is read.
mkdir -p "$GM_ROOT/sub"
cp "$GM_JCLEAN" "$GM_ROOT/review.json"; cp "$GM_CLEAN" "$GM_ROOT/body.md"          # clean twins where the hook runs
cp "$GM_JDIRTY" "$GM_ROOT/sub/review.json"; cp "$GM_DIRTY" "$GM_ROOT/sub/body.md"  # what gh sends after `cd sub`
_payload() { jq -nc --arg c "$1" '{tool_name: "Bash", tool_input: {command: $c}}'; }
_dec_cmd() { ( cd "$GM_ROOT" && _dec "$(_payload "$1")" ); }  # the hook's cwd is the case dir, as live
_why_cmd() {
    ( cd "$GM_ROOT" && gm_inv "$(_payload "$1")" ) | jq -r '.hookSpecificOutput.permissionDecisionReason // empty' 2>/dev/null
}
_r='gh api -X POST repos/o/r/pulls/1/reviews'
[ "$(_dec_cmd "cd sub && $_r --input review.json")" = deny ] && r=yes || r=no
harness_check "  BY-REF: a relative --input after cd is REFUSED, though a clean twin sits where the hook runs" "$r"
_why_cmd "cd sub && $_r --input review.json" | grep -q 'absolute path' && r=yes || r=no
harness_check "  BY-REF: ...and the refusal names the route that works (an absolute path)" "$r"
[ "$(_dec_cmd "cd sub && gh pr comment 1 --body-file body.md")" = deny ] && r=yes || r=no
harness_check "  BY-REF: a relative --body-file after cd is REFUSED, though a clean twin sits where the hook runs" "$r"
for _c in "pushd sub && $_r --input review.json" "(cd sub && $_r --input review.json)" \
          "bash -c 'cd sub && $_r --input review.json'" "source env.sh && $_r --input review.json" \
          "env -C sub $_r --input review.json" "ls && $_r --input review.json" \
          "$_r --input review.json && cd sub"; do
    [ "$(_dec_cmd "$_c")" = deny ] && r=yes || r=no
    harness_check "  BY-REF: a relative --input where gh is not the whole command is REFUSED ($_c)" "$r"
done
[ "$(_dec_cmd "$_r --input review.json --jq .html_url")" = none ] && r=yes || r=no
harness_check "  BY-REF: the taught route, a relative --input with gh the whole command, is read (clean passes)" "$r"
[ "$(_dec_cmd "$(printf '%s \\\n  --input review.json' "$_r")")" = none ] && r=yes || r=no
harness_check "  BY-REF: ...also split over lines with a backslash" "$r"
# The writer test reads one line at a time, so `gh api … \` and its --input on the
# next line never met, and the post passed as a read. Its clean twin above
# cannot tell that from a read, so this is the check that can.
[ "$(_dec_cmd "$(printf '%s \\\n  --input sub/review.json' "$_r")")" = deny ] && r=yes || r=no
harness_check "  BY-REF: a dirty --input split over lines with a backslash is REFUSED (no longer read as a read)" "$r"
_gm=$(cd "$GM_ROOT" && gm_inv "$(_payload "$(printf 'gh api repos/o/r/issues/1/comments \\\n  -f body="thanks @worker-2"')")")
printf '%s' "$_gm" | grep -q '"updatedInput"' && ! printf '%s' "$_gm" | grep -q '@worker-2' && r=yes || r=no
harness_check "  a gh api body= split over lines with a backslash is rewritten, sigil gone" "$r"
[ "$(_dec_cmd "$_r --input sub/review.json")" = deny ] && r=yes || r=no
harness_check "  BY-REF: ...and a dirty one there is refused" "$r"
[ "$(_dec_cmd "cd sub && $_r --input $GM_JCLEAN")" = none ] && r=yes || r=no
harness_check "  BY-REF: an ABSOLUTE --input after cd is read (clean passes)" "$r"
[ "$(_dec_cmd "cd sub && $_r --input $GM_ROOT/sub/review.json")" = deny ] && r=yes || r=no
harness_check "  BY-REF: ...and a dirty absolute one is refused" "$r"
[ "$(_dec_cmd "ls && gh pr comment 1 --body-file body.md")" = none ] && r=yes || r=no
harness_check "  BY-REF: a relative --body-file in a command that cannot change directory is read (clean passes)" "$r"
for _p in '"$D/review.json"' '~/review.json' 'sub/revie*.json' '"$(ls sub/*.json)"'; do
    _why_cmd "$_r --input $_p" | grep -q 'built when the command runs' && r=yes || r=no
    harness_check "  BY-REF: an --input path built when the command runs is REFUSED as such ($_p)" "$r"
done
# A QUOTED body-file path was never scanned: the pattern could not start a path
# with a quote, so the commonest way to write one passed unread.
for _c in "gh issue comment 1 --body-file \"$GM_DIRTY\"" "gh issue comment 1 --body-file '$GM_DIRTY'" \
          "gh issue comment 1 --body-file=\"$GM_DIRTY\"" "gh api repos/o/r/issues/1/comments -F body=@\"$GM_DIRTY\""; do
    [ "$(_dec_cmd "$_c")" = deny ] && r=yes || r=no
    harness_check "  BY-REF: a QUOTED body-file path with a mention is REFUSED ($_c)" "$r"
done
[ "$(_dec_cmd "gh issue comment 1 --body-file \"$GM_CLEAN\"")" = none ] && r=yes || r=no
harness_check "  BY-REF: ...and a quoted clean one passes untouched" "$r"

rm -rf "$GM_ROOT"

# ===========================================================================
# #1009 — source currency across the framework, not just claudlobby.
#
# Composition cannot prove any of this. A unit test showing the script reads a
# second repo says nothing about whether the notice actually fires, whether the
# pull actually moves HEAD, or — the part that matters most — whether the
# guards actually STOP a pull on a tree somebody is working in. So this drives
# the REAL notify-behind.sh and update-siblings.sh against REAL git repos, and
# asserts on HEAD movement and emitted events.
#
# Fixture: throwaway repos with controlled remotes, an "org" that matches
# the fake claudlobby root, and one that does not.
# ===========================================================================
val_scenario "validate #1009: sibling currency — reports, pulls, and refuses to pull"

SC_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/claudlobby-validate-sc.XXXXXX")"
SC_FLEET="scfleet"
SC_BOT="scbot"
SC_DIR="$SC_ROOT/local/$SC_FLEET/runtime/bots/$SC_BOT"
mkdir -p "$SC_DIR/data" "$SC_ROOT/state" "$SC_ROOT/origins"

# sc_mkrepo <name> <org> — a bare upstream + a clone whose origin URL carries
# <org>. The URL stays a real forge-shaped string (that is what repo_remote_org
# parses) while url.<path>.insteadOf points the actual transport at the local
# bare repo — so discovery sees the org and git can still fetch. Rewriting the
# URL to the bare path instead would delete the very field under test.
sc_mkrepo() {
    local name="$1" org="$2" up="$SC_ROOT/origins/$1.git" work="$SC_ROOT/$1"
    local url="https://github.com/$org/$name.git"
    git init --quiet --bare "$up"
    git init --quiet "$work"
    git -C "$work" config user.email v@example.com
    git -C "$work" config user.name validate
    git -C "$work" config commit.gpgsign false
    git -C "$work" config "url.$up.insteadOf" "$url"
    echo v1 > "$work/f.txt"
    git -C "$work" add f.txt
    git -C "$work" commit --quiet -m c1
    git -C "$work" branch -M main
    git -C "$work" remote add origin "$url"
    git -C "$work" push --quiet origin main
    # Point the bare repo's HEAD at main, so a later clone of it checks out a
    # branch and origin/HEAD resolves — repo_default_branch reads exactly that.
    git -C "$up" symbolic-ref HEAD refs/heads/main
    git -C "$work" remote set-head origin -a >/dev/null 2>&1 || true
    git -C "$work" branch --quiet --set-upstream-to=origin/main main
    printf '%s' "$work"
}

# sc_advance <name> — add an upstream commit the clone is now behind by.
sc_advance() {
    local work="$SC_ROOT/$1" tmp="$SC_ROOT/.adv-$1"
    rm -rf "$tmp"
    git clone --quiet "$SC_ROOT/origins/$1.git" "$tmp" 2>/dev/null
    git -C "$tmp" config user.email v@example.com
    git -C "$tmp" config user.name validate
    git -C "$tmp" config commit.gpgsign false
    echo v2 >> "$tmp/f.txt"
    git -C "$tmp" add f.txt
    git -C "$tmp" commit --quiet -m c2
    git -C "$tmp" push --quiet origin main
    rm -rf "$tmp"
    git -C "$work" fetch --quiet origin 2>/dev/null || true
}

# The fake claudlobby root defines the org every sibling is matched against.
SC_HOME=$(sc_mkrepo "claudlobby" "testorg")
# The real checkout ignores host state; keep recording out of this synthetic
# source tree's dirty-work guard as well.
printf '\n/state/\n' >> "$SC_HOME/.git/info/exclude"
val_initialize_plane "$SC_HOME"
val_start_fixture_daemon "$SC_HOME"
SC_PLANE_SOCKET="$VAL_LAST_PLANE_SOCKET"
SC_SIB=$(sc_mkrepo "sibling" "testorg")     # framework — must be watched
SC_PROD=$(sc_mkrepo "productrepo" "otherorg") # product — must NOT be watched
SC_DIRTY=$(sc_mkrepo "dirtysib" "testorg")  # framework, but someone is mid-work

cat > "$SC_DIR/bot.conf" <<SCCONF
BOT_NAME=$SC_BOT
MANAGER_TMUX=
SCCONF

# ONE invocation path for both scripts. Only the pip layer is stubbed — the org
# match, the dedupe, the git top-level resolution, the guards and every git
# operation are the real code. $_SC_LOCS is what pip would have reported.
sc_run() {  # sc_run <script.sh> [args...]     ($_SC_LOCS = discovered locations)
    local script="$1"; shift
    CLAUDLOBBY_ROOT="$SC_HOME" PLANE_SOCKET="$SC_PLANE_SOCKET" \
    CLAUDLOBBY_FLEET="$SC_FLEET" \
    _SC_LOCS="$_SC_LOCS" \
    _SC_BOTS="$SC_ROOT/local/$SC_FLEET/runtime/bots" \
        bash -c '
            . "'"$LIB_DIR"'/lib-common.sh"
            _editable_project_locations() { printf "%s\n" "$_SC_LOCS"; }
            resolve_bots_dir() { printf "%s" "$_SC_BOTS"; }
            s="$1"; shift; . "$s" "$@"
        ' _ "$LIB_DIR/$script" "$@" >/dev/null 2>&1 || true
}

sc_discover() {
    CLAUDLOBBY_ROOT="$SC_HOME" PLANE_SOCKET="$SC_PLANE_SOCKET" _SC_LOCS="$_SC_LOCS" bash -c '
        . "'"$LIB_DIR"'/lib-common.sh"
        _editable_project_locations() { printf "%s\n" "$_SC_LOCS"; }
        discover_framework_checkouts' 2>/dev/null
}

# Host jobs run with no bot context, so emit_fleet_event anchors the receipt
# on the FLEET (bot "fleet") — the plane's twin of the old state/events file.
# The fleet comes from CLAUDLOBBY_FLEET (the timer units' carrier; sc_run
# plays the unit) — a host job run with no fleet in its environment records
# NOTHING on the plane, which is the R1 door's own gap, reported not hidden.
# Each phase reads only the events landed since its cursor (sc_reset), where
# the file used to be emptied.
SC_SINCE=""
sc_events() { val_events "$SC_HOME" "$SC_FLEET" fleet "" "$SC_SINCE"; }
sc_reset() { sleep 1; SC_SINCE="$(date -u +%Y-%m-%dT%H:%M:%SZ)"; sleep 1; }
sc_head() { git -C "$1" rev-parse HEAD; }

# --- Discovery: the org test picks framework and drops product ---
_SC_LOCS="$SC_SIB
$SC_PROD
$SC_DIRTY"
sc_watched=$(sc_discover)
printf '%s\n' "$sc_watched" | grep -qx "$SC_SIB" && r=yes || r=no
harness_check "discovery watches a same-org sibling (no path was configured)" "$r"
printf '%s\n' "$sc_watched" | grep -qx "$SC_PROD" && r=no || r=yes
harness_check "discovery EXCLUDES an other-org product repo (bots install those too)" "$r"
[ "$(printf '%s\n' "$sc_watched" | grep -cx "$SC_HOME")" = 1 ] && r=yes || r=no
harness_check "claudlobby appears exactly once (it is itself an editable install)" "$r"

# --- notify-behind: reports, and still never pulls ---
sc_advance sibling
sib_before=$(sc_head "$SC_SIB")
sc_run notify-behind.sh
sc_events | grep -q '"type":"source_behind"' && r=yes || r=no
harness_check "notify-behind emits source_behind for a stale SIBLING" "$r"
[ "$(sc_head "$SC_SIB")" = "$sib_before" ] && r=yes || r=no
harness_check "notify-behind moved nothing — the reporter is still notice-only" "$r"

# --- update-siblings: the guards, before the pull ---
echo "uncommitted" >> "$SC_DIRTY/f.txt"
sc_advance dirtysib
dirty_before=$(sc_head "$SC_DIRTY")

# A local unpushed commit is the other "somebody is mid-work" shape.
SC_AHEAD=$(sc_mkrepo "aheadsib" "testorg")
sc_advance aheadsib
git -C "$SC_AHEAD" config user.email v@example.com
git -C "$SC_AHEAD" config user.name validate
echo local > "$SC_AHEAD/local.txt"
git -C "$SC_AHEAD" add local.txt
git -C "$SC_AHEAD" commit --quiet -m "local work"
ahead_before=$(sc_head "$SC_AHEAD")

sc_reset
_SC_LOCS="$SC_SIB
$SC_PROD
$SC_DIRTY
$SC_AHEAD"
sc_run update-siblings.sh --dry-run
[ "$(sc_head "$SC_SIB")" = "$sib_before" ] && r=yes || r=no
harness_check "--dry-run moves nothing" "$r"

sc_reset
sc_run update-siblings.sh

# HEAD-did-not-move is NOT sufficient here and asserting only that is a trap:
# `git merge --ff-only` refuses a dirty tree by itself, so those assertions pass
# with repo_pull_blocker deleted. Verified by neutering it — all 17 stayed
# green. The discriminator is WHICH event fired: sibling_update_blocked naming
# the human reason (the guard refused, before touching git) versus
# sibling_update_failed (git was asked and would not).
[ "$(sc_head "$SC_DIRTY")" = "$dirty_before" ] && r=yes || r=no
harness_check "GUARD: a DIRTY working tree is not pulled (somebody is mid-work)" "$r"
sc_events | grep '"type":"sibling_update_blocked"' | grep -q 'dirty working tree' && r=yes || r=no
harness_check "  ...refused BY THE GUARD, naming the reason — not merely refused by git" "$r"
[ "$(sc_head "$SC_AHEAD")" = "$ahead_before" ] && r=yes || r=no
harness_check "GUARD: a tree with unpushed local commits is not pulled" "$r"
sc_events | grep '"type":"sibling_update_blocked"' | grep -q 'local commits not pushed' && r=yes || r=no
harness_check "  ...also refused by the guard, naming the unpushed work" "$r"
sc_events | grep -q '"type":"sibling_update_failed"' && r=no || r=yes
harness_check "  ...and no git operation was even attempted on either (no sibling_update_failed)" "$r"
grep -q "uncommitted" "$SC_DIRTY/f.txt" && r=yes || r=no
harness_check "  ...and the uncommitted edit is still there, unstashed" "$r"

# --- update-siblings: the pull it IS supposed to do ---
[ "$(sc_head "$SC_SIB")" != "$sib_before" ] && r=yes || r=no
harness_check "a CLEAN stale sibling is fast-forwarded (the #1009 fix actually applies)" "$r"
sc_events | grep -q '"type":"sibling_updated"' && r=yes || r=no
harness_check "  ...and every movement emits sibling_updated (an invisible auto-update is #1009 inverted)" "$r"
# Give the product repo something a leak WOULD have pulled — without this its
# upstream never moves, so "HEAD is unchanged" holds whether or not discovery
# leaked it, and the assertion cannot fail.
sc_advance productrepo
[ "$(git -C "$SC_PROD" rev-list --count HEAD)" = 1 ] && r=yes || r=no
harness_check "the other-org product repo was never touched (its upstream HAD moved)" "$r"

# --- The release track: the exact shape #1009 was filed from -----------------
# A TAGGED sibling sitting on its newest release while main has moved on. This
# is Claudron on this host — v0.4.0 is the newest tag, and the two fixes that
# started all of this are on main only. The fixtures above are untagged, so
# without this the release-vs-main rule would ship unexercised.
SC_TAGGED=$(sc_mkrepo "taggedsib" "testorg")
git -C "$SC_TAGGED" tag v1.0.0
git -C "$SC_TAGGED" push --quiet origin v1.0.0
sc_advance taggedsib                 # main moves ahead of the tag
tagged_before=$(sc_head "$SC_TAGGED")

sc_reset
_SC_LOCS="$SC_TAGGED"
sc_run notify-behind.sh
sc_events | grep -q '"type":"source_release_gap"' && r=yes || r=no
harness_check "RELEASE GAP: on the newest tag with main ahead reports source_release_gap, not source_behind" "$r"
sc_events | grep -q '"type":"source_behind"' && r=no || r=yes
harness_check "  ...and does NOT tell the operator to pull unreleased code" "$r"

sc_reset
sc_run update-siblings.sh
[ "$(sc_head "$SC_TAGGED")" = "$tagged_before" ] && r=yes || r=no
harness_check "  ...and update-siblings leaves it alone (a dependency tracks releases, not dev)" "$r"

# Cutting a release is what makes it move — the remedy the notice names.
git -C "$SC_TAGGED" fetch --quiet origin
git -C "$SC_TAGGED" tag v1.1.0 "$(git -C "$SC_TAGGED" rev-parse origin/main)"
sc_reset
sc_run update-siblings.sh
[ "$(sc_head "$SC_TAGGED")" != "$tagged_before" ] && r=yes || r=no
harness_check "  ...and DOES fast-forward once a newer release is cut" "$r"


val_scenario "validate #892: an audit verb with no --enroll must not write"
# state/fleet-state.json is ONE host-shared file, while prune builds its keep-list
# from a SINGLE fleet manifest — so every bot outside the invoking fleet WAS
# undeclared by construction and was deleted on a perfect parse. That fired at
# least seven times in one day across three managers, on ordinary session-start
# hygiene, and none of them caught it: the verb is named, documented and flagged
# as report-only, and the output read as routine housekeeping.
#
# Two separate doors were closed. The write moved behind --enroll, so the AUDIT
# verb no longer writes at all; and prune is now SCOPED, so even the enrolled
# write removes only rows this fleet declared and still owns. The checks below
# cover both, because either alone leaves the incident reachable — an audit that
# cannot write is no help once someone legitimately runs --enroll.
#
# FLEET_STATE_PATH is set explicitly below rather than inherited. This harness
# overrides CLAUDLOBBY_ROOT at every call site but never FLEET_STATE_PATH, which
# fleet-state-update.sh PREFERS — so a bot running the harness writes its fixture
# rows into REAL host state. That leak is filed separately; this section must not
# depend on it being fixed, and must not contribute to it.
FS_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/claudlobby-validate-fs.XXXXXX")"
mkdir -p "$FS_ROOT/local/f-alpha/runtime/bots" "$FS_ROOT/local/f-beta/runtime/bots" "$FS_ROOT/state"
printf 'fleet:\n  name: f-alpha\n  manager: a1\n  bots:\n    a1:\n      expertise: [x]\n' > "$FS_ROOT/local/f-alpha/fleet.yaml"
printf 'fleet:\n  name: f-beta\n  manager: b1\n  bots:\n    b1:\n      expertise: [x]\n' > "$FS_ROOT/local/f-beta/fleet.yaml"
FS_STATE="$FS_ROOT/state/fleet-state.json"
# a1: declared by f-alpha. a0: f-alpha's DEPARTED bot, still stamped as hers --
# the only row a f-alpha prune may remove, and the witness that the write still
# happens. b1: f-beta's live bot, the row that must survive f-alpha entirely.
fs_seed() { printf '{"updated":"x","bots":{"a1":{"status":"idle","fleet":"f-alpha"},"a0":{"status":"idle","fleet":"f-alpha"},"b1":{"status":"working","fleet":"f-beta"}},"queue":[]}' > "$FS_STATE"; }
fs_reconcile() { CLAUDLOBBY_ROOT="$FS_ROOT" FLEET_STATE_PATH="$FS_STATE" "$LIB_DIR/reconcile-fleet.sh" "$@" 2>&1 || true; }

# The incident, reproduced: f-alpha audits, and f-beta must survive it.
fs_seed
fs_before="$(cat "$FS_STATE")"
fs_out="$(fs_reconcile f-alpha)"
[ "$(cat "$FS_STATE")" = "$fs_before" ] && r=yes || r=no
harness_check "AUDIT (no --enroll) writes NOTHING to host-shared fleet-state" "$r"
[ "$(printf '%s' "$fs_out" | grep -c 'WOULD prune')" -ge 1 ] && r=yes || r=no
harness_check "  ...but still REPORTS what would go (the audit keeps its signal)" "$r"
printf '%s' "$fs_out" | grep -q 'b1 — declared by another fleet' && r=yes || r=no
harness_check "  ...naming the OTHER fleet's row as one it will NOT touch" "$r"
printf '%s' "$fs_out" | grep -q 'host-declared bots have NO row' && r=yes || r=no
harness_check "  ...and what is MISSING, not merely what this run would remove" "$r"

# --enroll still applies it: the write moved behind the flag, it did not vanish.
fs_seed
fs_reconcile f-alpha --enroll >/dev/null
[ "$(jq -r '.bots | has("a0")' "$FS_STATE")" = "false" ] && r=yes || r=no
harness_check "--enroll DOES apply the prune (the write moved, it did not vanish)" "$r"
# This check previously WITNESSED the write by watching b1 -- a SIBLING fleet's
# row -- disappear. The intent was right and the witness was the harm itself, so
# a green harness certified the incident. It now witnesses f-alpha's own departed
# row, and asserts the sibling survives, which is the property that was missing.
[ "$(jq -r '.bots | has("b1")' "$FS_STATE")" = "true" ] && r=yes || r=no
harness_check "  ...while the OTHER fleet's live row SURVIVES it (#892 scoping)" "$r"
[ "$(jq -r '.bots.b1.status' "$FS_STATE")" = "working" ] && r=yes || r=no
harness_check "  ...unmodified, not merely present" "$r"
[ "$(jq -r '.updated' "$FS_STATE")" != "x" ] && r=yes || r=no
harness_check "  ...and stamps .updated, like the delete and update arms" "$r"

# Zero extraction is the guard the wipe needed: an empty keep-set matches no key.
printf 'fleet:\n  name: f-alpha\n  manager: a1\n  bots:  # my bots\n    a1:\n      expertise: [x]\n' > "$FS_ROOT/local/f-alpha/drift.yaml"
fs_seed
fs_before="$(cat "$FS_STATE")"
CLAUDLOBBY_ROOT="$FS_ROOT" FLEET_STATE_PATH="$FS_STATE" \
    "$LIB_DIR/fleet-state-update.sh" prune "$FS_ROOT/local/f-alpha/drift.yaml" >/dev/null 2>&1 && r=no || r=yes
harness_check "zero-extraction (PyYAML-valid trailing comment) REFUSES, nonzero" "$r"
[ "$(cat "$FS_STATE")" = "$fs_before" ] && r=yes || r=no
harness_check "  ...and touched no rows (an empty keep-set would delete every one)" "$r"

rm -rf "$FS_ROOT"

# === Scenario 12: GitHub App git routing — real helper through the composed gitconfig (#1273 S9) ===
# The pytest battery stubs the helper; THIS is where the real one runs: a real
# openssl-signed JWT through the real composed routing, only curl faked. Seeds
# a throwaway export root, composes a github_app bot with the REAL compositor,
# and drives real git credential fill against the real claudlobby/_runtime_scripts/ helper.
GA_ROOT="$(mktemp -d /tmp/ga-harness.XXXXXX)"
GA_BIN="$GA_ROOT/bin"; mkdir -p "$GA_BIN" "$GA_ROOT/lib" "$GA_ROOT/home"
cp "$LIB_DIR/git-credential-github-app" "$LIB_DIR/mint-github-token.sh" "$LIB_DIR/lib-common.sh" "$LIB_DIR/supervisor.sh" "$GA_ROOT/lib/"
openssl genrsa -out "$GA_ROOT/app-key.pem" 2048 2>/dev/null
cat > "$GA_BIN/curl" <<'GACURL'
#!/bin/bash
out=""; prev=""
for a in "$@"; do [ "$prev" = "-o" ] && out="$a"; prev="$a"; done
printf '{"token":"ghs_HARNESSMINT"}' > "$out"
printf '201'
GACURL
chmod 755 "$GA_BIN/curl"
printf '[user]\n\temail = operator@example.com\n' > "$GA_ROOT/home/.gitconfig"

# Compose the gitconfig with the REAL compositor against this root.
GA_CFG="$GA_ROOT/composed.gitconfig"
# Select the test CLI's interpreter and inject this source harness's assets.
# Only the native helper is copied into this scenario's private stub directory.
HOME="$GA_ROOT/home" "$VAL_PY" -I -B - "$VAL_REPO" "$GA_ROOT" "$GA_CFG" <<'GAPY' 2>"$GA_ROOT/compose.err" || sed "s/^/  compose: /" "$GA_ROOT/compose.err" >&2
import sys
sys.path.insert(0, sys.argv[1])
from dataclasses import replace
from pathlib import Path
from claudlobby.composer import compose_bot_gitconfig
from claudlobby.config import BotConfig, GithubAppConfig
from claudlobby.paths import Paths
from tests.package_fixtures import source_package
root = Path(sys.argv[2])
bot = BotConfig(bot_id="ga", name="ga", expertise=["eng"],
                github_app=GithubAppConfig(slug="harness-app", bot_user_id=77))
package = replace(source_package(), native=root / "lib")
Path(sys.argv[3]).write_text(compose_bot_gitconfig(
    bot, Paths(root=root, fleet_dir=root, package=package)))
GAPY

# The git-isolation contract lives ONCE (ga_env_base); the App-credentialed
# variant layers on top. A drifted second copy weakens an assertion silently.
ga_env_base() {
    local xdg="$1"; shift
    env -i PATH="$GA_BIN:/usr/bin:/bin" HOME="$GA_ROOT/home" \
        GIT_CONFIG_GLOBAL="$GA_CFG" GIT_CONFIG_SYSTEM=/dev/null GIT_TERMINAL_PROMPT=0 \
        XDG_CACHE_HOME="$GA_ROOT/$xdg" CLAUDLOBBY_ROOT="$GA_ROOT" "$@"
}
ga_env() {
    ga_env_base xdg GITHUB_APP_ID=999001 GITHUB_APP_INSTALLATION_ID=555002 \
        GITHUB_APP_PRIVATE_KEY_PATH="$GA_ROOT/app-key.pem" "$@"
}

grep -q "harness-app\[bot\]" "$GA_CFG" && r=yes || r=no
harness_check "app gitconfig composes with the App identity" "$r"

ga_fill="$(printf 'protocol=https\nhost=github.com\npath=AnyOrg/x.git\n\n' | ga_env git credential fill 2>/dev/null | grep '^password=' || true)"
[ "$ga_fill" = "password=ghs_HARNESSMINT" ] && r=yes || r=no
harness_check "real git fill mints a real openssl-signed token via the REAL helper" "$r"

grep -q 'ghs_' "$GA_ROOT/composed.gitconfig" && r=no || r=yes
harness_check "  ...and the composed file itself carries no token" "$r"

printf 'protocol=https\nhost=github.com\npath=AnyOrg/x.git\nusername=x-access-token\npassword=ghs_HARNESSMINT\n\n' | ga_env git credential approve 2>/dev/null
rm -f "$GA_BIN/curl"
ga_fill2="$(printf 'protocol=https\nhost=github.com\npath=AnyOrg/x.git\n\n' | ga_env git credential fill 2>/dev/null | grep '^password=' || true)"
[ "$ga_fill2" = "password=ghs_HARNESSMINT" ] && r=yes || r=no
harness_check "cache answers after approve with NO curl on the host (mint amortized)" "$r"
ga_env git credential-cache exit 2>/dev/null || true

# D9/quit=1: unset the app env + config -> the helper must stop the chain loudly.
ga_fail="$(printf 'protocol=https\nhost=github.com\npath=Other/y.git\n\n' | ga_env_base xdg2 git credential fill 2>&1)" && r=no || r=yes
harness_check "unconfigured helper stops git LOUDLY (quit=1), no silent fall-through" "$r"
printf '%s' "$ga_fail" | grep -q 'password=' && r=no || r=yes
harness_check "  ...and no credential of any identity was served" "$r"

rm -rf "$GA_ROOT"

# =============================================================================
# Chunk N — THE TARGET BEHAVIOR SHIPS ON. A fleet that declares NOTHING must
# compose the whole reaction loop enrolled, and the one off switch a fleet is
# expected to use must actually REACH the door and be LOUD when it fires.
#
# Composition is unit-tested; this leg exists because the two halves that
# matter are not composition. A timer runs in a CLOSED env, so "the .env says
# 0" and "the unit carries the 0" are different facts, and the second is the
# one production depends on. And the no-op has to be observable: the whole
# ruling is that a disabled reaction must never be silent, which is a property
# of the real script running with a real environment, not of a fixture.
# =============================================================================
SW_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/claudlobby-validate-sw.XXXXXX")"
SW_ROOT="$(cd "$SW_ROOT" && pwd -P)"
(cd "$SW_ROOT" && pwd -P) > "$SW_ROOT/.claudlobby-harness-root"
cat > "$SW_ROOT/fleet.yaml" <<'SWEOF'
fleet:
  name: sw-validate
  manager: m1
  service_prefix: com.swvalidate
  bots:
    m1:
      expertise: [orchestration]
SWEOF

sw_generate() {  # $1 = optional .env body ("" = no .env at all)
    rm -rf "$SW_ROOT/runtime" "$SW_ROOT/.env"
    [ -n "${1:-}" ] && printf '%s' "$1" > "$SW_ROOT/.env"
    # CI prepares the selected package's assets before this real CLI runs.
    # Mutable data must not provide package resources through source symlinks.
    ( cd "$SW_ROOT" && PLANE_EMIT_DISABLED=1 "$VAL_PY" "$VAL_REPO/harness/compose.py" --root "$SW_ROOT" ) \
        > "$SW_ROOT/gen.log" 2>&1 || true
}
SW_FT="$SW_ROOT/runtime/fleet/timers"
SW_HT="$SW_ROOT/runtime/_host/timers"

sw_generate ""
r=no; [ -f "$SW_FT/com.swvalidate.task-recheck.timer" ] \
    && ! grep -qxF "com.swvalidate.task-recheck" "$SW_FT/DORMANT" && r=yes
harness_check "chunk N a fleet declaring NOTHING enrols the re-check (the reaction the loop is for)" "$r"

r=yes
for _j in plane-expire plane-prune plane-host-probe; do
    [ -f "$SW_HT/claudlobby-$_j.timer" ] || r=no
done
harness_check "  ...and the host sweeps: expiry, retention, the host probe" "$r"

r=yes
for _s in plane-daemon plane-view; do
    [ -f "$SW_HT/claudlobby-$_s.service" ] || r=no
    [ -f "$SW_HT/claudlobby-$_s.plist" ] || r=no
done
harness_check "  ...and the resident services: the ingest daemon and the operator plane" "$r"

# The other half of the ruling: what STAYS off must be off for real. Before
# this chunk `enroll: false` on a host timer had no code effect at all, so the
# one job that mutates operator source enrolled on every host (#1385). The
# fold moved that gate one rung lower -- an unarmed host job composes NO unit,
# the same contract services already had -- because setup-system enrols every
# composed claudlobby-* unit it finds, so a manifest is a second mechanism
# that can only disagree with the first.
r=yes; ls "$SW_HT"/claudlobby-update-siblings.* >/dev/null 2>&1 && r=no
harness_check "  ...while update-siblings (mutates operator source) composes NO unit at all" "$r"
r=yes; [ -f "$SW_HT/DORMANT" ] && r=no
harness_check "  ...and no DORMANT manifest survives it (no list of units nobody composed)" "$r"
r=yes
for _s in plane-daemon plane-view; do
    [ -f "$SW_HT/claudlobby-$_s.service" ] || r=no
done
harness_check "  ...while the armed jobs beside it are untouched by the prune" "$r"

# --- the off switch: composed, carried, and LOUD ----------------------------
sw_generate 'TASK_RECHECK_ENABLED=0
'
r=no; grep -q "^Environment=TASK_RECHECK_ENABLED=0$" \
    "$SW_FT/com.swvalidate.task-recheck.service" && r=yes
harness_check "chunk N a fleet .env saying 0 REACHES the systemd unit (a timer sources no .env)" "$r"
r=no; grep -q "<string>0</string>" "$SW_FT/com.swvalidate.task-recheck.plist" \
    && grep -q "TASK_RECHECK_ENABLED" "$SW_FT/com.swvalidate.task-recheck.plist" && r=yes
harness_check "  ...and the launchd plist (both platforms, or half the estate is unreachable)" "$r"

# `set -e` is armed here, so capture the rc on the || side: a bare $? after a
# nonzero command aborts the whole harness and no summary line is ever printed.
_sw_rc=0
env CLAUDLOBBY_ROOT="$SW_ROOT" TASK_RECHECK_ENABLED=0 PATH="/usr/bin:/bin" \
    "$VAL_CLI" --root "$SW_ROOT" _task-recheck-tick sw-validate \
    > "$SW_ROOT/off.out" 2> "$SW_ROOT/off.err" || _sw_rc=$?
[ "$_sw_rc" -eq 0 ] && r=yes || r=no
harness_check "  ...the launcher no-ops CLEANLY with it (a timer must not go red for being off)" "$r"
# The private timer entrypoint names the off switch and says what was skipped.
r=yes
for _p in "task-recheck: OFF here" "TASK_RECHECK_ENABLED=0" "no re-check will be sent"; do
    grep -q "$_p" "$SW_ROOT/off.out" || r=no
done
harness_check "  ...and LOUDLY (a silent skip reads exactly like a broken timer)" "$r"

# A tier that says nothing must leave the unit alone, so the launcher's own
# default is the ONE place the answer lives.
sw_generate ""
grep -q "TASK_RECHECK_ENABLED" "$SW_FT/com.swvalidate.task-recheck.service" && r=no || r=yes
harness_check "  ...while a silent tier stamps nothing (one default, not two)" "$r"

# --- the fold (F2): the SILENCER reaches every door the fleet runs ---------
# It reached `generate` and nothing else: a bot session sees no unexported
# tier assignment (start-bot.sh sources the tiers before `set -a`) and a timer
# unit sources no .env at all, so a fleet that "silenced the plane" kept both
# recording. An off switch that reaches one of its doors is not an off switch.
sw_generate 'PLANE_EMIT_DISABLED=1
'
r=no; grep -q "^Environment=PLANE_EMIT_DISABLED=1$" \
    "$SW_FT/com.swvalidate.task-recheck.service" && r=yes
harness_check "chunk N fold a fleet .env silencer REACHES the timer unit (not just generate)" "$r"
r=no; grep -q "^export PLANE_EMIT_DISABLED=1$" \
    "$SW_ROOT/runtime/bots/m1/bot.conf" && r=yes
harness_check "  ...and the bot session, through bot.conf (a tier alone never does)" "$r"
sw_generate ""
r=yes; grep -q "PLANE_EMIT_DISABLED" "$SW_ROOT/runtime/bots/m1/bot.conf" && r=no
harness_check "  ...and a fleet that says nothing carries nothing (the door owns its default)" "$r"

# And the surface the ruling actually asks for: the switches are NAMED where
# the operator looks, with the line that flips them.
# This scenario has its own fleet. Do not inherit the main harness fleet's
# generated selector when asking about this scratch host's declarations.
SW_CLI="$("$VAL_PY" "$VAL_REPO/harness/compose.py" --root "$SW_ROOT" --fleet sw-validate --prepare-runtime)"
env -u FLEET_NAME -u CLAUDLOBBY_FLEET CLAUDLOBBY_ROOT="$SW_ROOT" "$SW_CLI" --root "$SW_ROOT" host doctor --switches \
    > "$SW_ROOT/sw.txt" 2>&1 || true
r=yes
for _k in update-siblings claudna-harvest code-audit-sweep; do
    grep -q "$_k" "$SW_ROOT/sw.txt" || r=no
done
harness_check "chunk N doctor --switches names every opt-in that ships OFF" "$r"
grep -q "bots.<bot>.claudna.harvest: true" "$SW_ROOT/sw.txt" && r=yes || r=no
harness_check "  ...each with the one line that arms it" "$r"

# --- #2654: a fleet whose alerts reach only the manager's pane is WARNED ----
# The fleet declares no fleet_pulse pair. With Telegram set up for m1 (the
# documented token_env) and no chat id, `fleet notify` and a failed job alert
# its pane only, and generate says so. Chunk N's own fleet sets up no Telegram,
# though m1 takes the channel by default, and with a fleet chat the alerts go
# to the manager's own chat: generate is silent for both. Each check for an
# absence stands on a compose shown to have run.
sw_generate ""
r=no; [ -f "$SW_ROOT/runtime/bots/m1/bot.conf" ] && r=yes
harness_check "#2654 the fleet with no Telegram set up composed" "$r"
r=yes; grep -qF '[alert-pane-only]' "$SW_ROOT/gen.log" && r=no
harness_check "  ...and generate does not warn about its alert target" "$r"
cat > "$SW_ROOT/fleet.yaml" <<'SWEOF'
fleet:
  name: sw-validate
  manager: m1
  service_prefix: com.swvalidate
  bots:
    m1:
      expertise: [orchestration]
      telegram:
        token_env: TELEGRAM_BOT_TOKEN
SWEOF
sw_generate ""
r=no; [ -f "$SW_ROOT/runtime/bots/m1/bot.conf" ] && r=yes
harness_check "#2654 the fleet with Telegram set up and no chat composed" "$r"
r=no; grep -qF '[alert-pane-only]' "$SW_ROOT/gen.log" && r=yes
harness_check "  ...and generate warns that its alerts reach the manager's pane only" "$r"
cat > "$SW_ROOT/fleet.yaml" <<'SWEOF'
fleet:
  name: sw-validate
  manager: m1
  service_prefix: com.swvalidate
  telegram_group_chat_id: "-1001234567890"
  bots:
    m1:
      expertise: [orchestration]
      telegram:
        token_env: TELEGRAM_BOT_TOKEN
SWEOF
sw_generate ""
r=no; [ -f "$SW_ROOT/runtime/bots/m1/bot.conf" ] && r=yes
harness_check "#2654 the same fleet composed with a fleet chat" "$r"
r=yes; grep -qF '[alert-pane-only]' "$SW_ROOT/gen.log" && r=no
harness_check "  ...and generate is silent: its alerts go to the manager's own chat" "$r"

rm -rf "$SW_ROOT"

# =============================================================================
# PR-B T9 — the Plane shim and daemon on a private root. Drive the shim
# directly; dispatch-task.sh is retired and cannot serve as its harness.
# =============================================================================
PL_REPO="$VAL_REPO"
PL_CLI="$VAL_CLI"
if false; then
    :
else
    PL_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/vbcplane.XXXXXX")"
    val_initialize_plane "$PL_ROOT"
    PL_SOCKDIR="$(mktemp -d /tmp/vbcpl.XXXXXX 2>/dev/null || mktemp -d)"
    PL_SOCK="$PL_SOCKDIR/s"
    PL_LIB="$PL_ROOT/lib"
    mkdir -p "$PL_LIB"
    for _f in plane-emit.sh plane-socket-client.py lib-common.sh supervisor.sh cli-context.sh; do
        ln -s "$PL_REPO/claudlobby/_runtime_scripts/$_f" "$PL_LIB/$_f"
    done

    "$PL_CLI" --root "$PL_ROOT" plane serve --socket "$PL_SOCK" \
        > "$PL_ROOT/daemon.log" 2>&1 &
    PL_DPID=$!
    _pl_i=0
    while [ "$_pl_i" -lt 100 ] && [ ! -S "$PL_SOCK" ]; do sleep 0.1; _pl_i=$((_pl_i + 1)); done
    [ -S "$PL_SOCK" ] && r=yes || r=no
    harness_check "plane daemon binds its socket on a temp root" "$r"

    _pl_emit() {  # $1 = extra env assignment, $2 = unique leg; stderr -> err
        printf '{"events":[{"event_type":"system","emitter":"validate-bot-change","fleet":"vbc-fleet","payload":{"event":"daemon_started","data":{"leg":"%s"}}}]}' "$2" \
            | env CLAUDLOBBY_ROOT="$PL_ROOT" PLANE_SOCKET="$PL_SOCK" \
                PLANE_EMIT_CLI="$PL_CLI" PLANE_EMIT_CLASS=door FLEET_NAME=vbc-fleet BOT_ID=vbc PATH="/usr/bin:/bin" $1 \
                bash "$PL_LIB/plane-emit.sh" 2> "$PL_ROOT/err"
    }
    _pl_count() { val_sql "$PL_ROOT" "SELECT COUNT(*) FROM events WHERE event='daemon_started' AND emitter='validate-bot-change'"; }
    _pl_start_count() { val_sql "$PL_ROOT" "SELECT COUNT(*) FROM events WHERE event='daemon_started' AND emitter!='validate-bot-change'"; }
    _pl_wait_count() {  # $1 = expected minimum; the older val_poll stops at any positive count
        local _want="$1" _seen=0 _n=0
        while [ "$_n" -lt 100 ]; do
            _seen=$(_pl_count)
            [ "${_seen:-0}" -ge "$_want" ] && { printf '%s\n' "$_seen"; return 0; }
            sleep 0.2
            _n=$((_n + 1))
        done
        printf '%s\n' "$_seen"
    }
    # Binding the socket precedes the daemon's own start receipt. Wait for that
    # positive control, then count each shim emission relative to it.
    _pl_started=$(val_poll 100 0.1 _pl_start_count)
    [ "${_pl_started:-0}" -ge 1 ] && r=yes || r=no
    harness_check "the daemon's own start row landed before shim emissions" "$r"
    PL_BASE=$(_pl_count)

    _pl_emit "" "socket" >/dev/null && r=yes || r=no
    harness_check "Plane shim records with daemon up and no flag" "$r"
    [ "$(_pl_count)" = "$((PL_BASE + 1))" ] && r=yes || r=no
    harness_check "the event row LANDED (real db, real shim)" "$r"
    grep -q 'batch STAGED' "$PL_ROOT/err" && r=no || r=yes
    harness_check "  ...through the socket (no pending-stage disclosure)" "$r"

    kill "$PL_DPID" 2>/dev/null || true; wait "$PL_DPID" 2>/dev/null || true
    # Clear a possible earlier arm so this leg tests a fresh socket miss.
    rm -f "$PL_ROOT/state/plane/.socket-wedged"
    _pl_rc=0
    _pl_emit "PLANE_EMIT_ENABLED=0" "down" >/dev/null || _pl_rc=$?
    [ "$_pl_rc" = 6 ] && r=yes || r=no
    harness_check "Plane shim stages with daemon down (legacy flag ignored)" "$r"
    [ "$(_pl_count)" = "$((PL_BASE + 1))" ] && r=yes || r=no
    harness_check "the raw staged event is NOT yet a committed row" "$r"
    ls "$PL_ROOT/state/plane/staged/"*.batch >/dev/null 2>&1 && r=yes || r=no
    harness_check "  ...and a durable raw batch awaits daemon replay" "$r"
    grep -q 'batch STAGED' "$PL_ROOT/err" && r=yes || r=no
    harness_check "  ...with pending status disclosed, not a false commit" "$r"
    tail -1 "$PL_ROOT/state/plane/.socket-arms" 2>/dev/null \
        | awk -F'\t' '$2 == "door" && $5 == "bot:vbc-fleet/vbc" && $6 == "unreachable" { ok = 1 } END { exit !ok }' \
        && r=yes || r=no
    harness_check "  ...and the arm log names who armed the marker: the door, the bot, a dead socket (#1693)" "$r"

    _pl_emit "PLANE_EMIT_DISABLED=1" "disabled" >/dev/null && r=yes || r=no
    harness_check "PLANE_EMIT_DISABLED shim returns successfully" "$r"
    [ "$(_pl_count)" = "$((PL_BASE + 1))" ] && r=yes || r=no
    harness_check "  ...and writes NOTHING" "$r"

    # A stale daemon refusal must also stage raw input for the selected replay owner.
    cat > "$PL_ROOT/stale-daemon.py" <<'PLPY'
import socket, sys
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(sys.argv[1]); srv.listen(8)
open(sys.argv[1] + ".ready", "w").close()
resp = (b'{"ok": false, "code": "downgrade", "error": "plane.db user_version'
        b'=999 is newer than this code (supports <=10)"}\n')
while True:
    c, _ = srv.accept()
    buf = b""
    while b"\n" not in buf:
        chunk = c.recv(65536)
        if not chunk:
            break
        buf += chunk
    c.sendall(resp); c.close()
PLPY
    rm -f "$PL_SOCK" "$PL_SOCK.ready" "$PL_ROOT/state/plane/.socket-wedged"
    python3 "$PL_ROOT/stale-daemon.py" "$PL_SOCK" >/dev/null 2>&1 &
    PL_STALE_PID=$!
    _pl_i=0
    while [ "$_pl_i" -lt 100 ] && [ ! -e "$PL_SOCK.ready" ]; do sleep 0.1; _pl_i=$((_pl_i + 1)); done
    _pl_before=$(_pl_count)
    _pl_rc=0
    _pl_emit "PLANE_WEDGE_COOLDOWN_S=0" "downgrade" >/dev/null || _pl_rc=$?
    [ "$_pl_rc" = 6 ] && r=yes || r=no
    harness_check "#1485 shim stages against a daemon that refuses [downgrade]" "$r"
    [ "$(_pl_count)" = "$_pl_before" ] && r=yes || r=no
    harness_check "  ...and does not claim the event committed" "$r"
    grep -q 'batch STAGED' "$PL_ROOT/err" && r=yes || r=no
    harness_check "  ...with pending status disclosed" "$r"
    grep -q "daemon code is older than its database" "$PL_ROOT/err" && r=yes || r=no
    harness_check "  ...naming the stale daemon rather than a dead socket" "$r"
    kill "$PL_STALE_PID" 2>/dev/null || true; wait "$PL_STALE_PID" 2>/dev/null || true
    PL_STALE_PID=""
    rm -f "$PL_SOCK" "$PL_SOCK.ready" "$PL_ROOT/state/plane/.socket-wedged"

    "$PL_CLI" --root "$PL_ROOT" plane serve --socket "$PL_SOCK" \
        >> "$PL_ROOT/daemon.log" 2>&1 &
    PL_DPID=$!
    _pl_replayed=$(_pl_wait_count "$((PL_BASE + 3))")
    [ "${_pl_replayed:-0}" = "$((PL_BASE + 3))" ] && r=yes || r=no
    harness_check "selected daemon replays both raw staged events through capture and ingest" "$r"
    ls "$PL_ROOT/state/plane/staged/"*.batch >/dev/null 2>&1 && r=no || r=yes
    harness_check "  ...and clears the staged queue only after replay" "$r"
    kill "$PL_DPID" 2>/dev/null || true; wait "$PL_DPID" 2>/dev/null || true
    rm -f "$PL_SOCK" "$PL_ROOT/state/plane/.socket-wedged"

    # -- #1693: the socket deadline follows the caller's class ---------------
    # A REAL daemon, stopped (SIGSTOP) while the shim's
    # emission waits on it: the late answer the Pi's SD card gives. The stall
    # starts before the door runs and ends 1.5 s after the door's socket
    # client appears, so the client has waited that long whatever load did to
    # the door's own start. With no knob the door keeps today's 1.0 s: it
    # misses, stages the raw batch, arms the marker, and the arm log names
    # it. With its class knob at 6 s it waits, and the socket records it
    # (6, not 4: the Pi's SD card has stalled past 3 s on its own).
    PL_ARMS="$PL_ROOT/state/plane/.socket-arms"
    "$PL_CLI" --root "$PL_ROOT" plane serve --socket "$PL_SOCK" \
        >> "$PL_ROOT/daemon.log" 2>&1 &
    PL_DPID=$!
    _pl_i=0
    while [ "$_pl_i" -lt 100 ] && [ ! -S "$PL_SOCK" ]; do sleep 0.1; _pl_i=$((_pl_i + 1)); done
    [ -S "$PL_SOCK" ] && r=yes || r=no
    harness_check "#1693 a fresh daemon binds for the stall legs" "$r"
    _pl_stalled() {  # $1 = extra env assignments, $2 = task text
        local _d _i=0
        rm -f "$PL_ROOT/state/plane/.socket-wedged"
        kill -STOP "$PL_DPID" 2>/dev/null || true
        _pl_emit "$1" "$2" >/dev/null &
        _d=$!
        while [ "$_i" -lt 200 ] && ! pgrep -f "plane-socket-client.py --socket $PL_SOCK" >/dev/null 2>&1; do
            sleep 0.05; _i=$((_i + 1))
        done
        sleep 1.5
        kill -CONT "$PL_DPID" 2>/dev/null || true
        wait "$_d"
    }
    _pl_arms() { if [ -f "$PL_ARMS" ]; then wc -l < "$PL_ARMS" | tr -d ' '; else echo 0; fi; }

    _pl_before=$(_pl_count)
    _pl_rc=0
    _pl_stalled "" "leg five: a stalled daemon, no knob" || _pl_rc=$?
    [ "$_pl_rc" = 6 ] && r=yes || r=no
    harness_check "#1693 a 1.5 s daemon stall returns durable pending at the 1.0 s deadline" "$r"
    _pl_landed=$(_pl_wait_count "$((_pl_before + 1))")
    [ "${_pl_landed:-0}" = "$((_pl_before + 1))" ] && r=yes || r=no
    harness_check "  ...and its row LANDED once after the daemon resumed" "$r"
    grep -q 'batch STAGED' "$PL_ROOT/err" && r=yes || r=no
    harness_check "  ...with the pending result disclosed, never a false socket commit" "$r"
    [ -f "$PL_ROOT/state/plane/.socket-wedged" ] && r=yes || r=no
    harness_check "  ...and the miss ARMED the marker" "$r"
    tail -1 "$PL_ARMS" 2>/dev/null \
        | awk -F'\t' '$2 == "door" && $3 == "1.0" && $5 == "bot:vbc-fleet/vbc" && $6 == "timeout" { ok = 1 } END { exit !ok }' \
        && r=yes || r=no
    harness_check "  ...and the arm log names it: the door, 1.0 s, the bot, a timeout" "$r"

    _pl_before=$(_pl_count)
    _pl_arms_before=$(_pl_arms)
    _pl_stalled "PLANE_SOCKET_DEADLINE_DOOR_S=6" "leg six: a stalled daemon, door knob 6 s" && r=yes || r=no
    harness_check "#1693 with PLANE_SOCKET_DEADLINE_DOOR_S=6 the same emission succeeds" "$r"
    [ "$(_pl_count)" = "$((_pl_before + 1))" ] && r=yes || r=no
    harness_check "  ...and its row LANDED" "$r"
    grep -qE 'batch STAGED|wedge cooldown' "$PL_ROOT/err" && r=no || r=yes
    harness_check "  ...through the socket: it waited out the stall, no staging" "$r"
    [ -f "$PL_ROOT/state/plane/.socket-wedged" ] && r=no || r=yes
    harness_check "  ...and armed nothing" "$r"
    [ "$(_pl_arms)" = "$_pl_arms_before" ] && r=yes || r=no
    harness_check "  ...and wrote no arm record" "$r"

    # -- #1657: the daemon replays a stage killed before its rename ----------
    # What the 10 s reaper leaves when it kills a stage inside its fsync: a
    # finished one-event batch under its temp name. Past the orphan age the
    # daemon replays it; before this it read only *.batch and the event was
    # lost (21 on the Pi in two days).
    _pl_ev=$(plane_mint_id ev)
    _pl_orphan="$PL_ROOT/state/plane/staged/.$_pl_ev.tmp"
    mkdir -p "$PL_ROOT/state/plane/staged"
    printf '{"events": [{"event_id": "%s", "event_type": "communication", "emitter": "vbc-orphan", "fleet": "vbc-fleet", "payload": {"msg_id": "%s", "sender": "bot:vbc-fleet/vbc", "message_class": "notice", "body": "an orphaned stage", "privacy": "full"}}]}\n' \
        "$_pl_ev" "$(plane_mint_id msg)" > "$_pl_orphan"
    val_backdate "$_pl_orphan" 7200
    _pl_orph=$(val_poll 100 0.2 val_sql "$PL_ROOT" "SELECT COUNT(*) FROM communications WHERE event_id = '$_pl_ev'")
    [ "${_pl_orph:-0}" = "1" ] && r=yes || r=no
    harness_check "#1657 an orphaned stage two hours old is REPLAYED into the plane, not lost" "$r"
    [ -e "$_pl_orphan" ] && r=no || r=yes
    harness_check "  ...and its temp file is gone" "$r"

    kill -CONT "$PL_DPID" 2>/dev/null || true
    kill "$PL_DPID" 2>/dev/null || true; wait "$PL_DPID" 2>/dev/null || true
    PL_DPID=""
    rm -f "$PL_SOCK" "$PL_SOCK.ready" "$PL_ROOT/state/plane/.socket-wedged"

    # -- keepalive presence door (chunk: keepalive-as-a-door) ---------------
    # An ARMED keepalive tick against a stubbed-idle pane must record the
    # verdict as metric_samples (bot.heartbeat + bot.session_up) through the
    # real shim into the real db — the Observe step for presence recording.
    ln -s "$PL_REPO/claudlobby/_runtime_scripts/keepalive.sh" "$PL_LIB/keepalive.sh"
    ln -s "$LIB_DIR/runtime-admission.sh" "$PL_LIB/runtime-admission.sh"
    printf '#!/bin/bash\nexit 0\n' > "$PL_LIB/start-bot.sh"
    chmod +x "$PL_LIB/start-bot.sh"
    KAB="$PL_ROOT/bots/kbot"
    mkdir -p "$KAB/data"
    # BOT_SERVICE must be REAL: with FLEET_NAME set, tmux_socket_for_bot
    # refuses an empty service (the shared-server SPOF guard) and the tick
    # dies before any verdict — the stub tmux ignores socket args anyway
    printf 'BOT_NAME="kbot"\nFLEET_NAME="vbc-fleet"\nBOT_SERVICE="com.vbc.kbot"\n' \
        > "$KAB/bot.conf"
    printf '#!/bin/bash\ncase "$*" in *capture-pane*) printf ">\\n" ;; *) exit 0 ;; esac\n' \
        > "$PL_ROOT/ktmux"
    chmod +x "$PL_ROOT/ktmux"
    "$PL_CLI" --root "$PL_ROOT" plane serve --socket "$PL_SOCK" \
        >> "$PL_ROOT/daemon.log" 2>&1 &
    PL_DPID=$!
    _pl_i=0
    while [ "$_pl_i" -lt 100 ] && [ ! -S "$PL_SOCK" ]; do sleep 0.1; _pl_i=$((_pl_i + 1)); done
    env CLAUDLOBBY_ROOT="$PL_ROOT" TMUX_BIN="$PL_ROOT/ktmux" \
        PLANE_SOCKET="$PL_SOCK" PLANE_EMIT_CLI="$PL_CLI" \
        PATH="/usr/bin:/bin" \
        bash "$PL_LIB/keepalive.sh" "$KAB" >/dev/null 2>&1 || true
    # the emit is BACKGROUNDED (a wedged rung must never stall the
    # watchdog sweep) — poll briefly for the row instead of racing it.
    _ka_hb=$(val_poll 100 0.2 val_sql "$PL_ROOT" "SELECT COUNT(*) FROM metric_samples WHERE metric='bot.heartbeat'")
    [ "${_ka_hb:-0}" -ge 1 ] && r=yes || r=no
    harness_check "keepalive tick records the heartbeat sample (no flag needed: always-on)" "$r"
    ls "$KAB/data/events"/*.jsonl >/dev/null 2>&1 && r=no || r=yes
    harness_check "  ...and writes no keepalive-<day>.jsonl (the reader-less file is gone, F18 R1)" "$r"

    kill "$PL_DPID" 2>/dev/null || true; wait "$PL_DPID" 2>/dev/null || true
    PL_DPID=""
    rm -f "$PL_SOCK"

    PLANE_SOCKET="$PL_SOCK" "$PL_CLI" --root "$PL_ROOT" plane doctor > "$PL_ROOT/doctor.txt" 2>&1 && r=no || r=yes
    harness_check "doctor flags ATTENTION: daemon started historically, not serving" "$r"
    grep -q "not serving" "$PL_ROOT/doctor.txt" && r=yes || r=no
    harness_check "  ...naming the condition and the corrective command" "$r"

    # -- #1485: the REAL daemon exits for its supervisor to relaunch --------
    # Last in the leg: it leaves the db stamped at a version nothing supports,
    # so nothing after it could open the plane anyway.
    # The precondition is ASSERTED, never assumed (#1485 fold). Against a
    # locked db the stamp does not land: the daemon then starts HEALTHY and
    # the old bare `wait` blocked forever. A hang is the worst shape a harness
    # leg has - a check that cannot fail is not a check, and nothing
    # downstream ever prints the summary line. The stamp is a WRITE, which the
    # read door refuses by design, so it goes through stdlib sqlite3 on the
    # existing file (mode=rw never creates one), and a stamp that cannot land
    # refuses the precondition check with its reason.
    val_read "stamping user_version=999" python3 -S -E -c 'import sqlite3, sys
c = sqlite3.connect("file:%s?mode=rw" % sys.argv[1], uri=True, timeout=5)
c.execute("PRAGMA user_version = 999")
c.commit()' "$PL_ROOT/state/plane/plane.db"
    _pl_uv=$(val_sql "$PL_ROOT" "PRAGMA user_version")
    [ "$_pl_uv" = "999" ] && r=yes || r=no
    harness_check "#1485 the stale-db precondition landed (user_version=999)" "$r"
    if [ "$_pl_uv" = "999" ]; then
        "$PL_CLI" --root "$PL_ROOT" plane serve --socket "$PL_SOCK" \
            > "$PL_ROOT/stale.log" 2>&1 &
        PL_DPID=$!
        _pl_i=0
        while [ "$_pl_i" -lt 300 ] && kill -0 "$PL_DPID" 2>/dev/null; do sleep 0.1; _pl_i=$((_pl_i + 1)); done
        # Past the bound it did NOT exit: kill it and record the miss, rather
        # than waiting on a live process. `set -e` is armed here, so `wait`
        # keeps its own rc capture too (a bare wait on a daemon that exits 4
        # aborted the whole harness once, with no summary line).
        _pl_alive=no
        if kill -0 "$PL_DPID" 2>/dev/null; then
            _pl_alive=yes
            kill "$PL_DPID" 2>/dev/null || true
        fi
        _pl_rc=0; wait "$PL_DPID" 2>/dev/null || _pl_rc=$?
        PL_DPID=""
        { [ "$_pl_alive" = "no" ] && [ "$_pl_rc" -ne 0 ]; } && r=yes || r=no
        harness_check "#1485 a daemon started against a db NEWER than its code exits nonzero" "$r"
        grep -q "exiting so the supervisor relaunches me" "$PL_ROOT/stale.log" && r=yes || r=no
        harness_check "  ...saying why, so a journal reader is not left guessing" "$r"
        # It binds, then refuses, then UNLINKS on the way out (the fold moved
        # the check after bind so a refused serve cannot migrate the db). What
        # matters to a door is that nothing is left sitting there refusing:
        # past the exit the path is gone, so every emit meets ENOENT and the
        # shim stages raw input for a later selected daemon replay.
        [ -S "$PL_SOCK" ] && r=no || r=yes
        harness_check "  ...and left no socket behind, so every door meets ENOENT and stages" "$r"
    fi

    rm -rf "$PL_ROOT" "$PL_SOCKDIR"
fi

# ===========================================================================
# Manager check-in timer on a real plane: it injects /checkin into an idle,
# equipped manager pane. The scripted pane only supplies a prompt; it does not
# stand in for the manager's reasoning or canonical decision recorder. The
# timer, gates, dispatch and trigger events are the real paths under test.
# ===========================================================================
val_scenario "validate manager check-in: the beat injects and gates on a real plane"
CK2_FLEET="valckbeat"
CK2_BOT="valckmgr2"
val_plane_ready "$ROOT" "$CK2_FLEET"
printf 'fleet:\n  name: %s\n  manager: %s\n  bots:\n    %s:\n      expertise: [orchestration]\n' "$CK2_FLEET" "$CK2_BOT" "$CK2_BOT" \
    > "$ROOT/local/$CK2_FLEET/fleet.yaml"
CK2_DIR="$ROOT/local/$CK2_FLEET/runtime/bots/$CK2_BOT"
mkdir -p "$CK2_DIR/data" "$CK2_DIR/logs" "$CK2_DIR/.claude/skills"
# BOT_SERVICE names the socket the session really lives on (this file's tmux
# wrapper routes -t/-s to -L tmux-<name>), the shape the composer writes. It is
# NOT left empty: the beat exports FLEET_NAME from its argv, and with a fleet
# set the shared resolver refuses an empty BOT_SERVICE rather than fall back to
# a bare socket name -- the beat would then see no session and never inject.
cat > "$CK2_DIR/bot.conf" <<CONF
BOT_ID=$CK2_BOT
FLEET_NAME=$CK2_FLEET
MANAGER_TMUX=$CK2_BOT
BOT_SERVICE=$(vsock "$CK2_BOT")
CONF
# The equip gate: the real symlink shape the composer writes.
ln -sfn "$CLAUDLOBBY_LIBRARY_DIR/skills/checkin" "$CK2_DIR/.claude/skills/checkin"

cat > "$CK2_DIR/responder.sh" <<RESP
#!/bin/bash
printf '\n> \n'
while IFS= read -r line; do
    printf '\n> \n'
done
RESP
tmux new-session -d -s "$CK2_BOT" "bash '$CK2_DIR/responder.sh'"

# #860 sibling risk: pane_send_verified resends the WHOLE payload when it
# classifies the pane as never-drawn (no prompt glyph seen before the send).
# dispatch.sh never arms PANE_READY_TICKS (only start-bot's cold boot does),
# so that classification cannot fire on THIS call path in production shape --
# but the responder is a scripted bash loop standing up cold, not a running
# bot, so wait for its own first prompt regardless. Belt and suspenders, not
# a load-bearing assumption either way: the fixed idle-prompt glyph every
# other fixture in this harness prints (":1108" et al.).
_ck2_ready=0
_ck2_t=0
while [ "$_ck2_t" -lt 50 ]; do
    if tmux capture-pane -t "$CK2_BOT" -p 2>/dev/null | grep -qE '^> *$'; then
        _ck2_ready=1; break
    fi
    sleep 0.1
    _ck2_t=$((_ck2_t + 1))
done
[ "$_ck2_ready" -eq 1 ] || echo "validate-bot-change: checkin responder pane never drew its prompt (proceeding anyway)" >&2

# --- the beat, clean ---------------------------------------------------------
CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$CK2_FLEET" bash "$VAL_REPO/claudlobby/_runtime_scripts/manager-checkin.sh" "$CK2_FLEET" || true
sleep 3

ck2_n1=$(tmux capture-pane -t "$CK2_BOT" -p | grep -c '/checkin' || true)
[ "$ck2_n1" -ge 1 ] && r=yes || r=no
harness_check "checkin: the beat injected /checkin into the equipped idle manager pane" "$r"

ck2_trig=$(val_events "$ROOT" "$CK2_FLEET" "$CK2_BOT" checkin_triggered | wc -l)
[ "$ck2_trig" -eq 1 ] && r=yes || r=no
harness_check "checkin: ...and recorded ONE checkin_triggered anchored on the manager" "$r"

# --- a second tick, inside the min gap ---------------------------------------
# No flag: the same default gap as the run above. The plane read IS the rate
# limit -- there is no timer state file to lose or to lie, so a repeat inside
# the window must add nothing: no new pane text, no new event.
CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$CK2_FLEET" bash "$VAL_REPO/claudlobby/_runtime_scripts/manager-checkin.sh" "$CK2_FLEET" || true
sleep 1
ck2_n2=$(tmux capture-pane -t "$CK2_BOT" -p | grep -c '/checkin' || true)
ck2_trig2=$(val_events "$ROOT" "$CK2_FLEET" "$CK2_BOT" checkin_triggered | wc -l)
{ [ "$ck2_n2" -eq "$ck2_n1" ] && [ "$ck2_trig2" -eq 1 ]; } && r=yes || r=no
harness_check "checkin: a second tick inside the min gap does NOT inject again (the plane read IS the rate limit)" "$r"

# --- a busy manager -----------------------------------------------------------
# The marker-first path (rendering-immune) short-circuits ahead of any plane
# read, so --min-gap-s 0 removes the rate limit as a confound: if busy
# detection were broken, this tick would dispatch a second time cleanly
# rather than being masked by the still-open rate-limit window.
touch "$CK2_DIR/data/.last-tool-call"
CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$CK2_FLEET" bash "$VAL_REPO/claudlobby/_runtime_scripts/manager-checkin.sh" "$CK2_FLEET" --min-gap-s 0 || true
sleep 1
ck2_n3=$(tmux capture-pane -t "$CK2_BOT" -p | grep -c '/checkin' || true)
ck2_busy=$(val_events "$ROOT" "$CK2_FLEET" "$CK2_BOT" checkin_skipped)
# Compared against ck2_n2 (the count immediately BEFORE this action), never
# the frozen ck2_n1 -- so a rate-limit regression upstream (which already
# fails its OWN check above) cannot cascade into failing this independent
# gate too. Caught by the negative control: comparing against ck2_n1 here
# flipped this row to FAIL alongside the second-tick row under the
# rate-limit-disabled mutant, though busy detection itself was never
# touched by it.
{ [ "$ck2_n3" -eq "$ck2_n2" ] && printf '%s' "$ck2_busy" | grep -q '"reason":"busy"'; } && r=yes || r=no
harness_check "checkin: a BUSY manager is never injected into mid-turn, and the skip is recorded" "$r"

# --- an unreachable plane -----------------------------------------------------
# A second scratch root: same manifest shape and bot dir shape, but NO
# state/plane/plane.db at all. Session identity is the bot dir BASENAME, not
# the root, so the very same manager session ("$CK2_BOT", above) is still the
# dispatch target -- "the pane count is unchanged" is the same pane the
# checks above just used. A money-spending action must fail closed rather
# than fall through to a blind dispatch when its own rate-limit read cannot
# be answered.
CK2_ROOT2="$(mktemp -d "${TMPDIR:-/tmp}/claudlobby-validate-ck2.XXXXXX")"
CK2_DIR2="$CK2_ROOT2/local/$CK2_FLEET/runtime/bots/$CK2_BOT"
mkdir -p "$CK2_DIR2/.claude/skills"
printf 'fleet:\n  name: %s\n  manager: %s\n  bots:\n    %s:\n      expertise: [orchestration]\n' "$CK2_FLEET" "$CK2_BOT" "$CK2_BOT" \
    > "$CK2_ROOT2/local/$CK2_FLEET/fleet.yaml"
cat > "$CK2_DIR2/bot.conf" <<CONF
BOT_ID=$CK2_BOT
FLEET_NAME=$CK2_FLEET
MANAGER_TMUX=$CK2_BOT
BOT_SERVICE=$(vsock "$CK2_BOT")
CONF
ln -sfn "$CLAUDLOBBY_LIBRARY_DIR/skills/checkin" "$CK2_DIR2/.claude/skills/checkin"
CLAUDLOBBY_ROOT="$CK2_ROOT2" CLAUDLOBBY_FLEET="$CK2_FLEET" bash "$VAL_REPO/claudlobby/_runtime_scripts/manager-checkin.sh" "$CK2_FLEET" || true
sleep 1
ck2_n4=$(tmux capture-pane -t "$CK2_BOT" -p | grep -c '/checkin' || true)
# Compared against ck2_n3 (the count immediately BEFORE this action), same
# rolling-baseline reasoning as the busy check above -- each gate proves
# itself against its own immediately-preceding state, never a frozen one.
{ [ "$ck2_n4" -eq "$ck2_n3" ] && grep -q unreachable "$CK2_ROOT2/logs/manager-checkin.log" 2>/dev/null; } && r=yes || r=no
harness_check "checkin: an unreachable plane does NOT fire (fail closed for a spending action)" "$r"

# --- a quiet fleet costs no model call ----------------------------------------
# The first beat above recorded a trigger. The check-in it started records its
# decision through `checkin record`, seeded here because the scripted pane
# cannot run the skill. Nothing the check-in reads lands after it, so a tick
# past the gap (--min-gap-s 0 removes the gap as a confound) asks the Plane,
# hears `unchanged`, injects nothing and records one checkin_skipped row with
# reason unchanged. A worker report then lands, and the next tick injects and
# logs what changed. Each count is compared with the one just before it.
rm -f "$CK2_DIR/data/.last-tool-call"
ck2_f="$(safe_mktemp)"
printf '{"events":[{"event_type":"system","emitter":"checkin-record","fleet":"%s","source_ref":"checkin:ck_%s","payload":{"event":"checkin_decision","subject_kind":"actor","subject":"bot:%s/%s","data":{"schema":1,"action":"nothing"}}}]}\n' \
    "$CK2_FLEET" "$(sha256_hex32 "ck:$CK2_FLEET:$CK2_BOT")" "$CK2_FLEET" "$CK2_BOT" > "$ck2_f"
"$VAL_CLI" --root "$ROOT" plane emit-batch --require-commit --file "$ck2_f" >/dev/null 2>&1 \
    || harness_refuse "seeding the manager's check-in decision was not committed"
rm -f "$ck2_f"
CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$CK2_FLEET" bash "$VAL_REPO/claudlobby/_runtime_scripts/manager-checkin.sh" "$CK2_FLEET" --min-gap-s 0 || true
sleep 1
ck2_n5=$(tmux capture-pane -t "$CK2_BOT" -p | grep -c '/checkin' || true)
ck2_quiet=$(val_events "$ROOT" "$CK2_FLEET" "$CK2_BOT" checkin_skipped)
{ [ "$ck2_n5" -eq "$ck2_n4" ] && printf '%s' "$ck2_quiet" | grep -q '"reason":"unchanged"' \
    && grep -q "SKIP $CK2_FLEET/$CK2_BOT -- unchanged since the beat at" "$ROOT/logs/manager-checkin.log"; } && r=yes || r=no
harness_check "checkin: a quiet fleet (a decision after the last beat, nothing new) is not injected, and the skip is recorded as unchanged" "$r"

val_seed_report "$ROOT" "$CK2_FLEET" valckworker "" completed "$(date +%s)" "done" "$CK2_BOT"
CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$CK2_FLEET" bash "$VAL_REPO/claudlobby/_runtime_scripts/manager-checkin.sh" "$CK2_FLEET" --min-gap-s 0 || true
sleep 3
ck2_n6=$(tmux capture-pane -t "$CK2_BOT" -p | grep -c '/checkin' || true)
{ [ "$ck2_n6" -gt "$ck2_n5" ] \
    && grep -q "FIRE $CK2_FLEET/$CK2_BOT -- changed since the last beat: messages" "$ROOT/logs/manager-checkin.log"; } && r=yes || r=no
harness_check "checkin: a report after the quiet beat brings the next tick's /checkin, and the log names the change" "$r"

rm -rf "$CK2_ROOT2"
command tmux -L "$(vsock "$CK2_BOT")" kill-server 2>/dev/null || true

# ===========================================================================
# #934 S1/S2 — the manufactured all-clear at fleet-pulse Check 5.
#
# Both sites share one shape: the strand produces the very condition that
# suppresses its own alarm. Red-first repros for #933 phase P1; NO fix here.
#
#   S1 (fleet-pulse.sh:434, the idle gate)  keepalive re-touches data/.idle on
#       every 60s tick that classifies a pane IDLE. A stranded bot shows a
#       prompt glyph, so it classifies IDLE forever, so .idle stays permanently
#       newer than the frozen .last-tool-call, so `! marker_is_newer` is false
#       and the check returns without emitting. The bot is 25h silent and the
#       sweep says nothing.
#
#   S2 (fleet-pulse.sh:432, the marker-existence gate)  `if [ -f "$marker" ]`
#       has NO else branch. A bot that has never executed a tool call has no
#       marker, so the entire check is skipped -- silently, with no event of
#       either kind. This is every first-boot bot, which is exactly the
#       population a boot strand is drawn from.
#
# ASSERTION SHAPE, and why the control is not optional. Both repros assert an
# ABSENCE ("no activity_stuck row"), and an absence assertion passes for free
# when the fixture never ran: wrong threshold, unreadable bot.conf, the sweep
# erroring out, the event reader pointed at the wrong fleet. STRANDCTL is the
# positive control -- identical to STRANDIDLE in every respect except that it
# has no .idle marker -- and it MUST emit. If the control is silent the two
# absence results below are worth nothing, and the harness says so rather than
# reporting two passes.
#
# Post-P3 these same three blocks assert a boot_stranded row for STRANDIDLE
# and STRANDNOMARK, with STRANDCTL unchanged (the zero-regression contract on
# the worked path).
# ===========================================================================
val_scenario "validate #934 S1/S2: fleet-pulse Check 5 manufactured all-clear"

F3="valstrand"
F3_BOTS="$ROOT/local/$F3/runtime/bots"
SIDLE="strandidle"      # S1: stale marker + newer .idle  -> suppressed
SNOMARK="strandnomark"  # S2: no marker at all            -> check skipped
SCTL="strandctl"        # control: stale marker, no .idle  -> MUST fire
mkdir -p "$ROOT/local/$F3" "$F3_BOTS/$SIDLE/data" "$F3_BOTS/$SNOMARK/data" "$F3_BOTS/$SCTL/data"

cat > "$ROOT/local/$F3/fleet.yaml" <<YAML
fleet:
  name: $F3
  manager: $MGR
  bots:
    $MGR:
      expertise: [orchestration]
    $SIDLE:
      expertise: [software-engineering]
    $SNOMARK:
      expertise: [software-engineering]
    $SCTL:
      expertise: [software-engineering]
YAML

# Threshold 60s against a 25h-old marker: the gap is four orders of magnitude
# past the bar, so nothing here turns on timing precision.
for b in "$SIDLE" "$SNOMARK" "$SCTL"; do
    cat > "$F3_BOTS/$b/bot.conf" <<CONF
BOT_NAME="$b"
BOT_SERVICE=""
MANAGER_TMUX="$MGR"
OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD=60
CONF
done

val_plane_ready "$ROOT" "$F3"

# S1 fixture: marker 25h stale, .idle touched AFTER it (what keepalive does),
# on a session an hour old that keepalive watches: since #2862 a stall is
# judged only on a watched bot (data/.observed) and never charged from before
# its session started, so a .spawn of now would keep the control quiet too.
val_backdate "$F3_BOTS/$SIDLE/data/.last-tool-call" 90000
touch "$F3_BOTS/$SIDLE/data/.idle" "$F3_BOTS/$SIDLE/data/.observed"
val_backdate "$F3_BOTS/$SIDLE/data/.spawn" 3600

# S2 fixture: no marker at all. .spawn present and aged past any plausible
# grace, so "it is simply too early to judge" cannot explain the silence.
rm -f "$F3_BOTS/$SNOMARK/data/.last-tool-call"
val_backdate "$F3_BOTS/$SNOMARK/data/.spawn" 90000
touch "$F3_BOTS/$SNOMARK/data/.observed"

# Control fixture: identical to S1 minus the .idle marker.
val_backdate "$F3_BOTS/$SCTL/data/.last-tool-call" 90000
rm -f "$F3_BOTS/$SCTL/data/.idle"
touch "$F3_BOTS/$SCTL/data/.observed"
val_backdate "$F3_BOTS/$SCTL/data/.spawn" 3600

CLAUDLOBBY_ROOT="$ROOT" CLAUDLOBBY_FLEET="$F3" val_pulse "$LIB_DIR" "$F3" >/dev/null 2>&1 || true

s_ctl_ev=$(val_events "$ROOT" "$F3" "$SCTL")
s_idle_ev=$(val_events "$ROOT" "$F3" "$SIDLE")
s_nomark_ev=$(val_events "$ROOT" "$F3" "$SNOMARK")
s_mgr_pane=$(tmux capture-pane -t "$MGR" -p 2>/dev/null || true)

# --- the controls run FIRST: every assertion below is void without them -----
printf '%s' "$s_ctl_ev" | grep -q '"type":"activity_stuck"' && r=yes || r=no
harness_check "#934 CONTROL: a 25h-stale marker with no .idle DOES emit activity_stuck" "$r"
_s_ctl_ok="$r"

# A SECOND control, for the push probe specifically. The first version of this
# block grepped $ROOT/state/pulse for the message copy. That directory holds
# only empty debounce markers, never the text, so the probe could never match
# and the absence assertion below passed unconditionally. Inverting the S1
# fixture caught it: the check stayed green in the arm where a push provably
# fired. A probe that has never once returned a positive is indistinguishable
# from one that is wired wrong, so the pane probe carries its own control.
printf '%s' "$s_mgr_pane" | grep -q "$SCTL activity_stuck" && r=yes || r=no
harness_check "#934 CONTROL: the control bot [FLEET-PULSE] push DOES reach the manager pane" "$r"
_s_push_ok="$r"

# --- S1: the idle gate suppresses a 25h silence ----------------------------
if [ "$_s_ctl_ok" != yes ]; then r=no
elif printf '%s' "$s_idle_ev" | grep -q '"type":"activity_stuck"'; then r=no
else r=yes; fi
harness_check "#934 S1 RED: .idle newer than a 25h-stale marker suppresses activity_stuck (control fired)" "$r"

# The push rides the same branch as the event, so a suppressed event is also a
# suppressed page. Asserted separately because it is the half a human feels.
if [ "$_s_push_ok" != yes ]; then r=no
elif printf '%s' "$s_mgr_pane" | grep -q "$SIDLE activity_stuck"; then r=no
else r=yes; fi
harness_check "#934 S1 RED: no [FLEET-PULSE] manager push for the suppressed bot (control pushed)" "$r"

# --- S2: an absent marker skips the check outright -------------------------
if [ "$_s_ctl_ok" != yes ]; then r=no
elif printf '%s' "$s_nomark_ev" | grep -qE '"type":"(activity_stuck|boot_stranded)"'; then r=no
else r=yes; fi
harness_check "#934 S2 RED: an absent .last-tool-call skips Check 5 with no event of either kind" "$r"

if [ "$_s_ctl_ok" != yes ] || \
   printf '%s' "$s_idle_ev" | grep -q '"type":"activity_stuck"' || \
   printf '%s' "$s_nomark_ev" | grep -qE '"type":"(activity_stuck|boot_stranded)"'; then
    echo "  --- DIAGNOSTIC: #934 S1/S2 fixture state ---"
    for b in "$SCTL" "$SIDLE" "$SNOMARK"; do
        echo "    $b:"
        ls -la --time-style=+%s "$F3_BOTS/$b/data" 2>/dev/null \
            || ls -lT "$F3_BOTS/$b/data" 2>/dev/null || true
    done
    echo "    control events : ${s_ctl_ev:-(none)}"
    echo "    S1 events      : ${s_idle_ev:-(none)}"
    echo "    S2 events      : ${s_nomark_ev:-(none)}"
    echo "    manager pane   : $(printf '%s' "$s_mgr_pane" | grep -c FLEET-PULSE) FLEET-PULSE line(s)"
fi

# ===========================================================================
# #934 S3 — reconcile-fleet is structurally blind to a boot strand.
#
# reconcile-fleet.sh:78 defines healthy as `has_tmux AND has_unit`. Those are
# exactly the two facts a stranded bot satisfies: start-bot created the tmux
# session and the unit is enrolled, and neither says one word about whether the
# incarnation has ever executed anything. So the verdict is not merely
# incomplete, it is manufactured BY the failure -- a strand looks like health.
#
# Measured on the 2026-09-20 reboot: reconcile called all twelve stranded bots
# healthy while all 21 tmux servers were alive (#936, 2026-09-20T15:46:53Z).
# The same reading on 2026-07-30 covered kenny/saul/todd with markers 2d14h,
# 2d6h and 7d5h older than their own sessions.
#
# STRANDREC carries the strand signature -- a marker far older than a .spawn
# from this incarnation -- and today lands in healthy: anyway. STRANDRECDOWN
# is the discrimination control: same unit, no session, so it must land in a
# DIFFERENT bucket. Without it "appears under healthy:" is also satisfied by a
# reconcile that put every declared bot there.
#
# HOME is redirected for the reconcile call. bot_unit_present tests for a unit
# FILE under $HOME, so unit-presence is fixtured by creating one -- and writing
# a throwaway unit into a production operator's ~/.config/systemd/user is not
# something a test gets to do. The isolation is ASSERTED, not assumed: a
# harness that silently fell back to the real HOME would pass by coincidence.
#
# Post-P3: STRANDREC moves to a new `stranded:` bucket and healthy: retains
# its single-line shape for existing reconcile readers.
# ===========================================================================
val_scenario "validate #934 S3: reconcile-fleet calls a stranded bot healthy"

F4="valrecon"
F4_BOTS="$ROOT/local/$F4/runtime/bots"
S3BOT="strandrec"; S3DOWN="strandrecdown"
S3_HOME="$ROOT/s3home"
mkdir -p "$ROOT/local/$F4" "$F4_BOTS/$S3BOT/data" "$F4_BOTS/$S3DOWN/data"
mkdir -p "$S3_HOME/.config/systemd/user" "$S3_HOME/Library/LaunchAgents"

cat > "$ROOT/local/$F4/fleet.yaml" <<YAML
fleet:
  name: $F4
  manager: $MGR
  bots:
    $MGR:
      expertise: [orchestration]
    $S3BOT:
      expertise: [software-engineering]
    $S3DOWN:
      expertise: [software-engineering]
YAML

for b in "$S3BOT" "$S3DOWN"; do
    cat > "$F4_BOTS/$b/bot.conf" <<CONF
BOT_NAME="$b"
BOT_SERVICE="$(vsock "$b")"
MANAGER_TMUX="$MGR"
CONF
    # Unit present for BOTH, on either platform, inside the redirected HOME.
    touch "$S3_HOME/.config/systemd/user/$(vsock "$b").service"
    touch "$S3_HOME/Library/LaunchAgents/$(vsock "$b").plist"
done

# The strand signature: a marker from a PREVIOUS incarnation (7d5h, the widest
# gap in the 2026-07-30 field table) against a .spawn from this one.
val_backdate "$F4_BOTS/$S3BOT/data/.last-tool-call" 622800  # exactly 7d5h
touch "$F4_BOTS/$S3BOT/data/.spawn"

# STRANDREC gets a live session; STRANDRECDOWN deliberately gets none.
#
# The pre-emptive kill-server is DEFENCE IN DEPTH, not a fix for a live path,
# and the distinction is recorded so nobody deletes it as redundant or copies
# the reasoning somewhere it does not hold. An unguarded new-session aborts at
# rc 1 on a duplicate session under the armed ERR trap, and the sibling
# harnesses guard against exactly that (boot-strand-sampler.sh, coldstart-
# harness.sh, rehearse-debounce-recipient.sh, rehearse-env-cascade.sh,
# ab-comms-eval.sh). Those scripts need it because they share the host socket
# namespace. THIS file does not: #586 exports a per-run TMUX_TMPDIR at :105, so
# every socket it opens lives in a fresh mktemp dir and a stale socket from an
# interrupted prior run is in a different directory entirely. Measured: same
# socket name, two run-private dirs -> rc 0, no collision; same dir twice ->
# `duplicate session`, rc 1. All 19 new-session calls in this file are
# unguarded for that reason.
#
# It is here anyway because the safety of this line otherwise rests on an
# export 3,578 lines above it, and this file's own comment at :99-103 warns
# that a sourced TMUX_TMPDIR pin can yank the scripts under test back into the
# shared namespace mid-run. One idempotent line removes that dependency.
_S3_SOCK="$(vsock "$S3BOT")"
command tmux -L "$_S3_SOCK" kill-server 2>/dev/null || true
# kill-server returns BEFORE the server has exited, so a new-session issued
# straight after can attach to a dying one and fail "server exited
# unexpectedly" -- which under the armed ERR trap aborts the run exactly as the
# duplicate would. Measured unguarded: 7 of 15. So retry until it takes;
# measured with this loop: one retry needed on 8 of 20, ZERO failures.
#
# Two shapes were rejected because they only LOOKED like they worked, and both
# are the class this PR is about. A has-session settle passed 15/15 with its
# wait counter reading 0 every time -- it was functioning as an accidental
# sleep, and anyone deleting it as redundant would restore the race. A poll on
# the socket FILE passed too, but hit its 5s cap on all 15: the socket outlives
# the server, so the condition never becomes true and the pass is purely the
# timeout. Both are green for a reason unrelated to their stated mechanism.
_s3_try=0
until tmux -L "$_S3_SOCK" new-session -d -s "$S3BOT" 'sleep 600' 2>/dev/null; do
    _s3_try=$((_s3_try + 1))
    if [ "$_s3_try" -ge 20 ]; then
        echo "  DIAGNOSTIC: #934 S3 could not open a session on $_S3_SOCK after $_s3_try tries"
        break
    fi
    sleep 0.2
done
sleep 1

s3_out=$(HOME="$S3_HOME" CLAUDLOBBY_ROOT="$ROOT" "$LIB_DIR/reconcile-fleet.sh" "$F4" 2>&1 || true)
s3_healthy=$(printf '%s\n' "$s3_out" | grep 'healthy:' | sed -e 's/.*healthy:[[:space:]]*//' | head -1 || true)
s3_missing=$(printf '%s\n' "$s3_out" | grep 'missing:'  | sed -e 's/.*missing:[[:space:]]*//'  | head -1 || true)

# --- isolation control: the redirected HOME is what answered ----------------
if [ -e "$HOME/.config/systemd/user/$(vsock "$S3BOT").service" ] \
   || [ -e "$HOME/Library/LaunchAgents/$(vsock "$S3BOT").plist" ]; then r=no
else r=yes; fi
harness_check "#934 S3 isolation: no throwaway unit was written to the real HOME" "$r"

# --- discrimination control: reconcile is not just filling healthy: ---------
case " $s3_missing " in *" $S3DOWN "*) r=yes ;; *) r=no ;; esac
harness_check "#934 S3 CONTROL: a unit-present session-absent bot lands in missing:, not healthy:" "$r"
_s3_ctl_ok="$r"

# --- S3: the strand is called healthy --------------------------------------
if [ "$_s3_ctl_ok" != yes ]; then r=no
else case " $s3_healthy " in *" $S3BOT "*) r=yes ;; *) r=no ;; esac; fi
harness_check "#934 S3 RED: a bot whose marker predates its .spawn by 7d is listed healthy" "$r"

if [ "$_s3_ctl_ok" != yes ] || [ "$r" != yes ]; then
    echo "  --- DIAGNOSTIC: #934 S3 reconcile report ---"
    printf '%s\n' "$s3_out" | sed 's/^/      /'
    echo "      marker mtime : $(stat_mtime "$F4_BOTS/$S3BOT/data/.last-tool-call" 2>/dev/null || echo n/a)"
    echo "      spawn  mtime : $(stat_mtime "$F4_BOTS/$S3BOT/data/.spawn" 2>/dev/null || echo n/a)"
fi

command tmux -L "$_S3_SOCK" kill-server 2>/dev/null || true

# ===========================================================================
# #1720 — the vault git-state guard, driven through the REAL hook
# ===========================================================================
# Unit tests prove the decision; only running the hook proves a bot's Bash call
# actually gets refused. Both halves are asserted because only the pair is
# evidence: a guard that denied everything would pass the deny case alone, and
# that failure -- refusing legitimate git work in every bot's projects/
# checkout -- is the one this design is most afraid of.
echo ""
echo "--- #1720: vault git-state guard ---"
_VG_ROOT="$(mktemp -d)"
mkdir -p "$_VG_ROOT/vault" "$_VG_ROOT/projects/repo"
_VG_VAULT="$(realpath "$_VG_ROOT/vault")"
_VG_PROJ="$(realpath "$_VG_ROOT/projects/repo")"
_vg_hook() { # <cwd> <command> -> stdout of the real hook
    printf '{"tool_name":"Bash","cwd":"%s","tool_input":{"command":"%s"}}' "$1" "$2" \
      | CLAUDRON_VAULT_PATH="$_VG_VAULT" bash "$LIB_DIR/vault-git-guard.sh" 2>/dev/null
}

_vg_deny="$(_vg_hook "$_VG_VAULT" "git checkout -b probe")"
case "$_vg_deny" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1720 DENY: git checkout inside the vault is refused by the hook" "$r"

_vg_allow="$(_vg_hook "$_VG_PROJ" "git checkout -b feature")"
[ -z "$_vg_allow" ] && r=yes || r=no
harness_check "#1720 ALLOW: the same command in a projects/ checkout is untouched" "$r"

_vg_ro="$(_vg_hook "$_VG_PROJ" "git -C $_VG_VAULT status")"
[ -z "$_vg_ro" ] && r=yes || r=no
harness_check "#1720 ALLOW: a read-only git command in the vault is untouched" "$r"

# THE SHAPE THE UNIT FIXTURES GOT WRONG, and the reason the canary is
# mandatory rather than ceremonial: on a live host a bot's projects/ checkout
# nests INSIDE the vault directory (measured at seven segments below it). A
# prefix-based scope rule refuses git work in every bot's own repo fleet-wide.
mkdir -p "$_VG_ROOT/vault/.git" "$_VG_ROOT/vault/home/f/bots/b/projects/repo/.git"
_VG_NESTED="$(realpath "$_VG_ROOT/vault/home/f/bots/b/projects/repo")"
_vg_nested="$(_vg_hook "$_VG_NESTED" "git switch -c feature")"
[ -z "$_vg_nested" ] && r=yes || r=no
harness_check "#1720 NESTED: a checkout inside the vault DIR but its own repo is untouched" "$r"

_vg_vault_still="$(_vg_hook "$_VG_VAULT" "git switch -c probe")"
case "$_vg_vault_still" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1720 NESTED CONTROL: the vault itself is still denied" "$r"

_vg_novault="$(printf '{"tool_name":"Bash","cwd":"%s","tool_input":{"command":"git reset --hard"}}' "$_VG_VAULT" \
    | env -u CLAUDRON_VAULT_PATH bash "$LIB_DIR/vault-git-guard.sh" 2>/dev/null)"
[ -z "$_vg_novault" ] && r=yes || r=no
harness_check "#1720 NO-VAULT: a bot with no CLAUDRON_VAULT_PATH gets no decision" "$r"

# EVERY FLAG THAT AIMS THE COMMAND, not just -C (review of #1725). The guard
# shipped reading -C alone, so the two flags a script reaches for when it walks
# several repositories without cd-ing into each resolved their scope from cwd
# and never met the vault check. Allow twin included, because denying these
# wholesale would refuse ordinary multi-repo work in bots projects/ checkouts.
_vg_gd="$(_vg_hook "$_VG_PROJ" "git --git-dir=$_VG_VAULT/.git checkout main")"
case "$_vg_gd" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1725 DENY: --git-dir into the vault from outside it is refused" "$r"

_vg_wt="$(_vg_hook "$_VG_PROJ" "git --work-tree $_VG_VAULT reset --hard")"
case "$_vg_wt" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1725 DENY: --work-tree into the vault from outside it is refused" "$r"

# --git-dir is NOT --work-tree. Measured on git 2.39.5: a --git-dir naming
# another repo with no --work-tree makes git treat the CURRENT DIRECTORY as
# that repo working tree -- run inside a vault it wrote the other repo tracked
# files into the vault tree. So pointing the repo elsewhere must not subtract
# the place the command is standing, and the allow twin is the same command
# run from outside.
_vg_gd_cwd="$(_vg_hook "$_VG_VAULT" "git --git-dir=$_VG_PROJ/.git reset --hard")"
case "$_vg_gd_cwd" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1725 DENY: --git-dir elsewhere but standing in the vault is refused" "$r"

_vg_gd_out="$(_vg_hook "$_VG_PROJ" "git --git-dir=$_VG_PROJ/.git reset --hard")"
[ -z "$_vg_gd_out" ] && r=yes || r=no
harness_check "#1725 ALLOW: the same command run from outside the vault is untouched" "$r"

# PULL IS ONLY EVER A FAST-FORWARD (review of #1725). pull reached neither
# table, so pull --rebase was ALLOWED in the vault while rebase was denied --
# the same operation under a more ordinary spelling, and the outage mechanism.
_vg_pull="$(_vg_hook "$_VG_VAULT" "git pull")"
case "$_vg_pull" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1725 DENY: a bare git pull in the vault is refused" "$r"

_vg_pullr="$(_vg_hook "$_VG_VAULT" "git pull --rebase")"
case "$_vg_pullr" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1725 DENY: git pull --rebase in the vault is refused" "$r"

_vg_pullff="$(_vg_hook "$_VG_VAULT" "git pull --ff-only")"
[ -z "$_vg_pullff" ] && r=yes || r=no
harness_check "#1725 ALLOW: git pull --ff-only in the vault stays permitted" "$r"

_vg_pullr_proj="$(_vg_hook "$_VG_PROJ" "git pull --rebase")"
[ -z "$_vg_pullr_proj" ] && r=yes || r=no
harness_check "#1725 ALLOW: git pull --rebase in a projects/ checkout is untouched" "$r"

# --work-tree is the MIRROR of --git-dir, not its sibling. It relocates the
# working tree and NOT the git directory, so a command carrying only
# --work-tree still acts on the refs of whatever repo cwd is in. Measured on
# git 2.39.5: run inside a vault it moved THE VAULT OWN HEAD onto a side
# branch, which is the state that caused the outage this guard exists for.
_vg_wt_cwd="$(_vg_hook "$_VG_VAULT" "git --work-tree=$_VG_PROJ checkout main")"
case "$_vg_wt_cwd" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1725 DENY: --work-tree elsewhere but standing in the vault is refused" "$r"

_vg_wt_twin="$(_vg_hook "$_VG_PROJ" "git --work-tree=$_VG_PROJ checkout main")"
[ -z "$_vg_wt_twin" ] && r=yes || r=no
harness_check "#1725 ALLOW: the same --work-tree command run from outside is untouched" "$r"

_vg_both="$(_vg_hook "$_VG_VAULT" "git --work-tree=$_VG_PROJ --git-dir=$_VG_PROJ/.git checkout main")"
[ -z "$_vg_both" ] && r=yes || r=no
harness_check "#1725 ALLOW: BOTH axes aimed away does take cwd out of scope" "$r"

# The inversion: the guard enumerates the pre-verb options it UNDERSTANDS, so
# an unmodelled flag stops the read instead of slipping past it -- and only
# for a command that is already vault-bound, which is the allow twin below.
_vg_unk="$(_vg_hook "$_VG_VAULT" "git --some-future-flag checkout main")"
case "$_vg_unk" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1725 DENY: an option the guard does not recognise, in the vault" "$r"

# NO ALLOW TWIN, deliberately: the refusal is unconditional, because scope
# computed before the parser stopped describes a partial read. A twin here
# would assert that some unreadable command is safe.
_vg_unk_out="$(_vg_hook "$_VG_PROJ" "git --some-future-flag checkout main")"
case "$_vg_unk_out" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1725 DENY: an unknown option refuses OUTSIDE the vault too" "$r"

_vg_known="$(_vg_hook "$_VG_VAULT" "git --no-pager log")"
[ -z "$_vg_known" ] && r=yes || r=no
harness_check "#1725 ALLOW: a modelled flag with a safe verb still reads in the vault" "$r"

# The unmodelled-flag refusal is UNCONDITIONAL, which is what makes it
# order-independent: a real --git-dir sitting behind an unmodelled flag is
# never reached by the parser, so consulting scope first made the same command
# allow or deny depending on which flag came first.
_vg_ord="$(_vg_hook "$_VG_PROJ" "git --super-prefix foo/ --git-dir=$_VG_VAULT/.git reset --hard")"
case "$_vg_ord" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1725 DENY: an unmodelled flag AHEAD of a real --git-dir" "$r"

# Scope set through the ENVIRONMENT is a second channel; the flag allowlist is
# correct and simply does not apply to a caller that exports instead of passing.
_vg_env="$(_vg_hook "$_VG_PROJ" "GIT_DIR=$_VG_VAULT/.git git reset --hard")"
case "$_vg_env" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1725 DENY: GIT_DIR pointed at the vault, from outside it" "$r"

_vg_envwt="$(_vg_hook "$_VG_PROJ" "GIT_WORK_TREE=$_VG_VAULT git checkout main")"
case "$_vg_envwt" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1725 DENY: GIT_WORK_TREE pointed at the vault, from outside it" "$r"

_vg_envtwin="$(_vg_hook "$_VG_PROJ" "GIT_DIR=$_VG_PROJ/.git git reset --hard")"
[ -z "$_vg_envtwin" ] && r=yes || r=no
harness_check "#1725 ALLOW: the same variable pointed elsewhere is untouched" "$r"

_vg_envsafe="$(_vg_hook "$_VG_PROJ" "GIT_DIR=$_VG_VAULT/.git git status")"
[ -z "$_vg_envsafe" ] && r=yes || r=no
harness_check "#1725 ALLOW: a safe verb under a vault-bound variable still reads" "$r"

# A shell separator needs no space before it, so it rides inside the path:
# `cd /vault; git ...` tokenises with the semicolon attached, and the guard
# resolved a directory that is not the vault. The plainest shape there is.
_vg_sep="$(_vg_hook "$_VG_PROJ" "cd $_VG_VAULT; git reset --hard")"
case "$_vg_sep" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1725 DENY: cd into the vault with a trailing semicolon" "$r"

_vg_septwin="$(_vg_hook "$_VG_VAULT" "cd $_VG_PROJ; git reset --hard")"
[ -z "$_vg_septwin" ] && r=yes || r=no
harness_check "#1725 ALLOW: cd OUT of the vault with the same separator" "$r"

_vg_sepwt="$(_vg_hook "$_VG_PROJ" "export GIT_WORK_TREE=$_VG_VAULT; git checkout main")"
case "$_vg_sepwt" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
harness_check "#1725 DENY: exported GIT_WORK_TREE with a trailing semicolon" "$r"

# SIX SPELLINGS OF ONE CLASS: a metacharacter abutting a word changed the token
# and there was no git token left to judge. Closing these closes the spellings,
# NOT the class -- eval, sh -c, a wrapper and a variable holding the path all
# remain open by construction. The subshell abort is named on its own because
# it is the operation the guard own refusal message forbids.
for _c in "cd $_VG_VAULT;git reset --hard" \
          "cd $_VG_VAULT&&git reset --hard" \
          "(cd $_VG_VAULT; git reset --hard)" \
          "(cd $_VG_VAULT && git rebase --abort)" \
          "cd $_VG_VAULT; (git reset --hard)" \
          "pushd $_VG_VAULT; git reset --hard"; do
    _o="$(_vg_hook "$_VG_PROJ" "$_c")"
    case "$_o" in *'"permissionDecision":"deny"'*) r=yes ;; *) r=no ;; esac
    harness_check "#1725 DENY: composition reaching the vault -- ${_c#cd }" "$r"
done

_vg_comp_twin="$(_vg_hook "$_VG_VAULT" "(cd $_VG_PROJ && git reset --hard)")"
[ -z "$_vg_comp_twin" ] && r=yes || r=no
harness_check "#1725 ALLOW: the same composition pointed OUT of the vault" "$r"

_vg_comp_safe="$(_vg_hook "$_VG_PROJ" "(cd $_VG_VAULT; git status)")"
[ -z "$_vg_comp_safe" ] && r=yes || r=no
harness_check "#1725 ALLOW: a safe verb through composition still reads" "$r"

if [ "${_vg_deny:-}" = "" ]; then
    echo "  --- DIAGNOSTIC: #1720 deny produced no output ---"
    echo "      vault: $_VG_VAULT"
fi
rm -rf "$_VG_ROOT"

val_scenario "validate #2036: two senders to one real pane arrive whole, never interleaved"
# A REAL pane running the input-box stand-in (VAL_BOX). It echoes what is typed,
# so a send sees its payload in the box and presses its Enter, as every send
# must since #1236 (a pane that shows nothing is never submitted to). Its --log
# records each submitted line, so what was submitted, and in what order, is read
# from what the pane took rather than from the senders. Wide, so the 1800-byte
# payloads below keep the prompt line on screen.
LK="vallock"
LK_OUT="$ROOT/pane-lock.submits"
# _lk_fresh: a new pane for each pair, so text one pair left in the box cannot
# join the next pair's submits.
# harness_box_down waits for the old pane's server to be gone: a start that
# reaches the exiting server fails "server exited unexpectedly" (#2405).
_lk_fresh() {
    harness_box_down "$(vsock "$LK")" "$LK" || true
    : > "$LK_OUT"
    val_box_up "$LK" "--log '$LK_OUT'" -x 250 -y 60
}
# Numbered tokens: no two chunks alike, and every byte names its sender.
_lk_payload() {
    local l="$1" i=1 t o=""
    while [ "$i" -le 300 ]; do
        printf -v t '%s%04d ' "$l" "$i"
        o="$o$t"
        i=$((i + 1))
    done
    printf '%s' "$o"
}
LK_A="$(_lk_payload A)"
LK_B="$(_lk_payload B)"
# _lk_pair <lock dir for A> <lock dir for B>: A sends slowly (0.3s between its
# 5 chunks) and B starts once A's first chunk shows in the box. Prints "whole"
# when the pane took exactly the two payloads, one submit each. An empty dir is
# the shipped default, $CLAUDLOBBY_ROOT/state/pane-send.
_lk_pair() {
    _lk_fresh
    ( PANE_SEND_LOCK_DIR="$1" PANE_SEND_CHUNK_SETTLE_S=0.3 \
        pane_send_verified "$(vsock "$LK")" "$LK" "$LK_A" ) >/dev/null 2>&1 &
    local pa=$! pb t=0
    while [ "$t" -lt 100 ] && ! tmux capture-pane -p -t "$LK" 2>/dev/null | grep -q A0001; do
        sleep 0.05
        t=$((t + 1))
    done
    ( PANE_SEND_LOCK_DIR="$2" pane_send_verified "$(vsock "$LK")" "$LK" "$LK_B" ) >/dev/null 2>&1 &
    pb=$!
    wait "$pa" || true
    wait "$pb" || true
    sleep 0.3
    python3 -S -E -c 'import sys
subs = [s for s in open(sys.argv[1], "rb").read().decode("utf-8", "replace").split("\n") if s]
print("whole" if sorted(subs) == sorted(sys.argv[2:4]) else "interleaved: %d submit(s)" % len(subs))' \
        "$LK_OUT" "$LK_A" "$LK_B"
}
# The control first: each sender given its OWN lock dir, which is no shared lock
# at all, the pre-#2036 shape. It has to interleave here, or this pane could not
# show the defect and the check after it would prove nothing.
_lk_r=$(_lk_pair "$ROOT/pane-lock-a" "$ROOT/pane-lock-b")
case "$_lk_r" in interleaved*) r=yes ;; *) r=no ;; esac
harness_check "#2036 control: two senders that share NO lock interleave in a real pane ($_lk_r)" "$r"
_lk_r=$(_lk_pair "" "")
[ "$_lk_r" = whole ] && r=yes || r=no
harness_check "#2036: two senders to one real pane arrive as two whole payloads, one submit each ($_lk_r)" "$r"
command tmux -L "$(vsock "$LK")" kill-server 2>/dev/null || true


val_scenario "validate #2145 P3: session-export composition, per-item replay and ack"
SE_ROOT="$ROOT/session-export"
mkdir -p "$SE_ROOT"
# The source harness has no selected release. Exercise its consumer in process;
# the separately staged sealed-CLI sample owns selected-scope validation.
cat > "$STUB_BIN/claudron" <<'SECLAUDRON'
#!/bin/bash
printf '%s\n' '{"ok":true,"data":{"capabilities":["doctor"],"pending":[],"vault_format":3,"engine_format":3,"findings":[]}}'
SECLAUDRON
chmod +x "$STUB_BIN/claudron"
val_read "session-export source probe" env PATH="$STUB_BIN:$PATH" "$VAL_PY" - "$SE_ROOT" "$VAL_REPO" <<'SEPY' > "$SE_ROOT/result.json"
import json, os, sys
from dataclasses import asdict
from pathlib import Path
from claudlobby.config import load_fleet
from claudlobby.composer import compose_fleet, compose_fleet_timers
from claudlobby.paths import Paths
from claudlobby.resources import get_resources
from claudlobby.plane.registry_emit import run_generate_scan
from claudlobby.session_export import export_bot
sys.path.insert(0,sys.argv[2])
from tests.plane_setup import initialize_plane
from tests.package_fixtures import git_package
root=Path(sys.argv[1]);repo=Path(sys.argv[2])
(root/"fleet.yaml").write_text("fleet:\n  name: summary-probe\n  service_prefix: com.summary-probe\n  manager: lead\n  bots:\n    lead: {expertise: [orchestration], channels: []}\n")
(root/".env").write_text("SESSION_EXPORT_ENABLED=0\n")
fleet,merged=load_fleet(root/"fleet.yaml");paths=Paths(root=root,package=git_package(root))
os.environ["PLANE_EMIT_DISABLED"]="1"
compose_fleet(fleet,paths)
compose_fleet_timers(fleet,paths,merged)
os.environ.pop("PLANE_EMIT_DISABLED",None)
initialize_plane(root)
run_generate_scan(paths,fleet,require_commit=True)
store=paths.bot_runtime("lead")/"data/claudna";store.mkdir(parents=True,exist_ok=True)
doc=json.loads((repo/"tests/fixtures/claudna_export/envelopes.json").read_text())[0]
(store/"envelope.json").write_text(json.dumps(doc))
door=store/"door.py"
door.write_text("import json,sys\nfrom pathlib import Path\np=Path(__file__).parent\n"
    "if '--ack' in sys.argv:\n with (p/'acks.jsonl').open('a') as f:f.write(json.dumps(sys.argv[1:])+'\\n')\n print('{}')\n"
    "else:print((p/'envelope.json').read_text())\n")
entry={"schema":"claudna.entrypoint/1","plugin_version":"0.28.0","python":sys.executable,"entrypoint":str(door)}
(store/"entrypoint.json").write_text(json.dumps(entry))
first=export_bot(root,fleet.name,"lead",store,fleet_state=paths.fleet_state)
second=export_bot(root,fleet.name,"lead",store,fleet_state=paths.fleet_state)
entry["entrypoint"]="/nonexistent/summary-store";(store/"entrypoint.json").write_text(json.dumps(entry))
stale=export_bot(root,fleet.name,"lead",store,fleet_state=paths.fleet_state)
acks=[json.loads(line) for line in (store/"acks.jsonl").read_text().splitlines()]
assert len(acks)==2*len(doc["next"])
assert {a[a.index('--sid')+1]:int(a[a.index('--through')+1]) for a in acks}==doc["next"]
print(json.dumps({"first":asdict(first),"second":asdict(second),"stale":asdict(stale),"acks":len(acks)}))
SEPY
r=no; grep -q '"emitted": 2' "$SE_ROOT/result.json" && grep -q '"duplicate": 2' "$SE_ROOT/result.json" && r=yes
harness_check "#2145 session-export lands two items individually, then duplicate-only replay acks again" "$r"
r=no; grep -q '"skipped": "stale_entrypoint"' "$SE_ROOT/result.json" && r=yes
harness_check "#2145 session-export refuses a stale entrypoint without guessing" "$r"
SE_EVENTS=$(val_events "$SE_ROOT" summary-probe lead session_summary)
r=no; [ "$(printf '%s\n' "$SE_EVENTS" | wc -l | tr -d ' ')" = 2 ] && printf '%s' "$SE_EVENTS" | grep -q '"status":"ok"' && printf '%s' "$SE_EVENTS" | grep -q '"status":"skipped"' && printf '%s' "$SE_EVENTS" | grep -q 'session_uid' && r=yes
harness_check "#2145 session_summary reader renders ok and disabled with stable session uid; replay adds no row" "$r"
SE_CONF="$SE_ROOT/runtime/bots/lead/bot.conf"
r=no; grep -qF 'export CLAUDNA_STATE_DIR="$BOT_DIR/data/claudna"' "$SE_CONF" && grep -qF 'export CLAUDNA_SESSION_SUMMARY=0' "$SE_CONF" && r=yes
harness_check "#2145 unarmed composition exports its own root and explicit summary off" "$r"
r=no; grep -qx 'export CLAUDNA_PRECOMPACT_REFLECT=0' "$SE_CONF" && r=yes
harness_check "#941 unarmed composition turns clauDNA's capture prompt off" "$r"
r=no; "$VAL_PY" -c 'import json, sys; sys.exit(json.load(open(sys.argv[1])).get("skillOverrides") != {"auto-mode-setup": "off"})' \
    "$SE_ROOT/runtime/bots/lead/.claude/settings.local.json" && r=yes
harness_check "#1388 composed settings turn /auto-mode-setup and its offer off" "$r"
r=no; "$VAL_PY" -c 'import json, sys; s = json.load(open(sys.argv[1])); sys.exit(not (s.get("autoCompactWindow") == 700000 and "modelSettings" not in s))' \
    "$SE_ROOT/runtime/bots/lead/.claude/settings.local.json" && r=yes
harness_check "#1053 composed settings set the 700000-token autocompact window, which also blocks the #1388 offer" "$r"
r=yes
for _se_retired in SESSION_""DIGEST transcript-""digest; do
    grep -q "$_se_retired" "$SE_CONF" "$SE_ROOT/runtime/bots/lead/.claude/settings.local.json" && r=no || true
done
harness_check "#2145 composed bot has no retired model-summary hook" "$r"
r=no; grep -q '^Environment=SESSION_EXPORT_ENABLED=0$' "$SE_ROOT/runtime/fleet/timers/com.summary-probe.session-export.service" && r=yes
harness_check "#2145 session-export fleet opt-out reaches its closed unit environment" "$r"
SE_OFF=$(SESSION_EXPORT_ENABLED=0 "$VAL_CLI" --root "$SE_ROOT" _session-export-tick summary-probe)
r=no; printf '%s' "$SE_OFF" | grep -q 'session-export: OFF here' && r=yes
harness_check "#2145 session-export off tick is a loud clean no-op" "$r"

# A refusal no check reported still fails the run: a read that could not run
# is never dropped on the floor.
harness_finish

echo ""
if [ "$refused" -gt 0 ]; then
    echo "=== $refused of the $fail failures were REFUSED: a read before them in their scenario could not run (reasons inline) ==="
fi
echo "=== $pass passed, $fail failed ==="
VAL_SUMMARY_PRINTED=1
[ "$fail" -eq 0 ]
