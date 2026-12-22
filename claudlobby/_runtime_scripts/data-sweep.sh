#!/bin/bash
# data-sweep.sh — report per-bot data/ directory sizes and optionally
# remove known-ephemeral files older than N days.
#
# Usage:
#   data-sweep.sh [--purge] [--days N] [<fleet-name>]
#     (report only by default; --purge deletes known-ephemeral files older
#      than N days, default 30. Composed fleet units pass flags first and
#      the fleet name last — the uniform fleet-job arg convention.)
#
# Purge scope is an allowlist of known-ephemeral classes (see
# find_stale_ephemeral for the contract); directories are always left
# intact.
#
# Reports sizes to stdout and to $CLAUDLOBBY_ROOT/state/logs/data-sweep.log.
# A data/ folder that cannot be read or purged in full is marked "incomplete",
# and the run goes on.
set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"
install_error_trap ""

PURGE=0
DAYS=30
FLEET=""
while [ $# -gt 0 ]; do
    case "$1" in
        --purge) PURGE=1; shift ;;
        --days)
            DAYS="$2"
            if ! [[ "$DAYS" =~ ^[1-9][0-9]*$ ]]; then
                echo "data-sweep: --days must be a positive integer, got '$DAYS'" >&2
                exit 2
            fi
            shift 2 ;;
        -h|--help)
            show_help
            exit 0
            ;;
        -*)
            echo "data-sweep: unknown arg: $1" >&2
            exit 2
            ;;
        *) FLEET="$1"; shift ;;
    esac
done

LOG="$CLAUDLOBBY_ROOT/state/logs/data-sweep.log"
setup_log_dir "$LOG"
TS=$(ts_iso)

# The only file classes purge may remove — protect by default. A pattern
# belongs here only when the class is regenerable or append-only history
# nothing reads back after the retention window:
#   (events/*.jsonl   were the framework event stream until the F18 closure;
#                     nothing writes them and nothing reads them -- the plane
#                     holds the events, plane prune ages its samples. Any file
#                     left is the operator's archive, not this sweep's.)
#   (log names        none: a bot's data/ holds its own files, a LevelDB or
#                     browser profile's *.log among them, and no framework
#                     job writes a log there, so no log is purged by name.
#                     log-rotate-fleet.sh does not reach into data/ either.)
#   *.bak             backup copies
#   .plane-rc-relay-* the RC-relay Stop hook's dedupe markers (0-byte, one per relayed turn)
# Durable assets (scripts, configs, ledgers, drafts) never match and are
# never swept, wherever they sit under data/.
find_stale_ephemeral() {
    find "$1" -type f \
        \( -name '*.bak' \
           -o -name '.plane-rc-relay-*' \) \
        -mtime +"$2" -print0 2>/dev/null
}

BOTS_DIR=$(resolve_bots_dir "$FLEET")

if [ ! -d "$BOTS_DIR" ]; then
    echo "$TS ERROR — bots dir not found: $BOTS_DIR" | tee -a "$LOG"
    exit 1
fi

echo "$TS DATA SWEEP (purge=$PURGE, days=$DAYS)" | tee -a "$LOG"

for bot_dir in "$BOTS_DIR"/*/; do
    [ -d "$bot_dir" ] || continue
    data_dir="$bot_dir/data"
    bot_name="$(basename "$bot_dir")"
    if [ ! -d "$data_dir" ]; then
        continue
    fi

    # du and find exit 1 when they could not read the whole folder, and still
    # print what they counted: mark this bot's figures and go on.
    # `trap - ERR`: bash 3.2 can fire the inherited trap inside each
    # substitution for a failure that is handled here.
    partial=""
    size=$(trap - ERR; du -sh "$data_dir" 2>/dev/null | cut -f1) || partial=", incomplete"
    file_count=$(trap - ERR; find "$data_dir" -type f 2>/dev/null | wc -l | tr -d ' ') || partial=", incomplete"
    echo "  $bot_name: ${size:-unknown} ($file_count files$partial)" | tee -a "$LOG"

    if [ "$PURGE" -eq 1 ]; then
        partial=""
        old_count=$(trap - ERR; find_stale_ephemeral "$data_dir" "$DAYS" | tr -dc '\0' | wc -c | tr -d ' ') \
            || partial=" (incomplete)"
        if [ "$old_count" -gt 0 ]; then
            # A failed delete marks the line too and does not end the sweep; the
            # number is the files found.
            find_stale_ephemeral "$data_dir" "$DAYS" | xargs -0 rm -f || partial=" (incomplete)"
            echo "    purged $old_count ephemeral files older than $DAYS days$partial" | tee -a "$LOG"
        fi
    fi
done
