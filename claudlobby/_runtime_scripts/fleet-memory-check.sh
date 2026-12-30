#!/bin/bash
# fleet-memory-check.sh — Monitor per-bot RSS memory usage for the fleet.
#
# Sums RSS of all Claude + Node/MCP processes visible to this user,
# compares against available system RAM, and fires a Telegram alert via
# tg-post.sh when usage exceeds the threshold (default 80%).
#
# Usage:
#   fleet-memory-check.sh [--threshold N] [--fleet <name>]
#   fleet-memory-check.sh --threshold 85
#   fleet-memory-check.sh --fleet my-fleet
#
# Reads from environment:
#   CLAUDLOBBY_ROOT         — repo root (default: ~/claudlobby)
#   TELEGRAM_GROUP_CHAT_ID  — chat ID for Telegram alerts
#   TELEGRAM_STATE_DIR      — dir containing .env with TELEGRAM_BOT_TOKEN
#                             (default: ~/.claude/channels/telegram)
#
# Exits 0 on OK and on alert — monitoring scripts must never abort fleet operations.
# Output goes to $CLAUDLOBBY_ROOT/state/logs/fleet-memory-check.log and stdout.
# The alert goes out before the first line is written, and a log that cannot be
# written does not end the run. The script then exits 1.
set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_COMMON_NO_SCRATCH=1   # its alert has to go out from a full disk too
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"
install_error_trap ""

# --- Defaults -----------------------------------------------------------------

THRESHOLD=80
FLEET_NAME=""

while [ $# -gt 0 ]; do
    case "$1" in
        --threshold) THRESHOLD="$2"; shift 2 ;;
        --fleet)     FLEET_NAME="$2"; shift 2 ;;
        -h|--help)
            show_help
            exit 0
            ;;
        *)
            echo "fleet-memory-check: unknown arg: $1" >&2
            exit 2
            ;;
    esac
done

LOG="$CLAUDLOBBY_ROOT/state/logs/fleet-memory-check.log"
setup_log_dir "$LOG" || true      # log_line then says that it could not write
TS=$(ts_iso)

# One line to stdout and to the log. On a full disk the log loses the line, and the run goes on.
LOG_LOST=""
log_line() {
    printf '%s\n' "$1" | tee -a "$LOG" || LOG_LOST=1
}

# The end of the run. Only a line that the log lost fails the job.
finish() {
    [ -n "$LOG_LOST" ] || exit 0
    emit_script_error "" "fleet-memory-check.sh" 1 "could not write $LOG" >/dev/null || true
    exit 1
}

# --- Available RAM (MB) -------------------------------------------------------
# /proc/meminfo is Linux-only; fall back to `vm_stat` on macOS.

# avail_ram_mb moved to lib-common.sh (the plane host probe reads the same
# figure — one definition). total_ram_mb stays local: only this script needs it.

total_ram_mb() {
    if [ -f /proc/meminfo ]; then
        awk '/^MemTotal:/ { printf "%d", $2/1024 }' /proc/meminfo
    else
        # `|| echo sysctl` is the not-sourced degradation, never a resolution rung
        "$(sysctl_bin 2>/dev/null || echo sysctl)" -n hw.memsize 2>/dev/null | awk '{ printf "%d", $1/1048576 }'
    fi
}

AVAIL_MB=$(avail_ram_mb)
TOTAL_MB=$(total_ram_mb)

if [ -z "$AVAIL_MB" ] || [ "$AVAIL_MB" -eq 0 ]; then
    log_line "$TS ERROR — could not determine available RAM"
    finish
fi

# --- Fleet RSS (MB) -----------------------------------------------------------
# Sum RSS of Claude Code (node) + MCP server (node) processes owned by this
# user.  We match on patterns that capture:
#   - claude itself (node process running @anthropic-ai/claude-code)
#   - MCP servers (node processes forked by claude)
# ps aux columns: USER PID %CPU %MEM VSZ RSS TTY STAT START TIME COMMAND

fleet_rss_mb() {
    ps aux 2>/dev/null \
      | awk -v user="$(id -un)" '
          $1 == user && ($0 ~ /claude|node.*mcp|python.*mcp|uvx/) {
              rss += $6
          }
          END { printf "%d", rss/1024 }'
}

