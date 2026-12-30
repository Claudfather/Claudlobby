#!/usr/bin/env python3
"""What the PreToolUse guards ask of jq, for a computer that has none. Stdlib, Python 3.9.

Called with the guard's own jq arguments and the same standard input, it prints
the same bytes, but for malformed text and the way it writes an unusual number. It knows the
filters in FILTERS, which are the guards' own, and no other: anything else ends
with an error, and a guard records that as it records a jq that fails.
"""

from __future__ import annotations

import json
import sys

_LARGEST = sys.float_info.max


def _field(value, *names):
    """`.a.b // empty`: None for a missing, null or false value; an error where jq has one."""
    for name in names:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError(f"no .{name} in a {type(value).__name__}")
        value = value.get(name)
    return None if value is False else value


def _integer(digits):
    """An integer of any length. A very long one is a rounded number, no larger than the largest, as in jq."""
    return int(digits) if len(digits) < 4_000 else max(-_LARGEST, min(_LARGEST, float(digits)))


def _answer(**decision):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", **decision}}


#: Each filter of the guards, as they write it -> its result for the input and the named arguments. None prints nothing.
FILTERS = {
    ".tool_name // empty": lambda value, _: _field(value, "tool_name"),
    '.tool_name // ""': lambda value, _: _field(value, "tool_name") or "",
    ".cwd // empty": lambda value, _: _field(value, "cwd"),
    ".tool_input.command // empty": lambda value, _: _field(value, "tool_input", "command"),
    'if .tool_name == "Bash" then .tool_input.command // empty else empty end': lambda value, _: (
        _field(value, "tool_input", "command") if _field(value, "tool_name") == "Bash" else None),
    '{hookSpecificOutput:{hookEventName:"PreToolUse",permissionDecision:"deny",permissionDecisionReason:($r|rtrimstr("\\n"))}}':
        lambda _, args: _answer(permissionDecision="deny", permissionDecisionReason=args["r"].removesuffix("\n")),
    '{hookSpecificOutput:{hookEventName:"PreToolUse",updatedInput:.}}': lambda value, _: _answer(updatedInput=value),
    ".tool_input": lambda value, _: value.get("tool_input"),
    ".": lambda value, _: value,
    '{detail: ($detail|rtrimstr("\\n")|.[:2000])}': lambda _, args: {"detail": args["detail"].removesuffix("\n")[:2000]},
    "{detail: $detail}": lambda _, args: {"detail": args["detail"]},
    '{kinds: ($k | split(","))}': lambda _, args: {"kinds": args["k"].split(",") if args["k"] else []},
    "{row: $row, cli: $cli}": lambda _, args: {"row": args["row"], "cli": args["cli"]},
}


def main(argv: list[str]) -> int:
    flags, args, rest = argv[0][1:] if argv[0].startswith("-") else "", {}, list(argv)
    if flags:
        rest.pop(0)
    while rest[0] in ("--arg", "--rawfile"):
        # The guards name standard input as the only file.
        args[rest[1]] = rest[2] if rest[0] == "--arg" else sys.stdin.buffer.read().decode("utf-8", "replace")
        del rest[:3]
    [name] = rest
    text = "" if "n" in flags else sys.stdin.buffer.read().decode("utf-8-sig", "replace")
    result = FILTERS[name](None if "n" in flags else json.loads(text, parse_int=_integer), args)
    if result is None and name != ".tool_input":
        return 0
    if "r" in flags and isinstance(result, str):
        said = result
    else:
        layout = {"separators": (",", ":")} if "c" in flags else {"indent": 2}
        # jq escapes the delete character, which JSON lets stand.
        said = json.dumps(result, ensure_ascii=False, sort_keys="S" in flags, **layout).replace("\x7f", "\\u007f")
    # Half of a surrogate pair is no character: it prints as the mark for one that cannot be read.
    sys.stdout.buffer.write((said + "\n").encode("utf-16", "surrogatepass").decode("utf-16", "replace").encode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
