#!/usr/bin/env bash
# fleet-pulse.sh — External liveness checks for all bots in a fleet.
#
# Runs as a cron job (no LLM). Iterates all bot directories in a fleet
# and checks: tmux session alive, systemd service state, pane freshness,
# uncommitted git WIP.
#
# Every check lands on the plane through emit_fleet_event (source: "pulse");
# the escalation and the summary read the plane's critical set back.
#
# Usage: claudlobby/_runtime_scripts/fleet-pulse.sh <fleet-name>

set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"

# Public admission owns this private sweep; source-only probes remain usable.
# shellcheck source=cli-context.sh
. "$LIB_DIR/cli-context.sh"
_claudlobby_require_pulse_runtime "$LIB_DIR" "${1:-}" || exit $?

fleet="${1:?Usage: fleet-pulse.sh <fleet-name>}"
_claudlobby_sweep_scope "$LIB_DIR" "$fleet" || exit $?
fleet_dir="$FLEET_ROOT"

install_error_trap ""

ts=$(ts_iso)

# State directory for the sweep's persistent markers. It is HOST-GLOBAL: every
# fleet's sweep on this root runs against it, their timers in the same second,
# so every file kept here names its fleet (`<fleet>.<key>`), its fleet and bot
# (`<fleet>.<bot>.<key>`: two fleets may have a bot of the same name, #1089), or
# the host (`_host.<key>`, which only the one sweep that reports for the host
# keeps). One is named after a manager's pane on purpose, `held-push.<pane>`: it
# is about that pane, and holds for every sweep that pushes there. Any other name
# is one file shared by every fleet's sweep, which let one fleet's page debounce
# another fleet's (#1903).
state_dir="${CLAUDLOBBY_ROOT}/state/pulse"
mkdir -p "$state_dir"

# Re-notify window for the debounced pushes below (#831). A changed recipient
# re-fires immediately; this is the second leg, covering what identity cannot
# see — a send that failed silently, a reused pid, or simply an episode long
# enough that one delivery has stopped being a live signal. The 2026-07-27
# outage ran ~360 ticks on a single delivery. Set 0 to disable.
_RENOTIFY_AFTER_S="${FLEET_PULSE_RENOTIFY_AFTER_S:-21600}"  # 6h
# A bot stopped on purpose gets a reminder, never a page (#2243 F5): one push to
# its manager once it has been stopped this many days, then one every as many
# days again. 0 turns the reminder off.
_STOPPED_REMIND_DAYS="${FLEET_PULSE_STOPPED_REMIND_DAYS:-3}"
case "$_STOPPED_REMIND_DAYS" in ''|*[!0-9]*) _STOPPED_REMIND_DAYS=3 ;; esac
_STOPPED_REMIND_DAYS=$((10#$_STOPPED_REMIND_DAYS))
# A stop record beside an installed unit is left from a stop that is over
# (#2243): the unit came back through a door that does not clear the record
# (spin-up-bot.sh, reconcile-fleet.sh --enroll, a hand install), a start or a
# stop failed partway, or bot start could not remove it. Left there, it would
# keep a later loss of the unit silent, so a sweep removes a record that has
# sat beside an installed unit this long. The stop door writes its record just
# before it removes the unit file, which takes seconds (the unit's stop
# timeout bounds it), so no stop in progress is this old.
_STOP_RECORD_STALE_S=900

# _stop_record_read <bot_dir>: the stop door's record of a deliberate stop
# (#2243), into _STOP_EPOCH and _STOP_BY; rc 1 when there is none. `bot stop`
# writes it as one JSON line (claudlobby/stop_record.py) and holds the caller to
# a plain alias, so two seds read it. A record that cannot be read still counts:
# its presence is what says the stop was meant, and the file's own time stands
# in for the stamp it lost.
_stop_record_read() {
    local record="$1/data/.stopped" line=""
    _STOP_EPOCH=""; _STOP_BY=""
    [ -f "$record" ] || return 1
    line=$(trap - ERR; head -n 1 "$record" 2>/dev/null) || line=""
    # At most 12 digits, so no sum below can overflow: a longer stamp is one
    # that cannot be read, and the file's own time stands in for it.
    _STOP_EPOCH=$(printf '%s' "$line" | sed -n 's|.*"stopped_epoch": *\([0-9]\{1,12\}\)[^0-9].*|\1|p')
    _STOP_BY=$(printf '%s' "$line" | sed -n 's|.*"by": *"\([A-Za-z0-9:/._@-]*\)".*|\1|p')
    [ -n "$_STOP_EPOCH" ] || _STOP_EPOCH=$(stat_mtime "$record" 2>/dev/null || date +%s)
    # Base 10 whatever its zeros. Bash reads a leading 0 as octal, where an 08
    # is an error that ends the whole bot loop: every later bot goes unjudged
    # and the sweep still exits 0. The stop door never writes one; a hand can.
    _STOP_EPOCH=$(( 10#$_STOP_EPOCH ))
    [ -n "$_STOP_BY" ] || _STOP_BY=unknown
    return 0
}

# Dispatch watchdog inputs: the plane, through the matcher (F18 R2a) — no
# ledger files; a matcher that cannot reach the plane refuses, and the
# refusal is paged rather than read as a quiet fleet.

# --- Helpers: push to a bot's manager, and identify which manager instance ---
# The manager this bot notifies, as "<socket>|<session>" (empty when none is
# configured). One resolver, because the push and the recipient identity below
# must agree on which session they mean.
_manager_target() {
    local bot_dir="$1" mgr="" mgr_socket=""
    mgr=$(bot_conf_get "$bot_dir" MANAGER_TMUX "")
    [ -n "$mgr" ] || return 0
    # Manager's private socket: prefer the composed field, else reverse-look-up
    # from its session name among the sibling bots. Without targeting the
    # manager's own socket, the check below would hit the default socket and
    # always pass post-migration — silently killing pulse alerts.
    mgr_socket=$(resolve_peer_socket "$(bot_conf_get "$bot_dir" MANAGER_TMUX_SOCKET "")" "$mgr" "$(dirname "$bot_dir")")
    [ -n "$mgr_socket" ] || return 1
    printf '%s|%s' "$mgr_socket" "$mgr"
}

# Identity of the manager session INSTANCE this bot would notify (#831).
# session_created alone is not enough: start-bot.sh runs CLAUDE_CMD as the pane
# command, so pane_pid IS the claude process, and a claude restart inside a
# surviving session loses the message just as surely as a session restart.
# Empty when no manager resolves or the session is gone — itself a distinct
# recipient value, so an alert that fired into the void re-fires once a real
# manager appears.
_mgr_token_key=""; _mgr_token_val=""
# Sets _mgr_token rather than echoing it: a `$( )` capture runs in a subshell,
# which would discard the memo below and silently turn one tmux round-trip per
# sweep back into one per bot per tick -- a cache that never hits.
_resolve_manager_token() {
    local target mgr_socket mgr
    _mgr_token=""
    target=$(trap - ERR; _manager_target "$1") || return 0
    [ -n "$target" ] || return 0
    # Memoized on the resolved target: a fleet shares one manager, so the round
    # trip is paid once per sweep, not once per bot on every healthy fleet.
    if [ "$target" != "$_mgr_token_key" ]; then
        _mgr_token_key="$target"
        mgr_socket="${target%%|*}"; mgr="${target##*|}"
        _mgr_token_val=$(bot_tmux "$mgr_socket" display-message -p -t "$mgr" \
            '#{session_created}-#{pane_pid}' 2>/dev/null || true)
    fi
    _mgr_token="$_mgr_token_val"
}

# A manager's box that holds text gets no push (#2120 review, dara): typing into
# it would glue the alert to that text, the opposite of the fleet's own held-box
# remedy (never typed text), and a glued box is the operator's call. And
# after a push the box did not take (rc 3), that manager gets no push for
# FLEET_PULSE_HELD_PUSH_FLOOR_S (default 1800 s, the shape of #1088's re-arm
# bound): no wait and no typing in between, so a box that takes no input costs
# one wait per floor, not one per sweep or per alert. Either way the alert's
# window stays open and its event is on the plane for the escalation. A push
# that is submitted clears the floor. The floor belongs to the manager INSTANCE
# that did not take the push, named by #831's recipient token (session_created
# and pane_pid): a restarted manager is a new box, so the alerts that re-fire to
# it are not held back by its predecessor's floor.
_HELD_PUSH_FLOOR_S_DEFAULT=1800

# A push waits for the manager's box to be drawn (#2138), as a boot send does:
# the first tick after a manager restart can reach it before its box is drawn
# (9 to 19 s for a production-shaped bot, #860), and keys typed then are lost.
# The box wait captures before it sleeps, so a drawn box costs one capture and
# no wait; it waits only on a blank pane, for FLEET_PULSE_PUSH_BOX_TICKS polls
# of 0.5 s (default 60: 30 s). A pane that never draws ends the wait, and its
# push falls to #860's never-drawn recovery and, still unshown, to the floor.
_PUSH_BOX_TICKS_DEFAULT=60

# _held_push_floor_holds <marker> <floor_s>: whether the floor holds a push to the
# manager instance in _mgr_token. The marker must name that instance and be at
# most <floor_s> old. A marker dated ahead of the clock is expired, never fresh:
# an RTC-less host boots up to an hour behind real time, so a marker written
# before the reboot reads as future-dated, which marker_age_within would read as
# fresh for the whole skew (plane-emit.sh reads its wedge marker the same way).
_held_push_floor_holds() {
    local marker="$1" floor="$2" age
    [ -f "$marker" ] || return 1
    [ "$(trap - ERR; cat "$marker" 2>/dev/null)" = "$_mgr_token" ] || return 1
    age=$(( $(date +%s) - $(stat_mtime "$marker" 2>/dev/null || echo 0) ))
    [ "$age" -ge 0 ] && [ "$age" -le "$floor" ]
}

# Returns the push's delivery verdict, which debounce_notify reads (#900: a send
# that reached nobody must not buy the window): 0 submitted; 3 typed and not
# submitted (#1236), or not typed because the box held text, showed a menu or
# could not be read, or the floor is fresh; 1 not sent; 4 not typed because the
# manager has no session, and nothing else. A non-zero leaves the alert's window
# open. No manager configured returns 0: there is nobody to send to. With nobody
# there _NOTICE_LOST is 1, so the notice does not count (episode_open).
notify_manager() {
    _claudlobby_sweep_current
    local bot_dir="$1" msg="$2" target="" mgr="" mgr_socket="" rc=0 floor marker pane box_ticks
    _NOTICE_LOST=1
    target=$(trap - ERR; _manager_target "$bot_dir") || return 0
    [ -n "$target" ] || return 0
    mgr_socket="${target%%|*}"; mgr="${target##*|}"
    check_tmux_session "$mgr" "$mgr_socket" || return 4
    _NOTICE_LOST=0
    floor="${FLEET_PULSE_HELD_PUSH_FLOOR_S:-$_HELD_PUSH_FLOOR_S_DEFAULT}"
    case "$floor" in ''|*[!0-9]*) floor="$_HELD_PUSH_FLOOR_S_DEFAULT" ;; esac
    marker="$state_dir/held-push.$(printf '%s' "$target" | tr -c 'A-Za-z0-9._-' '_')"
    _resolve_manager_token "$bot_dir"
    if _held_push_floor_holds "$marker" "$floor"; then
        echo "fleet-pulse: $mgr did not take a push less than ${floor}s ago; $(basename "$bot_dir")'s alert waits for the floor to lapse" >&2
        return 3
    fi
    pane=$(trap - ERR; pane_capture "$mgr_socket" "$mgr" 2>/dev/null) || pane=""
    if pane_is_held "$pane"; then
        echo "fleet-pulse: $mgr's box holds text; $(basename "$bot_dir")'s alert is not typed into it" >&2
        return 3
    fi
    # A menu reads typed keys as choices, so the send would type nothing into it
    # and refuse (#2326). Asked here, on the same capture, as for a held box: the
    # alert stays open, with no floor and no send_miss each sweep (#997).
    if pane_is_menu "$pane"; then
        echo "fleet-pulse: $mgr's pane shows a menu; $(basename "$bot_dir")'s alert is not typed into it" >&2
        return 3
    fi
    # Attribute any send_miss to THIS bot's ledger — it is the one whose manager
    # could not be reached. bot_tmux_send sanitizes + two-step sends.
    box_ticks="${FLEET_PULSE_PUSH_BOX_TICKS:-$_PUSH_BOX_TICKS_DEFAULT}"
    case "$box_ticks" in ''|*[!0-9]*) box_ticks="$_PUSH_BOX_TICKS_DEFAULT" ;; esac
    BOT_DIR="$bot_dir" BOT_ID="$(basename "$bot_dir")" PANE_READY_TICKS="$box_ticks" \
        bot_tmux_send "$mgr_socket" "$mgr" "[FLEET-PULSE] $msg" || rc=$?
    case "$rc" in
        0) rm -f "$marker" ;;
        3) printf '%s' "$_mgr_token" > "$marker" 2>/dev/null || true ;;
        # pane_send_verified's 4: nothing typed, because a menu opened or text
        # landed in the box since the capture above (#2326), or the pane could not
        # be read. Not taken, as for those checks, so 3, and 4 keeps its one
        # meaning (#997).
        4) rc=3 ;;
    esac
    return "$rc"
}

# Wrapper: notify_manager needs bot_dir, but debounce_notify passes only
# the message. We close over _current_bot_dir for each iteration. A manager
# with no session (4) counts as sent here: the debounce records the alert
# against the empty recipient, and the recipient change re-fires it once a
# manager appears (#831).
_notify_current_bot() {
    local rc=0
    notify_manager "$_current_bot_dir" "$1" || rc=$?
    [ "$rc" -ne 4 ] || return 0
    return "$rc"
}

# _alert_current_bot <suffix> <type> <text> [since]
# One alert about the bot in the loop, "<bot> <type> — <text>": the debounced
# push to its manager, then _page_manager_subject. Every per-bot alert below
# opens here and closes in _clear_current_bot, except the reminder about a bot
# stopped on purpose, which is not an alert (#2243), and bot_subreaper_missing,
# which opens through _push_current_bot. <since> is the start of the problem,
# where the check knows it (debounce_notify).
_alert_current_bot() {
    _push_current_bot "$1" "$2" "$3" "${4:-}"
    _page_manager_subject "$1" "$2" "$bot_id $2 — $3"
}

# _until_left_alone <bot_dir>
# What an alert that a bot is down adds while somebody asked that nothing restarts it (`bot leave-alone`, #4075):
# until when. Its reason stays out, since the alert goes to a chat.
_until_left_alone() {
    local end
    end=$(bot_left_alone "$1" || true)
    [ -z "$end" ] || printf '; the bot is left alone until %s, so keepalive does not restart it before then' "$end"
}

# _push_current_bot <suffix> <type> <text> [since]
# The alert's debounced push alone, with no post to the fleet's channel: for a
# notice whose push the manager can act on even when the bot is the manager
# itself (bot_subreaper_missing, #2892). It closes in _clear_current_bot too.
_push_current_bot() {
    debounce_notify "$state_dir" "$fleet.$bot_id" "$1" _notify_current_bot "$bot_id $2 — $3" "$_mgr_token" "$_RENOTIFY_AFTER_S" "${4:-}"
}

# _turn_waits_on
# Does the open turn of the bot in the loop wait on a command the bot started itself
# (#3229)? 0 when such a command still runs, with its program's name (or nothing, when
# that is not one name). 1 when no turn is open, no such command runs, or nobody can
# tell. The process list says it, not the screen, whose words change with Claude Code.
_turn_waits_on() {
    local _pid
    [ -e "$_current_bot_dir/data/.turn-open" ] || return 1
    _pid=$(trap - ERR; bot_tmux "$_bot_socket" list-panes -t "=${session_name}:" -F '#{pane_pid}' 2>/dev/null) || return 1
    python3 -I -S "$LIB_DIR/../standalone/pane_process.py" "$_pid" || return 1
}

# _clear_current_bot <suffix>
# Closes one alert's episode: its debounce marker, and the marker of its post to
# the fleet's channel (_page_manager_subject), so the next episode posts again.
_clear_current_bot() {
    debounce_clear "$state_dir" "$fleet.$bot_id" "$1"
    debounce_clear "$state_dir" "$fleet.$bot_id" "$1.paged"
}

