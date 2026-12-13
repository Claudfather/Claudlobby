#!/usr/bin/env bash
# update-siblings.sh — fast-forward stale framework checkouts to the newest
# cut RELEASE, guarded, and say so every time it moves one (#1009).
#
# The applier half of source currency; notify-behind.sh is the reporter. Split
# because they run on different clocks for different reasons: reporting is
# daily and harmless, applying swaps code under a live fleet and is weekly.
#
# ---------------------------------------------------------------------------
# WHY A RELEASE TAG AND NOT origin/main
# ---------------------------------------------------------------------------
# A sibling here is a DEPENDENCY, not a work-in-progress: Claudron backs every
# bot's vault door. Auto-pulling origin/main would put unreleased dev code
# (0.5.0.dev0 as of writing) onto four production fleets with no human in the
# loop — the inverse of #1009's incident and a worse one, because it fails
# forward into code nobody chose to ship.
#
# The cost of that choice is explicit and must not be hidden: when main carries
# fixes that were never released, this script correctly does nothing, and
# notify-behind.sh raises `source_release_gap` naming exactly that. That is the
# situation #1009 was filed from — Claudron at v0.4.0, the newest tag, with two
# data-integrity fixes sitting unreleased on main. The remedy there is to cut a
# release, which is a human decision, not an unattended pull.
#
# A repo with no release tags ships by merging, so its default branch IS its
# track — see repo_newest_tag, which owns that rule for both scripts. There is
# deliberately no "track main instead" env knob: the composer emits only
# CLAUDLOBBY_ROOT and PATH into a host unit, so such a knob could never reach
# the scheduled run, and a flag the timer cannot set is scaffolding that only
# ever desynchronises the reporter from the applier.
#
# $CLAUDLOBBY_ROOT IS DELIBERATELY NOT UPDATED HERE. Pulling the compositor is
# not the same decision as updating a dependency: immutable Claudlobby releases
# require an operator's sealed build, plan, and activation. It is NOT excluded because a pull would rewrite this script under the
# running interpreter: git's checkout replaces a changed file (a new inode)
# instead of writing it in place, and bash keeps reading the inode it opened,
# so a running script finishes on its old bytes. Measured on the Pi (git
# 2.39.5, ext4), with an in-place write as the positive control that does
# corrupt a run (#1251 issuecomment-5845912184; grow and shrink re-derived
# in issuecomment-5846080563). notify-behind.sh still REPORTS the root.
#
# ---------------------------------------------------------------------------
# WHY THIS CLOCK
# ---------------------------------------------------------------------------
# Editable installs make the swap immediate: /home/user/claudron resolves the
# `claudron` import straight to the checkout, so a pull changes the CLI for the
# NEXT subprocess call — no reinstall, no restart, no warning. A running session
# keeps the module it imported at start, but every fresh `claudron` invocation
# it makes crosses the version boundary mid-task.
#
# So this runs weekly, in the maintenance block, 30 minutes ahead of
# weekly-worker-restart (Sun 05:00) — the same stage-then-apply-at-a-restart
# shape update-claude-code.sh already uses for the binary, which stages daily
# and lets the weekly bounce apply it.
#
# Stated honestly rather than overclaimed: weekly-worker-restart is dormant by
# default, so on a fleet that never enrolled it the exposure runs until each
# bot's next natural restart. That is the same exposure the staged binary
# already carries, it is bounded by the guards below, and every crossing is on
# the record via the sibling_updated event. A fleet that wants the window tight
# enrolls the weekly restart.
#
# ---------------------------------------------------------------------------
# GUARDS — a pull that eats somebody's work is worse than a stale sibling
# ---------------------------------------------------------------------------
#   * dirty working tree, local unpushed commits, or detached HEAD → SKIP +
#     notice, never a stash and never a force (repo_pull_blocker).
#   * fast-forward ONLY — never merge, never rebase. A checkout that cannot
#     fast-forward has diverged, which is a human's to resolve.
#   * every movement emits sibling_updated. #1009 is a defect about an
#     invisible sibling; an auto-updating sibling that says nothing is the same
#     defect wearing better clothes.
#
# Usage: update-siblings.sh [<fleet-name>] [--dry-run]
#   --dry-run leaves working files unchanged. Enrolled reviews record enrollment.

set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"
install_error_trap ""

# shellcheck source=cli-context.sh
. "$LIB_DIR/cli-context.sh"
if [ "${1:-}" = "--selected-release" ]; then
    echo "legacy release execution is retired; use the managed Git CLI" >&2
    exit 2
fi
if [ "${1:-}" = "--admitted-runtime" ]; then
    _claudlobby_parse_runtime_scope siblings "$LIB_DIR" "$@" || exit $?
    set --
    if [ "$_CL_RUNTIME_DRY_RUN" -eq 1 ]; then set -- --dry-run; fi
