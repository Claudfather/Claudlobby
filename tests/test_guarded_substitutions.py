"""A `$( )` whose no the line takes says so without a script_error, on bash 3.2 too (#1707).

`x=$(f) || x=""` takes the no of `f`: nothing is wrong, and bash 5 records nothing. Bash 3.2, /bin/bash
on macOS, runs the inherited error trap inside the `$( )` before the line can take the no, and a critical
script_error is on record. tests/test_expected_no.py runs the functions where a no is an everyday answer.
Here the scripts are read, so that the form cannot come back anywhere.

The rule, for code that runs with the error trap set: where `||`, `&&`, `if`, `while` or `!` takes the no
of a `$( )`, that `$( )` begins with `trap - ERR;`. A guard inside, `$(cmd || true)`, is as quiet, but it
changes the exit code, so it fits only where nobody reads that.

That counts for one outside program alone too: bash 3.2 turns some of those `$( )` into the program, with
no trap left to run, but not inside another `$( )` or in `bash -c`.

Not asked for:
- a text tool that reads a pipe, and a function that never returns anything but 0;
- FAULTS: a no from these is a broken install, and a Mac may record it.

What it does not see: a bare `x=$(f)` in a function whose caller takes the no, a `< <(f)`, a function
called through a variable, and text handed to another shell.
"""

import collections
import re
import subprocess
from types import SimpleNamespace

import pytest

from tests.test_bash_parse import LIB_SCRIPTS, _BraceScan

BASH = "/bin/bash"

# A no from these means that there is no scratch file, no data root, no such fleet, a bot.conf that names no
# socket, or no jq, openssl or checksum tool.
FAULTS = set("mktemp safe_mktemp resolve_fleet_dir resolve_bots_dir declared_bots_strict _fleet_of tmux_socket_for_bot "
             "bot_conf_get_path sysctl_bin jq openssl b64url shasum sha256sum".split())
# These have no `return 1`, but what they run last can say no, and that is their answer.
ANSWERS = {"pane_capture", "stat_mtime", "_compact_guard"}
# It runs on Linux only, and no shell may stand between it and the program that adopts the session.
LINUX_ONLY = {"bot_session_spawn"}

KEYWORDS = set("if elif while until then do else fi done esac { } ! time".split())
NEVER_NO = set("= printf echo true : pwd date basename dirname uname id trap shift local exit".split())
TEXT_TOOLS = set("cut tr sort uniq wc head tail sed awk".split())
WRAPPERS = set("command env nice timeout with_timeout".split())
TOKEN = re.compile(r"\n|;;|[;()]|\|\||&&|\d*[<>]+&?|&>+|\|&?|&|[^\s;|&()<>]+")
FUNCTION = re.compile(r"(?ms)^( *)([A-Za-z_]\w*)\(\) *[{(](?:[^\n]*[)}] *(?:#[^\n]*)?$|.*?^\1[})])")
OWN_NO = re.compile(r"\b(?:return|exit)\s+(?!0\b)[\"$\d]")
COMMENT = re.compile(r"(?m)(^|\s)#.*$")


class Reader(_BraceScan):
    """Follows a script's quoting, and keeps what stands inside what."""

    OPENERS = {"single": ("'",), "ansi": ("$'",), "double": ('"',), "param": ("${",), "arith": ("$((", "(("),
               "code": ("$(", "`"), "comment": ("",), "heredoc_bodies": ("",)}

    def __init__(self, text):
        super().__init__(text)
        self.open = [[]]
        super().code(0, (), None)

    def nested(self, kind, start, *rest):
        self.open.append([])
        end = getattr(super(), kind)(start, *rest)
        opener = next(o for o in self.OPENERS[kind] if self.text.endswith(o, 0, start))
        self.open[-2].append(SimpleNamespace(kind=kind, begin=start - len(opener), start=start, end=end,
                                             spans=self.open.pop()))
        return end


for _kind in Reader.OPENERS:
    setattr(Reader, _kind, lambda self, *args, _kind=_kind: self.nested(_kind, *args))