# _page_manager_subject <suffix> <type> <message>
# When the bot in the loop is the fleet manager, its alert also goes to the
# fleet's alert channel, once an episode (#997): the push above lands in that
# manager's own pane, the one pane that cannot act on it. debounce_notify with
# no recipient makes it once: its marker, <suffix>.paged, is written only after
# a post went out, so it is tried on every sweep the alert holds until one
# does, whatever the push did. The post is _reader_page's, through the
# escalation's chat and sender; with no chat resolved the sweep has already
# said so.
_paged_type=""
_page_manager_subject() {
    bot_is_manager "$_current_bot_dir" || return 0
    [ -n "$_ESCALATION_CHAT_ID" ] || return 0
    _paged_type="$2"
    debounce_notify "$state_dir" "$fleet.$bot_id" "$1.paged" _post_manager_alert "FLEET ALERT (${fleet} manager): $3"
}

# debounce_notify's callback for _page_manager_subject: 0 once the post went
# out. A failed one is disclosed by _reader_page and recorded here.
_post_manager_alert() {
    _reader_page "manager_$_paged_type" "$1"
    [ "$_READER_PAGE_FAILED" = 1 ] || return 0
    emit_fleet_event "alert_delivery_failed" "pulse" \
        '{"for_event":"'"$_paged_type"'","channel":"telegram","exit":'"$_READER_PAGE_RC"',"debounced":false}' \
        "$_current_bot_dir" "$bot_id"
    return 1
}

# --- Pre-sweep: dispatch-overdue scan (once, not per-bot) ---
# Runs dispatch-overdue.py --all against the plane exactly once.
# Output is stored in a temp file for per-bot lookup inside the loop.
# --bots-dir enables respawn detection (#835): a past-deadline row whose worker
# restarted after it was dispatched is marked orphaned, never overdue. The
# session holding that task id is gone, so it can never be echoed and the row
# would alarm every cycle until it aged out.
_overdue_cache=$(safe_mktemp)
# The overdue reader's rc and stderr are KEPT (chunk 5): once the reader is
# flipped to the plane, a refusal (rc 3 -- the plane unreachable, or holding no
# bot of this fleet) leaves the cache EMPTY, and an empty cache reads as "nothing
# overdue". _overdue_reader_guard turns that into a page, after the escalation
# chat is resolved below.
_overdue_reader_rc=0
_overdue_reader_err=$(safe_mktemp)
# The matcher reads the plane of THIS fleet (F18 R2a): no ledger paths, no
# file-exists gate — a gate on the retired file once switched the whole
# pre-sweep OFF on a host whose files were gone (found by the R1 harness port).
# One run answers both questions: a row's verdict says whether it is overdue
# (_check_overdue) or orphaned (_emit_new_orphans).
python3 "$LIB_DIR/dispatch-overdue.py" --all --fleet "$fleet" \
    --bots-dir "$BOTS_DIR" 2>"$_overdue_reader_err" > "$_overdue_cache" ||
    { _overdue_reader_rc=$?; unset CLAUDLOBBY_JOB_FD; }

# --- Pre-sweep: compactions (#2206), once, not per bot ---
# Each bot's Claude Code compactions go onto the plane as `compaction` events,
# once each, through the CLI door: it reads only what each transcript appended
# since its cursor in the fleet's state. A refusal is reported here and retried
# next pass (no cursor moved); it never stops the sweep. It runs in a subshell
# with no ERR trap and no errexit: on macOS the escalation page went missing in
# the harness only while this step ran unisolated, so whatever a shell does with
# a failure in there (bash 3.2 included) costs this step and nothing after it.
_compactions_err=$(safe_mktemp)
_compactions_rc=0
( trap - ERR; set +e
  claudlobby_cli --root "$CLAUDLOBBY_ROOT" --fleet "$fleet" --json fleet compactions record ) \
    >/dev/null 2>"$_compactions_err" || _compactions_rc=$?
if [ "$_compactions_rc" -ne 0 ]; then
    echo "fleet-pulse: compactions not recorded (rc=${_compactions_rc}): $(tail -c 300 "$_compactions_err" 2>/dev/null | tr '\n' ' ' || true)" >&2
fi


# --- ONE send-and-disclose primitive for every debounced reader-outage page
# (the fold's F7): `_overdue_page`, `_events_page` and `_esc_task_page` were
# three hand-typed copies differing only in the printf TAG — a fourth
# reader-outage page would have been a fourth copy. `debounce_notify` invokes its
# callback with exactly ONE argument (the message), so each name below stays a
# thin wrapper naming its own TAG and returning `_READER_PAGE_FAILED`: a page that
# did not go out is not marked, so the next sweep sends it again. The post of an
# alert about the fleet manager goes through it too (_post_manager_alert, #997),
# which records a failure with tg-post's exit, `_READER_PAGE_RC`.
_READER_PAGE_FAILED=0
_READER_PAGE_RC=0
_reader_page() {  # _reader_page <tag> <message>
    _claudlobby_sweep_current
    local _tag="$1" _rc=0
    TELEGRAM_GROUP_CHAT_ID="$_ESCALATION_CHAT_ID" TELEGRAM_STATE_DIR="${_ESCALATION_STATE_DIR:-}" \
        TELEGRAM_BOT_TOKEN="${_ESCALATION_TOKEN:-}" \
        "$LIB_DIR/tg-post.sh" "$2" >/dev/null 2>&1 || _rc=$?
    _READER_PAGE_RC=$_rc
    _READER_PAGE_FAILED=0
    if [ "$_rc" -ne 0 ]; then
        printf '%s ALERT-DELIVERY-FAILED escalation %s: tg-post exit %s -- will retry next pass\n' "$(ts_iso)" "$_tag" "$_rc" >&2
        _READER_PAGE_FAILED=1
    fi
}

# --- The reminder about bots stopped on purpose (#2243), when the fleet's lead is one of them ---
# A reminder goes to the lead's pane, and a stopped lead has none. So while it is stopped, one message for the whole
# team goes to the team's chat, on the same days, and no other bot's reminder is raised. It counts as told only once
# the chat took it: with no chat known, or after a post that failed, the next sweep tries again.
_lead_stopped_page() { _reader_page lead_stopped "$1"; return "$_READER_PAGE_FAILED"; }

# _remind_of_stopped_lead <seconds stopped>: the lead is the bot in the loop, and its stop record was just read.
_remind_of_stopped_lead() {
    if [ -z "$_ESCALATION_CHAT_ID" ]; then
        echo "fleet-pulse: $bot_id, the lead of $fleet, is stopped and no chat is known, so nobody was reminded" >&2
        return 0
    fi
    debounce_notify "$state_dir" "$fleet.$bot_id" "stopped_reminded.paged" _lead_stopped_page \
        "FLEET REMINDER (${fleet}): $bot_id, the lead of the team, is stopped: on purpose since $(epoch_to_iso_utc "$_STOP_EPOCH" || true) by $_STOP_BY, $(( $1 / 86400 )) days ago. While it is, nobody leads the team. A reminder, not an outage: if the team should run again, claudlobby --fleet $fleet fleet start starts it." \
        "" "$_remind_s"
}

# _lead_is_stopped: whether the fleet's lead is stopped on purpose, by the two facts the loop below reads for each
# bot. Its own copies of the record's variables keep those of the bot in the loop.
_lead_is_stopped() {
    local dir service _STOP_EPOCH="" _STOP_BY=""
    for dir in "${sweep_dirs[@]}"; do
        bot_is_manager "$dir" || continue
        service=$(bot_conf_get "$dir" BOT_SERVICE "")
        if [ -n "$service" ] && ! svc_is_registered "$dir" "$service" && _stop_record_read "$dir"; then
            return 0
        fi
    done
    return 1
}

# --- Cutover overdue-reader guard (chunk 5): a REFUSED --all is not "nothing overdue" ---
# The overdue reader refuses (rc 3) when the plane cannot serve — there is
# nothing to fall back to; the sweep above keeps its rc and stderr,
# and this guard pages -- debounced, like every other notice here -- so a dark
# watchdog is a paged watchdog. rc 0 clears the marker; any other rc is
# disclosed on stderr and never paged (rc 2 is a call-shape bug, not an outage).
_overdue_page() { _reader_page overdue_reader_unreachable "$1"; return "$_READER_PAGE_FAILED"; }

# A brand-new fleet pages this guard ONCE: its first pulse's pre-sweep runs before
# the sweep's own emissions mint the fleet's identity, so the matcher refuses
# ("holds no bot of fleet") and the next pass clears it. Kept rather than
# special-cased (the R2b-2 adversarial lens): that refusal is also the ONLY
# signal a timer with a wrong CLAUDLOBBY_ROOT ever gives, since the sweep's own
# emissions would mint the identity in the wrong plane and silence it next pass.
_overdue_reader_guard() {
    case "${_overdue_reader_rc:-0}" in
        0) debounce_clear "$state_dir" "$fleet" overdue_reader_unreachable; return 0 ;;
        3) ;;
        *) echo "fleet-pulse: overdue reader exited ${_overdue_reader_rc}: $(tail -1 "${_overdue_reader_err:-/dev/null}" 2>/dev/null | cut -c1-160)" >&2; return 0 ;;
    esac
    local _why
    _why=$(grep -m1 UNREACHABLE "${_overdue_reader_err:-/dev/null}" 2>/dev/null | cut -c1-200)
    [ -n "$_ESCALATION_CHAT_ID" ] || { echo "fleet-pulse: overdue reader UNREACHABLE and no escalation chat - the watchdog is dark for overdue dispatches: ${_why}" >&2; return 0; }
    debounce_notify "$state_dir" "$fleet" overdue_reader_unreachable _overdue_page \
        "FLEET ALERT: the overdue reader for ${fleet} is UNREACHABLE - the watchdog cannot see overdue dispatches until the plane is restored. (${_why})" \
        "" 600 "" || true
    return 0
}

# _emit_new_orphans <bot_dir> <bot_id>
# Record each orphaned dispatch ONCE, the first sweep it is seen (#835).
#
# An aged-out row (#460) is an abandoned task — nothing to do. An orphan is work
# the fleet lost to its OWN restart, which is actionable: it can be re-dispatched.
# Making it inert for the alarm and otherwise unrecorded would trade this issue's
# noise for the silence of #826/#831/#833, which defeats the operator the same way.
#
# Latched on task-id set membership, not a time window: orphan-ness is monotonic
# (once .spawn is newer than the dispatch it stays newer), so "have I seen this
# id" is the natural once-only test and it needs none of debounce_notify's
# machinery. It also survives the marker moving — a bot dir reset that removes
# .spawn would otherwise let long-dead rows revert to overdue and alarm afresh.
# Recorded to the event ledger only; deliberately no manager push, because the
# whole point is that these are not the operator's emergency.
_emit_new_orphans() {
    local _o_dir="$1" _o_bot="$2" _seen="$state_dir/${fleet}.${2}.orphaned" _oasg _overdict _tid
    [ -s "$_overdue_cache" ] || return 0
    while read -r _ob _oda _oexp _oel _oasg _overdict _tid; do
        [ "$_overdict" = orphaned ] || continue
        [ "${_tid:--}" != "-" ] || continue
        grep -qxF "$_tid" "$_seen" 2>/dev/null && continue
        printf '%s\n' "$_tid" >> "$_seen"
        emit_fleet_event "dispatch_orphaned" "pulse" \
            '{"dispatched_at":'"$_oda"',"expected_by":'"$_oexp"',"task_id":"'"$_tid"'","reason":"worker respawned after dispatch"}' \
            "$_o_dir" "$_o_bot"
    done < <(grep "^${_o_bot} " "$_overdue_cache" || true)
}

# _check_overdue <bot_dir> <bot_id>
# Check 6: one page per overdue assignment (#2457). Every overdue row is
# recorded on the plane each sweep (overdue_dispatch), and an assignment pages
# its manager once. The row and the page both name the assignment and its task
# (#2115), and the assignment's id goes into
# <fleet>.<bot>.dispatch_alerted. The id stays while the reader lists the
# assignment past due, whatever the verdict (overdue, or deferred: orphaned,
# progress_grace, max_age_cap), and goes when the reader stops listing it:
# closed, retired or no longer past due. So the one new fact that pages is
# another assignment past its deadline. The grace taking a row off the overdue
# list and then lapsing is none, and neither is a manager restart or time:
# this check does not use debounce_notify, whose recipient change and
# re-notify window would page the same assignment again. task recheck re-asks
# the manager about a task past its deadline once a day.
#
# An id is recorded only once its page was submitted: a page no manager
# session took records nothing, so it goes out once a manager is there (#831).
# A reader that did not answer changes nothing, since no row of it can be
# read as closed.
_check_overdue() {
    local _c_dir="$1" _c_bot="$2" _seen="$state_dir/${fleet}.${2}.dispatch_alerted"
    local _nl=$'\n' _old="" _keep="" _new="" _named="" _oldest=0 _n=0 _what
    local _cb _da _exp _elapsed _asg _verdict _tid
    [ "${_overdue_reader_rc:-0}" -eq 0 ] || return 0
    [ -s "$_overdue_cache" ] || [ -e "$_seen" ] || return 0
    if [ -e "$_seen" ]; then IFS= read -r -d '' _old < "$_seen" || true; fi
    while read -r _cb _da _exp _elapsed _asg _verdict _tid; do
        [ -n "${_tid:-}" ] || continue
        if [ "$_verdict" = overdue ]; then
            emit_fleet_event "overdue_dispatch" "pulse" \
                '{"dispatched_at":'"$_da"',"expected_by":'"$_exp"',"elapsed_seconds":'"$_elapsed"',"assignment_id":"'"$_asg"'","task_id":"'"$_tid"'"}' "$_c_dir" "$_c_bot"
        fi
        case "$_nl$_old" in
            *"$_nl$_asg$_nl"*) _keep="$_keep$_asg$_nl" ;;
            *)
                [ "$_verdict" = overdue ] || continue
                _new="$_new$_asg$_nl"
                _n=$((_n + 1))
                [ "$_elapsed" -gt "$_oldest" ] && _oldest="$_elapsed"
                _named="${_named:+$_named, }$_asg"
                [ "$_tid" = - ] || _named="$_named (task $_tid)"
                ;;
        esac
    done < <(grep "^${_c_bot} " "$_overdue_cache" || true)
    if [ -n "$_new" ]; then
        _what="a dispatched task is ${_oldest}s past its deadline"
        [ "$_n" -eq 1 ] || _what="$_n dispatched tasks are past their deadlines, the oldest by ${_oldest}s,"
        if notify_manager "$_c_dir" "$_c_bot overdue_dispatch — $_what with no terminal linked report: $_named. Waiting on something outside the worker? Move its deadline: claudlobby --json assignment reschedule ASSIGNMENT_ID --expected-by RFC3339|none --reason TEXT --request-id UUID"; then
            _keep="$_keep$_new"
        fi
    fi
    [ "$_keep" != "$_old" ] || return 0
    if [ -z "$_keep" ]; then
        rm -f "$_seen"
    elif ! { printf '%s' "$_keep" > "$_seen.tmp" && mv -f "$_seen.tmp" "$_seen"; }; then
        echo "fleet-pulse: the overdue pages sent for $_c_bot could not be recorded in $_seen" >&2
    fi
    return 0
}

# --- Check 5b input: how each bot's newest turn ended (#3126) ---------------
# claudlobby/turn_marks.py owns the question (last_turn); one process a sweep asks
# it for every bot folder and prints "<bot> <TAB> <end time> <TAB> <error>", the
# error empty after a normal end, and no line where there is nothing to say.
_LAST_TURNS='import os, sys, time
root = os.path.realpath(sys.argv[1])
for _ in range(3):
    root = os.path.dirname(root)
sys.path.insert(0, root)
from claudlobby.turn_marks import last_turn
for folder in sys.argv[2:]:
    said = last_turn(folder, time.time())
    if said:
        print("%s\t%d\t%s" % (os.path.basename(folder.rstrip("/")), *said))'
_last_turns=$(trap - ERR; python3 -I -S -c "$_LAST_TURNS" "$LIB_DIR/lib-common.sh" "${sweep_dirs[@]}") || {
    echo "fleet-pulse: cannot read how the bots' last turns ended; no failed turn is judged this sweep" >&2
    _last_turns=""
}