elif _claudlobby_runtime_bound; then
    [ "$#" -eq 0 ] || { echo "update-siblings: unexpected timer argument" >&2; exit 2; }
    _claudlobby_require_native "$LIB_DIR" || exit $?
    exec env CLAUDLOBBY_UPDATE_SCHEDULED=1 "$CLAUDLOBBY_CLI" \
        --root "$CLAUDLOBBY_ROOT" host update siblings
fi

DRY_RUN=0
FLEET=""
for arg in "$@"; do
    case "$arg" in
    -h | --help) show_help "${BASH_SOURCE[0]}"; exit 0 ;;
    --dry-run) DRY_RUN=1 ;;
    *) [ -z "$FLEET" ] && FLEET="$arg" ;;
    esac
done
FLEET="${FLEET:-${CLAUDLOBBY_FLEET:-}}"

BOTS_DIR="$(resolve_bots_dir "$FLEET")"
LOG="${CLAUDLOBBY_ROOT}/state/update-siblings.log"
STATE_DIR="${CLAUDLOBBY_ROOT}/state/currency"
mkdir -p "$STATE_DIR" 2>/dev/null || true
setup_log_dir "$LOG"

log() { printf '%s %s\n' "$(ts_iso)" "$*" >> "$LOG"; }

# The operator decision is bound by the same public command for both entry
# points. Discovery runs against the managed source, never an unrelated Git
# ancestor of the data directory. Keep all release resolution private.
decision="${CLAUDLOBBY_SIBLING_REVIEW:-}"
review_required() {
    local state="$CLAUDLOBBY_ROOT/state"
    [ -n "$decision" ] || [ -e "$state/canary-promotion" ] || [ -L "$state/canary-promotion" ] ||
        [ -e "$state/claude-review-required" ] || [ -L "$state/claude-review-required" ]
}

hold() {
    log "HELD ${repo:-discovery} — $1"
    exit 1
}

check_review() {
    # The managed interpreter contains dependencies only, just as in the launcher.
    "$CLAUDLOBBY_NATIVE_PYTHON" -IB -c '
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
runpy.run_module("claudlobby.sibling_review", run_name="__main__")
' "$CLAUDLOBBY_SIBLING_SOURCE" "$@" 2>>"$LOG" ||
        hold "sibling selection differs from the reviewed set"
}

# The local origin refs intentionally remain untouched. Check the same clean
# tree, branch and no-unpushed-work conditions against the staged remote. A
# stale local tracking ref would misclassify our previous fast-forward.
check_checkout() {
    local repo="$1" candidate="$2" before="$3" branch="$4" origin="$5" dirty
    [ "$(git -C "$repo" symbolic-ref --quiet --short HEAD)" = "$branch" ] &&
        [ "$(git -C "$repo" config --get remote.origin.url)" = "$origin" ] ||
        hold "sibling branch or origin changed"
    # The approved tag may be on a release branch. Ancestry of the staged
    # target proves publication, even when the tracking branch is behind.
    git -C "$candidate" rev-parse --quiet --verify "refs/remotes/origin/$branch^{commit}" >/dev/null ||
        hold "missing sibling upstream"
    dirty=$(git --no-optional-locks -C "$repo" status --porcelain) || hold "unreadable sibling status"
    [ -z "$dirty" ] && [ "$(git -C "$repo" rev-parse HEAD)" = "$before" ] ||
        hold "sibling changed or has pending work"
    # with_lock runs in a subshell. As in reload-fleet, start no new step
    # once the invoking script has timed out or stopped.
    kill -0 "$$" 2>/dev/null || hold "invoking shell exited before publication"
}

