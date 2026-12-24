"""On a Mac the operator gate reads launchd's jobs in groups, and lets nobody pass whom the read job by job refuses.

The cases run twice over one stand-in Mac: job by job, as the adapter reads unless it is told to, and in groups. The
real supervisor.sh, parsers and process check answer both times; only launchctl, ps, uname and the clock are stand-ins.
"""

from dataclasses import replace
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from claudlobby import supervision_inventory as inventory
from claudlobby.command_result import CommandFailure
from claudlobby.commands import operator_context
from claudlobby.supervision_inventory import Adapter
from tests.package_fixtures import source_package
from tests.settle_clock import settle_clock
from tests.test_supervision_inventory import Observations

REPO = Path(__file__).resolve().parents[1]
ME = os.getpid()

# "at-print" and "before-callers" are job lists that take effect once: at the first job read, and between the inventory
# and the question which job hosts the caller.
LAUNCHCTL = """#!/bin/bash
printf '%s\\n' "$*" >> "$MAC/calls"
case "$1" in
    manageruid) echo 501 ;;
    managername) cat "$MAC/manager" ;;
    list) cat "$MAC/list" ;;
    print)
        mv "$MAC/at-print" "$MAC/list" 2>/dev/null
        cat "$MAC/print/${2//\\//_}" 2>/dev/null && exit 0
        cat "$MAC/refused/${2//\\//_}" >&2 2>/dev/null || echo "Could not find service" >&2
        exit 113 ;;
    print-disabled)
        if [ -e "$MAC/opened" ]; then mv "$MAC/before-callers" "$MAC/list" 2>/dev/null; else touch "$MAC/opened"; fi
        printf '\\tdisabled services = {\\n\\t}\\n' ;;
    *) exit 99 ;;
esac
"""
PS = """#!/bin/bash
while read -r pid parent; do [ "$pid" != "$2" ] || { echo "$parent"; exit 0; }; done < "$MAC/parents"
exit 1
"""
HEADER = "PID\tStatus\tLabel\n"
FOREIGN = """{target} = {{
\tpath = /Applications/{label}.plist
\ttype = LaunchAgent
\tstate = running
\tprogram = {program}
\tdomain = {domain} [100002]
\tsomething new = {{
\t\tthis parser = has never seen
\t}}
}}
"""


class OneByOne(Adapter):
    """The adapter whose switch the gate cannot move: it reads job by job."""
    batch_launchd = property(lambda self: False, lambda self, value: None)


