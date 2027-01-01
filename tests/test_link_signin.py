"""Claude's sign-in over the link run: a real process with a real line, database, lease and terminal. Only Claude is a stand-in."""
from __future__ import annotations

import hashlib
import json
import os
import select
import signal
import time
from uuid import uuid4

import pytest

from claudlobby import git_update as updater
from claudlobby.commands.link_signin import REFUSED_CODES
from claudlobby.commands.owner_stdio import OwnerStdio
from claudlobby.plane import provider_signin
from claudlobby.plane.owner_access import AccessDenied, OwnerAccess
from claudlobby.plane.provider_signin import LinkStore, ProviderSignin
from tests.connected_session import approve_signin
from tests.test_owner_consent import OWNER
from tests.test_plane_owner_setup import _attempts, _lease, _link_row, link_signin, setup_authority, team_setup  # noqa: F401

CODE = "accepted#" + "b" * 32


class Run:
    """One link run after its yes, in a process of its own, with this test as the page."""

    def __init__(self, link, approval):
        self.link, self.approval, self.raw, self.states, self._seq = link, approval, b"", [], 0
        incoming, self._page = os.pipe()
        self._heard, outgoing = os.pipe()
        self.pid = os.fork()
        if not self.pid:
            code = 99
            try:
                os.close(self._page)
                os.close(self._heard)
                code = self._serve(incoming, outgoing)
            finally:
                os._exit(code)
        os.close(incoming)
        os.close(outgoing)
        self.frames = []
        self.frame()

    def _serve(self, incoming, outgoing):
        """``owner_stdio.dispatch``'s last part: the run, then its result or its refusal."""
        from claudlobby.commands.host_owner_setup import interrupted
        from claudlobby.commands.link_signin import sign_in
        from claudlobby.commands.owner_setup_consent import StdioGuideConsent
        from claudlobby.commands.owner_stdio import StdioRefused
        channel = OwnerStdio(incoming, outgoing)
        channel.hello()
        links = LinkStore(OwnerAccess(self.link.access.root, clock=self.link.access._clock))
        with interrupted():
            try:
                channel.emit("result", **sign_in(StdioGuideConsent(channel), links, self.approval))
                return 0
            except StdioRefused as exc:
                channel.emit("error", code=exc.code, state="stopped", retry=False, **exc.data)
                return 4

    def frame(self, seconds=15):
        """The next line of the run; None at its end."""
        end = time.monotonic() + seconds
        while b"\n" not in self.raw[sum(len(line) for line in self.frames):]:
            assert select.select([self._heard], [], [], max(0, end - time.monotonic()))[0], "the run said nothing more"
            part = os.read(self._heard, 65536)
            if not part:
                return None
            self.raw += part
        line = self.raw[sum(len(line) for line in self.frames):].split(b"\n", 1)[0] + b"\n"
        self.frames.append(line)
        return json.loads(line)

    def until(self, state):
        while True:
            frame = self.frame()
            assert frame is not None and frame["type"] == "state", frame
            if frame["state"] == state:
                return frame

    def send(self, kind, **body):
        self._seq += 1
        session = json.loads(self.frames[0])["session_id"]
        os.write(self._page, (json.dumps({**body, "version": 1, "type": kind, "seq": self._seq, "session_id": session},
                                         sort_keys=True, separators=(",", ":")) + "\n").encode())

    def end(self):
        """The run's last line and its exit code."""
        last = None
        while (frame := self.frame()) is not None:
            last = frame
        return last, self.gone()

    def drop(self):
        """The line breaks: both ends are closed."""
        os.close(self._page)
        os.close(self._heard)

    def gone(self, seconds=15):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.pid = None
                return os.waitstatus_to_exitcode(status)
            time.sleep(0.02)
        pytest.fail("the run did not end")