# _check_failed_turn
# The newest turn of the bot in the loop ended on an error and nothing has come
# after it, so it sits idle in the middle of its task. The manager is told once a
# stop: the marker holds the end time of the stop last told, and is written only
# once the line reached the manager's pane. A line that reached nobody goes out
# again on the next sweep, while the stop is news. A turn that ends normally
# closes it, and a busy pane is a turn that runs, whatever the marks say. The
# plane's row is the bot's own hook's (usage-limit-hook.sh), so nothing is
# recorded here.
#
# The manager's own stop goes where activity_stuck goes (_alert_current_bot), and
# its markers are that alert's. The line starts a turn in the manager's pane, and
# while the error lasts that turn fails too: told as a stop of its own, it would
# bring the next line on every sweep. So the pane is told again only when the
# manager has called a tool since, and the alert channel only when a turn has
# ended normally: errors that come and go are one post there.
_check_failed_turn() {
    local _nl=$'\n' _tab=$'\t' _row _ended _error _told="" _text
    local _marker="$state_dir/$fleet.$bot_id.turn_failed_alerted"
    case "$_nl$_last_turns" in *"$_nl$bot_id$_tab"*) ;; *) return 0 ;; esac
    _row=$_nl$_last_turns$_nl; _row=${_row#*"$_nl$bot_id$_tab"}; _row=${_row%%"$_nl"*}
    _ended=${_row%%"$_tab"*}; _error=${_row#*"$_tab"}
    if [ -z "$_error" ]; then _clear_current_bot turn_failed_alerted; return 0; fi
    ! pane_is_busy "$_pane_buf" || return 0
    _text="its last turn ended on an error ($_error) $(( ($(date +%s) - _ended) / 60 )) min ago and nothing has come after it. Send it one message: it carries on from where it stopped."
    if bot_is_manager "$bot_dir"; then
        if [ -f "$_marker" ] && marker_is_newer "$bot_dir/data/.last-tool-call" "$_marker"; then
            debounce_clear "$state_dir" "$fleet.$bot_id" turn_failed_alerted
        fi
        # Errors that come and go are one episode, which began with the first stop.
        [ ! -e "$_marker.since" ] || _ended=""
        _alert_current_bot turn_failed_alerted turn_failed "$_text" "$_ended"
        return 0
    fi
    [ ! -f "$_marker" ] || IFS= read -r _told < "$_marker" || true
    [ "$_told" != "$_ended" ] || return 0
    notify_manager "$bot_dir" "$bot_id turn_failed — $_text" || return 0
    printf '%s\n' "$_ended" > "$_marker" ||
        echo "fleet-pulse: that the manager was told about $bot_id's failed turn could not be recorded in $_marker" >&2
}

# --- Check 7 input: the #1024 mirror — reported, never re-tasked ------------
# Scanned lazily and at most once per sweep, on the first bot that has the check
# armed. The scan is fleet-wide but the knobs are per-bot, so a fleet with the
# check off everywhere pays nothing at all, and a fleet whose bots are tuned
# differently still pays for exactly one scan.
#
# The matcher is deliberately asked for NO threshold: it reports every
# unretasked worker with its idle time, and each bot applies its own policy
# below. Same split activity_stuck already uses — the helper owns the join, the
# caller owns the policy.
_unassigned_cache=""
_unassigned_scanned=0
_ensure_unassigned_scan() {
    [ "$_unassigned_scanned" -eq 0 ] || return 0
    _unassigned_scanned=1
    _unassigned_cache=$(safe_mktemp)
    # rc kept (chunk 7a): a flipped reader REFUSES (rc 3) when the plane cannot
    # serve, and an empty cache would read as "no idle workers"; the refusal is
    # disclosed on stderr (the overdue reader pages; the idle check is quieter
    # by design — it is an advisory notice, not an alert).
    _unassigned_rc=0
    python3 "$LIB_DIR/dispatch-overdue.py" --unassigned --fleet "$fleet" \
        2>"$_unassigned_cache.err" > "$_unassigned_cache" || _unassigned_rc=$?
    if [ "$_unassigned_rc" -ne 0 ]; then
        unset CLAUDLOBBY_JOB_FD
        echo "fleet-pulse: the idle-worker reader exited ${_unassigned_rc} — worker_unassigned cannot be judged this pass: $(tail -1 "$_unassigned_cache.err" 2>/dev/null | cut -c1-160)" >&2
        : > "$_unassigned_cache"
    fi
    rm -f "$_unassigned_cache.err"
}

# A bot.conf value that must be an integer. A non-numeric (or empty) setting
# would abort the whole sweep at the `-gt` below under set -e, so it degrades to
# the default rather than taking the fleet's pulse down with it.
_int_or() {  # _int_or <value> <default>
    case "${1:-}" in
        ''|*[!0-9-]*) printf '%s' "$2" ;;
        *)            printf '%s' "$1" ;;
    esac
}

# --- wip_uncommitted: the paths ARE the fact, not the count ------------------
#
# THIS IS NOT ALERT FATIGUE. It is a COMPOSED INSTRUCTION THAT BECAME
# UNFOLLOWABLE AND WAS THEREFORE UNFOLLOWED. The decision table says of this
# event, in these words, "Do NOT restart -- task is in flight". On one fleet it
# fired 4,689 times, so the rule as written forbids ever restarting a worker at
# all. Two managers had independently stopped obeying it, neither having decided
# to. The fix therefore has to make the rule FOLLOWABLE -- which means the row
# must DISCRIMINATE, not fire less often.
#
# MEASURED BEFORE DESIGNING (2026-09-22, this host, two fleets that emit and two
# that emit none), and measured again independently on both fleets by a second
# reader who reached the same conclusion:
#   5,284 rows in the 2.4 days the plane retains (read at --tail 40000, so the
#   figure is a count and not the ceiling -- a first read of this population at
#   the door default returned exactly 500 for two different fleets, and
#   `claudlobby event list` discloses no truncation).
#   95.2% of them -- 5,033 -- from EIGHT (bot,repo) pairs whose dirty_files count
#   NEVER CHANGED across the whole window. The other 4.8% is the handful of bots
#   doing real edits, and their counts move.
#   85.5% of all firings report a SINGLE dirty path (4,001 of 4,683 at one file,
#   670 at two, 11 at four or more) -- the build-artifact shape.
#   A live sweep of 108 checkouts: 9 dirty, ALL NINE untracked-only and not one
#   of them work in flight -- a venv, a nested clone, three bot data dirs,
#   node_modules, a file named after a shell redirect.
#
# THE COUNT CANNOT SEPARATE THOSE. "M lib/foo.py" and "?? .venv/" are both 1, so
# a manager reading the row has no way to tell the case the rule protects from
# the case that makes the rule impossible.
#
# NOT A FILTER, AND THAT IS THE LOAD-BEARING DECISION. Excluding untracked paths
# is the obvious fix and it silences the alert in the one case where the work is
# UNRECOVERABLE: a new file has no copy anywhere until it is added. Measured on
# the same estate, 40-65% of the last fortnight of commits per repo ADD at least
# one file, so every one of those passed through an untracked phase.
# Tracked-versus-untracked is a FACT THE READER NEEDS, never a gate.
#
# NOT A DEBOUNCE EITHER, for the same shape of reason. Suppressing an unchanged
# repeat would cut the 95% at a stroke, and it would also mean a bot paused
# mid-edit stops appearing in the window a manager queries before restarting it.
# The noise that remains is a READ-side rollup, which #930 already owns -- this
# event is the top line of its own measurement (6,750 of the rows it counted) --
# so every tick still emits and a "--since 10m" question stays truthful.
_wip_payload() {   # <state_dir> <fleet>.<bot> <repo_name> <porcelain-text>
    local state_dir="$1" owner="$2" repo_name="$3" porcelain="$4"
    local total untracked tracked max key hash_file ts_file cur prev_ts now_epoch
    local unchanged=0 paths="" line shown=0 tmp
    total=$(printf '%s\n' "$porcelain" | wc -l | tr -d ' ')
    untracked=$(printf '%s\n' "$porcelain" | grep -c '^??' || true)
    tracked=$(( total - untracked ))
    max="${OBSERVABILITY_WIP_PATHS_MAX:-10}"

    # THE BOUND IS STATED, never implied (#1742 estate-wide): paths_shown beside
    # paths_total, so a capped list can never read as the whole of the dirt.
    # The loop can stop before the text ends, hence `|| true`, as in pane_is_idle.
    while IFS= read -r line; do
        [ "$shown" -lt "$max" ] || break
        [ -z "$paths" ] || paths="$paths,"
        paths="$paths\"$(json_escape "$line")\""
        shown=$(( shown + 1 ))
    done < <(printf '%s\n' "$porcelain" 2>/dev/null || true)

    # How long this EXACT state has been true, by the hash+timestamp idiom
    # check 3 already uses for pane_stuck -- one idiom in this file, not two.
    # It is a FLOOR and the skill row says so: it measures since this sweep
    # first saw this state, which on a fresh marker is not when the edit landed.
    key=$(printf '%s' "${owner}.${repo_name}" | tr -c 'A-Za-z0-9._-' '_')
    hash_file="$state_dir/${key}.wip_hash"
    ts_file="$state_dir/${key}.wip_ts"
    cur=$(printf '%s' "$porcelain" | md5sum 2>/dev/null | cut -d' ' -f1 \
          || printf '%s' "$porcelain" | md5 2>/dev/null || echo nohash)
    now_epoch=$(date +%s)
    if [ -f "$hash_file" ] && [ "$(cat "$hash_file" 2>/dev/null || true)" = "$cur" ] \
       && [ -f "$ts_file" ]; then
        prev_ts=$(cat "$ts_file" 2>/dev/null || printf '%s' "$now_epoch")
        unchanged=$(( now_epoch - prev_ts ))
    else
        printf '%s' "$now_epoch" > "$ts_file" 2>/dev/null || true
    fi
    tmp="$(safe_mktemp)"
    printf '%s' "$cur" > "$tmp" && mv "$tmp" "$hash_file" 2>/dev/null || true

    # dirty_files is KEPT: it is what the shipped readers and the decision table
    # already name, and removing it would break them to no purpose.
    printf '{"repo":"%s","dirty_files":%s,"dirty_tracked":%s,"dirty_untracked":%s,"paths":[%s],"paths_shown":%s,"paths_total":%s,"unchanged_for_s":%s}' \
        "$(json_escape "$repo_name")" "$total" "$tracked" "$untracked" \
        "$paths" "$shown" "$total" "$unchanged"
}

# Resolve the escalation Telegram target via the shared fleet-alert resolver, so
# this path and lib-common _emit_fleet_signal resolve the same
# chat-id (override → composed fleet env → bot.conf scan). Fleet-scoped: a fleet's
# escalation must not page a peer fleet's channel, and an empty result keeps the
# loud no-receiver warning below.
# Resolved before the bot loop: an alert about the fleet manager pages this pair (#997).
_claudlobby_sweep_current
resolve_alert_target "$BOTS_DIR" fleet   # sets the _alert_* pair and its token (sourced lib-common)
# shellcheck disable=SC2154
_ESCALATION_CHAT_ID="$_alert_chat_id"
# shellcheck disable=SC2154
_ESCALATION_STATE_DIR="$_alert_state_dir"
# shellcheck disable=SC2154
_ESCALATION_TOKEN="$_alert_token"

# No chat ID anywhere means the critical-alert safety net is mute. Say so
# loudly rather than no-op silently.
if [ -z "$_ESCALATION_CHAT_ID" ]; then
    # shellcheck disable=SC2154
    if [ -n "${_alert_refusal:-}" ]; then
        echo "fleet-pulse: WARNING — escalation Telegram target REFUSED: ${_alert_refusal}. Critical fleet alerts will NOT be delivered to Telegram." >&2
    else
        echo "fleet-pulse: WARNING — no escalation Telegram chat ID resolved; critical fleet alerts will NOT be delivered. Set FLEET_PULSE_ESCALATION_CHAT_ID, or ensure at least one bot's bot.conf defines TELEGRAM_GROUP_CHAT_ID." >&2
    fi
fi
# A REFUSED target is the watchdog's page channel dark by configuration. Raise
# it through the shared alert primitive — a plane event and the manager's pane,
# the channels that do not need the refused target — once, then daily while it
# holds; cleared the moment the pair resolves.
_target_refused_page() { emit_failure_alert "$BOTS_DIR" "alert_target_refused" "$1"; }
if [ -n "${_alert_refusal:-}" ]; then
    unset CLAUDLOBBY_JOB_FD
    debounce_notify "$state_dir" "$fleet" alert_target_refused _target_refused_page \
        "fleet-pulse escalation for ${fleet}: ${_alert_refusal}" "" 86400 "" || true
else
    debounce_clear "$state_dir" "$fleet" alert_target_refused
fi

# --- a daily job that never ends ----------------------------------------------
# The plugin reload and the connector download each record the step they are in.
# One still running and a day in the same step has missed its next run: a timer
# starts no second copy of a job that is running, so the job cannot say so
# itself. Raised once, then daily.
# _stuck_step <record> <pid> <its command line names this>: that step, or nothing.
_stuck_step() {
    [ -n "$2" ] && [ -n "$(find "$1" -mtime +0 2>/dev/null || true)" ] || return 0
    case "$(ps -ww -o args= -p "$2" 2>/dev/null || true)" in
        *"$3"*) sed -n 's/^step=//p' "$1" 2>/dev/null || true ;;
    esac
}
_reload_stuck_page() { emit_failure_alert "$BOTS_DIR" "reload_failed" "$1"; }
_copies_stuck_page() { emit_failure_alert "$BOTS_DIR" "connector_copies_stuck" "$1"; }
# _report_stuck <marker> <page function> <message, or empty when none is stuck>
_report_stuck() {
    if [ -n "$3" ]; then
        unset CLAUDLOBBY_JOB_FD
        debounce_notify "$state_dir" "$fleet" "$1" "$2" "$3" "" 86400 "" || true
    else
        debounce_clear "$state_dir" "$fleet" "$1"
    fi
}
_stuck=""
for _rs_f in "$CLAUDLOBBY_ROOT/state/reload-fleet.inflight/$fleet".*[0-9]; do
    [ "${_rs_f%.*}" = "$CLAUDLOBBY_ROOT/state/reload-fleet.inflight/$fleet" ] || continue  # not a longer name
    _step=$(_stuck_step "$_rs_f" "${_rs_f##*.}" reload-fleet)
    [ -z "$_step" ] || _stuck="the daily reload (pid ${_rs_f##*.}) has been at one step for over a day: $_step. No daily reload of ${fleet} starts until it ends"
done
_report_stuck reload_stuck _reload_stuck_page "$_stuck"
_stuck=""
_rs_f="$CLAUDLOBBY_ROOT/state/connector-copies.inflight/$fleet"
_rs_pid=$(sed -n 's/^pid=//p' "$_rs_f" 2>/dev/null || true)
_step=$(_stuck_step "$_rs_f" "$_rs_pid" _connector-copies-tick)
[ -z "$_step" ] || _stuck="the daily connector download (pid $_rs_pid) has been installing one package for over a day: $_step. No daily connector download of ${fleet} starts until it ends"
_report_stuck copies_stuck _copies_stuck_page "$_stuck"

# --- keepalive_silent (#2862): who keepalive has stopped watching ------------
# Check 5 calls this for every bot. A live, supervised bot (unit installed, not
# stopped, session up: one keepalive-all ticks) whose data/.observed is older
# than the active window is unwatched. The pulse's own first sighting of that,
# a bare epoch in <fleet>.<bot>.unwatched, starts its wait, so a sweep that runs
# before keepalive's first tick after a boot or an update pages nothing. Once
# the wait reaches the bot's OBSERVABILITY_KEEPALIVE_SILENT_THRESHOLD (default
# 600 s; 0 turns the page off for that bot, said on stderr each sweep;
# keepalive.sh reads the same key for where its watch restarts, with 0 as 600),
# the bot is named in the fleet's one keepalive_silent alert after the loop. Any
# other bot keeps no sighting: one stopped, with no unit or with no session is
# not one keepalive watches, and its own checks report it.
_ks_names=""
_ks_detail=""
_keepalive_silent_count() {  # <watched: 0|1>
    local marker="$state_dir/${fleet}.${bot_id}.unwatched" now since threshold last
    if [ "$1" -eq 1 ] || [ "$_svc_checked" -eq 0 ] || [ "$_session_alive" -eq 0 ]; then
        [ ! -e "$marker" ] || rm -f "$marker"
        return 0
    fi
    now=$(date +%s)
    [ -f "$marker" ] || printf '%s\n' "$now" > "$marker"
    since=$(head -c 20 "$marker" 2>/dev/null | tr -cd '0-9' || true)
    [ -n "$since" ] || since=$now
    last=$(stat_mtime "$_current_bot_dir/data/.observed" 2>/dev/null || true)
    if [ -n "$last" ]; then
        last="last watched $(epoch_to_iso_utc "$last" || true)"
    else
        last="no watch recorded"
    fi
    threshold=$(bot_conf_get "$_current_bot_dir" OBSERVABILITY_KEEPALIVE_SILENT_THRESHOLD 600)
    case "$threshold" in ''|*[!0-9]*) threshold=600 ;; esac
    if [ "$threshold" -eq 0 ]; then
        echo "fleet-pulse: keepalive has not watched ${bot_id} (${last}); keepalive_silent is off (OBSERVABILITY_KEEPALIVE_SILENT_THRESHOLD=0)" >&2
    elif [ $(( now - since )) -ge "$threshold" ]; then
        _ks_names="${_ks_names:+$_ks_names }$bot_id"
        _ks_detail="${_ks_detail:+$_ks_detail; }${bot_id} (${last})"
    fi
}

