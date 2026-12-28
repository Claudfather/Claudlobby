"""Whether one line of a person's words can be shown exactly as it is: no line break, nothing hidden.
And how a key, a value and a mistake of a file are named in a line that is printed."""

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
#: A key that begins like this was made by a program, not chosen by anybody: it names nothing.
_GENERATED = re.compile(r"gh[oprsu]_|github_pat_|xox[abposr]-|sk-|AKIA|[0-9]{5,}:")
NOT_A_NAME = "a key that is not a name"
#: The parts of a path that are no name.
_PATH_SIGNS = frozenset(("", "~", ".", "..", "*", "**"))


def plain_start(key: object) -> str:
    """The start of ``key`` that is a plain name: letters, digits, ``_``, ``-`` and ``.``, 40 at most."""
    return _PLAIN_NAME.match(str(key)).group()[:40]


def shown_key(key: object) -> str:
    """``key`` as a printed line names it: its plain start, with "…" where something was cut."""
    start = plain_start(key)
    if not start or _GENERATED.match(str(key)):
        return NOT_A_NAME
    return start if start == str(key) else start + "…"


def shown_path(path: str) -> str:
    """``path`` as a printed line names it: its parts as long as each is a plain name, and "…" for the rest."""
    shown = []
    for part in path.split("/"):
        whole = part in _PATH_SIGNS or shown_key(part) == part
        shown.append(part if whole else ("" if _GENERATED.match(part) else plain_start(part)) + "…")
        if not whole:
            break
    return "/".join(shown)


def shown_shape(value: object) -> str:
    """What ``value`` is, not what it holds: a mapping by its keys, all else by its kind."""
    if isinstance(value, dict):
        keys = ", ".join(sorted(map(shown_key, value)))
        return f"a mapping with the key{'s' if len(value) > 1 else ''} {keys}" if value else "an empty mapping"
    if isinstance(value, list):
        return f"a list of {len(value)}" if value else "an empty list"
    if isinstance(value, str):
        return "a text" if value else "an empty text"
    if value is None or isinstance(value, bool):
        return {None: "nothing", True: "true", False: "false"}[value]
    return "a number" if isinstance(value, (int, float)) else f"a {type(value).__name__}"


#: What PyYAML says of a mistake, as long as it quotes no more of the file than one character. An alias and a tag
#: are quoted whole; a word in <> is the parser's own.
_PARSER_WORDS = re.compile(r"""(?:[^'"]|'(?:<[a-z ]+>|\\?[^'])'|"'")*""")
#: The mistakes that PyYAML names by a word of the file, or by too little, and what is said of them here.
_FIXED_WORDS = {
    "found undefined alias": "an alias that nothing defines",
    "second occurrence": "an anchor that is defined twice",
    ("could not determine a constructor for the tag", "found undefined tag handle"): "a tag that is not known here",
    "duplicate tag handle": "a tag handle that is defined twice",
}


def file_of(error: Exception, read: object) -> str:
    """The file a YAML error stands in: the one the parser names, or ``read`` where it was given a text."""
    at = error if hasattr(error, "position") else getattr(error, "problem_mark", None)
    name = getattr(at, "name", "<")
    return str(read) if name.startswith("<") else name


def shown_error(error: Exception, above: str = "") -> str:
    """An error as a printed line says it. A YAML error quotes the line it stands on: here what is wrong and where.
    ``above`` is what stands in the file before the text that was read, so that the place is the file's."""
    if hasattr(error, "position"):  # a character that YAML refuses: no line is counted yet
        return f"{error.reason}, position {len(above) + error.position + 1}"
    if not hasattr(error, "problem"):
        return str(error)
    problem, mark = error.problem or "", error.problem_mark
    said = [words for start, words in _FIXED_WORDS.items() if problem.startswith(start)]
    if not said and problem and _PARSER_WORDS.fullmatch(problem):
        said = [problem]
    if mark:
        line = above.count("\n") + mark.line + 1
        said = [*said, f"line {line}, column {mark.column + 1}"]
    return ", ".join(said) or "not readable as YAML"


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