@pytest.fixture
def computer(link_signin, monkeypatch, tmp_path):  # noqa: F811
    """The computer of ``link_signin`` whose Claude waits, once it has the code, for ``answer()``, or until
    the run that started it is gone, so no test leaves one behind."""
    link, typed, answer = link_signin, tmp_path / "typed", tmp_path / "answer"
    text = link.program.read_text()
    mark = "sys.stdout.write('\\x1b[2K"
    assert text.count(mark) == 1
    link.program.write_text(text.replace(mark, f"import time\nrun=os.getppid()\nopen({str(typed)!r},'w').close()\n"
                                               f"while not os.path.exists({str(answer)!r}):\n"
                                               f"    if os.getppid()!=run:sys.exit(4)\n    time.sleep(.01)\n" + mark))
    monkeypatch.setattr(provider_signin, "SUPPORTED", {hashlib.sha256(link.program.read_bytes()).hexdigest(): "2.1.325"})
    link.scope = provider_signin.approved_scope(link.program, link.access.root, link.scope["account_directory"])
    link.answer, link.runs = answer.touch, []

    def typed_in():
        end = time.monotonic() + 15
        while not typed.exists():
            assert time.monotonic() < end, "Claude never got the code"
            time.sleep(0.01)
    link.typed, link.typed_in = typed, typed_in

    def yes(**kwargs):
        return approve_signin(LinkStore(link.access), link.scope, over_run=True, **kwargs)

    def run(approval=None):
        link.runs.append(Run(link, approval or yes()))
        return link.runs[-1]
    link.yes, link.run = yes, run
    yield link
    link.answer()
    for each in link.runs:
        if each.pid:
            os.kill(each.pid, signal.SIGKILL)
            os.waitpid(each.pid, 0)


def _saved(link):
    return link.token in link.env.read_text()


def _update_waits(link):
    """An update that stopped new starts and now waits for what still runs.

    The run reads the record at every turn, so it goes in whole, as the updater writes it."""
    updater._write(link.access.root / "state/update.json",
                   json.dumps({"schema": 1, "maintenance": False, "phase": "quiesce"}).encode())


def test_the_run_signs_in_and_never_says_the_code(computer):
    run = computer.run()
    waiting = run.until("signin_waiting")
    assert waiting["url"].startswith("https://claude.com/cai/oauth/authorize?") and type(waiting["expires_at"]) is int
    run.send("new_code")  # nothing has ended: it changes nothing
    wrong = ("mistyped-code#" + "c" * 32, "pasted text\u2028\nwith more", "accepted")
    for code in wrong:
        run.send("submit_code", code=code)
        assert run.until("signin_code_refused")["reason"] == "signin_code_invalid"
        assert run.until("signin_waiting")["url"] == waiting["url"]
    run.send("submit_code", code=CODE)
    run.until("signin_checking")
    run.send("submit_code", code=CODE)
    assert run.until("signin_code_refused")["reason"] == "signin_code_unavailable"
    computer.answer()
    last, code = run.end()
    assert (last["type"], last["state"], code) == ("result", "claude_linked", 0) and _saved(computer)
    assert not any(said in run.raw for said in (b"accepted", b"mistyped", b"pasted", computer.token.encode()))
    assert not _lease(computer.access) and b"accepted" not in computer.access.path.read_bytes()


def test_no_session_has_a_part_in_a_runs_own_sign_in(computer):
    link, run = computer, computer.run()
    run.until("signin_waiting")
    attempt = _attempts(link.access)[-1]["attempt_id"]
    generation = run.approval.generation
    for call in (link.engine.signin_begin, link.engine.signin_status, link.engine.signin_cancel):
        with pytest.raises(AccessDenied):
            call(link.reader, generation, attempt)
    with pytest.raises(AccessDenied):
        link.engine.signin_code(link.reader, generation, attempt, CODE)
    with pytest.raises(AccessDenied):
        link.engine.signin_approval(link.reader, generation)
    assert link.engine._link_signin_part() is None
    run.send("cancel")
    last, _ = run.end()
    assert (last["code"], last["code_sent"]) == ("cancelled", False) and not _saved(link) and not _lease(link.access)


def test_an_ordinary_yes_keeps_its_record_and_its_session(computer):
    approval = approve_signin(LinkStore(computer.access), computer.scope)
    assert "over_run" not in json.loads(_link_row(computer.access)) and LinkStore(computer.access).earlier() is None
    assert computer.engine.signin.link.authorize(computer.reader) == approval
    assert computer.engine._link_signin_part()["phase"] == "approved"


@pytest.mark.parametrize("breaks", ["line", signal.SIGHUP, signal.SIGTERM, "page"])
@pytest.mark.parametrize("code", [False, True], ids=["before a code", "after a code"])
def test_a_line_that_breaks_ends_a_sign_in_only_before_its_code(computer, breaks, code):
    run = computer.run()
    run.until("signin_waiting")
    if code:
        run.send("submit_code", code=CODE)
        computer.typed_in()
    if breaks == "line":
        run.drop()
    elif breaks == "page":
        run.send("decide")  # not a line of this run
    else:
        os.kill(run.pid, breaks)
    if code:
        time.sleep(0.6)
        assert run.pid and _lease(computer.access) and not _saved(computer)
        computer.answer()
    exited = run.gone()
    assert _saved(computer) == code and not _lease(computer.access)
    if breaks != "line":
        assert exited == (0 if code else 4)
    earlier = LinkStore(computer.access).earlier()
    assert (earlier["state"] == "connected", earlier["code_sent"]) == (code, code)


