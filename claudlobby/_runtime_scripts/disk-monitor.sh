#!/bin/bash
# Hourly disk-usage warn — checks root partition usage and raises a FLEET
# ALERT (fleet event + manager tmux nudge + Telegram) when it exceeds the
# threshold. Runs as the disk-monitor host job (system.yaml host.jobs,
# enrolled by setup-system).
#
# One alert for one episode, which ends 5 below the threshold, so a disk that
# swings around the threshold alerts once. A disk that stays above it is told of
# again after a day. An alert that no channel took is sent again at the next run.
# The note that one went out is state/disk-monitor-*.high. Where it cannot be made,
# each run alerts; one that stays empty, as on a full disk, counts like any other.
#
# Usage:
#   disk-monitor.sh [--threshold N] [--mount /]
#   disk-monitor.sh --threshold 90 --mount /home
#
# Defaults: --threshold 90, --mount /
#
# Once a day, in the first run after 05:00, its log also gives the size of each bot's data/ folder and, measured once a
# week, of its projects/ folder, with the checkouts there whose HEAD has not moved for 30 days or more (when HEAD last
# moved, not when somebody last worked there). What was measured is kept in state/disk-monitor-projects.txt and given
# again, with its day, until the next measure. Nothing in projects/ is changed, and no git command runs there (#1619).
# state/disk-monitor-folders.txt says when that was last done, and so does any other run, on its output. When no line
# gets into the log, nothing is measured. A run for one fleet (by hand) measures that fleet's folders each time.
# A projects/ folder that cannot be read in full is marked "incomplete" too, and does not fail the job.
#
# It needs no free disk space: the alert goes out before its log line, and a log
# that cannot be written does not end the run. The script then exits 1.
#
# Output is written to $CLAUDLOBBY_ROOT/state/logs/disk-monitor.log (creating the
# dir if needed). Alerting rides the shared emit_failure_alert primitive, so
# delivery works fleet-less (host job) via the cross-fleet fallback. Exits 0
# on OK and on alert — non-fatal.
# A data/ folder that cannot be read in full is marked "incomplete" and the run
# goes on to the next bot. The script then exits 1. This is a host job: its
# failure is recorded, and pages nobody until a host recipient is declared
# (#1611). A file that a bot deletes while its folder is measured is no
# failure (read_changing_folder).
set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_COMMON_NO_SCRATCH=1   # it has to start on a full disk too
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
setup_log_dir "$LOG" || true      # log_line then says that it could not write
TS=$(ts_iso)

# One line to the log. On a full disk the log loses the line, and the run goes on. What may fail to be written is
# written in a subshell here, or bash 3.2 would put it in front of the error's record (_episode_write).
LOG_LOST=""
log_line() {
    (printf '%s\n' "$1") >>"$LOG" || LOG_LOST=1
}

# What was left undone, said once at the end: the script then exits 1.
UNREAD="" KEPT_LOST="" FOLDERS_LOST=""
finish() {
    local undone="${UNREAD:+could not read in full: $UNREAD}"
    [ -z "$LOG_LOST" ] || undone="${undone:+$undone; }could not write $LOG"
    [ -z "$KEPT_LOST" ] || undone="${undone:+$undone; }could not write $KEPT"
    [ -z "$FOLDERS_LOST" ] || undone="${undone:+$undone; }could not write $FOLDERS"
    [ -n "$undone" ] || exit 0
    emit_script_error "" "disk-monitor.sh" 1 "$undone" >/dev/null || true
    exit 1
}

USAGE=$(df_pcent "$MOUNT")

if [ -z "$USAGE" ]; then
    log_line "$TS ERROR — could not parse disk usage for $MOUNT"
    exit 1
fi

FLEET="${CLAUDLOBBY_FLEET:-${FLEET_NAME:-}}"

# The episodes of one mount and threshold: a run by hand with others has its own.
EPISODE="disk-monitor-$(printf '%s %s' "$MOUNT" "$THRESHOLD" | cksum | cut -d' ' -f1)"
ENDS_BELOW=5
AGAIN_AFTER=$((47 * 1800))          # a day, and the run a little early