# Per-bot breakdown via tmux session names (best-effort). Fleet-scoped when a
# fleet is set; the host job runs fleet-less and reports every fleet's bots.
per_bot_summary() {
    local bot_roots=() _d
    if [ -n "$FLEET_NAME" ]; then
        bot_roots=("$(resolve_bots_dir "$FLEET_NAME")")
    else
        # while-read, not mapfile: macOS ships bash 3.2.
        while IFS= read -r _d; do bot_roots+=("$_d"); done < <(host_bots_dirs)
    fi
    [ "${#bot_roots[@]}" -gt 0 ] || return 0
    local bot_root
    for bot_root in "${bot_roots[@]}"; do
    [ -d "$bot_root" ] || continue

    echo "  Per-bot RSS estimates (by session PPID chain, approximate):"
    for bot_dir in "$bot_root"/*/; do
        [ -d "$bot_dir" ] || continue
        local bot_name
        bot_name=$(basename "$bot_dir")
        # Each bot runs its own tmux server — resolve its socket from its dir
        # (tolerant: a bad/un-regenerated bot is skipped, not fatal to the sweep).
        local bot_socket
        bot_socket=$(tmux_socket_for_bot "$bot_dir" 2>/dev/null || true)
        # Find the tmux pane PID for this session, then sum child tree RSS
        local pane_pid rss_kb=0
        pane_pid=$(trap - ERR; bot_tmux "$bot_socket" list-panes -t "$bot_name" -F '#{pane_pid}' 2>/dev/null | head -1) || true
        if [ -n "$pane_pid" ]; then
            # Sum the pane process and its direct children (portable helper; the
            # GNU-only `ps --ppid` this replaces silently reported 0 on macOS).
            rss_kb=$(proc_rss_kb "$pane_pid") || true
        fi
        local rss_mb
        rss_mb=$(( (rss_kb + 512) / 1024 ))
        printf '    %-20s %4d MB' "$bot_name" "$rss_mb"
        if check_tmux_session "$bot_name" "$bot_socket" 2>/dev/null; then
            printf ' [running]'
        else
            printf ' [stopped]'
        fi
        echo
    done
    done
}

FLEET_RSS_MB=$(fleet_rss_mb)

# Alert when available RAM drops below the reserve floor.
# Threshold=80 means "alert when less than 20% of total RAM remains available."
# This avoids the >100% nonsense that fleet_rss/avail produces when RSS > avail.
RESERVE_PCT=$(( 100 - THRESHOLD ))
RESERVE_MB=$(( TOTAL_MB * RESERVE_PCT / 100 ))

if [ "$TOTAL_MB" -gt 0 ]; then
    AVAIL_PCT=$(( AVAIL_MB * 100 / TOTAL_MB ))
else
    AVAIL_PCT=0
fi

# --- Alert --------------------------------------------------------------------
# Before the report: it needs no room on the disk, and the report's lines do.

ALERT_MSG=""
if [ "$AVAIL_MB" -lt "$RESERVE_MB" ]; then
    # Name the door — with its direction. Under the 60s keepalive a
    # `systemctl --user stop` cannot free RAM: restart_bot_service has no
    # deliberately-stopped check, so a stopped bot is walked back up within
    # a minute and the cold boot briefly spikes above the steady state it
    # replaced. Spin-down is the durable lever precisely because
    # de-enrolment is the one thing keepalive cannot walk back; #828 keeps
    # the result visible as unsupervised-down in reconcile-fleet. Kept
    # tight, ordered action → do-not warning → rationale: this string also
    # reaches the manager pane and Telegram, and the 5am phone skimmer
    # stops reading early.
    ALERT_MSG="available RAM ${AVAIL_MB} MB (${AVAIL_PCT}% of total) on $(hostname) is below reserve floor ${RESERVE_MB} MB (${RESERVE_PCT}%). Fleet RSS ${FLEET_RSS_MB} MB. To free RAM: check for uncommitted WIP, then stop an idle bot — claudlobby --root <root> --fleet <fleet> bot stop <bot-id>. Do NOT use systemctl --user stop: keepalive restarts it within 60s and it frees nothing. De-enrolment is what keepalive cannot walk back; reconcile shows it as unsupervised-down."
    # Shared signal path (fleet event + manager tmux nudge + Telegram):
    # delivery works fleet-less (host job) via the cross-fleet fallback.
    emit_failure_alert "$(resolve_bots_dir "$FLEET_NAME")" "memory_high" "$ALERT_MSG"
fi

# --- Report -------------------------------------------------------------------

SUMMARY="fleet RSS ${FLEET_RSS_MB} MB, avail ${AVAIL_MB} MB (${AVAIL_PCT}% of ${TOTAL_MB} MB), reserve floor ${RESERVE_MB} MB (${RESERVE_PCT}%)"

log_line "$TS $SUMMARY"
# Best effort. `trap - ERR`: bash 3.2 can fire the inherited trap inside the substitution.
BOTS=$(trap - ERR; per_bot_summary) || true
[ -z "$BOTS" ] || log_line "$BOTS"
if [ -n "$ALERT_MSG" ]; then
    log_line "$TS ALERT — $ALERT_MSG"
else
    log_line "$TS OK — fleet RAM usage within threshold"
fi

finish
