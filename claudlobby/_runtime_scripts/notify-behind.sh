#!/usr/bin/env bash
# notify-behind.sh — the source-currency nudge (notify-only, never pulls).
#
# Reports how far each framework checkout is behind, for EVERY repo the fleet
# runs on rather than claudlobby alone (#1009). Raises a FLEET NOTICE when
# behind; stays silent when current. Applying updates is update-siblings.sh's
# job — this script reports and nothing else, so a daily signal exists
# independently of the weekly apply window and keeps working on a host that
# never enrolled it.
#
# TWO DISTANCES, reported separately, because they answer different questions
# and #1009 is the case where conflating them loses the answer:
#
#   behind the newest TAG  — you are running an old release. Actionable by you:
#                            update-siblings.sh will fast-forward it.
#   release behind MAIN    — you are on the newest release, but fixes exist
#                            upstream that were never cut into one. NOT
#                            actionable by pulling; the fix is to cut a release.
#
# Tonight's incident is exactly the second shape and had no way to be said:
# Claudron sat at v0.4.0 — the newest tag, so "up to date" by any release test —
# while main carried 16 commits including a silent tag-corruption fix and a 95x
# status speedup. A tag-only check reads green; a main-only check demands
# pulling unreleased dev code onto a production fleet. Reporting both lets the
# operator choose, and names the release-cutting case out loud instead of
# leaving it to be inferred from a version number.
#
# Watched set: discover_framework_checkouts (lib-common.sh) — derived from what
# is installed, not a path list. See that helper for why.
#
# WHAT THE DATA ROOT COUNTS FROM (#2322, #2886): the source revision this host
# runs, never the root checkout's own HEAD. The code that runs is the managed
# Git installation's own checkout, which only the updater moves (host update
# apply); nothing runs from the data root's checkout and nothing pulls it, so
# its HEAD says only how old that checkout is. The root counts from the
# revision the Git runtime reports; a sibling still counts from its HEAD,
# which is what runs. A revision that cannot be read is said plainly
# (source_unknown), with no count in its place.
#
# A managed installation keeps its data in a plain folder, with no Git in it.
# Its code came from the source that its preparation record names, so that is
# what the root is compared with (prepared_checkout), in a scratch checkout: the
# installation's own is only read. Without that record there is nothing to
# compare the root with, and no organization to know its siblings by; the
# notice says so (source_unknown).
#
# Where such a computer is linked to the website, the website offers its updates,
# and only versions it knows itself. A command for a newer one would put the
# computer ahead of it, so the log says who offers them and no notice about the
# root goes out. The siblings are looked at as everywhere.
#
# Quiet-failure discipline: an offline host or a root with neither logs + exits 0,
# leaving a script_error breadcrumb on the plane — a missed nudge is
# low-urgency and must never become alert noise. One repo's failure never
# aborts the sweep.
#
# Notices are DEBOUNCED per (repo, event) via notify_currency, unlike the
# single-repo version this replaces. That mattered less when the only watched
# repo self-cleared on the next pull; it matters now, because source_release_gap
# is the normal state of an actively-developed sibling and clears only when a
# human cuts a release. Daily undebounced, that is ~365 Telegram posts a year
# on a condition nobody can resolve today — training operators to ignore FLEET
# NOTICE, which is the failure class #1009 is itself an instance of.
#
# Usage: notify-behind.sh [<fleet-name>]
#   The optional fleet name scopes signal routing; the composed host unit
#   passes none, and routing falls back across local/<fleet>/runtime/bots.

set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"
install_error_trap ""

FLEET="${1:-${CLAUDLOBBY_FLEET:-}}"
BOTS_DIR="$(resolve_bots_dir "$FLEET")"
LOG="${CLAUDLOBBY_ROOT}/state/notify-behind.log"
STATE_DIR="${CLAUDLOBBY_ROOT}/state/currency"
mkdir -p "$STATE_DIR" 2>/dev/null || true
setup_log_dir "$LOG"

log() { printf '%s %s\n' "$(ts_iso)" "$*" >> "$LOG"; }

# prepared_source
# The source this installation was prepared from: its address on one line, its
# ref on the next. git_update.py prepared_source is the rule; this reads the
# same record for a comparison only, and nothing is installed from it.
prepared_source() {
    python3 -I -S - "$CLAUDLOBBY_INSTALLATION" "$CLAUDLOBBY_ROOT" <<'PY'
import json
import os
import sys

installation, root = map(os.path.realpath, sys.argv[1:3])
try:
    with open(os.path.join(installation, "preparation.json"), encoding="utf-8") as stream:
        record = json.loads(stream.read(65537))
    remote, ref = record["remote"], record["ref"]
    if (record["complete"] is not True
            or os.path.realpath(record["installation"]) != installation
            or os.path.realpath(record["data_root"]) != root
            or any(not text or not text.isprintable() or text.startswith("-") for text in (remote, ref))):
        raise ValueError
except (OSError, ValueError, KeyError, TypeError, AttributeError):
    sys.exit(1)
print(remote, ref, sep="\n")
PY
}

