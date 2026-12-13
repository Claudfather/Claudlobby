#!/bin/bash
# vault-sync.sh — the SCHEDULED door that syncs the vault and records what
# happened (#1721, wave 2 of the vault-resilience program).
#
# WHY THIS EXISTS. Claudron's sync fires only at session boundaries, under a
# 2-second hook budget, and reports to a log file inside the vault it is
# failing to sync. When a live host wedged, every sync refused for twelve days
# and printed success-shaped output; nothing scheduled ever looked. The sibling
# fixes stop the wedge happening. This is the job that NOTICES one.
#
# WHAT IT IS NOT. It never resolves a conflict, aborts a rebase or expires a
# lock: Claudron's `sync` does those or refuses them. This job runs the door
# and REPORTS -- which is the whole gap, because the refusals were always there
# and nothing read them.
#
# DISCOVERY IS A READ, NOT A DECLARATION. The vault a fleet uses is already
# composed into every bot.conf as CLAUDRON_VAULT_PATH; this
# walks what exists rather than adding a host-level field to keep in step. A
# second copy of that fact is how the two drift.
#
# DORMANT BY DEFAULT (`enroll: false`, compose-time -- #1385 composes NO unit
# at all). Armed, it COMMITS AND PUSHES on every host it runs on, which is the
# "mutates operator source" category the defaults rule reserves for opt-in.
# One knob arms it, in that host's own system.yaml:
#     host: { jobs: { vault-sync: { enroll: true } } }
# then have the operator apply it:
#     claudlobby --root <data-root> host update apply FULL_COMMIT_SHA
set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLANE_EMIT_CLASS=background   # nothing reads its plane record's result: its socket deadline (#1693, claudlobby/_runtime_scripts/plane-emit.sh)
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"
install_error_trap ""

CLAUDLOBBY_ROOT="${CLAUDLOBBY_ROOT:-$(cd "$LIB_DIR/.." && pwd)}"
LOG="${CLAUDLOBBY_ROOT}/state/vault-sync.log"
STATE_DIR="${CLAUDLOBBY_ROOT}/state/vault-sync"
mkdir -p "$STATE_DIR" "$(dirname "$LOG")" 2>/dev/null || true

#: An honest budget for a SCHEDULED run. The hook's 2s is the hook's problem
#: and is exactly why a scheduled door is needed: a replay that cannot finish
#: in 2s is not a fault, it is a big pull.
SYNC_TIMEOUT_S="${VAULT_SYNC_TIMEOUT_S:-300}"

#: `claudron sync --check` is Claudron's health verdict and it may not exist on
#: the installed engine yet. Its ABSENCE is recorded as `unknown` -- never as a
#: state this job invented. Unreachable is not empty, and a fabricated "clean"
#: is the exact success-shaped output this program exists to end.
STATE_UNKNOWN="unknown"

_log() { printf '%s %s\n' "$(ts_iso)" "$*" >>"$LOG" 2>/dev/null || true; }

