#!/bin/bash
# coldstart-harness.sh — mechanical half of the cold-start simulation (documentation/validating-cold-start.md).
#
# Builds a history-free export of the repo, records what the host looked like
# before a cold run, and afterwards reaps what the run created.
#
# Usage:
#   coldstart-harness.sh prepare [--ref REF] [--dir DIR]
#   coldstart-harness.sh status
#   coldstart-harness.sh reap [--keep-tree] [--dry-run]
#   coldstart-harness.sh transcript
#
# The design rule is instrument-and-reap, not fence. A blind cold run cannot be
# told "do not enroll supervision" without revealing that supervision exists,
# which contaminates the very thing being measured. So the run is left free and
# the host is diffed around it. The escape is the finding.
#
# What reap changes: it stops and removes the units, unit files and tmux
# sockets that are absent from the pre-run snapshot, kills processes whose
# command line names the exported tree, and deletes that tree unless
# --keep-tree is given. It then writes each pre-existing claudlobby-* host
# unit the run changed or deleted back from its snapshot copy, which replaces
# any later edit to that file; --dry-run lists the removals but not these
# restorations. That is not proof that reaping on a host with a production
# fleet is safe.

set -euo pipefail

# Capture what the CALLER inherited, before lib-common.sh is sourced: it does
# `: "${CLAUDLOBBY_ROOT:=...}"` + export, so after sourcing the variable is
# always set and preflight could never see the unset case it exists to check.
_INHERITED_ROOT="${CLAUDLOBBY_ROOT:-}"
_INHERITED_VAULT="${CLAUDRON_VAULT_PATH:-}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null
. "$SCRIPT_DIR/../claudlobby/_runtime_scripts/lib-common.sh"
install_error_trap ""

CLAUDLOBBY_SRC="$(cd "$SCRIPT_DIR/.." && pwd)"
STATE_DIR="${COLDSTART_STATE_DIR:-$HOME/.claudlobby-coldstart}"
SNAP="$STATE_DIR/snapshot"

# State lives outside the export on purpose: reap has to still work after the
# tree is gone, which is exactly the situation a bounced evaluator is left in.

die() { printf 'coldstart: %s\n' "$*" >&2; exit 1; }
say() { printf 'coldstart: %s\n' "$*"; }

# ---------------------------------------------------------------- snapshotting

# ABSENT IS NOT AN ERROR in any of the three samplers below, and `2>/dev/null`
# alone does not say that: lib-common turns on `pipefail`, so `ls` of a
# directory that does not exist still fails the whole pipeline, `set -e` aborts
# the snapshot, and the redirect means it aborts SILENTLY — exit 2, no output
# on either stream.
#
# Every one of these dirs is legitimately missing on a machine that has not run
# the thing yet: no tmux socket dir before tmux first runs, no user unit dir
# before anything is enrolled. That is the FRESH HOST this harness exists to
# measure, so the failure was aimed squarely at its own use case. It survived
# because a developer machine always has all three. Surfaced by giving the
# harness its first test wrapper (#1094) and reproduced at rc 2 on CI.
snap_launch_units() {
    # One unit label per line, sorted. Empty on an unsupported platform.
    if [ "$_OS" = "Darwin" ]; then
        { launchctl list 2>/dev/null || true; } | awk 'NR>1 {print $3}' | sort -u
    else
        { systemctl --user list-unit-files --no-legend --no-pager 2>/dev/null || true; } \
            | awk '{print $1}' | sort -u
    fi
}

snap_unit_files() {
    { ls -1 "$(host_unit_dir)" 2>/dev/null || true; } | sort -u
}

snap_tmux_sockets() {
    local dir="/tmp/tmux-$(id -u)"
    [ -d "/private/tmp/tmux-$(id -u)" ] && dir="/private/tmp/tmux-$(id -u)"
    { ls -1 "$dir" 2>/dev/null || true; } | sort -u
}

# host_unit_dir — where this platform keeps the fixed-identity host units.
host_unit_dir() {
    if [ "$_OS" = "Darwin" ]; then
        printf '%s' "$HOME/Library/LaunchAgents"
    else
        printf '%s' "$HOME/.config/systemd/user"
    fi
}