# website_offers_updates
# Whether a website is linked to this computer: the newest owner grant is in
# force (OwnerAccess.current_grant in plane/owner_access.py). `host owner status`
# reads the same, but only from an operator shell, which a job is not. A link
# that cannot be read counts as one: a missed notice costs less than a wrong one.
website_offers_updates() {
    local rc=0
    python3 -I -S - "$CLAUDLOBBY_ROOT/state/plane/owner-access.db" <<'PY' || rc=$?
import os
import pathlib
import sqlite3
import sys

try:
    os.lstat(sys.argv[1])
except FileNotFoundError:
    sys.exit(3)  # never linked
try:
    grants = sqlite3.connect(pathlib.Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True, timeout=5)
    newest = grants.execute("SELECT active FROM grants ORDER BY revision DESC LIMIT 1").fetchone()
except sqlite3.Error:
    sys.exit(0)
sys.exit(0 if newest and newest[0] else 3)
PY
    [ "$rc" -ne 3 ]
}

# prepared_checkout <folder>
# Make a scratch checkout there to compare the installation with its source, and
# print the source's branch it is compared with: the prepared one, or the default
# branch when it was prepared from a commit or a tag. It borrows the
# installation's objects, so the fetch brings only what is new and writes only
# here. Exit 1: the record or the installation's checkout cannot be read. Exit 2: the source did not answer.
prepared_checkout() {
    local into="$1" code="$CLAUDLOBBY_INSTALLATION/src" source remote ref heads branch
    source=$(trap - ERR; prepared_source) && [ -d "$code/.git" ] || return 1
    remote=${source%%$'\n'*} ref=${source#*$'\n'}
    ref=${ref#refs/heads/}
    git init --quiet "$into" 2>>"$LOG" || return 1
    printf '%s\n' "$code/.git/objects" > "$into/.git/objects/info/alternates" || return 1
    git -C "$into" config remote.origin.url "$remote" || return 1
    [ "$linked" = 0 ] || return 0 # no comparison: the address alone finds the siblings
    # What it has already, so that the fetch does not bring the whole history.
    git -C "$into" update-ref refs/running "$(trap - ERR; git -C "$code" rev-parse --verify HEAD 2>/dev/null)" 2>>"$LOG" || return 1
    heads=$(trap - ERR; with_timeout 120 git -C "$into" ls-remote --symref origin HEAD "refs/heads/$ref" 2>>"$LOG") || return 2
    branch=$(printf '%s\n' "$heads" | awk -F'\t' -v want="refs/heads/$ref" '
        $2 == want { own = want }
        $2 == "HEAD" && sub(/^ref: /, "", $1) { usual = $1 }
        END { print own ? own : usual }')
    branch=${branch#refs/heads/}
    [ -n "$branch" ] || return 2
    # `tested` by a pattern: another source has no such branch, and that is no failure.
    git -C "$into" config --add remote.origin.fetch "+refs/heads/$branch:refs/remotes/origin/$branch"
    git -C "$into" config --add remote.origin.fetch "+refs/heads/tested*:refs/remotes/origin/tested*"
    printf '%s' "$branch"
}

host="$(hostname || echo unknown-host)"
source_root="$CLAUDLOBBY_ROOT"
prepared="" # the branch a plain data folder is compared with
unanswered=0
linked=0
if ! git -C "$CLAUDLOBBY_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
    if [ -z "${CLAUDLOBBY_INSTALLATION:-}" ]; then
        log "SKIP — $CLAUDLOBBY_ROOT is not a git checkout"
        exit 0
    fi
    name=$(basename "$CLAUDLOBBY_ROOT")
    if (trap - ERR; website_offers_updates 2>>"$LOG"); then
        linked=1
        log "[$name] the website offers this computer's updates — not compared here"
        for marker in source_behind source_release_gap source_unknown; do currency_clear "$name" "$marker"; done
    fi
    source_root="$_LC_TMPDIR/source/$name" # its last part is the name in every notice
    rc=0
    prepared=$(trap - ERR; prepared_checkout "$source_root") || rc=$?
    if [ "$rc" -eq 2 ]; then
        unanswered=1
    elif [ "$rc" -ne 0 ] && [ "$linked" = 1 ]; then
        log "[$name] SOURCE UNKNOWN (no usable preparation.json or src in $CLAUDLOBBY_INSTALLATION) — its siblings are not looked for"
        exit 0
    elif [ "$rc" -ne 0 ]; then
        notify_currency "$name" "source_unknown" "unprepared" \
            "$name on $host: the record of the source this installation came from, or its own checkout, cannot be read, so newer versions of it and of the tools beside it are not looked for — inspect claudlobby --root $CLAUDLOBBY_ROOT host update status"
        log "[$name] SOURCE UNKNOWN (no usable preparation.json or src in $CLAUDLOBBY_INSTALLATION) — nothing compared — ${_CURRENCY_OUTCOME:-suppressed}"
        exit 0
    fi
fi

WATCHED=()
while IFS= read -r _r; do
    [ -n "$_r" ] && WATCHED+=("$_r")
done < <(CLAUDLOBBY_ROOT="$source_root" discover_framework_checkouts)

log "WATCHING ${#WATCHED[@]} repo(s): ${WATCHED[*]}"
root_checkout=$(trap - ERR; git -C "$source_root" rev-parse --show-toplevel 2>/dev/null) || root_checkout="$source_root"

# currency_outcome_phrase
# Render the verdict notify_currency just recorded, for the audit log.
#
# THE DEFECT THIS EXISTS FOR: each of the three sites below used to write
# "notice raised" to the log BEFORE calling notify_currency, and never read its
# result. So the log could only ever say one thing, which made it useless as a
# check and worse than useless as evidence: with the fallback Telegram token
# dead (#552) the log recorded a run of correctly-escalated notices while the
# journal carried ALERT-DELIVERY-FAILED for every one of them. Two artifacts
# disagreeing, and the one a human audits was the one asserting nothing was
# wrong. A log line that can only ever say one thing is not a check.
#
# Three outcomes, kept distinct. `suppressed` is not a failure — the debounce
# working as designed — but it is also not a notice, so folding it into either
# neighbour restates the original lie in a quieter register.
currency_outcome_phrase() {
    case "${_CURRENCY_OUTCOME:-suppressed}" in
        delivered)
            printf 'notice DELIVERED' ;;
        undelivered)
            printf 'notice RAISED BUT NOT DELIVERED (channel rejected it; see the ALERT-DELIVERY-FAILED journal line and the alert_delivery_failed ledger row)' ;;
        *)
            printf 'notice SUPPRESSED (debounced, already notified — nothing sent)' ;;
    esac
}

# running_revision
# One line naming the source revision this host runs, `running <revision>`,
# or `unknown <reason>` with the reason naming the read and how it failed.
# The read is the Git runtime's own report (#2886). Its committed reads carry
# data.source_revision, the revision the committed configuration was rendered
# from, and they refuse unless it is the HEAD of the managed installation's
# checkout, the code that runs. `config diff` with no fingerprint is such a
# read that needs neither a bot nor a fleet, and a host job has neither:
# `bot status` needs a bot, `context show` a fleet once a host has two,
# `host doctor` loads every fleet's context and env tiers first, and
# `host update status` prints the update record rather than what runs. It
# costs one CLI start and a read of the committed outputs, once a day. The
# composed CLI goes through its launcher, so an update in progress refuses the
# read (the launcher's own line is the reason) rather than letting it answer
# from a checkout the updater is moving.
#
# No sealed-release reader remains: since ec7cea59 no host runs this script
# from a sealed release (generated units, bot starts and operational reads all
# refuse without a managed Git installation), and host activate is gone.
running_revision() {
    # shellcheck source=cli-context.sh
    . "$LIB_DIR/cli-context.sh"
    local json err rc=0
    json=$(safe_mktemp) && err=$(safe_mktemp) \
        || { echo "unknown no scratch file for its read, claudlobby config diff"; return 0; }
    # The read refusing is an answer, not a script error: no ERR breadcrumb.
    ( trap - ERR; set +e
      _claudlobby_require_root && _claudlobby_require_cli || exit 127
      with_timeout 120 "$CLAUDLOBBY_CLI" --root "$CLAUDLOBBY_ROOT" --json config diff ) >"$json" 2>"$err" || rc=$?
    cat "$err" >> "$LOG" 2>/dev/null || true
    python3 -I -S - "$json" "$err" "$rc" <<'PY' || echo "unknown its reader did not run"
import json
import re
import sys

out, err, rc = sys.argv[1], sys.argv[2], int(sys.argv[3])
READ = "claudlobby config diff"


def last_line(path):
    try:
        with open(path, errors="replace") as stream:
            lines = [line.strip() for line in stream.read(65536).splitlines() if line.strip()]
    except OSError:
        return ""
    return lines[-1][:200] if lines else ""


def answer():
    if rc == 124:
        return f"unknown {READ} did not answer within 120 s"
    try:
        with open(out, encoding="utf-8") as stream:
            result = json.loads(stream.read(16 << 20) or "null")
    except (OSError, ValueError):
        result = None
    if not isinstance(result, dict) and rc == 127:
        return f"unknown {READ} did not run: {last_line(err) or 'no composed CLI'}"
    if not isinstance(result, dict):
        return f"unknown {READ} printed no result (exit {rc}): {last_line(err) or 'no output'}"
    if result.get("ok") is not True:
        error = result.get("error") if isinstance(result.get("error"), dict) else {}
        return (f"unknown {READ} refused (exit {rc}): {error.get('code', 'no code')}: "
                f"{error.get('message', 'no message')}")
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    revision = data.get("source_revision")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
        return f"unknown {READ} answered with no source revision"
    return f"running {revision}"


try:
    line = answer()
except Exception as exc:
    line = f"unknown its reader failed: {type(exc).__name__}"
print(" ".join(line.split()))
PY
    rm -f "$json" "$err"
}

# own_source <repo>
# Whether its origin is Claudlobby's own repository, whose release runs name
# the newest version that passed every test. git_update.py has the same rule.
own_source() {
    local url own='^(https?://([^/@[:space:]]*@)?(www\.)?github\.com(:(80|443))?/|ssh://([^/@[:space:]]*@)?(github\.com(:22)?|ssh\.github\.com:443)/|([^/@:[:space:]]+@)?github\.com:/?)claudfather/claudlobby(\.git)?/?$'
    url=$(git -C "$1" config --get remote.origin.url 2>/dev/null || exit $?) || return 1
    url=$(printf '%s' "$url" | tr '[:upper:]' '[:lower:]')
    [[ "$url" =~ $own ]]
}

# newest_tested <repo> <running> <branch>
# The version the release runs name (file `version`, branch `tested`), when it
# is one of the branch's own commits and newer than the running one. Prints
# nothing otherwise. `|| exit $?`: a file that is not there is no script error.
newest_tested() {
    local file=refs/remotes/origin/tested:version size named
    size=$(git -C "$1" cat-file -s "$file" 2>/dev/null || exit $?) || return 0
    case "$size" in 40|41) ;; *) return 0 ;; esac
    named=$(git -C "$1" cat-file blob "$file" 2>/dev/null || exit $?) || return 0
    [[ "$named" =~ ^[0-9a-f]{40}$ ]] || return 0
    git -C "$1" merge-base --is-ancestor "$2" "$named" 2>/dev/null || return 0
    git -C "$1" rev-list --first-parent "$2..origin/$3" 2>/dev/null | grep -x -- "$named" || true
}