disk_alert() {
    emit_failure_alert "$(resolve_bots_dir "$FLEET")" "disk_high" "$1"
    [ "${_ALERT_DELIVERED:-0}" -eq 1 ] || [ "${_ALERT_TMUX_REACHED:-0}" -eq 1 ]
}

if [ "$USAGE" -gt "$THRESHOLD" ]; then
    msg="disk usage at ${USAGE}% on $MOUNT of $(hostname) (threshold ${THRESHOLD}%)"
    # The alert first: it needs no room on the disk, and the line does. `|| true`: a note that cannot be written
    # does not end the run.
    debounce_notify "$CLAUDLOBBY_ROOT/state" "$EPISODE" high disk_alert "$msg" "" "$AGAIN_AFTER" "" || true
    log_line "$TS WARN — $msg"
else
    [ "$USAGE" -gt $((THRESHOLD - ENDS_BELOW)) ] \
        || debounce_clear "$CLAUDLOBBY_ROOT/state" "$EPISODE" high || true
    log_line "$TS OK — disk usage at ${USAGE}% on $MOUNT"
fi

# The folders, once a day: where they were last measured before the last 05:00, or at a time still ahead (the clock was
# set back). So a job with a daily hour of its own measures them at each run, whatever the hour. The time is kept before
# they are measured: without it each run would measure them.
FOLDERS="$CLAUDLOBBY_ROOT/state/disk-monitor-folders.txt"
if [ -z "$FLEET" ]; then
    [ -z "$LOG_LOST" ] || finish    # their report would be lost too
    MEASURED=""
    if [ -f "$FOLDERS" ] && [ -r "$FOLDERS" ]; then IFS= read -r MEASURED <"$FOLDERS" || true; fi
    AT=$(date '+%s %Y-%m-%d %H:%M:%S')
    CLOCK="${AT##* }"
    SINCE_FIVE=$(((10#${CLOCK%%:*} + 19) % 24 * 3600 + 10#${CLOCK:3:2} * 60 + 10#${CLOCK:6}))
    if [[ "$MEASURED" =~ ^([1-9][0-9]{0,11})\ ([0-9]{4}-[0-9]{2}-[0-9]{2})\ ([0-9]{2}:[0-9]{2})$ ]]; then
        AGE=$((${AT%% *} - BASH_REMATCH[1]))
        if [ "$AGE" -ge 0 ] && [ "$AGE" -le "$SINCE_FIVE" ]; then
            echo "disk-monitor: the folders were last measured on ${BASH_REMATCH[2]} at ${BASH_REMATCH[3]};" \
                "their sizes are in $LOG"
            finish
        fi
    fi
    if ! { [ ! -d "$FOLDERS" ] && (printf '%s\n' "${AT%:*}") >"$FOLDERS.new" \
            && mv -f "$FOLDERS.new" "$FOLDERS"; } 2>/dev/null; then
        rm -f "$FOLDERS.new" || true
        FOLDERS_LOST=1
        finish
    fi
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

log_line "$TS BOT DATA SIZES:"
# A computer with no team has no bots directory; bash 3.2 (macOS) refuses an
# empty array under `set -u` unless it is expanded this way.
for bots_dir in ${BOTS_DIRS[@]+"${BOTS_DIRS[@]}"}; do
    [ -d "$bots_dir" ] || continue
    if [ ! -r "$bots_dir" ] || [ ! -x "$bots_dir" ]; then
        log_line "  $bots_dir: unknown (incomplete)"
        UNREAD="${UNREAD:+$UNREAD, }$bots_dir"
    fi
    for bot_dir in "$bots_dir"/*/; do
        [ -d "$bot_dir" ] || continue
        data_dir="$bot_dir/data"
        bot_name="$(basename "$bot_dir")"
        if [ ! -x "$bot_dir" ]; then
            # Whether it has a data/ folder cannot be told.
            log_line "  $bot_name: unknown (incomplete)"
            UNREAD="${UNREAD:+$UNREAD, }$bot_name"
            continue
        fi
        if [ -d "$data_dir" ]; then
            # du exits 1 when it could not read the whole folder, and still
            # prints what it counted: mark this bot's figure and go on.
            # `trap - ERR`: bash 3.2 can fire the inherited trap inside the
            # substitution for a failure that is handled here.
            if ! size=$(trap - ERR; read_changing_folder "$data_dir" du -sh "$data_dir" | cut -f1); then
                size="${size:-unknown} (incomplete)"
                UNREAD="${UNREAD:+$UNREAD, }$bot_name/data"
            fi
            log_line "  $bot_name/data: ${size:-unknown}"
        fi
    done
done

# projects/: the size of each bot's folder, and the checkouts in it whose HEAD has not moved for long. A checkout is
# the bot's, so no git command runs in it: `git status` writes there and can start programs. The age is the time in
# the newest line of its HEAD log, and only that time is read out of the line. The file's own time will not do:
# git's housekeeping rewrites every HEAD log of a clone.
OLD_AFTER_DAYS=30
SHOWN=10                            # the names a list gives for one bot; the rest is counted
MEASURE_AFTER=$((13 * 43200))       # six and a half days: the daily run then measures each seventh day
KEPT="$CLAUDLOBBY_ROOT/state/disk-monitor-projects.txt"
PART=""                             # the lines of this part of the log
NL=$'\n'

part_line() { PART="$PART$1$NL"; }

# A name as the report shows it: each byte that is not a printable ASCII sign becomes "?".
shown_name() { printf '%s' "$1" | LC_ALL=C tr -c ' -~' '?'; }

# The size that `du` output $1 gives for folder $2, or "unknown".
size_of() {
    local size
    size=$(printf '%s\n' "$1" | FOLDER="$2" LC_ALL=C awk -F'\t' '$2 == ENVIRON["FOLDER"] { gsub(/ /, "", $1); print $1 }') \
        || size=""
    printf '%s' "${size:-unknown}"
}

# When HEAD of the checkout in folder $1 last moved, in the seconds its HEAD log gives. "none": git has emptied the
# log. Nothing: there is no log to read, or its newest line gives no time, so nobody knows when HEAD moved.
head_moved() {
    local folder="$1" git_dir="$1/.git" said log
    if [ -f "$git_dir" ]; then      # a work tree: this file names the folder that holds its log
        # sed reads to the end: a reader that left early could fail the first command, and the age would be lost.
        said=$(trap - ERR; head -c 4096 "$git_dir" 2>/dev/null | sed -n 1p) || return 0
        case "$said" in "gitdir: "?*) git_dir="${said#gitdir: }" ;; *) return 0 ;; esac
        case "$git_dir" in /*) ;; *) git_dir="$folder/$git_dir" ;; esac
    fi
    log="$git_dir/logs/HEAD"
    [ -f "$log" ] && [ -r "$log" ] || return 0      # not a pipe: reading one waits for a writer
    # The line holds a name, an address and a message too: only the time leaves awk.
    tail -c 65536 "$log" 2>/dev/null | tail -n 1 | LC_ALL=C awk '
        { sub(/\t.*/, ""); n = split($0, word, " ")
          if (n > 3 && word[n] ~ /^[+-][0-9]+$/ && word[n-1] ~ /^[0-9]+$/ && length(word[n-1]) <= 12) at = word[n-1] }
        END { if (at != "") print at; else if (NR == 0) print "none" }'
}

