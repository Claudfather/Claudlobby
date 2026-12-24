#!/bin/bash
# credential-echo-guard.sh — PreToolUse: refuse a CLI form that prints a
# credential it reads from the environment, unless that variable is removed in
# the same command (#2090).
#
# WHY A HOOK. A bare `neonctl --help` in a live bot session printed the real
# NEON_API_KEY into the transcript: the CLI shows the variable as the default
# of `--api-key`. Every bot inherits that variable, and the only mitigation was
# one sentence of prose in one agent file. The host's settings carry a bare
# `Bash` allow, so no permission rule can refuse these commands; a hook has to.
# The forms are #2090's table A, measured with canaries: neonctl/neon help and
# usage screens, a DEBUG trace in front of neonctl, `pip config list|debug`
# (PIP_INDEX_URL and PIP_EXTRA_INDEX_URL), and `gh auth token`.
#
# IT REFUSES, IT NEVER REWRITES. The refusal names the safe form
# (`env -u NEON_API_KEY ...`) and repeats nothing from the command, which may
# itself carry a value. The decision half is credential-echo-decide.py.
#
# FAILS OPEN, LOUDLY. A missing python3, an unparseable payload, or a
# decider that cannot answer allows the call and leaves a breadcrumb: refusing
# every Bash call fleet-wide is a worse outage than the hazard this guards.
set -uo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLANE_EMIT_CLASS=hook   # a live Claude Code turn waits on its plane record: its socket deadline (#1693, claudlobby/_runtime_scripts/plane-emit.sh)

_allow() { exit 0; }   # no decision — normal permission flow applies

# --- prefilters, zero-fork up to 1,000 characters ----------------------------
# A payload naming none of the registry's CLIs or sub-commands cannot trip a
# row: neonctl/neon, pip ... config, gh auth token. Deliberately over-matches.
# Quotes and backslashes are stripped first: a name split by quoting
# (ne'on'ctl, "n"eonctl) runs the same CLI but never contains the name as
# written. One tr strips a payload of over 1,000 characters; bash strips a
# shorter one, and a longer one when tr cannot. An ANSI-C string can spell a
# name in escapes, so a payload holding one goes to the decider whatever it
# names.
payload="$(cat)"
_bare=
[ "${#payload}" -le 1000 ] || _bare="$(printf '%s' "$payload" | LC_ALL=C tr -d "\"'\\\\")" || _bare=
[ -n "$_bare" ] || _bare="${payload//[\"\'\\]/}"
case "$_bare" in
*neon*|*config*|*auth*) ;;
*)
    case "$payload" in
    *"\$'"*) ;;
    *) _allow ;;
    esac
    ;;
esac
case "$payload" in
*Bash*) ;;
*) _allow ;;
esac

_record() { # <message> — leave a breadcrumb
    # lib-common is sourced in a subshell: an `exit` inside it ends the subshell,
    # not this hook.
    (
        # shellcheck source=lib-common.sh
        . "$LIB_DIR/lib-common.sh" &&
            emit_script_error "" "credential-echo-guard.sh" 1 "$1"
    ) >/dev/null 2>&1 || true
}

_bail() { # <reason> — fail open, but leave a breadcrumb
    _record "$1 — credential-echo guard INACTIVE"
    _allow
}

_event() { # <event> <data_json> — count a refusal or an unparsed command
    # A subshell, as in _bail.
    (
        # shellcheck source=lib-common.sh
        . "$LIB_DIR/lib-common.sh" &&
            emit_fleet_event "$1" credential-echo-guard "$2"
    ) >/dev/null 2>&1 || true
}

_deny() { # <reason> — print the refusal; the caller then records it and exits
    # --rawfile and not -Rs, which can split a character between two of its blocks.
    _feed "$1" "${JQ[@]}" -nc --rawfile r /dev/stdin \
        '{hookSpecificOutput:{hookEventName:"PreToolUse",permissionDecision:"deny",permissionDecisionReason:($r|rtrimstr("\n"))}}'
}

_feed() { # <text> <command...> — the command reads the text through a pipe; its own status counts
    printf '%s\n' "$1" | "${@:2}"
    return "${PIPESTATUS[1]}"
}

PY_BIN="$(command -v python3 || true)"
[ -n "$PY_BIN" ] || _bail "python3 not available"
# -S -E -B: without a bot's Python settings, and no compiled file, which a full disk can cut short.
# Without jq, python3 reads the request and writes the answer: slower, the same answer.
JQ=(jq)
command -v jq >/dev/null 2>&1 || {
    JQ=("$PY_BIN" -S -E -B "$LIB_DIR/guard-json.py")
    [ -r "$LIB_DIR/guard-json.py" ] || _bail "jq not available and guard-json.py missing"
    # Recorded as the hook ends: the answer never waits for its record.
    trap 'LIB_COMMON_NO_SCRATCH=1 _record "jq not available — python3 does its work, so this only slows the credential-echo guard, and does not switch it off; install jq"' EXIT
}
DECIDER="$LIB_DIR/credential-echo-decide.py"
[ -r "$DECIDER" ] || _bail "credential-echo-decide.py missing"

tool="$(_feed "$payload" "${JQ[@]}" -r '.tool_name // empty' 2>/dev/null)" || _bail "unparseable hook payload"
case "$tool" in
Bash) ;;
*) _allow ;;
esac
cmd="$(_feed "$payload" "${JQ[@]}" -r '.tool_input.command // empty' 2>/dev/null)" || _bail "unparseable hook payload"
[ -n "$cmd" ] || _allow

verdict="$(_feed "$cmd" "$PY_BIN" -S -E -B "$DECIDER" 2>/dev/null)" || _bail "decider failed"
# kind, row, cli, reason, with tabs between. The tabs added here leave a missing field empty.
rest="$verdict"$'\t\t\t'
kind="${rest%%$'\t'*}"; rest="${rest#*$'\t'}"
row="${rest%%$'\t'*}"; rest="${rest#*$'\t'}"
cli="${rest%%$'\t'*}"; rest="${rest#*$'\t'}"
# What is left is the reason and the tabs added above. They go from the end, in one pass.
reason="${rest%$'\t'}"; reason="${reason%$'\t'}"; reason="${reason%$'\t'}"

case "$kind" in
allow) _allow ;;
unparsed)
    # Allowed, and COUNTED: a command the decider cannot read cannot be
    # judged, and bash itself refuses the same unbalanced input.
    _event credential_echo_unparsed "$("${JQ[@]}" -nc --arg detail "$row" '{detail: $detail}' 2>/dev/null || echo '{}')"
    _allow
    ;;
deny)
    [ -n "$reason" ] || _bail "decider returned no reason"
    _deny "$reason" || _bail "answer not built"
    # The record names the row and the CLI, never the command: it can carry a value.
    _event credential_echo_refused "$("${JQ[@]}" -nc --arg row "$row" --arg cli "$cli" '{row: $row, cli: $cli}' 2>/dev/null || echo '{}')"
    exit 0
    ;;
esac
_bail "decider returned an unknown verdict"