class Mac:
    """Two bots, a scheduled job and the recorder of one installation, beside a terminal and other people's jobs."""

    ROWS = {"alpha.worker0": "710", "alpha.worker1": "711", "alpha.watch": "720", "owner": "-",
            "com.example.terminal": "650", "com.example.agent": "-", "com.example.helper": "660"}

    def __init__(self, tmp_path, monkeypatch):
        self.path = tmp_path / "mac"
        for name in ("tools", "native", "print", "refused"):
            (self.path / name).mkdir(parents=True)
        native = REPO / "claudlobby/_runtime_scripts"
        shutil.copy2(native / "bot-unit-owner.py", self.path / "native/bot-unit-owner.py")
        (self.path / "standalone").mkdir()
        shutil.copy2(native.parent / "standalone/supervisor_caller.py", self.path / "standalone")
        script = (native / "supervisor.sh").read_text()
        shared = "/Library/LaunchAgents /System/Library/LaunchAgents"
        assert script.count(shared) == 1  # this computer's own jobs stay out of the test
        (self.path / "native/supervisor.sh").write_text(script.replace(shared, str(self.path / "shared")))
        for name, text in (("launchctl", LAUNCHCTL), ("ps", PS), ("uname", "#!/bin/sh\necho Darwin\n")):
            (self.path / "tools" / name).write_text(text)
            (self.path / "tools" / name).chmod(0o755)
        monkeypatch.setenv("MAC", str(self.path))
        monkeypatch.setenv("PATH", f"{self.path / 'tools'}:{os.environ['PATH']}")
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        for name in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE"):
            monkeypatch.delenv(name, raising=False)
        self.obs = obs = Observations(tmp_path)
        obs.manager, obs.package = "Darwin", replace(source_package(), native=self.path / "native")
        obs.installed = tmp_path / "home/Library/LaunchAgents"
        obs.installed.mkdir(parents=True)
        obs.env["CLAUDLOBBY_NATIVE_DIR"] = str(self.path / "native")
        for index in (0, 1):
            obs.add(f"alpha.worker{index}.plist", "bot", working=obs.root / f"runtime/alpha/bots/worker{index}")
        obs.add("alpha.watch.plist", "fleet")
        obs.add("owner.plist")
        for label, pid in self.ROWS.items():
            if label.startswith("com."):
                self.foreign(label, domain="user/501" if label.endswith("helper") else "gui/501")
            else:
                self.printed(label, obs.launchd[label + ".plist"], pid)
        self.rows = dict(self.ROWS)
        self.jobs()
        self.manager("Aqua")
        self.chain(650)

    def printed(self, label, text, pid="-", domain="gui/501"):
        if pid == "-":
            text = text.replace("\tstate = running\n", "\tstate = not running\n").replace("\tpid = 710\n", "")
        (self.path / "print" / f"{domain}/{label}".replace("/", "_")).write_text(
            text.replace("\tpid = 710\n", f"\tpid = {pid}\n"))

    def foreign(self, label, program="/usr/bin/true", domain="gui/501"):
        self.printed(label, FOREIGN.format(target=f"{domain}/{label}", label=label, program=program, domain=domain),
                     "650", domain)

    def jobs(self, when="list", text=None, **changed):
        """The job list, or the one that takes effect ``when``: ``changed`` rows by label (None: gone), or ``text``."""
        rows = {**self.rows, **{key.replace("__", "."): value for key, value in changed.items()}}
        (self.path / when).write_text(HEADER + "".join(
            f"{pid}\t0\t{label}\n" for label, pid in rows.items() if pid is not None) if text is None else text)

    def manager(self, name):
        (self.path / "manager").write_text(name + "\n")

    def chain(self, *parents):
        """This test's process is the caller; ``parents`` are the processes above it, up to launchd."""
        chain = [ME, *parents, 1]
        (self.path / "parents").write_text("".join(f"{pid} {parent}\n" for pid, parent in zip(chain, chain[1:])))

    def calls(self, name):
        return sum(line.split()[0] == name for line in (self.path / "calls").read_text().splitlines())

    def gate(self, monkeypatch, adapter, settle_s=10):
        """The gate's answer over this Mac: (what it says, its waits, how often it asked for the job list)."""
        from claudlobby import active_config, config_units, context
        kept = {name: (self.path / name).read_bytes() for name in ("list", "at-print", "before-callers")
                if (self.path / name).exists()}
        for name in ("calls", "opened"):
            (self.path / name).unlink(missing_ok=True)
        with monkeypatch.context() as scope:
            scope.setattr(context, "resolve_paths", lambda **_: SimpleNamespace(
                package=SimpleNamespace(installation=object(), source_revision="a" * 40)))
            scope.setattr(active_config, "read_current_config", lambda *_a, **_k: {})
            scope.setattr(config_units, "current_git_declarations", lambda *_: tuple(self.obs.declarations))
            scope.setattr(inventory, "Adapter", lambda _package: adapter(self.obs.package))
            waits = settle_clock(scope)
            try:
                operator_context.require_operator_context(self.obs.root, settle_s=settle_s)
                said = "admitted"
            except CommandFailure as refused:
                said, self.hint = (refused.error.code, refused.error.message), refused.error.hint
        lists = self.calls("list") if (self.path / "calls").exists() else 0
        for name, text in kept.items():
            (self.path / name).write_bytes(text)
        return said, waits, lists


@pytest.fixture
def mac(tmp_path, monkeypatch):
    return Mac(tmp_path, monkeypatch)


INSIDE = ("conflict", "operation requires an operator shell outside a managed unit")
UNKNOWN = ("unavailable", "operator ancestry could not be verified")


def undeclared(mac, label="alpha.old"):
    """A loaded job of this installation that no declaration names."""
    mac.foreign(label, program=str(mac.obs.root / "job.sh"))


ABSENT = "alpha.old.plist: owned consumer is absent from generated manifest"

