"""A new Claude sign-in in place of the one saved in ``.env``: asked for by name, said on the card, and
the saved one stays until the new one has worked once. Only the provider is synthetic."""
import hashlib
import json
import os
import stat
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby.commands import host_owner_setup as guide
from claudlobby.commands.owner_setup_consent import StdioGuideConsent
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.plane import provider_signin
from claudlobby.plane.owner_access import AccessDenied
from claudlobby.plane.provider_signin import LinkStore, SigninRefused, environment_ready, store_token
from tests.test_owner_computer_run import Channel, LinkComputer, _link_rows
from tests.test_owner_stdio import (  # noqa: F401  (fixtures)
    _dispatch_computer, fixed_profile, pipes, read_frame, start, wire)
from tests.test_plane_owner_setup import (  # noqa: F401  (fixtures, and the helpers they come with)
    _link_row, _signin_ended, _signin_until, link_signin, setup_authority, team_setup)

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


@pytest.mark.parametrize("before, kept", [
    ("export A=1\n" + SAVED + "# a note\nexport B=2\n", "export A=1\n# a note\nexport B=2\n"),
    (SAVED + "CLAUDE_CODE_OAUTH_TOKEN=\n" + SAVED, ""),
    ("CLAUDE_CODE_OAUTH_TOKEN=", ""),
    ("export A=1", "export A=1\n"),
    ("# one\r\n" + SAVED + "# two\r\n", "# one\r\n# two\r\n"),
    ("# one\u2028CLAUDE_CODE_OAUTH_TOKEN=x\nexport A=1\n", "# one\u2028CLAUDE_CODE_OAUTH_TOKEN=x\nexport A=1\n"),
])
def test_a_replacing_write_leaves_one_sign_in_and_every_other_line(tmp_path, before, kept):
    root, env = _env(tmp_path, before)
    (root / provider_signin.NEW_ENVIRONMENT).write_text("left by a crash")
    store_token(root, NEW, lambda: None, replaces=True)
    assert env.read_bytes().decode() == kept + f"export CLAUDE_CODE_OAUTH_TOKEN='{NEW}'\n"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600 and os.listdir(root) == [".env"]


@pytest.mark.parametrize("fault", ["short write", "sync", "changed meanwhile", "rename", "revoked"])
def test_a_write_that_fails_keeps_the_saved_sign_in_and_no_copy_of_the_new_one(tmp_path, monkeypatch, fault):
    root, env = _env(tmp_path, "export A=1\n" + SAVED)
    expected = env.read_text()
    real = SimpleNamespace(write=os.write, fsync=os.fsync, rename=os.rename)

    def fail(*_args, **_kwargs):
        raise OSError("a synthetic disk error")

    def changed(fd):
        with env.open("a") as stream:
            stream.write("export B=2\n")
        real.fsync(fd)

    def revoked():
        raise AccessDenied("revoked")
    if fault == "short write":
        monkeypatch.setattr(os, "write", lambda fd, data: real.write(fd, data[:10]))
    elif fault == "sync":
        monkeypatch.setattr(os, "fsync", fail)
    elif fault == "changed meanwhile":
        monkeypatch.setattr(os, "fsync", changed)
        expected += "export B=2\n"
    elif fault == "rename":
        monkeypatch.setattr(os, "rename", fail)
    with pytest.raises((SigninRefused, AccessDenied, OSError)):
        store_token(root, NEW, revoked if fault == "revoked" else lambda: None, replaces=True)
    monkeypatch.undo()
    assert env.read_text() == expected and os.listdir(root) == [".env"]