def _substitutions(spans):
    for span in spans:
        if span.kind == "code":
            yield span
        elif span.kind != "heredoc_bodies":
            yield from _substitutions(span.spans)


def _statements(text, start, end, spans):
    """The statements of a stretch of code. Each is a list of pipelines, joined by && and ||; a pipeline
    knows its commands and whether the line takes its no."""
    flat = list(text[start:end])
    for span in spans:
        blank = " " if span.kind in ("comment", "heredoc_bodies") else "@"
        flat[span.begin - start:span.end - start] = blank * (span.end - span.begin)
    flat = re.sub(r"\\(.)", "@@", "".join(flat).replace("\\\n", "  "))
    waiting = collections.deque(sorted(_substitutions(spans), key=lambda span: span.start))

    def command():
        return SimpleNamespace(words=[], redirected=False, inside=[])

    statements, statement, pipeline = [], [], [command()]
    condition = negated = joined = False
    for match in TOKEN.finditer(flat + "\n"):
        token, current = match.group(), pipeline[-1]
        if token == "\n" and joined:
            continue
        joined = token in ("||", "&&", "|", "|&")
        if token in ("|", "|&"):
            pipeline.append(command())
        elif token in ("||", "&&", "\n", ";", ";;", "&", "(", ")"):
            if any(one.words or one.redirected for one in pipeline):
                statement.append(SimpleNamespace(commands=pipeline,
                                                 taken=condition or negated or token in ("||", "&&")))
            pipeline, negated = [command()], False
            if statement and not joined:
                statements.append(statement)
                statement = []
        elif re.match(r"\d*[<>]|&>", token):
            current.redirected = True
        elif not current.words and token in KEYWORDS:
            condition = token in ("if", "elif", "while", "until") or condition and token not in ("then", "do")
            negated = token == "!"
        else:
            current.words.append(token)
            while waiting and waiting[0].start < start + match.end():
                current.inside.append(waiting.popleft())
    return statements


def _asks(words):
    """The command that a line of words runs, past assignments and wrappers."""
    words = [word for word in words if not re.match(r"[A-Za-z_]\w*\+?=", word)]
    while len(words) > 1 and words[0] in WRAPPERS:
        if words[0] == "command" and words[1] in ("-v", "-V"):
            return "command -v"
        words.pop(0)
        while len(words) > 1 and re.fullmatch(r"-.*|[\d.@]+[smh]?|\$\w+", words[0]):
            words.pop(0)
    if words[:1] == ["date"] and any(word[:2] in ("-d", "-j", "-r") for word in words):
        return "date -d"
    return words[0] if words else "="


def _resets(statement):
    return statement[0].commands[0].words[:3] == ["trap", "-", "ERR"]


def _loud(statements, functions):
    """The commands in a `$( )` whose no sets off bash 3.2's trap in there."""
    loud = []
    for statement in statements:
        if _resets(statement):
            break
        if statement[-1].taken:
            continue
        for place, one in enumerate(statement[-1].commands):
            asked = _asks(one.words)
            if not (asked in NEVER_NO or asked in FAULTS or place and asked in TEXT_TOOLS
                    or asked in functions and asked not in ANSWERS and not functions[asked]):
                loud.append(asked if "@" not in asked else "a program named by a variable")
    return loud


def _visit(text, statements, taken, functions):
    for statement in statements:
        for pipeline in statement:
            for inner in (inner for one in pipeline.commands for inner in one.inside):
                inside = _statements(text, inner.start, inner.end - 1, inner.spans)
                guarded = taken or pipeline.taken
                loud = _loud(inside, functions) if guarded else []
                if loud:
                    yield inner.start, ", ".join(loud)
                yield from _visit(text, inside, guarded and not (inside and _resets(inside[0])), functions)