CASES = {
    # who asks
    "a person's terminal": (lambda mac: None, "admitted"),
    "a bot": (lambda mac: mac.chain(711), INSIDE),
    "a scheduled job": (lambda mac: mac.chain(720), INSIDE),
    "a bot under a terminal": (lambda mac: mac.chain(710, 650), INSIDE),
    "a terminal under a bot": (lambda mac: mac.chain(650, 710), INSIDE),
    "no loaded job": (lambda mac: mac.chain(999), UNKNOWN),
    "a bot whose job is no longer loaded": (lambda mac: (mac.chain(711), mac.jobs(alpha__worker1=None)), UNKNOWN),
    "a bot whose job has another process": (lambda mac: (mac.chain(799), mac.jobs()), UNKNOWN),
    "a process that has gone": (lambda mac: (mac.path / "parents").write_text(f"{ME} 650\n"), UNKNOWN),
    # what is loaded, from the list alone
    "a job of ours that is not loaded": (lambda mac: mac.jobs(owner=None), "admitted"),
    "an undeclared job of ours": (lambda mac: (undeclared(mac), mac.jobs(alpha__old="-")),
                                  "alpha.old.plist: cannot observe effective definition"),
    "an undeclared file of ours": (lambda mac: mac.obs.add("alpha.old.plist", "fleet", declared=False), ABSENT),
    "an undeclared file of ours, loaded": (lambda mac: (
        mac.obs.add("alpha.old.plist", "fleet", declared=False),
        mac.printed("alpha.old", mac.obs.launchd["alpha.old.plist"]), mac.jobs(alpha__old="-")), ABSENT),
    "one name twice": (lambda mac: mac.jobs(text=HEADER + "710\t0\talpha.worker0\n650\t0\tcom.example.terminal\n" * 2),
                       "duplicate loaded identity"),
    "a line that cannot be read": (lambda mac: mac.jobs(text=HEADER + "650\t0\tcom.example.terminal\nx\n"),
                                   "unknown launchctl list row"),
    "a name that Python would read as two jobs": (lambda mac: (
        mac.chain(999), mac.foreign("x"), mac.foreign("y"), mac.jobs(**{"x\v999\t0\ty": "5"})),
        "unknown launchctl list row"),
    "a name with a carriage return": (lambda mac: (
        mac.chain(999), mac.foreign("x"), mac.foreign("y"), mac.jobs(**{"x\r999\t0\ty": "5"})),
        "svc_inventory_catalog failed (3)"),
    "no list": (lambda mac: mac.jobs(text=""), "malformed adapter catalog"),
    "an unknown session": (lambda mac: mac.manager("LoginWindow"), "svc_inventory_catalog failed (3)"),
    # what one job answers
    "a job that may not be read": (lambda mac: ((mac.path / "print/gui_501_com.example.agent").unlink(),
        (mac.path / "refused/gui_501_com.example.agent").write_text("permission denied\n")),
        "com.example.agent.plist: cannot observe effective definition"),
    "a job of ours that cannot be read": (lambda mac: (mac.path / "print/gui_501_alpha.worker1").unlink(),
        "alpha.worker1.plist: cannot observe effective definition"),
    # what moves meanwhile
    "another job comes": (lambda mac: (mac.foreign("com.example.new"), mac.jobs("at-print", com__example__new="670")),
                          "admitted"),
    "another job goes": (lambda mac: mac.jobs("at-print", com__example__agent=None), "admitted"),
    "a bot's job ends": (lambda mac: mac.jobs("at-print", alpha__worker1=None), "admitted"),
    "an undeclared job of ours comes": (lambda mac: (undeclared(mac), mac.jobs("at-print", alpha__old="-")),
        "unload it (launchctl bootout gui/501/alpha.old)"),
    "a job comes before the last question": (lambda mac: (
        mac.foreign("com.example.new"), mac.jobs("before-callers", com__example__new="670")), "admitted"),
    "the terminal's job goes before the last question": (
        lambda mac: mac.jobs("before-callers", com__example__terminal=None), UNKNOWN),
}


@pytest.mark.parametrize("case", CASES)
def test_the_gate_in_groups_answers_as_it_does_job_by_job(mac, monkeypatch, case):
    change, expected = CASES[case]
    change(mac)
    before, waits, _ = mac.gate(monkeypatch, OneByOne)
    groups, again, _ = mac.gate(monkeypatch, Adapter)
    if expected == "admitted" or isinstance(expected, tuple):
        assert before == expected and groups == expected
    else:
        assert before[0] == groups[0] == "unavailable" and expected in before[1] and expected in groups[1]
    assert again == waits or again == [1.0] and ("comes" in case or "goes" in case or "ends" in case), \
        "only movement is read again"


