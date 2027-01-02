#!/bin/bash
# Shared bot start script — called by each bot's systemd service
# Usage: start-bot.sh /path/to/bot/dir
set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"

BOT_DIR="${1:?Usage: start-bot.sh /path/to/bot/dir}"
load_bot_conf "$BOT_DIR"
# Refuse before boot locks, receipts, consent/config writes or tmux work.
# shellcheck source=runtime-admission.sh
. "$LIB_DIR/runtime-admission.sh"
native_admission start-bot
# Restore uses the approved launch selectors. Credentials still come from live tiers.
_sb_restore_account=""
if [ "${_NATIVE_ADMISSION_MODE:-}" = restore ]; then
    _sb_restore_account="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
fi
readonly _sb_restore_account
readonly _sb_restore_plugins="${FLEET_PLUGINS_REQUIRED:-}"
readonly _sb_launch_flags="${CLAUDE_FLAGS:-}"
install_error_trap "$BOT_DIR"

# Why this start happened (start_cause_take, lib-common.sh), recorded as
# bot_session_started once the session is spawned. The caller's variable goes
# here too, so the session never passes it on to a start it asks for itself.
_start_cause="$(start_cause_take "$BOT_DIR")"
unset CLAUDLOBBY_START_CAUSE

# Choose the provider only after the common installation and update fence.
# The native session owner verifies the selection against committed inputs.
case "${CLAUDLOBBY_AGENT_CLI-claude}" in
    codex) _provider=codex ;;
    claude) _provider=claude ;;
    *) printf '%s\n' "start-bot: unsupported CLI" >&2; exit 3 ;;
esac
if [ "$_provider" = codex ]; then
    cd "$BOT_DIR"
else
# Verify before consent writes, boot locks or tmux work. Keep the required
# plugin list intact; this policy never installs or refreshes account plugins.
_sb_plugin_startup_policy="${FLEET_PLUGIN_STARTUP_POLICY:-manage}"
case "$_sb_plugin_startup_policy" in
    manage) ;;
    verify-existing)
        unset CLAUDE_CODE_SYNC_PLUGIN_INSTALL
        plugin_verify_required "$_NATIVE_ADMISSION_PYTHON" "${FLEET_PLUGINS_REQUIRED:-}" "$BOT_DIR" || exit 3
        ;;
    *) printf 'start-bot: unknown plugin startup policy; refusing launch\n' >&2; exit 3 ;;
esac

# --- Boot-mass mitigation -----------------------------------------------------
# When the whole fleet is mass-restarted (e.g. reconcile-fleet --enroll, or
# systemd restarts triggered by keepalive), all bots race to spawn their channel
# plugins simultaneously. Observed failure mode: some bots silently fail to bring
# up their telegram plugin (no bot.pid ever written), so the bot is "alive" in
# tmux but never sees inbound channel messages.
#
# Serialize the first few seconds of each bot's boot with a fleet-wide mkdir
# lock so plugins come up one-at-a-time. mkdir is atomic on every Unix and
# requires no external tools (flock may not be available on all hosts).
# Safe on solo restarts (uncontended → instant).
BOOT_LOCK_DIR="${TMPDIR:-/tmp}/.claudlobby-fleet-boot.lock"
BOOT_LOCK_HOLD_S="${BOOT_LOCK_HOLD_S:-8}"
_bl_waited=0
_bl_claimed=1
while ! mkdir "$BOOT_LOCK_DIR" 2>/dev/null; do
    # Stale lock cleanup: if lock dir is older than 60s, force-claim
    if [ -d "$BOOT_LOCK_DIR" ]; then
        _lock_age=$(($(date +%s) - $(stat -c %Y "$BOOT_LOCK_DIR" 2>/dev/null || stat -f %m "$BOOT_LOCK_DIR" 2>/dev/null || date +%s)))
        if [ "$_lock_age" -gt 60 ]; then
            rmdir "$BOOT_LOCK_DIR" 2>/dev/null || true
            continue
        fi
    fi
    sleep 1
    _bl_waited=$((_bl_waited + 1))
    if [ "$_bl_waited" -gt 120 ]; then
        echo "start-bot.sh: boot lock contended >120s, proceeding without it" >&2
        _bl_claimed=0
        break
    fi
done
# launchd may reap the launcher's process group when it exits, including a
# disowned Bash subshell. The selected Python starts the short timer in its own
# session before returning; the timer removes only the directory we claimed.
if [ "$_bl_claimed" -eq 1 ]; then
    "$_NATIVE_ADMISSION_PYTHON" -I -B - "$BOOT_LOCK_DIR" "$BOOT_LOCK_HOLD_S" 9<&- <<'PY'
import os
import stat
import subprocess
import sys

path, hold = sys.argv[1:]
claimed = os.stat(path, follow_symlinks=False)
if not stat.S_ISDIR(claimed.st_mode):
    raise RuntimeError("boot lock is no longer a directory")
timer = '''import os, stat, sys, time
path, hold, device, inode = sys.argv[1:]
time.sleep(float(hold))
try:
    current = os.stat(path, follow_symlinks=False)
    if stat.S_ISDIR(current.st_mode) and (current.st_dev, current.st_ino) == (int(device), int(inode)):
        os.rmdir(path)
except OSError:
    pass
'''
try:
    subprocess.Popen([sys.executable, "-I", "-B", "-c", timer, path, hold,
                      str(claimed.st_dev), str(claimed.st_ino)],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
except OSError:
    try:
        current = os.stat(path, follow_symlinks=False)
        if (current.st_dev, current.st_ino) == (claimed.st_dev, claimed.st_ino):
            os.rmdir(path)
    except OSError:
        pass
    raise
PY
fi
# --- end boot-mass mitigation -------------------------------------------------

# The launch PATH is defined once, in lib-common, because the update job has to
# resolve claude exactly where a pane will (fleet_launch_path, #1772).
PATH="$(fleet_launch_path)"
export PATH
session_cli_path
export HOME="$HOME"

# 3-tier env sourcing: global -> fleet -> bot (later tiers override)
source_env_tiered
if [ -n "${_sb_restore_account:-}" ] && {
    [ "${CLAUDE_CONFIG_DIR:-$HOME/.claude}" != "$_sb_restore_account" ] || [ "${CLAUDE_FLAGS:-}" != "$_sb_launch_flags" ]
}; then
    echo "start-bot: launch settings changed during restore" >&2
    exit 7
fi

# Resolve the Telegram token from the env-var name declared in fleet.yaml.
# NEVER export an empty TELEGRAM_BOT_TOKEN: the telegram channel plugin server
# treats a defined-but-empty token as authoritative and skips reading its own
# channel-dir .env, silently killing the inbound bridge — the bot boots
# "Listening" but with a dark (non-delivering) poller. Export only a
# non-empty resolved value; unset any empty leftover so the server's channel-dir
# .env fallback still works.
# The name is read only when it is a variable name: ASCII letters, digits and
# underscores, not starting with a digit (the loader's SHELL_IDENT_RE). Any
# other value reads no token, as an unset name does, and logs one line that
# does not repeat it, since a token written in place of a name is not a
# variable name either. The session shell's read below and
# resolve_bot_telegram_token (lib-common.sh) run the same case. Its characters
# are listed, not given as ranges: bash 3.2, macOS /bin/bash, matches a range
# in the collation order of the locale.
if [ -n "${TELEGRAM_TOKEN_ENV_NAME:-}" ]; then
    case "$TELEGRAM_TOKEN_ENV_NAME" in
        [0123456789]*|*[!ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_]*)
            setup_log_dir "$BOT_DIR/logs/startup.log" 2>/dev/null || true
            echo "$(ts_iso) TOKEN_ENV TELEGRAM_TOKEN_ENV_NAME is not a variable name, so start-bot.sh reads no token from it" >> "$BOT_DIR/logs/startup.log" 2>/dev/null || true
            ;;
        *)
            if [ -n "${!TELEGRAM_TOKEN_ENV_NAME:-}" ]; then
                export TELEGRAM_BOT_TOKEN="${!TELEGRAM_TOKEN_ENV_NAME}"
            fi
            ;;
    esac
