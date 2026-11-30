#!/usr/bin/env bash
# tests/test_update_claude_code.sh — smoke tests for update script
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_DIR="$SCRIPT_DIR/../claudlobby/_runtime_scripts"
PASS=0; FAIL=0; TOTAL=0

assert_eq() {
    TOTAL=$((TOTAL + 1))
    local desc="$1" expected="$2" actual="$3"
    if [ "$expected" = "$actual" ]; then
        echo "  PASS: $desc"; PASS=$((PASS + 1))
    else
        echo "  FAIL: $desc (expected '$expected', got '$actual')"; FAIL=$((FAIL + 1))
    fi
}

echo "=== update-claude-code.sh structure tests ==="

# Test 1: script exists
assert_eq "update script exists" "true" "$([ -f "$LIB_DIR/update-claude-code.sh" ] && echo true || echo false)"

# Test 2: script sources lib-common.sh
assert_eq "sources lib-common.sh" "true" "$(grep -q 'lib-common.sh' "$LIB_DIR/update-claude-code.sh" && echo true || echo false)"

# Test 3: script uses strict mode
assert_eq "uses strict mode" "true" "$(grep -q 'set -euo pipefail' "$LIB_DIR/update-claude-code.sh" && echo true || echo false)"

# Test 4: script detects system vs user install path
assert_eq "detects system vs user install" "true" "$(grep -q '/usr/' "$LIB_DIR/update-claude-code.sh" && echo true || echo false)"

# Test 5: script compares versions before bouncing
assert_eq "compares old vs new version" "true" "$(grep -q 'old_version.*new_version' "$LIB_DIR/update-claude-code.sh" && echo true || echo false)"

# Test 6: download-only — the update script never bounces bots itself
assert_eq "download-only (no bot restart)" "false" "$(grep -q 'spin-up-bot.sh' "$LIB_DIR/update-claude-code.sh" && echo true || echo false)"

echo ""
echo "=== #635: targets the binary the FLEET launches, not this script's PATH ==="

# Source the real resolver with a private HOME and an empty environment. The
# default fleet PATH must keep system binaries ahead of user-installed copies;
# managed-install prefixes are absent here, and no Claude/npm command is run.
_T="$(mktemp -d)"; trap 'rm -rf "$_T"' EXIT
mkdir -p "$_T/home"
_fleet_path="$(env -i HOME="$_T/home" bash -c '. "$1"; fleet_launch_path' _ "$LIB_DIR/lib-common.sh")"
_usr_pos="$(awk -v s="$_fleet_path" 'BEGIN{print index(s, "/usr/bin")}')"
_npm_pos="$(awk -v s="$_fleet_path" 'BEGIN{print index(s, ".npm-global")}')"
assert_eq "fleet PATH default orders /usr/bin before ~/.npm-global" "true" \
    "$([ "$_usr_pos" -gt 0 ] && [ "$_npm_pos" -gt 0 ] && [ "$_usr_pos" -lt "$_npm_pos" ] && echo true || echo false)"

# The fleet PATH default orders SYSTEM dirs before the user prefixes — the bug
# was resolving via this script's npm-first PATH (~/.npm-global) while the fleet
# runs /usr/bin/claude, so the update maintained a shadow the fleet never ran.
# The resolver is shared by this job and start-bot.sh.

# --- hermetic behavioral harness --------------------------------------------
# TWO layers of containment (review finding 1 — the old test had exactly one, so
# deleting the resolver's CLAUDE_BIN branch escalated into a REAL global install
# on the reviewer's Pi):
#   1. npm stub in $HOME/.local/bin — update-claude-code.sh rebuilds PATH as
#      "$HOME/.local/bin:$HOME/.npm-global/bin:$_HOMEBREW/bin:$PATH", so a stub
#      anywhere else loses the race to a real (homebrew) npm.
#   2. CLAUDE_UPDATE_FLEET_PATH pinned at an EMPTY dir on the CLAUDE_BIN run — so
#      if the CLAUDE_BIN branch ever regresses, fleet-PATH resolution finds
#      nothing and the run fails CLOSED (no real claude → no sudo → no real npm),
#      instead of falling through to whatever host runs the suite.
# HOME is the throwaway, so both layers are self-contained.
mkdir -p "$_T/root" "$_T/root2" "$_T/home/.local/bin" "$_T/empty" "$_T/sysbin" "$_T/userbin"
cat > "$_T/home/.local/bin/npm" <<EOF
#!/bin/bash
echo "npm-stub called: \$*" >> "$_T/npm.calls"
exit 0
EOF
chmod +x "$_T/home/.local/bin/npm"
_mkclaude() { printf '#!/bin/bash\necho "%s (Claude Code)"\n' "$2" > "$1"; chmod +x "$1"; }
_mkclaude "$_T/fakeclaude" "9.9.9"
_mkclaude "$_T/sysbin/claude" "1.1.1"
_mkclaude "$_T/userbin/claude" "2.2.2"

# (a) CLAUDE_BIN is honored — the same override start-bot.sh launches with (fleet_claude_bin).
#     Replaces the old bare `grep CLAUDE_BIN` decoy, which passed even with the
#     real check deleted because the word also appears in a comment (finding 2).
: > "$_T/npm.calls"
CLAUDLOBBY_ROOT="$_T/root" HOME="$_T/home" CLAUDE_BIN="$_T/fakeclaude" \
    CLAUDE_UPDATE_FLEET_PATH="$_T/empty" \
    bash "$LIB_DIR/update-claude-code.sh" testfleet >/dev/null 2>&1 || true