# The one question that changes hands: which job hosts the caller. The shell answers it job by job, Python in groups.
QUESTIONS = {
    "one of ours": ([710], {}, [1, 0, 0]),
    "a terminal": ([650], {}, [0, 0, 0]),
    "no loaded job": ([999], {}, [3, 3, 3]),
    "both, ours nearer": ([710, 650], {}, [1, 0, 0]),
    "both, ours further": ([650, 710], {}, [1, 0, 0]),
    "a process of ours that is not the listed one": ([799], {}, [3, 3, 3]),
    "one of ours that is not loaded": ([720], {"alpha__watch": None}, [3, 3, 3]),
    "nothing runs": ([650], dict.fromkeys(("alpha__worker0", "alpha__worker1", "alpha__watch", "com__example__terminal",
                                           "com__example__helper"), "-"), [3, 3, 3]),
    "a process number of 1": ([650], {"com__example__agent": "1"}, None),
    "a process number of 0": ([650], {"com__example__agent": "0"}, None),
    "a word for a process": ([650], {"com__example__agent": "x"}, None),
    "no process": ([650], {"com__example__agent": ""}, None),
    "a negative process number": ([650], {"com__example__agent": "-650"}, None),
}


@pytest.mark.parametrize("case", QUESTIONS)
def test_which_job_hosts_the_caller_has_one_answer_from_the_shell_and_from_python(mac, case):
    parents, rows, expected = QUESTIONS[case]
    mac.chain(*parents)
    pairs = [part for label in ("alpha.worker0", "alpha.watch", "owner")
             for part in (str(mac.obs.installed / f"{label}.plist"), f"gui/501/{label}")]
    if expected is None:
        assert ask_shell(mac, rows, pairs) == [3, 3, 3] and ask_python(mac, rows, pairs) == "refused"
    else:
        assert ask_shell(mac, rows, pairs) == ask_python(mac, rows, pairs) == expected


@pytest.mark.parametrize("mark", ["\v", "\f", "\x1c", "\x1f", "\x85", "\xa0", "\u2028"], ids=ascii)
def test_only_a_newline_ends_a_job_and_only_a_space_or_tab_ends_a_field(mark):
    """As the shell reads the list: any other space Python knows makes the row one that cannot be read."""
    before = "manager\tDarwin\ndomain\tgui/501\ndirectory\t/Users/some\xa0one/Library/LaunchAgents\n" + HEADER
    assert inventory._catalog(before + "650\t0\tcom.example.terminal\n- 0 com.example.agent\n")[4] == {
        "com.example.terminal.plist": "active", "com.example.agent.plist": "inactive"}
    for label in (f"x{mark}999\t0\ty", f"x{mark}"):
        with pytest.raises(inventory.InventoryError, match="unknown launchctl list row"):
            inventory._catalog(before + f"650\t0\tcom.example.terminal\n5\t0\t{label}\n")


def ask_shell(mac, rows, pairs):
    mac.jobs(**rows)
    answer = Adapter(mac.obs.package).call("svc_activation_assert_external_each", str(ME), *pairs)
    return [int(line) for line in answer.stdout.split()]


def ask_python(mac, rows, pairs, opening=None):
    """The group reader, which opened on ``opening`` (by default the same jobs, without a row that cannot be read)."""
    readable = {key: value for key, value in rows.items() if value is None or value == "-" or value.isdigit()}
    mac.jobs(**(readable if opening is None else opening))
    adapter = Adapter(mac.obs.package, batch_launchd=True)
    group = adapter.one_pass(adapter.read("svc_inventory_catalog"))
    group.read("svc_inventory_catalog")
    mac.jobs(**rows)
    try:
        answer = group.call("svc_activation_assert_external_each", str(ME), *pairs)
    except inventory.InventoryError:
        return "refused"
    assert answer.returncode == 0
    return [int(line) for line in answer.stdout.split()]