fi
[ -z "${TELEGRAM_BOT_TOKEN:-}" ] && unset TELEGRAM_BOT_TOKEN

cd "$BOT_DIR"

# --- What this bot's Claude would otherwise ask -------------------------------
# Nobody sits at a supervised window, so a question there stops the start.
# seed_claude_profile (lib-common.sh) answers them in Claude's own files: the
# permission prompts, the bot's folder (#970: until it is trusted, Claude also
# ignores the composed .claude/settings.local.json) and, on a browser
# installation, the first-run screens. Here for the plugin commands below, and
# once more right before the launch: every other Claude of this account saves the
# same files in between. Without the log when that cannot be opened.
setup_log_dir "$BOT_DIR/logs/startup.log" 2>/dev/null || true
seed_claude_profile "$BOT_DIR" 2>>"$BOT_DIR/logs/startup.log" || seed_claude_profile "$BOT_DIR" || true

# --- Copies of the declared git projects ---------------------------------------
# Clone each declared project this bot has no copy of into projects/<name>,
# before the MCP pre-trust below so a new copy is seeded too. An existing copy is
# never touched; a copy that cannot be made is recorded, and the bot still starts.
if [ -z "${_sb_restore_account:-}" ]; then
    clone_project_copies "$BOT_DIR" || true
    seed_all_checkouts "$BOT_DIR" || true
fi
# --- end project copies --------------------------------------------------------

fi

# Tmux session name: use the bot directory slug (always lowercase) rather
# than BOT_NAME (display name, potentially mixed-case from fleet.yaml).
# Dispatch and monitoring scripts target sessions by this slug.
TMUX_SESSION="$(tmux_session_name "$BOT_DIR")"

# Per-bot tmux server socket: this bot runs on its OWN tmux server (its own
# -L <socket>), so one server's death drops only this bot, never the whole
# fleet. Resolved via the SSOT helper (falls back to BOT_SERVICE for an
# un-regenerated bot.conf); a misconfigured empty socket while FLEET_NAME is set
# fails loud rather than silently sharing the default server.
TMUX_SOCKET="$(tmux_socket_for_bot "$BOT_DIR")" || {
    echo "start-bot.sh: cannot resolve tmux socket for $BOT_DIR (check BOT_SERVICE in bot.conf)" >&2
    exit 1
}

# Resolve only the retained native identity, never the account's latest session.
# A refused launch still exits 3, so the service manager keeps retrying the start,
# and pages once per reason (#2713): the critical native_launch_refused alert
# (emit_failure_alert: a plane event, the manager pane, Telegram) carries the last
# line the launch printed and names the way out. data/.launch-refused holds the
# reason it was raised for, so a retry refused for the same reason raises nothing,
# and a launch that succeeds removes it. The launch's stderr still reaches the journal.
_launch_refused="$BOT_DIR/data/.launch-refused"
_launch_err=$(safe_mktemp)
_launch_rc=0
# trap - ERR: the inherited ERR trap fires inside the substitution even though the
# || outside handles the failure, so every refused retry would add a critical script_error.
_native_launch=$(trap - ERR; "$CLAUDLOBBY_CLI" --root "$CLAUDLOBBY_ROOT" _native-session launch "$BOT_DIR" "$TMUX_SOCKET" "$TMUX_TMPDIR" 2>"$_launch_err") || _launch_rc=$?
[ ! -s "$_launch_err" ] || cat "$_launch_err" >&2 || true
if [ "$_launch_rc" -ne 0 ]; then
    _launch_reason=$(trap - ERR; sed -n '/[^[:space:]]/p' "$_launch_err" | tail -n 1 | cut -c1-300) || true
    [ -n "$_launch_reason" ] || _launch_reason="the launch exited $_launch_rc and printed no reason"
    # Not $(cat ...): bash 3.2 runs the ERR trap (a critical script_error) inside a
    # command substitution whose command fails, and the marker is absent at first.
    _launch_seen=""
    if [ -f "$_launch_refused" ]; then IFS= read -r _launch_seen < "$_launch_refused" || true; fi
    if [ "$_launch_seen" != "$_launch_reason" ]; then
        mkdir -p "$BOT_DIR/data" 2>/dev/null || true
        printf '%s\n' "$_launch_reason" > "$_launch_refused" 2>/dev/null || true
        _launch_bot="${BOT_ID:-${BOT_DIR##*/}}"
        if [ "$_provider" = codex ]; then
            _launch_help="Verify the original Codex home, session and transcript before retrying."
        else
            _launch_help="A person decides whether to start it on a new conversation from its saved handoff: claudlobby${FLEET_NAME:+ --fleet $FLEET_NAME} bot start $_launch_bot --fresh"
        fi
        emit_failure_alert "$(dirname "$BOT_DIR")" "native_launch_refused" \
            "$_launch_bot cannot start: $_launch_reason. It stays down while its service manager retries. $_launch_help" "$_launch_bot" || true
    fi
    rm -f "$_launch_err"
    exit 3
fi
rm -f "$_launch_err" "$_launch_refused"
IFS=$'\t' read -r _native_mode _native_detail <<<"$_native_launch"
if [ "$_provider" = codex ]; then
    case "$_native_mode" in fresh|resume) ;; *) exit 3 ;; esac
    case "$_native_detail" in
        "exec /usr/bin/env -i "*) _session_command="$_native_detail" ;;
        *) exit 3 ;;
    esac
else
    _native_session_id="$_native_detail"
    case "$_native_mode" in fresh) _native_flag=--session-id ;; resume) _native_flag=--resume ;; *) exit 3 ;; esac
    case "$_native_session_id" in ''|*[!a-f0-9-]*) exit 3 ;; esac
    CLAUDE_FLAGS="${CLAUDE_FLAGS:-} $_native_flag $_native_session_id --system-prompt-snapshot off"
fi

