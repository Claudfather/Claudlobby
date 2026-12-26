#!/usr/bin/env bash
# tests/test_orphan_browser_reaper.sh — orphan-browser-reaper selection contract.
# Real awk/grep + a stubbed `ps` (canned process tables): asserts WHICH processes
# the reaper selects, which is the whole safety surface — a false positive kills
# someone's working browser, a false negative is the #807 leak coming back.
#
# Every case runs --dry-run, so nothing is killed and no FLEET NOTICE is emitted.
# Belt and braces on top of that: hermetic under env -i with a scratch
# CLAUDLOBBY_ROOT and stubbed tmux/tg-post, so even a regression that reached the
# alert path could not touch a real manager session or leak a bot token. A test
# must never push fleet-wide notices.
#
# Standalone bash (not pytest-collected); runs under macOS /bin/bash (3.2).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_DIR="$SCRIPT_DIR/../claudlobby/_runtime_scripts"
PASS=0; FAIL=0; TOTAL=0

assert_eq() {
    TOTAL=$((TOTAL + 1)); local d="$1" e="$2" a="$3"
    if [ "$e" = "$a" ]; then
        echo "  PASS: $d"; PASS=$((PASS + 1))
    else
        echo "  FAIL: $d (expected '$e', got '$a')"; FAIL=$((FAIL + 1))
    fi
}

T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin" "$T/native" "$T/root/state/logs"
for helper in orphan-browser-reaper.sh lib-common.sh supervisor.sh cli-context.sh plane-emit.sh plane-socket-client.py; do
    if [ "$helper" = plane-socket-client.py ]; then
        # Resolve the shared policy beside the real client, as an installed pair.
        ln -s "$LIB_DIR/$helper" "$T/native/$helper"
    else
        cp "$LIB_DIR/$helper" "$T/native/$helper"
    fi
done
REAPER="$T/native/orphan-browser-reaper.sh"
ROOT="$T/root"
LOG="$ROOT/state/logs/orphan-browser-reaper.log"

# Stub ps. Two call shapes must be told apart:
#   ps -o ppid= -p <pid>                       (ancestor walk) -> empty, ends the walk
#   ps -u <user> -o pid=,ppid=,etime=,rss=,comm=  (the snapshot) -> $PSTABLE
cat > "$T/bin/ps" <<'STUB'
#!/bin/bash
printf '%s\n' "$*" >> "${PS_CALLS:-/dev/null}"
for a in "$@"; do
    if [ "$a" = "-p" ]; then exit 0; fi
done
printf '%s\n' "${PSTABLE:-}"
STUB
# Stub the alert path so a regression can never reach a real session/token.
printf '#!/bin/bash\nexit 0\n' > "$T/bin/tmux"
printf '#!/bin/bash\nexit 0\n' > "$T/native/tg-post.sh"
cat > "$T/bin/uname" <<'STUB'
#!/bin/bash
printf '%s\n' "${TEST_UNAME:-Linux}"
STUB
chmod +x "$T/bin/ps" "$T/bin/tmux" "$T/bin/uname" "$T/native/tg-post.sh"

# run_case <ps-table> [extra args...] -> log text on stdout
run_case() {
    local table="$1"; shift
    : > "$LOG"
    : > "$T/ps-calls"
    env -i PLANE_EMIT_DISABLED=1 HOME="$T" PATH="$T/bin:/usr/bin:/bin" CLAUDLOBBY_ROOT="$ROOT" \
        PSTABLE="$table" TEST_UNAME="${TEST_UNAME:-Linux}" PS_CALLS="$T/ps-calls" \
        BROWSER_SCAN_PROC="$T/proc" \
        bash "$REAPER" --dry-run "$@" >/dev/null 2>&1 || true
    cat "$LOG"
}

# proc_of <pid> <unit> <command line> [NAME=VALUE...]: what /proc shows of a browser.
# Its cgroup; its command line, the one string that Chromium makes of it ("" = it
# cannot be read); and its environment, only NUL bytes when none is given, as
# Chromium leaves it where it reaches the session bus.
proc_of() {
    local dir="$T/proc/$1" unit="$2" line="$3"; shift 3
    mkdir -p "$dir"
    printf '0::/user.slice/user-1000.slice/user@1000.service/app.slice/%s\n' "$unit" > "$dir/cgroup"
    [ -z "$line" ] || printf '%s\0' "$line" > "$dir/cmdline"
    if [ $# -gt 0 ]; then printf '%s\0' "$@"; else head -c 64 /dev/zero; fi > "$dir/environ"
}

# selected <log> <pid> -> "yes"/"no"
selected() {
    case "$1" in
        *"pid=$2 "*) printf 'yes' ;;
        *)           printf 'no' ;;
    esac
}

