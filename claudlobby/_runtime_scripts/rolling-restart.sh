#!/usr/bin/env bash
# rolling-restart.sh — restart a fleet's bots ONE AT A TIME, gated per bot on a
# FRESH Telegram BRIDGE_READY before moving to the next (#689).
#
# WHY: restarting many authenticated bots in quick succession starves Telegram
# channel init past its readiness ceiling on every bot, and a failed bring-up
# never retries (#688) — so the whole fleet lands inbound-dead while looking
# healthy (sessions up, units green, reconcile clean, outbound fine). That was
# the 2026-07-23 fleet-wide outage: a 17-bot mass restart → 17× BRIDGE_MISSING.
# The safe recovery is serial + gated; this codifies the manual procedure that
# healed it.
#
# Check Claude setup and trust across every selected team before restarting
# anyone, even with --continue-on-fail. Then, one at a time, use the canonical
# `bot restart` (handoff, exact native restart, fresh bridge/session readiness
# proof). Stop by default on the first bot that never comes ready.
#
# Usage:
#   rolling-restart.sh <fleet> [options]
#   rolling-restart.sh --all    [options]      # every fleet on the host, serially
# Options:
#   --skip-healthy       skip bots whose Telegram bridge is already up (turns this
#                        into a fleet-wide "make it so" after a partial outage)
#   --workers-only       exclude managers (MANAGER_TMUX == BOT_ID)
#   --managers-only      restart only managers (MANAGER_TMUX == BOT_ID); a
#                        coordinator is restarted too — one inert extra bot,
#                        not worked around. Mutually exclusive with
#                        --workers-only (that pair would skip every bot).
#   --ceiling <seconds>  per-bot BRIDGE_READY wait ceiling. Default: DERIVED
#                        per bot from its own composed RC_READY_TIMEOUT_S plus
#                        120s (210s on a stock boot policy) -- see
#                        rr_bot_ceiling. Passing this overrides the derivation
#                        for every bot in the run.
#   --continue-on-fail   alert + keep going past a stalled bot (default: hard-stop)
#
# Exits non-zero if any bot failed its gate (unless --continue-on-fail and only
# gate timeouts occurred, which still exits non-zero to flag the fleet).
set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"

# --- argument parse ----------------------------------------------------------
FLEET=""
ALL=0
SKIP_HEALTHY=0
WORKERS_ONLY=0
MANAGERS_ONLY=0
CONTINUE_ON_FAIL=0
CEILING=180
CEILING_SET=0      # 1 once --ceiling is given: the operator override wins

rr_parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --all)             ALL=1; shift ;;
            --skip-healthy)    SKIP_HEALTHY=1; shift ;;
            --workers-only)    WORKERS_ONLY=1; shift ;;
            --managers-only)   MANAGERS_ONLY=1; shift ;;
            --continue-on-fail) CONTINUE_ON_FAIL=1; shift ;;
            --ceiling)         CEILING="${2:?--ceiling needs a value}"; CEILING_SET=1; shift 2 ;;
            -h|--help)         sed -n '2,37p' "$LIB_DIR/rolling-restart.sh"; exit 0 ;;
            --*)               echo "rolling-restart: unknown option: $1" >&2; exit 2 ;;
            *)                 FLEET="$1"; shift ;;
        esac
    done
    case "$CEILING" in ''|*[!0-9]*) echo "rolling-restart: --ceiling must be an integer" >&2; exit 2 ;; esac
    if [ "$CEILING" -le 0 ]; then
        echo "rolling-restart: --ceiling must be positive" >&2; exit 2
    fi
    if [ "$WORKERS_ONLY" -eq 1 ] && [ "$MANAGERS_ONLY" -eq 1 ]; then
        echo "rolling-restart: --workers-only and --managers-only are mutually exclusive (it would skip every bot)" >&2
        exit 2
    fi
}