reviewed_update() {
    local source data org loc top repo count i before candidate origin ref full target tree name after branch
    local -a checkouts targets references branches origins starts
    checkouts=()
    targets=()
    references=()
    branches=()
    origins=()
    starts=()
    source=$(git -C "$CLAUDLOBBY_SIBLING_SOURCE" rev-parse --show-toplevel) || hold "missing managed source"
    data=$(git -C "$CLAUDLOBBY_ROOT" rev-parse --show-toplevel 2>/dev/null || true)
    org="${CLAUDLOBBY_SIBLING_ORG:-}"
    [ -n "$org" ] || hold "missing managed source organization"
    # Keep interpreter discovery rooted at DATA. Unlike legacy discovery the
    # organization comes from bootstrap and neither root is a sibling.
    # Editable file URIs encode spaces. Decode before testing the directory.
    _editable_project_locations | "$CLAUDLOBBY_NATIVE_PYTHON" -IB -c '
import sys
from urllib.parse import unquote
for raw in sys.stdin:
    path = unquote(raw.rstrip("\n"), errors="strict")
    if any(c in path for c in "\n\r\0"):
        sys.exit(1)
    print(path)
' >"$_LC_TMPDIR/editables" || hold "invalid editable paths"
    while IFS= read -r top; do
        checkouts+=("$top")
    done < <(
        while IFS= read -r loc; do
            [ -d "$loc" ] || continue
            top=$(git -C "$loc" rev-parse --show-toplevel 2>/dev/null) || continue
            [ "$top" != "$source" ] && [ "$top" != "$data" ] || continue
            if [ "$(repo_remote_org "$top")" = "$org" ]; then printf '%s\n' "$top"; fi
        done <"$_LC_TMPDIR/editables" | LC_ALL=C sort -u
    )
    count=${#checkouts[@]}
    log "START dry_run=$DRY_RUN discovered $count sibling checkouts"
    [ "$count" -gt 0 ] || hold "no approved editable dependencies discovered"
    for repo in "${checkouts[@]}"; do log "discovered $repo"; done
    # Check the entire set before touching any shared checkout, including its
    # remote-tracking refs. A remote tag can change while the job is running.
    for ((i=0; i<count; i++)); do
        repo="${checkouts[$i]}"
        before=$(git -C "$repo" rev-parse HEAD) || hold "missing sibling HEAD"
        check_review "$repo" "$count" "$before"
        origin=$(git -C "$repo" config --get remote.origin.url) || hold "missing sibling remote"
        case "$origin" in
            *://*@*|*\?*|*\#*) hold "use a credential helper for the sibling remote" ;;
            https://*|git@*:*) ;;
            *) hold "expected a forge remote" ;;
        esac
        branch=$(git -C "$repo" symbolic-ref --quiet --short HEAD) || hold "detached sibling"
        candidate="$_LC_TMPDIR/sibling-$i"
        with_timeout 120 git clone --quiet --no-local --no-checkout -- "$origin" "$candidate" >/dev/null 2>&1 ||
            hold "could not stage sibling release (exit $?)"
        check_checkout "$repo" "$candidate" "$before" "$branch" "$origin"
        ref=$(repo_newest_tag "$candidate")
        if [ -n "$ref" ]; then
            full="refs/tags/$ref"
        else
            full=$(git -C "$candidate" symbolic-ref --quiet refs/remotes/origin/HEAD) ||
                hold "missing sibling default branch"
            ref="${full#refs/remotes/}"
        fi
        target=$(git -C "$candidate" rev-parse --verify "$full^{commit}") || hold "unresolved sibling release"
        tree=$(git -C "$candidate" rev-parse "$target^{tree}") || hold "unresolved sibling tree"
        check_review "$repo" "$count" "$before" "$ref" "$target" "$tree"
        git -C "$candidate" merge-base --is-ancestor "$before" "$target" ||
            hold "sibling update requires a fast-forward"
        starts+=("$before")
        branches+=("$branch")
        origins+=("$origin")
        references+=("$ref")
        targets+=("$target")
    done
    if [ "$DRY_RUN" = 1 ]; then
        log "DRY-RUN — reviewed $count sibling checkouts"
        return 0
    fi
    for ((i=0; i<count; i++)); do
        repo="${checkouts[$i]}"
        candidate="$_LC_TMPDIR/sibling-$i"
        target="${targets[$i]}"
        name=$(basename "$repo")
        before="${starts[$i]}"
        branch="${branches[$i]}"
        origin="${origins[$i]}"
        tree=$(git -C "$candidate" rev-parse "$target^{tree}") || hold "missing staged sibling tree"
        check_review "$repo" "$count" "$before" "${references[$i]}" "$target" "$tree"
        check_checkout "$repo" "$candidate" "$before" "$branch" "$origin"
        [ "$before" != "$target" ] || continue
        git -C "$repo" fetch --quiet --no-tags --no-write-fetch-head "$candidate" "$target" 2>>"$LOG" ||
            hold "cannot fetch the staged sibling commit"
        check_review "$repo" "$count" "$before" "${references[$i]}" "$target" "$tree"
        check_checkout "$repo" "$candidate" "$before" "$branch" "$origin"
        git -C "$repo" merge --ff-only --no-overwrite-ignore "$target" >>"$LOG" 2>&1 || hold "sibling fast-forward failed"
        after=$(git -C "$repo" rev-parse HEAD)
        [ "$after" = "$target" ] || hold "published sibling differs from approval"
        log "[$name] UPDATED $before -> $after (review $decision)"
        notify_currency "$name" "sibling_updated" "$target" \
            "$name on $(hostname) fast-forwarded to reviewed commit $target"
    done
    log "DONE"
}

if review_required; then
    [ -n "$decision" ] && [ "${CLAUDLOBBY_NATIVE_ADMITTED:-}" = 1 ] &&
        [ -n "${CLAUDLOBBY_SIBLING_SOURCE:-}" ] || hold "use the managed sibling updater for review"
    with_lock "$STATE_DIR/siblings.lock" reviewed_update
    exit 0