# _held_by_update <bot>: the last update could not put this bot's service back (#2737).
# Its service is missing, masked or not loaded until "host update continue" puts it back,
# so nothing here could help it: the update's own alert and its daily reminder tell a
# person. The names come from claudlobby/fleet_pulse.py, which reads the update record.
# With none, or when the record cannot be read, every bot is judged.
_held_by_update() {
    case " ${CLAUDLOBBY_UPDATE_HELD_BOTS:-} " in *" $1 "*) return 0 ;; esac
    return 1
}

# --- Iterate all bots ---
for bot_dir in "${sweep_dirs[@]}"; do
    [ -d "$bot_dir" ] || continue
    bot_id=$(basename "$bot_dir")
    _claudlobby_sweep_current
    # An update stopping this bot to bring it back is not an outage: nothing to judge or push.
    if bot_planned_restart "$bot_dir"; then
        echo "fleet-pulse: $bot_id: restarting for an update; back on its own" >&2
        continue
    fi
    if _held_by_update "$bot_id"; then
        echo "fleet-pulse: $bot_id: the update could not put its service back; see claudlobby host update status" >&2
        continue
    fi
    _current_bot_dir="$bot_dir"
    # Who the debounced pushes below would reach, resolved once per bot. A
    # restart mid-episode changes this, which is what re-arms the alert.
    _resolve_manager_token "$bot_dir"

    # Load BOT_SERVICE via the helper (handles `export` prefix + no-match safely).
    BOT_SERVICE=$(bot_conf_get "$bot_dir" BOT_SERVICE "")
    # Resolve the bot's private tmux socket the same way keepalive/start-bot do
    # (TMUX_SOCKET, else BOT_SERVICE) so session liveness is checked on the right
    # server. In production this equals BOT_SERVICE; the indirection also lets the
    # validate-bot-change harness name a private socket without a service.
    _member_observed=1
    _bot_socket=$(tmux_socket_for_bot "$bot_dir" 2>/dev/null) || _member_observed=0

    session_name=$(tmux_session_name "$bot_dir")

    # --- Capture pane once per bot (reused by Check 3 + Check 5) ---
    _pane_buf=""
    _session_alive=0
    if check_tmux_session "$session_name" "$_bot_socket"; then
        _session_alive=1
        # Not the plain capture: Check 3 asks whether the input box is empty, and a
        # hint whose words no list holds would read as typed text there.
        _pane_buf=$(trap - ERR; pane_capture "$_bot_socket" "=${session_name}:" 2>/dev/null) || _member_observed=0
    fi

    # --- No installed unit: stopped on purpose, or a unit gone missing (#2243) ---
    # The unit file is the framework's fact that a bot is stopped: activation,
    # keepalive and reconcile read it, through svc_is_registered here. The stop
    # door's record says whether that stop was meant. A recorded stop is silent:
    # no supervision row, no push, no escalation, and a reminder only once it is
    # old (F5). No unit file and no record is its own fault, unit_missing: a unit
    # lost with nobody having stopped it (a botched disenroll, a broken
    # activation, a deleted unit directory). It records one row a sweep, so the
    # escalation counts it, and pushes once an episode, in place of the
    # service_down and session_missing such a bot raised: two alerts, one fault.
    # A bot with no service configured has no unit to lose; Check 1 keeps it.
    # Only where the adapter knows the unit file (svc_is_registered answers 1 on
    # any other OS, which would read every bot as missing its unit).
    # A record beside an installed unit is from a stop that is over once it is
    # older than any stop takes (_STOP_RECORD_STALE_S): it is removed, so the
    # only record the branch above ever reads is one made since the unit went.
    # One the sweep cannot remove is pushed until it is gone.
    _stopped=0
    _unit_missing=0
    _record_kept=0
    if [ -n "$BOT_SERVICE" ] && { [ "$_OS" = Linux ] || [ "$_OS" = Darwin ]; }; then
        if ! svc_is_registered "$bot_dir" "$BOT_SERVICE"; then
            if _stop_record_read "$bot_dir"; then
                _stopped=1
            else
                _unit_missing=1
            fi
        elif _stop_record_read "$bot_dir" \
            && [ $(( $(date +%s) - _STOP_EPOCH )) -ge "$_STOP_RECORD_STALE_S" ]; then
            if rm -f -- "$bot_dir/data/.stopped" 2>/dev/null; then
                echo "fleet-pulse: $bot_id: removed the stop record of $(epoch_to_iso_utc "$_STOP_EPOCH" || true) by $_STOP_BY: its unit is installed again" >&2
            else
                _record_kept=1
            fi
        fi
    fi
    # Checks 0 to 2 judge an installed unit, so neither case reaches them.
    _svc_checked=0
    if [ -n "$BOT_SERVICE" ] && [ "$_stopped" -eq 0 ] && [ "$_unit_missing" -eq 0 ]; then
        _svc_checked=1
    fi
    if [ "$_stopped" -eq 1 ]; then
        # Nothing about its supervision is a fault now: close what was open, so
        # a start that brings the unit back opens fresh episodes.
        for _ep in session_alerted service_alerted crashloop_alerted unit_alerted; do
            _clear_current_bot "$_ep"
        done
        if [ "$_session_alive" -eq 0 ]; then
            for _ep in bridge_alerted subreaper_alerted activity_alerted held_alerted limit_alerted turn_failed_alerted; do
                _clear_current_bot "$_ep"
            done
        fi
        if [ "$_STOPPED_REMIND_DAYS" -gt 0 ]; then
            _remind_s=$(( _STOPPED_REMIND_DAYS * 86400 ))
            _stopped_for=$(( $(date +%s) - _STOP_EPOCH ))
            if [ "$_stopped_for" -ge "$_remind_s" ]; then
                if bot_is_manager "$bot_dir"; then
                    _remind_of_stopped_lead "$_stopped_for"
                elif ! _lead_is_stopped; then
                    debounce_notify "$state_dir" "$fleet.$bot_id" "stopped_reminded" _notify_current_bot \
                        "$bot_id stopped — on purpose since $(epoch_to_iso_utc "$_STOP_EPOCH" || true) by $_STOP_BY, $(( _stopped_for / 86400 )) days ago. A reminder, not an outage: if it should run again, the manager runs claudlobby --json bot start $bot_id." "$_mgr_token" "$_remind_s"
                fi
            fi
        fi
    else
        _clear_current_bot "stopped_reminded"
    fi
    if [ "$_unit_missing" -eq 1 ]; then
        # one cause now: the episodes of the causes it replaces close
        for _ep in session_alerted service_alerted crashloop_alerted; do
            _clear_current_bot "$_ep"
        done
        _um_session=missing
        if [ "$_session_alive" -eq 1 ]; then _um_session=up; fi
        emit_fleet_event "unit_missing" "pulse" '{"unit":"'"$BOT_SERVICE"'","session":"'"$_um_session"'"}' "$bot_dir" "$bot_id"
        _alert_current_bot "unit_alerted" unit_missing \
            "unit '$BOT_SERVICE' is not installed and no stop was recorded (session $_um_session). If it should run, the manager runs claudlobby --json bot start $bot_id; if it was stopped on purpose, claudlobby --json bot stop $bot_id records that."
    else
        _clear_current_bot "unit_alerted"
    fi
    if [ "$_record_kept" -eq 1 ]; then
        _alert_current_bot "stop_record_alerted" stop_record_kept \
            "unit '$BOT_SERVICE' is installed again, but the record of its stop at $(epoch_to_iso_utc "$_STOP_EPOCH" || true) by $_STOP_BY could not be removed: $bot_dir/data/.stopped. Remove it: while it stays, a loss of this unit reads as a deliberate stop and pages no one."
    else
        _clear_current_bot "stop_record_alerted"
    fi

    # --- Boot gate: is this bot's supervised start still in flight? ---
    # A bot whose unit is mid-start has no tmux session and no active unit YET,
    # which is indistinguishable from a dead one by state alone — so Checks 1
    # and 2 both fire on a perfectly healthy boot. Evidence (#1002): on the
    # 2026-08-04 boot storm saul emitted session_missing at 17:27:24 and
    # service_down state=activating at 17:27:26, one tick, one healthy boot, two
    # pages. A service_down whose own payload says "activating" is self-proving
    # as a false positive, and it was the only service_down in that day's ledger.
    #
    # Computed once, before both checks, so they cannot disagree about whether
    # this bot is booting. Mid-start is NO VERDICT, not an all-clear: neither
    # emit nor debounce_clear runs, leaving any genuine pre-existing alert state
    # intact to re-fire once the unit settles.
    #
    # A CRASH LOOP is judged first and is NOT a boot in flight (#1769): the
    # boot gate ages the current phase, and a Restart= loop starts a fresh
    # phase on every attempt, so on its own it called a unit that failed 2,000
    # starts "booting" for 23 h and nothing paged. service_is_crash_looping is
    # the shared fact (keepalive reads it too, and draws a different action).
    _svc_crashloop=0
    _svc_loop_verdict=""
    if [ "$_svc_checked" -eq 1 ]; then
        service_is_crash_looping "$BOT_SERVICE" && _svc_crashloop=1
        _svc_loop_verdict=$CRASH_LOOP_VERDICT
    fi
    _svc_starting=0
    if [ "$_svc_crashloop" -eq 0 ] && [ "$_svc_checked" -eq 1 ] && service_is_starting "$BOT_SERVICE"; then
        _svc_starting=1
    fi
    # Whether the unit is down, read once for Checks 1 and 2 (#2243 F6): a down
    # unit is ONE fault, which service_down says, carrying the session's state.
    # session_missing is for a session gone under an active unit (the case
    # keepalive heals) or on a bot with no service configured.
    _svc_down=0
    if [ "$_svc_checked" -eq 1 ] && [ "$_svc_starting" -eq 0 ] && [ "$_svc_crashloop" -eq 0 ] \
        && ! service_is_active "$BOT_SERVICE"; then
        _svc_down=1
    fi

    # --- Check 0: crash loop (#1769) ---
    # Its own critical type, in the escalation set, rather than an un-suppressed
    # session_missing + service_down: those read "restart it" / "re-enroll it",
    # and systemd is already restarting it. The page names where the cause is.
    # Cleared only when the loop is positively OVER (settled, stopped, given
    # up); a "none" read (a stop-post between two attempts) is no verdict, and
    # clearing on it would re-page the manager every time a tick landed there.
    if [ "$_svc_crashloop" -eq 1 ]; then
        emit_fleet_event "crash_loop" "pulse" '{"unit":"'"$BOT_SERVICE"'","restarts":'"$CRASH_LOOP_RESTARTS"',"state":"'"$CRASH_LOOP_STATE"'"}' "$bot_dir" "$bot_id"
        _alert_current_bot "crashloop_alerted" crash_loop \
            "unit '$BOT_SERVICE' has failed its start $CRASH_LOOP_RESTARTS times running (state=$CRASH_LOOP_STATE). systemd is already retrying it, so another restart will not help: the cause is in $bot_dir/logs/startup.log"
    elif [ "$_svc_loop_verdict" = "over" ]; then
        _clear_current_bot "crashloop_alerted"
    fi

    # --- Check 1: tmux session exists ---
    if [ "$_svc_starting" -eq 1 ]; then
        : # boot in flight — the session is expected to be absent
    elif [ "$_svc_crashloop" -eq 1 ]; then
        : # crash loop — Check 0 owns this bot's verdict
    elif [ "$_stopped" -eq 1 ] || [ "$_unit_missing" -eq 1 ]; then
        : # no installed unit — stopped on purpose, or unit_missing above (#2243)
    elif [ "$_session_alive" -eq 1 ]; then
        _clear_current_bot "session_alerted"
    elif [ "$_svc_down" -eq 1 ]; then
        # the unit is down — Check 2's service_down carries the session (#2243),
        # and a session gone again under a unit back up is a new episode
        _clear_current_bot "session_alerted"
    else
        emit_fleet_event "session_missing" "pulse" '{"session":"'"$session_name"'"}' "$bot_dir" "$bot_id"
        _alert_current_bot "session_alerted" session_missing \
            "tmux session '$session_name' is gone$(_until_left_alone "$bot_dir")"
    fi

    # --- Check 2: supervised service state (systemd on Linux, launchd on macOS) ---
    # Liveness via service_is_active (the OS dispatch lives there). The payload
    # state string stays per-OS: systemd exposes ActiveState; launchd print has no
    # cheap sub-state, so a confirmed-down job is labeled not-loaded.
    if [ "$_svc_checked" -eq 1 ] && [ "$_svc_starting" -eq 0 ] && [ "$_svc_crashloop" -eq 0 ]; then
        if [ "$_svc_down" -eq 1 ]; then
            if [ "$_OS" = "Darwin" ]; then
                state="not-loaded"
            else
                state=$(systemctl --user show -p ActiveState --value "$BOT_SERVICE" 2>/dev/null | tr -d '[:cntrl:]' || echo "unknown")
            fi
            # The live predicate also fails on a refused lookup. Keep the
            # incident, but only a positive state can verify a down unit.
            case "$state" in
                inactive|failed|deactivating|maintenance) ;;
                *) _member_observed=0 ;;
            esac
            if [ "$_session_alive" -eq 1 ]; then
                _sd_session=up; _sd_text="tmux session '$session_name' is up"
            else
                _sd_session=missing; _sd_text="tmux session '$session_name' is gone"
            fi
            emit_fleet_event "service_down" "pulse" '{"unit":"'"$BOT_SERVICE"'","state":"'"$state"'","session":"'"$_sd_session"'"}' "$bot_dir" "$bot_id"
            _alert_current_bot "service_alerted" service_down \
                "unit '$BOT_SERVICE' state=$state; $_sd_text$(_until_left_alone "$bot_dir")"
        else
            _clear_current_bot "service_alerted"
        fi
    fi

    # --- Check 2b: Telegram bridge down (channel up-bots only) ---
    # A live tmux session whose Telegram poller isn't delivering is invisible to
    # the human — surface it. bridge_down_state only counts a bot as down past a
    # post-(re)start grace, so a fleet-wide restart doesn't trip a spurious
    # escalation while pollers respawn. Non-channel bots (no_handle) and
    # indeterminate ownership (unknown) are not actionable and never fire.
    if [ "$_session_alive" -eq 1 ]; then
        # Grace is env-overridable now; fleet.yaml exposure + composer emission
        # are deferred to the observability-config (system-defaults) tier.
        _bridge_grace=$(bot_conf_get "$bot_dir" OBSERVABILITY_BRIDGE_DOWN_GRACE 300)
        # `|| true` INSIDE the substitution: bridge_down_state returns 1 on
        # every HEALTHY bot (up, in grace, no handle) and prints only when the
        # bridge is actionably down, and on bash 3.2 a non-zero substitution
        # inside an `if` still fires the inherited ERR trap — one phantom
        # `script_error` per live bot per sweep, ~2,500 a day on a 9-bot fleet
        # (measured 2026-09-03/04; the keepalive reaper carried the same class).
        _bridge_st=$(bridge_down_state "$bot_dir" "$_bridge_grace" || true)
        if [ -n "$_bridge_st" ]; then
            emit_fleet_event "bridge_down" "pulse" '{"state":"'"$_bridge_st"'"}' "$bot_dir" "$bot_id"
            _alert_current_bot "bridge_alerted" bridge_down \
                "Telegram bridge '$_bridge_st' (live session, poller not delivering)"
        else
            _clear_current_bot "bridge_alerted"
        fi
    fi

    # --- Check 2c: the session's own subreaper (#2184; Linux) ---
    # bot_session_spawn starts each session under its bot's bot-subreaper
    # (#2158), and nothing else looks again once the start has passed. A live
    # server whose parent is anything else has lost it (or the subreaper never
    # took its name): the session's orphans go to the user manager again. A
    # notice, not a page: the bot still works, and a restart at a quiet moment
    # gives it a new subreaper. So every sweep that reads it records it, and the
    # bot's manager gets one push an episode (#2892), through the debounce every
    # alert uses, its re-notify window included. The push about the manager
    # itself posts nothing to the fleet's channel (#997 posts an alert the
    # manager's own pane cannot act on; this one it can).
    # OBSERVABILITY_SUBREAPER_PUSH=0 in the bot's bot.conf stops the push and
    # says so; the record stays, and the episode ends, so turning the push back
    # on pushes at the next sweep. A live read that gives no verdict ends the
    # episode as a kept subreaper does: bot_subreaper_lost prints nothing for
    # either. A sweep with no live session leaves it as it is, so a worker whose
    # restart brings no subreaper back is not pushed again before the re-notify
    # window: the push's recipient, its manager's session, is unchanged. The
    # manager's own restart changes that recipient, so its own episode is pushed
    # again at the next sweep, and after that at most once per re-arm window
    # (debounce_notify, #1088). A session that started without its subreaper
    # reads here as one that lost it, so the push says to read the start's
    # bot_subreaper_unavailable first, newest first and from the session's
    # start: a restart may fail as that start did, so if it recorded one the
    # push says not to restart and to send the recorded reason on.
    if [ "$_session_alive" -eq 1 ]; then
        _subreaper_lost=$(bot_subreaper_lost "$_bot_socket")
        if [ -n "$_subreaper_lost" ]; then
            emit_fleet_event "bot_subreaper_missing" "pulse" "$_subreaper_lost" "$bot_dir" "$bot_id"
            OBSERVABILITY_SUBREAPER_PUSH=$(bot_conf_get "$bot_dir" OBSERVABILITY_SUBREAPER_PUSH 1)
            if switch_is_on OBSERVABILITY_SUBREAPER_PUSH "fleet-pulse: $bot_id bot_subreaper_missing push" \
                "the sweep still records the event"; then
                # {"server":PID,"parent":"NAME"}, as bot_subreaper_lost prints it
                _sr_server=${_subreaper_lost#*\"server\":}
                _sr_server=${_sr_server%%,*}
                _sr_parent=${_subreaper_lost#*\"parent\":\"}
                _sr_parent=${_sr_parent%\"*}
                _sr_read="claudlobby --json event list --bot $bot_id --type bot_subreaper_unavailable"
                _sr_do="Read its start's bot_subreaper_unavailable first ($_sr_read). It lists newest first, and only a row from its session's start counts. If its start recorded one, don't restart: a restart may fail the same way, so send the recorded reason to your manager (to the operator if you are the fleet manager). If not, restart it at its next safe point, after the safe-worker-restart checks; it works meanwhile."
                if bot_is_manager "$bot_dir"; then
                    _sr_do="This is you. Read your start's bot_subreaper_unavailable first ($_sr_read). It lists newest first, and only a row from your session's start counts. If your start recorded one, don't restart: a restart may fail the same way, so send the recorded reason to your manager (to the operator if you are the fleet manager). If not, restart yourself with /restart at your next safe point; you work meanwhile."
                fi
                _push_current_bot "subreaper_alerted" bot_subreaper_missing \
                    "its tmux server (pid $_sr_server) runs under $_sr_parent, not its bot-subreaper, so what the session orphans goes to the user manager that runs every bot. $_sr_do"
            else
                _clear_current_bot "subreaper_alerted"
            fi
        else
            _clear_current_bot "subreaper_alerted"
        fi
    fi

    # --- Check 3: pane stuck (>5 min unchanged) ---
    # Its row is written after Check 5's readings: a held box, a usage limit and a
    # pane keepalive cannot read are named there, and each rules out the restart
    # that this row's remedy allows (#2081).
    _pane_stuck=""
    if [ -n "$_pane_buf" ]; then
        pane_content=$(echo "$_pane_buf" | tail -5)
        if [ -n "$pane_content" ]; then
            current_hash=$(printf '%s' "$pane_content" | md5sum 2>/dev/null | cut -d' ' -f1 || printf '%s' "$pane_content" | md5 2>/dev/null || echo "nohash")
            hash_file="$state_dir/${fleet}.${bot_id}.pane_hash"
            ts_file="$state_dir/${fleet}.${bot_id}.pane_ts"

            if [ -f "$hash_file" ]; then
                prev_hash=$(cat "$hash_file")
                if [ "$current_hash" = "$prev_hash" ] && [ -f "$ts_file" ]; then
                    prev_ts=$(cat "$ts_file")
                    now_epoch=$(date +%s)
                    # Time without activity, not time since a sweep last saw a
                    # change (#3502): a turn that begins and ends between two
                    # sweeps can leave these five lines as they were. So it runs
                    # from the latest of that change, the last tool call, the last
                    # turn's end, keepalive's last tick with no turn running and
                    # the session's start.
                    quiet_since=$prev_ts
                    for _mark in .last-tool-call .turn-ended .last-no-turn .spawn; do
                        _since=$(stat_mtime "$bot_dir/data/$_mark" 2>/dev/null || echo 0)
                        if [ "$_since" -gt "$quiet_since" ]; then quiet_since=$_since; fi
                    done
                    elapsed=$(( now_epoch - quiet_since ))
                    pane_stuck_threshold=$(bot_conf_get "$bot_dir" OBSERVABILITY_PANE_STUCK_THRESHOLD 300)
                    # Fire only when the pane has been static past the threshold AND
                    # the bot shows NO sign of life by any liveness signal (mirrors
                    # Check 5 activity_stuck + bot_is_busy, on the already-captured
                    # pane). A working-but-static or idle-waiting bot trips one of:
                    #   - idle: data/.idle not older than .last-tool-call (keepalive
                    #     touches .idle when idle; bot-vitals touches .last-tool-call
                    #     on each tool call);
                    #   - recently active: a tool call within the active window; or
                    #   - active turn: pane_is_busy sees one in the whole pane, by
                    #     its interrupt hint or its activity line (a long tool call,
                    #     a subagent, or a long-thinking turn whose timer ticks
                    #     above the five lines hashed here); or
                    #   - at its prompt: pane_at_rest reads the whole screen as
                    #     idle with an empty box, or one that only holds a
                    #     suggestion, whether or not keepalive left its idle marker.
                    # Any of these means busy/idle, NOT stuck.
                    if [ "$elapsed" -ge "$pane_stuck_threshold" ] \
                        && ! marker_is_newer "$bot_dir/data/.idle" "$bot_dir/data/.last-tool-call" \
                        && ! marker_age_within "$bot_dir/data/.last-tool-call" "${KEEPALIVE_ACTIVE_WINDOW_S:-$_ACTIVE_WINDOW_DEFAULT}" \
                        && ! pane_is_busy "$_pane_buf" \
                        && ! pane_at_rest "$_pane_buf"; then
                        _pane_stuck='{"unchanged_since_epoch":'"$prev_ts"',"quiet_since_epoch":'"$quiet_since"',"elapsed_seconds":'"$elapsed"'}'
                    fi
                else
                    # Hash changed — update timestamp
                    printf '%s' "$(date +%s)" > "$ts_file"
                fi
            else
                # First run — seed the hash and timestamp
                printf '%s' "$(date +%s)" > "$ts_file"
            fi
            _tmp_hash="$(safe_mktemp)"
            printf '%s' "$current_hash" > "$_tmp_hash" && mv "$_tmp_hash" "$hash_file"
        fi
    fi

    # --- Check 4: git WIP (uncommitted changes in projects/) ---
    if [ -d "$bot_dir/projects" ]; then
        for repo_dir in "$bot_dir/projects"/*/; do
            [ -d "$repo_dir/.git" ] || continue
            # ONE call to git, not two: the old code ran `status` twice and the
            # first was `head -5`, so the count and the sample could disagree
            # about a repo that changed between them. And a read that takes no
            # lock (#3274): a plain `status` creates .git/index.lock on every
            # run, so each sweep wrote in every bot repo, and a git add, commit
            # or checkout there at that moment failed on the lock. The output
            # is the same.
            wip=$(git --no-optional-locks -C "$repo_dir" status --porcelain 2>/dev/null || true)
            if [ -n "$wip" ]; then
                repo_name=$(basename "$repo_dir")
                emit_fleet_event "wip_uncommitted" "pulse" \
                    "$(_wip_payload "$state_dir" "$fleet.$bot_id" "$repo_name" "$wip")" \
                    "$bot_dir" "$bot_id"
            fi
        done
    fi

    # --- Check 5: activity stuck (no tool calls for extended period) ---
    # Uses marker-file comparison instead of pane-regex idle detection.
    # keepalive.sh touches data/.idle when it sees an idle pane, and a BUSY,
    # HELD or LIMIT verdict removes it; a tick that sees no turn running also
    # stamps data/.last-no-turn, which no verdict removes; bot-vitals.sh
    # touches data/.last-tool-call on every tool call. Comparing mtimes is
    # deterministic and harness-agnostic (works for Claude Code, Codex, Cortex).
    marker="$bot_dir/data/.last-tool-call"
    idle_marker="$bot_dir/data/.idle"
    last_no_turn_marker="$bot_dir/data/.last-no-turn"
    # #2070, #2854: keepalive keeps data/.held (the epoch it first saw text in
    # the bot's input box, re-stamped each tick it still does, whatever its
    # verdict) and data/.held-turn while a turn runs above it. No message typed
    # into such a box lands, so a fresh hold pages past
    # OBSERVABILITY_INPUT_HELD_THRESHOLD (default 300 s; 0 turns the page off),
    # however many tool calls the bot makes. A hold with no turn running is not
    # a hang (an Enter submits the text, a restart discards it), so it keeps
    # activity_stuck quiet, page or no page; a running turn is still judged.
    held_marker="$bot_dir/data/.held"
    # A bot that names a service and has no session has no turn to be stuck in:
    # its markers stopped with the session, and reading them would call the stop,
    # or the outage that the checks above report, a hang as well (#2704). One that
    # names none is judged by its markers alone.
    _no_turn=0
    if [ "$_session_alive" -eq 0 ] && [ -n "$BOT_SERVICE" ]; then _no_turn=1; fi
    _held_turn=""
    if [ "$_no_turn" -eq 0 ] && marker_age_within "$held_marker" "$_HELD_FRESH_S"; then
        _held_turn=none
        [ ! -f "$bot_dir/data/.held-turn" ] || _held_turn=running
    fi
    if [ -n "$_held_turn" ]; then
        _pane_stuck=""
        [ "$_held_turn" = running ] || _clear_current_bot "activity_alerted"
        held_threshold=$(bot_conf_get "$bot_dir" OBSERVABILITY_INPUT_HELD_THRESHOLD 300)
        case "$held_threshold" in ''|*[!0-9]*) held_threshold=300 ;; esac
        now_epoch=$(date +%s)
        held_since=$(head -c 20 "$held_marker" 2>/dev/null | tr -cd '0-9' || true)
        [ -n "$held_since" ] || held_since=$now_epoch
        held_for=$(( now_epoch - held_since ))
        if [ "$held_threshold" -eq 0 ]; then
            _clear_current_bot "held_alerted"
            echo "fleet-pulse: ${bot_id}'s input box has held text for ${held_for}s; input_held is off (OBSERVABILITY_INPUT_HELD_THRESHOLD=0)" >&2
        elif [ "$held_for" -ge "$held_threshold" ]; then
            _held_what="and no turn is running"
            [ "$_held_turn" = none ] || _held_what="while a turn is running, so no message sent to it lands until the box is clear (an Enter queues the text behind the turn)"
            emit_fleet_event "input_held" "pulse" \
                '{"held_since_epoch":'"$held_since"',"held_seconds":'"$held_for"',"turn":"'"$_held_turn"'"}' "$bot_dir" "$bot_id"
            _alert_current_bot "held_alerted" input_held \
                "its input box holds text that was never submitted, ${_held_what} (${held_for}s). Remedy: look at its pane first: where a menu shows (numbered options, Enter to confirm), an Enter would choose one, so press nothing. Otherwise an operator presses Enter in its pane, and one more only if the text is still there after about 10 s. If it is still there after that, stop and look: a menu or a modal may be taking the Enter. Never typed text, and do not restart (a restart discards the text)." \
                "$held_since"
        fi
    else
        _clear_current_bot "held_alerted"
    fi
    # #996: keepalive writes data/.limit while a claude.ai usage limit holds the
    # bot (its LIMIT verdict: the bot's own StopFailure record, and the limit
    # still its last word on screen), re-stamped every tick. Held is expected
    # until the reset; still held a while after it, with no tool call since, is
    # the outage #996 lost hours to, which read as idle and paged nobody. So it
    # pages usage_limit_held, naming the limit, its reset and the remedy, in
    # place of activity_stuck. The while: the printed minute, plus 60 s (the
    # print drops the seconds), plus keepalive's resume grace, plus
    # OBSERVABILITY_USAGE_LIMIT_SLACK_S (default 300 s) for that resume to
    # land. A reset the reader could not parse pages after the activity_stuck
    # threshold instead, counted from the first tick that saw the limit.
    limit_marker="$bot_dir/data/.limit"
    _limited=0
    if [ "$_no_turn" -eq 0 ] && [ -f "$limit_marker" ] \
        && marker_age_within "$limit_marker" "$_HELD_FRESH_S" \
        && { [ ! -f "$marker" ] || marker_is_newer "$limit_marker" "$marker"; }; then
        _limited=1
    fi
    if [ "$_limited" = 1 ]; then
        _pane_stuck=""
        _clear_current_bot "activity_alerted"
        _l_first="" _l_reset="" _l_screen="" _l_name="" _l_text=""
        { read -r _l_first _l_reset _l_screen _; read -r _l_name; read -r _l_text; } 2>/dev/null < "$limit_marker" || true
        now_epoch=$(date +%s)
        case "$_l_first" in ''|*[!0-9]*) _l_first=$now_epoch ;; esac
        case "$_l_reset" in
            ''|*[!0-9]*)
                _l_reset=null
                _l_stuck=$(bot_conf_get "$bot_dir" OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD 1800)
                case "$_l_stuck" in ''|*[!0-9]*) _l_stuck=1800 ;; esac
                _l_stuck=$((10#$_l_stuck))
                _l_due=$(( _l_first + _l_stuck ))
                ;;
            *)
                _l_grace=$(bot_conf_get "$bot_dir" KEEPALIVE_LIMIT_RESUME_GRACE_S 120)
                case "$_l_grace" in ''|*[!0-9]*) _l_grace=120 ;; esac
                _l_slack=$(bot_conf_get "$bot_dir" OBSERVABILITY_USAGE_LIMIT_SLACK_S 300)
                case "$_l_slack" in ''|*[!0-9]*) _l_slack=300 ;; esac
                _l_due=$(( _l_reset + 60 + 10#$_l_grace + 10#$_l_slack ))
                ;;
        esac
        if [ "$now_epoch" -ge "$_l_due" ]; then
            _l_resume=off
            [ "$(bot_conf_get "$bot_dir" KEEPALIVE_LIMIT_RESUME_ENABLED 0)" = 1 ] && _l_resume=armed
            _l_done=""
            [ ! -f "$bot_dir/data/.limit-resumed" ] \
                || read -r _l_done _ _ 2>/dev/null < "$bot_dir/data/.limit-resumed" || true
            [ -n "$_l_done" ] && [ "$_l_done" = "$_l_reset" ] && _l_resume=tried
            emit_fleet_event "usage_limit_held" "pulse" \
                '{"since_epoch":'"$_l_first"',"reset_epoch":'"$_l_reset"',"screen":"'"$(json_escape "$_l_screen")"'","limit":"'"$(json_escape "$_l_name")"'","reset":"'"$(json_escape "$_l_text")"'","resume":"'"$_l_resume"'"}' \
                "$bot_dir" "$bot_id"
            case "$_l_resume" in
                tried) _l_remedy="keepalive already resumed it once for this reset and it is held again: look at its pane before sending anything more" ;;
                armed) _l_remedy="keepalive's resume has not landed (see its keepalive.log): send it any prompt" ;;
                *) _l_remedy="send it any prompt (KEEPALIVE_LIMIT_RESUME_ENABLED=1 in its fleet.yaml env lets keepalive do this once per limit)" ;;
            esac
            _alert_current_bot "limit_alerted" usage_limit_held \
                "stopped by a usage limit (${_l_name:-limit}) since $(epoch_to_iso_utc "$_l_first"); it resets ${_l_text:-at a time keepalive could not read}, and the bot has not resumed. Remedy: if its limit menu is up, first choose \"Stop and wait for limit to reset\" (or \"Wait for limit to reset\") by its label (arrow keys, then Enter), never by position and never usage credits; nothing typed reaches it while it is up. Then $_l_remedy. No restart is needed." \
                "$_l_first"
        fi
    else
        _clear_current_bot "limit_alerted"
    fi
    # #997: keepalive writes data/.unknown while it cannot read the bot's pane:
    # no running turn, no prompt, no held box and no usage limit (its UNKNOWN
    # verdict). It holds the epoch of the run's first UNKNOWN tick and is
    # re-stamped every tick, as data/.held is. A pane that stays unreadable past
    # OBSERVABILITY_PANE_UNKNOWN_THRESHOLD (default 1800 s, the activity_stuck
    # default) gets pane_unknown: after an IDLE tick such a pane keeps
    # data/.idle, so activity_stuck never sees it. Only while keepalive keeps
    # re-stamping the marker, and only with no tool call since it did.
    unknown_marker="$bot_dir/data/.unknown"
    if [ "$_no_turn" -eq 0 ] && marker_age_within "$unknown_marker" "$_HELD_FRESH_S" \
        && marker_is_newer "$unknown_marker" "$marker"; then
        now_epoch=$(date +%s)
        unknown_since=""
        read -r unknown_since _ 2>/dev/null < "$unknown_marker" || true
        case "$unknown_since" in ''|*[!0-9]*) unknown_since=$now_epoch ;; esac
        unknown_threshold=$(bot_conf_get "$bot_dir" OBSERVABILITY_PANE_UNKNOWN_THRESHOLD 1800)
        case "$unknown_threshold" in ''|*[!0-9]*) unknown_threshold=1800 ;; esac
        unknown_for=$(( now_epoch - unknown_since ))
        if [ "$unknown_for" -ge "$unknown_threshold" ]; then
            _pane_stuck=""
            emit_fleet_event "pane_unknown" "pulse" \
                '{"unknown_since_epoch":'"$unknown_since"',"unknown_seconds":'"$unknown_for"'}' "$bot_dir" "$bot_id"
            _alert_current_bot "unknown_alerted" pane_unknown \
                "keepalive has not been able to read its pane for ${unknown_for}s: no running turn, no prompt, no held box and no usage limit. Remedy: look at its pane before sending it anything. A menu or a dialog may be waiting for a key: choose an option by its label, never by its position, and never usage credits. Do not restart it first: a restart discards what the pane holds." \
                "$unknown_since"
        fi
    else
        _clear_current_bot "unknown_alerted"
    fi
    if [ -n "$_pane_stuck" ]; then # Check 3's row, when none of the above spoke
        emit_fleet_event "pane_stuck" "pulse" "$_pane_stuck" "$bot_dir" "$bot_id"
    fi
    # #2862: activity_stuck reads the absence of keepalive's .idle stamp as a
    # running turn, so it is judged only while keepalive watches the bot: its
    # data/.observed, stamped on every tick that settles a verdict, no older than
    # the active window (the horizon at which presence types a bot stale). An
    # unwatched bot is not judged and its alert stays as it was; the silence is
    # keepalive_silent's (_keepalive_silent_count).
    _watch_window=${KEEPALIVE_ACTIVE_WINDOW_S:-$_ACTIVE_WINDOW_DEFAULT}
    case "$_watch_window" in ''|*[!0-9]*) _watch_window=$_ACTIVE_WINDOW_DEFAULT ;; esac
    _watched=0
    if marker_age_within "$bot_dir/data/.observed" "$_watch_window"; then _watched=1; fi
    _keepalive_silent_count "$_watched"
    if [ "$_watched" -eq 1 ] && [ "$_held_turn" != none ] && [ "$_limited" = 0 ] && [ "$_no_turn" -eq 0 ] && [ -f "$marker" ]; then
        # If idle marker is newer than tool-call marker, bot is idle — skip
        if ! marker_is_newer "$idle_marker" "$marker"; then
            threshold=$(bot_conf_get "$bot_dir" OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD 1800)
            now_epoch=$(date +%s)
            last_epoch=$(stat_mtime "$marker" 2>/dev/null || echo "$now_epoch")
            # #2391, #2862: the stall runs from the latest of the last tool call,
            # .last-no-turn (so a turn is not charged the wait before it began),
            # .observed-since (where keepalive's current watch began: a silence
            # long enough to page restarts it, a late tick does not) and .spawn
            # (the session's start), so a turn is charged only time keepalive
            # watched, in its own session. A marker that is missing drops out.
            last_no_turn_epoch=$(stat_mtime "$last_no_turn_marker" 2>/dev/null || echo null)
            observed_since_epoch=$(stat_mtime "$bot_dir/data/.observed-since" 2>/dev/null || echo null)
            spawn_epoch=$(stat_mtime "$bot_dir/data/.spawn" 2>/dev/null || echo null)
            stall_since=$last_epoch
            for _since in "$last_no_turn_epoch" "$observed_since_epoch" "$spawn_epoch"; do
                if [ "$_since" != null ] && [ "$_since" -gt "$stall_since" ]; then
                    stall_since=$_since
                fi
            done
            gap=$(( now_epoch - stall_since )) charged=$gap
            # #3229: a turn that waits on a command the bot started (a CI watch, a
            # wait for a reply) makes no tool call either. It has an hour, or the
            # bot's own threshold where that is longer: a command that never ends
            # must not hide a hang for good. Asked from ten minutes on: a command that
            # a turn runs in the foreground has ended by then (Claude Code's usual limit
            # for one). state/pulse/<fleet>.<bot>.turn_wait is stamped on each sweep that
            # sees the wait, so the threshold starts again when the command ends (the alert
            # still gives the whole gap); it holds the start of the stall whose
            # activity_waiting row is written.
            wait_marker="$state_dir/${fleet}.${bot_id}.turn_wait"
            wait_data=""
            stuck_why="while not idle (likely hung mid-task)"
            if [ "$gap" -ge 600 ] && _wait_name=$(trap - ERR; _turn_waits_on); then
                wait_data='"waits_on":null'
                [ -z "$_wait_name" ] || wait_data='"waits_on":"'"$_wait_name"'"'
                stuck_why="while a command it started still runs${_wait_name:+ ($_wait_name)}: its turn waits on that, or hangs"
                _wait_told=$(head -c 20 "$wait_marker" 2>/dev/null || true)
                if [ "$gap" -ge "$threshold" ] && [ "$gap" -lt 3600 ] && [ "$_wait_told" != "$stall_since" ]; then
                    emit_fleet_event "activity_waiting" "pulse" \
                        "{$wait_data"',"last_tool_call_epoch":'"$last_epoch"',"elapsed_seconds":'"$gap"'}' "$bot_dir" "$bot_id"
                    _wait_told=$stall_since
                fi
                printf '%s\n' "$_wait_told" > "$wait_marker" || true
                wait_data=",$wait_data"
                [ "$threshold" -ge 3600 ] || threshold=3600
            else
                _wait_seen=$(stat_mtime "$wait_marker" 2>/dev/null || echo 0)
                [ "$_wait_seen" -le "$stall_since" ] || charged=$(( now_epoch - _wait_seen ))
            fi
            if [ "$charged" -ge "$threshold" ]; then
                emit_fleet_event "activity_stuck" "pulse" \
                    '{"last_tool_call_epoch":'"$last_epoch"',"last_no_turn_epoch":'"$last_no_turn_epoch"',"observed_since_epoch":'"$observed_since_epoch"',"spawn_epoch":'"$spawn_epoch"',"elapsed_seconds":'"$gap$wait_data"'}' "$bot_dir" "$bot_id"
                _alert_current_bot "activity_alerted" activity_stuck \
                    "no tool calls for ${gap}s ${stuck_why}" "$stall_since"
            else
                _clear_current_bot "activity_alerted"
            fi
        else
            _clear_current_bot "activity_alerted"
        fi
    fi

    # --- Check 5b: the newest turn ended on an error (#3126) ---
    if [ "$_session_alive" -eq 1 ] && [ "$_stopped" -eq 0 ] && [ "$_svc_starting" -eq 0 ]; then
        _check_failed_turn
    fi

    # --- Check 6: overdue dispatch (from pre-sweep cache) ---
    _check_overdue "$bot_dir" "$bot_id"
    _emit_new_orphans "$bot_dir" "$bot_id"

    # --- Check 7: reported, then never re-tasked (#1024) — DEFAULT OFF -------
    # The mirror of Check 6, and the incident it closes ran 16 hours: a worker
    # delivered, reported, and was never dispatched again. Nothing could see it.
    # activity_stuck structurally cannot — a genuinely idle bot IS idle, so
    # keepalive re-stamps `.idle` and that branch never fires. Correct for its
    # purpose, and exactly why this case was invisible.
    #
    # Off unless a fleet arms it, because it is the first check whose subject is
    # the ASSIGNMENT loop rather than a process: it reports that the manager
    # stopped assigning, which a fleet without someone to act on it can only
    # read as noise.
    if [ "$(bot_conf_get "$bot_dir" OBSERVABILITY_UNASSIGNED_CHECK 0)" = "1" ]; then
        # A manager has no assigner, so reported-and-not-re-tasked is its normal
        # resting state, not a strand. Uses bot_is_manager and never a
        # hand-rolled MANAGER_TMUX read: an older compose left a trailing
        # comment on that line that a naive parse swallows, which once reported
        # three managers as workers across three fleets.
        if bot_is_manager "$bot_dir"; then
            _clear_current_bot "unassigned_alerted"
        else
            _ensure_unassigned_scan
            _ua_thresh=$(_int_or "$(bot_conf_get "$bot_dir" OBSERVABILITY_UNASSIGNED_THRESHOLD 7200)" 7200)
            _ua_maxage=$(_int_or "$(bot_conf_get "$bot_dir" OBSERVABILITY_UNASSIGNED_MAX_AGE 86400)" 86400)
            _ua_line=""
            [ -n "$_unassigned_cache" ] && \
                _ua_line=$(grep "^${bot_id} " "$_unassigned_cache" 2>/dev/null || true)
            _ua_fire=0; _ua_rts=0; _ua_idle=0; _ua_tid="-"; _ua_status="-"
            if [ -n "$_ua_line" ]; then
                read -r _ _ua_rts _ua_idle _ua_tid _ua_status <<< "$_ua_line"
                if [ "$_ua_idle" -gt "$_ua_thresh" ]; then
                    # Past max_age the strand stops being news — it is a known
                    # state, not an event, and re-paging it on every renotify
                    # window is how a real alert becomes wallpaper. Measured:
                    # two bots on this host last reported 66 DAYS ago. <= 0
                    # disables the cap, matching DISPATCH_OVERDUE_MAX_AGE_S.
                    #
                    # AND THE FLIP SIDE, because this check exists to close a
                    # SILENT gap and the cap reopens one: past max_age it stops
                    # firing and the else-branch below clears the debounce
                    # marker, so the emitted signal becomes indistinguishable
                    # from resolved. A strand outliving 24h goes quiet again.
                    # Bounded rather than immediate — roughly 3-4 pushes at the
                    # 6h renotify cadence first — and an exact structural mirror
                    # of overdue_dispatch's own expiry, so it is a deliberate
                    # trade and not an oversight. Set <= 0 to refuse the trade
                    # (found by vera, review of #1121).
                    if [ "$_ua_maxage" -le 0 ] || [ "$_ua_idle" -le "$_ua_maxage" ]; then
                        _ua_fire=1
                    fi
                fi
            fi
            if [ "$_ua_fire" -eq 1 ]; then
                emit_fleet_event "worker_unassigned" "pulse" \
                    '{"reported_at":'"$_ua_rts"',"idle_seconds":'"$_ua_idle"',"task_id":"'"$_ua_tid"'","last_status":"'"$_ua_status"'"}' "$bot_dir" "$bot_id"
                _ua_tail=""
                [ "$_ua_tid" != "-" ] && _ua_tail=" (last task: $_ua_tid)"
                _alert_current_bot "unassigned_alerted" worker_unassigned \
                    "reported $_ua_status ${_ua_idle}s ago with no dispatch since${_ua_tail}" "$_ua_rts"
            else
                _clear_current_bot "unassigned_alerted"
            fi
        fi
    fi
    if [ "$_stopped" -eq 1 ]; then
        job_observation "$bot_id:$BOT_SERVICE:stopped"
    elif [ "$_session_alive" -eq 1 ] && [ "$_svc_checked" -eq 1 ] && [ "$_member_observed" -eq 1 ] \
            && [ "$_bot_socket" = "$BOT_SERVICE" ]; then
        # The same session name can exist on another private socket.
        job_observation "$bot_id:$BOT_SERVICE:${TMUX_TMPDIR:-/tmp}"
    fi
done

# --- keepalive_silent (#2862): the fleet's one alert an episode -------------
# The bots the loop found unwatched past their threshold (_ks_names), named in
# one alert through the shared alert primitive: a plane row on the fleet, the
# manager's pane and the fleet's Telegram. While the episode lasts it is sent
# again on the pulse's re-notify window, and at once when it names a bot it did
# not name before, so a second silence is never folded into the first. It ends
# at the first sweep that names no bot. <fleet>.keepalive_silent.named holds the
# bots the open episode names, kept once its alert has gone out. debounce_notify's
# recipient argument would not do: it also fires when a bot leaves, and it is
# rate-limited.
# A send that reached nobody buys no window (#900): unless Telegram or the
# manager's pane took it, no marker is written and the next sweep sends again.
_keepalive_silent_page() {
    # shellcheck disable=SC2086  # one word for each bot
    emit_failure_alert "$BOTS_DIR" "keepalive_silent" "$1" $_ks_names
    [ "${_ALERT_DELIVERED:-0}" -eq 1 ] || [ "${_ALERT_TMUX_REACHED:-0}" -eq 1 ]
}
_ks_named="$state_dir/${fleet}.keepalive_silent.named"
if [ -n "$_ks_names" ]; then
    _ks_prev=$(cat "$_ks_named" 2>/dev/null || true)
    for _ks_bot in $_ks_names; do
        case " $_ks_prev " in
            *" $_ks_bot "*) ;;
            *) debounce_clear "$state_dir" "$fleet" keepalive_silent; break ;;
        esac
    done
    debounce_notify "$state_dir" "$fleet" keepalive_silent _keepalive_silent_page \
        "keepalive for ${fleet} has not watched ${_ks_detail}, so activity_stuck is not judged for them. Remedy: look at this fleet's keepalive timer and its last run, and the keepalive-all log under the root's state/logs. A timer that is stopped or not enrolled is the operator's to start or enroll again." \
        "" "$_RENOTIFY_AFTER_S" "" || true
    [ ! -f "$state_dir/${fleet}.keepalive_silent" ] || printf '%s\n' "$_ks_names" > "$_ks_named"
else
    debounce_clear "$state_dir" "$fleet" keepalive_silent
    [ ! -e "$_ks_named" ] || rm -f "$_ks_named"
fi

# --- Events read-back: the plane, the only source (F18 closure, R2b-2) ---
# The plane is read by INSTANT (the escalation inside its window, the summary
# inside the read-back span), and a plane that cannot answer is a THIRD state,
# never a quiet fleet: the per-bot ALERTS column says unknown and
# _events_reader_guard pages it. (The dated event files this once read went
# with R1; the flag + declaration that gated the plane behind them with R2b-2.)
_EVENTS_SOURCE=unread      # unread | plane | unreachable. A failed read ends retries this sweep.
_events_why=""
_events_readable() {
    [ "$_EVENTS_SOURCE" != unreachable ]
}
# The plane's CRITICAL set inside a window, read ONCE per window per sweep into
# a cache file (`<bot> <type> <latest>` per row); the two windows are two reads
# on purpose — the door normalises `--since` to the stored form, and a bash
# lexical compare across instant forms is the boundary bug it exists to avoid.
# Not a subshell call: a failed read flips the source to unreachable for the
# rest of the sweep.
_plane_critical() {   # $1 = window start (a naive local instant, or ISO), $2 = cache path
    local _rc=0 _err
    _err=$(safe_mktemp)
    python3 -S -E "$LIB_DIR/plane-lookup.py" --root "$CLAUDLOBBY_ROOT" --escalation \
        --since "$1" --fleet "$fleet" >"$2" 2>"$_err" || _rc=$?
    if [ "$_rc" -ne 0 ]; then
        _EVENTS_SOURCE=unreachable
        _events_why=$(tail -1 "$_err" 2>/dev/null | cut -c1-200)
        echo "fleet-pulse: critical-events reader UNREACHABLE (rc=$_rc): ${_events_why} - critical events cannot be judged this pass" >&2
        rm -f "$_err" "$2"; return 1
    fi
    _EVENTS_SOURCE=plane
    rm -f "$_err"
    return 0
}
# The two windows' caches, like every stderr capture in this sweep, are THIS
# pass's own (safe_mktemp: a private per-process directory lib-common removes
# at exit), never a fixed name in state_dir. That directory is HOST-GLOBAL and
# every fleet's pulse timer fires in the same second, so a shared name was
# rewritten by a sibling pass inside this pass's read loop (its rows replaced,
# its page silently never sent) or deleted there (the loop's redirect failed
# and the pass aborted on a script_error) -- #1901.
_esc_cache=$(safe_mktemp)    # the escalation window
_rb_cache=$(safe_mktemp)     # the summary's read-back span
# The critical types fleet-pulse reads the plane for, each list a deliberate
# subset of the registry's critical types (SYSTEM_EVENT_SEVERITY in
# claudlobby/plane/registries.py; tests/test_service_is_crash_looping.py fails
# on a type here that is not critical there). Both reads take a bot's own rows
# only, so a FLEET ALERT, recorded against the fleet or the host and paged by
# its own writer, never appears in either.
# Escalation pages Telegram when FLEET_PULSE_ESCALATION_THRESHOLD bots or more
# carry one inside the window: a fault across the fleet, which no one bot's
# remedy clears. activity_stuck, overdue_dispatch, input_held and pane_unknown
# page the manager one bot at a time instead (input_held's remedy is an
# operator's Enter, never a restart; pane_unknown's is a look at the pane), and
# script_error is read by `event list --critical` and the bot's brief. A
# per-bot alert about the fleet manager itself also posts to this chat, once
# an episode (_page_manager_subject).
# The summary's ALERTS column is one line per bot: the state of its session,
# unit, bridge and pane. overdue_dispatch is a task's state rather than the
# bot's (the manager push carries it), and script_error is left out too.
_CRITICAL_ESCALATION_TYPES="service_down session_missing unit_missing bridge_down rc_timeout crash_loop"
_CRITICAL_SUMMARY_TYPES="session_missing service_down unit_missing bridge_down activity_stuck input_held usage_limit_held pane_unknown rc_timeout crash_loop"
_rb_yesterday=$(date -u -v-1d +%Y-%m-%dT00:00:00Z 2>/dev/null || date -u -d "yesterday" +%Y-%m-%dT00:00:00Z 2>/dev/null || echo "")

# --- Fleet-wide escalation: persistent critical events → Telegram -----------
_ESCALATION_THRESHOLD="${FLEET_PULSE_ESCALATION_THRESHOLD:-2}"
_ESCALATION_WINDOW="${FLEET_PULSE_ESCALATION_WINDOW:-10}"

# Phase B twin of _overdue_reader_guard: the events reader that could not be
# reached under a declared flip has left the watchdog dark for critical fleet
# events — paged (debounced), cleared once it reads again. Runs AFTER the
# escalation and summary reads, which are what discover the outage.
_events_page() { _reader_page events_reader_unreachable "$1"; return "$_READER_PAGE_FAILED"; }
_events_reader_guard() {
    if [ "${_EVENTS_SOURCE:-}" != unreachable ]; then
        debounce_clear "$state_dir" "$fleet" events_reader_unreachable
        return 0
    fi
    [ -n "$_ESCALATION_CHAT_ID" ] || { echo "fleet-pulse: events reader UNREACHABLE and no escalation chat - the watchdog is dark for critical fleet events: ${_events_why}" >&2; return 0; }
    debounce_notify "$state_dir" "$fleet" events_reader_unreachable _events_page \
        "FLEET ALERT: the events reader for ${fleet} is UNREACHABLE - critical fleet events cannot be judged until the plane is restored. (${_events_why})" \
        "" 600 "" || true
    return 0
}

_overdue_reader_guard || true

# --- The fleet's OPEN escalations, paged ONCE each (chunk M-B, #1481) --------
# `escalated` is a MANAGER asking the HUMAN a question about one task, and it
# is NON-terminal by ruling: the row stays open while the human decides, so
# nothing in the open set, the overdue set or the critical-events read can see
# it. This is the only sweep leg that can, and the operator learns about it
# here or not at all.
#
# ONCE PER ESCALATION, keyed by EVENT ID -- not the time-window debounce
# the burst detectors use. A question is not a burst: it is true until it is
# answered, so re-paging it every ten minutes would train the operator to mute
# the channel, while a 6-hour re-notify would tell them nothing new. The marker
# is dropped when the raise LEAVES the canonical read. A later relevant task
# act answers it; a nudge does not. A new raise pages even when the answer
# and re-raise happened between sweeps, including on queued work.
#
# A REFUSED READ IS NOT "NOTHING ESCALATED" (the rule the other two readers
# here already carry): rc != 0 pages the same debounced guard shape and, above
# all, touches no marker -- otherwise a plane outage would silently drop every
# marker and page the whole backlog again when it came back.
#
# PER-FLEET SEEN-FILE (the fold's F1): `state_dir` is HOST-GLOBAL
# ($CLAUDLOBBY_ROOT/state/pulse -- one root can compose several fleets, each
# running its own sweep against the SAME directory), while a sweep's own read
# is scoped to ONE fleet. A directory of per-assignment marker files shared by
# every fleet's sweep meant the "forget" loop below -- built from THIS
# fleet's read alone -- deleted every OTHER fleet's markers too, so a
# two-fleet host re-paged every open escalation on its owner's very next
# sweep (reproduced). One flat file per fleet (the `_emit_new_orphans`
# pattern) fixes it and drops the mkdir/glob it needed.
# _seen_keep <seen-file> <listed-file>: keep only the keys this sweep listed.
_seen_keep() {
    local _m _keep
    [ -s "$1" ] || return 0
    _keep=$(safe_mktemp)
    while IFS= read -r _m; do
        [ -n "$_m" ] || continue
        grep -qxF "$_m" "$2" 2>/dev/null && printf '%s\n' "$_m" >> "$_keep"
    done < "$1"
    mv "$_keep" "$1"
}
_esc_task_page() { _reader_page task_escalated_reader "$1"; return "$_READER_PAGE_FAILED"; }
_esc_task_seen="$state_dir/${fleet}.escalated"
_task_escalations() {
    [ -n "$_ESCALATION_CHAT_ID" ] || return 0
    local _rc=0 _rows _rows_err _seen _eid _tid _by _at _waits _choices _q _msg _esc_rc _esc_err _why
    local _sep=$'\037' _nl=$'\n'
    _rows=$(safe_mktemp)
    _rows_err=$(safe_mktemp)
    python3 -S -E "$LIB_DIR/plane-lookup.py" --root "$CLAUDLOBBY_ROOT" --escalated \
        --fleet "$fleet" >"$_rows" 2>"$_rows_err" || _rc=$?
    if [ "$_rc" -ne 0 ]; then
        _why=$(tail -1 "$_rows_err" 2>/dev/null | cut -c1-200)
        unset CLAUDLOBBY_JOB_FD
        echo "fleet-pulse: escalated reader UNREACHABLE (rc=$_rc): ${_why} - a manager waiting on the human cannot be seen this pass" >&2
        debounce_notify "$state_dir" "$fleet" escalated_reader_unreachable _esc_task_page \
            "FLEET ALERT: the escalated-task reader for ${fleet} is UNREACHABLE - a manager raising a task for you cannot be seen until the plane is restored. (${_why})" \
            "" 600 "" || true
        rm -f "$_rows" "$_rows_err"
        return 0
    fi
    debounce_clear "$state_dir" "$fleet" escalated_reader_unreachable
    rm -f "$_rows_err"
    _seen=$(safe_mktemp)
    # Event IDs identify each raise, including queued tasks with no assignment.
    # TAB-separated by the door, exactly so a question with spaces survives.
    while IFS="$(printf '\t')" read -r _eid _tid _by _at _waits _choices _q; do
        [ -n "$_eid" ] || continue
        printf '%s\n' "$_eid" >> "$_seen"
        # Answered or taken back: no page. Listed above all the same, so that one
        # already paged stays marked while its end cannot be read.
        [ "$_waits" = 0 ] && continue
        grep -qxF "$_eid" "$_esc_task_seen" 2>/dev/null && continue
        # The question is CONTENT: a metadata-mode capture legitimately strips
        # it, and saying so is the honest page -- an empty quote would read as
        # a manager who raised a task and asked nothing.
        if [ -n "$_q" ]; then
            _msg="NEEDS YOU ($fleet): task $_tid escalated by $_by: $_q"
            # What the question offers to choose from, one line each and whole.
            # The door cut the question where the page would pass the length of
            # one Telegram message (TELEGRAM_MOST in plane-lookup.py), and counts
            # the words above for that: change them there too.
            [ "$_choices" = - ] || _msg="$_msg$_nl${_choices//$_sep/$_nl}"
        else
            _msg="NEEDS YOU ($fleet): task $_tid escalated by $_by (question not recorded - ask them)"
        fi
        _esc_rc=0
        # `trap - ERR`: a send that fails is recorded below, and bash 3.2 would fire
        # the inherited trap in here too.
        _esc_err=$(trap - ERR; TELEGRAM_GROUP_CHAT_ID="$_ESCALATION_CHAT_ID" \
            TELEGRAM_STATE_DIR="${_ESCALATION_STATE_DIR:-}" \
            TELEGRAM_BOT_TOKEN="${_ESCALATION_TOKEN:-}" \
            "$LIB_DIR/tg-post.sh" "$_msg" 2>&1) || _esc_rc=$?
        if [ "$_esc_rc" -eq 0 ]; then
            printf '%s\n' "$_eid" >> "$_esc_task_seen"
        else
            # Never mark a page that reached nobody: the marker is what buys
            # silence, and an escalation silenced by a failed send is a
            # question the human never hears (the burst detector's rule).
            printf '%s ALERT-DELIVERY-FAILED escalation task_escalated %s: tg-post exit %s (%s) -- marker NOT set, will retry next pass\n' \
                "$(ts_iso)" "$_tid" "$_esc_rc" "$(printf '%s' "$_esc_err" | tr '\n' ' ' | cut -c1-200)" >&2
            emit_fleet_event "alert_delivery_failed" "pulse" \
                "$(printf '{"for_event":"task_escalated","task_id":"%s","channel":"telegram","exit":%s,"debounced":false}' \
                    "$(json_escape "$_tid")" "$_esc_rc")" "" fleet
        fi
    done < "$_rows"
    # Rows that no longer escalate: forget them from THIS FLEET's seen-file
    # only, so a genuine re-escalation pages again.
    _seen_keep "$_esc_task_seen" "$_seen"
    rm -f "$_rows" "$_seen"
    return 0
}
_task_escalations || true

# --- The host's first fleet by name --------------------------------------------
# What belongs to the host rather than to a fleet (a browser no bot started, a
# host unit) is reported by one sweep a host, so N fleets never report it N
# times. The admitted publication supplies the first team in byte order.
_HOST_FIRST_FLEET="$CLAUDLOBBY_SWEEP_FIRST"

# --- Browsers outside a render scope (#2332) ----------------------------------
# A browser that a bot session opened on the host's desktop (a login CLI, an
# Artifact preview) ran on long after the command:
# the worst for 4.7 h holding 867 MiB, each case found by hand. This leg
# REPORTS such a browser and never stops one. browser-scan.py reads /proc
# (Linux; elsewhere it finds nothing) and lists each browser older than
# _BROWSER_AGE_S that is not in a heavy-slot render scope, with the bot whose
# session started it, found by parent link even after the browser moved itself
# out of that bot's unit.
#
# ONE REPORT PER BROWSER ON THE HOST, never one per fleet. The scan gets every
# fleet's bot units (each fleet's bots, by BOT_SERVICE), so a fleet reports the
# browsers its own bots started, a browser another fleet's bot started is that
# fleet's, and a browser no bot started is reported by the host's first fleet
# by name. Each is pushed to the manager once, keyed by its pid and start time
# in this fleet's own seen-file (`<fleet>.browsers`, the escalation file's
# shape), and recorded as `browser_outside_render`. A key is kept only once the
# push went through, a scan that fails touches no key, and a browser that has
# gone drops its key.
_BROWSER_AGE_S=900
_browser_seen="$state_dir/${fleet}.browsers"
_BROWSER_SUMMARY=""
_browsers_outside_render() {
    local _units=() _pair _rows _seen _key _rc
    local _pid _start _age _procs _pss _owner _unit _name _obot _bot_dir _who _data _msg
    _claudlobby_sweep_current
    while IFS= read -r _pair; do
        [ -z "$_pair" ] || _units+=(--unit "$_pair")
    done <<< "$CLAUDLOBBY_SWEEP_UNITS"
    _rows=$(safe_mktemp)
    if ! python3 "$LIB_DIR/browser-scan.py" --pattern "$BROWSER_EXE_PATTERN" --min-age "$_BROWSER_AGE_S" \
            ${_units[@]+"${_units[@]}"} > "$_rows"; then
        unset CLAUDLOBBY_JOB_FD
        echo "fleet-pulse: browser-scan.py failed; browsers not judged this sweep and no key touched" >&2
        return 0
    fi
    _claudlobby_sweep_current
    _seen=$(safe_mktemp)
    while IFS="$(printf '\t')" read -r _pid _start _age _procs _pss _owner _unit _name; do
        case "$_pid$_start$_age$_procs$_pss" in ''|*[!0-9]*) continue ;; esac
        case "$_owner" in
            "$fleet"/*) _obot="${_owner#*/}"; bot_in_fleet "$_obot" "$_sweep_members" || continue
                       _bot_dir="$BOTS_DIR/$_obot"; _who="$_obot's session started it" ;;
            -) [ "$fleet" = "$_HOST_FIRST_FLEET" ] || continue
               _obot=""; _bot_dir="${sweep_dirs[0]}"; _who="no bot started it" ;;
            *) continue ;;
        esac
        _key="$_pid-$_start"
        printf '%s\n' "$_key" >> "$_seen"
        _BROWSER_SUMMARY="$_BROWSER_SUMMARY $_name pid $_pid ($(( _age / 60 )) min, $_pss MiB, ${_obot:-no bot});"
        grep -qxF "$_key" "$_browser_seen" 2>/dev/null && continue
        _data=$(printf '{"pid":%s,"start":%s,"age_s":%s,"processes":%s,"pss_mib":%s,"owner":%s,"unit":"%s","name":"%s"}' \
            "$_pid" "$_start" "$_age" "$_procs" "$_pss" \
            "$( [ -n "$_obot" ] && printf '"%s"' "$(json_escape "$_obot")" || printf null )" \
            "$(json_escape "$_unit")" "$(json_escape "$_name")")
        if [ -n "$_obot" ]; then
            emit_fleet_event "browser_outside_render" "pulse" "$_data" "$_bot_dir" "$_obot"
        else
            emit_fleet_event "browser_outside_render" "pulse" "$_data" "" fleet
        fi
        _msg="browser_outside_render — $_name pid $_pid has run $(( _age / 60 )) min outside a render scope ($_procs processes, $_pss MiB); $_who (cgroup $_unit). The pulse never stops it: find what opened it and close it there, never by name."
        _rc=0
        notify_manager "$_bot_dir" "$_msg" || _rc=$?
        _claudlobby_sweep_current
        [ "$_rc" -eq 0 ] && printf '%s\n' "$_key" >> "$_browser_seen"
    done < "$_rows"
    _claudlobby_sweep_current
    _seen_keep "$_browser_seen" "$_seen"
    return 0
}
_browsers_outside_render || true