# Keep the shared start marker through the first Claude input or Codex readiness, including resume.
_starting="$CLAUDLOBBY_ROOT/state/pane-send/$TMUX_SOCKET--$TMUX_SESSION.starting"
_cut_off=""
if [ -e "$_starting" ]; then _cut_off=1; fi
if [ "$_provider" = codex ] || [ "$_native_mode" != resume ]; then
    { mkdir -p "${_starting%/*}" && printf '%s\n' "$$" >"$_starting"; } 2>/dev/null ||
        [ "$_provider" = claude ] || exit 3
fi

# Kill any prior session — expected to fail on first boot or after clean shutdown
bot_tmux "$TMUX_SOCKET" kill-session -t "$TMUX_SESSION" 2>/dev/null || true

# Two starts cut off in a row page once (start_cut_off, emit_failure_alert): here, before Claude Code starts,
# because this start can be cut off too. data/.start-cut-off holds the count, or "paged", and goes with the mark.
# It begins anew when somebody ordered this start, the bot itself included, since that order ended the one before
# it. While systemd retries a failed start nothing is raised: the pulse names that (crash_loop).
_cut_count="$BOT_DIR/data/.start-cut-off"
case "$_cut_off:$_start_cause" in
    :* | *:operator | *:self | *:rolling | *:weekly | *:update) rm -f "$_cut_count" 2>/dev/null || true ;;
    *)
        _cuts=""
        if [ -f "$_cut_count" ]; then IFS= read -r _cuts <"$_cut_count" || true; fi
        case "$_cuts" in "") _cuts=1 ;; 1) _cuts=2 ;; esac
        _cut_page=""
        if [ "$_cuts" = 2 ] && [ "$_start_cause" != retry ]; then _cut_page=1; _cuts=paged; fi
        printf '%s\n' "$_cuts" 2>/dev/null >"$_cut_count" || true
        [ -z "$_cut_page" ] || emit_failure_alert "$(dirname "$BOT_DIR")" "start_cut_off" \
            "${BOT_ID:-${BOT_DIR##*/}}'s last two starts were cut off before the bot was ready, and it is being started again now: look for the cause at the end of logs/startup.log in its folder." "${BOT_ID:-${BOT_DIR##*/}}" || true
        ;;
esac

# A turn a restart cut off. data/.turn-open says a turn is open (turn-marker.sh,
# bot-vitals.sh). It is read here, with the old session gone and before the new
# one is spawned, so no hook of the new session can have touched it. Found at a
# resumed start, the last turn was cut off: data/.interrupted asks keepalive for
# one recovery prompt once the bot is idle (work_resume_tick). A last turn that
# Claude refused for its sign-in (svc_refused, supervisor.sh) did nothing, so it
# is owed the same prompt, but only when it was the session that just ended
# (data/.spawn is still its start): an older refusal was answered by the start
# after it. The marker then says "signed-out", and keepalive drops it if Claude
# takes the sign-in first. A last turn that had ended, with work still running
# that the bot had put in the background, left data/.turn-tasks: the restart ended
# that work, so the note becomes the marker, unless input or a tool call came
# after it. A prompt already owed stays as it is. A fresh
# conversation gets its startup prompt instead, so a fresh start drops any
# prompt still owed. Every start then removes the note and the flag: the old turn
# is over either way, and a stale flag must not hold compaction.
if [ "$_native_mode" != resume ]; then
    rm -f "$BOT_DIR/data/.interrupted" 2>/dev/null || true
elif [ -e "$BOT_DIR/data/.turn-open" ]; then
    { : >"$BOT_DIR/data/.interrupted"; } 2>/dev/null || true
elif [ ! -e "$BOT_DIR/data/.interrupted" ] && svc_refused "$BOT_DIR" \
    && [ ! "$BOT_DIR/data/.spawn" -nt "$BOT_DIR/data/.signed-out" ]; then
    { printf 'signed-out\n' >"$BOT_DIR/data/.interrupted"; } 2>/dev/null || true
elif [ ! -e "$BOT_DIR/data/.interrupted" ] && [ -f "$BOT_DIR/data/.turn-tasks" ] && [ -s "$BOT_DIR/data/.turn-tasks" ] \
    && [ ! "$BOT_DIR/data/.turn-input" -nt "$BOT_DIR/data/.turn-tasks" ] \
    && [ ! "$BOT_DIR/data/.last-tool-call" -nt "$BOT_DIR/data/.turn-tasks" ]; then
    mv -f "$BOT_DIR/data/.turn-tasks" "$BOT_DIR/data/.interrupted" 2>/dev/null || true
fi
rm -f "$BOT_DIR/data/.turn-tasks" 2>/dev/null || true
rm -f "$BOT_DIR/data/.turn-open" 2>/dev/null || true

if [ "$_provider" = claude ]; then
SESSION_NAME="$BOT_LABEL-$(date '+%Y%m%d-%H%M')"

# Build claude command. CLAUDE_FLAGS comes from bot.conf (composed by
# composition from fleet.yaml). It contains all the per-bot
# CLI flags: --channels, --remote-control, --dangerously-skip-permissions,
# --model, --effort, plus any extras. We add only --name here since it
# uses a per-launch timestamp.
#
# IMPORTANT: tmux runs ONE SERVER PER USER. The first bot to start creates
# the server, and the server's environment becomes the inherited default
# for every subsequent session spawned in it. Anything not set explicitly
# leaks from whichever bot created the server — including, critically,
# tokens and identity vars.
#
# Bug pattern: workers can end up posting to Telegram under another
# bot's identity if TELEGRAM_BOT_TOKEN isn't set per-session — they
# inherit whatever TOKEN the tmux server was first started with.
#
# Fix: per-bot env vars are written to a chmod-600 env file and sourced
# by the tmux session's shell. This avoids unquoted tokens in command
# strings and process listings while ensuring per-session isolation.
BOT_ENV_FILE="$BOT_DIR/.tmux-env"
(umask 177; : > "$BOT_ENV_FILE")
chmod 600 "$BOT_ENV_FILE"

# Four-tier env sourcing inside the tmux session so Claude Code (and its MCP
# servers) inherit all env vars. Later tiers override earlier ones, so the most
# specific tier that ASSIGNS a key decides its value — including assigning it
# empty, which blanks an upstream secret rather than falling through to it.
# These source commands run inside the tmux shell, NOT the parent start-bot.sh.
#
# The order is NOT restated here. It comes from `env_tier_rows` in lib-common.sh,
# the same door the Python compositor reads through claudlobby/_runtime_scripts/env-tiers.sh, so the
# tooling cannot come to disagree with the runtime about where a credential
# resolves from (#1214 / #1226). This block is now a consumer, not a second
# copy of the answer.
#
# Each tier is sourced under `set -a`, so a line may be written with or without
# `export` (#1664). A new tmux server also has what source_env_tiered exported
# above; one that outlived the last session has only what it was started with.
while IFS= read -r _sb_env_tier; do
    [ -n "$_sb_env_tier" ] || continue
    # Restore cannot fall back to another tier when a selected file fails.
    printf 'set -a\n. %q%s\nset +a\n' "$_sb_env_tier" "${_sb_restore_account:+ || exit 7}" >> "$BOT_ENV_FILE"
