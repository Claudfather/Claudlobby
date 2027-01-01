"""#903 — one source of truth for the fleet's event-type vocabulary.

`SYSTEM_EVENT_SEVERITY` (claudlobby/plane/registries.py) is what the plane
stamps severity from at ingest. A type it lacks still ingests, with NULL
severity: `event list --critical`, a bot's brief and fleet-pulse's reads can
never show it, and registering it later does not re-stamp the rows already
stored. So the gate sits on everything that names a type:

  a. every literal type a runtime shell script, or a shell block in the
     library, hands a shell writer is a registry key, every call whose type
     is a variable is listed below with the values it can take, and no other
     place in those texts names a writer (a call the scan cannot read either
     never runs or records a type nothing checks);
  b. every hand-built system row and every Python writer's literal type is a
     registry key;
  c. (fleet-pulse's two critical lists are checked by an existing test,
     tests/test_service_is_crash_looping.py: every type they list is critical);
  d. every type the event tables of the observability protocol, the
     fleet-pulse skill and the observability guide name is a registry key,
     and a table labelled critical lists exactly the critical types.

Every gate reads files with the standard library; nothing runs. Each scan has
a positive control, so a pattern that stops matching fails instead of passing
on an empty result.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path

import pytest

from claudlobby.plane.registries import SYSTEM_EVENT_NAMED_BOTS, SYSTEM_EVENT_SEVERITY
from tests.conftest import load_lib_module

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "claudlobby" / "_runtime_scripts"
RS = LIB.relative_to(REPO).as_posix() + "/"
CRITICAL = frozenset(t for t, s in SYSTEM_EVENT_SEVERITY.items() if s == "critical")
LITERAL = re.compile(r"""["']([a-z][a-z0-9_]*)["']""")


def _rel(path: Path) -> str:
    return path.relative_to(REPO).as_posix()


@functools.cache
def _text(path: Path) -> str:
    """A file's text, read once a session: several scans read the same files."""
    return path.read_text()


@functools.cache
def _runtime_shell_scripts() -> tuple[Path, ...]:
    """Every shell script the runtime ships: *.sh, and an extension-less file
    whose shebang names a shell (the git credential helper)."""
    out = []
    for p in sorted(LIB.rglob("*")):
        if not p.is_file():
            continue
        if p.suffix == ".sh":
            out.append(p)
        elif not p.suffix:
            first = p.read_bytes().split(b"\n", 1)[0]
            if first.startswith(b"#!") and re.search(rb"\b(ba)?sh\b", first):
                out.append(p)
    return tuple(out)


@functools.cache
def _python_modules() -> tuple[Path, ...]:
    return tuple(sorted((REPO / "claudlobby").rglob("*.py")))


def _code(text: str) -> str:
    """Full-line comments blanked, so a writer named in prose is not a call.
    Lines are kept, so line numbers still point at the file."""
    return "\n".join("" if l.lstrip().startswith("#") else l for l in text.split("\n"))


# --- a. the shell writers ------------------------------------------------------

# Each shell writer and the argument (1-based) that carries its type.
SHELL_WRITERS = {
    "emit_fleet_event": 1,
    "fleet_event_commit": 1,
    "emit_failure_alert": 2,
    "emit_fleet_notice": 2,
    "notify_currency": 2,
    "_emit_fleet_signal": 2,
}
# A script's own wrapper around a writer; its calls are scanned like a writer's.
LOCAL_WRAPPERS = {
    RS + "credential-echo-guard.sh": {"_event": 1},
    RS + "signal-guard.sh": {"_event": 1},
    RS + "vault-git-guard.sh": {"_event": 1},
    RS + "keepalive.sh": {"_compact_carry_end": 1},
}
# A writer call whose type is a variable, keyed (file, writer, the argument as
# written). Check the listed values against the producer. lib-common forwards
# the pane worker's send events. The other scripts produce their own values.
VARIABLE_TYPES = {
    (RS + "lib-common.sh", "emit_fleet_event", '"$event"'):
        ("claudlobby/standalone/pane_send.py", r'\bemit\("(send_[a-z_]+)"',
         {"send_blind", "send_blind_recovered", "send_miss", "send_retry", "send_unlocked", "send_unsubmitted"}),
    (RS + "bot-vitals.sh", "emit_fleet_event", '"$_etype"'):
        (None, r"\bevt\('([a-z][a-z0-9_]*)'", {"tool_call"}),
    (RS + "host-health-check.sh", "emit_failure_alert", '"$KEY"'):
        (None, r'\bKEY="([a-z][a-z0-9_]*)"', {"host_health", "undervoltage", "storage_stall"}),
}
# ...or the writers that hand their own caller's type through. Their calls are
# scanned too, so the type is checked where it is written as a literal.
FORWARDED_TYPES = {
    (RS + "lib-common.sh", "emit_fleet_event", '"$event_type"'): ("_emit_fleet_signal",),
    (RS + "lib-common.sh", "emit_fleet_event", '"$@"'): ("fleet_event_commit",),
    (RS + "lib-common.sh", "_emit_fleet_signal", '"$2"'):
        ("emit_failure_alert", "emit_fleet_notice"),
    (RS + "lib-common.sh", "emit_fleet_notice", '"$etype"'): ("notify_currency",),
    (RS + "credential-echo-guard.sh", "emit_fleet_event", '"$1"'): ("_event",),
    (RS + "signal-guard.sh", "emit_fleet_event", '"$1"'): ("_event",),
    (RS + "vault-git-guard.sh", "emit_fleet_event", '"$1"'): ("_event",),
    (RS + "keepalive.sh", "emit_fleet_event", '"$1"'): ("_compact_carry_end",),
}

FENCE = re.compile(r"^[ \t]*```[^\n]*\n(.*?)^[ \t]*```", re.M | re.S)


def _alt(names) -> str:
    """A regex alternation of *names*, the longest first."""
    return "|".join(sorted(map(re.escape, names), key=len, reverse=True))


def _call(names) -> re.Pattern:
    """A call of one of *names* at command position: a line start, or after an
    operator, a brace, a case arm's `)` or a reserved word that starts a command
    (`if`, `elif`, `then`, `else`, `do`, `while`, `until`, `time`), behind any
    `NAME=value` environment prefixes (`FLEET=x emit_fleet_event t` records t). A
    definition (`name()`) and a mention (`command -v name`, a label argument) are
    not calls."""
    prefix = (r"""(?:[A-Za-z_][A-Za-z0-9_]*=(?:"(?:[^"\\\n]|\\.)*"|'[^'\n]*'|[^\s;&|()"']*)"""
              r"[ \t]+)*")
    return re.compile(
        r"(?:^|[;&|({}!)]|\b(?:if|elif|then|else|do|while|until|time)\b)[ \t]*" + prefix
        + r"(?P<name>" + _alt(names) + r")(?=[ \t]|\\\n)",
        re.M)


# heavy-slot.py's shell word reader, the runtime's own: quotes, expansions,
# escapes and line continuations read the way bash reads them.
_SHELL = load_lib_module("heavy-slot")


def _words(s: str, i: int, n: int) -> list[tuple[str, str | None]]:
    """The first *n* shell words of the command that starts at s[i], each as
    (as written, literal value), the literal None when the word expands
    anything. The command ends at a newline, an operator or a comment."""
    scan, out = _SHELL._Scanner(s), []
    while len(out) < n:
        while i < len(s) and (s[i] in " \t" or s.startswith("\\\n", i)):
            i += 2 if s[i] == "\\" else 1
        if i >= len(s) or s[i] in "\n;&|()<>#":
            break
        word, i = scan._word(i)
        out.append((word.raw, word.value))
    return out


def _calls(where: str, text: str, first_line: int, writers: dict) -> list[tuple]:
    out = []
    for m in _call(writers).finditer(text):
        pos = writers[m["name"]]
        try:
            words = _words(text, m.end(), pos)
        except (ValueError, _SHELL.Unsure):
            words = []
        line = first_line + text.count("\n", 0, m.start("name")) + 1
        out.append((where, line, m["name"], words[pos - 1] if len(words) >= pos else None))
    return out


@functools.cache
def _shell_texts() -> tuple[tuple, ...]:
    """(file, code, the line before it, writers) for every text gate a reads:
    each runtime shell script, and each fenced block of the library's markdown
    (a command a composed skill or protocol has an agent run)."""
    texts = []
    for p in _runtime_shell_scripts():
        where = _rel(p)
        texts.append((where, _code(_text(p)), 0,
                      {**SHELL_WRITERS, **LOCAL_WRAPPERS.get(where, {})}))
    for p in sorted((REPO / "library").rglob("*.md")):
        text = _text(p)
        for m in FENCE.finditer(text):
            texts.append((_rel(p), _code(m.group(1)), text.count("\n", 0, m.start(1)),
                          SHELL_WRITERS))
    return tuple(texts)


@functools.cache
def _shell_sites() -> tuple[tuple, ...]:
    """(file, line, writer, (argument, literal) or None) for every writer call
    in the texts gate a reads."""
    return tuple(site for t in _shell_texts() for site in _calls(*t))


def test_the_shell_scan_finds_the_writers():
    """Positive control: a pattern that stopped matching would pass every
    check below on nothing."""
    sites = _shell_sites()
    assert len(sites) >= 80, len(sites)
    found = {word[1] for *_, word in sites if word and word[1]}
    for t in ("bridge_down", "keepalive_restart", "disk_high", "orphan_browser_reaped",
              "source_behind", "vault_guard_denied", "auth_mint_failed", "audit_completed"):
        assert t in found, t
    assert {name for _w, _l, name, _word in sites} == set(SHELL_WRITERS).union(*LOCAL_WRAPPERS.values())
    assert any(p.parent != LIB for p in _runtime_shell_scripts())  # the walk is recursive


def test_the_call_pattern_reads_each_call_shape():
    """Positive control for _call itself, one line per shape it claims: a
    shape it stopped reading would pass every check here on nothing. Every
    other place the text names a writer is a mention or a definition, and
    _unread names none of them."""
    text = "\n".join((
        "emit_fleet_event plain_call src '{}'",
        "true && emit_fleet_event after_operator src '{}'",
        'FOO=1 BAR="a b" emit_fleet_event env_prefixed src \'{}\' "" >/dev/null 2>&1 || true',
        "if x; then emit_failure_alert \"$d\" after_keyword \"why\"; fi",
        "if emit_fleet_event guarded src '{}'; then :; fi",
        "command -v emit_fleet_event >/dev/null  # a mention, not a call",
        "emit_fleet_event() { :; }  # a definition, not a call",
        "function notify_currency {  # a definition, not a call",
        'local t="${1:?emit_fleet_event: <type> required}"  # a usage message, not a call',
        "plane_armed emit_fleet_event || return 0  # a label, not a call",
        "emit_fleet_event_x not_a_writer src '{}'  # a longer name is not a writer",
        "my_emit_fleet_event not_a_writer src '{}'  # nor is a name that ends in one",
    ))
    found = [(name, word[1]) for _w, _l, name, word in _calls("x.sh", text, 0, SHELL_WRITERS)]
    assert found == [("emit_fleet_event", "plain_call"), ("emit_fleet_event", "after_operator"),
                     ("emit_fleet_event", "env_prefixed"),
                     ("emit_failure_alert", "after_keyword"), ("emit_fleet_event", "guarded")], found
    assert _unread("x.sh", text, 0, SHELL_WRITERS) == []


def test_a_call_after_each_command_start_word_is_read():
    for word in ("if", "elif", "then", "else", "do", "while", "until", "time"):
        line = f"{word} emit_fleet_event after_word src '{{}}'"
        got = [w[1] for *_, w in _calls("x.sh", line, 0, SHELL_WRITERS) if w]
        assert got == ["after_word"], (word, got)


@pytest.mark.pin("the registered event types", steps="SYSTEM_EVENT_SEVERITY in claudlobby/plane/registries.py")
def test_every_literal_type_a_shell_writer_records_is_registered():
    missing = [f"{where}:{line} {name} {word[1]}" for where, line, name, word in _shell_sites()
               if word and word[1] is not None and word[1] not in SYSTEM_EVENT_SEVERITY]
    assert missing == [], ("register each in SYSTEM_EVENT_SEVERITY", missing)


def test_a_type_whose_call_passes_names_is_found_by_them():
    """`event list --bot` finds an alert or a notice by the bots it names only where the table has its type (#1585).
    The key check is Python and records its list itself."""
    doors, naming = {"emit_failure_alert", "emit_fleet_notice"}, set()
    for where, code, _first_line, writers in _shell_texts():
        for m in _call(doors & writers.keys()).finditer(code):
            words = _words(code, m.end(), 4)  # <bots_dir> <type> <reason> [bot...]
            if len(words) == 4:
                naming.add(words[1][1] or f"{where}: {words[1][0]}")
    keys = {"key_problem_opened", "key_problem_reminded", "key_problem_recovered", "key_unverified_reminded"}
    assert naming | keys == {event for event, place in SYSTEM_EVENT_NAMED_BOTS.items() if place == "bots"}
    assert SYSTEM_EVENT_NAMED_BOTS.keys() <= SYSTEM_EVENT_SEVERITY.keys()


def test_every_variable_type_is_listed():
    """A type the scan cannot read is a type nothing checks, unless the table
    names every value it can take, or the writer that forwards its caller's."""
    unlisted, used = [], set()
    for where, line, name, word in _shell_sites():
        if word is None:
            unlisted.append(f"{where}:{line} {name}: no type argument could be read")
        elif word[1] is None:
            key = (where, name, word[0])
            if key in VARIABLE_TYPES or key in FORWARDED_TYPES:
                used.add(key)
            else:
                unlisted.append(f"{where}:{line} {name} {word[0]}")
    assert unlisted == [], ("list each in VARIABLE_TYPES with every value it takes", unlisted)
    assert used == set(VARIABLE_TYPES) | set(FORWARDED_TYPES), "a listed call site is gone"


def test_the_listed_values_are_registered_and_the_forwarders_are_scanned():
    for (where, _name, _arg), (producer, pattern, values) in VARIABLE_TYPES.items():
        unknown = values - SYSTEM_EVENT_SEVERITY.keys()
        assert not unknown, (where, unknown)
        # The values the script gives the variable, read from the script. None
        # read is a pattern that stopped matching, so it fails rather than
        # passing on an empty set.
        taken = set(re.findall(pattern, _code(_text(REPO / (producer or where)))))
        assert taken, (where, "the pattern reads no value from the script", pattern)
        assert taken == values, (where, "values the script takes vs the list", taken ^ values)
    for (where, _name, _arg), forwarders in FORWARDED_TYPES.items():
        for f in forwarders:
            assert f in SHELL_WRITERS or f in LOCAL_WRAPPERS.get(where, {}), (where, f)


# What comes before a writer's name where it is named but not called: a
# `command -v` probe, a usage message, the label a caller hands a helper.
NOT_CALLS = (r"\bcommand[ \t]+-v[ \t]+", r"\$\{\d:\?", r"\bplane_(?:armed|emit_bounded)[ \t]+")


def _unread(where: str, code: str, first_line: int, writers: dict) -> list[str]:
    """Each place *code* names one of *writers* that is not a call _call reads,
    a mention NOT_CALLS lists, or the writer's own definition (`name()`,
    `function name`). The checks above see a type only where _call reads the
    call; a writer named anywhere else either never runs or records a type none
    of them reads, and UNREAD_SHAPES holds one of each."""
    name = r"\b(?P<name>" + _alt(writers) + r")\b"
    named = [m.start("name") for m in re.finditer(name, code)]
    if not named:
        return []
    known = {m.start("name") for m in _call(writers).finditer(code)}
    for pattern in (*(before + name for before in NOT_CALLS),
                    r"^[ \t]*" + name + r"[ \t]*\(\)", r"^[ \t]*function[ \t]+" + name):
        known |= {m.start("name") for m in re.finditer(pattern, code, re.M)}
    lines, out = code.split("\n"), []
    for pos in named:
        if pos not in known:
            n = code.count("\n", 0, pos)
            out.append(f"{where}:{first_line + n + 1} {lines[n].strip()[:100]}")
    return out


def test_every_place_that_names_a_writer_is_a_call_the_scan_reads():
    """Gate a's texts name a writer only where _unread allows it. Its bound: a
    writer whose name is assembled at run time is named nowhere, so no scan of
    the text sees it."""
    unread = [u for t in _shell_texts() for u in _unread(*t)]
    assert unread == [], ("call a writer only in a shape _call reads", unread)


# A writer in a shape _call does not read, one line each. The first five never
# run: `timeout`, `nice`, `env` and `command` start a program, never a shell
# function, and a `bash -c` string starts a shell that has not loaded one. The
# rest run the writer and record a type no check reads.
UNREAD_SHAPES = {
    "timeout": "timeout 5 emit_fleet_event planted src '{}'",
    "nice": "nice -n 10 emit_fleet_event planted src '{}'",
    "command": "command emit_fleet_event planted src '{}'",
    "env": "env FOO=1 emit_fleet_event planted src '{}'",
    "bash-c": "bash -c 'emit_fleet_event planted src {}'",
    "name-in-a-variable": "w=emit_fleet_event; \"$w\" planted src '{}'",
    "eval": "eval \"emit_fleet_event planted src '{}'\"",
    "trap": "trap 'emit_fleet_event planted src {}' EXIT",
    "backticks": "x=`emit_fleet_event planted src '{}'`",
    "second-call-on-a-read-line":
        "emit_fleet_event read src '{}'; eval \"emit_fleet_event planted src '{}'\"",
    "inside-a-one-line-function": "f() { eval \"emit_fleet_event planted src '{}'\"; }",
}


@pytest.mark.parametrize("line", UNREAD_SHAPES.values(), ids=UNREAD_SHAPES)
def test_a_writer_the_call_scan_cannot_read_is_named(line):
    """Positive control for _unread, one line per shape."""
    assert "planted" not in [w[1] for *_, w in _calls("x.sh", line, 0, SHELL_WRITERS) if w]
    named = _unread("x.sh", line, 0, SHELL_WRITERS)
    assert len(named) == 1, named


# --- b. hand-built rows and the Python writers --------------------------------

# A system row built by hand rather than through a writer names its type beside
# its subject, `"event": <type>, "subject_kind": ...`, in a script's JSON (jq's
# unquoted keys too) and in Python alike.
ROW = re.compile(r"""(?:["']event["']|\bevent)\s*:\s*(?P<value>[^,{}\n]+?)\s*,\s*"""
                 r"""(?:["']subject_kind["']|\bsubject_kind\b)""")
CONDITIONAL = re.compile(
    r"""["']([a-z][a-z0-9_]*)["']\s+if\s.+\selse\s+["']([a-z][a-z0-9_]*)["']""")
FAMILY = re.compile(r"""["']event_type["']\s*:\s*["'](\w+)["']""")
# A row of that shape in another family, and the family its event declares.
OTHER_FAMILY_ROWS = {
    ("claudlobby/plane/registry_emit.py", "revision_seen"): "declaration",
    ("claudlobby/plane/registry_emit.py", "scan_completed"): "declaration",
}
# A row whose type is a variable: the writer whose callers supply it (scanned
# in gate a, or as a Python writer below), or None for a site that writes no
# type of its own.
VARIABLE_ROWS = {
    (RS + "lib-common.sh", '"%s"'): "emit_fleet_event",
    ("claudlobby/plane/daemon.py", "event"): "_emit_system",
    ("claudlobby/plane/ingest.py", "payload.event"): None,  # stores a declaration as sent
    ("claudlobby/plane/fleet_events.py", "event_type"): "fleet_event_request",
}
# A Python helper that takes a type as its first argument.
PY_WRITERS = {
    "claudlobby/session_export.py": "_system_event",
    "claudlobby/plane/daemon.py": "_emit_system",
    RS + "heavy-slot.py": "_emit",
    RS + "public-write-guard.py": "_emit",
    RS + "connector-launch.py": "_report",
    # #2145: the one Python spelling of emit_fleet_event's row, and its adopters.
    "claudlobby/plane/fleet_events.py": "fleet_event_request",
    "claudlobby/fleet_notification.py": "fleet_event_request",
    "claudlobby/fleet_pause.py": "fleet_event_request",
    "claudlobby/bot_leave_alone.py": "_event",
    "claudlobby/message_operations.py": "fleet_event_request",
    "claudlobby/native_session.py": "fleet_event_request",
    "claudlobby/key_problems.py": "fleet_event_request",
    "claudlobby/usage_reading.py": "fleet_event_request",
    # #3529: the managed updater's job, through emit_fleet_event in its own shell.
    "claudlobby/git_update.py": "_record_event",
    "claudlobby/github_signature.py": "_event",
}


def _family(text: str, pos: int) -> str | None:
    """The event family a row declares: the nearest `event_type` key at most
    300 characters before it, which is the row's own in every row on the tree."""
    before = list(FAMILY.finditer(text, max(0, pos - 300), pos))
    return before[-1][1] if before else None


@functools.cache
def _row_sites() -> tuple[tuple, ...]:
    """(file, line, value as written, its literal types or None, family)."""
    out = []
    for p in _runtime_shell_scripts() + _python_modules():
        text = _text(p)
        if "subject_kind" not in text:    # every ROW match names it
            continue
        for m in ROW.finditer(text):
            value = m["value"].strip()
            cond = CONDITIONAL.fullmatch(value)
            lit = LITERAL.fullmatch(value)
            types = {cond[1], cond[2]} if cond else ({lit[1]} if lit else None)
            out.append((_rel(p), text.count("\n", 0, m.start()) + 1, value, types,
                        _family(text, m.start())))
    return tuple(out)


@functools.cache
def _py_writer_sites() -> tuple[tuple, ...]:
    """(file, line, helper, its literal type or None, the argument as written)."""
    out = []
    for where, helper in PY_WRITERS.items():
        text = _text(REPO / where)
        for m in re.finditer(r"(?<!def )\b" + re.escape(helper) + r"\(\s*(?P<arg>[^,)]*)", text):
            arg = m["arg"].strip()
            line = text.count("\n", 0, m.start()) + 1
            cond = CONDITIONAL.fullmatch(arg)   # admitted as the row scan admits it
            if cond:
                out.extend((where, line, helper, t, arg) for t in (cond[1], cond[2]))
                continue
            lit = LITERAL.fullmatch(arg)
            out.append((where, line, helper, lit[1] if lit else None, arg))
    return tuple(out)


def test_the_row_and_python_scans_find_the_writers():
    """Positive control, both scans."""
    rows = {t for *_, types, _f in _row_sites() if types for t in types}
    for t in ("vault_sync", "operator_first_seen", "task_recheck",
              "task_recheck_noop", "workstream_prune_noop", "reports_acked", "report_status",
              "checkin_decision", "checkin_dispatch"):
        assert t in rows, t
    helpers = {lit for *_, lit, _arg in _py_writer_sites()}
    for t in ("session_summary", "export_stalled", "daemon_started", "daemon_stopping", "spool_drain_completed",
              "heavy_slot_acquired", "heavy_slot_refused", "public_write_refused",
              "fleet_alert", "fleet_notice", "delivery_enter_repaired"):
        assert t in helpers, t


def test_every_hand_built_system_row_names_a_registered_type():
    missing, unlisted, used = [], [], set()
    for where, line, value, types, family in _row_sites():
        if types is None:
            key = (where, value)
            if key in VARIABLE_ROWS:
                used.add(key)
            else:
                unlisted.append(f"{where}:{line} {value}")
            continue
        for t in types:
            if family not in (None, "system"):
                if OTHER_FAMILY_ROWS.get((where, t)) != family:
                    unlisted.append(f"{where}:{line} {t} ({family})")
            elif t not in SYSTEM_EVENT_SEVERITY:
                missing.append(f"{where}:{line} {t}")
    assert missing == [], ("register each in SYSTEM_EVENT_SEVERITY", missing)
    assert unlisted == [], ("list each in VARIABLE_ROWS or OTHER_FAMILY_ROWS", unlisted)
    assert used == set(VARIABLE_ROWS), "a listed row is gone"
    for (where, _value), writer in VARIABLE_ROWS.items():
        assert writer is None or writer in SHELL_WRITERS or writer == PY_WRITERS.get(where), where


def test_the_other_family_rows_still_declare_their_family():
    seen = {(where, t): family for where, _l, _v, types, family in _row_sites()
            if types for t in types}
    for key, family in OTHER_FAMILY_ROWS.items():
        assert seen.get(key) == family, (key, seen.get(key))


def test_every_python_writer_records_a_registered_literal():
    bad = [f"{where}:{line} {helper}({arg})" for where, line, helper, lit, arg in _py_writer_sites()
           if lit is None or lit not in SYSTEM_EVENT_SEVERITY]
    assert bad == [], ("pass a registered literal type", bad)


def test_every_python_module_that_names_a_shell_writer_is_scanned():
    """A module that runs a shell writer through `bash -c` hands it the type its
    own helper took, so the helper belongs in PY_WRITERS, where its callers'
    literal types are checked. The `bash -c` string itself is no text gate a
    reads."""
    name = re.compile(r"\b(?:" + _alt(SHELL_WRITERS) + r")\b")
    naming = {_rel(p) for p in _python_modules() if name.search(_code(_text(p)))}
    assert RS + "heavy-slot.py" in naming, naming                  # the pattern still matches
    assert naming <= PY_WRITERS.keys(), sorted(naming - PY_WRITERS.keys())


# A file that names the system family, or (Python) a subject, may be building a
# system row in a shape the scans above do not read. A script's subject alone
# is no sign: its metric samples carry one too.
SUBJECT_KEY = re.compile(r"""["']subject_kind["']\s*:""")
SYSTEM_FAMILY = re.compile(r"""["']?event_type["']?\s*:\s*["']system["']"""
                           r"""|,\s*["']system["']\s*,\s*\{|\bfamily\s*=\s*["']system["']""")


def _names_a_system_row(path: Path) -> bool:
    text = _text(path)
    if "system'" not in text and 'system"' not in text and "subject_kind" not in text:
        return False                      # what every pattern below needs
    return bool(SYSTEM_FAMILY.search(text) or (path.suffix == ".py" and SUBJECT_KEY.search(text)))


def test_no_file_builds_a_system_row_the_scans_cannot_see():
    """The tripwire for a new writer shape: every runtime script or Python
    module that names the system family (or, in Python, a subject) is one
    where a scan found its writer. A file that trips it needs its writer's
    shape added to a scan, not an exemption.

    Its bound: it works per file. A second row in a file where a scan already
    found one, in a shape no scan reads, is not caught here."""
    marked = {_rel(p) for p in _runtime_shell_scripts() + _python_modules()
              if _names_a_system_row(p)}
    for m in ("claudlobby/brief.py", "claudlobby/task_recheck.py",
              "claudlobby/workstream_operations.py", "claudlobby/report_payload.py",
              RS + "vault-sync.sh"):
        assert m in marked, m                                    # the markers still match
    seen = {where for where, *_ in _row_sites()} | set(PY_WRITERS)
    assert marked - seen == set()


# --- d. the documents -------------------------------------------------------------

DOCS = (
    "library/protocols/fleet-observability.md",
    "library/skills/fleet-pulse/SKILL.md",
    "documentation/guides/observability.md",
    "library/skills/fleet-pulse/fleet-observability-reference.md",   # the protocol's critical types (#1674)
)
TYPE_HEADERS = {"type", "event type", "critical type"}
TOKEN = re.compile(r"`([a-z][a-z0-9_]*)`")


@functools.cache
def _event_tables(path: str) -> tuple[tuple, ...]:
    """(heading, header, ((line, types), ...)) for each table whose first column
    names event types: the backticked names in each row's first cell."""
    lines = _text(REPO / path).split("\n")
    tables, heading, fenced, i = [], "", False, 0
    while i < len(lines):
        line = lines[i]
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and line.startswith("#"):
            heading = line.lstrip("#").strip()
        elif (not fenced and line.startswith("|") and i + 1 < len(lines)
              and re.fullmatch(r"\|[\s:|-]+\|", lines[i + 1].strip())):
            header = line.strip().strip("|").split("|")[0].strip()
            rows, j = [], i + 2
            while j < len(lines) and lines[j].startswith("|"):
                first_cell = lines[j].strip().strip("|").split("|")[0]
                rows.append((j + 1, tuple(TOKEN.findall(first_cell))))
                j += 1
            if header.lower() in TYPE_HEADERS:
                tables.append((heading, header, tuple(rows)))
            i = j
            continue
        i += 1
    return tuple(tables)


def _label(heading: str, header: str) -> str | None:
    text = f"{heading} {header}".lower()
    if "critical" in text:
        return "critical"
    if "informational" in text:
        return "notice"
    return None


def test_the_doc_tables_are_found():
    """Positive control: a parser that found no table would pass on nothing."""
    tables = {p: _event_tables(p) for p in DOCS}
    assert all(tables.values()), {p: len(t) for p, t in tables.items()}
    named = {t for ts in tables.values() for *_h, rows in ts for _l, types in rows for t in types}
    for t in ("session_missing", "input_held", "audit_completed", "wip_uncommitted",
              "tool_call", "disk_high"):
        assert t in named, t
    labels = {(p, _label(h, hd)) for p, ts in tables.items() for h, hd, _r in ts}
    assert {(DOCS[3], "critical"), (DOCS[2], "critical"), (DOCS[2], "notice")} <= labels


def test_every_type_a_doc_table_names_is_registered():
    missing = [f"{p}:{line} {t}" for p in DOCS for *_h, rows in _event_tables(p)
               for line, types in rows for t in types if t not in SYSTEM_EVENT_SEVERITY]
    assert missing == [], ("name only registered types", missing)


def test_a_table_labelled_critical_lists_exactly_the_critical_types():
    for p in DOCS:
        for heading, header, rows in _event_tables(p):
            types = {t for _l, ts in rows for t in ts}
            label = _label(heading, header)
            if label == "critical":
                assert types == CRITICAL, (p, heading, "missing:", sorted(CRITICAL - types),
                                           "not critical:", sorted(types - CRITICAL))
            elif label == "notice":
                wrong = sorted(t for t in types if SYSTEM_EVENT_SEVERITY.get(t) != "notice")
                assert wrong == [], (p, heading, wrong)


def test_every_type_a_doc_queries_is_registered():
    """A `--type NAME` command in the docs must name a registered type."""
    queried = {(p, t) for p in DOCS
               for t in re.findall(r"--type\s+([a-z][a-z0-9_]*)", _text(REPO / p))}
    assert len({t for p, t in queried if p == DOCS[2]}) >= 3, queried   # positive control
    assert [q for q in sorted(queried) if q[1] not in SYSTEM_EVENT_SEVERITY] == []


def test_the_protocols_per_type_sweep_names_notice_types():
    """The protocol pairs --critical with a loop over the actionable types it
    misses. Each must be registered, and notice: a critical one is already in
    --critical, and the loop would say otherwise."""
    loops = re.findall(r"^for t in ([a-z_ ]+); do$", _text(REPO / DOCS[0]), re.M)
    assert len(loops) == 1, loops
    types = loops[0].split()
    assert types and all(SYSTEM_EVENT_SEVERITY.get(t) == "notice" for t in types), types
