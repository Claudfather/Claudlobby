#!/bin/bash
# pane_capture: the plain pane frame, with a faint hint in the input box marked
# as one.
#
# Claude Code draws its own hints in the empty box, and their words change from
# release to release. What stays is that the hint is faint (SGR 2) and typed text
# is not, so pane_capture reads the attributes and puts the hint in the form
# pane_is_held knows an empty box by. These frames ask the two together, as a
# send and the watchers do: held or not held. The rest of the frame must come
# back as a plain capture gives it, since the busy, idle, menu and limit readers
# read the same frame.
#
# Usage: bash tests/test_pane_capture.sh
#   Exit 0 = all pass, exit 1 = failures.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
TMPD="$(mktemp -d)"
trap 'rm -rf "$TMPD"' EXIT

# shellcheck source=../claudlobby/_runtime_scripts/lib-common.sh
. "$REPO_DIR/claudlobby/_runtime_scripts/lib-common.sh"
set +e

passed=0
failed=0

# same <label> <want> <got>
same() {
    if [ "$2" = "$3" ]; then
        passed=$((passed + 1))
        printf '  PASS  %s\n' "$1"
    else
        failed=$((failed + 1))
        printf '  FAIL  %s\n        want: %q\n        got:  %q\n' "$1" "$2" "$3"
    fi
}

E=$'\033'
NBSP=$'\302\240'
G="❯$NBSP"
RULE='────────────────────────────'

# The tmux of these frames: FRAME with its attributes for a capture that asks for
# them (-e), and what `capture-pane -p` prints for the same screen otherwise.
FRAME="$TMPD/frame"
plain() {
    LC_ALL=C sed -e "s/$E\\[[0-9;:]*m//g" -e "s/$E\\]8;[^$E]*$E\\\\//g" -e "s/$E(.//g" -e 's/ *$//' "$FRAME"
}
export FRAME E FAIL_E FAIL_PLAIN
_TMUX_BIN="$TMPD/tmux"
{
    echo '#!/bin/bash'
    declare -f plain
    cat <<'TMUX'
case " $* " in
    *' -e '*) [ -z "${FAIL_E:-}" ] && cat "$FRAME" ;;
    *) [ -z "${FAIL_PLAIN:-}" ] && plain ;;
esac
TMUX
} > "$_TMUX_BIN"
chmod 700 "$_TMUX_BIN"

# screen <box line> [line above the box]: a whole frame around one box line.
screen() {
    printf '%s\n' "${E}[1m● Done.${E}[0m" "${2:-${E}[2m  ⎿  a faint line of the transcript${E}[0m}" \
        "${E}[38;5;244m$RULE${E}[39m" "$1" "${E}[38;5;244m$RULE${E}[39m" "${E}[2m  ? for shortcuts${E}[0m" > "$FRAME"
}

# box <held|not held> <label> <box line> [line above the box]
box() {
    local verdict='not held'
    screen "$3" "${4:-}"
    pane_is_held "$(pane_capture sock target)" && verdict='held'
    same "$2: $1" "$1" "$verdict"
}

echo "=== a hint Claude Code draws in an empty box ==="
# The first two are box lines of a live pane, byte for byte.
box 'not held' 'the hint after an API error' "${E}[39m$G${E}[2mSend a message to try again${E}[0m${E}[39m${E}[49m"
box 'not held' 'the queued-message line of a running turn' \
    "${E}[38;5;248m$G${E}[2m${E}[39mPress up to edit queued messages${E}[0m${E}[39m${E}[49m"
box 'not held' 'the older hint after an API error' "$G${E}[2mResend your message to try again${E}[0m"
box 'not held' 'the Try suggestion' "$G${E}[2mTry \"fix typecheck errors\"${E}[0m"
box 'not held' 'a hint no list knows' "$G${E}[2mAsk for anything${E}[0m"
box 'not held' 'a hint under the cursor cell' "$G${E}[7mS${E}[0;2mend a message to try again${E}[0m"
box 'not held' 'the same, with the reset in a code of its own' "$G${E}[7mA${E}[0m${E}[2msk for anything${E}[0m"
box 'not held' 'a suggestion wider than the pane' "$G${E}[2mTry \"refactor the parser so that"

echo "=== text someone typed ==="
box 'held' 'typed text' "${G}fix the login page"
box 'held' 'one typed letter' "${G}y"
box 'held' 'one typed letter under the cursor cell' "$G${E}[7my${E}[0m"
box 'held' 'typed text with a faint suggestion behind it' "${G}fix${E}[2m typecheck errors${E}[0m"
box 'held' 'typed text behind a faint word' "$G${E}[2mfaint${E}[22m typed"
box 'held' 'typed text in a grey' "$G${E}[38;5;246mfix the login page${E}[39m"
box 'held' 'typed text in a colour spelled with a 2' "$G${E}[38;2;2;2;2;48;5;2mfix the login page${E}[0m"
box 'held' 'typed text, the line above ends faint' "$G${E}[0mfix the login page" "${E}[2m  the line above"
box 'held' 'typed text, the line above ends with 22' "${G}fix the login page" "${E}[2m  the line above${E}[22m"
# The next two are box lines of a live pane in a running turn, byte for byte:
# the glyph goes grey, the text does not.
box 'held' 'a word typed while a turn runs' "${E}[38;5;248m$G${E}[39mdraft"
box 'held' 'a block pasted while a turn runs' "${E}[38;5;248m$G${E}[39m[Pasted text #2 +13 lines]"
box 'held' 'a pasted text, drawn faint' "$G${E}[2m[Pasted text #1 +20 lines]${E}[0m"
box 'held' 'an image, drawn faint' "$G${E}[2m[Image #1]${E}[0m"