def test_a_code_sent_right_before_the_line_broke_still_counts_and_so_does_a_stop(computer):
    run = computer.run()
    run.until("signin_waiting")
    computer.answer()
    run.send("submit_code", code=CODE)
    run.drop()
    run.gone()
    assert _saved(computer)


def test_a_stop_behind_a_code_is_heard_though_the_line_is_gone(computer):
    run = computer.run()
    run.until("signin_waiting")
    run.send("submit_code", code=CODE)
    run.send("cancel")
    run.drop()
    run.gone()
    computer.answer()
    assert not _saved(computer) and not _lease(computer.access)


def test_a_stop_is_heard_as_long_as_the_line_can_be_read(computer):
    run = computer.run()
    run.until("signin_waiting")
    run.send("submit_code", code=CODE)
    computer.typed_in()
    os.kill(run.pid, signal.SIGTERM)
    time.sleep(0.6)
    run.send("cancel")
    last, _ = run.end()
    computer.answer()
    assert (last["code"], last["code_sent"]) == ("cancelled", True) and not _saved(computer)


def test_a_line_that_breaks_with_an_error_ends_nothing_after_a_code(computer, monkeypatch, tmp_path):
    broken, arrived = tmp_path / "broken", OwnerStdio._arrived

    def breaks(channel, allowed, wait):
        if broken.exists():
            raise ConnectionResetError()
        return arrived(channel, allowed, wait)
    monkeypatch.setattr(OwnerStdio, "_arrived", breaks)
    run = computer.run()
    run.until("signin_waiting")
    run.send("submit_code", code=CODE)
    computer.typed_in()
    broken.touch()
    time.sleep(0.6)
    computer.answer()
    assert run.end()[0]["state"] == "claude_linked" and _saved(computer)


def test_too_many_wrong_codes_end_the_run_and_say_so(computer):
    run = computer.run()
    run.until("signin_waiting")
    for _ in range(REFUSED_CODES):
        run.send("submit_code", code="wrong")
        run.until("signin_code_refused")
    run.send("submit_code", code="wrong")
    last, _ = run.end()
    assert (last["code"], last["code_sent"]) == ("too_many_codes", False) and not _lease(computer.access)


def test_a_stop_after_the_code_saves_nothing_and_says_a_code_was_sent(computer):
    run = computer.run()
    run.until("signin_waiting")
    run.send("submit_code", code=CODE)
    computer.typed_in()
    run.send("cancel")
    last, _ = run.end()
    assert (last["code"], last["code_sent"]) == ("cancelled", True) and not _saved(computer)


@pytest.mark.parametrize("code", [False, True], ids=["before a code", "after a code"])
def test_an_update_waits_only_for_a_sign_in_that_has_its_code(computer, code):
    run = computer.run()
    run.until("signin_waiting")
    if code:
        run.send("submit_code", code=CODE)
        computer.typed_in()
    _update_waits(computer)
    if code:
        time.sleep(0.5)
        computer.answer()
    last, _ = run.end()
    assert last.get("state") == "claude_linked" if code else (last["code"], last["code_sent"]) == ("busy", False)
    assert _saved(computer) == code


def test_an_update_waits_for_the_check_no_longer_than_its_limit(computer, monkeypatch):
    monkeypatch.setattr(provider_signin, "FINISH_SECONDS", 1)
    run = computer.run()
    run.until("signin_waiting")
    run.send("submit_code", code=CODE)
    computer.typed_in()
    _update_waits(computer)
    last, _ = run.end()
    assert (last["code"], last["code_sent"]) == ("timeout", True) and not _saved(computer)


@pytest.mark.parametrize("code", [False, True], ids=["before a code", "before it is saved"])
@pytest.mark.parametrize("change", ["owner", "link"])
def test_another_owner_or_link_ends_the_run_and_nothing_is_saved(computer, change, code):
    link, run = computer, computer.run()
    run.until("signin_waiting")
    if code:
        run.send("submit_code", code=CODE)
        link.typed_in()
    owner = link.access.current_grant()
    if change == "owner":
        link.access.revoke_owner(expected_revision=owner.revision)
        pairing = link.access.begin_pairing(OWNER)
        link.access.confirm_pairing(pairing.token, expected_principal=OWNER)
    else:
        with link.access._connection(write=True) as conn:
            conn.execute("UPDATE setup_link SET snapshot=REPLACE(snapshot,?,?)", (run.approval.generation, str(uuid4())))
    link.answer()
    last, _ = run.end()
    assert (last["type"], last["code_sent"]) == ("error", code) and not _saved(link) and not _lease(link.access)


