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
# a post, records it on the Plane and runs gh. It writes "started" to descriptor 3
# once gh runs. When it ends without that word it never reached gh (a bug, a
# missing identity file, no python3), so the command is sent here, with the same
# login, and the failure is reported once: one line for the bot and one
# script_error on the Plane. The signer never costs a post.
#
# The signer can fail after it has read the text, and standard input, a pipe,
# <(…) and a FIFO can be read only once. So nothing is read twice:
#   - a private folder holds what the signer reads. Each file it reads becomes a
#     copy there, and it writes the command with the copies in place to `argv`
#     there before it reads on. That command is the one sent here.
#   - standard input that an argument says gh reads is held, byte for byte, in an
#     unlinked file opened twice: once for the signer and once for the command
#     sent here, each from its start. Any other standard input is left alone.
# Without a folder, the signer reads no file and the command goes out as typed.

set -u

_gh="${1:?Usage: gh-post.sh <gh> <tools directory> <gh arguments...>}"
_tools="${2:?Usage: gh-post.sh <gh> <tools directory> <gh arguments...>}"
shift 2
_lib="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

_reads="" _before=""
for _arg in "$@"; do
    case "$_arg" in
    - | /dev/stdin | /dev/fd/0 | /proc/self/fd/0)
        case "$_before" in --body-file | --notes-file | --input | -*F) _reads=1 ;; esac
        ;;
    *[[:space:]]*) ;; # text, whatever it ends with
    --body-file=- | --notes-file=- | --input=- | -[!-]*F- | -F- | -*F=-) _reads=1 ;;
    *=@- | */dev/stdin | */dev/fd/0 | */proc/self/fd/0) _reads=1 ;;
    esac
    _before="$_arg"
done

_dir="$(mktemp -d "${TMPDIR:-/tmp}/gh-post.XXXXXX" 2>/dev/null)" || _dir=""
[ -n "$_dir" ] && trap 'rm -rf "$_dir"' EXIT
_stdin=own
if [ -n "$_reads" ] && [ -n "$_dir" ]; then
    cat >"$_dir/stdin" || printf 'gh: standard input could not be held whole, so what was held goes out\n' >&2
    exec 7<"$_dir/stdin" 8<"$_dir/stdin"
    rm -f "$_dir/stdin"
    _stdin=held
fi

exec 5>&1
if [ "$_stdin" = held ]; then
    _word="$(python3 -S -E "${_lib%/*}/github_signature.py" "$_gh" "$_tools/github-signature.json" "$_dir" held "$@" \
        3>&1 1>&5 5>&- <&7 7<&- 8<&-)"
else
    _word="$(python3 -S -E "${_lib%/*}/github_signature.py" "$_gh" "$_tools/github-signature.json" "$_dir" own "$@" \
        3>&1 1>&5 5>&-)"
fi
_code=$?
exec 5>&-
[ "$_word" = started ] && exit "$_code"

printf 'gh: the signer failed (exit %s), so this command runs as gh was given it, unsigned and unchecked for mentions\n' "$_code" >&2
(
    unset GH_TOKEN GITHUB_TOKEN
    # shellcheck source=lib-common.sh
    . "$_lib/lib-common.sh" &&
        emit_script_error "${BOT_DIR:-}" "gh-post.sh" "$_code" "a gh command that may send text failed in the signer and went out as gh was given it"
) </dev/null >/dev/null 2>&1 7<&- 8<&- &
_sent=("$@")
if [ -n "$_dir" ] && [ -s "$_dir/argv" ]; then
    _sent=()
    while IFS= read -r -d '' _arg; do _sent+=("$_arg"); done <"$_dir/argv"
fi
if [ "$_stdin" = held ]; then
    "$_gh" "${_sent[@]}" <&8 7<&- 8<&-
else
    "$_gh" "${_sent[@]}"
fi
