#!/usr/bin/env bash
# tests/test_err_trap_errtrace.sh — install_error_trap must instrument failures
# that happen INSIDE shell functions (#844).
#
# A bash ERR trap is not inherited by shell functions unless errtrace is on, so
# a bare `trap … ERR` covers only top-level failures. claudlobby/_runtime_scripts/ does nearly all its
# work in functions, which meant the fleet's error-breadcrumb mechanism was
# silently uninstrumented across the whole supervision surface. Ordinary unit
# tests cannot catch this — composition is identical either way; only running a
# real failure through the real trap shows it. So this suite fault-injects
# against the REAL install_error_trap / emit_script_error and counts rows.
#
# It also pins the two properties that make errtrace safe to arm, because both
# are the kind of premise that silently stops being true:
#   * ordinary suppressed contexts (`f || true`, `if f`) must stay SILENT —
#     errtrace must not emit rows for deliberate tolerance. A nested command
#     substitution differs on Bash 3.2; the final control pins that behavior.
#   * the handler must write NOTHING to stdout — under errtrace the trap fires
#     inside the failing command substitution, so any handler stdout is captured
#     as the caller's value (`local v=$(fn)` silently becomes the handler's
#     output). Latent today; one stray echo away from corrupting values fleet-wide
#
# Hermetic: every case runs under `env -i` with a scratch CLAUDLOBBY_ROOT and a
# scratch bot dir, so rows land in a throwaway ledger and never in a real one.
# emit_script_error reaches only emit_fleet_event, whose record is the plane —
# staged as raw batches under the scratch root (no daemon, no db, no tmux,
# no network). Runs under macOS /bin/bash (3.2).
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_COMMON="$SCRIPT_DIR/../claudlobby/_runtime_scripts/lib-common.sh"
FLEET_PULSE="$SCRIPT_DIR/../claudlobby/_runtime_scripts/fleet-pulse.sh"
PASS=0; FAIL=0; TOTAL=0

assert_eq() {
    TOTAL=$((TOTAL + 1)); local d="$1" e="$2" a="$3"
    if [ "$e" = "$a" ]; then
        echo "  PASS: $d"; PASS=$((PASS + 1))
    else
        echo "  FAIL: $d (expected '$e', got '$a')"; FAIL=$((FAIL + 1))
    fi
}

# Stop when the directory cannot be made: with T empty, "$T/..." names paths
# under the filesystem root.
T="$(mktemp -d)" && [ -d "$T" ] || { echo "FATAL: mktemp -d made no directory. Nothing was removed." >&2; exit 3; }
trap 'rm -rf "$T"' EXIT
BOTDIR="$T/bots/canary"
mkdir -p "$BOTDIR/data"

# Run <body> in a pristine shell with the real trap installed, then report both
# the body's stdout and how many script_error rows it produced, so a case can
# assert on a captured value as well as on row count. Two values are packed into
# one string rather than returned via globals: every call site is `r=$(run_case
# …)`, and globals would let an interleaved call clobber an unread result with no
# error. bash 3.2 has no namerefs, so packing is the portable option.
#   run_case <set-opts> <body>  ->  "<captured-stdout>|<row-count>"
# `|` is safe as the delimiter only because no body here prints one; the
# `tr -d '\n'` guards a multi-line stdout no current body produces. Both are
# assumptions rather than guarantees — a body that prints `|` needs a new
# delimiter, not a workaround.
run_case() {
    local opts="$1" body="$2" out rows
    rm -f "$T/state/plane/staged/"*.batch
    out=$(
        env -i PATH="$PATH" HOME="$T" \
            CLAUDLOBBY_ROOT="$T" BOT_DIR="$BOTDIR" BOT_ID=canary FLEET_NAME=f \
            PLANE_EMIT_DISABLED=0 PLANE_SOCKET="$T/no.sock" \
            "$BASH" -c "
                set $opts
                . '$LIB_COMMON'
                install_error_trap '$BOTDIR'
                boom() { /nonexistent-command-xyz-844; }
                $body
            " 2>/dev/null
    )
    rows=$(python3 - "$T/state/plane/staged" <<'PY'
import json, pathlib, sys
print(sum(event["payload"].get("event") == "script_error"
          for path in pathlib.Path(sys.argv[1]).glob("*.batch")
          for event in json.loads(path.read_text())["events"]))
PY
    )
    printf '%s|%s' "$(printf '%s' "$out" | tr -d '\n')" "$rows"
}