done < <(env_tier_present_files "$BOT_DIR" "${FLEET_NAME:-}")

# Source bot.conf — the SSOT for all compositor-generated config.
# set -a auto-exports every assignment so vars reach `exec claude`.
# This replaces the old per-var cherry-pick block — every var in bot.conf
# automatically propagates to the tmux session.
printf 'set -a\n' >> "$BOT_ENV_FILE"
printf '. %q || exit 7\n' "$BOT_DIR/bot.conf" >> "$BOT_ENV_FILE"
printf 'set +a\n' >> "$BOT_ENV_FILE"
if [ -n "${_sb_restore_account:-}" ]; then
    printf '[ "${CLAUDE_CONFIG_DIR:-$HOME/.claude}" = %q ] || { echo "start-bot: account settings changed during restore" >&2; exit 7; }\n' \
        "$_sb_restore_account" >> "$BOT_ENV_FILE"
    printf '[ "${FLEET_MISSION_FILE:-}" = %q ] || { echo "start-bot: selected charter changed during restore" >&2; exit 7; }\n' \
        "${FLEET_MISSION_FILE:-}" >> "$BOT_ENV_FILE"
    printf 'unset CLAUDE_CODE_SYNC_PLUGIN_INSTALL\n' >> "$BOT_ENV_FILE"
fi

# Resolve the Telegram token via the indirection var set in bot.conf. .env tiers
# provide the actual secret; TELEGRAM_TOKEN_ENV_NAME names it. Three correctness
# constraints, all required for cross-shell (bash on Linux, zsh on macOS) correctness:
#   1. This block is sourced by the tmux session shell, which is zsh by default on
#      macOS — where bash ${!name} indirection is unavailable. Resolve portably
#      via eval so the same code works under bash (Linux) and zsh (macOS).
#   2. NEVER leave an empty TELEGRAM_BOT_TOKEN in the exported env. The channel
#      plugin server treats a defined-but-empty token as authoritative and skips
#      reading its own channel-dir .env, silently killing the inbound bridge. So
#      export only a non-empty resolved value, then unset any empty leftover
#      (e.g. an unfilled scaffold stub) so the server's .env fallback still works.
#   3. The eval reads the name only when it is a variable name, through the same
#      case as the read above, which bash and zsh both run. Any other value
#      reads no token, as an unset name does, and appends one line to this
#      bot's startup.log that does not repeat it. The append is grouped so a
#      log it cannot open prints nothing: zsh prints a failed redirection on the
#      shell's stderr even when the same command sends 2 to /dev/null (measured
#      on zsh 5.9), and a group's own redirection covers it.
setup_log_dir "$BOT_DIR/logs/startup.log" 2>/dev/null || true
printf '_tg_log=%q\n' "$BOT_DIR/logs/startup.log" >> "$BOT_ENV_FILE"
cat >> "$BOT_ENV_FILE" <<'TGTOKEOF'
if [ -n "${TELEGRAM_TOKEN_ENV_NAME:-}" ]; then
  case "$TELEGRAM_TOKEN_ENV_NAME" in
    [0123456789]*|*[!ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_]*)
      { printf '%s TOKEN_ENV TELEGRAM_TOKEN_ENV_NAME is not a variable name, so the session shell reads no token from it\n' \
          "$(date -Iseconds 2>/dev/null || date +%Y-%m-%dT%H:%M:%S%z)" >> "$_tg_log"; } 2>/dev/null || :
      ;;
    *)
      eval "_tg_tok=\${${TELEGRAM_TOKEN_ENV_NAME}:-}"
      [ -n "${_tg_tok:-}" ] && export TELEGRAM_BOT_TOKEN="${_tg_tok}"
      unset _tg_tok
      ;;
  esac
fi
unset _tg_log
[ -z "${TELEGRAM_BOT_TOKEN:-}" ] && unset TELEGRAM_BOT_TOKEN
:
TGTOKEOF

# The launched binary comes from fleet_claude_bin (lib-common): CLAUDE_BIN when
# set, so the validation harness (validate-bot-change.sh) can inject a stub for
# a hermetic, auth-free start; else, on a browser installation, its pinned
# provider-bin/claude (fleet_provider_claude), never replaced from PATH; else
# the staged fleet link, once the OPT-IN staged update (#1768) has verified and
# linked a version; else `claude` on PATH inside the session, as before.
# The plugin-management calls below honor the same override: the PATH rebuild
# above discards any harness-prepended stub dir, so this seam is the only way
# to drive that block hermetically (without it, tests can only skip the block
# via an empty FLEET_PLUGINS_REQUIRED).
# The final : above makes either token state successful. A missing environment
# file or bot.conf must stop the pane before it can launch on inherited settings.
CLAUDE="$(fleet_claude_bin)"
# CLAUDE_FLAGS is composed into every bot.conf; the :- guard keeps a minimal or
# hand-written conf that omits it from aborting boot under `set -u`.
# CLAUDECODE, CLAUDE_CODE_CHILD_SESSION and CLAUDE_CODE_SESSION_ID are scrubbed
# in the pane shell, after the env file and right before exec. A tmux server
# started from inside a Claude Code session hands its panes that session's
# markers and id (#2145 C10, measured 2026-10-05), and an interactive claude
# that inherits the child marker boots with transcript saving off: no
# transcript, so no --resume and nothing for a transcript reader. The bot's own
# claude sets all three for its children, so unsetting the leaked ones costs
# nothing. Removing the cause beats forcing persistence back on, which would
# mask it.
# The host's desktop is cut first, before the env file (#2332). On a host with
# a desktop, the user manager hands every unit the desktop's DISPLAY and
# WAYLAND_DISPLAY, and a tmux server keeps whatever started it, so a login
# CLI's browser or an Artifact preview put a window on
# the host's screen that outlived the command. DISPLAY is unset: X clients need
# it. WAYLAND_DISPLAY is set EMPTY, never unset: unset, libwayland falls back to
# $XDG_RUNTIME_DIR/wayland-0 and a Wayland client still reaches the desktop
# (measured), while an empty value names no socket and reads as no display to
# xdg-open and to Claude Code. BROWSER=true makes xdg-open and every CLI that
# honours it run true instead of a browser; without it, xdg-open with no display
# falls back to a console browser. Before the env file, so a bot that declares
# DISPLAY, WAYLAND_DISPLAY or BROWSER in its own fleet.yaml env still gets them.
CLAUDE_CMD="unset DISPLAY; export WAYLAND_DISPLAY= BROWSER=true; if ! . '$BOT_ENV_FILE'; then exit 7; fi; if [ \"\${FLEET_PLUGIN_STARTUP_POLICY:-manage}\" = verify-existing ]; then unset CLAUDE_CODE_SYNC_PLUGIN_INSTALL; fi; unset CLAUDECODE CLAUDE_CODE_CHILD_SESSION CLAUDE_CODE_SESSION_ID; exec $CLAUDE ${CLAUDE_FLAGS:-} --name \"$SESSION_NAME\""

