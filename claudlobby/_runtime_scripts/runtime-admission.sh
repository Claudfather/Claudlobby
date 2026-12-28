# Private startup/watchdog boundary. Source after lib-common and bot.conf.
# Git decisions live in the copied stdlib launcher.
# stop/diagnostic doors and per-tool hooks do not source this adapter.
native_admission() {
    local operation="${1:?native_admission requires an operation}"
    case "${CLAUDLOBBY_ROOT:-}:${BOT_DIR:-}:${CLAUDLOBBY_CLI:-}:${LIB_DIR:-}" in
        /*:/*:/*:/*) ;;
        *) echo "native admission: explicit root, bot, CLI and native paths required" >&2; return 7 ;;
    esac
    _NATIVE_ADMISSION_SUBSHELL="$BASH_SUBSHELL"
    if [ -z "${CLAUDLOBBY_INSTALLATION:-}" ] || [ "${CLAUDLOBBY_RELEASE_ID+x}" = x ] \
            || [ "${CLAUDLOBBY_ARTIFACT_ID+x}" = x ]; then
        echo "native admission: managed Git installation identity required" >&2
        return 7
    fi
    if [ ! -x "$CLAUDLOBBY_CLI" ]; then
        echo "native admission: stable installation CLI unavailable" >&2
        return 7
    fi
    # A second check before spawn uses the original lock without reopening it.
    if [ "${2:-}" != recheck ]; then
        exec 9<"$CLAUDLOBBY_ROOT/state/runtime-use.lock" || return 7
    fi
    local git_rc
    # During restore only, the launcher returns the approved checkout allowlist.
    if _NATIVE_ADMISSION_MCP=$(
        trap - ERR
        export CLAUDE_CONFIG_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
        exec "$CLAUDLOBBY_CLI" --root "$CLAUDLOBBY_ROOT" _native-shell acquire \
            9 "$$" "$operation" "$BOT_DIR" "${BOT_SERVICE:-}" "${FLEET_NAME:-}" "$LIB_DIR"
    ); then
        if [ "${2:-}" = recheck ]; then return 0; fi
    else
        git_rc=$?
        if [ "${2:-}" != recheck ]; then exec 9<&-; fi
        return "$git_rc"
    fi
    # That one start has compared this installation with the launcher's own and
    # checked this Python, so no second start asks for its path (#907).
    _NATIVE_ADMISSION_PYTHON="$CLAUDLOBBY_INSTALLATION/env/bin/python"
    trap 'native_admission_cleanup; _lc_cleanup' EXIT
    return 0
}

native_admission_cleanup() {
    [ "$BASH_SUBSHELL" = "$_NATIVE_ADMISSION_SUBSHELL" ] || return 0
    # Unlock the open description itself: a child may still hold a copy of it.
    "$_NATIVE_ADMISSION_PYTHON" -I -S -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_UN)' || \
        echo "native admission: lock cleanup failed; runtime exclusion may remain held" >&2
    exec 9<&-
}
