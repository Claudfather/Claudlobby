"""Read a list of keys that a person pasted: YAML, TOML or ``.env`` (#3404).

The text does not say which of the three it is, and the libraries for YAML and TOML turn a value such as ``0123`` or ``yes``
into something else. A value that can be saved is one line, so one reader takes the lines of all three as they stand.

What it leaves out it names by the line's number and a reason, never by the text: a line that is no name with a value can be
a key. What stands under a heading is left out too, since it can be meant for one bot alone, and here all goes to one place.
Only the heading ``keys`` says nothing of the kind.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re

from . import dotenv

UNREAD = "no name with a value"
SEVERAL_LINES = "a value of more than one line"
UNCLEAR = "a value that cannot be told as it is written"
POINTS = "a value that points at another one"
NOT_A_NAME = "a name that no key can have"
TWICE = "different values for one name"
UNDER_A_HEADING = "under a heading, which can mean one bot alone"

_LINE = re.compile(r"\s*(?:export\s+)?(?P<quote>['\"]?)(?P<name>[A-Za-z_][\w.-]*)(?P=quote)\s*(?P<sign>=|:(?=\s|$))(?P<rest>.*)")
#: A heading in TOML. YAML's is a name without a value, with lines under it that stand further in.
_HEADING = re.compile(r"\s*(\[+[^\[\]]*\]+)\s*(?:#.*)?")
_PLAIN_HEADING = "keys"
_SINGLE = re.compile(r"'([^']*)'(?:\s+#.*)?")
_DOUBLE = re.compile(r'"((?:[^"\\]|\\.)*)"(?:\s+#.*)?')
#: Another variable, or a command whose output a shell would put there.
_ELSEWHERE = re.compile(r"\$\w+|\$\{.*\}|\$\(.*\)|`.*`")
#: What YAML gives a meaning of its own at the start of a value without quotes, and inside one.
_YAML_MEANS = re.compile(r"[\[\]{},&*!|>%@`]|[-?:]\s|.*:(?:\s|$)")


@dataclass(frozen=True)
class LeftOut:
    """Lines that give no value to save: the first and the last of a stretch, or each one that gives the same name."""

    lines: tuple[int, ...]
    why: str


@dataclass
class Pasted:
    #: The values, by name, and the number of the line that each one is in.
    values: dict[str, str] = field(default_factory=dict, repr=False)
    line: dict[str, int] = field(default_factory=dict)
    #: The names whose value was followed by `` #`` and more, which was taken for a comment.
    cut: set[str] = field(default_factory=set)
    left: list[LeftOut] = field(default_factory=list)


def read(text: str) -> Pasted:
    lines = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    pasted = Pasted()
    found: dict[str, dict[int, str]] = {}
    at = 0
    while at < len(lines):
        first, line = at, lines[at]
        at += 1
        if _says_nothing(line) or line.rstrip() == "---" and all(map(_says_nothing, lines[:first])):
            continue
        under = _under(lines, first)
        if under is not None:
            if under > first:
                pasted.left.append(LeftOut((first + 1, under + 1), UNDER_A_HEADING))
                at = under + 1
            continue
        match = _LINE.fullmatch(line)
        if match is None:
            pasted.left.append(LeftOut((first + 1,), UNREAD))
            continue
        name, sign, rest = match["name"], match["sign"], match["rest"]
        last = _ends_at(lines, first, sign, rest)
        if last > first:
            pasted.left.append(LeftOut((first + 1, last + 1), SEVERAL_LINES))
            at = last + 1
            continue
        value, cut = _value(sign, rest)
        if value == "":
            continue
        why = (UNCLEAR if value is None else POINTS if _ELSEWHERE.fullmatch(value) else
               NOT_A_NAME if dotenv.name_refusal(name) else None)
        if why:
            pasted.left.append(LeftOut((first + 1,), why))
            continue
        found.setdefault(name, {})[first + 1] = value
        pasted.cut |= {name} if cut else set()
    for name, given in found.items():
        if len({*given.values()}) > 1:
            pasted.left.append(LeftOut(tuple(given), TWICE))
        else:
            pasted.line[name], pasted.values[name] = next(iter(given.items()))
    pasted.cut &= {*pasted.values}
    pasted.left = _together(pasted.left)
    return pasted


def _says_nothing(line: str) -> bool:
    return not line.strip() or line.lstrip().startswith("#")


def _under(lines: list[str], first: int) -> int | None:
    """The place of the last line that stands under the heading in line ``first``: that line itself when the heading says
    nothing of whom its keys are for, or has nothing under it. None when the line is no heading."""
    def last_of(under) -> int:
        return next((at for at in reversed(under) if not _says_nothing(lines[at])), first)

    line, after = lines[first], range(first + 1, len(lines))
    if line.rstrip() in ("---", "..."):  # another text of its own
        return last_of(after)
    if heading := _HEADING.fullmatch(line):
        if re.fullmatch(rf"\[\s*{_PLAIN_HEADING}\s*\]", heading[1]):
            return first
        return last_of(range(first + 1, next((at for at in after if _HEADING.fullmatch(lines[at])), len(lines))))
    match, depth = _LINE.fullmatch(line), _depth(line)
    if match is None or match["sign"] == "=" or _value(":", match["rest"])[0] != "":
        return None
    if match["name"] == _PLAIN_HEADING:
        return first
    return last_of(range(first + 1, next(
        (at for at in after if not _says_nothing(lines[at]) and _depth(lines[at]) <= depth), len(lines))))


def _ends_at(lines: list[str], first: int, sign: str, rest: str) -> int:
    """The place of the last line that the value of line ``first`` goes on in: that line itself for a value of one line."""
    value = rest.strip()
    for mark in ("'''", '"""', "'", '"'):
        if value.startswith(mark):
            if mark in value[len(mark):] or value == mark * 2:
                return first
            return next((at for at in range(first + 1, len(lines)) if mark in lines[at]), first)
    last = first
    for at in range(first + 1, len(lines)) if value else ():
        line = lines[at]
        if line.strip():
            if _depth(line) <= _depth(lines[first]) or line.lstrip().startswith("#") or sign == "=" and _LINE.fullmatch(line):
                break
            last = at
    return last


