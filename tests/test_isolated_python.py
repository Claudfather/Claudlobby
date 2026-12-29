"""The runtime scripts and the skills start Python in its isolated mode, `-I`, so that a start depends on nothing but
the script.

It holds for each start whose program is on the command line (`-c`), on standard input (`-`, or no program
at all) or a module (`-m`), in shell and in Python. A script that is started by its path is not one of them.
There is no exception: a program that needs more than Python's own modules adds it itself, as
`_editable_project_locations` in lib-common.sh does. Of a skill's pages, the fenced blocks are read.
"""

from __future__ import annotations

import re

import pytest

from tests.test_linux_root_contract import ROOT, SCRIPTS, SHELL_SEPARATORS, _command, _shell_values, _skeleton
from tests.test_linux_root_contract import shell_scripts

SKILLS = ROOT / "library/skills"
# A fenced block: how far it is indented, its fence, and its text.
BLOCK = re.compile(r"^([ \t]*)(`{3,}|~{3,})[^\n`]*\n(.*?)^[ \t]*\2[`~]*[ \t]*$", re.MULTILINE | re.DOTALL)
PYTHON = re.compile(r"(?:[\w.@/-]*/)?python(?:3(?:\.\d+)?)?")
HELD = re.compile(r"\$(?:\w*_)?(?:python|py)(?:_\w+)?", re.IGNORECASE)  # $python, $PY_BIN
# A list that begins a command in Python: what names the interpreter, then the words written out.
LISTED = re.compile(r"""(?:["'](?:[\w./-]*/)?python[\d.]*["']|\b(?:[\w.]*\.)?\w*(?:python|executable|interpreter)\)?)"""
                    r"""\s*,\s*((?:["'][^"'\n]*["']\s*,?\s*)+)""")


def _isolated(options):
    """Whether these words after Python start a program isolated; None when they start a script by its path."""
    options, isolated = list(options), False
    while options:
        word = options.pop(0)
        if re.match(r"\d*(?:[<>]|&>)", word):  # a redirection, and the file after it
            if re.fullmatch(r"\d*(?:[<>]+|&>)", word):
                options = options[1:]
            continue
        if word == "-" or re.fullmatch(r"/dev/(?:stdin|fd/\d+)", word):
            return isolated
        if not re.match(r"-[A-Za-z]", word):
            return None
        for place, letter in enumerate(word[1:], 2):
            if letter in "cm":
                return isolated
            if letter in "WX":  # the value is the rest of the word, or the next one
                options = options[1:] if place == len(word) else options
                break
            isolated = isolated or letter == "I"
    return isolated  # nothing named: the program comes on standard input


def _shell_starts(text):
    """(what is started, isolated or not) for each such start in shell text."""
    values = _shell_values(text)
    for line in _skeleton(text).split("\n"):
        for segment in SHELL_SEPARATORS.split(line):
            words = segment.split()
            for place, word in enumerate(words):
                held = word.startswith("$") and (HELD.fullmatch(word) or any(
                    PYTHON.fullmatch(value or "") for value in values.get(word[1:], ())))
                if not held and not PYTHON.fullmatch(word) or words[place - 1:place] == ["-v"]:
                    continue
                after = words[place + 1:]
                if not after:
                    before = [w for w in words[:place] if not re.match(r"[A-Za-z_]\w*=", w)]
                    if _command([*before, word]) != word:
                        continue  # the last argument of another command
                isolated = _isolated(after)
                if isolated is not None:
                    yield " ".join(words[place:place + 5]), isolated


def _listed_starts(text):
    """The same for each command that Python code writes as a list."""
    for match in LISTED.finditer(text):
        # What follows the written words is a value: the script, unless the program was named before.
        isolated = _isolated([*re.findall(r"""["']([^"'\n]*)["']""", match.group(1)), "script"])
        if isolated is not None:
            yield " ".join(match.group(0).split()), isolated


def _blocks(page):
    """The text of each fenced block of a skill's page, whatever language it names, as a shell would get it."""
    for indent, _, block in BLOCK.findall(page):
        block = re.sub(f"^{indent}", "", block, flags=re.MULTILINE)
        yield re.sub(r"(?<!<)<(\w[\w/-]*)>", r"\1", block)  # <TOOLS_DIR> is a word to fill in, no redirection


def _shell_texts():
    """{path: [shell text, ...]}: each runtime shell script, each skill's shell script, each block of a skill's page."""
    texts = {path: [text] for path, text in shell_scripts().items()}
    for path in SKILLS.rglob("*"):
        if path.suffix == ".sh":
            texts[path] = [path.read_text()]
        elif path.suffix == ".md":
            texts[path] = [*_blocks(path.read_text())]
    return texts