# Use the same verified publication as keepalive, including its team roots.
# Never select a bot or its alert recipient from a pending fleet.yaml.
rr_roster() {
    python3 -I -B -S - "$LIB_DIR/../standalone" "$CLAUDLOBBY_ROOT" "${CLAUDLOBBY_CLI:-}" "$1" <<'PYTHON'
from pathlib import Path
import os
import sys

_, modules, root, cli, fleet = sys.argv
sys.path.insert(0, modules)
from installation import _command_lock, _committed_snapshot, read_installation, sweep_roster

try:
    host = read_installation(Path(cli).parent.parent)
    if str(host.cli) != cli or str(host.data_root) != root:
        raise ValueError()
    fd = _command_lock(host)
    try:
        roster = sweep_roster(host, _committed_snapshot(host))
    finally:
        os.close(fd)
    print(roster.generation)
    for team in ([fleet] if fleet else roster.teams):
        folder, bots = roster.teams[team]
        if any(char in str(folder) for char in "\t\r\n"):
            raise ValueError()
        if bots:
            print(team, folder / "runtime/bots", " ".join(bots), sep="\t")
except (OSError, KeyError, ValueError):
    sys.exit(1)
PYTHON
}

rr_current() {
    # shellcheck source=cli-context.sh
    . "$LIB_DIR/cli-context.sh"
    CLAUDLOBBY_NATIVE_PYTHON="$(command -v python3)" _claudlobby_sweep_current
}

# rr_bot_ceiling <bot_dir>
# The per-bot BRIDGE_READY budget, in seconds.
#
# F4 coupling: bot.conf is the carrier for the launcher's own readiness
# ceiling (RC_READY_TIMEOUT_S, composed from host.boot.mcp_timeout_ms), and
# start-bot.sh writes BRIDGE_READY only AFTER that readiness poll finishes.
# A driver ceiling SHORTER than the launcher's therefore gives up on a bot
# that is merely slow and healthy -- it halts the roll and fires a
# rolling_restart_stalled FLEET ALERT for a bot that comes ready seconds
# later. The old fixed 180 was already inside that band (the composed
# ceiling is 200 at this tip) and the band widens with every raise of
# host.boot.mcp_timeout_ms. Deriving from the bot's own composed value moves
# this driver automatically when that policy moves.
#
# The +120 margin covers what happens between the restart instant (when this
# window starts) and the launcher's poll: spin-up, the tmux session spawn, and
# the poller's own settle after the poll returns. No handoff runs in it: bot
# restart takes its native checkpoint before the window starts.
# --ceiling still wins: an operator who names a number means it.
rr_bot_ceiling() {
    local bot_dir="$1" rc_s
    if [ "$CEILING_SET" -eq 1 ]; then
        printf '%s' "$CEILING"
        return 0
    fi
    rc_s="$(bot_conf_get "$bot_dir" RC_READY_TIMEOUT_S 90)"
    case "$rc_s" in ''|*[!0-9]*) rc_s=90 ;; esac
    # 10# forces base 10. The digits guard above admits a ZERO-PADDED value,
    # and bare $(( 090 )) is read as OCTAL: "value too great for base",
    # rc 1, nothing on stdout. rr_process_fleet runs under a caller that
    # suspends errexit, so that failure would be SILENT -- ceiling lands
    # empty, the gate falls back to wait_bridge_ready's own 180 (the
    # too-short budget this function exists to replace) and the alert reads
    # "no BRIDGE_READY within s".
    printf '%s' "$((10#$rc_s + 120))"
}

# Reapply exclusions within the same published membership before each stop.
rr_eligible() {
    local bot_dir="$1" bot_id="${1##*/}" alone skip
    [ -d "$bot_dir" ] || return 2
    if [ "$WORKERS_ONLY" -eq 1 ] && bot_is_manager "$bot_dir"; then
        skip=manager
    elif [ "$MANAGERS_ONLY" -eq 1 ] && ! bot_is_manager "$bot_dir"; then
        skip=worker
    elif ! svc_is_registered "$bot_dir"; then
        skip=de-enrolled
    elif bot_is_stopping "$bot_dir"; then
        skip=stopping
    elif alone="$(bot_left_alone "$bot_dir" || true)"; [ -n "$alone" ]; then
        skip="left alone until $alone"
    elif [ "$SKIP_HEALTHY" -eq 1 ] && [ "$(bridge_state "$bot_dir" 2>/dev/null || true)" = up ]; then
        skip="bridge already up"
    else
        return 0
    fi
    echo "$(ts_iso) SKIP ($skip): $bot_id" >> "$LOG"
    SKIPPED=$((SKIPPED + 1))
    return 1
}

