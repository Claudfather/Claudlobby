#!/bin/bash
# gh-post.sh — run a gh command that may send text to GitHub through the signer.
#
#   gh-post.sh <real gh> <the bot's tools directory> <gh arguments...>
#
# The composed tools/gh wrapper execs this for `pr` and `issue` create, comment
# and review, an edit with a title or body, `release create`, and a `gh api` call
# that may write. The wrapper has already chosen the login, so this file and
# everything it starts use it as is.
#
# claudlobby/github_signature.py does the work: it applies the mention rule, signs
# a post, records it on the Plane and runs gh. It writes "started" to descriptor 3
# once gh runs. When it ends without that word it never reached gh (a bug, a
# missing identity file, no python3), so the command is sent here exactly as typed,
# with the same login and the same standard input, and the failure is reported
# once: one line for the bot and one script_error on the Plane. The signer never
# costs a post.
#
# A standard input that gh would read as the text is held in a variable, because
# the signer can fail after reading it. It is read only when an argument says that
# gh reads it: any other command keeps the one it was given.

set -u

_gh="${1:?Usage: gh-post.sh <gh> <tools directory> <gh arguments...>}"
_tools="${2:?Usage: gh-post.sh <gh> <tools directory> <gh arguments...>}"
shift 2
_lib="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

_reads="" _held="" _before=""
for _arg in "$@"; do
    case "$_arg" in
    -) case "$_before" in --body-file | --notes-file | --input | -*F) _reads=1 ;; esac ;;
    --body-file=- | --notes-file=- | --input=- | -[!-]*F- | -F- | -*F=-) _reads=1 ;;
    *[[:space:]]*) ;; # text, whatever it ends with
    *=@-) _reads=1 ;;
    esac
    _before="$_arg"
done
if [ -n "$_reads" ]; then
    _held="$(cat && printf x)" # the x keeps the trailing newlines that $( ) drops
    _held="${_held%x}"
fi

_run() { # run a command with the standard input that gh was given
    if [ -n "$_reads" ]; then
        printf '%s' "$_held" | "$@"
    else
        "$@"
    fi
}

exec 5>&1
_word="$(_run python3 -S -E "${_lib%/*}/github_signature.py" "$_gh" "$_tools/github-signature.json" "$@" 3>&1 1>&5 5>&-)"
_code=$?
exec 5>&-
[ "$_word" = started ] && exit "$_code"

printf 'gh: the signer failed (exit %s), so this command runs as typed, unsigned and unchecked for mentions\n' "$_code" >&2
(
    unset GH_TOKEN GITHUB_TOKEN
    # shellcheck source=lib-common.sh
    . "$_lib/lib-common.sh" &&
        emit_script_error "${BOT_DIR:-}" "gh-post.sh" "$_code" "a gh command that may send text failed in the signer and went out as typed"
) </dev/null >/dev/null 2>&1 &
_run "$_gh" "$@"