# ---------------------------------------------------------------------------
# Discovery: every vault any bot on this host is wired to.
# ---------------------------------------------------------------------------
# Read in a SUBSHELL per bot.conf: these files are shell, and sourcing them in
# this process would import a fleet's whole env (and its `set -e` posture) into
# a host-wide sweep. The subshell also means one malformed conf cannot take the
# job down for every other vault.
discover_vaults() {
    local bots_dir bot_dir conf path
    while IFS= read -r bots_dir; do
        for bot_dir in "$bots_dir"/*/; do
            conf="$bot_dir/bot.conf"
            [ -f "$conf" ] || continue
            path="$( . "$conf" >/dev/null 2>&1; printf '%s' "${CLAUDRON_VAULT_PATH:-}" )" || continue
            [ -n "$path" ] || continue
            [ -d "$path" ] || continue
            # realpath so two fleets pointing at one vault by different spellings
            # are ONE subject on the plane rather than two half-populated ones.
            (cd "$path" 2>/dev/null && pwd -P) || true
        done
    done < <(host_fleet_bots_dirs) | sort -u
}

# ---------------------------------------------------------------------------
# One vault.
# ---------------------------------------------------------------------------
# The envelope is parsed as JSON, never grepped: #142 is about this door's text
# being success-shaped, so reading the text would inherit the bug it reports.
_envelope_field() {   # <json> <dotted-key> <default>
    printf '%s' "$1" | python3 -S -E -c '
import json,sys
raw=sys.stdin.read()
key=sys.argv[1]; default=sys.argv[2]
try:
    d=json.loads(raw)
except Exception:
    print(default); raise SystemExit(0)
cur=d
for part in key.split("."):
    if isinstance(cur,dict) and part in cur:
        cur=cur[part]
    else:
        print(default); raise SystemExit(0)
if isinstance(cur,bool): print("true" if cur else "false")
elif cur is None: print(default)
else: print(cur)
' "$2" "$3" 2>/dev/null || printf '%s' "$3"
}

_sample() {   # <alias> <metric> <json-value>
    printf '{"event_type":"metric_sample","emitter":"vault-sync","fleet":"_host","payload":{"subject_kind":"vault","subject":"%s","metric":"%s","value":%s}}' \
        "$(json_escape "$1")" "$2" "$3"
}

sync_one_vault() {
    local vault="$1" alias samples="" state="$STATE_UNKNOWN" ok=0 detail=""
    alias="vault:$(basename "$vault")"

    # Both calls NAME the vault (--vault), never find it by walk-up (#1993).
    # The job already holds the path, read from bot.conf. Since Claudron 0.5.2
    # walk-up binds a vault only once its .claudron-vault identity file is
    # committed, so between a CLI upgrade and the migration that writes it the
    # walk-up form failed with rc 3 and no envelope, and paged every run.
    #
    # 1. The health verdict, when the engine has one. rc 2 is argparse's usage
    #    error (the CLI contract), i.e. an engine that predates the flag --
    #    recorded as unknown and NOT treated as a failing vault.
    local chk_out chk_rc=0
    chk_out="$(cd "$vault" && claudron sync --check --json --vault "$vault" 2>/dev/null)" || chk_rc=$?
    if [ "$chk_rc" -eq 0 ] && [ -n "$chk_out" ]; then
        state="$(_envelope_field "$chk_out" "data.state" "$STATE_UNKNOWN")"
    elif [ "$chk_rc" -eq 2 ]; then
        _log "$alias: engine has no 'sync --check' -- state unknown (expected until the health door ships)"
    else
        _log "$alias: 'sync --check' failed rc=$chk_rc -- state unknown"
    fi

    # 2. The sync itself. Runs whatever --check said, including unknown: the
    #    verdict is a report, never a gate.
    local out rc=0
    out="$(cd "$vault" && claudron sync --json --timeout "$SYNC_TIMEOUT_S" --vault "$vault" 2>/dev/null)" || rc=$?
    if [ -n "$out" ]; then
        detail="$(_envelope_field "$out" "data.detail" "")"
        [ -n "$detail" ] || detail="$(_envelope_field "$out" "error" "")"
        # ok needs BOTH rc 0 and the envelope's ok. Before Claudron 0.5.3 a
        # refused sync printed "ok": true while exiting 1 with its reason in
        # data.detail (#1970, Claudron #142), and this job logged every refusal
        # as a success. The exit code is Claudron's own failure signal on every
        # engine version, so it is never skipped.
        if [ "$rc" -eq 0 ] \
            && [ "$(_envelope_field "$out" "ok" "false")" = "true" ]; then
            ok=1
        fi
    else
        detail="claudron sync produced no envelope (rc=$rc)"
    fi

    # 3. What a successful sync said beyond ok. In current Claudron releases a
    #    sync that succeeded can leave changes uncommitted (left_behind_count) or
    #    have a commit that did not take (commit_error), both with ok true and
    #    exit 0, because neither is in data.detail. That reads as a WARNING:
    #    neither OK nor the failure path. ok and the alert are left unchanged,
    #    because whether a warning pages is for #1741 and #2268. Only counts
    #    reach the log, never a file name: left_behind lists files, and
    #    commit_error names the files it could not commit, as git's message in
    #    it can (#3308).
    local result=failed warning=""
    if [ "$ok" = "1" ]; then
        result=ok
        local parts="" lb_count="" commit_err="" not_committed=""
        lb_count="$(_envelope_field "$out" "data.left_behind_count" "")"
        case "$lb_count" in
            ''|*[!0-9]*) ;;
            *)
                if [ "$lb_count" -gt 0 ]; then
                    parts="$lb_count file(s) left behind, not committed"
                fi
                ;;
        esac
        commit_err="$(_envelope_field "$out" "data.commit_error" "")"
        if [ -n "$commit_err" ]; then
            # None of its text is logged, only the count it states: the engine
            # writes "; N staged file(s) ..." or "; N opted-in file(s) ...".
            commit_err="${commit_err%%$'\n'*}"
            not_committed="$(printf '%s\n' "$commit_err" \
                | sed -nE 's/^.*; ([0-9]+) (staged|opted-in) file\(s\) .*$/\1/p')"
            case "$not_committed" in
                ''|*[!0-9]*) not_committed="" ;;
            esac
            parts="${parts:+$parts; }commit failed${not_committed:+, $not_committed file(s) not committed}"
        fi
        if [ -n "$parts" ]; then
            warning="$parts; see 'claudron sync --check --vault $vault'"
            result=warning
        fi
    fi

    # 4. What the log line, the vault_sync event and the alert say of the run.
    #    The engine's own text (data.detail, else error) can name files, as a
    #    refusal over a conflict does, so a failed run
    #    gives its exit code instead. The operator reads that text by running
    #    the same sync by hand, 'claudron sync --vault <path>', because
    #    'claudron sync --check' reports the clone's state, not why a sync
    #    failed. A warning run says its counts and nothing more. An ok run
    #    keeps the engine's detail ("up to date").
    local said="$detail"
    case "$result" in
        warning) said="" ;;
        failed) [ -z "$out" ] || said="claudron sync failed (rc=$rc)" ;;
    esac

    samples="$(_sample "$alias" "vault.sync_ok" "$ok")"
    samples="$samples,$(_sample "$alias" "vault.sync_result" "\"$result\"")"
    samples="$samples,$(_sample "$alias" "vault.state" "\"$(json_escape "$state")\"")"
    # The counts come from the --check output (taken before the sync)
    # because the run result never carries them (#3308).
    local f
    if [ "$chk_rc" -eq 0 ] && [ -n "$chk_out" ]; then
        for f in ahead behind uncommitted; do
            local v; v="$(_envelope_field "$chk_out" "data.$f" "")"
            case "$v" in ''|*[!0-9]*) ;; *) samples="$samples,$(_sample "$alias" "vault.$f" "$v")" ;; esac
        done
    fi
    printf '{"events":[%s]}' "$samples" | plane_emit_events vault-sync \
        || _log "$alias: samples NOT recorded (the sync itself is unaffected)"

    _log "$alias: ok=$ok result=$result state=$state ${warning:+warning=$warning }${said:+detail=$said}"
    _alert_on_state_change "$vault" "$alias" "$ok" "$state" "$said"
}

# ---------------------------------------------------------------------------
# Alerting: debounced on STATE CHANGE, deliberately not on a clock.
# ---------------------------------------------------------------------------
# A wedged vault is wedged until somebody fixes it -- it is not a burst. Paging
# every 15 minutes about a condition that is still true is how an operator
# learns to mute the channel, and then the one that matters is muted too. So
# the arm is the TRANSITION, and it clears itself when the state moves back.
_alert_on_state_change() {
    local vault="$1" alias="$2" ok="$3" state="$4" detail="$5"
    local marker="$STATE_DIR/$(printf '%s' "$alias" | tr -c 'A-Za-z0-9._-' '_').last"
    local now prev=""
    now="$([ "$ok" = "1" ] && printf 'ok' || printf 'bad:%s' "$state")"
    [ -f "$marker" ] && prev="$(cat "$marker" 2>/dev/null || true)"
    [ "$now" = "$prev" ] && return 0      # unchanged: say nothing

    # resolve_bots_dir, NOT `host_fleet_bots_dirs | head -1`: taking the first
    # entry is the #1517 defect exactly -- a lexical pick means the recipient is
    # whichever fleet directory sorts first, a reader nobody chose that a newly
    # added directory moves silently, and whose loss is undetectable (alerts
    # stopping looks identical to alerts not firing). The shared resolver plus
    # _emit_fleet_signal's declared-wins logic (CLAUDLOBBY_ALERT_MANAGER) is the
    # host-scoped answer, and it says out loud when it had to discover one.
    local bots_dir; bots_dir="$(resolve_bots_dir "${FLEET:-}" 2>/dev/null || true)"
    if [ "$ok" = "1" ]; then
        # Recovery is worth exactly one line, and only when something was wrong.
        case "$prev" in
            bad:*) emit_fleet_notice "$bots_dir" "vault_sync_recovered" \
                     "vault sync recovered for $alias (was ${prev#bad:})" || true ;;
        esac
    else
        # Emitted DIRECTLY rather than through emit_fleet_event, and the reason
        # is the SUBJECT, not silence. An earlier version of this comment said
        # that door "would disclose and record nothing" for a fleet-less host
        # job -- REFUTED in review, and by lib-common.sh's own third branch
        # (`_fleet="_host"; _kind=host`, commented "never silence"), which
        # anchors exactly this case on the hostname. It records fine.
        # What it cannot do is say WHICH VAULT: anchored on the host, the vault
        # would survive only inside the free-text reason, so every vault on a
        # host would land on one subject. `vault` is a first-class system
        # subject kind, so emitting directly makes the row's subject the thing
        # the row is about -- and the alert below still records its own
        # host-anchored rows through that door, delivery failures included.
        printf '{"events":[{"event_type":"system","emitter":"vault-sync","fleet":"_host","payload":{"event":"vault_sync","subject_kind":"vault","subject":"%s","data":{"state":"%s","detail":"%s","ok":false}}}]}' \
            "$(json_escape "$alias")" "$(json_escape "$state")" "$(json_escape "$detail")" \
            | plane_emit_events vault-sync \
            || _log "$alias: the vault_sync event was NOT recorded"
        emit_failure_alert "$bots_dir" "vault_sync_failed" \
            "vault sync FAILED for $alias (state=$state): ${detail:-no detail} -- run 'claudron sync --check --vault $vault'; this job never resolves a conflict" || true
    fi
    printf '%s' "$now" > "$marker" 2>/dev/null || true
}

# ---------------------------------------------------------------------------
main() {
    if ! command -v claudron >/dev/null 2>&1; then
        _log "claudron CLI not on PATH -- nothing to sync (the job is a no-op, not a failure)"
        exit 0
    fi
    local found=0 v
    while IFS= read -r v; do
        [ -n "$v" ] || continue
        found=$((found + 1))
        sync_one_vault "$v"
    done < <(discover_vaults)
    if [ "$found" -eq 0 ]; then
        # Said out loud: a host whose bots declare no vault is a legitimate
        # state, and a silent zero reads exactly like a broken walk.
        _log "no vault discovered from any bot.conf on this host -- nothing to do"
    fi
}

main "$@"