rows_of() { printf '%s' "${1#*|}"; }
out_of()  { printf '%s' "${1%%|*}"; }

echo "install_error_trap — in-function failure instrumentation (#844)"

# --- the regression itself -----------------------------------------------------
# Fails on a bare `trap … ERR`: the trap is not inherited into boom(), so the
# script dies at 127 having written nothing at all.
r=$(run_case "-euo pipefail" 'boom')
assert_eq "in-function failure emits a script_error row" "1" "$(rows_of "$r")"

# Control: the same failure at top level was always instrumented. Proves the
# fixture can see rows at all, so a green above is never a false green.
r=$(run_case "-euo pipefail" '/nonexistent-command-xyz-844')
assert_eq "top-level failure still emits (control)" "1" "$(rows_of "$r")"

# Nested three frames down — functions calling functions is the shape claudlobby/_runtime_scripts/ is
# actually built out of.
r=$(run_case "-euo pipefail" 'mid() { boom; }; outer() { mid; }; outer')
assert_eq "failure three frames deep emits exactly one row" "1" "$(rows_of "$r")"

# --- deliberate tolerance must stay silent -------------------------------------
# Arming errtrace must not turn `claudlobby/_runtime_scripts/`'s 700+ guarded call sites into rows. Bash
# suppresses the ERR trap in the same contexts it suppresses errexit, and that
# suppression is inherited by callees — these pin that, since the fix is only
# safe while it holds.
r=$(run_case "-euo pipefail" 'boom || true; echo SURVIVED')
assert_eq "'f || true' emits nothing" "0" "$(rows_of "$r")"
assert_eq "'f || true' still runs on" "SURVIVED" "$(out_of "$r")"

r=$(run_case "-euo pipefail" 'if boom; then :; fi; echo SURVIVED')
assert_eq "'if f; then' emits nothing" "0" "$(rows_of "$r")"
assert_eq "'if f; then' still runs on" "SURVIVED" "$(out_of "$r")"

r=$(run_case "-euo pipefail" 'outer() { boom; }; outer || true; echo SURVIVED')
assert_eq "suppression reaches a nested callee" "0" "$(rows_of "$r")"
assert_eq "…and the nested caller still runs on" "SURVIVED" "$(out_of "$r")"

# --- a reader that stops early is no failure (#1707) ---------------------------
# grep -q stops at its first match, and the pulse's list of changed paths at its
# bound. What is still to be written then meets a closed pipe. systemd starts the
# scripts with SIGPIPE ignored, so printf fails there instead of dying, and the
# trap runs inside a process substitution too. The text is 2 MB long: grep reads
# ahead, and a pipe holds up to 1 MB where a memory page has 64 KB, so the writer
# is never done first. The writer holds descriptor 9 as well, so run_case counts
# the rows only once it has ended. The pulse reads one line past its bound, so
# the long text comes after that line.
# On Bash 3.2 a failed printf leaves its text behind, and it runs into what the
# shipped handler reads from its own commands, so that no row is written there.
# The question here is only whether the trap fires, so a handler that needs no
# such command writes the row.
early='exec 9>&1; trap "" PIPE; long=$(printf "%01000d\n" {1..2000}); mkdir -p "$CLAUDLOBBY_ROOT/state/plane/staged"
emit_script_error() { /bin/echo "{\"events\":[{\"payload\":{\"event\":\"script_error\"}}]}" > "$CLAUDLOBBY_ROOT/state/plane/staged/early-$$.batch"; }
'
r=$(run_case "-euo pipefail" "$early"'read -r -n 1 one < <(printf "%s\n" "$long"); echo "$one"')
assert_eq "a writer whose reader stops early does fail (control)" "0|1" "$r"