# Update third-party plugins before launch. Handles cold start (fresh
# host with no plugins installed) through full lifecycle: register
# marketplace → install plugin → update plugin. FLEET_PLUGINS_REQUIRED
# and FLEET_PLUGINS_MARKETPLACES come from bot.conf (composed from
# fleet.yaml plugins config). The shared cache at ~/.claude/plugins/cache/
# means only the first bot to start actually fetches; others get a no-op.
# Failures never block bot startup (a network blip must not down the
# fleet) — but marketplace registration is verified against the registry
# and surfaced as a fleet event when it did not land, never swallowed, and
# a failed update is raised once the bot is up (at the end of this script).
_plugin_failures=""
if [ -z "${_sb_restore_account:-}" ] && [ "$_sb_plugin_startup_policy" = manage ] && command -v "$CLAUDE" >/dev/null 2>&1 && [ -n "${FLEET_PLUGINS_REQUIRED:-}" ]; then
    LOG="$BOT_DIR/logs/startup.log"
    setup_log_dir "$LOG"

    # Step 1: Register marketplaces if not already known. The add is
    # positional — `claude plugin marketplace add <owner>/<repo>` — and the
    # CLI takes the marketplace NAME from the repo marketplace.json, so the
    # name declared in fleet.yaml must match it: the known-check keys on the
    # declared name, and plugin pins (plugin@name) resolve through it.
    _mp_known() { grep -q "\"$1\"" "$HOME/.claude/plugins/known_marketplaces.json" 2>/dev/null; }
    if [ -n "${FLEET_PLUGINS_MARKETPLACES:-}" ]; then
        for _mp_pair in $FLEET_PLUGINS_MARKETPLACES; do
            _mp_name="${_mp_pair%%=*}"
            _mp_source="${_mp_pair#*=}"
            _mp_repo="${_mp_source#*:}"
            if ! _mp_known "$_mp_name"; then
                echo "$(ts_iso) PLUGIN registering marketplace $_mp_name ($_mp_repo)" >> "$LOG"
                with_timeout 60 "$CLAUDE" plugin marketplace add "$_mp_repo" >> "$LOG" 2>&1 \
                    || echo "$(ts_iso) PLUGIN marketplace add $_mp_repo exited nonzero" >> "$LOG"
                # 60s bounds a cold clone (known marketplaces never
                # reach the add). Verify against the registry, not the exit
                # code: an unregistered marketplace means every plugin pinned
                # to it resolves to whatever matching plugin is already
                # installed — the bot comes up healthy-looking on the wrong plugin.
                if _mp_known "$_mp_name"; then
                    echo "$(ts_iso) PLUGIN marketplace $_mp_name registered" >> "$LOG"
                else
                    echo "$(ts_iso) PLUGIN ERROR marketplace $_mp_name ($_mp_repo) not registered — plugins pinned to $_mp_name will fall back to installed versions" >> "$LOG"
                    _mp_data=$(printf '{"marketplace":"%s","repo":"%s"}' \
                        "$(json_escape "$_mp_name")" "$(json_escape "$_mp_repo")")
                    emit_fleet_event "plugin_marketplace_failed" "startup" "$_mp_data"
                fi
            fi
        done
    fi

    # Step 2: Install or update each required plugin. plugin_ensure
    # (lib-common.sh) owns the install-vs-update decision and the
    # once-per-host-boot update gate: BOOT_PLUGIN_UPDATE_ONCE comes from the
    # sourced bot.conf, and an un-regenerated one that predates the key reads
    # as 0 -- todays every-start update behavior. It prints the reason for an
    # update that failed, and nothing otherwise.
    for _plugin in $FLEET_PLUGINS_REQUIRED; do
        _plugin_failure="$(plugin_ensure "$_plugin" "$CLAUDE" "$LOG" "${BOOT_PLUGIN_UPDATE_ONCE:-0}" || true)"
        [ -z "$_plugin_failure" ] || _plugin_failures="${_plugin_failures:+$_plugin_failures; }$_plugin_failure"
    done
fi

# The last look at Claude's own files, minutes after the first at times.
seed_claude_profile "$BOT_DIR" 2>>"$BOT_DIR/logs/startup.log" || seed_claude_profile "$BOT_DIR" || true

_session_command="$CLAUDE_CMD"
fi

# Startup may have waited on the boot lock and plugins since admission.
if [ -n "${_sb_restore_account:-}" ]; then
    [ "$_provider" != claude ] || plugin_verify_required "$_NATIVE_ADMISSION_PYTHON" "$_sb_restore_plugins" "$BOT_DIR" || exit 3
    native_admission start-bot recheck
    [ "$_NATIVE_ADMISSION_MODE" = restore ] || { echo "start-bot: restore approval unavailable" >&2; exit 7; }
fi
bot_session_spawn "$TMUX_SOCKET" "$TMUX_SESSION" "$_session_command"

# Spawn marker — its mtime is this bot's last session (re)start. fleet-pulse
# reads it to grace the Telegram bridge poller while it spins up, so a (re)start
# — including a fleet-wide restart — doesn't trip a spurious bridge_down alert.
# It holds this boot's ID (host_boot_id), which the next start compares, for
# equality only, to tell a start after a reboot (start_cause_take). Its time
# and its existence mean what they did; nothing else reads its content.
mkdir -p "$BOT_DIR/data" 2>/dev/null || true
printf '%s\n' "$(host_boot_id)" 2>/dev/null >"$BOT_DIR/data/.spawn" || true
# A new session's pane is not the last one's. keepalive's markers about the
# pane, data/.held (its box holds text), data/.unknown (keepalive cannot read it)
# and data/.menu (a menu waits on it), carry the epoch of the run they first saw,
# and a restart ends that run, so they go here; fleet-pulse would otherwise read
# a fresh one from before the restart as hours old (#997). data/.limit stays: a
# usage limit belongs to the account, and it outlives a restart.
rm -f "$BOT_DIR/data/.held" "$BOT_DIR/data/.unknown" "$BOT_DIR/data/.menu" 2>/dev/null || true
# One record per session started: why (taken at the top) and whether it
# continues the retained conversation or opens a fresh one.
emit_fleet_event "bot_session_started" "startup" \
    "{\"cause\":\"$_start_cause\",\"conversation\":\"$_native_mode\"}"