echo "=== a prompt sign that is faint too: an older prompt, not a hint ==="
box 'held' 'faint carried over from the line above: the sign is faint too, so it is no hint' \
    "${G}Ask for anything${E}[0m" "${E}[2m  the line above"
# A dialog over the conversation it dims, with no pointer line and no box of its
# own. The words have a code of their own; the sign is faint from the line above.
printf '%s\n' "${E}[1;2m● Done." "$G${E}[0;2mfix the login page" '● Fixed.' "${E}[0m$RULE" \
    '  Settings: Status' '  Esc to close' > "$FRAME"
pane_is_held "$(pane_capture sock target)"
same 'an older prompt behind a dialog, sign and words faint: held' 0 "$?"

echo "=== the rest of the frame ==="
screen "${E}[39m$G${E}[2mSend a message to try again${E}[0m"
same 'only the line of the box differs, and its words stay' \
    "$(plain | sed 's/Send a message to try again/Try "&"/')" "$(pane_capture sock target)"
screen "${G}fix${E}[2m typecheck errors${E}[0m" "$E]8;;https://example.com/a$E\\a link$E]8;;$E\\   ${E}[0m"
same 'typed text: the plain frame, a link and trailing blanks included' \
    "$(plain)" "$(pane_capture sock target)"
screen "$G${E}[2m1. Yes, try it${E}[0m"
same 'a menu whose option is faint: the plain frame' "$(plain)" "$(pane_capture sock target)"
pane_is_menu "$(pane_capture sock target)"
same '... and still a menu' 0 "$?"

echo "=== attributes that cannot be read: the plain capture ==="
screen "$G${E}[2mAsk for anything${E}[0m" "$E(0qqq$E(B"
same 'a code it does not know' "$(plain)" "$(pane_capture sock target)"
box 'not held' 'a known hint without attributes' "${G}Send a message to try again"
screen "$G${E}[2mAsk for anything${E}[0m"
same 'no capture with attributes' "$(plain)" "$(FAIL_E=1 pane_capture sock target)"
(FAIL_E=1; FAIL_PLAIN=1; pane_capture sock target)
same 'no capture at all: a failure' 1 "$?"
# #2484: before bash 5.1 (BASH_COMPAT=5.0) a here-string is a temporary file.
same 'no byte gets into a file: the hint is marked all the same' "$(pane_capture sock target)" \
    "$(trap '' XFSZ; ulimit -S -f 0; BASH_COMPAT=5.0; pane_capture sock target)"
same '... and the busy and the idle look give the same answers' 'busy busy idle' \
    "$(trap '' XFSZ; ulimit -S -f 0; BASH_COMPAT=5.0
       pane_is_busy 'esc to interrupt' && printf 'busy '
       pane_is_busy '✻ Transmogrifying…' && printf 'busy '
       pane_is_idle '❯ ' && printf 'idle')"

echo "=== a real tmux ==="
if command -v tmux >/dev/null 2>&1; then
    RT_SOCK="panecapture$$"
    rt() { tmux -L "$RT_SOCK" "$@"; }
    trap 'rt kill-server 2>/dev/null; rm -rf "$TMPD" "${TMUX_TMPDIR:-/tmp}/tmux-$(id -u)/$RT_SOCK"' EXIT
    _TMUX_BIN="$(command -v tmux)"
    # rt_screen <session>: draw FRAME in a pane 30 columns wide, so long lines wrap.
    rt_screen() {
        rt new-session -d -s "$1" -x 30 -y 14 "cat '$FRAME'; sleep 60"
        for _ in $(seq 50); do
            case "$(rt capture-pane -p -t "$1")" in *shortcuts*) return ;; esac
            sleep 0.1
        done
        same "the pane $1 is drawn" yes no
    }
    above="${E}[1;3;4;7mall${E}[0m ${E}[38;2;9;8;7;48;5;2mcolours${E}[0m ${E}[2mfaint text long enough to wrap${E}[0m  ${E}[42m   ${E}[0m"
    screen "${G}fix${E}[2m typecheck errors${E}[0m" "$above"
    rt_screen typed
    same 'typed text: the same bytes as a plain capture' \
        "$(rt capture-pane -p -t typed)" "$(pane_capture "$RT_SOCK" typed)"
    same '... also with more capture flags' \
        "$(rt capture-pane -p -t typed -S -80)" "$(pane_capture "$RT_SOCK" typed -S -80)"
    screen "$G${E}[2mAsk for anything${E}[0m" "$above"
    rt_screen hint
    same 'a faint hint: the same but for its quotes' \
        "$(rt capture-pane -p -t hint | sed 's/Ask for anything/Try "&"/')" "$(pane_capture "$RT_SOCK" hint)"
else
    echo "  SKIP: no tmux on PATH"
fi

echo ""
echo "=== $passed passed, $failed failed ==="
[ "$failed" -eq 0 ]
