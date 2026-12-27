#!/bin/bash
# Private context validation for native adapters. Source only; Bash builtins
# keep resident launchers independent of Python imports and host PATH probes.

_claudlobby_require_root() {
    case "${CLAUDLOBBY_ROOT:-}" in
        /*) return 0 ;;
    esac
    printf 'claudlobby: CLAUDLOBBY_ROOT must be an explicit absolute data directory (got %s)\n' \
        "${CLAUDLOBBY_ROOT:-<unset>}" >&2
    return 127
}

_claudlobby_require_cli() {
    case "${CLAUDLOBBY_CLI:-}" in
        /*)
            if [ -f "$CLAUDLOBBY_CLI" ] && [ -x "$CLAUDLOBBY_CLI" ]; then
                return 0
            fi
            ;;
    esac
    printf 'claudlobby: CLAUDLOBBY_CLI must name the composed absolute executable (got %s); check the installed runtime\n' \
        "${CLAUDLOBBY_CLI:-<unset>}" >&2
    return 127
}

# These markers route an already admitted Python call back into its native
# implementation. They never replace public admission or native-unit proof.
_claudlobby_runtime_bound() {
    [ -n "${CLAUDLOBBY_INSTALLATION:-}" ]
}

_claudlobby_require_native() {
    _claudlobby_require_root || return 2
    _claudlobby_require_cli || return 2
    if [ ! -d "$CLAUDLOBBY_ROOT" ] || [ "$1" != "${CLAUDLOBBY_NATIVE_DIR:-}" ]; then
        printf 'claudlobby: native implementation differs from its explicit runtime context\n' >&2
        return 2
    fi
    case "${CLAUDLOBBY_NATIVE_DIR:-}" in /*) ;; *) return 2 ;; esac
    case "${CLAUDLOBBY_INSTALLATION:-}" in /*) ;; *) return 2 ;; esac
    [ "${CLAUDLOBBY_RELEASE_ID+x}" != x ] && [ "${CLAUDLOBBY_ARTIFACT_ID+x}" != x ] || return 2
}

_claudlobby_parse_runtime_scope() {
    local mode="$1" owner="$2" option value declares_shape
    shift 2
    _claudlobby_require_native "$owner" || return $?
    _CL_RUNTIME_FLEET="" _CL_RUNTIME_FLEET_ROOT="" _CL_RUNTIME_BOTS_DIR="" _CL_RUNTIME_DRY_RUN=0
    _CL_RUNTIME_PLUGINS=() _CL_RUNTIME_BOTS=() _CL_RUNTIME_DECLARES=()
    case "${1:-}" in
        --admitted-runtime)
            [ "${CLAUDLOBBY_NATIVE_ADMITTED:-}" = 1 ] && _claudlobby_runtime_bound || {
                printf 'claudlobby: admitted runtime recursion context is missing\n' >&2; return 2;
            }
            shift ;;
        *) printf 'claudlobby: admitted runtime argument is required\n' >&2; return 2 ;;
    esac
    while [ "$#" -gt 0 ]; do
        option="$1"
        if [ "$mode:$option" = siblings:--dry-run ]; then
            [ "$_CL_RUNTIME_DRY_RUN" -eq 0 ] || return 2
            _CL_RUNTIME_DRY_RUN=1
            shift
            continue
        fi
        case "$mode:$option" in
            reload:--fleet|reload:--bots-dir|reload:--plugin|reload:--bot|credentials:--fleet|credentials:--fleet-root|credentials:--bots-dir|credentials:--bot|credentials:--declares) ;;
            *) printf 'claudlobby: unsupported admitted runtime option\n' >&2; return 2 ;;
        esac
        [ "$#" -ge 2 ] || { printf 'claudlobby: runtime option has no value\n' >&2; return 2; }
        value="$2"
        case "$option" in
            --fleet) [ -z "$_CL_RUNTIME_FLEET" ] || return 2; _CL_RUNTIME_FLEET="$value" ;;
            --fleet-root) [ -z "$_CL_RUNTIME_FLEET_ROOT" ] || return 2; _CL_RUNTIME_FLEET_ROOT="$value" ;;
            --bots-dir) [ -z "$_CL_RUNTIME_BOTS_DIR" ] || return 2; _CL_RUNTIME_BOTS_DIR="$value" ;;
            --plugin) _CL_RUNTIME_PLUGINS+=("$value") ;;
            --bot)
                [[ "$value" =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] || return 2
                _CL_RUNTIME_BOTS+=("$value") ;;
            --declares)
                # VAR=SURFACE: a credential the activated fleet declares, and the
                # surface declaring it: a library file (mcp/<name>,
                # integration/<name>), whose name may hold any text but a
                # control character, an org named in the git_credentials of a
                # bot (git_credentials/<org>, #2969), or the telegram.token_env
                # of a bot (telegram/<bot>). The probe only ever reads it as
                # data.
                declares_shape='^[A-Za-z_][A-Za-z0-9_]*=(mcp|integration|git_credentials|telegram)/[^[:cntrl:]]+$'
                [[ "$value" =~ $declares_shape ]] || return 2
                _CL_RUNTIME_DECLARES+=("$value") ;;
        esac
        shift 2
    done
    case "$mode" in
        reload|credentials)
            [ -n "$_CL_RUNTIME_FLEET" ] && [ "$_CL_RUNTIME_FLEET" = "${CLAUDLOBBY_FLEET:-}" ] || return 2
            case "$_CL_RUNTIME_BOTS_DIR" in /*) ;; *) return 2 ;; esac ;;
        runtime|siblings) return 0 ;;
        *) return 2 ;;
    esac
    if [ "$mode" = credentials ]; then
        case "$_CL_RUNTIME_FLEET_ROOT" in /*) ;; *) return 2 ;; esac
        [ "$_CL_RUNTIME_FLEET_ROOT" = "${FLEET_ROOT:-}" ] \
            && [ "$_CL_RUNTIME_BOTS_DIR" = "$_CL_RUNTIME_FLEET_ROOT/runtime/bots" ] \
            && [ -n "${_CL_RUNTIME_BOTS[0]:-}" ] || return 2
    fi
    return 0
}

_claudlobby_require_pulse_runtime() {
    if _claudlobby_runtime_bound \
            && [ "${CLAUDLOBBY_NATIVE_ADMITTED:-}" = 1 ] \
            && [ "${CLAUDLOBBY_PRIVATE_PULSE_RUNTIME:-}" = 1 ]; then
        _claudlobby_require_native "$1" || return $?
        [ -n "${2:-}" ] && [ "$2" = "${CLAUDLOBBY_FLEET:-}" ] || return 2
        return 0
    fi
    printf 'fleet-pulse: use claudlobby fleet pulse for the current runtime\n' >&2
    return 3
}

# Verify the one publication across exec, then compare its exact contents
# before effects without running another interpreter per member.
_claudlobby_sweep_current() {
    local LC_ALL=C file="$CLAUDLOBBY_ROOT/state/config.json" current=""
    # Read the entire snapshot in this shell. EOF is expected. A NUL is invalid.
    if [[ -f "$file" && ! -L "$file" && -r "$file" ]] &&
            ! IFS= read -r -d '' current < "$file" && [[ -n "$current" ]]; then
        if [[ -n "${_sweep_publication+x}" ]]; then
            [[ "$current" != "$_sweep_publication" ]] || return 0
        elif [[ "${CLAUDLOBBY_NATIVE_PYTHON:-}" = /* ]] &&
                printf '%s' "$current" | "$CLAUDLOBBY_NATIVE_PYTHON" -I -B -S -c '
import hashlib, json, os, sys
try:
    data = json.load(sys.stdin)
    generation = data.pop("fingerprint")
    raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    sys.exit(generation != os.environ["CLAUDLOBBY_SWEEP_GENERATION"] or
             generation != hashlib.sha256(raw).hexdigest())
except (AttributeError, KeyError, ValueError, TypeError):
    sys.exit(1)
'; then
            _sweep_publication="$current"
            return 0
        fi
    fi
    printf '%s\n' 'published supervision roster changed or disappeared' >&2
    exit 3
}

_claudlobby_sweep_scope() {
    local name
    _claudlobby_require_native "$1" || return $?
    if [[ ! "$2" || "$2" != "${CLAUDLOBBY_FLEET:-}" || "${FLEET_ROOT:-}" != /* ||
          ! "${CLAUDLOBBY_SWEEP_GENERATION:-}" =~ ^[0-9a-f]{64}$ ||
          -z "${CLAUDLOBBY_SWEEP_FIRST:-}" || -z "${CLAUDLOBBY_SWEEP_UNITS+x}" ||
          -z "${CLAUDLOBBY_SWEEP_BOTS:-}" ]]; then
        echo 'published supervision roster unavailable' >&2
        return 3
    fi
    unset _sweep_publication
    _claudlobby_sweep_current
    BOTS_DIR="$FLEET_ROOT/runtime/bots"
    _sweep_members="$CLAUDLOBBY_SWEEP_BOTS"
    if [ "$_sweep_members" = "-" ]; then
        echo "published supervision roster empty for $2; nothing to supervise" >&2
        exit 0
    fi
    _published_alert_members="$_sweep_members"
    sweep_dirs=()
    while IFS= read -r name; do
        if [[ ! "$name" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ || ! -f "$BOTS_DIR/$name/bot.conf" ]]; then
            echo 'invalid published supervision roster' >&2
            return 3
        fi
        sweep_dirs+=("$BOTS_DIR/$name/")
    done <<< "$_sweep_members"
}
