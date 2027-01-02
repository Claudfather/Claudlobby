#!/bin/bash
# gh-post.sh — run a gh command that may send text to GitHub through the signer.
#
#   gh-post.sh <real gh> <the bot's tools directory> <gh arguments...>
#
# The composed tools/gh wrapper execs this for `pr` and `issue` create, comment,
# review, close and reopen, an edit with a title or body, `pr merge` and `pr revert`
# with a text, `release create` and `release edit`, and a `gh api` call that may
# write. The wrapper has already chosen the login, so this file and everything it
# starts use it as is.
#
# claudlobby/github_signature.py does the work: it applies the mention rule, signs
# a post, records it on the Plane and runs gh. It works in a private folder made
# here, named with this process's ID: it renames the folder's file `pending`
# just before gh starts (back, if gh cannot start), or removes it once it has
# said why nothing can be sent. When it ends with `pending` still there it never
# started gh (a bug, a missing identity file, no python3), and this file sends
# `argv` from the folder, with the same login, and reports the failure once: one
# line for the bot and one script_error on the Plane. The signer writes `argv` with its copy of each text it has read, and
# removes it while a text that can be read only once (standard input, a pipe,
# <(…), a FIFO) has no whole copy; then nothing is sent, and this says why.
#
# A folder whose process is gone (one killed outright) still holds the text it
# read, so each run removes those first. Without a folder the command goes out
# as typed, unsigned and unchecked for mentions, and that is said once.

set -u

_gh="${1:?Usage: gh-post.sh <gh> <tools directory> <gh arguments...>}"
_tools="${2:?Usage: gh-post.sh <gh> <tools directory> <gh arguments...>}"
shift 2
_lib="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
_tmp="${TMPDIR:-/tmp}"

_report() { # <exit code> <message>: one script_error, in the background, holding none of the command's files
    (
        unset GH_TOKEN GITHUB_TOKEN CLAUDLOBBY_GH_GIVEN CLAUDLOBBY_GH_USUAL
        # shellcheck source=lib-common.sh
        . "$_lib/lib-common.sh" && emit_script_error "${BOT_DIR:-}" "gh-post.sh" "$1" "$2"
    ) </dev/null >/dev/null 2>&1 &
}

for _old in "$_tmp"/gh-post.*.*; do
    _pid="${_old##*/gh-post.}" && _pid="${_pid%%.*}"
    case "$_pid" in "" | *[!0-9]*) continue ;; esac
    # Only a process that is gone: one this shell may not signal is still running.
    case "$(LC_ALL=C kill -0 "$_pid" 2>&1)" in *"No such process"*) rm -rf "$_old" 2>/dev/null ;; esac
done

if ! { _dir="$(mktemp -d "$_tmp/gh-post.$$.XXXXXX")" && : >"$_dir/pending" &&
    printf '%s\0' "$@" >"$_dir/argv"; } 2>/dev/null; then
    [ -n "${_dir:-}" ] && rm -rf "$_dir"
    printf 'gh: no private folder for the signer in %s, so this runs as typed, unsigned and unchecked for mentions\n' "$_tmp" >&2
    _report 1 "no private folder for the signer, so a gh command that may send text went out as typed"
    exec "$_gh" "$@"
fi
trap 'rm -rf "$_dir"' EXIT

# -B: a compiled file cut short by a full disk would fail every later run.
python3 -S -E -B "${_lib%/*}/github_signature.py" "$_gh" "$_tools/github-signature.json" "$_dir" "$@"
_code=$?
[ -e "$_dir/pending" ] || exit "$_code"

if [ ! -s "$_dir/argv" ]; then
    printf 'gh: nothing was sent: the signer failed (exit %s) after reading a text that can be read only once, with no whole copy of it\n' "$_code" >&2
    _report "$_code" "a gh command failed in the signer after reading a text that can be read only once; nothing was sent"
    exit 1
fi
printf 'gh: the signer failed (exit %s), so this command runs as gh was given it, unsigned and unchecked for mentions\n' "$_code" >&2
_report "$_code" "a gh command that may send text failed in the signer and went out as gh was given it"
_sent=()
while IFS= read -r -d '' _arg; do _sent+=("$_arg"); done <"$_dir/argv"
"$_gh" "${_sent[@]}"