r=$(run_case "-euo pipefail" "$early"'pane_is_idle "Remote Control active
$long" && echo IDLE')
assert_eq "an idle pane, read to its first match, records nothing" "IDLE|0" "$r"

r=$(run_case "-euo pipefail" "$early"'pane_is_busy "esc to interrupt
$long" && echo BUSY')
assert_eq "…nor does a busy one" "BUSY|0" "$r"

r=$(run_case "-euo pipefail" "$early"'pane_is_busy "● Checking…
$long" && echo BUSY')
assert_eq "…nor one that its activity line shows as busy" "BUSY|0" "$r"

r=$(run_case "-euo pipefail" "$early"'eval "$(sed -n "/^_wip_payload()/,/^}/p" "'"$FLEET_PULSE"'")"
    OBSERVABILITY_WIP_PATHS_MAX=1
    _wip_payload "$BOT_DIR/data" canary repo " M one
 M two
 M $long" | grep -o "paths_shown.:1,.paths_total.:2002"')
assert_eq "…nor does a list of changed paths that ends at its bound" 'paths_shown":1,"paths_total":2002|0' "$r"

# --- handler must not pollute stdout -------------------------------------------
# Under errtrace the trap fires INSIDE the failing command substitution, so any
# handler stdout is captured as the caller's value. `local v=$(…)` is the shape
# that survives to use the corrupted value (the declaration's own status is 0, so
# errexit never aborts). Value must stay empty AND the row must still be written —
# asserting only the value would pass a handler that emits nothing at all.
r=$(run_case "-euo pipefail" 'f() { local v=$(boom); printf "[%s]" "$v"; }; f')
assert_eq "handler stdout never reaches the caller's value" "[]" "$(out_of "$r")"
assert_eq "…and the row is still written" "2" "$(rows_of "$r")"

# The case above runs the shipped handler, which writes no stdout — so it passes
# with or without the redirect and proves nothing on its own (verified: deleting
# the redirect left every other case green). The redirect exists to bound a
# handler that DOES print, so the test has to supply one. Shadowing
# emit_script_error works because the trap body resolves the name at fire time.
r=$(run_case "-euo pipefail" \
    'emit_script_error() { echo HANDLER-NOISE; }
     f() { local v=$(boom); printf "[%s]" "$v"; }; f')
assert_eq "a noisy handler still cannot corrupt the value" "[]" "$(out_of "$r")"

# The redirect bounds the dangerous CONTEXT (a trap firing inside an arbitrary
# command substitution), but the property it leans on — emit_script_error writes
# nothing to stdout — belongs to the function, and notify-behind.sh already calls
# it directly with no redirect of its own. Pin the function's own contract so a
# debug echo added inside emit_script_error/emit_fleet_event is caught here,
# rather than downstream as a value that quietly became the handler's output.
# Paired with the row assertion: a function that did nothing at all would also
# print nothing.
r=$(run_case "-euo pipefail" 'v=$(emit_script_error "$BOT_DIR" direct 1 probe); printf "[%s]" "$v"')
assert_eq "emit_script_error itself writes no stdout" "[]" "$(out_of "$r")"
assert_eq "…while still writing its row" "1" "$(rows_of "$r")"

# --- command substitution emits per frame, by design ---------------------------
# A failing substitution reports TWICE: once at the true failure line (the trap
# firing inside the substitution's own subshell) and once at the line of the
# substitution itself in the parent, which errexit cannot abort on because the
# enclosing command's status is its own. Both rows are true and carry different
# line numbers, so this is characterised rather than deduped — dedup would cost
# handler state to lose the more precise of the two.
#
# Pinned because `echo "$(…)"` is a shape claudlobby/_runtime_scripts/ actually contains (~64 sites), so
# this is the change's real new-row source: silent today, two rows and a
# still-running script after. A future change that starts collapsing or dropping
# one of these should have to say so out loud.
r=$(run_case "-euo pipefail" 'f() { echo "$(boom)"; }; f')
assert_eq "failing substitution emits at both frames" "2" "$(rows_of "$r")"
r=$(run_case "-euo pipefail" 'f() { echo "$(boom)"; }; f || true')
# Bash 3.2 cannot see the parent's `|| true` inside this substitution: a bare
# native ERR trap also fires twice. Characterize the shell separately so this
# assertion cannot accidentally make a missing fleet breadcrumb look green.
native_traps=$("$BASH" -c 'set -Ee; trap '\''printf "ERR\n" >&2'\'' ERR; boom() { false; }; f() { echo "$(boom)"; }; f || true' 2>&1)
native_rows=$(printf '%s\n' "$native_traps" | grep -c '^ERR$' || true)
if [ "${BASH_VERSINFO[0]}" -lt 4 ]; then
    expected_native_rows=2
else
    expected_native_rows=0
fi
assert_eq "native Bash nested-substitution trap count" "$expected_native_rows" "$native_rows"
assert_eq "nested-substitution rows follow native Bash semantics" "$native_rows" "$(rows_of "$r")"

echo
echo "  $PASS/$TOTAL passed"
[ "$FAIL" -eq 0 ] || { echo "  $FAIL FAILED"; exit 1; }