# Add to PART what there is to say on one bot's projects/ folder.
measure_projects() {
    local bot="$1" projects="$2" now="$3" sizes total mark="" checkout name moved days rows="" listed unknown="" count=0
    if [ -L "$projects" ]; then
        part_line "  $bot/projects: a link, not measured"
        return 0
    fi
    [ -d "$projects" ] || return 0
    # Marked and no more: a checkout may hold files of another user (a container's, say), and the job would then
    # fail at every measure.
    if ! sizes=$(trap - ERR; read_changing_folder "$projects" nice du -h -d1 "$projects"); then
        mark=" (incomplete)"
    fi
    total=$(size_of "$sizes" "$projects")
    part_line "  $bot/projects: $total$mark"
    for checkout in "$projects"/* "$projects"/.[!.]* "$projects"/..?*; do
        # A checkout has a .git folder or file. Anything else is in the folder's size alone, and so is a link.
        [ -d "$checkout" ] && [ ! -L "$checkout" ] && [ -e "$checkout/.git" ] || continue
        name=$(shown_name "${checkout##*/}")
        moved=$(trap - ERR; head_moved "$checkout") || moved=""
        case "$moved" in
            "")
                count=$((count + 1))
                [ "$count" -gt "$SHOWN" ] || unknown="${unknown:+$unknown, }$name"
                ;;
            none)   # listed first
                rows="$rows"$'0\t'"    $name: $(size_of "$sizes" "$checkout"), no entry left in its HEAD log$NL"
                ;;
            *)
                days=$(( (now - 10#$moved) / 86400 ))
                [ "$days" -lt "$OLD_AFTER_DAYS" ] \
                    || rows="$rows$moved"$'\t'"    $name: $(size_of "$sizes" "$checkout"), HEAD unmoved for $days days$NL"
                ;;
        esac
    done
    if [ -n "$rows" ]; then
        listed=$(printf '%s' "$rows" | LC_ALL=C sort -n | LC_ALL=C awk -v shown="$SHOWN" '
            NR <= shown { sub(/^[0-9]+\t/, ""); print }
            END { if (NR > shown) printf "    and %d more, %d in all\n", NR - shown, NR }')
        part_line "$listed"
    fi
    if [ "$count" -gt 0 ]; then
        [ "$count" -le "$SHOWN" ] || unknown="$unknown and $((count - SHOWN)) more, $count in all"
        part_line "    no HEAD log that says when HEAD last moved, so age unknown: $unknown"
    fi
}

# Measure once a week, and in between give what was measured, with its day. A run for one fleet (by hand) measures
# that fleet anew and leaves the kept file alone.
NOW=$(date +%s)
DAY=$(date +%Y-%m-%d)
KEPT_AT="" KEPT_DAY=""
if [ -z "$FLEET" ] && [ -f "$KEPT" ] && [ -r "$KEPT" ]; then
    { IFS=' ' read -r KEPT_AT KEPT_DAY && PART=$(cat); } <"$KEPT" || true
fi
case "$KEPT_AT" in *[!0-9]*|?????????????*) KEPT_AT="" ;; esac
if [ -n "$KEPT_AT" ] && [ "$KEPT_AT" -le "$NOW" ] && [ $((NOW - 10#$KEPT_AT)) -lt "$MEASURE_AFTER" ]; then
    DAY="$KEPT_DAY"
else
    PART=""
    for bots_dir in ${BOTS_DIRS[@]+"${BOTS_DIRS[@]}"}; do
        for bot_dir in "$bots_dir"/*/; do
            [ -d "$bot_dir" ] && [ -x "$bot_dir" ] || continue
            measure_projects "$(basename "$bot_dir")" "${bot_dir}projects" "$NOW"
        done
    done
    if [ -z "$FLEET" ]; then
        # Whole or not at all, also on a full disk.
        if ! { [ ! -d "$KEPT" ] && (printf '%s %s\n%s' "$NOW" "$DAY" "$PART") >"$KEPT.new" \
                && mv -f "$KEPT.new" "$KEPT"; } 2>/dev/null; then
            rm -f "$KEPT.new" || true      # a folder can have the name: the report still comes
            KEPT_LOST=1
        fi
    fi
fi
if [ -n "$PART" ]; then
    log_line "$TS PROJECTS, measured $DAY. Listed: checkouts whose HEAD has not moved for $OLD_AFTER_DAYS days or more, oldest first. The age is when HEAD last moved there, not when somebody last worked in it. Before one is removed, look there for work that is not committed or not pushed."
    log_line "${PART%$NL}"
fi

finish