echo "orphan-browser-reaper: selection contract"

# --- 1. the #807 shapes: orphaned browser, both parent flavors ---------------
# 4001 is parented to init (pid 1). 4002 is parented to a subreaper: systemd
# --user adopts what runs outside a bot session, so its ppid is NOT 1 -- the shape
# a naive `ppid == 1` test misses, which on a systemd host is the common one.
# 4003 was orphaned inside a bot session, so the bot's own subreaper (#2158)
# adopted it.
TABLE_ORPHANS=' 4001     1 10:00:00 512000 chromium
 4002   960 10:00:00 512000 chromium
 4003   970 10:00:00 512000 chromium
  970   960 1-00:00:00   9000 bot-subreaper
  960     1 6-09:00:00   7952 systemd'
out=$(run_case "$TABLE_ORPHANS")
assert_eq "orphan parented to init is selected"      yes "$(selected "$out" 4001)"
assert_eq "orphan adopted by subreaper is selected"  yes "$(selected "$out" 4002)"
assert_eq "orphan adopted by a bot's subreaper is selected" yes "$(selected "$out" 4003)"

# --- 2. a browser with a live parent is someone's session --------------------
TABLE_LIVE=' 4010  4009 10:00:00 512000 chromium
 4009     1 10:00:00  20000 node'
out=$(run_case "$TABLE_LIVE")
assert_eq "browser with a live parent is NOT selected" no "$(selected "$out" 4010)"

# --- 3. age gate -------------------------------------------------------------
TABLE_YOUNG=' 4020     1 00:30 512000 chromium'
out=$(run_case "$TABLE_YOUNG")
assert_eq "orphan younger than the threshold is NOT selected" no "$(selected "$out" 4020)"
out=$(run_case "$TABLE_YOUNG" --max-age-hours 0)
assert_eq "same orphan IS selected at threshold 0"            yes "$(selected "$out" 4020)"
# A threshold with a leading zero is read in base 10.
TABLE_100H=' 4021     1 4-04:00:00 512000 chromium'
out=$(run_case "$TABLE_100H" --max-age-hours 0120)
assert_eq "0120 is 120 h: a 100 h orphan is NOT selected" no "$(selected "$out" 4021)"
out=$(run_case "$TABLE_100H" --max-age-hours 090)
assert_eq "090 is 90 h: a 100 h orphan IS selected" yes "$(selected "$out" 4021)"

# --- 4. the pattern is anchored over the basename ----------------------------
# A substring match would reap all three of these; they are ordinary processes.
TABLE_NEARMISS=' 4030     1 10:00:00 1000 chrome-notes.sh
 4031     1 10:00:00 1000 playwright-tests
 4032     1 10:00:00 1000 not-chromium'
out=$(run_case "$TABLE_NEARMISS")
assert_eq "chrome-notes.sh is NOT selected"  no "$(selected "$out" 4030)"
assert_eq "playwright-tests is NOT selected" no "$(selected "$out" 4031)"
assert_eq "not-chromium is NOT selected"     no "$(selected "$out" 4032)"

# --- 4b. Playwright's headless browser has two names -------------------------
# 4035 is an older build's. 4036 is a newer one's, chrome-headless-shell: the reaper
# reads a process's comm, which Linux cuts at 15 characters. 4037 belongs to a task
# that still runs. 4039 has lost its launcher at 46 minutes, which is the limit that
# systemd sets on a render's scope by default.
TABLE_SHELLS=' 4035     1 22:00:00 512000 headless_shell
 4036     1 22:00:00 512000 chrome-headless
 4037  4038 22:00:00 512000 chrome-headless
 4038     1 22:00:00  20000 node
 4039     1    46:00 512000 chrome-headless'
out=$(run_case "$TABLE_SHELLS")
assert_eq "headless_shell is selected"                    yes "$(selected "$out" 4035)"
assert_eq "chrome-headless-shell is, by its cut name"     yes "$(selected "$out" 4036)"
assert_eq "one with a live parent is NOT selected"        no  "$(selected "$out" 4037)"
assert_eq "nor is one that is 46 minutes old"             no  "$(selected "$out" 4039)"

