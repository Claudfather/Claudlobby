"""A new Claude sign-in in place of the one saved in ``.env``: asked for by name, said on the card, and
the saved one stays until the new one has worked once. Only the provider is synthetic."""
import dataclasses
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import git_update as updater
from claudlobby.command_result import CommandFailure
from claudlobby.commands import host_owner_setup as guide
from claudlobby.commands.owner_setup_consent import StdioGuideConsent
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.dotenv import set_key
from claudlobby.plane import provider_signin
from claudlobby.plane.owner_access import AccessDenied
from claudlobby.plane.provider_signin import LinkStore, SigninRefused, environment_ready, store_token
from tests.connected_session import approve_signin
from tests.test_owner_computer_run import Channel, LinkComputer, _link_rows
from tests.test_owner_stdio import (  # noqa: F401  (fixtures)
    _dispatch_computer, fixed_profile, pipes, read_frame, start, wire)
from tests.test_plane_owner_setup import (  # noqa: F401  (fixtures, and the helpers they come with)
    _attempts, _link_row, _signin_ended, _signin_until, link_signin, setup_authority, team_setup)

OLD, NEW = "sk-ant-oat01-" + "o" * 80, "sk-ant-oat01-" + "n" * 80
SAVED = f"export CLAUDE_CODE_OAUTH_TOKEN='{OLD}'\n"
CODE = "accepted#" + "b" * 32


def _env(tmp_path, text):
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    env = root / ".env"
    env.write_bytes(text.encode())
    env.chmod(0o600)
    return root, env


NEW_LINE = f"export CLAUDE_CODE_OAUTH_TOKEN='{NEW}'\n"


@pytest.mark.parametrize("before, after", [
    ("export A=1\n" + SAVED + "# a note\nexport B=2\n", "export A=1\n" + NEW_LINE + "# a note\nexport B=2\n"),
    (SAVED + "CLAUDE_CODE_OAUTH_TOKEN=\n" + SAVED, NEW_LINE),
    ("CLAUDE_CODE_OAUTH_TOKEN=", NEW_LINE),
    ("export A=1", "export A=1\n" + NEW_LINE),
    ("# one\r\n" + SAVED + "# two\r\n", "# one\r\n" + NEW_LINE + "# two\r\n"),
    ("# one\u2028two\nexport A=1\n", "# one\u2028two\nexport A=1\n" + NEW_LINE),
])
def test_a_replacing_write_leaves_one_sign_in_and_every_other_line(tmp_path, before, after):
    root, env = _env(tmp_path, before)
    store_token(root, NEW, lambda: None, replaces=True)
    assert env.read_bytes().decode() == after
    assert stat.S_IMODE(env.stat().st_mode) == 0o600 and sorted(os.listdir(root)) == [".env", ".env.lock"]


@pytest.mark.parametrize("replaces", [False, True])
@pytest.mark.parametrize("fault, reason", [
    ("sync", None), ("rename", None), ("revoked", "revoked"), ("changed meanwhile", "environment_changed"),
    ("a second name meanwhile", "environment_link"), ("a link meanwhile", "environment_link"),
    ("a second name", "environment_link"), ("a link", "environment_link"), ("missing", None),
    ("others may read it meanwhile", "file_binding_changed"), ("an open folder meanwhile", "private_path_changed")])
def test_a_write_that_fails_changes_nothing_and_keeps_no_copy(tmp_path, monkeypatch, replaces, fault, reason):
    root, env = _env(tmp_path, "export A=1\n" + (SAVED if replaces else ""))
    expected = env.read_text()
    other = tmp_path / "other"

    def spoil():
        if fault.startswith("a second name"):
            os.link(env, other)
        elif fault.startswith("a link"):
            env.rename(other)
            env.symlink_to(other)
        elif fault == "missing":
            env.rename(other)

    def admit():
        if fault == "revoked":
            raise AccessDenied("revoked")
        if fault == "changed meanwhile":
            with env.open("a") as stream:
                stream.write("export B=2\n")
        if fault == "others may read it meanwhile":
            env.chmod(0o644)
        if fault == "an open folder meanwhile":
            root.chmod(0o755)
        if fault.endswith("meanwhile"):
            spoil()

    def fail(*_args, **_kwargs):
        raise OSError("a synthetic disk error")
    if fault in ("sync", "rename"):
        monkeypatch.setattr(os, {"sync": "fsync", "rename": "replace"}[fault], fail)
    elif not fault.endswith("meanwhile"):
        spoil()
    with pytest.raises((SigninRefused, AccessDenied, OSError), match=reason and f"^{reason}$"):
        store_token(root, NEW, admit, replaces=replaces)
    monkeypatch.undo()
    if fault == "changed meanwhile":
        expected += "export B=2\n"
    assert (other if fault == "missing" else env).read_text() == expected
    assert set(os.listdir(root)) <= {".env", ".env.lock"}


