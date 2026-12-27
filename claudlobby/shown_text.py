"""Whether one line of a person's words can be shown exactly as it is: no line break, nothing hidden.
And how a key of a file is named in a line that is printed."""

import re
import unicodedata

#: Between two letters U+200C is spelling, as in Persian. The others hold an emoji's parts or some letters
#: together, or say how one is drawn.
_NON_JOINER, _JOINERS = "\u200c", frozenset("\u200d\ufe0e\ufe0f")
_HIDDEN = frozenset(("Cc", "Cf", "Co", "Cs", "Zl", "Zp"))
#: Drawn as nothing, though their category doesn't say so (Unicode's Default_Ignorable_Code_Point).
_IGNORABLE = ((0x034F, 0x034F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x2065, 0x2065),
              (0x3164, 0x3164), (0xFE00, 0xFE0D), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0xE0000, 0xE0FFF))
_BLANK_BRAILLE = "\u2800"
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_.-]*")
NOT_A_NAME = "a key that is not a name"


def plain_start(key: object) -> str:
    """The start of ``key`` that is a plain name: letters, digits, ``_``, ``-`` and ``.``, 40 at most."""
    return _PLAIN_NAME.match(str(key)).group()[:40]


def shown_key(key: object) -> str:
    """``key`` as a printed line names it: its plain start, with "…" where something was cut."""
    start = plain_start(key)
    if not start:
        return NOT_A_NAME
    return start if start == str(key) else start + "…"


def _unseen(char: str) -> bool:
    return unicodedata.category(char) in _HIDDEN or any(low <= ord(char) <= high for low, high in _IGNORABLE)


def _letter(char: str) -> bool:
    return unicodedata.category(char)[:1] in ("L", "M") and not _unseen(char)


def _hidden_at(text: str, at: int) -> bool:
    if text[at] == _NON_JOINER and 0 < at < len(text) - 1 and _letter(text[at - 1]) and _letter(text[at + 1]):
        return False
    return text[at] not in _JOINERS and _unseen(text[at])


def has_hidden(text: str) -> bool:
    """A control, a line break or a character nobody can see. A code point this Python doesn't know yet is
    not hidden: a new emoji is no reason to refuse a name."""
    return any(_hidden_at(text, at) for at in range(len(text)))


def without_hidden(text: str) -> str:
    """The text without what ``has_hidden`` finds in it."""
    return "".join(char for at, char in enumerate(text) if not _hidden_at(text, at))


def something_to_see(text: str) -> bool:
    """More than spaces, joiners and loose accents."""
    return any(not (char.isspace() or char in _JOINERS or char in (_NON_JOINER, _BLANK_BRAILLE)
                    or unicodedata.category(char)[0] == "M") for char in text)