def test_a_failure_after_the_swap_is_uncertain_and_leaves_the_new_sign_in(tmp_path, monkeypatch):
    root, env = _env(tmp_path, SAVED)
    real = os.fsync

    def folder_fails(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("a synthetic disk error")
        real(fd)
    monkeypatch.setattr(os, "fsync", folder_fails)
    with pytest.raises(SigninRefused, match="storage_uncertain"):
        store_token(root, NEW, lambda: None, replaces=True)
    assert NEW in env.read_text() and OLD not in env.read_text() and os.listdir(root) == [".env"]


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


# The sign-in itself, through its real worker and a terminal.
@pytest.fixture
def replacing(link_signin, monkeypatch):  # noqa: F811
    """``link_signin`` with a provider that also answers the trial, with what ``replacing.answer`` writes."""
    link, says = link_signin, link_signin.program.with_name("trial-says")
    seen = link.program.with_name("trial-seen")
    text = link.program.read_text()
    assert text.count("tty.setraw(0)\n") == 1
    link.program.write_text(text.replace("tty.setraw(0)\n", f"""if sys.argv[1]=='-p':
    import json,time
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
    link.approval = link.engine.signin.link.write(link.scope, replaces=True)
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
    assert (ended["state"], ended["reason"], ended["retryable"]) == ("needs_attention", reason, False)
    assert replacing.env.read_bytes() == before and replacing.token not in json.dumps(ended)


def test_a_cancel_during_the_trial_leaves_the_saved_one(replacing):
    before = replacing.env.read_bytes()
    replacing.answer("wait")
    attempt = _send_code(replacing)
    for _ in range(600):
        if replacing.program.with_name("trial-seen").exists():
            break
        time.sleep(0.05)
    replacing.engine.signin_cancel(replacing.reader, replacing.approval.generation, attempt)
    ended = _signin_ended(replacing.engine, replacing.approval, replacing.reader, attempt)
    assert ended["state"] == "cancelled" and replacing.env.read_bytes() == before
    assert not list(provider_signin.staging(replacing.access.root).iterdir())


def test_a_second_replacement_is_refused_while_one_runs(replacing):
    first = _begin(replacing, replacing.approval.generation)
    _signin_until(replacing.engine, replacing.approval, replacing.reader, first, "waiting")
    with pytest.raises(AccessDenied, match="signin_original_attempt_required"):
        _begin(replacing, replacing.approval.generation)  # another tab, under the same yes
    with pytest.raises(AccessDenied, match="signin_live"):
        replacing.engine.signin.link.write(replacing.scope, replaces=True)  # another run


def test_the_saved_sign_in_stays_until_the_new_one_has_worked(replacing):
    link, approval = replacing, replacing.approval
    first = _begin(link, approval.generation)
    _signin_until(link.engine, approval, link.reader, first, "waiting")
    assert SAVED in link.env.read_text()
    link.engine.signin_cancel(link.reader, approval.generation, first)
    assert _signin_ended(link.engine, approval, link.reader, first)["state"] == "cancelled"
    assert link.env.read_text() == "export ROUTE=private\n" + SAVED
    left = link.access.root / provider_signin.NEW_ENVIRONMENT
    left.write_text("left by a crash")
    second = _begin(link, approval.generation)
    assert not left.exists()
    _signin_until(link.engine, approval, link.reader, second, "waiting")
    link.engine.signin_code(link.reader, approval.generation, second, CODE)
    _signin_until(link.engine, approval, link.reader, second, "connected")
    assert link.env.read_text() == f"export ROUTE=private\nexport CLAUDE_CODE_OAUTH_TOKEN='{link.token}'\n"
    arguments, environment, folder, kept = link.seen()
    assert environment["CLAUDE_CODE_OAUTH_TOKEN"] == link.token and link.token not in json.dumps(arguments)
    assert SAVED in kept, "the trial runs while the old one is still saved"
    assert environment["CLAUDE_CONFIG_DIR"] == environment["HOME"] != link.scope["home"]
    assert os.path.realpath(folder) == os.path.realpath(environment["HOME"]) and not os.path.exists(folder)


def test_the_record_says_replaces_only_when_it_does(link_signin):
    link = link_signin
    assert "replaces" not in json.loads(_link_row(link.access))
    approval = link.engine.signin.link.write(link.scope, replaces=True)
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


@pytest.mark.parametrize("value, admitted", [("replace", True), ("Replace", False), (["replace"], False)])
def test_the_start_takes_the_word_replace(pipes, value, admitted):  # noqa: F811
    from claudlobby.commands.owner_stdio import OwnerStdio
    console = OwnerStdio(pipes[0], pipes[1])
    console.hello()
    hello = read_frame(pipes[3])
    os.write(pipes[2], wire(start(hello["session_id"], update_record=None, link_claude=value)))
    if admitted:
        assert console.start(computer=True)["link_claude"] == "replace"
        return
    with pytest.raises(StdioRefused, match="invalid_request"):
        console.start(computer=True)


@pytest.mark.parametrize("sent, replaces", [(True, False), ("replace", True)])
def test_only_the_word_reaches_the_run_as_a_replacement(fixed_profile, monkeypatch, sent, replaces):  # noqa: F811
    from claudlobby.command_result import CommandOutput
    seen = []

    def run_computer(args, admitted, store, *, consent, profile):
        seen.append((args.link_claude, args.replace_claude))
        return CommandOutput({"state": "link_ready", "generation": str(uuid4())})
    code, _ = _dispatch_computer(fixed_profile, monkeypatch,
                                 dict(fixed_profile[1], update_record=None, link_claude=sent), run_computer)
    assert code == 0 and seen == [(True, replaces)]