def test_a_sign_in_saved_meanwhile_by_another_program_is_not_replaced(tmp_path):
    root, env = _env(tmp_path, "")
    with pytest.raises(SigninRefused, match="^credential_already_present$"):
        store_token(root, NEW, lambda: env.write_text(SAVED))
    assert env.read_text() == SAVED


def test_an_empty_file_that_goes_away_meanwhile_is_not_made_again(tmp_path):
    root, env = _env(tmp_path, "")
    with pytest.raises(FileNotFoundError):
        store_token(root, NEW, env.unlink)
    assert os.listdir(root) == [".env.lock"]


@pytest.mark.parametrize("between", ["\r", "\u2028", "\u0085"])
def test_only_a_newline_ends_a_line(tmp_path, between):
    """As in a shell: what follows is still the same value, or the same comment. The writer refuses a sign-in line
    hidden there, so the check before anybody signs in does too."""
    root, env = _env(tmp_path, f"CLAUDE_CODE_OAUTH_TOKEN=x{between}export B=2\n")
    with pytest.raises(SigninRefused, match="^environment_format$"):
        environment_ready(root, replaces=True)
    for hidden in (f"# a{between}CLAUDE_CODE_OAUTH_TOKEN=x\n", f"A='b{between}export CLAUDE_CODE_OAUTH_TOKEN=x'\n"):
        env.write_bytes(hidden.encode())
        with pytest.raises(SigninRefused, match="^environment_format$"):
            environment_ready(root)
        with pytest.raises(CommandFailure):
            set_key(env, "CLAUDE_CODE_OAUTH_TOKEN", NEW)
        assert not provider_signin.environment_linked(root)
    env.write_bytes((SAVED + f"# a{between}b\n").encode())
    assert provider_signin.environment_linked(root)


def test_a_saved_sign_in_still_refuses_without_the_word(tmp_path):
    root, env = _env(tmp_path, SAVED)
    for call in (lambda: environment_ready(root), lambda: store_token(root, NEW, lambda: None)):
        with pytest.raises(SigninRefused, match="credential_already_present"):
            call()
    environment_ready(root, replaces=True)
    env.write_text(SAVED + "not a settings line\n")
    with pytest.raises(SigninRefused, match="environment_format"):
        environment_ready(root, replaces=True)


@pytest.mark.parametrize("code, output, refusal", [
    (0, '{"type":"result","is_error":false,"result":"OK"}', None),
    (1, '{"type":"result","is_error":true,"api_error_status":401}', "new_signin_refused"),
    (1, '{"type":"result","is_error":true,"api_error_status":403}', "new_signin_refused"),
    (1, '{"type":"result","is_error":true,"api_error_status":429}', "new_signin_untested"),
    (1, '{"type":"result","is_error":true,"api_error_status":null}', "new_signin_untested"),
    (1, '{"type":"result","is_error":false}', "new_signin_untested"),
    (0, '{"is_error":false}', "new_signin_untested"), (0, "", "new_signin_untested"), (0, "[]", "new_signin_untested")])
def test_only_an_answer_from_claude_counts(code, output, refusal):
    assert provider_signin.trial_refusal(code, output.encode()) == refusal


STAYS = "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print('here',flush=True);time.sleep(600)"


