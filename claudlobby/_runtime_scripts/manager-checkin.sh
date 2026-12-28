#!/bin/bash
# manager-checkin.sh -- the check-in beat. The composed `<prefix>.manager-checkin`
# FLEET timer execs this; the fleet arrives as $1 from the generated unit.
#
# Usage: manager-checkin.sh <fleet> [--min-gap-s N] [--max-quiet-s N]
#   rc 0 always, on every operating path (spec section 14) -- a manager it chose
#   not to wake is not a failure. rc 2 is the ONE refusal: a malformed call.
#
# ARMING is enrollment, not a flag: `defaults.jobs.manager-checkin.enroll: true`
# in fleet.yaml, then claudlobby host update apply. The PER-BOT gate is the
# composed `checkin` skill (a copy, its SKILL.md translated for the bot's
# agent CLI, #3312) -- that excludes a worker and an
# opted-out manager outright (bot_is_manager is false for the worker; the
# opted-out manager was never equipped). A coordinator is excluded only by
# NOT being equipped by default -- one that hand-declares checkin is
# equipped like any other manager, and this script injects into it too.
#
# THE GAP GIVES WAY ONCE PER UNSEEN REPORT (#2842): inside the minimum gap, a
# report addressed to the manager that it has not acknowledged, recorded after
# its newest check-in, whose one notice has no receipt, brings the beat early.
# See ck_early.
#
# A QUIET FLEET COSTS NO MODEL CALL: once the gap has passed, the beat asks the
# Plane whether anything the check-in reads has changed since the manager's
# last beat, and skips without sending /checkin when nothing has. A full
# check-in still runs once the newest beat is --max-quiet-s old
# (CHECKIN_MAX_QUIET_S, default 21600 = 6 h), because the GitHub backlog and
# Claudron are read only by the check-in itself. A read that cannot answer
# fires. An early beat (above) never asks: its unseen report is the change.
# 0 turns the skip off. See ck_unchanged.
#
# A USAGE LIMIT HOLDS THE BEAT (#1598): a /checkin sent while one is up only meets
# it again, so the beat waits for the reset keepalive recorded, plus keepalive's
# own margin (bot_is_usage_limited). A limit can end before the reset it printed,
# so one beat still goes out each time the newest is --max-quiet-s old; at 0 the
# hold runs to the printed reset.
#
# A PAUSE HOLDS THE BEAT (#2065): while state/fleet-pause/<fleet>.json is there,
# no manager of the fleet gets a beat, an early one included. It is read before
# any session, queue or Plane read and again just before the send, and `fleet
# resume` removes it. A record that cannot be read holds too, since somebody
# paused, but not for good: as under a usage limit, one beat still goes out each
# time the newest is --max-quiet-s old; at 0 none does. See ck_read_pause.
set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"
install_error_trap ""

FLEET="${1:-${CLAUDLOBBY_FLEET:-}}"
[ $# -gt 0 ] && shift
MIN_GAP_S="${CHECKIN_MIN_GAP_S:-2700}"
MAX_QUIET_S="${CHECKIN_MAX_QUIET_S:-21600}"
while [ $# -gt 0 ]; do
    case "$1" in
        --min-gap-s)
            if [ -z "${2:-}" ]; then
                printf 'manager-checkin: --min-gap-s needs a value\n' >&2; exit 2
            fi
            MIN_GAP_S="$2"; shift 2 ;;
        --max-quiet-s)
            if [ -z "${2:-}" ]; then
                printf 'manager-checkin: --max-quiet-s needs a value\n' >&2; exit 2
            fi
            MAX_QUIET_S="$2"; shift 2 ;;
        *) printf 'manager-checkin: unknown argument: %s\n' "$1" >&2; exit 2 ;;
    esac
done
if [ -z "$FLEET" ]; then
    printf 'manager-checkin: no fleet named (usage: manager-checkin.sh <fleet> [--min-gap-s N] [--max-quiet-s N])\n' >&2
    exit 2
fi
# Anchor every plane emission on THIS run's fleet, never a bot session's
# ambient one: emit_fleet_event reads FLEET_NAME/CLAUDLOBBY_FLEET, while the
# rate-limit read below passes $FLEET on argv -- a hand run from inside a bot
# session (which exports FLEET_NAME) would otherwise write checkin_triggered
# rows under one fleet that the read for another fleet can never see.
export FLEET_NAME="$FLEET" CLAUDLOBBY_FLEET="$FLEET"
case "$MIN_GAP_S" in ''|*[!0-9]*)
    printf 'manager-checkin: --min-gap-s takes whole seconds, got: %s\n' "$MIN_GAP_S" >&2; exit 2 ;;