@pytest.mark.parametrize("change", ["another session", "a list that fails", "a bot has another process", "a job came"])
def test_a_changed_mac_gets_no_answer_about_the_caller(mac, monkeypatch, change):
    pairs = [str(mac.obs.installed / "alpha.worker0.plist"), "gui/501/alpha.worker0"]
    adapter = Adapter(mac.obs.package, batch_launchd=True)
    group = adapter.one_pass(adapter.read("svc_inventory_catalog"))
    group.read("svc_inventory_catalog")
    if change == "another session":
        mac.manager("Background")
    elif change == "a list that fails":
        (mac.path / "list").unlink()
    else:
        mac.jobs(**({"alpha__worker0": "712"} if change.startswith("a bot") else {"com__example__new": "670"}))
    with pytest.raises(inventory.InventoryError) as refused:
        group.call("svc_activation_assert_external_each", str(ME), *pairs)
    moved = {"a bot has another process": "alpha.worker0", "a job came": "appeared com.example.new"}.get(change)
    assert isinstance(refused.value, inventory.CatalogChanged) is (moved is not None)
    assert moved is None or str(refused.value).endswith(": " + moved)


def test_a_mac_that_never_holds_still_is_named_with_what_moved_and_what_to_do(mac, monkeypatch):
    """Every read sees another job come, so the refusal at the end of the caller's time says which and to try again."""
    real, count = Adapter.call, iter(range(100, 200))

    def call(self, function, *args, **options):
        if function == "svc_inventory_launchd_batch":
            label = f"com.example.app{next(count)}"
            mac.jobs(**{label.replace(".", "__"): "670"})
        return real(self, function, *args, **options)
    monkeypatch.setattr(Adapter, "call", call)
    monkeypatch.setattr(inventory, "_LAUNCHD_WORKERS", 1)
    said, waits, _ = mac.gate(monkeypatch, Adapter, settle_s=5)
    assert said[0] == "unavailable" and waits == [1.0, 2.0, 2.0]
    assert "loaded launchd jobs changed during inventory: appeared com.example.app1" in said[1]
    assert mac.hint == "services or apps kept starting or stopping during the check (4 reads): run the command again"


@pytest.mark.parametrize("function", ["svc_inventory_catalog", "svc_inventory_launchd_batch", "supervisor_caller.py"])
def test_a_call_that_runs_into_its_limit_is_a_refusal(mac, monkeypatch, function):
    real = Adapter._run

    def run(command, **options):
        if any(function in str(part) for part in command[1:6]):
            raise subprocess.TimeoutExpired(command, options["timeout"])
        return real(command, **options)
    monkeypatch.setattr(Adapter, "_run", staticmethod(run))
    said, waits, _ = mac.gate(monkeypatch, Adapter)
    assert said[0] == "unavailable" and waits == []
    assert "operator ancestry could not be verified: this computer's service manager gave no answer within" in said[1]
    assert "run the command again" in mac.hint


def test_a_fault_of_our_own_is_not_taken_for_a_refusal(mac, monkeypatch):
    monkeypatch.setattr(inventory, "_launchd_jobs", lambda *_: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        mac.gate(monkeypatch, Adapter)


def test_only_the_named_readers_and_only_on_a_mac_read_in_groups(mac, monkeypatch):
    said, _, lists = mac.gate(monkeypatch, Adapter)
    assert said == "admitted" and lists == 3, "the opening list, the closing one, and one for every caller question"
    assert Adapter(mac.obs.package).batch_launchd is False
    users = {path.relative_to(REPO).as_posix() for path in (REPO / "claudlobby").rglob("*.py")
             if "batch_launchd" in path.read_text()}
    assert users == {"claudlobby/supervision_inventory.py",
                     "claudlobby/standalone/supervision_inventory.py", "claudlobby/update_plan.py",
                     "claudlobby/update_services.py", "claudlobby/commands/operator_context.py"}

    read = []

    class Linux(Adapter):
        def read(self, function, *args):
            return "manager\tLinux\ndirectory\t/units\n"

    def collect(_root, _declarations, *, adapter):
        read.append(adapter.batch_launchd)
        raise inventory.InventoryError("far enough")
    monkeypatch.setattr(inventory, "collect_enrollment", collect)
    assert "far enough" in mac.gate(monkeypatch, Linux)[0][1] and "far enough" in mac.gate(monkeypatch, Adapter)[0][1]
    assert read == [False, True]
