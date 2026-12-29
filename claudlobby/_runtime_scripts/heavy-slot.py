#!/usr/bin/env python3
"""heavy-slot.py — the host's heavy-job slot (#1686).

Heavy jobs stacked across fleets have stormed the primary host (load 25-57,
iowait up to 66%, swap full), and a prose rule saying "one at a time" cannot
hold across a score of bots in four fleets. So a bot that opted in
(`heavy_slot: true` in fleet.yaml) runs this module three ways, and any bot
runs a headless render through its render profile:

``hook``
    The PreToolUse decider behind claudlobby/_runtime_scripts/heavy-slot-guard.sh. It reads the Bash
    tool call and puts the wrapper in front of each heavy command in it (a
    whole pytest or vitest suite, an npm/pnpm/yarn install, a test or build
    script, next build, Playwright, Chromium), leaving every other byte of the
    command alone. When every slot is taken, or a free slot is another
    caller's turn in the queue, it refuses the call before anything runs,
    naming the holder or the turn, so the bot retries instead of hanging
    behind a 15-minute suite.

``run -- ARGV``
    The wrapper. It takes a slot with a non-blocking flock on
    ``state/heavy-slot/slot-N.lock``, writes the holder into that file, runs
    the job, and writes the release. It takes what the hook sends and, when
    asked, a type check or a lint, which the hook leaves alone (#2043). The
    kernel drops a flock the moment its
    holder dies (kill, tool timeout, OOM, host reset), so a dead holder can
    never wedge the slot. Its record stays, marked unreleased, and the next
    holder reports it: a different boot id means the job was running when the
    host reset, the evidence #1644 lacks. A call that cannot take a slot,
    because every slot is held or a free one is another caller's turn, takes
    a ticket in the queue (#2124) and exits 75. The job runs in a session of
    its own, and this process reads the host's free memory every ``poll_s``
    (MemAvailable where there is a meminfo, else vm_stat) and the job's PSS
    (its processes, by parent link, where /proc gives it); once
    ``debounce_reads`` readings in a row are under
    ``stop_mib`` it sends SIGTERM to the job's process group and to every process
    it found to have left that group (by parent link), SIGKILL after ``grace_s``,
    then releases the slot and exits 79 with a ``heavy_slot_stopped`` event. It
    stops a job the same way that is still running ``max_minutes`` after its own
    start, 150 by default (#2043); the wait in the queue does not count. A
    reading that fails never stops the job. Every plain run is read, and the
    stop acts unless the host turns it off: the line is on by default at 3800 MiB
    (RUN_LINES names the lines and holds this host's numbers, which stand in
    where no file is). ``state/heavy-slot/run-lines`` sets the host's own values
    and the bounds they keep: ``stop_mib`` at or over ``stop_mib_floor``,
    ``debounce_reads`` x ``poll_s`` at most ``notice_within_s``, that plus
    ``grace_s`` at most ``stopped_within_s``, and ``max_minutes`` at most 1440.
    Its one off, for the memory and for the time, is the line
    ``stop = off``, and then nothing stops the run, which is still read. A file
    it cannot read, or whose values break its bounds, refuses every plain run at
    exit 80 (#2221, #2790).

    Exit codes of `run`: the job's own code when the job ran; 75 (EX_TEMPFAIL)
    when nothing started and a later try can run it; 79 (EX_STOPPED) when the
    wrapper stopped its job, at a stop line or at its time limit; 80
    (EX_REFUSED) when the wrapper refused the run, or a render could not start
    its job (#3280); once a plain run has taken the slot, 127 when its command
    is not found and 126 when it cannot be executed for any other reason, its
    release recorded either way. A render gives 127 and 126 only for a command
    not found or not permitted, and ends any other failure to execute it as not
    started, 80. A job's own 75, 79 or 80 passes through as well, so the code
    narrows the doubt and does not remove it.

    Every run's ``heavy_slot_released`` row, a render's too, says what it drew
    and how long it waited (#1645): ``waited_s``, from its ticket's issue to its
    take (0 for a take with no ticket, absent when the queue was off or could
    not be read), and ``peak``, with MemAvailable at the start
    (``mem_available_mib_start``) and at its lowest (``mem_available_mib_low``)
    and the job's largest PSS (``job_pss_mib_high``). A figure none of whose
    readings succeeded is left out, never 0.

``run --profile render [--allow-host ORIGIN] -- ARGV``
    A headless browser render, kept to its page's own origin (scheme, host and
    port). The profile starts the browser itself: ARGV runs a Chromium-family
    browser (behind timeout, env, nice and the like) with one page among its
    arguments. The profile adds the switches that turn the browser's background
    networking off, whatever the caller passed, and points every connection the
    browser makes at a proxy the runner starts for the run and ends with it (a
    child process, `_proxy`), which admits the page's origin and refuses every
    other, another port of the page's own host included; the browser resolves no
    host name itself. ``--allow-host ORIGIN`` admits one more origin, for that run
    only: scheme://host[:port] admits that origin alone, and a bare host its two
    default origins, https://HOST:443 and http://HOST:80. The proxy must be ready
    within 5 s of the slot's take, or the render is refused at exit 80 with the
    slot let go. The record and the ``heavy_slot_released`` row name each origin
    the proxy refused (``refused``), with counts. A file, data: or about:blank
    page reaches no host, and so does a browser run with no page (a version read):
    neither gets a proxy. A run whose page it cannot tell is refused at exit 80 with
    nothing started, and so is a page render on a host where a managed browser
    policy is set. A script can declare its page with ``--page URL`` and connect
    to the managed browser through HEAVY_SLOT_CDP_ENDPOINT. The script and
    browser share a private network. The host's require-script-page marker
    refuses legacy scripts, which otherwise report ``reach: open``. A browser that plain
    ``run`` runs, as the hook sends a browser command there, is held to its page
    the same way, on Linux; on any other host a plain ``run`` refuses a browser at
    exit 80, naming it, with nothing started, as a render is refused there. The
    render starts only inside the host's render start line, read
    in this process before the slot is asked for (MemAvailable at or above
    4820 MiB, the 1-minute load under 16, no stop line crossed); a closed one
    refuses at exit 75 with nothing started and no ticket taken. With the slot
    taken through the queue, the job runs in a systemd user scope of its own,
    its session bus pointed at nothing, and this process reads the host every
    2 s and kills the whole scope through its cgroup when MemAvailable falls
    under 3800 MiB, the 5-minute load passes 25 or the 1-minute load passes 40
    (#2221), or the render outlives its time limit; it then exits 79. The
    scope's keeper, the process systemd-run starts in the scope, holds the
    kernel's parent-death signal, so a runner killed outright (SIGKILL) still
    takes its render with it, and records the kill as the runner would. The
    keeper first sets the kernel's no_new_privs flag on itself, so nothing it
    starts, the job included, gains privileges through a setuid or setgid
    program or a file's capabilities. The record and the events say how the
    run ended (done, refused or killed) and what it measured. A render also
    stops when its proxy ends early (line ``proxy``), and when the browser's
    own command line does not carry the proxy the profile composed, or the job
    ends before that line could be read (line ``reach``). After a kill no
    render starts for 30 minutes, and two kills in one local day hold renders
    until someone lifts the hold: the runner refuses both itself, from the
    render record (exit 75 for the 30 minutes, 80 for a hold). A stop on line
    ``proxy`` or ``reach`` is not a kill to that rule. Linux only.

``lift-hold --by NAME [--reason TEXT]``
    Lifts a render hold. Only the fleet's manager, or the operator from a
    shell of their own, may; the lift is recorded with who lifted it. Time
    passing never lifts a hold.

``status [--json]``
    The one-line door: who holds each slot, or who held it last and whether
    they released it, and who waits in the queue, in the order they are served.

Bounds, stated rather than implied: the gate sees Bash tool calls only. A heavy
job started from inside a script (`make test`, `python render.py`) is not seen,
nor are dev servers, host timers or the Claudron doctor walk (a render script
takes the slot when its caller runs it through the render profile). A matched command
the matcher cannot parse with certainty is left untouched and counted
(`heavy_slot_unparsed`), because rewriting a command at a guessed position
would corrupt it, which is worse than missing the gate. A heavy job run through
a privilege runner (`sudo npm install -g …`) is not gated, and the wrapper
refuses one: Claude Code checks a call's permission rules against the command
the hook hands back, so a wrapper in front would hide the runner from a rule
that names it (#2464).

Knobs, all host-wide: ``state/heavy-slot/slots`` holds the slot count (default
1, the measured start); ``state/heavy-slot/disabled`` makes the hook pass every
call through at once, without a restart; ``state/heavy-slot/no-queue`` makes
every caller decide on the slots alone, as before the queue;
``state/heavy-slot/render-lines`` sets the render profile's lines (``name =
value``; RENDER_LINES names them and holds this host's numbers), and a file it
cannot read, or whose ``stop_mib`` or ``poll_s`` breaks its bounds, refuses every
render. ``state/heavy-slot/run-lines`` sets the values and bounds of the stop line
every plain ``run`` is watched by, 3800 MiB by default, and of its time limit, 150
minutes by default, both off only by the line ``stop = off`` (``name = value``;
RUN_LINES), and a file it cannot read, or
whose values break its bounds, refuses every plain run.
``state/heavy-slot/hold`` is a host hold (#2160), which the operator sets with
``claudlobby host hold set`` and which ends by itself: while it stands, the hook
refuses every run of a heavy tool, a targeted one too, and ``run`` refuses at 75,
both with one sentence that names only when it ends. A file that does not read
holds until 60 minutes after its own time. A run under way is left alone.
``state/heavy-slot/render-record`` is the render
profile's record of kills and hold lifts, one JSON object per line; a file it
cannot read refuses every render too. The environment's HEAVY_SLOT_TICKET_IDLE_S overrides
TICKET_IDLE_S for the process that reads it. Test seams: HEAVY_SLOT_DIR,
HEAVY_SLOT_EVENTS_FILE, HEAVY_SLOT_BOOT_ID, HEAVY_SLOT_PROC (a directory
standing in for /proc's meminfo and loadavg), HEAVY_SLOT_VM_STAT (a command
run in place of vm_stat where that directory holds no meminfo) and
HEAVY_SLOT_POLICY_ROOT (a directory standing in for / where the managed browser
policy is looked for).

Stdlib only, Python 3.9 (the system python3 on the estate's macOS hosts).
"""

from __future__ import annotations

import calendar
import errno
import fcntl
import ipaddress
import json
import os
import re
import secrets
import select
import selectors
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import List, NamedTuple, Optional, Tuple

EX_TEMPFAIL = 75  # every slot is taken, or a render's start line does not hold: retry later
EX_STOPPED = 79  # the wrapper stopped its job, at a stop line or at its time limit
EX_REFUSED = 80  # the run was refused, or a render could not start its job (#3280)
COMMAND_CAP = 200  # characters of a command kept in a record or event


class Unsure(Exception):
    """The matcher met a construct it does not parse: never rewrite."""


# --- reading a Bash command the way the shell does ---------------------------

# Only a region that could hold a heavy command makes an unparsed construct a
# problem worth refusing to guess about.
# pip and uv only as words: as substrings they would match pipe, pipefail and pipeline.
_HEAVY_WORD = re.compile(
    r"pytest|py\.test|vitest|npm|pnpm|yarn|npx|next|playwright|chrom|\bpip3?\b|\buv\b")
_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?=")
_REDIR = re.compile(r"(\d+|\{[A-Za-z_][A-Za-z0-9_]*\})?(<<<|<<-|<<|<>|<&|>&|>>|>\||&>>|&>|<|>)")
_META = set(" \t\n;&|()<>")
_SPECIAL_PARAMS = set("?$#@*!-0123456789")

# At a command position these open or continue a compound command; the next
# word is again a command position.
_OPENERS = {"if", "then", "elif", "else", "while", "until", "do", "{", "!", "time"}
# These close one; what follows is not a command until an operator.
_CLOSERS = {"fi", "done", "esac", "}"}
# Not parsed: a heavy command inside one is never guessed at.
_UNPARSED = {"case", "function", "coproc", "select"}


class Word:
    """One shell word: where it sits, its text, and its value (None when the
    value depends on an expansion). Plain classes, not dataclasses: this file
    is loaded by path, and a dataclass looks itself up in sys.modules."""

    __slots__ = ("start", "end", "raw", "value")

    def __init__(self, start: int, end: int, raw: str, value: Optional[str]):
        self.start, self.end, self.raw, self.value = start, end, raw, value


class Simple:
    """One simple command: its words, assignments and redirections removed."""

    __slots__ = ("words",)

    def __init__(self):
        self.words: List[Word] = []


class _Scanner:
    def __init__(self, s: str):
        self.s = s
        self.n = len(s)
        self.pending: list = []  # heredocs waiting for their bodies
        self.commands: List[Simple] = []

    def parse(self) -> List[Simple]:
        i = self._list(0, closer=None)
        if i < self.n:
            raise Unsure("unbalanced )")
        if self.pending:
            raise Unsure("unterminated heredoc")
        return self.commands

    def _list(self, i: int, closer: Optional[str]) -> int:
        """A command list from i, until EOF or the closer: the index after it."""
        s, n = self.s, self.n
        cur: Optional[Simple] = None
        at_cmd = True
        dead = False  # after a compound's closer, until the next operator
        for_header = False

        def finish():
            nonlocal cur
            if cur is not None and cur.words:
                self.commands.append(cur)
            cur = None

        while i < n:
            c = s[i]
            if c in " \t":
                i += 1
                continue
            if c == "\\" and s.startswith("\\\n", i):
                i += 2
                continue
            if c == "\n":
                finish()
                i = self._heredocs(i + 1)
                at_cmd, dead, for_header = True, False, False
                continue
            if c == "#":
                j = s.find("\n", i)
                i = n if j < 0 else j
                continue
            if closer is not None and c == closer:
                finish()
                return i + 1
            if s.startswith(";;", i):
                raise Unsure("case")
            if s.startswith(("&&", "||"), i):
                finish()
                i += 2
                at_cmd, dead = True, False
                continue
            if c == ";":
                finish()
                i += 1
                at_cmd, dead, for_header = True, False, False
                continue
            if s.startswith("|&", i):
                finish()
                i += 2
                at_cmd, dead = True, False
                continue
            if c == "|":
                finish()
                i += 1
                at_cmd, dead = True, False
                continue
            if s.startswith(("<(", ">("), i):
                start = i
                i = self._list(i + 2, closer=")")
                if cur is None:
                    cur = Simple()
                cur.words.append(Word(start, i, s[start:i], None))
                at_cmd = False
                continue
            m = _REDIR.match(s, i)
            if m:
                i = self._redirection(m)
                continue
            if c == "&":
                finish()
                i += 1
                at_cmd, dead = True, False
                continue
            if c == "(":
                if cur is not None or not at_cmd:
                    raise Unsure("( inside a command")
                if s.startswith("((", i):
                    i = self._arith(i + 2)
                else:
                    i = self._list(i + 1, closer=")")
                at_cmd, dead = False, True
                continue
            if c == ")":
                raise Unsure("unbalanced )")

            word, i = self._word(i)
            raw = word.raw
            if cur is None and at_cmd and not dead:
                if raw in _UNPARSED:
                    raise Unsure(raw)
                if raw in _OPENERS:
                    if raw == "time" and s.startswith("-p", self._skip_blanks(i)):
                        _, i = self._word(self._skip_blanks(i))
                    continue
                if raw == "for":
                    for_header, at_cmd = True, False
                    continue
                if raw == "[[":
                    i = self._dbracket(i)
                    at_cmd, dead = False, True
                    continue
            if cur is None and raw in _CLOSERS and (at_cmd or dead):
                at_cmd, dead = False, True
                continue
            if for_header or dead:
                continue
            if cur is None and _ASSIGN.match(raw):
                if raw.endswith("=") and s.startswith("(", i):
                    i = self._parens(i + 1)
                continue  # an assignment is not the command
            if cur is None:
                cur = Simple()
            cur.words.append(word)
            at_cmd = False

        if closer is not None:
            raise Unsure("unclosed (")
        finish()
        return i

    def _skip_blanks(self, i: int) -> int:
        while i < self.n and self.s[i] in " \t":
            i += 1
        return i

    def _redirection(self, m) -> int:
        op, i = m.group(2), self._skip_blanks(m.end())
        if i >= self.n or self.s[i] in "\n;&|()<>":
            raise Unsure("redirection with no target")
        target, i = self._word(i)
        if op in ("<<", "<<-"):
            delim = _dequote(target.raw)
            if not delim:
                raise Unsure("heredoc with no delimiter")
            self.pending.append((delim, op == "<<-"))
        return i

    def _heredocs(self, i: int) -> int:
        """At the start of a line: past the bodies of the heredocs it opens."""
        s, n = self.s, self.n
        for delim, strip in self.pending:
            while True:
                if i >= n:
                    raise Unsure("unterminated heredoc")
                j = s.find("\n", i)
                line = s[i:] if j < 0 else s[i:j]
                i = n if j < 0 else j + 1
                if (line.lstrip("\t") if strip else line) == delim:
                    break
        self.pending = []
        return i

    def _word(self, i: int):
        """One shell word from i: (Word, the index after it)."""
        s, n = self.s, self.n
        start, out, dynamic = i, [], False
        while i < n:
            c = s[i]
            if c in _META:
                break
            if c == "\\":
                if s.startswith("\\\n", i):
                    i += 2
                    continue
                if i + 1 < n:
                    out.append(s[i + 1])
                i += 2
                continue
            if c == "'":
                j = s.find("'", i + 1)
                if j < 0:
                    raise Unsure("unterminated '")
                out.append(s[i + 1:j])
                i = j + 1
                continue
            if c == '"':
                i, value = self._dquote(i + 1)
                if value is None:
                    dynamic = True
                else:
                    out.append(value)
                continue
            if c == "$":
                if s.startswith("$'", i):
                    i, dynamic = self._ansi_c(i + 2), True  # escapes not decoded
                    continue
                if s.startswith('$"', i):
                    i, _ = self._dquote(i + 2)
                    dynamic = True
                    continue
                i, is_expansion = self._dollar(i)
                if is_expansion:
                    dynamic = True
                else:
                    out.append("$")
                continue
            if c == "`":
                i, dynamic = self._backtick(i), True
                continue
            out.append(c)
            i += 1
        raw = s[start:i]
        return Word(start, i, raw, None if dynamic else "".join(out)), i

    def _dollar(self, i: int):
        """At a `$`: (the index after the expansion, whether it was one)."""
        s, n = self.s, self.n
        if s.startswith("$((", i):
            return self._arith(i + 3), True
        if s.startswith("$(", i):
            return self._list(i + 2, closer=")"), True
        if s.startswith("${", i):
            return self._braces(i + 2), True
        if i + 1 < n and (s[i + 1].isalpha() or s[i + 1] == "_"):
            j = i + 1
            while j < n and (s[j].isalnum() or s[j] == "_"):
                j += 1
            return j, True
        if i + 1 < n and s[i + 1] in _SPECIAL_PARAMS:
            return i + 2, True
        return i + 1, False

    def _dquote(self, i: int):
        """Inside "...": (the index after the closing quote, the value or None)."""
        s, n = self.s, self.n
        out, dynamic = [], False
        while i < n:
            c = s[i]
            if c == '"':
                return i + 1, None if dynamic else "".join(out)
            if c == "\\" and i + 1 < n:
                nxt = s[i + 1]
                if nxt != "\n":
                    out.append(nxt if nxt in '"\\$`' else "\\" + nxt)
                i += 2
                continue
            if c == "$":
                i, is_expansion = self._dollar(i)
                if is_expansion:
                    dynamic = True
                else:
                    out.append("$")
                continue
            if c == "`":
                i, dynamic = self._backtick(i), True
                continue
            out.append(c)
            i += 1
        raise Unsure('unterminated "')

    def _ansi_c(self, i: int) -> int:
        s, n = self.s, self.n
        while i < n:
            if s[i] == "\\":
                i += 2
                continue
            if s[i] == "'":
                return i + 1
            i += 1
        raise Unsure("unterminated $'")

    def _backtick(self, i: int) -> int:
        s, n = self.s, self.n
        j = i + 1
        while j < n:
            if s[j] == "\\":
                j += 2
                continue
            if s[j] == "`":
                if _HEAVY_WORD.search(s[i + 1:j]):
                    raise Unsure("backtick substitution")
                return j + 1
            j += 1
        raise Unsure("unterminated `")

    def _arith(self, i: int) -> int:
        """After `((` or `$((`: past the matching `))`."""
        s, n = self.s, self.n
        depth = 2
        while i < n:
            if s[i] == "(":
                depth += 1
            elif s[i] == ")":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        raise Unsure("unterminated ((")

    def _braces(self, i: int) -> int:
        """After `${`: past the matching `}`."""
        s, n = self.s, self.n
        depth = 1
        while i < n:
            c = s[i]
            if c == "\\":
                i += 2
                continue
            if c == "'":
                j = s.find("'", i + 1)
                if j < 0:
                    raise Unsure("unterminated '")
                i = j + 1
                continue
            if c == '"':
                i, _ = self._dquote(i + 1)
                continue
            if c == "$" and s.startswith("$(", i):
                i, _ = self._dollar(i)
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        raise Unsure("unterminated ${")

    def _parens(self, i: int) -> int:
        """An array assignment's (...): past the matching `)`."""
        s, n = self.s, self.n
        while i < n:
            if s[i] == ")":
                return i + 1
            if s[i] in " \t\n":
                i += 1
                continue
            _, i = self._word(i)
            if i < n and s[i] in ";&|(<>":
                raise Unsure("array assignment")
        raise Unsure("unterminated (")

    def _dbracket(self, i: int) -> int:
        """After `[[`: past the matching `]]` word."""
        s, n = self.s, self.n
        while i < n:
            if s[i] in " \t\n":
                i += 1
                continue
            if s.startswith("]]", i) and (i + 2 >= n or s[i + 2] in _META):
                return i + 2
            if s[i] in "();&|<>":
                i += 1
                continue
            _, i = self._word(i)
        raise Unsure("unterminated [[")


def _dequote(raw: str) -> str:
    """A heredoc delimiter: the word with its quotes removed, nothing expanded."""
    out, i = [], 0
    while i < len(raw):
        c = raw[i]
        if c == "\\" and i + 1 < len(raw):
            out.append(raw[i + 1])
            i += 2
            continue
        if c not in "'\"":
            out.append(c)
        i += 1
    return "".join(out)


# --- what a heavy job is -------------------------------------------------------

_PYTHON = re.compile(r"python(\d+(\.\d+)*)?$")
_CHROMIUM = {"chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
             "google-chrome-beta", "chrome", "chrome-headless-shell", "headless_shell",
             "Google Chrome"}
_SHELLS = {"bash", "sh", "zsh", "dash"}
_INFO = {"--version", "-V", "--help", "-h", "-v", "version", "help"}
_PYTEST_VALUE = {"-k", "-m", "-p", "-c", "-o", "-W", "-n", "-r", "--deselect", "--ignore",
                 "--ignore-glob", "--rootdir", "--basetemp", "--junitxml", "--junit-xml",
                 "--confcutdir", "--maxfail", "--tb", "--durations", "--durations-min",
                 "--log-level", "--log-file", "--log-cli-level", "--log-format",
                 "--log-date-format", "--log-file-level", "--cov", "--cov-report",
                 "--cov-config", "--cov-fail-under", "--import-mode", "--capture", "--color",
                 "--override-ini", "--timeout", "--dist", "--maxprocesses", "--numprocesses",
                 "--reruns", "--reruns-delay", "--count", "--html", "--json-report-file",
                 "--report-log", "--asyncio-mode", "--hypothesis-seed"}
_VITEST_VALUE = {"-t", "--testNamePattern", "-c", "--config", "-r", "--root", "--dir",
                 "--project", "--reporter", "--outputFile", "--pool", "--shard",
                 "--environment", "--mode", "--exclude", "--workspace"}
_TEST_FILE = re.compile(r"\.(test|spec)\.|\.(py|[cm]?[jt]sx?|vue|svelte)$")
_NPM_INSTALL = {"install", "i", "in", "ins", "inst", "insta", "instal", "isnt", "isnta",
                "isntal", "isntall", "add", "update", "up", "upgrade", "udpate",
                "install-test", "it", "install-ci-test", "cit", "rebuild", "rb"}
_NPM_CI = {"ci", "clean-install", "ic", "install-clean", "isntall-clean"}
_NPM_TEST = {"test", "t", "tst"}
_NPM_RUN = {"run", "run-script", "rum", "urn"}
_NPM_EXEC = {"exec", "x"}
_NPM_VALUE = {"--prefix", "--workspace", "-w", "--registry", "--userconfig", "--cache",
              "--loglevel", "--tag"}
_PNPM_INSTALL = {"install", "i", "add", "update", "up", "upgrade", "rebuild", "rb"}
_PNPM_VALUE = {"--filter", "-F", "-C", "--dir", "--workspace-dir"}
_YARN_INSTALL = {"install", "add", "upgrade", "up"}
_YARN_NOT_A_JOB = {"why", "info", "list", "ls", "config", "cache", "remove", "dev", "start",
                   "serve", "outdated", "audit", "init"}
#: A type check or a lint (#2043): tools, and package scripts, each also with ``:`` and more after it.
_CHECKS = {"tsc", "vue-tsc", "eslint"}
_CHECK_SCRIPTS = ("lint", "typecheck", "type-check", "check-types")
#: The options with which one of them checks nothing: a watcher or a server never ends, the others
#: answer a question or set a project up. Without their dashes and in small letters, as tsc reads its own.
_NO_CHECK = {"watch", "w", "inspect-config", "mcp", "lsp", "api", "version", "v", "help", "h", "?",
             "env-info", "showconfig", "print-config", "init"}
_PIP_VALUE = {"--log", "--proxy", "--timeout", "--retries", "--cache-dir", "--python"}
_UV_VALUE = {"--project", "--directory", "--python", "-p", "--config-file",
             "--cache-dir", "--color", "--index", "--default-index", "--index-url"}


class Tok:
    """A word as the classifier sees it: its value (None when unknown) and raw text."""

    __slots__ = ("value", "raw")

    def __init__(self, value: Optional[str], raw: str):
        self.value, self.raw = value, raw


def _toks(argv: List[str]) -> List[Tok]:
    return [Tok(a, a) for a in argv]


def _base(tok: Tok) -> Optional[str]:
    return tok.value.rsplit("/", 1)[-1] if tok.value else None


def _skip_opts(args: List[Tok], i: int, value_opts: set) -> int:
    """Past leading options (and the values of the ones that take one)."""
    while i < len(args):
        v = args[i].value
        if v is None or not v.startswith("-") or v == "-":
            return i
        if v == "--":
            return i + 1
        i += 2 if ("=" not in v and v in value_opts) else 1
    return i


