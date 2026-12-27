#!/usr/bin/env bash
# claude-version.sh — the Claude Code version, as a standalone query door (#1772).
#
# Prints the measured version (X.Y.Z) and exits 0. When the version cannot be
# measured it prints NOTHING on stdout, says why on stderr and exits 3. There is
# no sentinel: an "unavailable", an "unknown" or a 0.0.0 on stdout is exactly
# the value this door exists to keep a consumer from recording as a version.
#
# There is no logic here. The predicate is measure_claude_version in
# lib-common.sh, the reader the update job gates on, and this file exists so a
# non-bash consumer (the compositor's registry scan, via
# claudlobby/claude_version.py) asks the runtime its own question instead of
# keeping a second copy of the answer: the env-tiers.sh pattern.
#
# Usage: claude-version.sh [--report] [<binary>]
#   With no argument: the binary the fleet launches (fleet_claude_path: CLAUDE_BIN,
#   else a browser installation's pinned provider, else the staged fleet link,
#   else `claude` on the launch PATH). CLAUDLOBBY_ROOT, CLAUDLOBBY_INSTALLATION,
#   HOME and CLAUDE_BIN are read from the environment exactly as start-bot.sh
#   reads them.
# --report: the same measurement with what surrounds it, as key=value lines, for
#   `host doctor` (#1639): source (env, setup, staged or path; only with no
#   binary named), path, launch_path, state (measured, failed, unread or
#   missing), then version, or why on one line. unread says the measurement did
#   not happen, which says nothing against the binary. It exits 0 in every state.
# Exit: 0 measured · 3 could not measure (the reason on stderr) · 2 usage.
set -uo pipefail
report=""
if [ "${1:-}" = "--report" ]; then
    report=1
    shift
fi
if [ "$#" -gt 1 ]; then
    printf 'usage: claude-version.sh [--report] [<binary>]\n' >&2
    exit 2
fi
LIB_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"
# lib-common arms set -e on its caller; this door reports a failure, never dies of one.
set +e
if [ -n "$report" ]; then
    if [ "$#" -gt 0 ]; then
        path="$1"
    else
        printf 'source=%s\n' "$(fleet_claude_source)"
        path="$(fleet_claude_path)"
    fi
    printf 'path=%s\nlaunch_path=%s\n' "$path" "$(fleet_launch_path)"
    if [ -z "$path" ]; then
        printf 'state=missing\nwhy=no claude binary resolved\n'
    elif measure_claude_version "$path"; then
        printf 'state=measured\nversion=%s\n' "$CLAUDE_VERSION"
    else
        state=failed
        [ -z "$CLAUDE_VERSION_UNREAD" ] || state=unread
        printf 'state=%s\nwhy=%s\n' "$state" "$(printf '%s' "$CLAUDE_VERSION_WHY" | tr '[:cntrl:]' ' ')"
    fi
    exit 0
fi
if measure_claude_version "$@"; then
    printf '%s\n' "$CLAUDE_VERSION"
    exit 0
fi
printf 'claude-version: could not measure: %s\n' "$CLAUDE_VERSION_WHY" >&2
exit 3