def _starts():
    """[(file, what is started, isolated or not)] over the runtime scripts and the skills, the Python inside shell
    text included."""
    shell, found = _shell_texts(), []
    for path in sorted([*SCRIPTS.rglob("*"), *SKILLS.rglob("*")]):
        if path in shell or path.suffix == ".py":
            for text in shell[path] if path in shell else [path.read_text()]:
                starts = [*(_shell_starts(text) if path in shell else ()), *_listed_starts(text)]
                found += [(path.relative_to(ROOT).as_posix(), *start) for start in starts]
    return found


def test_every_python_start_is_isolated():
    found = _starts()
    names = [name for name, _, _ in found]
    # Both kinds of start are read: start-bot.sh holds one of each.
    assert names.count("claudlobby/_runtime_scripts/start-bot.sh") == 2
    # And the skills: two blocks of a page, two starts in a shell script.
    assert names.count("library/skills/gws-reauth/SKILL.md") == 2
    assert names.count("library/skills/gitguardian/test.sh") == 2
    missing = [f"{name}: {start}" for name, start, isolated in found if not isolated]
    assert not missing, "start Python with -I here:\n" + "\n".join(missing)


@pytest.mark.parametrize("text, starts", [
    ("python3 -c 'import json' \"$f\"", [False]),
    ("printf x | python3 -I -c 'import json'", [True]),
    ("python3 -S -E -c \"$PROGRAM\"", [False]),
    ("python3 -SI -c \"$PROGRAM\"", [True]),
    ("python3 -c -I", [False]),  # after the program it is an argument
    ("python3 -W error -c x -I", [False]),
    ("python3 -W error -I -c x", [True]),
    ("out=$(python3 - \"$f\" 2>/dev/null <<'PY'\nimport os\nPY\n)", [False]),
    ("if ! python3 -I - \"$f\" <<'PY'\nimport os\nPY\nthen :; fi", [True]),
    ("python3 <<'PY'\nimport os\nPY", [False]),
    ("printf x | python3", [False]),
    ("python3 -m json.tool", [False]),
    ("timeout 5 /usr/bin/python3 \\\n    -S \\\n    -c x", [False]),
    ("\"${CLAUDLOBBY_NATIVE_PYTHON-python3}\" - x <<'PY'\nPY", [False]),
    ("\"$python\" -I -S -c x", [True]),
    ("tool=/usr/bin/python3\n\"$tool\" -c x", [False]),
    ("env A=b \"$PY_BIN\" -c x", [False]),
    # no start, or a script started by its path
    ("python3 -S -E \"$LIB_DIR/plane-lookup.py\" --root x", []),
    ("\"$python\" \"$LIB_DIR/caller.py\" each", []),
    ("command -v python3 >/dev/null 2>&1 || exit 0", []),
    ("[ -n \"$PY_BIN\" ] || exit 1", []),
    ("probe_with \"$python\"", []),
    ("# python3 -c x", []),
    ("echo 'python3 -c x'", []),
])
def test_what_counts_as_a_start_in_shell(text, starts):
    assert [isolated for _, isolated in _shell_starts(text)] == starts


@pytest.mark.parametrize("text, starts", [
    ('run([sys.executable, "-c", code])', [False]),
    ('run([sys.executable, "-I", "-B", "-c", code])', [True]),
    ('run([str(python), "-S",\n     "-m", "json.tool"])', [False]),
    ('return ["uvx", spec, "python", "-c", ""]', [False]),
    ('run([sys.executable, "-S", "script.py"])', []),
    ('run([sys.executable, str(path), "each"])', []),
    ('run([sys.executable, "-S", str(path), "each"])', []),
])
def test_what_counts_as_a_start_in_python(text, starts):
    assert [isolated for _, isolated in _listed_starts(text)] == starts


@pytest.mark.parametrize("page, starts", [
    ("```bash\npython3 -c x\n```\n", [False]),
    ("```\ncurl x | python3 -m json.tool\n```\n", [False]),
    ("~~~sh\npython3 -I -c x\n~~~\n", [True]),
    ("```bash\npython3 -c x\n```\nThen:\n```bash\npython3 -I -c x\n```\n", [False, True]),
    # in a list the block is indented, the here-document's last line too
    ("1. Look:\n   ```bash\n   python3 -I <<'EOF'\n   import os\n   EOF\n   python3 -c x\n   ```\n", [True, False]),
    # a script started by its path, with a word to fill in; the text around the blocks
    ("```bash\npython3 <TOOLS_DIR>/run.py\n```\n", []),
    ("Never write `python3 -c x`.\n", []),
])
def test_what_is_read_of_a_skills_page(page, starts):
    assert [isolated for block in _blocks(page) for _, isolated in _shell_starts(block)] == starts