if [ -n "$_ESCALATION_CHAT_ID" ]; then
    # Compute window start (portable: GNU date then BSD date fallback)
    _window_start=$(date -d "-${_ESCALATION_WINDOW} minutes" +%Y-%m-%dT%H:%M 2>/dev/null || \
                    date -v-"${_ESCALATION_WINDOW}"M +%Y-%m-%dT%H:%M 2>/dev/null || echo "")

    if [ -n "$_window_start" ]; then
        # rc_timeout is startup-sourced: start-bot.sh emits it once on readiness
        # TIMEOUT and never re-emits it — unlike service_down / bridge_down,
        # which fleet-pulse re-emits from current state each run. Through this
        # window loop it is therefore a BURST detector: it pages when the
        # threshold of bots TIMEOUT within one escalation window — the #533
        # fleet-wide-rollout signature (a mass restart clusters every bot's
        # TIMEOUT). A single or slowly-staggered RC-dark bot spread beyond the
        # window is NOT caught here, and nothing re-checks a live-but-RC-dark
        # session (keepalive only heals DEAD ones); the durable-marker parity
        # fix (mirror bridge_down's startup+pulse legs) is the deferred follow-up.
        _esc_ok=0
        if _events_readable; then
            _plane_critical "$_window_start" "$_esc_cache" && _esc_ok=1
        fi
        # Every cause over its threshold in this sweep goes out as ONE message
        # (#2243 F7 b): a fleet-wide fault shows on several causes at once, and
        # a page per cause read as several outages. Each cause keeps its own
        # debounce marker, so what a repeat says is still per cause (#1089).
        _esc_fire_types=""
        _esc_fire_parts=""
        for _crit_type in $_CRITICAL_ESCALATION_TYPES; do
            _affected_bots=""
            _affected_count=0
            if [ "$_esc_ok" -eq 1 ]; then
                # the plane's one read: which declared bots carry this critical
                # type inside the window
                while read -r _bid _btype _latest_ts; do
                    [ "$_btype" = "$_crit_type" ] || continue
                    bot_in_fleet "$_bid" "$_sweep_members" || continue
                    ! _held_by_update "$_bid" || continue
                    _affected_bots="$_affected_bots $_bid"
                    _affected_count=$((_affected_count + 1))
                done < "$_esc_cache"
            else
                continue                  # unreachable: not judged this pass (disclosed once, paged below)
            fi
            _esc_marker="$state_dir/${fleet}.escalation_${_crit_type}"
            if [ "$_affected_count" -ge "$_ESCALATION_THRESHOLD" ]; then
                episode_open "$_esc_marker"
                # Debounce: only fire once per 10 minutes
                _should_fire=1
                if [ -f "$_esc_marker" ]; then
                    _marker_age=$(( $(date +%s) - $(stat_mtime "$_esc_marker" 2>/dev/null || echo 0) ))
                    [ "$_marker_age" -lt 600 ] && _should_fire=0
                fi
                if [ "$_should_fire" -eq 1 ]; then
                    _esc_fire_types="$_esc_fire_types $_crit_type"
                    _esc_words=$(episode_words)
                    _esc_fire_parts="${_esc_fire_parts:+$_esc_fire_parts; }$_crit_type on ${_affected_count} bots (${_affected_bots# })${_esc_words:+, $_esc_words}"
                fi
            else
                # Condition cleared — remove debounce marker
                debounce_clear "$state_dir" "$fleet" "escalation_$_crit_type" 2>/dev/null || true
            fi
        done
        if [ -n "$_esc_fire_types" ]; then
            _msg="FLEET ALERT: ${_esc_fire_parts}. Check ${fleet} fleet health immediately."
            _esc_rc=0
            # `trap - ERR` as at the page of a raised task above.
            _esc_err=$(trap - ERR; TELEGRAM_GROUP_CHAT_ID="$_ESCALATION_CHAT_ID" \
            TELEGRAM_STATE_DIR="${_ESCALATION_STATE_DIR:-}" \
            TELEGRAM_BOT_TOKEN="${_ESCALATION_TOKEN:-}" \
                "$LIB_DIR/tg-post.sh" "$_msg" 2>&1) || _esc_rc=$?
            for _crit_type in $_esc_fire_types; do
                if [ "$_esc_rc" -eq 0 ]; then
                    _esc_marker="$state_dir/${fleet}.escalation_${_crit_type}"
                    touch "$_esc_marker"
                    episode_open "$_esc_marker"
                    episode_said "$_esc_marker"
                else
                    # DO NOT touch the marker. It is what suppresses re-firing
                    # for the whole debounce window, so touching it on failure
                    # means a send that reached nobody buys itself silence --
                    # and the condition is never raised again while it lasts.
                    # Leaving it absent makes the next pass retry, which is the
                    # only rung here that repairs itself once a token is fixed.
                    printf '%s ALERT-DELIVERY-FAILED escalation %s: tg-post exit %s (%s) -- debounce marker NOT set, will retry next pass\n' \
                        "$(ts_iso)" "$_crit_type" "$_esc_rc" "$(printf '%s' "$_esc_err" | tr '\n' ' ' | cut -c1-200)" >&2
                    emit_fleet_event "alert_delivery_failed" "pulse" \
                        "$(printf '{"for_event":"%s","channel":"telegram","exit":%s,"debounced":false}' \
                            "$(json_escape "$_crit_type")" "$_esc_rc")" "" fleet
                fi
            done
        fi
    else
        # A later summary read cannot stand in for the escalation window.
        unset CLAUDLOBBY_JOB_FD
    fi
