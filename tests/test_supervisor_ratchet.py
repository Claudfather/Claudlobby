"""Ratchet: every direct systemctl/launchctl call site outside
claudlobby/_runtime_scripts/supervisor.sh is grandfathered at its count on this branch's tip and may
only shrink from here (#1573 boot admission, task 6).

claudlobby/_runtime_scripts/supervisor.sh is the one adapter meant to own systemctl/launchctl calls
from here on. Everywhere else in claudlobby/_runtime_scripts/, a direct call is a call site a later
PR is supposed to migrate onto the adapter, never a new one to add. Absent a
fence, "migrate one of the existing 109" and "add a 110th while nobody is
looking, in an unrelated diff" are indistinguishable. This test makes the
second one fail.

Grandfather shape, not enforcement shape -- the sibling pattern is
tests/test_defaults_registry.py's grandfathered defaults: every existing call
site is pre-approved by NAME and COUNT in
tests/supervisor_ratchet_allowlist.json, argued once at this branch's tip
rather than re-argued on every future PR that happens to touch one of these
20 files. A new file with any match, or an existing file whose count rose,
fails, naming the file and the delta. A shrink -- some direct call migrated
onto the adapter, or simply removed -- passes and is printed: recording a
NUMBER (not just a name) is what lets a shrink be noticed at all, where a
plain boolean grandfather list could only ever say "still present somewhere".

Scope is every REGULAR FILE under claudlobby/_runtime_scripts/, recursively, keyed repo-relative
(`lib/<subdir>/<name>`) -- deliberately not tests/test_bash_parse.py's
LIB_SCRIPTS (which answers a narrower, different question: "what must parse
as a bash script", `*.sh` plus extensionless-with-a-bash-shebang, and only at
the top level of claudlobby/_runtime_scripts/). A stray `systemctl`/`launchctl` call does not care
whether the file it sits in is a bash script, or whether that file lives in a
subdirectory (claudlobby/_runtime_scripts/personal/*.sh existed unwatched the whole time) -- the
ratchet's question is wider than the parse gate's, so it needs its own scope
rather than inheriting one built to answer something else. Measured
identical to the old, narrower scope at this tip regardless (109 calls in 20
files either way, because nothing outside those 20 files -- including every
lib/__pycache__/*.pyc, lib/logs/*.log and claudlobby/_runtime_scripts/personal/*.sh -- happens to
contain the literal token), so the allowlist itself needs no change; only the
scope that finds it does. claudlobby/_runtime_scripts/supervisor.sh itself is excluded from the scan,
by full repo-relative path: it is the adapter whose whole job is to hold
these calls, so its own count is expected to grow and is meaningless to
fence.

`_current_counts()` records EVERY scanned file's count, zero included --
never filtered to nonzero. A filtered `_current_counts()` was the actual
defect this file shipped with: an allowlisted file whose only call is
migrated away or deleted drops out of the returned dict entirely (count 0
looks like "never scanned" instead of "scanned, now clean"), so the
comparison below never even SEES that name to notice the shrink, the stale
entry sits in the allowlist forever, and -- the sharp edge -- a brand-new
call landing in that same file reads as "unchanged" up to the old allowlisted
count, passing green, because nothing ever recorded that the count had
touched zero in between. The comparison walks `set(current) | set(allowed)`
rather than either side alone, so an allowlisted file that vanishes from disk
entirely (not just zeroed) is caught the same way a zeroed one is -- both
read as "current count 0" via `.get(name, 0)`. `new` stays gated on `n > 0`:
with every file now recorded, most of the ~135 scanned files are legitimately
at 0 and never were allowlisted, and only an actual call (n > 0) in a file
absent from the allowlist is news.

Counts are OCCURRENCES, not matching lines. The first version incremented
once per matching line, which is how the allowlist was first measured
(`grep -c`) and so was self-consistent -- but it made the fence exactly one
line-edit wide: append a second call to a line that already has one
(`systemctl --user disable --now X && systemctl --user daemon-reload`) and
the count does not move. Re-measured per occurrence, the totals move by
exactly one: 108 -> 109, all of it `claudlobby/_runtime_scripts/reconcile-fleet.sh` 7 -> 8, one real
line carrying two bare `launchctl` tokens (a `launchctl print` and the
`(launchctl info unavailable)` fallback string in the same assignment).
Every other file is unchanged, and so is the set of files with a NONZERO
count: 20. The SCANNED total is not a figure to quote -- it tracks whatever
untracked files happen to sit under claudlobby/_runtime_scripts/ when the scan runs (a
`__pycache__`, a `logs/`, a `personal/`), so it is 118 in a clean checkout
and higher in a working tree that has been run from.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

REPO_DIR = Path(__file__).resolve().parent.parent
LIB_DIR = REPO_DIR / "claudlobby/_runtime_scripts"
ALLOWLIST_PATH = Path(__file__).resolve().parent / "supervisor_ratchet_allowlist.json"
ADAPTER_NAME = "supervisor.sh"
ADAPTER_REL = f"claudlobby/_runtime_scripts/{ADAPTER_NAME}"

# A bare `systemctl` or `launchctl` token: not glued to a longer identifier
# immediately before (a letter, underscore or hyphen would make it part of
# one) and not immediately followed by anything but a space or end of line --
# so `some-systemctl-wrapper` and `systemctl-ish` are excluded, while a real
# invocation (`systemctl --user ...`) or a bare mention at end of line is
# counted. Deliberately dumb -- a textual ratchet, not an AST: it fences
# growth, it does not judge intent, and a comment mentioning either binary as
# a bare word counts exactly like a real call (lib-common.sh's own new
# source-line comment had to be reworded with backticks for this reason,
# rather than the ratchet being taught to skip comments).
CALL_PATTERN = re.compile(r"(^|[^A-Za-z_-])(systemctl|launchctl)( |$)")


def _current_counts() -> dict[str, int]:
    """Measured NOW, over every regular file under claudlobby/_runtime_scripts/ recursively, minus
    the adapter itself and markdown -- EVERY scanned file, zero-count ones included. Never
    read from the allowlist -- the allowlist is the claim being checked, not
    the source of truth for what exists on disk.

    Zero-count files are deliberately IN this dict, not filtered out: a file
    a caller cares about (because it is in the allowlist) needs to be seen at
    0 for the comparison below to notice a call was removed, exactly as much
    as it needs to be seen at a grown number. Filtering here would just move
    the old bug to a different line.
    """
    counts: dict[str, int] = {}
    for path in sorted(path for directory in (LIB_DIR, REPO_DIR / "harness")
                       for path in directory.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(REPO_DIR).as_posix()
        if rel == ADAPTER_REL:
            continue
        # Markdown is never executed. The scripts' CLAUDE.md (and the AGENTS.md
        # copy of it) quotes `systemctl --user stop` and the like while
        # documenting them, and prose naming a call is not a call site. A
        # script's own comments still count: this skips documents, not comments.
        if path.suffix == ".md":
            continue
        n = 0
        for line in path.read_text(errors="ignore").splitlines():
            # OCCURRENCES, not matching lines: a second call appended to a
            # line that already has one (`systemctl --user disable --now X &&
            # systemctl --user daemon-reload`) left a line-counting fence at
            # the same number, so the ratchet was exactly one line-edit wide.
            n += len(CALL_PATTERN.findall(line))
        counts[rel] = n
    return counts


def _allowlist() -> dict[str, int]:
    return json.loads(ALLOWLIST_PATH.read_text())


@pytest.mark.pin("the count of direct supervisor calls", steps="the note at the top of tests/test_supervisor_ratchet.py")
def test_no_new_or_grown_direct_supervisor_calls():
    current = _current_counts()
    allowed = _allowlist()

    new = {}
    grown = {}
    shrunk = {}
    for name in sorted(set(current) | set(allowed)):
        # A name absent from `current` no longer exists on disk at all --
        # treated identically to a file that exists but is now clean (0):
        # both are "nothing to grandfather here any more".
        n = current.get(name, 0)
        a = allowed.get(name)
        if a is None:
            if n > 0:
                new[name] = n
            # else: never allowlisted and still carries no call -- routine,
            # not news (this is most of the ~135 files under claudlobby/_runtime_scripts/).
        elif n > a:
            grown[name] = (a, n)
        elif n < a:
            shrunk[name] = (a, n)

    if shrunk:
        # Not a failure -- a shrink is progress. Printed so it is visible in
        # -rs / -v output; the allowlist itself still needs a human edit --
        # this test does not auto-update it, or a real regression could
        # ratchet itself down unnoticed one accidental shrink-then-regrow
        # cycle at a time. A shrink to exactly 0 is RETIRED, not merely
        # smaller: leaving a 0 entry behind is what
        # test_allowlist_has_no_zero_count_entries below exists to refuse, so
        # that case gets its own, more direct instruction.
        lines = []
        for k, (a, b) in sorted(shrunk.items()):
            if b == 0:
                lines.append(f"{k}: {a} -> 0 (retired -- delete this entry from {ALLOWLIST_PATH.name})")
            else:
                lines.append(f"{k}: {a} -> {b}")
        print(f"supervisor ratchet: shrink recorded (update the allowlist) -- {', '.join(lines)}")

    assert not new, (
        f"new file(s) carrying direct systemctl/launchctl calls, absent from "
        f"{ALLOWLIST_PATH.name}: {new}. Route a new supervision call through "
        f"claudlobby/_runtime_scripts/supervisor.sh's verbs instead of calling systemctl/launchctl "
        f"directly; if this file's presence here is deliberate and "
        f"unrelated to supervision, add it to the allowlist with its "
        f"measured count and a reason."
    )
    assert not grown, (
        "direct systemctl/launchctl call count grew for: "
        + ", ".join(f"{k}: {a} -> {b}" for k, (a, b) in sorted(grown.items()))
        + f". claudlobby/_runtime_scripts/supervisor.sh (#1573 task 6) is where a new supervision "
        f"call belongs; if this growth is deliberate and unrelated to the "
        f"adapter, update {ALLOWLIST_PATH.name} to the new measured count."
    )


def test_allowlist_has_no_zero_count_entries():
    # A retired file (every direct call migrated onto the adapter, or simply
    # removed) leaves the list entirely rather than lingering at 0 -- a 0
    # entry would silently pre-authorise a brand-new call landing in a file
    # everyone believes is clean, which is the exact hazard this ratchet
    # exists to catch.
    allowed = _allowlist()
    zeroed = [name for name, n in allowed.items() if n <= 0]
    assert not zeroed, (
        f"{ALLOWLIST_PATH.name} carries a non-positive count for: {zeroed} "
        f"-- remove the entry instead of leaving it at 0"
    )


def test_python_supervisor_commands_stay_in_their_platform_adapter():
    """Fence executable names in argv and direct shell commands, ignoring operator help text."""
    package = REPO_DIR / "claudlobby"
    owners = {"systemctl": "standalone/supervisor_systemd.py", "launchctl": "standalone/supervisor_launchd.py"}
    unexpected = []
    for path in package.rglob("*.py"):
        relative = path.relative_to(package).as_posix()
        if relative == "preinstall/linux_system_payload.py":
            continue  # The fixed root bundle has its own checks below.
        tree = ast.parse(path.read_bytes(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                command = node.value
            elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
                command = str(node.args[0].value).partition(" ")[0]
            else:
                continue
            executable = command.rsplit("/", 1)[-1]
            if executable in owners and relative != owners[executable]:
                unexpected.append(f"{relative}:{node.lineno} uses {executable}")
    assert not unexpected, unexpected


#: `start-again` in host-install-v1.sh removes a first start that did not finish, also when the installed version,
#: its supervisor.sh included, is what is broken. It has this one line, for this account's own units only.
START_AGAIN_LINE = '        result = self.runner(["/usr/bin/systemctl", "--user", *arguments], env=self.env, timeout=100)'
START_AGAIN_VERBS = {"show", "stop", "start", "disable", "reset-failed", "daemon-reload"}


def _start_again_calls(source):
    """The first word of each call through START_AGAIN_LINE, None for one that is not written out."""
    return [match[1] for match in re.finditer(r'\.call\(\s*(?:"([^"]*)")?', source)]


def test_preinstall_native_calls_have_one_fixed_root_exception():
    """A pre-install root must never execute the user-owned bot adapter."""
    adapter = REPO_DIR / "claudlobby/preinstall/linux-system-v1.sh"
    native = re.compile(r"(?<![A-Za-z_$-])(?:/(?:usr/)?bin/)?(?:systemctl|launchctl|systemd-run|loginctl)(?=[\s\";]|$)")
    unexpected = []
    for path in (REPO_DIR / "claudlobby/preinstall").glob("*.sh"):
        if path == adapter:
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if not native.search(line):
                continue
            # Existing inventory asks shell command lookup only; no invocation.
            if path.name == "host-readiness-probe.sh" and (line == "systemctl=false; launchctl=false"
                    or re.fullmatch(r"if command -v (systemctl|launchctl) >/dev/null 2>&1; then \1=true; fi", line)):
                continue
            if path.name == "host-install-v1.sh" and line == START_AGAIN_LINE:
                continue
            unexpected.append(f"{path.name}:{number}")
    assert not unexpected, f"new preinstall native door outside the fixed root bundle: {unexpected}"


def test_start_again_asks_systemd_on_one_line_and_with_six_verbs():
    source = (REPO_DIR / "claudlobby/preinstall/host-install-v1.sh").read_text()
    assert source.splitlines().count(START_AGAIN_LINE) == 1
    assert set(_start_again_calls(source)) == START_AGAIN_VERBS


def test_fixed_root_exception_does_not_grow_into_bot_supervision():
    path = REPO_DIR / "claudlobby/preinstall/linux_system_payload.py"
    if not path.exists():
        return  # before-export baseline predates the exception
    source = path.read_text()
    for trial in ("workspace_trial_units.py", "workspace_trial_publication.py"):
        assert not re.search(r"\b(?:systemctl|systemd-run|loginctl|launchctl)\b",
                             path.with_name(trial).read_text())
    # Occurrence ratchet, deliberately including comments like the bot ratchet.
    current = {name: source.count(f'"/usr/bin/{name}"') for name in ("systemctl", "systemd-run", "loginctl", "launchctl")}
    # The team account (16-02 C2): one fixed useradd, and no other account tool.
    current["/usr/sbin/useradd"] = source.count('"/usr/sbin/useradd"')
    # show, --version, the trial's fixed manager effect, and the relay socket's
    # activation: daemon-reload, enable --no-reload, daemon-reload, start, and
    # disable --no-reload when the second check refuses (#3241).
    assert source.count("[SYSTEMCTL,") == 8
    assert current == {"systemctl": 1, "systemd-run": 1, "loginctl": 1, "launchctl": 0, "/usr/sbin/useradd": 1}
    tools = ("useradd", "usermod", "userdel", "groupadd", "groupmod", "groupdel", "gpasswd", "chage", "passwd",
             "chpasswd", "adduser", "deluser", "newusers")
    assert re.findall(r'"/usr/s?bin/(' + "|".join(tools) + r')"', source) == ["useradd"]
    # The readiness probe's team check is the leaf's own team_policy, byte for
    # byte (tests/test_host_readiness_probe.py), whose first comment names
    # useradd. That one line is the probe's only mention; it runs no account tool.
    copied = "    # A present team account is used only as useradd below makes it.\n"
    assert source.count(copied) == 1
    others = []
    for path in (REPO_DIR / "claudlobby/preinstall").glob("*.sh"):
        if path == REPO_DIR / "claudlobby/preinstall/linux-system-v1.sh":
            continue
        text = path.read_text()
        if path.name == "host-readiness-probe.sh" and text.count(copied) == 1:
            text = text.replace(copied, "")
        if "useradd" in text:
            others.append(path.name)
    assert not others, f"an account tool outside the fixed root bundle: {others}"