# --- 5. launchd ancestry cannot prove a browser is orphaned ------------------
# On the real host, the former ppid=1 rule selected desktop Google Chrome,
# ChatGPT for Chrome and crashpad helpers. Even --pattern must not re-arm it.
TABLE_MACOS=' 4040     1 10:00:00 512000 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
out=$(TEST_UNAME=Darwin run_case "$TABLE_MACOS" --pattern '.*')
assert_eq "Darwin desktop Chrome is never selected" no "$(selected "$out" 4040)"
case "$out" in
    *"Darwin"*"disabled"*) assert_eq "Darwin no-op is diagnosed" yes yes ;;
    *)                       assert_eq "Darwin no-op is diagnosed" yes no ;;
esac
assert_eq "Darwin no-op does not inspect the process table" "" "$(cat "$T/ps-calls")"

# The scheduled job does not pass --dry-run. Exercise that path too with a
# nonexistent pid, so even a regression cannot signal a real desktop process.
: > "$LOG"
: > "$T/ps-calls"
env -i PLANE_EMIT_DISABLED=1 HOME="$T" PATH="$T/bin:/usr/bin:/bin" CLAUDLOBBY_ROOT="$ROOT" \
    PSTABLE=' 99999999 1 10:00:00 512000 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome' \
    TEST_UNAME=Darwin PS_CALLS="$T/ps-calls" \
    bash "$REAPER" --pattern '.*' >/dev/null 2>&1
out=$(cat "$LOG")
case "$out" in
    *"Darwin"*"disabled"*) assert_eq "Darwin scheduled run is a diagnosed no-op" yes yes ;;
    *)                       assert_eq "Darwin scheduled run is a diagnosed no-op" yes no ;;
esac
assert_eq "Darwin scheduled run does not inspect processes" "" "$(cat "$T/ps-calls")"

# --- 6. descendants go with the root ----------------------------------------
# The #807 leak was 18 processes in one tree. Renderers/crashpad helpers point at
# the browser, not at init, so root-only reaping frees a fraction and leaves the
# rest to be adopted and reaped a run later. 4052 is a grandchild: the closure
# must be transitive, not one level.
TABLE_TREE=' 4050     1 10:00:00 100000 chromium
 4051  4050 10:00:00 200000 sleep
 4052  4051 10:00:00 200000 cat
 4060     1 10:00:00  10000 sleep'
out=$(run_case "$TABLE_TREE")
assert_eq "doomed root is selected"                    yes "$(selected "$out" 4050)"
assert_eq "child of a doomed root goes with it"        yes "$(selected "$out" 4051)"
assert_eq "grandchild goes too (transitive closure)"   yes "$(selected "$out" 4052)"
assert_eq "unrelated orphan sleep is NOT selected"     no  "$(selected "$out" 4060)"

# --- 7. etime parsing --------------------------------------------------------
# [[DD-]HH:]MM:SS. etimes(1) would be simpler but is procps-only (absent on macOS).
TABLE_ETIME=' 4070     1 2-03:04:05 1000 chromium
 4071     1     07:00 1000 chromium'
out=$(run_case "$TABLE_ETIME" --max-age-hours 24)
assert_eq "DD-HH:MM:SS parses as > 24h"        yes "$(selected "$out" 4070)"
assert_eq "MM:SS parses as minutes, not hours" no  "$(selected "$out" 4071)"

# --- 8. the reaper never selects itself -------------------------------------
# comm-matching (never a cmdline pattern) is what makes this structural, but the
# protected-pid guard is asserted too: a reaper that can kill its own process
# group is worse than the leak it cleans up.
TABLE_SELF=' 1     1 10:00:00 1000 chromium'
out=$(run_case "$TABLE_SELF" --max-age-hours 0)
assert_eq "pid 1 is never selected" no "$(selected "$out" 1)"

# --- 8b. a desktop app's own browser is a person's (#2678) -------------------
# The user manager adopts a desktop app whose launcher ended, as it adopts a browser
# left behind, and Chromium puts itself into an app scope wherever it reaches the
# session bus.
# 4080 (with its child 4081) is a person's. 4082 is an automation's: its line has a
# flag, here as separate parts, and its environment can be read. 4083 lost its
# session, and the bot's subreaper adopted it. 4084 is in no app unit. 4085 has no
# flag, and the bot that its environment names is for the log alone. 4086 starts
# with the desktop session, in a service, whose parent is the user manager from the
# start. 4087's command line cannot be read. 4088 is a person's too: its debugging
# port was set by hand, and only the address of its page names a flag. 4090 to 4094
# have one flag each and nothing else to go by.
TABLE_DESKTOP=' 4080   960 22:00:00 512000 chromium
 4081  4080 22:00:00 512000 chromium
 4082   960 22:00:00 512000 chromium
 4083   970 22:00:00 512000 chromium
 4084   960 22:00:00 512000 chromium
 4085   960 22:00:00 512000 chromium
 4086   960 22:00:00 512000 chromium
 4087   960 22:00:00 512000 chromium
 4088   960 22:00:00 512000 chromium
 4090   960 22:00:00 512000 chromium
 4091   960 22:00:00 512000 chromium
 4092   960 22:00:00 512000 chromium
 4093   960 22:00:00 512000 chromium
 4094   960 22:00:00 512000 chromium
  970   960 1-00:00:00   9000 bot-subreaper
  960     1 6-09:00:00   7952 systemd'