fi

# --- Owned units in the failed state, reported ONCE per episode (#2532) -------
# A job unit that exits non-zero raises an alert only through a failure
# template it names in OnFailure= (#2522). A host job, a launchd job, a unit
# whose OnFailure= was dropped and the template's own instances name none, so
# each failed in silence. Once a sweep, `host supervision failed` lists the
# units the selected plan declares that are failed now (systemd's
# ActiveState=failed, or a launchd job not running after a non-zero exit) or
# running between two states. A bot's own unit is left to the per-bot checks.
# The leg runs after the critical escalation, so a slow read on a loaded host
# never costs that page its place inside the sweep's cap.
#
# ONCE PER EPISODE, keyed by unit in a seen-file per owner (the escalation
# file's shape). An episode opens on the first sweep that reads its unit failed
# and ends on the first that reads it neither failed nor running, so a failure
# that clears and recurs is reported again, and a run in progress keeps an
# episode open without opening one. A unit that fails run after run is one
# episode until it succeeds or is reset, and a failure that clears and recurs
# between two sweeps reads as one episode.
#
# A fleet's own unit is recorded once as `unit_failed` on the fleet and paged
# once through the escalation's chat and sender, the leg the critical
# escalation pages on; a page that did not go out is tried again each sweep,
# with no second record. A host unit belongs to no fleet: the host's first
# fleet's sweep records it once on the host's own anchor, where host jobs
# record their events, and pages nobody until a host recipient is declared
# (#1611). A refused read touches no key and says why on stderr. A sweep bound
# to a selected release also pages its own debounced guard, on the re-notify
# window rather than every ten minutes: unlike a plane outage, a refusal here
# can be structural and last. An unbound sweep (a fixture or harness call)
# pages no guard: it has no release whose units it could own.
_units_seen="$state_dir/${fleet}.units_failed"
_units_paged="$state_dir/${fleet}.units_failed.paged"
_host_units_seen="$state_dir/_host.units_failed"
_UNITS_SUMMARY=""
# The read's result as one tab-separated row per unit, the event's data last;
# its refusal on stderr.
_FAILED_UNITS_ROWS='import json, sys
try:
    result = json.load(open(sys.argv[1]))