rr_check_startup() {
    local levels
    levels="$(FLEET_ROOT="${1%/runtime/bots/*}" env_tier_present_files "$1" "$2")" || return 1
    python3 -I -B -S "$LIB_DIR/../first_use.py" "$1" <<< "$levels"
}

# Keep only the original candidates in order, across all requested fleets.
rr_process_fleet() {
    local selected=() fleet bots_dir bot_dir bot_id ceiling ceiling_desc auth_note why alone i
    if [ "$CEILING_SET" -eq 1 ]; then
        ceiling_desc="${CEILING}s (--ceiling)"
    else
        ceiling_desc="per-bot RC_READY_TIMEOUT_S+120"
    fi
    local roster members ids _published_alert_members _sweep_publication
    local -x CLAUDLOBBY_SWEEP_GENERATION
    unset _sweep_publication
    if ! roster="$(trap - ERR; rr_roster "$1" 2>/dev/null)" || [[ "$roster" != *$'\n'* ]]; then
        echo "rolling-restart: cannot verify a nonempty published roster. Check the installation and team name." >&2
        return 1
    fi
    CLAUDLOBBY_SWEEP_GENERATION="${roster%%$'\n'*}"
    rr_current || return 1
    while IFS=$'\t' read -r fleet bots_dir members; do
        IFS=' ' read -r -a ids <<< "$members"
        _published_alert_members="${members// /$'\n'}"
        echo "$(ts_iso) FLEET $fleet — rolling restart (ceiling $ceiling_desc, skip_healthy=$SKIP_HEALTHY workers_only=$WORKERS_ONLY managers_only=$MANAGERS_ONLY)" >> "$LOG"
        for bot_id in "${ids[@]}"; do
            bot_dir="$bots_dir/$bot_id"
            rr_eligible "$bot_dir" || { [ "$?" -eq 1 ] && continue; return 1; }
            if ! why="$(trap - ERR; rr_check_startup "$bot_dir" "$fleet" 2>/dev/null)"; then
                bot_id="${bot_dir##*/}"
                why="rolling-restart[$fleet]: ${why:-Could not check Claude setup and trust for $bot_id.} No bots restarted."
                printf '%s\n' "$why" >&2
                printf '%s HALT: %s\n' "$(ts_iso)" "$why" >> "$LOG"
                emit_failure_alert "$bots_dir" "rolling_restart_stalled" "$why" "$bot_id" || true
                FAILED=$((FAILED + 1))
                return 1
            fi
            selected+=("$fleet" "$bot_dir" "$_published_alert_members")
        done
    done <<< "${roster#*$'\n'}"

    for ((i=0; i<${#selected[@]}; i+=3)); do
        fleet="${selected[i]}"
        bot_dir="${selected[i+1]}"
        bots_dir="${bot_dir%/*}"
        _published_alert_members="${selected[i+2]}"
        rr_current || return 1
        rr_eligible "$bot_dir" || { [ "$?" -eq 1 ] && continue; return 1; }
        bot_id="${bot_dir##*/}"
        echo "$(ts_iso) RESTART: $bot_id" >> "$LOG"
        ceiling="$(rr_bot_ceiling "$bot_dir")"
        # The restart records its cause, rolling, in bot_session_started.
        if CLAUDLOBBY_START_CAUSE=rolling claudlobby_cli --root "$CLAUDLOBBY_ROOT" --fleet "$fleet" \
                bot restart "$bot_id" --ceiling "$ceiling" --json >> "$LOG" 2>&1; then
            echo "$(ts_iso) READY: $bot_id" >> "$LOG"; RESTARTED=$((RESTARTED + 1))
        elif bot_is_stopping "$bot_dir"; then # the stop came while it waited to restart
            echo "$(ts_iso) SKIP (stopping): $bot_id" >> "$LOG"; SKIPPED=$((SKIPPED + 1))
        elif alone="$(bot_left_alone "$bot_dir" || true)"; [ -n "$alone" ]; then # and so did the note
            echo "$(ts_iso) SKIP (left alone until $alone): $bot_id" >> "$LOG"; SKIPPED=$((SKIPPED + 1))
        else
            # A failed canonical restart may be native or readiness failure.
            # Preserve the cache diagnostic for a bridge that cannot come up:
            # an armed host-global cache is re-read on every bounce, so another
            # keepalive retry cannot heal it. Read this bot's config directory.
            auth_note="$(mcp_auth_cache_note "$bot_dir" 2>/dev/null || true)"
            why="restart or readiness proof failed (bridge ceiling ${ceiling}s)"
            # The alert is a Telegram-bound one-liner, so it carries the
            # signature and the address of the detail, never the detail. An
            # UNDETERMINED cache gets its own wording rather than the armed
            # claim or silence: a note the helper could not read is not a bot
            # whose cache is clear.
            case "$auth_note" in
                AUTH_CACHE_ARMED*)
                    echo "$(ts_iso) $auth_note" >> "$LOG"
                    why="$why — host-global MCP auth cache is ARMED, so a restart re-reads it and skips the poller again; keepalive cannot heal this. Detail + remedy: $LOG"
                    ;;
                AUTH_CACHE_UNKNOWN*)
                    echo "$(ts_iso) $auth_note" >> "$LOG"
                    why="$why — the host-global MCP auth cache could NOT be read, so an armed cache is not ruled out. Detail: $LOG"
                    ;;
            esac
            if ! rr_fail "$fleet" "$bot_id" "$bots_dir" "$why"; then
                echo "$(ts_iso) HALT: hard-stop after a stalled bot in '$fleet' ($RESTARTED ok, $SKIPPED skipped, $FAILED failed)" >> "$LOG"
                echo "rolling-restart: HALTED in '$fleet' — $FAILED bot(s) failed the bridge gate (see $LOG)" >&2
                return 1
            fi
        fi
    done
    return 0
}

# Record a failed bot: log + loud fleet alert. Returns 1 (hard-stop) unless
# --continue-on-fail, then 0 (keep rolling) — but FAILED is set either way, so
# the run still exits non-zero.
rr_fail() {
    local fleet="$1" bot_id="$2" bots_dir="$3" why="$4"
    echo "$(ts_iso) FAILED: $bot_id — $why" >> "$LOG"
    emit_failure_alert "$bots_dir" "rolling_restart_stalled" \
        "rolling-restart[$fleet]: $bot_id $why — halted before the rest of the fleet" "$bot_id" || true
    FAILED=$((FAILED + 1))
    [ "$CONTINUE_ON_FAIL" -eq 1 ]
}

rr_main() {
    rr_parse_args "$@"

    LOG_DIR="${CLAUDLOBBY_ROOT}/state"
    mkdir -p "$LOG_DIR"
    LOG="$LOG_DIR/rolling-restart.log"
    install_error_trap ""

    RESTARTED=0; SKIPPED=0; FAILED=0

    if [ "$ALL" -eq 1 ]; then
        FLEET=""
    elif [ -z "$FLEET" ]; then
        echo "rolling-restart: give a <fleet> or --all" >&2; exit 2
    fi
    rr_process_fleet "$FLEET" || exit 1

    echo "$(ts_iso) DONE: $RESTARTED restarted, $SKIPPED skipped, $FAILED failed" >> "$LOG"
    if [ "$FAILED" -gt 0 ]; then
        echo "rolling-restart: completed with $FAILED failure(s) (see $LOG)" >&2
        exit 1
    fi
    exit 0
}

# Source-guard: `. rolling-restart.sh` in a test defines the functions without
# running main (mirrors how the file-op tests source the migration tool).
if [ "${BASH_SOURCE[0]}" = "${0}" ]; then
    rr_main "$@"
fi