esac
case "$MAX_QUIET_S" in ''|*[!0-9]*)
    printf 'manager-checkin: --max-quiet-s takes whole seconds, got: %s\n' "$MAX_QUIET_S" >&2; exit 2 ;;
esac
# Both guards let a leading zero through, and $(( )) reads one as octal.
MIN_GAP_S=$((10#$MIN_GAP_S)) MAX_QUIET_S=$((10#$MAX_QUIET_S))

ROOT="${CLAUDLOBBY_ROOT:-$(cd "$LIB_DIR/.." && pwd)}"
export CLAUDLOBBY_ROOT="$ROOT"
LOG="${MANAGER_CHECKIN_LOG:-$ROOT/logs/manager-checkin.log}"
setup_log_dir "$LOG"
TS="$(ts_iso)"
PAUSE_FILE="$ROOT/state/fleet-pause/$FLEET.json"
# THE GAP RUNS FROM TICK TO TICK (#2341). A beat's checkin_triggered row is
# written after its send, so it is a little younger than its tick, and the
# timer's ticks stand whole beats of 900 s apart. Counted from the row, the tick
# that should end a 2700 s gap always fell short of it by the time of the send,
# and the beat came every 60 minutes, not every 45. So a gap of a beat or more is
# read 120 s short, many times what a send takes.
GAP_READ_S=$MIN_GAP_S
[ "$MIN_GAP_S" -lt 900 ] || GAP_READ_S=$((MIN_GAP_S - 120))
SINCE="$(epoch_to_iso_utc "$(( $(date +%s) - GAP_READ_S ))")"

ck_skip() {   # <bot_dir> <bot_id> <reason> <log note>
    echo "$TS SKIP $FLEET/$2 -- $4" >> "$LOG"
    emit_fleet_event checkin_skipped manager-checkin \
        "$(printf '{"bot":"%s","reason":"%s"}' "$(json_escape "$2")" "$3")" "$1" "$2"
}

# ck_rows <bot_id> <type> <since> -- this manager's events of one type since a
# time, into $HITS. rc is plane-lookup.py's: on any but 0, $HITS says nothing.
ck_rows() {
    python3 -S -E "$LIB_DIR/plane-lookup.py" --root "$ROOT" --events \
        --fleet "$FLEET" --bot "$1" --type "$2" --since "$3" > "$HITS" 2>> "$LOG"
}

# ck_trigger_pending <bot_id> -- rc 0 when this manager's checkin_triggered may
# still be waiting in the Plane's durable staged/spool queues (a daemon outage
# stages the emission: durable, but invisible to the committed read), or
# when those queues cannot be read in full. rc 1 only when every entry was read
# and none names it. CK_HOLD says which: `trigger` (an entry names it),
# `queue_deep` (more entries than the 256 it reads) or `queue_unreadable`.
# Pending is not absent: the committed read's silence cannot license another
# paid /checkin. Bounded like the message receipt's queue read; over the bound
# is unknown, never clear. While it reads each entry it also sets
# CK_RECEIPT_QUEUED when one may hold a receipt for this manager (a `received`
# naming its BOT_ID, the destination the receipt hook records): ck_early reads
# such a receipt as pending, never missing, as the message receipt does.
ck_trigger_pending() {
    local q f n=0 spool="$ROOT/state/plane/spool"
    CK_HOLD="" CK_RECEIPT_QUEUED=""
    for q in "$ROOT/state/plane/staged" "$spool"; do
        [ -e "$q" ] || continue
        if ! { [ -d "$q" ] && [ -r "$q" ] && [ -x "$q" ]; }; then
            CK_HOLD=queue_unreadable; return 0
        fi
        # Dot names too, which * passes over, as the receipt check reads them
        # (queue_paths.py). In the staged queue one is a stage the socket client
        # did not finish, which the daemon replays once it is an hour old:
        # pending, like any entry. One still being written is read the same way:
        # it is never this manager's, as a beat waits for its own emit or kills
        # it before it exits, and the timer runs one beat at a time. In the
        # spool one is a temp its writer never renamed into an entry, which
        # nothing replays: a trigger in it would hold the beat for good.
        for f in "$q"/* "$q"/.[!.]* "$q"/..?*; do
            [ -f "$f" ] || continue
            case "$f" in "$spool"/.*) continue ;; esac
            n=$((n + 1))
            if [ "$n" -gt 256 ]; then
                CK_HOLD=queue_deep; return 0
            fi
            if [ ! -r "$f" ]; then
                CK_HOLD=queue_unreadable; return 0
            fi
            if grep -qF '"checkin_triggered"' "$f" && grep -qF "\"bot:$FLEET/$1\"" "$f"; then
                CK_HOLD=trigger; return 0
            fi
            if grep -qF '"received"' "$f" && grep -qF "\"$1\"" "$f"; then
                CK_RECEIPT_QUEUED=1
            fi
        done
    done
    return 1
}

# ck_early <bot_id> -- rc 0 when this beat comes before its minimum gap
# (#2842). A worker's report reaches its manager by one send, made right after
# the report is recorded, and nothing sends it again when that send is refused
# (text in its box, a menu, an unreadable pane, no session). So the gap gives way
# when the Plane holds a report addressed to this manager that it has not
# acknowledged, recorded after its newest checkin_triggered, whose notice has
# no receipt: plane-lookup.py --checkin-early names each one. The trigger this
# beat records is newer than the report, so a report brings the beat early
# only once and the next tick waits its gap. The rest of the beat is the same
# for an early one: the second busy check, then one send, which a held box, an
# open menu or an unreadable pane refuses. A receipt the queue scan saw still
# queued for ingest holds the beat to its gap, and so does a read that cannot
# answer. CK_EARLY names the first such report, CK_EARLY_N counts them,
# CK_EARLY_NOTE says why the gap held.
ck_early() {
    local line rc
    CK_EARLY="" CK_EARLY_N=0 CK_EARLY_NOTE=""
    if [ -n "${CK_RECEIPT_QUEUED:-}" ]; then
        CK_EARLY_NOTE="; a receipt for this manager may be pending Plane ingest, so the gap holds"
        return 1
    fi
    if python3 -S -E "$LIB_DIR/plane-lookup.py" --root "$ROOT" --checkin-early \
            --fleet "$FLEET" --bot "$1" > "$EARLY" 2>> "$LOG"; then
        while read -r line; do
            [ -n "$line" ] || continue
            [ -n "$CK_EARLY" ] || CK_EARLY="$line"
            CK_EARLY_N=$((CK_EARLY_N + 1))
        done < "$EARLY"
        [ -n "$CK_EARLY" ]
        return
    else
        rc=$?
    fi
    CK_EARLY_NOTE="; the read for unseen reports could not answer (rc $rc), so the gap holds"
    return 1
}

# ck_unchanged <bot_id> -- rc 0 when nothing this manager's check-in reads has
# changed since its last beat, so this beat may skip the model call.
# plane-lookup.py --checkin-quiet answers `unchanged <trigger_at> <checkin_id>`
# only when the newest checkin_triggered is younger than MAX_QUIET_S, the
# manager recorded a checkin_decision after it, and no task, assignment, task
# or workstream event, critical alert, resume of a pause, or message the
# manager did not send was ingested after that beat. Every other answer
# fires, and so does a read that cannot answer: a skip on a guess could hide a
# change for hours, while a fire costs only the call this gate saves.
# CK_QUIET_AT and CK_QUIET_CK name the beat and the decision a skip rests on;
# CK_GATE_NOTE says why a beat fires.
ck_unchanged() {
    local verdict="" f2="" f3="" rc
    CK_QUIET_AT="" CK_QUIET_CK="" CK_GATE_NOTE=""
    if python3 -S -E "$LIB_DIR/plane-lookup.py" --root "$ROOT" --checkin-quiet \
            --fleet "$FLEET" --bot "$1" --max-quiet-s "$MAX_QUIET_S" > "$QUIET" 2>> "$LOG"; then
        IFS="$(printf '\t')" read -r verdict f2 f3 < "$QUIET" || true
        case "$verdict" in
            unchanged)
                if [ -n "$f2" ]; then
                    CK_QUIET_AT="$f2" CK_QUIET_CK="${f3:--}"
                    return 0
                fi
                CK_GATE_NOTE="the read for changes named no beat to rest on, so the beat fires" ;;
            changed)
                case "$f2" in
                    no_trigger) CK_GATE_NOTE="no earlier beat is recorded" ;;
                    ceiling) CK_GATE_NOTE="the last beat is ${f3:-?} old, at or past the ${MAX_QUIET_S}s ceiling" ;;
                    unrecorded) CK_GATE_NOTE="the last beat has no check-in decision recorded after it" ;;
                    *) CK_GATE_NOTE="changed since the last beat: ${f2:-?} (${f3:-?})" ;;
                esac ;;
            *) CK_GATE_NOTE="the read for changes gave no verdict, so the beat fires" ;;
        esac
        return 1
    else
        rc=$?
    fi
    CK_GATE_NOTE="the read for changes could not answer (rc $rc), so the beat fires"
    return 1
}

# ck_skipped_in_gap <bot_id> <reason> -- rc 0 when the window already holds a
# checkin_skipped row with this reason, 1 when it holds none, 2 when the read
# failed. A skip that can repeat for hours records its row at most once a gap:
# one row a window says the beat is alive and why it is quiet, where a row every
# tick would say it 96 times a day. A failed read is the caller's to decide.
ck_skipped_in_gap() {
    ck_rows "$1" checkin_skipped "$SINCE" || return 2
    grep -qF "\"reason\":\"$2\"" "$HITS"
}

# ck_skip_once <bot_dir> <bot_id> <reason> <log note> -- a skip that can last for
# hours: the log line every tick, its row once a gap. A tick that cannot read the
# rows writes its log line only: it cannot know the gap has its row.
ck_skip_once() {
    local rc=0
    ck_skipped_in_gap "$2" "$3" || rc=$?
    if [ "$rc" = 1 ]; then
        ck_skip "$1" "$2" "$3" "$4"
    else
        echo "$TS SKIP $FLEET/$2 -- $4" >> "$LOG"
    fi
}

# ck_skip_limited <bot_dir> <bot_id> -- a beat a usage limit holds.
ck_skip_limited() {
    local note
    note="held by a usage limit until $(epoch_to_iso_utc "$USAGE_LIMIT_UNTIL"), not firing"
    ck_skip_once "$1" "$2" usage_limit "$note"
}

# ck_read_pause -- sets CK_PAUSE to "" (no pause), `paused` or
# `pause_unreadable`, and CK_PAUSE_NOTE to the log note of a held beat. The
# record is the one line claudlobby/pause_record.py writes, read in bash alone.
# Another shape is unreadable. The pattern does not check the reason's length or
# whether it is only spaces (such a line can only come from a hand edit, and it
# still holds the beat). A folder this account cannot search is unreadable too:
# every file in it would read as absent.
ck_read_pause() {
    local dir="${PAUSE_FILE%/*}" body="" nl=$'\n' pat
    CK_PAUSE="" CK_PAUSE_NOTE=""
    [ -e "$dir" ] || [ -L "$dir" ] || return 0
    if [ -d "$dir" ] && [ -x "$dir" ]; then
        [ -e "$PAUSE_FILE" ] || [ -L "$PAUSE_FILE" ] || return 0
    fi
    pat='^\{"by": "([A-Za-z0-9:/._@-]{1,128})", '
    pat+='"reason": "([^"\\[:cntrl:]]|\\["\\]|\\u[0-9a-f]{4})+", '
    pat+='"request_id": "[^"\\[:cntrl:]]+", '
    pat+='"since": "([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)"\}'
    pat+="$nl\$"
    # read -d '' takes the whole file, and fails at its end: it succeeds only on
    # a NUL byte, which no record holds.
    if [ -f "$PAUSE_FILE" ] && [ ! -L "$PAUSE_FILE" ] && [ -r "$PAUSE_FILE" ] \
            && ! IFS= read -r -d '' body < "$PAUSE_FILE" && [[ $body =~ $pat ]]; then
        CK_PAUSE=paused
        CK_PAUSE_NOTE="fleet paused since ${BASH_REMATCH[3]}, by ${BASH_REMATCH[1]}, not firing"
        return 0
    fi
    CK_PAUSE=pause_unreadable
    CK_PAUSE_NOTE="the pause record $PAUSE_FILE cannot be read, so the beat holds; one check-in still goes out at the ceiling, once the newest is ${MAX_QUIET_S}s old (at 0 none does), and \`fleet resume\` removes the record"
}

# ck_past_ceiling <bot_id> -- rc 0 when no check-in went out in the last
# MAX_QUIET_S. At 0 the answer is always no, so a usage limit holds to its printed
# reset and an unreadable pause record until `fleet resume`; a read that cannot
# answer is no too.
ck_past_ceiling() {
    [ "$MAX_QUIET_S" -gt 0 ] || return 1
    ck_rows "$1" checkin_triggered "$(epoch_to_iso_utc "$(( $(date +%s) - MAX_QUIET_S ))")" \
        && [ ! -s "$HITS" ]
}

# ck_skip_unchanged <bot_dir> <bot_id> -- the log line every quiet beat writes,
# and its row once a gap.
ck_skip_unchanged() {
    echo "$TS SKIP $FLEET/$2 -- unchanged since the beat at $CK_QUIET_AT (check-in $CK_QUIET_CK): no new or changed tasks, assignments, reports, requests or messages; a full check-in still runs once that beat is ${MAX_QUIET_S}s old" >> "$LOG"
    if ck_skipped_in_gap "$2" unchanged; then return 0; fi
    emit_fleet_event checkin_skipped manager-checkin \
        "$(printf '{"bot":"%s","reason":"unchanged","since":"%s","checkin_id":"%s","max_quiet_s":%s}' \
            "$(json_escape "$2")" "$(json_escape "$CK_QUIET_AT")" "$(json_escape "$CK_QUIET_CK")" \
            "$MAX_QUIET_S")" "$1" "$2"
}

ROSTER="$(safe_mktemp)"; BAD="$(safe_mktemp)"; HITS="$(safe_mktemp)"; EARLY="$(safe_mktemp)"
QUIET="$(safe_mktemp)"
ck_read_pause
# Form D, both calls: rc 1 here means SOME manifest was bad, and the good rows
# still printed -- a disclosure, never a reason to stop. A substitution would
# fire the ERR trap and record a critical row for a normal outcome.
if declared_bots_strict --bad-out "$BAD" > "$ROSTER"; then :; else
    roster_rc=$?
    if [ -s "$BAD" ]; then
        sed 's/^/manager-checkin: roster: /' "$BAD" >&2 || true
    else
        printf 'manager-checkin: roster door failed (rc %s), nothing dispatched\n' "$roster_rc" >&2
    fi
fi

while IFS="$(printf '\t')" read -r bot bot_fleet bot_dir; do
    [ -n "$bot" ] || continue
    [ "$bot_fleet" = "$FLEET" ] || continue
    [ -d "$bot_dir" ] || continue
    bot_is_manager "$bot_dir" || continue                      # silent: a worker
    [ -e "$bot_dir/.claude/skills/checkin" ] || continue       # silent: not equipped
    bot_id="$(bot_conf_get "$bot_dir" BOT_ID "$bot")"
    if [ -n "$CK_PAUSE" ]; then
        if [ "$CK_PAUSE" = paused ] || ! ck_past_ceiling "$bot_id"; then
            ck_skip_once "$bot_dir" "$bot_id" "$CK_PAUSE" "$CK_PAUSE_NOTE"; continue
        fi
        echo "$TS WARN $FLEET/$bot_id -- the pause record $PAUSE_FILE cannot be read, but no check-in went out in the last ${MAX_QUIET_S}s, so this beat goes on" >> "$LOG"
    fi
    socket="$(tmux_socket_for_bot "$bot_dir" 2>/dev/null || true)"
    if ! check_tmux_session "$bot" "$socket"; then
        ck_skip "$bot_dir" "$bot_id" session_down "session not alive"; continue
    fi
    if bot_is_busy "$socket" "$bot" "$bot_dir"; then
        ck_skip "$bot_dir" "$bot_id" busy "mid-turn"; continue
    fi
    if bot_is_usage_limited "$bot_dir" && ! ck_past_ceiling "$bot_id"; then
        ck_skip_limited "$bot_dir" "$bot_id"; continue
    fi
    # Queues FIRST, committed read second: ingest commits a queued trigger and
    # only then deletes its entry, so a trigger that leaves the queue after this
    # scan is already committed when the plane read below runs. The reverse
    # order let ingest land between the two reads and both miss it.
    if ck_trigger_pending "$bot_id"; then
        # A trigger found queued gets no row, as the rate limit below gets
        # none: once ingested, that trigger is the row that holds the beat. A
        # queue not read in full gets one: nothing else would say a check-in
        # was held, or why (#2445).
        case "$CK_HOLD" in
            trigger)
                held="a trigger may be pending Plane ingest (staged or spooled), not firing"
                echo "$TS SKIP $FLEET/$bot_id -- $held" >> "$LOG" ;;
            queue_deep)
                held="the Plane's staged and spool queues hold more than 256 entries, more than this check reads, so a pending trigger cannot be ruled out; not firing"
                ck_skip "$bot_dir" "$bot_id" queue_deep "$held" ;;
            *)
                held="a Plane staged or spool queue, or an entry in one, cannot be read, so a pending trigger cannot be ruled out; not firing"
                ck_skip "$bot_dir" "$bot_id" queue_unreadable "$held" ;;
        esac
        echo "$TS SKIP $FLEET/$bot_id -- $held" >&2
        continue
    fi
    # THE RATE LIMIT IS A PLANE READ (task-recheck rule: no timer state file to
    # lose or to lie). Unreachable is NOT empty: a money-spending action must
    # not run blind, so rc 3 skips without firing and without a row -- the plane
    # is the thing that could not be reached. Inside the gap, ck_early decides
    # whether an unseen report brings this beat early (#2842).
    CK_EARLY="" CK_EARLY_N=0 CK_EARLY_NOTE=""
    if ck_rows "$bot_id" checkin_triggered "$SINCE"; then
        if [ -s "$HITS" ] && ! ck_early "$bot_id"; then
            echo "$TS SKIP $FLEET/$bot_id -- checked in within ${MIN_GAP_S}s$CK_EARLY_NOTE" >> "$LOG"; continue
        fi
    else
        unreachable_msg="$TS SKIP $FLEET/$bot_id -- plane unreachable, not firing"
        echo "$unreachable_msg" >> "$LOG"
        echo "$unreachable_msg" >&2
        continue
    fi
    # THE QUIET GATE: a beat outside the gap asks whether anything changed
    # since the last one. An early beat never asks (its unseen report is the
    # change), and MAX_QUIET_S 0 turns the gate off.
    CK_GATE_NOTE=""
    if [ -z "$CK_EARLY" ] && [ "$MAX_QUIET_S" -gt 0 ]; then
        if ck_unchanged "$bot_id"; then
            ck_skip_unchanged "$bot_dir" "$bot_id"; continue
        fi
    fi
    if bot_is_busy "$socket" "$bot" "$bot_dir"; then # re-check: the plane read sat between the gate and the send
        ck_skip "$bot_dir" "$bot_id" busy "mid-turn"; continue
    fi
    # As well: `fleet pause` may have answered since the first look. A record that
    # turned unreadable since then holds this tick too, and the next one judges it.
    # One that was unreadable before is past the ceiling here, so its beat goes out.
    first_look="$CK_PAUSE"
    ck_read_pause
    if [ -n "$CK_PAUSE" ] && [ "$CK_PAUSE" != "$first_look" ]; then
        ck_skip_once "$bot_dir" "$bot_id" "$CK_PAUSE" "$CK_PAUSE_NOTE"; continue
    fi
    if "$LIB_DIR/dispatch.sh" "$bot" "/checkin" </dev/null; then
        if [ -n "$CK_EARLY" ]; then
            echo "$TS DISPATCH $FLEET/$bot_id -- /checkin sent early, inside the ${MIN_GAP_S}s gap: the notice of report $CK_EARLY has no receipt ($CK_EARLY_N unacknowledged report(s) since the last check-in)" >> "$LOG"
        else
            [ -z "$CK_GATE_NOTE" ] || echo "$TS FIRE $FLEET/$bot_id -- $CK_GATE_NOTE" >> "$LOG"
            echo "$TS DISPATCH $FLEET/$bot_id -- /checkin sent" >> "$LOG"
        fi
        emit_fleet_event checkin_triggered manager-checkin \
            "$(printf '{"bot":"%s","min_gap_s":%s}' "$(json_escape "$bot_id")" "$MIN_GAP_S")" \
            "$bot_dir" "$bot_id"
        # emit_fleet_event RESTORES PLANE_EMIT_LAST_RC to its pre-call value on
        # return (lib-common.sh: a nested emit must not clobber a caller's own
        # rc), so PLANE_EMIT_DISABLED is the one signal this door can actually
        # see -- verified empirically, a genuinely failed emission still reads
        # PLANE_EMIT_LAST_RC as whatever it was before the call. The rate limit
        # is a plane read, so a trigger that did not land silently disables it.
        if [ "${PLANE_EMIT_DISABLED:-0}" = "1" ]; then
            echo "$TS WARN $FLEET/$bot_id -- trigger not recorded (plane emit disabled); the rate limit will not hold this beat" >> "$LOG"
        fi
    else
        ck_skip "$bot_dir" "$bot_id" send_failed "dispatch failed"
    fi
done < "$ROSTER"
exit 0