# Wait for initialization with observability. The readiness ceiling is
# RC_READY_TIMEOUT_S: composed from host.boot into bot.conf since #1573
# (derived max(90, mcp_timeout_ms // 1000 + 20) -- 200s at package defaults);
# the 90s literal below is only a fallback for an un-regenerated bot.conf
# that predates the key (F4). Polled every 0.5s — overridable; see
# documentation/environment-variables.md.
LOG="$BOT_DIR/logs/startup.log"
setup_log_dir "$LOG"
echo "$(ts_iso) SUBREAPER ${BOT_SUBREAPER_REPORT:-}" >> "$LOG"
if [ -n "$_cut_off" ]; then
    case "$_native_mode" in
        fresh) echo "$(ts_iso) CUT_OFF — the start before this one was cut off; this one begins a session and gives it its first input" >> "$LOG" ;;
        *) echo "$(ts_iso) CUT_OFF — the start before this one was cut off after something went in; this one continues that session, and its startup prompt may be missing" >> "$LOG" ;;
    esac
fi
_rc_timeout_s="${RC_READY_TIMEOUT_S:-90}"
# Coerce a non-numeric/empty override to the default: a bad value would crash
# start-bot under `set -u` ($(( abc * 2 )) → "abc: unbound variable"), crash-
# looping the bot. Fail safe to 90s.
case "$_rc_timeout_s" in ""|*[!0-9]*) _rc_timeout_s=90 ;; esac
_poll_start=$(date +%s)
if [ "$_provider" = codex ]; then
    # A long assignment can push the Codex status line out of an 80x24 pane.
    # Give the detached prompt room, then restore automatic sizing on attach.
    bot_tmux "$TMUX_SOCKET" resize-window -t "=$TMUX_SESSION:0" -x 156 -y 45 \; \
        set-window-option -u -t "=$TMUX_SESSION:0" window-size || \
        printf '%s Codex window sizing failed, retaining native delivery checks\n' "$(ts_iso)" >> "$LOG"
    while :; do
        if "$CLAUDLOBBY_CLI" --root "$CLAUDLOBBY_ROOT" _native-session confirm "$BOT_DIR" "$TMUX_SOCKET" "$TMUX_TMPDIR"; then
            printf '%s READY — non-channel bot, no poller to await\n' "$(ts_iso)" >> "$LOG"
            rm -f "$_starting" 2>/dev/null || true
            [ -x "$LIB_DIR/fleet-state-update.sh" ] && "$LIB_DIR/fleet-state-update.sh" "$BOT_NAME" "idle" || true
            printf '%s started\n' "$BOT_LABEL"
            exit 0
        else
            _confirm_rc=$?
        fi
        [ "$_confirm_rc" = 75 ] || exit 3
        if [ "$(( $(date +%s) - _poll_start ))" -ge "$_rc_timeout_s" ]; then
            printf '%s TIMEOUT — no verified Codex terminal\n' "$(ts_iso)" >> "$LOG"
            exit 3
        fi
        sleep 0.5
    done
fi
echo "$(ts_iso) POLL_START — waiting for Telegram poller readiness (bridge_state, ceiling ${_rc_timeout_s}s)" >> "$LOG"
# Resolve the token ONCE here, not inside every bridge_state poll below: the token
# is static .env config, so re-sourcing the .env chain each 0.5s iteration (up to
# ~180x on a cold start) is wasted I/O — costly when bots start in parallel on a
# few cores. Threaded into bridge_state so the loop only re-checks the changing
# part (the live poller pid) (#756).
_pretoken="$(resolve_bot_telegram_token "$BOT_DIR" 2>/dev/null || true)"
# Session scope for the readiness question (#1530). `bridge_state` alone answers
# "does this BOT have a live bridge", and on every restart that is TRUE of the
# OUTGOING session for several seconds after we start -- its poller is alive and
# still holds the slot. Measured: this gate logged `READY — Telegram poller up
# after 0s` at 19:38:02, the incoming poller deferred to that holder and exited
# at 19:38:05.731, the outgoing session then removed the pidfile it owned, and
# the bot ran with no bridge at all. The gate was satisfied on its FIRST poll,
# which is only possible when the thing it found predates us.
#
# The pane pid IS the claude pid: the pane runs `. .tmux-env; exec claude ...`,
# and exec replaces the shell in place rather than forking.
#
# NOT `claudlobby/_runtime_scripts/claude-session-pid.sh` (#1531), and the difference is load-bearing
# rather than stylistic. That door answers "which session am I running INSIDE?"
# by walking UP from the caller's own ancestry. start-bot.sh is the PARENT that
# just launched this session -- it is not inside it, so the walk would resolve
# to whatever launched start-bot. That is frequently ANOTHER bot's claude, since
# spin-up-bot.sh is routinely run from a manager's session, and the gate would
# then compare this bot's poller against the MANAGER's pid and read not_mine on
# every boot. Its `--from PID` does not rescue it either: the only pid worth
# starting from is the pane pid, and from there the walk returns that same pid
# immediately. Same words, different question -- resolve from the session we
# created, not from the ancestry we happen to sit in.
#
# Deliberately NOT a threshold on the elapsed time. `after 0s` is the symptom
# that exposed this, not the defect -- a race that resolved in 1.2s would read
# healthy again under any floor. The defect is asking about the SLOT when the
# question is about our own SESSION, so the fix is to ask the right question.
_session_pid="$(trap - ERR; bot_tmux "$TMUX_SOCKET" list-panes -t "$TMUX_SESSION" -F '#{pane_pid}' 2>/dev/null | head -1 | tr -cd '0-9')" || true
if [ -z "$_session_pid" ]; then
    # Unresolvable session pid must not TIMEOUT every boot -- that would trade a
    # false all-clear for a false alarm plus a 90s stall. Fall back to the
    # bot-scoped question, but SAY SO: a silent fallback to the weaker predicate
    # is exactly the failure being fixed, and this line is greppable.
    echo "$(ts_iso) SCOPE_UNRESOLVED — no pane pid for $TMUX_SESSION; readiness falls back to bot-scoped (may accept the outgoing session's poller)" >> "$LOG"
fi
# Assert ground truth, not a bring-up pane string: a grepped readiness line
# drifts across claude builds and silently stops matching, timing out on every
# healthy start and firing a false rc_timeout FLEET ALERT (#751). The Telegram
# poller writing a live bot.pid — proven by bridge_state == up — confirms Claude
# Code initialized far enough to spawn its MCP plugin, and is immune to string
# drift (the #710/#741 bridge-truth family). Bots with no channel (no_handle) or
# a declared tokenless canary have no poller to await: ready at once, no alert.
#
# The poll loop itself lives in lib-common.sh (wait_bridge_ready_state, #1573):
# its ceiling is wall-clock `date +%s`, not a probe count, so a slow probe under
# load shortens how many polls fit in ${_rc_timeout_s}s rather than silently
# stretching the ceiling itself (a "90s" wait once ran five minutes this way).
# It logs nothing and never exits — every line below and the exit on a crashed
# session are this script's own, exactly as they were when the loop was inline.
# trap - ERR as at the launch above, here and in the two reads of the bridge below: a
# bridge that is not there is an answer, recorded as such, and bash 3.2 would add a
# critical script_error.
if _bstate="$(trap - ERR; wait_bridge_ready_state "$BOT_DIR" "$_rc_timeout_s" "$_session_pid" "$_pretoken" "$TMUX_SESSION" "$TMUX_SOCKET")"; then
    _wait_rc=0
