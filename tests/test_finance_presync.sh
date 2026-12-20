#!/usr/bin/env bash
# tests/test_finance_presync.sh — the example pre-briefing script refuses to run
# until API_BASE is set.
#
# As shipped, API_BASE is a reserved example host, and the script must stop
# before it loads lib-common.sh or ~/.env and before it makes a folder. It stops
# by the host name, so an example host with a path still stops, and a copy with
# every example address replaced goes on. A copy that goes on must make both
# requests. Each case runs a copy in a temp tree, with a throwaway HOME and a
# stand-in curl first on PATH, so nothing is sent and nothing is written in the
# checkout.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_DIR="$SCRIPT_DIR/../claudlobby/_runtime_scripts"
SHIPPED="$LIB_DIR/personal/finance-presync.sh"
PASS=0; FAIL=0; TOTAL=0

assert_eq() {
    TOTAL=$((TOTAL + 1))
    local desc="$1" expected="$2" actual="$3"
    if [ "$expected" = "$actual" ]; then
        echo "  PASS: $desc"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: $desc (expected '$expected', got '$actual')"
        FAIL=$((FAIL + 1))
    fi
}

present() { if [ -e "$1" ]; then echo yes; else echo no; fi; }
lines() { grep -c -- "$1" "$2" || true; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

mkdir -p "$WORK/bin"
printf '%s\n' '#!/bin/sh' 'printf "%s\n" "$*" >> "$CURL_LOG"' > "$WORK/bin/curl"
chmod +x "$WORK/bin/curl"

# new_home DIR: a HOME whose .env leaves a marker when it is loaded.
new_home() {
    mkdir -p "$1"
    printf '%s\n' ': > "$HOME/env-was-loaded"' > "$1/.env"
}

# run_in HOME SCRIPT: run SCRIPT as cron would. The proxy settings point at a
# closed local port, so a request that got past the stand-in would stay here.
run_in() {
    env HOME="$1" CURL_LOG="$1/curl.log" PATH="$WORK/bin:$PATH" API_TOKEN=unused \
        http_proxy=http://127.0.0.1:9 https_proxy=http://127.0.0.1:9 \
        "$2" > "$1/out" 2> "$1/err"
}

# run_copy NAME EDIT: a copy of the runtime scripts in $WORK/NAME, its script
# changed by the sed program EDIT, run with a HOME of its own. Sets rc.
run_copy() {
    cp -Rp "$LIB_DIR" "$WORK/$1"
    rm -rf "$WORK/$1/personal/data"
    sed "$2" "$SHIPPED" > "$WORK/$1/personal/finance-presync.sh"
    new_home "$WORK/$1-home"
    rc=0; run_in "$WORK/$1-home" "$WORK/$1/personal/finance-presync.sh" || rc=$?
}

echo "=== as shipped, it stops before it loads or makes anything ==="
mkdir -p "$WORK/a/personal"
cp -p "$SHIPPED" "$WORK/a/personal/"
printf '%s\n' ': > "$HOME/lib-was-loaded"' > "$WORK/a/lib-common.sh"
new_home "$WORK/a-home"
before=$(find "$WORK/a" "$WORK/a-home" -type d | LC_ALL=C sort)
rc=0; run_in "$WORK/a-home" "$WORK/a/personal/finance-presync.sh" || rc=$?
assert_eq "it ends non-zero" yes "$([ "$rc" -ne 0 ] && echo yes || echo no)"
assert_eq "stderr is one line" 1 "$(lines '' "$WORK/a-home/err")"
assert_eq "the line names the file and the variable" 1 \
    "$(lines 'finance-presync\.sh.*API_BASE' "$WORK/a-home/err")"
assert_eq "lib-common.sh is not loaded" no "$(present "$WORK/a-home/lib-was-loaded")"
assert_eq "~/.env is not loaded" no "$(present "$WORK/a-home/env-was-loaded")"
assert_eq "curl is not called" no "$(present "$WORK/a-home/curl.log")"
assert_eq "no folder is made" "$before" \
    "$(find "$WORK/a" "$WORK/a-home" -type d | LC_ALL=C sort)"

echo "=== with API_BASE set, it goes on and makes both requests ==="
run_copy b 's|^API_BASE=.*|API_BASE="https://stub.invalid"|'
assert_eq "it ends zero" 0 "$rc"
assert_eq "curl is called twice" 2 "$(lines '' "$WORK/b-home/curl.log")"
assert_eq "once for the portfolio" 1 \
    "$(lines 'https://stub\.invalid/v1/portfolio' "$WORK/b-home/curl.log")"
assert_eq "once for the transactions" 1 \
    "$(lines 'https://stub\.invalid/v1/transactions?since=' "$WORK/b-home/curl.log")"
assert_eq "~/.env is loaded" yes "$(present "$WORK/b-home/env-was-loaded")"
assert_eq "the snapshot folder is made" yes "$(present "$WORK/b/personal/data/snapshots")"

echo "=== with a path after the example host, it still stops ==="
run_copy c 's|^API_BASE=.*|API_BASE="https://api.example.com/v2"|'
assert_eq "it ends non-zero" yes "$([ "$rc" -ne 0 ] && echo yes || echo no)"
assert_eq "~/.env is not loaded" no "$(present "$WORK/c-home/env-was-loaded")"
assert_eq "curl is not called" no "$(present "$WORK/c-home/curl.log")"

echo "=== with every example address replaced, it goes on ==="
run_copy d 's|https://api\.example\.com|https://stub.invalid|g'
assert_eq "it ends zero" 0 "$rc"
assert_eq "both requests go to the new address" 2 \
    "$(lines 'https://stub\.invalid/v1/' "$WORK/d-home/curl.log")"

echo
echo "=== $PASS passed, $FAIL failed, $TOTAL total ==="
[ "$FAIL" -eq 0 ]