def _depth(line: str) -> int:
    return len(line) - len(line.lstrip())


def _value(sign: str, rest: str) -> tuple[str | None, bool]:
    """The value that stands behind ``sign``, "" for none, or None when it cannot be told, and whether something behind it
    was taken for a comment that may be part of it."""
    value = rest.strip()
    if value[:1] in ("'", '"'):
        match = (_SINGLE if value[0] == "'" else _DOUBLE).fullmatch(value)
        if match is None or value[0] == '"' and re.search(r"\\[^\"\\]", match[1].replace(r"\\", "")):
            return None, False
        return match[1] if value[0] == "'" else re.sub(r"\\(.)", r"\1", match[1]), False
    value, *comment = re.split(r"\s#", rest, maxsplit=1)
    value = value.strip()
    if sign == ":":
        unclear, value = _YAML_MEANS.match(value), "" if value in ("~", "null", "Null", "NULL") else value
    else:
        unclear = value[:1] in ("[", "{")
    return None if unclear else value, bool(comment and value)


def _together(left: list[LeftOut]) -> list[LeftOut]:
    """``left`` in the order of the text, with lines that follow each other and have one reason as one stretch."""
    joined: list[LeftOut] = []
    for one in sorted(left, key=lambda one: one.lines):
        before = joined[-1] if joined else None
        if before and one.why == before.why == UNREAD and one.lines[0] == before.lines[-1] + 1:
            joined[-1] = LeftOut((before.lines[0], one.lines[-1]), UNREAD)
        else:
            joined.append(one)
    return joined
