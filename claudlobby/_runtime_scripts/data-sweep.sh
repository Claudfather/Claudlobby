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
# A folder that cannot be read, or whose old files cannot be deleted, is named
# there and the run goes on to the next bot. A log that cannot be written, as
# on a full disk, does not end the run either. The script then exits 1, so the
# failed job still raises its alert.
set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_COMMON_NO_SCRATCH=1   # it frees space, so it has to start on a full disk too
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

# One line to stdout and to the log. On a full disk the log loses the line, and
# the sweep goes on: it is the job that frees space.
LOG_LOST=""
log_line() {
    printf '%s\n' "$1" | tee -a "$LOG" || LOG_LOST=1
}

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
    read_changing_folder "$1" find "$1" -type f \
        \( -name '*.bak' \
           -o -name '.plane-rc-relay-*' \) \
        -mtime +"$2" -print0
}

# The folders under $1 that this user cannot list or enter, each ended by a NUL.
unreadable_folders() {
    find "$1" -type d -exec sh -c \
        'for d; do [ -r "$d" ] && [ -x "$d" ] || printf "%s\0" "$d"; done' sh {} + 2>/dev/null
}

# left_undone <could not read|could not delete from|could not write> <path>
# Name the path once in the log, and remember it for the end of the run.
UNDONE=""
left_undone() {
    local line="$1 ${2#"$BOTS_DIR"/}"
    line="${line//$'\n'/ }"      # one folder, one log line
    case "$UNDONE" in *"; $line;"*) return 0 ;; esac
    UNDONE="${UNDONE:-;} $line;"
    log_line "    $line"
}

BOTS_DIR=$(resolve_bots_dir "$FLEET")

if [ ! -d "$BOTS_DIR" ]; then
    log_line "$TS ERROR — bots dir not found: $BOTS_DIR"
    exit 1
fi

log_line "$TS DATA SWEEP (purge=$PURGE, days=$DAYS)"

if [ ! -r "$BOTS_DIR" ] || [ ! -x "$BOTS_DIR" ]; then
    left_undone "could not read" "$BOTS_DIR"
fi

for bot_dir in "$BOTS_DIR"/*/; do
    [ -d "$bot_dir" ] || continue
    bot_dir="${bot_dir%/}"
    data_dir="$bot_dir/data"
    bot_name="$(basename "$bot_dir")"
    if [ ! -x "$bot_dir" ]; then
        # Whether it has a data/ folder cannot be told.
        log_line "  $bot_name: unknown"
        left_undone "could not read" "$bot_dir"
        continue
    fi
    if [ ! -d "$data_dir" ]; then
        continue
    fi

    # du and find exit 1 when they could not read the whole folder, and still
    # print what they counted: mark this bot's figures and go on. A file that the
    # bot deletes meanwhile is no failure (read_changing_folder).
    # `trap - ERR`: bash 3.2 can fire the inherited trap inside each
    # substitution for a failure that is handled here.
    partial=""
    size=$(trap - ERR; read_changing_folder "$data_dir" du -sh "$data_dir" | cut -f1) || partial=", incomplete"
    file_count=$(trap - ERR; read_changing_folder "$data_dir" find "$data_dir" -type f | wc -l | tr -d ' ') \
        || partial=", incomplete"
    log_line "  $bot_name: ${size:-unknown} ($file_count files$partial)"
    if [ -n "$partial" ]; then
        named=0
        while IFS= read -r -d '' folder; do
            named=1
            left_undone "could not read" "$folder"
        done < <(trap - ERR; unreadable_folders "$data_dir")
        # Nothing to name, for example a folder that went away during the scan.
        [ "$named" -eq 1 ] || left_undone "could not read" "$data_dir"
    fi

    if [ "$PURGE" -eq 1 ]; then
        # The names stay in memory: a full disk would cut a list in a file short.
        # Only whole names go to rm: a search that breaks off can end in the middle
        # of one, and that part can be the name of a file to keep. An empty name,
        # which no file has, comes last and says that the search finished.
        old_files=()
        searched=0
        while IFS= read -r -d '' file; do
            if [ -n "$file" ]; then old_files+=("$file"); else searched=1; fi
        done < <(trap - ERR; find_stale_ephemeral "$data_dir" "$DAYS" && printf '\0')
        # A scan that fails here and not above is named too, and still purges what it found.
        [ "$searched" -eq 1 ] || [ -n "$partial" ] || left_undone "could not read" "$data_dir"
        [ "${#old_files[@]}" -gt 0 ] || continue      # bash 3.2 calls an empty array unbound
        failed=""
        printf '%s\0' "${old_files[@]}" | xargs -0 rm -f 2>/dev/null || failed="$data_dir"
        purged=0
        for file in "${old_files[@]}"; do
            if [ -e "$file" ]; then
                left_undone "could not delete from" "${file%/*}"
                failed=""
            else
                purged=$((purged + 1))
            fi
        done
        # A delete failed, and no file above says where.
        [ -z "$failed" ] || left_undone "could not delete from" "$failed"
        if [ "$purged" -gt 0 ]; then
            log_line "    purged $purged ephemeral files older than $DAYS days"
        fi
    fi
done

[ -z "$LOG_LOST" ] || left_undone "could not write" "$LOG"
if [ -n "$UNDONE" ]; then
    undone="${UNDONE#; }"
    emit_script_error "" "data-sweep.sh" 1 "${undone%;}" >/dev/null || true
    exit 1
fi