fi

if ! git -C "$CLAUDLOBBY_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
    log "SKIP — $CLAUDLOBBY_ROOT is not a git checkout"
    exit 0
fi

WATCHED=()
while IFS= read -r _r; do
    [ -n "$_r" ] && WATCHED+=("$_r")
done < <(discover_framework_checkouts)

log "START dry_run=$DRY_RUN watching ${#WATCHED[@]}: ${WATCHED[*]}"

SELF=$(git -C "$CLAUDLOBBY_ROOT" rev-parse --show-toplevel 2>/dev/null || printf '%s' "$CLAUDLOBBY_ROOT")

for repo in "${WATCHED[@]}"; do
    name=$(basename "$repo")

    if [ "$repo" = "$SELF" ]; then
        log "[$name] SKIP — the compositor itself is not auto-updated (see header)"
        continue
    fi

    if review_required; then hold "review required before fetch"; fi
    if ! with_timeout 120 git -C "$repo" fetch --quiet --tags origin 2>>"$LOG"; then
        log "[$name] FETCH FAILED — skipped"
        emit_script_error "" "update-siblings.sh" 1 \
            "git fetch origin failed for $name — update skipped"
        continue
    fi

    # Resolve the target BEFORE the safety check, so a blocked repo can still
    # report whether it was actually behind — "skipped because dirty" is only
    # actionable when the operator knows an update was waiting.
    target=$(repo_currency_target "$repo")

    if ! behind=$(git -C "$repo" rev-list --count "HEAD..$target" 2>>"$LOG"); then
        log "[$name] SKIP — cannot compare against $target"
        emit_script_error "" "update-siblings.sh" 1 \
            "$name: cannot resolve $target — currency unknown, repo unwatched"
        continue
    fi

    if [ "${behind:-0}" -eq 0 ]; then
        log "[$name] CURRENT at $target"
        currency_clear "$name" "sibling_update_blocked"
        currency_clear "$name" "sibling_update_failed"
        continue
    fi

    blocker=$(repo_pull_blocker "$repo")

    # --dry-run short-circuits ABOVE every side effect, notices included. A
    # dry run that pages the operator is not a dry run, and the house
    # convention (orphan-browser-reaper.sh) is "reports without killing or
    # notifying".
    if [ "$DRY_RUN" -eq 1 ]; then
        if [ -n "$blocker" ]; then
            log "[$name] DRY-RUN would SKIP ($blocker) — $behind behind $target"
        else
            log "[$name] DRY-RUN would fast-forward $behind commit(s) to $target"
        fi
        continue
    fi

    if [ -n "$blocker" ]; then
        log "[$name] BLOCKED ($blocker) — $behind behind $target, not pulling"
        notify_currency "$name" "sibling_update_blocked" "$behind" \
            "$name on $(hostname) is $behind commit(s) behind $target but was NOT updated: $blocker — resolve it by hand, then: git -C $repo pull --ff-only"
        continue
    fi

    from=$(git -C "$repo" rev-parse --short HEAD)
    # --ff-only on merge, not pull: pull would consult the branch's configured
    # rebase/merge behaviour, and a repo with pull.rebase=true would rebase the
    # checkout instead of refusing. merge --ff-only cannot do anything but
    # fast-forward or fail.
    if review_required; then hold "review required before fast-forward"; fi
    if ! git -C "$repo" merge --ff-only "$target" >>"$LOG" 2>&1; then
        # A DISTINCT type from sibling_update_blocked, and the distinction is
        # load-bearing rather than cosmetic. "We refused, because a person is
        # working here" and "we tried and git would not" are different events
        # for the operator, and they are the only thing that can tell the two
        # apart in a test: `git merge --ff-only` refuses a dirty tree on its
        # own, so asserting merely that HEAD did not move passes just as well
        # with the guards deleted. It did — that is how this was found.
        log "[$name] FF FAILED — diverged from $target, human needed"
        notify_currency "$name" "sibling_update_failed" "$target" \
            "$name on $(hostname) could not fast-forward to $target (diverged) — resolve by hand: git -C $repo status"
        continue
    fi
    to=$(git -C "$repo" rev-parse --short HEAD)

    log "[$name] UPDATED $from -> $to ($behind commit(s) to $target)"
    # Loud by construction. A silent auto-update is #1009 inverted: the fleet
    # would again be running code nobody knew had changed.
    notify_currency "$name" "sibling_updated" "$to" \
        "$name on $(hostname) fast-forwarded $from -> $to ($behind commit(s)) to $target — running sessions pick it up on their next $name call; restart to be certain"
done

log "DONE"
exit 0
