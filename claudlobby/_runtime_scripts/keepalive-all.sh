#!/bin/bash
# Fleet-wide keepalive — iterates every enrolled bot in a fleet's runtime
# directory and runs keepalive.sh against each.
#
# Designed to be invoked every 60s by a launchd LaunchAgent (macOS) or
# a systemd timer (Linux). Enrolled by sealed host activation.
#
# Usage: keepalive-all.sh [<fleet-name> | <fleet-runtime-bots-dir>]
#   Composed fleet units pass the fleet NAME (the uniform fleet-job arg
#   convention — reload-fleet, fleet-pulse, weekly-worker-restart all take a
#   name); an absolute path selects a bots dir directly (manual use).
#   Default: $CLAUDLOBBY_ROOT/local/$CLAUDLOBBY_FLEET/runtime/bots
set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"

_kf_fleet="${CLAUDLOBBY_FLEET:-${FLEET_NAME:-}}"
if [ -n "${CLAUDLOBBY_INSTALLATION:-}" ]; then
    # shellcheck source=cli-context.sh
    . "$LIB_DIR/cli-context.sh"
    _claudlobby_sweep_scope "$LIB_DIR" "$_kf_fleet" || exit $?
    case "${1:-}" in ""|"$_kf_fleet"|"$BOTS_DIR") ;; *) exit 3 ;; esac
elif [ -n "${1:-}" ]; then
    case "$1" in
        /*) BOTS_DIR="$1" ;;
        *) BOTS_DIR=$(resolve_bots_dir "$1") ;;
    esac
else
    BOTS_DIR=$(resolve_bots_dir)
    if [ -z "${CLAUDLOBBY_FLEET:-}${FLEET_NAME:-}" ]; then
        echo "keepalive-all: pass a runtime/bots dir or set CLAUDLOBBY_FLEET" >&2
        exit 2
    fi
fi

KEEPALIVE="$LIB_DIR/keepalive.sh"
LOG="$CLAUDLOBBY_ROOT/state/logs/keepalive-all.log"

setup_log_dir "$LOG"
TS=$(ts_iso)

if [ ! -x "$KEEPALIVE" ]; then
    echo "$TS FATAL — $KEEPALIVE not executable" >>"$LOG"
    exit 1
fi

if [ ! -d "$BOTS_DIR" ]; then
    echo "$TS FATAL — runtime bots dir not found: $BOTS_DIR" >>"$LOG"
    exit 1
fi

install_error_trap ""

# Only standalone source probes have no installed launcher.
if [ -z "${CLAUDLOBBY_INSTALLATION:-}" ]; then
    sweep_dirs=("$BOTS_DIR"/*/)
    _sweep_members=$(parse_fleet_bots "$(dirname "$(dirname "$BOTS_DIR")")/fleet.yaml")
    _claudlobby_sweep_current() { :; }
fi

AGENTS_DIR="$HOME/Library/LaunchAgents"
failed=""
failed_bots=() # the names in $failed
paused=""
attempted=0

for bot_dir in "${sweep_dirs[@]}"; do
    _claudlobby_sweep_current
    bot_dir="${bot_dir%/}"
    bot_name="${bot_dir##*/}"
    bot_in_fleet "$bot_name" "$_sweep_members" || continue
    [ -f "$bot_dir/bot.conf" ] || continue

    # Read BOT_SERVICE from bot.conf (falls back to bot_name for pre-generate fleets).
    svc=$(bot_conf_get "$bot_dir" BOT_SERVICE "$bot_name")

    # Only touch bots whose service is registered with the host's init.
    if [ "$_OS" = "Darwin" ]; then
        if [ ! -f "$AGENTS_DIR/$svc.plist" ]; then
            # Fallback: check for legacy plist pattern (*.$bot_name.plist)
            plist=$(trap - ERR; find "$AGENTS_DIR" -maxdepth 1 -name "*.$bot_name.plist" 2>/dev/null | head -1) || true
            [ -n "$plist" ] || continue
        fi
    else
        # Linux: check BOT_SERVICE unit first, fall back to bot_name
        if [ ! -f "$HOME/.config/systemd/user/$svc.service" ] && \
           [ ! -f "$HOME/.config/systemd/user/$bot_name.service" ]; then
            continue
        fi
    fi

    attempted=$((attempted + 1))
    if "$KEEPALIVE" "$bot_dir"; then
        :
    else
        rc=$?
        if [ "$rc" -eq 75 ]; then
            paused="${paused:+$paused, }$bot_name"
            echo "$TS PAUSED — a host update's fence turned $bot_name away; it will be checked next sweep" >>"$LOG"
        else
            failed="${failed:+$failed, }$bot_name (exit $rc)"
            failed_bots+=("$bot_name")
            echo "$TS ERROR — keepalive.sh failed for $bot_name (exit $rc)" >>"$LOG"
        fi
    fi
done