def _strip_runners(args: List[Tok]) -> List[Tok]:
    """What actually runs under env/timeout/nice/nohup/... (each is a program
    that execs its argument). Never under a privilege runner such as sudo:
    Claude Code checks permission rules against the command the hook hands
    back, and a wrapper in front would hide the runner from a rule that names
    it (#2464)."""
    i = 0
    while i < len(args):
        b = _base(args[i])
        if b == "env":
            i = _skip_opts(args, i + 1, {"-u", "--unset", "-C", "--chdir", "-S"})
            while i < len(args) and _ASSIGN.match(args[i].raw):
                i += 1
        elif b == "timeout":
            i = _skip_opts(args, i + 1, {"-s", "--signal", "-k", "--kill-after"}) + 1
        elif b == "nice":
            i = _skip_opts(args, i + 1, {"-n", "--adjustment"})
        elif b == "ionice":
            i = _skip_opts(args, i + 1, {"-c", "-n", "--class", "--classdata"})
        elif b == "stdbuf":
            i = _skip_opts(args, i + 1, {"-i", "-o", "-e"})
        elif b == "time":
            i = _skip_opts(args, i + 1, {"-o", "-f", "--output", "--format"})
        elif b == "nohup":
            i += 1
        elif b == "xvfb-run":
            i = _skip_opts(args, i + 1, {"-s", "-n", "-e", "-f", "-w", "-p", "--server-args",
                                         "--server-num", "--error-file", "--auth-file",
                                         "--wait"})
        elif (b in ("uv", "poetry", "pipenv", "pdm", "hatch") and i + 1 < len(args)
              and args[i + 1].value == "run"):
            i = _skip_opts(args, i + 2, {"--with", "--python", "-p", "--project",
                                         "--directory", "--extra", "--group", "--env-file",
                                         "--index"})
        elif b == "flock":
            # flock [opts] <lockfile> <cmd>...: the command runs under the lock. Skip flock,
            # its options and the one lockfile positional. The `-c STRING` form runs the string
            # through a shell and is handled in _insertions (a runner-strip cannot re-parse it).
            j = _skip_opts(args, i + 1, {"-w", "--timeout", "-E", "--conflict-exit-code"})
            if j < len(args) and args[j].value and not args[j].value.startswith("-"):
                j += 1  # the lockfile (or an fd number)
            i = j
        elif b == "xargs":
            # -i, --replace and -l are left out on purpose: GNU xargs gives them only an
            # ATTACHED optional argument (-i[R], --replace[=R], -l[N]), so the next word is
            # the command (`xargs -i pytest {}`). -I and -L do take the next word.
            i = _skip_opts(args, i + 1, {"-a", "--arg-file", "-E", "-d", "--delimiter",
                                         "-I", "-L", "-n", "--max-args", "-P",
                                         "--max-procs", "-s", "--max-chars"})
        else:
            break
    return args[i:]


def _positionals(args: List[Tok], value_opts: set) -> List[Optional[str]]:
    out: List[Optional[str]] = []
    i = 0
    while i < len(args):
        v = args[i].value
        if v is None:
            out.append(None)
        elif v == "--":
            out.extend(a.value for a in args[i + 1:])
            break
        elif v.startswith("-") and v != "-":
            if "=" not in v and v in value_opts:
                i += 1  # its value is not a positional
        else:
            out.append(v)
        i += 1
    return out


def _pytest(args: List[Tok], lenient: bool) -> Optional[str]:
    if any(a.value in ("--version", "-V", "--help", "-h", "--collect-only", "--co")
           for a in args):
        return None  # lists or reports; runs no tests
    if lenient:
        return "pytest"
    pos = _positionals(args, _PYTEST_VALUE)
    if pos and all(p is not None and (p.endswith(".py") or "::" in p) for p in pos):
        return None  # a targeted run names its files
    return "pytest"


def _vitest(args: List[Tok], lenient: bool) -> Optional[str]:
    if lenient:
        return "vitest"
    if any(a.value in ("--version", "-v", "--help", "-h", "--watch", "-w") for a in args):
        return None
    pos = _positionals(args, _VITEST_VALUE)
    if pos and pos[0] in ("watch", "dev", "related", "list", "init"):
        return None
    if pos and pos[0] in ("run", "bench"):
        pos = pos[1:]
    return None if pos else "vitest"  # a positional is a filter: a targeted run


def _check(label: str, args: List[Tok], lenient: bool) -> Optional[str]:
    """The label of a type check or a lint for somebody who asks for the slot
    (``lenient``), and none for the hook, which leaves these alone (#2043)."""
    if not lenient:
        return None
    names = {a.value.split("=", 1)[0].lstrip("-").lower()
             for a in args if a.value and a.value.startswith("-")}
    return None if names & _NO_CHECK else label


def _is_check_script(name: str) -> bool:
    """Only a plain name counts: with a space or a slash in it, the word can name another job."""
    return (name.split(":", 1)[0] in _CHECK_SCRIPTS and "watch" not in name
            and re.fullmatch(r"[A-Za-z0-9:._-]+", name) is not None)


def _script(pm: str, name: Optional[str], rest: List[Tok], lenient: bool) -> Optional[str]:
    """A package script: heavy when it is a test or build script, or when it is
    a type check or a lint that somebody asks for."""
    if name is not None and _is_check_script(name):
        if pm == "npm":  # before `--`, `-w` names npm's workspace and never reaches the script
            own = next((i for i, a in enumerate(rest) if a.value == "--"), len(rest))
            rest = [a for a in rest[:own] if not (a.value or "").startswith("-w")] + rest[own:]
        return _check(f"{pm} {name}", rest, lenient)
    if name is None or not (name in ("test", "build") or name.startswith(("test:", "build:"))):
        return None
    if lenient:
        return f"{pm} {name}"
    if "watch" in name:
        return None  # a watcher is a dev process, by agreement not a job
    after = [a.value for a in rest]
    if "--" in after:
        files = [v for v in after[after.index("--") + 1:] if v and not v.startswith("-")]
        if files and all(_TEST_FILE.search(v) for v in files):
            return None  # a targeted run names its files
    return f"{pm} {name}"


def _npx(args: List[Tok], lenient: bool) -> Optional[str]:
    i = 0
    while i < len(args):
        v = args[i].value
        if v is None or v in ("-c", "--call"):
            return None  # a call string is not read
        if v in ("-p", "--package"):
            i += 2
        elif v == "--":
            i += 1
            break
        elif v.startswith("-"):
            i += 1
        else:
            break
    rest = args[i:]
    if not rest or rest[0].value is None or rest[0].value.startswith("@"):
        return None
    name = re.sub(r"@[^@/]*$", "", rest[0].value)  # vitest@1.2 is vitest
    return _classify([Tok(name, rest[0].raw)] + rest[1:], lenient, allow_pm=False)


def _npm(args: List[Tok], lenient: bool) -> Optional[str]:
    i = _skip_opts(args, 0, _NPM_VALUE)
    if i >= len(args) or args[i].value is None:
        return None
    sub, rest = args[i].value, args[i + 1:]
    if not lenient and any(a.value in ("--help", "-h") for a in rest):
        return None
    if sub in _NPM_CI:
        return "npm ci"
    if sub in _NPM_INSTALL:
        return "npm install"
    if sub in _NPM_TEST:
        return _script("npm", "test", rest, lenient)
    if sub in _NPM_RUN:
        j = _skip_opts(rest, 0, {"-w", "--workspace"})
        return _script("npm", rest[j].value, rest[j + 1:], lenient) if j < len(rest) else None
    if sub in _NPM_EXEC:
        return _npx(rest, lenient)
    return None


def _pnpm(args: List[Tok], lenient: bool) -> Optional[str]:
    i = _skip_opts(args, 0, _PNPM_VALUE)
    if i >= len(args) or args[i].value is None or args[i].value in _INFO:
        return None
    sub, rest = args[i].value, args[i + 1:]
    if sub in _PNPM_INSTALL:
        return "pnpm install"
    if sub in _NPM_TEST:
        return _script("pnpm", "test", rest, lenient)
    if sub in ("run", "run-script"):
        j = _skip_opts(rest, 0, _PNPM_VALUE)
        return _script("pnpm", rest[j].value, rest[j + 1:], lenient) if j < len(rest) else None
    if sub == "exec":
        return _classify(rest[_skip_opts(rest, 0, set()):], lenient, allow_pm=False)
    if sub == "dlx":
        return _npx(rest, lenient)
    if sub.startswith(("test", "build")) or _is_check_script(sub):
        return _script("pnpm", sub, rest, lenient)
    return _classify(args[i:], lenient, allow_pm=False)  # `pnpm vitest` runs a bin


def _yarn(args: List[Tok], lenient: bool) -> Optional[str]:
    if not lenient and args and args[0].value in _INFO:
        return None  # `yarn --version` is not a bare `yarn` (an install)
    i = _skip_opts(args, 0, {"--cwd"})
    if i >= len(args):
        return "yarn install"
    sub, rest = args[i].value, args[i + 1:]
    if sub is None or sub in _INFO or sub in _YARN_NOT_A_JOB:
        return None
    if sub in _YARN_INSTALL:
        return "yarn install"
    if sub == "test":
        return _script("yarn", "test", rest, lenient)
    if sub in ("run", "run-script"):
        return _script("yarn", rest[0].value, rest[1:], lenient) if rest else None
    if sub == "exec":
        return _classify(rest, lenient, allow_pm=False)
    if sub == "dlx":
        return _npx(rest, lenient)
    if sub.startswith(("test", "build")) or _is_check_script(sub):
        return _script("yarn", sub, rest, lenient)
    return _classify(args[i:], lenient, allow_pm=False)  # `yarn vitest` runs a bin


def _python(args: List[Tok], lenient: bool) -> Optional[str]:
    i = 0
    while i < len(args):
        v = args[i].value
        if v is None:
            return None
        if v in ("-X", "-W"):
            i += 2
        elif v == "-m":
            if i + 1 >= len(args):
                return None
            module, rest = args[i + 1].value, args[i + 2:]
            if module in ("pytest", "py.test"):
                return _pytest(rest, lenient)
            if module == "pip":
                return _pip(rest, lenient)
            if module == "playwright":
                return _playwright(rest, lenient)
            return None
        elif v.startswith("-") and v not in ("-", "-c"):
            i += 1
        else:
            return None  # a script or -c: its contents are not read
    return None


def _playwright(args: List[Tok], lenient: bool) -> Optional[str]:
    pos = _positionals(args, set())
    if pos and pos[0] in ("test", "install", "install-deps"):
        return "playwright"
    return "playwright" if lenient and pos else None


def _pip(args: List[Tok], lenient: bool) -> Optional[str]:
    """pip / pip3: heavy when it installs (fetch or build), not --dry-run/--help."""
    i = _skip_opts(args, 0, _PIP_VALUE)
    if i >= len(args) or args[i].value != "install":
        return None
    rest = args[i + 1:]
    if not lenient and any(a.value in ("--dry-run", "--help", "-h") for a in rest):
        return None
    return "pip install"


def _uv(args: List[Tok], lenient: bool) -> Optional[str]:
    """uv sync / uv add / uv pip install / uv pip sync (uv run is a runner, stripped upstream)."""
    i = _skip_opts(args, 0, _UV_VALUE)
    if i >= len(args) or args[i].value is None:
        return None
    sub, rest = args[i].value, args[i + 1:]

    def light(a: List[Tok]) -> bool:
        return not lenient and any(t.value in ("--dry-run", "--help", "-h") for t in a)

    if sub == "sync":
        return None if light(rest) else "uv sync"
    if sub == "add":
        # `uv add` re-locks, then syncs the environment unless told not to: its --frozen
        # skips the sync (unlike `uv sync --frozen`, which installs), and --script only
        # edits a script's inline metadata (uv 0.11.3's help).
        quiet = ("--no-sync", "--frozen", "--script")
        if light(rest) or (not lenient and any(
                (t.value or "").split("=", 1)[0] in quiet for t in rest)):
            return None
        return "uv add"
    if sub == "pip":
        j = _skip_opts(rest, 0, set())
        if j < len(rest) and rest[j].value in ("install", "sync"):
            return None if light(rest[j + 1:]) else "uv pip " + rest[j].value
    return None


def _classify(args: List[Tok], lenient: bool, allow_pm: bool = True) -> Optional[str]:
    args = _strip_runners(args)
    if not args:
        return None
    b, rest = _base(args[0]), args[1:]
    if b is None:
        return None
    if b in ("pytest", "py.test"):
        return _pytest(rest, lenient)
    if b == "vitest":
        return _vitest(rest, lenient)
    if b == "next":
        if rest and rest[0].value == "lint":
            return _check("next lint", rest[1:], lenient)
        return "next build" if rest and rest[0].value == "build" else None
    if b in _CHECKS:
        return _check(b, rest, lenient)
    if b == "playwright":
        return _playwright(rest, lenient)
    if b in _CHROMIUM:
        if not lenient and any(a.value in ("--version", "-version", "--help") for a in rest):
            return None
        return "chromium"
    if _PYTHON.match(b):
        return _python(rest, lenient)
    if b in ("pip", "pip3"):
        return _pip(rest, lenient)
    if b == "uv":
        return _uv(rest, lenient)
    if b == "npx":
        return _npx(rest, lenient)
    if not allow_pm:
        return None
    if b == "npm":
        if not lenient and rest and rest[0].value in ("-v", "--version", "-h", "--help"):
            return None
        return _npm(rest, lenient)
    if b == "pnpm":
        return _pnpm(rest, lenient)
    if b == "yarn":
        return _yarn(rest, lenient)
    return None


def classify(argv: List[str]) -> Optional[str]:
    """The kind of heavy job argv is, or None."""
    return _classify(_toks(argv), lenient=False)


def heavy_family(argv: List[str]) -> bool:
    """Whether the wrapper may run argv. It checks the TOOL, never whether a
    run is targeted: the hook decided with the command as written, and after
    the shell expands it the two must never disagree in the direction of
    refusing a job the hook sent. The wrapper knows a tool by its file name,
    and a shell's name is never on the list. What that tool loads, its
    configuration or the package's script, is the project's, as in a run
    without the slot."""
    return _classify(_toks(argv), lenient=True) is not None


def _held_label(args: List[Tok]) -> Optional[str]:
    """What a host hold refuses of one command (#2160): what the slot gates, and the
    test and build runs it lets through, which name their files or watch. A question
    about a tool (its version, its help, a list of its tests) is no run."""
    label = _classify(args, lenient=False)
    if label:
        return label
    label = _classify(args, lenient=True)
    if label is None or not (label in ("pytest", "vitest")
                             or label.split()[-1].startswith(("test", "build"))):
        return None
    job = _strip_runners(args)
    words = {a.value for a in job}
    if words & {"--version", "--help", "-h"}:
        return None
    if label == "vitest":
        names = [(_base(a) or "").split("@")[0] for a in job]
        if "-v" in words or any(a == "vitest" and b in ("list", "init") for a, b in zip(names, names[1:])):
            return None
    return label


# --- the rewrite ---------------------------------------------------------------

def _shell_string(words: List[Word]) -> Optional[Word]:
    """For `bash -c STRING`: the word holding STRING, or None."""
    i = 1
    while i < len(words):
        v = words[i].value
        if v is None or not v.startswith("-") or v == "-":
            return None
        if not v.startswith("--") and "c" in v[1:]:
            j = i + 1
            while j < len(words) and (words[j].value or "").startswith("-"):
                j += 1
            return words[j] if j < len(words) else None
        i += 1
    return None


def _flock_c_string(words: List[Word]) -> Optional[Word]:
    """For `flock [opts] <lockfile> -c STRING`: the word holding STRING (the `-c`
    form runs it through a shell), or None for the command form."""
    toks = [Tok(w.value, w.raw) for w in words]
    i = _skip_opts(toks, 1, {"-w", "--timeout", "-E", "--conflict-exit-code"})
    if i < len(toks) and toks[i].value and not toks[i].value.startswith("-"):
        i += 1  # the lockfile
    if i < len(toks) and toks[i].value in ("-c", "--command"):
        j = i + 1
        while j < len(toks) and (toks[j].value or "").startswith("-"):
            j += 1
        return words[j] if j < len(words) else None
    return None


def _insertions(command: str, base: int = 0, ctx: Tuple[str, ...] = (),
                labels: Optional[List[str]] = None,
                held: bool = False) -> List[Tuple[int, Tuple[str, ...]]]:
    """Where the wrapper goes: (offset of each heavy command's first word, the
    tuple of enclosing `bash -c` quote characters from outermost to innermost).
    `labels`, when given, gets each heavy command's label, in command order.
    The wrapper carries its own quotes (shlex.quote of a path with a space or a
    single quote), so at each nesting level it must be re-escaped for that level's
    quoting, innermost first, or a spliced quote would break the enclosing string."""
    out: List[Tuple[int, Tuple[str, ...]]] = []
    for simple in _Scanner(command).parse():
        words = simple.words
        first = words[0]
        if first.value == "builtin":
            continue
        if first.value == "command":
            rest = words[1:]
            if rest and rest[0].value in ("-v", "-V"):
                continue  # a lookup, not a run
            if rest and rest[0].value == "-p":
                rest = rest[1:]
            if not rest:
                continue
            words, first = rest, rest[0]
        elif first.value == "exec":
            rest = words[1:]
            if rest and (rest[0].value or "").startswith("-"):
                if _HEAVY_WORD.search(command[first.start:]):
                    raise Unsure("exec with options")
                continue
            if not rest:
                continue
            words, first = rest, rest[0]
        if first.value == "eval":
            if _HEAVY_WORD.search(command[first.end:words[-1].end]):
                raise Unsure("eval")
            continue
        if first.value is not None and first.value.rsplit("/", 1)[-1] in _SHELLS:
            string = _shell_string(words)
            if string is None:
                continue
            raw, inner = string.raw, string.raw[1:-1]
            maps = len(raw) >= 2 and (
                (raw[0] == raw[-1] == "'" and "'" not in inner)
                or (raw[0] == raw[-1] == '"' and not any(ch in inner for ch in '\\$`"')))
            if maps:  # the string's value is its text, so offsets carry over
                out += _insertions(inner, base + string.start + 1, ctx + (raw[0],), labels, held)
            elif _HEAVY_WORD.search(raw):
                raise Unsure("a shell -c string the matcher cannot map")
            continue
        if first.value is not None and first.value.rsplit("/", 1)[-1] == "flock":
            fstr = _flock_c_string(words)
            if fstr is not None:  # the -c form; the command form falls through to _classify
                raw, inner = fstr.raw, fstr.raw[1:-1]
                maps = len(raw) >= 2 and (
                    (raw[0] == raw[-1] == "'" and "'" not in inner)
                    or (raw[0] == raw[-1] == '"' and not any(ch in inner for ch in '\\$`"')))
                if maps:
                    out += _insertions(inner, base + fstr.start + 1, ctx + (raw[0],), labels, held)
                elif _HEAVY_WORD.search(raw):
                    raise Unsure("a flock -c string the matcher cannot map")
                continue
        tokens = [Tok(w.value, w.raw) for w in words]
        label = _held_label(tokens) if held else _classify(tokens, lenient=False)
        if label:
            out.append((base + first.start, ctx))
            if labels is not None:
                labels.append(label)
    return out


def _dq_escape(s: str) -> str:
    """Escape a fragment so its literal value survives one level of double quotes."""
    return (s.replace("\\", "\\\\").replace('"', '\\"')
             .replace("$", "\\$").replace("`", "\\`"))


def _escape_for_ctx(wrapper: str, ctx: Tuple[str, ...]) -> str:
    """Re-quote the wrapper for its nesting: innermost quote level first. A single
    quote in the path (via shlex.quote) breaks an enclosing `'...'`; the `"` that
    shlex.quote then uses breaks an enclosing `"..."` — so each level gets the
    escaping its own quote needs."""
    w = wrapper
    for quote in reversed(ctx):
        if quote == "'":
            w = w.replace("'", "'\\''")
        elif quote == '"':
            w = _dq_escape(w)
    return w


def gate(command: str, wrapper: str, labels: Optional[List[str]] = None,
         held: bool = False) -> Optional[str]:
    """The command with `wrapper` in front of each heavy command in it, or
    None when there is none; `labels`, when given, gets each one's label, as the
    wrapper's record names it. `held`: a host hold stands, so a run the slot lets
    through counts too. Raises Unsure for a construct it does not parse."""
    points = sorted(set(_insertions(command, labels=labels, held=held)), reverse=True)
    if not points:
        return None
    for p, ctx in points:
        # The wrapper carries the shlex-quoted heavy-slot path; inside a quoted
        # `bash -c` string its quotes must be re-escaped for that string, or they
        # close it and the command becomes a different one that still parses.
        w = _escape_for_ctx(wrapper, ctx)
        command = command[:p] + w + " " + command[p:]
    return command


# --- the slot ------------------------------------------------------------------

class NoDataRoot(Exception):
    """No absolute CLAUDLOBBY_ROOT: the slot is host state, never the package dir."""


def _root() -> Path:
    # This file ships inside an immutable release, one directory per release:
    # a slot derived from its own location would split the host's one slot
    # across releases and write into sealed code. Only the data root names it.
    env = os.environ.get("CLAUDLOBBY_ROOT") or ""
    if not os.path.isabs(env):
        raise NoDataRoot("heavy-slot: no absolute CLAUDLOBBY_ROOT data directory, so no "
                         "host slot to take")
    return Path(env)


def slot_dir(root: Optional[Path] = None) -> Path:
    """The host's slot directory: under `root` where a command was given one, else
    as the environment names it."""
    if root is None:
        d = os.environ.get("HEAVY_SLOT_DIR")
        if d:
            return Path(d)
        root = _root()
    return root / "state" / "heavy-slot"


def slot_count(d: Path):
    """(count, where it came from). One file, host-wide, read on every use."""
    f = d / "slots"
    try:
        text = f.read_text().strip()
    except FileNotFoundError:
        return 1, "default"
    except OSError:
        return 1, f"default: {f} is unreadable"
    try:
        n = int(text)
    except ValueError:
        return 1, f"default: {f} holds {text!r}, not a number"
    if not 1 <= n <= 8:
        return 1, f"default: {f} holds {n}, outside 1-8"
    return n, str(f)


# --- the host hold (#2160) -----------------------------------------------------
# One file the operator sets (`claudlobby host hold set`): while it stands, no new
# heavy run starts that asks this host's slot. It ends by itself. The reader and the
# writer of the file are both here, and the two commands load them.

HOLD_FILE = "hold"
HOLD_TIME = "%Y-%m-%dT%H:%M:%SZ"
HOLD_DEFAULT_MIN = 60  # a hold's length where none is named, and an odd file's
HOLD_MAX_MIN = 1440
HOLD_AHEAD_S = 300  # a clock may be set back this far; a time further ahead has not come yet
HOLD_MAX_BYTES = 8192


class Hold(NamedTuple):
    standing: bool  # the clock is inside it
    until: float  # when it ends
    entry: Optional[dict]  # reason, set_by, set_at, until; None for a file that does not read