# update_hint <repo> <ref>
# The remedy a source_behind notice names. A sibling runs from its checkout,
# so it is pulled. The data root's code is the managed installation's
# checkout, which only the updater moves: the operator applies the commit the
# count was taken against, the Git update flow in
# documentation/fleet-update-lifecycle.md ("Managed Git delivery"), and a pull
# of the data root's checkout changes nothing that runs.
update_hint() {
    local commit
    if [ "$1" != "$root_checkout" ]; then
        printf 'git -C %s pull --ff-only' "$1"
        return 0
    fi
    commit=$(git -C "$1" rev-parse --verify --quiet "$2^{commit}" 2>/dev/null || true)
    printf 'as the operator, claudlobby --root %s host update apply %s, then host update status' \
        "$CLAUDLOBBY_ROOT" "${commit:-FULL_COMMIT}"
    [ -n "$prepared" ] || printf ' (a pull of this checkout does not update what runs)'
}

for repo in "${WATCHED[@]}"; do
    name=$(basename "$repo")
    [ "$linked" = 0 ] || [ "$repo" != "$root_checkout" ] || continue

    if { [ "$unanswered" = 1 ] && [ "$repo" = "$root_checkout" ]; } \
            || ! with_timeout 120 git -C "$repo" fetch --quiet --tags origin 2>>"$LOG"; then
        log "[$name] FETCH FAILED — source currency unknown (nudge skipped)"
        emit_script_error "" "notify-behind.sh" 1 \
            "git fetch origin failed for $name — source currency unknown"
        continue
    fi

    branch=$(repo_default_branch "$repo")
    anchor=HEAD
    subject="$name on $host"
    if [ "$repo" = "$root_checkout" ]; then
        branch="${prepared:-$branch}"
        running="$(running_revision || echo "unknown its reader did not run")"
        read -r verdict revision _ <<< "$running"
        if [ "$verdict" != running ]; then
            unknown="${running#unknown }"
            unknown="the source revision this host runs cannot be read (${unknown:-its reader printed nothing})"
        elif ! built="$(git -C "$repo" log -1 --date=short --format=%cd "$revision^{commit}" -- 2>/dev/null || exit $?)"; then
            unknown="it runs ${revision:0:8}, a commit this checkout does not have"
        else
            unknown=""
        fi
        if [ -n "$unknown" ]; then
            notify_currency "$name" "source_unknown" "unreadable" \
                "$subject: $unknown, so the commits on origin/$branch it lacks are not counted — inspect claudlobby --root $CLAUDLOBBY_ROOT host update status"
            log "[$name] RUNNING REVISION UNKNOWN ($unknown) — nothing counted — $(currency_outcome_phrase)"
            continue
        fi
        currency_clear "$name" "source_unknown"
        log "[$name] RUNNING $revision ($built), read with claudlobby config diff"
        anchor="$revision"
        subject+=" runs ${revision:0:8} ($built), which"
    fi
    if ! behind="$(git -C "$repo" rev-list --count "$anchor..origin/$branch" 2>>"$LOG" || exit $?)"; then
        log "[$name] SKIP — no origin/$branch to compare against"
        continue
    fi

    # The code this host runs moves only to a version that passed every test, so
    # that is what it is behind. Nothing newer has passed: nothing to do, no notice.
    if [ "$repo" = "$root_checkout" ] && own_source "$repo"; then
        tested=$(newest_tested "$repo" "$anchor" "$branch")
        if [ -z "$tested" ]; then
            log "[$name] NOTHING NEWER HAS PASSED EVERY TEST — $behind commit(s) on origin/$branch have not"
            currency_clear "$name" "source_behind"
            continue
        fi
        count=$(git -C "$repo" rev-list --count "$anchor..$tested")
        notify_currency "$name" "source_behind" "$count" \
            "$subject is $count commit(s) behind ${tested:0:8}, the newest version that passed every test — apply with: $(update_hint "$repo" "$tested")"
        log "[$name] BEHIND THE NEWEST TESTED VERSION $tested by $count — $(currency_outcome_phrase)"
        continue
    fi

    # Empty tag == no release track, so the default branch is the track.
    # repo_newest_tag owns that rule and the reasoning, for both scripts.
    tag=$(repo_newest_tag "$repo")

    if [ -z "$tag" ]; then
        if [ "$behind" -gt 0 ]; then
            notify_currency "$name" "source_behind" "$behind" \
                "$subject is $behind commit(s) behind origin/$branch — apply with: $(update_hint "$repo" "origin/$branch")"
            log "[$name] BEHIND origin/$branch by $behind (untagged repo) — $(currency_outcome_phrase)"
        else
            log "[$name] IN SYNC with origin/$branch"
            currency_clear "$name" "source_behind"
        fi
        continue
    fi

    tag_behind=$(git -C "$repo" rev-list --count "$anchor..$tag" 2>/dev/null || echo 0)
    if [ "${tag_behind:-0}" -gt 0 ]; then
        # Behind a cut release — the case update-siblings.sh can actually fix.
        notify_currency "$name" "source_behind" "$tag_behind" \
            "$subject is $tag_behind commit(s) behind release $tag — apply with: $(update_hint "$repo" "$tag")"
        log "[$name] BEHIND TAG $tag by $tag_behind — $(currency_outcome_phrase)"
    elif [ "$behind" -gt 0 ]; then
        # On the newest release, but main has moved. Deliberately NOT phrased as
        # "pull": on a versioned dependency that would mean running unreleased
        # dev code. The remedy named is cutting a release — a human decision.
        # This is the shape #1009 was filed from and could not previously say.
        notify_currency "$name" "source_release_gap" "$behind" \
            "$subject is at its newest release ($tag) but origin/$branch is $behind commit(s) ahead — unreleased fixes are not deployed; cut a release or upgrade deliberately"
        log "[$name] AT RELEASE $tag, main +$behind — release-gap $(currency_outcome_phrase)"
    else
        log "[$name] IN SYNC with origin/$branch and release $tag"
        currency_clear "$name" "source_behind"
        currency_clear "$name" "source_release_gap"
    fi
done
exit 0