else
    _wait_rc=$?
fi
case "$_wait_rc" in
    0)
        _elapsed=$(( $(date +%s) - _poll_start ))
        case "$_bstate" in
            up) echo "$(ts_iso) READY — Telegram poller up after ${_elapsed}s" >> "$LOG" ;;
            no_handle) echo "$(ts_iso) READY — non-channel bot, no poller to await" >> "$LOG" ;;
            no_token) echo "$(ts_iso) READY — declared tokenless canary, no poller to await" >> "$LOG" ;;
        esac
        ;;
    2)
        # check_tmux_session failed inside the poll -- the session died mid-boot.
        # start-bot's decision to log + exit, same as when this check ran inline.
        # Elapsed computed here exactly as the two sibling branches do: how long
        # the session survived is the first thing a reader of this line wants.
        # The pre-extraction version printed a probe COUNT labelled as seconds,
        # so the figure was dropped rather than carried over; this is the real
        # wall-clock one.
        _elapsed=$(( $(date +%s) - _poll_start ))
        echo "$(ts_iso) CRASH — tmux session died during startup after ${_elapsed}s" >> "$LOG"
        exit 1
        ;;
    *)
        _elapsed=$(( $(date +%s) - _poll_start ))
        if [ "$_bstate" = "not_mine" ]; then
            # A live poller exists and belongs to another session -- the #1530 shape
            # run to its ceiling. Distinct from "no poller came up" because the
            # remedy differs: this one usually means the outgoing session never
            # released the slot, not that bring-up failed.
            echo "$(ts_iso) TIMEOUT — ${_elapsed}s elapsed (wall clock), a Telegram poller is up but owned by another session (not ours), proceeding anyway" >> "$LOG"
        elif [ "$_bstate" = first_use ] && _first_use="$(trap - ERR; first_use_note "$TMUX_SOCKET" "$TMUX_SESSION")"; then
            echo "$(ts_iso) $_first_use" >> "$LOG"
        else
            echo "$(ts_iso) TIMEOUT — ${_elapsed}s elapsed (wall clock), last bridge_state=${_bstate}, proceeding anyway" >> "$LOG"
        fi
        # Both TIMEOUT lines above are accurate and tell an operator nothing about
        # the one cause a restart cannot clear (#1358). When Claude Code has the
        # channel plugin in its host-global needs-auth cache it does not START the
        # poller and then fail -- it SKIPS SPAWNING it, so every instrument reads
        # "poller dead" and none reads "poller never attempted". That cost 35
        # minutes and four restarts by two operators here on 2026-08-25; another
        # fleet reports a rolling restart stalling on it on 2026-09-19 (their
        # report, relayed onto the issue, unverified on this host).
        #
        # The distinguishing fact is already on disk at this exact moment, so read
        # it and say so. A plain file read: no matching, no attribution, no causal
        # claim -- see mcp_auth_cache_note. Silence here is informative in its own
        # right, telling the operator this timeout is NOT that signature.
        _auth_cache_note="$(trap - ERR; mcp_auth_cache_note "$BOT_DIR" 2>/dev/null || true)"
        [ -z "$_auth_cache_note" ] || echo "$(ts_iso) $_auth_cache_note" >> "$LOG"
        # THREE states, because there are three answers and a boolean carries two.
        # A cache that could not be READ is not a cache that is CLEAR, and `false`
        # on the plane reads as measured -- this field is escalation input by the
        # check's own name, and nothing downstream can recover that it was a guess.
        # Undetermined rides as JSON null: boot-strand-sampler.sh's precedent, where
        # a count it cannot read is UNKNOWN and never a 0.
        case "$_auth_cache_note" in
            AUTH_CACHE_ARMED*)   _auth_cache_armed=true ;;
            AUTH_CACHE_UNKNOWN*) _auth_cache_armed=null ;;
            *)                   _auth_cache_armed=false ;;
        esac
        # Emit a fleet event so a genuine readiness regression reaches fleet-pulse's
        # escalation instead of just appending to a log. Now gated on bridge ground
        # truth, so this fires only when the poller really never came up — a true
        # positive worth paging, not the #751 string-drift false alarm. A fleet-wide
        # TIMEOUT must page: the #533 outage sat in every startup.log for a week with
        # nothing alerting. The event carries BOTH the last bridge state (#1573: the
        # wall-clock ceiling names what it last saw) and the auth-cache verdict
        # (#1358: the one cause a restart cannot clear).
        emit_fleet_event "rc_timeout" "startup" "{\"timeout_s\":${_rc_timeout_s},\"last_state\":\"${_bstate}\",\"auth_cache_armed\":${_auth_cache_armed}}"
        ;;
esac

# A fresh native session first resumes from the saved handoff, ahead of the
# authored startup below; exact continuation sends nothing here (#2696).
fresh_session_resume "$_native_mode" "$BOT_DIR" "$TMUX_SOCKET" "$TMUX_SESSION" "$LOG" "$_PANE_READY_TICKS_BOOT" \
    "$_native_session_id"

# No sleep here, and no readiness assumption either. The bridge-readiness wait
# above confirms the Telegram POLLER is up; it does not confirm the TUI has drawn
# an input box, and treating it as a proxy for that is what #860 was. Measured:
# the poller reports ready at 3-9s while a production-shaped bot renders its box
# at 10-19s (harness/boot-strand-sampler.sh t_glyph), so both sends below were
# routinely typed into a pane that could not receive them — and a tokenless bot,
# whose readiness gate short-circuits, injects earlier still.
#
# A fixed sleep remains the wrong instrument regardless: wasted CPU when the box
# is already up, too short when it is not, and costliest when 8 bots start in
# parallel on a 4-core machine. See documentation/runbooks/audit-cold-start-timing.md.
#
# The readiness wait is armed per call below, NOT exported. An export outlives
# the two sends it is meant for: bridge_bringup_verify further down reaches
# pane_send_verified through emit_failure_alert -> bot_tmux_send, targeting the
# MANAGER pane, and would inherit the whole cold-boot budget for an alert about
# this bot being unreachable. A one-shot assignment prefix is scoped to the single
# command and does not persist afterwards.

# Native continuation already restores the exact provider conversation. Only
# a fresh UUID receives authored startup; a resume never adds a model turn.
if [ "$_native_mode" = fresh ]; then
    startup_inject "$BOT_DIR" "$TMUX_SOCKET" "$TMUX_SESSION" "$LOG" "$_PANE_READY_TICKS_BOOT"
else
    printf '%s NATIVE RESUME — exact session, current composition; no startup/model restore injection\n' "$(ts_iso)" >> "$LOG"
fi

# The start's own input is in, so messages may follow.
rm -f "${_starting:-}" "${_cut_count:-}" 2>/dev/null || true

# Mark bot as idle in fleet-state — non-fatal if helper is missing or fails
[ -x "$LIB_DIR/fleet-state-update.sh" ] && "$LIB_DIR/fleet-state-update.sh" "$BOT_NAME" "idle" || true