def _read_hold(f: Path) -> Optional[dict]:
    """The file's four fields, or None for anything else. It is opened only as a
    regular file, and read no further than HOLD_MAX_BYTES."""
    try:
        fd = os.open(f, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = os.read(fd, HOLD_MAX_BYTES + 1)
        if len(raw) > HOLD_MAX_BYTES:
            return None
        rec = json.loads(raw.decode("utf-8"))
        entry = {"reason": rec["reason"], "set_by": rec["set_by"]}
        for key in ("set_at", "until"):
            entry[key] = float(calendar.timegm(time.strptime(rec[key], HOLD_TIME)))
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return None
    finally:
        os.close(fd)
    if not (isinstance(entry["reason"], str) and isinstance(entry["set_by"], str) and entry["set_by"]
            and 0 < entry["until"] - entry["set_at"] <= HOLD_MAX_MIN * 60):
        return None
    return entry


def host_hold(d: Path, now: Optional[float] = None) -> Optional[Hold]:
    """The hold in `d` as every door reads it, or None where there is no file. A file
    that does not read (empty, not this JSON, a folder, a link, a pipe) holds until
    HOLD_DEFAULT_MIN after its own time: someone meant a hold, and a mistake does not
    last. A time further ahead of the clock than HOLD_AHEAD_S has not come yet."""
    f = d / HOLD_FILE
    try:
        found = os.lstat(f)
    except OSError:
        return None  # no file, or a folder that cannot be looked into: no time to end a hold by
    now = time.time() if now is None else now
    entry = _read_hold(f) if stat.S_ISREG(found.st_mode) else None
    since, until = ((found.st_mtime, found.st_mtime + HOLD_DEFAULT_MIN * 60) if entry is None
                    else (entry["set_at"], entry["until"]))
    return Hold(since - HOLD_AHEAD_S <= now < until, until, entry)


def write_host_hold(d: Path, reason: str, by: str, minutes: int, now: float) -> float:
    """Put a hold in place, whole or not at all: a reader finds the old file or the
    new one. Returns when it ends."""
    since = int(now)
    until = since + minutes * 60
    rec = {"reason": reason, "set_by": by, "set_at": _now_iso(since), "until": _now_iso(until)}
    d.mkdir(parents=True, exist_ok=True)
    fd, scrap = tempfile.mkstemp(prefix=HOLD_FILE + ".", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(scrap, d / HOLD_FILE)
    except BaseException:
        os.unlink(scrap)
        raise
    return until


def hold_when(epoch: float, now: float) -> str:
    """A hold's time as a person reads it: the clock, with the date on another day."""
    try:
        at, today = time.localtime(epoch), time.localtime(now)
    except (OverflowError, ValueError, OSError):
        return "?"
    return time.strftime("%H:%M" if at[:3] == today[:3] else "%Y-%m-%d %H:%M", at)


def _refuse_held(hold: Hold, shape: str, profile: Optional[str] = None) -> str:
    """Record a run a host hold refused and give its text: our words and a time made
    here. Nothing from the file goes into either."""
    data = {"where": "host_hold", "shape": shape, "until": _now_iso(hold.until)}
    if profile:
        data["profile"] = profile
    _emit("heavy_slot_refused", data)
    return (f"heavy-slot: NOT RUN: a host hold on heavy jobs stands until "
            f"{hold_when(hold.until, time.time())}, so nothing was started.")


def _plain(text: str) -> str:
    """Free text from the hold file as one line a terminal can take."""
    return "".join(c if c.isprintable() else " " for c in text)[:COMMAND_CAP]


def _hold_status(hold: Optional[Hold], operator: bool, disabled: bool,
                 now: float) -> Tuple[Optional[dict], str]:
    """(what `status --json` holds of the host hold, its line). The reason, who set it
    and since when are for the operator only."""
    if hold is None:
        return None, ""
    entry = hold.entry
    info = {"standing": hold.standing, "readable": entry is not None, "until": _now_iso(hold.until)}
    told = ""
    if operator and entry is not None:
        info.update(reason=entry["reason"], set_by=entry["set_by"], set_at=_now_iso(entry["set_at"]))
        told = (f", set by {_plain(entry['set_by'])} at {hold_when(entry['set_at'], now)}: "
                f"{_plain(entry['reason'])}")
    if not hold.standing:
        if hold.until <= now:
            return info, f"host hold: ended at {hold_when(hold.until, now)}{told}"
        return info, f"host hold: dated ahead of this clock, so it does not stand yet{told}"
    odd = "" if entry is not None else " (the hold file does not read)"
    off = "; the hook is off, so only an explicit run is held" if disabled else ""
    return info, f"HOST HOLD: no new heavy run starts until {hold_when(hold.until, now)}{odd}{told}{off}"


def boot_id() -> str:
    seam = os.environ.get("HEAVY_SLOT_BOOT_ID")
    if seam:
        return seam
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        pass
    try:  # macOS
        out = subprocess.run(["sysctl", "-n", "kern.bootsessionuuid"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        if out:
            return out
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def _now_iso(t: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


# --- what a record may hold of a command --------------------------------------
# What the slot records of a job is kept in its lock file and in every
# heavy_slot_* event, which the plane never prunes, and a holder's record
# reaches the refusal another bot reads. So a record holds a job's SHAPE and
# never its text (#2037): the tool, and the names of the flags it was given,
# with no value, no positional word and no environment assignment.
#
# Redacting values in place is not enough on either side. The wrapper sees argv
# after the shell expanded it, so a secret passed as "$VAR" arrives as a bare
# word with nothing naming it. The hook sees the command as typed, and an
# unparsed one can carry anything, heredoc bodies included. A shape keeps
# neither.

def _flag_name(word: Optional[str]) -> Optional[str]:
    """A flag's name without its value: `--maxfail=2` gives `--maxfail`, and a
    short flag keeps one letter, since `-kEXPR` glues the value on."""
    if not word or not word.startswith("-") or word in ("-", "--"):
        return None
    m = re.match(r"(--[A-Za-z0-9][A-Za-z0-9-]{0,39}|-[A-Za-z0-9])", word)
    return m.group(1) if m else None


def _cap(text: str) -> str:
    return text if len(text) <= COMMAND_CAP else text[:COMMAND_CAP - 1] + "…"


def _tool(argv: List[str]) -> str:
    """What a job runs (`pytest`, `npm ci`, ...): the classifier's label, never
    an argument."""
    toks = _toks(argv)
    try:
        label = _classify(toks, lenient=True)
        run = _strip_runners(toks)
    except Exception:  # a record must still be written
        label, run = None, toks
    return label or (_base(run[0]) if run else None) or "?"


def _shape_argv(argv: List[str]) -> str:
    """A job's shape from the argv the wrapper runs: its tool, then the flag
    names given to the tool (the runners in front of it are dropped)."""
    try:
        run = _strip_runners(_toks(argv))
    except Exception:
        run = _toks(argv)
    flags = [f for f in (_flag_name(t.value) for t in run[1:]) if f]
    return _cap(" ".join([_tool(argv)] + flags))


_TOOL_WORDS = {"pytest", "py.test", "vitest", "next", "playwright", "npm", "pnpm", "yarn",
               "npx", "pip", "pip3", "uv"} | set(_CHROMIUM)


def _shape_text(text: str) -> str:
    """A command's shape from its text as typed, which may not parse: the heavy
    tool words and the flag names in it, and nothing else."""
    words = []
    for raw in text.split():
        w = raw.strip("'\"`();&|{}<>")
        base = w.rsplit("/", 1)[-1]
        if base in _TOOL_WORDS or _PYTHON.match(base):
            words.append(base)
        else:
            f = _flag_name(w)
            if f:
                words.append(f)
    return _cap(" ".join(words)) or "?"


def _tool_of(rec: dict) -> str:
    """A holder's tool: its record's own. A record from before the field existed
    gives the first tool word of its shape. Never its command."""
    if isinstance(rec.get("tool"), str) and rec["tool"]:
        return rec["tool"]
    return _public(rec)["shape"].split(" ", 1)[0] or "a heavy job"


def _public(rec: dict) -> dict:
    """A record as it may be shown or emitted: a shape and no command. A record
    written before shapes existed has its command reduced to one here."""
    out = {k: v for k, v in rec.items() if k != "command"}
    if not isinstance(out.get("shape"), str):
        # such a command was one argv joined, so it is read back as one
        text = rec.get("command") or ""
        try:
            words = shlex.split(text)
        except ValueError:
            words = None
        out["shape"] = (_shape_argv(words) if words else _shape_text(text)) if text else ""
    return out


def _read(fd: int) -> dict:
    try:
        rec = json.loads(os.pread(fd, 65536, 0).decode("utf-8", "replace") or "{}")
    except (OSError, ValueError):
        return {}
    return rec if isinstance(rec, dict) else {}


def _write(fd: int, rec: dict, sync: bool = True) -> None:
    """Write over the old record, with spaces over what is longer of it, then cut
    those. The file is never empty in between: the keeper of a runner killed there
    still finds the record it must close (#2845)."""
    data = (json.dumps(rec, sort_keys=True) + "\n").encode()
    os.pwrite(fd, data.ljust(os.fstat(fd).st_size), 0)
    os.ftruncate(fd, len(data))
    if sync:
        os.fsync(fd)


def _slot_number(p: Path) -> int:
    return int(re.sub(r"\D", "", p.name) or 0)


def probe(d: Path, n: int, extra: bool = False):
    """[(slot, held, record)] without disturbing a holder: a shared lock taken
    and dropped at once. With extra, a slot file beyond the count is shown too
    (a job may still hold it after the count was lowered)."""
    paths = {d / f"slot-{i}.lock" for i in range(n)}
    if extra and d.is_dir():
        paths |= set(d.glob("slot-*.lock"))
    out = []
    for p in sorted(paths, key=_slot_number):
        try:
            fd = os.open(p, os.O_RDONLY)
        except OSError:
            out.append((_slot_number(p), False, {}))
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                held = True
            else:
                held = False
                fcntl.flock(fd, fcntl.LOCK_UN)
            out.append((_slot_number(p), held, _read(fd)))
        finally:
            os.close(fd)
    return out


def _acquire(d: Path, n: int):
    """(slot, fd) holding the slot's exclusive lock, or None when every slot
    is taken. The fd is not inheritable, so a child never holds the lock."""
    d.mkdir(parents=True, exist_ok=True)
    for attempt in range(2):
        for i in range(n):
            fd = os.open(d / f"slot-{i}.lock", os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            return i, fd
        if attempt == 0:
            time.sleep(0.05)  # a status probe holds its shared lock for microseconds
    return None


def _who(rec: dict) -> str:
    return f"{rec.get('fleet') or '?'}/{rec.get('bot') or '?'}"


def _clock(epoch: Optional[float]) -> str:
    return time.strftime("%H:%M", time.localtime(epoch)) if epoch else "?"


def _mins(start: float, end: float) -> str:
    return f"{int((end - start) // 60)} min"


def _epoch(rec: dict, key: str) -> Optional[float]:
    v = rec.get(f"{key}_epoch")
    if isinstance(v, (int, float)):
        return float(v)
    text = rec.get(f"{key}_at")
    if isinstance(text, str):
        try:
            return float(calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ")))
        except ValueError:
            return None
    return None


def _latest(rec: dict) -> str:
    """When a plain run under way is stopped at the latest, by the lines it started
    with: its limit and the time its end may take, up to the full minute. Nothing for
    a run without a limit: a render's lines hold no `stop` (it keeps its own words),
    the lines of a run started by an older version no `max_minutes`."""
    try:
        lines = rec["lines"]
        if lines["stop"] == "off":
            return ""
        end = _epoch(rec, "started") + lines["max_minutes"] * 60 + lines["stopped_within_s"]
        return f", stopped at {_clock(-(-end // 60) * 60)} at the latest"
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return ""


def _holding(rec: dict, now: float) -> str:
    if rec.get("state") != "held":
        return "a holder that has not written its record yet"
    start = _epoch(rec, "started")
    mins = f" ({_mins(start, now)})" if start else ""
    return f"{_who(rec)} running {_tool_of(rec)} since {_clock(start)}{mins}{_latest(rec)}"


def refusal(holders: List[dict], n: int, now: float, ticket: Optional[dict] = None,
            turn: Optional[dict] = None) -> str:
    """Why a call did not run. With the caller's ticket (as _ticket_summary
    shows it) it says where the caller stands in the queue, and with `turn`
    that a free slot is that ticket's turn."""
    pace = "one at a time" if n == 1 else f"at most {n} at a time"
    if turn is not None:
        why = (f"NOT RUN: a heavy-job slot on this host is free, but it is another caller's "
               f"turn: ticket {turn['n']}, {_who(turn)}, waiting since {_clock(turn['since'])}.")
    else:
        who = "; ".join(_holding(h, now) for h in holders) or "holders not recorded"
        why = f"NOT RUN: this host's heavy-job slot is taken ({len(holders)} of {n}): {who}."
    text = f"{why} Heavy jobs run {pace} on this host so it does not thrash (#1686)."
    if ticket is not None:
        text += (f" They take turns in a queue (#2124): you hold ticket {ticket['n']}, place "
                 f"{ticket['place']} of {ticket['queued']}, kept while you retry within "
                 f"{_span(ticket['idle_s'])} of a slot coming free.")
    return text + (" Retry this later and do other work meanwhile; do not wait in a sleep "
                   "loop. A run that names its test files is not gated.")


def _holder_summary(rec: dict) -> dict:
    out = {k: rec.get(k) for k in ("slot", "fleet", "bot", "started_at", "pid")}
    out.update(tool=_tool_of(rec), shape=_public(rec)["shape"])
    return out


# --- the queue -----------------------------------------------------------------
# The slots alone bound concurrency but do not share it: after a release the
# next process to call flock wins, so a caller that takes the slot again at once
# beats every waiter that polls (#2124). So a call that cannot take a slot takes
# a ticket, kept under its fleet and bot so that the same bot's next call finds
# it, and a free slot goes only to the head of the queue: the oldest ticket from
# a fleet other than the one that took a slot last, else the oldest ticket.
# Nobody waits inside this script: a bot's turn waits on the hook, and its Bash
# call on the wrapper, so a refused call still exits 75 and its caller retries.
#
# A waiter shows that it still waits only by calling again: its process ends
# with the refusal, so no lock can stand for it. Nothing expires while every
# slot is held, since nobody can be served and a waiter need not poll through a
# long suite. Once a slot is free, a ticket whose holder has been silent for
# TICKET_IDLE_S is dropped, so an abandoned ticket idles a free slot that long
# at most, once.
#
# The queue is the record in state/heavy-slot/queue.lock, written under that
# file's lock as a slot's record is under its own. It is soft state and never
# fsynced, so a decision holds the lock for milliseconds even under iowait.

TICKET_IDLE_S = 180  # about three missed polls at a 60 s retry
QUEUE_LOCK_WAIT_S = 2.0  # a decision holds the queue's lock for milliseconds


def ticket_idle_s() -> int:
    """TICKET_IDLE_S, or HEAVY_SLOT_TICKET_IDLE_S (whole seconds, 1 or more)
    from this process's environment."""
    try:
        idle = int(os.environ.get("HEAVY_SLOT_TICKET_IDLE_S") or TICKET_IDLE_S)
    except ValueError:
        return TICKET_IDLE_S
    return idle if idle >= 1 else TICKET_IDLE_S


def _span(seconds: int) -> str:
    return f"{seconds // 60} min" if seconds % 60 == 0 else f"{seconds} s"


def _identity() -> Tuple[str, str]:
    """(fleet, bot): the caller, as its record and its ticket name it."""
    return (os.environ.get("FLEET_NAME") or os.environ.get("CLAUDLOBBY_FLEET") or "",
            os.environ.get("BOT_ID") or os.environ.get("BOT_NAME") or "")


def _open_queue(d: Path) -> Tuple[Optional[int], Optional[str]]:
    """(an fd holding the queue's lock, None), or (None, why not), and then the
    caller decides on the slots alone, as before the queue, rather than hang or
    fail: when the queue is switched off (`no-queue`, why is None), when its lock
    is not had within QUEUE_LOCK_WAIT_S (a stopped process holds it), or when
    its file cannot be made."""
    if (d / "no-queue").exists():
        return None, None
    try:
        d.mkdir(parents=True, exist_ok=True)
        fd = os.open(d / "queue.lock", os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as e:
        return None, f"queue.lock cannot be opened: {e.strerror}"
    deadline = time.monotonic() + QUEUE_LOCK_WAIT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd, None
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None, f"queue.lock was not had within {QUEUE_LOCK_WAIT_S:g} s"
            time.sleep(0.01)


def _ticket_ok(t) -> bool:
    return (isinstance(t, dict) and isinstance(t.get("n"), int)
            and all(isinstance(t.get(k), str) for k in ("fleet", "bot"))
            and all(isinstance(t.get(k), (int, float)) for k in ("since", "seen")))


def _queue_of(rec: dict) -> dict:
    """The queue a record holds. Anything else, a damaged file included, is an
    empty queue."""
    if not (isinstance(rec.get("next"), int) and isinstance(rec.get("tickets"), list)):
        return {"v": 1, "next": 1, "tickets": []}
    return {"v": 1, "next": rec["next"], "tickets": [t for t in rec["tickets"] if _ticket_ok(t)]}


def peek_queue(d: Path) -> Tuple[dict, bool]:
    """(the queue, whether its lock stayed held), without disturbing a decider:
    a shared lock taken and dropped at once, as probe takes a slot's."""
    try:
        fd = os.open(d / "queue.lock", os.O_RDONLY)
    except OSError:
        return _queue_of({}), False
    try:
        for attempt in range(2):
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                if attempt == 0:
                    time.sleep(0.05)  # a decision holds it for milliseconds
                continue
            try:
                return _queue_of(_read(fd)), False
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        return _queue_of(_read(fd)), True
    finally:
        os.close(fd)


def _live(tickets: List[dict], slots, now: float, idle: int):
    """(the tickets still waiting, the dropped ones with how long each was
    silent once a slot was free). While every slot is held, none is dropped;
    otherwise silence counts from when the longest-free slot came free (0 for
    one never used, or whose holder died unreleased)."""
    free = [rec for _, held, rec in slots if not held]
    if not free:
        return list(tickets), []
    since = min(_epoch(rec, "released") or 0.0 for rec in free)
    live, dropped = [], []
    for t in tickets:
        silent = now - max(t["seen"], since)
        if silent <= idle:
            live.append(t)
        else:
            dropped.append((t, int(silent)))
    return live, dropped


def _last_fleet(slots) -> Optional[str]:
    """The fleet that took a slot last, holding it still or not: while another
    fleet waits, the next turn is not this fleet's."""
    takes = []
    for _, _, rec in slots:
        start = _epoch(rec, "started")
        if start is not None:
            takes.append((start, rec.get("fleet") or ""))
    return max(takes)[1] if takes else None


def _served(live: List[dict], slots) -> List[dict]:
    """The tickets in the order they are served: oldest first, except that the
    oldest ticket from a fleet other than the last taker's goes ahead."""
    order = sorted(live, key=lambda t: t["n"])
    last = _last_fleet(slots)
    for i, t in enumerate(order):
        if last is not None and t["fleet"] != last:
            order.insert(0, order.pop(i))
            break
    return order


def take_turn(q: dict, slots, me: Tuple[str, str], tool: str, now: float, idle: int):
    """One caller's decision on the queue, pure: (may, mine, queued, order,
    dropped). The caller's live ticket is refreshed, or a new one, numbered but
    not yet issued, goes in at the back (a dropped one is not revived); `queued`
    says whether it held one before this call. `order` is the live tickets in
    the order they are served, and the caller may take a slot when its ticket is
    among the first, one per free slot."""
    live, dropped = _live(q["tickets"], slots, now, idle)
    mine = next((t for t in live if (t["fleet"], t["bot"]) == me), None)
    queued = mine is not None
    if mine is None:
        mine = {"n": q["next"], "fleet": me[0], "bot": me[1], "tool": tool, "since": int(now)}
        live.append(mine)
    mine["seen"] = int(now)
    order = _served(live, slots)
    free = sum(1 for _, held, _ in slots if not held)
    return any(t is mine for t in order[:free]), mine, queued, order, dropped


def settle(q: dict, order: List[dict], mine: dict, queued: bool, ahead: bool,
           take: bool) -> None:
    """Write one decision back into q. The caller's ticket stays while it is
    needed: when the call is refused, and when the hook lets a queued caller
    through, since the wrapper then takes its turn. A take, or a call the hook
    lets through without a ticket, leaves none."""
    keep = not ahead or (queued and not take)
    q["tickets"] = order if keep else [t for t in order if t is not mine]
    if keep and not queued:
        q["next"] = mine["n"] + 1  # the ticket is issued


def _decide(d: Path, n: int, tool: str, take: bool):
    """One door's decision, under the queue's lock, the same for the hook and
    the wrapper: (got, slots, mine, order, why, read). `got` is the (slot, fd)
    the wrapper took (`take`), True when the hook may let the call through, else
    None; `slots` is the snapshot decided on. `mine` is the ticket the caller
    holds now, or the one it waited on; it and `order` are None and [] when
    there is no such ticket or the slots alone decided, and `why` then says why,
    unless the queue is switched off. `read` says the queue was read and written
    back, so a caller it holds no ticket for has not waited in it (#1645)."""
    idle, now = ticket_idle_s(), time.time()
    qfd, why = _open_queue(d)
    dropped: list = []
    try:
        slots = probe(d, n)
        q = _queue_of(_read(qfd) if qfd is not None else {})
        before = json.dumps(q, sort_keys=True)
        may, mine, queued, order, dropped = take_turn(q, slots, _identity(), tool, now, idle)
        got = (_acquire(d, n) if take else True) if may else None
        if qfd is not None:
            settle(q, order, mine, queued, got is not None, take)
            if json.dumps(q, sort_keys=True) != before:
                try:
                    _write(qfd, q, sync=False)
                except OSError as e:
                    why = f"the queue could not be written: {e.strerror}"
    finally:
        if qfd is not None:
            os.close(qfd)
    _emit_dropped(dropped if qfd is not None else [], idle)
    read = qfd is not None and not why
    if qfd is None or (got is not None and not queued):
        return got, slots, None, [], why, read
    return got, slots, mine, order, why, read


def _refuse(d: Path, where: str, shape: str, n: int, slots, mine, order, why,
            profile: Optional[str] = None) -> str:
    """Record a refusal on the plane and give its text."""
    now, idle = time.time(), ticket_idle_s()
    holders = [rec for _, held, rec in slots if held]
    free = len(slots) - len(holders)
    turn = order[0] if free and order and order[0] is not mine else None
    if not holders and turn is None:
        # a slot looked free when the decision was made, and someone took it
        holders = [rec for _, held, rec in probe(d, n) if held] or [rec for _, _, rec in slots]
    ticket = None if mine is None else _ticket_summary(mine, order, idle)
    data = {"where": where, "shape": shape, "holders": [_holder_summary(h) for h in holders]}
    if profile:
        data["profile"] = profile
    if ticket is not None:
        data["ticket"] = ticket
    if why:
        data["queue"] = why
    _emit("heavy_slot_refused", data)
    return "heavy-slot: " + refusal(holders, n, now, ticket, turn)


def _ticket_summary(t: dict, order: List[dict], idle: int, now: Optional[float] = None) -> dict:
    """A ticket as events and status show it, in one shape everywhere."""
    out = {"n": t["n"], "fleet": t["fleet"], "bot": t["bot"], "tool": t.get("tool") or "?",
           "since": _now_iso(t["since"]), "last_try": _now_iso(t["seen"]), "idle_s": idle}
    places = [x["n"] for x in order]
    if t["n"] in places:
        out.update(place=places.index(t["n"]) + 1, queued=len(places))
    if now is not None:
        out["waited_s"] = int(now - t["since"])
    return out


def _waited_s(mine: Optional[dict], read: bool, now: float) -> Optional[int]:
    """A run's wait in the queue, in whole seconds to `now` (#1645): from its
    ticket's issue; 0 for a take with no ticket in a queue that was read; None
    when the queue was not read (switched off, or its lock or file failed),
    since a caller refused then held no ticket to time it by."""
    if mine is not None:
        return int(now - mine["since"])
    return 0 if read else None


def _emit_dropped(dropped, idle: int) -> None:
    for t, silent in dropped:
        _emit("heavy_slot_ticket_dropped", {"ticket": _ticket_summary(t, [], idle),
                                            "silent_s": silent})


def _queue_line(place: int, t: dict, now: float, idle: int, next_places: int) -> str:
    return (f"queue {place}: ticket {t['n']}, {_who(t)} ({t.get('tool') or '?'}), waiting "
            f"since {_clock(t['since'])} ({_mins(t['since'], now)}), last try "
            f"{_clock(t['seen'])}; dropped after {_span(idle)} silent once a slot is free"
            + (" — next" if place <= next_places else ""))

# --- the record on the plane ---------------------------------------------------

# The events that end a run: _emit waits for them, whoever sends them.
END_EVENTS = ("heavy_slot_stopped", "heavy_slot_released")


def _emit(event: str, data: dict) -> None:
    """Best-effort: a fleet event through the one door, in a detached shell the
    job never waits on. For END_EVENTS the shell runs in the foreground, bounded
    by EMIT_WAIT_S, where a detached one could die before it sent anything: at the
    end of a run, whose caller may end every process the run left behind, and in
    the render keeper, about to kill the cgroup that shell runs in."""
    seam = os.environ.get("HEAVY_SLOT_EVENTS_FILE")
    if seam:
        with open(seam, "a") as fh:
            fh.write(json.dumps({"type": event, "data": data}, sort_keys=True) + "\n")
        return
    if os.environ.get("PLANE_EMIT_DISABLED") == "1":
        return
    # The lib-common of this file's own release. The mutable data root never
    # selects installed code; a copy with no lib-common beside it emits nothing.
    lib = str(Path(__file__).resolve().parent)
    wait = event in END_EVENTS
    script = ('( . "$1/lib-common.sh" >/dev/null 2>&1 || exit 0; '
              'emit_fleet_event "$2" heavy-slot "$3" ) </dev/null >/dev/null 2>&1'
              + ("" if wait else " &"))
    try:
        subprocess.run(["bash", "-c", script, "heavy-slot", lib, event,
                        json.dumps(data, sort_keys=True)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=EMIT_WAIT_S if wait else 10)
    except (OSError, subprocess.SubprocessError):
        pass


# --- the render profile ----------------------------------------------------------
# A headless browser render (#2039) runs only inside the host's render lines
# (#2221, #2043), in a systemd user scope of its own, watched by the process
# that started it. The lines are host config (state/heavy-slot/render-lines).
# RENDER_LINES holds this host's numbers, the primary host's ruled lines and
# bounds, and stands in for a host with no file until a design sizes them from
# each host's own spec. A start line holds AT its number; a stop line is crossed
# only PAST it, and one reading past it is enough: the ruled lines name no
# debounce, so a render notices a crossing within one poll_s. Where the render
# shares a line with the plain run (stop_mib, poll_s), it keeps the run's bounds.

RENDER_LINES = {
    "start_mib": 4820.0,   # start only while MemAvailable is at least this
    "start_load1": 16.0,   # ... and the 1-minute load is under this
    "stop_mib": 3800.0,    # kill the scope once MemAvailable is under this
    "stop_load5": 25.0,    # ... or the 5-minute load is over this
    "stop_load1": 40.0,    # ... or the 1-minute load is over this
    "poll_s": 2.0,         # seconds between two readings
    "max_minutes": 45.0,   # a render still running after this is killed too
    "stop_mib_floor": 3000.0,  # a bound: stop_mib may not go under this
    "notice_within_s": 6.0,    # a bound: poll_s may not go over this
}
RENDER_LINES_FILE = "render-lines"
# The job's session bus. A Chromium that reaches it asks systemd for a scope of
# its own and moves its browser out of the job's (#2221), so the job must not
# reach it. Unset or empty is no cut: libdbus, GDBus and sd-bus all fall back to
# $XDG_RUNTIME_DIR/bus (measured 2026-10-19). An address that leads nowhere is.
# systemd-run keeps the real bus, which it needs to make the scope.
NO_BUS = "unix:path=/nonexistent"
SCOPE_GRACE_S = 60  # systemd's own time limit on the scope trails the runner's by this
EMIT_WAIT_S = 20  # a waited event: emit_fleet_event's own 10 s bound, and the shell around it
SCOPE_START_S = 30.0  # systemd-run has this long to start the scope's keeper
KILL_WAIT_S = 5.0  # a killed scope has this long to empty


class LinesError(Exception):
    """The host's render-lines file cannot be read as lines: every render refuses."""


# The plain run's stop line (state/heavy-slot/run-lines, same format as the render
# lines). stop_mib: stop the job while the host's free memory stays under this many
# MiB; on by default at the host's ruled stop line, the render profile's stop_mib.
# debounce_reads: how many readings in a row must be under it (a whole number).
# poll_s: seconds between two readings (at most 60). grace_s: seconds between
# SIGTERM and SIGKILL. max_minutes: stop the job, the same way, once it has run this
# long from its own start; any positive number up to RUN_MAX_MINUTES, a day, so that
# the clock time its waiters read names one moment. Each reading looks at the time
# too, so the job is stopped within stopped_within_s of its limit as of a crossing.
# A stop line is crossed only UNDER its number, as the render's is: a reading equal
# to it does not stop the job. The bounds are host
# config too: stop_mib may not go under stop_mib_floor, the stop must notice a
# crossing within notice_within_s (debounce_reads x poll_s), and the job must have
# had SIGTERM and, if still running, SIGKILL within stopped_within_s (that notice
# plus grace_s). RUN_LINES holds this host's numbers and stands in for a host
# with no file until a design sizes them from each host's own spec. The one off
# is the line `stop = off`, for the memory and for the time: no number turns the
# stop off.
RUN_LINES = {"stop_mib": 3800.0, "debounce_reads": 2.0, "poll_s": 2.0, "grace_s": 10.0,
             "max_minutes": 150.0, "stop_mib_floor": 3000.0, "notice_within_s": 6.0,
             "stopped_within_s": 21.0, "stop": "on"}
RUN_LINES_FILE = "run-lines"
RUN_MAX_MINUTES = 1440.0  # a plain run's max_minutes at most: a day


def _read_lines(f: Path, defaults: dict, kind: str) -> Optional[dict]:
    """The lines in file f over a copy of defaults, or None when f does not exist.
    The file holds `name = value` lines, and `#` starts a comment. A name it does
    not know, a value that is not a positive number (or is over the most its name
    takes), a file it cannot read, or values that break the bounds they keep
    (_bounds_broken) raise LinesError: a
    typo must never stand in for a line someone set. A `stop` line, where the
    defaults name one (the plain run's), takes the one value `off`."""
    lines = dict(defaults)
    most = {"poll_s": 60.0, **({"max_minutes": RUN_MAX_MINUTES} if kind == "run" else {})}
    try:
        text = f.read_text()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise LinesError(f"{f} is unreadable: {getattr(e, 'strerror', None) or e}")
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        name, eq, value = (part.strip() for part in line.partition("="))
        if not eq or name not in defaults:
            raise LinesError(f"{f} line {number} names no {kind} line (the names: "
                             f"{', '.join(defaults)})")
        if name == "stop":
            if value != "off":
                raise LinesError(f"{f} line {number}: stop takes one value, off; the stop is "
                                 "on while no line says so (#2790)")
            lines[name] = value
            continue
        try:
            number_value = float(value)
        except ValueError:
            number_value = -1.0
        if not 0 < number_value < float("inf") or number_value > most.get(name, number_value):
            raise LinesError(f"{f} line {number}: {name} needs a positive number"
                             + (f" of at most {most[name]:g}" if name in most else ""))
        lines[name] = number_value
    broken = _bounds_broken(lines)
    if broken:
        raise LinesError(f"{f} breaks its bounds: {broken} (#2790)")
    return lines


def _bounds_broken(lines: dict) -> Optional[str]:
    """Why lines break the bounds they carry, or None: stop_mib under
    stop_mib_floor, a crossing noticed later than notice_within_s (debounce_reads
    readings poll_s apart; a render has no debounce and stops on one reading),
    or, where the lines carry stopped_within_s, the job stopped later than that
    (the notice plus grace_s)."""
    if lines["stop_mib"] < lines["stop_mib_floor"]:
        return (f"stop_mib {lines['stop_mib']:g} is under stop_mib_floor "
                f"{lines['stop_mib_floor']:g}")
    reads = lines.get("debounce_reads", 1)
    notice = round(reads * lines["poll_s"], 6)
    if notice > lines["notice_within_s"]:
        how = (f"{reads:g} readings {lines['poll_s']:g} s apart" if reads != 1 else
               f"one reading every {lines['poll_s']:g} s")
        return (f"a crossing would be noticed {notice:g} s after it ({how}), over "
                f"notice_within_s {lines['notice_within_s']:g}")
    if "stopped_within_s" in lines:
        stopped = round(notice + lines["grace_s"], 6)
        if stopped > lines["stopped_within_s"]:
            return (f"the job would be stopped {stopped:g} s after a crossing (that notice and "
                    f"grace_s {lines['grace_s']:g}), over stopped_within_s "
                    f"{lines['stopped_within_s']:g}")
    return None


def render_lines(d: Path) -> Tuple[dict, str]:
    """(the render lines, where they came from): RENDER_LINES with the host's own
    numbers from state/heavy-slot/render-lines over them, read on every use.
    LinesError when the file cannot be read as lines, or breaks its bounds: every
    render refuses."""
    f = d / RENDER_LINES_FILE
    lines = _read_lines(f, RENDER_LINES, "render")
    return (dict(RENDER_LINES), "default") if lines is None else (lines, str(f))


def run_lines(d: Path) -> Tuple[dict, str]:
    """(the plain run's lines, where they came from): RUN_LINES with the host's own
    numbers from state/heavy-slot/run-lines over them, read on every use. LinesError
    when the file cannot be read as lines, breaks its bounds or gives debounce_reads
    a number that is not whole: every plain heavy run refuses. lines["stop"] is
    "off" only when the file says `stop = off`."""
    f = d / RUN_LINES_FILE
    lines = _read_lines(f, RUN_LINES, "run")
    if lines is None:
        lines, source = dict(RUN_LINES), "default"
    else:
        source = str(f)
    if lines["debounce_reads"] != int(lines["debounce_reads"]):
        raise LinesError(f"{f}: debounce_reads needs a whole number")
    lines["debounce_reads"] = int(lines["debounce_reads"])
    return lines, source


# --- what a render reaches ------------------------------------------------------
# A render checks one page, and it reaches only that page's own origin: its scheme,
# host and port. The profile starts the browser itself, so it composes the browser's
# command line: it reads the page from the browser's arguments, adds RENDER_QUIET and
# RENDER_DISABLED_FEATURES whatever the caller passed, and points every connection
# the browser makes at a proxy the runner starts for the run (see "a page render's
# proxy" below), which admits the page's origin and refuses every other, another
# port on the page's own host included. One explicit allow per run admits more
# (`--allow-host ORIGIN`): an origin, scheme://host[:port], admits that origin
# alone, and a bare host its two default origins, https://HOST:443 and
# http://HOST:80. The browser resolves no name itself: every host but the proxy's
# own address is mapped to nothing. A file, data: or about:blank page reaches no
# host, and so does a browser run that opens no page (a version read): it gets no
# proxy, and every host is mapped to nothing. A run whose page it cannot tell (two
# pages, a word that is not a full URL, a host in a form it cannot name exactly) is
# refused, never run open, and so is a page render on a host where a managed
# browser policy is set. For scripts, --page supplies the origin before the
# managed browser starts. Legacy script calls are recorded as reach "open"
# unless the host requires a page declaration.
#
# A switch the profile sets with a value is the profile's: a caller's copy is
# dropped, never merely outranked. Chromium keeps the last copy of a repeated switch
# (base/command_line.cc, AppendSwitchNative), but a launcher script may reorder the
# command line (Debian's chromium wrapper moves every switch before the page to the
# end), so the last copy is not always the profile's. The caller's own disabled
# features are kept, merged into the profile's one --disable-features, and a feature
# the caller enables stays off where the profile disables it: Chromium applies the
# disables first (base/feature_list.cc, InitFromCommandLine).
#
# Sources: Chromium's own switch definitions at its 147.0.7727.101 tag, and the list
# of Chrome switches kept for tools (chrome-launcher, docs/chrome-flags-for-tools.md,
# "the tools list" below). A build that lacks one of these switches or features
# ignores it, as Chromium ignores any switch or feature name it does not know.
RENDER_QUIET = (
    # several subsystems that make requests in the background
    # (chrome/common/chrome_switches.cc): among them extension updates, Safe
    # Browsing, the upgrade detector, Translate and UMA (the tools list)
    "--disable-background-networking",
    # updates to the components listed at chrome://components after startup
    "--disable-component-update",
    # sync to a Google account
    "--disable-sync",
    # sign-in to the browser, and with it the account reconcilor's requests
    # (chrome/browser/signin/account_consistency_mode_manager.cc)
    "--allow-browser-signin=false",
    # metrics are recorded and the report dropped, never sent
    # (components/metrics/metrics_switches.cc)
    "--metrics-recording-only",
    # Domain Reliability Monitoring, which uploads its reports to Google
    "--disable-domain-reliability",
    # client-side phishing detection
    "--disable-client-side-phishing-detection",
    # every extension, with its updates and its own requests, and the built-in
    # ones with background pages, which --disable-extensions does not reach
    "--disable-extensions",
    "--disable-component-extensions-with-background-pages",
    # default apps installed on first run, the first-run tasks and the
    # default-browser check (chrome_switches.cc)
    "--disable-default-apps",
    "--no-first-run",
    "--no-default-browser-check",
    # crash dump collection
    "--disable-breakpad",
    # the field trials of the testing config (components/variations)
    "--disable-field-trial-config",
    # hyperlink auditing pings (chrome_switches.cc)
    "--no-pings",
    # direct connections only, whatever proxy switch or environment the caller
    # set: it overrides every other proxy switch (chrome_switches.cc). A render
    # that reaches no host keeps it; a page render's browser connects through its
    # run's proxy instead, and compose_render puts the proxy's switches in its place.
    "--no-proxy-server",
    # WebRTC sends no UDP but through a proxy, and there is none: an ICE server
    # named by its address never meets the map. A browser reads the first
    # (chrome/common/chrome_switches.cc), a shell built on content alone the
    # second (content/public/common/content_switches.cc).
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
)
# Features that reach a server or the local network on their own (the tools list):
# the autofill server, the certificate transparency component, Cast discovery over
# DIAL and the media router, the feed on the new tab page, the optimization guide
# and Translate; and three a browser starts at startup, read in Chromium 147's own
# source: AI Mode's eligibility check (components/omnibox/browser), the network
# time fetch (components/network_time) and the preconnect to the default search
# engine (chrome/browser/navigation_predictor).
RENDER_DISABLED_FEATURES = (
    "AimEnabled", "AutofillServerCommunication", "CertificateTransparencyComponentUpdater",
    "DialMediaRouteProvider", "InterestFeedContentSuggestions", "MediaRouter",
    "NetworkTimeServiceQuerying", "OptimizationHints", "PreconnectToSearch", "Translate",
)
# What a host is mapped to so that it reaches nothing: Chromium 147 fails a host
# mapped to it as not resolved, before any lookup (net/dns/mapped_host_resolver.cc).
RENDER_NO_HOST = "^NOTFOUND"
# The switches the profile sets: a caller's copy is dropped. host-rules is the
# deprecated alias of host-resolver-rules and does the same
# (services/network/public/cpp/network_switches.cc). Chromium reads no-proxy-server,
# then proxy-pac-url, then proxy-auto-detect, then proxy-server, and the first one
# given decides (chrome/browser/prefs/chrome_command_line_pref_store.cc).
_RENDER_OWNED = ("host-resolver-rules", "host-rules", "disable-features",
                 "webrtc-ip-handling-policy", "force-webrtc-ip-handling-policy",
                 "allow-browser-signin",
                 "proxy-server", "proxy-bypass-list", "proxy-pac-url", "proxy-auto-detect",
                 "no-proxy-server")
# Where a page render's proxy listens off Linux, and then the one host the browser may
# resolve; on Linux the runner picks the address for each run (_render_proxy_host).
RENDER_PROXY_HOST = "127.0.0.1"
# The proxy rule that sends loopback hosts through the proxy too: Chromium sends
# them direct unless the rules say <-loopback>
# (net/proxy_resolution/proxy_host_matching_rules.cc).
RENDER_PROXY_LOOPBACK = "<-loopback>"
_DEFAULT_PORT = {"https": 443, "http": 80}
Origin = Tuple[str, str, int]  # (scheme, host, port), the host as _render_host names it
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
# The only map the profile hands the browser. Chromium drops a rule it cannot parse
# and logs it (net/base/host_mapping_rules.cc), so a map that does not match this
# would let the render run open: it is refused instead.
_RENDER_MAP = re.compile(r"MAP \* \^NOTFOUND(?:, EXCLUDE [0-9a-z.:-]+)*\Z")


class RenderRefused(Exception):
    """A render the profile cannot hold to its page: it is refused, never run open.
    `why` names the kind for the plane (runner, pages, page, host, allow), which
    never carries an argument."""

    def __init__(self, why: str, message: str):
        super().__init__(message)
        self.why = why


def _render_host(text: str, what: str) -> str:
    """text as the browser compares a host: a lowercase DNS name, or an IP address
    (IPv4 dotted, IPv6 bare and compressed). Any other form is refused, since a
    host the map cannot name exactly leaves a guess to decide what is reached."""
    host = text.lower()
    ip = None
    if "%" not in host:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            pass
    if ip is not None:
        if ip.version == 4 or ip.ipv4_mapped is None:
            return ip.compressed
    else:
        labels = host.split(".")
        if (len(host) <= 253 and all(_HOST_LABEL.match(label) for label in labels)
                and not labels[-1].isdigit()):
            return host
    raise RenderRefused("host", f"{what} {text!r} is not a host the profile can name "
                        "exactly: a name of lowercase letters, digits, hyphens and dots, or an "
                        "IPv4 or IPv6 address")


def _render_page(word: str) -> Optional[Origin]:
    """The origin a page reaches, its port its scheme's default when the URL names
    none, or None for a page that reaches none: a file (a file: URL, or an absolute
    path, which the browser opens as one), a data: page or about:blank. Any other
    word is refused: the browser would guess what a bare name or a relative path
    means, and another scheme names no host to hold to."""
    if word.startswith("/"):
        return None
    scheme, colon, _ = word.partition(":")
    scheme = scheme.lower()
    if scheme == "data" and colon or word.lower() == "about:blank":
        return None
    if not colon or scheme not in ("http", "https", "file"):
        raise RenderRefused("page", f"{word!r} is not a page the profile can hold to a host: "
                            "give it as an https://, http:// or file:// URL, a data: URL, "
                            "about:blank, or a file by its absolute path")
    try:
        parts = urllib.parse.urlsplit(word)
        host, port = parts.hostname, parts.port
    except ValueError as e:
        raise RenderRefused("page", f"the page's URL has a host or a port the profile cannot "
                            f"read: {e}")
    if scheme == "file":
        if parts.netloc not in ("", "localhost"):
            raise RenderRefused("page", "a file: URL that names another host is not a file "
                                "page on this host")
        return None
    if any(c.isspace() or ord(c) < 0x20 or c == "\\" for c in word):
        raise RenderRefused("page", "the page's URL holds a space, a control character or a "
                            "backslash, which the browser and the profile could read apart")
    if "@" in parts.netloc:
        raise RenderRefused("page", "the page's URL carries a user name or a password; give "
                            "it without")
    if not host:
        raise RenderRefused("page", "the page's URL names no host")
    if port == 0:
        raise RenderRefused("page", "the page's URL names port 0")
    return scheme, _render_host(host, "the page's host"), port or _DEFAULT_PORT[scheme]


def _render_allow(text: str) -> List[Origin]:
    """The origins `--allow-host` admits. An origin, scheme://host[:port] with an
    http or https scheme, admits that origin alone, its port its scheme's default
    when it names none. A bare host, the form that named a host before origins,
    admits its two default origins, https://HOST:443 and http://HOST:80, and no
    other port. Any other form is refused: another scheme, a path, a query, a
    fragment, a user name or a password, port 0, or a port after a bare host."""
    if "://" not in text:
        host = _render_host(text, "--allow-host")
        return [("https", host, 443), ("http", host, 80)]
    if any(c.isspace() or ord(c) < 0x20 or c == "\\" for c in text):
        raise RenderRefused("allow", "--allow-host holds a space, a control character or a "
                            "backslash")
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError as e:
        raise RenderRefused("allow", f"--allow-host has a host or a port the profile cannot "
                            f"read: {e}")
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORT:
        raise RenderRefused("allow", "--allow-host takes an origin, https://HOST[:PORT] or "
                            "http://HOST[:PORT], or a bare host")
    if "@" in parts.netloc:
        raise RenderRefused("allow", "--allow-host carries a user name or a password; give the "
                            "origin without")
    if parts.path not in ("", "/") or "?" in text or "#" in text:
        raise RenderRefused("allow", "--allow-host names an origin: a scheme, a host and a port, "
                            "with no path, query or fragment")
    if not parts.hostname:
        raise RenderRefused("allow", "--allow-host names no host")
    if port == 0:
        raise RenderRefused("allow", "--allow-host names port 0")
    return [(scheme, _render_host(parts.hostname, "--allow-host"), port or _DEFAULT_PORT[scheme])]


def _url_host(host: str) -> str:
    """A host as a URL or an authority writes it: an IPv6 address in brackets."""
    return f"[{host}]" if ":" in host else host


def _origin_text(o: Origin) -> str:
    return f"{o[0]}://{_url_host(o[1])}:{o[2]}"


def _switch_name(word: str) -> str:
    """A Chromium switch's name: past its prefix, -- or - (base/command_line.cc reads
    the longer first), up to its =."""
    return (word[2:] if word.startswith("--") else word[1:]).split("=", 1)[0]


def _is_switch(word: str) -> bool:
    return word.startswith("-") and word != "-"


def compose_render(argv: List[str], allow: Optional[str] = None, port: Optional[int] = None,
                   host: str = RENDER_PROXY_HOST, *, declared_page: Optional[str] = None
                   ) -> Tuple[List[str], str, List[str], List[Origin]]:
    """(the argv the render runs, what it reaches, the names of the caller's switches
    it dropped, the origins its proxy admits). A Chromium-family browser, behind any
    runner the classifier strips (timeout, env, nice, ...), with at most one page
    among its arguments, is kept to that page's origin: "page-origin", or
    "page-origin+allow" when the allow admits more, every connection going to the
    run's proxy at `host`:`port`; or "no-host" for a page that reaches none or no page at
    all, which gets no proxy and resolves no host. Anything else is a script, which
    starts a browser of its own: it runs as given, "open". RenderRefused when a
    browser's page cannot be told, or for an allow the run cannot use."""
    toks = _toks(argv)
    run = _strip_runners(toks)
    at = len(toks) - len(run)
    if not run or _base(run[0]) not in _CHROMIUM:
        if allow is not None:
            raise RenderRefused("allow", "a script starts a browser of its own, which the "
                                "profile does not hold to a page, so it takes no "
                                "--allow-host")
        return list(argv), "open", [], []
    if any(_base(t) == "xargs" for t in toks[:at]):
        raise RenderRefused("runner", "under xargs the browser takes words from its input, so "
                            "the profile cannot read the page")
    head, words = argv[:at + 1], argv[at + 1:]
    end = words.index("--") if "--" in words else len(words)
    pages = [w for w in words[:end] if not _is_switch(w)] + words[end + 1:]
    if len(pages) > 1:
        raise RenderRefused("pages", f"the browser is given {len(pages)} pages, and a render "
                            "checks one. A switch takes its value after = (--user-data-dir=DIR): "
                            "a word of its own is a page")
    # A managed browser opens blank. Its script navigates the separately declared page.
    page_word = declared_page if declared_page is not None else next(iter(pages), None)
    page = _render_page(page_word) if page_word is not None else None
    origins: List[Origin] = [] if page is None else [page]
    if allow is not None:
        if page is None:
            raise RenderRefused("allow", "a file, data: or about:blank page, or no page at all, "
                                "reaches no host, so it takes no --allow-host")
        origins += [o for o in _render_allow(allow) if o not in origins]
    proxy: List[str] = []
    rules = f"MAP * {RENDER_NO_HOST}"
    if origins:
        if not isinstance(port, int) or not 0 < port < 65536:
            raise ValueError("a page render connects through its proxy: give the proxy's port")
        proxy = [f"--proxy-server=http://{host}:{port}",
                 f"--proxy-bypass-list={RENDER_PROXY_LOOPBACK}"]
        rules += f", EXCLUDE {host}"
    if not _RENDER_MAP.match(rules):
        raise RenderRefused("host", "the host map would not parse, and the browser drops a rule "
                            "it cannot parse")
    kept: List[str] = []
    dropped: List[str] = []
    features: List[str] = []
    for w in words[:end]:
        name = _switch_name(w) if _is_switch(w) else None
        if name == "disable-features":
            features += [f for f in w.partition("=")[2].split(",") if f and f not in features]
        elif name in _RENDER_OWNED:
            dropped.append(name)
        else:
            kept.append(w)
    given = {_switch_name(w) for w in kept if _is_switch(w)}
    quiet = [f for f in RENDER_QUIET if ("=" in f or _switch_name(f) not in given)
             and not (proxy and f == "--no-proxy-server")]
    features += [f for f in RENDER_DISABLED_FEATURES if f not in features]
    reach = ("no-host" if not origins else
             "page-origin+allow" if len(origins) > 1 else "page-origin")
    return (head + kept + quiet + proxy + [f"--disable-features={','.join(features)}",
                                           f"--host-resolver-rules={rules}"] + words[end:],
            reach, sorted(set(dropped)), origins)


# A managed browser policy outranks every switch on a command line
# (components/prefs/pref_value_store.h), so a page render does not run on a host
# where one is set: a file of any name in a managed policy folder of a
# Chromium-family browser (Linux), or a managed preferences file for one (macOS).
_POLICY_FOLDERS = ("etc/chromium/policies/managed", "etc/chromium-browser/policies/managed",
                   "etc/opt/chrome/policies/managed",
                   "etc/opt/chrome_for_testing/policies/managed",
                   "etc/opt/edge/policies/managed", "etc/brave/policies/managed")
_POLICY_PLISTS = ("com.google.Chrome.plist", "org.chromium.Chromium.plist",
                  "com.google.chrome.for.testing.plist", "com.microsoft.Edge.plist",
                  "com.brave.Browser.plist")


def _policy_refusal() -> Optional[str]:
    """Why a page render may not run here, or None: a managed browser policy is
    set. A folder this user cannot read is one the browser, which runs as this
    user, cannot read either. HEAVY_SLOT_POLICY_ROOT stands in for / (a test seam)."""
    root = Path(os.environ.get("HEAVY_SLOT_POLICY_ROOT") or "/")
    for folder in _POLICY_FOLDERS:
        d = root / folder
        try:
            names = os.listdir(d)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            continue
        except OSError as e:
            return f"{d} cannot be read: {e.strerror or e}"
        if names:
            return f"{d} holds {len(names)} managed browser policy file(s)"
    managed = root / "Library" / "Managed Preferences"
    try:
        import pwd
        user = pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        user = os.environ.get("USER") or ""
    for d in ((managed, managed / user) if user else (managed,)):
        for name in _POLICY_PLISTS:
            if (d / name).exists():
                return f"{d / name} is a managed browser policy"
    return None


# The retry rule (the host's render rule; its owner ruled 2026-10-19 that the
# runner enforces it). After a render is killed, whatever killed it (a stop line,
# the time limit, a signal, or its keeper when the runner died), no render starts
# for RENDER_RETRY_S. After RENDER_HOLD_KILLS kills in one local day, renders are
# held until the fleet's manager or the operator lifts the hold (`lift-hold`),
# which names who; time passing never lifts it, and a lift starts the count
# again. The slot's file keeps only its last run, and any job's next run replaces
# it, so the kills and the lifts have a record of their own: RENDER_RECORD_FILE,
# one JSON object per line, which the runner and the keeper add to under its lock.
RENDER_RECORD_FILE = "render-record"
RENDER_RETRY_S = 30 * 60
RENDER_HOLD_KILLS = 2
# A render stopped because its run's own proxy ended (line "proxy"), or because its
# browser's own command line does not carry the proxy the runner composed (line
# "reach"), was not stopped for what it drew from the host: neither is a kill to the
# rule.
RULE_EXEMPT = ("proxy", "reach")


class RecordError(Exception):
    """The render record cannot be read: every render refuses, as for the lines file."""


def _flock_within(fd: int, how: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(fd, how | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)


def render_record(d: Path) -> List[dict]:
    """The render record's entries, oldest first: each a kill or a lift, with its
    epoch. An absent file is an empty record. A file it cannot read, or a line
    that is not such an entry, raises RecordError: a damaged record must never
    read as no kills."""
    f = d / RENDER_RECORD_FILE
    try:
        fd = os.open(f, os.O_RDONLY)
    except FileNotFoundError:
        return []
    except OSError as e:
        raise RecordError(f"{f} is unreadable: {e.strerror or e}")
    try:
        if not _flock_within(fd, fcntl.LOCK_SH, QUEUE_LOCK_WAIT_S):
            raise RecordError(f"{f} stayed locked for {QUEUE_LOCK_WAIT_S:g} s")
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        text = b"".join(chunks).decode()
    except OSError as e:
        raise RecordError(f"{f} is unreadable: {e.strerror or e}")
    except UnicodeDecodeError:
        raise RecordError(f"{f} is not text")
    finally:
        os.close(fd)
    entries = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            entry = None
        epoch = entry.get("epoch") if isinstance(entry, dict) else None
        if (not isinstance(entry, dict) or entry.get("kind") not in ("kill", "lift")
                or isinstance(epoch, bool) or not isinstance(epoch, (int, float))):
            raise RecordError(f"{f} line {number} is not a kill or a lift with its time")
        entries.append(entry)
    return entries


def _record_render(d: Path, entry: dict) -> Optional[str]:
    """Add one entry to the render record: None once it is written, else why not."""
    f = d / RENDER_RECORD_FILE
    try:
        d.mkdir(parents=True, exist_ok=True)
        fd = os.open(f, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    except OSError as e:
        return f"{f} cannot be opened: {e.strerror or e}"
    try:
        if not _flock_within(fd, fcntl.LOCK_EX, QUEUE_LOCK_WAIT_S):
            return f"{f} stayed locked for {QUEUE_LOCK_WAIT_S:g} s"
        os.write(fd, (json.dumps(entry, sort_keys=True) + "\n").encode())
        os.fsync(fd)
        return None
    except OSError as e:
        return f"{f} could not be written: {e.strerror or e}"
    finally:
        os.close(fd)


def _kill_entry(rec: dict, at: float, by: str) -> dict:
    """A kill as the render record keeps it, from the killed run's record."""
    stop = rec.get("stop") if isinstance(rec.get("stop"), dict) else {}
    return {"kind": "kill", "epoch": round(at, 3), "at": _now_iso(at), "by": by,
            "unit": rec.get("unit"), "line": stop.get("line"), "slot": rec.get("slot"),
            "fleet": rec.get("fleet"), "bot": rec.get("bot")}


def _kill_summary(kill: dict) -> dict:
    return {k: kill.get(k) for k in ("at", "line", "by", "unit")}


def _day(epoch: float) -> str:
    """An instant's local date: the runner's TZ, else the host's own zone."""
    return time.strftime("%Y-%m-%d", time.localtime(epoch))


def render_rule(d: Path, n: int, now: float) -> dict:
    """Where the retry rule stands at `now`: the last kill (`last`), when a
    render may start after it (`retry_at`, None once that has passed), and the
    hold that stands, if one does (`hold`: its day, since when, and that day's
    kills). The kills are the render record's, and also a killed render that a
    slot's last record holds and the record lacks (its write failed). A hold
    counts only the kills after the last lift. RecordError when the record
    cannot be read."""
    entries = render_record(d)
    kills = [e for e in entries if e["kind"] == "kill"]
    known = {k.get("unit") for k in kills}
    for _, _, rec in probe(d, n, extra=True):
        released = _epoch(rec, "released")
        stop = rec.get("stop") if isinstance(rec.get("stop"), dict) else {}
        if (rec.get("profile") == "render" and rec.get("ended") == "killed" and released
                and rec.get("unit") not in known and stop.get("line") not in RULE_EXEMPT):
            kills.append(_kill_entry(rec, released, "slot record"))
    kills.sort(key=lambda k: k["epoch"])
    lifts = [e["epoch"] for e in entries if e["kind"] == "lift"]
    lifted = max(lifts) if lifts else None
    by_day: dict = {}
    for k in kills:
        if lifted is None or k["epoch"] > lifted:
            by_day.setdefault(_day(k["epoch"]), []).append(k)
    hold = None
    for day, day_kills in by_day.items():
        if len(day_kills) >= RENDER_HOLD_KILLS:
            since = day_kills[RENDER_HOLD_KILLS - 1]["epoch"]
            if hold is None or since < hold["since"]:
                hold = {"day": day, "since": since, "kills": day_kills}
    last = kills[-1] if kills else None
    retry_at = last["epoch"] + RENDER_RETRY_S if last else None
    return {"last": last, "retry_at": retry_at if retry_at and retry_at > now else None,
            "hold": hold}


def _hold_text(hold: dict) -> str:
    kills = ", ".join(f"{_clock(k['epoch'])} ({k.get('line') or '?'})" for k in hold["kills"])
    return (f"renders are on hold on this host since {_clock(hold['since'])} on {hold['day']}: "
            f"{len(hold['kills'])} renders were killed that day ({kills}). {RENDER_HOLD_KILLS} kills "
            "in one local day hold renders until the fleet's manager or the operator lifts the "
            "hold, and time passing does not lift it (#2221). To lift it, the manager or the "
            "operator runs `heavy-slot.py lift-hold --by NAME --reason TEXT`, which records who "
            "lifted it")


def _rule_refusal(d: Path, n: int, shape: str) -> Optional[int]:
    """The retry rule, read now: None when a render may start, else its exit
    code, with the refusal printed and on the plane like the start line's."""
    now = time.time()
    try:
        rule = render_rule(d, n, now)
    except RecordError as e:
        print(f"heavy-slot: NOT RUN: {e}. No render starts until the record reads (#2221).",
              file=sys.stderr)
        return EX_REFUSED
    hold = rule["hold"]
    if hold is not None:
        why = _hold_text(hold)
        _emit("heavy_slot_refused", {"where": "hold", "profile": "render", "shape": shape,
                                     "day": hold["day"], "since": _now_iso(hold["since"]),
                                     "kills": [_kill_summary(k) for k in hold["kills"]],
                                     "why": why})
        print(f"heavy-slot: NOT RUN: {why}. Tell your manager; retrying does not help until the "
              "hold is lifted.", file=sys.stderr)
        return EX_REFUSED
    if rule["retry_at"] is not None:
        last = rule["last"]
        why = (f"a render was killed at {_clock(last['epoch'])} ({last.get('line') or '?'}), and "
               f"no render starts for {RENDER_RETRY_S // 60} minutes after a kill (#2221). A "
               f"render may start again at {_clock(rule['retry_at'])}")
        _emit("heavy_slot_refused", {"where": "retry", "profile": "render", "shape": shape,
                                     "killed": _kill_summary(last),
                                     "retry_at": _now_iso(rule["retry_at"]), "why": why})
        print(f"heavy-slot: NOT RUN: {why}. Do other work meanwhile; do not wait in a sleep loop.",
              file=sys.stderr)
        return EX_TEMPFAIL
    return None


def _proc_dir() -> Path:
    return Path(os.environ.get("HEAVY_SLOT_PROC") or "/proc")


def _meminfo_mib(path: Path) -> int:
    """MemAvailable of a meminfo file, in MiB. ValueError when it has no such line."""
    with open(path) as fh:
        for line in fh:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    raise ValueError(f"no MemAvailable in {path}")


def _vm_stat_mib(text: str) -> int:
    """Available MiB from vm_stat's text: the pages free, inactive and speculative
    times the page size in vm_stat's own header. One definition with lib-common's
    `avail_ram_mb` on macOS, which fleet-memory-check and the plane host probe
    read. ValueError when the header or any of the three counters is missing."""
    header = re.search(r"page size of (\d+) bytes", text)
    if header is None:
        raise ValueError("vm_stat names no page size")
    pages = 0
    for label in ("free", "inactive", "speculative"):
        counter = re.search(rf"^Pages {label}:\s+(\d+)\.?\s*$", text, re.M)
        if counter is None:
            raise ValueError(f"vm_stat has no `Pages {label}` line")
        pages += int(counter.group(1))
    return pages * int(header.group(1)) // 1048576


def _mem_available_mib() -> int:
    """The host's available memory in MiB: the meminfo under _proc_dir() when it
    exists, else vm_stat (HEAVY_SLOT_VM_STAT names a command to run instead).
    Chosen by what exists, never by the platform, so a test drives either reader
    on either OS. OSError when vm_stat fails, ValueError when a reading is
    malformed."""
    meminfo = _proc_dir() / "meminfo"
    if meminfo.exists():
        return _meminfo_mib(meminfo)
    return _vm_stat_mib(_c_output([os.environ.get("HEAVY_SLOT_VM_STAT") or "vm_stat"]))


def _c_output(argv: List[str]) -> str:
    """What a command prints, run with LC_ALL=C and no input, within 10 s. OSError
    when it cannot run, does not answer in time or exits non-zero."""
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=10, env={**os.environ, "LC_ALL": "C"})
    except subprocess.TimeoutExpired:
        raise OSError(f"{argv[0]} did not answer in 10 s")
    if done.returncode != 0:
        raise OSError(f"{argv[0]} exited {done.returncode}")
    return done.stdout


def host_readings() -> dict:
    """MemAvailable (MiB) and the 1- and 5-minute load, read now. OSError or
    ValueError when the host cannot be read: a gate or a watchdog that cannot
    read the host does not guess."""
    proc = _proc_dir()
    with open(proc / "loadavg") as fh:
        load1, load5 = (float(x) for x in fh.read().split()[:2])
    return {"mem_available_mib": _meminfo_mib(proc / "meminfo"), "load1": load1, "load5": load5}


def _breach(r: dict, lines: dict) -> Optional[Tuple[str, str]]:
    """(the stop line reading r is past, what it reads), or None."""
    if r["mem_available_mib"] < lines["stop_mib"]:
        return "stop_mib", (f"MemAvailable {r['mem_available_mib']} MiB, under "
                            f"{lines['stop_mib']:g} MiB")
    if r["load5"] > lines["stop_load5"]:
        return "stop_load5", f"load5 {r['load5']:.2f}, over {lines['stop_load5']:g}"
    if r["load1"] > lines["stop_load1"]:
        return "stop_load1", f"load1 {r['load1']:.2f}, over {lines['stop_load1']:g}"
    return None


def _gate_refusal(r: dict, lines: dict) -> Optional[str]:
    """Why a render may not start at reading r, or None when it may."""
    if r["mem_available_mib"] < lines["start_mib"]:
        return (f"MemAvailable {r['mem_available_mib']} MiB is under the render start line, "
                f"{lines['start_mib']:g} MiB")
    if not r["load1"] < lines["start_load1"]:
        return (f"load1 {r['load1']:.2f} is not under the render start line, "
                f"{lines['start_load1']:g}")
    crossed = _breach(r, lines)
    if crossed is not None:
        return f"{crossed[1]}: past a stop line already, so the render would be killed at once"
    return None


def _scope_unavailable() -> Optional[str]:
    """Why this host cannot run a render in a scope it can kill, or None."""
    if not sys.platform.startswith("linux"):
        return "a render runs only in a systemd user scope, and this host has no systemd"
    if not Path("/sys/fs/cgroup/cgroup.controllers").exists():
        return ("a render's scope is killed through its cgroup, and this host does not mount "
                "cgroup v2 at /sys/fs/cgroup")
    if shutil.which("systemd-run") is None:
        return "a render runs only in a systemd user scope, and systemd-run is not on PATH"
    return None


def _scope_unit(fleet: str, bot: str, started: float) -> str:
    """The render scope's unit name: whose render, when, and this runner's pid."""
    def part(text: str) -> str:
        return re.sub(r"[^A-Za-z0-9_-]", "_", text)[:40] or "unknown"
    return f"heavy-render-{part(fleet)}-{part(bot)}-{int(started)}-{os.getpid()}"


def _arm_parent_death(signum: int) -> bool:
    """PR_SET_PDEATHSIG: the kernel sends signum to this process when the thread
    that started it ends, however it ends (SIGKILL included)."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(1, int(signum), 0, 0, 0) == 0  # 1 is PR_SET_PDEATHSIG
    except (ImportError, OSError, AttributeError):
        return False


def _set_no_new_privs() -> bool:
    """PR_SET_NO_NEW_PRIVS: from now on no exec by this process, or by anything
    it starts, gains privileges: setuid and setgid bits and file capabilities
    no longer apply. Every child inherits the flag, and nothing can clear it."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(38, 1, 0, 0, 0) == 0  # 38 is PR_SET_NO_NEW_PRIVS
    except (ImportError, OSError, AttributeError):
        return False


def _stat_fields(pid: int) -> Optional[Tuple[int, int, int]]:
    """(parent pid, process group, start time) of a live process; None once it is
    gone or a zombie."""
    try:
        data = Path(f"/proc/{pid}/stat").read_bytes()
        rest = data[data.rindex(b")") + 2:].split()  # the name can hold spaces and parentheses
        if len(rest) < 20 or rest[0] in (b"Z", b"X"):
            return None
        return int(rest[1]), int(rest[2]), int(rest[19])
    except (OSError, ValueError):
        return None


def _stat(pid: int) -> Optional[Tuple[int, int]]:
    """(parent pid, start time) of a live process; None once it is gone or a zombie."""
    fields = _stat_fields(pid)
    return None if fields is None else (fields[0], fields[2])


def _parse_ps(text: str) -> dict:
    """{pid: (ppid, pgid, start)} from `ps -A -o pid=,ppid=,pgid=,stat=,lstart=`;
    a zombie and a row that is not one are skipped. The start identity is the
    lstart text with runs of spaces collapsed."""
    table = {}
    for row in text.splitlines():
        parts = row.split(None, 4)
        if len(parts) < 5 or parts[3].startswith("Z"):
            continue
        try:
            table[int(parts[0])] = (int(parts[1]), int(parts[2]), " ".join(parts[4].split()))
        except ValueError:
            continue
    return table


def _ps_table() -> Optional[dict]:
    """The process table from ps, where there is no /proc; None when ps fails."""
    try:
        return _parse_ps(_c_output(["ps", "-A", "-o", "pid=,ppid=,pgid=,stat=,lstart="]))
    except (OSError, ValueError):
        return None


def _proc_table() -> Optional[dict]:
    """{pid: (ppid, pgid, start)} of every live process: from /proc where there is
    one, else from ps. None when the host cannot be read."""
    if not Path("/proc/self/stat").exists():
        return _ps_table()
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    table = {}
    for name in names:
        if name.isdigit():
            fields = _stat_fields(int(name))
            if fields is not None:
                table[int(name)] = fields
    return table


def _cgroup_of(pid) -> Optional[str]:
    """A process's cgroup v2 path, as /proc/PID/cgroup writes it."""
    try:
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                return line[3:].strip()
    except OSError:
        pass
    return None


def _scope_procs(cgroup: str) -> Optional[List[int]]:
    """The pids in a cgroup: none once it is gone or being removed, None when it
    cannot be read (which never reads as empty)."""
    try:
        return [int(x) for x in Path(f"/sys/fs/cgroup{cgroup}/cgroup.procs").read_text().split()]
    except FileNotFoundError:
        return []
    except OSError as e:
        return [] if e.errno == errno.ENODEV else None
    except ValueError:
        return None


def _pss_mib(pids: List[int]) -> Optional[int]:
    """The summed PSS of these processes, shared pages split between them, or
    None for a reading that failed: none of them read (none left, or no
    smaps_rollup here, as on macOS), or one that could not be read. A process
    that ended before it was read adds nothing (#1645)."""
    total = read = 0
    for pid in pids:
        try:
            with open(f"/proc/{pid}/smaps_rollup", "rb") as fh:
                for line in fh:
                    if line.startswith(b"Pss:"):
                        total += int(line.split()[1])
                        break
        except (FileNotFoundError, ProcessLookupError):
            continue  # it ended, or there is no smaps_rollup here
        except (OSError, ValueError, IndexError):
            return None
        read += 1
    return total // 1024 if read else None


def _note_pss(peak: dict, mib: Optional[int]) -> None:
    """Keep the job's largest PSS reading in peak; a failed one changes nothing."""
    if mib is not None:
        peak["job_pss_mib_high"] = max(mib, peak.get("job_pss_mib_high", mib))


def _duration(seconds: float) -> str:
    return (f"{int(seconds // 60)} min {int(seconds % 60)} s" if seconds >= 60
            else f"{seconds:.1f} s")


class _Scope:
    """A render's scope, and every process found to have left it."""

    def __init__(self, unit: str):
        self.unit = unit
        self.cgroup: Optional[str] = None
        self.escapees: dict = {}  # pid -> start time, so one is found after it is reparented

    def _inside(self, path: str) -> bool:
        return path == self.cgroup or path.startswith(self.cgroup + "/")

    def members(self) -> Tuple[Optional[List[int]], List[int]]:
        """(the scope's pids, None when they cannot be read; the live escapees).
        An escapee is a descendant of the scope's processes, by parent link,
        living outside the scope: a process moved into a scope of its own (a
        browser that reached the session bus, or `systemd-run --user` in the
        job), which killing the scope would miss."""
        scoped = _scope_procs(self.cgroup)
        procs = {}
        try:
            names = os.listdir("/proc")
        except OSError:
            names = []
        for name in names:
            if name.isdigit():
                st = _stat(int(name))
                if st is not None:
                    procs[int(name)] = st
        live = {pid for pid, start in self.escapees.items()
                if pid in procs and procs[pid][1] == start}
        children: dict = {}
        for pid, (ppid, _start) in procs.items():
            children.setdefault(ppid, []).append(pid)
        seen = set(scoped or []) | live
        stack = list(seen)
        while stack:
            for child in children.get(stack.pop(), ()):
                if child in seen:
                    continue
                seen.add(child)
                stack.append(child)
                path = _cgroup_of(child)
                if path is not None and not self._inside(path):
                    self.escapees[child] = procs[child][1]
                    live.add(child)
        return scoped, sorted(live)

    def _cgroup_kill(self) -> None:
        if not (self.cgroup and self.cgroup.endswith(f"/{self.unit}.scope")):
            return  # never anything but the render's own scope
        try:
            with open(f"/sys/fs/cgroup{self.cgroup}/cgroup.kill", "w") as fh:
                fh.write("1")
        except OSError:
            pass  # gone already, or a kernel before 5.14: kill() falls back to each pid

    def kill(self) -> Optional[List[int]]:
        """SIGKILL the whole scope and every escapee, then wait up to KILL_WAIT_S
        for them to go: the pids still alive (none, as it should be), or None
        when the scope could not be read to tell."""
        _, live = self.members()  # escapees are found while their parents live
        self._cgroup_kill()
        deadline = time.monotonic() + KILL_WAIT_S
        while True:
            for pid in live:
                st = _stat(pid)
                if st is not None and st[1] == self.escapees.get(pid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
            scoped, live = self.members()
            if scoped == [] and not live:
                return []
            if time.monotonic() >= deadline:
                return None if scoped is None else sorted(set(scoped) | set(live))
            for pid in scoped or []:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            time.sleep(0.1)


class _Group:
    """A plain run's session, and every process found to have left it."""

    def __init__(self, pgid: int):
        self.pgid = pgid
        self.escapees: dict = {}  # pid -> start, so one is found after it is reparented

    def walk(self) -> Tuple[List[int], List[int]]:
        """(the live pids in the job's process group; the live escapees). An
        escapee is a descendant, by parent link, of a member or of a live escapee,
        whose group is not the job's: a process that called setsid, or setpgid."""
        table = _proc_table()
        if table is None:
            return [], []
        live = {pid for pid, start in self.escapees.items()
                if pid in table and table[pid][2] == start}
        members = sorted(pid for pid, row in table.items() if row[1] == self.pgid)
        children: dict = {}
        for pid, row in table.items():
            children.setdefault(row[0], []).append(pid)
        seen = set(members) | live
        stack = list(seen)
        while stack:
            for child in children.get(stack.pop(), ()):
                if child in seen:
                    continue
                seen.add(child)
                stack.append(child)
                if table[child][1] != self.pgid:
                    self.escapees[child] = table[child][2]
                    live.add(child)
        return members, sorted(live)

    def signal(self, signum: int) -> None:
        _, live = self.walk()  # escapees are found while their parents live
        try:
            os.killpg(self.pgid, signum)
        except OSError:
            pass
        for pid in live:
            try:
                os.kill(pid, signum)
            except OSError:
                pass

    def alive(self) -> List[int]:
        members, live = self.walk()
        return sorted(set(members) | set(live))


class _StopWatch:
    """The debounce of the plain run's stop line, and what it measured. With the
    stop off it still measures, and never stops (#1645)."""

    def __init__(self, lines: dict):
        self.stop = lines["stop_mib"]
        self.need = lines["debounce_reads"]
        self.poll = lines["poll_s"]
        self.off = lines.get("stop") == "off"
        self.run = 0
        self.last: Optional[int] = None
        # a figure enters with its first reading that succeeds: absent, never 0 (#1645)
        self.peak = {"readings": 0, "unreadable": 0}

    def take(self, mib: Optional[int]) -> bool:
        """True once `debounce_reads` readings in a row were under the line, unless
        the stop is off. A reading that failed (None) resets the run and never
        stops."""
        peak = self.peak
        if mib is None:
            peak["unreadable"] += 1
            self.run = 0
            return False
        peak["readings"] += 1
        peak.setdefault("mem_available_mib_start", mib)
        peak["mem_available_mib_low"] = min(mib, peak.get("mem_available_mib_low", mib))
        self.last = mib
        self.run = self.run + 1 if mib < self.stop else 0
        return not self.off and self.run >= self.need

    def reading(self) -> str:
        return (f"free memory {self.last} MiB, under {self.stop:g} MiB for {self.need} "
                f"readings {self.poll:g} s apart")


def _stop(child, group: _Group, grace_s: float) -> Tuple[bool, List[int]]:
    """Stop a plain run: SIGTERM to its group and the processes that left it, then
    SIGKILL after grace_s to what is left. (whether SIGKILL was needed, the pids
    still alive after KILL_WAIT_S, the job's own among them if it never reaped)."""
    def pause() -> None:
        if child.returncode is None:
            try:
                child.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                pass
        else:
            time.sleep(0.25)

    group.signal(signal.SIGTERM)
    deadline = time.monotonic() + grace_s
    while True:
        pause()
        if child.returncode is not None and not group.alive():
            return False, []
        if time.monotonic() >= deadline:
            break
    deadline = time.monotonic() + KILL_WAIT_S
    while True:
        group.signal(signal.SIGKILL)
        pause()
        left = group.alive()
        if child.returncode is None and child.pid not in left:
            left = sorted(left + [child.pid])
        if not left:
            return True, []
        if time.monotonic() >= deadline:
            return True, left


# --- a page render's proxy -----------------------------------------------------
# A page render's browser makes every connection through one proxy, which its runner
# starts for the run and ends with it: `_proxy`, a child process of the runner, never
# a unit, serving a socket the runner opened on the loopback address before it
# composed the browser. The proxy admits the run's origins and refuses every other.
# A CONNECT (https, or a WebSocket) names a host and a port: it is admitted when an
# origin of the run has that host and port, and is named "tunnel HOST:PORT". A
# request in absolute form (plain http) names its origin: it is admitted when the
# run has that origin, and goes on with its Host from its own URL and with
# Connection: close, so its connection carries that one request to that one origin.
# The upstream is fixed by the first request: a later one on the same connection
# closes it, counted as refused when it names another origin. It tells its runner
# it is ready once its hosts are looked up. One selector loop serves every
# connection, PROXY_CONNECTIONS at once at most, each closed after PROXY_IDLE_S
# without a byte either way or PROXY_TOTAL_S in all. A refusal is an empty 403, a
# request it cannot read an empty 400. It writes no
# request line or header anywhere: it reports to its runner an origin it refused, at
# that origin's first refusal (PROXY_REFUSED_NAMED of them, a host named only in the
# form _render_host accepts, any other counted as malformed), and its counts at its
# end. It ends when its runner closes its control pipe, or dies (the kernel's
# parent-death signal, and a check of its parent once that is armed).
PROXY_READY_S = 5.0  # its hosts looked up and its runner told, or the render is refused
PROXY_CONNECTIONS = 64  # connections at once: one more is answered 503 and closed
PROXY_IDLE_S = 120.0  # a connection with no byte either way for this long is closed
PROXY_TOTAL_S = 1800.0  # and any connection after this long
PROXY_LINE_MAX = 8192  # bytes in one line of a request head
PROXY_HEAD_MAX = 32768  # bytes in a request head
PROXY_HEADERS_MAX = 100  # header lines in a request head
PROXY_BUFFER = 65536  # bytes buffered for each direction of a connection
PROXY_REFUSED_NAMED = 32  # refused origins named in the report; more are counted
PROXY_TIMINGS_KEPT = 4096  # open times kept for the 95th percentile; every open is counted
PROXY_AS_MIB = 256  # the proxy's address space, capped on Linux only (macOS does not
#                     enforce RLIMIT_AS)
# The environment a browser reads proxy settings from
# (net/proxy_resolution/proxy_config_service_linux.cc): a page render's job runs
# without these, in either case.
_PROXY_ENV = frozenset(("http_proxy", "https_proxy", "all_proxy", "no_proxy", "auto_proxy",
                        "ftp_proxy", "socks_server", "socks_version"))
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_METHOD = re.compile(r"[A-Z]{1,20}\Z")
_ANSWER = {
    400: b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
    403: b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
    502: b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
    503: b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
}
_TUNNEL_OPEN = b"HTTP/1.1 200 Connection established\r\n\r\n"
# Headers about the connection to the proxy, which an absolute-form request does not
# pass on: it gets its Host from its own URL and Connection: close.
_HOP_HEADERS = frozenset(("connection", "proxy-connection", "keep-alive", "proxy-authorization",
                          "proxy-authenticate", "te", "trailer", "upgrade", "host"))


def _proxy_env(env: dict) -> dict:
    """env without the variables a browser reads proxy settings from."""
    return {k: v for k, v in env.items() if k.lower() not in _PROXY_ENV}


def _proxy_authority(text: str) -> Optional[Tuple[str, int]]:
    """(host, port) from an authority a client sent the proxy, in its one strict
    form: a host _render_host names exactly (an IPv6 address in brackets), a
    colon, and a port of 1 to 65535 with no leading zero. None for any other."""
    if text.startswith("["):
        close = text.find("]")
        if close < 0 or text[close + 1:close + 2] != ":":
            return None
        host, port = text[1:close], text[close + 2:]
        if ":" not in host:
            return None
    else:
        host, colon, port = text.rpartition(":")
        if not colon or ":" in host:
            return None
    if not (port.isascii() and port.isdigit() and len(port) <= 5 and port[0] != "0"
            and int(port) <= 65535):
        return None
    try:
        return _render_host(host, "a host"), int(port)
    except RenderRefused:
        return None


def _proxy_target(target: str) -> Optional[Tuple[str, int, str]]:
    """(host, port, path) from an absolute-form target, http:// only, the port 80
    when it names none; None for any other form."""
    if not target.startswith("http://"):
        return None
    rest = target[7:]
    cut = min([i for i in (rest.find("/"), rest.find("?")) if i >= 0] or [len(rest)])
    authority, path = rest[:cut], rest[cut:]
    if not authority or "@" in authority or "#" in path:
        return None
    if not path.startswith("/"):
        path = "/" + path
    if not ("]:" in authority if authority.startswith("[") else ":" in authority):
        authority += ":80"
    got = _proxy_authority(authority)
    return None if got is None else (got[0], got[1], path)


def _origin_from_text(text: str) -> Origin:
    """An origin as _origin_text writes it; ValueError for any other text."""
    scheme, sep, rest = text.partition("://")
    got = _proxy_authority(rest) if sep and scheme in _DEFAULT_PORT else None
    if got is None:
        raise ValueError(text)
    return scheme, got[0], got[1]


class _ProxyEnd(Exception):
    """The proxy was told to end."""


class _Conn:
    """One client connection to the proxy and, once it is admitted, its upstream."""

    def __init__(self, client: socket.socket, now: float):
        self.client = client
        self.up: Optional[socket.socket] = None
        self.head = b""
        self.c2u = bytearray()
        self.u2c = bytearray()
        self.state = "head"  # head, connecting, open, answering (then closed), closed
        self.born = self.last = now
        self.addrs: List[tuple] = []
        self.asked = self.opened = 0.0  # when its head was read whole, when its upstream opened
        self.down = 0  # bytes from its upstream
        self.key: Optional[str] = None
        self.tunnel = False
        self.tls_target: Optional[Tuple[str, int]] = None
        self.body = 0  # absolute form: request body bytes still to pass on
        self.client_eof = self.up_eof = self.up_shut = False
        self.events: dict = {}  # socket: the events the selector holds for it


class _ProxyServer:
    """The proxy's one loop, its addresses and its counts."""

    def __init__(self, listener: socket.socket, report_fd: int, control_fd: int,
                 origins: List[Origin], idle_s: float, total_s: float, *, https_tunnels_only: bool = False):
        self.listener, self.report_fd, self.control_fd = listener, report_fd, control_fd
        self.origins = origins
        self.https_tunnels_only = https_tunnels_only
        self.tunnels = {(h, p) for scheme, h, p in origins if scheme == "https" or not https_tunnels_only}
        self.plain = {(h, p) for scheme, h, p in origins if scheme == "http"}
        self.idle_s, self.total_s = idle_s, total_s
        self.addresses: dict = {}
        self.sel = selectors.DefaultSelector()
        self.live: List[_Conn] = []
        self.reached: dict = {}
        self.refused: dict = {}
        self.failed: dict = {}
        self.refused_more = self.malformed = self.over_cap = 0
        self.connects = 0  # upstreams opened
        self.connect_ms_max: Optional[float] = None
        self.connect_ms: List[float] = []  # the first PROXY_TIMINGS_KEPT opens, in ms
        self.largest = (0, 0.0)  # the most bytes one upstream sent, and over how long

    def say(self, msg: dict) -> None:
        try:
            os.write(self.report_fd, (json.dumps(msg, sort_keys=True) + "\n").encode())
        except OSError:
            pass

    def look_up(self) -> Optional[str]:
        """Each origin's addresses, looked up once: None, else why not."""
        for _, host, port in self.origins:
            if (host, port) in self.addresses:
                continue
            try:
                literal = ipaddress.ip_address(host)
            except ValueError:
                literal = None
            if literal is not None:
                family = socket.AF_INET6 if literal.version == 6 else socket.AF_INET
                self.addresses[(host, port)] = [(family, (host, port))]
                continue
            try:
                infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except (OSError, UnicodeError) as e:
                return f"{host} could not be looked up: {getattr(e, 'strerror', None) or e}"
            found: List[tuple] = []
            for family, _, _, _, addr in infos:
                if family in (socket.AF_INET, socket.AF_INET6) and (family, addr) not in found:
                    found.append((family, addr))
            if not found:
                return f"{host} has no IPv4 or IPv6 address"
            self.addresses[(host, port)] = found
        return None

    def ready(self) -> dict:
        return {"origins": [_origin_text(o) for o in self.origins],
                "addresses": {f"{_url_host(h)}:{p}": [a[1][0] for a in found]
                              for (h, p), found in self.addresses.items()}}

    def counts(self) -> dict:
        ms = sorted(self.connect_ms)
        size, took = self.largest
        top = self.connect_ms_max
        hop = {"connects": self.connects,
               "connect_ms_p95": round(ms[max(0, -(-len(ms) * 95 // 100) - 1)], 3) if ms else None,
               "connect_ms_max": round(top, 3) if top is not None else None,
               "largest_bytes": size,
               "largest_mb_s": round(size / took / 1e6, 3) if size and took > 0 else None}
        return {"reached": self.reached, "refused": self.refused, "failed": self.failed,
                "refused_more": self.refused_more, "malformed": self.malformed,
                "over_cap": self.over_cap, "hop": hop}

    def serve(self) -> None:
        self.listener.setblocking(False)
        self.sel.register(self.listener, selectors.EVENT_READ, "listen")
        self.sel.register(self.control_fd, selectors.EVENT_READ, "control")
        while True:
            for key, events in self.sel.select(1.0):
                if key.data == "listen":
                    self.accept()
                    continue
                if key.data == "control":
                    try:
                        if os.read(self.control_fd, 4096):
                            continue
                    except OSError:
                        pass
                    raise _ProxyEnd()
                conn, side = key.data
                if conn.state == "closed":
                    continue
                try:
                    self.step(conn, side, events)
                except OSError:
                    self.close(conn)
                self.arm(conn)
            now = time.monotonic()
            for conn in list(self.live):
                if now - conn.last > self.idle_s or now - conn.born > self.total_s:
                    self.close(conn)

    def accept(self) -> None:
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            client.setblocking(False)
            if len(self.live) >= PROXY_CONNECTIONS:
                self.over_cap += 1
                try:
                    client.send(_ANSWER[503])
                except OSError:
                    pass
                client.close()
                continue
            conn = _Conn(client, time.monotonic())
            self.live.append(conn)
            self.arm(conn)

    def step(self, conn: _Conn, side: str, events: int) -> None:
        if side == "u" and conn.state == "connecting":
            self.connected(conn)
            return
        if events & selectors.EVENT_READ:
            if side == "c":
                self.read_client(conn)
            else:
                self.read_up(conn)
        if conn.state in ("closed", "connecting") or not events & selectors.EVENT_WRITE:
            pass
        elif side == "c":
            self.send(conn, conn.client, conn.u2c)
            if conn.state == "answering" and not conn.u2c:
                self.close(conn)
        elif conn.up is not None:
            self.send(conn, conn.up, conn.c2u)
        if conn.state == "open":
            if conn.up_eof and not conn.u2c:
                self.close(conn)
            elif conn.client_eof and not conn.c2u and not conn.up_shut:
                conn.up.shutdown(socket.SHUT_WR)
                conn.up_shut = True

    def send(self, conn: _Conn, sock: socket.socket, buf: bytearray) -> None:
        try:
            sent = sock.send(buf)
        except (BlockingIOError, InterruptedError):
            return
        if sent:
            del buf[:sent]
            conn.last = time.monotonic()

    def read_client(self, conn: _Conn) -> None:
        if conn.state == "head":
            data = conn.client.recv(PROXY_BUFFER)
            if not data:
                self.close(conn)
                return
            conn.last = time.monotonic()
            conn.head += data
            end = conn.head.find(b"\r\n\r\n")
            if end < 0:
                if (len(conn.head) > PROXY_HEAD_MAX
                        or (b"\r\n" not in conn.head and len(conn.head) > PROXY_LINE_MAX)):
                    self.answer(conn, 400)
                return
            head, rest = conn.head[:end], conn.head[end + 4:]
            conn.head = b""
            if len(head) > PROXY_HEAD_MAX:
                self.answer(conn, 400)
                return
            self.on_head(conn, head, rest)
            return
        data = conn.client.recv(max(1, PROXY_BUFFER - len(conn.c2u)))
        if not data:
            if conn.state == "tls-hello":
                self.close(conn)
            else:
                conn.client_eof = True
            return
        conn.last = time.monotonic()
        if conn.tunnel:
            conn.c2u += data
            if conn.state == "tls-hello":
                self.start_tls_tunnel(conn)
            return
        body, more = data[:conn.body], data[conn.body:]
        conn.c2u += body
        conn.body -= len(body)
        if more:
            self.second(conn, more)

    def read_up(self, conn: _Conn) -> None:
        data = conn.up.recv(max(1, PROXY_BUFFER - len(conn.u2c)))
        if not data:
            conn.up_eof = True
            return
        conn.last = time.monotonic()
        conn.down += len(data)
        conn.u2c += data

    def on_head(self, conn: _Conn, head: bytes, rest: bytes) -> None:
        """A request head, read whole: admitted, refused, or not read."""
        conn.asked = time.monotonic()
        lines = head.split(b"\r\n")
        if len(lines) - 1 > PROXY_HEADERS_MAX or any(len(x) > PROXY_LINE_MAX for x in lines):
            return self.answer(conn, 400)
        try:
            text = head.decode("ascii")
        except UnicodeDecodeError:
            return self.answer(conn, 400)
        if any((ord(c) < 0x20 and c not in "\r\n\t") or ord(c) == 0x7F for c in text):
            return self.answer(conn, 400)
        request, *fields = text.split("\r\n")
        words = request.split(" ")
        if (len(words) != 3 or not _METHOD.match(words[0])
                or words[2] not in ("HTTP/1.1", "HTTP/1.0")):
            return self.answer(conn, 400)
        method, target, version = words
        headers = []
        for field in fields:
            name, colon, value = field.partition(":")
            if not colon or not _TOKEN.match(name):
                return self.answer(conn, 400)
            headers.append((name, value.strip(" \t")))
        if method == "CONNECT":
            got = _proxy_authority(target)
            if got is None:
                return self.answer(conn, 400)
            conn.key = f"tunnel {_url_host(got[0])}:{got[1]}"
            if got not in self.tunnels:
                return self.answer(conn, 403)
            conn.tunnel = True
            conn.c2u += rest
            if self.https_tunnels_only:
                # Chromium waits for 200 before sending TLS or a plaintext WebSocket upgrade.
                # The script cannot reach this listener. Inspect Chromium's protocol choice
                # before opening a connection to the declared HTTPS origin.
                conn.tls_target = got
                conn.state = "tls-hello"
                conn.u2c += _TUNNEL_OPEN
                return self.start_tls_tunnel(conn)
            return self.connect(conn, got)
        found = _proxy_target(target)
        if found is None:
            return self.answer(conn, 400)
        host, port, path = found
        conn.key = f"http://{_url_host(host)}:{port}"
        if (host, port) not in self.plain:
            return self.answer(conn, 403)
        names = [n.lower() for n, _ in headers]
        lengths = {v for n, v in headers if n.lower() == "content-length"}
        if ("transfer-encoding" in names or len(lengths) > 1
                or any(not (v.isascii() and v.isdigit()) or len(v) > 15 for v in lengths)):
            return self.answer(conn, 400)
        size = int(lengths.pop()) if lengths else 0
        out = [f"{method} {path} {version}",
               f"Host: {_url_host(host)}" + ("" if port == 80 else f":{port}")]
        out += [f"{n}: {v}" for n, v in headers if n.lower() not in _HOP_HEADERS]
        out.append("Connection: close")
        conn.c2u += ("\r\n".join(out) + "\r\n\r\n").encode("ascii")
        body, more = rest[:size], rest[size:]
        conn.c2u += body
        conn.body = size - len(body)
        if more:
            return self.second(conn, more)
        self.connect(conn, (host, port))

    def start_tls_tunnel(self, conn: _Conn) -> None:
        """Wait for the managed browser's TLS ClientHello before dialing its origin."""
        prefix = conn.c2u
        if len(prefix) < 9:
            return
        # TLSPlaintext header followed by the ClientHello handshake header, both
        # unencrypted. TLS 1.3 also uses a legacy record version on this first flight.
        version = prefix[1:3]
        record_length = int.from_bytes(prefix[3:5], "big")
        if (prefix[0] != 22 or version not in (b"\x03\x01", b"\x03\x02", b"\x03\x03")
                or not 4 <= record_length <= 16384 or prefix[5] != 1
                or int.from_bytes(prefix[6:9], "big") < 41):
            self.refuse(conn.key)
            self.close(conn)
            return
        self.connect(conn, conn.tls_target)

    def second(self, conn: _Conn, data: bytes) -> None:
        """Bytes past the one request an absolute-form connection carries: the
        connection closes, and a second request that names another origin is
        counted as refused."""
        words = data.split(b"\r\n", 1)[0][:PROXY_LINE_MAX].decode("ascii", "replace").split(" ")
        key = None
        if len(words) == 3 and words[0] == "CONNECT":
            got = _proxy_authority(words[1])
            key = got and f"tunnel {_url_host(got[0])}:{got[1]}"
        elif len(words) == 3:
            found = _proxy_target(words[1])
            key = found and f"http://{_url_host(found[0])}:{found[1]}"
        if not key:
            self.malformed += 1
        elif key != conn.key:
            self.refuse(key)
        self.close(conn)

    def refuse(self, key: str) -> None:
        if key in self.refused:
            self.refused[key] += 1
        elif len(self.refused) < PROXY_REFUSED_NAMED:
            self.refused[key] = 1
            self.say({"refused": key})
        else:
            self.refused_more += 1

    def answer(self, conn: _Conn, code: int) -> None:
        """An empty answer, then the connection closes: 403 counts its origin as
        refused, 400 its request as malformed, and 502 its origin as not reached."""
        if code == 403:
            self.refuse(conn.key)
        elif code == 400:
            self.malformed += 1
        elif code == 502:
            self.failed[conn.key] = self.failed.get(conn.key, 0) + 1
            if conn.tls_target is not None:
                self.close(conn)  # the browser already received the tunnel acknowledgement
                return
        if conn.up is not None:
            self.drop_up(conn)
        conn.u2c = bytearray(_ANSWER[code])
        conn.c2u = bytearray()
        conn.state = "answering"

    def connect(self, conn: _Conn, where: Tuple[str, int]) -> None:
        conn.addrs = list(self.addresses.get(where, []))
        conn.state = "connecting"
        self.next_address(conn)

    def next_address(self, conn: _Conn) -> None:
        while conn.addrs:
            family, addr = conn.addrs.pop(0)
            up = socket.socket(family, socket.SOCK_STREAM)
            up.setblocking(False)
            if up.connect_ex(addr) in (0, errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EAGAIN):
                conn.up = up
                return
            up.close()
        self.answer(conn, 502)

    def timed(self, ms: float) -> None:
        """An upstream's open, `ms` after its request head: counted, kept as the
        largest when it is, and kept for the 95th percentile while fewer than
        PROXY_TIMINGS_KEPT are."""
        self.connects += 1
        if self.connect_ms_max is None or ms > self.connect_ms_max:
            self.connect_ms_max = ms
        if len(self.connect_ms) < PROXY_TIMINGS_KEPT:
            self.connect_ms.append(ms)

    def connected(self, conn: _Conn) -> None:
        if conn.up.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
            self.drop_up(conn)
            self.next_address(conn)
            return
        conn.state = "open"
        conn.last = conn.opened = time.monotonic()
        self.timed((conn.opened - conn.asked) * 1000)
        self.reached[conn.key] = self.reached.get(conn.key, 0) + 1
        if conn.tunnel and conn.tls_target is None:
            conn.u2c += _TUNNEL_OPEN

    def arm(self, conn: _Conn) -> None:
        """The events each of its sockets waits for, as its state stands."""
        if conn.state == "closed":
            return
        client = up = 0
        if conn.state == "head":
            client = selectors.EVENT_READ
        elif conn.state == "answering":
            client = selectors.EVENT_WRITE
        else:
            if not conn.client_eof and len(conn.c2u) < PROXY_BUFFER:
                client |= selectors.EVENT_READ
            if conn.u2c:
                client |= selectors.EVENT_WRITE
            if conn.state == "connecting":
                up = selectors.EVENT_WRITE
            else:
                if not conn.up_eof and len(conn.u2c) < PROXY_BUFFER:
                    up |= selectors.EVENT_READ
                if conn.c2u:
                    up |= selectors.EVENT_WRITE
        self.want(conn, conn.client, client, "c")
        if conn.up is not None:
            self.want(conn, conn.up, up, "u")

    def want(self, conn: _Conn, sock: socket.socket, events: int, side: str) -> None:
        had = conn.events.get(sock, 0)
        if events == had:
            return
        if not events:
            self.sel.unregister(sock)
        elif not had:
            self.sel.register(sock, events, (conn, side))
        else:
            self.sel.modify(sock, events, (conn, side))
        conn.events[sock] = events

    def drop_up(self, conn: _Conn) -> None:
        if conn.events.pop(conn.up, 0):
            self.sel.unregister(conn.up)
        conn.up.close()
        conn.up = None

    def close(self, conn: _Conn) -> None:
        if conn.opened and conn.down > self.largest[0]:
            self.largest = (conn.down, time.monotonic() - conn.opened)
        for sock in (conn.client, conn.up):
            if sock is None:
                continue
            if conn.events.pop(sock, 0):
                try:
                    self.sel.unregister(sock)
                except (KeyError, ValueError):
                    pass
            try:
                sock.close()
            except OSError:
                pass
        conn.state = "closed"
        if conn in self.live:
            self.live.remove(conn)


def cmd_proxy(args: List[str]) -> int:
    """`_proxy LISTEN_FD REPORT_FD CONTROL_FD RUNNER_PID [--idle-s=S] [--total-s=S] --
    ORIGIN...`: a page render's proxy, the render profile's own step, never run by
    hand. It looks each origin's host up, says it is ready on REPORT_FD, serves the
    socket listening on LISTEN_FD until CONTROL_FD reads its end, then reports its
    counts. Each ORIGIN is scheme://host:port."""
    try:
        listen_fd, report_fd, control_fd, runner = (int(a) for a in args[:4])
        cut = args.index("--")
        idle_s, total_s = PROXY_IDLE_S, PROXY_TOTAL_S
        https_tunnels_only = False
        for opt in args[4:cut]:
            name, eq, value = opt.partition("=")
            if name == "--idle-s" and eq:
                idle_s = float(value)
            elif name == "--total-s" and eq:
                total_s = float(value)
            elif opt == "--https-tunnels-only":
                https_tunnels_only = True
            else:
                raise ValueError(opt)
        origins = [_origin_from_text(t) for t in args[cut + 1:]]
        if not origins or not idle_s > 0 or not total_s > 0:
            raise ValueError("no origin, or a time that is not above 0")
    except (ValueError, IndexError):
        print("heavy-slot: _proxy is the render profile's own step; run "
              "`heavy-slot.py run --profile render -- chromium ... URL`", file=sys.stderr)
        return 2
    server = _ProxyServer(socket.socket(fileno=listen_fd), report_fd, control_fd, origins,
                          idle_s, total_s, https_tunnels_only=https_tunnels_only)
    if sys.platform.startswith("linux"):
        if not _arm_parent_death(signal.SIGKILL):
            server.say({"error": "the kernel's parent-death signal could not be armed"})
            return 125
        try:
            import resource
            cap = PROXY_AS_MIB * 1024 * 1024
            hard = resource.getrlimit(resource.RLIMIT_AS)[1]
            cap = cap if hard == resource.RLIM_INFINITY else min(cap, hard)
            resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
        except (ImportError, ValueError, OSError) as e:
            server.say({"error": f"the proxy's address space could not be capped: {e}"})
            return 125
    if os.getppid() != runner:  # its runner died before the signal was armed
        return 125

    def end(_signum, _frame):
        raise _ProxyEnd()

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, end)
    try:
        why = server.look_up()
        if why:
            server.say({"error": why})
            return 3
        server.say({"ready": server.ready()})
        server.serve()
    except _ProxyEnd:
        pass
    server.say({"end": server.counts()})
    return 0


def _tcp_listeners(text: str) -> set:
    """The IPv4 addresses that listening TCP sockets are bound to, from /proc/net/tcp."""
    found = set()
    for line in text.splitlines()[1:]:
        fields = line.split()
        if len(fields) > 3 and fields[3] == "0A" and ":" in fields[1]:
            try:
                found.add(socket.inet_ntoa(int(fields[1].split(":")[0], 16).to_bytes(4, sys.byteorder)))
            except (ValueError, OverflowError):
                continue
    return found


def _render_proxy_host(tcp: str = "/proc/net/tcp") -> str:
    """Where a page render's proxy listens. On Linux, a loopback address picked for the
    run: never 127.0.0.1, and none that a listening TCP socket is bound to. Elsewhere,
    RENDER_PROXY_HOST."""
    if not sys.platform.startswith("linux"):
        return RENDER_PROXY_HOST
    try:
        taken = _tcp_listeners(Path(tcp).read_text())
    except OSError:
        taken = set()
    for _ in range(64):
        host = "127.{}.{}.{}".format(secrets.randbelow(256), secrets.randbelow(256),
                                     1 + secrets.randbelow(254))
        if host != "127.0.0.1" and host not in taken:
            return host
    raise RenderRefused("runner", "no loopback address without a listener was free for the "
                        "render's proxy")


class _RenderProxy:
    """A page render's proxy from its runner's side: the socket the browser is
    composed with, the child that serves it once the slot is taken, and what that
    child reported."""

    def __init__(self, host: str = RENDER_PROXY_HOST, *, https_tunnels_only: bool = False):
        self.https_tunnels_only = https_tunnels_only
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.sock.bind((host, 0))
            self.sock.listen(PROXY_CONNECTIONS)
        except OSError:
            self.sock.close()
            raise
        self.host: str = host
        self.port: int = self.sock.getsockname()[1]
        self.origins: List[Origin] = []
        self.proc: Optional[subprocess.Popen] = None
        self.rd: Optional[int] = None
        self.ctl: Optional[int] = None
        self.buf = b""
        self.ready: Optional[dict] = None
        self.error: Optional[str] = None
        self.named: List[str] = []  # refused origins, in the order of their first refusal
        self.counts: Optional[dict] = None
        self.ended = False  # its report pipe has closed

    def take(self, chunk: bytes) -> None:
        self.buf += chunk
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if isinstance(msg.get("ready"), dict):
                self.ready = msg["ready"]
            if isinstance(msg.get("error"), str):
                self.error = msg["error"][:COMMAND_CAP]
            refused = msg.get("refused")
            if isinstance(refused, str) and refused[:COMMAND_CAP] not in self.named:
                self.named.append(refused[:COMMAND_CAP])
            if isinstance(msg.get("end"), dict):
                self.counts = msg["end"]

    def read(self) -> None:
        """What the proxy said since; its report pipe's end marks it ended."""
        try:
            chunk = os.read(self.rd, 65536)
        except OSError:
            chunk = b""
        if chunk:
            self.take(chunk)
        else:
            self.ended = True

    def start(self) -> Optional[str]:
        """Start the proxy and wait for it to say it is ready: None once it has,
        else why not, with the proxy ended."""
        rd, wr = os.pipe()
        crd, cwr = os.pipe()
        cmd = [sys.executable, "-I", str(Path(__file__).resolve()), "_proxy",
               str(self.sock.fileno()), str(wr), str(crd), str(os.getpid())]
        if self.https_tunnels_only:
            cmd.append("--https-tunnels-only")
        cmd.extend(["--", *(_origin_text(o) for o in self.origins)])
        try:
            self.proc = subprocess.Popen(cmd, pass_fds=(self.sock.fileno(), wr, crd),
                                         stdin=subprocess.DEVNULL, start_new_session=True,
                                         preexec_fn=_parent_death_hook(signal.SIGKILL))
        except OSError as e:
            os.close(rd)
            os.close(cwr)
            return f"the render's proxy could not start: {e.strerror or e}"
        finally:
            os.close(wr)
            os.close(crd)
            self.sock.close()  # the proxy's from here
        self.rd, self.ctl = rd, cwr
        deadline = time.monotonic() + PROXY_READY_S
        while self.ready is None and self.error is None and not self.ended:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([rd], [], [], left)[0]:
                self.error = f"the render's proxy was not ready within {PROXY_READY_S:g} s"
                break
            self.read()
        if self.ready is None:
            why = self.error or "the render's proxy ended before it was ready"
            self.stop()
            return why
        return None

    def stop(self) -> None:
        """End the proxy: close its control pipe, which it reads as its end, wait
        KILL_WAIT_S, kill it if it is still there, and read what it said last."""
        if self.ctl is not None:
            os.close(self.ctl)
            self.ctl = None
        if self.proc is not None and self.proc.returncode is None:
            try:
                self.proc.wait(timeout=KILL_WAIT_S)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if self.rd is not None:
            while not self.ended and select.select([self.rd], [], [], 0)[0]:
                self.read()
            os.close(self.rd)
            self.rd = None
        self.close()

    def close(self) -> None:
        """Close the socket, for a proxy that never started."""
        self.sock.close()

    def record(self) -> dict:
        """What the render's record and its release row carry: each refused origin
        with its count, the origins reached, and the counts of refusals past the
        named ones, of requests the proxy could not read, and of connections past
        its limit; "unknown" for a count a proxy that ended early never sent."""
        c = self.counts if isinstance(self.counts, dict) else {}
        refused = c.get("refused") if isinstance(c.get("refused"), dict) else {}
        reached = c.get("reached") if isinstance(c.get("reached"), dict) else {}
        out: dict = {"refused": [f"{k} ({refused.get(k, '?')})" for k in self.named],
                     "reached": [f"{str(k)[:COMMAND_CAP]} ({v})" for k, v in sorted(reached.items())]}
        for key in ("refused_more", "malformed", "over_cap"):
            out[key] = c[key] if isinstance(c.get(key), int) else "unknown"
        if isinstance(c.get("hop"), dict):
            out["hop"] = c["hop"]
        return out

    def line(self) -> Optional[str]:
        """The stderr line that names what the render refused, or None."""
        rec = self.record()
        if not rec["refused"] and rec["refused_more"] in (0, "unknown"):
            return None
        more = rec["refused_more"]
        return (f"heavy-slot: the render refused {len(rec['refused'])} origin(s): "
                + ", ".join(rec["refused"])
                + (f", and {more} refusal(s) of origins past those" if more not in (0, "unknown")
                   else "") + ".")


# --- the browser's own command line ----------------------------------------------
# Once a page render's job starts, the runner reads the command line of each process
# of the job that is a browser and no browser's child (no --type=): the job's own,
# once a wrapper script has replaced itself with the browser, and any that a runner
# in front started. Its proxy, its proxy rules and its map must be the profile's,
# and none of the switches in _BROWSER_SWITCHES_OFF may be there; else the render
# stops (line "reach"), naming the switch, never its value. It reads every
# TRIP_FAST_S for TRIP_WINDOW_S, then every poll_s. A shell (a wrapper script not yet
# replaced by the browser), a runner in front of the browser (timeout, env, nice, ...)
# or a command line it cannot read is "not yet", and only a line whose program is a
# browser counts as read; with no browser read by the end of the window, the render
# stops. Linux only: it reads /proc.
TRIP_FAST_S = 0.25
TRIP_WINDOW_S = 3.0
_BROWSER_BINARIES = frozenset(_CHROMIUM | {"msedge", "microsoft-edge", "microsoft-edge-stable",
                                           "brave", "brave-browser", "chromium-bin"})
_BROWSER_SWITCHES_OFF = ("no-proxy-server", "proxy-pac-url", "proxy-auto-detect",
                         "load-extension", "disable-extensions-except")
_BROWSER_SWITCHES_OURS = ("proxy-server", "proxy-bypass-list", "host-resolver-rules",
                          "host-rules")
# the three a page render's browser is composed with: each must be on its line
_BROWSER_SWITCHES_COMPOSED = ("proxy-server", "proxy-bypass-list", "host-resolver-rules")
# each loads no extension with an empty list (Debian's chromium launcher adds one, empty)
_BROWSER_SWITCHES_EMPTY_INERT = ("load-extension", "disable-extensions-except")
# The runners _strip_runners passes over: in front of a browser, each one's command
# line carries the browser's switches.
_TRIP_RUNNERS = frozenset(("env", "timeout", "nice", "ionice", "stdbuf", "time", "nohup",
                           "xvfb-run", "uv", "poetry", "pipenv", "pdm", "hatch", "flock"))
TRIP_UNREAD = "the job ended ({}) before its browser's command line was read"


def _job_status(code) -> str:
    """How a job ended, as a stop's reading names it: its exit status, or its signal."""
    return f"signal {-code}" if isinstance(code, int) and code < 0 else f"exit {code}"


def _cmdline(pid: int) -> Optional[List[str]]:
    """A live process's argv from /proc, or None when it cannot be read. A process
    that rewrote its title reads as one word: the title, its words joined by spaces."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    return _cmdline_words(raw)


def _cmdline_words(raw: bytes) -> Optional[List[str]]:
    """The words of a /proc command line. The NULs that end it, or pad a rewritten
    title, are dropped; every other word keeps its place, an empty one too (an empty
    argv[0] stays word 0). None when no word is left."""
    raw = raw.rstrip(b"\0")
    if not raw:
        return None
    return [w.decode("utf-8", "surrogateescape") for w in raw.split(b"\0")]


def _exe(pid: int) -> Optional[str]:
    """The file name of a live process's executable, or None when it cannot be read."""
    try:
        target = os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return None
    if target.endswith(" (deleted)"):
        target = target[:-len(" (deleted)")]
    return os.path.basename(target)


def _spaced(args: List[str]) -> Optional[str]:
    """The title of a process whose command line reads as one word holding spaces."""
    return args[0] if len(args) == 1 and " " in args[0] else None


def _in_title(title: str, word: Optional[str]) -> bool:
    """Whether a rewritten title holds word whole, between spaces or at an end."""
    return word is not None and f" {word} " in f" {title} "


class _Tripwire:
    """A page render's read of its browser's own command line."""

    def __init__(self, argv: List[str], poll_s: float):
        self.ours = {_switch_name(w): w for w in argv
                     if _is_switch(w) and _switch_name(w) in _BROWSER_SWITCHES_OURS}
        self.poll_s = poll_s
        self.began: Optional[float] = None
        self.due: Optional[float] = None
        self.judged = False

    def start(self, now: float) -> None:
        self.began = self.due = now

    def check(self, pids: List[int], now: float) -> Optional[str]:
        """None while the job's browser runs as composed, or is not yet read inside
        the window; else the stop's reading."""
        found = False
        for pid in pids:
            args = _cmdline(pid)
            if not args:
                continue
            title = _spaced(args)
            words = title.split(" ") if title is not None else args
            first, exe = os.path.basename(words[0]), _exe(pid)
            # a program is told by its executable, by its first word only when the
            # executable cannot be read
            prog = exe if exe is not None else first
            if prog in _SHELLS or prog in _TRIP_RUNNERS:
                continue
            if any(a.startswith("--type=") for a in words):
                continue
            ours = self.ours.get("proxy-server")
            carried = _in_title(title, ours) if title is not None else ours in args
            if prog not in _BROWSER_BINARIES and first not in _BROWSER_BINARIES and not carried:
                continue
            said = self.judge(args)
            if said is not None:
                return said
            found = found or prog in _BROWSER_BINARIES  # only a browser's own line counts
        if found:
            self.judged = True
        elif not self.judged and now - self.began >= TRIP_WINDOW_S:
            return (f"no browser command line could be read within {TRIP_WINDOW_S:g} s of the "
                    "job's start")
        self.due = now + (TRIP_FAST_S if now - self.began < TRIP_WINDOW_S else self.poll_s)
        return None

    def judge(self, args: List[str]) -> Optional[str]:
        """The stop's reading for a browser's command line, or None when it runs as
        composed. A rewritten title is read word by word, past a -- too: a switch of
        the off list by its word, each of the render's own by its whole text."""
        title = _spaced(args)
        seen: dict = {}
        for word in (title.split(" ") if title is not None else args)[1:]:
            if word == "--" and title is None:
                break  # in a title a -- may belong to a value: the words after it are read
            if not _is_switch(word):
                continue
            name = _switch_name(word)
            if name in _BROWSER_SWITCHES_OFF:
                if name in _BROWSER_SWITCHES_EMPTY_INERT and word.partition("=")[2] == "":
                    continue
                return f"the browser runs with --{name}, which the render does not set"
            if name in _BROWSER_SWITCHES_OURS:
                seen[name] = seen.get(name, 0) + 1
                if title is None and word != self.ours.get(name):
                    return f"the browser runs with a --{name} the render did not set"
        for name, count in seen.items():
            if count > 1 or (title is not None and not _in_title(title, self.ours.get(name))):
                return f"the browser runs with a --{name} the render did not set"
        for name in _BROWSER_SWITCHES_COMPOSED:
            if name not in seen:
                return f"the browser runs without the render's --{name}"
        return None


class _Render:
    """One render after its slot is taken: its record, its scope and keeper,
    what the keeper reported, the readings, and why it stopped, if it did."""

    def __init__(self, record: dict, fd: int, lines: dict, start: dict,
                 proxy: Optional[_RenderProxy] = None, trip: Optional[_Tripwire] = None):
        self.record, self.fd, self.lines = record, fd, lines
        self.proxy, self.trip = proxy, trip
        self.scope = _Scope(record["unit"])
        self.keeper: Optional[subprocess.Popen] = None
        self.report: dict = {}
        self.buf = b""
        self.stop: Optional[Tuple[str, str]] = None
        self.left_behind = 0
        self.still_running: Optional[List[int]] = []
        self.peak = {"mem_available_mib_start": start["mem_available_mib"],
                     "mem_available_mib_low": start["mem_available_mib"],
                     "load1_high": start["load1"], "load5_high": start["load5"],
                     "readings": 1}  # job_pss_mib_high comes with a PSS reading (#1645)

    def take(self, chunk: bytes) -> None:
        """Read the keeper's complete report lines."""
        self.buf += chunk
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            self.report.update(msg)
            cgroup = msg.get("cgroup")
            if isinstance(cgroup, str) and self.scope.cgroup is None:
                if not cgroup.endswith(f"/{self.scope.unit}.scope"):
                    self.stop = ("scope", f"the keeper is in {cgroup}, not its scope")
                    continue
                self.scope.cgroup = cgroup
                self.record["cgroup"] = cgroup
                _write(self.fd, self.record)

    def drain(self, rd: int) -> None:
        """What the keeper said last, then the pipe closed."""
        try:
            while select.select([rd], [], [], 0)[0]:
                chunk = os.read(rd, 65536)
                if not chunk:
                    break
                self.take(chunk)
        finally:
            os.close(rd)

    def read(self, r: dict) -> None:
        p = self.peak
        p["mem_available_mib_low"] = min(p["mem_available_mib_low"], r["mem_available_mib"])
        p["load1_high"] = max(p["load1_high"], r["load1"])
        p["load5_high"] = max(p["load5_high"], r["load5"])
        p["readings"] += 1

    def watch(self, argv: List[str], signals: List[int], env: Optional[dict] = None,
              managed: Optional[dict] = None) -> None:
        """Start the scope and its keeper, and watch until the job ends or
        something stops it (self.stop): with a page render's proxy, also its
        report pipe, which closes when it ends, and the browser's own command line."""
        lines, scope, proxy, trip = self.lines, self.scope, self.proxy, self.trip
        rd, wr = os.pipe()
        cmd = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={scope.unit}",
               f"--property=RuntimeMaxSec={int(lines['max_minutes'] * 60) + SCOPE_GRACE_S}",
               "--", sys.executable, "-I", str(Path(__file__).resolve()), "_keep", scope.unit,
               str(wr), str(self.fd), str(os.getpid())]
        if managed is not None:
            cmd.extend(["--managed-script", json.dumps(managed)])
        cmd.extend(["--", *argv])
        try:
            # its own session: a signal meant for the caller's group reaches this runner,
            # which ends the render itself, and never the render behind its back
            self.keeper = subprocess.Popen(cmd, pass_fds=(wr, self.fd), start_new_session=True,
                                           env=env)
        except OSError as e:
            os.close(rd)
            self.stop = ("scope", f"systemd-run could not start: {e.strerror or e}")
            return
        finally:
            os.close(wr)
        began = next_read = time.monotonic()
        try:
            while self.stop is None:
                if signals:
                    self.stop = ("signal", f"the runner was sent {signal.Signals(signals[0]).name}")
                    return
                now = time.monotonic()
                wait = max(0.0, next_read - now) if scope.cgroup else 0.1
                if trip is not None and trip.due is not None:
                    wait = min(wait, max(0.0, trip.due - now))
                ready = select.select([rd] if proxy is None else [rd, proxy.rd], [], [], wait)[0]
                if rd in ready:
                    chunk = os.read(rd, 65536)
                    if not chunk:
                        return  # the keeper has ended
                    self.take(chunk)
                    if trip is not None and trip.due is None and "pid" in self.report:
                        trip.start(time.monotonic())
                    continue
                if proxy is not None and proxy.rd in ready:
                    proxy.read()
                    if proxy.ended:
                        self.stop = ("proxy", "the render's proxy ended before the render did")
                    continue
                now = time.monotonic()
                if scope.cgroup is None:
                    if now - began > SCOPE_START_S:
                        self.stop = ("scope", f"no scope after {SCOPE_START_S:g} s")
                    continue
                if trip is not None and trip.due is not None and now >= trip.due:
                    scoped, live = scope.members()
                    job = [pid for pid in (scoped or []) if pid != self.keeper.pid] + live
                    said = trip.check(job, now)
                    if said is not None:
                        self.stop = ("reach", said)
                        return
                if now < next_read:
                    continue
                next_read = now + lines["poll_s"]
                try:
                    r = host_readings()
                except (OSError, ValueError) as e:
                    self.stop = ("readings", f"the host could not be read: {e}")
                    return
                self.read(r)
                scoped, live = scope.members()
                job = [pid for pid in (scoped or []) if pid != self.keeper.pid] + live
                _note_pss(self.peak, _pss_mib(job))
                self.stop = _breach(r, lines)
                if self.stop is None and now - began > lines["max_minutes"] * 60:
                    self.stop = ("max_minutes",
                                 f"still running after {lines['max_minutes']:g} min")
        finally:
            self.drain(rd)

    def _reap(self) -> None:
        try:
            self.keeper.wait(timeout=KILL_WAIT_S)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.keeper.pid, signal.SIGKILL)
            except OSError:
                pass
            self.keeper.wait()

    def end(self) -> Tuple[str, int]:
        """Kill what must go, reap the keeper, and say how the run ended:
        (done, killed or not-started; the exit status)."""
        keeper, scope, report = self.keeper, self.scope, self.report
        if self.stop is None and keeper is not None:
            self._reap()  # its report pipe closed: it has ended
            if "exit" not in report:
                said = report.get("stop")
                if isinstance(said, list) and len(said) == 2:
                    self.stop = (str(said[0]), str(said[1]))
                elif report.get("error") and "pid" not in report:
                    self.stop = ("scope", str(report["error"]))
                elif scope.cgroup is None:
                    self.stop = ("scope", f"systemd-run ended (exit {keeper.returncode}) "
                                          "before its keeper reported a scope")
                else:
                    self.stop = ("keeper", "the scope's keeper ended before its job did")
        if (self.stop is None and self.trip is not None and not self.trip.judged
                and "pid" in report and "exit" in report):
            self.stop = ("reach", TRIP_UNREAD.format(_job_status(report["exit"])))
        if scope.cgroup is not None:
            if self.stop is None:  # done: anything still in the scope was left behind
                scoped, live = scope.members()
                self.left_behind = len(scoped or []) + len(live)
            self.still_running = scope.kill()
        elif keeper is not None and keeper.poll() is None:
            try:
                os.killpg(keeper.pid, signal.SIGKILL)  # no scope yet, so no job yet
            except OSError:
                pass
        if keeper is not None and keeper.returncode is None:
            self._reap()
        if self.stop is None:
            rc = report["exit"] if isinstance(report.get("exit"), int) else 1
            return "done", (rc if rc >= 0 else 128 - rc)
        if "pid" not in report:
            return "not-started", EX_REFUSED
        return "killed", EX_STOPPED


def _render_line(ended: str, status: int, rec: dict) -> str:
    """How a render ended, as its runner's last line."""
    if ended == "not-started":
        return f"heavy-slot: NOT RUN: the render could not start: {rec['stop']['reading']}"
    p = rec["peak"]
    pss = (f"the job's PSS at most {p['job_pss_mib_high']} MiB" if "job_pss_mib_high" in p
           else "the job's PSS not read")
    measured = (f"MemAvailable {p['mem_available_mib_start']} MiB at the start and "
                f"{p['mem_available_mib_low']} MiB at its lowest "
                f"({p['mem_available_mib_start'] - p['mem_available_mib_low']} MiB down), "
                f"load1 at most {p['load1_high']:.2f}, load5 at most {p['load5_high']:.2f}, "
                + pss)
    if p["readings"] < 2:
        measured += " (it ended before the first reading after the start)"
    if rec.get("escapees"):
        measured += f"; {rec['escapees']} process(es) that left the scope were killed with it"
    if rec.get("still_running"):
        measured += f"; STILL RUNNING after the kill: {rec['still_running']}"
    took = _duration(rec.get("duration_s") or 0.0)
    if ended == "killed":
        stop = rec["stop"]
        went = ("Its scope was killed, but not all of it is gone" if rec.get("still_running")
                else "Its whole scope went with it")
        return (f"heavy-slot: render KILLED after {took} ({stop['line']}): {stop['reading']}. "
                f"{went}. Measured: {measured}. Exit {status} (#2221).")
    left = (f"; {rec['left_behind']} process(es) it left in its scope were killed"
            if rec.get("left_behind") else "")
    return f"heavy-slot: render done, exit {status}, after {took}: {measured}{left}."


def _render_admission(shape: str):
    """The render profile's checks before the slot is asked for: a host that can
    make the scope, lines it can read, the retry rule, and the start line, read
    now in this process. An exit code when the render may not start, else
    (lines, reading)."""
    why = _scope_unavailable()
    if why:
        print(f"heavy-slot: NOT RUN: {why} (#2221)", file=sys.stderr)
        return EX_REFUSED
    d = slot_dir()
    try:
        lines, _ = render_lines(d)
    except LinesError as e:
        print(f"heavy-slot: NOT RUN: {e}. No render starts until the file reads, inside "
              "its bounds.", file=sys.stderr)
        return EX_REFUSED
    refused = _rule_refusal(d, slot_count(d)[0], shape)
    if refused is not None:
        return refused
    try:
        start = host_readings()
    except (OSError, ValueError) as e:
        print(f"heavy-slot: NOT RUN: the render start line cannot be read: {e}", file=sys.stderr)
        return EX_REFUSED
    closed = _gate_refusal(start, lines)
    if closed is None:
        return lines, start
    _emit("heavy_slot_refused", {"where": "gate", "profile": "render", "shape": shape,
                                 "readings": start, "why": closed})
    print(f"heavy-slot: NOT RUN: the render start line does not hold: {closed}. A render starts "
          f"only with MemAvailable at or above {lines['start_mib']:g} MiB, the 1-minute load "
          f"under {lines['start_load1']:g}, no stop line crossed and the heavy slot free "
          "(#2221). Retry this later and do other work meanwhile; do not wait in a sleep loop.",
          file=sys.stderr)
    return EX_TEMPFAIL


def _start_proxy(proxy: _RenderProxy, fd: int, shape: str, profile: Optional[str]
                 ) -> Optional[int]:
    """Start a page render's proxy once its slot is taken: None once it is ready,
    else the exit code, with the slot let go and the refusal printed and on the
    plane."""
    failed = proxy.start()
    if failed is None:
        return None
    os.close(fd)
    refused = {"where": "proxy", "shape": shape, "why": "host"}
    if profile:
        refused["profile"] = profile
    _emit("heavy_slot_refused", refused)
    print(f"heavy-slot: NOT RUN: {failed}. A page render starts only once its proxy has looked "
          "its hosts up and is ready; the slot is let go.", file=sys.stderr)
    return EX_REFUSED


def _render_run(slot: int, fd: int, n: int, mine, why, read: bool, shape: str, tool: str,
                argv: List[str], lines: dict, start: dict, reach: Optional[str] = None,
                proxy: Optional[_RenderProxy] = None, managed: Optional[dict] = None) -> int:
    """A render, from its slot taken to its release: the record, the proxy of a
    page render, the scope and its watch, and the end, recorded in the slot's file
    and on the plane."""
    signals: List[int] = []

    def on_signal(signum, _frame):
        signals.append(signum)

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)
    d = slot_dir()
    # Again, now the slot is this render's: a render killed while this one asked
    # for the slot recorded its kill before it let the slot go.
    refused = _rule_refusal(d, n, shape)
    if refused is not None:
        os.close(fd)
        return refused
    trip = None
    if proxy is not None:
        failed = _start_proxy(proxy, fd, shape, "render")
        if failed is not None:
            return failed
        if managed is None:
            trip = _Tripwire(argv, lines["poll_s"])
    boot = boot_id()
    _report_unreleased(fd, slot, boot)
    started = time.time()
    record = _held_record(slot, n, shape, tool, boot, started, _waited_s(mine, read, started))
    record.update(profile="render", unit=_scope_unit(record["fleet"], record["bot"], started),
                  cgroup=None, lines=lines, start=start, reach=reach)
    if proxy is not None:
        record["proxy"] = proxy.ready
    _write(fd, record)
    acquired = _acquired(slot, n, shape, record, mine, why, started)
    acquired.update(profile="render", unit=record["unit"], readings=start, reach=reach)
    _emit("heavy_slot_acquired", acquired)
    render = _Render(record, fd, lines, start, proxy, trip)
    if signals:
        render.stop = ("signal", f"the runner was sent {signal.Signals(signals[0]).name}")
    else:
        render.watch(argv, signals, None if proxy is None else _proxy_env(os.environ), managed)
    ended, status = render.end()
    if proxy is not None:
        proxy.stop()
    if signals:  # it ends as the signal it was sent, so the record says what the caller sees
        status = 128 + signals[0]
    done = time.time()
    record.update(state="released", released_at=_now_iso(done), released_epoch=round(done, 3),
                  exit=status, duration_s=round(done - started, 1), ended=ended,
                  peak=render.peak, escapees=len(render.scope.escapees),
                  left_behind=render.left_behind)
    if render.stop is not None:
        record["stop"] = {"line": render.stop[0], "reading": render.stop[1]}
    if render.still_running != []:
        record["still_running"] = render.still_running or "unknown"
    if proxy is not None:
        record.update(proxy.record())
    _write(fd, record)
    hold = None
    # A stop the run's own proxy caused is the runner's fault, not a render kill.
    counted = ended == "killed" and render.stop[0] not in RULE_EXEMPT
    if counted:  # in the render record before the slot is let go
        failed = _record_render(d, _kill_entry(record, done, "runner"))
        if failed:
            print(f"heavy-slot: the kill is not in the render record: {failed}. The retry rule "
                  "reads it from the slot's record until another job replaces that.",
                  file=sys.stderr)
        try:
            hold = render_rule(d, n, time.time())["hold"]
        except RecordError:
            pass
    os.close(fd)
    if render.report.get("error") and ended == "done":
        print(f"heavy-slot: {render.report['error']}", file=sys.stderr)
    if ended == "killed":
        _emit("heavy_slot_stopped", {"slot": slot, "shape": shape, "profile": "render",
                                     "unit": record["unit"], "line": render.stop[0],
                                     "reading": render.stop[1], "peak": render.peak,
                                     "escapees": record["escapees"],
                                     "started_at": record["started_at"],
                                     "duration_s": record["duration_s"],
                                     "hold": hold is not None})
    released = {"slot": slot, "shape": shape, "exit": status, "started_at": record["started_at"],
                "duration_s": record["duration_s"], "profile": "render", "unit": record["unit"],
                "ended": ended, "peak": render.peak}
    for key in ("stop", "waited_s", "refused", "refused_more", "malformed", "over_cap"):
        if key in record:
            released[key] = record[key]
    _emit("heavy_slot_released", released)
    if proxy is not None and proxy.line():
        print(proxy.line(), file=sys.stderr)
    line = _render_line(ended, status, record)
    if counted:
        line += (f" Renders are now on hold: {_hold_text(hold)}." if hold is not None else
                 f" No render starts before {_clock(done + RENDER_RETRY_S)}, "
                 f"{RENDER_RETRY_S // 60} minutes after a kill (#2221).")
    print(line, file=sys.stderr)
    if signals:  # told to stop: the render went first; now end as a shell would report it
        signal.signal(signals[0], signal.SIG_DFL)
        os.kill(os.getpid(), signals[0])
    return status


def cmd_keep(args: List[str]) -> int:
    """`_keep UNIT REPORT_FD SLOT_FD RUNNER_PID -- ARGV`: the render scope's
    keeper, the process systemd-run starts inside the scope (the render profile's
    own step, never run by hand). It first sets the kernel's no_new_privs flag
    on itself, so nothing it starts gains privileges through a setuid or setgid
    program or a file's capabilities. Then it arms the kernel's parent-death
    signal, reports its scope to the runner, starts the job with the session bus
    cut, and reports how the job ended. If the runner dies first, however it
    died, the kernel sends this process SIGTERM: it kills the job, records the
    kill where the runner would have (the slot's file, the render record and the
    plane), and kills the whole scope, itself included: a render never outlives
    its watchdog."""
    try:
        unit, report_fd, slot_fd, runner = args[0], int(args[1]), int(args[2]), int(args[3])
        command = args[4:]
        managed = None
        if command[:1] == ["--managed-script"]:
            managed = json.loads(command[1])
            command = command[2:]
            if (not isinstance(managed, dict) or set(managed) != {"browser", "page", "host", "port"}
                    or not isinstance(managed["page"], str) or not isinstance(managed["browser"], list)
                    or not managed["browser"] or not all(isinstance(a, str) for a in managed["browser"])):
                raise ValueError
        if command[:1] != ["--"] or not command[1:]:
            raise ValueError
    except (IndexError, ValueError):
        print("heavy-slot: _keep is the render profile's own step; run "
              "`heavy-slot.py run --profile render -- COMMAND`", file=sys.stderr)
        return 2
    argv = command[1:]
    cgroup = _cgroup_of("self")

    def say(msg: dict) -> None:
        try:
            os.write(report_fd, (json.dumps(msg, sort_keys=True) + "\n").encode())
        except OSError:
            pass

    def kill_scope() -> None:
        if cgroup and cgroup.endswith(f"/{unit}.scope"):
            try:
                with open(f"/sys/fs/cgroup{cgroup}/cgroup.kill", "w") as fh:
                    fh.write("1")
            except OSError:  # a kernel before 5.14: each pid but this one
                for pid in _scope_procs(cgroup) or []:
                    if pid != os.getpid():
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except OSError:
                            pass
        os._exit(EX_STOPPED)

    def kill_job() -> None:
        """Every process in the scope but this one, so the render has ended
        before its kill is recorded; kill_scope then takes whatever is left."""
        me = os.getpid()
        for _ in range(20):
            pids = [pid for pid in (_scope_procs(cgroup) or []) if pid != me]
            if not pids:
                return
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            time.sleep(0.05)

    def record_kill() -> None:
        """The runner died with its render running. The events wait for their
        door: the shell that carries them runs in this scope, which kill_scope
        ends."""
        rec = _read(slot_fd)
        if rec.get("unit") != unit or rec.get("state") != "held":
            return
        now = time.time()
        stop = {"line": "runner", "reading": "the runner died, so the keeper killed its scope"}
        started = _epoch(rec, "started")
        rec.update(state="released", released_at=_now_iso(now), released_epoch=round(now, 3),
                   exit=EX_STOPPED, ended="killed", stop=stop,
                   duration_s=round(now - started, 1) if started else None)
        try:
            _write(slot_fd, rec)
        except OSError:
            pass
        kill_job()
        hold = None
        try:
            d = slot_dir()
            _record_render(d, _kill_entry(rec, now, "keeper"))
            hold = render_rule(d, slot_count(d)[0], time.time())["hold"]
        except (NoDataRoot, RecordError):
            pass
        common = {"slot": rec.get("slot"), "shape": rec.get("shape"), "profile": "render",
                  "unit": unit, "started_at": rec.get("started_at"),
                  "duration_s": rec.get("duration_s"), "by": "keeper"}
        _emit("heavy_slot_stopped", dict(common, line="runner", reading=stop["reading"],
                                         hold=hold is not None))
        released = dict(common, exit=EX_STOPPED, ended="killed", stop=stop)
        if rec.get("proxy"):  # the proxy died with the runner, and its counts with it
            released["refused"] = "unknown"
        start = rec.get("start")
        if isinstance(start, dict) and isinstance(start.get("mem_available_mib"), int):
            # the runner held its readings after the start; the record keeps the start (#1645)
            released["peak"] = {"mem_available_mib_start": start["mem_available_mib"]}
        if isinstance(rec.get("waited_s"), int):
            released["waited_s"] = rec["waited_s"]
        _emit("heavy_slot_released", released)

    def on_signal(signum, _frame):
        name = signal.Signals(signum).name
        if os.getppid() == runner:  # the runner lives: it sees the scope end and records it
            say({"stop": ["signal", f"the scope's keeper was sent {name}"]})
            kill_scope()
        try:
            record_kill()
        finally:
            kill_scope()

    if not _set_no_new_privs():
        say({"error": "the kernel's no_new_privs flag could not be set, so a setuid "
                      "program the render ran could gain privileges"})
        return 125
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, on_signal)
    if not _arm_parent_death(signal.SIGTERM):
        say({"error": "the kernel's parent-death signal could not be armed, so the render "
                      "could outlive its runner"})
        return 125
    if os.getppid() != runner:  # the runner died before the keeper could watch for it
        on_signal(signal.SIGTERM, None)
    if not (cgroup and cgroup.endswith(f"/{unit}.scope")):
        say({"error": f"the keeper is not in its scope ({cgroup or 'no cgroup v2 path'})"})
        return 125
    say({"cgroup": cgroup})
    if managed is not None:
        import runpy  # only a managed render loads its adapter
        try:
            adapter = runpy.run_path(str(Path(__file__).with_name("heavy-slot-managed.py")))
            try:
                status = adapter["run_managed"](
                    managed["browser"], argv, managed["page"], managed["host"], managed["port"],
                    lambda pid: say({"pid": pid}))
            except adapter["ManagedRenderError"] as e:
                say({"stop": ["reach", str(e)]})
                return 125
        except OSError as e:
            say({"stop": ["reach", f"the managed render could not run: {e.strerror or 'system error'}"]})
            return 125
        say({"exit": status})
        return 0
    try:
        job = subprocess.Popen(argv, env=dict(os.environ, DBUS_SESSION_BUS_ADDRESS=NO_BUS))
    except FileNotFoundError:
        say({"exit": 127, "error": f"{argv[0]}: command not found"})
        return 0
    except PermissionError:
        say({"exit": 126, "error": f"{argv[0]}: permission denied"})
        return 0
    except OSError as e:
        say({"error": f"{Path(argv[0]).name}: cannot execute: {e.strerror or 'execution failed'}"})
        return 125
    say({"pid": job.pid})
    say({"exit": job.wait()})
    return 0


# --- the doors -----------------------------------------------------------------

def _syntax_ok(command: str) -> bool:
    try:
        return subprocess.run(["bash", "-n"], input=command, capture_output=True, text=True,
                              timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _deny(reason: str) -> str:
    """The hook's answer that stops a tool call before it runs."""
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                              "permissionDecision": "deny",
                                              "permissionDecisionReason": reason}})


def cmd_hook() -> int:
    try:
        payload = json.loads(sys.stdin.read())
    except ValueError:
        print("heavy-slot: unparseable hook payload", file=sys.stderr)
        return 1
    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return 0
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not command.strip():
        return 0
    d = slot_dir()
    if (d / "disabled").exists():
        return 0
    hold = host_hold(d)
    held = hold is not None and hold.standing
    wrapper = shlex.quote(str(Path(__file__).resolve())) + " run --"
    labels: List[str] = []
    try:
        rewritten = gate(command, wrapper, labels, held=held)
    except Unsure as why:
        _emit("heavy_slot_unparsed", {"reason": str(why), "shape": _shape_text(command)})
        return 0
    if rewritten is None:
        return 0
    if held:  # nothing is rewritten and the slot is not asked
        print(_deny(_refuse_held(hold, _shape_text(command))))
        return 0
    n, _ = slot_count(d)
    got, slots, mine, order, why, _ = _decide(d, n, labels[0], take=False)
    if got is None:
        print(_deny(_refuse(d, "hook", _shape_text(command), n, slots, mine, order, why)))
        return 0
    if not _syntax_ok(rewritten) and _syntax_ok(command):
        _emit("heavy_slot_unparsed", {"reason": "the rewrite does not parse",
                                      "shape": _shape_text(command)})
        return 0
    updated = dict(tool_input)
    updated["command"] = rewritten
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                             "updatedInput": updated}}))
    return 0


def _report_unreleased(fd: int, slot: int, boot: str) -> None:
    """A slot whose holder died without a release: killed this boot, or the host
    reset under it. The record is the evidence; report it before it is
    overwritten."""
    previous = _read(fd)
    if previous.get("state") == "held":
        _emit("heavy_slot_unreleased", {"slot": slot, "previous": _public(previous),
                                        "across_reset": previous.get("boot_id") != boot})


def _held_record(slot: int, n: int, shape: str, tool: str, boot: str, started: float,
                 waited: Optional[int]) -> dict:
    fleet, bot = _identity()
    record = {
        "v": 1, "slot": slot, "slots": n, "state": "held", "fleet": fleet, "bot": bot,
        "shape": shape, "tool": tool, "cwd": os.getcwd(), "pid": os.getpid(),
        "host": socket.gethostname(),
        "boot_id": boot, "started_at": _now_iso(started), "started_epoch": int(started),
        "released_at": None, "exit": None,
    }
    if waited is not None:  # its wait in the queue, which its release row carries (#1645)
        record["waited_s"] = waited
    return record


def _acquired(slot: int, n: int, shape: str, record: dict, mine, why, started: float) -> dict:
    acquired = {"slot": slot, "slots": n, "shape": shape, "started_at": record["started_at"]}
    if mine is not None:  # the ticket it waited on, for joining its refusals to this
        acquired["ticket"] = _ticket_summary(mine, [], ticket_idle_s(), started)
    if why:
        acquired["queue"] = why
    return acquired


def _parent_death_hook(signum: int):
    """A preexec_fn that arms the job's parent-death signal through
    _arm_parent_death, on Linux; None elsewhere. ctypes is imported here, before
    the fork, so the job only calls into it."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes  # noqa: F401  (imported before the fork)
    except ImportError:
        return None
    return lambda: _arm_parent_death(signum)


def _watch(child, group: _Group, watch: _StopWatch, lines: dict,
           proxy: Optional[_RenderProxy] = None, trip: Optional[_Tripwire] = None):
    """Wait for a plain run's job, reading the host's free memory every poll_s
    (the first reading at once), and the job's PSS once the stop has decided on
    that reading, so a slow PSS read never delays a stop; for a page render's
    browser, also its proxy's report pipe, which closes when the proxy ends, and
    the browser's own command line. (its exit status, None) when it ended on its
    own; (its exit status, or -1 if it never reaped, and (the stop's line, its
    reading, whether SIGKILL was needed, the pids still alive)) when something
    stopped it: the memory stop (stop_mib), its time limit (max_minutes), counted
    from here, where its job has just started, the proxy's end (proxy), or the
    browser's command line (reach)."""
    began = next_read = time.monotonic()
    if trip is not None:
        trip.start(next_read)
    while True:
        now = time.monotonic()
        wait = max(0.0, next_read - now)
        if trip is not None and trip.due is not None:
            wait = min(wait, max(0.0, trip.due - now))
        if proxy is None:
            try:
                return child.wait(timeout=wait), None
            except subprocess.TimeoutExpired:
                pass
        else:
            if child.poll() is not None:
                return _ended(child, group, lines, trip)
            if select.select([proxy.rd], [], [], min(wait, 0.2))[0]:
                proxy.read()
                if proxy.ended:
                    return _stopped(child, group, lines, "proxy",
                                    "the run's proxy ended before its browser did")
                continue
            if child.poll() is not None:
                return _ended(child, group, lines, trip)
        now = time.monotonic()
        if trip is not None and trip.due is not None and now >= trip.due:
            members, live = group.walk()
            said = trip.check(members + live, now)
            if said is not None:
                return _stopped(child, group, lines, "reach", said)
        if now < next_read:
            continue
        try:
            mib = _mem_available_mib()
        except (OSError, ValueError, subprocess.SubprocessError):
            mib = None
        members, live = group.walk()
        next_read = time.monotonic() + lines["poll_s"]
        if watch.take(mib):
            return _stopped(child, group, lines, "stop_mib", watch.reading())
        if not watch.off and now - began > lines["max_minutes"] * 60:
            return _stopped(child, group, lines, "max_minutes",
                            f"still running after {lines['max_minutes']:g} min")
        _note_pss(watch.peak, _pss_mib(members + live))  # after the decision (#1645)


def _ended(child, group: _Group, lines: dict, trip: Optional[_Tripwire]):
    """A plain run's job that ended on its own, as _watch returns it: a page render's
    job whose browser was never read ends on line reach, the reading naming the job's
    own exit."""
    if trip is not None and not trip.judged:
        return _stopped(child, group, lines, "reach",
                        TRIP_UNREAD.format(_job_status(child.returncode)))
    return child.returncode, None


def _stopped(child, group: _Group, lines: dict, line: str, reading: str):
    """Stop a plain run's job for `line`, as _watch returns it."""
    sigkill, still = _stop(child, group, lines["grace_s"])
    return (-1 if child.returncode is None else child.returncode), (line, reading, sigkill, still)


def cmd_run(args: List[str]) -> int:
    profile = page = None
    allows: List[str] = []
    while args and args[0] != "--":
        word = args[0]
        if word in ("--profile", "--allow-host", "--page"):
            value, args = (args[1] if len(args) > 1 else ""), args[2:]
        elif word.startswith(("--profile=", "--allow-host=", "--page=")):
            word, value = word.split("=", 1)
            args = args[1:]
        else:
            break
        if word == "--profile":
            profile = value
        elif word == "--page":
            if page is not None:
                print("heavy-slot: a script render takes one --page", file=sys.stderr)
                return EX_REFUSED
            page = value
        else:
            allows.append(value)
    argv = args[1:] if args[:1] == ["--"] else args
    if not argv:
        print("usage: heavy-slot.py run [--profile render] [--page URL] [--allow-host ORIGIN] -- COMMAND "
              "[ARGS...]", file=sys.stderr)
        return EX_REFUSED
    if profile not in (None, "render"):
        print(f"heavy-slot: unknown profile {profile!r}: the one profile is `render` (#2221)",
              file=sys.stderr)
        return EX_REFUSED
    shape = _shape_argv(argv)
    lines = start = reach = proxy = managed = None
    tokens = _toks(argv)
    browser = _classify(tokens, lenient=True) == "chromium"
    # The heavy-command classifier also sees browsers behind package executors.
    # Only a direct browser has arguments that compose_render can rewrite.
    job = _strip_runners(tokens)
    direct_browser = bool(job) and _base(job[0]) in _CHROMIUM
    if page is not None and (profile != "render" or direct_browser):
        print("heavy-slot: --page is for a render script. A direct browser takes its page "
              "in the browser arguments.", file=sys.stderr)
        return EX_REFUSED
    if browser and profile is None and not sys.platform.startswith("linux"):
        # A plain run starts a browser on Linux only, as a render runs on Linux only.
        name = _base(job[0])
        print(f"heavy-slot: NOT RUN: `{name}` is a browser, and a plain run starts a browser "
              f"on Linux only, as a render runs on Linux only (this host: {sys.platform})",
              file=sys.stderr)
        return EX_REFUSED
    if profile == "render" or heavy_family(argv):
        try:
            hold = host_hold(slot_dir())
        except NoDataRoot:
            hold = None  # no host state to read; the run is refused for that further on
        if hold is not None and hold.standing:  # before anything starts, the render's proxy too
            print(_refuse_held(hold, shape, profile), file=sys.stderr)
            return EX_TEMPFAIL
    if profile == "render" or browser:
        # A render, or a browser the hook sent through plain run: held to its page.
        try:
            if len(allows) > 1:
                raise RenderRefused("allow", "a render takes one --allow-host, for the one origin "
                                    "its page needs besides its own")
            if profile == "render" and not direct_browser and page is None:
                try:
                    (slot_dir() / "require-script-page").lstat()
                except FileNotFoundError:
                    pass
                except OSError:
                    raise RenderRefused("page", "the host's script page requirement could not be read")
                else:
                    raise RenderRefused("page", "this host requires --page for a render script")
            host = _render_proxy_host()
            try:
                proxy = _RenderProxy(host, https_tunnels_only=page is not None)
            except OSError as e:
                raise RenderRefused("runner", "the render's proxy could not listen on "
                                    f"{host}: {e.strerror or e}")
            allow = allows[0] if allows else None
            if page is None:
                argv, reach, dropped, origins = compose_render(argv, allow, proxy.port, proxy.host)
            else:
                browser_argv, reach, dropped, origins = compose_render(
                    ["/usr/bin/chromium", "--headless", "about:blank"], allow,
                    proxy.port, proxy.host, declared_page=page)
                host, port = (proxy.host, proxy.port) if origins else (None, None)
                url = Path(page).as_uri() if page.startswith("/") else page
                managed = {"page": url, "browser": browser_argv, "host": host, "port": port}
            policy = _policy_refusal() if origins else None
            if policy:
                raise RenderRefused("policy", f"{policy}, and a page render does not run on a "
                                    "host where a managed browser policy is set")
        except RenderRefused as e:
            if proxy is not None:
                proxy.close()
            refused = {"where": "page", "shape": shape, "why": e.why}
            if profile:
                refused["profile"] = profile
            _emit("heavy_slot_refused", refused)
            print(f"heavy-slot: NOT RUN: {e}. A render reaches only its page's origin, so a run "
                  "that cannot be kept to it is refused, never run open.", file=sys.stderr)
            return EX_REFUSED
        if origins:
            proxy.origins = origins
        else:
            proxy.close()
            proxy = None
        if dropped:
            print(f"heavy-slot: the render sets --{', --'.join(dropped)} itself, so the copy "
                  "given was dropped", file=sys.stderr)
        if allows and "://" not in allows[0]:
            print(f"heavy-slot: --allow-host {allows[0]} is a bare host, so it admits two "
                  "origins, https on port 443 and http on port 80; give an origin, "
                  "https://HOST[:PORT] or http://HOST[:PORT], to admit that one alone",
                  file=sys.stderr)
        if reach == "open":
            print("heavy-slot: a script starts a browser of its own, which the render profile "
                  "does not hold to its page: this render reaches any host its page asks "
                  "for (reach: open)", file=sys.stderr)
    elif allows:
        print("heavy-slot: --allow-host is for a render: `heavy-slot.py run --profile render "
              "--allow-host ORIGIN -- chromium ... URL`", file=sys.stderr)
        return EX_REFUSED
    if profile == "render":
        admitted = _render_admission(shape)
        if isinstance(admitted, int):
            return admitted
        lines, start = admitted
    elif not heavy_family(argv):
        print(f"heavy-slot: NOT RUN: `{shape}` is not on the slot's list of heavy jobs, "
              "so the slot does not run it; run it directly (#1686)", file=sys.stderr)
        _emit("heavy_slot_refused", {"where": "family", "shape": shape,
                                     "why": "not on the slot's list of heavy jobs (#1686)"})
        return EX_REFUSED
    d = slot_dir()
    stop_lines = lines_from = None
    if profile is None:
        try:
            stop_lines, lines_from = run_lines(d)
        except LinesError as e:
            print(f"heavy-slot: NOT RUN: {e}. No plain heavy run starts until the file reads, "
                  "inside its bounds (#2221).", file=sys.stderr)
            _emit("heavy_slot_refused", {"where": "lines", "shape": shape, "why": str(e)})
            return EX_REFUSED
    n, _ = slot_count(d)
    tool = _tool(argv)
    got, slots, mine, order, why, read = _decide(d, n, tool, take=True)
    if got is None:
        if proxy is not None:
            proxy.close()
        print(_refuse(d, "wrapper", shape, n, slots, mine, order, why, profile), file=sys.stderr)
        return EX_TEMPFAIL
    slot, fd = got
    if profile == "render":
        return _render_run(slot, fd, n, mine, why, read, shape, tool, argv, lines, start, reach,
                           proxy, managed)
    # From here the wrapper holds the slot, so a signal must reach the job and
    # the release must still be written. The handler goes in NOW: installed
    # after the job started, it left a window in which a TERM killed the
    # wrapper outright, with no forward and no release (found at load 18). A
    # signal that lands before the job exists is held, and delivered to it the
    # moment it does.
    child = None
    pending: List[int] = []

    def send(signum):
        try:
            try:
                os.killpg(child.pid, signum)  # the job leads a session of its own
            except OSError:
                child.send_signal(signum)
        except OSError:
            pass

    def forward(signum, _frame):
        if child is None:
            pending.append(signum)
            return
        send(signum)

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, forward)
    trip = None
    if proxy is not None:
        failed = _start_proxy(proxy, fd, shape, None)
        if failed is not None:
            return failed
        if Path("/proc/self/cmdline").exists():
            trip = _Tripwire(argv, stop_lines["poll_s"])
    boot = boot_id()
    _report_unreleased(fd, slot, boot)
    started = time.time()
    record = _held_record(slot, n, shape, tool, boot, started, _waited_s(mine, read, started))
    record.update(lines=stop_lines, lines_from=lines_from)
    if reach:
        record["reach"] = reach
    if proxy is not None:
        record["proxy"] = proxy.ready
    _write(fd, record)
    acquired = _acquired(slot, n, shape, record, mine, why, started)
    if reach:
        acquired["reach"] = reach
    off = stop_lines["stop"] == "off"
    if off:  # said on every run: nothing stops this one, which is still read (#1645)
        acquired["stop"] = "off"
        print(f"heavy-slot: the memory stop is OFF ({lines_from} says stop = off), and so is "
              "the time limit: nothing stops this run if the host runs short of memory or the "
              "run hangs (#2790)", file=sys.stderr)
    _emit("heavy_slot_acquired", acquired)
    watch = group = outcome = None  # outcome: how the stop line ended the job, if it did
    try:
        child = subprocess.Popen(argv, start_new_session=True,
                                 preexec_fn=_parent_death_hook(signal.SIGTERM),
                                 env=None if proxy is None else _proxy_env(os.environ))
    except FileNotFoundError:
        print(f"heavy-slot: {argv[0]}: command not found", file=sys.stderr)
        rc = 127
    except PermissionError:
        print(f"heavy-slot: {argv[0]}: permission denied", file=sys.stderr)
        rc = 126
    except OSError as e:  # any other failure to execute it, such as a file that is not a program
        print(f"heavy-slot: {argv[0]}: cannot execute: {e.strerror or e}", file=sys.stderr)
        rc = 126
    if child is not None:
        for signum in pending:
            send(signum)
        group, watch = _Group(child.pid), _StopWatch(stop_lines)
        rc, outcome = _watch(child, group, watch, stop_lines, proxy, trip)
    if proxy is not None:
        proxy.stop()
    stopped = outcome is not None
    status = EX_STOPPED if stopped else rc if rc >= 0 else 128 - rc
    ended = time.time()
    record.update(state="released", released_at=_now_iso(ended), released_epoch=round(ended, 3),
                  exit=status, duration_s=round(ended - started, 1))
    released = {"slot": slot, "shape": shape, "exit": status,
                "started_at": record["started_at"], "duration_s": record["duration_s"]}
    if "waited_s" in record:
        released["waited_s"] = record["waited_s"]
    record["ended"] = "stopped" if stopped else "done"
    if watch is not None:  # every run that started: what it drew (#1645)
        record.update(peak=watch.peak, escapees=len(group.escapees))
        released["peak"] = watch.peak
    if proxy is not None:
        record.update(proxy.record())
        released.update({k: record[k] for k in ("refused", "refused_more", "malformed",
                                                "over_cap")})
    if stopped:
        line, reading, sigkill, still = outcome
        stop = {"line": line, "reading": reading}
        record.update(stop=stop, sigkill=sigkill)
        if still:
            record["still_running"] = still
        released.update(ended="stopped", stop=stop)
    _write(fd, record)
    os.close(fd)
    if stopped:
        _emit("heavy_slot_stopped", {
            "slot": slot, "shape": shape, "line": line, "reading": stop["reading"],
            "peak": watch.peak, "escapees": len(group.escapees), "sigkill": sigkill,
            "still_running": still, "exit": EX_STOPPED, "started_at": record["started_at"],
            "duration_s": record["duration_s"], "grace_s": stop_lines["grace_s"]})
    _emit("heavy_slot_released", released)
    if proxy is not None and proxy.line():
        print(proxy.line(), file=sys.stderr)
    if stopped:
        left = len(group.escapees)
        print(f"heavy-slot: run STOPPED after {_duration(ended - started)} ({line}): "
              f"{stop['reading']}. SIGTERM went to its process group"
              + (f" and {left} process(es) that left it" if left else "")
              + (f"; SIGKILL followed after {stop_lines['grace_s']:g} s" if sigkill
                 else "; none needed SIGKILL")
              + (f"; STILL RUNNING: {', '.join(str(x) for x in still)}" if still else "")
              + (". Something in it may hang: find it before you start this again"
                 if line == "max_minutes" else "")
              + ". Exit 79 (#2221).", file=sys.stderr)
        return EX_STOPPED
    if rc < 0:  # killed by a signal: end the same way, as a shell would report it
        if rc != -signal.SIGKILL:  # SIGKILL's action is always the default and cannot be set
            signal.signal(-rc, signal.SIG_DFL)
        os.kill(os.getpid(), -rc)
    return status


def cmd_lift_hold(args: List[str]) -> int:
    """`lift-hold --by NAME [--reason TEXT]`: lift a render hold. Only the
    fleet's manager may (a session whose MANAGER_TMUX is its own BOT_ID: the two
    values lib-common's bot_is_manager compares, which start-bot.sh exports from
    bot.conf), or the operator from a shell of their own, outside any bot
    session. The lift goes in the render record and on the plane
    (heavy_slot_hold_lifted) with who lifted it."""
    opts: Optional[dict] = {}
    rest = list(args)
    while rest and opts is not None:
        name, eq, value = rest.pop(0).partition("=")
        if name not in ("--by", "--reason") or (not eq and not rest):
            opts = None
            break
        opts[name[2:]] = value if eq else rest.pop(0)
    if opts is None or not (opts.get("by") or "").strip():
        print("usage: heavy-slot.py lift-hold --by NAME [--reason TEXT] (NAME: who lifts the "
              "render hold, recorded with the lift)", file=sys.stderr)
        return 2
    fleet, bot = _identity()
    if bot and os.environ.get("MANAGER_TMUX") != bot:
        print("heavy-slot: NOT LIFTED: only the fleet's manager, or the operator from a shell of "
              "their own, lifts a render hold (#2221). Ask your manager.", file=sys.stderr)
        return 1
    d = slot_dir()
    now = time.time()
    try:
        rule = render_rule(d, slot_count(d)[0], now)
    except RecordError as e:
        print(f"heavy-slot: NOT LIFTED: {e}", file=sys.stderr)
        return 2
    hold = rule["hold"]
    if hold is None:
        print("heavy-slot: renders are not on hold, so there is nothing to lift", file=sys.stderr)
        return 1
    by, reason = opts["by"].strip(), (opts.get("reason") or "").strip()
    entry = {"kind": "lift", "epoch": round(now, 3), "at": _now_iso(now), "by": by,
             "reason": reason, "fleet": fleet, "bot": bot, "hold_since": _now_iso(hold["since"]),
             "kills": [_kill_summary(k) for k in hold["kills"]]}
    failed = _record_render(d, entry)
    if failed:
        print(f"heavy-slot: NOT LIFTED: {failed}", file=sys.stderr)
        return 2
    _emit("heavy_slot_hold_lifted", {k: v for k, v in entry.items() if k not in ("kind", "epoch")})
    still = (f" The {RENDER_RETRY_S // 60}-minute rule still stands: a render may start at "
             f"{_clock(rule['retry_at'])}." if rule["retry_at"] else "")
    print(f"heavy-slot: render hold lifted by {by}, recorded in {d / RENDER_RECORD_FILE}.{still}")
    return 0


def _render_note(rec: dict) -> str:
    """What a render's record adds to its status line."""
    if rec.get("profile") != "render":
        return ""
    if rec.get("state") == "held":
        return f" (render, scope {rec.get('unit') or '?'})"
    note = f", render {rec.get('ended') or '?'}"
    stop = rec.get("stop")
    if isinstance(stop, dict) and stop.get("reading"):
        note += f" ({stop.get('line') or '?'}): {stop['reading']}"
    return note


def _status_line(slot: int, held: bool, rec: dict, boot: str, now: float) -> str:
    if held:
        if rec.get("state") != "held":
            return f"slot {slot}: HELD (the holder has not written its record yet)"
        start = _epoch(rec, "started")
        mins = _mins(start, now) if start else "? min"
        return (f"slot {slot}: HELD by {_who(rec)} since {_clock(start)} ({mins}, pid "
                f"{rec.get('pid', '?')}){_latest(rec)} — {_public(rec)['shape'] or '?'}"
                f"{_render_note(rec)}")
    if not rec:
        return f"slot {slot}: free — never used"
    start, end = _epoch(rec, "started"), _epoch(rec, "released")
    if rec.get("state") == "held":
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(start)) if start else "?"
        how = ("before the host reset (it ran under an earlier boot)"
               if rec.get("boot_id") != boot else "its holder was killed this boot")
        return (f"slot {slot}: free — last holder NEVER RELEASED: {_who(rec)}, "
                f"{_public(rec)['shape'] or '?'}, since {when}; {how}{_render_note(rec)}")
    mins = f" ({_mins(start, end)})" if start and end else ""
    return (f"slot {slot}: free — last: {_who(rec)}, {_public(rec)['shape'] or '?'}, "
            f"{_clock(start)}–{_clock(end)}{mins}, exit {rec.get('exit', '?')}{_render_note(rec)}")


def cmd_status(args: List[str]) -> int:
    d = slot_dir()
    n, source = slot_count(d)
    disabled = (d / "disabled").exists()
    queue_off = (d / "no-queue").exists()
    slots = probe(d, n, extra=True)
    idle, now = ticket_idle_s(), time.time()
    counted = [s for s in slots if s[0] < n]
    q, lock_held = peek_queue(d)
    order = [] if queue_off else _served(_live(q["tickets"], counted, now, idle)[0], counted)
    next_places = max(1, sum(1 for _, held, _ in counted if not held))
    try:
        rule = render_rule(d, n, now)
        render = {"hold": None if rule["hold"] is None else {
                      "day": rule["hold"]["day"], "since": _now_iso(rule["hold"]["since"]),
                      "kills": [_kill_summary(k) for k in rule["hold"]["kills"]]},
                  "retry_at": rule["retry_at"] and _now_iso(rule["retry_at"]), "error": None}
        render_line = (f"renders: ON HOLD: {_hold_text(rule['hold'])}" if rule["hold"] else
                       f"renders: none before {_clock(rule['retry_at'])}, {RENDER_RETRY_S // 60} "
                       f"minutes after the kill at {_clock(rule['last']['epoch'])} "
                       f"({rule['last'].get('line') or '?'})" if rule["retry_at"] else "")
    except RecordError as e:
        render = {"hold": None, "retry_at": None, "error": str(e)}
        render_line = f"renders: NOT RUN, the render record cannot be read: {e}"
    try:
        armed, armed_from = run_lines(d)
        run_info = dict(armed, file=armed_from)
        if armed["stop"] == "off":
            run_line = (f"run line: OFF ({armed_from} says stop = off), so nothing stops a "
                        "plain heavy run when the host runs short of memory or the run hangs")
        else:
            run_line = (
                f"run line: stop under {armed['stop_mib']:g} MiB for {armed['debounce_reads']} "
                f"readings, {armed['poll_s']:g} s apart, or once it has run "
                f"{armed['max_minutes']:g} min, KILL {armed['grace_s']:g} s after "
                f"TERM; bounds: floor {armed['stop_mib_floor']:g} MiB, notice within "
                f"{armed['notice_within_s']:g} s, stopped within "
                f"{armed['stopped_within_s']:g} s ({armed_from})")
    except LinesError as e:
        run_info = {"error": str(e)}
        run_line = f"run line: NOT ARMED: {e}, so every plain heavy run refuses"
    # A bot session is told apart as lift-hold tells it: by the bot's name in its environment.
    host, host_line = _hold_status(host_hold(d, now), not _identity()[1], disabled, now)
    if "--json" in args:
        print(json.dumps({"dir": str(d), "slots_configured": n, "source": source, "host_hold": host,
                          "disabled": disabled, "queue_off": queue_off,
                          "queue_lock_held": lock_held, "ticket_idle_s": idle,
                          "slots": [{"slot": s, "held": h, "record": _public(r)} for s, h, r in slots],
                          "queue": [_ticket_summary(t, order, idle, now) for t in order],
                          "render": render, "run_lines": run_info},
                         sort_keys=True))
        return 0
    boot = boot_id()
    print(f"heavy-slot: {n} slot(s) ({source}), state {d}")
    if disabled:
        print(f"DISABLED: {d / 'disabled'} exists, so the hook passes every call through; "
              "remove it to gate again")
    if host_line:
        print(host_line)
    if queue_off:
        print(f"QUEUE OFF: {d / 'no-queue'} exists, so every caller decides on the slots "
              "alone; remove it to queue again")
    elif lock_held:
        print(f"QUEUE LOCK HELD: {d / 'queue.lock'} stayed locked. A decision takes "
              "milliseconds, so a stopped process may hold it, and then every caller waits "
              f"{QUEUE_LOCK_WAIT_S:g} s for it and decides on the slots alone")
    for slot, held, rec in slots:
        print(_status_line(slot, held, rec, boot, now))
    if render_line:
        print(render_line)
    if run_line:
        print(run_line)
    if not queue_off:
        print(f"queue: {len(order)} waiting, in the order they are served" if order
              else "queue: empty")
    for i, t in enumerate(order, 1):
        print(_queue_line(i, t, now, idle, next_places))
    return 0


def main(argv: List[str]) -> int:
    if not argv:
        print("usage: heavy-slot.py hook | run [--profile render] [--allow-host ORIGIN] -- "
              "COMMAND... | status [--json] | lift-hold --by NAME [--reason TEXT]",
              file=sys.stderr)
        return 2
    verb, rest = argv[0], argv[1:]
    try:
        if verb == "hook":
            return cmd_hook()
        if verb == "run":
            return cmd_run(rest)
        if verb == "_keep":
            return cmd_keep(rest)
        if verb == "_proxy":
            return cmd_proxy(rest)
        if verb == "status":
            return cmd_status(rest)
        if verb == "lift-hold":
            return cmd_lift_hold(rest)
    except NoDataRoot as why:
        # The hook's caller fails open on a nonzero exit; run refuses at EX_REFUSED (#3280),
        # status and lift-hold at 2.
        print(str(why), file=sys.stderr)
        return 1 if verb == "hook" else EX_REFUSED if verb == "run" else 2
    print(f"heavy-slot.py: unknown verb {verb!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