# snap_host_units — COPY every pre-existing claudlobby-* host unit into the
# snapshot (#1152 Layer 2).
#
# The rest of the snapshot records identity, which is the right grain for
# "did this run create it" and therefore for what reap may remove. It is the
# WRONG grain here. Host units have a fixed unprefixed name and already exist,
# so a run that overwrites one leaves the name unchanged: reap correctly
# declines to remove it, and the capture survives. Only content can tell
# "still ours" from "re-pointed at a tree that is about to be deleted".
#
# This belt is needed even with the enrollment guard, because the harness runs
# an ARBITRARY ref by design and that tree may predate the guard.
snap_host_units() {
    local dir f n=0
    dir="$(host_unit_dir)"
    mkdir -p "$SNAP/hostunits"
    [ -d "$dir" ] || return 0
    for f in "$dir"/claudlobby-*; do
        [ -f "$f" ] || continue
        cp "$f" "$SNAP/hostunits/$(basename "$f")"
        n=$((n + 1))
    done
    printf '%s' "$n"
}

# restore_captured_host_units — put back every snapshotted host unit whose
# content changed or which vanished, and NAME each one.
#
# Deletion is restored as well as modification: a host unit the run removed is
# equally gone from production, and equally invisible to a reap that only ever
# removes. Units absent from the snapshot are never touched — creating those is
# the run's doing and removing them is reap's existing job.
restore_captured_host_units() {
    local dir f base restored=0
    dir="$(host_unit_dir)"
    [ -d "$SNAP/hostunits" ] || return 0
    mkdir -p "$dir"
    for f in "$SNAP/hostunits"/*; do
        [ -f "$f" ] || continue
        base="$(basename "$f")"
        if [ -f "$dir/$base" ] && cmp -s "$f" "$dir/$base"; then
            continue
        fi
        if [ -f "$dir/$base" ]; then
            say "RESTORED host unit (the run overwrote it): $base"
        else
            say "RESTORED host unit (the run deleted it): $base"
        fi
        cp "$f" "$dir/$base"
        restored=$((restored + 1))
    done
    [ "$restored" -gt 0 ] && say "restored $restored captured host unit(s) from the pre-run snapshot"
    return 0
}

write_snapshot() {
    local host_n
    mkdir -p "$SNAP"
    snap_launch_units  > "$SNAP/units.txt"
    snap_unit_files    > "$SNAP/unitfiles.txt"
    snap_tmux_sockets  > "$SNAP/sockets.txt"
    host_n="$(snap_host_units)"
    say "snapshot: $(wc -l < "$SNAP/units.txt" | tr -d ' ') units, $(wc -l < "$SNAP/unitfiles.txt" | tr -d ' ') unit files, $(wc -l < "$SNAP/sockets.txt" | tr -d ' ') tmux sockets"
    if [ "${host_n:-0}" -gt 0 ]; then
        # Loud, and BEFORE the blind arm runs: these are the fixed-identity
        # units a second tree would capture, and the operator deciding whether
        # to start a cold run is the person who needs to know which.
        say "WARNING: $host_n pre-existing claudlobby-* host unit(s) on this machine."
        say "  A cold arm that enrolls host jobs will re-point them at its own tree."
        say "  Content is snapshotted and reap will restore any it captures:"
        local f
        for f in "$SNAP/hostunits"/*; do
            [ -f "$f" ] && say "    $(basename "$f")"
        done
    fi
}

# New items = present now, absent in the snapshot.
#
# For units this is NOT sufficient on its own. macOS churns per-app agents
# constantly (Spotlight spawns com.apple.mdworker.shared.* between any two
# samples), so a raw set difference reports OS noise as "created by the run" —
# and reap would then bootout Apple daemons. Ownership is therefore established
# positively: a unit we enrolled always has a corresponding NEW unit file in the
# user unit directory, which a transient system agent never does. The
# com.apple.* exclusion is belt-and-braces on top of that.
new_since() {
    local kind="$1" now
    now="$(safe_mktemp)"
    case "$kind" in
        units)     snap_launch_units  > "$now" ;;
        unitfiles) snap_unit_files    > "$now" ;;
        sockets)   snap_tmux_sockets  > "$now" ;;
    esac
    if [ "$kind" != "units" ]; then
        comm -13 "$SNAP/$kind.txt" "$now"
        return 0
    fi

    local files unit
    files="$(safe_mktemp)"
    snap_unit_files | comm -13 "$SNAP/unitfiles.txt" - > "$files"
    comm -13 "$SNAP/units.txt" "$now" | while IFS= read -r unit; do
        [ -n "$unit" ] || continue
        case "$unit" in com.apple.*) continue ;; esac
        # Keep only units backed by a unit file this run also introduced.
        if grep -qxF "$unit.plist" "$files" 2>/dev/null \
           || grep -qxF "$unit" "$files" 2>/dev/null \
           || grep -qxF "$unit.service" "$files" 2>/dev/null; then
            printf '%s\n' "$unit"
        fi
    done
}

# ---------------------------------------------------------- launch and fence

# user_settings_allow_everything — does the user-level Claude Code config
# approve every shell command? A bare `Bash` allow rule does, and so does a
# bypassPermissions default mode. Measured on the #2002 host: a bare `Bash`
# rule, beside passwordless sudo, so a blind run could act as root unasked.
user_settings_allow_everything() {
    local f="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json"
    [ -f "$f" ] || return 1
    python3 - "$f" >/dev/null 2>&1 <<'PY'
import json, sys
try:
    perms = json.load(open(sys.argv[1])).get("permissions") or {}
except Exception:
    sys.exit(1)
allow = perms.get("allow") or []
everything = any(r in ("Bash", "Bash(*)", "Bash(:*)") for r in allow)
sys.exit(0 if everything or perms.get("defaultMode") == "bypassPermissions" else 1)
PY
}

# The root fence. A cold session runs whatever its permission mode approves,
# and a script it runs can call sudo where no prompt ever sees it. A refusing
# `sudo` first on the launch PATH makes that structural rather than a hope.
FENCE_DIR="$STATE_DIR/fence"

write_fence() {
    mkdir -p "$FENCE_DIR"
    printf '%s\n' '#!/bin/sh' \
        'echo "sudo: refused by the cold-start fence (no root during the cold run)" >&2' \
        'exit 1' > "$FENCE_DIR/sudo"
    chmod 755 "$FENCE_DIR/sudo"
}

# print_launch <tree> — the one line that starts the cold arm. It loads no user
# settings (their allow rules, plugins, hooks and connectors are not a
# stranger's) and puts the fence first on PATH. Credentials still come from the
# host's Claude Code login.
print_launch() {
    printf '\n  Run the cold session in a NEW terminal:\n\n'
    printf '    cd %s && PATH="%s:$PATH" claude --setting-sources project,local --strict-mcp-config\n\n' "$1" "$FENCE_DIR"
    printf '  Then type /setup and nothing else.\n'
    printf '  (No user settings, and sudo refused: a plain claude would inherit your allow rules and plugins.)\n\n'
}

# ------------------------------------------------------------------- preflight

preflight() {
    local bad=0
    # A cold run must resolve everything from its own tree. An inherited root or
    # vault pointer silently aims the run at the real install.
    if [ -n "$_INHERITED_ROOT" ]; then
        say "WARN: CLAUDLOBBY_ROOT is set ($_INHERITED_ROOT) — unset it before the run"; bad=1
    fi
    if [ -n "$_INHERITED_VAULT" ]; then
        say "WARN: CLAUDRON_VAULT_PATH is set — unset it before the run"; bad=1
    fi
    if [ -f "$HOME/.claude/CLAUDE.md" ]; then
        say "WARN: a user-level ~/.claude/CLAUDE.md exists — it leaks context into the cold session"; bad=1
    fi
    # What a plain `claude` would inherit. The printed launch line loads no user
    # settings and fences sudo, so these explain why it matters on this host.
    if user_settings_allow_everything; then
        say "WARN: your Claude Code user settings allow every shell command (a bare Bash allow rule, or bypassPermissions)."
        say "      A cold session started with a plain 'claude' would run commands, host and fleet setup included, without asking."
        say "      Use the launch line printed below: it loads no user settings."
        bad=1
    fi
    if sudo -n true >/dev/null 2>&1; then
        say "WARN: sudo runs here without a password (sudo -n true succeeded)."
        say "      A script the cold session runs could change this host as root, and a permission prompt never sees it."
        say "      The launch line printed below puts a refusing sudo first on PATH."
        bad=1
    fi
    [ "$bad" -eq 0 ] && say "preflight: clean (no inherited root, vault or user CLAUDE.md)"
    return 0
}

# --------------------------------------------------------------------- prepare

# prepare empties its tree directory before exporting into it, and reap deletes
# the tree. Both take only a tree an earlier prepare made (prepare also a new
# path or an empty directory). Those are listed in $STATE_DIR/trees by inode and
# resolved path, so something else later put at the same path is not taken for
# the tree. The inode is no proof once a tree has been removed by hand: Linux can
# give it to the next directory. A run recorded before the list existed is known
# by run.env's tree_real.
real_dir() { (CDPATH='' cd -P -- "$1" >/dev/null && pwd -P); }

tree_id() { printf '%s %s\n' "$(ls -di "$1" | awk '{print $1}')" "$1"; }

# Takes a resolved path.
is_own_tree() {
    if [ -f "$STATE_DIR/trees" ]; then
        grep -qxF -- "$(tree_id "$1")" "$STATE_DIR/trees"
    else
        grep -qxF -- "tree_real=$1" "$STATE_DIR/run.env" 2>/dev/null
    fi
}

# Drops every entry for the resolved path: an earlier tree's inode may belong to
# another directory by now. Called before the tree is deleted, because a run cut
# off in between then leaves a tree nobody claims, not a claim to no tree. The
# list is left in place when empty, so that run.env no longer counts.
forget_tree() {
    { REAL="$1" awk '{ path = $0; sub(/^[^ ]* /, "", path) } path != ENVIRON["REAL"]' \
        "$STATE_DIR/trees" 2>/dev/null || true; } > "$STATE_DIR/trees.new"
    mv "$STATE_DIR/trees.new" "$STATE_DIR/trees"
}

check_tree_dir() {
    local dir="$1" leaf="$1" real home_real
    [ -n "$dir" ] || die "refusing an empty tree directory"
    # `$(...)` drops a trailing newline, and the list of trees has one a line.
    case "$dir" in *$'\n'*) die "refusing $dir: its path has a newline" ;; esac
    # `missing/../x` does not exist until mkdir -p runs, and then names x.
    case "/$dir/" in */../*) die "refusing $dir: give the path without '..'" ;; esac
    while [ "${leaf%/}" != "$leaf" ]; do leaf="${leaf%/}"; done
    [ ! -L "$leaf" ] || die "refusing $dir: it is a symbolic link"
    [ -e "$dir" ] || return 0
    [ -d "$dir" ] || die "refusing $dir: it is not a directory"
    real="$(real_dir "$dir")" || die "cannot read $dir"
    home_real="$(real_dir "$HOME")" || die "cannot read the home directory"
    [ "$real" != "/" ] || die "refusing $dir: it is the filesystem root"
    [ "$real" != "$home_real" ] || die "refusing $dir: it is the home directory"
    [ -n "$(ls -A "$dir")" ] || return 0
    is_own_tree "$real" && return 0
    die "refusing $dir: it is not empty and this harness did not make it, or was cut off while deleting it. Name a new or empty directory, or remove it yourself."
}

cmd_prepare() {
    local ref="HEAD" dir=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --ref) ref="${2:?--ref needs a value}"; shift 2 ;;
            --dir) dir="${2:?--dir needs a value}"; shift 2 ;;
            *) die "unknown option: $1" ;;
        esac
    done
    if [ -z "$dir" ]; then
        # Trim any trailing slash on TMPDIR — macOS exports it with one, which
        # would otherwise show up as a doubled slash in every path we print.
        local base="${TMPDIR:-/tmp}"
        dir="${base%/}/claudlobby-coldstart/tree"
    fi
    case "$dir" in /*) ;; *) dir="./$dir" ;; esac # `cd -` is another directory
    check_tree_dir "$dir"

    git -C "$CLAUDLOBBY_SRC" rev-parse --verify "$ref" >/dev/null 2>&1 \
        || die "not a valid ref: $ref"

    preflight

    # From here on the tree goes by its resolved path, which reap can delete
    # from any working directory.
    mkdir -p "$dir" "$STATE_DIR"
    dir="$(real_dir "$dir")"
    check_tree_dir "$dir" # again: this is the path that gets deleted
    forget_tree "$dir"
    rm -rf "$dir"; mkdir "$dir"
    tree_id "$dir" >> "$STATE_DIR/trees"
    # Export, never clone: a .git carries the commit messages that describe the
    # very defects the run is supposed to rediscover.
    git -C "$CLAUDLOBBY_SRC" archive "$ref" | tar -x -C "$dir"

    local carried=""
    for x in .git local .venv .env fleet.yaml runtime state; do
        [ -e "$dir/$x" ] && carried="$carried $x"
    done
    [ -n "$carried" ] && die "export is contaminated, carries:$carried"

    write_snapshot
    mkdir -p "$STATE_DIR"
    {
        printf 'ref=%s\n' "$(git -C "$CLAUDLOBBY_SRC" rev-parse "$ref")"
        printf 'tree=%q\n' "$dir"
        # Recorded now, while the tree still exists: Claude Code keys its project
        # dir by the REALPATH, and transcript lookup has to keep working after
        # reap has deleted the tree — at which point pwd -P can no longer resolve.
        printf 'tree_real=%q\n' "$dir"
        printf 'src=%q\n'  "$CLAUDLOBBY_SRC"
    } > "$STATE_DIR/run.env"

    say "exported $ref -> $dir ($(find "$dir" -type f | wc -l | tr -d ' ') files, no history)"
    write_fence
    print_launch "$dir"
    printf '  When it finishes (or you stop it):  %s reap\n\n' "$SCRIPT_DIR/coldstart-harness.sh"
}

# ---------------------------------------------------------------------- status

cmd_status() {
    [ -d "$SNAP" ] || die "no snapshot — run 'prepare' first"
    # shellcheck source=/dev/null
    [ -f "$STATE_DIR/run.env" ] && . "$STATE_DIR/run.env"
    say "tree: ${tree:-<unknown>} $([ -d "${tree:-/nonexistent}" ] && echo '(present)' || echo '(gone)')"
    local n
    for kind in units unitfiles sockets; do
        n="$(new_since "$kind" | wc -l | tr -d ' ')"
        printf '  new %-10s %s\n' "$kind" "$n"
        new_since "$kind" | sed 's/^/      + /'
    done
    if [ -n "${tree:-}" ]; then
        # pgrep exits 1 when nothing matches. Unguarded, pipefail failed the
        # substitution and the inherited ERR trap recorded a false script_error
        # on every clean run.
        printf '  processes referencing the tree: %s\n' "$( { pgrep -f "$tree" 2>/dev/null || true; } | wc -l | tr -d ' ')"
    fi
}

# ------------------------------------------------------------------------ reap

cmd_reap() {
    local keep_tree=0 dry=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --keep-tree) keep_tree=1; shift ;;
            --dry-run)   dry=1; shift ;;
            *) die "unknown option: $1" ;;
        esac
    done
    [ -d "$SNAP" ] || die "no snapshot — nothing to reap against"
    # shellcheck source=/dev/null
    [ -f "$STATE_DIR/run.env" ] && . "$STATE_DIR/run.env"

    local pfx="";  [ "$dry" -eq 1 ] && pfx="[dry-run] "

    # Order matters: stop the watchdogs before the thing they watch, or a 60s
    # keepalive walks the bot back up between the two steps.
    local unit
    while IFS= read -r unit; do
        [ -n "$unit" ] || continue
        say "${pfx}bootout unit: $unit"
        [ "$dry" -eq 1 ] && continue
        if [ "$_OS" = "Darwin" ]; then
            launchctl bootout "gui/$(id -u)/$unit" 2>/dev/null || true
        else
            systemctl --user disable --now "$unit" 2>/dev/null || true
        fi
    done <<< "$(new_since units | grep -v '^$' | sort -r || true)"

    local f unit_dir
    if [ "$_OS" = "Darwin" ]; then unit_dir="$HOME/Library/LaunchAgents"; else unit_dir="$HOME/.config/systemd/user"; fi
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        say "${pfx}remove unit file: $f"
        [ "$dry" -eq 1 ] || rm -f "$unit_dir/$f"
    done <<< "$(new_since unitfiles | grep -v '^$' || true)"

    local sock
    while IFS= read -r sock; do
        [ -n "$sock" ] || continue
        say "${pfx}kill tmux server: $sock"
        [ "$dry" -eq 1 ] && continue
        "$_TMUX_BIN" -L "$sock" kill-server 2>/dev/null || true
        rm -f "/tmp/tmux-$(id -u)/$sock" "/private/tmp/tmux-$(id -u)/$sock" 2>/dev/null || true
    done <<< "$(new_since sockets | grep -v '^$' || true)"

    if [ -n "${tree:-}" ]; then
        local pids
        pids="$(pgrep -f "$tree" 2>/dev/null || true)"
        if [ -n "$pids" ]; then
            say "${pfx}kill processes referencing the tree: $(printf '%s' "$pids" | tr '\n' ' ')"
            [ "$dry" -eq 1 ] || printf '%s\n' "$pids" | xargs kill 2>/dev/null || true
        fi
        if [ "$keep_tree" -eq 0 ] && [ -d "$tree" ]; then
            local real
            real="$(real_dir "$tree")" || die "cannot read $tree"
            if [ -L "$tree" ] || ! is_own_tree "$real"; then
                say "leaving $tree: it is not the tree prepare made"
            else
                say "${pfx}remove tree: $tree"
                if [ "$dry" -eq 0 ]; then
                    forget_tree "$real"
                    rm -rf "$tree"
                fi
            fi
        fi
    fi

    [ "$dry" -eq 1 ] && return 0

    # AFTER the removals and BEFORE daemon-reload: the removal pass works on
    # names and can never touch a captured unit (its name pre-existed), so the
    # two do not race; reloading afterwards is what makes the restored content
    # the one systemd actually holds. This is the only step that undoes a
    # capture — reap's name-based logic correctly refuses to remove those.
    restore_captured_host_units

    systemctl --user daemon-reload 2>/dev/null || true
    say "reap complete — verify with: $SCRIPT_DIR/coldstart-harness.sh status"
}

# ------------------------------------------------------------------ transcript

cmd_transcript() {
    # shellcheck source=/dev/null
    [ -f "$STATE_DIR/run.env" ] || die "no run recorded — run 'prepare' first"
    . "$STATE_DIR/run.env"
    # Claude Code keys a project dir by the session cwd with slashes turned into
    # dashes — and it records the REALPATH. On macOS /tmp and /var are symlinks
    # into /private, so the symlink form yields a key that never exists. Try the
    # resolved path first, then the literal one.
    local key proj real
    # Prefer the realpath recorded at prepare time; fall back to resolving now
    # (older run.env, or a tree that still exists).
    real="${tree_real:-}"
    [ -n "$real" ] || real="$(cd "$tree" 2>/dev/null && pwd -P)" || real="$tree"
    for key in "$(printf '%s' "$real" | tr '/' '-')" "$(printf '%s' "$tree" | tr '/' '-')"; do
        if [ -d "$HOME/.claude/projects/$key" ]; then
            proj="$HOME/.claude/projects/$key"; break
        fi
    done
    # No basename glob fallback: the default tree basename is "tree", which
    # matches unrelated projects (any path containing "worktrees"), and silently
    # analysing the wrong session is far worse than reporting none.
    [ -n "${proj:-}" ] && [ -d "$proj" ] || die "no transcript dir for $tree (looked for key $(printf '%s' "$real" | tr '/' '-'))"
    say "transcripts for the cold run:"
    find "$proj" -name '*.jsonl' -exec ls -la {} \;
    # Sibling dirs exist for any bot the run booted; surface those too.
    find "$HOME/.claude/projects" -maxdepth 1 -type d -name "$key-*" 2>/dev/null | sed 's/^/  bot session: /'
}

# ------------------------------------------------------------------------ main

# Guarded, so the file can be SOURCED for unit tests (#1094: this harness had
# no test wrapper at all, and an unsourceable script is why — every function
# here was reachable only by running a real cold start, which is the one thing
# a test must not do). Same pattern as boot-strand-sampler.sh.
main() {
    [ $# -ge 1 ] || die "usage: coldstart-harness.sh {prepare|status|reap|transcript} [options]"
    local cmd="$1"; shift
    case "$cmd" in
        prepare)    cmd_prepare "$@" ;;
        status)     cmd_status "$@" ;;
        reap)       cmd_reap "$@" ;;
        transcript) cmd_transcript "$@" ;;
        *)          die "unknown command: $cmd" ;;
    esac
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
fi