except (OSError, ValueError):
    sys.exit("the read printed no result")
if not result.get("ok"):
    sys.exit((result.get("error") or {}).get("message") or "the read was refused")
for unit in result["data"]["units"]:
    data = {key: unit[key] for key in ("unit", "scope", "surface", "detail", "template")}
    print("\t".join([" ".join(str(unit[key] or "-").split()) for key in
                     ("unit", "scope", "fleet", "surface", "state", "template", "detail")] + [json.dumps(data)]))'
_units_page() { _reader_page failed_units_reader "$1"; return "$_READER_PAGE_FAILED"; }
_failed_units() {
    local _json _err _rows _rc=0 _why _now _host_now _seen _listed _msg
    local _unit _scope _ufleet _surface _state _tmpl _detail _data
    _json=$(safe_mktemp); _err=$(safe_mktemp); _rows=$(safe_mktemp)
    ( trap - ERR; set +e
      claudlobby_cli --root "$CLAUDLOBBY_ROOT" --json host supervision failed >"$_json" 2>"$_err"
      _cli=$?
      [ "$_cli" -ne 127 ] || exit 127
      python3 -I -S -c "$_FAILED_UNITS_ROWS" "$_json" >"$_rows" 2>>"$_err" || exit $(( _cli ? _cli : 1 ))
      exit "$_cli" ) || _rc=$?
    if [ "$_rc" -ne 0 ]; then
        _why=$(tail -n 1 "$_err" 2>/dev/null | cut -c1-200 || true)
        unset CLAUDLOBBY_JOB_FD
        echo "fleet-pulse: failed-units read refused (rc=$_rc): ${_why} - no unit judged this sweep and no key touched" >&2
        if _claudlobby_runtime_bound && [ -n "$_ESCALATION_CHAT_ID" ]; then
            debounce_notify "$state_dir" "$fleet" failed_units_reader_refused _units_page \
                "FLEET ALERT: the failed-units read for ${fleet} is refused - a failed job unit cannot be seen until it reads again. (${_why})" \
                "" "$_RENOTIFY_AFTER_S" "" || true
        fi
        rm -f "$_json" "$_err" "$_rows"
        return 0
    fi
    _claudlobby_sweep_current
    debounce_clear "$state_dir" "$fleet" failed_units_reader_refused
    _now=$(safe_mktemp); _host_now=$(safe_mktemp)
    while IFS="$(printf '\t')" read -r _unit _scope _ufleet _surface _state _tmpl _detail _data; do
        if [ "$_scope" = fleet ] && [ "$_ufleet" = "$fleet" ]; then
            _seen="$_units_seen"; _listed="$_now"
        elif [ "$_scope" = host ] && [ "$fleet" = "$_HOST_FIRST_FLEET" ]; then
            _seen="$_host_units_seen"; _listed="$_host_now"
        else
            continue
        fi
        # Listed, a unit keeps its open episode; only a failed one opens one.
        printf '%s\n' "$_unit" >> "$_listed"
        [ "$_state" = failed ] || continue
        _UNITS_SUMMARY="$_UNITS_SUMMARY $_unit ($_scope, $_surface $_detail);"
        _claudlobby_sweep_current
        if ! grep -qxF "$_unit" "$_seen" 2>/dev/null; then
            if [ "$_scope" = host ]; then
                # With no fleet, emit_fleet_event anchors on the host itself.
                FLEET_NAME="" CLAUDLOBBY_FLEET="" emit_fleet_event "unit_failed" "pulse" "$_data" ""
            else
                emit_fleet_event "unit_failed" "pulse" "$_data" "" fleet
            fi
            printf '%s\n' "$_unit" >> "$_seen"
        fi
        [ "$_scope" = fleet ] && [ -n "$_ESCALATION_CHAT_ID" ] || continue
        grep -qxF "$_unit" "$_units_paged" 2>/dev/null && continue
        _msg="FLEET ALERT (${fleet}): ${_unit} failed (${_surface} ${_detail})"
        [ "$_tmpl" = - ] || _msg="${_msg}, so the failure alert it sends did not go out"
        if [ "$_surface" = systemd ]; then
            _msg="${_msg}. Its log: journalctl --user -u ${_unit}"
        else
            _msg="${_msg}."
        fi
        _reader_page unit_failed "$_msg"
        if [ "$_READER_PAGE_FAILED" = 0 ]; then
            printf '%s\n' "$_unit" >> "$_units_paged"
        else
            emit_fleet_event "alert_delivery_failed" "pulse" \
                "$(printf '{"for_event":"unit_failed","unit":"%s","channel":"telegram","exit":%s,"debounced":false}' \
                    "$(json_escape "$_unit")" "$_READER_PAGE_RC")" "" fleet
        fi
    done < "$_rows"
    _claudlobby_sweep_current
    _seen_keep "$_units_seen" "$_now"
    _seen_keep "$_units_paged" "$_now"
    if [ "$fleet" = "$_HOST_FIRST_FLEET" ]; then _seen_keep "$_host_units_seen" "$_host_now"; fi
    rm -f "$_json" "$_err" "$_rows" "$_now" "$_host_now"
    return 0
}
_failed_units || true