_log="$_T/root/state/claude-update.log"
assert_eq "CLAUDE_BIN is the resolved target" "true" \
    "$([ -f "$_log" ] && grep -q "target: $_T/fakeclaude" "$_log" && echo true || echo false)"
assert_eq "version read from the CLAUDE_BIN binary (9.9.9)" "true" \
    "$([ -f "$_log" ] && grep -q "current: 9.9.9" "$_log" && echo true || echo false)"
assert_eq "npm install invoked via the stub (no real download)" "true" \
    "$([ -f "$_T/npm.calls" ] && grep -q 'install -g @anthropic-ai/claude-code@latest' "$_T/npm.calls" && echo true || echo false)"

# (b) fleet-PATH ORDERING via a REAL command -v resolution (not a string-index
#     check): CLAUDE_BIN unset, a fake claude in both a "system" and a "user"
#     dir — the resolver must pick the system-first one. This is the behavioral
#     coverage the ordering half of the fix previously lacked.
CLAUDLOBBY_ROOT="$_T/root2" HOME="$_T/home" \
    CLAUDE_UPDATE_FLEET_PATH="$_T/sysbin:$_T/userbin" \
    bash "$LIB_DIR/update-claude-code.sh" testfleet >/dev/null 2>&1 || true
_log2="$_T/root2/state/claude-update.log"
assert_eq "fleet-PATH resolution prefers the system-first binary (1.1.1, not 2.2.2)" "true" \
    "$([ -f "$_log2" ] && grep -q "current: 1.1.1" "$_log2" && grep -q "target: $_T/sysbin/claude" "$_log2" && echo true || echo false)"

# (c) No timeout/gtimeout (stock macOS): the version cannot be BOUNDED, which is
#     this job's missing prerequisite, not a binary that cannot run. The run skips
#     distinctly: no false "CANNOT RUN", no failure alert, and nothing installed.
mkdir -p "$_T/notimeout" "$_T/root3"
# A name already linked is skipped, a link to nothing included. Where /bin is
# /usr/bin each name comes twice, and `-e` is false for a link to nothing, so
# on the Ubuntu 26.04 runner image the second `ln` of grub-ntldr-img failed
# with "Already exists" (#2930).
for _d in /usr/bin /bin; do
    for _f in "$_d"/*; do
        _n="${_f##*/}"
        case "$_n" in timeout|gtimeout) continue ;; esac
        [ -e "$_T/notimeout/$_n" ] || [ -L "$_T/notimeout/$_n" ] || ln -s "$_f" "$_T/notimeout/$_n"
    done
done
: > "$_T/npm.calls"
_rc3=0
PATH="$_T/notimeout" CLAUDLOBBY_ROOT="$_T/root3" HOME="$_T/home" CLAUDE_BIN="$_T/fakeclaude" \
    CLAUDE_UPDATE_FLEET_PATH="$_T/empty" \
    "$BASH" "$LIB_DIR/update-claude-code.sh" testfleet >/dev/null 2>&1 || _rc3=$?
_log3="$_T/root3/state/claude-update.log"
assert_eq "no timeout/gtimeout: run skips cleanly (rc 0)" "0" "$_rc3"
assert_eq "no timeout/gtimeout: skip names the missing bound" "true" \
    "$([ -f "$_log3" ] && grep -q "UPDATE skipped — the claude version probe cannot be bounded" "$_log3" && echo true || echo false)"
assert_eq "no timeout/gtimeout: never reports the binary as unable to run" "false" \
    "$([ -f "$_log3" ] && grep -Eq "CANNOT RUN|cannot run before|UPDATE FAILED" "$_log3" && echo true || echo false)"
assert_eq "no timeout/gtimeout: nothing installed" "" "$(cat "$_T/npm.calls")"

echo ""
echo "=== composed host-job spine (system.yaml claude-update) ==="
# The self-generating installer is retired; the unit semantics live in
# system.yaml host.jobs and are emitted by compose_host_timers (also
# asserted by pytest in tests/test_system_defaults.py — CI-enforced there).
SYSTEM_YAML="$SCRIPT_DIR/../claudlobby/system.yaml"

# Test 7: host job declared
assert_eq "system.yaml declares claude-update host job" "true" "$(grep -q 'claude-update:' "$SYSTEM_YAML" && echo true || echo false)"

# Test 8: daily at 04:00
assert_eq "timer fires at 04:00" "true" "$(grep -q '04:00:00' "$SYSTEM_YAML" && echo true || echo false)"

# Test 9: 10min jitter
assert_eq "timer has 10min jitter" "true" "$(grep -q 'randomized_delay: 600' "$SYSTEM_YAML" && echo true || echo false)"

# Test 10: persistent catch-up of missed runs
assert_eq "timer is persistent" "true" "$(grep -q 'persistent: true' "$SYSTEM_YAML" && echo true || echo false)"

echo ""
echo "=== Results: $PASS/$TOTAL passed, $FAIL failed ==="
[ "$FAIL" -eq 0 ] || exit 1
