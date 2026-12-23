#!/bin/bash
# Daily disk-usage warn — checks root partition usage and raises a FLEET
# ALERT (fleet event + manager tmux nudge + Telegram) when it exceeds the
# threshold. Runs as the disk-monitor host job (system.yaml host.jobs,
# enrolled by setup-system).
#
# Usage:
#   disk-monitor.sh [--threshold N] [--mount /]
#   disk-monitor.sh --threshold 90 --mount /home
#
# Defaults: --threshold 90, --mount /
#
# Output is written to $CLAUDLOBBY_ROOT/state/logs/disk-monitor.log (creating the
# dir if needed). Alerting rides the shared emit_failure_alert primitive, so
# delivery works fleet-less (host job) via the cross-fleet fallback. Exits 0
# on OK and on alert — non-fatal.
# A folder that cannot be read in full is marked "incomplete" and the run
# goes on to the next bot. The script then exits 1. This is a host job: its
# failure is recorded, and pages nobody until a host recipient is declared
# (#1611).
set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"
install_error_trap ""

THRESHOLD=90
MOUNT="/"
while [ $# -gt 0 ]; do
    case "$1" in
        --threshold) THRESHOLD="$2"; shift 2 ;;
        --mount)     MOUNT="$2"; shift 2 ;;
        -h|--help)
            show_help
            exit 0
            ;;
        *)
            echo "disk-monitor: unknown arg: $1" >&2
            exit 2
            ;;
    esac
done

LOG="$CLAUDLOBBY_ROOT/state/logs/disk-monitor.log"
setup_log_dir "$LOG"
TS=$(ts_iso)

USAGE=$(df_pcent "$MOUNT")

if [ -z "$USAGE" ]; then
    echo "$TS ERROR — could not parse disk usage for $MOUNT" >>"$LOG"
    exit 1
fi

FLEET="${CLAUDLOBBY_FLEET:-${FLEET_NAME:-}}"

if [ "$USAGE" -gt "$THRESHOLD" ]; then
    msg="disk usage at ${USAGE}% on $MOUNT of $(hostname) (threshold ${THRESHOLD}%)"
    echo "$TS WARN — $msg" >>"$LOG"
    emit_failure_alert "$(resolve_bots_dir "$FLEET")" "disk_high" "$msg"
else
    echo "$TS OK — disk usage at ${USAGE}% on $MOUNT" >>"$LOG"
fi

# Per-bot data/ directory sizes. Fleet-scoped when a fleet is set; the host
# job runs fleet-less and reports across every fleet on the host.
if [ -n "$FLEET" ]; then
    BOTS_DIRS=("$(resolve_bots_dir "$FLEET")")
else
    BOTS_DIRS=()
    # while-read, not mapfile: macOS ships bash 3.2.
    while IFS= read -r _d; do BOTS_DIRS+=("$_d"); done < <(host_bots_dirs)
fi

echo "$TS BOT DATA SIZES:" >>"$LOG"
UNREAD=""
# A computer with no team has no bots directory; bash 3.2 (macOS) refuses an
# empty array under `set -u` unless it is expanded this way.
for bots_dir in ${BOTS_DIRS[@]+"${BOTS_DIRS[@]}"}; do
    [ -d "$bots_dir" ] || continue
    if [ ! -r "$bots_dir" ] || [ ! -x "$bots_dir" ]; then
        echo "  $bots_dir: unknown (incomplete)" >>"$LOG"
        UNREAD="${UNREAD:+$UNREAD, }$bots_dir"
    fi
    for bot_dir in "$bots_dir"/*/; do
        [ -d "$bot_dir" ] || continue
        data_dir="$bot_dir/data"
        bot_name="$(basename "$bot_dir")"
        if [ ! -x "$bot_dir" ]; then
            # Whether it has a data/ folder cannot be told.
            echo "  $bot_name: unknown (incomplete)" >>"$LOG"
            UNREAD="${UNREAD:+$UNREAD, }$bot_name"
            continue
        fi
        if [ -d "$data_dir" ]; then
            # du exits 1 when it could not read the whole folder, and still
            # prints what it counted: mark this bot's figure and go on.
            # `trap - ERR`: bash 3.2 can fire the inherited trap inside the
            # substitution for a failure that is handled here.
            if ! size=$(trap - ERR; du -sh "$data_dir" 2>/dev/null | cut -f1); then
                size="${size:-unknown} (incomplete)"
                UNREAD="${UNREAD:+$UNREAD, }$bot_name/data"
            fi
            echo "  $bot_name/data: $size" >>"$LOG"
        fi
    done
done
if [ -n "$UNREAD" ]; then
    emit_script_error "" "disk-monitor.sh" 1 "could not read in full: $UNREAD" >/dev/null || true
    exit 1
fi
exit 0
