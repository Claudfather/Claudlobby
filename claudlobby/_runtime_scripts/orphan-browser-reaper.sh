#!/bin/bash
# orphan-browser-reaper.sh — reap leaked browser processes that outlived the
# task that spawned them. Runs as the orphan-browser-reaper host job
# (system.yaml host.jobs, enrolled by setup-system).
#
# On Linux, a browser-automation task (Playwright, visual-crawl, a research
# browse) that dies without tearing its browser down leaves the browser
# re-parented to init or a systemd subreaper.
# Nothing then owns it and nothing reclaims it: #807 traced an 11-day ~490 MB/day
# headroom drift on the Pi to one such instance -- 18 processes, ~1.4 GB, 51h old.
# This is the catch-all; a teardown guard in the spawning path is the complement,
# not a substitute, because it only covers the paths someone remembered to guard.
#
# Darwin is a diagnostic no-op: launchd also adopts healthy desktop Chrome,
# ChatGPT for Chrome and crashpad helpers, so PPID 1 cannot establish that a
# browser is abandoned. --pattern cannot override that safety boundary.
# On Linux, a process is reaped only when ALL of these hold:
#   1. orphaned         — its parent is init/launchd, or a subreaper that adopted
#                         it. "ppid == 1" alone is NOT the test: a browser
#                         orphaned by a bot session is adopted by that bot's own
#                         subreaper (bot-subreaper, #2158), or else by the user
#                         manager, which also sets itself a subreaper, so it
#                         keeps a non-1 ppid. On this fleet that is the common
#                         case, so a ppid==1 test would miss exactly the leak
#                         #807 is about. The parent's comm is matched instead
#                         (--orphan-parents).
#                         A browser with a live parent is someone's working
#                         session and is never touched.
#   2. comm matches     — the executable's BASENAME is a known browser binary.
#                         Matching is on comm, never the full cmdline, so this
#                         script can never match its own arguments (the pkill -f
#                         footgun) and a bot merely discussing chromium is safe.
#   3. age >= threshold — old enough that no live task plausibly owns it.
#   4. same user        — only this user's processes are considered.
#   5. not a desktop app's own (#2678) — a desktop session starts each app in a
#                         systemd unit of its own: app-*.scope, or app-*.service
#                         for one that starts with the session. The user manager
#                         is such an app's parent from the start, or once its
#                         launcher ends, just as it is that of a browser left
#                         behind. A browser in such a unit is left alone, unless
#                         its command line has an automation flag
#                         (AUTOMATION_FLAG below), or a bot's own subreaper is its
#                         parent. The unit alone does not settle it, because
#                         Chromium moves itself into a scope wherever it reaches
#                         the session bus, a bot's session included. BOT_DIR
#                         cannot settle it either: there, Chromium clears what
#                         /proc shows of its environment. So in such a unit, a
#                         browser that a bot started without such a flag, and
#                         whose subreaper is gone, is left alone too. fleet-pulse
#                         names every browser left here (browser_outside_render);
#                         a person closes it.
#
# Descendants of a reaped root go with it: the 18 processes were one tree whose
# children point at the browser, not at init, so root-only reaping would reclaim
# a fraction now and the rest a run later.
#
# Usage:
#   orphan-browser-reaper.sh [--max-age-hours N] [--pattern REGEX] [--dry-run]
#   orphan-browser-reaper.sh --dry-run              # report, kill nothing
#   orphan-browser-reaper.sh --max-age-hours 2
#
# Defaults: --max-age-hours 6, the browser basename pattern below.
#
# Output is written to $CLAUDLOBBY_ROOT/state/logs/orphan-browser-reaper.log. A reap
# raises a FLEET NOTICE (not an ALERT — reclaiming a leak is routine hygiene,
# and routine events that page train operators to ignore the channel). Exits 0
# whether or not anything was reaped: monitoring must never abort a job chain.
set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"
install_error_trap ""

# Anchored alternatives over the executable BASENAME: lib-common's
# BROWSER_EXE_PATTERN, the one list of browser names, which fleet-pulse's
# browser check reports by too (#2332).
DEFAULT_PATTERN="$BROWSER_EXE_PATTERN"

