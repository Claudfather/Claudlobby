#!/bin/bash
# usage-limit-hook.sh — StopFailure and Stop hook (#996): the bot's own record
# of a usage-limit stop, for keepalive to act on, and of a Claude sign-in that
# Claude refused, for every read of the bot's state; and the plane's record of a
# turn that ended on any other error (#3126).
#
# Claude Code ends a turn that a claude.ai usage limit stopped with a
# StopFailure hook whose payload names the error and the limit line itself
# (measured on 2.1.292):
#   {"hook_event_name":"StopFailure","error":"rate_limit",
#    "last_assistant_message":"You've hit your session limit · resets 10:45am (America/New_York)", ...}
# This hook keeps that fact where keepalive reads it, so keepalive never takes a
# limit line quoted in a bot's own message for a stop:
#
#   StopFailure, error rate_limit  writes data/.usage-limit: the epoch it ran
#                                  (line 1) and the limit line (line 2), and
#                                  records usage_limit_hit on the plane
#   StopFailure, error authentication_failed
#                                  writes data/.signed-out: the epoch of the
#                                  first such failure since a turn last
#                                  succeeded (line 1), and when the session this
#                                  one refused had started, in nanoseconds
#                                  (line 2, data/.spawn's time; a later restart
#                                  moves that one). The file's own time is the
#                                  newest one's (claudlobby/claude_signin.py
#                                  reads it)
#   StopFailure, any other error   leaves both markers as they are: an
#                                  overloaded or network error says nothing
#                                  about a limit or a sign-in. Records
#                                  turn_failed on the plane, with the error's
#                                  name; fleet-pulse tells the manager
#   Stop                           removes each marker when input reached the
#                                  session after it was written: a newer turn
#                                  ended normally, so no limit holds the bot
#                                  and Claude took its sign-in. A limit does the
#                                  same to .signed-out: Claude knew the account
#
# A Stop alone does not say that: when a limit stops a forked slash command (a
# skill with context: fork), Claude Code can run Stop hooks too, so this hook
# runs twice for the one stop, in either order or at once (#3589).
# data/.turn-input (turn-marker.sh, on UserPromptSubmit) dates the input, and
# equal times keep the marker. So does a turn that ended normally with no such
# input since the stop: keepalive passes over the marker after the next tool
# call, and the next prompt ends it. The look at the marker and its removal,
# and each write, hold one lock, on data/ itself: a Stop that judged an
# older marker cannot remove a newer one. Without the lock a StopFailure still
# writes and a Stop removes nothing.
#
# stdout stays empty and every path exits 0: a hook must never break a turn.
# Refuses without BOT_DIR (never a cwd write: a bot's cwd is its project).

set -uo pipefail
PLANE_EMIT_CLASS=hook   # a live Claude Code turn waits on its plane record: its socket deadline (#1693, claudlobby/_runtime_scripts/plane-emit.sh)
[ -n "${BOT_DIR:-}" ] || exit 0
[ -d "$BOT_DIR/data" ] || exit 0
PAYLOAD="$(cat 2>/dev/null || true)"
[ -n "$PAYLOAD" ] || exit 0
MARKER="$BOT_DIR/data/.usage-limit"   # .signed-out is written beside it
# Every turn end runs this hook, and nearly every one is a Stop with no record
# to clear: answer those without starting python (Claude Code's JSON carries no
# space after a colon; any other spelling falls through to the parse below).
if [ ! -e "$MARKER" ] && [ ! -e "$BOT_DIR/data/.signed-out" ]; then
    case "$PAYLOAD" in
        *'"hook_event_name":"Stop"'*) exit 0 ;;
    esac
fi

# The PROGRAM rides argv (-c) and the payload rides stdin (the #1402 lesson).
# It is one quoted word, not a here-document, which bash before 5.1 puts in a temporary
# file: where none can be made, that records nothing. So the program holds no single quote.
PYPROG='import fcntl, json, os, re, sys, tempfile, time
marker = sys.argv[1]
data = os.path.dirname(marker)
signed_out = os.path.join(data, ".signed-out")
try:
    p = json.loads(sys.stdin.read() or "{}")
except ValueError:
    sys.exit(0)
event, error = p.get("hook_event_name"), p.get("error")
if event == "StopFailure" and error not in ("rate_limit", "authentication_failed"):
    named = isinstance(error, str) and re.fullmatch("[A-Za-z0-9_]+", error)
    print("failed\t" + (error if named else "unknown"))
    sys.exit(0)
if event not in ("Stop", "StopFailure"):
    sys.exit(0)
try:
    fcntl.flock(os.open(data, os.O_RDONLY), fcntl.LOCK_EX)  # held until this process ends
    locked = True
except OSError:
    locked = False
if error != "authentication_failed":
    # Equal times keep a marker; so does an input time or a marker that cannot be read.
    for path in (marker, signed_out) if event == "Stop" else (signed_out,):
        try:
            if locked and os.stat(os.path.join(data, ".turn-input")).st_mtime_ns > os.stat(path).st_mtime_ns:
                os.unlink(path)
        except OSError:
            pass
if event == "Stop":
    sys.exit(0)

def write(path, text):
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", dir=data)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, path)

if error == "authentication_failed":
    since = ""
    try:
        with open(signed_out) as fh:
            since = fh.read(32).split("\n", 1)[0].strip()
    except (OSError, ValueError):
        pass
    started = ""
    try:
        started = "%d\n" % os.stat(os.path.join(data, ".spawn")).st_mtime_ns
    except OSError:
        pass
    write(signed_out, "%d\n%s" % (int(since) if since.isascii() and since.isdigit() else time.time(), started))
    sys.exit(0)
text = str(p.get("last_assistant_message") or "").split("\n", 1)[0]
text = "".join(c for c in text if c.isprintable())[:300]
write(marker, "%d\n%s\n" % (int(time.time()), text))
print("hit\t" + text)
'

result=$(printf '%s' "$PAYLOAD" | python3 -I -S -c "$PYPROG" "$MARKER" 2>/dev/null) || exit 0
case "$result" in hit$'\t'* | failed$'\t'*) ;; *) exit 0 ;; esac
# The plane's record of the stop: a limit's stands beside the marker keepalive acts on.
if [ "${PLANE_EMIT_DISABLED:-0}" != 1 ] && [ -n "${FLEET_NAME:-}" ]; then
    LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    # shellcheck source=lib-common.sh
    . "$LIB_DIR/lib-common.sh" 2>/dev/null || exit 0
    set +e
    said=$(json_escape "${result#*$'\t'}")
    case "$result" in
        hit*) emit_fleet_event usage_limit_hit hook "{\"limit_line\":\"$said\"}" "$BOT_DIR" "${BOT_ID:-${BOT_NAME:-}}" ;;
        *) emit_fleet_event turn_failed hook "{\"error\":\"$said\"}" "$BOT_DIR" "${BOT_ID:-${BOT_NAME:-}}" ;;
    esac >/dev/null 2>&1
fi
exit 0