# The sign-in itself, through its real worker and a terminal.
@pytest.fixture
def replacing(link_signin, monkeypatch):  # noqa: F811
    """``link_signin`` with a provider that also answers the trial, with what ``replacing.answer`` writes."""
    link, says = link_signin, link_signin.program.with_name("trial-says")
    leaves = link.program.with_name("trial-leaves")
    seen = link.program.with_name("trial-seen")
    text = link.program.read_text()
    assert text.count("tty.setraw(0)\n") == 1
    link.program.write_text(text.replace("tty.setraw(0)\n", f"""if sys.argv[1]=='-p':
    import json,subprocess,time
    if os.path.exists({str(leaves)!r}):
        left=subprocess.Popen([sys.executable,'-c',{STAYS!r}],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE)
        left.stdout.readline()
        with open({str(leaves)!r},'w') as file: file.write(str(left.pid))
    kept=open({str(link.env)!r}).read()
    json.dump([sys.argv[1:],dict(os.environ),os.getcwd(),kept],open({str(seen)!r},'w'))
    said=open({str(says)!r}).read()
    if said=='wait': time.sleep(600)
    print(said); sys.exit(0 if '"is_error":false' in said else 1)
tty.setraw(0)
"""))
    digest = hashlib.sha256(link.program.read_bytes()).hexdigest()
    monkeypatch.setattr(provider_signin, "SUPPORTED", {digest: "2.1.325"})
    link.scope = provider_signin.approved_scope(link.program, link.access.root, link.scope["account_directory"])
    link.env.write_text("export ROUTE=private\n" + SAVED)
    link.approval = approve_signin(link.engine.signin.link, link.scope, replaces=True)
    link.answer, link.seen = says.write_text, lambda: json.loads(seen.read_text())
    link.answer('{"type":"result","is_error":false,"result":"OK"}')
    return link


def _send_code(link):
    attempt = _begin(link, link.approval.generation)
    _signin_until(link.engine, link.approval, link.reader, attempt, "waiting")
    link.engine.signin_code(link.reader, link.approval.generation, attempt, CODE)
    return attempt


def _begin(link, generation):
    attempt = str(uuid4())
    link.engine.signin_begin(link.reader, generation, attempt)
    return attempt


def test_an_ordinary_approval_replaces_nothing(link_signin):  # noqa: F811
    link_signin.env.write_text(SAVED)
    with pytest.raises(SigninRefused, match="credential_already_present"):
        _begin(link_signin, link_signin.approval.generation)


@pytest.mark.parametrize("said, reason", [
    ('{"type":"result","is_error":true,"api_error_status":401}', "new_signin_refused"),
    ('{"type":"result","is_error":true,"api_error_status":529}', "new_signin_untested")])
def test_a_new_sign_in_that_does_not_work_leaves_the_saved_one(replacing, said, reason):
    before = replacing.env.read_bytes()
    replacing.answer(said)
    ended = _signin_ended(replacing.engine, replacing.approval, replacing.reader, _send_code(replacing))
    assert (ended["state"], ended["reason"]) == ("needs_attention", reason) and "retryable" not in ended
    assert replacing.env.read_bytes() == before and replacing.token not in json.dumps(ended)


HOLDS_THE_LOCK = """import fcntl, os, signal, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
print("held", flush=True)
os.kill(os.getpid(), signal.SIGSTOP)
"""


@pytest.mark.parametrize("then", ["cancel", "shutdown", "the yes runs out", "an update starts",
                                  "its time is up", "the lock is free"])
