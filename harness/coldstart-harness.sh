#!/bin/bash
# Cold-start simulation for an isolated account (documentation/validating-cold-start.md).
#   coldstart-harness.sh prepare [--ref REF] [--dir DIR]
#   coldstart-harness.sh status
#   coldstart-harness.sh reap [--keep-tree] [--dry-run]
#   coldstart-harness.sh transcript
#
# This is the existing native supervisor boundary. Python owns the export,
# snapshot, comparison and transcript lookup. Run only on a disposable account:
# unrelated activity after the snapshot can also appear in the removal list,
# and restoration can overwrite later edits to the captured host units.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLAUDLOBBY_SRC="$(cd "$SCRIPT_DIR/.." && pwd)"
_OS="$(uname)"
if [ "$_OS" = "Darwin" ]; then
    UNIT_DIR="$HOME/Library/LaunchAgents"
else
    UNIT_DIR="$HOME/.config/systemd/user"
fi

die() { printf 'coldstart: %s\n' "$*" >&2; exit 1; }
say() { printf 'coldstart: %s\n' "$*"; }

snap_launch_units() {
    if [ "$_OS" = "Darwin" ]; then
        launchctl list | awk 'NR>1 {print $3}' | sort -u
    else
        systemctl --user list-unit-files --no-legend --no-pager \
            | awk '{print $1}' | sort -u
    fi
}

tmux_socket_dir() {
    local uid
    uid="$(id -u)" || return 1
    if [ -d "/private/tmp/tmux-$uid" ]; then
        printf '/private/tmp/tmux-%s' "$uid"
    else
        printf '/tmp/tmux-%s' "$uid"
    fi
}

instrument() {
    python3 -B "$SCRIPT_DIR/coldstart_harness.py" "$CLAUDLOBBY_SRC" "$UNIT_DIR" "$@"
}

with_inventory() {
    local command="$1" sockets labels
    shift
    sockets="$(tmux_socket_dir)" || return 1
    # A failed producer must stop before the consumer can publish any state.
    labels="$(snap_launch_units)" || { echo "coldstart: supervisor inventory failed" >&2; return 1; }
    instrument "$command" "$sockets" "$@" <<< "$labels"
}

stop_socket() {
    local socket="$1" binary="${TMUX_BIN:-tmux}" candidate
    if [ -z "${TMUX_BIN:-}" ] && ! command -v tmux >/dev/null 2>&1; then
        for candidate in /usr/bin/tmux /usr/local/bin/tmux /opt/homebrew/bin/tmux; do
            [ -x "$candidate" ] && { binary="$candidate"; break; }
        done
    fi
    "$binary" -L "$socket" kill-server 2>/dev/null || true
    rm -f "/tmp/tmux-$(id -u)/$socket" "/private/tmp/tmux-$(id -u)/$socket" 2>/dev/null || true
}

stop_unit() {
    local unit="$1" labels label
    if [ "$_OS" = "Darwin" ]; then
        launchctl bootout "gui/$(id -u)/$unit" || return 1
        labels="$(snap_launch_units)" || return 1
        while IFS= read -r label; do
            if [ "$label" = "$unit" ]; then
                echo "coldstart: still loaded: $unit" >&2
                return 1
            fi
        done <<< "$labels"
    else
        systemctl --user disable --now "$unit" || return 1
    fi
}

cmd_reap() {
    local keep_tree=0 dry=0 pfx="" plan row item
    while [ $# -gt 0 ]; do
        case "$1" in
            --keep-tree) keep_tree=1 ;;
            --dry-run)   dry=1; pfx="[dry-run] " ;;
            *) die "unknown option: $1" ;;
        esac
        shift
    done

    # Read the entire plan successfully before acting. Each row is a fixed
    # operation and one literal value. No run state is sourced as shell code.
    plan="$(with_inventory plan)" || return 1
    while IFS= read -r row; do
        item="${row#* }"
        case "${row%% *}" in
            "") continue ;;
            unit)
                say "${pfx}bootout unit: $item"
                [ "$dry" -eq 1 ] || stop_unit "$item" || return 1 ;;
            file)
                say "${pfx}remove unit file: $item"
                [ "$dry" -eq 1 ] || rm -f "$UNIT_DIR/$item" ;;
            socket)
                say "${pfx}kill tmux server: $item"
                [ "$dry" -eq 1 ] || stop_socket "$item" ;;
            pids)
                if [ "$dry" -eq 1 ]; then
                    say "${pfx}kill processes referencing the tree: $item"
                fi ;;
            tree)
                [ "$keep_tree" -eq 1 ] && continue
                say "${pfx}remove tree: $item" ;;
            *) die "unknown removal" ;;
        esac
    done <<< "$plan"

    [ "$dry" -eq 1 ] && return 0
    instrument stop-processes || return 1
    # Put back changed/deleted pre-existing files before the daemon rereads them.
    instrument restore || return 1
    if [ "$_OS" != "Darwin" ]; then
        systemctl --user daemon-reload || return 1
    fi
    if [ "$keep_tree" -eq 0 ]; then
        instrument remove-tree || return 1
        with_inventory complete || return 1
    fi
    say "reap complete — verify with: $SCRIPT_DIR/coldstart-harness.sh status"
}

with_run_lock() (
    # The parent subshell holds the open file description across inventory,
    # Python helpers and native operations. Exit releases it even on failure.
    local command="$1" state
    shift
    state="$(instrument state-dir "$command")" || return 1
    exec 9< "$state"
    instrument lock || return 1
    if [ "$command" = prepare ]; then
        with_inventory prepare "$@"
    else
        cmd_reap "$@"
    fi
)

main() {
    [ $# -ge 1 ] || die "usage: coldstart-harness.sh {prepare|status|reap|transcript} [options]"
    local cmd="$1"; shift
    case "$cmd" in
        prepare|reap)   with_run_lock "$cmd" "$@" ;;
        status)         with_inventory status "$@" ;;
        transcript)     instrument transcript ;;
        *)              die "unknown command: $cmd" ;;
    esac
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
fi