# Stops that wait for a step to end (claudlobby/bot_stop.py). From the folder, not the
# loop above, which skips a bot whose service is gone: a stop cut short leaves such a
# bot half done. The command takes only a stop already on record, and keeps the name of
# whoever asked. One that cannot be carried out now is still there next minute.
_kf_name="${_kf_fleet:-$(basename "$(dirname "$(dirname "$BOTS_DIR")")")}"
for request in "$CLAUDLOBBY_ROOT"/state/stop-requests/*.json; do
    [ -f "$request" ] || continue
    [ "$(trap - ERR; sed -n 's/.*"fleet": "\([^"]*\)".*/\1/p' "$request" 2>/dev/null)" = "$_kf_name" ] || continue
    bot_name=$(trap - ERR; sed -n 's/.*"bot": "\([^"]*\)".*/\1/p' "$request" 2>/dev/null) || continue # taken back meanwhile
    bot_in_fleet "$bot_name" "$_sweep_members" || continue
    _claudlobby_sweep_current
    [ -n "$bot_name" ] && [ -d "$BOTS_DIR/$bot_name" ] || continue
    claudlobby_cli --root "$CLAUDLOBBY_ROOT" --fleet "$_kf_name" --json \
        bot stop "$bot_name" --carry-out >>"$LOG" 2>&1 \
        || echo "$TS STOP — $bot_name is still stopping; it is tried again next sweep" >>"$LOG"
done

# Answers to a bot's question that the bot does not have yet (claudlobby/answers_to_send.py). Each file
# holds the name of the bot it goes to, so while that bot is down, or has left, nothing is started. The
# command reads the answers from the record and sends each once. It also tells a lead of the open tasks of
# a bot that left the team, which has a note of its own there (claudlobby/bot_left.py).
_kf_down=" "
for note in "$CLAUDLOBBY_ROOT/state/answers-to-send/$_kf_name"/*; do
    [ -f "$note" ] || continue
    { read -r bot_name <"$note"; } 2>/dev/null || continue # sent meanwhile
    bot_in_fleet "$bot_name" "$_sweep_members" || continue
    _claudlobby_sweep_current
    case "$_kf_down" in *" $bot_name "*) continue ;; esac  # looked at already
    if [ ! -d "$BOTS_DIR/$bot_name" ] || ! check_tmux_session "=$bot_name" \
        "$(bot_conf_get "$BOTS_DIR/$bot_name" BOT_SERVICE "$bot_name")"; then
        _kf_down="$_kf_down$bot_name "
        continue
    fi
    claudlobby_cli --root "$CLAUDLOBBY_ROOT" _answers-tick "$_kf_name" >>"$LOG" 2>&1 \
        || echo "$TS ANSWERS — not sent; tried again next sweep" >>"$LOG"
    break # one run sends them all
done

# Messages that wait until a bot of this team is free (claudlobby/waiting_messages.py). While there are any, this
# starts the one that looks at those bots once a second for just under a minute. It runs beside the sweep, which
# must not wait for it, and one that still runs keeps a second from starting. It also tells senders whose message
# ended (*.notice) and removes what a killed process wrote halfway (.*.tmp).
_waiting="$CLAUDLOBBY_ROOT/state/waiting-messages/$_kf_name"
for note in "$_waiting"/*/*.json "$_waiting"/*/*.notice "$_waiting"/*/.*.tmp; do
    [ -f "$note" ] || continue
    _claudlobby_sweep_current
    (claudlobby_cli --root "$CLAUDLOBBY_ROOT" _waiting-messages-tick "$_kf_name" >>"$LOG" 2>&1 </dev/null) &
    break
done

# Admission happens before keepalive.sh installs its ERR trap. A stale CLI or
# broken selected release would otherwise fail every bot and leave this timer
# green. Use the shared bounded debounce for one fleet-level alert attempt per
# window, even when both delivery channels fail. A pause is
# transient and must not clear a previous fault until a sweep admits the bots.
alert_key=$(printf '%s' "$BOTS_DIR" | cksum | awk '{print $1}')
alert_name="keepalive-admission-$alert_key"
_keepalive_alert() {
    emit_failure_alert "$BOTS_DIR" "keepalive_failed" "$1" "${failed_bots[@]}" || true
    if [ "${_ALERT_DELIVERED:-0}" -eq 1 ] || [ "${_ALERT_TMUX_REACHED:-0}" -eq 1 ]; then
        echo "$TS ALERT — keepalive failure reached a fleet recipient" >>"$LOG"
    else
        echo "$TS ALERT-DELIVERY-FAILED — keepalive failure reached no fleet recipient" >>"$LOG"
    fi
    return 0 # The debounce limits retries even when delivery is unavailable.
}
_claudlobby_sweep_current
if [ -n "$failed" ]; then
    message="keepalive admission/runtime failed for $failed; inspect $LOG and the selected release"
    printf '%s ERROR — %s\n' "$TS" "$message" >&2
    debounce_notify "$CLAUDLOBBY_ROOT/state" "$alert_name" "failed" \
        _keepalive_alert "$message" "" 900 ""
    exit 1
fi
if [ "$attempted" -eq 0 ]; then
    : # No admitted bot was observed; preserve any previous fault marker.
elif [ -z "$paused" ]; then
    debounce_clear "$CLAUDLOBBY_ROOT/state" "$alert_name" "failed"
    job_observation done
else
    echo "$TS PAUSED — a host update's fence turned away: $paused" >>"$LOG"
fi