# Parents that mean "nothing owns this any more": init/launchd (pid 1) and the
# subreapers that adopt in its place, a bot session's own among them (#2158).
# Narrow on purpose -- a browser whose parent is a real task (node, python, a bot
# session) is in use, not leaked.
DEFAULT_ORPHAN_PARENTS='^(systemd|launchd|init|bot-subreaper)$'

MAX_AGE_HOURS=6
PATTERN="$DEFAULT_PATTERN"
ORPHAN_PARENTS="$DEFAULT_ORPHAN_PARENTS"
DRY_RUN=0

while [ $# -gt 0 ]; do
    case "$1" in
        --max-age-hours)  MAX_AGE_HOURS="$2"; shift 2 ;;
        --pattern)        PATTERN="$2"; shift 2 ;;
        --orphan-parents) ORPHAN_PARENTS="$2"; shift 2 ;;
        --dry-run)        DRY_RUN=1; shift ;;
        -h|--help)
            show_help
            exit 0
            ;;
        *)
            printf 'orphan-browser-reaper: unknown arg: %s\n' "$1" >&2
            exit 2
            ;;
    esac
done

case "$MAX_AGE_HOURS" in
    ''|*[!0-9]*)
        printf 'orphan-browser-reaper: --max-age-hours must be a non-negative integer, got: %s\n' \
            "$MAX_AGE_HOURS" >&2
        exit 2
        ;;
