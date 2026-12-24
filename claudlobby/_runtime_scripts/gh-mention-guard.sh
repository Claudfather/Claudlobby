#!/usr/bin/env bash
# gh-mention-guard.sh — stop bots @-mentioning strangers on GitHub (#1019).
#
# PreToolUse hook. Defuses `@handle` in GitHub-bound content before the tool
# runs, so a teammate or product reference cannot notify a real person.
#
# ---------------------------------------------------------------------------
# WHY A HOOK AND NOT AN INSTRUCTION
# ---------------------------------------------------------------------------
# A bot wrote `@vera` in a PR comment; GitHub resolved it to a
# real person unconnected to this project, and emailed her. She asked us to
# stop. Every fleet bot name is a real account, and the class is wider than bot
# names: `Botfather` is a real user, present in our issues only because we
# documented Telegram's BotFather. So it is "any @word that happens to be a
# real handle" — unbounded, and it grows without us doing anything.
#
# Nothing in library/ ever instructs @-mentioning on GitHub. What it DOES
# instruct, correctly, is Telegram tagging. The habit leaks across surfaces —
# a correct convention applied mid-prose to the wrong one, which another
# instruction cannot catch. TELEGRAM IS UNTOUCHED by this hook.
#
# ---------------------------------------------------------------------------
# THE RULE (allowlist inversion)
# ---------------------------------------------------------------------------
#   1. A composed bot name is ALWAYS rewritten — it cannot be allowlisted.
#   2. Any other handle is rewritten UNLESS explicitly allowlisted.
#
# (1) beats (2) deliberately: without it someone eventually allowlists a bot's
# name meaning OUR bot and silently re-arms the original bug.
#
# Default-deny is right because the action is REWRITE, not block. A false
# positive costs backticks — `Botfather` is better prose for a product name
# anyway — while a false negative emails someone who asked us to stop. Those
# costs are not comparable.
#
# ---------------------------------------------------------------------------
# THIS HOOK SERVES THE GITHUB SERVER'S TOOLS
# ---------------------------------------------------------------------------
# Matched in system.yaml to `mcp__*github*__*` tools only: `github`, the App's
# `github-app`, a plugin's. @vera becomes `vera` in their text fields
# (mention-rewrite.py's FIELDS), which are JSON, so a backtick is safe there.
#
# What a bot sends with `gh` gets the same rule in its tools/gh wrapper
# (claudlobby/github_signature.py), which reads the real text: a body file,
# standard input and a `gh api --input` document included.
#
# ---------------------------------------------------------------------------
# THE CHEAP PATH STAYS CHEAP
# ---------------------------------------------------------------------------
# A payload with no `@` in it cannot hold a mention, so it exits before any
# fork. lib-common.sh is sourced only inside _bail, the error path: sourcing it
# costs ~50ms on a Pi.
#
# ---------------------------------------------------------------------------
# FAILS OPEN, LOUDLY
# ---------------------------------------------------------------------------
# A missing manifest, absent python3, or an unparseable payload allows the
# call and emits a script_error breadcrumb. Blocking every GitHub write across
# the fleet on a missing file is a worse outage than the bug this guards, and
# the manifest is absent only if the staged composition was not activated — already broken.

set -uo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

_allow() { exit 0; } # no decision — normal permission flow applies

payload="$(cat)"
case "$payload" in
*@*) ;;
*) _allow ;;
esac

_record() { # <message> — leave a breadcrumb
    # A subshell: an `exit` inside lib-common ends the subshell, not this hook.
    (
        # shellcheck source=lib-common.sh
        . "$LIB_DIR/lib-common.sh" &&
            emit_script_error "" "gh-mention-guard.sh" 1 "$1"
    ) >/dev/null 2>&1 || true
}

_bail() { # <reason> — fail open, but leave a breadcrumb
    _record "$1 — GitHub mention guard INACTIVE"
    _allow
}

_feed() { # <text> <command...> — the command reads the text through a pipe; its own status counts
    printf '%s\n' "$1" | "${@:2}"
    return "${PIPESTATUS[1]}"
}

PY_BIN="$(command -v python3 || true)"
[ -n "$PY_BIN" ] || _bail "python3 not available"
# Without jq, python3 reads the request and writes the answer: slower, the same answer.
JQ=(jq)
command -v jq >/dev/null 2>&1 || {
    JQ=("$PY_BIN" "$LIB_DIR/guard-json.py")
    [ -r "${JQ[1]}" ] || _bail "jq not available and guard-json.py missing"
    # Recorded as the hook ends: the answer never waits for its record.
    trap 'LIB_COMMON_NO_SCRATCH=1 _record "jq not available — python3 does its work, so this only slows the GitHub mention guard, and does not switch it off; install jq"' EXIT
}
REWRITER="$LIB_DIR/mention-rewrite.py"
[ -r "$REWRITER" ] || _bail "mention-rewrite.py missing"

HOST_DIR="${CLAUDLOBBY_ROOT:-}/runtime/_host"
BOTS_FILE="${GH_MENTION_HANDLES_FILE:-$HOST_DIR/bot-handles}"
ALLOW_FILE="${GH_MENTION_ALLOWLIST_FILE:-$HOST_DIR/mention-allowlist}"
[ -r "$BOTS_FILE" ] || _bail "no bot-handles manifest at $BOTS_FILE (run: claudlobby --root <data-root> host update apply FULL_COMMIT_SHA)"

tool="$(_feed "$payload" "${JQ[@]}" -r '.tool_name // ""' 2>/dev/null)" || _bail "unparseable hook payload"
case "$tool" in
mcp__*github*__*) ;;
*) _allow ;; # a fleet that wires this hook without its matcher
esac

orig="$(_feed "$payload" "${JQ[@]}" -c '.tool_input' 2>/dev/null)"
updated="$(_feed "$orig" "$PY_BIN" "$REWRITER" --bots "$BOTS_FILE" --allow "$ALLOW_FILE" 2>/dev/null)" \
    || _bail "rewriter failed"
[ -z "$updated" ] && _bail "rewriter produced nothing"
[ "$(_feed "$updated" "${JQ[@]}" -cS . 2>/dev/null)" = "$(_feed "$orig" "${JQ[@]}" -cS . 2>/dev/null)" ] && _allow

_feed "$updated" "${JQ[@]}" '{hookSpecificOutput:{hookEventName:"PreToolUse",updatedInput:.}}' \
    || _bail "answer not built"
exit 0