def test_a_stopped_program_that_holds_the_file_never_holds_the_person(replacing, monkeypatch, then):
    """Another program was stopped while it changed ``.env``. The sign-in waits for it, and only as long as
    the person, the approval and the computer let it."""
    link, before = replacing, replacing.env.read_bytes()
    waits = threading.Event()
    let_go = link.engine.signin._let_go
    late = threading.Event()
    monkeypatch.setattr(link.engine.signin, "_let_go", lambda reader, grant, deadline: (
        waits.set(), let_go(reader, grant, 0 if late.is_set() else deadline)))
    holder = subprocess.Popen([sys.executable, "-I", "-c", HOLDS_THE_LOCK, str(link.env) + ".lock"],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline() == "held\n"
        attempt = _send_code(link)
        assert waits.wait(20), "the save never reached the lock"
        assert link.engine.signin_status(link.reader, link.approval.generation, attempt)["state"] == "starting", "a read answers"
        if then == "the lock is free":
            holder.send_signal(signal.SIGCONT)
            _signin_until(link.engine, link.approval, link.reader, attempt, "connected")
            assert link.token in link.env.read_text()
            return
        if then in ("the yes runs out", "an update starts", "its time is up"):
            if then == "the yes runs out":
                link.clock[0] = link.approval.expires_at + 1
            elif then == "an update starts":
                updater._write(link.engine.root / "state/update.json", UPDATING.encode())  # read by the running sign-in
            else:
                late.set()
            link.engine.signin._thread.join(timeout=10)
            assert not link.engine.signin._thread.is_alive()
        else:
            answers = []
            ask = (lambda: link.engine.signin_cancel(link.reader, link.approval.generation, attempt)) if then == "cancel" \
                else link.engine.signin.shutdown
            asked = threading.Thread(target=lambda: answers.append(ask()), daemon=True)
            asked.start()
            asked.join(timeout=10)
            assert answers, "the person was left waiting"
            if then == "cancel":
                assert answers[0]["state"] == "cancelled"
        row = _attempts(link.access)[-1]
        assert (row["state"], row["reason"]) == {
            "cancel": ("cancelled", "effect_uncertain"), "shutdown": ("cancelled", "service_stopped"),
            "its time is up": ("needs_attention", "environment_busy"),
        }.get(then, ("needs_attention", "boundary_or_process_failure"))
        assert link.env.read_bytes() == before
    finally:
        holder.kill()
        holder.wait()
        holder.stdout.close()


def _in_the_trial(link):
    """A replacement whose new sign-in is being tried, by a Claude that doesn't answer."""
    link.answer("wait")
    attempt = _send_code(link)
    for _ in range(600):
        if link.program.with_name("trial-seen").exists():
            return attempt
        time.sleep(0.05)
    raise AssertionError("the trial never started")


UPDATING = json.dumps({"schema": 1, "phase": "quiesce", "maintenance": True})


@pytest.mark.parametrize("change", ["an update starts", "the yes runs out"])
def test_a_trial_stops_when_the_computer_no_longer_allows_it(replacing, change):
    before = replacing.env.read_bytes()
    _in_the_trial(replacing)
    if change == "an update starts":
        updater._write(replacing.engine.root / "state/update.json", UPDATING.encode())  # read by the running trial
    else:
        replacing.clock[0] = replacing.approval.expires_at + 1
    replacing.engine.signin._thread.join(30)
    assert not replacing.engine.signin._thread.is_alive()
    row = _attempts(replacing.access)[-1]
    assert (row["state"], row["reason"]) == ("needs_attention", "boundary_or_process_failure")
    assert replacing.env.read_bytes() == before
    assert not list(provider_signin.staging(replacing.access.root).iterdir())


def test_a_replacement_during_an_update_is_refused_and_starts_nothing(replacing):
    from claudlobby.standalone.installation import InstallationError
    before = replacing.env.read_bytes()
    (replacing.engine.root / "state/update.json").write_text(UPDATING)
    with pytest.raises(InstallationError):
        _begin(replacing, replacing.approval.generation)
    assert replacing.engine.signin._thread is None and _attempts(replacing.access) == []
    assert replacing.env.read_bytes() == before


def test_a_trial_with_no_answer_ends_as_untested(replacing, monkeypatch):
    before = replacing.env.read_bytes()
    monkeypatch.setattr(provider_signin, "TRIAL_SECONDS", 1)
    replacing.answer("wait")
    ended = _signin_ended(replacing.engine, replacing.approval, replacing.reader, _send_code(replacing))
    assert ended["reason"] == "new_signin_untested" and replacing.env.read_bytes() == before


def test_the_last_code_leaves_time_for_the_trial(replacing):
    signin, approval = replacing.engine.signin, replacing.approval
    held = provider_signin.CODE_MARGIN + provider_signin.TRIAL_SECONDS
    waiting = _signin_until(replacing.engine, approval, replacing.reader, _begin(replacing, approval.generation), "waiting")
    assert waiting["expires_at"] == int(replacing.clock[0] + provider_signin.SECONDS - held)
    replacing.clock[0] = approval.expires_at - held - provider_signin.MIN_CODE_WINDOW
    assert signin._room(approval)
    replacing.clock[0] += 1
    assert not signin._room(approval) and signin._room(dataclasses.replace(approval, replaces=False))


def test_a_cancel_during_the_trial_leaves_the_saved_one(replacing):
    before = replacing.env.read_bytes()
    attempt = _in_the_trial(replacing)
    replacing.engine.signin_cancel(replacing.reader, replacing.approval.generation, attempt)
    ended = _signin_ended(replacing.engine, replacing.approval, replacing.reader, attempt)
    assert ended["state"] == "cancelled" and replacing.env.read_bytes() == before
    assert not list(provider_signin.staging(replacing.access.root).iterdir())


@pytest.mark.parametrize("said, state", [
    ('{"type":"result","is_error":false}', "connected"),
    ('{"type":"result","is_error":true,"api_error_status":401}', "needs_attention"), ("wait", "cancelled")])
def test_nothing_the_trial_started_outlives_it(replacing, said, state):
    """It holds the new sign-in too, and here it ignores a polite end."""
    if said != "wait" and not hasattr(os, "waitid"):
        pytest.skip("this Mac's Python cannot see an exit without reaping it; the sign-in runs on Linux")
    replacing.answer(said)
    left, seen = (replacing.program.with_name(name) for name in ("trial-leaves", "trial-seen"))
    left.touch()
    attempt = _send_code(replacing)
    if said == "wait":
        until = time.monotonic() + 30
        while not (seen.exists() and seen.stat().st_size) and time.monotonic() < until:
            time.sleep(0.05)
        replacing.engine.signin_cancel(replacing.reader, replacing.approval.generation, attempt)
    replacing.engine.signin._thread.join(30)
    assert _signin_ended(replacing.engine, replacing.approval, replacing.reader, attempt)["state"] == state
    pid, until = int(left.read_text()), time.monotonic() + 10
    while time.monotonic() < until:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    pytest.fail("a process with the new sign-in was left running")


def test_a_second_replacement_is_refused_while_one_runs(replacing):
    first = _begin(replacing, replacing.approval.generation)
    _signin_until(replacing.engine, replacing.approval, replacing.reader, first, "waiting")
    with pytest.raises(AccessDenied, match="signin_original_attempt_required"):
        _begin(replacing, replacing.approval.generation)  # another tab, under the same yes
    with pytest.raises(AccessDenied, match="signin_live"):
        approve_signin(replacing.engine.signin.link, replacing.scope, replaces=True)  # another run


def test_the_saved_sign_in_stays_until_the_new_one_has_worked(replacing, monkeypatch):
    for name in ("XDG_CONFIG_HOME", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"):
        monkeypatch.setenv(name, "of-this-account")
    link, approval = replacing, replacing.approval
    first = _begin(link, approval.generation)
    _signin_until(link.engine, approval, link.reader, first, "waiting")
    assert SAVED in link.env.read_text()
    link.engine.signin_cancel(link.reader, approval.generation, first)
    assert _signin_ended(link.engine, approval, link.reader, first)["state"] == "cancelled"
    assert link.env.read_text() == "export ROUTE=private\n" + SAVED
    folder = provider_signin.staging(link.access.root) / "claude-trial-left"
    folder.mkdir()
    second = _begin(link, approval.generation)
    assert not folder.exists()
    _signin_until(link.engine, approval, link.reader, second, "waiting")
    link.engine.signin_code(link.reader, approval.generation, second, CODE)
    _signin_until(link.engine, approval, link.reader, second, "connected")
    assert link.env.read_text() == f"export ROUTE=private\nexport CLAUDE_CODE_OAUTH_TOKEN='{link.token}'\n"
    arguments, environment, folder, kept = link.seen()
    assert environment["CLAUDE_CODE_OAUTH_TOKEN"] == link.token and link.token not in json.dumps(arguments)
    assert arguments == list(provider_signin._TRIAL)
    assert "of-this-account" not in environment.values() and environment["CLAUDE_CODE_MAX_RETRIES"] == "1"
    assert SAVED in kept, "the trial runs while the old one is still saved"
    assert environment["CLAUDE_CONFIG_DIR"] == environment["HOME"] != link.scope["home"]
    assert os.path.realpath(folder) == os.path.realpath(environment["HOME"]) and not os.path.exists(folder)


def test_the_record_says_replaces_only_when_it_does(link_signin):
    link = link_signin
    assert "replaces" not in json.loads(_link_row(link.access))
    approval = approve_signin(link.engine.signin.link, link.scope, replaces=True)
    row = json.loads(_link_row(link.access))
    assert row["replaces"] is True and approval.replaces is True
    for value in (False, None, 1, "true"):
        with pytest.raises(provider_signin.AccessUnavailable):
            provider_signin.link_approval(json.dumps({**row, "replaces": value}))


# The computer run: the start's own word, and the card.
@pytest.mark.parametrize("env, replaces", [("CLAUDE_CODE_OAUTH_TOKEN=synthetic\n", True),
                                           ("CLAUDE_CODE_OAUTH_TOKEN=\n", True), ("export A=1\n", False)])
def test_the_card_says_when_a_saved_sign_in_is_replaced(tmp_path, monkeypatch, env, replaces):
    link = LinkComputer(tmp_path, monkeypatch)
    computer = link.computer
    settings = computer.case.root / ".env"
    settings.write_text(env)
    computer.channel = channel = Channel(computer.codes)
    scopes, approve = [], channel.approve
    channel.approve = lambda action, scope, **kwargs: (scopes.append(scope), approve(action, scope, **kwargs))[1]
    result = guide.run_computer(SimpleNamespace(update_record=None, link_claude=True, replace_claude=True),
                                computer.paths(), computer.access, consent=StdioGuideConsent(channel),
                                profile=computer.profile)
    assert result.data["state"] == "link_ready" and channel.cards == ["link_provider"]
    assert scopes[0].get("replaces", False) is replaces
    with computer.access._connection() as conn:
        assert LinkStore._read(conn).replaces is replaces
    assert settings.read_text() == env, "the approval changes nothing yet"


def test_a_replacing_run_still_refuses_settings_it_cannot_read(tmp_path, monkeypatch):
    link = LinkComputer(tmp_path, monkeypatch)
    computer = link.computer
    (computer.case.root / ".env").write_text("CLAUDE_CODE_OAUTH_TOKEN=synthetic\nnot a settings line\n")
    computer.channel = channel = Channel(computer.codes)
    with pytest.raises(StdioRefused, match="^environment_format$"):
        guide.run_computer(SimpleNamespace(update_record=None, link_claude=True, replace_claude=True),
                           computer.paths(), computer.access, consent=StdioGuideConsent(channel),
                           profile=computer.profile)
    assert channel.cards == [] and _link_rows(computer.access) == []


@pytest.mark.parametrize("value, admitted", [("replace", True), ("signin", True), ("signin_replace", True), ("Replace", False),
                                             (["replace"], False), ("signin ", False)])
def test_the_start_takes_only_its_own_words(pipes, value, admitted):  # noqa: F811
    from claudlobby.commands.owner_stdio import OwnerStdio
    console = OwnerStdio(pipes[0], pipes[1])
    console.hello()
    hello = read_frame(pipes[3])
    os.write(pipes[2], wire(start(hello["session_id"], update_record=None, link_claude=value)))
    if admitted:
        assert console.start(computer=True)["link_claude"] == value
        return
    with pytest.raises(StdioRefused, match="invalid_request"):
        console.start(computer=True)


@pytest.mark.parametrize("sent, replaces, signs_in", [(True, False, False), ("replace", True, False),
                                                      ("signin", False, True), ("signin_replace", True, True)])
def test_only_its_word_reaches_the_run(fixed_profile, monkeypatch, sent, replaces, signs_in):  # noqa: F811
    from claudlobby.command_result import CommandOutput
    seen = []

    def run_computer(args, admitted, store, *, consent, profile):
        seen.append((args.link_claude, args.replace_claude, args.link_signin))
        return CommandOutput({"state": "link_ready", "generation": str(uuid4())})
    code, _ = _dispatch_computer(fixed_profile, monkeypatch,
                                 dict(fixed_profile[1], update_record=None, link_claude=sent), run_computer)
    assert code == 0 and seen == [(True, replaces, signs_in)]