esac
MAX_AGE_HOURS=$((10#$MAX_AGE_HOURS))
MAX_AGE_SECS=$(( MAX_AGE_HOURS * 3600 ))

LOG="$CLAUDLOBBY_ROOT/state/logs/orphan-browser-reaper.log"
setup_log_dir "$LOG"
TS=$(ts_iso)

if [ "$(uname -s)" = Darwin ]; then
    printf '%s Darwin automatic browser reaping disabled — launchd ancestry cannot prove a browser is orphaned; no processes inspected or signaled\n' \
        "$TS" | tee -a "$LOG" >&2
    exit 0
fi

# --- Never-kill set ----------------------------------------------------------
# This script's own pid and every ancestor up to init. A reaper that can kill its
# own process group is worse than the leak. Belt to the comm-matching braces:
# neither alone is trusted.
self_and_ancestors() {
    local pid=$$ guard=0
    while [ -n "$pid" ] && [ "$pid" -gt 1 ] && [ "$guard" -lt 64 ]; do
        printf '%s\n' "$pid"
        pid=$(trap - ERR; ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ') || break
        guard=$(( guard + 1 ))
    done
}
PROTECTED=$(self_and_ancestors | tr '\n' ',')

# --- Candidate selection -----------------------------------------------------
# One ps snapshot for both passes: a second snapshot could disagree with the first
# and hand a kill list built from a pid that has since been recycled. The first
# pass, `select_doomed roots`, prints the orphaned browsers alone, each with its
# parent's name; the second leaves out the ones in $LEFT and prints every process
# of the other trees.
#
# `comm` is the last field and may contain spaces (macOS reports a full path,
# e.g. ".../Google Chrome"), so it is rejoined from field 5 on and reduced to its
# basename before matching -- which also normalizes the Linux/macOS difference.
# `etime` is used rather than `etimes` because etimes is procps-only (absent on
# macOS); its [[DD-]HH:]MM:SS form is parsed below.
PS_TABLE=$(ps -u "$(id -un)" -o pid=,ppid=,etime=,rss=,comm= 2>/dev/null || true)
LEFT=""
select_doomed() {
    printf '%s\n' "$PS_TABLE" | awk \
        -v only_roots="${1:-}" \
        -v left_csv="$LEFT" \
        -v pattern="$PATTERN" \
        -v orphan_parents="$ORPHAN_PARENTS" \
        -v max_age="$MAX_AGE_SECS" \
        -v protected_csv="$PROTECTED" \
        '
        function age_secs(et,   n, p, s, d, hms) {
            # [[DD-]HH:]MM:SS
            d = 0
            n = index(et, "-")
            if (n > 0) { d = substr(et, 1, n - 1) + 0; et = substr(et, n + 1) }
            n = split(et, p, ":")
            if (n == 3)      s = p[1] * 3600 + p[2] * 60 + p[3]
            else if (n == 2) s = p[1] * 60 + p[2]
            else             s = et + 0
            return d * 86400 + s
        }
        function base(path,   n, p) {
            n = split(path, p, "/")
            return p[n]
        }
        BEGIN {
            split(protected_csv, prot, ",")
            for (i in prot) if (prot[i] != "") protected[prot[i]] = 1
            split(left_csv, lft, ",")
            for (i in lft) if (lft[i] != "") left[lft[i]] = 1
        }
        {
            pid = $1; ppid = $2; et = $3; rss = $4
            comm = $5
            for (i = 6; i <= NF; i++) comm = comm " " $i
            # Record the whole table first: descendants are resolved after the
            # roots are known, and a child may be listed before its parent.
            n++
            P[n] = pid; PP[n] = ppid; RSS[n] = rss; COMM[n] = comm
            AGE[n] = age_secs(et)
            comm_by_pid[pid] = comm
        }
        END {
            # Roots are decided here, not per-line: deciding "is my parent a
            # subreaper" needs the parents comm, and a child can be listed
            # before its parent. pid 1 is owned by root so it is absent from a
            # per-user listing -- hence the explicit ppid == 1 arm.
            for (i = 1; i <= n; i++) {
                if (!(PP[i] == 1 || base(comm_by_pid[PP[i]]) ~ orphan_parents)) continue
                if (AGE[i] < max_age) continue
                if (base(COMM[i]) !~ pattern) continue
                if (only_roots != "") {
                    printf "%s\t%s\n", P[i], (PP[i] == 1 ? "init" : base(comm_by_pid[PP[i]]))
                    continue
                }
                if (P[i] in left) continue
                doomed[P[i]] = 1; roots++
            }
            # Counter, not length(doomed): length() over an array is a gawk
            # extension that the awk macOS ships does not reliably provide.
            if (roots == 0) exit 0
            # Transitive closure downward: a pid dies if an ancestor is doomed.
            # Bounded by the process count, so a parent/child cycle (impossible,
            # but cheap to rule out) cannot spin.
            changed = 1
            while (changed) {
                changed = 0
                for (i = 1; i <= n; i++) {
                    if (!doomed[P[i]] && doomed[PP[i]]) { doomed[P[i]] = 1; changed = 1 }
                }
            }
            for (i = 1; i <= n; i++) {
                if (!doomed[P[i]]) continue
                if (P[i] <= 1) continue                  # never init
                if (P[i] in protected) continue          # never self/ancestors
                printf "%s\t%s\t%s\t%s\n", P[i], RSS[i], AGE[i], COMM[i]
            }
        }
        '
}

# Whose each orphaned browser is (5 above): the last part of its cgroup path, the
# automation flag in its command line and, for the log alone, the bot that its
# environment names. The log says "-" for each that is not there or not readable.
PROC="${BROWSER_SCAN_PROC:-/proc}"   # the test seam fleet-pulse's browser check has
# Playwright and Puppeteer start a browser with at least one of these unless they
# are told not to, and one opened from the desktop has none. Port 0 lets the
# system pick a free one.
AUTOMATION_FLAG=' (--(headless|enable-automation|remote-debugging-pipe)(=[^ ]*)?|--remote-debugging-port=0) '
browser_unit() { sed -n 's|^0::.*/||p' "$PROC/$1/cgroup" 2>/dev/null || true; }
browser_flag() {
    local line
    # Chromium rewrites its line as one string, with blanks between its parts.
    line=$(trap - ERR; tr '\0' ' ' 2>/dev/null <"$PROC/$1/cmdline") || line=""
    if [[ " $line " =~ $AUTOMATION_FLAG ]]; then printf '%s' "${BASH_REMATCH[1]}"; fi
}
browser_owner() {
    local dir
    dir=$(trap - ERR; tr '\0' '\n' 2>/dev/null <"$PROC/$1/environ" | sed -n 's/^BOT_DIR=//p') || dir=""
    dir="${dir%/}"
    printf '%s' "${dir##*/}"
}
ROOTS=""
while IFS=$'\t' read -r pid parent; do
    [ -n "$pid" ] || continue
    unit=$(browser_unit "$pid")
    flag=$(browser_flag "$pid")
    owner=$(browser_owner "$pid")
    case "$unit" in
        app-*.scope|app-*.service)
            if [ -z "$flag" ] && [ "$parent" != bot-subreaper ]; then
                LEFT="$LEFT,$pid"
                printf "%s LEFT — browser %s is in a desktop app's unit (%s): no automation flag found, parent %s, bot %s\n" \
                    "$TS" "$pid" "$unit" "${parent:--}" "${owner:--}" >>"$LOG"
                continue
            fi
            ;;
    esac
    ROOTS="$ROOTS  root $pid: parent ${parent:--}, unit ${unit:--}, flag ${flag:--}, bot ${owner:--}"$'\n'
done < <(select_doomed roots || true)

DOOMED=$(select_doomed || true)

if [ -z "$DOOMED" ]; then
    printf '%s OK — no orphaned browser processes older than %sh\n' "$TS" "$MAX_AGE_HOURS" >>"$LOG"
    exit 0
fi

COUNT=$(printf '%s\n' "$DOOMED" | wc -l | tr -d ' ')
RSS_MB=$(printf '%s\n' "$DOOMED" | awk -F'\t' '{ s += $2 } END { printf "%d", s/1024 }')
OLDEST_H=$(printf '%s\n' "$DOOMED" | awk -F'\t' '{ if ($3 > m) m = $3 } END { printf "%d", m/3600 }')

printf '%s FOUND — %s orphaned browser process(es), ~%s MB, oldest %sh:\n' \
    "$TS" "$COUNT" "$RSS_MB" "$OLDEST_H" >>"$LOG"
printf '%s\n' "$DOOMED" | awk -F'\t' \
    '{ printf "  pid=%-8s rss=%-9s age=%ss  %s\n", $1, $2"kB", $3, $4 }' >>"$LOG"
# Whose each tree was, so that a reap can be attributed afterwards (#2678).
printf '%s' "$ROOTS" >>"$LOG"

if [ "$DRY_RUN" = 1 ]; then
    printf '%s DRY-RUN — nothing killed\n' "$TS" >>"$LOG"
    exit 0
fi

# --- Reap --------------------------------------------------------------------
# TERM first so a browser can flush and unlink its profile locks; KILL only what
# is still alive after the grace period. Every kill is by explicit pid from the
# snapshot above -- never a pattern, which is what makes self-matching structurally
# impossible rather than merely unlikely.
PIDS=$(printf '%s\n' "$DOOMED" | cut -f1)

for pid in $PIDS; do
    kill -TERM "$pid" 2>/dev/null || true
done

sleep 5

killed=0
survived=0
for pid in $PIDS; do
    if kill -0 "$pid" 2>/dev/null; then
        kill -KILL "$pid" 2>/dev/null || true
        sleep 0.2
        if kill -0 "$pid" 2>/dev/null; then
            survived=$(( survived + 1 ))
            printf '%s WARN — pid %s survived SIGKILL\n' "$TS" "$pid" >>"$LOG"
            continue
        fi
    fi
    killed=$(( killed + 1 ))
done

MSG="reaped ${killed} orphaned browser process(es) (~${RSS_MB} MB, oldest ${OLDEST_H}h) on $(hostname)"
[ "$survived" -gt 0 ] && MSG="$MSG; ${survived} survived SIGKILL"

printf '%s REAPED — %s\n' "$TS" "$MSG" >>"$LOG"

# Notice, not alert: this is hygiene working as designed. It stays visible so a
# recurring leak shows up as a pattern rather than as silently reclaimed memory.
emit_fleet_notice "$(resolve_bots_dir "${CLAUDLOBBY_FLEET:-${FLEET_NAME:-}}")" \
    "orphan_browser_reaped" "$MSG"

exit 0