PLAIN='/usr/lib/chromium/chromium --no-default-browser-check --ozone-platform=wayland'
proc_of 4080 app-org.chromium.Chromium-4080.scope "$PLAIN"
proc_of 4081 app-org.chromium.Chromium-4080.scope "$PLAIN --type=renderer"
proc_of 4082 app-org.chromium.Chromium-4082.scope "" HOME=/home/user BOT_DIR=/srv/f/runtime/bots/w1
printf '%s\0' /usr/lib/chromium/chromium --headless=new about:blank > "$T/proc/4082/cmdline"
proc_of 4083 app-org.chromium.Chromium-4083.scope "$PLAIN"
proc_of 4084 session-c2.scope "$PLAIN"
proc_of 4085 app-org.chromium.Chromium-4085.scope "$PLAIN" HOME=/home/user BOT_DIR=/srv/f/runtime/bots/w1
proc_of 4086 app-chromium@autostart.service "$PLAIN"
proc_of 4087 app-org.chromium.Chromium-4087.scope ""
proc_of 4088 app-org.chromium.Chromium-4088.scope "$PLAIN --remote-debugging-port=9222 https://example.com/?q=--headless"
FLAGS=(--headless --headless=new --enable-automation --remote-debugging-pipe --remote-debugging-port=0)
for i in 0 1 2 3 4; do
    proc_of "409$i" "app-org.chromium.Chromium-409$i.scope" "$PLAIN ${FLAGS[$i]} about:blank"
done
out=$(run_case "$TABLE_DESKTOP")
assert_eq "a desktop app's own browser is NOT selected"      no  "$(selected "$out" 4080)"
assert_eq "nor is a child of it"                             no  "$(selected "$out" 4081)"
assert_eq "nor one that starts with the desktop session"     no  "$(selected "$out" 4086)"
assert_eq "nor one with a debugging port set by hand"        no  "$(selected "$out" 4088)"
assert_eq "nor one whose command line cannot be read"        no  "$(selected "$out" 4087)"
assert_eq "nor one that only its environment ties to a bot"  no  "$(selected "$out" 4085)"
assert_eq "one with an automation flag among its parts IS"   yes "$(selected "$out" 4082)"
for i in 0 1 2 3 4; do
    assert_eq "one with ${FLAGS[$i]} and a blank environment IS" yes "$(selected "$out" "409$i")"
done
assert_eq "one a bot's subreaper adopted IS, flag or not"    yes "$(selected "$out" 4083)"
assert_eq "one outside an app unit IS, flag or not"          yes "$(selected "$out" 4084)"
assert_eq "the log says which browser was left, and why" 1 \
    "$(grep -c "LEFT — browser 4080 .*(app-org.chromium.Chromium-4080.scope): no automation flag found, parent systemd, bot -$" <<<"$out")"
assert_eq "and its bot where the environment names one" 1 \
    "$(grep -c "LEFT — browser 4085 .*, bot w1$" <<<"$out")"
assert_eq "the log names a reaped root's parent, unit, flag and bot" 1 \
    "$(grep -c 'root 4082: parent systemd, unit app-org.chromium.Chromium-4082.scope, flag --headless=new, bot w1$' <<<"$out")"

# --- 9. dry-run emits nothing beyond the log --------------------------------
out=$(run_case "$TABLE_ORPHANS")
case "$out" in
    *"DRY-RUN"*) assert_eq "dry-run says so and kills nothing" yes yes ;;
    *)           assert_eq "dry-run says so and kills nothing" yes no ;;
esac
case "$out" in
    *"REAPED"*) assert_eq "dry-run never logs a reap" yes no ;;
    *)          assert_eq "dry-run never logs a reap" yes yes ;;
esac

echo
echo "  $PASS/$TOTAL passed"
[ "$FAIL" -eq 0 ] || exit 1