def test_another_try_needs_the_same_yes_and_the_ending_that_allows_it(computer, monkeypatch):
    monkeypatch.setattr(provider_signin, "SECONDS", provider_signin.CODE_MARGIN + 3)
    run = computer.run()
    run.until("signin_waiting")
    assert run.until("signin_ended")["reason"] == "timeout"
    run.send("submit_code", code=CODE)
    assert run.until("signin_code_refused")["reason"] == "signin_code_unavailable"
    run.send("new_code")
    run.until("signin_waiting")
    computer.answer()
    run.send("submit_code", code=CODE)
    last, _ = run.end()
    assert last["state"] == "claude_linked"
    assert [row["generation"] for row in _attempts(computer.access)] == [run.approval.generation] * 2


def test_a_second_yes_ends_a_first_that_has_no_code(computer):
    first = computer.run()
    first.until("signin_waiting")
    earlier = LinkStore(computer.access).earlier()
    assert (earlier["state"], earlier["code_sent"]) == ("waiting", False)
    with pytest.raises(AccessDenied, match="signin_live"):
        computer.yes()  # its card didn't name the one that runs
    with pytest.raises(AccessDenied, match="signin_live"):
        computer.yes(ends=str(uuid4()))
    second = computer.run(computer.yes(ends=earlier["attempt_id"]))
    first.send("submit_code", code=CODE)
    last, _ = first.end()
    assert (last["code"], last["code_sent"]) == ("continued_elsewhere", False)
    second.until("signin_waiting")
    assert not computer.typed.exists()
    computer.answer()
    second.send("submit_code", code=CODE)
    assert second.end()[0]["state"] == "claude_linked"


def test_a_second_yes_never_ends_a_first_whose_code_was_sent(computer):
    first = computer.run()
    first.until("signin_waiting")
    named = LinkStore(computer.access).earlier()["attempt_id"]
    first.send("submit_code", code=CODE)
    computer.typed_in()
    with pytest.raises(AccessDenied, match="signin_live"):
        computer.yes(ends=named)
    computer.answer()
    assert first.end()[0]["state"] == "claude_linked"


def test_a_killed_run_reads_unknown(computer):
    run = computer.run()
    run.until("signin_waiting")
    run.send("submit_code", code=CODE)
    computer.typed_in()
    os.kill(run.pid, signal.SIGKILL)
    run.gone()
    earlier = LinkStore(computer.access).earlier()
    assert (earlier["state"], earlier["reason"], earlier["code_sent"]) == ("unknown", "interrupted", True)


def test_two_processes_one_yes_and_one_code_have_exactly_one_winner(computer):
    """The two writes themselves, set off together in two processes: the code's mark, and the yes that ends its attempt."""
    root, clock = computer.access.root, computer.access._clock

    def apart(gate, work):
        """``work`` in a process of its own once ``gate`` closes; its pid. It exits with 0 when the write was made."""
        pid = os.fork()
        if pid:
            return pid
        code = 9
        try:
            store = LinkStore(OwnerAccess(root, clock=clock))
            os.read(gate, 1)
            try:
                work(store)
                code = 0
            except AccessDenied as exc:
                code = {"continued_elsewhere": 1, "signin_live": 2}.get(str(exc), 8)
        finally:
            os._exit(code)
    for turn in range(30):
        approval, attempt = computer.yes(), str(uuid4())
        with computer.access._connection(write=True) as conn:
            conn.execute("UPDATE setup_provider SET retired=1")
            conn.execute("INSERT INTO setup_provider VALUES(?,?,'waiting',NULL,0,0,NULL)", (attempt, approval.generation))
        gate, hold = os.pipe()

        def code_goes(store):
            time.sleep(0.0005 * (turn % 3))
            ProviderSignin(store)._mark_delivered(approval, attempt)

        def yes_goes(store):
            time.sleep(0.0005 * (turn // 3 % 3))
            approve_signin(store, computer.scope, over_run=True, ends=attempt)
        os.set_inheritable(hold, False)
        workers = []
        for work in (code_goes, yes_goes):
            workers.append(apart(gate, lambda store, work=work: work(store)))
        os.write(hold, b"..")
        ended = tuple(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) for pid in workers)
        os.close(gate)
        os.close(hold)
        delivered = _attempts(computer.access)[-1]["code_delivered"] == 1
        stands = LinkStore(computer.access)._read
        with computer.access._connection() as conn:
            kept = stands(conn) == approval
        assert (ended, delivered, kept) in (((0, 2), True, True), ((1, 0), False, False)), (turn, ended, delivered, kept)