def loud_places(texts):
    """[(script, line, what says no)] of every `$( )` that breaks the rule, in the code of `texts` that runs
    with the trap set: a script that sets it, and every function reached from there."""
    bodies, top = collections.defaultdict(list), {}
    for name, text in texts.items():
        rest = list(text)
        for match in FUNCTION.finditer(text):
            bodies[match[2]].append((name, match.start(), match.end()))
            rest[match.start():match.end()] = " " * (match.end() - match.start())
        top[name] = COMMENT.sub("", "".join(rest))
    code = {function: "\n".join(COMMENT.sub("", texts[name][a:b]) for name, a, b in places)
            for function, places in bodies.items()}
    armed = {name for name, text in top.items() if re.search(r"\binstall_error_trap\b", text)}
    reached, ahead = set(), [top[name] for name in armed]
    while ahead:
        called = {word for word in re.findall(r"[A-Za-z_]\w*", ahead.pop()) if word in code} - reached
        reached |= called
        ahead += [code[function] for function in called]
    functions = {function: bool(OWN_NO.search(text)) for function, text in code.items()}
    found = []
    for name, text in texts.items():
        statements = _statements(text, 0, len(text), Reader(text).open[0])
        for at, what in _visit(text, statements, False, functions):
            around = {function for function, places in bodies.items() if any(
                name == where and a <= at < b for where, a, b in places)}
            if (around & reached and not around & LINUX_ONLY) if around else name in armed:
                found.append((name, text.count("\n", 0, at) + 1, what))
    return found


def test_a_no_that_the_line_takes_is_quiet_on_bash_32():
    found = loud_places({path.name: path.read_text() for path in LIB_SCRIPTS})
    assert not found, ("On a Mac each of these records a script_error for a no that its line takes. Begin the "
                       "$( ) with `trap - ERR;`:\n"
                       + "\n".join(f"  {name}:{line}: {what}" for name, line, what in found))


SHAPES = [
    ("x=$(no) || x=", True),
    ("x=$(no) && x=y", True),
    ("if x=$(no); then :; fi", True),
    ("if ! x=$(no); then :; fi", True),
    ("while x=$(no); do :; done", True),
    ('[ "$(no)" = y ] || :', True),
    ('x="$(no)" || x=', True),
    ("x=$(\n    no\n) || x=", True),
    ("x=$(yes; no) || x=", True),
    ("x=$(yes && no) || x=", True),
    ("x=$(grep -q a /dev/null 2>/dev/null) || x=", True),
    ("x=$(yes | grep a) || x=", True),
    ('x=$(printf %s "$(no)") || x=', True),
    ("x=$(grep -q a /dev/null) || x=", True),
    ("x=$(trap - ERR; grep -q a /dev/null) || x=", False),
    ("x=$(trap - ERR; no) || x=", False),
    ('x=$(trap - ERR; printf %s "$(no)") || x=', False),
    ("x=$(no || true) || x=", False),
    ("x=$(no || exit $?) || x=", False),
    ("x=$(no || yes) || x=", False),
    ("x=$(yes) || x=", False),
    ("x=$(yes | sed -n 1p) || x=", False),
    ("x=$(yes)  # || $(no)", False),
    ("x='$(no) || y'", False),
]
SETUP = "no() { return 1; }\nyes() { printf y; }\n"


@pytest.mark.parametrize("line, loud", SHAPES, ids=[line.replace("\n", " ") for line, _ in SHAPES])
def test_the_reader_and_bash_agree(line, loud, tmp_path):
    assert bool(loud_places({"a.sh": f"install_error_trap a\n{SETUP}{line}\n"})) == loud
    fired = tmp_path / "fired"
    done = subprocess.run([BASH, "-c", f'{SETUP}set -Eeuo pipefail; trap \'echo no >> "$0"\' ERR\n{line} || :\n'
                           'printf %s "${BASH_VERSINFO[0]}"', fired], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert fired.exists() == (loud and done.stdout == "3")


def test_the_reader_keeps_to_code_that_runs_with_the_trap_set():
    line = "x=$(no) || x=\n"
    library = f"{SETUP}asked() {{\n    {line}}}\nleft() {{\n    {line}}}\n"
    assert loud_places({"lib.sh": library, "a.sh": "install_error_trap a\nasked\n", "b.sh": line}) == [
        ("lib.sh", 4, "no")]
