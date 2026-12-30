#!/bin/bash
# turn-marker.sh — UserPromptSubmit, Stop and StopFailure hook (#1053): the
# bot's own record of when input last reached its session, when its last turn
# ended, and whether a turn is open. Composed for every bot by
# claudlobby/system.yaml:
#
#   UserPromptSubmit   writes data/.turn-input   a prompt was submitted to the
#                                                session (typed, or sent
#                                                through its pane)
#                      creates data/.turn-open   a turn is open
#   Stop, StopFailure  writes data/.turn-ended   the turn ended: normally, or
#                                                on an error (a usage limit,
#                                                an API error)
#                      removes data/.turn-open   no turn is open
#   Stop               writes data/.turn-tasks   a command or a monitor still
#                                                runs in the background
#
# The fact is the file's modification time. Its one line names the event that
# last wrote it, and after a StopFailure the error too ("StopFailure
# server_error", #3126; last_turn in claudlobby/turn_marks.py reads it). Each
# write replaces it. They outlive a session restart: nothing removes them, and
# data-sweep.sh does not match their names.
#
# data/.turn-open is the one answer to "is a turn open": its presence, never
# its time. bot-vitals.sh creates it too, on every PreToolUse: a Stop that
# another Stop hook blocks lets the turn go on, and its next tool call opens the
# flag again. keepalive's compaction executor (keepalive.sh, compact_tick;
# #1053) types no /compact while it is present, and reads .turn-ended's time
# for its settle delay. start-bot.sh reads it before a session starts: present
# at a resumed start, a restart cut off a turn, and keepalive sends that bot
# one recovery prompt once it is idle (data/.interrupted). start-bot.sh removes
# it on every start. A Stop removes it after .turn-ended is written, so a
# reader that finds no flag finds the turn's own end time. A turn an Escape
# cancels runs no Stop: `claudlobby bot interrupt` removes the flag once its
# Escape is submitted (bot_operations.py), and an Escape pressed by hand in an
# attached pane leaves it, so a later resumed start sends a recovery prompt
# for that turn.
#
# data/.turn-tasks names that work by its kind and the bot's own description
# (background_note in claudlobby/turn_marks.py), never by its command, which can
# hold a key; its owner alone can read it. A restart ends the work without a word
# to the bot, so start-bot.sh turns the note into data/.interrupted at a resumed
# start. Every end of a turn replaces it: work that ends by itself starts a turn.
# A StopFailure's input has no such list, so it only takes the note away, and so
# does a list in a form this cannot read.
#
# stdout stays empty and every path exits 0: a UserPromptSubmit hook's stdout
# is added to the model's context, a Stop hook's can be read as a decision, and
# exit 2 from either would block the prompt or the stop. No -e for that reason.
# Refuses without an absolute BOT_DIR (never a cwd write: a bot's working
# directory is its project, #874), and writes nothing when data/ is missing.
# Nothing here starts a process but cat, rm at a turn's end, and one Python when
# work still runs in the background: the payload is read whole, as a pipe must
# be, and each marker is written by a shell builtin.

set -uo pipefail
# Read first, on every path: the writer must not meet a closed pipe. A closed
# stdin would hand fd 0 to the pipe the payload is read through, and cat would
# wait on it until the hook's timeout: give it /dev/null instead. Copying fd 0
# tells whether it is open. A test of the path /dev/fd/0 does not: on macOS it
# can fail on an open one while another process makes it too, and the payload
# was lost.
{ : 3<&0; } 2>/dev/null || exec </dev/null
PAYLOAD="$(cat 2>/dev/null || true)"
case "${BOT_DIR:-}" in /*) ;; *) exit 0 ;; esac
[ -d "$BOT_DIR/data" ] || exit 0
# The event from the payload's own key, with or without spaces around the
# colon. JSON escapes every quote inside a string, so a prompt that quotes
# this key cannot match it.
re='"hook_event_name"[[:space:]]*:[[:space:]]*"([A-Za-z]+)"'
[[ $PAYLOAD =~ $re ]] || exit 0
event=${BASH_REMATCH[1]}
case "$event" in
    UserPromptSubmit) marker=.turn-input ;;
    Stop | StopFailure) marker=.turn-ended ;;
    *) exit 0 ;;
esac
line=$event
if [ "$event" = StopFailure ]; then
    # From the payload's own key too. An error this cannot read is still one.
    re='"error"[[:space:]]*:[[:space:]]*"([A-Za-z0-9_]+)"'
    line="$event unknown"
    ! [[ $PAYLOAD =~ $re ]] || line="$event ${BASH_REMATCH[1]}"
fi
# A read-only data/ (or marker) fails the write; the hook still exits 0.
{ printf '%s\n' "$line" >"$BOT_DIR/data/$marker"; } 2>/dev/null || true
# The turn-open flag, after .turn-ended (see the header).
if [ "$marker" = .turn-input ]; then
    { : >"$BOT_DIR/data/.turn-open"; } 2>/dev/null || true
else
    rm -f "$BOT_DIR/data/.turn-open" "$BOT_DIR/data/.turn-tasks" 2>/dev/null || true
fi
# What still runs in the background. The payload's own key again, with an entry
# after it: an empty list costs no Python.
re='"background_tasks"[[:space:]]*:[[:space:]]*\[[[:space:]]*\{'
if [ "$event" = Stop ] && [[ $PAYLOAD =~ $re ]]; then
    note=$({ printf '%s' "$PAYLOAD" | python3 -I -S -B "${BASH_SOURCE[0]%/*}/../turn_marks.py"; } 2>/dev/null) || note=""
    [ -z "$note" ] || { (umask 177; printf '%s\n' "$note" >"$BOT_DIR/data/.turn-tasks"); } 2>/dev/null || true
fi
exit 0