# A start that could not read the bot's screen went on without its prompts (_startup_send). One FLEET ALERT says so
# (emit_failure_alert: a plane event, the manager pane, Telegram). It comes once messages may follow, so it delays none.
start_unread_alert "$BOT_DIR" || true

# Verify the Telegram inbound bridge actually spawned (Phase 3b/3c). The readiness
# wait above (poll 1) already blocked up to RC_READY_TIMEOUT_S on the SAME
# bridge_state==up predicate, so this verify does NOT re-wait — it runs a single
# check (timeout 0) to produce the verdict, drop/clear the durable .bridge-down
# marker, and escalate tmux-first. Its bridge_down alert is DISTINCT from poll 1's
# rc_timeout, not redundant (#756): different detection paths driving different
# responses — rc_timeout burst-pages via fleet-pulse (#533), bridge_down feeds
# keepalive's heal ladder. Both are intentional. Done AFTER the bot is dispatch-
# ready (resumed + prompted + marked idle) so it never delays the bridge-
# INDEPENDENT tmux-dispatch path. start-bot does NOT bounce — keepalive owns the
# heal ladder (Fork F1=b). No second wait for the poller here: a slow host raises
# poll 1's RC_READY_TIMEOUT_S (which owns that wait), and this verify checks it
# once (0). The one wait it can add is for this session's channel log and Claude
# Code's decision in it (CHANNEL_DECISION_WAIT_S, #2423). The log can come after
# the poller, and the decision follows the server's connect by a fraction of a
# second; a session whose log never comes takes the whole wait.
_bridge_out="$(trap - ERR; bridge_bringup_verify "$BOT_DIR" "$(dirname "$BOT_DIR")" 0 "$_session_pid")"
# The channel verdicts carry their detail after a tab (#2423).
IFS=$'\t' read -r _bridge_verdict _bridge_detail <<<"$_bridge_out"
case "$_bridge_verdict" in
    ready)     echo "$(ts_iso) BRIDGE_READY — Telegram poller up" >> "$LOG" ;;
    refused)   # bridge_bringup_verify has alerted
        echo "$(ts_iso) BRIDGE_REFUSED — Telegram poller up, but Claude Code refused the channel at connect (\"$_bridge_detail\"); inbound is dark, and a restart on the same login comes up refused again" >> "$LOG" ;;
    unknown:channel)
        echo "$(ts_iso) BRIDGE_UNVERIFIED — Telegram poller up, but the channel decision could not be read ($_bridge_detail); not ready: Claude Code records it only in the plugin MCP log, and an unread decision is never taken as registered" >> "$LOG" ;;
    expected:no_token) echo "$(ts_iso) BRIDGE_SKIP — no token by design (EXPECT_NO_TOKEN); canary/throwaway, no alert" >> "$LOG" ;;
    missing:no_token) # keepalive never restarts a bot for this: no restart brings a token
        echo "$(ts_iso) BRIDGE_MISSING no_token — escalated tmux-first; keepalive CANNOT heal this one: start-bot.sh found no Telegram token for this bot; set it in the bot's own .env file, then stop and start the bot" >> "$LOG" ;;
    missing:*)
        # keepalive restarts a bot for a missing poller only where bridge_heal
        # is on, which it reads from bot.conf and never from a .env file, and
        # only once no other session's poller is up (#1613). And a window at a
        # first-use screen of Claude's comes back to it at a restart.
        _bridge_heal="$(bot_conf_get "$BOT_DIR" OBSERVABILITY_BRIDGE_HEAL 0)"
        if [ -n "${_first_use:-}" ]; then
            _bridge_remedy="keepalive CANNOT heal this one: see the FIRST_USE line above"
        elif [ "$_bridge_verdict:$_bridge_heal" = missing:not_mine:1 ]; then
            _bridge_remedy="keepalive does NOT heal this one yet: another session holds the poller, and keepalive restarts this bot once that one exits"
        elif [ "$_bridge_verdict" = missing:not_mine ]; then
            _bridge_remedy="keepalive does NOT heal this one: bridge_heal is off, so inbound stays dark until the session that holds the poller exits and this bot is restarted"
        elif [ "$_bridge_heal" = 1 ]; then
            _bridge_remedy="keepalive owns heal"
        else
            _bridge_remedy="keepalive does NOT heal this one: bridge_heal is off, so inbound stays dark until a restart"
        fi
        # With the host-global MCP auth cache armed no restart helps: it re-reads
        # the SAME cache and the poller is skipped again, so the ladder cannot
        # converge -- the restart-immunity in #1358. An
        # operator reading this line during a stall is being pointed at the one
        # remedy that provably cannot work, which is worse than saying nothing.
        #
        # Reuses the verdict already taken on the TIMEOUT path rather than
        # re-reading the file: one read per boot, and unset (a bridge that went
        # missing without a TIMEOUT) correctly means "not established", so the
        # unqualified line stands.
        case "${_auth_cache_armed:-false}" in
            true)
                echo "$(ts_iso) BRIDGE_MISSING ${_bridge_verdict#missing:} — escalated tmux-first; keepalive CANNOT heal this one: see the AUTH_CACHE_ARMED line above" >> "$LOG"
                ;;
            null)
                # Undetermined is not clear. Promising the restart remedy here
                # would be the same over-claim as auth_cache_armed:false, on the
                # line an operator reads mid-stall.
                echo "$(ts_iso) BRIDGE_MISSING ${_bridge_verdict#missing:} — escalated tmux-first; $_bridge_remedy. No restart helps if the auth cache is armed, which could NOT be determined: see the AUTH_CACHE_UNKNOWN line above" >> "$LOG"
                ;;
            *)
                echo "$(ts_iso) BRIDGE_MISSING ${_bridge_verdict#missing:} — escalated tmux-first; $_bridge_remedy" >> "$LOG"
                ;;
        esac
        ;;
    unknown)   echo "$(ts_iso) BRIDGE_UNKNOWN — ownership unprovable; not actionable" >> "$LOG" ;;
    no_handle) : ;; # not a channel bot — nothing to verify
esac

# A required-plugin update that failed in Step 2 reaches the manager the way
# a failed update in the daily reload does: one FLEET ALERT for this start
# (emit_failure_alert: a plane event, the manager pane and Telegram) naming
# each update that failed, and a line in the log, as the reload writes its
# own. Raised once the bot is dispatch-ready, as the bridge verify above is,
# so its sends never delay the session.
if [ -n "$_plugin_failures" ]; then
    _plugin_reason="${BOT_DIR##*/} start: $_plugin_failures; the session started on the plugins as installed"
    printf '%s plugin_update_failed: %s\n' "$(ts_iso)" "$_plugin_reason" >> "$LOG"
    emit_failure_alert "$(dirname "$BOT_DIR")" "plugin_update_failed" "$_plugin_reason" "${BOT_DIR##*/}" || true
fi

echo "$BOT_LABEL started"