# --- Human-readable summary ---------------------------------------------------
_summary_file="$state_dir/${fleet}.pulse-summary.txt"
_summary_tmp=$(safe_mktemp)
{
    printf "Fleet pulse: %s — %s\n" "$fleet" "$ts"
    printf "%-12s %-8s %-18s %s\n" "BOT" "SESSION" "SERVICE" "ALERTS"
    printf "%-12s %-8s %-18s %s\n" "---" "-------" "-------" "------"
    for _s_bot_dir in "${sweep_dirs[@]}"; do
        [ -d "$_s_bot_dir" ] || continue
        _s_bid=$(basename "$_s_bot_dir")
        if bot_planned_restart "$_s_bot_dir"; then
            printf "%-12s %-8s %-18s %s\n" "$_s_bid" "restart" "restarting" "restarting for an update; back on its own"
            continue
        fi
        if _held_by_update "$_s_bid"; then
            printf "%-12s %-8s %-18s %s\n" "$_s_bid" "held" "not back" \
                "the update could not put its service back; see claudlobby host update status"
            continue
        fi

        _s_session_status="up"
        _s_session_name=$(tmux_session_name "$_s_bot_dir")
        # Resolve the socket the SAME way the main loop does (single source of
        # truth) — a bot whose TMUX_SOCKET differs from BOT_SERVICE must not show a
        # false SESSION DOWN in the summary while the main loop sees it alive.
        _s_socket=$(tmux_socket_for_bot "$_s_bot_dir" 2>/dev/null || true)
        check_tmux_session "$_s_session_name" "$_s_socket" 2>/dev/null || _s_session_status="DOWN"
        # BOT_SERVICE (empty default + [ -n ] guard, mirroring the main loop) drives
        # the service column via service_is_active — a BOT_SERVICE-less bot must not
        # be probed as a unit.
        _s_svc=$(bot_conf_get "$_s_bot_dir" BOT_SERVICE "")
        _s_svc_status="ok"
        # No installed unit, by the main loop's two facts (#2243): stopped on
        # purpose, its own column value in both columns, or unit-missing.
        _s_stopped=0
        if [ -n "$_s_svc" ] && { [ "$_OS" = Linux ] || [ "$_OS" = Darwin ]; } \
            && ! svc_is_registered "$_s_bot_dir" "$_s_svc"; then
            if _stop_record_read "$_s_bot_dir"; then
                _s_stopped=1
                _s_svc_status="stopped"
                [ "$_s_session_status" = "DOWN" ] && _s_session_status="stopped"
            else
                _s_svc_status="unit-missing"
            fi
            _s_svc=""          # no unit to probe below
        elif [ -n "$_s_svc" ] && ! service_is_active "$_s_svc"; then
            _s_svc_status="DOWN"
        fi
        # Same boot gate as the main loop, for the same reason and by the same
        # predicate. Without it this run reports two verdicts about one bot: the
        # loop correctly stays silent for a mid-boot bot while this block prints
        # SESSION DOWN / SERVICE DOWN to the journal and <fleet>.pulse-summary.txt — the
        # pre-fix answer, from the file that fixed it. "starting" is its own
        # column value, never folded into "up": a boot is not health.
        # A crash loop is its own column value too (#1769), judged first for
        # the main loop's reason: without it this block printed "starting" for
        # a unit systemd had already restarted two thousand times.
        if [ -n "$_s_svc" ] && service_is_crash_looping "$_s_svc"; then
            [ "$_s_session_status" = "DOWN" ] && _s_session_status="crash-loop"
            _s_svc_status="crash-loop"
        elif [ -n "$_s_svc" ] && service_is_starting "$_s_svc"; then
            [ "$_s_session_status" = "DOWN" ] && _s_session_status="starting"
            [ "$_s_svc_status" = "DOWN" ] && _s_svc_status="starting"
        fi

        _s_alerts=""
        if [ "$_s_stopped" -eq 1 ]; then
            # Stopped on purpose is the bot's whole state: the stop door's
            # record says since when and by whom (#2243 F8).
            _s_alerts=" stopped since $(epoch_to_iso_utc "$_STOP_EPOCH" || true) by $_STOP_BY"
        elif _events_readable; then
            # ONE read for the whole summary (the read-back span), on the first bot
            if [ -z "${_rb_read:-}" ]; then
                _rb_read=1; _rb_ok=0
                _plane_critical "$_rb_yesterday" "$_rb_cache" && _rb_ok=1
            fi
            if [ "${_rb_ok:-0}" -eq 1 ]; then
                for _s_ct in $_CRITICAL_SUMMARY_TYPES; do
                    grep -q "^${_s_bid} ${_s_ct} " "$_rb_cache" 2>/dev/null && _s_alerts="$_s_alerts $_s_ct"
                done
            fi
        fi
        if [ "$_EVENTS_SOURCE" = unreachable ] && [ "$_s_stopped" -eq 0 ]; then
            _s_alerts=" unknown (events reader unreachable)"    # never "none": an outage is not a quiet bot
        fi
        # A refused overdue reader (rc 3, the plane unreachable or holding no
        # bot of this fleet) is the same third state for the overdue half of
        # the column: the events reader said unknown here since Phase B while
        # a refused overdue reader still printed none (filed on #1467).
        if [ "${_overdue_reader_rc:-0}" -eq 3 ]; then
            _s_alerts="$_s_alerts unknown (overdue reader unreachable)"
        fi
        _s_alerts="${_s_alerts:- none}"
        printf "%-12s %-8s %-18s %s\n" "$_s_bid" "$_s_session_status" "$_s_svc_status" "$_s_alerts"
    done
    [ -z "$_BROWSER_SUMMARY" ] || printf "Browsers outside a render scope:%s\n" "$_BROWSER_SUMMARY"
    [ -z "$_UNITS_SUMMARY" ] || printf "Failed units:%s\n" "$_UNITS_SUMMARY"
} > "$_summary_tmp" && mv "$_summary_tmp" "$_summary_file"
_events_reader_guard || true

_claudlobby_sweep_current
cat "$_summary_file"

if [ "$_overdue_reader_rc" -eq 0 ] && [ "$_EVENTS_SOURCE" = plane ]; then
    job_observation done
fi
