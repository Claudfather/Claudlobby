#!/bin/bash
# lib-common.sh — shared helpers for claudlobby/_runtime_scripts/ scripts.
#
# Source this at the top of any claudlobby/_runtime_scripts/ script:
#   LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
#   . "$LIB_DIR/lib-common.sh"
#
# Provides:
#   detect_os          — sets _OS (Linux|Darwin), _HOMEBREW (macOS prefix)
#   load_bot_conf      — source bot.conf with validation
#   source_env_tiered  — 3-tier env loading: global -> fleet -> bot
#   parse_env_file     — restricted .env parser ([export ]KEY=VALUE only)
#   own_tool_path      — prepend this repo's tool prefixes (timer PATH is minimal)
#   claudlobby_cli     — run the claudlobby CLI across every install shape
#   session_cli_path   — bind the composed CLI to this bot's session PATH
#   with_timeout       — run a command under timeout(1) if available, else bare
#   with_lock          — kernel mutex (flock binary or Python fcntl fallback)
#   setup_log_dir      — mkdir -p for log file's parent directory
#   safe_mktemp        — mktemp with automatic EXIT cleanup
#   tmux_session_name  — derive tmux session name from bot directory
#   check_tmux_session — tmux has-session wrapper (returns 0/1)
#   bridge_state       — classify a bot's Telegram bridge (up/no_bridge/no_token/...)
#   show_help          — extract comment header from calling script
#   ts_iso             — portable ISO 8601 timestamp
#   date_relative      — portable relative date arithmetic
#   stat_mtime         — portable file mtime (epoch seconds)
#   df_pcent           — portable disk usage percentage
#   proc_rss_kb        — portable RSS (KB) of a pid + its direct children
#   json_escape        — JSON-string escaping incl. control chars (#530)
#   debounce_notify    — fire-once notification with file-based marker
#   debounce_clear     — clear a debounce marker for re-firing
#   episode_open       — since when a notice's problem lasts and how many went out
#   resolve_bots_dir   — fleet-aware runtime/bots path resolution
#   switch_is_on       — THE opt-out gate (polarity in one place; loud no-op)
#
# Context supplied by stateful callers:
#   CLAUDLOBBY_ROOT — explicit mutable host data root (never the package dir)
# Set by a script before it sources this file, and not exported:
#   LIB_COMMON_NO_SCRATCH — 1: the script uses no temporary file (see "Safe temp files")
# Variables set on source:
#   _OS          — "Linux" or "Darwin"
#   _HOMEBREW    — Homebrew prefix (macOS only; empty on Linux)
#   _TMUX_BIN    — resolved path to tmux binary
#   _TIMEOUT_BIN — resolved path to timeout/gtimeout (empty if neither exists)
#   _FLOCK_BIN   — resolved path to flock (empty on stock macOS)

set -euo pipefail

# Guard against double-sourcing
[ -n "${_LIB_COMMON_LOADED:-}" ] && return 0
_LIB_COMMON_LOADED=1
# Set inside an admitted sweep only, never by an inherited environment.
_published_alert_members=""

# --- Resolved context --------------------------------------------------------
# Loading pure helpers (JSON escaping, process inspection, supervisor state)
# does not select storage. Require context at the stateful operation boundary;
# never infer it from this installed script or default an absent root to '/'.
require_data_root() {
    case "${CLAUDLOBBY_ROOT:-}" in
        /*) return 0 ;;
        *) echo 'native adapter requires an absolute CLAUDLOBBY_ROOT data directory' >&2
           return 2 ;;
    esac
}

# --- OS detection -----------------------------------------------------------

_OS=""
_HOMEBREW=""

detect_os() {
    _OS="$(uname)"
    if [ "$_OS" = "Darwin" ]; then
        # arm64 (Apple Silicon) vs x86_64 (Intel)
        if [ -d /opt/homebrew ]; then
            _HOMEBREW="/opt/homebrew"
        else
            _HOMEBREW="/usr/local"
        fi
    fi
}

# Auto-detect on source
detect_os

# --- Supervisor adapter -------------------------------------------------
# Source the native adapter immediately after detect_os so its verbs can
# read $_OS without re-deriving it. tests/test_supervisor_ratchet.py fences
# new direct `systemctl`/`launchctl` calls outside the adapter.
#
# Resolved from THIS file's own location, not $CLAUDLOBBY_ROOT: many hermetic
# tests/*.sh suites export a throwaway CLAUDLOBBY_ROOT (an empty temp dir,
# with no claudlobby/_runtime_scripts/ under it) before sourcing lib-common.sh, precisely so stamp
# and lock files never touch a real state/ directory.
# The mutable root never selects installed code. A lookup keyed on that
# variable would break those suites and installed releases at source time.
#
# Derived by parameter expansion, NOT `$(cd "$(dirname ...)" && pwd)`: this
# file is sourced on hot paths (every keepalive tick, every report-back,
# every hook that sources it), and that idiom forks a subshell per source,
# unconditionally -- twice, once here and once in the adapter's own default.
# The dir is derived ONCE, forkless, and handed to the adapter before it is
# sourced. A relative BASH_SOURCE yields a relative dir, which is all either
# consumer needs: the `.` below, and svc_enroll exec-ing an installer from
# the same directory.
case "${BASH_SOURCE[0]}" in
    */*) _LIB_COMMON_DIR="${BASH_SOURCE[0]%/*}" ;;
    *)   _LIB_COMMON_DIR="." ;;
esac
_SUPERVISOR_LIB_DIR="${_SUPERVISOR_LIB_DIR:-$_LIB_COMMON_DIR}"
. "$_LIB_COMMON_DIR/supervisor.sh"

# --- tmux binary resolution -------------------------------------------------

_TMUX_BIN="${TMUX_BIN:-}"
if [ -z "$_TMUX_BIN" ]; then
    _TMUX_BIN="$(command -v tmux 2>/dev/null)" || true
    if [ -z "$_TMUX_BIN" ]; then
        # Cron environments have minimal PATH; check common locations
        for _p in /usr/bin/tmux /usr/local/bin/tmux /opt/homebrew/bin/tmux; do
            [ -x "$_p" ] && { _TMUX_BIN="$_p"; break; }
        done
    fi
fi
: "${_TMUX_BIN:=/usr/bin/tmux}"
unset _p

# --- Timer-environment tool resolution --------------------------------------
# systemd, launchd and cron hand a script a MINIMAL PATH (launchd gives bare
# /usr/bin:/bin:/usr/sbin:/sbin), so a claudlobby/_runtime_scripts/ script a timer invokes resolves none
# of the tools an interactive shell would. Any such script must own its PATH
# explicitly or die with a bare "command not found" (#805: reload-fleet.sh did,
# silently, for two days).
#
# Division of labour with the composer: composer.py's _scheduler_tool_path bakes
# a PATH into every composed timer unit (#798/#802) and is the primary fix. This
# helper is the belt-and-braces floor for the cases that PATH cannot reach — a
# unit composed before #802 and not yet re-enrolled, cron, or the documented
# on-demand `bash claudlobby/_runtime_scripts/reload-fleet.sh` from a shell (where `claudlobby` is on no
# PATH at all unless the venv is active).
#
# own_tool_path APPENDS every prefix this repo installs tools into:
#   $_HOMEBREW/bin          — Homebrew (macOS node/claude)
#   $HOME/.local/bin        — pip install --user console scripts
#   $HOME/.bun/bin          — bun global bin (mirrors fleet_launch_path)
#   $HOME/.npm-global/bin   — npm global prefix (claude)
#
# APPEND, deliberately, not prepend. These are FALLBACKS for an environment that
# resolves nothing, so whatever PATH the caller already set must keep winning:
# an operator pinning a binary, a test stubbing one, and the system dirs that
# fleet_launch_path puts FIRST all stay authoritative. Prepending would silently
# re-point reload-fleet at a shadow user copy of claude while the fleet runs the
# system one — the exact class of bug #635 fixed in update-claude-code.sh.
#
# CLAUDLOBBY_TOOL_PREFIXES (colon-separated) substitutes the fallback list, so a
# test or an unusual host can pin resolution — the same seam shape as
# update-claude-code.sh's CLAUDE_UPDATE_FLEET_PATH. Set it empty to add nothing.
# Consume the exact context emitted by canonical browser-install admission.
# This is not a profile selector or a substitute for its receipt/tree checks.
_managed_browser_python() {
    [ "$_OS" = Darwin ] && [ -n "${HOME:-}" ] || return 1
    local family="$HOME/.local/share/claudlobby-browser"
    [ "${CLAUDLOBBY_ROOT:-}" = "$family/data" ] \
        && [ "${CLAUDLOBBY_INSTALLATION:-}" = "$family/install" ] \
        && [ "${CLAUDLOBBY_NATIVE_PYTHON:-}" = "$family/runtime/profile/python/bin/python3.12" ] \
        && [ -x "$CLAUDLOBBY_NATIVE_PYTHON" ] || return 1
    printf '%s' "$CLAUDLOBBY_NATIVE_PYTHON"
}

_managed_browser_tool_bin() {
    _managed_browser_python >/dev/null || return 1
    printf '%s' "$HOME/.local/share/claudlobby-browser/runtime/profile/bin"
}

own_tool_path() {
    # An unset HOME (a bare timer env) yields "/.local/bin" etc, which the -d
    # test below discards — so no set -u guard is needed on top.
    local managed_bin
    managed_bin="$(_managed_browser_tool_bin || true)"
    if [ -n "$managed_bin" ]; then
        case "$PATH" in "$managed_bin"|"$managed_bin":*) ;; *) PATH="$managed_bin:$PATH" ;; esac
    fi
    local d IFS=:
    # shellcheck disable=SC2086  # deliberate split on the colon-separated list
    set -- ${CLAUDLOBBY_TOOL_PREFIXES-${_HOMEBREW:+$_HOMEBREW/bin:}${HOME:-}/.local/bin:${HOME:-}/.bun/bin:${HOME:-}/.npm-global/bin}
    for d; do
        [ -d "$d" ] || continue          # absent prefix — resolves nothing
        case ":$PATH:" in
            *":$d:"*) ;;                 # already present — do not duplicate
            *) PATH="$PATH:$d" ;;
        esac
    done
    export PATH
}

# claudlobby_cli <args...>: execute the entrypoint selected at composition.
# PATH, the data root and the caller cwd never select another installation.
# The same import-free validation serves resident adapters that must exec.
claudlobby_cli() {
    # shellcheck source=cli-context.sh
    . "$_LIB_COMMON_DIR/cli-context.sh"
    _claudlobby_require_root || return $?
    _claudlobby_require_cli || return $?
    "$CLAUDLOBBY_CLI" "$@"
}

# Where the OPT-IN staged update (#1768, CLAUDLOBBY_STAGED_CLAUDE_UPDATE_ENABLED=1) keeps
# the fleet's Claude Code: one npm prefix per version, and ONE link the fleet
# launches. Relative to CLAUDLOBBY_ROOT; update-claude-code.sh is the only
# writer.
_FLEET_CLAUDE_LINK_REL="state/bin/claude"
_FLEET_CLAUDE_VERSIONS_REL="state/claude/versions"

# fleet_provider_claude
# The one Claude a browser installation's fleet may launch: website setup
# installs a single reviewed, hash-checked executable at
# ~/.local/share/claudlobby-browser/provider-bin/claude (provider_install.py)
# and puts no claude on that account's PATH. The family is recognised by the
# exact context its units carry, the pair _managed_browser_python also reads:
# CLAUDLOBBY_ROOT is the family's data/ and CLAUDLOBBY_INSTALLATION its
# install/. Prints the path and returns 0 for that family whether or not the
# file is there yet, so a missing pin fails loudly at exec and is never
# replaced by some other claude found on PATH. Returns 1, printing nothing, for
# every other installation. It checks no bytes: provider_install verified them
# when it published the file, create-only and read-only.
fleet_provider_claude() {
    [ -n "${HOME:-}" ] || return 1
    local family="$HOME/.local/share/claudlobby-browser"
    [ "${CLAUDLOBBY_ROOT:-}" = "$family/data" ] \
        && [ "${CLAUDLOBBY_INSTALLATION:-}" = "$family/install" ] || return 1
    printf '%s' "$family/provider-bin/claude"
}

# fleet_claude_bin
# THE resolution of the claude binary the fleet launches (#1768; the single
# resolver #1772 asks for). Prints what to exec, in order:
#   1. CLAUDE_BIN, when set: the explicit pin (the validation harness's seam, or
#      a host that names its binary);
#   2. a browser installation's pinned provider (fleet_provider_claude), always
#      for that family, so neither a staged link nor PATH can stand in for it;
#   3. the fleet link $CLAUDLOBBY_ROOT/state/bin/claude, when it resolves to an
#      executable. Only the staged update creates it, and only after the
#      version it names RAN and passed the size check, so with the switch off
#      it does not exist and nothing below changes;
#   4. otherwise the bare name `claude`, left to the caller's PATH exactly as
#      before.
# Returns the LINK, never its target: the kernel resolves it at exec, so a
# session's executable is the real versioned path, and the next swap cannot
# pull the file out from under a session that is already running.
# Never fails. A caller that must know whether the answer resolves asks
# `command -v` of it, as start-bot.sh already does.
fleet_claude_bin() {
    if [ -n "${CLAUDE_BIN:-}" ]; then
        printf '%s' "$CLAUDE_BIN"
        return 0
    fi
    fleet_provider_claude && return 0
    local link="${CLAUDLOBBY_ROOT:-}/$_FLEET_CLAUDE_LINK_REL"
    if [ -n "${CLAUDLOBBY_ROOT:-}" ] && [ -L "$link" ] && [ -x "$link" ]; then
        printf '%s' "$link"
        return 0
    fi
    printf 'claude'
}

# fleet_claude_source
# Which of fleet_claude_bin's answers applies, as one word: env (CLAUDE_BIN),
# setup (website setup's pin), staged (the fleet link) or path (the bare name,
# looked up on the launch PATH). `host doctor` says from it who moves the
# program (#1639).
fleet_claude_source() {
    if [ -n "${CLAUDE_BIN:-}" ]; then
        printf 'env'
    elif fleet_provider_claude >/dev/null; then
        printf 'setup'
    else
        case "$(fleet_claude_bin)" in
            */*) printf 'staged' ;;
            *) printf 'path' ;;
        esac
    fi
}

# atomic_link_swap <link> <target>
# Point <link> at <target> in ONE rename(2), so a reader at any instant finds
# the old link or the new one, never neither (#1768: the fleet link every bot
# launches through). Whether `ln -sfn` does that is the platform ln's choice
# (GNU coreutils 9.1 renames a temporary, measured by strace; BSD ln is not
# measured here), and both it and a plain `mv` put the link INSIDE a directory
# sitting at <link> and exit 0. GNU `mv -T` refuses that, but BSD mv has no -T,
# so the rename is os.replace: rename(2) on both, and it refuses a directory.
# On failure <link> is untouched, the temporary is removed, and the reason is
# on stderr: returns 1.
atomic_link_swap() {
    local link="${1:?Usage: atomic_link_swap <link> <target>}"
    local target="${2:?Usage: atomic_link_swap <link> <target>}"
    local tmp="$link.swap.$$"
    rm -f "$tmp"
    if ! ln -s "$target" "$tmp"; then
        printf 'atomic_link_swap: could not create %s\n' "$tmp" >&2
        return 1
    fi
    if ! python3 -I -B -c '
import os, sys
try:
    os.replace(sys.argv[1], sys.argv[2])
except OSError as e:
    sys.exit("atomic_link_swap: %s" % e)
' "$tmp" "$link"; then
        rm -f "$tmp"
        return 1
    fi
}

# fleet_launch_path
# THE PATH a bot session launches under: start-bot.sh exports exactly this, so a
# bare `claude` in a pane resolves on it. Anything that must find the binary the
# fleet runs resolves under this and never under its own PATH (#1772). The update
# job once kept its own copy of this order, and with the user prefixes first it
# updated a shadow copy while every bot ran another (#635).
fleet_launch_path() {
    local managed_bin
    managed_bin="$(_managed_browser_tool_bin || true)"
    [ -z "$managed_bin" ] || printf '%s:' "$managed_bin"
    printf '%s' "/usr/local/bin:/usr/bin:/bin:$HOME/.local/bin:$HOME/.bun/bin:$HOME/.npm-global/bin${_HOMEBREW:+:${_HOMEBREW}/bin}"
}

# fleet_claude_path [<launch_path>]
# The FILE the fleet's claude resolves to: fleet_claude_bin's answer, with a name
# that is not a path looked up where a pane looks it up, on fleet_launch_path
# (<launch_path> substitutes that order, for a test). Empty when nothing
# resolves. To LAUNCH the fleet's claude use fleet_claude_bin, which keeps the
# link so the kernel resolves it at exec; to MEASURE it, use this.
# shellcheck disable=SC2120  # <launch_path> is optional by design (a test's seam);
# measure_claude_version calls it argless.
fleet_claude_path() {
    local c p=""
    c="$(fleet_claude_bin)"
    case "$c" in
        */*) p="$c" ;;
        # type -P: a PATH search only, where command -v would answer a function's bare name.
        *) p="$(PATH="${1:-$(fleet_launch_path)}" type -P "$c" 2>/dev/null || true)" ;;
    esac
    printf '%s' "$p"
}

# measure_claude_version [<binary>]
# THE one reader of a Claude Code version (#1767, #1772). It RAN (exit 0) and
# the first line of its stdout carries a parseable X.Y.Z: sets CLAUDE_VERSION and
# returns 0. Otherwise it leaves CLAUDE_VERSION empty, sets CLAUDE_VERSION_WHY
# and returns 1. CLAUDE_VERSION_UNREAD is then 1 when the measurement itself did
# not happen (no way to bound the run, or it did not finish), which says nothing
# against the binary. There is deliberately NO sentinel value: a could-not-measure
# rendered as a string gets logged, compared, pinned and seeded like a version —
# "unknown" once compared equal to itself and reported a broken binary as a
# no-op. Callers branch on the return code, never on the text.
# <binary> is measured as given, so a bare name resolves on the CALLER's PATH,
# the one the caller will run it from. With no argument it measures the binary
# the fleet launches (fleet_claude_path). An EMPTY argument is not "no argument":
# it is a caller whose own resolution found nothing, and it is reported as such.
# Each run is bounded (CLAUDE_VERSION_TIMEOUT_S, default 10): a binary that hangs
# is could-not-measure, never a wait that holds a generate or a timer open.
# Without timeout/gtimeout use only the exact admitted managed Mac Python.
# All other installations retain the loud missing-bounder refusal.
claude_version_bounder_available() {
    [ -n "$_TIMEOUT_BIN" ] || _managed_browser_python >/dev/null
}

measure_claude_version() {
    CLAUDE_VERSION=""
    CLAUDE_VERSION_WHY=""
    CLAUDE_VERSION_UNREAD=""
    local p out first said rc=0 re='[0-9]+\.[0-9]+\.[0-9]+' secs="${CLAUDE_VERSION_TIMEOUT_S:-10}"
    if [ "$#" -gt 0 ]; then p="$1"; else p="$(fleet_claude_path)"; fi
    if [ -z "$p" ]; then
        CLAUDE_VERSION_WHY="no claude binary resolved"
        return 1
    fi
    if ! claude_version_bounder_available; then
        CLAUDE_VERSION_WHY="timeout/gtimeout unavailable; no admitted Python to bound --version"
        CLAUDE_VERSION_UNREAD=1
        return 1
    fi
    local python="" probe=""
    if [ -z "$_TIMEOUT_BIN" ]; then
        python="$(_managed_browser_python)"
        # Version measurement only: no generic command runner or PATH Python.
        probe='
import errno, math, os, selectors, signal, subprocess, sys, time
try:
    seconds = float(sys.argv[1])
    if not math.isfinite(seconds) or not 0 < seconds <= 120:
        raise ValueError()
except ValueError:
    sys.exit(125)
try:
    child = subprocess.Popen([sys.argv[2], "--version"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             start_new_session=True, close_fds=True)
except OSError as exc:
    print(str(exc), file=sys.stderr)
    sys.exit(127)
def signal_group(sig):
    try:
        os.killpg(child.pid, sig)
        return True
    except ProcessLookupError:
        return False
    except PermissionError as error:
        if sys.platform != "darwin" or error.errno != errno.EPERM:
            raise
        # Darwin may report EPERM while the last group members exit. Poll also
        # reaps our leader if needed. Only a confirmed disappearance clears EPERM.
        end = time.monotonic() + 0.1
        while time.monotonic() < end:
            child.poll()
            try:
                os.killpg(child.pid, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                pass
            except OSError:
                raise error
            time.sleep(0.01)
        raise error

selector = selectors.DefaultSelector()
streams = {child.stdout: bytearray(), child.stderr: bytearray()}
for stream in streams:
    os.set_blocking(stream.fileno(), False)
    selector.register(stream, selectors.EVENT_READ)
deadline = time.monotonic() + seconds
rc = None
try:
    while selector.get_map():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            rc = 124
            break
        for key, _ in selector.select(min(remaining, 0.05)):
            chunk = os.read(key.fd, 4096)
            if not chunk:
                selector.unregister(key.fileobj)
                continue
            output = streams[key.fileobj]
            if len(output) + len(chunk) > 16384:
                rc = 125
                break
            output.extend(chunk)
        if rc is not None:
            break
    if rc is None:
        try:
            rc = child.wait(timeout=max(0.001, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            rc = 124
finally:
    # Own the entire child group, even when its leader exits before a child.
    if signal_group(signal.SIGTERM):
        end = time.monotonic() + 0.1
        while selector.get_map() and time.monotonic() < end:
            for key, _ in selector.select(0.01):
                if not os.read(key.fd, 4096):
                    selector.unregister(key.fileobj)
        child.poll()
        signal_group(signal.SIGKILL)
    child.wait(timeout=1)
    selector.close()
    for stream in streams:
        stream.close()
sys.stdout.buffer.write(streams[child.stdout])
sys.stderr.buffer.write(streams[child.stderr])
sys.exit(rc if rc >= 0 else 128 - rc)
'
    fi
    # Settled inside the substitution (|| exit) so install_error_trap never sees
    # the failing binary. Unneeded on bash 5.2 (measured: callers are all `if`s,
    # whose ERR suppression reaches in); kept for bash 3.2, unmeasured.
    if [ -n "$python" ]; then
        out="$("$python" -I -S -c "$probe" "$secs" "$p" 2>/dev/null || exit $?)" || rc=$?
    else
        out="$(with_timeout "$secs" "$p" --version 2>/dev/null || exit $?)" || rc=$?
    fi
    first="${out%%$'\n'*}"
    if [ "$rc" -eq 0 ] && [[ $first =~ $re ]]; then
        CLAUDE_VERSION="${BASH_REMATCH[0]}"
        return 0
    fi
    if [ "$rc" -eq 124 ]; then
        CLAUDE_VERSION_WHY="$p --version did not finish within ${secs}s"
        CLAUDE_VERSION_UNREAD=1
        return 1
    fi
    # Could not measure: say why in the binary's own words. stderr is where a
    # binary that cannot run explains itself; the read above discards it so a
    # warning can never be parsed as the version.
    if [ -n "$python" ]; then
        said="$("$python" -I -S -c "$probe" "$secs" "$p" 2>&1 || true)"
    else
        said="$(with_timeout "$secs" "$p" --version 2>&1 || true)"
    fi
    said="${said%%$'\n'*}"
    if [ "$rc" -ne 0 ]; then
        CLAUDE_VERSION_WHY="$p --version exited $rc"
    else
        CLAUDE_VERSION_WHY="$p --version printed no parseable version"
    fi
    CLAUDE_VERSION_WHY="$CLAUDE_VERSION_WHY${said:+: ${said:0:200}}"
    return 1
}

# session_cli_path
# Make bare `claudlobby` select the absolute CLI composed into this bot's
# context, regardless of an older CLI on the launch PATH. Only this name is
# exposed: prepending the release's whole bin/ would also select its python,
# pip and other tools for unrelated bot work.
#
# Each bot owns .cli/bin/claudlobby. A host-global link would let another bot
# selecting a different release silently change this session's CLI. Refuse
# missing context before creating anything, and never replace a real file or
# follow a redirected .cli directory. The compositor guards these directories
# against escaping its writable scope before producing bot.conf.
#
# Concurrent starts of the SAME bot may create the same link. Success rests
# on its exact target and executability on disk, not which process won ln.
# Only a previously observed symlink is repointed; a cold create uses no -f.
# A bounded settle covers the unlink/create gap in a concurrent stale-link
# update. Failure is loud and stops boot rather than selecting an ambient CLI.
session_cli_path() {
    local cli="${CLAUDLOBBY_CLI:-}" bot_dir="${BOT_DIR:-}"
    if [[ "$cli" != /* ]] || [ ! -f "$cli" ] || [ ! -x "$cli" ]; then
        echo "session_cli_path: CLAUDLOBBY_CLI must name an executable absolute CLI path" >&2
        return 1
    fi
    if [[ "$bot_dir" != /* ]] || [ ! -d "$bot_dir" ]; then
        echo "session_cli_path: BOT_DIR must name an existing absolute bot directory" >&2
        return 1
    fi
    local cli_dir="$bot_dir/.cli/bin" directory entry
    for directory in "$bot_dir/.cli" "$cli_dir"; do
        if [ -L "$directory" ] || { [ -e "$directory" ] && [ ! -d "$directory" ]; }; then
            echo "session_cli_path: refusing redirected or non-directory CLI path: $directory" >&2
            return 1
        fi
    done
    if [ -e "$cli_dir/claudlobby" ] && [ ! -L "$cli_dir/claudlobby" ]; then
        echo "session_cli_path: refusing to replace non-symlink: $cli_dir/claudlobby" >&2
        return 1
    fi
    for entry in "$cli_dir"/* "$cli_dir"/.[!.]* "$cli_dir"/..?*; do
        [ -e "$entry" ] || [ -L "$entry" ] || continue
        if [ "$entry" != "$cli_dir/claudlobby" ]; then
            echo "session_cli_path: refusing to expose unexpected CLI directory entry: $entry" >&2
            return 1
        fi
    done
    if ! mkdir -p "$cli_dir"; then
        echo "session_cli_path: could not create CLI directory: $cli_dir" >&2
        return 1
    fi
    local cur=""
    cur="$(readlink "$cli_dir/claudlobby" 2>/dev/null || true)"
    if [ "$cur" != "$cli" ]; then
        if [ -n "$cur" ]; then
            ln -sfn "$cli" "$cli_dir/claudlobby" 2>/dev/null || true
        else
            ln -s "$cli" "$cli_dir/claudlobby" 2>/dev/null || true
        fi
    fi
    local _i=0
    while :; do
        cur="$(readlink "$cli_dir/claudlobby" 2>/dev/null || true)"
        if [ "$cur" = "$cli" ] && [ -x "$cli_dir/claudlobby" ]; then
            case "${PATH:-}" in
                "$cli_dir"|"$cli_dir":*) ;;
                *) PATH="$cli_dir${PATH:+:$PATH}" ;;
            esac
            export PATH
            return 0
        fi
        _i=$((_i + 1))
        if [ "$_i" -ge 50 ]; then
            echo "session_cli_path: could not bind $cli_dir/claudlobby to $cli" >&2
            return 1
        fi
        sleep 0.1
    done
}

# --- Browser processes ------------------------------------------------------
# What makes a process a browser: anchored alternatives over its executable's
# name, so `chrome-notes.sh` or a checkout named `playwright-tests` is not one.
# Playwright's headless browser is `headless_shell` or, in newer builds,
# `chrome-headless-shell`; the crashpad handlers are the stragglers that outlive
# a browser. orphan-browser-reaper.sh reaps by it and fleet-pulse's browser check
# reports by it (#2332): one list for both. The check reads an executable's own
# name. The reaper reads a process's comm, which Linux cuts at 15 characters, so
# the newer shell is in the list as `chrome-headless` too. The other long names
# are not here in their cut form, so on Linux the reaper does not see them.
BROWSER_EXE_PATTERN='^(chromium|chromium-browser|chrome|google-chrome|google-chrome-stable|Google Chrome|Google Chrome Helper|chrome_crashpad_handler|crashpad_handler|headless_shell|chrome-headless-shell|chrome-headless|playwright|playwright.sh|msedge|Microsoft Edge)$'

# --- Portable external tools ------------------------------------------------
# timeout(1) and flock(1) are GNU/util-linux — absent on a stock macOS host.
# Resolve GNU variants if present (Homebrew installs them with a `g` prefix).

_TIMEOUT_BIN="$(command -v timeout 2>/dev/null || command -v gtimeout 2>/dev/null || true)"
_FLOCK_BIN="$(command -v flock 2>/dev/null || true)"

# with_timeout <seconds> <command> [args...]
# Runs the command under a timeout if a timeout binary exists; otherwise runs
# it unguarded (better to risk a hang than to fail outright on macOS).
with_timeout() {
    local secs="${1:?Usage: with_timeout <seconds> <command...>}"; shift
    if [ -n "$_TIMEOUT_BIN" ]; then
        "$_TIMEOUT_BIN" "$secs" "$@"
    else
        "$@"
    fi
}

# with_lock <lockfile> <command> [args...]
# Kernel mutex on the lockfile. Python locks the inherited shell fd when the
# flock binary is absent (stock macOS); the lock remains held by the shell and
# its descendants after Python exits, and the kernel releases it after death.
# The Python fallback refuses unavailable locking and bounds its wait.
with_lock() {
    _with_lock_fd "$@" 200>>"${1:?Usage: with_lock <lockfile> <command...>}"
}

# The caller opened fd 200. Its own path remains useful in timeout diagnostics.
_with_lock_fd() {
    local lockfile="$1"; shift
    local python="${CLAUDLOBBY_NATIVE_PYTHON-python3}"
    (
        if [ -n "$_FLOCK_BIN" ]; then
            "$_FLOCK_BIN" -x 200 || return $?
        else
            if ! command -v "$python" >/dev/null 2>&1; then
                echo "with_lock: selected Python is unavailable when flock is absent; no action performed" >&2
                return 1
            fi
            # 30s budget (WITH_LOCK_WAIT_S), not 5: a critical section that
            # reaches the plane through the cold-CLI rung runs 1-2s.
            "$python" -I -S - "${WITH_LOCK_WAIT_S:-30}" <<'PY' || {
import fcntl
import math
import sys
import time

try:
    wait_s = float(sys.argv[1])
except ValueError:
    sys.exit(2)
if not math.isfinite(wait_s) or wait_s < 0:
    sys.exit(2)
deadline = time.monotonic() + wait_s
while True:
    try:
        fcntl.flock(200, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if time.monotonic() >= deadline:
            sys.exit(1)
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
PY
                echo "with_lock: could not acquire $lockfile within ${WITH_LOCK_WAIT_S:-30}s; no action performed" >&2
                return 1
            }
        fi
        "$@"
    )
}

# --- Bot conf loading -------------------------------------------------------

load_bot_conf() {
    local bot_dir="${1:?Usage: load_bot_conf /path/to/bot/dir}"
    if [ ! -f "$bot_dir/bot.conf" ]; then
        echo "$(basename "$0"): $bot_dir/bot.conf not found" >&2
        return 1
    fi
    # shellcheck source=/dev/null
    . "$bot_dir/bot.conf"
}

# --- Plain files only --------------------------------------------------------

# bot_files_are_plain BOT_DIR
# Looks, without opening one, at the files of the bot's own folder that a keepalive tick opens: its log, the
# unknown count, the composed settings, and every name in data/ that begins with a dot. False when one of them is
# there and is neither a plain file nor a folder; NOT_PLAIN then names the first, quoted and cut to one short line.
# A link counts as what it leads to, and one that leads nowhere as no file.
bot_files_are_plain() {
    local file
    for file in "$1/keepalive.log" "$1/.keepalive-unknown-count" "$1/.claude/settings.local.json" "$1"/data/.*; do
        if [ -e "$file" ] && [ ! -f "$file" ] && [ ! -d "$file" ]; then
            NOT_PLAIN=$(LC_ALL=C; printf '%q' "${file#"$1"/}")
            [ "${#NOT_PLAIN}" -le 80 ] || NOT_PLAIN="${NOT_PLAIN:0:77}..."
            return 1
        fi
    done
}

# --- Restricted .env parser -------------------------------------------------

# Safely parse a .env file without executing arbitrary shell code.
# Accepts `[export ]KEY=VALUE` lines; rejects lines with $(), backticks, pipes, semicolons.
# A line of exactly the form claudlobby writes (documentation/env-file-grammar.md) may hold any
# of them: its single quotes make every character between them text.
parse_env_file() {
    local file="${1:?Usage: parse_env_file /path/to/.env}"
    [ -f "$file" ] || return 0
    local line key value written="^export [A-Z_][A-Z0-9_]*='[ -&(-~]*'\$"
    # Positional parameters cannot be overwritten by accepted KEY assignments.
    set -- "$file" 0
    while IFS= read -r line || [ -n "$line" ]; do
        set -- "$1" "$(($2 + 1))"
        # Skip comments and blank lines
        case "$line" in
            ''|\#*) continue ;;
        esac
        # The written form, export NAME='VALUE': the value is text, taken as it is.
        # Only a line shaped like it pays for the subshell, where the C locale makes a range mean
        # its ASCII characters.
        case "$line" in
            "export "*"='"*"'")
                if (LC_ALL=C; [[ $line =~ $written ]]); then
                    key="${line#export }"
                    value="${line#*=\'}"
                    export "${key%%=*}=${value%\'}"
                    continue
                fi
                ;;
        esac
        # Tolerate a leading `export ` (with any leading whitespace) — many
        # hand-written .env files use it. The value is still treated as data.
        line="${line#"${line%%[![:space:]]*}"}"
        case "$line" in
            export[[:space:]]*) line="${line#export}"; line="${line#"${line%%[![:space:]]*}"}" ;;
        esac
        # Both checks read bytes, whatever the locale.
        # Only accept KEY=VALUE where KEY is a valid shell identifier
        if ! printf '%s' "$line" | LC_ALL=C grep -qE '^[A-Za-z_][A-Za-z0-9_]*='; then
            printf 'parse_env_file: %s:%s: invalid assignment\n' "$1" "$2" >&2
            continue
        fi
        # Reject lines with command substitution, backticks, pipes, semicolons
        if printf '%s' "$line" | LC_ALL=C grep -qE '(\$\(|`|\||\;)'; then
            printf 'parse_env_file: %s:%s: disallowed shell syntax\n' "$1" "$2" >&2
            continue
        fi
        key="${line%%=*}"
        value="${line#*=}"
        # Strip optional surrounding quotes (single or double)
        case "$value" in
            \"*\") value="${value#\"}"; value="${value%\"}" ;;
            \'*\') value="${value#\'}"; value="${value%\'}" ;;
        esac
        export "$key=$value"
    done < "$file"
}

# --- 3-tier env sourcing ----------------------------------------------------

# Requires load_bot_conf to have been called first (CLAUDLOBBY_ROOT, FLEET_NAME, BOT_DIR must be set).
source_env_tiered() {
    local tier_file
    while IFS= read -r tier_file; do
        parse_env_file "$tier_file"
    done < <(env_tier_present_files)
}

# --- Log directory -----------------------------------------------------------

setup_log_dir() {
    local log_path="${1:?Usage: setup_log_dir /path/to/logfile}"
    mkdir -p "$(dirname "$log_path")"
}

# Optional member or completion line on the admitted job's private descriptor.
# A failed observation must never change a watchdog or pulse result.
job_observation() {
    local fd="${CLAUDLOBBY_JOB_FD:-}"
    [[ "$fd" =~ ^([3-9]|[1-9][0-9]+)$ ]] || return 0
    printf '%s\n' "$1" >&"$fd" || true
}

# --- Safe temp files ---------------------------------------------------------
# The temp directory is created eagerly at source time so safe_mktemp works
# correctly inside $(...) command substitution (which runs in a subshell --
# lazy init would set _LC_TMPDIR only in the subshell, orphaning files).
# Cost is one mktemp -d + rm -rf per script invocation -- on this estate's
# primary host /tmp is ext4 on the SD card, not tmpfs, so this is a real disk
# write/delete, not a free one (#1682). Making the temp root configurable is a
# separate change and not pursued here.
#
# The fallback template needs trailing X's -- GNU coreutils mktemp rejects an
# X-less template outright ("too few X's in template"); BSD/macOS tolerates
# it, which is why this went unnoticed (#1682). Both forms accept the X'd
# template, so this is strictly a widening, not a behavior change for either
# platform's working case.
#
# If BOTH attempts fail (a full or read-only /tmp, a restrictive sandbox, an
# exhausted inode table), fail LOUD here rather than limp on with an empty
# _LC_TMPDIR: every caller of safe_mktemp would then fail somewhere else, with
# nothing connecting that failure back to this one -- #1682's actual defect
# was that the template bug was silent at the SOURCE, and by the time it
# surfaced elsewhere, nothing named the helper that had actually failed.
#
# A script that sets LIB_COMMON_NO_SCRATCH=1 gets no directory, so it also starts
# when there is no room for one: disk-monitor.sh and tg-post.sh carry the alert
# about a full disk, data-sweep.sh shows how much each bot keeps on it, and
# fleet-memory-check.sh has an alert of its own to send.
if [ "${LIB_COMMON_NO_SCRATCH:-}" = 1 ]; then
    _LC_TMPDIR=""
elif ! _LC_TMPDIR=$(mktemp -d 2>/dev/null) && ! _LC_TMPDIR=$(mktemp -d -t 'lib-common.XXXXXXXXXX'); then
    echo "lib-common.sh: cannot create a scratch directory for _LC_TMPDIR -- safe_mktemp cannot work, and any later failure in this script is a symptom of THIS one, not its own cause" >&2
    exit 1
fi

_lc_cleanup() {
    [ -z "$_LC_TMPDIR" ] || rm -rf "$_LC_TMPDIR" 2>/dev/null || true
}

# Source lib-common.sh before setting your own EXIT trap — this overwrites
# any existing trap.  If your script needs its own EXIT handler, set it
# after sourcing and call _lc_cleanup explicitly.
trap '_lc_cleanup' EXIT

safe_mktemp() {
    if [ -z "$_LC_TMPDIR" ]; then
        echo "safe_mktemp: no scratch directory, because this script sets LIB_COMMON_NO_SCRATCH" >&2
        return 1
    fi
    mktemp "$_LC_TMPDIR/tmp.XXXXXXXXXX"
}

# github_app_conf_path
# The ONE owner of the GitHub App helper config-file default. Reader
# (git-credential-github-app), writer (setup-github-app.sh) and any later
# presence gate (App-auth P4) all derive it from here — a drifted copy means
# setup writes a file the helper never reads, each side individually green.
# CLAUDLOBBY_GITHUB_APP_CONF overrides (tests, nonstandard hosts).
github_app_conf_path() {
    printf '%s' "${CLAUDLOBBY_GITHUB_APP_CONF:-${HOME:-/nonexistent}/.config/claudlobby/github-app.conf}"
}

# auth_curl_cfg <header-line>...
# Write curl header lines into a private temp config file and print its path.
# The ONE owner of the tokens-never-ride-argv invariant for authed curl calls:
# the Authorization header rides --config so no credential ever appears in the
# process table. Callers keep their own curl flags; only header-file assembly
# generalizes here. Consumers: git-credential-github-app, setup-github-app.sh.
auth_curl_cfg() {
    local cfg h
    cfg="$(safe_mktemp)"
    for h in "$@"; do
        # Escape backslash then double-quote: an unescaped quote in a value
        # silently TRUNCATES the header at the curl config parser, which
        # surfaces as a baffling 401. Unreachable for JWT/ghs_ values, but
        # this function is the one owner and P4 feeds it arbitrary secrets.
        h="${h//\\/\\\\}"
        h="${h//\"/\\\"}"
        printf 'header = "%s"\n' "$h"
    done > "$cfg"
    printf '%s' "$cfg"
}

# --- JSON helpers ------------------------------------------------------------

# json_escape <string>
# Escape a value for safe embedding in a JSON string. Prints to stdout.
# Fast path (the overwhelmingly common shape): backslash + double-quote via
# sed. Values containing ANY control character take the python3 path — JSON
# forbids raw chars below 0x20 in strings, sed is line-oriented and cannot
# escape the newline it never sees, and a raw newline splits a single-line
# JSON row (the dispatch row the door composes), which line-oriented rotation truncates into
# permanently invalid JSON (#530). json.dumps produces exact JSON string
# escaping for every control character; [[:cntrl:]] (POSIX class, bash 3.2
# case-glob safe) routes them all, not just the common \n\r\t.
json_escape() {
    case "$1" in
        *[[:cntrl:]]*)
            printf '%s' "$1" | python3 -I -B -c 'import json, sys; sys.stdout.write(json.dumps(sys.stdin.read())[1:-1])'
            ;;
        *)
            printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
            ;;
    esac
}

# --- MCP trust seeding (dev checkouts) ---------------------------------------

# _home_mcp_allowlist <bot_home>
# Echo the bot composed enabledMcpjsonServers allowlist (a JSON array) from its
# home settings.local.json, or return non-zero when there is nothing to trust
# (no home settings, or an empty/absent allowlist). The composer is the SOLE
# deriver of this set (fleet-config-driven, fail-closed); callers only PROPAGATE
# the value it wrote, so they can never drift from the composer rules.
_home_mcp_allowlist() {
    local home_settings="$1/.claude/settings.local.json" allowlist
    [ -f "$home_settings" ] || return 1
    allowlist="$(jq -c '.enabledMcpjsonServers // empty' "$home_settings" 2>/dev/null || true)"
    case "$allowlist" in
        ""|"null"|"[]") return 1 ;;
    esac
    printf '%s' "$allowlist"
}

# seed_checkout_mcp_trust <checkout_dir> <allowlist_json>
# Write the given MCP-trust allowlist into a projects/ checkout so an interactive
# `claude` session rooted there pre-trusts the same fleet-configured MCP servers
# and never stalls on the MCP-server-trust prompt (which no --permission-mode
# answers). Idempotent and non-destructive (merges into any existing
# settings.local.json). Callers derive <allowlist_json> once via
# _home_mcp_allowlist and pass it in. Plain projects/ checkouts only.
seed_checkout_mcp_trust() {
    local checkout_dir="$1" allowlist="$2"
    [ -d "$checkout_dir" ] || return 0
    case "$allowlist" in
        ""|"null"|"[]") return 0 ;;
    esac

    local checkout_settings="$checkout_dir/.claude/settings.local.json" tmp created=0
    mkdir -p "$checkout_dir/.claude"
    tmp="$(safe_mktemp)"
    # Merge into an existing valid file to preserve any developer keys; a missing
    # or unparseable file is (re)written fresh.
    if [ ! -f "$checkout_settings" ] \
       || ! jq --argjson al "$allowlist" '.enabledMcpjsonServers = $al' "$checkout_settings" > "$tmp" 2>/dev/null; then
        printf '{"enabledMcpjsonServers":%s}\n' "$allowlist" > "$tmp"
        created=1
    fi
    mv "$tmp" "$checkout_settings"

    # A file we created is invisible to git only if excluded; an existing file
    # was already visible to whoever wrote it. The per-clone info/exclude never
    # touches tracked files and stops an accidental `git add -A` from staging the
    # dev-context seed. (The callers gate on a real .git directory.)
    if [ "$created" = 1 ]; then
        local exclude="$checkout_dir/.git/info/exclude"
        grep -qxF ".claude/settings.local.json" "$exclude" 2>/dev/null \
            || printf '%s\n' ".claude/settings.local.json" >> "$exclude"
    fi
}

# seed_all_checkouts <bot_dir>
# Seed every projects/ checkout under a bot home with the bot composed MCP-trust
# allowlist (see seed_checkout_mcp_trust). Reads the allowlist once. No-ops
# cleanly when the bot has no projects/ dir, no checkouts, or nothing to trust.
seed_all_checkouts() {
    local bot_dir="$1" repo allowlist
    [ -d "$bot_dir/projects" ] || return 0
    # Bash 3.2 can fire the inherited ERR trap inside a substitution even
    # though the assignment is guarded. A missing allowlist is an expected
    # verdict, so guard the helper at the point where it returns that verdict.
    allowlist="$(_home_mcp_allowlist "$bot_dir" || true)"
    [ -n "$allowlist" ] || return 0
    for repo in "$bot_dir"/projects/*/; do
        [ -d "$repo/.git" ] || continue
        seed_checkout_mcp_trust "$repo" "$allowlist" || true
    done
}

# is_shared_project_origin <path>
# Succeeds when <path> is a real path (no link on it) to a bare git repository
# outside the data root (CLAUDLOBBY_ROOT), the test `project merge` applies too.
is_shared_project_origin() {
    local real root
    real="$(cd -P -- "$1" 2>/dev/null && pwd)" && [ "$real" = "$1" ] || return 1
    root="$(cd -P -- "${CLAUDLOBBY_ROOT:-/nonexistent}" 2>/dev/null && pwd)" || root=""
    if [ -n "$root" ]; then
        case "$real/" in "$root"/*) return 1 ;; esac
    fi
    [ "$(git --git-dir="$real" rev-parse --is-bare-repository 2>/dev/null)" = true ]
}

# leave_out_of_commits <copy>
# For a new copy of a project without a top-level .gitignore: name packages and
# caches in the copy's own ignore list (.git/info/exclude, never part of the
# project), so "add everything" does not commit them. A name the project has
# files under, on its default branch, is not listed. Neither is `.env`, `dist`
# or `build`: git overwrites an ignored file without a word, and those can be
# real work. A list that is a link belongs to somebody else and is left alone.
# Always returns 0.
leave_out_of_commits() {
    local copy="$1" list="$1/.git/info/exclude" name tracked
    if [ -e "$copy/.gitignore" ] || [ -L "$copy/.gitignore" ] || [ -L "$copy/.git/info" ] || [ -L "$list" ]; then
        return 0
    fi
    mkdir -p "$copy/.git/info" || return 0
    # The list a git template brings may end without a line break.
    printf '\n' >>"$list" || return 0
    for name in node_modules .venv __pycache__ .pytest_cache .DS_Store; do
        # Not known whether the project has it: not listed, so nothing of the project is hidden.
        tracked="$(git -C "$copy" ls-files -- ":(glob,icase)**/$name" ":(glob,icase)**/$name/**" || echo unknown)"
        [ -n "$tracked" ] || printf '%s\n' "$name" >>"$list"
    done
    return 0
}

# clone_project_copies <bot_dir>
# Each declared git project (CLAUDLOBBY_PROJECTS from bot.conf: space-separated
# name=origin pairs) gets this bot's own copy at projects/<name>. A missing copy
# is cloned from the project's origin into a hidden staging folder and renamed
# into place only once whole, so an interrupted clone never passes for a copy
# (the next start removes the staging folder and clones again). An existing copy
# is never deleted, reset, moved or cloned over, whatever state its files and
# branches are in. A local origin must be a bare repository outside the data
# root, as `project merge` requires (not_a_shared_repository). A copy that is a
# link or not a clone (not_a_clone), that clones another repository
# (origin_differs), or that could not be cloned (clone_failed) records
# project_clone_failed, so the bot's brief shows the copy missing; the bot still
# starts. A new copy may get an ignore list of its own (leave_out_of_commits).
# Always returns 0.
clone_project_copies() {
    local bot_dir="$1" entry name origin copy staging reason current
    [ -n "${CLAUDLOBBY_PROJECTS:-}" ] || return 0
    mkdir -p "$bot_dir/projects" "$bot_dir/logs" 2>/dev/null || true
    for entry in $CLAUDLOBBY_PROJECTS; do
        name="${entry%%=*}"
        origin="${entry#*=}"
        copy="$bot_dir/projects/$name"
        staging="$bot_dir/projects/.cloning-$name"
        reason=""
        if [ -L "$copy" ] || { [ -e "$copy" ] && [ ! -d "$copy/.git" ]; }; then
            reason="not_a_clone"
        elif [ -e "$copy" ]; then
            current="$(git -C "$copy" config --get remote.origin.url 2>/dev/null || true)"
            [ "$current" = "$origin" ] || reason="origin_differs"
        elif [ "${origin#/}" != "$origin" ] && ! is_shared_project_origin "$origin"; then
            reason="not_a_shared_repository"
        elif ! { rm -rf -- "$staging" \
                && GIT_TERMINAL_PROMPT=0 git clone --quiet -- "$origin" "$staging" >>"$bot_dir/logs/startup.log" 2>&1 \
                && leave_out_of_commits "$staging" 2>>"$bot_dir/logs/startup.log" \
                && mv -- "$staging" "$copy"; }; then
            rm -rf -- "$staging" 2>/dev/null || true
            reason="clone_failed"
        fi
        [ -n "$reason" ] || continue
        echo "$(ts_iso) PROJECT copy of $name not made: $reason" >>"$bot_dir/logs/startup.log" 2>/dev/null || true
        emit_fleet_event "project_clone_failed" "startup" "{\"project\":\"$name\",\"reason\":\"$reason\"}" || true
    done
    return 0
}

# --- Task identity -------------------------------------------------------------

# --- observable-plane door helpers (gauntlet consolidation) -------------------
# The five plane doors carried five hand-rolled copies of one dual-write
# scaffold — arming predicate (drifting on loud-vs-silent skip), id mint (four
# copies of the od pipeline), shim wrapper (one door resolved the shim via
# dirname "$0" while its siblings used LIB_DIR), transmission template (five
# printf copies). One copy each, here. Genuinely door-specific payload
# assembly stays in each door. The shim itself (plane-emit.sh) deliberately
# does NOT source this file on its hot path — that ruling is about the shim
# spawn; every DOOR already sources lib-common before its plane block.

# plane_armed <door> [--require-fleet] [--require-bot] -> rc 0 armed, 1 not.
# THE arming predicate (F18 closure, R1): the plane is the ONLY recorder and
# it is always on — PLANE_EMIT_DISABLED=1 (the harness exemption) is the one
# thing that silences a door. PLANE_EMIT_ENABLED is no longer read: an
# env-gated arming loses records the day the legacy line is gone (measured:
# a pre-stop hook run with no flag in its environment wrote its
# handoff_skipped into a legacy file the retirement had frozen). Identity
# preconditions are DISCLOSED skips — the silent variants were drift, not
# decisions: fleet-scoped rows cannot exist without the identity, and a
# one-line stderr disclosure is how an operator learns why a fleet shows no
# rows from one door.
plane_armed() {
    local door="$1"; shift || true
    [ "${PLANE_EMIT_DISABLED:-0}" != "1" ] || return 1
    while [ $# -gt 0 ]; do
        case "$1" in
            --require-fleet)
                if [ -z "${FLEET_NAME:-}" ]; then
                    echo "$door: FLEET_NAME is empty — plane rows are fleet-scoped, skipping plane record (door action unaffected)" >&2
                    return 1
                fi ;;
            --require-bot)
                if [ -z "${BOT_NAME:-}" ]; then
                    echo "$door: BOT_NAME is empty — skipping plane record (door action unaffected)" >&2
                    return 1
                fi ;;
        esac
        shift
    done
    return 0
}

# plane_mint_id <prefix> — THE plane id mint:
# <prefix>_<32 hex>, matching the anchored ids.py patterns. Four private
# copies meant one bad edit (byte count, locale-sensitive tr) could make a
# single door fail ingest validation on every event, disclosed only on
# stderr nobody tails.
plane_mint_id() {
    printf '%s_%s' "$1" "$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')"
}

# plane_emit_events <door> — stdin {"events":[...]} routed through THE shim
# (plane-emit.sh: socket -> capture-policy-applied staged queue on a miss). stdout
# discarded; stderr passes through (the pending disclosure is the contract); rc never
# propagates — a door's real action is never blocked by its record.
# The wrapper SURFACES the result: PLANE_EMIT_LAST_RC is 0 after a RECORDED
# emission and the shim rc otherwise, so a door can say LOUDLY that its action
# was not recorded — since the F18 closure there is no other record.
# 0 means RECORDED — in the plane, queryable now — and NOT merely "accepted"
# (#1711). A batch can be STAGED by the native client or SPOOLED by the
# daemon: rc 6, durable on disk and invisible to readers until replay/drain.
# Doors that test `-ne 0` are therefore CORRECT about a pending batch: it was not
# recorded. What they cannot yet say is that it was not lost either, which is
# what rc 6 exists to let a door distinguish when one needs to.
# Feed it through a here-string (`plane_emit_events door <<<"$batch"`), never a
# pipeline, wherever the caller needs PLANE_EMIT_LAST_RC afterwards: a pipeline
# runs the function in a subshell and the result never comes back.
# PLANE_EMIT_CLASS (#1693) sets the socket deadline (claudlobby/_runtime_scripts/plane-emit.sh). A
# caller assigns it WITHOUT export, once, at the top of its script; this helper
# and plane_emit_bounded hand it to the shim, and nothing else the caller runs
# inherits it (keepalive restarts bots, and a restarted session must not start
# life as `background`).
PLANE_EMIT_LAST_RC=0
plane_emit_events() {
    local door="$1" _rc=0
    PLANE_EMIT_CLASS="${PLANE_EMIT_CLASS:-}" "${BASH_SOURCE[0]%/*}/plane-emit.sh" >/dev/null || _rc=$?
    PLANE_EMIT_LAST_RC=$_rc
    if [ "$_rc" -eq 6 ]; then
        # #1711. Pending is not failed and must never be worded as one: the
        # batch is durable on disk and lands at daemon replay/drain. Saying "failed"
        # for something nothing lost is the dead-signal defect — a door that
        # cries failure for a non-failure teaches its reader to skip the line.
        echo "$door: plane STAGED or SPOOLED this batch (rc=6) — durable on disk, NOT in the plane until daemon replay/drain; nothing lost, nothing to retry" >&2
    elif [ "$_rc" -ne 0 ]; then
        echo "$door: plane record failed rc=$_rc (door action unaffected)" >&2
    fi
    return 0
}

# plane_kill_tree <pid> -- kill a process and everything under it (recursive
# pgrep -P: portable where macOS bash 3.2 has no pkill -g / setsid). The
# keepalive tick carries the same form inside its reaper subshell; a bare kill
# of a pipeline leader ORPHANS the wedged CLI alive. `|| true` inside the
# substitution: pgrep exits 1 at every leaf, which is the terminating case.
plane_kill_tree() {
    local _p="$1" _c
    for _c in $(pgrep -P "$_p" 2>/dev/null || true); do plane_kill_tree "$_c"; done
    kill -9 "$_p" 2>/dev/null || true
}

# plane_emit_loss <kind> <door> [detail] -- COUNT an emission whose fate the
# door cannot state. Host-scoped, beside the wedge marker:
#   $CLAUDLOBBY_ROOT/state/plane/.emit-losses    <epoch>\t<kind>\t<door>\t<detail>
#
# This independent breadcrumb covers unknown fate (a reap may follow a commit)
# and explicit staging refusals (stage_refused/staged_full/stage_failed). The
# kind distinguishes them; refusal means NOT recorded, never an unknown commit.
# The daemon's replay adds stage_empty: a stage reaped after creating its temp
# file but before writing its batch, found empty with its writer gone (#2164).
# A successful cooldown stage is pending with known fate and does not qualify.
# The socket client rotates refusal rows with the same one-day retention.
#
# WHY A FILE AND NOT THE PLANE. What gets counted is precisely the case where
# the plane could not be reached. Recording it THROUGH the plane would be the
# instrument depending on its own subject, and would recurse through this very
# function on the path that is already failing.
#
# WHY IT WAS INVISIBLE UNTIL NOW. Both disclosures go to the caller's stderr,
# which for a TIMER is the journal and for a BOT SESSION is a tmux pane --
# neither durable nor greppable. Measured: 24h of journal on one host showed 3
# reaps, and that 3 is a FLOOR from a partial channel rather than a count,
# because every bot-session reap in the same window left no trace anywhere.
# `plane doctor` never looked at this either (#1657).
#
# APPEND-ONLY with >>, so it needs no lock: one short line per event, and the
# kernel keeps an O_APPEND write of this size atomic. Rotated by AGE on write
# (drop rows past 24h) rather than by size, because the question it answers is
# always "how often lately" -- and rotation failure must never cost the append,
# so it is best-effort and the append happens FIRST.
#
# NEVER fails the caller and never blocks: every path returns 0. This runs
# inside the reap path of a door whose record has already gone wrong; a counter
# that could abort it would turn a lost record into a dead watchdog.
plane_emit_loss() {
    local kind="$1" door="$2" detail="${3:-}"
    local dir="${CLAUDLOBBY_ROOT:-}/state/plane" f
    [ -n "${CLAUDLOBBY_ROOT:-}" ] || return 0
    f="$dir/.emit-losses"
    mkdir -p "$dir" 2>/dev/null || return 0
    # The append first, so a rotation problem cannot cost the record.
    printf '%s\t%s\t%s\t%s\n' "$(date +%s 2>/dev/null || printf 0)" \
        "$kind" "$door" "$(printf '%s' "$detail" | tr '\t\n' '  ')" \
        >>"$f" 2>/dev/null || return 0
    plane_emit_loss_rotate "$f"
    return 0
}

# plane_emit_loss_rotate <file> -- drop rows older than PLANE_LOSS_WINDOW_S
# (24h). Best-effort and silent: this is hygiene on a counter, not a door.
# Only rewrites when something would actually be dropped, so the common call
# costs one awk and no write.
plane_emit_loss_rotate() {
    local f="$1" cutoff tmp window="${PLANE_LOSS_WINDOW_S:-86400}"
    case "$window" in ''|*[!0-9]*) window=86400 ;; esac
    cutoff=$(( $(date +%s 2>/dev/null || printf 0) - 10#$window ))
    [ "$cutoff" -gt 0 ] || return 0
    awk -F'\t' -v c="$cutoff" '$1 < c { n++ } END { exit(n ? 0 : 1) }' "$f" 2>/dev/null || return 0
    tmp="$f.$$"
    awk -F'\t' -v c="$cutoff" '$1 >= c' "$f" >"$tmp" 2>/dev/null \
        && mv -f "$tmp" "$f" 2>/dev/null
    rm -f "$tmp" 2>/dev/null
    return 0
}

# plane_emit_bounded <door> <seconds> <batch> -- the batch through the shim,
# WAITED on for at most the bound, then reaped (whole tree): the shape for a
# door that must know whether its record landed but must not hold a watchdog
# tick behind a wedged rung. PLANE_EMIT_LAST_RC = the shim's rc, 143 when
# reaped -- and a reap's fate is UNKNOWN, not "not recorded": a kill before the
# db is a total loss, a kill inside the ingest transaction rolls back, and a
# kill AFTER the commit leaves the row in the plane. This door cannot tell those
# apart, so it says so and COUNTS it (plane_emit_loss) rather than asserting the
# one it cannot know. A retry is never a second row, because ingest dedupes on
# the pre-minted event id -- which is what makes UNKNOWN actionable instead of
# merely honest.
plane_emit_bounded() {
    local door="$1" bound="$2" batch="$3" _pid _rc=0 _deadline
    # WHAT THIS POLLS FOR, because that decides how the granularity may change:
    # the backgrounded shim's EXIT. The wait is bounded so a wedged rung cannot
    # hold a door for a minute, and on the bound the child is killed and the
    # emission disclosed as not recorded.
    #
    # THE BOUND IS A WALL-CLOCK DEADLINE, NOT A COUNT OF SLEEPS, and that is the
    # whole care in this change. Before, `_i -lt bound` with `sleep 1` made the
    # bound a count of assumed-one-second sleeps -- the duration and the unit
    # were the same number by coincidence. Shortening the poll without
    # converting that turns a 10s bound into a fraction of one: measured, the
    # obvious `_max=$((bound*20))` with `_ticks=$((_ticks+20))` per iteration
    # reaps at ~0.5s, so a 1.9s cold-rung child -- the ordinary cost when the
    # socket breaker is armed, which is ~34% of the day on this estate -- comes
    # back rc=143 "not recorded" after succeeding everywhere else. That converts
    # a latency defect into a RECORDING-LOSS defect, which is strictly worse
    # than the floor it removes. A deadline cannot drift that way: the bound is
    # elapsed seconds whatever the poll does.
    #
    # `+ 1` because `SECONDS` is integer and the call may start mid-second, so
    # the wait is [bound, bound+1] and never LESS than bound. Overshooting costs
    # a reaped-anyway child one extra second; undershooting kills a healthy one.
    #
    # DEGENERATE CASE, deliberately safe: if `sleep` rejects fractions the `||`
    # gives the old one-second behaviour with the bound intact. If sleep fails
    # ENTIRELY the loop spins -- but it still exits at the deadline and still
    # does not reap early (measured), so the worst case is a bounded burst of
    # CPU rather than an emission killed mid-flight.
    _deadline=$(( SECONDS + bound + 1 ))
    # All native misses now stage raw events. This caller still ignores the
    # result (emit_fleet_event restores PLANE_EMIT_LAST_RC), and it carries
    # most host traffic, bot-vitals' two per tool call included.
    # For the same reason its class is `background` unless the caller named
    # one (#1693): bot-vitals names `hook`, because a turn waits on it.
    # `9>&-`: the shim never inherits a pane's send lock (#2036). An emit made
    # inside a locked send is waited for, but a shim orphaned by a killed sender
    # would otherwise keep that pane locked until it finished.
    PLANE_EMIT_CLASS="${PLANE_EMIT_CLASS:-background}" \
        "${BASH_SOURCE[0]%/*}/plane-emit.sh" <<<"$batch" >/dev/null 9>&- &
    _pid=$!
    while kill -0 "$_pid" 2>/dev/null && [ "$SECONDS" -lt "$_deadline" ]; do
        # 50ms: the socket rung answers in ~40ms, so a 1s poll spent ~96% of
        # every emission asleep after the work was already done (measured:
        # 1038ms total for a 41ms child). The fork cost does NOT scale with the
        # granularity the way it looks -- the loop only iterates while the child
        # is alive, so the common case costs ONE sleep either way (measured:
        # 1 fork at 40ms, 4 at 200ms, 38 at 1.9s).
        sleep "${PLANE_EMIT_POLL_S:-0.05}" 2>/dev/null || sleep 1
    done
    if kill -0 "$_pid" 2>/dev/null; then
        plane_kill_tree "$_pid"
        _rc=143
        # UNKNOWN, not "not recorded". The older wording asserted the one outcome
        # this door cannot observe, while the contract note above already said
        # the plane may hold the row -- the code contradicted its own comment,
        # and an operator reading "not recorded" during an incident would go
        # looking for a row that is sometimes there. Three outcomes, named.
        echo "$door: plane record reaped at ${bound}s (rung wedged) -- state UNKNOWN:" \
             "the batch may have committed before the kill. Re-emitting is safe" \
             "(ingest dedupes on the pre-minted event id); counted in" \
             "state/plane/.emit-losses" >&2
        plane_emit_loss reap "$door" "bound=${bound}s"
    else
        wait "$_pid" || _rc=$?
    fi
    PLANE_EMIT_LAST_RC=$_rc
    if [ "$_rc" -eq 6 ]; then
        echo "$door: plane STAGED or SPOOLED this batch (rc=6) — durable on disk, NOT in the plane until daemon replay/drain; nothing lost, nothing to retry" >&2
    elif [ "$_rc" -ne 0 ] && [ "$_rc" -ne 143 ]; then
        echo "$door: plane record failed rc=$_rc (door action unaffected)" >&2
    fi
    return 0
}

# plane_tx_event <emitter> <fleet> <carrier> <msg_id> <destination> <state>
#                [extra-json-fragment-with-leading-comma]
# One transmission EVENT OBJECT on stdout — the caller wraps it in a batch.
# fleet and destination are json_escaped here; the optional fragment is the
# callers own pre-built JSON tail (the _plane_ws_event convention).
plane_tx_event() {
    printf '{"event_type":"transmission","emitter":"%s","fleet":"%s","payload":{"msg_id":"%s","attempt_no":1,"carrier":"%s","destination":"%s","state":"%s"%s}}' \
        "$1" "$(json_escape "$2")" "$4" "$3" \
        "$(json_escape "$5")" "$6" "${7:-}"
}

# --- the delivery-JOIN wire proof (chunk P fold F1) -------------------------
# bot_tmux_send computes the SENDER's wire proof (sha256 + byte length of the
# EXACT bytes it put on the wire for the message proper) and exposes it two ways:
# as the globals PLANE_WIRE_SHA256 / PLANE_WIRE_BYTES for an IN-SHELL caller
# (report-back), and — because dispatch-task / briefing / the task CLI send
# through the dispatch.sh SUBPROCESS where a global cannot cross back — written
# to the file named by PLANE_WIRE_OUT. These two helpers are the door's side.

# _read_wire_out <file> — populate PLANE_WIRE_SHA256 / PLANE_WIRE_BYTES from the
# file bot_tmux_send wrote across the dispatch.sh process boundary. Resets them
# first so a prior send in the same process cannot leak a stale proof; an empty
# arg or a missing/empty file leaves them empty (no wire proof recorded).
_read_wire_out() {
    PLANE_WIRE_SHA256=""; PLANE_WIRE_BYTES=""
    [ -n "${1:-}" ] && [ -f "$1" ] || return 0
    local _k _v
    while IFS='=' read -r _k _v; do
        case "$_k" in
            sha) PLANE_WIRE_SHA256="$_v" ;;
            bytes) PLANE_WIRE_BYTES="$_v" ;;
        esac
    done < "$1"
    return 0
}

# _wire_frag <state> — the plane_tx_event tail fragment carrying the wire proof,
# emitted ONLY on a submission-class tmux state (pane_submitted / carrier_queued
# — the states whose bytes reached a pane) and ONLY when the proof is present.
# Leading comma, wire_bytes an unquoted JSON number. Empty otherwise.
_wire_frag() {
    case "$1" in
        pane_submitted|carrier_queued) ;;
        *) return 0 ;;
    esac
    [ -n "${PLANE_WIRE_SHA256:-}" ] && [ -n "${PLANE_WIRE_BYTES:-}" ] || return 0
    printf ',"wire_sha256":"%s","wire_bytes":%s' \
        "$PLANE_WIRE_SHA256" "$PLANE_WIRE_BYTES"
}

# epoch_to_iso_utc <epoch> — THE epoch->ISO-8601-UTC conversion (three prior
# copies disagreed on probe order and failure semantics). BSD date first
# (macOS), then GNU; on failure both branches have failed and the rc
# propagates — callers that want empty-on-failure append || true.
epoch_to_iso_utc() {
    local epoch="$1"
    if date -u -r "$epoch" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null; then
        return 0  # BSD/macOS
    fi
    date -u -d "@$epoch" +%Y-%m-%dT%H:%M:%SZ  # GNU/Linux
}

# --- tmux helpers ------------------------------------------------------------

# Strip control chars and escape sequences dangerous in tmux send-keys.
# Mirrors the clean() policy in dispatch-task.sh so the dispatch ledger
# records what the worker receives — widen both together (parity test:
# tests/test_claudron_query_wedge.py fixed-point case).
sanitize_tmux_input() {
    local input="$1" _esc
    # Strip whole plain-CSI sequences FIRST — once the ESC byte is converted
    # below, only the printable remainder ("[31m") would be left to leak into
    # the sent text. Other escape families (OSC, charset, private-marker CSI)
    # still degrade to space + printable residue; controls are neutralized
    # either way. Literal ESC byte via printf: BSD sed has no \x escapes.
    _esc=$(printf '\033')
    input=$(printf '%s' "$input" | sed "s/${_esc}\[[0-9;]*[a-zA-Z]//g")
    # The two substitutions must stay separate: the outer capture swallows
    # the newline BSD sed appends to an unterminated last line.
    # Two-operand tr -s: controls become spaces rather than being deleted
    # (deletion merges words across newlines: "do x<NL>then" -> "do xthen"),
    # and the resulting runs squeeze to one space.
    input=$(printf '%s' "$input" | tr -s '\000-\037\177' ' ')
    printf '%s' "$input"
}

# Derive tmux session name from bot directory basename (always lowercase).
# BOT_NAME can be mixed-case (display name from fleet.yaml); the directory
# slug is the stable lowercase identifier that dispatch scripts expect.
tmux_session_name() {
    basename "${1:?Usage: tmux_session_name /path/to/bot/dir}"
}

check_tmux_session() {
    local session="${1:?Usage: check_tmux_session <name> [socket]}"
    local socket="${2:-}"
    if [ -n "$socket" ]; then
        bot_tmux "$socket" has-session -t "$session" 2>/dev/null
    else
        "$_TMUX_BIN" has-session -t "$session" 2>/dev/null
    fi
}

# --- Telegram channel bridge state ------------------------------------------

# bridge_state <bot_dir> [pretoken]
# Classify a bot's Telegram inbound bridge — the `bun server.ts` MCP child its
# `claude` spawns from the `--channels` flag. Prints exactly one state; returns
# 0 only for `up`:
#   up        a live `bun server.ts` poller OWNED by this bot (exact, NUL-delimited
#             TELEGRAM_STATE_DIR env match) whose parent is a live `claude`.
#   no_bridge handle + token configured, but no such live owned bridge.
#   no_token  handle configured but no token found for the plugin (it exits
#             before writing bot.pid; a bounce cannot help — escalate, don't heal).
#   no_handle the bot has no Telegram handle (not a channel bot; callers skip).
#   unknown   a candidate poller exists but ownership can't be verified (its
#             /proc/<pid>/environ is unreadable, or this is not Linux). Callers
#             MUST NOT heal on `unknown`.
# The token VALUE is not in bot.conf — only its var NAME (TELEGRAM_TOKEN_ENV_NAME)
# is; the value lives in the .env chain, which keepalive/fleet-pulse never source,
# or in the channel folder. Resolve it IN A SUBSHELL so the caller's env is untouched.
# _bot_named_token
# Set _token to the value of the variable TELEGRAM_TOKEN_ENV_NAME names, or to
# nothing. rc 1 when that is not a variable name (start-bot.sh runs the same case).
_bot_named_token() {
    _token=""
    [ -n "${TELEGRAM_TOKEN_ENV_NAME:-}" ] || return 0
    case "$TELEGRAM_TOKEN_ENV_NAME" in
        [0123456789]*|*[!ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_]*)
            return 1
            ;;
    esac
    _token="${!TELEGRAM_TOKEN_ENV_NAME:-}"
}

# _bot_session_env <bot_dir>
# Set the variables the bot's session gets, as start-bot.sh makes them: it loads
# bot.conf and every .env tier, exports the named token as TELEGRAM_BOT_TOKEN, and
# starts a session that reads the tiers and then bot.conf again. What bot.conf sets
# stands; the exported token stands where no tier and no bot.conf sets that name.
# _token_handed_down is then 1: a session gets it only from a tmux server this
# start created. The Telegram names start empty: those of the caller are not this
# bot's. Call it in a subshell. rc 1 when bot.conf cannot be loaded.
_bot_session_env() {
    TELEGRAM_STATE_DIR="" TELEGRAM_BOT_TOKEN="" TELEGRAM_TOKEN_ENV_NAME="" _token_handed_down=""
    load_bot_conf "$1" >/dev/null 2>&1 || true
    BOT_DIR="$1"
    unset TELEGRAM_BOT_TOKEN
    source_env_tiered 2>/dev/null || true
    if [ -z "${TELEGRAM_BOT_TOKEN+set}" ]; then
        _bot_named_token || true
        TELEGRAM_BOT_TOKEN="$_token"
        [ -z "$_token" ] || _token_handed_down=1
    fi
    load_bot_conf "$1" >/dev/null 2>&1 || return 1
}

# resolve_bot_telegram_token <bot_dir> [--cause]
# Print the token the bot's Telegram plugin runs with, the first there is of:
#   1. the var bot.conf names (TELEGRAM_TOKEN_ENV_NAME), which start-bot.sh
#      exports as TELEGRAM_BOT_TOKEN;
#   2. the TELEGRAM_BOT_TOKEN its session has (see _bot_session_env);
#   3. the one in the channel folder's .env, which the plugin reads when its
#      session has none.
# A bot meant to have no token (bot_expects_no_token) has only the first: one
# that a shared .env holds for other bots does not make it a Telegram bot.
# Runs in a subshell so the calling env is untouched.
# Empty output = no token reaches this bot. The key check (key_checks.py) looks
# in 1 and 3 through the same tiers (env_tiers.py). A TELEGRAM_TOKEN_ENV_NAME
# that is not a variable name gives no token, as an unset one does, with one
# line on stderr that does not repeat it.
# With --cause it prints, in place of the token, `not_a_name` for such a name
# and nothing otherwise, never the token: the daily check names that cause in
# its reason (#2975). It returns 0 either way, as a caller under an ERR trap
# needs inside a command substitution.
resolve_bot_telegram_token() {
    local bot_dir="${1:?Usage: resolve_bot_telegram_token /path/to/bot/dir [--cause]}"
    (
        # NO apostrophes in comments inside subshells scanned by bash 3.2 —
        # see the warning at bridge_state; gate: tests/test_bash_parse.py
        _bot_session_env "$bot_dir" || true
        # The mode is read from the arguments, which a sourced .env never sets.
        if ! _bot_named_token; then
            if [ "${2:-}" = --cause ]; then
                printf 'not_a_name'
            else
                printf 'resolve_bot_telegram_token: TELEGRAM_TOKEN_ENV_NAME is not a variable name, so no token is read through it for %s\n' "$bot_dir" >&2
            fi
        fi
        [ "${2:-}" != --cause ] || exit 0
        if [ -z "$_token" ] && ! bot_expects_no_token "$bot_dir"; then
            _token="${TELEGRAM_BOT_TOKEN:-}"
            [ -n "$_token" ] || _token="$(channel_state_token "${TELEGRAM_STATE_DIR:-}")"
        fi
        printf '%s' "$_token"
    ) || true
}

# bot_token_state <bot_dir>
# Whether the bot's Telegram plugin gets a token, as resolve_bot_telegram_token
# finds it. Prints one of:
#   token    there is one;
#   none     there is none;
#   unknown  a place it looks in could not be read the way the bot's session or the
#            plugin reads it. Never say that such a bot has no token.
bot_token_state() {
    local bot_dir="${1:?Usage: bot_token_state /path/to/bot/dir}"
    if ! _bot_token_places_read "$bot_dir"; then
        printf 'unknown'
    elif [ -n "$(resolve_bot_telegram_token "$bot_dir" 2>/dev/null)" ]; then
        printf 'token'
    else
        printf 'none'
    fi
}

# _lines <text> <regex>: how many lines match. -1 when that could not be asked.
_lines() {
    local count
    # Inside, as install_error_trap says: a count of 0 is no error.
    count="$(printf '%s\n' "$1" | LC_ALL=C grep -cE "$2" || true)"
    printf '%s' "${count:--1}"
}

# rc 0 when bot.conf, every .env tier and the channel folder's .env were each read,
# or proved absent, and hold only what this library reads as their real reader does.
# The session sources a .env as shell; parse_env_file takes it as text. So every
# line must be a comment or ONE assignment that runs nothing and sets nothing else,
# and a line that mentions a name the answer hangs on must give it a plain value.
_bot_token_places_read() (
    [ -r "$1/bot.conf" ] || exit 1
    _bot_session_env "$1" || exit 1
    channel="$TELEGRAM_STATE_DIR"
    conf="$(cat "$1/bot.conf")"
    begin="(^|[^A-Za-z0-9_])"
    # Unless one of them names the folder, the plugin may read one of its own choice.
    [ -n "$channel" ] || exit 1
    names="(TELEGRAM_(BOT_TOKEN|STATE_DIR|TOKEN_ENV_NAME))"
    named="" assigned=1 given=""
    if _bot_named_token && [ -n "$TELEGRAM_TOKEN_ENV_NAME" ]; then
        named="$TELEGRAM_TOKEN_ENV_NAME"
        names="$names|$named"
        given="^[[:space:]]*(export[[:space:]]+)?$named="
    fi
    if [ -n "$_token" ]; then
        assigned="$(_lines "$conf" "$begin$named=")"
    elif [ -n "$TELEGRAM_BOT_TOKEN" ]; then
        # Whether the session has it hangs on who started tmux.
        [ -z "$_token_handed_down" ] || exit 1
    fi
    set="^[[:space:]]*(export[[:space:]]+)?"
    word="('[^']*'|\"[^\"\`\\]*\"|[^][:space:]'\"\`;|&<>()\\])*"
    one="^[[:space:]]*(#.*)?\$|${set}[A-Za-z_][A-Za-z0-9_]*=$word([[:space:]]+(#.*)?)?\$"
    runs='\$[([]|\$\{[A-Za-z0-9_]*[^A-Za-z0-9_}]' # also ${A:=b} and ${A:?b}
    where="$set(HOME|BOT_DIR|FLEET_NAME|FLEET_ROOT|CLAUDLOBBY_ROOT)=" # moves a tier
    mention="^[[:space:]]*(($names)|[^#[:space:]](.*[^A-Za-z0-9_])?($names))([^A-Za-z0-9_]|\$)"
    plain="$set($names)=('[^';|]*'|\"[^\"\`\$\\;|]*\"|[A-Za-z0-9_:/.,@%+=-]*)\$"
    while IFS= read -r row; do
        [ "${row##*$'\t'}" != unresolved ] || continue # this tier does not apply
        path="${row#*$'\t'}"
        path="${path%$'\t'*}"
        case "$path" in /*) ;; *) exit 1 ;; esac
        if [ -f "$path" ]; then
            held="$(trap - ERR; cat "$path" 2>/dev/null)" || exit 1
            case "$held" in *$'\r'*) exit 1 ;; esac
            if [ "${row%%$'\t'*}" = channel ]; then
                # The plugin takes the first line that begins with the name, as it is.
                first="$(grep -m1 '^TELEGRAM_BOT_TOKEN=' "$path" 2>/dev/null || true)"
                first="${first#*=}"
                case "$first" in *[!ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_:.-]*) exit 1 ;; esac
                [ "$first" = "$(channel_state_token "$channel")" ] || exit 1
            else
                all="$(_lines "$held" "")"
                mentions="$(_lines "$held" "$mention")"
                [ "$all" -ge 0 ] && [ "$(_lines "$held" "$one")" = "$all" ] || exit 1
                [ "$(_lines "$held" "$runs")" = 0 ] && [ "$(_lines "$held" "$where")" = 0 ] || exit 1
                [ "$mentions" -ge 0 ] && [ "$(_lines "$held" "$plain")" = "$mentions" ] || exit 1
                [ -z "$given" ] || [ "$(_lines "$held" "$given")" = 0 ] || assigned=1
            fi
            continue
        fi
        [ ! -e "$path" ] || exit 1 # there, and not a file: nobody can tell
        # Not there, unless a folder on the way cannot be searched or a link
        # leads nowhere: climb to the nearest thing that does exist.
        while [ -n "$path" ] && [ ! -e "$path" ]; do
            [ ! -L "$path" ] || exit 1
            path="${path%/*}"
        done
        [ -d "${path:-/}" ] && [ -x "${path:-/}" ] || exit 1
    done < <(env_tier_rows; printf 'channel\t%s/.env\tabsent\n' "$channel")
    # A named token that no file sets is one of the caller: the session may not have it.
    [ "$assigned" -gt 0 ]
)

# channel_state_token <state_dir>
# The Telegram token a channel state dir holds (its .env TELEGRAM_BOT_TOKEN), read
# through the shared restricted parser, which strips one outer quote pair as
# start-bot.sh does (the telegram plugin's own loader keeps a value verbatim).
# THE shell reader for a channel dir's token -- tg-post's page path calls it.
# The key check (key_checks.py) reads the same file through the Python .env
# reader (dotenv.read), which strips one outer quote pair the same way, so the
# path that pages a human and the check that certifies it cannot read the file
# differently (#1771, #1608). In a
# subshell, so none of the file's other keys reach the caller; the parser's
# skipped-line warnings are dropped, so a parser that ever quotes a malformed
# token line again cannot print the token; an unreadable file is simply no
# token, never a failing command the caller's ERR trap would record. Empty
# output = no token there.
channel_state_token() {
    local state_dir="${1:-}"
    [ -n "$state_dir" ] || return 0
    (
        # shellcheck disable=SC2030  # subshell-local by design: never touch the calling env
        TELEGRAM_BOT_TOKEN=
        parse_env_file "$state_dir/.env" 2>/dev/null || true
        printf '%s' "${TELEGRAM_BOT_TOKEN:-}"
    ) || true
}

# bot_expects_no_token <bot_dir>
# True when a bot intentionally runs WITHOUT a Telegram token — a canary or
# throwaway spun to exercise a boot/reaper path, not a real channel bot. Marked
# by EXPECT_NO_TOKEN=1 in its bot.conf. A missing token is a genuine fault for a
# real bot (unmarked — the no_token alert still fires) but the declared, expected
# state for a throwaway, where that same alert is pure bring-up noise. Read from
# bot.conf via bot_conf_get (not the process env) so the verdict is identical in
# fleet-pulse, which classifies bots without sourcing any bot.conf.
bot_expects_no_token() {
    local bot_dir="${1:?Usage: bot_expects_no_token /path/to/bot/dir}"
    [ "$(bot_conf_get "$bot_dir" EXPECT_NO_TOKEN "")" = "1" ]
}

# bridge_state <bot_dir> [pre_resolved_token] [owner_session_pid]
#
# Third argument SCOPES the verdict to one session (#1530). Without it the
# question is "does this BOT have a live bridge", which is what keepalive and
# rolling-restart mean. With it the question is "is this bridge MINE", which is
# what a bring-up gate means -- and the two differ for several seconds on every
# restart, because the outgoing session's poller is still alive and still owns
# the slot while the incoming session is starting. A bot-scoped answer to a
# session-scoped question is what let start-bot.sh log READY for a bridge that
# went dark 3.7s later. Callers passing two arguments or fewer are unaffected.
bridge_state() {
    local bot_dir="${1:?Usage: bridge_state /path/to/bot/dir}"
    local handle state_dir token pidfile pid comm ppid pcomm environ environ_lines args psline _anc _hop _exe
    local want_owner="${3:-}" _claude_pid=""

    handle="$(bot_conf_get "$bot_dir" TELEGRAM_BOT_HANDLE "")" || true
    if [ -z "$handle" ]; then printf '%s' "no_handle"; return 1; fi

    # A hot-loop caller (start-bot readiness) may pass a pre-resolved token as $2
    # to skip re-sourcing the .env chain on every poll (#756); every other caller
    # omits it and resolves here. The token is static .env config, so resolving it
    # once in the caller and threading it in is safe.
    if [ "$#" -ge 2 ]; then token="$2"; else token="$(resolve_bot_telegram_token "$bot_dir")" || true; fi
    if [ -z "$token" ]; then printf '%s' "no_token"; return 1; fi

    state_dir="$(bot_conf_get "$bot_dir" TELEGRAM_STATE_DIR "")" || true
    # shellcheck disable=SC2016  # literal "$HOME" is intended: bot.conf stores it unexpanded
    case "$state_dir" in
        '$HOME'/*) state_dir="$HOME/${state_dir#\$HOME/}" ;;
    esac
    pidfile="$state_dir/bot.pid"
    if [ -z "$state_dir" ] || [ ! -f "$pidfile" ]; then printf '%s' "no_bridge"; return 1; fi

    pid="$(trap - ERR; tr -cd '0-9' < "$pidfile" 2>/dev/null)" || true
    if [ -z "$pid" ]; then printf '%s' "no_bridge"; return 1; fi

    # One ps for the target pid (-ww: no arg truncation). A non-empty line proves
    # the pid is alive and yields comm + ppid + full args in a single call.
    psline="$(ps -ww -o comm=,ppid=,args= -p "$pid" 2>/dev/null || true)"
    if [ -z "$psline" ]; then printf '%s' "no_bridge"; return 1; fi
    read -r comm ppid args <<<"$psline"

    # Footgun guard: a real bridge is a `bun` process running server.ts — never a
    # shell that merely has "server.ts" on its command line (kills phantom counts).
    #
    # The executable comes from `args`, NOT `comm` (#973). macOS `ps` truncates
    # any non-final column to 16 chars, and `-ww` widens only the LAST field —
    # so in this very call (comm,ppid,args) an absolute interpreter path arrives
    # cut mid-word, e.g. /Users/<name>/.bun/bin/bun -> /Users/<name>/.bu, which
    # never matches */bun. Note the stored comm is not itself truncated: `ps -o
    # comm=` alone returns it in full. It is the multi-column format that cuts
    # it, which is why this survived every existing test — the live-bridge tests
    # require Linux /proc, and their force_os="Darwin" case only switches the
    # ownership read, not the host's ps behaviour.
    #
    # The guard's intent is preserved: args is untruncated here, and a shell
    # that merely carries server.ts on its command line still has the shell
    # itself as the first token.
    _exe="${args%% *}"
    case "$_exe" in
        bun | */bun) ;;
        *) printf '%s' "no_bridge"; return 1 ;;
    esac
    case "$args" in
        *server.ts*) ;;
        *) printf '%s' "no_bridge"; return 1 ;;
    esac

    # Ownership: the poller's environment must hold EXACTLY this bot's
    # TELEGRAM_STATE_DIR as a KEY=VALUE entry — never a substring (telegram-data
    # must not match telegram-data-eng). Only the SOURCE of the environment is
    # per-OS; the exact match below is shared. Linux reads the NUL-delimited
    # /proc environ. macOS/BSD has no /proc, so `ps eww` surfaces the environment
    # appended to the command — the portable read that keeps deaf-orphan
    # detection alive for channel bots there (#710), the exact case the lineage
    # walk below exists to catch. Either source unreadable (EACCES, no /proc, a
    # ps with no env support) → unknown; never treat unprovable ownership as ours.
    if [ "$_OS" = "Linux" ]; then
        environ="/proc/$pid/environ"
        if [ ! -r "$environ" ]; then printf '%s' "unknown"; return 1; fi
        environ_lines="$(tr '\0' '\n' < "$environ" 2>/dev/null)"
    else
        # `e` shows the environment, `ww` prevents truncation; split on whitespace
        # so each KEY=VALUE is its own line for the exact match (mirrors the Linux
        # NUL split). A space-bearing value would split — macOS home dirs carry
        # none. Empty (a ps with no env support, or the pid gone) → unknown.
        environ_lines="$(ps eww -p "$pid" 2>/dev/null | tr '[:space:]' '\n' || true)"
        if [ -z "$environ_lines" ]; then printf '%s' "unknown"; return 1; fi
    fi
    if ! grep -qxF "TELEGRAM_STATE_DIR=$state_dir" <<<"$environ_lines"; then
        printf '%s' "no_bridge"; return 1
    fi

    # Lineage: a poller whose `claude` died reparents to a subreaper (the bot's
    # own, systemd --user or init) and delivers nothing while still holding the
    # single-consumer token slot — a deaf orphan that must NOT read `up`. Require
    # a live `claude` ANCESTOR. The telegram plugin's MCP command is `bun … start`,
    # so the real tree is  claude → bun (`bun … start`) → bun server.ts  — `claude`
    # is the GRANDPARENT, reached THROUGH bun spawn-shims, never the poller's direct
    # parent (a direct-parent-only check read `no_bridge` for every healthy bridge).
    # Walk up: bun/sh/bash are transparent spawn-shims (the known set between claude
    # and the poller — extend if the plugin runtime changes) so keep climbing; the
    # FIRST non-shim ancestor decides — `claude` → owned & live, anything else
    # (systemd, init, an unrelated proc) → no_bridge. Stopping at the first non-shim
    # is what stops us chasing an unrelated `claude` higher up. One ps per hop,
    # ppid-first so a spaced comm (`tmux: server`) can't corrupt the next pid;
    # bounded (real depth 2–3) so a malformed /proc can't spin.
    _anc="$ppid"
    pcomm=""
    for _hop in 1 2 3 4 5 6 7 8; do
        [ -n "$_anc" ] && [ "$_anc" -gt 1 ] || break
        psline="$(ps -o ppid=,comm= -p "$_anc" 2>/dev/null || true)"
        [ -n "$psline" ] || break
        _claude_pid="$_anc"                              # the pid we are ABOUT to describe
        read -r _anc pcomm <<<"$psline"                  # _anc advances to the parent
        case "$pcomm" in
            claude | */claude) break ;;                  # live claude ancestor → owned
            bun | */bun | sh | */sh | bash | */bash) ;;  # spawn shim → keep walking up
            *) pcomm=""; break ;;                         # first real ancestor isn't claude → orphan
        esac
    done
    case "$pcomm" in
        claude | */claude) ;;
        *) printf '%s' "no_bridge"; return 1 ;;
    esac

    # Session scope (#1530). `_claude_pid` is the pid the loop was DESCRIBING when
    # it matched, not `_anc` -- the read advances `_anc` to that claude's OWN
    # parent (the tmux server), so comparing `_anc` here would compare a session
    # against a tmux server and never match.
    if [ -n "$want_owner" ] && [ "$_claude_pid" != "$want_owner" ]; then
        printf '%s' "not_mine"; return 1
    fi

    printf '%s' "up"
    return 0
}

# bridge_down_state <bot_dir> [grace_seconds]
# Decide whether an up-bot's Telegram bridge is actionably DOWN. Wraps
# bridge_state with a post-(re)start grace window so a freshly-restarted poller
# (e.g. right after a fleet-wide restart) isn't flagged before it can spin up.
#
# Collapses bridge_state's five states into one verdict:
#   no_bridge | no_token      -> print the state, return 0  (caller alerts)
#   up | no_handle | unknown  -> print nothing, return 1    (no alert)
# `unknown` is never actionable: bridge_state emits it when ownership is
# unprovable (an unreadable environment source — EACCES on /proc, or a ps with
# no env support) and must not be healed OR alerted. macOS is no longer unknown
# by default: its `ps eww` ownership read resolves up/no_bridge like Linux.
# no_token is likewise not actionable for a bot that declares EXPECT_NO_TOKEN=1
# (a canary/throwaway with no token by design) — it collapses to no-alert.
#
# Grace is measured from the data/.spawn marker (touched on every start-bot.sh
# (re)start). A missing marker means no grace — a long-lived bot with a genuinely
# dead bridge still alerts.
bridge_down_state() {
    local bot_dir="${1:?Usage: bridge_down_state <bot_dir> [grace_seconds]}"
    local grace="${2:-300}"
    local spawn_marker="$bot_dir/data/.spawn" spawn_epoch now state

    spawn_epoch="$(stat_mtime "$spawn_marker" 2>/dev/null || echo 0)"
    now="$(date +%s)"
    if [ "$spawn_epoch" -gt 0 ] && [ "$((now - spawn_epoch))" -lt "$grace" ]; then
        return 1 # within post-(re)start grace; poller may still be coming up
    fi

    state="$(bridge_state "$bot_dir" 2>/dev/null || true)"
    case "$state" in
        no_token)
            # Exempt a declared throwaway (EXPECT_NO_TOKEN=1, per the header note);
            # real bots (no marker) still surface as no_token for the caller to alert.
            bot_expects_no_token "$bot_dir" && return 1
            printf '%s' "$state"; return 0 ;;
        no_bridge) printf '%s' "$state"; return 0 ;;
        *) return 1 ;; # up / no_handle / unknown -> not an actionable bridge_down
    esac
}

# --- The channel decision (#2423) ---------------------------------------------
# Each time Claude Code connects a channel plugin's MCP server it decides whether
# to deliver that plugin's messages into the session, and it records the decision
# in the plugin's MCP log and nowhere else (not the transcript, not the pane):
# "Channel notifications registered", or "Channel notifications skipped: <reason>".
# A skip leaves everything else working. The poller runs as the session's child,
# so bridge_state reads `up`, and outbound replies go out, but no inbound message
# reaches the session. Measured on Linux with Claude Code 2.1.304 and 2.1.306: a
# login whose org has not allowed the plugin skips it at every connect, so a
# restart on that login is refused again.
#
# The log's path, its file names and both lines are Claude Code internals, not an
# interface it publishes. If any of them changes, these helpers find no log or no
# decision and answer `unknown`, which no caller reads as ready.

# claude_cwd_slug <dir>
# The name Claude Code gives a cwd in its per-project dirs: the physical path with
# every byte that is not an ASCII letter or digit replaced by "-". The shell twin
# of claudlobby.isolation.transcript_slug, for doors that cannot start Python on
# every tick; tests/test_channel_refused.py holds the two to the same answer. A
# path with non-ASCII characters differs (bytes here, characters there). Prints
# nothing for a dir it cannot enter.
claude_cwd_slug() {
    local cwd LC_ALL=C
    cwd="$(cd "${1:?Usage: claude_cwd_slug <dir>}" 2>/dev/null && pwd -P || true)"
    printf '%s' "${cwd//[!A-Za-z0-9]/-}"
}

# channel_mcp_log <bot_dir>
# The Telegram channel plugin's MCP log for the bot's current session: prints its
# path, or prints why there is none (a path starts with "/", a reason never does)
# and returns 1. It lives under Claude Code's cache dir ($XDG_CACHE_HOME, else
# ~/.cache, on Linux, measured; ~/Library/Caches on macOS, the same convention,
# unmeasured), in a directory keyed by the session's cwd, the bot dir
# (claude_cwd_slug). A session writes one file, named for its UTC start
# (2026-10-21T16-05-25-798Z.jsonl), so the greatest name is the newest session; a
# name of any other shape is not read, and neither is a session that started
# before the bot's spawn marker (data/.spawn, stamped as start-bot.sh starts the
# session; the two are compared by milliseconds), which is a previous session's.
channel_mcp_log() {
    local bot_dir="${1:?Usage: channel_mcp_log <bot_dir>}"
    local slug dir newest spawn floor LC_ALL=C
    local -a logs
    slug="$(claude_cwd_slug "$bot_dir")"
    if [ -z "$slug" ]; then printf 'no bot dir at %s' "$bot_dir"; return 1; fi
    case "$_OS" in
        Darwin) dir="$HOME/Library/Caches/claude-cli-nodejs" ;;
        *) dir="${XDG_CACHE_HOME:-$HOME/.cache}/claude-cli-nodejs" ;;
    esac
    dir="$dir/$slug/mcp-logs-plugin-telegram-telegram"
    # Pathname expansion sorts in the C locale, so the last name is the newest.
    logs=("$dir"/[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]-[0-9][0-9]-[0-9][0-9]-[0-9][0-9][0-9]Z.jsonl)
    newest="${logs[${#logs[@]}-1]}"
    if [ ! -e "$newest" ]; then printf 'no channel MCP log in %s' "$dir"; return 1; fi
    newest="${newest##*/}"
    spawn="$(stat_mtime_ms "$bot_dir/data/.spawn" 2>/dev/null || true)"
    if [ -n "$spawn" ]; then
        floor="$(epoch_to_iso_utc "${spawn%.*}" 2>/dev/null || true)"
        if [ -z "$floor" ]; then printf 'cannot read the session start %s' "$spawn"; return 1; fi
        floor="${floor//:/-}"
        floor="${floor%Z}-${spawn#*.}"
        if [[ "${newest:0:23}" < "$floor" ]]; then
            printf 'no channel MCP log in %s from the session started at %s (newest %s)' \
                "$dir" "$floor" "$newest"
            return 1
        fi
    fi
    printf '%s/%s' "$dir" "$newest"
}

# channel_decision <log>
# Claude Code's last decision in a channel plugin's MCP log, as one line:
#   registered            it delivers the channel's messages
#   refused<TAB>reason    it skipped them; the reason is its own words, cut at the
#                         first quote (a JSON string ends there) and at 300 bytes
#   pending               the log holds no decision yet: the server connects
#                         first, and the decision followed 0.1 to 0.3 s later
#   unknown<TAB>why       the log cannot be read
# A session decides again at every reconnect (a /reload-plugins, a server
# restart), so the last decision is the current one. A decision is matched as
# Claude Code writes it, "debug":"Channel notifications ..." with bare quotes: the
# plugin server's own stderr lands in the same log JSON-escaped, so nothing the
# server prints can pass for one.
channel_decision() {
    local log="${1:?Usage: channel_decision <log>}" decision
    if [ ! -r "$log" ]; then printf 'unknown\tcannot read %s\n' "$log"; return 0; fi
    decision="$(awk '
        {
            i = index($0, "\"debug\":\"Channel notifications ")
            if (i == 0) next
            rest = substr($0, i + 31)
            if (substr(rest, 1, 10) == "registered") v = "registered"
            else if (substr(rest, 1, 7) == "skipped") {
                r = substr(rest, 8); sub(/^:[ ]*/, "", r)
                j = index(r, "\""); if (j > 0) r = substr(r, 1, j - 1)
                sub(/\\$/, "", r)
                v = "refused\t" substr(r, 1, 300)
            }
        }
        END { printf "%s", v }
    ' "$log" 2>/dev/null || true)"
    printf '%s\n' "${decision:-pending}"
}

# channel_refused_report <bot_dir> <log> <reason> <where>
# Raise a refused channel once per session: the critical channel_refused alert
# (emit_failure_alert: a plane event, the manager pane, Telegram) and the marker
# data/.channel-refused, which names the session log it was raised for. Returns 1,
# raising nothing, when the marker already names <log>. The marker is written
# whether or not the alert was delivered, so a host with no alert target is not
# paged on every keepalive tick; debounce_notify is not used, because its re-arm
# window would hold back the alert for another session refused within it.
channel_refused_report() {
    local bot_dir="${1:?Usage: channel_refused_report <bot_dir> <log> <reason> <where>}"
    local key="${2##*/}" reason="$3" where="$4" marker="$1/data/.channel-refused" seen=""
    if [ -f "$marker" ]; then IFS= read -r seen < "$marker" || true; fi
    [ "$seen" != "$key" ] || return 1
    mkdir -p "$bot_dir/data" 2>/dev/null || true
    printf '%s\n' "$key" > "$marker" 2>/dev/null || true
    emit_failure_alert "$(dirname "$bot_dir")" "channel_refused" \
        "${bot_dir##*/} Telegram channel refused by Claude Code ($where): inbound messages never reach the session, while the poller and outbound replies keep working. Claude Code: \"${reason:-no reason given}\". The login refuses the plugin (its account or its org managed settings), so a restart on the same login comes up refused again; allow the plugin for that login." "${bot_dir##*/}" || true
}

# channel_refused_clear <bot_dir>
# Remove the refusal marker once the channel is registered: returns 0 when there
# was one to remove.
channel_refused_clear() {
    local marker="${1:?Usage: channel_refused_clear <bot_dir>}/data/.channel-refused"
    [ -f "$marker" ] || return 1
    rm -f "$marker"
}

# bridge_bringup_verify <bot_dir> <bots_dir> [timeout_seconds]
# One-shot post-boot Telegram-bridge verification for start-bot.sh (Phase 3b/3c).
# "remote-control is active" is a SEPARATE subsystem from the channel poller, so a
# bot can come up ready with a dark bridge — this proves the `bun server.ts` poller
# actually spawned. Polls bridge_state up to <timeout>s (default 45) for `up`; on a
# terminal non-up state it marks + escalates so a silently-dark bridge is loud at
# bring-up.
#
# It NEVER bounces — keepalive owns the heal ladder (Fork F1=b); start-bot only
# verifies, marks, and escalates. The durable data/.bridge-down marker is dropped on
# a verified-missing bridge and cleared whenever bridge_state reads `up` (here, or
# later by any consumer). Escalation is tmux-first via emit_failure_alert (the
# manager nudge is bridge-independent — reporting a dead Telegram over Telegram is
# the circular-escalation hazard). no_token escalates once but drops no marker (a
# bounce can't heal a missing token). Non-channel bots (no_handle) and indeterminate
# ownership (unknown) are silent — never actionable.
#
# Prints one status token for the caller to log:
#   ready | missing:no_bridge | missing:no_token | unknown | no_handle
# With the poller up, Claude Code's channel decision picks one of three (#2423):
# `ready` only for a registered channel, `refused<TAB>reason` for one it skipped
# (alerted once per session through channel_refused_report), and
# `unknown:channel<TAB>why` when no decision can be read, which is not ready.
# bridge_state cannot see a skip: the poller it proves is alive, ours and under a
# live claude either way. The session's log can come after the poller, and the
# decision after the log: one wait covers both, a look each second for up to
# CHANNEL_DECISION_WAIT_S seconds (default 10).
bridge_bringup_verify() {
    local bot_dir="${1:?Usage: bridge_bringup_verify <bot_dir> <bots_dir> [timeout]}"
    local bots_dir="${2:?Usage: bridge_bringup_verify <bot_dir> <bots_dir> [timeout]}"
    local timeout="${3:-45}"
    # Fourth argument scopes the verdict to one session, same contract as
    # bridge_state's third (#1530). This is the SECOND READY-shaped emitter and
    # it needs scoping for the same reason the first did: on 2026-09-10 the gate
    # logged READY at 19:38:02 and THIS function logged `BRIDGE_READY — Telegram
    # poller up` at 19:38:06, both reading the outgoing session's poller, and the
    # second one fired AFTER that poller had already exited at 19:38:05.731.
    # Fixing only the gate would have left the boot still claiming success.
    local owner="${4:-}" vtoken
    # Resolve the token ONCE, not once per poll. Threading it in is also what
    # makes the scoped call below well-formed: bridge_state keys "a pre-resolved
    # token was supplied" on argument COUNT, so passing an empty string as $2 to
    # reach $3 would be read as "this bot has no token" and return no_token for
    # every bot. Resolving here keeps that contract intact -- and a genuinely
    # tokenless bot still resolves to empty, which is the correct no_token.
    vtoken="$(resolve_bot_telegram_token "$bot_dir" 2>/dev/null || true)"
    local marker="$bot_dir/data/.bridge-down" state="" bot_id elapsed=0 heal_note=""
    bot_id="$(basename "$bot_dir")"

    # Poll until `up`, a terminal state, or <timeout>s elapse (always checks at
    # least once). up is success; no_token (token unset) and no_handle (not a
    # channel bot) won't change by waiting, so don't burn the window on them.
    # no_bridge keeps polling — a cold `bun install` may still be writing bot.pid.
    # Count elapsed sleeps rather than reading the clock so the rare dark-bridge
    # poll spawns no per-iteration `date`.
    while :; do
        state="$(bridge_state "$bot_dir" "$vtoken" "$owner" 2>/dev/null || true)"
        case "$state" in
            up | no_token | no_handle) break ;;
        esac
        # not_mine keeps polling deliberately: the outgoing holder may exit and
        # our own poller claim within the window, which is a real recovery.
        if [ "$elapsed" -ge "$timeout" ]; then break; fi
        sleep 1
        elapsed=$((elapsed + 1))
    done

    case "$state" in
        up)
            rm -f "$marker" 2>/dev/null || true
            local log kind detail cwait="${CHANNEL_DECISION_WAIT_S:-10}" cwaited=0
            case "$cwait" in ''|*[!0-9]*) cwait=10 ;; esac
            while :; do
                detail="$(channel_mcp_log "$bot_dir" || true)"
                case "$detail" in
                    /*)
                        log="$detail"
                        IFS=$'\t' read -r kind detail <<<"$(channel_decision "$log")"
                        [ "$kind" = pending ] || break ;;
                    *) kind=unknown ;; # no log of this session yet
                esac
                if [ "$cwaited" -ge "$cwait" ]; then break; fi
                sleep 1
                cwaited=$((cwaited + 1))
            done
            case "$kind" in
                registered)
                    channel_refused_clear "$bot_dir" || true
                    printf '%s' "ready" ;;
                refused)
                    channel_refused_report "$bot_dir" "$log" "$detail" bring-up || true
                    printf 'refused\t%s' "$detail" ;;
                pending)
                    printf 'unknown:channel\tno decision in %s after %ss' "$log" "$cwaited" ;;
                *)
                    printf 'unknown:channel\t%s' "$detail" ;;
            esac ;;
        no_handle)
            printf '%s' "no_handle" ;;
        no_token)
            if bot_expects_no_token "$bot_dir"; then
                # Declared throwaway/canary (EXPECT_NO_TOKEN=1): a missing token is
                # its intended state, so this alert would be pure bring-up noise.
                # A real bot never carries the marker and still escalates below.
                printf '%s' "expected:no_token"
            else
                emit_failure_alert "$bots_dir" "bridge_down" \
                    "$bot_id Telegram bridge no_token at bring-up — token unset; escalate, cannot heal" "$bot_id" || true
                printf '%s' "missing:no_token"
            fi ;;
        unknown)
            printf '%s' "unknown" ;;
        not_mine)
            # A live poller exists and is NOT ours. Our bridge is down, so this
            # escalates like no_bridge -- but names the actual condition, because
            # the remedy differs: nothing failed to spawn, the previous session
            # never released the slot.
            mkdir -p "$bot_dir/data" 2>/dev/null || true
            : > "$marker" 2>/dev/null || true
            emit_failure_alert "$bots_dir" "bridge_down" \
                "$bot_id Telegram bridge not ours at bring-up — a poller is up but owned by another session; inbound dark for THIS session until the holder exits" "$bot_id" || true
            printf '%s' "missing:not_mine" ;;
        *) # no_bridge (or an empty read) — a verified-dark bridge
            mkdir -p "$bot_dir/data" 2>/dev/null || true
            : > "$marker" 2>/dev/null || true
            # Promise only the heal keepalive will actually attempt. Its
            # _bridge_heal is gated on OBSERVABILITY_BRIDGE_HEAL (off fleet-wide),
            # and even when armed the poller is an MCP stdio child of claude — so
            # the sole lever is a full bot bounce, never a gentle in-place respawn.
            # Gate off: inbound stays dark until a restart. Mirror the no_token arm
            # above, which escalates rather than promising a heal it cannot deliver.
            if [ "${OBSERVABILITY_BRIDGE_HEAL:-0}" = "1" ]; then
                heal_note="keepalive will bounce the bot to recover"
            else
                heal_note="inbound dark until restart, manager decides"
            fi
            emit_failure_alert "$bots_dir" "bridge_down" \
                "$bot_id Telegram bridge down at bring-up — poller not delivering (tmux dispatch still works; $heal_note)" "$bot_id" || true
            printf '%s' "missing:no_bridge" ;;
    esac
}

# bridge_fence_write <bot_dir>
# Append a UNIQUE restart-fence marker to the bot's startup.log and echo the
# token. Call this immediately BEFORE the restart, then pass the token to
# wait_bridge_ready — only a BRIDGE_READY written after the marker counts as
# fresh. The token embeds this run's pid + the bot, so it is unique per
# (run, bot) and never collides with a prior run's leftover marker (a new run
# carries a fresh pid). One fence write per bot per run — if a same-run retry is
# ever added, the token needs a per-write discriminator (pid+bot alone cannot
# tell two same-run writes apart).
bridge_fence_write() {
    local bot_dir="${1:?Usage: bridge_fence_write <bot_dir>}"
    local log="$bot_dir/logs/startup.log" token
    token="RR_FENCE_$$_$(basename "$bot_dir")"
    mkdir -p "$bot_dir/logs" 2>/dev/null || true
    printf '%s %s\n' "$(ts_iso)" "$token" >> "$log" 2>/dev/null || true
    printf '%s' "$token"
}

# wait_bridge_ready_state <bot_dir> <timeout_s> <session_pid> <pretoken> [tmux_session] [tmux_socket]
#
# The bring-up readiness poll start-bot.sh ran inline, extracted so its
# ceiling is provably wall-clock (#1573). What it replaced counted PROBES, not
# seconds -- `_rc_iters = timeout_s * 2` assumed every 0.5s-interval probe was
# free, so a configured "90s" ceiling ran for five minutes once bridge_state
# itself got slow under real boot load (measured 2026-09-19: POLL_START
# 18:02:23 to TIMEOUT 18:07:25 against a 90s config). This measures `date +%s`
# against its own start instead of counting laps, so a slow probe shortens how
# many polls fit in the window, never how long the window actually is.
#
# A wall clock can also STEP: a host with no RTC steps its clock forward by
# the whole downtime once NTP syncs after boot, which a naive elapsed-time
# check reads as hours passing between two probes and times out at once.
# Each iteration compares the latest reading against the one before it and
# folds a gap larger than the STEP threshold, or negative, into the start
# time rather than into elapsed, so a step neither times out a live bring-up
# nor is read as negative elapsed time.
#
# That threshold is deliberately NOT the ceiling. It was, and the premise --
# one 0.5s-interval poll can never legitimately take longer than the whole
# ceiling -- is false wherever the ceiling is small: harness/validate-bot-change.sh
# drives the real start-bot.sh with RC_READY_TIMEOUT_S=1, so a probe costing
# 2s there was read as a clock step on EVERY iteration, folded out of elapsed,
# and the loop never expired (measured against a 1s ceiling: still polling
# when it was killed at 130s, having printed nothing). A
# ceiling that can never expire is a holder that never releases -- the exact
# property PR B's admission gate rests on. The threshold is max(timeout_s,
# 60s) instead: 60s still folds the RTC-less host's hour-scale jump (the case
# the fold exists for) and no 0.5s-interval poll reaches it, while a ceiling
# ABOVE 60s keeps its old tolerance. A NEGATIVE delta stays folded whatever
# the threshold -- a backward step is never elapsed time.
#
# Polls bridge_state "$bot_dir" "$pretoken" "$session_pid" every 0.5s (the
# session-scoped question, #1530 -- see bridge_state's own header) until one
# of:
#   up | no_handle                                 -> ready: return 0
#   no_token, and bot_expects_no_token "$bot_dir"   -> ready: return 0 (the
#                                                       read stays in here so
#                                                       the caller keeps one
#                                                       call)
#   no_token, and bot_token_state says none         -> no_token: return 1 at
#                                                       once, as waiting cannot
#                                                       bring one. A token that
#                                                       could not be read keeps
#                                                       the whole wait
#   the tmux pair is given, and the window waits at  -> first_use: return 1 at
#   one of Claude's first-use screens                  once, as it does not get
#   (pane_first_use)                                   past one by itself
#   the tmux pair is given and the session is gone  -> "crashed": return 2,
#                                                       at once, ahead of the
#                                                       poll
#   timeout_s wall-clock seconds elapse             -> the LAST state seen:
#                                                       return 1
# tmux_session/tmux_socket are optional: a caller with no session to police
# (this file's own test suite, driving bridge_state's state machine directly)
# omits them and the crash check is simply skipped.
#
# Prints exactly one state on stdout -- up, no_handle, no_token, first_use,
# not_mine, no_bridge, unknown, or crashed -- and nothing else: no timestamps, no log
# lines. start-bot.sh owns every POLL_START/READY/CRASH/TIMEOUT line and the
# elapsed-time arithmetic they print; this function only answers "is it
# ready, and if not, what did bridge_state last say".
wait_bridge_ready_state() {
    local bot_dir="${1:?Usage: wait_bridge_ready_state <bot_dir> <timeout_s> <session_pid> <pretoken> [tmux_session] [tmux_socket]}"
    local timeout_s="${2:?wait_bridge_ready_state needs a timeout in seconds}"
    local session_pid="${3:-}" pretoken="${4:-}"
    local tmux_session="${5:-}" tmux_socket="${6:-}"
    local state="" started last now delta token_checked=""
    # The clock-step fold threshold, decoupled from the ceiling (see header):
    # max(timeout_s, 60). Digits-only guard so a malformed ceiling falls back
    # to the floor rather than aborting the poll on an arithmetic error.
    local _step_s=60
    case "$timeout_s" in
        ''|*[!0-9]*) : ;;
        *) if [ "$timeout_s" -gt "$_step_s" ]; then _step_s="$timeout_s"; fi ;;
    esac
    started=$(date +%s)
    last="$started"
    while :; do
        if [ -n "$tmux_session" ] && ! check_tmux_session "$tmux_session" "$tmux_socket"; then
            printf '%s' "crashed"
            return 2
        fi
        state="$(bridge_state "$bot_dir" "$pretoken" "$session_pid" 2>/dev/null || true)"
        [ -n "$state" ] || state="unknown"
        case "$state" in
            up | no_handle)
                printf '%s' "$state"
                return 0
                ;;
            no_token)
                if bot_expects_no_token "$bot_dir"; then
                    printf '%s' "$state"
                    return 0
                fi
                # Asked once: the token this loop polls with never changes.
                if [ -z "$token_checked" ]; then
                    token_checked=1
                    if [ "$(bot_token_state "$bot_dir")" = none ]; then
                        printf '%s' "$state"
                        return 1
                    fi
                fi
                ;;
        esac
        if [ -n "$tmux_session" ] && window_first_use "$tmux_socket" "$tmux_session" >/dev/null; then
            printf '%s' "first_use"
            return 1
        fi
        now=$(date +%s)
        delta=$((now - last))
        if [ "$delta" -lt 0 ] || [ "$delta" -gt "$_step_s" ]; then
            started=$((started + delta))
        fi
        last="$now"
        [ "$((now - started))" -ge "$timeout_s" ] && { printf '%s' "$state"; return 1; }
        sleep 0.5
    done
}

# wait_bridge_ready <bot_dir> <ceiling_s> <fence_token> [channel|no_handle|expected_no_token]
# Block until BRIDGE_READY (or the configured no-bridge outcome) is appended to
# the bot's startup.log AFTER <fence_token> — the unique marker
# bridge_fence_write wrote just before the restart. Only a matching outcome
# that follows the marker counts, so a stale one
# from a prior boot can never pass the gate. This is the per-bot gate for a
# serial rolling restart (#689); the caller serializes / halts rather than
# proceed-anyway across the fleet (the #688/#689 mass-restart outage).
#
# A boot that logged its channel refused (BRIDGE_REFUSED) or its channel decision
# unread (BRIDGE_UNVERIFIED) after the marker has answered (#2423): return 1 at
# once, WAIT_BRIDGE_READY_OUTCOME refused or unknown, where a ceiling reached
# returns 1 with the outcome empty. So has one that logged BRIDGE_MISSING
# no_token, when the bot is known to have no token (bot_token_state): outcome
# no_token. A token that could not be read keeps the whole ceiling. And so has one
# that logged FIRST_USE, while its window still waits there: the outcome is
# bot_first_use's line. An earlier start can have logged it after the same marker.
#
# Why a marker, not a byte offset (#696 review, finding 1): log-rotate.sh keeps
# only a line-count tail, so a rotation mid-restart-window invalidates a byte
# offset AND can leave a prior boot's POLL_START…BRIDGE_READY as the "newest"
# pair — a stale line the old byte/last-POLL_START fallback would accept. The
# marker rides the rotated tail with the new lines; if it is ever rotated away
# entirely, nothing matches and the gate fails CLOSED (a timeout, never a
# false-ready). Poll-count, not clock, so a slow bridge spawns no date fork.
#
# Limitation (#696 finding 2, narrow): the marker is written just before the
# restart, so a bot that is ITSELF still mid-boot when rolled (has not reached
# its own BRIDGE_READY) can have its old process append a real BRIDGE_READY after
# the marker before `systemctl restart` reaps it. This is marker-fresh, not
# process-generation-fresh — tracked as a #696 follow-up.
wait_bridge_ready() {
    local bot_dir="${1:?Usage: wait_bridge_ready <bot_dir> <ceiling_s> <fence_token>}"
    local ceiling="${2:-180}" token="${3:?wait_bridge_ready needs a fence token}"
    local outcome="${4:-channel}" log="$bot_dir/logs/startup.log" waited=0 step=3 after
    WAIT_BRIDGE_READY_OUTCOME=
    case "$outcome" in channel|no_handle|expected_no_token) ;; *) return 2 ;; esac
    while :; do
        # Everything after the LAST occurrence of the fence token. A prior boot's
        # lines precede the marker; only what follows it is this restart's.
        # POSIX awk only (index/ORS/printf) — runs on mawk, no GNU extensions.
        after="$(awk -v tok="$token" 'index($0, tok){after=""; seen=1; next} seen{after = after $0 ORS} END{printf "%s", after}' "$log" 2>/dev/null || true)"
        case "$outcome" in
            channel)
                case "$after" in *BRIDGE_READY*) WAIT_BRIDGE_READY_OUTCOME=bridge; return 0 ;; esac ;;
            no_handle)
                # start-bot records this result after its session-scoped poll;
                # a channel bot's generic READY must never satisfy the gate.
                case "$after" in *'READY — non-channel bot, no poller to await'*)
                    WAIT_BRIDGE_READY_OUTCOME=session; return 0 ;; esac ;;
            expected_no_token)
                # A marked canary may have a token after all and reach normal
                # BRIDGE_READY, or intentionally skip its absent token.
                case "$after" in
                    *BRIDGE_READY*) WAIT_BRIDGE_READY_OUTCOME=bridge; return 0 ;;
                    *'BRIDGE_SKIP — no token by design (EXPECT_NO_TOKEN)'*)
                        WAIT_BRIDGE_READY_OUTCOME=session; return 0 ;;
                esac ;;
        esac
        case "$after" in
            *BRIDGE_REFUSED*) WAIT_BRIDGE_READY_OUTCOME=refused; return 1 ;;
            *BRIDGE_UNVERIFIED*) WAIT_BRIDGE_READY_OUTCOME=unknown; return 1 ;;
            *'BRIDGE_MISSING no_token'*)
                if [ "$(bot_token_state "$bot_dir")" = none ]; then WAIT_BRIDGE_READY_OUTCOME=no_token; return 1; fi ;;
            *FIRST_USE*)
                WAIT_BRIDGE_READY_OUTCOME="$(bot_first_use "$bot_dir" || true)"
                [ -z "$WAIT_BRIDGE_READY_OUTCOME" ] || return 1 ;;
        esac
        [ "$waited" -ge "$ceiling" ] && return 1
        sleep "$step"
        waited=$((waited + step))
    done
}

# --- Host-global MCP needs-auth cache (#1358) --------------------------------
# Claude Code records an MCP server whose auth failed in
# <config-dir>/mcp-needs-auth-cache.json, then SKIPS SPAWNING that server on
# every session started afterwards until the entry is evicted. The file is
# HOST-GLOBAL: any bot on the host can write it and every bot reads it.
#
# So one bot disables an MCP estate-wide, and the result is restart-immune BY
# DESIGN -- a restart re-reads the same cache and skips again.
#
# Occurrences, separated by what is FIRST-PARTY here and what is not, because
# the two carry different weight and the distinction is the first thing lost:
#   2026-08-25  measured on this host -- 5 bots, 3 fleets, 35 minutes, survived
#               four restarts by two operators before anyone suspected a SKIP
#   2026-09-10  measured on this host (#1358 comment 5)
#   2026-09-19  REPORTED by another fleet and relayed; a fleet-wide rolling
#               restart stalled on it. NOT verified here -- that host was not
#               readable from this one, and it is the report that widened the
#               trigger beyond a credential-less bot, so it matters that it is
#               carried as a report
#   2026-09-20  measured on this host, while writing this fix: the cache sat
#               armed with plugin:telegram:telegram for ~17 minutes and the
#               first observation below was taken against it
#
# Every time, every instrument said "poller dead" and none said "poller never
# attempted" -- which is the whole cost, and the gap these helpers close.
#
# A PLAIN FILE READ and deliberately nothing more:
#
#   - NO key matching. Every entry is listed, never only a channel-plugin key we
#     recognise. That key is a string Claude Code owns (today
#     plugin:telegram:telegram) and a matcher against it goes SILENT the day it
#     is renamed -- failing closed on the one path whose entire job is to break
#     a silence. Same string-drift trap as #751.
#   - NO attribution. The file is host-global and keeps no history, so which bot
#     wrote an entry is not recoverable from it. Nothing here guesses.
#   - NO causal claim. The caller states what is on disk and what a listed entry
#     means; whether THIS spawn consulted THIS entry is left to the operator,
#     who has the POLL_START line just above it in the same log.
#
# Nothing here can fail its caller: EVERY path returns 0, because this is an
# ADDITIVE diagnostic on an already-failing path and must never be the reason a
# boot aborts. But non-blocking is a claim about AVAILABILITY, not a licence for
# the diagnostic to stay quiet: a condition it could not EVALUATE is reported as
# UNKNOWN, never as silence.

# mcp_auth_cache_path [bot_dir]
# Path to the needs-auth cache the given bot's session consults. Resolves that
# bot's OWN composed CLAUDE_CONFIG_DIR first -- a canary or harness bot is
# pinned to a throwaway config dir, and describing it with the operator cache
# would name a file its session never reads. Then the ambient env, then the
# default. With no bot_dir, answers for the calling environment.
mcp_auth_cache_path() {
    local bot_dir="${1:-}" cfg=""
    if [ -n "$bot_dir" ]; then
        cfg="$(bot_conf_get_path "$bot_dir" CLAUDE_CONFIG_DIR "" 2>/dev/null || true)"
    fi
    [ -n "$cfg" ] || cfg="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
    # A tilde-prefixed value can only come from a hand-edited bot.conf, which the
    # composer forbids -- but left unexpanded it names a path that cannot exist,
    # and this helper would then go SILENT. A silent wrong answer is the exact
    # failure class the line exists to break, so expand it rather than trust the
    # contract. Unquoted pattern: shellcheck reads a quoted tilde as a failed
    # expansion attempt (SC2088), and this is a literal-prefix match on a value
    # read from a file, never an expansion of our own.
    case "$cfg" in \~/*) cfg="$HOME/${cfg#\~/}" ;; esac
    printf '%s/mcp-needs-auth-cache.json' "$cfg"
}

# mcp_auth_cache_note [bot_dir]
# ONE line in one of two shapes, or nothing at all:
#   AUTH_CACHE_ARMED    -- every MCP server the cache lists, and when each was recorded
#   AUTH_CACHE_UNKNOWN  -- the cache could not be read; its contents are UNDETERMINED
#   (nothing)           -- the cache WAS read and lists nothing
# Callers print it verbatim directly after their own failure line.
#
# Silence is reserved for the case where the cache was actually read and holds
# nothing. THEN an operator who does not see a line has learned that this failure
# is NOT the #1358 signature -- which is worth knowing at that moment.
#
# Unreadable, python3-less, unparseable and crashed-parser are NOT that. They are
# "could not look", and reporting them as silence publishes a cannot-look as a
# nothing-found, in the direction nobody audits. That is source_state.py's rule
# ("a reader that cannot reach its source must not return the same thing as a
# reader that found nothing"), and it is the same distinction when() already
# draws one level down when it says `recorded unknown` rather than dropping a
# key. A note withheld because the FILE did not parse is that same silence, one
# level up, on the path that feeds escalation.
mcp_auth_cache_note() {
    local f out rc
    f="$(mcp_auth_cache_path "${1:-}")"
    # ABSENT is the only shape that means "nothing armed". Present-but-unreadable
    # is a different fact with a different remedy, so it must not share absent's
    # answer.
    [ -e "$f" ] || return 0
    if [ ! -r "$f" ]; then
        printf 'AUTH_CACHE_UNKNOWN — could not read %s: present but not readable. This is NOT evidence the cache is clear.\n' "$f"
        return 0
    fi
    if ! command -v python3 >/dev/null 2>&1; then
        printf 'AUTH_CACHE_UNKNOWN — could not read %s: no python3 to parse it. This is NOT evidence the cache is clear.\n' "$f"
        return 0
    fi
    out="$(trap - ERR; python3 -I -B - "$f" 2>/dev/null <<'PY'
import json, os, sys, datetime

path = sys.argv[1]

# Exit 3 = "could not look"; exit 0 with no output = "looked, nothing armed".
# The caller renders the first as AUTH_CACHE_UNKNOWN and the second as silence.
# Collapsing the two is the defect this split exists to prevent, so every
# failure path below picks one DELIBERATELY rather than falling through to 0.
try:
    with open(path) as fh:
        raw = fh.read()
except Exception:
    sys.exit(3)

if not raw.strip():
    sys.exit(0)

try:
    entries = json.loads(raw)
except Exception:
    sys.exit(3)

if not isinstance(entries, dict):
    # A shape we do not recognise cannot be read as "nothing armed" -- we cannot
    # tell what it holds, which is the third state and not the empty one.
    sys.exit(3)

if not entries:
    sys.exit(0)


def when(value):
    """Epoch-ms for an entry, whichever shape the cache uses, else None.

    The observed shape is {"timestamp": <epoch-ms>, "id": "..."}; a bare number
    is accepted too. An unrecognised shape reports `recorded unknown` rather
    than being dropped -- the KEY is the finding, and a key withheld because its
    value did not parse is the silence this whole line exists to break.
    """
    if isinstance(value, dict):
        value = value.get("timestamp")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.datetime.fromtimestamp(value / 1000).astimezone().isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def label(key):
    """The server key, rendered so the record stays ONE line.

    A log line is the contract here: the harnesses select this with grep and so
    does every operator, and a key carrying a newline would split the record in
    two -- the second half landing in the log as an unattributed fragment. So
    whitespace is collapsed rather than trusted. An absurd key is cut with a
    VISIBLE marker, never silently, because a truncation that reads as a whole
    name is worse than a long line.
    """
    key = " ".join(str(key).split())
    return key if len(key) <= 200 else key[:200] + "…(truncated)"


listed = ", ".join(
    "%s (recorded %s)" % (label(k), when(v) or "unknown")
    for k, v in sorted(entries.items())
)
try:
    mtime = datetime.datetime.fromtimestamp(os.stat(path).st_mtime).astimezone().isoformat(timespec="seconds")
except OSError:
    mtime = "unknown"

print(
    "AUTH_CACHE_ARMED — a server listed in the host-global MCP auth cache is SKIPPED at spawn, "
    "not started, and a restart re-reads the same cache and skips again. Listed: %s. "
    "HOST-GLOBAL — any bot on this host can write it and every bot reads it, so this is NOT "
    "evidence about this bot's own credential. Cache: %s (mtime %s). "
    "Remedy: printf '{}' > %s" % (listed, path, mtime, path)
)
PY
    )" && rc=0 || rc=$?
    if [ "$rc" -ne 0 ]; then
        printf 'AUTH_CACHE_UNKNOWN — could not read %s: parser exited %s (unparseable content or a failed interpreter). This is NOT evidence the cache is clear.\n' "$f" "$rc"
        return 0
    fi
    [ -z "$out" ] || printf '%s\n' "$out"
    return 0
}

# --- Per-bot tmux socket isolation ------------------------------------------
# Each bot runs its own tmux server, reached via a private socket name (the
# `-L` argument), so one server's death can only drop one bot — not the whole
# fleet. The socket name is the third bot-identity axis, resolved from a single
# helper exactly as BOT_SERVICE (unit name) and the dir slug (session name) are.

# tmux_socket_for_bot <bot_dir>
# Resolve a bot's private tmux socket name from its identity (SSOT). The socket
# name is the bot's BOT_SERVICE — host-wide unique and fleet-prefixed — so every
# script that can see a bot's dir agrees on its socket. Prefers the explicit
# TMUX_SOCKET field; falls back to BOT_SERVICE for bots whose bot.conf predates
# the field (un-regenerated).
#
# Production guard: an empty result while FLEET_NAME is set is a
# misconfiguration that would collapse every such bot onto one bare socket and
# reintroduce the shared-server SPOF — so fail fast. The bare-id fallback is
# permitted ONLY for the test harness (FLEET_NAME unset), where bots carry no
# service prefix.
tmux_socket_for_bot() {
    local bot_dir="${1:?Usage: tmux_socket_for_bot <bot_dir>}"
    local sock
    sock=$(bot_conf_get "$bot_dir" TMUX_SOCKET "")
    [ -n "$sock" ] || sock=$(bot_conf_get "$bot_dir" BOT_SERVICE "")
    if [ -n "$sock" ]; then
        printf '%s' "$sock"
        return 0
    fi
    if [ -n "${FLEET_NAME:-}" ]; then
        echo "tmux_socket_for_bot: empty BOT_SERVICE for '$bot_dir' while FLEET_NAME is set — refusing a bare socket name that would collide across fleets and reintroduce the shared-server SPOF" >&2
        return 1
    fi
    # Test-harness fallback (no fleet prefix): unique-enough by dir basename.
    printf 'tmux-%s' "$(basename "$bot_dir")"
}

# _resolve_cross_fleet_bot_dir <session>
# Find a bot's directory by session name (= dir basename) across EVERY fleet
# under $CLAUDLOBBY_ROOT/local/*/runtime/bots. This is the cross-fleet fallback
# for tmux_socket_for_session: when a manager dispatches to a peer that lives in
# a sibling fleet (e.g. a top-level orchestrator → a worker in another fleet),
# the peer is absent from the caller's own bots_dir and only a fleet-wide search
# locates it. Echoes the resolved bot dir, or nothing if no fleet owns <session>.
#
# Collision (same bot name owned by >1 fleet): prefer the match whose private
# tmux server is LIVE on its socket — the running peer is the real dispatch
# target. If none are live, warn and pick deterministically (sorted) so the
# result is stable across calls rather than filesystem-glob-order dependent.
_resolve_cross_fleet_bot_dir() {
    require_data_root || return $?
    local session="$1" d matches=()
    for d in "$CLAUDLOBBY_ROOT"/local/*/runtime/bots/"$session"; do
        [ -d "$d" ] && matches+=("$d")
    done
    # Nested vault: a fleet under a system container is one level deeper. The
    # [ -d ] guard drops the literal glob when nothing matches (flat = additive).
    for d in "$CLAUDLOBBY_ROOT"/local/*/*/runtime/bots/"$session"; do
        [ -d "$d" ] && matches+=("$d")
    done
    case ${#matches[@]} in
        0) return 0 ;;
        1) printf '%s' "${matches[0]}"; return 0 ;;
    esac
    local m sock
    for m in "${matches[@]}"; do
        sock=$(tmux_socket_for_bot "$m" 2>/dev/null) || continue
        if [ -n "$sock" ] && bot_tmux "$sock" has-session -t "$session" 2>/dev/null; then
            printf '%s' "$m"
            return 0
        fi
    done
    local pick
    pick=$(printf '%s\n' "${matches[@]}" | sort | head -1)
    echo "_resolve_cross_fleet_bot_dir: session '$session' exists in ${#matches[@]} fleets; none have a live tmux server — picking '$pick' deterministically" >&2
    printf '%s' "$pick"
}

# tmux_socket_for_session <session> [bots_dir]
# Reverse-resolve a socket from a session name (= bot dir basename) for the
# cross-socket call sites that only know the peer's session name (dispatch.sh,
# bot-sweep-cron.sh, the report-back fallback). Resolution order:
#   1. Fast path — the peer in the caller's OWN fleet (sibling dir under
#      [bots_dir], default derived from $BOT_DIR). The overwhelmingly common
#      case; no cross-fleet scan when it hits.
#   2. Cross-fleet fallback — the peer lives in a sibling fleet (cross-fleet
#      dispatch); search every fleet's runtime/bots via _resolve_cross_fleet_bot_dir.
#   3. Unknown peer — preserve original behavior (test-harness socket synthesis
#      when FLEET_NAME is unset, or the production fail-fast on an empty socket).
tmux_socket_for_session() {
    local target
    target=$(trap - ERR; _session_candidate_dir tmux_socket_for_session "$@") || return $?
    tmux_socket_for_bot "$target"
}

# _session_candidate_dir <caller> <session> [bots_dir]
# The ONE session-name -> candidate-bot-dir resolution, shared by
# tmux_socket_for_session and bot_dir_for_session. Always prints the
# candidate path — even when it does not exist — so each caller keeps its
# own miss contract (socket synthesis / fail-fast vs. rc-1 empty).
_session_candidate_dir() {
    local caller="$1"
    # Empty session degrades to rc 2, never a fatal ${2:?} — the expansion
    # fault would kill the calling script from inside command substitution
    # under set -e (silently, when stderr is redirected), and every caller
    # already handles an empty result.
    local session="${2:-}"
    if [ -z "$session" ]; then
        echo "$caller: empty session name" >&2
        return 2
    fi
    local bots_dir="${3:-}"
    if [ -z "$bots_dir" ]; then
        # Prefer the caller's own sibling dir; otherwise fall back to the
        # fleet-aware runtime/bots resolution (CLAUDLOBBY_FLEET / FLEET_NAME).
        if [ -n "${BOT_DIR:-}" ]; then
            bots_dir=$(dirname "$BOT_DIR")
        else
            bots_dir=$(resolve_bots_dir)
        fi
    fi
    # Own-fleet fast path by default; if the peer isn't in the caller's fleet,
    # try the cross-fleet fallback; if that also misses, print the own-fleet
    # path unchanged so an unknown peer hits the caller's original behavior.
    local target="$bots_dir/$session"
    if [ ! -d "$target" ]; then
        local peer_dir
        peer_dir=$(_resolve_cross_fleet_bot_dir "$session")
        [ -n "$peer_dir" ] && target="$peer_dir"
    fi
    printf '%s' "$target"
}

# resolve_peer_socket <explicit_socket> <peer_session> [bots_dir]
# Resolve a peer bot's tmux socket for a cross-socket send: prefer an explicit
# value (the composed MANAGER_TMUX_SOCKET field, however the caller read it),
# else reverse-look it up from the peer's session name. The single home for the
# "explicit field, else reverse-lookup" precedence shared by report-back,
# fleet-pulse, evening-audit, and emit_failure_alert.
resolve_peer_socket() {
    local explicit="$1" session="$2" bots_dir="${3:-}"
    if [ -n "$explicit" ]; then
        printf '%s' "$explicit"
        return 0
    fi
    if [ -n "$_published_alert_members" ]; then
        bot_in_fleet "$session" "$_published_alert_members" || return 1
        tmux_socket_for_bot "$bots_dir/$session"
        return
    fi
    tmux_socket_for_session "$session" "$bots_dir" 2>/dev/null || true
}

# bot_tmux <socket> <tmux-args...>
# The single chokepoint for socket-targeted tmux calls: runs a subcommand
# against the per-bot server identified by <socket> (`tmux -L <socket> ...`).
# One exception: bot_session_spawn has bot-subreaper.py exec the same argv.
# A native start keeps admission FD 9 in its parent shell. The tmux client can
# spawn a persistent server, so close that descriptor only for this child:
# a killed start shell must not leave its shared activation lock in the server.
#
# Unset-socket contract: an empty <socket> while FLEET_NAME is set is refused
# (never `tmux -L ""`, which would silently fall back to the shared default
# server and defeat isolation) — returns non-zero with a stderr error. When
# FLEET_NAME is unset (test harness / pre-fleet), an empty socket passes through
# to tmux's default socket for backward compatibility.
bot_tmux() {
    local socket="${1?Usage: bot_tmux <socket> <tmux-args...>}"; shift
    if [ -z "$socket" ]; then
        if [ -n "${FLEET_NAME:-}" ]; then
            echo "bot_tmux: empty socket while FLEET_NAME is set — refusing 'tmux -L \"\"' (would defeat per-bot isolation)" >&2
            return 2
        fi
        "$_TMUX_BIN" "$@" 9<&-
        return $?
    fi
    "$_TMUX_BIN" -L "$socket" "$@" 9<&-
}

# Create a bot's tmux session under the bot's own child subreaper (#2158): the
# one place start-bot.sh starts a session. The tmux server daemonizes, so it and
# every process the session orphans re-parent to the nearest live subreaper,
# which without one of the bot's own is the user manager that runs every bot: a
# kill aimed at an orphan's parent could stop them all. bot-subreaper.py runs
# the client and stays as that subreaper until its last child is gone. Linux
# only: macOS has no child subreaper, and an orphan there re-parents to launchd,
# PID 1, which a user cannot signal. Fails open: when the subreaper did not run
# the client, the client runs as before, unless the session already exists
# (the subreaper died after its client ran). BOT_SUBREAPER_REPORT says which,
# and a Linux session that did not get its subreaper records
# bot_subreaper_unavailable.
bot_session_spawn() {
    local socket="${1?Usage: bot_session_spawn <socket> <session> <command>}"
    local session="${2?}" command="${3?}" report="" rc=0
    local why="no private socket or release interpreter"
    if [ "$_OS" != Linux ]; then
        BOT_SUBREAPER_REPORT="not used: $_OS has no child subreaper"
        bot_tmux "$socket" new-session -d -s "$session" "$command"
        return
    fi
    if [ -n "$socket" ] && [ -x "${_NATIVE_ADMISSION_PYTHON:-}" ]; then
        report=$("$_NATIVE_ADMISSION_PYTHON" -I -B -S "$_LIB_COMMON_DIR/bot-subreaper.py" \
            "$_TMUX_BIN" -L "$socket" new-session -d -s "$session" -P -F '#{pid}' \
            "$command" 9<&-) || rc=$?
        why="the subreaper did not run the client (exit $rc)"
    fi
    case "$report" in
        subreaper=*" adopted=yes") BOT_SUBREAPER_REPORT="$report"; return "$rc" ;;
        subreaper=*) BOT_SUBREAPER_REPORT="$report" ;;  # the client ran: its status stands
        *)
            BOT_SUBREAPER_REPORT="not used: $why"
            rc=0
            bot_tmux "$socket" has-session -t "=$session" 2>/dev/null \
                || bot_tmux "$socket" new-session -d -s "$session" "$command" || rc=$?
            ;;
    esac
    emit_fleet_event "bot_subreaper_unavailable" "startup" \
        "{\"report\":\"$(json_escape "$BOT_SUBREAPER_REPORT")\"}"
    return "$rc"
}

# bot_subreaper_lost <socket>
# Print `{"server":PID,"parent":"NAME"}` when the bot's tmux server is not the
# child of a process named bot-subreaper: the subreaper died mid-session, or it
# never took its name, so the session's orphans re-parent to the user manager
# again and a kill aimed at an orphan's parent could stop every bot (#2158).
# fleet-pulse.sh records the line as bot_subreaper_missing's data. Prints
# nothing for a healthy server, off Linux (no child subreaper), and whenever it
# cannot tell (no server, an unreadable /proc): no verdict, never an alarm. A
# bad read is taken again a second later, because a subreaper takes its name
# just after it re-executes. Always returns 0.
bot_subreaper_lost() {
    local socket="${1?Usage: bot_subreaper_lost <socket>}" server="" up="" name="" try
    [ "$_OS" = Linux ] && [ -n "$socket" ] || return 0
    for try in 1 2; do
        server=$(trap - ERR; bot_tmux "$socket" display-message -p '#{pid}' 2>/dev/null) || return 0
        case "$server" in ''|*[!0-9]*) return 0 ;; esac
        up=$(trap - ERR; awk '{ sub(/.*\) /, ""); print $2 }' "/proc/$server/stat" 2>/dev/null) || return 0
        case "$up" in ''|*[!0-9]*) return 0 ;; esac
        name=$(trap - ERR; cat "/proc/$up/comm" 2>/dev/null) || return 0
        [ "$name" = bot-subreaper ] && return 0
        [ "$try" = 2 ] || sleep 1
    done
    printf '{"server":%s,"parent":"%s"}\n' "$server" "$(json_escape "$name")"
}

# emit_fleet_event <type> <source> [data_json] [bot_dir] [bot_id]
# Record one fleet event on the plane — the ONE door behind fleet-pulse /
# code-audit-sweep's checks, the keepalive tick's transitions, the vitals hook,
# _tmux_send_miss below and every other claudlobby/_runtime_scripts/ breadcrumb. Best-effort: never
# fails the caller, because startup/observability paths must not abort on a
# record. Identity: explicit bot_dir/bot_id win, else ambient $BOT_DIR/$BOT_ID.
# An explicitly EMPTY bot_dir ("") forces the FLEET-level anchor (bot "fleet")
# and ignores ambient identity — used by _emit_fleet_signal and by
# emit_script_error's host-context (no bot dir) path; with no fleet anywhere
# the anchor is the HOST (fleet "_host", subject_kind host, the hostname — the
# probe's convention), never silence. data_json must be a valid JSON value
# (default {}).
# The event is a SYSTEM event anchored on the bot's actor (by alias, resolved
# at ingest) or, for a fleet-level receipt, on the fleet; stamped UTC so every
# fleet event compares lexically on the stored column; its source_ref is the
# content key of the row exactly as the retired ledgers wrote it
# (fleet-events:sha:<key>) — the readers select fleet events by that prefix,
# never by an event-name list, so the plane's own machinery can never read as
# a fleet event, and the key stayed stable across the F18 closure. The
# emission is WAITED on, bounded (FLEET_EVENT_EMIT_TIMEOUT_S, default 10):
# this door runs inside every claudlobby/_runtime_scripts/ hot path (the keepalive tick's ERR trap
# included) and a wedged rung must never hold a tick for a minute; a reaped
# or failed emission is disclosed as "not recorded" — the shim's spool is the
# durability below that, there is no file. The caller's own PLANE_EMIT_LAST_RC
# is RESTORED afterwards (a report door that emits a send_miss between its
# emit and its own verdict must judge its own emission, never this one).
emit_fleet_event() {
    local event_type="${1:?emit_fleet_event: <type> required}"
    local event_source="${2:-unknown}"
    local data_json="${3:-}"
    # No-colon ${4-…}: an explicitly EMPTY bot_dir stays empty (forcing the
    # fleet-level anchor) instead of falling back to ambient $BOT_DIR.
    local bot_dir="${4-${BOT_DIR:-}}"
    local bot_id="${5-}"
    [ -n "$data_json" ] || data_json='{}'
    if [ -n "$bot_dir" ] && [ -d "$bot_dir" ]; then
        [ -n "$bot_id" ] || bot_id="${BOT_ID:-$(basename "$bot_dir")}"
    else
        # Fleet-level anchor: identity is the explicit bot_id or "fleet" — never
        # ambient $BOT_ID, so a host job's alert is not misattributed to a bot.
        [ -n "$bot_id" ] || bot_id="fleet"
    fi
    # The fleet: a session's FLEET_NAME, else the timer units' CLAUDLOBBY_FLEET
    # (the composer stamps that one; resolve_bots_dir reads the same pair),
    # else — for a bot-anchored call — the bot's own bot.conf.
    # A door run by hand can carry the bot dir and nothing else.
    local _fleet="${FLEET_NAME:-${CLAUDLOBBY_FLEET:-}}" _kind _subj
    if [ -z "$_fleet" ] && [ -n "$bot_dir" ] && [ -d "$bot_dir" ] && [ "$bot_id" != "fleet" ]; then
        _fleet="$(bot_conf_get "$bot_dir" FLEET_NAME "" 2>/dev/null || true)"
    fi
    plane_armed emit_fleet_event || return 0
    local ts _line _batch _detail _src _key _utc _outer_rc="${PLANE_EMIT_LAST_RC:-0}"
    ts=$(ts_iso)
    if [ -n "$_fleet" ] && [ "$bot_id" != "fleet" ]; then
        _kind=actor; _subj="bot:$_fleet/$bot_id"
    elif [ -n "$_fleet" ]; then
        _kind=fleet; _subj="$_fleet"                # the plane's fleet alias is the bare name
    else
        # No fleet anywhere (a host job: disk-monitor, host-health-check, a
        # sibling pull): the HOST is the anchor — the probe's own convention
        # (fleet "_host", subject_kind host, the hostname) — never silence.
        # The old state/events/ file took these lines; the plane takes them now.
        _fleet="_host"; _kind=host; bot_id="host"
        _subj="$(hostname 2>/dev/null || printf unknown-host)"
    fi
    # The row as the retired ledgers wrote it, composed ONCE (printf -v, no
    # fork) for its CONTENT KEY alone — the plane row's provenance.
    printf -v _line '{"ts":"%s","bot":"%s","type":"%s","source":"%s","data":%s}' \
        "$ts" "$bot_id" "$event_type" "$event_source" "$data_json"
    # event_source is the one caller-shaped string; type, fleet and bot are
    # identifiers by construction (a malformed one is refused at ingest and
    # disclosed).
    _src=$(json_escape "$event_source")
    _key=$(sha256_hex32 "$_line" 2>/dev/null || true)
    _utc=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    printf -v _detail '{"source":"%s","legacy_ts":"%s","data":%s}' "$_src" "$ts" "$data_json"
    printf -v _batch '{"events":[{"event_type":"system","emitter":"%s","source_ref":"fleet-events:sha:%s","fleet":"%s","occurred_at":"%s","payload":{"event":"%s","subject_kind":"%s","subject":"%s","data":%s}}]}' \
        "$_src" "$_key" "$_fleet" "$_utc" "$event_type" "$_kind" "$(json_escape "$_subj")" "$_detail"
    local _bound="${FLEET_EVENT_EMIT_TIMEOUT_S:-10}"
    case "$_bound" in ''|*[!0-9]*) _bound=10 ;; esac
    _bound=$((10#$_bound))
    # stderr passes through: a failed or reaped emission is DISCLOSED, that is the contract
    plane_emit_bounded emit_fleet_event "$_bound" "$_batch"
    FLEET_EVENT_RC="$PLANE_EMIT_LAST_RC"
    PLANE_EMIT_LAST_RC="$_outer_rc"
    return 0
}

# fleet_event_commit <type> <source> [data_json] [bot_dir] [bot_id]: the same row
# as emit_fleet_event, for a caller whose next act must follow a RECORDED row.
# rc 0 only on the daemon's committed acknowledgement; anything else is not
# committed and is returned as is: 1 an unarmed plane (PLANE_EMIT_DISABLED=1
# included), 6 a row staged for replay (pending, not readable yet), any other a
# failed or reaped emission.
fleet_event_commit() {
    FLEET_EVENT_RC=1
    emit_fleet_event "$@"
    return "$FLEET_EVENT_RC"
}

# fleet_event_recorded <type> <needle> <since> <bot_id>: reads the plane back.
# rc 0 when a fleet event of <type> from the bot, landed after <since> (an ISO
# instant), holds <needle> in its compact JSON row; 1 when none does; 3 when the
# plane cannot be read, which is never read as empty.
fleet_event_recorded() {
    local type="$1" needle="$2" since="$3" bot="$4" rows
    local fleet="${FLEET_NAME:-${CLAUDLOBBY_FLEET:-}}"
    [ -n "$fleet" ] && [ -n "$bot" ] && [ -n "${CLAUDLOBBY_ROOT:-}" ] || return 3
    rows=$(trap - ERR; python3 -S -E "${BASH_SOURCE[0]%/*}/plane-lookup.py" --root "$CLAUDLOBBY_ROOT" --events \
        --fleet "$fleet" --bot "$bot" --type "$type" --since "$since" 2>/dev/null) || return 3
    case "$rows" in *"$needle"*) return 0 ;; esac
    return 1
}

# _tmux_send_miss <session> <socket> <reason>
# Emit a send_miss event to the plane, attributed to the caller bot (best-effort), plus a
# stderr breadcrumb, so a dropped cross-socket send becomes observable instead
# of silently swallowed. Internal to bot_tmux_send. The sending bot is the
# event's top-level "bot", resolved by emit_fleet_event from BOT_DIR / BOT_ID.
_tmux_send_miss() {
    local session="$1" socket="$2" reason="$3"
    local data
    data=$(printf '{"socket":"%s","session":"%s","reason":"%s"}' \
        "$(json_escape "$socket")" "$(json_escape "$session")" "$reason")
    emit_fleet_event send_miss dispatch "$data"
}

# bot_tmux_send <peer_socket> <session> <text>
# The ONE safe cross-socket send. Prechecks that <session> exists on
# <peer_socket>, sanitizes (sanitize_tmux_input), then hands off to
# pane_send_verified for the settle / Enter / verify-retry. On a miss — empty
# socket, or session absent
# on that socket — it emits a send_miss event + stderr breadcrumb and returns
# non-zero, replacing the old silent `|| true` at every cross-socket call site.
# Residual TOCTOU (the session dying between precheck and send) surfaces as a
# non-zero send-keys exit, logged best-effort by the caller, never swallowed.
bot_tmux_send() {
    local peer_socket="${1?Usage: bot_tmux_send <peer_socket> <session> <text>}"
    local session="${2:?Usage: bot_tmux_send <peer_socket> <session> <text>}"
    local text="${3:?Usage: bot_tmux_send <peer_socket> <session> <text>}"

    if [ -z "$peer_socket" ]; then
        _tmux_send_miss "$session" "$peer_socket" "no-socket"
        echo "bot_tmux_send: no socket resolved for session '$session' — send dropped (logged)" >&2
        return 1
    fi
    if ! bot_tmux "$peer_socket" has-session -t "$session" 2>/dev/null; then
        _tmux_send_miss "$session" "$peer_socket" "no-session"
        echo "bot_tmux_send: session '$session' not found on socket '$peer_socket' — send dropped (logged)" >&2
        return 1
    fi
    local safe
    safe=$(sanitize_tmux_input "$text")
    # chunk P (#1501): the plane routing trailer. When the emitting door set
    # PLANE_MSG_ID (dispatch-task, report-back, briefing-trigger -- the doors
    # that emit a plane communication and send through tmux), append it as
    # a marker on its OWN final line, AFTER sanitize (so sanitize cannot strip
    # the marker) and BEFORE pane_send_verified (so chunk O chunks the whole
    # payload byte-safe and the marker rides the LAST chunk -- surviving the
    # head loss that was #1493's measured failure). The receiver's
    # UserPromptSubmit hook (plane-dispatch-in.sh) recognises the marker,
    # strips it plus any `set +H; ` prefix, and records the byte length + sha256
    # of the message it actually got, keyed to <msg_id> -- which the delivery
    # JOIN compares to the sender's WIRE proof (fold F1), recorded just below.
    # GRAMMAR-GUARDED (a minted msg id only), so a stray env value can never
    # inject a newline or a stray marker glyph into the payload. A send with no
    # PLANE_MSG_ID (a raw human prompt, a keepalive /reload) carries no trailer
    # and is an untracked prompt by design.
    #
    # fold F1 -- the delivery-JOIN wire proof. The receiver used to be compared
    # against body_sha256 (the RAW logical message), but the wire passes the
    # payload through sanitize_tmux_input, so a multi-line / tabbed / double-
    # spaced dispatch read TRUNCATED or ALTERED though fully delivered. Instead,
    # record the sha256 + byte length of the EXACT bytes going on the wire for
    # the message proper -- `safe`, AFTER sanitize and BEFORE the trailer -- and
    # the delivery JOIN compares the receiver's arrival (which is those same
    # bytes) against THIS. body_sha256 is UNCHANGED and untouched here.
    PLANE_WIRE_SHA256=""; PLANE_WIRE_BYTES=""
    local _plane_msg_pat='^msg_[0-9a-f]{32}$'
    if [ -n "${PLANE_MSG_ID:-}" ]; then
        # F6 (fold): the bash `=~ $` anchor matches BEFORE a trailing newline, so
        # a value ending in a newline would pass the pattern and inject one into
        # the payload -- reject any embedded newline outright (defense in depth;
        # not reachable via the mint).
        if [[ "$PLANE_MSG_ID" =~ $_plane_msg_pat ]] && [[ "$PLANE_MSG_ID" != *$'\n'* ]]; then
            # The proof over the pre-trailer wire bytes. Exposed as globals for an
            # IN-SHELL caller (report-back) and, when PLANE_WIRE_OUT is set,
            # written there for a caller across the dispatch.sh subprocess
            # boundary (dispatch-task / briefing / the task CLI). A sha-less host
            # records the trailer but no proof, and the JOIN then stays at
            # unconfirmed rather than fabricating a verdict.
            PLANE_WIRE_SHA256=$(sha256_prefixed "$safe" 2>/dev/null || true)
            if [ -n "$PLANE_WIRE_SHA256" ]; then
                PLANE_WIRE_BYTES=$(printf '%s' "$safe" | wc -c)
                PLANE_WIRE_BYTES=$((PLANE_WIRE_BYTES))
                if [ -n "${PLANE_WIRE_OUT:-}" ]; then
                    printf 'sha=%s\nbytes=%s\n' "$PLANE_WIRE_SHA256" "$PLANE_WIRE_BYTES" \
                        > "$PLANE_WIRE_OUT" 2>/dev/null || true
                fi
            fi
            safe="$safe"$'\n'"⟦plane:${PLANE_MSG_ID}⟧"
        else
            echo "bot_tmux_send: PLANE_MSG_ID '$PLANE_MSG_ID' is not a minted id -- no plane trailer appended" >&2
        fi
    fi
    local rc=0
    pane_send_verified "$peer_socket" "$session" "$safe" || rc=$?
    if [ "$rc" -eq 4 ]; then
        # The proof was prepared before admission, but no bytes crossed the
        # pane. Clear it here: the locked helper runs in a subshell and cannot
        # reset these caller globals or their cross-process output itself.
        PLANE_WIRE_SHA256=""; PLANE_WIRE_BYTES=""
        if [ -n "${PLANE_WIRE_OUT:-}" ]; then
            : > "$PLANE_WIRE_OUT" 2>/dev/null || true
        fi
    fi
    return "$rc"
}

# --- verified pane send -------------------------------------------------------
#
# Default settle window (seconds) between the text keystrokes and the first look
# for them in the box. It no longer guards the Enter: the wait for the payload
# to show does that (#1236), because a busy TUI can outlast any fixed settle. It
# only sets when that wait first looks, so a TUI that draws at once costs one
# capture. Operators override at runtime via PANE_SEND_SETTLE_S (read per call,
# as the KEEPALIVE_* knobs are — never frozen at source time).
#
# 0.3, the value three of the four call sites used, rather than STARTUP_PROMPT's
# 0.5.
_PANE_SEND_SETTLE_DEFAULT=0.3
# Chunk size (BYTES) for the keystroke half of a send, and the pause between
# chunks (#1493). A payload never goes to tmux in one piece any more, and the
# reason is a measured data loss rather than tidiness.
#
# THE MEASUREMENT. Every pane_submitted communication of a week on the estate's
# macOS host, checked head-slice and tail-slice against the RECIPIENT's own
# session transcript: under 1 KB, 182 of 182 arrived whole; over 1 KB, 86 of
# 180. Of the other 94, EIGHTY-FIVE arrived TAIL ONLY — the head gone, taking
# the `[BOTCOMMAND] <manager> | task | …` envelope and the task id with it — 8
# head only, 19 absent. The amount lost is quantised: bodies of 1.3-1.8 K lost
# 1006-1022 chars, bodies of 2.2-2.5 K lost 1818-2036. One or two multiples of
# 1024 BYTES. Every one of those sends is recorded `pane_submitted`, which is a
# sender-side inference; the door recorded a delivery it could not observe.
#
# THE MECHANISM this fits. One `send-keys` writes the whole payload into the
# pane's pty in a single go. The macOS pty input queue is 1024 bytes (TTYHOG).
# The reader is `claude` in raw mode, and Apple's cfmakeraw clears IMAXBEL —
# with IMAXBEL clear the BSD tty layer answers an input-queue overflow by
# FLUSHING the queue, discarding what is buffered, rather than dropping the
# incoming byte. So a reader that has not drained the first 1 KB before the
# writer fills it loses that 1 KB outright. It is a race, which is why the
# whole-rate above 1 KB is 26-65% rather than 0, and it cannot fire below 1 KB,
# which is why that row is 100%. (Linux's line discipline buffers 4 KB and drops
# the NEW bytes on overflow, so the Pi shows the mirror symptom — tail loss
# above 4 KB — of the same primitive.)
#
# A chunk well under the 1024 the queue holds cannot fill it even accounting for
# what the reader has not yet drained, and the settle gives the reader a window
# to empty the queue before the next chunk lands.
#
# 400, not the 900 that limit allowed (#1876), because a stricter one sits in
# the READER. Claude Code's TUI takes any single read() of MORE THAN 800 bytes
# as a paste, and on a session whose server-assigned framing flag is on (the
# fleet's are) it submits the paste inside <pasted_content> tags, which the
# harness tells the model to treat as text the user may not have written. At
# 900 the first chunk of every long dispatch, envelope and task id included,
# arrived framed. Measured by harness/send-size-probe.sh on the Pi (Linux, claude
# 2.1.281): 800 bytes in one read never framed and 801 always did; at 400
# nothing framed at any payload size while the reader kept up. A reader that
# falls behind merges chunks into one read: two merged chunks total 800 and stay
# unframed, three (a reader ~0.3s behind; measured with an injected 0.6s read
# delay) are framed. So the cap lowers the rate, and the receiver's own check,
# "verify, then trust" in the dispatch protocol, covers the rest.
# BOUNDS: Linux only; the threshold is the receiving binary's and bites only
# while that flag is on; macOS is unmeasured, and its 1024-byte queue above is
# the older limit this cap also stays under. The cost is settles: a 2,000-byte
# dispatch now crosses in 5 chunks instead of 3.
#
# PANE_SEND_CHUNK_BYTES=0 restores the legacy single unchunked send-keys. It
# exists for ONE reason — the probe's control arm, which has to drive the real
# primitive in its pre-fix shape or it would be measuring a fixture. It is not
# an operator tuning knob and there is no situation in which a fleet wants it.
#
# Which is exactly why it is a NAMED switch (chunk O fold, F8): the value
# reaches a bot through `fleet.yaml env:` -> bot.conf like every other session
# knob, so "nobody would set this" is a hope rather than a mechanism. It is
# registered in claudlobby/switches.py as the opt-out `pane-send-chunking`, so
# `claudlobby host doctor --switches`, `claudlobby fleet status`'s off-note and the schema
# docs all name it — and the door says so on stderr each time it runs
# unchunked, because a silent restoration of a send that loses data is the
# shape this whole chunk exists to end.
_PANE_SEND_CHUNK_BYTES_DEFAULT=400
_PANE_SEND_CHUNK_SETTLE_DEFAULT=0.15
# The 64 UTF-8 continuation bytes (0x80-0xBF) as one literal string — the
# membership set the splitter tests a candidate boundary byte against. Built
# once at source time with `printf -v` (no fork, no subshell) because the split
# runs on every send on every bot.
printf -v _PANE_UTF8_CONT \
    '\x80\x81\x82\x83\x84\x85\x86\x87\x88\x89\x8a\x8b\x8c\x8d\x8e\x8f\x90\x91\x92\x93\x94\x95\x96\x97\x98\x99\x9a\x9b\x9c\x9d\x9e\x9f\xa0\xa1\xa2\xa3\xa4\xa5\xa6\xa7\xa8\xa9\xaa\xab\xac\xad\xae\xaf\xb0\xb1\xb2\xb3\xb4\xb5\xb6\xb7\xb8\xb9\xba\xbb\xbc\xbd\xbe\xbf'

# _pane_split_bytes <text> <max_bytes>
# Fill the array _PANE_CHUNKS (and _PANE_CHUNK_N with its length) with byte
# slices of <text>, each at most <max_bytes> bytes, whose concatenation is
# <text> byte for byte.
#
# BYTES, not characters, and that is the whole difficulty. The queue this dodges
# counts bytes, so the cap has to be a byte cap — but bash's ${#s} and ${s:i:n}
# count CHARACTERS under a UTF-8 locale, so a naive slice would cap the wrong
# unit and, worse, `${s:i:n}` would silently re-encode. `local LC_ALL=C` puts
# both operators back on bytes for the duration of this function only (measured
# in bash 3.2: the same string reads 13 outside and 17 inside). The locale stays
# local so the send loop below, and tmux with it, runs under the caller's.
#
# A byte cap can land INSIDE a multibyte character, and dispatch bodies carry em
# dashes, arrows and checkmarks routinely. So the boundary is backed off while
# the byte that would START the next chunk is a continuation byte — at most 3
# times, the longest continuation run a valid UTF-8 character has. Still a
# continuation byte after three: the input is not valid UTF-8, no boundary
# exists to find, and the cap is honoured rather than the search running on. The
# `len > 1` guard keeps progress guaranteed for any cap, including one smaller
# than a single character.
#
# NO TWO ADJACENT CHUNKS ARE EVER BYTE-IDENTICAL, and that rule is a measured
# recipient-side defect rather than tidiness (chunk O fold, F2). Measured on
# `claude 2.1.263` / macOS: two identical 900-byte blocks of ORDINARY numbered
# text — not a degenerate one-character filler — arrived 900 bytes SHORT, one
# whole block gone out of the middle; 1200 identical bytes followed by a varied
# tail arrived whole; thirty identical 60-byte lines whose phase did not align
# with the cap arrived whole. So the trigger is exactly `chunk[i] == chunk[i-1]`,
# which any repeated region whose period divides the cap and starts on a chunk
# boundary reaches — 31 identical 60-byte log lines is enough, and a dispatch
# quoting a log or a table gets there without trying.
#
# The remedy is the cheapest one that cannot recur: when the chunk just cut
# equals the one before it, cut one byte shorter and back off again. One
# decrement settles it for good — equality requires equal LENGTHS, so a shorter
# chunk cannot match its predecessor — and a wholly degenerate payload simply
# alternates 900/899. `len > 1` still floors it, so a cap of 1 (no shipped
# configuration has one) keeps its stated bound: adjacent 1-byte chunks may
# repeat, because the alternative is no progress at all.
#
# Pure builtins — no fork per chunk, no python, no iconv. This is on every
# dispatch, every boot, every bot, including the Pi. The rule costs one string
# compare per chunk and nothing at all on the single-chunk sends that are most
# of them.
_pane_split_bytes() {
    local LC_ALL=C
    local text="$1" max="$2"
    local total=${#text} i=0 len back c lim chunk prev=""
    # Cleared, not just re-counted: entries past _PANE_CHUNK_N would otherwise
    # hold a previous payload's bytes for the life of the shell, and keepalive's
    # is a long one.
    _PANE_CHUNKS=()
    _PANE_CHUNK_N=0
    if [ "$total" -eq 0 ]; then
        # An empty payload is still one send. Returning zero chunks would make
        # the caller send NOTHING, turning an empty dispatch into a silent no-op.
        _PANE_CHUNKS[0]=""
        _PANE_CHUNK_N=1
        return 0
    fi
    while [ "$i" -lt "$total" ]; do
        # `lim` is the cap THIS boundary is allowed, and it is what the
        # invalid-UTF-8 fallback honours rather than `max` — otherwise the
        # identical-chunk retry below would hand back the byte it just gave up
        # and loop for ever on a payload that is both degenerate and not UTF-8.
        lim=$max
        while :; do
            len=$lim
            if [ $((i + len)) -lt "$total" ]; then
                back=0
                c=${text:$((i + len)):1}
                while [ "$len" -gt 1 ] && [ "$back" -lt 3 ]; do
                    case "$_PANE_UTF8_CONT" in *"$c"*) ;; *) break ;; esac
                    len=$((len - 1))
                    back=$((back + 1))
                    c=${text:$((i + len)):1}
                done
                # Three back-offs and still mid-character: not valid UTF-8.
                # Honour the cap rather than walking backwards through the
                # whole chunk.
                case "$_PANE_UTF8_CONT" in *"$c"*) len=$lim ;; esac
            fi
            chunk=${text:i:len}
            # The F2 rule. Only an EQUAL chunk retries, and it retries once:
            # `lim` strictly decreases, so the next candidate is shorter than
            # `prev` and cannot match it. This codes around a `claude` TUI quirk
            # (two byte-identical adjacent chunks lose one), so it is pinned to a
            # binary that moves: harness/send-size-probe.sh --filler ident2 is the
            # re-measurement instrument (#1493); re-run it on a claude-major bump.
            [ "$chunk" = "$prev" ] && [ "$len" -gt 1 ] || break
            lim=$((len - 1))
        done
        _PANE_CHUNKS[$_PANE_CHUNK_N]=$chunk
        _PANE_CHUNK_N=$((_PANE_CHUNK_N + 1))
        prev=$chunk
        i=$((i + len))
    done
}

# _pane_send_keys_arg <chunk>
# Set _PANE_SEND_ARG to the argument that makes tmux type <chunk> VERBATIM.
#
# ONE rule, and it is a measurement rather than a precaution. tmux parses its
# argv as a COMMAND LIST, so a `;` that ENDS an argument is a command separator
# and not a character. Measured against tmux 3.6a on a real pane running `cat`:
# `A;` arrived as `A`, `B;;` as `B;`, and a lone `;` as nothing at all — at rc
# 0, silently, so no caller could ever have noticed. Reproduced end to end, a
# 2100-byte payload whose byte 900 was a `;` arrived 2099 bytes long.
#
# The single-send era hid nearly all of it: only the payload's LAST byte was
# ever at risk. Chunking moves the exposure to every boundary — 0.15% of the
# boundaries this repository's own prose produces, and higher for a dispatch
# quoting shell or JS, where `;` is a line ending.
#
# The repair is the escape tmux itself unescapes: drop the trailing `;` and
# append `\;`. Round trips measured on that same pane — `A\;` -> `A;`,
# `a;\;` -> `a;;`, `\;` -> `;`, and `a\\;` -> `a\;`, so a payload whose last two
# bytes are a BACKSLASH and a semicolon round-trips as well, which the raw send
# did NOT (it arrived `a;`, the backslash eaten). A backslash anywhere else is
# already literal (`a\;b` and `a\b` both arrived unchanged), so nothing else is
# touched. The escaped argument is one byte longer than the chunk; at the 900
# cap that is 901 bytes on the wire, still ~120 under the 1024 the pty holds.
#
# Sets a global rather than printing its answer: this runs per chunk on every
# dispatch, every boot, every bot, and a command substitution would fork for it.
_pane_send_keys_arg() {
    _PANE_SEND_ARG="$1"
    case "$_PANE_SEND_ARG" in
        *\;) _PANE_SEND_ARG="${_PANE_SEND_ARG%\;}\\;" ;;
    esac
}

# Drop the payload the last split left resident. _PANE_CHUNKS has to be a global
# — bash 3.2 has no way to hand an array back — so without this the bytes of the
# last thing a bot sent stay live for the whole life of the shell, and
# keepalive's is a shell that runs for the life of the host.
_pane_forget_chunks() {
    unset _PANE_CHUNKS
    _PANE_CHUNK_N=0
}

# _pane_send_partial <session> <idx> <n>
# A chunk failed mid-payload (chunk O fold, F6): <idx> chunks are already typed,
# no Enter has gone, and the residue sits in the input box where the NEXT send
# will concatenate onto it.
#
# Disclosed, never repaired here. The obvious clear is a `C-c`, and a second
# Ctrl-C in Claude Code EXITS the session — a failure path that can kill a bot
# is worse than the residue it tidies. The verify/recovery path above already
# owns what happens next; this rung owns the record, which the residue otherwise
# leaves nowhere at all.
#
# send_miss, not a new event name: the send did NOT land, which is exactly what
# fleet-pulse's escalation reads that event to mean. send_retry is the opposite
# case — the payload reached the pane and only the Enter was swallowed — and
# blurring the two would misroute both.
_pane_send_partial() {
    local LC_ALL=C
    local session="$1" idx="$2" n="$3"
    local k=0 bytes=0
    while [ "$k" -lt "$idx" ]; do
        bytes=$((bytes + ${#_PANE_CHUNKS[$k]}))
        k=$((k + 1))
    done
    printf 'pane_send: chunk %s of %s failed -- %s bytes left unsubmitted in the box\n' \
        "$((idx + 1))" "$n" "$bytes" >&2
    emit_fleet_event send_miss dispatch \
        "$(printf '{"session":"%s","reason":"chunk-send-failed","partial":"%s/%s","unsubmitted_bytes":%s}' \
            "$(json_escape "$session")" "$((idx + 1))" "$n" "$bytes")"
}

# _pane_send_payload <socket> <session> <text>
# The keystroke half of a send: <text> into the pane, chunked, no Enter. The one
# home for it, so pane_send_verified and the repair path below cannot diverge on
# how a payload reaches a pty.
#
# `-l --` on every chunk. `-l` is load-bearing on its own, independent of the
# chunking: without it tmux looks the argument up as a KEY NAME first, so a
# chunk that happens to spell one ("Enter", "Space", "BSpace") would be sent as
# that key instead of as its characters — a hazard the single-send shape hid
# only because a whole dispatch never spells a key name, and one that slicing a
# payload into 900-byte pieces does not create but does make thinkable. `--`
# ends option parsing so a chunk beginning with `-` is text, not a flag. Byte
# transparency of the pair was verified against tmux 3.6a on a real pane
# (backslashes, quotes, `$`, backticks and multibyte all round-tripped identical).
_pane_send_payload() {
    local socket="$1" session="$2" text="$3"
    local max="${PANE_SEND_CHUNK_BYTES:-$_PANE_SEND_CHUNK_BYTES_DEFAULT}"
    # A malformed knob falls back to the default rather than aborting a send:
    # this runs inside startup and watchdog paths, and a typo in an env file
    # must not be able to strand a bot.
    case "$max" in ''|*[!0-9]*) max=$_PANE_SEND_CHUNK_BYTES_DEFAULT ;; esac
    max=$((10#$max))
    if [ "$max" -le 0 ]; then
        # The pre-#1493 shape, including the absent -l. The probe's control arm
        # has to exercise the primitive as production ran it; a control that
        # differs anywhere is measuring something else.
        #
        # ONE deliberate difference (chunk O fold, F1): the trailing-`;` guard
        # applies here too. The pre-fix primitive had that bug on the payload's
        # LAST byte, and leaving it in would make the control measure a `;` as
        # well as the pty queue — two mechanisms, one number.
        #
        # An off switch says so out loud (F8). PANE_SEND_CHUNK_BYTES reaches a
        # bot through `fleet.yaml env:` -> bot.conf, so a fleet can restore the
        # pre-fix send without meaning to; a silent no-op is how a disarmed door
        # reads as a broken one.
        printf 'pane_send: chunking OFF (PANE_SEND_CHUNK_BYTES=0) -- sends over 1 KB can lose their head on macOS\n' >&2
        _pane_send_keys_arg "$text"
        bot_tmux "$socket" send-keys -t "$session" "$_PANE_SEND_ARG"
        return $?
    fi
    _pane_split_bytes "$text" "$max"
    local idx=0
    local settle="${PANE_SEND_CHUNK_SETTLE_S:-$_PANE_SEND_CHUNK_SETTLE_DEFAULT}"
    # Validated for the same reason the cap is, and one direction further: a
    # `sleep` that rejects its argument returns non-zero, and `[ ] || sleep` is
    # a compound whose failure ABORTS the caller under set -e — so a typo in an
    # env file would strand a bot half way through a payload rather than merely
    # mistiming it. Digits with at most one decimal point; anything else is the
    # default.
    case "$settle" in
        ''|*[!0-9.]*|*.*.*|.) settle="$_PANE_SEND_CHUNK_SETTLE_DEFAULT" ;;
    esac
    while [ "$idx" -lt "$_PANE_CHUNK_N" ]; do
        # Between chunks only. A single-chunk payload — every send under the cap,
        # which is most of them — pays nothing at all for this. It is half the
        # mechanism, not a garnish: the cap keeps a chunk from FILLING the pty
        # queue and this is what gives the reader time to empty it, so
        # tests/test_pane_send_verified.sh counts the calls (a mutant that
        # deleted this line passed the whole suite before it did).
        [ "$idx" -eq 0 ] || sleep "$settle"
        _pane_send_keys_arg "${_PANE_CHUNKS[$idx]}"
        if ! bot_tmux "$socket" send-keys -t "$session" -l -- "$_PANE_SEND_ARG"; then
            _pane_send_partial "$session" "$idx" "$_PANE_CHUNK_N"
            _pane_forget_chunks
            return 1
        fi
        idx=$((idx + 1))
    done
    _pane_forget_chunks
    return 0
}
# Verify budget: how long to let the input box clear on its own before
# concluding the Enter was swallowed, as a poll interval x a tick count (both
# named, so the resulting budget is readable here rather than only derivable
# from the loop). Polled, not slept: a submit that lands on the first tick costs
# 0.2s and one capture-pane, where a fixed post-Enter sleep pays its full length
# every time. Override via PANE_SEND_VERIFY_TICKS.
#
# Honest accounting, since one number does not cover every caller: this is a net
# WIN on cold start (start-bot's two sends drop from 2.1s to 1.0s) and a small
# LOSS on the cross-socket dispatch path, which previously did not capture the
# pane at all (0.3s and 0 captures; now 0.5s and 2,
# the look before the Enter and one verify tick). That cost buys dispatch the
# retry — the stuck-payload failure that motivated this was observed on exactly
# that path, so exempting it to save 0.2s would exempt the reported bug.
_PANE_VERIFY_POLL_S=0.2
_PANE_SEND_VERIFY_TICKS_DEFAULT=5
# How long the send waits, after the keystrokes, for the input box to SHOW the
# payload before it presses Enter (#1236), in _PANE_VERIFY_POLL_S ticks: 50 x
# 0.2s = 10s. Override via PANE_SEND_SHOWN_TICKS. Polled, so a TUI that draws
# the text at once costs one capture; the budget only bounds how long a stalled
# one is given before the Enter is withheld rather than sent blind. Measured
# first paint on an idle bot is 62-228ms; under load the TUI can take longer,
# which is the whole defect, so this is generous rather than tight.
_PANE_SEND_SHOWN_TICKS_DEFAULT=50
# How many Enters a send presses in all (#1236): the first, then one more after
# each verify window in which the box still shows the payload. Override via
# PANE_SEND_ENTER_TRIES. A box keeps the text past an Enter that met a CR
# already held there: idle, that Enter strips the CR and stops for review, and
# the next sends (held-startup-prompt repro, 20 of 20); mid-turn, one such Enter
# changed nothing visible and the next queued the message (a live case). Past
# the last Enter the send reports the text unsubmitted instead of counting it
# sent. A spare Enter is harmless,
# measured on claude 2.1.285: on an empty box it does nothing, idle or mid-turn,
# with a message queued or not, and four Enters piled up behind a stopped TUI
# and read together submitted the text once (2 of 2 idle, 1 of 1 mid-turn).
_PANE_SEND_ENTER_TRIES_DEFAULT=4
# A send past a few hundred characters is rendered as a collapsed placeholder
# instead of the literal text, so no text probe can see an unsubmitted large
# payload. Matching the placeholder is what lets a stuck dispatch — the failure
# this helper exists for — be detected at all.
#
# Claude Code writes "[Pasted text #N]", or "[Pasted text #N +M lines]" when the
# block has line breaks ("+1 line" for one). The box wraps it as it wraps words,
# so its readers drop every blank first and one drawn over two rows reads as one
# on a single row (#3309). The marker is its start; the pattern is the whole of
# it, M as group 2, with bracket expressions because awk -v eats backslashes.
_PANE_PASTE_COLLAPSE_MARKER='[Pastedtext'
_PANE_PASTE_CHIP_RE='[[]Pastedtext#[0-9]+([+]([0-9]+)lines?)?[]]'
# RETIRED (#1082). This was a fixed-length prefix meant to dodge the input box's
# wrapping — "a probe beyond this straddles a wrap point and cannot match any
# single rendered line". The reasoning was right and the remedy could not work:
# the box WORD-wraps, so the first rendered line is a variable length that can
# fall BELOW any constant chosen here. Measured at 55 chars against this 60, on a
# payload sitting plainly in the box. A constant cannot track a moving wrap point.
#
# pane_shows_payload now reverses the containment and takes the FULL payload, so
# there is nothing left to truncate. Kept as a tombstone rather than deleted
# silently: the next person to hit a wrap problem should find out that a prefix
# probe was tried and why it failed, not reinvent it.

# Readiness budget: how long to wait for the TUI to draw its input box before
# sending into it (#860). Sized off the measured draw, not a guess — a
# production-shaped bot (plugins + MCP servers + channels) takes 10-19s to
# render its box (harness/boot-strand-sampler.sh t_glyph), while start-bot injects
# at 3-9s, so the payload was routinely typed into a pane that could not yet
# receive it. 45s leaves headroom for a loaded host booting several bots at
# once. A coarser poll than the verify's: this waits out whole seconds of
# startup, and per-tick forks land while every bot on the box is starting
# (documentation/runbooks/audit-cold-start-timing.md).
# Opt-in, not on by default, and the distinction is the whole altitude of this
# gate: a send is only ever LOST into a pane whose TUI has not drawn, and the
# only caller that injects into a possibly-undrawn TUI is start-bot on a cold
# boot. Every other caller of pane_send_verified — report-back/dispatch via
# bot_tmux_send, keepalive's reload, bot handoff via pre-stop-handoff.sh
# --explicit — targets an already running bot whose box exists by definition,
# so for them the wait is pure downside: an empty capture (a stubbed tmux, a
# session dying mid-send) is indistinguishable from pre-draw, and waiting it
# out would block a worker's report-back for the whole budget. Measured the
# hard way — defaulting this ON put a 45s block on report-back.sh and timed
# out its contract test.
_PANE_READY_POLL_S=0.5
_PANE_READY_TICKS_BOOT=90

# Readiness verdicts — what pane_await_input_box observed BEFORE the send. A
# glyph-less pane has two causes with opposite correct responses (mid-turn,
# where retrying would inject into a working session, and box-never-drawn,
# where the payload is gone and only a resend recovers it), and a capture cannot
# tell them apart. It cannot because a pane capture has no past — Claude Code
# renders in the alternate screen buffer (measured: alternate_on=1,
# history_size=12, so every -S depth flag against a bot pane is inert), and a
# capture only ever answers "what is true right now".
#
# So a signal from before the send has to carry the memory, and since #1236 two
# do. The wait before the Enter SEES the payload in the box, and that sighting
# is what lets the verify read an empty box, or a glyph-less one, as a submit.
# This latched verdict is what sets the wait itself: never-drawn gets the longer
# budget and the one resend, and is recorded as send_blind; drawn, unwaited and
# unverified are recorded alike and treated alike.
# The wait for the payload to show, for a send whose box never drew, in
# _PANE_VERIFY_POLL_S ticks (60 x 0.2s = 12s), in place of the shown budget
# above. Longer because it asks a second question first: the shown budget waits
# for a drawn box to render the text, this one first waits for the box to
# appear at all, a 10-19s question (measured), and its one resend has to land
# and render after that. Only reachable on an armed cold boot whose box already
# missed the whole 45s readiness budget, so the added wait lands on an
# already-pathological boot and never on a healthy one.
_PANE_RECOVER_TICKS_DEFAULT=60

_PANE_BOX_DRAWN='drawn'            # glyph seen before sending — the box existed
_PANE_BOX_NEVER='never-drawn'      # armed, polled the whole budget, pane stayed empty
_PANE_BOX_UNVERIFIED='unverified'  # armed but unclassifiable (content without a glyph, or capture failed)
_PANE_BOX_UNWAITED='unwaited'      # wait not armed — no observation, so no opinion
# Prompt-glyph anchor. Alternation rather than a [>❯] bracket expression so the
# multibyte glyph stays one literal byte sequence under any locale — byte-safe by
# construction rather than by luck. _IDLE_PATTERN_BASE below spells it the same
# way, for the same reason (#2072).
_PANE_INPUT_GLYPH_RE='^[[:space:]]*(>|❯)'
# The top border of an input box taller than the pane. Claude Code keeps the
# box's last rows in view and draws "↑ N more" inside its top border, at the
# left (the session label sits at the right); the hidden rows above include the
# prompt line. Matched under LC_ALL=C as bytes: the group keeps the rule
# glyph's three bytes together (no interval: mawk has none).
_HELD_MARK_RE='^(─)+ ↑ [0-9]+ more '

# pane_input_region <pane_text>
# The input-box slice of a captured pane on stdout: the last prompt-glyph line
# through the end of the capture.
#
# Anchored to the glyph rather than taken at a fixed tail depth because the
# number of lines BELOW the input line is variable — box border, hint line and
# mode footer at rest, more while an agent tree is drawn — so no fixed depth
# reaches the input line in every state. A depth padded for the worst case
# instead reaches UP into the transcript, where a cleanly-submitted command is
# still visible, and would re-fire Enter at an already-idle prompt.
#
# Empty output when the pane has no prompt glyph at all. That alone does not
# mean nothing sits unsubmitted: a box taller than the pane has lost its prompt
# line, and the send reads that box's bottom edge instead
# (pane_box_end_shows_payload, #2669).
#
# One awk pass, not grep|tail|cut to find the anchor plus a second serialization
# through sed to re-slice the same text: this runs per poll tick, and the
# cold-start bottleneck is CPU, not IO (documentation/runbooks/audit-cold-start-timing.md)
# — forks here land while every bot on the box is starting at once.
pane_input_region() {
    printf '%s\n' "$1" | awk -v re="$_PANE_INPUT_GLYPH_RE" '
        { line[NR] = $0; if ($0 ~ re) last = NR }
        END { if (last) for (i = last; i <= NR; i++) print line[i] }'
}

# pane_holds_unsubmitted <pane_text> <probe>
# Returns 0 when the input box still holds an unsubmitted payload: <probe> is
# visible inside it, or the box shows the collapsed-paste placeholder.
#
# Positive evidence only. A cleanly-submitted send leaves the box empty and
# matches neither, and a send that was QUEUED against a busy pane leaves only
# the TUI's own hint text there, which matches neither either — so the retry
# cannot fire on a send that actually landed.
# The same predicate as pane_shows_payload, narrowed to the input region: "is it
# still pending" is "is it visible" asked of the box alone. Delegating rather than
# repeating the match keeps one home for what counts as the payload — the literal
# text or the collapsed-paste placeholder — so the two can never disagree about it.
# An empty box is asked first (_pane_box_is_empty): it holds nothing, whatever its
# hint or the lines under it say.
# ── #1236 verify-tick instrumentation ────────────────────────────────────────
# INSTRUMENT ONLY. Nothing below changes a single decision pane_send_verified
# makes; it records why the decision came out the way it did.
#
# The question it was built for: the verify used to exit clean on the FIRST tick
# where pane_holds_unsubmitted returned false -- production had zero send_retry
# across 19 stranded bots, and the sampler reproduced it at ~1-in-3 under load
# -- and nobody knew WHY the predicate returned false. Three candidates: render
# lag at tick 1, the _PANE_MIN_VISIBLE_MATCH floor, chrome the stripper misses.
# Its run could not tell them apart: clean boots read the same empty box at
# tick 1 as held ones. The mechanism came from a reproduction instead: a busy
# TUI that reads the text and its Enter in one read keeps the Enter as an
# invisible character, and the prompt stays held (20 of 20 holds, 0 of 4
# controls). The send now waits for the payload to show before its Enter, so
# the first not-held tick follows a held one; the trace still records the
# verify ticks as raw frames for offline analysis. Keep the capture path
# until its replacement covers the frame and predicate checks.
#
# OFF BY DEFAULT AND OFF MEANS OFF. PANE_VERIFY_TRACE unset costs one parameter
# test per tick: no capture, no fork, no write. This matters more than tidiness
# because instrumenting a race can MOVE it, and the hot path under suspicion is
# exactly the one being measured. The tick loop already captures the pane, so
# the trace reuses that frame rather than adding a capture-pane fork per tick.

# _pane_trace_candidate <pane_text> <payload>
# Which of the three candidates explains this frame, as one token.
#
# Mirrors pane_shows_payload step for step, and tests/test_pane_verify_trace.sh
# asserts the two never disagree across the whole pane-fixture corpus -- a
# reconstruction that drifts from the decision it explains is worse than none.
#
#   no-region      no prompt glyph at all: the box is not drawn yet
#   empty-box      glyph present, nothing or only a hint after it
#   below-floor    text present, ALL of it under the floor
#   not-substring  text at or over the floor, none of it part of the payload
#   held           the predicate sees the payload
#
# empty-box is split from below-floor deliberately. The floor candidate is about
# a PARTIALLY painted box being skipped; a box with nothing in it is not that,
# it is either render lag or a genuine submit. Folding them together would blur
# the exact two the instrument exists to separate.
_pane_trace_candidate() {
    local pane="$1" payload="$2" region line stripped floor first="" seen_first=0
    region=$(pane_input_region "$pane")
    if [ -z "$region" ]; then
        # A box taller than the pane, read as pane_holds_unsubmitted reads it (#2669).
        if [ -n "$payload" ] && pane_box_end_shows_payload "$pane" "$payload"; then
            printf 'held'
        else
            printf 'no-region'
        fi
        return 0
    fi
    if _pane_box_is_empty "$region" "$payload"; then printf 'empty-box'; return 0; fi
    if _pane_shows_paste "$region"; then printf 'held'; return 0; fi
    [ -n "$payload" ] || { printf 'no-payload'; return 0; }
    floor=$_PANE_MIN_VISIBLE_MATCH
    [ "${#payload}" -lt "$floor" ] && floor=${#payload}
    # HELD is decided exactly as pane_shows_payload decides it -- any line at or
    # over the floor that is part of the payload. That equivalence is asserted
    # over the whole fixture corpus and must not drift.
    while IFS= read -r line; do
        stripped=$(_pane_strip_chrome "$line")
        if [ "$seen_first" -eq 0 ]; then first="$stripped"; seen_first=1; fi
        if [ "${#stripped}" -ge "$floor" ]; then
            case "$payload" in *"$stripped"*) printf 'held'; return 0 ;; esac
        fi
    done <<EOF
$region
EOF
    # NOT held. Which candidate is judged on the INPUT LINE, not on the region,
    # and that is a correction the first real strand forced. The region runs
    # from the glyph line to the bottom of the pane, so it always also contains
    # the box border and the mode footer -- measured at 80 and 77 chars on a
    # real stranded boot. Both clear the 12-char floor and neither is part of
    # any payload, so judging on the region made `not-substring` fire on every
    # not-held frame and swallow the empty-box case underneath it. Chrome that
    # is ALWAYS present cannot discriminate anything; only the line the payload
    # would occupy can. The trace retains the raw frame for an independent
    # reading when this rule gets it wrong.
    if [ -z "$first" ]; then printf 'empty-box'
    elif [ "${#first}" -lt "$floor" ]; then printf 'below-floor'
    else printf 'not-substring'; fi
    return 0
}

# _pane_verify_trace <tick> <box> <pane_text> <payload>
# Record one verify tick. Always rc 0 -- a tracer that could fail is a tracer
# that can change an outcome.
#
# TWO printf REDIRECTS AND NOTHING ELSE, and that is the entire design. The
# first version of this did the strip/floor/substring analysis inline and cost
# **202ms per tick against a 200ms poll interval** -- measured, not feared. It
# more than doubled the tick period, on the exact hot path whose timing is the
# thing under suspicion. Running the control with that in place would have shown
# the strand suppressed and implicated timing, when the instrument caused it.
#
# So the tick does the cheapest thing that loses no information: dump the raw
# frame, as the look got it from pane_capture. Derive any fields offline from
# those bytes. No forks, no subshells,
# no command substitution: those are what cost the 202ms.
_pane_verify_trace() {
    [ -n "${PANE_VERIFY_TRACE:-}" ] || return 0
    printf '%s' "$3" > "$PANE_VERIFY_TRACE/tick-$1.pane" 2>/dev/null
    printf '%s\t%s\n' "$1" "$2" >> "$PANE_VERIFY_TRACE/ticks.tsv" 2>/dev/null
    return 0
}

pane_holds_unsubmitted() {
    local region
    region=$(pane_input_region "$1")
    # No prompt line in view: a box taller than the pane (#2669).
    [ -n "$region" ] || { pane_box_end_shows_payload "$1" "$2"; return; }
    _pane_box_is_empty "$region" "$2" && return 1
    pane_shows_payload "$region" "$2"
}

# pane_await_input_box <socket> <session>
# Block until the pane has an input box to receive keystrokes, bounded, and echo
# what was observed: drawn / never-drawn / unverified / unwaited (see the verdict
# constants above). Always rc 0 — the verdict is the return value, and a caller
# that cannot proceed is not this function to decide.
#
# Echoing a verdict rather than returning a bare pass/fail is the point. "Budget
# expired" and "never looked" and "looked and could not tell" are three different
# states, and collapsing them to rc 1 is what made the original gate a single
# predicate: the verify downstream needs to know WHICH, because it is the only
# thing that can disambiguate a glyph-less pane later.
#
# The box's ABSENCE is the readiness signal, and it is the only signal that
# means one thing. Measured on real boots rather than inferred: before the TUI
# renders, the pane is EMPTY — not glyph-less-with-content, zero bytes — and
# once drawn it keeps its box in every state, mid-turn included (the input
# region stayed constant across a 30s streaming turn). So a pane with no prompt
# glyph has not drawn yet, and a busy pane still has one, which is why gating
# here cannot stall a dispatch to a working bot.
#
# Two other discriminators were measured and rejected: classify_pane, because a
# box holding text reads UNKNOWN rather than IDLE (pane_is_idle wants the glyph
# at end-of-line); and "glyph-less and not busy", because a real thinking pane
# can lack the esc-to-interrupt affordance, so that gate would have injected a
# payload into a working session — a worse failure than the one being fixed.
#
# Captures BEFORE sleeping, so an already-drawn pane pays one capture and no
# latency. A capture failure ends the wait rather than burning the budget on a
# dead pane: the send below is best-effort and owns that outcome.
pane_await_input_box() {
    local socket="$1" session="$2" pane tick=0
    # Default 0 (no wait). Boot injectors arm it UNCONDITIONALLY — an inherited
    # override is IGNORED on the boot path (start-bot.sh:371,381 assign
    # PANE_READY_TICKS=$_PANE_READY_TICKS_BOOT rather than `${PANE_READY_TICKS:-...}`,
    # so the `:-` convention one screen up does NOT hold there). Exporting this
    # knob and measuring no change means the knob never moved, not that the wait
    # does not matter — the manufactured-null class (#1084, #1109). #1115 tracks
    # making the boot sites honour an override; when it lands, this reads "arm it
    # as a default" and the two call sites are the thing to re-check.
    # The other overridable pane knobs (PANE_READY_POLL_S, PANE_SEND_SETTLE_S,
    # PANE_SEND_VERIFY_TICKS, PANE_RECOVER_TICKS, and #1236's PANE_SEND_SHOWN_TICKS
    # and PANE_SEND_ENTER_TRIES)
    # have NO such defeat site: swept
    # 2026-08-08, start-bot.sh is the only PRODUCTION caller that assigns a PANE_*
    # knob, and it assigns only this one. Harnesses do set the others
    # (validate-bot-change.sh:54, tests/) — that is a caller choosing a value,
    # which is the override convention working rather than being defeated. #1117.
    local ticks="${PANE_READY_TICKS:-0}"
    [ "$ticks" -gt 0 ] || { printf '%s\n' "$_PANE_BOX_UNWAITED"; return 0; }
    while [ "$tick" -lt "$ticks" ]; do
        pane=$(trap - ERR; bot_tmux "$socket" capture-pane -t "$session" -p 2>/dev/null) \
            || { printf '%s\n' "$_PANE_BOX_UNVERIFIED"; return 0; }
        # Ready on a glyph — the box exists, send into it. Matches the glyph SSOT
        # directly rather than through pane_input_region: the question here is
        # only "is there a box", not "what is in it", and slicing the region
        # costs an awk buffer-and-reslice per tick (measured ~26% more than the
        # grep) for a substring nothing reads. Same style as pane_is_idle.
        # Blankness first, with a builtin, because it is the answer on every
        # waiting tick and a blank pane cannot hold a glyph. The grep and the
        # tr-pipeline below are 5 forks that a pre-draw pane never needed; this
        # ordering spends 0 on the common case. Measured on this host: ~2.7ms of
        # fork per waiting tick removed, ~0.5s of CPU across an 8-bot cold boot.
        case "$pane" in
            *[![:space:]]*) ;;
            *)  tick=$((tick + 1))
                sleep "${PANE_READY_POLL_S:-$_PANE_READY_POLL_S}"
                continue ;;
        esac
        printf '%s\n' "$pane" | grep -qE "$_PANE_INPUT_GLYPH_RE" \
            && { printf '%s\n' "$_PANE_BOX_DRAWN"; return 0; }
        # Content, but no glyph. Waiting is only ever right while the pane looks
        # un-rendered — pre-draw is EMPTY, measured at zero bytes until the TUI
        # paints — so this is usually something that will never grow a box: a
        # shell, a crashed session, a non-TUI command. Sitting out the budget on
        # one buys nothing and costs the caller everything (see the opt-in note on
        # _PANE_READY_TICKS_BOOT), so the wait ends here.
        #
        # But "usually" is not "always", and an earlier cut of this gate asserted
        # the certain form — that such a pane is definitionally not a TUI. It
        # cannot know that: a TUI caught mid-paint has content and no glyph yet,
        # and one capture cannot separate it from a dead shell. Hence UNVERIFIED
        # rather than drawn — stop blocking, but do not claim a box was confirmed.
        printf '%s\n' "$_PANE_BOX_UNVERIFIED"
        return 0
    done
    printf '%s\n' "$_PANE_BOX_NEVER"
}

# pane_shows_payload <text> <probe>
# Returns 0 when <text> shows the payload: the probe itself, or the collapsed-paste
# placeholder. The one definition of "the payload is visible here" — pane_holds_
# unsubmitted asks it of the input region, the recovery path asks it of the whole
# frame, and the difference between them is only which slice is handed in.
#
# Asked of a whole capture it means "did this ever arrive", because a submitted
# payload leaves the box and is echoed into the transcript above it. Asked of the
# region alone it means "is this still pending".
#
# The collapse marker counts: a payload past the paste threshold renders as
# [Pasted text #N] and its literal text appears nowhere, so matching on text alone
# would read a landed paste as a vanished one.
# _PANE_MIN_VISIBLE_MATCH — floor on how much rendered text may vouch for a
# payload. REVERSED containment needs one, and it is load-bearing rather than
# tidy: the empty string is a substring of every payload, so an EMPTY box would
# otherwise read as HELD and fire a ghost Enter into an idle pane — the exact
# failure the positive-evidence-only rule exists to prevent. Floored at the
# payload length for short sends, so `/reload` still vouches for itself.
_PANE_MIN_VISIBLE_MATCH=12

# _pane_strip_chrome <rendered_line>
# The rendered line with the renderer's own decoration removed, so what is left
# is candidate payload text.
#
# The separator the TUI puts after the prompt glyph is U+00A0 NON-BREAKING SPACE,
# not an ASCII space — and `[[:space:]]` does not match it. That cost a real
# regression here: reversed containment on an unstripped line kept a leading NBSP
# and stopped being a substring of the payload, so a plainly-held `/claudna:session
# resume --auto` read as NOT held. The old forward containment never noticed,
# because searching WITHIN a line tolerates leading chrome; asking whether the
# line is part of the payload does not.
#
# Parameter expansion rather than sed: bash 3.2 is the shebang target, portable
# NBSP handling in sed differs across BSD and GNU, and this runs per rendered
# line on the send-verify hot path.
_pane_strip_chrome() {
    local s="$1" nbsp
    nbsp=$(printf '\302\240')
    while :; do
        case "$s" in
            ' '*|"$(printf '\t')"*) s="${s#?}" ;;
            "$nbsp"*)               s="${s#"$nbsp"}" ;;
            '❯'*)                   s="${s#❯}" ;;
            '>'*)                   s="${s#>}" ;;
            *) break ;;
        esac
    done
    while :; do
        case "$s" in
            *' '|*"$(printf '\t')") s="${s%?}" ;;
            *"$nbsp")               s="${s%"$nbsp"}" ;;
            *) break ;;
        esac
    done
    printf '%s' "$s"
}

# _pane_shows_paste <text>
# Returns 0 when <text> shows a paste placeholder, on one row or wrapped over
# two. The awk reads all of its input, so it cannot close the pipe on a long
# capture and have pipefail turn a match into a miss (#2428). Text without a
# "[", such as the empty box a submit leaves, pays no fork.
_pane_shows_paste() {
    case "$1" in *'['*) ;; *) return 1 ;; esac
    printf '%s\n' "$1" | LC_ALL=C awk -v marker="$_PANE_PASTE_COLLAPSE_MARKER" '
        { gsub(/[ \t\r]/, ""); gsub("\302\240", ""); text = text $0 }
        END { exit (index(text, marker) ? 0 : 1) }'
}

# _pane_box_is_empty <region> <payload>
# Returns 0 when the input box (pane_input_region's output) is empty: its line
# holds only a hint, which pane_capture prints as Try "...", or nothing at all
# with the rule under the box right below it. Such a box shows no payload,
# whatever its hint or the lines under it say.
#
# The box's rule starts in column 0 and the rows typed into a box are indented,
# so a payload that begins with a blank line, or a rule of its own, is no empty
# box. A region that begins with an indented row begins inside a payload, where a
# wrap put the prompt sign, so it is never an empty box (as _held_box_region reads
# it). A payload that itself begins with Try " looks like a hint here, so for it
# only a bare box is empty, and the rest is compared as any text is. No fork:
# this runs on every look of every send.
_pane_box_is_empty() {
    local text="${1%%$'\n'*}"
    text="${text//$'\302\240'/ }"
    case "$text" in [[:space:]]*) return 1 ;; esac
    case "$text" in '❯'*) text="${text#❯}" ;; *) text="${text#>}" ;; esac
    text="${text#"${text%%[![:space:]]*}"}"
    case "$text" in
        '') case "${1#*$'\n'}" in '─'*) return 0 ;; esac ;;
        'Try "'*'"') case "${2#"${2%%[![:space:]]*}"}" in 'Try "'*) ;; *) return 0 ;; esac ;;
    esac
    return 1
}

pane_shows_payload() {
    # REVERSED CONTAINMENT (#1082). The old test asked "is the whole probe
    # visible on some single line" — and `grep -F` matches within ONE line while
    # the input box WORD-WRAPS, so the first rendered line is a variable length
    # that can fall below the probe. Measured: a 151-char payload wraps at 55
    # chars, the 60-char probe straddles the break, and the predicate reports
    # NOT-HELD for a payload sitting plainly in the box. pane_send_verified then
    # reads that as a clean send and never retries (a live dispatch was lost this
    # way). The `_PANE_PROBE_MAX_CHARS` cap was introduced to dodge exactly this
    # and does not, because it is a constant and the wrap point is not.
    #
    # So ask the question the other way round: is what is VISIBLE part of our
    # payload? Every rendered slice of a held payload — a wrapped line, or an
    # interior window when the box is taller than the pane — is a CONTIGUOUS
    # SUBSTRING of it by construction. That property holds no matter where the
    # renderer breaks, which is why this survives a moving wrap point where a
    # fixed-length probe cannot.
    #
    # Callers pass the FULL payload, not a prefix: a prefix would still fail the
    # interior-window case, since a window past the opening is a substring of the
    # payload but not of its first N characters.
    local pane="$1" payload="$2" floor line stripped
    # Collapsed paste — the box shows a placeholder INSTEAD of any payload text,
    # so no containment test of either direction can see it. Checked first.
    _pane_shows_paste "$pane" && return 0
    [ -n "$payload" ] || return 1
    floor=$_PANE_MIN_VISIBLE_MATCH
    [ "${#payload}" -lt "$floor" ] && floor=${#payload}
    # The lines are split off in the shell. A here-document can need a file (see
    # first_bot_with_conf_any_fleet), and with no room for one a payload still in
    # the box read as submitted, so no retry Enter was pressed.
    while [ -n "$pane" ]; do
        line=${pane%%$'\n'*}
        pane=${pane:$((${#line} + 1))}
        stripped=$(_pane_strip_chrome "$line")
        [ "${#stripped}" -ge "$floor" ] || continue
        # Quoted inside the pattern so glob metacharacters in the rendering are
        # literal, not wildcards.
        case "$payload" in *"$stripped"*) return 0 ;; esac
    done
    return 1
}

# pane_shows_payload_end <region> <payload>
# Returns 0 when the input region shows the END of the payload: its last
# non-blank characters, in order, or the collapsed-paste placeholder. The gate
# before the Enter asks this (#1236).
#
# The placeholder counts because a TUI that read the chunks together, past its
# paste threshold, draws only "[Pasted text #N" and never the bytes. Its bound:
# a TUI that framed only the FIRST chunks and has not yet read the rest draws
# the same placeholder, and an Enter then can still meet the unread tail.
#
# "Some part is visible", which pane_shows_payload answers, is not enough there.
# A payload sent in chunks can have its first chunk drawn while the last is still
# unread, and an Enter sent then is read together with that last chunk, so the
# TUI keeps the CR as typed text: the hold the gate exists to prevent. Only the
# END being drawn shows that every keystroke has been read.
#
# Blanks (space, tab, CR, LF, NBSP) are dropped on both sides before comparing,
# so where the box wraps, at a space or inside a word, its continuation indent,
# and the NBSP after the glyph cannot change the answer. The tail compared is
# _PANE_MIN_VISIBLE_MATCH bytes, or the whole payload when shorter: long enough
# that an empty box, the placeholder hint or the chrome under the box does not
# match by chance. One awk pass, under LC_ALL=C so it compares bytes on every
# platform; it runs on every poll tick of every send. The payload reaches awk
# through the environment, because -v would expand its backslashes.
pane_shows_payload_end() {
    printf '%s\n' "$1" | _PANE_PROBE="$2" LC_ALL=C awk \
        -v floor="$_PANE_MIN_VISIBLE_MATCH" -v marker="$_PANE_PASTE_COLLAPSE_MARKER" '
        function squeeze(s) { gsub(/[ \t\r\n]/, "", s); gsub("\302\240", "", s); return s }
        { box = box $0 }
        END {
            b = squeeze(box)
            if (index(b, marker)) exit 0
            p = squeeze(ENVIRON["_PANE_PROBE"]); n = length(p)
            if (n == 0) exit 1
            k = (n < floor) ? n : floor
            exit (index(b, substr(p, n - k + 1)) ? 0 : 1)
        }'
}

# pane_box_end_shows_payload <pane_text> <payload>
# Returns 0 when an input box whose prompt line has scrolled out of the pane
# shows the END of the payload on its last lines, right above the rule drawn
# under the box (#2669). The gate before the Enter and the verify after it ask
# this when pane_input_region finds no prompt line.
#
# A box taller than the pane loses its top: Claude Code draws in the alternate
# screen, so the rows above the pane are gone, prompt line included. Measured at
# 80x24 with the one-prompt bootstrap (23 lines and more): what stays in view is
# the box's last lines, then its bottom rule and the footer.
#
# It answers only for a capture with NO prompt-glyph line (a capture with one is
# pane_input_region's), and only at the box's bottom edge: the payload's last
# characters, or its paste placeholder, must END the text above the first rule,
# where pane_shows_payload_end accepts them anywhere in the region. That anchor
# stands in for the glyph. Text that merely contains the payload's end, such as a
# transcript above a dialog's rule, has other lines between that end and the
# rule. The tail and the blanks are pane_shows_payload_end's. A box under a
# "↑ N more" border is read from that border down (_pane_box_end).
#
# The placeholder counts because Claude Code folds the last chunks of a long
# message into one while the box shows the chunks before it as text; without it
# the Enter was withheld and the message stayed in the box (#3309). Fewer than
# _PANE_MIN_VISIBLE_MATCH last characters drawn after it are the end too. It
# names no message, so in every stretch of text before a placeholder the last
# _PANE_MIN_VISIBLE_MATCH bytes must be in this payload: a box that ends in
# another message's text and placeholder does not show this one's end. A box
# that shows placeholders and no text counts. The bound is
# pane_shows_payload_end's: later chunks that are still unread are not seen.
pane_box_end_shows_payload() {
    [ -n "$2" ] || return 1
    _pane_box_end "$1" "$2"
}

# pane_box_end_held <pane_text>
# Returns 0 when an input box whose prompt line has scrolled out of the pane
# holds text: no prompt-glyph line (or a "↑ N more" border below every prompt
# line at column 0), a rule, and text above it. A send types nothing into such
# a box (rc 4), as into one pane_is_held reads as held: the box end would show
# the new payload's end, and its Enter would submit the text already there
# with it.
pane_box_end_held() {
    _pane_box_end "$1" ""
}

# _pane_box_end <pane_text> <payload>
# The two predicates above in one awk pass, under LC_ALL=C: the glyph (U+276F)
# and the rule (U+2500, alone on its line, as _held_box_squeezed reads it) are
# matched as bytes. An empty <payload> asks only whether the box holds text, a
# placeholder included.
# A "↑ N more" border (_HELD_MARK_RE) starts the box afresh: a glyph-like line
# above it is transcript and one inside it is a row of the box's text, so
# neither counts, and a pure rule above it is not the box's. A prompt line at
# column 0 below the border makes the border transcript: the box is that
# prompt's, pane_input_region's to read.
_pane_box_end() {
    printf '%s\n' "$1" | _PANE_PROBE="$2" LC_ALL=C awk \
        -v re="$_PANE_INPUT_GLYPH_RE" -v mark="$_HELD_MARK_RE" \
        -v chip="$_PANE_PASTE_CHIP_RE" -v floor="$_PANE_MIN_VISIBLE_MATCH" '
        function squeeze(s) { gsub(/[ \t\r\n]/, "", s); gsub("\302\240", "", s); return s }
        $0 ~ mark { mk = 1; glyph = 0; rule = 0; box = ""; next }
        mk && /^(\342\235\257|>)/ { mk = 0; glyph = 1 }
        !mk && $0 ~ re { glyph = 1 }
        rule { next }
        { t = $0; gsub("\342\224\200", "", t)
          if (t ~ /^[ \t]*$/ && $0 ~ /\342\224\200/) rule = NR; else box = box $0 }
        END {
            if (glyph || !rule) exit 1
            b = squeeze(box); m = length(b)
            if (m == 0) exit 1
            p = squeeze(ENVIRON["_PANE_PROBE"]); n = length(p)
            if (n == 0) exit 0
            k = (n < floor) ? n : floor
            if (m >= k && substr(b, m - k + 1) == substr(p, n - k + 1)) exit 0
            while (match(b, chip)) {
                seen = 1; t = substr(b, 1, RSTART - 1); b = substr(b, RSTART + RLENGTH)
                if (length(t) > floor) t = substr(t, length(t) - floor + 1)
                if (t != "" && !index(p, t)) exit 1
            }
            exit ((seen && b == substr(p, n - length(b) + 1)) ? 0 : 1)
        }'
}

# _pane_leave_mode <socket> <target>
# A pane in a tmux mode (copy mode) gives every key to the mode's key table, not
# to the program in it, so a payload or an Enter sent into one is lost (#3301).
# One read of "#{pane_in_mode} #{session_attached}", then:
#   rc 1  the pane could not be read
#   rc 0  in no mode, or it was in one with no client attached and a cancel left it
#   rc 4  still in a mode: the reason is on stdout, and nothing was sent past a
#         cancel. `recipient-copy-mode`: a client is attached, so someone may be
#         reading the pane and nothing is sent; `recipient-mode-not-left`: the
#         cancel did not leave the mode, or the read after it failed.
# #{pane_in_mode} counts the modes stacked on the pane (a tree chooser opened
# over copy mode reads 2), so any count above 0 is a mode. One cancel exits at
# most the top one, so a pane with two stays in a mode and is refused.
# Called only by the locked send body and the repair look,
# which run under the recipient's send lock, so the cancel is a locked keystroke.
_pane_leave_mode() {
    local socket="$1" target="$2" look mode attached
    look=$(trap - ERR; bot_tmux "$socket" display-message -p -t "$target" '#{pane_in_mode} #{session_attached}' 2>/dev/null) || return 1
    # Split in the shell. A here-string can need a file (see first_bot_with_conf_any_fleet),
    # and with no room for one the payload was typed and its Enter not pressed.
    mode=${look%% *} attached=${look#* }
    case "$mode" in 0) return 0 ;; ''|*[!0-9]*) return 1 ;; esac
    case "$attached" in ''|*[!0-9]*) return 1 ;; esac
    if [ "$attached" -gt 0 ]; then
        printf 'recipient-copy-mode'
        return 4
    fi
    bot_tmux "$socket" send-keys -t "$target" -X cancel >/dev/null 2>&1 || true
    mode=$(trap - ERR; bot_tmux "$socket" display-message -p -t "$target" '#{pane_in_mode}' 2>/dev/null) || mode=
    [ "$mode" = 0 ] && return 0
    printf 'recipient-mode-not-left'
    return 4
}

# _pane_await_payload_shown <socket> <session> <text> <box> <repair>
# The gate between the keystrokes and the Enter (#1236): poll until the input
# box shows the END of the payload (pane_shows_payload_end). rc 0 = shown, so
# the Enter may go; rc 1 = not shown within the budget, rc 2 = the pane could
# not be read, and for both the Enter must be withheld. An empty box shows
# nothing: neither its hint nor the lines under it count (_pane_box_is_empty).
#
# Why the Enter waits. A TUI that has not yet read the keystrokes reads them and
# the Enter in ONE read, and Claude Code keeps that CR in the box as an invisible
# character: the prompt sits there held, and the next Enter only strips the CR
# and stops for review ("Removed 1 invisible character"); the one after that
# sends. Reproduced live, 20 of 20. A longer fixed settle does not prevent it,
# since a busy TUI can outlast any fixed wait; the drawn text is the one
# evidence that the keystrokes have been read. It is also what makes the verify
# after the Enter mean something: an empty box proves a submit only once the
# payload has been seen in it.
#
# A box that never drew before the send (#860) gets the longer recovery budget
# and the repair that path has always had. Pre-draw is not a swallowed Enter:
# the keystrokes went to a TUI that did not exist yet, so there is nothing in
# the box to submit. When the box appears with the payload nowhere in the frame,
# the payload is typed again, once, recorded, and the wait goes on for IT to
# show; anywhere in the frame means it did arrive, and typing it again would
# double it. <repair> 0 turns that off (PANE_SEND_VERIFY_TICKS=0: no automatic
# repair of any kind).
_pane_await_payload_shown() {
    local socket="$1" session="$2" text="$3" box="$4" repair="$5"
    local tick=0 pane region ticks default
    # One read site per knob, in the ${KNOB:-$CONSTANT} form the boot-strand
    # sampler's recorder walks to name the value a boot ran with.
    if [ "$box" = "$_PANE_BOX_NEVER" ]; then
        ticks="${PANE_RECOVER_TICKS:-$_PANE_RECOVER_TICKS_DEFAULT}"
        default="$_PANE_RECOVER_TICKS_DEFAULT"
    else
        ticks="${PANE_SEND_SHOWN_TICKS:-$_PANE_SEND_SHOWN_TICKS_DEFAULT}"
        default="$_PANE_SEND_SHOWN_TICKS_DEFAULT"
    fi
    # A malformed budget falls back to the default rather than stranding a send.
    case "$ticks" in ''|*[!0-9]*) ticks="$default" ;; esac
    while [ "$tick" -lt "$ticks" ]; do
        [ "$tick" -eq 0 ] || sleep "$_PANE_VERIFY_POLL_S"
        tick=$((tick + 1))
        pane=$(trap - ERR; pane_capture "$socket" "$session" 2>/dev/null) || return 2
        # No box at all (a blank pane has not drawn yet): nothing to rule on,
        # keep waiting. Blankness by builtin first, as pane_await_input_box
        # does, so a pre-draw wait pays for its capture alone.
        case "$pane" in *[![:space:]]*) ;; *) continue ;; esac
        region=$(pane_input_region "$pane")
        if [ -z "$region" ]; then
            # No prompt line in view: a box taller than the pane (#2669).
            pane_box_end_shows_payload "$pane" "$text" && return 0
            continue
        fi
        if ! _pane_box_is_empty "$region" "$text" && pane_shows_payload_end "$region" "$text"; then
            return 0
        fi
        # The pre-draw repair is ruled ONCE, on the first frame with a box, as
        # it was when it ran after the Enter: the whole-frame scan costs forks
        # per line, and the same frame keeps giving the same answer.
        if [ "$repair" = 1 ] && [ "$box" = "$_PANE_BOX_NEVER" ]; then
            repair=0
            # #3301: a pane in a mode would lose the resend too, so it is not sent.
            if ! pane_shows_payload "$pane" "$text" &&
                _pane_leave_mode "$socket" "$session" >/dev/null; then
                # Recorded, because a repair nobody can see is how the pre-draw
                # loss stayed invisible through two fix attempts.
                emit_fleet_event send_blind_recovered dispatch \
                    "$(printf '{"session":"%s","reason":"resent-after-box-drew","box":"%s"}' \
                        "$(json_escape "$session")" "$_PANE_BOX_NEVER")"
                # Chunked exactly as the first send was (#1493); a resend in one
                # write would repair a pre-draw loss by committing a 1 KB one.
                _pane_send_payload "$socket" "$session" "$text" 2>/dev/null || return 1
            fi
        fi
    done
    return 1
}

# --- the per-recipient send lock (#2036) --------------------------------------
#
# ONE sender at a time per recipient pane. A payload crosses the pty as 400-byte
# chunks 0.15s apart (#1493), so a large send takes seconds, and nothing
# serialised the senders of ONE pane: a second send that started inside that
# window typed its chunks between the first one's. Seen live on 2026-09-30: a
# manager's short query landed inside a worker's report, splitting it mid-word,
# and both receipt trailers (#1876) broke. The per-sender verify (#1236) cannot
# see it, because it compares one input box with its OWN payload.
#
# THE KEY IS THE RECIPIENT: socket + session. A target is reduced to its session
# name, because a pane has two spellings: the CLI's transport names it
# =<session>: (tmux's exact match), and start-bot, keepalive, fleet-pulse and the
# other injectors name it bare. Two names that sanitize alike share a lock and
# only wait for each other; nothing is corrupted by that.
#
# THE LOCK IS THE KERNEL'S, through python's fcntl, because macOS has no
# flock(1). The locked work runs in a subshell that opens the pane's lock file on
# fd 9; a python child flock(2)s that open file and exits. The lock stays with
# the open file, so it is held exactly as long as the subshell, or a child still
# holding fd 9, lives: a return, a failure, set -e, SIGTERM and SIGKILL all
# release it, with no trap and no stale-holder recovery, since the kernel does
# the releasing. Measured cost on the Pi at load ~15: ~54 ms per send (the python
# start), against a send whose own settle and first verify tick are 0.5 s.
#
# A HELD LOCK IS WAITED FOR, BOUNDED, AND NEVER SENT PAST. A sender that cannot
# get the lock within PANE_SEND_LOCK_WAIT_S (60 s) sends NOTHING: it names the
# holder on stderr, records a send_miss (reason recipient-lock-timeout) and
# returns 75, so the door records the send as failed. 60 s covers every hold on a
# running bot (a 4 KB dispatch holds ~2 s) and most of a cold boot's 45 s wait
# for the input box (start-bot only; a dispatch that waits longer is refused).
#
# A LOCK THAT CANNOT BE TAKEN AT ALL (no lock dir, no python) is not evidence of
# a concurrent sender, so that send goes out WITHOUT the lock, loudly: stderr
# plus a send_unlocked event. Failing closed there would stop every dispatch,
# report and startup prompt on the host at once over a directory permission.
# This is the one path that sends unlocked.
#
# fd 9 belongs to the subshell alone, so no caller's descriptor is touched.
# Nothing in this file opens fd 9, and plane_emit_bounded closes it for the emit
# it backgrounds, so an emit orphaned by a killed sender cannot keep a pane locked.
_PANE_SEND_LOCK_WAIT_DEFAULT=60
# The lock program, argv <fd> <wait seconds> <holder record>. rc 0: held, and
# the record written into the lock file for a refused sender to name (best
# effort: a record that cannot be written, on a full disk say, is diagnostic
# only and must not turn a held lock into an unlocked send). rc 75:
# another sender still held it at the deadline. Any other rc: no lock could be
# taken. LOCK_NB polled every 20 ms rather than a blocking flock under an alarm,
# so no signal can land between taking the lock and cancelling the timer; the
# price is at most 20 ms of latency on a contended send.
_PANE_SEND_LOCK_PY='# pane-send-lock (#2036)
import fcntl, os, sys, time
fd, wait, info = int(sys.argv[1]), float(sys.argv[2]), sys.argv[3]
deadline = time.monotonic() + wait
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if time.monotonic() >= deadline:
            sys.exit(75)
        time.sleep(0.02)
rec = "pid=%d since=%s %s\n" % (os.getppid(), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), info)
try:
    os.ftruncate(fd, 0)
    os.pwrite(fd, rec.encode("utf-8", "replace"), 0)
except OSError:
    pass
'

# _pane_send_lock_file <socket> <target>
# Set _PANE_SEND_LOCK_FILE to the recipient's lock file, under
# $CLAUDLOBBY_ROOT/state/pane-send/, which every door on the host shares
# (lib-common fills CLAUDLOBBY_ROOT in for a caller that has none). A global,
# not stdout: this runs on every send, and a command substitution would fork.
# PANE_SEND_LOCK_DIR is a TEST SEAM only: senders that disagree on it do not
# exclude each other, which is why no switch names it.
_pane_send_lock_file() {
    local LC_ALL=C
    local target="${2:-}"
    target="${target#=}"
    target="${target%%:*}"
    local key="${1:-default}--$target"
    key=${key//[!A-Za-z0-9._-]/_}
    [ "${#key}" -le 200 ] || key=${key:0:200}
    _PANE_SEND_LOCK_FILE="${PANE_SEND_LOCK_DIR:-${CLAUDLOBBY_ROOT:-.}/state/pane-send}/$key.lock"
}

# _pane_send_lock_refused <what> <socket> <session> <waited_s> <holder>
# The bounded wait ran out: say so where a human reads, and record it where the
# fleet reads. send_miss, not a new event: the keystrokes did NOT land, which is
# what fleet-pulse and the doors read that event to mean.
_pane_send_lock_refused() {
    local what="$1" socket="$2" session="$3" waited="$4" holder="${5:-}"
    [ -n "$holder" ] || holder="(the holder had not written its record)"
    printf 'pane_send: %s NOT sent to %s (socket %s): another send to that pane held its lock for the whole %ss wait -- holder: %s. Recorded as send_miss; nothing was retried.\n' \
        "$what" "$session" "${socket:-default}" "$waited" "$holder" >&2
    emit_fleet_event send_miss dispatch \
        "$(printf '{"session":"%s","reason":"recipient-lock-timeout","what":"%s","waited_s":"%s","holder":"%s"}' \
            "$(json_escape "$session")" "$what" "$waited" "$(json_escape "$holder")")"
}

# _pane_send_lock_unavailable <what> <socket> <session> <why>
# No lock could be taken at all, so the send goes out without one: loudly, since
# a concurrent send to this pane can now interleave with it.
_pane_send_lock_unavailable() {
    local what="$1" socket="$2" session="$3" why="$4"
    printf 'pane_send: sending the %s to %s (socket %s) WITHOUT its send lock: %s -- a concurrent send to this pane can interleave with it\n' \
        "$what" "$session" "${socket:-default}" "$why" >&2
    emit_fleet_event send_unlocked dispatch \
        "$(printf '{"session":"%s","reason":"lock-unavailable","what":"%s","detail":"%s"}' \
            "$(json_escape "$session")" "$what" "$(json_escape "$why")")"
}

# _pane_with_send_lock <what> <wait_s> <socket> <session> <cmd...>
# Run <cmd...> holding <session>'s send lock (above), in a subshell, and return
# its rc. <what> names the keystrokes for the record (payload, enter). Refused at
# the deadline: <cmd> does NOT run, rc 75. No lock to be had: <cmd> runs
# unlocked, loudly.
#
# Every failure in here is caught by a condition (`||`, `if`) and never left as
# a bare failing command: set -E carries a caller's ERR trap into this subshell,
# and a bare failure would file a script_error on top of the record the door is
# about to make anyway. The same is why the subshell's rc leaves by `|| return`.
_pane_with_send_lock() {
    local what="$1" wait="$2" socket="$3" session="$4"
    shift 4
    case "$wait" in
        ''|*[!0-9.]*|*.*.*|.) wait=$_PANE_SEND_LOCK_WAIT_DEFAULT ;;
    esac
    _pane_send_lock_file "$socket" "$session"
    local file="$_PANE_SEND_LOCK_FILE"
    (
        rc=0 why="" holder=""
        if ! { [ -d "${file%/*}" ] || mkdir -p "${file%/*}" 2>/dev/null; }; then
            why="cannot create ${file%/*}"
        elif ! { exec 9<>"$file"; } 2>/dev/null; then
            why="cannot open $file"
        else
            python3 -I -S -c "$_PANE_SEND_LOCK_PY" 9 "$wait" \
                "bot=${BOT_ID:-${BOT_NAME:-?}} door=${0##*/} what=$what" || rc=$?
            if [ "$rc" -eq 0 ]; then
                "$@" || exit $?
                exit 0
            fi
            if [ "$rc" -eq 75 ]; then
                IFS= read -r holder <&9 || true
                # A look types nothing (supervisor.sh, svc_stop_look): no send was missed.
                [ "$what" = look ] ||
                    _pane_send_lock_refused "$what" "$socket" "$session" "$wait" "$holder"
                exit 75
            fi
            why="the lock helper failed (rc $rc)"
            exec 9>&-
        fi
        _pane_send_lock_unavailable "$what" "$socket" "$session" "$why"
        "$@" || exit $?
        exit 0
    ) || return $?
}

# pane_send_key <socket> <session> <key> [<what>]
# ONE key (Escape, Enter) into a pane, under the recipient's send lock: a key is
# a keystroke like any other, and one pressed between another sender's chunks
# acts on that sender's half-typed payload. Refused at the deadline, the key is
# not sent: rc 75, recorded as send_miss. <what> names it for that record.
pane_send_key() {
    local socket="${1?Usage: pane_send_key <socket> <session> <key> [what]}"
    local session="${2:?Usage: pane_send_key <socket> <session> <key> [what]}"
    local key="${3:?Usage: pane_send_key <socket> <session> <key> [what]}"
    _pane_with_send_lock "${4:-key}" "${PANE_SEND_LOCK_WAIT_S:-}" "$socket" "$session" \
        bot_tmux "$socket" send-keys -t "$session" "$key" || return $?
}

# pane_send_verified <socket> <session> <text>
# THE verified pane send, and the one home for the send/wait/Enter/verify-retry
# dance: send <text> in pty-sized chunks, wait until the input box SHOWS it, send
# Enter, then poll the input box and press Enter again, up to
# PANE_SEND_ENTER_TRIES in all, while the payload is still sitting there.
#
# Returns 0 once the payload was submitted (seen in the box, then gone; or sent
# with the verify off), 1 when a keystroke could not be sent, and 3 when it was
# not submitted (#1236): the box never showed the payload, or could not be read,
# so the Enter was withheld, or it still held the payload after the last Enter.
# When the pane cannot be read after an Enter, nobody knows whether it took the
# text: 0 as well, since a 3 would have some callers send it again, and a
# pane_send: stderr line says so. A 3 is not a
# failure to deliver: the text is in the box, or may still arrive there, typed
# and unsubmitted. A caller under set -e must handle it, since nothing a send
# leaves behind is a crash. Returns 4 when a fresh capture under the send lock
# proves the input box already holds text: no new payload or Enter is sent, and
# the existing input is left untouched. It returns 4 too, typing nothing, when
# that capture shows a menu (pane_is_menu), which would read the keystrokes as
# choices, or one of Claude's first-use screens (pane_first_use), which reads an
# Enter the same way; and when the capture, or the look at the pane's mode after
# it, failed twice, one tick apart, since nobody knows then what the keystrokes
# would meet. A capture of a blank screen is no failure. With
# PANE_SEND_IDLE_ONLY=1, for a sender that types only into an idle pane, it
# returns 4 as well when that capture shows a running turn (pane_is_busy). Each
# refusal names itself on a pane_send: stderr line, and in _PANE_SEND_WHY, which
# every other end leaves empty.
#
# The keystrokes go out as N chunks of at most PANE_SEND_CHUNK_BYTES, not as one
# send-keys — see _pane_send_payload and the knobs above for the measurement
# (#1493). Everything downstream is unchanged and stays anchored to the WHOLE
# payload: the probe is the full text, the verify tests one input box, and the
# submit is one Enter after the last chunk. Chunking is a property of how the
# bytes cross the pty, not of what was sent, and nothing but the pty may see it.
#
# Sends <text> VERBATIM — no sanitize pass, no `set +H;` prefix. THIS is why the
# slash-command sites cannot route through a sanitizing helper: a slash command
# must be the FIRST characters in the input or Claude Code will not recognise it.
# Callers that DO want sanitizing (the cross-socket dispatch path) sanitize first
# and hand the result down; see bot_tmux_send. Callers that want the `set +H;`
# history-expansion guard prepend it themselves; see start-bot.sh's STARTUP_PROMPT
# and dispatch.sh's classifier.
pane_send_verified() {
    local socket="${1?Usage: pane_send_verified <socket> <session> <text>}"
    local session="${2:?Usage: pane_send_verified <socket> <session> <text>}"
    local text="${3:?Usage: pane_send_verified <socket> <session> <text>}"
    # #2036: the WHOLE send, from the wait for a box to the last verify tick and
    # any repair, holds the recipient's send lock, so no other sender's
    # keystrokes can land between our chunks, or between them and our Enter.
    local rc=0
    _PANE_SEND_WHY=""
    _pane_with_send_lock payload "${PANE_SEND_LOCK_WAIT_S:-}" "$socket" "$session" \
        _pane_send_numbered "$socket" "$session" "$text" || rc=$?
    if [ "$rc" -ge 100 ] && [ -n "${_PANE_SEND_REFUSALS[$((rc - 100))]:-}" ]; then
        _PANE_SEND_WHY="${_PANE_SEND_REFUSALS[$((rc - 100))]}" rc=4
    fi
    return "$rc"
}

# Why a send typed nothing (rc 4), for its caller, which need not look again. The
# send runs in the lock's subshell, and only a number leaves that one: there a 4
# becomes 100 and the reason's place in this list.
_PANE_SEND_WHY=""
_PANE_SEND_REFUSALS=(recipient-stopping recipient-unreadable recipient-busy recipient-first-use recipient-input-held recipient-menu-open recipient-copy-mode recipient-mode-not-left)
_pane_send_numbered() {
    local rc=0 place
    _pane_send_verified_locked "$@" || rc=$?
    [ "$rc" -eq 4 ] || return "$rc"
    for place in "${!_PANE_SEND_REFUSALS[@]}"; do
        [ "${_PANE_SEND_REFUSALS[$place]}" != "$_PANE_SEND_WHY" ] || return $((100 + place))
    done
    return 4
}

# _pane_send_refuse <session> <reason>: says and records why the send types
# nothing. An idle-only sender's own request records a pane that was busy or could
# not be read, so that is no send_miss.
_pane_send_refuse() {
    _PANE_SEND_WHY="$2"
    case "${PANE_SEND_IDLE_ONLY:-}:$2" in
        1:recipient-busy|1:recipient-unreadable) ;;
        *) emit_fleet_event send_miss dispatch \
               "$(printf '{"session":"%s","reason":"%s"}' "$(json_escape "$1")" "$2")" ;;
    esac
    printf 'pane_send: %s; no payload or Enter was sent\n' "$2" >&2
}

# _pane_send_not_entered <session> <reason>: the payload is typed, and no Enter follows.
_pane_send_not_entered() {
    emit_fleet_event send_unsubmitted dispatch \
        "$(printf '{"session":"%s","reason":"%s"}' "$(json_escape "$1")" "$2")"
    printf 'pane_send: %s; payload typed, Enter not pressed\n' "$2" >&2
}

# stop_is_waiting <socket>
# Is a stop on record for the bot on this socket (claudlobby/stop_request.py)? The
# file is named by the service label, which is also the socket's name. Not yet for a
# lead that waits for its team to stop: it still works, and takes their last reports.
stop_is_waiting() {
    local request="${CLAUDLOBBY_ROOT:-.}/state/stop-requests/${1:-}.json"
    [ -n "${1:-}" ] && [ -e "$request" ] && ! grep -q '"waits_for": "team"' "$request" 2>/dev/null
}

# bot_is_stopping <bot_dir>
# Is any stop on record for this bot? For a caller that would restart it: a lead that
# waits for its team is not restarted either.
bot_is_stopping() {
    local socket
    socket=$(tmux_socket_for_bot "$1" 2>/dev/null) || return 1
    [ -n "$socket" ] && [ -e "${CLAUDLOBBY_ROOT:-.}/state/stop-requests/$socket.json" ]
}

# bot_left_alone <bot_dir>
# Is this bot to be left alone (claudlobby/leave_alone.py, #4075)? Prints until when and returns 0 while its
# note stands, never longer than 72 hours from the time of its file. Anything but the one line that leave_alone.py
# writes, whose pattern there (_LINE) is the same, counts for those 72 hours.
_LEAVE_ALONE_LINE='^\{"by": "[A-Za-z0-9:/._@-]{1,128}", "reason": "([] !#-[^-~]|\\["\\bfnrt]|\\u[0-9a-f]{4})+", "set_at": "([0-9TZ:-]{20})", "set_epoch": ([1-9][0-9]{0,10}), "until": "([0-9TZ:-]{20})", "until_epoch": ([1-9][0-9]{0,10})\}'$'\n''$'
bot_left_alone() {
    local file="$1/data/.leave-alone" line="" LC_ALL=C begin end now from until
    [ -e "$file" ] || [ -L "$file" ] || return 1
    from=$(trap - ERR; stat_mtime "$file" 2>/dev/null) || return 1
    [ "$(stat_mtime "$1/data/.spawn" 2>/dev/null || echo 0)" -le "$from" ] || return 1
    now=$(date +%s)
    until=$((from + 259200))
    # read succeeds at a NUL or past 16 KB, and neither is in a note. Its times as text are the same times, and it may
    # end a second later: the time of a file can lag a moment behind the clock.
    if [ -f "$file" ] && [ ! -L "$file" ] && ! IFS= read -r -d '' -n 16385 line 2>/dev/null <"$file" \
        && [[ $line =~ $_LEAVE_ALONE_LINE ]]; then
        begin=${BASH_REMATCH[3]} end=${BASH_REMATCH[5]}
        if [ "$end" -gt "$begin" ] && [ "$end" -le $((begin + 259200)) ] && [ "$end" -le $((until + 1)) ] \
            && [ "$(epoch_to_iso_utc "$begin")" = "${BASH_REMATCH[2]}" ] \
            && [ "$(epoch_to_iso_utc "$end")" = "${BASH_REMATCH[4]}" ]; then
            until=$end
        fi
    fi
    [ "$now" -lt "$until" ] || return 1
    epoch_to_iso_utc "$until"
}

# _pane_send_verified_locked <socket> <session> <text>
# The send itself, run by pane_send_verified with the recipient's send lock
# held. Never call it directly: without the lock it is the #2036 interleave.
_pane_send_verified_locked() {
    local socket="$1" session="$2" text="$3"
    # The FULL payload, never a prefix (#1082). Reversed containment asks whether
    # what is rendered is part of what we sent, and a rendered interior window is
    # a substring of the payload but NOT of its first N characters — so truncating
    # here would silently reintroduce half the bug.
    local probe="$text"

    # A bot that is stopping takes nothing new: it would start another step, and the
    # stop would never come. Asked under this lock, which the stop's own look takes
    # after it is on record, so no send slips in behind that look. PANE_SEND_ACCEPTED=1
    # is for a message the bot was already owed (message_transport.send).
    if [ "${PANE_SEND_ACCEPTED:-}" != 1 ] && stop_is_waiting "$socket"; then
        _pane_send_refuse "$session" recipient-stopping
        return 4
    fi

    # Wait for a box to send into (#860). A pre-draw send is lost outright: the
    # keystrokes reach a TUI that does not exist yet. Best-effort — a pane that
    # never draws still gets the payload, because refusing to send would trade a
    # lost prompt for a stuck start-bot, and the wait for it to show below gives
    # that send its repair. The miss is recorded, since the whole reason this
    # shipped undetected is that a lost send left no evidence anywhere.
    local box
    box=$(pane_await_input_box "$socket" "$session")
    if [ "$box" = "$_PANE_BOX_NEVER" ]; then
        emit_fleet_event send_blind dispatch \
            "$(printf '{"session":"%s","reason":"input-box-never-drawn","box":"%s"}' \
                "$(json_escape "$session")" "$box")"
    fi

    # A previous send may have typed text but withheld its Enter. Appending a
    # new payload would submit both as one prompt. Inspect after readiness and
    # under the same recipient lock as the write; never clear or submit the hold.
    # A look that fails is taken once more, a tick later. When that one fails too,
    # text or a menu may be there unseen, so nothing is typed, whoever sends.
    local before
    if ! before=$(trap - ERR; pane_capture "$socket" "$session" 2>/dev/null); then
        sleep "$_PANE_VERIFY_POLL_S"
        if ! before=$(trap - ERR; pane_capture "$socket" "$session" 2>/dev/null); then
            _pane_send_refuse "$session" recipient-unreadable
            return 4
        fi
    fi
    # PANE_SEND_IDLE_ONLY=1 (see above): this capture is the last look before
    # the first keystroke. The sender looked before it waited for a compaction
    # and for this lock, and a turn can start in those waits, as when the
    # previous holder's Enter starts one. Busy is asked first, as that look
    # asks it. A turn that starts while the payload is typed is not caught.
    if [ "${PANE_SEND_IDLE_ONLY:-}" = 1 ] && pane_is_busy "$before"; then
        _pane_send_refuse "$session" recipient-busy
        return 4
    fi
    # Before the two below: the text style reads as held text, the security notes as neither.
    if pane_first_use "$before" >/dev/null; then
        _pane_send_refuse "$session" recipient-first-use
        return 4
    fi
    if pane_is_held "$before" || pane_box_end_held "$before"; then
        _pane_send_refuse "$session" recipient-input-held
        return 4
    fi
    # A menu takes typed keys as choices (pane_is_menu), so nothing goes into
    # one: not the payload, whose digits or line feed could choose an option by
    # its position, and not an Enter.
    if pane_is_menu "$before"; then
        _pane_send_refuse "$session" recipient-menu-open
        return 4
    fi
    # #3301: a pane in a tmux mode (copy mode) takes the payload as key bindings.
    # Left first when no client is attached; with one attached, or when the mode
    # stays, nothing is typed. A look that fails is taken once more and then
    # refused, as the capture above.
    local mode_rc=0 mode_why
    mode_why=$(trap - ERR; _pane_leave_mode "$socket" "$session") || mode_rc=$?
    if [ "$mode_rc" -eq 1 ]; then
        sleep "$_PANE_VERIFY_POLL_S"
        mode_rc=0
        mode_why=$(trap - ERR; _pane_leave_mode "$socket" "$session") || mode_rc=$?
    fi
    if [ "$mode_rc" -ne 0 ]; then
        [ "$mode_rc" -ne 1 ] || mode_why=recipient-unreadable
        _pane_send_refuse "$session" "$mode_why"
        return 4
    fi

    # #1236: arm the trace BEFORE the send, so the one mkdir this costs happens
    # outside the window whose timing is under investigation.
    if [ -n "${PANE_VERIFY_TRACE:-}" ]; then
        mkdir -p "$PANE_VERIFY_TRACE" 2>/dev/null || true
        printf '%s' "$probe" > "$PANE_VERIFY_TRACE/payload" 2>/dev/null || true
    fi
    local tick=0 pane repair=1 shown=0 unread=0
    local ticks="${PANE_SEND_VERIFY_TICKS:-$_PANE_SEND_VERIFY_TICKS_DEFAULT}"
    case "$ticks" in ''|*[!0-9]*) ticks=$_PANE_SEND_VERIFY_TICKS_DEFAULT ;; esac
    ticks=$((10#$ticks))
    # A zero budget means "do not verify", not "skip straight to the blind
    # resend": it turns off every automatic repair, the retry Enters below and
    # the pre-draw resend in the wait alike. Without this the knob would invert,
    # buying an operator who set it to 0 a ghost Enter into an idle pane.
    [ "$ticks" -gt 0 ] || repair=0
    _pane_send_payload "$socket" "$session" "$text" || return 1
    sleep "${PANE_SEND_SETTLE_S:-$_PANE_SEND_SETTLE_DEFAULT}"
    # The Enter goes only once the box shows the payload (#1236; see
    # _pane_await_payload_shown), with the verify on or off: the CR is kept
    # whoever presses the Enter. Withheld otherwise, never sent blind, since a
    # blind Enter is read with the unread text and becomes the hold. Recorded
    # apart from send_miss: the keystrokes were sent, and may still land.
    _pane_await_payload_shown "$socket" "$session" "$text" "$box" "$repair" || shown=$?
    if [ "$shown" -eq 2 ]; then
        _pane_send_not_entered "$session" recipient-unreadable
        return 3
    elif [ "$shown" -ne 0 ]; then
        emit_fleet_event send_unsubmitted dispatch \
            "$(printf '{"session":"%s","reason":"payload-not-shown","box":"%s"}' \
                "$(json_escape "$session")" "$box")"
        printf 'pane_send: %s never showed the typed payload, so the Enter was withheld and nothing was submitted; the text may still arrive in its box, unsubmitted\n' "$session" >&2
        return 3
    fi
    # #3301: the pane may have entered a tmux mode since the payload was typed.
    mode_rc=0
    mode_why=$(trap - ERR; _pane_leave_mode "$socket" "$session") || mode_rc=$?
    if [ "$mode_rc" -ne 0 ]; then
        [ "$mode_rc" -ne 1 ] || mode_why=recipient-unreadable
        _pane_send_not_entered "$session" "$mode_why"
        return 3
    fi
    bot_tmux "$socket" send-keys -t "$session" Enter || return 1

    [ "$ticks" -gt 0 ] || return 0
    local enters=1 limit="$ticks"
    local tries="${PANE_SEND_ENTER_TRIES:-$_PANE_SEND_ENTER_TRIES_DEFAULT}"
    case "$tries" in ''|*[!0-9]*) tries="$_PANE_SEND_ENTER_TRIES_DEFAULT" ;; esac
    while :; do
        while [ "$tick" -lt "$limit" ]; do
            sleep "$_PANE_VERIFY_POLL_S"
            tick=$((tick + 1))
            # A look that fails is no answer, so the next tick looks again.
            pane=$(trap - ERR; pane_capture "$socket" "$session" 2>/dev/null) || { unread=1; continue; }
            unread=0
            # #1236: record the tick before deciding, so the tracer sits outside
            # the decision entirely and cannot contribute to it.
            # The knob is tested at the CALL SITE, not only inside the tracer, and
            # that is measured rather than stylistic: bash copies arguments by
            # value, so calling it with the ~2KB pane costs 57us per tick even when
            # it returns immediately. Guarding here drops that to a single
            # parameter test. This primitive is on every dispatch, every boot,
            # every bot, so a per-tick cost that buys nothing is a fleet-wide tax.
            [ -z "${PANE_VERIFY_TRACE:-}" ] ||
                _pane_verify_trace "$tick" "$box" "$pane" "$probe"
            # Seen, then gone: the submit (#1236). The wait above saw the payload in
            # the box before the Enter, so its absence now proves an Enter took it,
            # whatever the readiness verdict was. That verdict used to stand in for
            # the sighting (drawn, unwaited and unverified all counted an empty box
            # as a submit), and under load the first frame after the Enter could
            # predate the text, so a prompt the TUI then held was reported clean
            # (a busy TUI that reads the text and its Enter in one read keeps the
            # Enter as an invisible character: 20 of 20 holds in a reproduction,
            # 0 of 4 controls). A message queued
            # behind a running turn counts as gone too: the box then shows only the
            # TUI's "Press up to edit queued messages" hint.
            pane_holds_unsubmitted "$pane" "$probe" || return 0
        done
        if [ "$unread" = 1 ]; then
            printf 'pane_send: %s could not be read after the Enter, so whether it took the text is not known\n' "$session" >&2
            return 0
        fi
        [ "$enters" -lt "$tries" ] || break
        # Still in the box after a whole window: that Enter did not submit it.
        # Press another, then give it a window of its own.
        #
        # Emit each retry, because a silent retry is how this verify shipped dead
        # for so long: with nothing in the ledger, "the retry never fires" and
        # "the retry cannot fire" look identical from outside. Distinct from
        # send_miss -- the send DID reach the pane, so this must not read as a
        # dropped dispatch to fleet-pulse's escalation.
        mode_rc=0
        mode_why=$(trap - ERR; _pane_leave_mode "$socket" "$session") || mode_rc=$?
        if [ "$mode_rc" -ne 0 ]; then
            [ "$mode_rc" -ne 1 ] || mode_why=recipient-unreadable
            _pane_send_not_entered "$session" "$mode_why"
            return 3
        fi
        enters=$((enters + 1))
        emit_fleet_event send_retry dispatch \
            "$(printf '{"session":"%s","reason":"enter-swallowed","enter":%s}' \
                "$(json_escape "$session")" "$enters")"
        bot_tmux "$socket" send-keys -t "$session" Enter 2>/dev/null || true
        limit=$((limit + ticks))
    done
    # The payload outlasted every Enter. Never counted as a submit: it sits in
    # the box, unsubmitted, which is what the caller must be told.
    emit_fleet_event send_unsubmitted dispatch \
        "$(printf '{"session":"%s","reason":"payload-still-in-box","enters":%s}' \
            "$(json_escape "$session")" "$enters")"
    printf 'pane_send: %s still showed the payload after every Enter (%s in all), so it was not submitted; it is in the box, unsubmitted\n' "$session" "$enters" >&2
    return 3
}

# Base idle-detection regex — single source of truth for keepalive.sh
# classify_pane and fleet-pulse pane_is_idle. Operators extend at runtime
# via KEEPALIVE_IDLE_PATTERNS (appended by both consumers).
#
# Prompt glyph pattern: (>|❯).{0,3}$ matches the glyph near end of line
# with up to 3 trailing chars.  Claude Code's TUI puts a non-breaking space
# (U+00A0) after ❯ which \s doesn't match — .{0,3}$ handles it plus any
# other minor decoration.  The short suffix cap avoids false positives on
# lines where > appears mid-content.  An alternation, never a [>❯] bracket
# (#2072): with no UTF-8 locale a bracket takes each byte of ❯ for itself, and
# its first byte also starts a box border's last ─, so every line that ends in a
# border read as a prompt, and a bordered frame as idle.
_IDLE_PATTERN_BASE='((>|❯).{0,3}$|Remote Control act|Enter.*to close|Yes\/No|Allow|Deny|y\/n\b|\$\s*$)'

# pane_is_idle <pane_text>
# Returns 0 if the pane is at a prompt / waiting-for-input, 1 otherwise.
# Read by keepalive's classify_pane, by pane_compact_ready and by supervisor.sh's
# idle check. Operators extend via KEEPALIVE_IDLE_PATTERNS.
pane_is_idle() {
    local text="$1"
    local _idle_pattern="$_IDLE_PATTERN_BASE"
    if [ -n "${KEEPALIVE_IDLE_PATTERNS:-}" ]; then
        _idle_pattern="$_idle_pattern|$KEEPALIVE_IDLE_PATTERNS"
    fi
    # Never a pipe into grep (#2428, #2863). grep -q exits at its first match; the
    # pane lines still to be written then met a closed pipe, and under pipefail
    # that failure read the match as a miss: an idle screen read as not idle. A
    # process substitution's status is never asked, but the trap of
    # install_error_trap runs in it too. Under systemd, which ignores SIGPIPE,
    # printf fails there instead of dying, so `|| true`: without it a screen that
    # was read right left a script_error (#1707). Not a here-string either: it
    # can need a file (see first_bot_with_conf_any_fleet).
    grep -qE "$_idle_pattern" < <(printf '%s\n' "$text" 2>/dev/null || true)
}

# Base busy-detection regex — single source of truth for keepalive.sh
# classify_pane and every "should I inject keystrokes?" consumer
# (bot-sweep-cron). "esc to interrupt" is drawn in some active turns, not all:
# Claude Code 2.1.285 draws it in few (1 of 7 running turns on the live panes,
# 2026-10-03), so pane_is_busy also reads the activity line below. The churning
# verb lists (Thinking/Running/…) that consumers previously grepped silently
# degrade on UI changes and must not reappear (gate: tests/test_busy_ssot.py).
# Operators extend at runtime via KEEPALIVE_BUSY_PATTERNS.
_BUSY_PATTERN_BASE='[Ee]sc to interrupt'

# A running turn's activity line, the sign of one that 2.1.285 does draw (#2105
# review): at the start of the line one glyph and a space, then one word and an
# ellipsis, then the line's end or a parenthesis. The parenthesis opens with the
# elapsed time, or with a word, as while the turn runs its hooks (#2130):
#   ✻ Transmogrifying…          ● Misting… (58m 4s · ↓ 299.7k tokens · …)
#   ● Combobulating… (running PreToolUse hooks… 0/6 · 17m 50s · ↓ 67.1k tokens · …)
# Its shape, never its verb. Not this shape: a finished turn's summary (no
# ellipsis: ✻ Sautéed for 12s · done 9:59 PM), a transcript line with no glyph
# (verb-no-esc's "  Thinking…"), and the box's own line, whose glyph is followed
# by a no-break space. Bytes under LC_ALL=C, so the answer does not move with the
# locale. It can read a finished turn as busy when the last line drawn is an
# answer of one word and an ellipsis ("● Checking…"); that errs toward not typing.
_BUSY_ACTIVITY_LINE_RE=$'^([\xc2-\xdf][\x80-\xbf]|[\xe0-\xef][\x80-\xbf]{2}|[\xf0-\xf4][\x80-\xbf]{3}) +[A-Z][^ (]*\xe2\x80\xa6( \\(|$)'

# Default recency window (seconds) for the data/.last-tool-call liveness
# marker — one home, consumed by bot_is_busy and keepalive.sh so the two
# can never silently disagree about "recently active". Override per fleet
# via KEEPALIVE_ACTIVE_WINDOW_S.
_ACTIVE_WINDOW_DEFAULT=180

# pane_is_busy <pane_text>
# Returns 0 if the pane shows an active turn, 1 otherwise. Mirror of
# pane_is_idle. Operators extend via KEEPALIVE_BUSY_PATTERNS.
pane_is_busy() {
    local text="$1"
    local _busy_pattern="$_BUSY_PATTERN_BASE"
    if [ -n "${KEEPALIVE_BUSY_PATTERNS:-}" ]; then
        _busy_pattern="$_busy_pattern|$KEEPALIVE_BUSY_PATTERNS"
    fi
    # The text comes as in pane_is_idle, and for the same reasons. Behind a pipe
    # into grep (#2428) a running turn read as not busy.
    grep -qE "$_busy_pattern" < <(printf '%s\n' "$text" 2>/dev/null || true) && return 0
    LC_ALL=C grep -qE "$_BUSY_ACTIVITY_LINE_RE" < <(printf '%s\n' "$text" 2>/dev/null || true)
}

# The awk of pane_capture: takes the codes of an attributes capture out, and puts
# a hint that stands alone in the input box into Try "...".
_PANE_MARK_HINT_AWK='
function sgr(codes,   n, i, c, at) {
    n = split(codes, at, ";")
    if (!n) faint = inverse = 0
    for (i = 1; i <= n; i++) {
        c = at[i]
        if (c == 38 || c == 48 || c == 58) i += (at[i + 1] == 5 ? 2 : 4) # a colour
        else if (c == "" || c == 0) faint = inverse = 0
        else if (c == 2) faint = 1
        else if (c == 22) faint = 0
        else if (c == 7) inverse = 1
        else if (c == 27) inverse = 0
    }
}
{
    rest = $0; text = runs = ""
    gsub(/\033\]8;[^\033]*\033\\/, "", rest) # a link, as tmux 3.4 and later give it
    do {
        at = match(rest, /\033\[[0-9;:]*m/); len = RLENGTH
        part = at ? substr(rest, 1, at - 1) : rest
        seen = (text ~ glyph); text = text part
        if (!seen) { faint_sign = faint; part = match(text, glyph) ? substr(text, RLENGTH + 1) : "" }
        gsub(/\302\240|[ \t]/, "", part)
        if (part != "") runs = runs (faint ? "f" : ((inverse && length(part) == 1) ? "i" : "t"))
        if (at) { sgr(substr(rest, at + 2, len - 3)); rest = substr(rest, at + len) }
    } while (at)
    if (text ~ /[\016\017\033]/) unknown = 1
    sub(/ +$/, "", text)
    line[NR] = text
    if (text ~ glyph) { box = NR; hint = (!faint_sign && runs ~ /^i?f+$/) }
}
END {
    if (unknown) exit 1
    if (hint) {
        match(line[box], glyph "(\302\240|[ \t])*")
        words = substr(line[box], RLENGTH + 1)
        if (words !~ /^[0-9][0-9]?\. |\[[A-Za-z. ]* #[0-9]|^Try ".*"$/)
            line[box] = substr(line[box], 1, RLENGTH) "Try \"" words "\""
    }
    for (i = 1; i <= NR; i++) print line[i]
}'

# pane_capture <socket> <target> [capture-pane flag]...
# The pane as `capture-pane -p` prints it, with one change: a hint Claude Code
# draws in the empty input box stands in Try "...", the form pane_is_held knows
# an empty box by. Every capture whose frame reaches pane_is_held or
# pane_box_end_held goes through here: a hint whose words no list holds read as
# typed text, and every message to that pane was refused. So do the looks of a
# send, before its Enter and after it (_pane_box_is_empty).
#
# A hint is faint (SGR 2) and typed text is not, so the last prompt line counts
# as a hint only when all its text is faint and the prompt sign itself is not;
# the first character may be the cursor cell (inverse) instead. Where the sign is
# faint too, the line can be an older prompt: Claude Code dims the conversation
# behind a dialog. A colour or a grey is not faint. A paste chip is typed text
# however it is drawn, and a menu option stays as it is. tmux does not repeat an
# attribute at the start of a line, so the state runs on through the frame. A
# code the awk does not know, or any failure, gives the plain capture:
# pane_is_held then goes by the words it lists. That is still a good look at the
# pane: the rc is not 0 only when the plain capture fails too.
pane_capture() {
    local socket="$1" target="$2" frame
    shift 2
    # awk reads from a pipe, not a here-string, which can need a file (see
    # first_bot_with_conf_any_fleet). It reads to the end, so no pipe closes early.
    if frame=$(trap - ERR; bot_tmux "$socket" capture-pane -t "$target" -p -e "$@") &&
        frame=$(printf '%s\n' "$frame" | LC_ALL=C awk -v glyph="$_PANE_INPUT_GLYPH_RE" "$_PANE_MARK_HINT_AWK"); then
        printf '%s\n' "$frame"
    else
        bot_tmux "$socket" capture-pane -t "$target" -p "$@"
    fi
}

# pane_is_held <pane_text>
# Returns 0 when the input box holds text that was never submitted (#2070):
# the box's input line (pane_input_region's first line, with the glyph and its
# padding stripped by _pane_strip_chrome) carries text, and that text is none
# of the lines Claude Code draws there itself.
#
# Positive evidence only, and no length floor. Claude Code puts its own text
# after the glyph too, and a check keyed on "the glyph line is not empty" (or
# on a length) reads every one of these as held; the queued-message hint did,
# on a bot that was mid-turn:
#   Try "fix typecheck errors"         an empty box's suggestion
#   Press up to edit queued messages   a message queued behind a running turn
#   Resend your message to try again   the faint line drawn after an API error (#2986)
#   Send a message to try again        the same line in newer releases
#   1. Yes, try it                     a menu's selected option: Enter CHOOSES
# A menu also offers its own exit below the options ("Esc to cancel").
# Exit words inside authored text are not chrome. An unnumbered footer is
# recognized only as an exact line outside the rule below the input box.
#
# It says nothing about whether a turn is running, so a caller asks
# pane_is_busy first; keepalive's classify_pane does. Byte-safe literal patterns
# and a C-locale footer scan keep the verdict independent of locale. classify_pane
# asks this before pane_is_idle, whose words can stand in the held text itself.
pane_is_held() {
    local region first
    region=$(pane_input_region "$1")
    [ -n "$region" ] || return 1
    first=$(_pane_strip_chrome "${region%%$'\n'*}")
    [ -n "$first" ] || return 1
    case "$first" in
        'Try "'*'"'|'Press up to edit queued messages'|'Resend your message to try again'|\
            'Send a message to try again') return 1 ;;
    esac
    _pane_region_is_menu "$region" "$first" && return 1
    return 0
}

# pane_is_menu <pane_text>
# Returns 0 when a menu or dialog holds the input region: Claude Code's
# usage-limit menu, a permission or safeguards dialog, a picker. A menu reads
# typed keys as choices, so a digit or a line feed in a payload can choose an
# option by its position, and the usage-limit menu can list usage credits
# first. pane_send_verified types nothing while one is open. The evidence is
# the menu half of pane_is_held, so the two never disagree about a frame.
pane_is_menu() {
    local region first
    region=$(pane_input_region "$1")
    [ -n "$region" ] || return 1
    first=$(_pane_strip_chrome "${region%%$'\n'*}")
    [ -n "$first" ] || return 1
    _pane_region_is_menu "$region" "$first"
}

# _pane_region_is_menu <region> <first>
# The menu evidence pane_is_held and pane_is_menu share. <region> is
# pane_input_region's output and <first> its input line with the chrome
# stripped: a numbered option under the pointer (an Enter CHOOSES it), or the
# menu's own exit offered as an exact line outside the rule below the box.
_pane_region_is_menu() {
    case "$2" in
        [0-9].\ *|[0-9][0-9].\ *) return 0 ;;
    esac
    printf '%s\n' "$1" | LC_ALL=C awk '
        NR > 1 {
            line = $0; gsub("\342\224\200", "", line)
            if (line ~ /^[ \t]*$/ && $0 ~ /\342\224\200/) outside = 1
            if (outside && $0 ~ /^[ \t]*(Enter to confirm · )?Esc to (cancel|go back)[ \t]*$/) found = 1
        }
        END { exit !found }'
}

# pane_menu_waits <pane_text>
# Returns 0 when a menu or a question with numbered options waits on the screen. pane_is_menu leans to "menu",
# so that nothing is typed. This one is there to tell a person, so it asks more: pane_is_menu, and in the whole
# text the last option under the pointer has its neighbour, the next number below it or the one before above it,
# and no input box closes (a run of U+2500) below the last option. A rule between two options is the menu's own.
# So text typed into the box that begins like an option is none, a typed list neither. A list that was sent, on a
# screen that draws no box, still looks like one: a caller waits for a second look. A menu without numbers is not
# seen. Byte-safe: the locale changes nothing.
pane_menu_waits() {
    pane_is_menu "$1" || return 1
    printf '%s\n' "$1" | LC_ALL=C awk '
        function num(s) {
            sub(/^[ \t]*(\342\235\257)?[ \t]*/, "", s)
            return s ~ /^[0-9][0-9]?\. / ? s + 0 : 0
        }
        { gsub("\302\240", " "); line[NR] = $0; if ($0 ~ /^[ \t]*\342\235\257 +[0-9][0-9]?\. /) at = NR }
        END {
            if (!at) exit 1
            n = num(line[at]); last = at; k = 0
            for (i = at - 1; i > 0 && !k; i--) k = num(line[i])
            near = n > 1 && k == n - 1
            for (i = at + 1; i <= NR; i++) if (k = num(line[i])) {
                if (k != n + 1) break
                near = 1; n = k; last = i
            }
            for (i = last + 1; i <= NR; i++) if (line[i] ~ /\342\224\200\342\224\200\342\224\200/) exit 1
            exit !near
        }'
}

# pane_first_use <pane_text>
# Prints text-style, security-notes, trust-folder or outside-files, and returns 0, when
# the window shows one of the screens that Claude Code can open with, waiting for a key
# that nobody presses there. The first two show until a person has opened Claude
# once on the account: `claude auth login` signs in without either. The third asks
# whether to trust the bot's folder. A start enters it as trusted beforehand, so
# it shows when that entry could not be made or went missing before Claude read it,
# or when the folder lies in a git repository: then it asks about the repository.
# The fourth asks whether the bot's instructions may bring in files from outside its
# folder. That is a person's to answer, so no start answers it.
#
# A conversation can hold the same words, and /theme has the same heading, so
# they count only as Claude draws them: the heading alone on its line, that of
# the text style with its own next line, the others with their own last line,
# and no rule below, as the input box (a run of U+2500) and Claude's panels (a run
# of U+2594) have one. Asked of windows that almost never show either, so a
# builtin answers first. Byte-safe: the locale changes nothing.
pane_first_use() {
    case "$1" in
        *'Choose the text style that looks best with your terminal'*) ;;
        *'Security notes'*'Press Enter to continue'*) ;;
        *'Trust this '*'enter to confirm'*) ;;
        *'Allow external CLAUDE.md file imports?'*'enter to confirm'*) ;;
        *) return 1 ;;
    esac
    printf '%s\n' "$1" | LC_ALL=C awk '
        { line = $0; gsub(/^[ \t]+|[ \t\r]+$/, "", line) }
        heading && line == "To change this later, run /theme" { screen = "text-style" }
        { heading = (line == "Choose the text style that looks best with your terminal") }
        line == "Security notes:" || line == "Security notes" { screen = "security-notes" }
        line ~ /^Trust this (folder|repository)[^?]*[?]$/ { screen = "trust-folder" }
        line == "Allow external CLAUDE.md file imports?" { screen = "outside-files" }
        index(line, "\342\224\200\342\224\200\342\224\200") { screen = "" }
        index(line, "\342\226\224\342\226\224\342\226\224") { screen = "" }
        line != "" { last = line }
        END {
            if (screen == "security-notes" && index(last, "Press Enter to continue") != 1) screen = ""
            if ((screen == "trust-folder" || screen == "outside-files") && index(last, "enter to confirm") != 1) screen = ""
            if (screen == "") exit 1
            print screen
        }'
}

# window_first_use <socket> <session>
# pane_first_use of the window as it is now.
window_first_use() {
    local pane
    pane=$(trap - ERR; bot_tmux "$1" capture-pane -t "$2" -p 2>/dev/null) || return 1
    pane_first_use "$pane"
}

# bot_first_use <bot_dir>
# The same of one bot, as one line of tab-separated fields: first-use, the screen,
# and the account folder the bot gives Claude, empty for the usual one. A person has
# to open Claude on that same account. TMUX_TMPDIR is the caller's to set.
bot_first_use() {
    local bot_dir="$1" socket session screen folder
    socket=$(tmux_socket_for_bot "$bot_dir") && session=$(tmux_session_name "$bot_dir") || return 1
    screen=$(window_first_use "$socket" "$session" || true)
    [ -n "$screen" ] || return 1
    folder=$(bot_conf_get_path "$bot_dir" CLAUDE_CONFIG_DIR "") || return 1
    printf 'first-use\t%s\t%s\n' "$screen" "$folder"
}

# first_use_note <socket> <session>
# What start-bot's log says of such a window: which screen, what to do, and
# what to run then. Runs in the bot's own environment, so CLAUDE_CONFIG_DIR is the
# account folder it gave Claude. claudlobby/first_use.py has the words for a command.
first_use_note() {
    local screen name open=claude start="run claudlobby ${FLEET_NAME:+--fleet $FLEET_NAME }bot start ${BOT_ID:-$2}"
    screen=$(window_first_use "$1" "$2" || true)
    case "$screen" in
        text-style) name='the text style' ;;
        security-notes) name='the security notes' ;;
        trust-folder) name='the question whether to trust the folder' ;;
        outside-files) name="the question about files outside the bot's folder" ;;
        *) return 1 ;;
    esac
    printf "FIRST_USE — its window waits at Claude's first-use screen (%s), and does not get past it by itself: " "$name"
    [ -z "${CLAUDE_CONFIG_DIR:-}" ] || open=$(printf 'CLAUDE_CONFIG_DIR=%q claude' "$CLAUDE_CONFIG_DIR")
    case "$screen" in
        trust-folder)
            printf '%s; if it asks again, open %s once in %q, answer Yes, and run it again\n' "$start" "$open" "$BOT_DIR"
            return 0 ;;
        outside-files)
            printf 'open %s once in %q and answer the question: No keeps those files out, ' "$open" "$BOT_DIR"
            printf 'Yes lets the bot read them, then %s\n' "$start"
            return 0 ;;
    esac
    printf 'open %s once in a terminal on this computer, keep the text style and press Enter past the security notes, ' "$open"
    printf 'then %s\n' "$start"
}

# pane_compact_ready <pane_text>
# The whole-screen idle test #1053's executor reads before it types /compact
# (keepalive.sh, compact_tick): on the tick's capture, and again on a capture
# taken under the pane's send lock just before the keys. Four facts, each a
# veto, read in this order on the WHOLE screen, never keepalive's last ten
# lines: no running turn (pane_is_busy; a task list or an agent tree drawn under
# the activity line pushes it out of those ten lines), no menu or dialog
# (pane_is_menu), no text in the input box (pane_is_held, pane_box_end_held),
# and an input prompt (pane_input_region finds the box, and pane_is_idle reads
# the screen idle). pane_is_idle alone proves nothing: it reads most running
# turns' screens as idle too, so it is the last leg, after the vetoes.
#
# Prints nothing and returns 0 when all four hold. Otherwise prints the first
# that failed (busy, menu, held, no_prompt) and returns 1, or no_utf8_locale
# when the host has no UTF-8 locale to read under. The locale is pinned
# (_pane_utf8_locale), so the answer is the same whatever its caller runs under:
# keepalive reads under its service manager's locale, and no unit the framework
# writes sets one.
pane_compact_ready() {
    local text="$1" region
    _pane_utf8_locale || { printf 'no_utf8_locale'; return 1; }
    local -x LC_ALL="$_PANE_UTF8_LOCALE"
    if pane_is_busy "$text"; then printf 'busy'; return 1; fi
    if pane_is_menu "$text"; then printf 'menu'; return 1; fi
    if pane_is_held "$text" || pane_box_end_held "$text"; then printf 'held'; return 1; fi
    region=$(pane_input_region "$text")
    if [ -z "$region" ] || ! pane_is_idle "$text"; then printf 'no_prompt'; return 1; fi
    return 0
}

# _pane_utf8_locale
# Sets _PANE_UTF8_LOCALE to the UTF-8 locale pane_compact_ready reads under:
# en_US.UTF-8 where the host has it, else C.UTF-8, in either spelling
# `locale -a` lists. Read once per shell; returns 1,
# setting nothing, when the host has neither.
_PANE_UTF8_LOCALE=""
_pane_utf8_locale() {
    [ -z "$_PANE_UTF8_LOCALE" ] || return 0
    local have name
    have=$'\n'"$(locale -a 2>/dev/null || true)"$'\n'
    for name in en_US.UTF-8 en_US.utf8 C.UTF-8 C.utf8; do
        case "$have" in
            *$'\n'"$name"$'\n'*) _PANE_UTF8_LOCALE="$name"; return 0 ;;
        esac
    done
    return 1
}

# pane_at_rest <pane_text>
# Returns 0 when the bot waits at an empty input box, with or without a
# suggestion in it. fleet-pulse asks this of pane_capture's frame, where a
# suggestion reads Try "...", whatever its words are.
# pane_compact_ready says yes to a bare prompt only, since /compact is typed
# nowhere else. When no_prompt is all it has against a screen, it has ruled out a
# running turn, a menu and typed text, and a box that holds a suggestion is at
# rest too. Two hints are no suggestion, because something is still owed: queued
# messages, and a message to send again after an API error.
pane_at_rest() {
    local why region
    why=$(trap - ERR; pane_compact_ready "$1") && return 0
    [ "$why" = no_prompt ] || return 1
    region=$(pane_input_region "$1")
    case "${region%%$'\n'*}" in
        *'Press up to edit queued messages'*|*'Resend your message to try again'*|\
            *'Send a message to try again'*) return 1 ;;
        *'Try "'*'"'*) return 0 ;;
    esac
    return 1
}

# _held_box_region <pane_text>
# The input box as held_delivery_match reads it: from the last line whose
# prompt glyph sits at column 0 to the end of the capture. Claude Code indents
# every row of the box under its first, so a ">" or a quoted glyph that the
# wrap puts at the start of a row (a quoted line, a redirect, a diff line)
# cannot start the box here, as it starts pane_input_region's indented match,
# which the menus and pickers need (#3041). A box taller than the pane has its
# first rows, prompt line included, out of view under a "↑ N more" border
# (_HELD_MARK_RE): the region then starts at that border when it is the lower
# of the two, so a prompt line in the transcript above cannot start it, and an
# old border above a box whose prompt line is in view does not either. Empty
# when neither is in view. Both are matched as bytes under LC_ALL=C.
_held_box_region() {
    printf '%s\n' "$1" | LC_ALL=C awk -v mark="$_HELD_MARK_RE" '
        { line[NR] = $0; if ($0 ~ /^(\342\235\257|>)/ || $0 ~ mark) last = NR }
        END { if (last) for (i = last; i <= NR; i++) print line[i] }'
}

# _held_box_squeezed <region>
# The input box's own text, from _held_box_region's first line (the glyph line;
# a "↑ N more" border is not text, so the box then starts on the row under it)
# to the rule drawn under the box, with the glyph and every blank (space, tab,
# CR, NBSP) removed, so the TUI's wrapping cannot change it. Under LC_ALL=C: the
# glyph (U+276F) and the rule (U+2500) are matched as bytes on every platform.
_held_box_squeezed() {
    printf '%s\n' "$1" | LC_ALL=C awk -v mark="$_HELD_MARK_RE" '
        function squeeze(t) { gsub(/[ \t\r]/, "", t); gsub("\302\240", "", t); return t }
        NR == 1 && $0 ~ mark { next }
        NR == 1 { sub(/^[ \t]*(\342\235\257|>)/, "") }
        NR > 1 { t = $0; gsub("\342\224\200", "", t)
                 if (t ~ /^[ \t]*$/ && $0 ~ /\342\224\200/) exit }
        { out = out squeeze($0) }
        END { printf "%s", out }'
}

# held_delivery_match <pane_text> <msg_id> [<before>]
# Whether the input box holds this one tracked delivery, unsubmitted, in a pane
# where pane_is_busy sees no running turn and no menu is open, so that an Enter
# may submit it (#2105). The messaging operation owner asks it before each of its
# at most two repair Enters, after a receipt wait found no receipt. <before> is
# what the owner read in the box just before its send (read_box: empty, held or
# unknown). It reads a capture only; it never sends a key. Prints one verdict; rc
# 0 only for `text`, `chip` or `tail`.
#
#   busy        pane_is_busy sees a running turn: Claude Code queues what is typed
#   not-held    pane_is_held refuses: an empty box, the queued-message hint, a
#               menu option (an Enter would CHOOSE it), Esc to cancel or go back
#               (pane_is_held is asked only when the box's prompt line is in view)
#   not-shown   pane_shows_payload_end refuses: the box does not show this
#               message's trailer, the end every tracked wire carries (#1236);
#               or a box under a "↑ N more" border also hides rows below it
#               ("↓ N more"), so its end is not in view
#   glued       text before this message's envelope, a second envelope heading,
#               or a second message's trailer: an Enter would submit more than
#               this message. Under a "↑ N more" border, any envelope heading in
#               view: the hidden rows above it hold text
#   chips       a paste chip beside other text, or more than one chip, or any
#               chip under a "↑ N more" border
#   chip-lines  the chip's "+N lines" is not this wire's newline count (one,
#               before the trailer) nor one more (the CR a swallowed Enter left)
#   text        the box starts with a Claudlobby envelope and ends with this
#               message's trailer, the only trailer in it
#   chip        the box holds one paste chip and nothing else, and <before> is
#               empty: a long payload is drawn as "[Pasted text #N +M lines]" and
#               its text cannot be read, so the chip is this send's or a racing
#               sender's (Chris's rule: one held message in an idle bot's box),
#               recorded as a chip match so a misfire is findable
#   chip-unproven  one chip, but the box was not seen empty before the send
#               (<before> held, unknown or absent): it may be an earlier paste
#   tail        the box's first rows are out of view under its "↑ N more"
#               border, the rows in view end with this message's trailer, the
#               only trailer and no envelope heading among them, and <before>
#               is empty: the same one-held-message rule as for a chip
#   tail-unproven  that box, but it was not seen empty before the send
#               (<before> held, unknown or absent)
held_delivery_match() {
    local pane="$1" msg_id="$2" before="${3:-}" region box trailer rest marked=
    if pane_is_busy "$pane"; then printf busy; return 1; fi
    # The box from its own first line, or from the "↑ N more" border of a box
    # whose first rows are out of view (marked).
    region=$(_held_box_region "$pane")
    case "$region" in '❯'*|'>'*|'') ;; *) marked=1 ;; esac
    # pane_is_held keeps the indented anchor of pane_input_region, where a menu
    # draws its pointer. A marked box has no prompt line for it to read.
    if [ -z "$marked" ] && ! pane_is_held "$pane"; then printf not-held; return 1; fi
    # Repair Enter requires stronger menu exclusion than a new-send refusal.
    # Even authored exit words are ambiguous here: never choose a dialog.
    case "$region" in
        *'Esc to cancel'*|*'Esc to go back'*) printf not-held; return 1 ;;
    esac
    box=$(_held_box_squeezed "$region")
    if [ -n "$marked" ]; then
        case "$region" in *'↓ '[0-9]*' more'*) printf not-shown; return 1 ;; esac
        # Before the end test, which lets a chip through.
        case "$box" in *'[Pastedtext#'*) printf chips; return 1 ;; esac
    fi
    trailer="⟦plane:${msg_id}⟧"
    if ! pane_shows_payload_end "$region" "$trailer"; then printf not-shown; return 1; fi
    if [ -n "$marked" ]; then
        case "$box" in
            *"$trailer") ;;
            *) printf glued; return 1 ;;
        esac
        case "${box%"$trailer"}" in
            *'⟦plane:'*|*'[Claudlobby'*) printf glued; return 1 ;;
        esac
        if [ "$before" = empty ]; then printf tail; return 0; fi
        printf tail-unproven; return 1
    fi
    case "$box" in
        *'[Pastedtext#'*)
            rest=$(printf '%s' "$box" | LC_ALL=C sed -nE "s/^$_PANE_PASTE_CHIP_RE\$/=\\2/p")
            case "$rest" in
                '') printf chips; return 1 ;;
                =1|=2) ;;
                *) printf chip-lines; return 1 ;;
            esac
            if [ "$before" = empty ]; then printf chip; return 0; fi
            printf chip-unproven; return 1 ;;
    esac
    case "$box" in
        '[Claudlobby'*"$trailer") ;;
        *) printf glued; return 1 ;;
    esac
    rest="${box%"$trailer"}"
    case "${rest#'[Claudlobby'}" in
        *'⟦plane:'*|*'[Claudlobby'*) printf glued; return 1 ;;
    esac
    printf text
    return 0
}

# held_later_match <pane_text> [<before>]
# The look behind keepalive's later press (keepalive.sh, held_press_tick;
# #3041). keepalive knows no message ID, so the box names one: its text must end
# with a trailer, and held_delivery_match, given <before>, must read the box as
# that message's `text` or `tail`. A paste chip never matches, whatever
# <before> says. Prints "<verdict> <msg_id> <sha>" and returns 0 on a match,
# <sha> being the squeezed box's sha256_hex32, so two looks can tell the same
# box from a changed one. Otherwise prints why (no-trailer, or
# held_delivery_match's verdict) and returns 1. It reads a capture only.
held_later_match() {
    local pane="$1" before="${2:-}" box id verdict
    box=$(_held_box_squeezed "$(_held_box_region "$pane")")
    id=$(printf '%s' "$box" | LC_ALL=C sed -nE 's/.*⟦plane:(msg_[0-9a-f]+)⟧$/\1/p')
    if [ -z "$id" ]; then printf no-trailer; return 1; fi
    verdict=$(trap - ERR; held_delivery_match "$pane" "$id" "$before") || { printf '%s' "$verdict"; return 1; }
    case "$verdict" in
        text|tail) ;;
        *) printf '%s' "$verdict"; return 1 ;;
    esac
    printf '%s %s %s' "$verdict" "$id" "$(sha256_hex32 "$box")"
}

# bot_dir_for_session <session> [bots_dir]
# Session name -> bot runtime dir, on stdout — _session_candidate_dir (the
# resolution shared with tmux_socket_for_session) plus an existence gate,
# so marker-based checks can find a bot's data/ from just its session name.
# Returns 1 (empty stdout) when no fleet has such a bot; rc 2 on empty arg.
bot_dir_for_session() {
    local target
    target=$(trap - ERR; _session_candidate_dir bot_dir_for_session "$@") || return $?
    [ -d "$target" ] || return 1
    printf '%s' "$target"
}

# The host compaction slot's own reader, asked about one bot (#1053, build PR
# 6): compaction-slot.py's status(), the function behind its `status --json`,
# so the rule for a live lease stays written once, in the slot. argv: the slot
# script, the fleet, the bot. One line on stdout, and exit 0, always: `held
# <seconds left>`, `free`, or `unreadable <why>`. claudlobby/message_transport.py
# runs the same text with no shell; a test holds the two equal, so change both.
_COMPACTION_LEASE_PY='# compaction-lease (#1053)
import importlib.util, sys
def answer(path, fleet, bot):
    spec = importlib.util.spec_from_file_location("compaction_slot", path)
    slot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(slot)
    out = slot.status()[1]
    lease = out.get("lease") or {}
    if out.get("state") != "held" or (lease.get("fleet"), lease.get("bot")) != (fleet, bot):
        return "free"
    left = lease.get("left_s")
    return "held %.1f" % (left if isinstance(left, (int, float)) else 0.0)
try:
    print(answer(*sys.argv[1:4]))
except Exception as e:
    print("unreadable %s: %s" % (type(e).__name__, " ".join(str(e).split())[:200]))
'

# compaction_lease_left <fleet> <bot>
# Whether a Claude Code compaction is in flight for <fleet>/<bot>, by the host
# compaction slot (compaction-slot.py, beside this file), whose lease the
# build's executor takes just before it types /compact (#1053, build PR 6).
# Prints the seconds left on a live lease that names the bot, and returns 0.
# Returns 1, printing nothing, when none does: no slot in this release, no
# lease, another bot's or another fleet's, one that has ended (released, at its
# end, or taken before a host reset), or a record the slot cannot read, which
# holds nothing by the slot's own rule. Returns 3, saying why on stderr, when
# the slot cannot be asked at all (no python3, no data root); the callers then
# go on as they did before the slot, so a broken reader never stops a send. A
# bot is named as its lease names it: its fleet and its ID, which is also the
# name of its tmux session. A python3 start per call: bot_is_busy asks only
# once the marker and the pane have read the bot idle.
compaction_lease_left() {
    local fleet="${1:-}" bot="${2:-}" slot="$_LIB_COMMON_DIR/compaction-slot.py" out
    [ -n "$fleet" ] && [ -n "$bot" ] && [ -f "$slot" ] || return 1
    out=$(python3 -I -S -c "$_COMPACTION_LEASE_PY" "$slot" "$fleet" "$bot" 2>/dev/null || true)
    case "$out" in
        'held '*) printf '%s\n' "${out#held }"; return 0 ;;
        free) return 1 ;;
    esac
    printf 'compaction_lease_left: the compaction slot could not be read for %s/%s (%s); read as no compaction in flight\n' \
        "$fleet" "$bot" "${out:-no answer from python3}" >&2
    return 3
}

# bot_is_busy <socket> <session> [bot_dir]
# THE busy check for keystroke injectors. Marker-first: a data/.last-tool-call
# fresher than KEEPALIVE_ACTIVE_WINDOW_S (default _ACTIVE_WINDOW_DEFAULT)
# reads BUSY without touching tmux (rendering-immune, and the common case for
# a working bot). Fallback: capture the pane and apply pane_is_busy; a pane it
# reads idle is still busy while a compaction lease names the bot
# (compaction_lease_left). bot_dir is resolved from the session name when not
# supplied; when unresolvable the pane and the lease decide.
# Returns 0 = busy (do NOT inject), 1 = not busy; rc 2 on empty session.
bot_is_busy() {
    local socket="${1:-}" session="${2:-}" bot_dir="${3:-}"
    if [ -z "$session" ]; then
        echo "bot_is_busy: empty session name" >&2
        return 2
    fi
    if [ -z "$bot_dir" ]; then
        bot_dir=$(trap - ERR; bot_dir_for_session "$session" 2>/dev/null) || true
    fi
    if [ -n "$bot_dir" ] && marker_age_within "$bot_dir/data/.last-tool-call" "${KEEPALIVE_ACTIVE_WINDOW_S:-$_ACTIVE_WINDOW_DEFAULT}"; then
        return 0
    fi
    local pane fleet
    pane=$(trap - ERR; bot_tmux "$socket" capture-pane -t "$session" -p 2>/dev/null | tail -10) || true
    pane_is_busy "$pane" && return 0
    # #1053 (build PR 6): the slot's lease decides for a compacting bot. On
    # Claude Code 2.1.319 its pane's footer draws "esc to interrupt" while the box
    # is empty or shows queued messages, but not while typed text sits in the box,
    # and its "Compacting conversation…" line is not the activity line's shape.
    # The bot's fleet comes from its own bot.conf; its ID is its session's name.
    fleet="${FLEET_NAME:-}"
    [ -z "$bot_dir" ] || fleet=$(bot_conf_get "$bot_dir" FLEET_NAME "$fleet")
    compaction_lease_left "$fleet" "$session" >/dev/null && return 0
    return 1
}

# marker_is_newer <marker_a> <marker_b>
# Returns 0 if marker_a exists AND its mtime >= marker_b's mtime (or marker_b
# is missing). Returns 1 otherwise. Used by fleet-pulse to compare .idle vs
# .last-tool-call without parsing pane text.
marker_is_newer() {
    local a="$1" b="$2"
    [ -f "$a" ] || return 1
    [ -f "$b" ] || return 0
    local a_epoch b_epoch
    a_epoch=$(trap - ERR; stat_mtime "$a" 2>/dev/null) || return 1
    b_epoch=$(trap - ERR; stat_mtime "$b" 2>/dev/null) || return 0
    [ "$a_epoch" -ge "$b_epoch" ]
}

# marker_age_within <marker> <max_age_s>
# Returns 0 if <marker> exists AND (now - its mtime) <= max_age_s, else 1.
# Treats a recently-touched marker as a rendering-immune liveness signal: e.g.
# data/.last-tool-call (bot-vitals.sh touches it on every tool call) lets a
# supervisor tell a working bot from an idle one without parsing pane glyphs,
# which churn with Claude Code's verb/spinner rendering.
marker_age_within() {
    local marker="$1" max_age="$2"
    [ -f "$marker" ] || return 1
    local m_epoch now_epoch
    m_epoch=$(trap - ERR; stat_mtime "$marker" 2>/dev/null) || return 1
    now_epoch=$(date +%s)
    [ "$(( now_epoch - m_epoch ))" -le "$max_age" ]
}

# keepalive re-stamps data/.held, data/.limit and data/.unknown on every tick
# (one a minute) that still sees that state, so a marker older than five ticks
# means it stopped seeing it (#2070, #2854).
_HELD_FRESH_S=300

# bot_is_usage_limited <bot_dir> -- rc 0 while a usage limit holds this bot, with
# USAGE_LIMIT_UNTIL set to the epoch the hold ends (#1598). THE check for a
# script that types into a pane on a timer: a prompt sent now only meets the
# limit again. Its count is the `due` of keepalive's usage_limit_tick: the
# recorded reset, 60 s (the print drops the seconds), then the bot's own
# KEEPALIVE_LIMIT_RESUME_GRACE_S. The hold ends there, never when data/.limit
# goes: keepalive stamps that file until a newer prompt is drawn. No record, a
# stale one, or one with no readable reset is no hold. rc 1 is the normal answer,
# so call it in an `if`, never in a substitution, where it would fire an ERR trap.
bot_is_usage_limited() {
    local reset="" grace
    USAGE_LIMIT_UNTIL=""
    marker_age_within "$1/data/.limit" "$_HELD_FRESH_S" || return 1
    { read -r _ reset _; } 2>/dev/null < "$1/data/.limit" || true
    case "$reset" in ''|*[!0-9]*) return 1 ;; esac
    grace=$(bot_conf_get "$1" KEEPALIVE_LIMIT_RESUME_GRACE_S 120)
    case "$grace" in ''|*[!0-9]*) grace=120 ;; esac
    grace=$((10#$grace))
    USAGE_LIMIT_UNTIL=$(( reset + 60 + grace ))
    [ "$(date +%s)" -lt "$USAGE_LIMIT_UNTIL" ]
}

# --- How often a notice came, and since when ----------------------------------

# A notice that comes again reads like the first one, so its reader cannot tell a
# new problem from one that has lasted for hours (#1089). Beside an episode's
# marker, <marker>.since keeps "<start>|<notices>": the epoch at which the problem
# began or was first seen, and how many notices of it went out. From the second
# notice on, the text says both.
#
# Only a text rests on it, never whether a notice goes out. What it does not know it
# does not say: an episode that was open before there was such a file, a record
# nobody can read and a start in the future leave the text as it is.
_EPISODE_SINCE=""
_EPISODE_COUNT=""
# Set to 1 by a notify_fn that reports success although nobody got the notice (no
# session to type into, no channel took it): that notice is marked, not counted.
_NOTICE_LOST=0

# episode_open <marker> [start]
# Reads an episode's record into _EPISODE_SINCE and _EPISODE_COUNT, both empty when
# it is not known, and writes one at the first sight of the problem. <start> is the
# problem's own start, where the caller knows it.
episode_open() {
    local start="${2:-}" raw="" since="" count=0 shape='^[0-9]{1,10}[|][0-9]{1,9}$'
    _EPISODE_SINCE="" _EPISODE_COUNT=""
    case "$start" in *[!0-9]*|???????????*) start="" ;; esac
    [ -z "$start" ] || start=$((10#$start))
    if [ -e "$1.since" ]; then
        { IFS= read -r raw < "$1.since"; } 2>/dev/null || true
        [[ "$raw" =~ $shape ]] || return 0
        since=$((10#${raw%%|*})) count=$((10#${raw#*|}))
        if [ "${start:-0}" -gt "$since" ] || { [ "$count" -gt 0 ] && [ ! -e "$1" ]; }; then
            # Another problem: the recorded one ended between two sweeps, or an
            # older pulse ended it and left the record.
            since="" count=0
        fi
    elif [ -e "$1" ]; then
        return 0
    fi
    _EPISODE_SINCE="${start:-${since:-$(date +%s)}}"
    _EPISODE_COUNT="$count"
    [ "$_EPISODE_SINCE|$_EPISODE_COUNT" = "$raw" ] || _episode_write "$1"
}

# episode_words
# "still true after 6 h 5 min, 2nd notice", for the notice about to go out. Nothing
# for a first one, for an unknown record, and inside the first minute.
episode_words() {
    local n=$((${_EPISODE_COUNT:-0} + 1)) nth=th s long rest=0 unit=""
    [ "$n" -gt 1 ] || return 0
    s=$(( $(date +%s) - _EPISODE_SINCE ))
    [ "$s" -ge 60 ] || return 0
    case "$n" in *1[123]) ;; *1) nth=st ;; *2) nth=nd ;; *3) nth=rd ;; esac
    if [ "$s" -ge 86400 ]; then
        long="$((s / 86400)) d" rest=$((s % 86400 / 3600)) unit=h
    elif [ "$s" -ge 3600 ]; then
        long="$((s / 3600)) h" rest=$((s % 3600 / 60)) unit=min
    else
        long="$((s / 60)) min"
    fi
    [ "$rest" -eq 0 ] || long="$long $rest $unit"
    printf 'still true after %s, %s%s notice\n' "$long" "$n" "$nth"
}

# episode_said <marker>
# Counts the notice that just went out.
episode_said() {
    [ -n "$_EPISODE_SINCE" ] || return 0
    _EPISODE_COUNT=$((_EPISODE_COUNT + 1))
    _episode_write "$1"
}

# In a subshell: the bash 3.2 of macOS keeps a text that printf could not write, as on
# a full disk, and puts it in front of what the next $( ) reads. A notice goes out right
# after this: it would find no chat, or end with these digits.
_episode_write() {
    { (printf '%s|%s\n' "$_EPISODE_SINCE" "$_EPISODE_COUNT") > "$1.since"; } 2>/dev/null || true
}

# --- Debounced notification ---------------------------------------------------

# debounce_notify <state_dir> <bot_id> <marker_suffix> <notify_fn> <message>
#                 [recipient] [renotify_after_s] [since]
# Fires the notification on first occurrence, then debounces. Caller clears the
# marker via debounce_clear when the condition resolves.
#
# <notify_fn> gets <message> as its one argument, and its exit status is the
# delivery verdict: 0 writes the marker, non-zero leaves it as it was, so the
# next call fires again (#900). A notify_fn that cannot see delivery returns 0
# and debounces exactly as before.
#
# <recipient> is an identity for WHO is being notified. The marker records it as
# its CONTENT, so a changed recipient re-fires: keying on <bot_id>.<suffix>
# alone recorded only THAT a notification fired, never to whom, so an alert
# fired once into whatever manager session existed at episode start and every
# later session was structurally unable to receive it (#831 — a manager restart
# mid-episode cost a 1.25-day dark-bot outage). Identity is the content and not
# part of the filename on purpose: one marker per (bot, suffix) cannot
# accumulate one-per-restart, and debounce_clear needs no glob.
#
# <renotify_after_s> re-fires once the marker ages past that many seconds (0 =
# never). It composes with, rather than replaces, the recipient check: identity
# cannot cover a send that failed silently or a reused pid, and a long episode
# should re-surface even to a recipient that never changed.
#
# Both are optional. With neither, this is the original fire-once-per-episode
# behavior, which is what an *action* debounce with no recipient wants
# (reload-fleet.sh's npx warm attempt).
#
# <since>, given, asks for the words of episode_words at the end of a notice that
# comes again: " Still true after 6 h 5 min, 2nd notice." (#1089). It is the start of
# the problem, or "" where the caller does not know it: the time then runs from the
# first call that saw the problem. A first notice, and a call without <since>, get
# <message> as it is.
#
# Rate limit on RE-ARMING after a recipient change (#1088). Not a limit on
# alerting: the first alert of an episode and the FIRST recipient change both
# fire unconditionally. Only the second and later changes inside the window are
# suppressed.
#
# Why the rate rather than the signal. The recipient token is
# `<session_created>-<pane_pid>`, and pane_pid churn is NOT a false signal —
# start-bot.sh runs CLAUDE_CMD as the pane command, so pane_pid IS the claude
# process, and a restart inside a surviving session loses the message just as
# surely as a session restart. Every new pid is genuinely a process that never
# saw the alert. So the token is right; what was missing is a bound on how often
# it may re-arm. A crashlooping manager produced 8 pages in 20 minutes.
#
# Why "first change is free" rather than a floor on marker age. Flooring the age
# suppresses the FIRST change too, which is the #831 property: a manager that
# restarted once must still be told. Measured — the real-tmux #831 rehearsal
# fails under an age floor ("restarted manager receives the alert": expected 1,
# got 0) and passes under this, because one restart is one change. The
# discriminator is how MANY changes, not how much time has passed.
#
# WHY 1800, since the number is the part a reader will want to change. Three
# constraints, and the value is the middle of them rather than a measurement:
#   - well ABOVE the 300s pulse interval, or a crashloop still pages every tick
#     — 1800 is six ticks, bounding it at two pages an hour instead of twelve
#   - well BELOW _RENOTIFY_AFTER_S (fleet-pulse.sh, 6h), or the recipient-change
#     path becomes less responsive than the time-based leg and the token stops
#     earning its place
#   - long enough that a crashloop is damped, short enough that a SECOND genuine
#     restart in the same episode is not swallowed for long
# UNRATIFIED: chosen to satisfy those three, never measured against operator
# tolerance, which is the only thing that could actually settle it. Raise it
# during a known crashloop via FLEET_PULSE_REARM_WINDOW_S; 0 disables the bound
# and restores pre-#1088 behaviour exactly.
#
# SHARED-FUNCTION CAVEAT: this lives in lib-common's debounce_notify, so it
# bounds EVERY caller, not only fleet-pulse. notify_currency's documented
# re-fires-on-situation-change contract is narrowed by the same window. Verified
# inert at the time of writing — its only callers are daily/weekly jobs, which
# cannot tick fast enough to reach the bound — but that is a property of the
# current call pattern, not of the design, and one faster caller makes it real.
_REARM_WINDOW_S_DEFAULT=1800

debounce_notify() {
    local state_dir="$1" bot_id="$2" suffix="$3" notify_fn="$4" message="$5"
    local recipient="${6:-}" renotify_after="${7:-0}"
    local marker="$state_dir/${bot_id}.${suffix}"
    local window="${FLEET_PULSE_REARM_WINDOW_S:-$_REARM_WINDOW_S_DEFAULT}"
    local fire=0 seen="" raw="" last_rearm=0 new_rearm=0 now words=""
    # Out-variable for callers that must distinguish "suppressed by the
    # debounce" from "sent" — those are different facts and a caller that
    # cannot tell them apart reports notices that were never raised. Reset
    # per call, deliberately: this is a shell global, so a caller in a loop
    # would otherwise read the PREVIOUS iteration verdict. Never a return
    # code, for the reason _emit_fleet_signal documents at length — callers
    # here run `set -euo pipefail` and call this unguarded, so a non-zero
    # would abort the watchdog that detected the condition.
    _DEBOUNCE_FIRED=0
    [ "$#" -lt 8 ] || episode_open "$marker" "$8"
    if [ ! -f "$marker" ]; then
        # First sighting of the condition always fires, and records NO re-arm —
        # so the first recipient change afterwards is still free.
        fire=1
        new_rearm=0
    else
        raw=$(cat "$marker" 2>/dev/null || true)
        # Marker format is `<recipient>|<last_rearm_epoch>`. A marker written
        # before #1088 is a bare recipient with no separator; it reads as zero
        # prior re-arms, so an upgrade never swallows the next change.
        case "$raw" in
            *"|"*) seen="${raw%%|*}"; last_rearm="${raw#*|}" ;;
            *)     seen="$raw"; last_rearm=0 ;;
        esac
        case "$last_rearm" in ''|*[!0-9]*) last_rearm=0 ;; esac
        new_rearm="$last_rearm"
        if [ -n "$recipient" ] && [ "$seen" != "$recipient" ]; then
            now=$(date +%s)
            # Free unless another change already re-armed inside this window.
            if [ "$window" -le 0 ] || [ "$(( now - last_rearm ))" -gt "$window" ]; then
                fire=1
                new_rearm="$now"
            fi
        elif [ "$renotify_after" -gt 0 ] && ! marker_age_within "$marker" "$renotify_after"; then
            # The age-out leg is not a re-arm, so it must not consume the budget
            # a genuine restart is entitled to.
            fire=1
        fi
    fi
    if [ "$fire" -eq 1 ]; then
        _DEBOUNCE_FIRED=1
        [ "$#" -lt 8 ] || words=$(episode_words)
        if [ -n "$words" ]; then
            case "$message" in *.) ;; *) message="$message." ;; esac
            message="$message Still ${words#still }."
        fi
        _NOTICE_LOST=0
        # Written only on fire, deliberately: the marker's MTIME is what
        # marker_age_within reads for the renotify window above, so touching it
        # on a suppressed tick would silently disable that second leg entirely.
        # And only when notify_fn reports success, because the marker is what
        # buys silence: a send that reached nobody must not buy the window
        # (#900; the fleet-pulse burst detector's rule). Called as the if
        # condition, so a failure neither aborts a set -e caller nor fires its
        # ERR trap.
        if "$notify_fn" "$message"; then
            (trap - ERR; printf '%s|%s' "$recipient" "$new_rearm") >"$marker"      # why so: _episode_write
            [ "$#" -lt 8 ] || [ "$_NOTICE_LOST" = 1 ] || episode_said "$marker"
        fi
    fi
}

# debounce_clear <state_dir> <bot_id> <marker_suffix>
# Remove the debounce marker, and the record beside it (episode_open), so the next
# occurrence fires again as a first notice. With neither it forks nothing:
# fleet-pulse clears every closed episode of every bot on every sweep.
debounce_clear() {
    [ -e "$1/${2}.${3}" ] || [ -e "$1/${2}.${3}.since" ] || return 0
    rm -f "$1/${2}.${3}" "$1/${2}.${3}.since"
}

# --- Help display ------------------------------------------------------------

show_help() {
    # Extract comment block from the caller (line 2 to first non-# line).
    # Strips the leading "# " prefix from each line.
    local script="${1:-$0}"
    awk 'NR == 1 { next }
         /^[^#]/ { exit }
         { sub(/^# ?/, ""); print }' "$script"
}

# --- Portable timestamps -----------------------------------------------------

ts_iso() {
    # ISO 8601 with timezone, e.g. 2026-05-08T14:30:00-04:00
    date -Iseconds 2>/dev/null || date +%Y-%m-%dT%H:%M:%S%z
}

date_relative() {
    # Portable relative date: date_relative "-7 days" [format]
    # Accepts GNU-style offsets: "-7 days", "7 days ago", "+1 month"
    local offset="${1:?Usage: date_relative '<offset>' [format]}"
    local fmt="${2:-%Y-%m-%d}"
    # A literal Z in the format is the ISO-8601 UTC designator, so a caller
    # asking for it must GET UTC. Computing in local time and stamping Z is a
    # lie no call-site review can catch, because the call site looks correct
    # (#918): rotate_jsonl_by_ts compared a local-time cutoff against UTC ts
    # values, skewing retention by the host offset -- reaped early east of UTC,
    # retained late west of it -- and eventually broke CI on main outright.
    # %Z is the zone-NAME directive and is NOT a UTC request, so every %X
    # directive is stripped before looking for a bare Z.
    local _bare_fmt _utc=""
    _bare_fmt=$(printf '%s' "$fmt" | sed 's/%.//g')
    case "$_bare_fmt" in
    *Z*) _utc="yes" ;;
    esac
    if [ "$_OS" = "Darwin" ]; then
        local sign num unit bsd_unit
        # Normalize "N unit ago" -> "-N unit"
        if printf '%s' "$offset" | grep -qiE '\bago$'; then
            offset="-$(printf '%s' "$offset" | sed -E 's/[[:space:]]*ago$//i')"
        fi
        sign=$(printf '%s' "$offset" | grep -oE '^[+-]' || echo "+")
        num=$(printf '%s' "$offset" | grep -oE '[0-9]+')
        unit=$(printf '%s' "$offset" | grep -oE '[a-zA-Z]+$')
        case "$unit" in
            day|days)       bsd_unit="d" ;;
            month|months)   bsd_unit="m" ;;
            year|years)     bsd_unit="y" ;;
            hour|hours)     bsd_unit="H" ;;
            minute|minutes) bsd_unit="M" ;;
            second|seconds) bsd_unit="S" ;;
            week|weeks)     bsd_unit="w" ;;
            *) echo "date_relative: unknown unit '$unit'" >&2; return 1 ;;
        esac
        if [ -n "$_utc" ]; then
            date -u -v"${sign}${num}${bsd_unit}" +"$fmt"
        else
            date -v"${sign}${num}${bsd_unit}" +"$fmt"
        fi
    else
        if [ -n "$_utc" ]; then
            date -u -d "$offset" +"$fmt"
        else
            date -d "$offset" +"$fmt"
        fi
    fi
}

# --- Portable stat -----------------------------------------------------------

stat_mtime() {
    # Print file modification time as epoch seconds
    local file="${1:?Usage: stat_mtime <file>}"
    if [ "$_OS" = "Darwin" ]; then
        stat -f %m "$file"
    else
        stat -c %Y "$file"
    fi
}

stat_mtime_ms() {
    # Print file modification time as epoch seconds with three decimals, cut to
    # the millisecond as a JavaScript timestamp is (1766402700.625). A Rust stat
    # can print the last nanoseconds of a millisecond as the next one.
    local file="${1:?Usage: stat_mtime_ms <file>}"
    if [ "$_OS" = "Darwin" ]; then
        stat -f %.3Fm "$file"
    else
        LC_ALL=C stat -c %.3Y "$file" # GNU stat prints the locale's decimal point
    fi
}

stat_size() {
    # Print a file's size in bytes, without reading it
    local file="${1:?Usage: stat_size <file>}"
    if [ "$_OS" = "Darwin" ]; then
        stat -f %z "$file"
    else
        stat -c %s "$file"
    fi
}

stat_mode() {
    # Print a file's permission bits in octal (644), the form chmod takes.
    # A symbolic link reports the file it names, never its own bits.
    local file="${1:?Usage: stat_mode <file>}"
    if [ "$_OS" = "Darwin" ]; then
        stat -L -f %Lp "$file"
    else
        stat -L -c %a "$file"
    fi
}

iso_to_epoch() {
    # Convert an ISO-8601 UTC timestamp (e.g. 2026-05-15T14:30:00Z) to epoch
    # seconds. Portable across GNU date (Linux) and BSD date (Darwin). Prints
    # nothing and returns non-zero if the input is empty or unparseable.
    local iso="${1:-}"
    [ -n "$iso" ] || return 1
    if [ "$_OS" = "Darwin" ]; then
        date -j -u -f "%Y-%m-%dT%H:%M:%SZ" "$iso" +%s 2>/dev/null
    else
        date -u -d "$iso" +%s 2>/dev/null
    fi
}

session_md_handoff_epoch() {
    # Echo a session.md's handoff time as epoch seconds. Prefers the doc-level
    # `last_updated:` ISO-8601 UTC frontmatter field (written by /claudna:session handoff
    # and robust to file touches the way mtime is not); falls back to the file
    # mtime for legacy artifacts that predate the field. Returns 1 if absent.
    # A missing or unparseable field is settled inside each substitution: on
    # bash 3.2 a failure there fires an ERR trap set by the caller, however the
    # call is guarded.
    local file="${1:?Usage: session_md_handoff_epoch <file>}" iso epoch
    [ -f "$file" ] || return 1
    iso=$(grep -m1 '^last_updated:' "$file" 2>/dev/null \
        | sed -E 's/^last_updated:[[:space:]]*//; s/[[:space:]]*$//' || true)
    if [ -n "$iso" ]; then
        epoch=$(iso_to_epoch "$iso" || true)
        [ -n "$epoch" ] && { printf '%s' "$epoch"; return 0; }
    fi
    stat_mtime "$file" 2>/dev/null
}

# handoff_files watch <bot_dir> | resume <bot_dir> <session_id>
# The session handoff files a reader checks, one absolute path per line, from
# the shared resolver, claudlobby/handoff_file.py (#2924). clauDNA 0.35 and
# later save each session's own R/sessions/<native session ID>/handoff.md;
# earlier versions and other providers save <bot_dir>/.claude/session.md.
# `watch` names the current session's own file alone once it exists, and
# both, its own first, until then (#2927); `resume` names the one a fresh
# session resumes from. It asks the CLI's private
# _handoff-files door, since a script cannot import the package a managed
# installation loads from its source. Without CLAUDLOBBY_CLI, or with no answer
# in time (said on stderr), it prints <bot_dir>/.claude/session.md alone: the
# one file these readers read before #2924. `watch` has 5 s. `resume` has 30: a
# start asks it once, and that file may be the wrong one. A slow answer holds up
# the start's own two prompts. A message waits for those 60 s at most, and the
# start's wait for the channel uses the same 60 s (message_transport.py,
# _await_start). `bot start --fresh` and `bot restart --fresh` of a bot with a
# channel wait for them too, inside their ceiling (rolling-restart.sh,
# rr_bot_ceiling).
handoff_files() {
    local bot_dir="${2:?Usage: handoff_files watch|resume <bot_dir> [session_id]}"
    local out="" line="" kept="" limit=5
    if [ "$1" = resume ]; then limit=30; fi
    case "${CLAUDLOBBY_CLI:-}" in
        /*) out="$(with_timeout "$limit" "$CLAUDLOBBY_CLI" _handoff-files "$@" || true)" ;;
    esac
    while IFS= read -r line; do
        case "$line" in
            /*) kept="$kept$line"$'\n' ;;
            '') ;;
            *) kept=""; break ;;
        esac
    done <<EOF
$out
EOF
    if [ -n "$kept" ]; then
        printf '%s' "$kept"
    else
        [ -z "${CLAUDLOBBY_CLI:-}" ] || printf 'handoff_files: no answer from _handoff-files %s; reading %s alone\n' \
            "$1" "$bot_dir/.claude/session.md" >&2
        printf '%s\n' "$bot_dir/.claude/session.md"
    fi
}

# --- Session-resume capability (#1163) ---------------------------------------
# start-bot injects a resume keystroke on EVERY start of EVERY bot. The command
# it sends is CONFIGURATION, not a literal in the boot path: a fleet running
# `plugins.include_defaults: false` — a supported configuration — has no clauDNA,
# and the old hardcode fired an unresolvable slash command into every pane on
# every boot, including on bots that never equipped `restart`.
#
# The rule this restores is the repo's own: consume siblings by contract, never
# by assertion. The DEFAULT below is the command shipped by the default plugin
# set (the pinned-sibling floor, `claudron_compat`'s shape); a fleet that ships a
# different session provider overrides it, and one that wants no resume at all
# sets it empty.
_SESSION_RESUME_COMMAND_DEFAULT='/claudna:session resume --auto'
_SESSION_HANDOFF_COMMAND_DEFAULT='/claudna:session handoff --auto'

# _session_plugin_paths <plugin> [config dir] — list the matching plugin paths.
# Both layouts are checked because the cache is keyed by MARKETPLACE and the
# plugin lives under it (measured: cache/Claudfather/claudna), while the
# unpacked skills live under marketplaces/.
_session_plugin_paths() {
    local p="${1:?}" base="${2:-${CLAUDE_CONFIG_DIR:-$HOME/.claude}}/plugins" d found=1
    for d in "$base"/cache/*/"$p" "$base"/marketplaces/*/"$p" "$base"/cache/"$p" ; do
        if [ -d "$d" ]; then printf '%s\n' "$d"; found=0; fi
    done
    return "$found"
}

# _session_plugin_off <plugin> <bot_dir> <config dir> <its paths, one a line>
# rc 0 when the bot's own settings turn this plugin off: its folder is in the
# profile, but the bot's session doesn't load it. A command names the plugin
# alone, the settings (.claude/settings.local.json) its marketplace too, so one
# that is on is enough, and so is a folder whose marketplace they don't name.
# Any doubt is a no: no file, one that jq can't read, a value other than false,
# or a launch with plugins or settings of its own, which the file doesn't show.
# And while the marketplace's copy is off, Claude Code may load one from another
# place: a skills folder of the profile or the bot, the profile's folder for
# plugins synced from claude.ai (how it is laid out isn't documented), or a
# folder in the profile's settings (it ignores CLAUDE_CODE_PLUGIN_DIRS in the
# bot's). Any plugin there is a doubt, whatever its name.
_session_plugin_off() {
    local settings="${2:-}/.claude/settings.local.json" off="" path=""
    [ -n "${2:-}" ] && [ -f "$settings" ] || return 1
    case "${CLAUDE_FLAGS:-}${CLAUDE_CODE_PLUGIN_DIRS:+ --plugin-dir}" in *--plugin-*|*--setting*) return 1 ;; esac
    for path in "$3"/skills/*/ "$2"/.claude/skills/*/ "$3"/plugins/synced/*/ "$3"/plugins/synced/*/*/; do
        [ ! -e "$path.claude-plugin/plugin.json" ] || return 1
    done
    [ ! -e "$3/settings.json" ] \
        || jq -e '(.env.CLAUDE_CODE_PLUGIN_DIRS // "") == ""' "$3/settings.json" >/dev/null 2>&1 || return 1
    off="$(trap - ERR; jq -r --arg plugin "$1@" '
        [.enabledPlugins | to_entries[] | select(.key | startswith($plugin))]
        | if all(.value == false) then .[].key[($plugin | length):] else empty end' "$settings" 2>/dev/null)" || return 1
    while IFS= read -r path; do
        path="${path%/*}"
        case $'\n'"$off"$'\n' in *$'\n'"${path##*/}"$'\n'*) ;; *) return 1 ;; esac
    done <<EOF
$4
EOF
}

# session_command_status <command> [bot_dir] — echo one status token. Serves
# explicit handoff commands; routine continuation does not inject a Skill.
#   rc 0 -> INJECT      available | unverifiable
#   rc 1 -> SKIP        no-command | provider-absent:<plugin> (not installed) |
#                       plugin-off:<plugin> (the bot's own settings turn it off)
#
# FAIL OPEN when the answer cannot be established, and that asymmetry is
# deliberate rather than lazy. Injecting a command that does not resolve costs
# one wasted keystroke and is VISIBLE in the pane. Failing to inject when we
# should have costs the session its context, SILENTLY — which is the failure
# #1163 opened with. So only a positive finding of absence suppresses the send;
# "I could not tell" sends and says so.
# One resolution owner. The scalar compatibility door below preserves the old
# verdicts; bootstrap consumes the same selected account and discovered paths.
_session_command_resolve() {
    local cmd="${1-}" bot_dir="${2-}" plugin skill
    _SESSION_COMMAND_ACCOUNT="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
    _SESSION_COMMAND_FIRST="${cmd%% *}"
    _SESSION_COMMAND_ARGS="${cmd#"$_SESSION_COMMAND_FIRST"}"
    _SESSION_COMMAND_PATHS=""
    _SESSION_COMMAND_LOCAL=""
    _SESSION_COMMAND_STATUS=unverifiable
    if [ -z "$cmd" ]; then _SESSION_COMMAND_STATUS=no-command; return 1; fi
    case "$_SESSION_COMMAND_FIRST" in
        /*:*)
            plugin="${_SESSION_COMMAND_FIRST#/}"; plugin="${plugin%%:*}"
            _SESSION_COMMAND_PATHS="$(_session_plugin_paths "$plugin" "$_SESSION_COMMAND_ACCOUNT" || true)"
            if [ -n "$_SESSION_COMMAND_PATHS" ]; then
                if _session_plugin_off "$plugin" "$bot_dir" "$_SESSION_COMMAND_ACCOUNT" "$_SESSION_COMMAND_PATHS"; then
                    _SESSION_COMMAND_STATUS="plugin-off:$plugin"; return 1
                fi
                _SESSION_COMMAND_STATUS=available; return 0
            fi
            _SESSION_COMMAND_STATUS="provider-absent:$plugin"; return 1 ;;
        /*)
            skill="${_SESSION_COMMAND_FIRST#/}"
            if [ -n "$bot_dir" ] && [ -e "$bot_dir/.claude/skills/$skill" ]; then
                _SESSION_COMMAND_LOCAL="$bot_dir/.claude/skills/$skill"
                _SESSION_COMMAND_STATUS=available
            fi ;;
    esac
    return 0
}

session_command_status() {
    local rc=0
    _session_command_resolve "$@" || rc=$?
    printf '%s' "$_SESSION_COMMAND_STATUS"
    return "$rc"
}

# fresh_handoff_verdict <handoff file> <bot_dir>
# Whether a fresh session is told to read this saved handoff, in _FRESH_HANDOFF:
# read, too_old, no_command, or none (no file, or no time to judge it by).
# _FRESH_HANDOFF_AGE is its age in seconds, empty for none; at
# _FRESH_HANDOFF_LIMIT seconds it is too old. The one place for this rule:
# fresh_session_resume below follows it at the start, and `bot restart --fresh`
# asks it before the stop (svc_bot_fresh_handoff, #1638).
fresh_handoff_verdict() {
    local handoff="$1" epoch=""
    _FRESH_HANDOFF=none
    _FRESH_HANDOFF_AGE=""
    _FRESH_HANDOFF_LIMIT="${RESUME_MAX_AGE_S:-86400}"
    case "$_FRESH_HANDOFF_LIMIT" in ''|*[!0-9]*) _FRESH_HANDOFF_LIMIT=86400 ;; esac
    [ -f "$handoff" ] || return 0
    epoch="$(session_md_handoff_epoch "$handoff" || true)"
    case "$epoch" in ''|*[!0-9]*) return 0 ;; esac
    _FRESH_HANDOFF_AGE="$(( $(date +%s) - epoch ))"
    if [ "$_FRESH_HANDOFF_AGE" -ge "$_FRESH_HANDOFF_LIMIT" ]; then
        _FRESH_HANDOFF=too_old
    elif _session_command_resolve "${SESSION_RESUME_COMMAND-$_SESSION_RESUME_COMMAND_DEFAULT}" "$2"; then
        _FRESH_HANDOFF=read
    else
        _FRESH_HANDOFF=no_command
    fi
}

# fresh_session_resume <mode> <bot_dir> <socket> <session> <log> <ticks> [<session_id>]
# A fresh native session (`bot restart --fresh`, or any launch that mints a new
# UUID) first restores the bot's saved handoff, so a fresh session means an
# empty context, not a lost one (#2696). It sends SESSION_RESUME_COMMAND (empty
# sends nothing) as its own submission before the authored startup, while the
# handoff's last_updated, else its mtime, is under RESUME_MAX_AGE_S (86400) old.
# The handoff is the one the session this fresh one replaced saved (#2924):
# handoff_files names that session's own file when it has one, else
# .claude/session.md, which is also the file read with no session ID. When it
# got no answer, the log says so.
# A handoff that is too old, or that no command can read, is a resume_skipped
# event with the reason (#1638). No handoff records nothing: a new bot has none,
# and `none` also stands for a file with no time to judge it by.
# Exact continuation already holds the conversation and sends nothing. Success
# is submission evidence only, never a completed resume.
fresh_session_resume() {
    local mode="$1" bot_dir="$2" socket="$3" session="$4" log="$5" ticks="$6" sid="${7:-}"
    local handoff="$2/.claude/session.md"
    local command="${SESSION_RESUME_COMMAND-$_SESSION_RESUME_COMMAND_DEFAULT}"
    [ "$mode" = fresh ] || return 0
    if [ -n "$sid" ]; then
        handoff="$(handoff_files resume "$bot_dir" "$sid" 2>> "$log" || true)"
        handoff="${handoff%%$'\n'*}"
    fi
    fresh_handoff_verdict "$handoff" "$bot_dir"
    if [ "$_FRESH_HANDOFF" = none ]; then return 0; fi
    if [ "$_FRESH_HANDOFF" = too_old ]; then
        printf '%s RESUME SKIP — fresh session; handoff older than %ss, starting clean\n' \
            "$(ts_iso)" "$_FRESH_HANDOFF_LIMIT" >> "$log"
        # 10#: a limit may be written with leading zeros, and JSON takes none.
        emit_fleet_event resume_skipped startup \
            "$(printf '{"reason":"too_old","handoff":"%s","age_s":%s,"limit_s":%s}' "$(json_escape "$handoff")" \
                "$_FRESH_HANDOFF_AGE" "$((10#$_FRESH_HANDOFF_LIMIT))")" || true
        return 0
    fi
    if [ "$_FRESH_HANDOFF" = no_command ]; then
        printf '%s RESUME SKIP — fresh session and handoff, but no resume command [%s]; it stays at %s\n' \
            "$(ts_iso)" "$_SESSION_COMMAND_STATUS" "$handoff" >> "$log"
        emit_fleet_event resume_skipped startup \
            "$(printf '{"reason":"%s","handoff":"%s"}' "$(json_escape "$_SESSION_COMMAND_STATUS")" \
                "$(json_escape "$handoff")")" || true
        return 0
    fi
    printf '%s RESUME — injecting resume command [%s; fresh session]: %s\n' \
        "$(ts_iso)" "$_SESSION_COMMAND_STATUS" "$command" >> "$log"
    _startup_send "$bot_dir" "$socket" "$session" "$log" "$ticks" resume RESUME "$command"
}

# _startup_send <bot_dir> <socket> <session> <log> <ticks> <kind> <label> <text>
# One of a start's two prompts. A send that can't read the screen types nothing, so the start may look again: once a
# second, _START_LOOKS times at most, and at a good look it sends again. After that it gives up: the log says NOT SENT,
# the start goes on as it does for a box with text, and start_unread_alert tells the lead. The other prompt is then
# tried once, with no second wait. A session that is gone ends the start.
_START_LOOKS=10
_START_UNREAD=""
_startup_send() {
    local bot_dir="$1" socket="$2" session="$3" log="$4" ticks="$5" kind="$6" label="$7" text="$8"
    local started rc=0 note looks=0 gone=0 prompt="its startup prompt"
    started="$(inject_stamp "$bot_dir" "$kind" sending)"
    PANE_READY_TICKS="$ticks" pane_send_verified "$socket" "$session" "$text" || rc=$?
    while [ "$rc" -eq 4 ] && [ "$_PANE_SEND_WHY" = recipient-unreadable ] && [ -z "$_START_UNREAD" ] &&
        [ "$looks" -lt "$_START_LOOKS" ] && [ "$gone" -lt 2 ]; do
        sleep 1
        looks=$((looks + 1))
        # The two looks that a send takes before its first key.
        if pane_capture "$socket" "$session" >/dev/null 2>&1 &&
            bot_tmux "$socket" display-message -p -t "$session" '#{pane_in_mode}' >/dev/null 2>&1; then
            rc=0 gone=0
            PANE_READY_TICKS="$ticks" pane_send_verified "$socket" "$session" "$text" || rc=$?
        elif check_tmux_session "$session" "$socket"; then
            gone=0
        else
            gone=$((gone + 1))
        fi
    done
    inject_stamp "$bot_dir" "$kind" done "$rc" "$started" >/dev/null
    if [ "$rc" -eq 4 ] && [ "$_PANE_SEND_WHY" = recipient-first-use ] &&
        note=$(trap - ERR; first_use_note "$socket" "$session"); then
        printf '%s %s — NOT SENT: %s\n' "$(ts_iso)" "$label" "$note" >> "$log"
        return 0
    fi
    if [ "$rc" -eq 4 ] && [ "$_PANE_SEND_WHY" = recipient-unreadable ]; then
        if ! check_tmux_session "$session" "$socket"; then
            printf '%s %s — NOT SENT: the session is gone, so the start ends\n' "$(ts_iso)" "$label" >> "$log"
            return 1
        fi
        printf '%s %s — NOT SENT: the screen could not be read; nothing was typed\n' "$(ts_iso)" "$label" >> "$log"
        [ "$kind" != resume ] || prompt="its resume command"
        _START_UNREAD="${_START_UNREAD:+$_START_UNREAD or }$prompt"
        return 0
    fi
    boot_send_settled "$label" "$rc" "$log"
}

# start_unread_alert <bot_dir>
# One FLEET ALERT for a start that gave up on a screen it could not read, naming each prompt it did not send.
start_unread_alert() {
    [ -n "$_START_UNREAD" ] || return 0
    emit_failure_alert "$(dirname "$1")" "start_pane_unreadable" \
        "${BOT_ID:-${1##*/}} was started, but its screen could not be read, so the start did not send $_START_UNREAD. Nothing sends this again while it runs. Look at the bot's window; if it stands at an empty prompt, write to the bot." "${BOT_ID:-${1##*/}}"
}

# Only a genuinely new native session receives the authored startup prompt.
# Continuation resumes the provider transcript without another model turn.
startup_inject() {
    local bot_dir="$1" socket="$2" session="$3" log="$4" ticks="$5"
    local startup="${STARTUP_PROMPT:-}"
    if [ -n "$startup" ]; then
        _startup_send "$bot_dir" "$socket" "$session" "$log" "$ticks" startup STARTUP "set +H; $startup"
    fi
}

# --- Portable host facets (shared by fleet-memory-check + the plane probe) ---

# avail_ram_mb — available RAM in MB, cross-platform. One definition (moved
# from fleet-memory-check.sh so the plane host probe reads the SAME figure
# a health check does — a second copy would drift the number the operator
# sees between the two surfaces).
avail_ram_mb() {
    if [ -f /proc/meminfo ]; then
        # MemAvailable is the kernel's own "this much is usable" figure.
        # Fall back to MemFree if not present (very old kernels). Decide in
        # END — MemFree precedes MemAvailable in /proc/meminfo, so per-line
        # printing would emit BOTH numbers concatenated.
        awk '/^MemAvailable:/ { avail=$2 } /^MemFree:/ { free=$2 }
             END { v = (avail ? avail : free); printf "%d", v/1024 }' \
            /proc/meminfo
    else
        # macOS: vm_stat reports pages; multiply by page size (usually 4096).
        local page_size
        # `|| echo sysctl` is the not-sourced degradation, never a resolution rung
        page_size=$(pagesize 2>/dev/null || "$(sysctl_bin 2>/dev/null || echo sysctl)" -n hw.pagesize 2>/dev/null || echo 4096)
        vm_stat | awk -v ps="$page_size" '
            /Pages free/               { free = $3+0 }
            /Pages inactive/           { inactive = $3+0 }
            /Pages speculative/        { spec = $3+0 }
            END { printf "%d", (free + inactive + spec) * ps / 1048576 }'
    fi
}

# --- Portable df -------------------------------------------------------------

df_pcent() {
    # Print disk usage as a bare number (no %).
    local mount="${1:-/}"
    if df --output=pcent / >/dev/null 2>&1; then
        df --output=pcent "$mount" | tail -1 | tr -dc 0-9
    else
        df -P "$mount" | awk 'NR==2 {gsub("%",""); print $5}'
    fi
}

# proc_rss_kb <pid>
# Sum resident-set size (KB) of a process and its direct children. Portable:
# `ps -A -o pid=,ppid=,rss=` is read by both GNU and BSD ps, replacing the
# GNU-only `ps --ppid <pid>` selector, which errors on BSD/macOS and silently
# yields 0. One level deep — self plus direct children — the shape a tmux pane
# presents (the pane shell plus its `claude` child).
proc_rss_kb() {
    local root="${1:?Usage: proc_rss_kb <pid>}"
    ps -A -o pid=,ppid=,rss= 2>/dev/null \
        | awk -v r="$root" '$1 == r || $2 == r { s += $3 } END { print s + 0 }'
}

# --- Fleet path resolution ---------------------------------------------------

# resolve_fleet_dir <fleet> — echo the fleet overlay dir, flat OR nested.
# A real flat local/<fleet>/ wins. A marker-less flat husk yields to the unique
# local/<system>/<fleet>/ carrying a fleet.yaml (one level under a container).
# Marker-agnostic: a fleet is a dir with fleet.yaml. Empty output + nonzero if
# none. The bash twin of Python paths._find_fleet_dir — the ONE home for the
# flat-vs-nested rule every supervision path routes through.
resolve_fleet_dir() {
    require_data_root || return $?
    local fleet="$1" root="${CLAUDLOBBY_ROOT:?}" flat d
    flat="$root/local/$fleet"
    # Preserve the real-flat collision branch until callers distinguish
    # ambiguity from absence (#1608); they currently fall back to this path.
    if [ -f "$flat/fleet.yaml" ]; then printf '%s\n' "$flat"; return 0; fi
    # Nested: the unique local/<system>/<fleet>/ that carries a fleet.yaml.
    local match="" n=0
    for d in "$root"/local/*/"$fleet"; do
        # A real flat fleet is not a system container, even if a child has
        # the requested name and a fleet.yaml of its own (Python twin rule).
        [ -f "${d%/*}/fleet.yaml" ] && continue
        [ -f "$d/fleet.yaml" ] || continue
        match="$d"; n=$((n+1))
    done
    if [ "$n" -eq 1 ]; then printf '%s\n' "$match"; return 0; fi
    # Keep bare scaffolding (and existing ambiguous-husk behavior) when no
    # unique nested fleet can replace it. Never move or remove husk contents.
    if [ -d "$flat" ]; then printf '%s\n' "$flat"; return 0; fi
    return 1   # none, or ambiguous (F5 — caller decides; keep flat-first semantics)
}

# shellcheck disable=SC2120  # fleet arg is optional by design (env fallback);
# tmux_socket_for_session calls it argless, other-file callers pass a fleet.
resolve_bots_dir() {
    require_data_root || return $?
    # Resolve the runtime/bots directory for a fleet.
    # Usage: BOTS_DIR=$(resolve_bots_dir [fleet-name])
    # Falls back to CLAUDLOBBY_FLEET / FLEET_NAME env vars, then root-mode runtime/bots.
    local fleet="${1:-${CLAUDLOBBY_FLEET:-${FLEET_NAME:-}}}"
    local fleet_dir
    if [ -n "$fleet" ]; then
        # resolve_fleet_dir returns local/<fleet> for flat (byte-identical) or the
        # nested local/<system>/<fleet>; flat fallback keeps the pre-create path.
        fleet_dir=$(resolve_fleet_dir "$fleet") || fleet_dir="$CLAUDLOBBY_ROOT/local/$fleet"
        printf '%s' "$fleet_dir/runtime/bots"
    else
        printf '%s' "$CLAUDLOBBY_ROOT/runtime/bots"
    fi
}

# --- .env tier cascade — THE resolver (#1214 / #1226) ------------------------
#
# The four .env tiers in RUNTIME SOURCING ORDER, least specific first:
#
#   host   $HOME/.env
#   root   $CLAUDLOBBY_ROOT/.env
#   fleet  <fleet_dir>/.env
#   bot    <bot_dir>/.env
#
# Later wins, so the MOST SPECIFIC tier that assigns a key decides its value.
# "Assigns", not "supplies a value": sourcing is shell assignment, so an
# `export FOO=` at the bot tier beats a real secret at the fleet tier and
# resolves to the empty string. That is not a corner case — it is why
# GITHUB_PAT is present-but-empty on half the estate and the GitHub MCP has
# been wired to "" there, invisibly (#1213). A cascade that treats empty as
# absent would report those fleets as healthy, which is the defect, not the fix.
#
# ALL FOUR rows are always emitted, TAB-separated:
#
#     <tier>\t<path>\t<present|absent|unresolved>
#
# Absent rows are emitted rather than dropped because a consumer that must say
# "host: nothing there" cannot otherwise tell a tier that held nothing from a
# tier this function forgot. `unresolved` is distinct again: the tier does not
# APPLY (no fleet name, no CLAUDLOBBY_ROOT), which is a different fact from a
# tier that applies and is empty.
#
# THIS IS THE SSOT FOR THE ORDER. start-bot.sh builds the session's source list
# from it; the Python compositor reads it through claudlobby/_runtime_scripts/env-tiers.sh. Neither side
# keeps a copy — a private copy of a shared predicate is how a fleet-wide fact
# quietly forks, and it has already done so twice in this repo (#892, #1143).
#
# Usage: env_tier_rows [bot_dir] [fleet_name]
env_tier_rows() {
    local bot_dir="${1:-${BOT_DIR:-}}" fleet="${2:-${FLEET_NAME:-}}"
    local root="${CLAUDLOBBY_ROOT:-}" fleet_dir="${FLEET_ROOT:-}"
    [ -n "$fleet" ] || fleet_dir=""

    _env_tier_row host "${HOME:-}" ".env"
    _env_tier_row root "$root" ".env"

    if [ -z "$fleet_dir" ] && [ -n "$fleet" ] && [ -n "$root" ]; then
        # Flat local/<fleet> byte-identically, or nested local/<system>/<fleet>.
        # Same fallback start-bot.sh has always used: an unresolvable name still
        # names the flat path, so a not-yet-created fleet reports absent (the
        # truth) rather than unresolved (which would read as "does not apply").
        fleet_dir=$(resolve_fleet_dir "$fleet") || fleet_dir="$root/local/$fleet"
    fi
    _env_tier_row fleet "$fleet_dir" ".env"
    _env_tier_row bot "$bot_dir" ".env"
}

# One row of env_tier_rows. Empty dir => `unresolved` with an empty path: the
# tier does not apply in this context, which no path could honestly stand for.
_env_tier_row() {
    local tier="$1" dir="$2" leaf="$3" path=""
    if [ -z "$dir" ]; then
        printf '%s\t\tunresolved\n' "$tier"
        return 0
    fi
    path="$dir/$leaf"
    if [ -f "$path" ]; then
        printf '%s\t%s\tpresent\n' "$tier" "$path"
    else
        printf '%s\t%s\tabsent\n' "$tier" "$path"
    fi
}

# The tier paths that actually exist, in sourcing order, one per line. What a
# consumer wants when it is going to source them; `env_tier_rows` is what a
# consumer wants when it must report on the ones that are NOT there.
env_tier_present_files() {
    env_tier_rows "$@" | awk -F'\t' '$3 == "present" { print $2 }'
}

# host_bots_dirs
# Emit every bots dir on this host (one per line): root-mode runtime/bots when
# present, plus each local/<fleet>/runtime/bots. The named enumerator for
# host-scope scripts that report across every fleet (disk-monitor,
# fleet-memory-check). Signal routing's first_bot_with_conf_any_fleet keeps
# its own caller-dir-first loop — a different contract (the caller's dir may
# be any path, and root-mode is the caller's dir there, not a fallback).
host_bots_dirs() {
    require_data_root || return $?
    local d
    [ -d "$CLAUDLOBBY_ROOT/runtime/bots" ] && printf '%s\n' "$CLAUDLOBBY_ROOT/runtime/bots"
    for d in "$CLAUDLOBBY_ROOT"/local/*/runtime/bots; do
        [ -d "$d" ] && printf '%s\n' "$d"
    done
    # Nested vault: a fleet under a system container is one level deeper. The
    # [ -d ] guard drops the literal glob when nothing matches (flat = additive).
    for d in "$CLAUDLOBBY_ROOT"/local/*/*/runtime/bots; do
        [ -d "$d" ] && printf '%s\n' "$d"
    done
    return 0
}

# read_changing_folder <folder> <command> [args...]
# Run a command that reads all of <folder>, such as du or find, and print what it prints. A bot that works deletes
# files all the time. The command then says that a file it had just listed is gone, and ends with 1, although nothing
# is wrong: that counts as read. Any other complaint keeps the command's own end, and so does a folder that is itself
# gone. So does any other end: a command that was killed did not read the whole folder, whatever it had said before,
# and its last line can be cut off. And so do the words with which du and find give up a folder half-way, although
# these can end in the same way. Nothing is written to a file, as the disk may be full. Call it inside
# $(trap - ERR; ...) or a pipe.
read_changing_folder() {
    local folder="$1" said="" line rc=0
    shift
    { said=$(trap - ERR; LC_ALL=C "$@" 2>&1 >&3 3>&-) || rc=$?; } 3>&1
    [ "$rc" -ne 0 ] || return 0
    [ "$rc" -eq 1 ] && [ -n "$said" ] && [ -d "$folder" ] || return "$rc"
    printf '%s\n' "$said" 2>/dev/null | while IFS= read -r line; do
        case "$line" in
            *fts_read*|*"failed to read file names"*) exit 1 ;;
            *": No such file or directory") ;;
            *) exit 1 ;;
        esac
    done || return "$rc"
}

discover_fleet_manifests() {
    require_data_root || return $?
    # Emit "<fleet-name><TAB><path to its fleet.yaml>" for every fleet overlay on
    # this host, one per line.
    #
    # Bash sibling of claudlobby/paths.py::_iter_fleet_dirs, with ONE deliberate
    # difference: that helper yields candidate DIRS ungated at depth 1 so its
    # callers can filter, while every caller here needs to PARSE the manifest, so
    # this one yields only dirs that actually carry one.
    #
    # Enumerates depth 1 (local/<fleet>/) and depth 2 (local/<system>/<fleet>/),
    # descending only into depth-1 dirs that are CONTAINERS (no fleet.yaml of
    # their own) — never past two levels. Fleet name is the directory basename.
    #
    # Why this exists at all: fleet-state.json is host-shared, so attributing a
    # row to the fleet that declares it is a HOST-wide question and no bash
    # helper answered it. Hand-rolling that glob per caller is how two readers
    # end up disagreeing about which fleets exist (#892).
    local root="${CLAUDLOBBY_ROOT:?}" d c
    [ -d "$root/local" ] || return 0
    for d in "$root"/local/*/; do
        [ -d "$d" ] || continue
        if [ -f "${d}fleet.yaml" ]; then
            printf '%s\t%s\n' "$(basename "$d")" "${d}fleet.yaml"
            continue
        fi
        for c in "$d"*/; do
            [ -d "$c" ] || continue
            [ -f "${c}fleet.yaml" ] || continue
            printf '%s\t%s\n' "$(basename "$c")" "${c}fleet.yaml"
        done
    done
}

parse_fleet_bots() {
    # Emit the bot names declared in a fleet.yaml (one per line) — the single
    # source of truth for "which bots does this fleet own". Supervision scripts
    # (fleet-pulse, keepalive-all, reconcile-fleet) filter their runtime-dir glob
    # through this so stale/cross-fleet residue dirs are never health-checked.
    # Mirrors claudlobby's documented schema: `bots:` at 2-space indent, bot keys
    # at 4-space indent. Missing/unreadable file → no output, so callers fall back
    # to scanning every dir (preserves root-mode and pre-fleet.yaml behavior).
    local fleet_yaml="$1"
    [ -f "$fleet_yaml" ] || return 0
    awk '
        /^  bots:[ \t]*$/ {in_bots=1; next}
        in_bots && /^    [a-zA-Z_][a-zA-Z0-9_-]*:[ \t]*$/ {
            gsub(/[ \t:]/, "", $0); print
        }
        in_bots && /^  [a-zA-Z_]/ && !/^    / {in_bots=0}
    ' "$fleet_yaml"
}

bot_in_fleet() {
    # Membership predicate for the declared-bots list from parse_fleet_bots.
    # Usage: bot_in_fleet <bot-name> <newline-separated-declared-list>
    # Stateless (the list is passed, not captured) so fleet-pulse, keepalive-all,
    # and any future supervision script share ONE filter — no per-script drift.
    # Empty list (no/unreadable fleet.yaml → root-mode) → 0, i.e. "declared":
    # callers then scan every dir, preserving pre-fleet.yaml behavior.
    #
    # THIS LINE INVERTS AN EMPTY ROSTER INTO "EVERYTHING IS MINE" (#1146). That
    # is the point in root mode, and it is a hazard everywhere else: a manifest
    # that drifts out of the documented 2/4-space shape yields no bots, so the
    # caller stops filtering and acts on EVERY bot dir on the host — other
    # fleets included. Safe when the caller only reads or reports. Before adding
    # a caller that WRITES, RESTARTS or DELETES behind this predicate, read the
    # door note above declared_bots_strict and use the loud door instead.
    [ -z "$2" ] && return 0
    # Matched in the shell, never by a pipe into grep (#2428). grep -q exits at its
    # first match; the roster lines still to be written then met a closed pipe, and
    # under pipefail that failure read a declared bot as undeclared. Nor by a
    # here-string, which can need a file (see first_bot_with_conf_any_fleet).
    case $'\n'"$2"$'\n' in *$'\n'"$1"$'\n'*) return 0 ;; esac
    return 1
}

# declared_bots_strict [--bad-out FILE]
# Emit "<bot><TAB><fleet><TAB><bot_dir>" for every bot DECLARED across every
# fleet manifest on this host — the union, never a directory walk. It finds the
# manifests itself (discover_fleet_manifests) and takes none as an argument.
#
#   rc 0  every manifest parsed. FILE, when given, is left empty (created if it
#         was absent).
#   rc 1  at least one manifest was unusable. Rows for the parseable fleets are
#         still emitted, and one "<path><TAB><reason>" line per broken manifest
#         goes to FILE (stderr without --bad-out), so the CALLER decides whether
#         a partial roster is acceptable.
#   rc 2  refused before anything is read or written: an argument other than
#         --bad-out FILE, or a FILE that already holds content.
#
# FILE is an output and must be absent or empty. The helper only appends to it,
# so a path passed by mistake, such as a fleet.yaml read as the manifest to
# check, keeps every byte (#1131).
#
# THE SECOND DOOR, and why it is not parse_fleet_bots. That helper soft-fails by
# contract: a missing or unreadable fleet.yaml yields NO output, and bot_in_fleet
# reads an empty list as "declared", so its callers fall back to scanning every
# directory.
#
# THE DISCRIMINATOR IS WHAT THE CALLER DOES WITH AN EMPTY RESULT (#1146) — not
# whether the caller is an "action" or a "measurement". That earlier framing
# reached the right answer for the wrong reason, and then ENDORSED a destructive
# defect: a prune is an action, so the rule blessed it, and a CRLF-drifted
# sibling manifest let one fleet delete another fleet live row at rc 0 (#1143).
#
#   empty means DO NOTHING        -> soft is right. The no-op is the safe
#                                    direction, and a supervision filter must
#                                    keep working on a briefly broken host.
#   empty LICENSES A WRITE/DELETE -> soft is WRONG, whatever the caller is
#                                    called. Absence of evidence is being read
#                                    as evidence of absence. Use THIS door.
#
# Two traps when classifying a caller:
#   * bot_in_fleet INVERTS the empty. An empty roster makes every directory
#     "declared", so "do nothing" silently becomes "do it to every bot on the
#     host, including other fleets". Classify the PREDICATE, not just the parse
#     — six live callers reach their work through it.
#   * A measurement is the special case where empty licenses a WRONG NUMBER: a
#     denominator that silently shrinks by a whole fleet turns 6 of 21 into
#     6 of 19 and the baseline stops being comparable. Same rule, same verdict
#     (selfstart-snapshot.sh, and why composer.py::_fleet_bot_count() must not
#     be copied either).
#
# So there are deliberately TWO doors rather than one widened door: four
# supervision scripts depend on parse_fleet_bots staying soft, and this one
# fails loud. Neither is a fixed version of the other. They must agree on the
# happy path and diverge only on the failure path — gated by a test that runs
# both over the same manifests.
declared_bots_strict() {
    local bad_out="" fleet man names b bdir rc=0
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --bad-out)
                if [ "$#" -lt 2 ] || [ -z "$2" ]; then
                    echo "declared_bots_strict: --bad-out needs a file" >&2
                    return 2
                fi
                bad_out="$2"; shift 2 ;;
            *)
                echo "declared_bots_strict: refusing argument '$1': the helper reads every manifest itself, and its only option is --bad-out FILE, an output for the broken-manifest lines" >&2
                return 2 ;;
        esac
    done
    if [ -n "$bad_out" ] && [ -s "$bad_out" ]; then
        echo "declared_bots_strict: refusing --bad-out '$bad_out': it already holds content" >&2
        return 2
    fi
    require_data_root || return $?
    : "${CLAUDLOBBY_ROOT:?declared_bots_strict needs CLAUDLOBBY_ROOT}"
    local tmp_bad
    tmp_bad="$(mktemp "${TMPDIR:-/tmp}/declbots.XXXXXX")" || return 2
    while IFS="$(printf '\t')" read -r fleet man; do
        [ -n "$man" ] || continue
        if [ ! -r "$man" ]; then
            printf '%s\tunreadable\n' "$man" >> "$tmp_bad"; continue
        fi
        if ! grep -qE '^[[:space:]]*bots:[[:space:]]*(#.*)?$' "$man" 2>/dev/null; then
            printf '%s\tno bots: block\n' "$man" >> "$tmp_bad"; continue
        fi
        names="$(_bots_from_manifest "$man")"
        if [ -z "$names" ]; then
            printf '%s\tbots: block declares no bots\n' "$man" >> "$tmp_bad"; continue
        fi
        bdir="$(dirname "$man")/runtime/bots"
        while IFS= read -r b; do
            [ -n "$b" ] || continue
            printf '%s\t%s\t%s\n' "$b" "$fleet" "$bdir/$b"
        done <<EOF
$names
EOF
    done <<EOF
$(discover_fleet_manifests)
EOF
    if [ -s "$tmp_bad" ]; then
        rc=1
        if [ -n "$bad_out" ]; then cat "$tmp_bad" >> "$bad_out"; else cat "$tmp_bad" >&2; fi
    elif [ -n "$bad_out" ]; then
        : >> "$bad_out"
    fi
    rm -f "$tmp_bad"
    return "$rc"
}

# _bots_from_manifest <fleet.yaml> — bot keys, i.e. the first nesting level under
# `bots:`. Comments, blank lines, deeper keys and sibling top-level keys are all
# excluded, and an anchor on the key (`alex: &base`) is still a bot. Indentation
# is derived from the file rather than assumed, so a manifest written at a
# non-standard indent is parsed rather than silently read as empty.
_bots_from_manifest() {
    awk '
        /^[[:space:]]*#/ { next }
        !inbots && $0 ~ /^[[:space:]]*bots:[[:space:]]*(#.*)?$/ {
            match($0, /^[ ]*/); ind = RLENGTH; inbots = 1; botind = 0; next
        }
        inbots {
            if ($0 ~ /^[[:space:]]*$/) next
            match($0, /^[ ]*/); cur = RLENGTH
            if (cur <= ind) { inbots = 0; next }
            if (botind == 0) botind = cur
            if (cur == botind && $0 ~ /^[ ]*[A-Za-z0-9_-]+:[ ]*(&[A-Za-z0-9_-]+)?[ ]*(#.*)?$/) {
                k = $0; sub(/^[ ]*/, "", k); sub(/:.*$/, "", k); print k
            }
        }
    ' "$1" 2>/dev/null
}

# boot_start_class <transcript_dir> <boot_cmp_iso> [composed_startup_prompt]
# Classify HOW a bot's session came to life after a boot, from its transcript
# alone. Emits "<class><TAB><timestamp>":
#
#   payload <ts>   the WHOLE boot injection submitted. <ts> is when the bot's own
#                  composed prompt landed. Whether the bot did that itself or a
#                  rescuer did it for them is NOT decidable here: the caller
#                  settles it by comparing <ts> against an external receipt.
#   partial <ts>   something startup-shaped submitted at <ts>, but the bot's own
#                  composed STARTUP_PROMPT never did. See below.
#   inbound <ts>   the session was woken by an INBOUND CHANNEL MESSAGE. Neither
#                  self-start nor rescue, and the class that matters: a bot can
#                  be woken by a human messaging it, then run real work and
#                  report normally, while never having started on its own. Every
#                  liveness signal calls that healthy. Liveness is not self-start.
#   none    -      no post-boot user record at all.
#
# WHY `partial` EXISTS. A boot injection is TWO sends (see start-bot.sh): a bare
# `/claudna:session resume --auto` and then `set +H; $STARTUP_PROMPT`. Asserting
# that SOMETHING startup-shaped arrived passes a bot whose injection only half
# landed — measured, one bot's composed prompt was still unsubmitted 39 minutes
# after boot and another's never arrived at all, and both read as clean
# self-starters. So the whole injection is asserted, not any part of it.
#
# Only the PROSE half is asserted, and that asymmetry is forced rather than
# chosen: start-bot.sh sends the prose whenever STARTUP_PROMPT is non-empty, so
# its absence is decidable. The slash half is gated on fresh_session_resume,
# which depends on checkpoint freshness AT BOOT and is not recoverable
# afterwards — so a missing slash command cannot be distinguished from one that
# was correctly never sent, and claiming otherwise would manufacture defects.
#
# The prose is matched as `set +H; <prompt>`, the exact form start-bot.sh emits,
# against the bot's OWN composed value. That is a property check against the
# injector, not a guess at what a payload looks like — and it is the opposite
# discipline from the typing above ON PURPOSE. Typing asks "is this a payload at
# all", where payloads vary without limit and only the denylist survives.
# This asks "did THIS bot's known prompt land", which has exactly one right
# answer per bot and must be compared against the composed artifact. A resend in
# any other wording therefore reads as `partial`, which is the fail-closed
# direction: a bot is never promoted to self-starter on weaker evidence.
#
# With no prompt supplied the assertion is skipped and `payload` means only that
# the first record was one — callers that can read bot.conf should pass it.
#
# DENYLIST THE INVARIANT, NEVER ALLOWLIST THE VARIANT. This is the whole design
# and it is the reusable part. Startup payloads are authored per bot and vary
# without limit — one bot is sent prose, another a bare slash command that lands
# as <command-message> with no prose at all, and a rescuer types an approximation
# of neither. Any detector that tries to RECOGNISE a payload is matching the
# variant, and every one written for this failed. The two shapes that do NOT vary
# are machine-authored: the channel injection has exactly one form, and so does a
# tool_result record. So those are matched, and "payload" is simply what is left
# once they are excluded. Adding a bot, or rewording a prompt, cannot break it.
#
# isMeta is deliberately NOT filtered: channel injections ARE isMeta, so dropping
# meta records to remove system noise silently drops exactly the evidence this
# function exists to find.
#
# Residual ambiguity, stated because it is real: a payload that quotes the
# channel marker in its own text reads as inbound. That only ever moves a bot OUT
# of the self-started count, so it cannot inflate the headline — the one
# direction a measurement must not fail in.
boot_start_class() {
    local tdir="$1" boot_cmp="$2" prompt="${3:-}" f first="" prose="" esc="" wrapped=""
    for f in "$tdir"/*.jsonl; do
        [ -f "$f" ] || continue
        first="$(printf '%s\n%s\n' "$first" "$(awk -v boot="$boot_cmp" '
            index($0, "\"type\":\"user\"") == 0 { next }
            index($0, "\"type\":\"tool_result\"") { next }
            {
                i = index($0, "\"timestamp\":\"")
                if (i == 0) next
                rest = substr($0, i + 13)
                j = index(rest, "\"")
                if (j == 0) next
                ts = substr(rest, 1, j - 1)
                if (ts <= boot) next
                print ts "\t" (index($0, "<channel source=") ? "inbound" : "payload")
            }
        ' "$f" 2>/dev/null)" | grep -v '^$' | sort | head -1)"
    done
    if [ -z "$first" ]; then
        printf 'none\t-\n'
        return 0
    fi
    local cls ts
    cls="$(printf '%s' "$first" | cut -f2)"
    ts="$(printf '%s' "$first" | cut -f1)"

    if [ "$cls" = "payload" ] && [ -n "$prompt" ]; then
        # The record holds the prompt JSON-encoded, so the needle is escaped the
        # same way before a fixed-string search. Backslash first, or the escaping
        # of the quotes is itself re-escaped.
        esc="$(json_escape "$prompt")"
        wrapped="FLEET_STARTUP_INSTRUCTIONS_BEGIN\\n${esc}\\nFLEET_STARTUP_INSTRUCTIONS_END"
        for f in "$tdir"/*.jsonl; do
            [ -f "$f" ] || continue
            prose="$(printf '%s\n%s\n' "$prose" "$({ grep -F "set +H; $esc" "$f" 2>/dev/null; \
                    grep -F 'set +H; FLEET_STARTUP_BOOTSTRAP_V1' "$f" 2>/dev/null | grep -F "$wrapped" || true; } \
                | grep '"type":"user"' \
                | grep -o '"timestamp":"[^"]*"' | sed 's/.*:"//; s/"$//' \
                | awk -v boot="$boot_cmp" '$0 > boot')" | grep -v '^$' | sort | head -1)"
        done
        if [ -n "$prose" ]; then
            printf 'payload\t%s\n' "$prose"
        else
            printf 'partial\t%s\n' "$ts"
        fi
        return 0
    fi
    printf '%s\t%s\n' "$cls" "$ts"
}

# ── Boot facts: the doors a boot measurement reads ──────────────────────────
# Promoted here from selfstart-snapshot.sh (#1265), where both were private.
# That script was the only reader; the post-boot recorder is the second, and a
# private copy of a boot fact is exactly how a fleet-wide predicate forks —
# the rule declared_bots_strict and boot_start_class are already here for.
#
# The rung reader matters most: it decides when a bot was DUE, and two answers
# to that question would let the recorder and the snapshot describe the same
# boot differently with nothing flagging the disagreement.

# sysctl_bin — the sysctl binary, or rc 1. Bare `sysctl` is not on the PATH a
# launchd unit composes (/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:
# /usr/bin:/bin — no /usr/sbin), so every launcher and host job on the macOS
# host silently lost every sysctl read: measured 2026-09-21 on the primary host,
# where a restarted manager logged "boot epoch unresolvable" while the same
# call from an ssh shell answered. SYSCTL_BIN is the test seam (TMUX_BIN's shape).
sysctl_bin() {
    if [ -n "${SYSCTL_BIN:-}" ]; then printf '%s\n' "$SYSCTL_BIN"; return 0; fi
    if command -v sysctl >/dev/null 2>&1; then printf '%s\n' "sysctl"; return 0; fi
    if [ -x /usr/sbin/sysctl ]; then printf '%s\n' "/usr/sbin/sysctl"; return 0; fi
    return 1
}

# boot_epoch_from_sysctl — the host boot instant from kern.boottime, epoch
# seconds; rc 1 if sysctl is absent, silent, or answers something that is not a
# plausible epoch. ONE parser for the string
#   { sec = 1789855079, usec = 164678 } Sat Sep 19 17:57:59 2026
# because there were two: the greedy `.*sec *= *` form captured the USEC
# field (164678, a 1970 boot) on every macOS host — plane-host-probe.sh had
# already fixed its own copy of that bug (gauntlet SEV-1) while this one kept
# it. The first number in the string is sec; anything below 1e9 (2001-09-09)
# is the usec class or a stub and is refused rather than believed.
boot_epoch_from_sysctl() {
    local bin s e
    bin="$(sysctl_bin 2>/dev/null)" || return 1
    s="$(trap - ERR; "$bin" -n kern.boottime 2>/dev/null)" || true
    [ -n "$s" ] || return 1
    e="$(printf '%s\n' "$s" | sed -n 's/[^0-9]*\([0-9][0-9]*\).*/\1/p' | head -1)"
    case "$e" in ''|*[!0-9]*) return 1 ;; esac
    [ "$e" -ge 1000000000 ] || return 1
    printf '%s\n' "$e"
}

# resolve_boot_epoch — this host boot instant, epoch seconds. rc 1 if nothing
# answers. Override with CLAUDLOBBY_BOOT_EPOCH (test seam).
#
# GOTCHA (#1043): never `date -u -d "$(uptime -s)"`. uptime -s prints LOCAL
# time; -u makes date re-read that local string AS UTC, landing one offset off —
# silently wrong rather than obviously wrong. Parse local -> epoch first, then
# format FROM the epoch with -u.
resolve_boot_epoch() {
    if [ -n "${CLAUDLOBBY_BOOT_EPOCH:-}" ]; then
        printf '%s\n' "$CLAUDLOBBY_BOOT_EPOCH"; return 0
    fi
    local s e
    s="$(uptime -s 2>/dev/null || true)"
    if [ -n "$s" ]; then
        e="$(date -d "$s" +%s 2>/dev/null || true)"
        case "$e" in ''|*[!0-9]*) e="" ;; esac
        if [ -n "$e" ] && [ "$e" -ge 1000000000 ]; then printf '%s\n' "$e"; return 0; fi
    fi
    # macOS has no `uptime -s`; kern.boottime through the one parser above.
    if e="$(trap - ERR; boot_epoch_from_sysctl 2>/dev/null)"; then printf '%s\n' "$e"; return 0; fi
    # Linux without uptime(1): /proc/uptime is monotonic seconds since boot.
    if [ -r /proc/uptime ]; then
        local up now
        up="$(cut -d. -f1 < /proc/uptime 2>/dev/null)"
        now="$(date +%s 2>/dev/null)"
        # floored like the other rungs: on an RTC-less host a stale boot clock
        # makes this rung recompute from the same stale clock, so the floor only
        # changes WHICH rung answers there, never the answer -- stated, not hidden.
        if [ -n "$up" ] && [ -n "$now" ] && [ "$((now - up))" -ge 1000000000 ]; then printf '%s\n' "$((now - up))"; return 0; fi
    fi
    return 1
}

# boot_rung_for <bot_dir> — the boot-ladder rung this bot waits on, seconds.
#
# A bot cannot have self-started before systemd has launched it, and the boot
# ladder means most of them have not for the first minute. Each bot waits on an
# `ExecStartPre=/bin/sleep N` rung composed into its own unit (3s stagger,
# host-global, so a 21-bot host runs rungs 0..60). Read the rung rather than
# assume one: the stagger is a composer constant that will move, and hardcoding
# it here would silently decay.
#
# Anchored to start-of-line because the composed unit carries an explanatory
# COMMENT mentioning ExecStartPre, which an unanchored match would read as the
# directive. Returns -1 when no rung can be read (no unit, or a launchd plist,
# which staggers elsewhere) — never 0, because "no gate" and "gate at zero" must
# not be the same answer: an unreadable rung has to be reported as unknown
# rather than quietly asserting the bot was due.
boot_rung_for() {
    local d="$1" u r
    for u in "$d"/*.service; do
        [ -f "$u" ] || continue
        r="$(grep -E '^[[:space:]]*ExecStartPre=.*sleep[[:space:]]+[0-9]+' "$u" 2>/dev/null \
             | sed -n 's/.*sleep[[:space:]]*\([0-9][0-9]*\).*/\1/p' | tail -1)"
        if [ -n "$r" ]; then printf '%s\n' "$r"; return 0; fi
    done
    printf '%s\n' "-1"
}

# inject_stamp <bot_dir> <kind> <state> [rc] [begin_epoch] -> prints the epoch
# Gated by BOOT_CAPTURE_ENABLED=1 (per fleet); see the gate below for why.
# Record the instant start-bot.sh actually injects a keystroke payload into a
# pane (#1265 blocker 2). The service rung is NOT a proxy for it: measured on
# the 2026-09-07 boot every rung fired to the second off basic.target while the
# session appeared 36-168s later, so every bit of the variance sits downstream
# of ExecStart and none of it was recorded anywhere.
#
# A FILE, and deliberately not a plane event. This runs inside the boot storm
# being measured; a shim spawn per send would perturb the measurement it exists
# to take. boot-capture.sh reads the file and does the emitting, off the hot
# path.
#
# Written TWICE per send — `sending` before the call, `done` after — so a send
# that never returns leaves `state=sending` on disk rather than leaving nothing.
# A hung injection is the failure this issue is about, and it must not be the
# one case that records silence. start-bot.sh runs under `set -e`, so a failing
# send exits the script and the `sending` stamp is what survives; that is the
# intended record and no caller needs to catch the status to get it.
#
# Carries the boot epoch it belongs to. Like data/.spawn, the file is
# overwritten on every start, so a keepalive restart replaces a boot stamp with
# a plausible one describing a different event. Without this field the two are
# indistinguishable and the later one reads as authoritative.
inject_stamp() {
    local bot_dir="$1" kind="$2" state="$3" rc="${4:-}" begin="${5:-}"
    local now boot="" dur="-"
    now="$(date +%s 2>/dev/null)" || return 0
    # The epoch is printed unconditionally: the caller pairs `sending` with
    # `done` using it, and a gate that changed the RETURN shape would make the
    # call sites branch on arming. Only the WRITE is gated.
    #
    # `|| true` because start-bot.sh runs under `set -euo pipefail` and reaches
    # this through `_inject_t0="$(inject_stamp ...)"`: an unguarded failure here
    # propagates out of the command substitution and ABORTS THE BOT BOOT. Every
    # other statement in this function is already fail-open; this was the one
    # asymmetry, and a stamp must never be able to cost a boot (#1496 review).
    printf '%s\n' "$now" || true
    # OPT-IN, per fleet (BOOT_CAPTURE_ENABLED=1 in fleet.yaml `env:`). Not
    # caution about the write — it is a 60-byte file — but delivery: claudlobby/_runtime_scripts/ is
    # read on demand per use, so a root pull puts this on every bot on its next
    # start with no restart gate and no canary window. The flag is the only
    # place a rollout can be staged one fleet at a time.
    [ "${BOOT_CAPTURE_ENABLED:-0}" = "1" ] || return 0
    [ -n "$bot_dir" ] && [ -d "$bot_dir" ] || return 0
    boot="$(trap - ERR; resolve_boot_epoch 2>/dev/null)" || boot=""
    [ -n "$begin" ] && dur=$(( now - begin ))
    mkdir -p "$bot_dir/data" 2>/dev/null || true
    printf 'state=%s kind=%s at=%s epoch=%s boot=%s rc=%s dur=%s\n' \
        "$state" "$kind" "$(ts_iso)" "$now" "${boot:--}" "${rc:--}" "$dur" \
        > "$bot_dir/data/.inject" 2>/dev/null || true
    # Fail-open made STRUCTURAL rather than incidental. Today every exit path
    # already returns 0, but only because of statement ORDER: the
    # `[ -n "$begin" ] && dur=...` above returns 1 whenever begin is empty,
    # which is every `sending` call, and it is harmless solely because two
    # statements follow it. Reorder them and this function starts returning 1
    # into `_inject_t0="$(inject_stamp ...)"` under start-bot.sh's `set -e`.
    # A stamp must never be able to cost a boot, so say so once, here, instead
    # of depending on which line happens to be last.
    return 0
}

# boot_send_settled <label> <rc> <log>
# Says how one of start-bot's two boot sends ended, in its startup log. rc 3 is
# pane_send_verified's "not submitted" (#1236): the box never showed the
# payload, or still held it after the last Enter. The bot is up and that prompt
# was not submitted, so the boot goes on and the log says so (send_unsubmitted
# records which on the plane, and the send's stderr line says it too). rc 4
# means existing input refused the send without any new keystrokes; log NOT
# SENT and also continue, leaving the existing text untouched. Any other
# failure is returned, so under the caller's set -e and error trap it ends the
# boot as the unguarded send used to. Here rather than in start-bot.sh
# because a test runs start-bot's injection branches against this file alone.
boot_send_settled() {
    case "$2" in
        0) return 0 ;;
        3) printf '%s %s — NOT SUBMITTED: the input box never showed it, or still held it after the last Enter (#1236)\n' \
               "$(ts_iso)" "$1" >> "$3"
           return 0 ;;
        4) printf '%s %s — NOT SENT: the input box already held text, or a menu held the screen; no payload or Enter was sent\n' \
               "$(ts_iso)" "$1" >> "$3"
           return 0 ;;
        *) return "$2" ;;
    esac
}

# plugin_verify_required <python> <required-list> <bot-dir>
# Read only the selected account registry and installed plugin artifacts.
# Refuse unavailable evidence; never call the plugin manager or seed stamps.
plugin_verify_required() {
    local python="${1:?}" required="${2-}" bot_dir="${3:?}"
    [ -n "$required" ] || return 0
    "$python" -I -B - "${BASH_SOURCE[0]%/*}/../.." "${CLAUDE_CONFIG_DIR:-$HOME/.claude}" "$required" "$bot_dir" <<'PY'
from pathlib import Path
import sys

source, account, required, bot_dir = sys.argv[1:]
sys.path.insert(0, source)
from claudlobby.runtime_admission import verify_required_plugins

try:
    verify_required_plugins(Path(account), required.split(), Path(bot_dir))
except ValueError:
    print("start-bot: required plugins unavailable for this account; no plugins changed, launch refused", file=sys.stderr)
    sys.exit(3)
PY
}

# step_failure_reason <label> <rc> <command> < output
# How a failed step says what went wrong (#805): `<label> failed (exit <rc>)`
# and the last non-blank line of its own output, read on stdin. Exit 127 is
# the unresolvable-tool signature, so for it the reason names the command and
# the PATH it was not found on, pointing at the install rather than the work.
# A failed plugin update reads the same from the daily reload (_run_step in
# reload-fleet.sh) and from a bot start (_plugin_update below).
#
# Either detail is cleaned as a pane send cleans its text, less the space that
# can leave at either end, so the manager's pane shows the reason as the chat
# does. It keeps its first _STEP_FAILURE_DETAIL_BYTES bytes, never part of a
# character: Telegram refuses a message over 4,096 characters, and the alert
# would reach the pane but not the chat. The line can be any length, so the
# leading space goes by a case test and the cut comes before the trailing
# one: under a UTF-8 locale bash took seconds to strip a space from a 100 KB
# line with ${detail# } or ${detail% }.
_STEP_FAILURE_DETAIL_BYTES=300
step_failure_reason() {
    local label="$1" rc="$2" cmd="$3" detail
    detail=$(grep -v '^[[:space:]]*$' | tail -n 1 || true)
    [ "$rc" -ne 127 ] || detail="$cmd not found on PATH=$PATH"
    detail=$(sanitize_tmux_input "$detail")
    case "$detail" in " "*) detail=${detail:1} ;; esac
    detail=$(_utf8_head "$detail" "$_STEP_FAILURE_DETAIL_BYTES")
    detail="${detail% }"
    printf '%s failed (exit %d)%s' "$label" "$rc" "${detail:+: $detail}"
}

# _utf8_head <text> <max_bytes>
# Print the head of <text> that fits in <max_bytes> bytes, never part of a
# character: a cut that would land inside one backs off while the byte after
# it is a continuation byte, at most 3 times, as _pane_split_bytes backs off
# the end of a chunk. One cut, where the splitter walks every chunk of a long
# text. Bytes under a local LC_ALL=C, whatever the caller's locale.
_utf8_head() {
    local LC_ALL=C
    local text="$1" len="$2" back=0 c
    if [ "${#text}" -le "$len" ]; then
        printf '%s' "$text"
        return 0
    fi
    while [ "$back" -lt 3 ] && [ "$len" -gt 1 ]; do
        c=${text:$len:1}
        case "$_PANE_UTF8_CONT" in *"$c"*) ;; *) break ;; esac
        len=$((len - 1))
        back=$((back + 1))
    done
    printf '%s' "${text:0:$len}"
}

# _plugin_update <plugin> <claude_bin> <log>
# One `claude plugin update --scope user <plugin>` for plugin_ensure. Its
# output goes into <log> as it runs, as the reload streams a step, so a start
# killed mid-update still leaves it there; a failure reads it back from where
# this update began. A failed update logs `PLUGIN ERROR <reason>` and prints
# <reason> on stdout. Returns the status of the update.
_plugin_update() {
    local plugin="$1" claude_bin="$2" log="$3" rc=0 offset reason
    offset=$(wc -c 2>/dev/null < "$log" || true)
    offset="${offset//[!0-9]/}"    # BSD wc pads the count with spaces
    with_timeout 30 "$claude_bin" plugin update --scope user "$plugin" >> "$log" 2>&1 || rc=$?
    [ "$rc" -ne 0 ] || return 0
    reason=$(tail -c +"$(( ${offset:-0} + 1 ))" "$log" 2>/dev/null \
        | step_failure_reason "claude plugin update $plugin" "$rc" "$claude_bin" || true)
    echo "$(ts_iso) PLUGIN ERROR $reason" >> "$log"
    printf '%s\n' "$reason"
    return "$rc"
}

# _plugin_user_entry <registry> <plugin>
# Prints yes or no: does installed_plugins.json hold <plugin> at the user scope,
# where the framework installs and updates (#3303)? An entry for one directory
# is a no, and so is a file that is not there. A file that cannot be read prints
# unreadable. validator.py asks the same question.
_plugin_user_entry() {
    python3 -I -S -c '
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as registry:
        entries = json.load(registry)["plugins"].get(sys.argv[2], [])
    print("yes" if any(entry["scope"] == "user" for entry in entries) else "no")
except FileNotFoundError:
    print("no")
except (OSError, ValueError, KeyError, TypeError, AttributeError):
    print("unreadable")' "$1" "$2"
}

# plugin_ensure <plugin> <claude_bin> <log> <once_flag>
#
# Installs `plugin` via `claude plugin install` the moment
# installed_plugins.json holds no user-scope entry for it -- unconditionally,
# on every call, cold start included. That never changes with once_flag: a bot
# missing a required plugin must always get it. The one exception is a registry
# that cannot be read: Claude Code takes it for an empty one, so an update can
# only fail, and an install writes a new file that holds this plugin alone, the
# other plugins' entries gone. Neither runs then.
# Once installed, `claude plugin
# update` normally also runs on every call -- once_flag "0", which is how an
# un-regenerated bot.conf without BOOT_PLUGIN_UPDATE_ONCE reads, so a bot
# that predates the key keeps the per-start update it has today.
#
# once_flag "1" (BOOT_PLUGIN_UPDATE_ONCE from the sourced bot.conf) gates the
# update to at most once per host boot PER PLUGIN: a stamp file under
# $CLAUDLOBBY_ROOT/state/boot/, named for both the boot epoch and the plugin
# -- never one stamp for the whole boot, which would let the first plugin
# that updated successfully silence every other plugin in the Step 2 loop
# of start-bot.sh -- written under a shared lock so two callers checking the
# stamp at once cannot both decide it is missing. A failed update never
# writes the stamp, so the next call tries again rather than believing a
# boot that never actually updated.
#
# When the gate itself cannot be trusted it falls back to updating every
# call and says so in the log: the boot epoch unresolvable (resolve_boot_epoch
# failing -- no uptime/sysctl/proc answer, or the CLAUDLOBBY_BOOT_EPOCH test
# seam left empty), or the stamp directory unwritable. A clock claudlobby
# cannot read, or a stamp it cannot write, must not mean the plugin silently
# never updates again -- and with flock present an unwritable lock path
# fails the locked section BEFORE the update runs, so without the second
# guard such a host would update nothing and log nothing.
#
# Every update names the user scope (#3088). start-bot.sh changes into the
# bot's directory before its Step 2 loop, and with no --scope Claude Code
# picks the installation to update from the working directory: where that
# directory has a local entry in installed_plugins.json, the update lands on
# it and the user entry stays as it was. The install needs no flag:
# `claude plugin install` installs for the user scope by default.
#
# A failed update (non-zero exit, the 30 s limit included) prints its reason
# on stdout, whichever path ran it, and so does a registry that cannot be read;
# nothing else prints (#3090; see _plugin_update). start-bot.sh raises these
# once the bot is up.
#
# Called once per plugin from the Step 2 loop of start-bot.sh. Never
# propagates a failure -- a plugin-manager hiccup (network blip, cold
# marketplace cache) must not abort the boot it is called from -- and is
# errexit-safe on its own, not only when the caller wraps it in `|| true`:
# a bare `epoch="$(door)"` whose door returns 1 IS a failing statement under
# set -e, and the first cut aborted its own suite on exactly the
# unresolvable-clock case.

plugin_ensure() {
    local plugin="${1:?Usage: plugin_ensure <plugin> <claude_bin> <log> <once_flag>}"
    local claude_bin="${2:?Usage: plugin_ensure <plugin> <claude_bin> <log> <once_flag>}"
    local log="${3:?Usage: plugin_ensure <plugin> <claude_bin> <log> <once_flag>}"
    local once_flag="${4:-0}"

    local registry="$HOME/.claude/plugins/installed_plugins.json" reason
    case "$(_plugin_user_entry "$registry" "$plugin")" in
        yes) ;;
        no)
            echo "$(ts_iso) PLUGIN installing $plugin (no user-scope install)" >> "$log"
            with_timeout 30 "$claude_bin" plugin install "$plugin" >> "$log" 2>&1 || true
            return 0 ;;
        *)
            reason="$registry cannot be read, so $plugin was neither installed nor updated"
            echo "$(ts_iso) PLUGIN ERROR $reason" >> "$log"
            printf '%s\n' "$reason"
            return 0 ;;
    esac

    if [ "$once_flag" != "1" ]; then
        echo "$(ts_iso) PLUGIN updating $plugin" >> "$log"
        _plugin_update "$plugin" "$claude_bin" "$log" || true
        return 0
    fi

    # The `|| true` sits INSIDE the substitution: the door returns 1 when
    # nothing answers, and an unguarded assignment carries that status out
    # as a failing statement (errexit) -- see the function comment.
    local epoch
    epoch="$(resolve_boot_epoch 2>/dev/null || true)"
    if [ -z "$epoch" ]; then
        echo "$(ts_iso) PLUGIN update-once unavailable (boot epoch unresolvable) — updating $plugin" >> "$log"
        _plugin_update "$plugin" "$claude_bin" "$log" || true
        return 0
    fi

    # Per (epoch, plugin), never per boot alone -- see the function comment.
    local sanitized boot_dir stamp lockfile
    require_data_root || return $?
    sanitized="$(printf '%s' "$plugin" | tr -c 'A-Za-z0-9._-' '_')"
    boot_dir="$CLAUDLOBBY_ROOT/state/boot"
    stamp="$boot_dir/plugins-updated.$epoch.$sanitized"
    lockfile="$boot_dir/plugins.lock"
    if ! mkdir -p "$boot_dir" 2>/dev/null || [ ! -w "$boot_dir" ]; then
        echo "$(ts_iso) PLUGIN update-once unavailable (state dir unwritable: $boot_dir) — updating $plugin" >> "$log"
        _plugin_update "$plugin" "$claude_bin" "$log" || true
        return 0
    fi

    # Runs under with_lock: in-process behind the mkdir spinlock where flock
    # is absent (stock macOS), in a forked subshell where it is present
    # (Linux). It reads the locals above by dynamic scope and reports a
    # failed update through its return code and the reason _plugin_update
    # prints; all of these survive the fork.
    _plugin_update_once_locked() {
        if [ -e "$stamp" ]; then
            echo "$(ts_iso) PLUGIN update skipped (already run this boot): $plugin" >> "$log"
            return 0
        fi
        echo "$(ts_iso) PLUGIN updating $plugin" >> "$log"
        if _plugin_update "$plugin" "$claude_bin" "$log"; then
            touch "$stamp" 2>/dev/null || true
            return 0
        fi
        # A failed update must not stamp the boot as done -- the next call,
        # this boot or the next start, tries again.
        return 1
    }
    # The one degraded path that used to disclose nothing: with_lock returns
    # the body's status, so a failure here is either the lock rung itself
    # (the 200>>"$lockfile" redirection, a broken flock) or an update that
    # failed and deliberately did not stamp. Both leave the plugin
    # un-updated for this call, and every other fallback above says which
    # case it hit -- see the function header on a gate that cannot be
    # trusted having to say so.
    with_lock "$lockfile" _plugin_update_once_locked \
        || echo "$(ts_iso) PLUGIN update-once lock/update failed for $plugin — see above" >> "$log"
    return 0
}

# bot_planned_restart <bot_dir> [root]
# True while an update is stopping this bot to bring it back: the update's marker
# (<bot_dir>/data/.restarting, one JSON line written by claudlobby/planned_restart.py)
# is under an hour old and state/update.json still names that update, unfinished.
# Such a bot is coming back on its own: neither a fault nor a stop to report.
bot_planned_restart() {
    local marker="$1/data/.restarting" root="${2:-${CLAUDLOBBY_ROOT:-}}" line="" epoch="" request="" update=""
    [ -f "$marker" ] && [ -n "$root" ] || return 1
    line=$(trap - ERR; head -n 1 "$marker" 2>/dev/null) || return 1
    case "$line" in *'"by": "update"'*) ;; *) return 1 ;; esac
    epoch=$(printf '%s' "$line" | sed -n 's|.*"started_epoch": *\([0-9]\{1,12\}\)[^0-9].*|\1|p')
    request=$(printf '%s' "$line" | sed -n 's|.*"request_id": *"\([0-9a-f-]\{36\}\)".*|\1|p')
    [ -n "$epoch" ] && [ -n "$request" ] || return 1
    local age=$(( $(date +%s) - 10#$epoch ))
    [ "$age" -ge 0 ] && [ "$age" -lt 3600 ] || return 1
    # update.json is compact, sorted JSON (git_update.UpdateStore.save); a mismatch reads as no restart.
    update=$(trap - ERR; cat "$root/state/update.json" 2>/dev/null) || return 1
    case "$update" in *'"request_id":"'"$request"'"'*) ;; *) return 1 ;; esac
    case "$update" in *'"phase":"done"'*) return 1 ;; esac
    return 0
}

# bot_unit_present <bot-name> <bot_dir>
# True when the bot's host service unit exists (systemd unit file / launchd
# plist), under BOT_SERVICE from bot.conf or the bare bot name (pre-generate
# fallback). The unit-presence half of reconcile-fleet's "healthy" definition.
bot_unit_present() {
    local bot="$1" bot_dir="$2" svc
    svc=$(bot_conf_get "$bot_dir" BOT_SERVICE "$bot")
    case "$_OS" in
    Linux)
        [ -f "$HOME/.config/systemd/user/$svc.service" ] ||
            [ -f "$HOME/.config/systemd/user/$bot.service" ]
        ;;
    Darwin)
        [ -f "$HOME/Library/LaunchAgents/$svc.plist" ] ||
            [ -f "$HOME/Library/LaunchAgents/$bot.plist" ]
        ;;
    *)
        return 1
        ;;
    esac
}

# service_is_active <bot_service>
# rc 0 iff the bot's supervised service is active; non-zero == confirmed down
# (the actionable service_down signal the caller alerts on). Cross-platform sibling of
# bot_unit_present (which tests unit-FILE presence — this tests LIVE state), so
# fleet-pulse detection and its summary column share one OS-dispatch and cannot
# drift. Linux: `systemctl --user is-active` (non-zero for inactive/failed).
# macOS: `launchctl print gui/<uid>/<label>` — BOT_SERVICE is the launchd Label
# verbatim (composer sets the plist Label to the same string); a non-zero print
# means the job is not bootstrapped. Presence-based, mirroring status.py
# _check_launchd_service (a loaded KeepAlive agent reads active). _OS is
# Linux|Darwin by construction (detect_os); an unrecognized OS cannot prove down,
# so it reports active — the alert path never pages a host it cannot supervise.
service_is_active() {
    local svc="${1:?Usage: service_is_active <bot_service>}"
    case "$_OS" in
    Linux) systemctl --user is-active "$svc" >/dev/null 2>&1 ;;
    Darwin) launchctl print "gui/$(id -u)/$svc" >/dev/null 2>&1 ;;
    *) return 0 ;;
    esac
}

# Upper bound on how long service_is_starting will call a unit mid-boot.
# The cap exists for the boot that never finishes: without it a wedged spawner
# would suppress both the restart and the alarm forever — a bot that never comes
# back and nothing says so, the manufactured all-clear shape (#933), strictly
# worse than the false positives this predicate exists to remove.
#
# Budgeted against ONE PHASE, not the whole boot, which is why the composed boot
# stagger cannot eat it (see the age read below). In the ExecStart phase
# start-bot.sh waits up to 200s for the channel with the package's defaults
# (RC_READY_TIMEOUT_S, derived in boot.py) and, in a fresh session, up to 30s to
# learn which handoff to judge. 300s holds both, without much to spare, since the
# plugin steps, the start's two prompts and the channel check stand in the same
# phase. How long the host ladder grows does not matter to it. Matches the 300s default
# the bridge grace already uses. Override per-bot with KEEPALIVE_BOOT_GRACE_S
# (documented in documentation/environment-variables.md).
_BOOT_GRACE_S_DEFAULT=300

# _unit_start_facts <bot_service>
# The ONE read behind both boot predicates (service_is_starting and
# service_is_crash_looping, #1769): ActiveState, SubState, the two phase
# stamps and NRestarts, into _USF_ACTIVE / _USF_SUB / _USF_ENTER_US /
# _USF_EXEC_US / _USF_NRESTARTS, each empty when absent. Linux only; callers
# gate on _OS first. Moved here unchanged from service_is_starting so a boot
# and a loop are judged from one snapshot shape by one parser.
_unit_start_facts() {
    local _k _v
    _USF_ACTIVE="" _USF_SUB="" _USF_ENTER_US="" _USF_EXEC_US="" _USF_NRESTARTS=""
    # ONE show for all the properties: separate calls could straddle a state
    # change and compose a state pair that never existed.
    #
    # Parsed BY NAME (Key=Value), never by position, and deliberately without
    # --value: systemctl emits properties in ITS OWN order, not the order they
    # were requested. Positional reads happen to line up for some property sets
    # and silently transpose for others — adding a fourth -p here reordered the
    # output to ExecMainStart / ActiveState / SubState / InactiveExit, so the
    # state test read a timestamp as the ActiveState and the predicate answered
    # "not starting" for every unit in every state. Name-keyed parsing cannot
    # drift that way, and an absent property simply leaves its var empty — the
    # fifth -p (NRestarts, #1769) was added under exactly that protection.
    # `trap - ERR`: a user manager that cannot be asked leaves them all empty, and
    # that is an answer here, not a script_error at every start.
    while IFS='=' read -r _k _v; do
        case "$_k" in
        ActiveState) _USF_ACTIVE=$_v ;;
        SubState) _USF_SUB=$_v ;;
        InactiveExitTimestampMonotonic) _USF_ENTER_US=$_v ;;
        ExecMainStartTimestampMonotonic) _USF_EXEC_US=$_v ;;
        NRestarts) _USF_NRESTARTS=$_v ;;
        esac
    done <<EOF
$(trap - ERR; systemctl --user show -p ActiveState -p SubState \
    -p InactiveExitTimestampMonotonic -p ExecMainStartTimestampMonotonic \
    -p NRestarts "$1" 2>/dev/null | tr -d '\r')
EOF
}

# service_is_starting <bot_service>
# rc 0 iff the unit is provably MID-START: a boot is in flight, so an absent
# tmux session is expected and means neither "down" (fleet-pulse) nor "restart
# me" (keepalive). One predicate, two consumers, so detection and healing can
# never disagree about whether a bot is booting.
#
# Linux reads two systemd fields in one show, because the boot spans two states:
#   activating      → ExecStartPre, i.e. the boot-stagger sleep (3s..N)
#   active/running  → ExecStart (start-bot.sh) executing; tmux not up yet
#   active/exited   → steady state; a missing session here is REAL
#
# THE ASSUMPTION THIS RESTS ON, stated because violating it is silent:
# active/running means mid-boot ONLY while the composed unit keeps BOTH of
#   (a) an ExecStart that spawns and exits (start-bot.sh backgrounds tmux), and
#   (b) RemainAfterExit=yes, which holds the unit active after (a) exits.
# Drop either and active/running becomes the STEADY state of a healthy bot —
# this predicate would then return 0 forever, permanently disabling keepalive's
# dead-session watchdog and fleet-pulse's service_down alarm while every surface
# reads green. compose_systemd_unit carries the same warning, and
# tests/test_composer.py asserts the unit shape so a change breaks a test rather
# than the watchdog.
#
# ActiveState alone is NOT sufficient and was measured so: on the 2026-08-04
# boot storm all three of rajan's mid-boot restarts landed in active/running
# (unit active 17:23:41, restarts 17:24:34 / 17:25:32 / 17:26:19), never in
# activating. The activating window is only as wide as the stagger sleep; the
# window that actually strands a boot is 35-178s wide. See #1002.
#
# Sound in one direction only: rc 0 requires positive proof of a start in
# flight. macOS (launchctl print exposes no cheap sub-state) and any
# unrecognized OS return non-zero — the caller keeps its pre-existing behaviour
# rather than inheriting a suppression this function cannot justify.
service_is_starting() {
    local svc="${1:?Usage: service_is_starting <bot_service>}"
    [ "$_OS" = "Linux" ] || return 1

    local active sub enter_us exec_us since_us up_s grace
    _unit_start_facts "$svc"
    active=$_USF_ACTIVE sub=$_USF_SUB enter_us=$_USF_ENTER_US exec_us=$_USF_EXEC_US

    case "$active/$sub" in
    activating/*) since_us=$enter_us ;; # ExecStartPre: age from the start attempt
    active/running) since_us=$exec_us ;; # ExecStart: age from the spawner alone
    *) return 1 ;;
    esac

    # Age the CURRENT PHASE, not the whole boot. Both stamps are set by systemd
    # and reset by every restart, so unlike data/.spawn (touched after session
    # creation, hence stale through exactly the window this guards) neither can
    # carry a previous boot's value.
    #
    # Two stamps rather than one because InactiveExit fires at inactive->activating
    # and therefore INCLUDES the composed ExecStartPre stagger, which is host-global
    # (#1002) and grows with every fleet added. Measured on this host the last rung
    # is already 60s; billing that to the ExecStart budget would silently shrink it
    # as the estate grows, and the tail bot — the one the ladder pushed latest — is
    # exactly the bot that can least afford it. ExecMainStart fires when the spawner
    # actually starts, so the grace stays a statement about start-bot.sh alone.
    case "$since_us" in "" | *[!0-9]*) return 0 ;; esac # unreadable age: trust the state
    grace="${KEEPALIVE_BOOT_GRACE_S:-$_BOOT_GRACE_S_DEFAULT}"
    case "$grace" in "" | *[!0-9]*) grace=$_BOOT_GRACE_S_DEFAULT ;; esac
    # Builtin read, no forks; compare in whole seconds so the µs stamp needs no
    # scaling. Truncating both sides costs at most 1s against a 300s cap.
    # `10#` pins base 10 — an all-digit string with a leading zero is octal to
    # $(( )), and "value too great for base" aborts the caller under `set -e`,
    # at the one moment (just after a boot) this predicate matters most.
    read -r up_s _ < /proc/uptime || return 0 # unreadable clock: trust the state
    case "$up_s" in "" | *[!0-9.]*) return 0 ;; esac
    [ "$((10#${up_s%.*} - since_us / 1000000))" -lt "$grace" ]
}

# How many AUTOMATIC restarts in one start streak end the benefit of the doubt.
# One retry is what a transient looks like (a boot-lock timeout, a slow plugin
# fetch) and still reads as a boot. The second is never a boot in flight: it is
# systemd starting over a start that has already failed twice (#1769).
_CRASH_LOOP_RESTARTS=2

# service_is_crash_looping <bot_service>
# rc 0 iff the unit is failing its start over and over: it is in a START state
# (exactly the ones service_is_starting accepts: activating/*, active/running)
# AND systemd has automatically restarted it at least _CRASH_LOOP_RESTARTS
# times in this streak.
#
# WHY A SEPARATE FACT rather than a tighter service_is_starting (#1769). The
# starting gate ages the CURRENT PHASE on purpose (#1002): the composed stagger
# is host-global and grows with every fleet, so it must never eat the start
# budget. But systemd stamps a fresh phase on EVERY attempt of a Restart= loop
# (measured on systemd 252: even the RestartSec gap reads
# activating/auto-restart, under a new InactiveExit stamp), so a unit that fails
# every start reads "boot in flight" forever and the 300s cap never binds. On
# 2026-09-23 every bot on one host failed 30,316 starts in 23 h while the
# watchdogs logged 28,977 "boot in flight" skips and paged no one. A time bound
# cannot fix that without billing the stagger, so this counts ATTEMPTS, and each
# consumer decides what a loop means: fleet-pulse pages crash_loop, keepalive
# still refuses to stack its own restart on top of systemd, except in the
# few-millisecond deactivating/stop-post window between two attempts, which reads
# no verdict (3.1-14.3 ms per attempt on systemd 252, measured in the #1774 review).
#
# COUNTED FROM NRestarts, which is streak-scoped by construction on these units:
# a manual start or a reboot zeroes it, and a successful boot is TERMINAL
# (RemainAfterExit=yes holds active/exited until someone restarts it, zeroing
# it). So whatever NRestarts reads while the unit is STARTING belongs to the
# current failing streak, and no first-sighting marker is needed to scope it.
# keepalive's own restart zeroes it mid-streak too (measured: 3 -> 0). That is
# accepted rather than carried over (#1801): the loop reads as a loop again two
# attempts later, inside one pulse.
#
# Sets for the caller: CRASH_LOOP_RESTARTS (NRestarts), CRASH_LOOP_STATE
# (ActiveState/SubState) and CRASH_LOOP_VERDICT, one of:
#   looping   rc 0.
#   starting  a start state below the threshold: a boot, as far as this knows.
#   over      settled (active/exited), stopped (inactive/*) or given up
#             (failed/*, which is service_down's): no loop NOW.
#   none      cannot judge. deactivating/* is both the stop-post between two
#             failed attempts AND the deliberate stop of a settled unit whose
#             counter is stale; an unreadable counter is no count. Claims
#             nothing.
#   unknown   not Linux. launchd has its own throttle and no cheap counter, so
#             this never claims a loop there: sound in one direction only, like
#             service_is_starting.
service_is_crash_looping() {
    local svc="${1:?Usage: service_is_crash_looping <bot_service>}"
    local nr
    CRASH_LOOP_RESTARTS=0 CRASH_LOOP_STATE="" CRASH_LOOP_VERDICT=unknown
    [ "$_OS" = "Linux" ] || return 1

    _unit_start_facts "$svc"
    CRASH_LOOP_STATE="$_USF_ACTIVE/$_USF_SUB"
    case "$CRASH_LOOP_STATE" in
    activating/* | active/running) ;;
    active/exited | inactive/* | failed/*)
        CRASH_LOOP_VERDICT=over
        return 1
        ;;
    *)
        CRASH_LOOP_VERDICT=none
        return 1
        ;;
    esac

    nr=$_USF_NRESTARTS
    case "$nr" in "" | *[!0-9]*)
        CRASH_LOOP_VERDICT=none
        return 1
        ;;
    esac
    CRASH_LOOP_RESTARTS=$((10#$nr))
    if [ "$CRASH_LOOP_RESTARTS" -ge "$_CRASH_LOOP_RESTARTS" ]; then
        CRASH_LOOP_VERDICT=looping
        return 0
    fi
    CRASH_LOOP_VERDICT=starting
    return 1
}

# host_boot_id
# Prints this boot's ID, or nothing when it cannot be read: the kernel's
# boot_id on Linux (as host-health-check.sh reads it), kern.bootsessionuuid on
# macOS through sysctl_bin, because a launchd unit's PATH has no /usr/sbin. The
# one reader for the supervisor door that notes a start's cause and for
# start-bot.sh, which compares it with the ID the bot's last start left in
# data/.spawn. Two IDs are compared for equality only, never by time, so a
# clock that is wrong at boot cannot make a new boot look old. Always rc 0.
host_boot_id() {
    local id="" bin
    case "$_OS" in
    Linux) read -r id 2>/dev/null </proc/sys/kernel/random/boot_id || id="" ;;
    Darwin) bin=$(sysctl_bin 2>/dev/null) && id=$(trap - ERR; "$bin" -n kern.bootsessionuuid 2>/dev/null) || id="" ;;
    esac
    case "$id" in "" | *[!0123456789abcdefABCDEF-]*) return 0 ;; esac
    printf '%s' "$id"
}

# start_cause_take <bot_dir>
# Prints why this start of the bot happened, for start-bot.sh to record in
# bot_session_started, and removes data/.start-cause. In this order:
#   1. CLAUDLOBBY_START_CAUSE, when the caller ran start-bot.sh directly, or
#      the cause the supervisor door wrote into data/.start-cause, when it
#      carries this boot's ID: a unit runs start-bot.sh with its own fixed
#      environment, so a caller's variable never reaches it that way;
#   2. retry, when systemd is retrying a failed start (NRestarts above 0;
#      Linux only, launchd keeps no such counter);
#   3. boot, when data/.spawn holds a boot ID other than this one. An empty
#      or missing one, as the first start after this change leaves it, is not
#      a boot;
#   4. unattributed. Never a guess.
# A cause is one lowercase word; anything else is not a cause. Always rc 0.
start_cause_take() {
    local bot_dir="$1" boot noted="" noted_boot="" last_boot="" nr
    boot=$(host_boot_id)
    if [ -f "$bot_dir/data/.start-cause" ]; then
        read -r noted noted_boot 2>/dev/null <"$bot_dir/data/.start-cause" || true
        rm -f "$bot_dir/data/.start-cause" 2>/dev/null || true
    fi
    if _start_cause_word "${CLAUDLOBBY_START_CAUSE:-}"; then
        printf '%s' "$CLAUDLOBBY_START_CAUSE"
        return 0
    fi
    if [ -n "$boot" ] && [ "$noted_boot" = "$boot" ] && _start_cause_word "$noted"; then
        printf '%s' "$noted"
        return 0
    fi
    if [ "$_OS" = Linux ] && [ -n "${BOT_SERVICE:-}" ]; then
        _unit_start_facts "$BOT_SERVICE"
        nr=$_USF_NRESTARTS
        case "$nr" in "" | *[!0123456789]*) nr=0 ;; esac
        if [ "$((10#$nr))" -gt 0 ]; then
            printf retry
            return 0
        fi
    fi
    if [ -f "$bot_dir/data/.spawn" ]; then
        read -r last_boot 2>/dev/null <"$bot_dir/data/.spawn" || true
    fi
    if [ -n "$boot" ] && [ -n "$last_boot" ] && [ "$last_boot" != "$boot" ]; then
        printf boot
        return 0
    fi
    printf unattributed
    return 0
}

# _start_cause_word <value>: rc 0 iff <value> is one lowercase ASCII word. The
# letters are listed, not given as a range: bash 3.2 matches a range in the
# collation order of the locale.
_start_cause_word() {
    case "$1" in "" | *[!abcdefghijklmnopqrstuvwxyz]*) return 1 ;; esac
    return 0
}

# systemd_user_bus_available
# rc 0 iff a usable `systemctl --user` bus is reachable. The gate for harnesses
# that install a real user unit: macOS and any container without a user manager
# must SKIP rather than fail. Lives here because two private copies of a
# capability probe is how one harness gets fixed and its sibling silently keeps
# skipping (the seed_claude_auth lesson, below).
systemd_user_bus_available() {
    [ "$_OS" = "Linux" ] && systemctl --user show-environment >/dev/null 2>&1
}

# ---------------------------------------------------------------------------
# Framework source currency (#1009)
# ---------------------------------------------------------------------------
# One discovery predicate shared by the reporter (notify-behind.sh) and the
# applier (update-siblings.sh). Two private copies is how a watcher and an
# updater come to disagree about which repos exist — and #1009 is already a
# case of a currency surface silently not covering what everyone assumed it did.

# repo_remote_org <checkout>
# Owner segment of a checkout's origin remote, lowercased; empty when absent.
# Handles both spellings git produces:
#   https://host/Org/Repo.git   and   git@host:Org/Repo.git
# Lowercased because a remote's case is cosmetic to the forge but not to `=`,
# and a mismatch would silently unwatch a sibling.
#
# Reads the RAW configured value, not `git remote get-url`, which applies
# url.<base>.insteadOf rewriting: on a host with a corporate mirror rewrite the
# rewritten URL carries the MIRROR's owner, so every sibling would be judged
# against the wrong org. The configured value is the repo's stated identity;
# the rewrite is a transport detail.
repo_remote_org() {
    local url
    url=$(trap - ERR; git -C "${1:?repo_remote_org: <checkout> required}" config --get remote.origin.url 2>/dev/null) || return 0
    url=${url%.git}
    url=${url%/}
    # Branch on the URL FORM. An unconditional strip chain cannot do this: the
    # scp form is already reduced to Org/Repo once `user@host:` is gone, so the
    # https form's `host/` strip then eats the ORG — git@github.com:Org/Repo
    # parsed as "repo", every SSH-remote sibling silently failed the org match,
    # and #1009 came back. tests/test_source_currency.py pins all three forms.
    case "$url" in
    *://*)                # scheme://[user@]host/Org/Repo
        url=${url#*://}
        url=${url#*@}
        url=${url#*/}
        ;;
    *@*:*)                # user@host:Org/Repo  (scp-style)
        url=${url#*@}
        url=${url#*:}
        ;;
    *:*)                  # host:Org/Repo
        url=${url#*:}
        ;;
    esac
    printf '%s' "${url%%/*}" | tr '[:upper:]' '[:lower:]'
}

# repo_default_branch <checkout>
# Remote default branch from origin/HEAD, falling back to main. Resolved per
# repo rather than assumed: hardcoding main reports "in sync" forever for a
# sibling on master, and a watcher that cannot see a repo is worse than one
# that admits it, because silence reads as coverage.
repo_default_branch() {
    local ref
    ref=$(trap - ERR; git -C "${1:?repo_default_branch: <checkout> required}" symbolic-ref --quiet \
        refs/remotes/origin/HEAD 2>/dev/null) || true
    [ -n "$ref" ] && printf '%s' "${ref##*/}" && return 0
    printf 'main'
}

# repo_newest_tag <checkout>
# Highest RELEASE tag known locally, or empty. Version-sorted, not
# chronological: a backport tagged after a later release must not read as
# newest.
#
# Constrained to v<num>.<num>[.<num>] and pre-releases excluded, because this
# feeds an unattended fast-forward on a production fleet: an unfiltered
# `--sort=-v:refname` ranks v1.1.0-rc1 above v1.0.0, and a stray `nightly` or
# `backup-2026-08` tag outranks both. A release candidate is not a release.
#
# EMPTY IS MEANINGFUL and is the release-track rule both callers share: a repo
# with no release tags does not ship by cutting versions, so its default branch
# IS its release track. Measured on this host — claudlobby carries zero tags
# (it ships by merging to main) and Claudron carries three (it ships by cutting
# versions). Imposing one track on both would either leave claudlobby
# permanently un-updatable or auto-pull Claudron to unreleased dev code.
repo_newest_tag() {
    # `|| true`: grep exits 1 when a repo has NO release tags — the common,
    # expected case (claudlobby has none) — and `tag=$(repo_newest_tag ...)`
    # would propagate that straight into an errexit abort of the caller.
    git -C "${1:?repo_newest_tag: <checkout> required}" tag --list --sort=-v:refname \
        'v[0-9]*' 2>/dev/null | grep -E '^v[0-9]+\.[0-9]+(\.[0-9]+)?$' | head -1 || true
}

# notify_currency <repo-name> <event_type> <distinct-value> <message>
# A source-currency FLEET NOTICE, debounced per (repo, event_type).
#
# Debounced because the loudest of these conditions cannot be cleared by the
# fleet. `source_release_gap` — on the newest release while main has moved — is
# the NORMAL state of any actively-developed sibling, and it clears only when a
# human cuts a release; `sibling_update_blocked` on a dirty framework checkout
# is the normal state of a dogfooding host. Undebounced, those are a Telegram
# post a day and one a week, forever, on conditions nobody can resolve today.
# That trains operators to ignore FLEET NOTICE — which is the failure class
# #1009 is itself an instance of, so re-arming it here would be self-defeating.
#
# <distinct-value> is passed as debounce_notify's recipient, so the notice
# re-fires when the SITUATION CHANGES (the distance moved, a release was cut, a
# different commit landed) and otherwise only after the renotify window. A
# stalled condition stays quiet; a worsening one speaks up. A rejected notice
# is not marked, so it also fires again on the next run; one with no Telegram
# target at all is marked, since no later run could deliver it.
#
# Requires BOTS_DIR and STATE_DIR in the caller's scope.
#
# Sets _CURRENCY_OUTCOME to the verdict of THIS call: `delivered`,
# `undelivered` (raised, but not delivered) or `suppressed` (the
# debounce fired nothing at all). Three values rather than a boolean because
# collapsing any two of them re-creates the bug this seam exists to close: a
# caller that logs "raised" for all three cannot distinguish a healthy fleet
# from a dead Telegram token, and the log is the artifact a human audits.
#
# BOTH globals are reset before the call. _ALERT_DELIVERED is set inside
# _emit_fleet_signal and _DEBOUNCE_FIRED inside debounce_notify, so both
# survive across a caller loop; read without a reset, the second repo in a
# sweep inherits the first repo verdict. Measured shape, not a hypothetical:
# notify-behind sweeps every framework checkout in one process.
notify_currency() {
    local name="${1:?notify_currency: <repo-name> required}"
    local etype="${2:?notify_currency: <event_type> required}"
    local distinct="${3-}" message="${4:?notify_currency: <message> required}"
    # Returns the delivery verdict, so debounce_notify leaves an undelivered
    # notice unmarked. A marked one stays silent until the situation changes or
    # CURRENCY_RENOTIFY_S passes, 7 days by default (#900). Exit 2, no Telegram
    # target at all (a new install), counts as sent: no later run can deliver
    # it, and each retry would nudge the manager again. A rejected send (exit 3)
    # still retries.
    _nc_emit() {
        emit_fleet_notice "$BOTS_DIR" "$etype" "$1"
        [ "${_ALERT_DELIVERED:-0}" -eq 1 ] || [ "${_ALERT_TG_EXIT:-}" = 2 ]
    }
    _CURRENCY_OUTCOME=suppressed
    _ALERT_DELIVERED=0
    _DEBOUNCE_FIRED=0
    debounce_notify "$STATE_DIR" "$name" "$etype" _nc_emit \
        "$message" "$distinct" "${CURRENCY_RENOTIFY_S:-604800}"
    if [ "${_DEBOUNCE_FIRED:-0}" -eq 1 ]; then
        if [ "${_ALERT_DELIVERED:-0}" -eq 1 ]; then
            _CURRENCY_OUTCOME=delivered
        else
            _CURRENCY_OUTCOME=undelivered
        fi
    fi
    return 0
}

# currency_clear <repo-name> <event_type>
# Drop a debounce marker so the condition speaks again next time it appears.
currency_clear() {
    debounce_clear "$STATE_DIR" "$1" "$2"
}

# repo_currency_target <checkout>
# The ref this repo should be measured against and fast-forwarded to: its
# newest release tag, or origin/<default branch> when it has none.
#
# ONE rule, shared, because the reporter and the applier disagreeing about the
# target is worse than either being wrong alone — the operator would be told
# "cut a release" about a repo the machine fast-forwards the same week. This is
# the same argument discover_framework_checkouts makes about the repo SET,
# applied to the REF, which the first cut of #1009 forked between two files.
repo_currency_target() {
    local repo="${1:?repo_currency_target: <checkout> required}" tag
    tag=$(repo_newest_tag "$repo")
    [ -n "$tag" ] && printf '%s' "$tag" && return 0
    printf 'origin/%s' "$(repo_default_branch "$repo")"
}

# repo_pull_blocker <checkout>
# Echo a human-readable reason this checkout must NOT be auto-pulled, or
# nothing when a fast-forward is safe. rc is always 0 — the ANSWER is the
# string, so a caller cannot mistake "no blocker" for a failed check.
#
# Every blocker here means "a person is mid-something in this tree". #1009's
# fix pulls a dependency automatically, and the one outcome strictly worse than
# a stale sibling is an automated pull that eats somebody's uncommitted work.
# Detached HEAD counts: a bisect or a pinned-version checkout is a deliberate
# position, and fast-forwarding it silently discards that intent.
repo_pull_blocker() {
    local repo="${1:?repo_pull_blocker: <checkout> required}" branch ahead
    git -C "$repo" rev-parse --git-dir >/dev/null 2>&1 || { printf 'not a git checkout'; return 0; }
    # A read that takes no lock (#3276): a plain `status` creates .git/index.lock
    # on every run, so each check wrote in the repo it was only looking at.
    [ -n "$(trap - ERR; git --no-optional-locks -C "$repo" status --porcelain 2>/dev/null)" ] && { printf 'dirty working tree'; return 0; }
    branch=$(trap - ERR; git -C "$repo" symbolic-ref --quiet --short HEAD 2>/dev/null) \
        || { printf 'detached HEAD'; return 0; }
    git -C "$repo" rev-parse --verify --quiet "origin/$branch" >/dev/null 2>&1 \
        || { printf 'no upstream origin/%s' "$branch"; return 0; }
    ahead=$(git -C "$repo" rev-list --count "origin/$branch..HEAD" 2>/dev/null || echo 0)
    [ "${ahead:-0}" -gt 0 ] && { printf 'local commits not pushed (%s ahead)' "$ahead"; return 0; }
    return 0
}

# _editable_project_locations
# Project locations of editable-installed Python distributions, one per line.
#
# Reads importlib.metadata IN-PROCESS rather than shelling out to
# `pip list --editable`. Three reasons, all measured:
#   * pip need not exist. A `python3 -m venv --without-pip` or a `uv venv` has
#     no pip, and the pip path then prints nothing and exits 0 — discovery
#     silently collapsing to claudlobby-only, which is #1009 re-armed and
#     invisible. importlib.metadata is stdlib and always present.
#   * ~10x cheaper (101ms vs 1026ms here) because it skips a second interpreter
#     start and pip's import.
#   * `direct_url.json` (PEP 610) misses legacy `setup.py develop` egg-links —
#     one such install exists on this host — so the egg-link fallback below is
#     load-bearing, not belt-and-braces.
#
# EVERY candidate interpreter is queried and the results unioned, not
# first-one-wins: the environments hold different distributions, and the .venv
# is exactly where an operator following the documented dev setup would hide
# the siblings from a root-interpreter-only probe. Deduping is the caller's
# (discover_framework_checkouts resolves each to a git top-level anyway).
_editable_project_locations() {
    local py seen=""
    for py in "${CLAUDLOBBY_ROOT:-}/.venv/bin/python" python3; do
        command -v "$py" >/dev/null 2>&1 || continue
        # Same interpreter reachable by two names — query it once.
        local real
        real=$(command -v "$py" 2>/dev/null || printf '%s' "$py")
        case "$seen" in *"|$real|"*) continue ;; esac
        seen="$seen|$real|"
        "$py" -I -B - 2>/dev/null <<'PY' || true
import importlib.metadata as md
from pathlib import Path
import json
import site
import sys

# The isolated mode leaves the user's own packages out, so they are added here,
# except in a venv that does not share the computer's packages.
if sys.base_prefix in site.PREFIXES:
    site.addsitedir(site.getusersitepackages())

for dist in md.distributions():
    loc = None
    try:
        raw = dist.read_text("direct_url.json")
        if raw:
            info = json.loads(raw)
            if info.get("dir_info", {}).get("editable") and info.get("url", "").startswith("file://"):
                loc = info["url"][7:]
    except Exception:
        pass
    if not loc:
        # setup.py develop / egg-link: the dist-info parent IS the project.
        try:
            p = getattr(dist, "_path", None)
            if p and Path(p).suffix == ".egg-info" and (Path(p).parent / "setup.py").exists():
                loc = str(Path(p).parent)
        except Exception:
            pass
    if loc:
        print(loc)
PY
    done
    return 0
}

# discover_framework_checkouts
# Absolute git top-levels of the framework this fleet RUNS ON, one per line:
# $CLAUDLOBBY_ROOT always, plus every editable-installed Python distribution
# whose git remote sits in the SAME ORG as $CLAUDLOBBY_ROOT's own remote.
#
# Discovered rather than listed, because a list is the bug (#1009): notify-behind
# watched claudlobby, Claudron went 16 commits stale carrying two data-integrity
# fixes, and nothing said anything — the watched repo was the healthy one.
# Naming three paths would reproduce that the next time a fourth sibling ships.
# Deriving the org from the compositor's own remote also means a FORK of the
# framework watches its own siblings, not this one's.
#
# The org test is what keeps PRODUCT repos out. Bots install the repos they work
# on as editable packages too, from other orgs — measured on this host,
# `pip list --editable` returns two framework checkouts and two product ones.
# The fleet RUNS ON the framework and WORKS ON the products; only the former
# going stale is a fleet-health fact, and pulling the latter would be an
# automated commit-swap under somebody's active feature branch.
#
# NOT covered here, because they already have a currency path: the Claude Code
# binary (update-claude-code.sh) and Claude Code plugins incl. clauDNA
# (reload-fleet.sh `claude plugin update`). Measured, not assumed — the clauDNA
# marketplace clone read behind=0 while Claudron sat 16 behind, which is what
# isolates the remaining gap to Python CLI installs.
discover_framework_checkouts() {
    local root="${CLAUDLOBBY_ROOT:-}" org loc top seen w
    [ -n "$root" ] || return 0
    git -C "$root" rev-parse --git-dir >/dev/null 2>&1 || return 0

    # Seeded with the canonicalized path, not the raw env value: every later
    # comparison is against `rev-parse --show-toplevel`, so a symlinked
    # CLAUDLOBBY_ROOT would miss its own duplicate and the root would be
    # fetched, reported and pulled twice.
    root=$(git -C "$root" rev-parse --show-toplevel 2>/dev/null || printf '%s' "$root")
    local found=("$root")
    printf '%s\n' "$root"

    org=$(repo_remote_org "$root")
    [ -n "$org" ] || return 0 # no remote to match siblings against

    while IFS= read -r loc; do
        [ -n "$loc" ] && [ -d "$loc" ] || continue
        top=$(trap - ERR; git -C "$loc" rev-parse --show-toplevel 2>/dev/null) || continue
        # claudlobby is itself an editable install, so without this it would be
        # fetched, reported and pulled twice.
        seen=0
        for w in "${found[@]}"; do
            if [ "$w" = "$top" ]; then seen=1; break; fi
        done
        [ "$seen" -eq 1 ] && continue
        [ "$(repo_remote_org "$top")" = "$org" ] || continue
        found+=("$top")
        printf '%s\n' "$top"
    done <<EOF
$(_editable_project_locations)
EOF
}

# unit_is_dormant <timers-dir> <unit-basename>
# True when the composed DORMANT manifest lists the unit (an enroll: false
# job — composed-but-dormant, opt-in via fleet.yaml). Reconcile-fleet uses this
# to omit intentionally dormant jobs from its drift report.
# Missing manifest → nothing is dormant; -x keeps comment lines inert.
# FLEET jobs only since the chunk-N fold: an unarmed HOST job composes no unit
# at all, so there is nothing to list and nothing to skip (walk_back_
# uncomposed_host_units is the other half, for units already installed).
unit_is_dormant() {
    grep -qxF "${2:?unit basename required}" "${1:?timers dir required}/DORMANT" 2>/dev/null
}

# switch_is_on <VAR> <door-name> [<consequence>]
# THE opt-out gate every self-gating door calls (chunk N fold, F6). Polarity
# lives here and nowhere else: unset -- or set to anything that is not an
# exact 0 -- is ON (rc 0); an exact 0 is OFF, prints the door's no-op line on
# stderr and returns 1.
#
# One definition because the four launchers had four copies of the same
# comparison, and a copy is how a fleet ends up with a flag that means one
# thing in bash and another in the table an operator reads. It is the shell
# twin of env_tiers.resolves_to: an EMPTY assignment wins at its tier (#1213)
# but is not a 0, so `export FLAG=` leaves the door on.
#
# The no-op is LOUD by construction rather than by each caller remembering:
# a silent skip is indistinguishable from a broken timer, which is the whole
# point of the ruling that puts these doors on by default. <consequence> is
# the one clause that says what will not happen while it is off.
switch_is_on() {
    local var="${1:?switch variable required}" door="${2:?door name required}"
    local consequence="${3:-}" value
    eval "value=\${$var-}"
    [ "$value" = "0" ] || return 0
    printf '%s: OFF here (%s=0)%s -- unset it, or set 1, to restore the default\n' \
        "$door" "$var" "${consequence:+ -- $consequence}" >&2
    return 1
}

# --- Script error events ------------------------------------------------------

# emit_script_error <bot_dir> <script_name> <exit_code> <message>
# Land a script_error event on the plane, attributed to the bot.
# For scripts that run outside a bot context, pass "" for bot_dir and
# the event is attributed to the fleet (or the host sentinel).
emit_script_error() {
    local bot_dir="$1" script_name="$2" exit_code="$3" message="$4"
    local data
    data=$(printf '{"script":"%s","exit_code":%d,"message":"%s"}' \
        "$script_name" "$exit_code" "$(json_escape "$message")")
    # Pass bot_id explicitly (bot_dir's own basename) so a bot-context error
    # attributes to that dir — never the ambient $BOT_ID of whatever installed
    # the trap (a manager script or shell trapping a different bot's dir). An
    # empty bot_dir yields an empty bot_id, so the primitive's fleet-level branch
    # attributes it to "fleet".
    emit_fleet_event script_error lib "$data" "$bot_dir" "${bot_dir:+$(basename "$bot_dir")}"
}

# _emit_fleet_signal <bots_dir> <event_type> <reason> <ev_source> <WORD> [bot...]
# Shared body for emit_failure_alert / emit_fleet_notice. It
#   1. emits a fleet-observability event {type:<event_type>, source:<ev_source>,
#      data.reason} on the plane, anchored on the fleet, with data.bots, a list, when the caller
#      passes the bots its sentence names, and
#   2. signals the fleet manager via a tmux nudge AND the Telegram channel
#      (chat id resolved like fleet-pulse: env override, else the first bot that
#      declares TELEGRAM_GROUP_CHAT_ID — falling back across every fleet on the
#      host, since host-scope callers run fleet-less).
# <WORD> is the uppercase framing word (ALERT/NOTICE) the delivery prefixes
# derive from. Both delivery channels are best-effort and never abort the caller.
# _disclose_alert_recipient <bots_dir> <mgr_bot> <mgr> <origin> <declared>
# Record WHICH manager a fleet signal resolved to and WHY, whenever the choice
# was not made on purpose (#1517).
#
# Emits only on the paths that need auditing -- a cross-fleet fallback, or a
# declaration that could not be resolved -- so the event is SELF-CLEARING: once
# an operator declares a recipient that resolves, this goes quiet. Its presence
# in the ledger is therefore the signal that a host still has an undeclared
# recipient, which is the property the issue asks for ("auditable, and a change
# is visible"). A local-fleet resolution discloses nothing: nothing was ambiguous.
#
# `candidates` is the number of fleet bots dirs that COULD have answered. It is
# what turns "a directory added tomorrow moves this" from a worry into a number.
_disclose_alert_recipient() {
    local bots_dir="$1" mgr_bot="$2" mgr="$3" origin="$4" declared="$5"
    [ "$origin" = "declared" ] && return 0
    local scope="cross-fleet" candidates mgr_fleet=""
    case "$mgr_bot" in
        "$bots_dir"/*) scope="local" ;;
    esac
    # A local resolution by a fleet-scoped caller is unambiguous and silent.
    # Keyed on ORIGIN, which the cascade ASSIGNS, rather than on scope, which is
    # derived here by path matching. Requiring scope=local AND origin=discovered
    # together can never hold and so disclosed every ordinary per-fleet alert:
    # the cascade sets origin=local for a local hit, and leaves it at discovered
    # only when it falls through to first_bot_with_conf_any_fleet -- which skips
    # bots_dir, so a discovered manager is by construction outside it and its
    # scope is always cross-fleet.
    [ "$origin" = "local" ] && return 0
    candidates=$(host_fleet_bots_dirs | wc -l | tr -d ' ')
    [ -n "$mgr_bot" ] && mgr_fleet=$(basename "$(dirname "$(dirname "$(dirname "$mgr_bot")")")")
    emit_fleet_event "alert_recipient_resolved" "signal" "$(printf \
        '{"origin":"%s","scope":"%s","manager":"%s","manager_fleet":"%s","declared":"%s","candidate_fleets":%s}' \
        "$(json_escape "$origin")" "$scope" "$(json_escape "$mgr")" \
        "$(json_escape "$mgr_fleet")" "$(json_escape "$declared")" "${candidates:-0}")" "" fleet
}

# _tg_post_verdict_first <captured tg-post output>
# Reorder a captured tg-post run so the line saying WHY nothing was delivered
# comes first. tg-post also writes benign notices -- a timer env has no
# FLEET_NAME, so the plane-record skip is announced before the send -- and a
# record cut to its first 300 characters led with that notice, which a reader
# took for the cause (#1771). The verdict shapes are tg-post's three failure
# exits reachable from here (no token, rejected; the no-chat exit cannot happen,
# because this path calls tg-post only with a resolved chat); output carrying
# neither keeps its order.
_TG_POST_VERDICT_RE='^tg-post: (send REJECTED|no TELEGRAM_BOT_TOKEN)'
_tg_post_verdict_first() {
    local text="$1" verdict
    verdict=$(printf '%s\n' "$text" | grep -E -m1 "$_TG_POST_VERDICT_RE" || true)
    if [ -z "$verdict" ]; then
        printf '%s' "$text"
        return 0
    fi
    printf '%s\n' "$verdict"
    printf '%s\n' "$text" | grep -v -x -F -- "$verdict" || true
}

_emit_fleet_signal() {
    local bots_dir="$1" event_type="$2" reason="$3" ev_source="$4" word="$5"
    local tmux_prefix="[FLEET-${word}]" tg_prefix="FLEET ${word}"

    local data _sig_tmux_ok=0
    # Set for the caller, not for us: gates debounce markers so a FAILED send
    # cannot buy itself silence for the whole debounce window. _ALERT_TG_EXIT
    # is tg-post's exit, 2 when no target resolved at all, so a caller can tell
    # a host with no Telegram from a send the channel rejected (#1825 review).
    _ALERT_DELIVERED=0
    _ALERT_TG_EXIT=""
    _ALERT_TMUX_REACHED=0
    data=$(printf '{"reason":"%s"}' "$(json_escape "$reason")")
    # The bots the sentence names, all of them or none: a part would read as the whole. None when a name
    # is empty or would need escaping, and none past 4,000 characters, which stay under the 16,384 bytes
    # the plane keeps of a row's details (FIELD_POLICY), whatever the letters. This starts no program and
    # makes no file, so it cannot keep the alert from going out.
    local _sig_bot _sig_bots=""
    for _sig_bot in "${@:6}"; do
        case "$_sig_bot" in "" | *[\"\\[:cntrl:]]*) _sig_bots=""; break ;; esac
        _sig_bots="${_sig_bots:+$_sig_bots,}\"$_sig_bot\""
    done
    if [ -n "$_sig_bots" ]; then
        _sig_bots="${data%\}},\"bots\":[$_sig_bots]}"
        [ "${#_sig_bots}" -gt 4000 ] || data="$_sig_bots"
    fi
    emit_fleet_event "$event_type" "$ev_source" "$data" "" fleet

    # manager tmux nudge (resolve from whichever bot declares MANAGER_TMUX) — on
    # the manager's OWN socket (per-bot servers); a default-socket send would
    # silently miss the manager post-migration. Routed through the one safe-send
    # primitive so a miss is logged, not swallowed. No manager anywhere →
    # nothing to nudge. Socket reverse-lookup uses the resolved manager's own
    # bots dir, which may be a fallback fleet's.
    local mgr_bot mgr mgr_socket _mgr_origin="discovered" _mgr_declared=""
    # #1517: a HOST-scoped notice must reach a DECLARED reader, not a fallen-into
    # one. A host job runs fleet-less, so bots_dir is $CLAUDLOBBY_ROOT/runtime/bots
    # -- a path that does not exist -- and the resolver drops to a cross-fleet glob
    # that expands LEXICALLY. Every host-job notice on this estate therefore landed
    # on whichever fleet directory sorted first: a recipient nobody chose, that a
    # newly-added directory moves silently, and whose loss the previous reader
    # cannot detect (alerts stopping is indistinguishable from alerts not firing).
    # Declared wins; discovery still runs when nothing is declared, but says so.
    #
    # The declaration is an ENV var, read from the root .env tier -- deliberately
    # not system.yaml, which is package-owned and tracked, so a bot name there
    # would commit a fleet-specific value AND make an accidental choice look
    # deliberate to the next reader.
    # HOST TIER ONLY. A per-fleet job (fleet-pulse, for one) passes its fleet
    # in ExecStart, so its own bots_dir resolves at step 1 and it must keep
    # resolving there -- a declared HOST recipient hijacking a fleet's own manager
    # would be a behaviour change for jobs that were never broken. So the local
    # probe runs FIRST and unmodified; only its failure (the host tier, which has
    # no fleet to pass) reaches the declaration or the cross-fleet fallback.
    mgr_bot=$(first_bot_with_conf "$bots_dir" MANAGER_TMUX || true)
    if [ -n "$mgr_bot" ]; then
        _mgr_origin="local"
    fi
    _mgr_declared="${CLAUDLOBBY_ALERT_MANAGER:-}"
    if [ -n "$_published_alert_members" ]; then
        _mgr_origin="local"
    elif [ -z "$mgr_bot" ] && [ -n "$_mgr_declared" ]; then
        mgr_bot=$(bot_dir_for_id "$_mgr_declared" || true)
        if [ -n "$mgr_bot" ]; then
            _mgr_origin="declared"
        else
            # Declared but unresolvable -- absent, or the same id in two fleets
            # (#526). Do NOT drop the alert: losing it is worse than delivering it
            # to a discovered reader. Fall through to discovery, and make the
            # substitution loud, because silence is the entire defect.
            _mgr_origin="declared-unresolved"
        fi
    fi
    if [ -z "$mgr_bot" ] && [ -z "$_published_alert_members" ]; then
        mgr_bot=$(first_bot_with_conf_any_fleet "$bots_dir" MANAGER_TMUX || true)
    fi
    mgr=""
    [ -z "$mgr_bot" ] || mgr=$(bot_conf_get "$mgr_bot" MANAGER_TMUX "")
    _disclose_alert_recipient "$bots_dir" "$mgr_bot" "$mgr" "$_mgr_origin" "$_mgr_declared"
    if [ -n "$mgr" ]; then
        mgr_socket=$(resolve_peer_socket "$(bot_conf_get "$mgr_bot" MANAGER_TMUX_SOCKET "")" "$mgr" "$(dirname "$mgr_bot")")
        if { [ -z "$_published_alert_members" ] || [ -n "$mgr_socket" ]; } && check_tmux_session "$mgr" "$mgr_socket"; then
            if bot_tmux_send "$mgr_socket" "$mgr" "$tmux_prefix $event_type: $reason"; then
                _sig_tmux_ok=1
            fi
        fi
    fi

    # Telegram (loudest channel) — the one shared fleet-alert target resolver, so
    # this path and fleet-pulse escalation pick the same chat-id.
    local chat_id state_dir
    resolve_alert_target "$bots_dir"
    # shellcheck disable=SC2154  # _alert_* are set by resolve_alert_target above
    chat_id="$_alert_chat_id"; state_dir="$_alert_state_dir"
    local _tg_rc=0 _tg_err=""
    if [ -n "$chat_id" ]; then
        # Capture stderr rather than discarding it: tg-post distinguishes no-token
        # (1), no-chat (2) and API-rejected (3), and the body is where a rejected
        # send explains itself. A >/dev/null 2>&1 here threw away the whole
        # diagnosis of an alert that never arrived. `trap - ERR`: a send that fails
        # is recorded below, and bash 3.2 would fire the inherited trap in here too.
        _tg_err=$(trap - ERR; TELEGRAM_GROUP_CHAT_ID="$chat_id" TELEGRAM_STATE_DIR="${state_dir:-}" \
            TELEGRAM_BOT_TOKEN="$_alert_token" \
            "${_LIB_COMMON_DIR}/tg-post.sh" "$tg_prefix [$event_type]: $reason" 2>&1) || _tg_rc=$?
    else
        # No resolvable target was ALSO silent: no attempt, no record, nothing to
        # find later. An alert with nowhere to go is a delivery failure, not a
        # no-op. A REFUSED pair says why and what to set, which is the detail.
        _tg_rc=2
        _tg_err="${_alert_refusal:-no alert chat-id resolved for this fleet}"
    fi
    _ALERT_TG_EXIT="$_tg_rc"
    _ALERT_TMUX_REACHED="$_sig_tmux_ok"

    if [ "$_tg_rc" -eq 0 ]; then
        _ALERT_DELIVERED=1
    else
        _ALERT_DELIVERED=0
        _tg_err=$(_tg_post_verdict_first "$_tg_err")
        # 1. Durable record. emit_fleet_event only appends JSONL, so there is no
        #    recursion back into this function.
        emit_fleet_event "alert_delivery_failed" "$ev_source" \
            "$(printf '{"for_event":"%s","channel":"telegram","exit":%s,"tmux_reached":%s,"target":"%s","detail":"%s"}' \
                "$(json_escape "$event_type")" "$_tg_rc" "${_sig_tmux_ok:-0}" \
                "$(json_escape "${_alert_target_src:-none}")" \
                "$(json_escape "$(printf '%s' "$_tg_err" | tr '\n' ' ' | cut -c1-300)")")" \
            "" fleet
        # 2. Journal. These callers are systemd/launchd timer jobs, so stderr is
        #    retained by the journal -- the surface an operator actually reads
        #    during an incident, and the only one that needs nobody to go looking
        #    in a ledger for a message that was supposed to come to them.
        printf '%s ALERT-DELIVERY-FAILED %s: tg-post exit %s (%s); tmux_reached=%s\n' \
            "$(ts_iso)" "$event_type" "$_tg_rc" "$_tg_err" "${_sig_tmux_ok:-0}" >&2
    fi

    # ALWAYS return 0. Measured before choosing: five of five callers
    # (disk-monitor, fleet-memory-check, keepalive, reload-fleet,
    # orphan-browser-reaper) run `set -euo pipefail` and call this UNGUARDED, so
    # propagating a delivery failure would abort the watchdog that detected the
    # condition -- on every fleet that has no token, which is most of them. That
    # trades a silent alert for a dead detector, which is worse. Callers that
    # need to branch read _ALERT_DELIVERED and _ALERT_TG_EXIT instead.
    [ "$_ALERT_DELIVERED" -eq 1 ] || [ "$_ALERT_TMUX_REACHED" -eq 1 ] || _NOTICE_LOST=1
    return 0
}

# emit_failure_alert <bots_dir> <event_type> <reason> [bot...]
# Name after the sentence each bot that it is about, by its ID: the record keeps them as data.bots.
# LOUD, never-silent path for actionable incident signals — conditions an
# operator must act on (failed update, failed restart, disk/memory pressure).
# Routine informational nudges use emit_fleet_notice instead.
emit_failure_alert() {
    _emit_fleet_signal "$1" "$2" "$3" "alert" "ALERT" "${@:4}"
}

# emit_fleet_notice <bots_dir> <event_type> <message> [bot...]
# Informational sibling of emit_failure_alert: same channels, same durability,
# but framed as a notice so routine nudges (e.g. notify-behind's "N commits
# behind") never read as incidents or train operators to ignore FLEET ALERT.
emit_fleet_notice() {
    _emit_fleet_signal "$1" "$2" "$3" "notice" "NOTICE" "${@:4}"
}

# install_error_trap <bot_dir>
# Set an ERR trap — arming `set -E` so it is inherited by shell functions — that
# emits a script_error event on non-zero exit.
# Call after sourcing lib-common.sh and resolving the bot directory.
# Pass "" for fleet-level scripts that run outside a bot context.
# NOTE: does NOT replace existing EXIT traps — only fires on ERR.
#
# errtrace is armed here rather than left to callers: a bare ERR trap is not
# inherited by shell functions, and claudlobby/_runtime_scripts/ does nearly all its work in functions,
# so without it the trap instruments top-level failures only — the minority of
# the surface it exists to cover (#844). Arming it at the single call site means
# no caller of this helper can forget it. That binds callers only: a script that
# hand-rolls its own bare `trap … ERR` instead of calling this is not covered and
# still has the #844 defect. Errtrace is control-flow neutral (it changes only
# whether the trap runs, never whether a script aborts). Ordinary deliberate
# tolerance stays silent: bash suppresses ERR with errexit in `f || true`,
# `if f`, and `f && g`, including their ordinary function callees. macOS Bash
# 3.2 is an exception for a failing command substitution nested inside a
# tolerated function: `f() { echo "$(boom)"; }; f || true` emits two diagnostic
# rows. The child cannot observe its parent's tolerance; the shell test pins
# this known diagnostic limitation without changing the script's exit status.
# So a script asks for an answer that may be a no as `$(trap - ERR; f)`, which
# reaches everything f calls, or as `$(cmd || true)` where nobody reads the exit
# status of cmd (tests/test_guarded_substitutions.py finds the places without).
#
# The handler's stdout is discarded because under errtrace the trap fires INSIDE
# the failing command substitution, so anything it printed would be captured as
# the caller's value — `local v=$(fn)` silently becoming the handler's output,
# with no error and no row. The event write is its own redirect to the ledger and
# is unaffected.
install_error_trap() {
    set -E
    local _err_bot_dir="$1"
    local _err_script
    _err_script=$(basename "$0")
    trap 'emit_script_error "'"$_err_bot_dir"'" "'"$_err_script"'" "$?" "non-zero exit at line $LINENO" >/dev/null' ERR
}

# bot_conf_get <bot_dir> <key> <default>
# Read a single variable from a bot's bot.conf without sourcing the file
# (no side effects on the caller's environment). Handles both `export VAR=val`
# and plain `VAR=val` forms. Strips one layer of surrounding single OR double
# quotes (the composer emits values via shlex.quote, which single-quotes any
# value containing a space, e.g. a multi-plugin FLEET_PLUGINS_REQUIRED).
# An UNQUOTED value ends at its first whitespace, as it does when the file is
# sourced, so an inline comment never reaches the caller; a quoted value is
# data and keeps any hash it holds.
# Returns <default> if the file is missing or the key isn't found.
bot_conf_get() {
    local bot_dir="$1" key="$2" default="$3" val=""
    if [ -f "$bot_dir/bot.conf" ]; then
        val=$(grep "^\(export \)\?$key=" "$bot_dir/bot.conf" | head -1 \
            | sed -E "s/^(export )?$key=//" || true)
        # Strip a surrounding quote pair (single or double) via parameter
        # expansion, kept outside the command substitution above so no literal
        # quote sits inside $( ) where bash 3.2 mis-scans it.
        case "$val" in
            \"*\") val=${val#\"}; val=${val%\"} ;;
            \'*\') val=${val#\'}; val=${val%\'} ;;
            \"*|\'*) ;;  # quoted but not one whole quoted token: left as read
            *) val=${val%%[[:space:]]*} ;;
        esac
    fi
    printf '%s' "${val:-$default}"
}

# bot_conf_get_path <bot_dir> <key> <default>
# bot_conf_get for path-valued keys. The composer writes bot.conf to be
# SOURCED, so path values keep $HOME / $CLAUDLOBBY_ROOT as shell refs; a raw
# grep read hands back the literal string. Expand the two composed prefixes
# here, beside the contract they belong to, so every raw reader of a path key
# gets a usable path.
bot_conf_get_path() {
    local val
    val=$(bot_conf_get "$1" "$2" "$3")
    val="${val/#\$HOME/$HOME}"
    if [[ "$val" == '$CLAUDLOBBY_ROOT'* ]]; then
        require_data_root || return $?
        val="${val/#\$CLAUDLOBBY_ROOT/$CLAUDLOBBY_ROOT}"
    fi
    printf '%s' "$val"
}

# first_bot_with_conf <bots_dir> <key>
# Echo the first bot directory (alphabetical) whose bot.conf declares a
# non-empty value for <key>; return 1 with no output if none qualify.
# Use this to resolve a fleet-wide fallback (e.g. an escalation Telegram chat
# ID) from whichever bot actually defines it, rather than trusting the first
# directory blindly — the first bot may lack the key and silently mute the
# fallback. Reading multiple keys from the returned dir keeps them consistent
# (all drawn from the same bot).
first_bot_with_conf() {
    local bots_dir="$1" key="$2" d name
    [ -d "$bots_dir" ] || return 1
    for d in "$bots_dir"/*/; do
        [ -d "$d" ] || continue
        name="${d%/}"
        bot_in_fleet "${name##*/}" "$_published_alert_members" || continue
        if [ -n "$(bot_conf_get "$d" "$key" "")" ]; then
            printf '%s' "$d"
            return 0
        fi
    done
    return 1
}

# first_bot_with_conf_any_fleet <bots_dir> <key>
# first_bot_with_conf, falling back across every local/<fleet>/runtime/bots on
# the host when <bots_dir> has no declaring bot. Host-scope scripts (system.yaml
# host.jobs) run fleet-less, so their resolve_bots_dir lands on the root-mode
# runtime/bots — empty on multi-fleet hosts. Signal routing uses this so a
# fleet event is delivered *somewhere* rather than silently dropped; a
# fleet-scoped caller only reaches the fallback when its own fleet declares no
# receiver at all.
# host_fleet_bots_dirs
# Every fleet bots dir on the host, one per line, in the order the cross-fleet
# fallbacks walk them: flat estate first, then nested (a fleet under a system
# container is one level deeper). Nonexistent globs are dropped, so a host with
# only one layout prints only that layout.
#
# Extracted so the SEARCH and the COUNT cannot disagree (#1517). The count is
# what makes "a fleet directory added tomorrow silently moves every host-job
# alert" a number instead of a worry, and a second copy of these two globs is
# exactly how that number would drift away from the walk it describes.
host_fleet_bots_dirs() {
    require_data_root || return $?
    local d
    for d in "$CLAUDLOBBY_ROOT"/local/*/runtime/bots "$CLAUDLOBBY_ROOT"/local/*/*/runtime/bots; do
        [ -d "$d" ] || continue
        printf '%s\n' "$d"
    done
}

# This lookup and the ones below find who gets an alert, so none of them needs a
# file: before bash 5.1 (macOS ships 3.2) a here-document is a temporary file, and
# a full disk has no room for it. One that can stop early reads its whole list
# first, so the writer never meets a closed pipe.
first_bot_with_conf_any_fleet() {
    local bots_dir="$1" key="$2" d dirs=()
    if first_bot_with_conf "$bots_dir" "$key"; then
        return 0
    fi
    while IFS= read -r d; do dirs+=("$d"); done < <(host_fleet_bots_dirs)
    for d in ${dirs[@]+"${dirs[@]}"}; do
        [ "$d" = "$bots_dir" ] && continue
        if first_bot_with_conf "$d" "$key"; then
            return 0
        fi
    done
    return 1
}

# bot_dir_for_id <bot_id>
# Resolve a bot ID to its directory across every fleet on the host. Prints the
# dir and returns 0 on exactly one match.
#
# REFUSES on a cross-fleet name collision (#526) rather than taking the first
# hit, and that refusal is the point: this helper exists to serve a DECLARED
# alert recipient (#1517), so resolving an ambiguous name by directory order
# would reintroduce the exact lexical-choice defect one layer down, inside the
# fix for it. Two fleets owning the same bot id is a real state on this estate.
# The caller is expected to treat a refusal as "declared but unresolvable" and
# disclose it -- never to silently discover someone else instead.
bot_dir_for_id() {
    local bot_id="${1:?Usage: bot_dir_for_id <bot_id>}" d hit="" n=0
    [ -n "$bot_id" ] || return 1
    while IFS= read -r d; do
        [ -d "$d/$bot_id" ] || continue
        hit="$d/$bot_id"; n=$((n + 1))
    done < <(host_fleet_bots_dirs)
    [ "$n" -eq 1 ] || return 1
    printf '%s' "$hit"
}

# resolve_alert_target <bots_dir> [fleet|any] [roster]
# THE fleet-alert delivery-target resolver, shared by every env-less alert path
# (fleet-pulse escalation, _emit_fleet_signal). It resolves the chat
# AND its sender -- the channel state dir tg-post reads the token from -- as ONE
# pair from ONE source (#1771). A chat taken from the env with a token taken from
# whichever bot a scan found first is how one fleet's alerts went to a group its
# bot was not in, for two months, while a token-only check called it healthy.
#   1. FLEET_PULSE_ESCALATION_CHAT_ID: an operator override that is by design
#      nobody's own chat, so its only partner is the one declared beside it,
#      FLEET_PULSE_ESCALATION_STATE_DIR. Missing: REFUSED, naming it.
#   2. TELEGRAM_GROUP_CHAT_ID from the env (a fleet timer's composed chat):
#      paired with TELEGRAM_STATE_DIR when that is set beside it, else with the
#      bot _bot_with_own_chat picks in <bots_dir> -- the caller's own fleet, never
#      a cross-fleet scan -- among the bots <roster> names (one per line; the
#      fleet.yaml beside <bots_dir> when it is empty): the fleet manager when it
#      can send to that chat, else the first bot by name that can (#3127). None:
#      REFUSED.
#   3. No env chat: the first bot the scan finds supplies the chat, and the bot
#      _bot_with_own_chat picks for that chat in its bots dir sends to it; when
#      it picks none, that first bot sends. scan_scope "any" (default) is
#      cross-fleet for host jobs, which run fleet-less; "fleet" restricts it to
#      <bots_dir>.
# A scanned pair whose sender is not the fleet manager is logged on stderr with
# the reason the manager does not send (#3127): a fallback is never silent.
# Sets _alert_chat_id and _alert_state_dir (both empty on a refusal),
# _alert_target_src (where the pair came from: a label, never a value; a scanned
# sender reads manager:<bot> or bot:<bot>), _alert_refusal (empty unless
# refused: the reason and the fix, no ids) and _alert_token, the token that
# rides the pair: a bot session's own ambient TELEGRAM_BOT_TOKEN only when the
# env supplied that session's own pair, else empty, so tg-post reads the
# sender's and a session's token never re-splits a pair taken from a bot
# (#1771). Every caller treats an empty chat as undeliverable, so a refusal is
# never a send.
# Outputs via globals (bash 3.2 has no namerefs; mirrors detect_os).
resolve_alert_target() {
    local bots_dir="${1:-}" scan_scope="${2:-any}" roster="${3:-}" _bot _scan_roster
    if [ -n "$_published_alert_members" ]; then
        scan_scope=fleet
        roster="$_published_alert_members"
    fi
    _alert_chat_id=""
    _alert_state_dir=""
    _alert_target_src=""
    _alert_refusal=""
    _alert_token=""
    _alert_sender=""
    _alert_manager_why=""
    if [ -n "${FLEET_PULSE_ESCALATION_CHAT_ID:-}" ]; then
        if [ -n "${FLEET_PULSE_ESCALATION_STATE_DIR:-}" ]; then
            _alert_chat_id="$FLEET_PULSE_ESCALATION_CHAT_ID"
            _alert_state_dir="$FLEET_PULSE_ESCALATION_STATE_DIR"
            _alert_target_src="env:FLEET_PULSE_ESCALATION_CHAT_ID+FLEET_PULSE_ESCALATION_STATE_DIR"
        else
            _alert_target_src="refused"
            _alert_refusal="FLEET_PULSE_ESCALATION_CHAT_ID is set but has no declared sender: set FLEET_PULSE_ESCALATION_STATE_DIR (fleet.yaml fleet_pulse.escalation_state_dir) to the channel state dir of a bot that is a member of the escalation chat -- no token is guessed for it"
        fi
        return 0
    fi
    if [ -n "${TELEGRAM_GROUP_CHAT_ID:-}" ]; then
        if [ -n "${TELEGRAM_STATE_DIR:-}" ]; then
            _alert_chat_id="$TELEGRAM_GROUP_CHAT_ID"
            _alert_state_dir="$TELEGRAM_STATE_DIR"
            _alert_target_src="env:TELEGRAM_GROUP_CHAT_ID+TELEGRAM_STATE_DIR"
            _alert_token="${TELEGRAM_BOT_TOKEN:-}"
            return 0
        fi
        if _bot_with_own_chat "$bots_dir" "$TELEGRAM_GROUP_CHAT_ID" "$roster"; then
            _alert_chat_id="$TELEGRAM_GROUP_CHAT_ID"
            _alert_state_dir=$(bot_conf_get_path "$_alert_sender" TELEGRAM_STATE_DIR "")
            _alert_sender_source "env:TELEGRAM_GROUP_CHAT_ID+" "$_alert_sender"
        else
            _alert_target_src="refused"
            _alert_refusal="TELEGRAM_GROUP_CHAT_ID from the environment has no sender: no bot in this fleet has it as its own chat, and no TELEGRAM_STATE_DIR was set beside it -- a scanned bot's token is not guessed for it"
        fi
        return 0
    fi
    if [ "$scan_scope" = "fleet" ]; then
        _bot=$(first_bot_with_conf "$bots_dir" TELEGRAM_GROUP_CHAT_ID 2>/dev/null || true)
    else
        _bot=$(first_bot_with_conf_any_fleet "$bots_dir" TELEGRAM_GROUP_CHAT_ID 2>/dev/null || true)
    fi
    if [ -n "$_bot" ]; then
        _alert_chat_id=$(bot_conf_get "$_bot" TELEGRAM_GROUP_CHAT_ID "")
        # <roster> names the caller's own fleet; another fleet's bots dir is
        # read against its own fleet.yaml.
        _scan_roster=""
        [ "$(dirname "$_bot")" != "${bots_dir%/}" ] || _scan_roster="$roster"
        if _bot_with_own_chat "$(dirname "$_bot")" "$_alert_chat_id" "$_scan_roster"; then
            _bot="$_alert_sender"
        elif [ -n "$_published_alert_members" ]; then
            _alert_chat_id=""
            _alert_refusal="no published channel bot can send to this fleet chat"
            _alert_target_src="refused"
            return 0
        fi
        _alert_state_dir=$(bot_conf_get_path "$_bot" TELEGRAM_STATE_DIR "")
        _alert_sender_source "scan:" "$_bot"
    fi
}

# _bot_dirs_by_name <bots_dir>
# The bot dirs of <bots_dir> that hold a bot.conf, one per line with no trailing
# slash, by name in byte order whatever the caller locale, so a timer (the C
# locale) and a bot session walk them alike. Sorted without the slash, so a name
# comes before the longer names it starts, as Python sorts them.
_bot_dirs_by_name() {
    local bots_dir="${1:-}" d
    [ -n "$bots_dir" ] && [ -d "$bots_dir" ] || return 0
    for d in "$bots_dir"/*/; do
        d="${d%/}"
        bot_in_fleet "${d##*/}" "$_published_alert_members" || continue
        if [ -f "$d/bot.conf" ]; then printf '%s\n' "$d"; fi
    done | LC_ALL=C sort
}

# fleet_manager_dir <bots_dir>
# The bot dir of <bots_dir> that is the fleet manager (bot_is_manager), the first
# by name should a hand edit make two; prints nothing when none is.
fleet_manager_dir() {
    local d mgr=""
    while IFS= read -r d; do
        if [ -z "$mgr" ] && bot_is_manager "$d"; then mgr="$d"; fi
    done < <(_bot_dirs_by_name "${1:-}")
    printf '%s' "$mgr"
}

# alert_sender_order <bots_dir> [manager_dir]
# The bot dirs of <bots_dir> that hold a bot.conf, one per line, in the order a
# fleet alert sender is chosen from: the fleet manager first (<manager_dir> when
# given, empty for none; else fleet_manager_dir), then the others by name.
alert_sender_order() {
    local bots_dir="${1:-}" mgr="${2-}" d
    [ "$#" -ge 2 ] || mgr=$(fleet_manager_dir "$bots_dir")
    if [ -n "$mgr" ]; then printf '%s\n' "$mgr"; fi
    _bot_dirs_by_name "$bots_dir" | while IFS= read -r d; do
        if [ "$d" != "$mgr" ]; then printf '%s\n' "$d"; fi
    done
}

# _alert_sender_unfit <bot_dir> <chat_id> <roster>
# Empty when <bot_dir> can be paired with <chat_id> as its sender: <roster> names
# it (one per line; every bot when it is empty), it is a channel bot
# (TELEGRAM_BOT_HANDLE: every bot.conf carries a state dir, a channel-less one
# too), its OWN TELEGRAM_GROUP_CHAT_ID is <chat_id> and it declares a channel
# state dir. Otherwise prints why not, for the fallback log line.
_alert_sender_unfit() {
    local d="$1" chat="$2" declared="$3"
    if ! bot_in_fleet "$(basename "$d")" "$declared"; then
        printf 'is not declared in this fleet'
    elif [ -z "$(bot_conf_get "$d" TELEGRAM_BOT_HANDLE "")" ]; then
        printf 'is not a Telegram channel bot'
    elif [ "$(bot_conf_get "$d" TELEGRAM_GROUP_CHAT_ID "")" != "$chat" ]; then
        printf 'is not in this alert chat: its own chat is another, or none'
    elif [ -z "$(bot_conf_get "$d" TELEGRAM_STATE_DIR "")" ]; then
        printf 'declares no channel state dir'
    fi
}

# _bot_with_own_chat <bots_dir> <chat_id> [roster]
# The bot that sends this fleet's alerts to <chat_id> (#3127). Of the bots in
# <bots_dir> that can be paired with the chat (_alert_sender_unfit, over the bots
# <roster> names, else its fleet.yaml declares, every dir when both are empty),
# taken in alert_sender_order, the fleet manager first: the first whose channel
# state dir holds the .env tg-post reads its token from, else the first, whose
# send then fails naming the missing token, as it did before. The roster filter
# matters because move-bot leaves a moved bot's old dir behind by default.
# config.fleet_alert_sender is the same rule at generate time.
# Sets _alert_sender (the bot dir; empty, returning 1, when none qualifies) and
# _alert_manager_why: empty when the sender is the fleet manager, else why the
# manager does not send. Call it in the caller's shell, never in a command
# substitution, so both reach the caller.
_bot_with_own_chat() {
    local bots_dir="$1" chat="$2" declared="${3:-}" d why first="" mgr="" mgr_why="" order=()
    _alert_sender=""
    _alert_manager_why=""
    if [ -d "$bots_dir" ]; then
        [ -n "$declared" ] || declared=$(parse_fleet_bots "${bots_dir%/runtime/bots}/fleet.yaml")
        mgr=$(fleet_manager_dir "$bots_dir")
        while IFS= read -r d; do order+=("$d"); done < <(alert_sender_order "$bots_dir" "$mgr")
        for d in ${order[@]+"${order[@]}"}; do
            why=$(_alert_sender_unfit "$d" "$chat" "$declared")
            [ "$d" != "$mgr" ] || mgr_why="$why"
            [ -z "$why" ] || continue
            [ -n "$first" ] || first="$d"
            if [ -f "$(bot_conf_get_path "$d" TELEGRAM_STATE_DIR "")/.env" ]; then
                _alert_sender="$d"
                break
            fi
        done
        [ -n "$_alert_sender" ] || _alert_sender="$first"
    fi
    if [ -z "$mgr" ]; then
        _alert_manager_why="no bot.conf here is the fleet manager's (MANAGER_TMUX equal to its BOT_ID)"
    elif [ -n "$mgr_why" ]; then
        _alert_manager_why="$(basename "$mgr") $mgr_why"
    elif [ "$_alert_sender" != "$mgr" ]; then
        _alert_manager_why="the channel state dir of $(basename "$mgr") holds no .env, where tg-post reads the token"
    fi
    [ -n "$_alert_sender" ]
}

# _alert_sender_source <label prefix> <bot_dir>
# Sets _alert_target_src for a pair sent as <bot_dir>: <prefix>manager:<bot> when
# it is the fleet manager, else <prefix>bot:<bot>, and then prints one stderr
# line saying why the fleet manager does not send it (_alert_manager_why), so a
# fallback is never silent (#3127). Names bots, never a chat id or a token. Call
# it in the caller's shell, so the label reaches the caller and the line prints
# once.
_alert_sender_source() {
    local name
    name=$(basename "$2")
    if bot_is_manager "$2"; then
        _alert_target_src="${1}manager:$name"
        return 0
    fi
    _alert_target_src="${1}bot:$name"
    printf '%s alert-sender: %s sends this fleet alert, not the fleet manager: %s\n' \
        "$(ts_iso)" "$name" "${_alert_manager_why:-it was not found}" >&2
}

# bot_is_manager <bot_dir>
# True (0) if <bot_dir> is a team manager, false (1) otherwise. The composer
# sets a manager's MANAGER_TMUX to its own BOT_ID; a worker's MANAGER_TMUX
# points at a different bot.
bot_is_manager() {
    local bot_dir="${1:?Usage: bot_is_manager <bot_dir>}" mgr bid
    mgr=$(bot_conf_get "$bot_dir" MANAGER_TMUX "")
    bid=$(bot_conf_get "$bot_dir" BOT_ID "$(basename "$bot_dir")")
    [ -n "$bid" ] && [ "$mgr" = "$bid" ]
}

# --- Test-harness assertion --------------------------------------------------

# harness_check "<desc>" "<yes|no>" — PASS/FAIL assertion for the claudlobby/_runtime_scripts/ rehearsal
# and gate harnesses. Increments the caller's ambient `pass`/`fail` counters
# (each harness sets `pass=0; fail=0` before its check block); kept ambient by
# design so the run summary stays in caller scope.
#
# A check that comes after a read that could NOT RUN is not scored at all. A
# harness that arms a refusal ledger (HARNESS_REFUSALS, a file path) has its
# readers record into it through harness_refuse; from then until the scenario
# ends (harness_scenario), EVERY check FAILS naming each reason, whatever
# <yes|no> says, and bumps `refused` too. Scoring it would turn "could not ask"
# into "asked and found nothing": a check expecting a row fails with no reason
# given, and a check expecting ABSENCE passes (#1777). Every check, not just
# the next one, because one read often feeds several checks and the next check
# need not be one of them; a check that did not need the read is refused too,
# which is the safe direction. The line keeps the FAIL prefix, so every reader
# that counts failures counts it. Unarmed, nothing changes.
#
# The ledger holds the refusals no check has reported yet. A check moves them
# into HARNESS_REPORTED, which lives in the caller's shell with the counters.
harness_check() {
    if [ -n "${HARNESS_REFUSALS:-}" ]; then
        if [ -s "$HARNESS_REFUSALS" ]; then
            _harness_take_refusals
        fi
        if [ -n "${HARNESS_REPORTED:-}" ]; then
            _harness_refused "$1 — REFUSED, a read before it in this scenario could not run: $HARNESS_REPORTED"
            return 0
        fi
    fi
    if [ "$2" = yes ]; then
        pass=$((pass + 1)); printf '  PASS  %s\n' "$1"
    else
        fail=$((fail + 1)); printf '  FAIL  %s\n' "$1"
    fi
}

# harness_refuse "<reason>" — a read feeding later harness_checks could not
# run. Appends to the armed ledger, a file, because readers run inside command
# substitutions, where the counters cannot be reached. Unarmed, the reason goes
# to stderr so it is still said. Always returns 0: under `set -e` a reader that
# failed its caller's assignment would abort the run before any summary.
harness_refuse() {
    local flat
    flat=$(printf '%s' "$1" | tr '\n' ' ')
    if [ -n "${HARNESS_REFUSALS:-}" ]; then
        printf '%s\n' "${flat% }" >> "$HARNESS_REFUSALS"
    else
        printf 'harness: a read could not run: %s\n' "${flat% }" >&2
    fi
    return 0
}

# harness_scenario — the boundary between two scenarios of a harness that arms
# the ledger. The refusals a check has reported end with their scenario. The
# ones no check has reported yet stay in the ledger and carry into the next: a
# read that runs before a scenario's first check is that scenario's setup, and
# dropping it here would let the scenario's own checks score it. So a boundary
# may sit anywhere before a scenario's checks, but never between a read and a
# later check that consumes it.
harness_scenario() {
    HARNESS_REPORTED=""
}

# harness_finish — after a harness's last check, before its summary. A refusal
# that no check reported (a read after the last check) still fails the run: a
# read that could not run is never dropped. Unarmed, a no-op.
harness_finish() {
    if [ -n "${HARNESS_REFUSALS:-}" ] && [ -s "$HARNESS_REFUSALS" ]; then
        HARNESS_REPORTED=""
        _harness_take_refusals
        _harness_refused "a read after the last check could not run — REFUSED: $HARNESS_REPORTED"
    fi
    return 0
}

# _harness_take_refusals: the ledger's refusals, "; "-joined onto
# HARNESS_REPORTED, and the ledger emptied. A read loop, so it forks nothing.
_harness_take_refusals() {
    local line
    while IFS= read -r line || [ -n "$line" ]; do
        HARNESS_REPORTED="${HARNESS_REPORTED:+$HARNESS_REPORTED; }$line"
    done < "$HARNESS_REFUSALS"
    : > "$HARNESS_REFUSALS"
}

# _harness_refused "<text>": one FAIL, counted as a refusal.
_harness_refused() {
    fail=$((fail + 1)); refused=$((${refused:-0} + 1))
    printf '  FAIL  %s\n' "$1"
}

# --- Test-harness input box ---------------------------------------------------

# harness_box_up <socket> <session> <command> [<new-session option>...]
# Start a pane whose program draws an input box (the stand-in every harness
# sends into, tests/fixtures/input-box-stub.py) in a new detached session, and
# return once the box is drawn. The stand-in enters raw mode before it draws,
# which discards the keys typed before it, as a Claude Code session that has not
# drawn its box loses them (#860); so a harness types nothing into the pane
# before this returns (#2139). The wait is pane_await_input_box, for
# HARNESS_BOX_TICKS polls of 0.2 s (default 100). Prints "drawn" and returns 0,
# or prints why not and returns 1: "did not start: " and the tmux error, or the
# wait's verdict. The caller stops at that setup step rather than scoring every
# check that needed the pane (#2405). An empty <socket> is the default server.
harness_box_up() {
    local socket="$1" session="$2" command="$3" err verdict
    shift 3
    if ! err=$(bot_tmux "$socket" new-session -d "$@" -s "$session" "$command" 2>&1); then
        printf 'did not start: %s\n' "$(printf '%s' "$err" | tr '\n' ' ')"
        return 1
    fi
    verdict=$(PANE_READY_TICKS="${HARNESS_BOX_TICKS:-100}" PANE_READY_POLL_S=0.2 \
        pane_await_input_box "$socket" "$session")
    printf '%s\n' "$verdict"
    [ "$verdict" = "$_PANE_BOX_DRAWN" ]
}

# harness_box_down <socket> <session>
# End a session harness_box_up started. When it is the last session on its
# server, the server exits too, and while it exits it still accepts a
# connection: a start on that socket then reaches the exiting server, and tmux
# fails it ("server exited unexpectedly") with no session (#2405; 6 of 800 such
# restarts on a Pi 5). So when it is the last, this waits, up to 5 s, for that
# server to be gone. If it is not, this names the server's pid and the seconds
# it waited in one line on stderr, and returns 1: callers discard the status,
# and a caller can run inside a command substitution, which captures stdout.
# No such session: returns 0.
harness_box_down() {
    local socket="$1" session="$2" pid count i=0 start
    pid=$(bot_tmux "$socket" display-message -p -t "$session" '#{pid}' 2>/dev/null) || return 0
    count=$(bot_tmux "$socket" list-sessions 2>/dev/null | wc -l) || true
    bot_tmux "$socket" kill-session -t "$session" 2>/dev/null || true
    [ "$count" -le 1 ] || return 0
    start=$SECONDS
    while kill -0 "$pid" 2>/dev/null; do
        [ "$i" -lt 100 ] || {
            printf 'harness_box_down: tmux server %s is still running %s s after its last session (%s) ended\n' \
                "$pid" "$((SECONDS - start))" "$session" >&2
            return 1
        }
        sleep 0.05
        i=$((i + 1))
    done
}

# seed_claude_auth <config_dir> <host_creds>
# Drop the host credential file into a throwaway CLAUDE_CONFIG_DIR (the #645
# Fork F1 credential-file seed) — self-refreshing, and it preserves the native
# mcp__claude_ai_* connectors a strict scope would drop. The one home for the
# real-boot harnesses (freshbox-boot-gate, boot-strand-sampler): the trust-JSON
# keyset below is a Claude Code contract that moves with the binary, and two
# private copies meant a rename got fixed in one harness while the other
# silently dropped every boot into the onboarding wizard.
seed_claude_auth() {
    local cfg="${1:?seed_claude_auth: <config_dir> required}"
    local creds="${2:?seed_claude_auth: <host_creds> required}"
    cp "$creds" "$cfg/.credentials.json"
    chmod 600 "$cfg/.credentials.json"
}

# seed_workspace_trust <project_cwd> [config_dir]
# Mark ONE workspace trusted in an EXISTING Claude Code config, without
# clobbering it (#970).
#
# Claude Code ignores a project's `.claude/settings.local.json` until the
# workspace is trusted, recording trust as
# `projects["<abs-path>"].hasTrustDialogAccepted`. Bots share the operator's
# `~/.claude`, and nothing on the boot path ever set that key: measured on this
# host, 21 of 21 production bot dirs had NO project entry at all.
#
# WHY THIS IS NOT seed_claude_auth_and_trust. That helper WRITES THE WHOLE FILE
# and is correct only for a throwaway config dir in a harness. Pointed at the
# operator's real `~/.claude.json` it would destroy every other project entry,
# their history and their settings. This one merges a single key and is safe to
# run on every boot of every bot.
#
# SCOPE OF WHAT THIS FIXES, stated because it was measured and is narrower than
# #970 claims: composed DENY rules were verified to fire in an untrusted
# workspace (fresh dir, no project entry before or after the run, deny still
# blocked). So this is not what makes sibling isolation work. What remains
# untested is whether ALLOW entries are dropped when untrusted — the documented
# advisory names `permissions.allow` specifically, and that half of #970 is
# unresolved. The advisory string itself no longer prints on the current binary
# (positive control on a known-untrusted dir produced nothing), so it cannot be
# used to measure trust state either.
#
# Only that key: Claude 2.1.358 drops hasCompletedProjectOnboarding at its next
# save, so entering it too would write the file at every start.
#
# Idempotent, locked, and never fatal: a bot that cannot be marked trusted still
# boots.
# Print the path only if a regular file has any raw write bit, as Claude tests.
_claude_config_write_bits() {
    find "$1" -prune -type f \( -perm -0200 -o -perm -0020 -o -perm -0002 \) -print
}

# claude_config_json — the file Claude Code actually keeps `projects[]` in.
#
# Claude Code 2.1.325 uses the active profile's populated legacy .config.json
# first, otherwise defaults to ~/.claude.json or .claude.json in an explicit
# CLAUDE_CONFIG_DIR. Creating a new legacy file can hide recorded onboarding.
# An empty legacy file with any write bit wins if the current file is absent.
# When both are empty, a writable current file wins. Leave ambiguous layouts alone.
claude_config_json() {
    local profile="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
    # A trailing slash makes -L follow the directory link.
    while [[ "$profile" == */ && "$profile" != / ]]; do
        profile="${profile%/}"
    done
    local current="${CLAUDE_CONFIG_DIR:-$HOME}/.claude.json"
    local legacy="$profile/.config.json"
    local json="$current"

    [ ! -L "$legacy" ] && [ ! -L "$current" ] || return 1
    if [ -L "$profile" ]; then
        # The implicit current file is in HOME, outside the linked directory.
        [ -z "${CLAUDE_CONFIG_DIR:-}" ] && [ ! -e "$legacy" ] || return 1
    fi
    if [ -f "$legacy" ]; then
        # Check the name from the directory on case-insensitive filesystems.
        local names=("$profile"/.config.jso[n])
        [ "${names[0]:-}" = "$legacy" ] || return 1
        if [ -s "$legacy" ]; then
            json="$legacy"
        elif [ ! -s "$current" ]; then
            # Native checks raw mode bits, independent of the caller's access.
            local writable_legacy
            writable_legacy=$(_claude_config_write_bits "$legacy") || return 1
            if [ -n "$writable_legacy" ]; then
                if [ ! -e "$current" ]; then
                    json="$legacy"
                else
                    # A read-only empty current file can be a native legacy marker.
                    local writable_current
                    writable_current=$(_claude_config_write_bits "$current") || return 1
                    [ -n "$writable_current" ] || return 1
                fi
            fi
        fi
    fi
    [ ! -e "$json" ] || [ -f "$json" ] || return 1
    printf '%s\n' "$json"
}

# claude_json_merge <what> <file> <patch> [replace-unreadable]
# Merge <patch>, a JSON object, into one of Claude's own JSON files, holding the
# lock that Claude holds while it saves that file. Every other key stays as it
# is. <what> names the entry in the start log. Fails when it could not be
# entered, and says why on stderr.
#
# Claude's lock on FILE is a FOLDER named FILE.lock (measured on 2.1.358 for
# .claude.json and settings.json): made to take it, removed to give it back, and
# taken over once it is older than 10 s. It locks the file's own name and writes
# through a link; so does this.
#
# This script used to lock a plain file of that name and leave it there. Claude
# can then neither make its folder nor remove what is in the way, so it saves
# without a lock, and two Claudes can overwrite each other's saves: with that file
# there, a bot's trusted folder went missing. So the leftover goes at every start,
# also when there is nothing to merge. Only a plain, empty file of this user at
# that exact path, and only while nobody holds it: an older start script still may.
#
# There is no second lock of our own: Claude's makes our own starts take turns
# too, and leaves nothing behind.
claude_json_merge() {
    local python="${CLAUDLOBBY_NATIVE_PYTHON-python3}"
    if ! command -v "$python" >/dev/null 2>&1; then
        echo "$(ts_iso) PROFILE $1: not entered in $2: no Python to do it with" >&2
        return 1
    fi
    "$python" -I -S - "$(ts_iso)" "${WITH_LOCK_WAIT_S:-30}" "$@" <<'PYMERGE'
import fcntl
import json
import os
import stat
import sys
import tempfile
import time

stamp, wait_s, what, path, patch = sys.argv[1:6]
replace_unreadable = sys.argv[6:] == ["replace-unreadable"]
patch = json.loads(os.fsencode(patch))
lock = path + ".lock"
target = os.path.realpath(path)
LEFT_BEHIND_S = 10
replaced = None  # what the file held, when it is replaced as a whole


class NotEntered(Exception):
    pass


def say(words):
    print(f"{stamp} PROFILE {what}: {words}", file=sys.stderr)


def merged(old, new):
    out = dict(old)
    for key, value in new.items():
        if isinstance(value, dict):
            inner = out.get(key)
            if inner is None:
                inner = {}
            if not isinstance(inner, dict):
                raise NotEntered(f"its {key} is not an object")
            value = merged(inner, value)
        out[key] = value
    return out


def wanted():
    """The file with the patch in it, or None when it has all of it already."""
    global replaced
    replaced = None
    try:
        with open(target, "rb") as file:
            raw = file.read()
        # A byte that is not UTF-8 is no reason to refuse the file: Claude reads it so too.
        old = json.loads(raw.decode("utf-8-sig", "replace")) if raw else {}
        if not isinstance(old, dict):
            raise ValueError
    except FileNotFoundError:
        old = {}
    except (ValueError, RecursionError):
        if not replace_unreadable:
            raise NotEntered("it does not hold a JSON object, so it is left alone") from None
        replaced = raw
        return dict(patch)
    new = merged(old, patch)
    return None if new == old else new


def same(info):
    return info.st_dev, info.st_ino, info.st_mtime_ns


def ours():
    try:
        return same(os.lstat(lock)) == same(mine)
    except FileNotFoundError:
        return False


def give_up(why):
    if wanted() is not None:
        raise NotEntered(why)
    say(why)
    sys.exit(0)


def remove_leftover(info):
    """Remove the plain file of an earlier version, the one that was seen. False: somebody holds it, or was faster."""
    # No link: somebody was just removing it at the look. What is there by now is another one, if anything.
    if not (stat.S_ISREG(info.st_mode) and info.st_size == 0 and info.st_nlink < 2
            and info.st_uid == os.geteuid()):
        give_up(f"{lock} is in the way of Claude's lock, and it is not the empty file of an earlier version")
    fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not same(info) == same(os.fstat(fd)) == same(os.lstat(lock)):
            return False
        os.unlink(lock)
        say(f"removed {lock}, an empty file of an earlier version that kept Claude from locking {path}")
    except BlockingIOError:
        return False
    finally:
        os.close(fd)
    return True


def keep_replaced():
    fd, kept = tempfile.mkstemp(prefix=os.path.basename(target) + ".unreadable-", dir=os.path.dirname(target))
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(replaced)
    except BaseException:
        os.unlink(kept)
        raise
    say(f"{path} did not hold a JSON object and is replaced; what it held is in {kept}")


def write(new):
    """False: somebody else has taken the lock over since."""
    try:
        text = json.dumps(new, indent=2, ensure_ascii=False, allow_nan=False).encode()
    except UnicodeEncodeError:  # half of an emoji, as a cut-off prompt leaves it
        text = json.dumps(new, indent=2, allow_nan=False).encode()
    fd, draft = tempfile.mkstemp(prefix=os.path.basename(target) + ".", suffix=".tmp",
                                 dir=os.path.dirname(target))
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(text + b"\n")
        try:
            os.chmod(draft, stat.S_IMODE(os.stat(target).st_mode))
        except FileNotFoundError:
            pass  # a new file stays private, as mkstemp makes it
        if not ours():
            os.unlink(draft)
            return False
        if replaced is not None:
            keep_replaced()
        os.replace(draft, target)
        return True
    except BaseException:
        os.unlink(draft)
        raise


def take():
    """Take Claude's lock. Ends the script when there is nothing to enter, or no lock to be had in time."""
    cleared = False
    while True:
        removed = False
        try:
            info = os.lstat(lock)
        except FileNotFoundError:
            info = None
        if info is None or stat.S_ISDIR(info.st_mode):
            if wanted() is None:
                sys.exit(0)
        try:
            if info is None:
                os.mkdir(lock)
                return os.lstat(lock)
            if not stat.S_ISDIR(info.st_mode):
                removed = remove_leftover(info)
                if not removed and wanted() is None:
                    sys.exit(0)
            elif time.time() - info.st_mtime > LEFT_BEHIND_S:
                # Somebody else can have taken it over while the file was read, and holds it now.
                if same(os.lstat(lock)) == same(info):
                    os.rmdir(lock)
                    removed = True
        except (FileExistsError, FileNotFoundError, IsADirectoryError, NotADirectoryError):
            pass  # somebody was faster, and a file can be a folder by now: look again
        if removed and not cleared:  # the place is free: once, that is worth a look after the deadline too
            cleared = True
            continue
        if time.monotonic() >= deadline:
            give_up(f"{lock} was held for {wait_s} s")
        time.sleep(0.05)


try:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    deadline = time.monotonic() + float(wait_s)
    if not deadline < float("inf"):
        raise ValueError(f"WITH_LOCK_WAIT_S is {wait_s}, which is no time to wait")
    written = False
    while not written:
        mine = take()
        try:
            new = wanted()  # again, now that nobody else writes
            written = new is None or write(new)
        finally:
            if ours():
                os.rmdir(lock)
        if not written and time.monotonic() >= deadline:
            give_up(f"somebody else took {lock} over each time")
    if new is not None:
        say(f"entered in {path}")
except NotEntered as why:
    say(f"not entered in {path}: {why}")
    sys.exit(1)
except (OSError, ValueError) as error:
    say(f"not entered in {path}: {error}")
    sys.exit(1)
PYMERGE
}

# seed_permission_consent
# Claude asks for the permission mode's consent on its first start, and nobody
# sits at a supervised window. Answer it in the user settings beforehand. A
# settings file that holds no JSON object is replaced, and a copy of it stays
# beside it.
seed_permission_consent() {
    claude_json_merge "the permission prompts as accepted" \
        "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json" \
        '{"skipAutoPermissionPrompt":true,"skipDangerousModePermissionPrompt":true}' \
        replace-unreadable || return 0
}

seed_workspace_trust() {
    local cwd="${1:?seed_workspace_trust: <project_cwd> required}"
    # Claude looks for the folder under the name on disk, with every link in its
    # path resolved. The pwd in bash keeps upper and lower case as typed.
    cwd="$(cd "$cwd" 2>/dev/null && env pwd -P || printf '%s' "$cwd")"
    # Second arg is the config JSON FILE, not a directory — tests pass one; the
    # production call in seed_claude_profile passes ONE argument and must resolve
    # the real file through claude_config_json.
    local json="${2:-}"
    if [ -z "$json" ]; then
        # bash 3.2 runs an inherited ERR trap in here, and this refusal is no script error.
        json="$(trap - ERR; claude_config_json)" || {
            # A linked or ambiguous profile layout is refused rather than guessed:
            # say so once in the start log, since Claude may then show the trust prompt.
            echo "seed_workspace_trust: not seeded for $cwd: the Claude profile is a link or its config file is ambiguous" >&2
            return 0
        }
    fi
    claude_json_merge "$cwd as trusted" "$json" \
        "{\"projects\":{\"$(json_escape "$cwd")\":{\"hasTrustDialogAccepted\":true}}}" || return 0
}

# seed_account_onboarding [config_json]
# Mark Claude's first-run onboarding done in a profile kept for the bots, by
# merging two keys and nothing else. A profile that only a sign-in has touched
# (website setup's provider-profile, measured: firstStartTime, machineID,
# userID and migration flags, no hasCompletedOnboarding) opens claude on its
# first-run screens, a colour theme and then a notice about mistakes and
# prompt injection, and headless nobody presses the key they wait for. Neither
# is a consent: the theme is a display preference and the notice is
# information; the account owner consented when they signed in.
#
# Only a browser installation (fleet_provider_claude) is touched, and only its
# explicit CLAUDE_CONFIG_DIR: website setup signed that profile in before any
# bot starts. A terminal installation is left alone even with an explicit
# CLAUDE_CONFIG_DIR (bot.conf sets one for every named or non-default
# account): a named account nobody has signed in to yet needs the wizard and
# its login step. seed_claude_profile calls this with no argument; the argument is
# the config JSON file, for a test. A zero-byte file counts as no file. lastOnboardingVersion is the version of the
# claude the fleet launches (measure_claude_version, #1772); one that cannot
# report a version seeds nothing. A profile already onboarded is not read
# further and its claude is not run. An unreadable file is not ours to repair.
# Never fatal.
seed_account_onboarding() {
    local json="${1:-}"
    fleet_provider_claude >/dev/null || return 0
    if [ -z "$json" ]; then
        [ -n "${CLAUDE_CONFIG_DIR:-}" ] || return 0
        json="$(trap - ERR; claude_config_json)" || return 0
    fi
    command -v jq >/dev/null 2>&1 || return 0
    [ -d "$(dirname "$json")" ] || return 0
    if [ -s "$json" ]; then
        jq -e '.' "$json" >/dev/null 2>&1 || return 0
        jq -e '.hasCompletedOnboarding == true' "$json" >/dev/null 2>&1 && return 0
    fi
    measure_claude_version || return 0
    claude_json_merge "the first-run screens as seen" "$json" \
        "{\"hasCompletedOnboarding\":true,\"lastOnboardingVersion\":\"$(json_escape "$CLAUDE_VERSION")\"}" || return 0
}

# seed_claude_profile <bot_dir>
# Everything a bot's Claude would otherwise ask before its first prompt, entered
# in Claude's own files. Never fatal: a start that could enter nothing says so on
# stderr and goes on.
seed_claude_profile() {
    # A restore resumes an established session without modifying its account.
    [ -z "${_sb_restore_account:-}" ] || return 0
    seed_permission_consent
    seed_workspace_trust "$1"
    seed_account_onboarding
}

# seed_claude_auth_and_trust <config_dir> <project_cwd> <claude_bin> <host_creds>
# Auth seed plus onboarding/trust: without projects[cwd].hasTrustDialogAccepted
# the composed settings.local.json allows are silently ignored, and a fresh dir
# drops a headless boot into the interactive wizard
# (documentation/decisions/permissions-model.md; #645 P0-S2).
# The onboarding version is measured on the binary the harness is about to boot
# (measure_claude_version, #1772). A binary that cannot report a version cannot
# be booted either, so the seed REFUSES (rc 3, the reason on stderr) and writes
# nothing, credentials included. A stand-in version would let the harness go on
# to boot the binary and record its failure as whatever it is there to measure.
seed_claude_auth_and_trust() {
    local cfg="${1:?seed_claude_auth_and_trust: <config_dir> required}"
    local cwd="${2:?seed_claude_auth_and_trust: <project_cwd> required}"
    local claude_bin="${3:-claude}" creds="${4:-$HOME/.claude/.credentials.json}"
    if ! measure_claude_version "$claude_bin"; then
        printf 'seed_claude_auth_and_trust: refusing to seed for a claude that cannot run: %s\n' \
            "$CLAUDE_VERSION_WHY" >&2
        return 3
    fi
    seed_claude_auth "$cfg" "$creds"
    jq -n --arg cwd "$cwd" --arg ver "$CLAUDE_VERSION" '{
        hasCompletedOnboarding: true,
        lastOnboardingVersion: $ver,
        projects: { ($cwd): { hasTrustDialogAccepted: true, hasCompletedProjectOnboarding: true } }
    }' > "$cfg/.claude.json"
}

# --- Fleet event-ledger retention -------------------------------------------

# sha256_hex32 <string> -- the first 32 hex chars of sha256 over the exact bytes
# (no trailing newline): the dispatch door's `dispatch-log:sha:` content key
# (plane.ids.derive_hex) for an id-less dispatch, derived from the row it would
# once have written, so the ref is deterministic from the dispatch itself.
sha256_hex32() {
    if command -v shasum >/dev/null 2>&1; then
        printf '%s' "$1" | shasum -a 256 | cut -c1-32
    else
        printf '%s' "$1" | sha256sum | cut -c1-32
    fi
}

# sha256_prefixed <string> -- "sha256:" + the FULL 64 hex chars of sha256 over
# the exact bytes (no trailing newline), the format contracts.cap_body and the
# receiver hook (plane-dispatch-in.sh) both use, so the delivery JOIN compares
# the sender's wire proof and the receiver's arrival proof byte-for-byte (chunk
# P fold F1). Empty stdout + nonzero if no sha tool resolves; the caller then
# records the fact without a wire proof and the JOIN stays at unconfirmed.
sha256_prefixed() {
    local _h
    if command -v shasum >/dev/null 2>&1; then
        _h=$(printf '%s' "$1" | shasum -a 256 | cut -d' ' -f1) || return 1
    elif command -v sha256sum >/dev/null 2>&1; then
        _h=$(printf '%s' "$1" | sha256sum | cut -d' ' -f1) || return 1
    else
        return 1
    fi
    [ -n "$_h" ] || return 1
    printf 'sha256:%s' "$_h"
}
