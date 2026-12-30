"""What the setup read says of a saved Claude sign-in: saved, not saved, or that it can't tell; and a sign-in
that replaces a saved one, which a page that was closed must find again."""
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from claudlobby.claude_signin import computer_signed_out
from claudlobby.plane import owner_setup
from claudlobby.plane.provider_signin import environment_linked, saved_signin, signin_told
from claudlobby.plane.sampler import discover_bot_dirs
from tests.connected_session import approve_signin
from tests.test_plane_owner_setup import (  # noqa: F401  (fixtures, and the helpers they come with)
    _signin_ended, _signin_until, link_signin, setup_authority, team_setup)
from tests.test_replace_claude_signin import CODE, replacing  # noqa: F401


def _told(link):
    """The setup read's word on Claude's sign-in, which is also the overview's."""
    found = link.engine.state(link.reader)["provider"]
    assert signin_told(link.access, owner_setup.managed_setup(link.access.root).installation) == {
        "state": found["state"], "can_replace": found.get("can_replace", False)}
    return found


SAVED = "export CLAUDE_CODE_OAUTH_TOKEN='sk-ant-oat01-" + "o" * 80 + "'\n"


@pytest.mark.parametrize("text, mode, answer", [
    (None, None, "not_linked"), ("", 0o600, "not_linked"), ("export A=1\n", 0o600, "not_linked"),
    ("CLAUDE_CODE_OAUTH_TOKEN=\n", 0o600, "not_linked"), (SAVED, 0o600, "linked"),
    (SAVED + "two words\n", 0o600, "linked"),
    ("export A=two words\n" + SAVED, 0o600, "unknown"), ("export A=two words\n", 0o600, "unknown"),
    (SAVED, 0o640, "unknown"), (SAVED, 0o000, "unknown"), ("# " + "x" * 65536 + "\n" + SAVED, 0o600, "unknown")])
def test_a_file_that_cannot_be_read_is_not_a_missing_sign_in(tmp_path, text, mode, answer):
    if text is not None:
        (tmp_path / ".env").write_text(text)
        (tmp_path / ".env").chmod(mode)
    assert saved_signin(tmp_path) == answer
    assert environment_linked(tmp_path) is (answer == "linked"), "a check that must be sure still refuses"


def test_a_link_in_its_place_is_not_a_missing_sign_in(tmp_path):
    os.symlink(tmp_path / "nowhere", tmp_path / ".env")
    assert saved_signin(tmp_path) == "unknown"


def test_the_computer_says_signed_out_when_a_bot_that_uses_its_sign_in_was_refused(link_signin, monkeypatch):  # noqa: F811
    link, bots = link_signin, link_signin.access.root / "local/shop/runtime/bots"
    monkeypatch.setenv("HOME", str(link.access.root.parent / "a-home"))
    link.env.write_text(SAVED)
    os.utime(link.env, (100, 100))

    def refused(name, since):
        (bots / name / "data").mkdir(parents=True)
        (bots / name / "bot.conf").write_text(f"BOT_SERVICE=com.example.{name}\n")
        (bots / name / "data/.signed-out").write_text(since)
        (bots / name / "data/.spawn").touch()
        os.utime(bots / name / "data/.spawn", (200, 200))

    def provider():
        found = _told(link)
        return found["state"], found.get("signed_out_since", "left out")
    refused("own", "1791578000\n")
    (bots / "own/.env").write_text(SAVED)
    (bots / "own/.env").chmod(0o600)
    os.utime(bots / "own/.env", (100, 100))
    assert provider() == ("linked", "left out"), "that bot has a sign-in of its own"
    refused("damaged", "soon")
    assert provider() == ("signed_out", None)
    refused("lead", "1791578400\n")
    assert provider() == ("signed_out", "2026-10-09T20:40:00Z")
    os.utime(link.env, (300, 300))  # a new one is saved, and these two still run on the old one
    assert provider() == ("linked", "left out"), "a refusal of the old sign-in says nothing of the new one"
    os.utime(bots / "lead/data/.spawn", (400, 400))  # started with the new one, and refused
    assert provider() == ("signed_out", "2026-10-09T20:40:00Z")
    os.utime(link.env, (1791578401, 1791578401))
    for name in ("lead", "damaged"):
        os.utime(bots / name / "data/.spawn", (1791578402, 1791578402))
    assert provider() == ("signed_out", None), "the first refusal was of the sign-in before this one"

    def unreadable(root):
        raise PermissionError("a synthetic refusal")
    monkeypatch.setattr("claudlobby.plane.sampler.discover_bot_dirs", unreadable)
    assert provider() == ("linked", "left out")


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("saved, answer", [(100, True), (250, False)])
def test_a_restart_changes_nothing_about_which_sign_in_was_refused(tmp_path, monkeypatch, restarted, saved, answer):
    """Refused at 300 in a session that started at 200; a reboot at 400 starts it again and saves nothing."""
    bot = _refused_bot(tmp_path, monkeypatch, started=200, restarted=400 if restarted else None)
    os.utime(tmp_path / ".env", (saved, saved))
    assert (computer_signed_out(tmp_path, [bot]) is not None) is answer


@pytest.mark.parametrize("where", ["bot", "fleet", "home", "root"])
@pytest.mark.parametrize("line, elsewhere", [
    ("CLAUDE_CODE_OAUTH_TOKEN=x", ("bot", "fleet")), ("export CLAUDE_CODE_OAUTH_TOKEN=''", ("bot", "fleet")),
    ("export ANTHROPIC_API_KEY=x", ("bot", "fleet", "home", "root")), ("ANTHROPIC_API_KEY=", ()),
    ("# ANTHROPIC_API_KEY=x", ()), ("A=1", ())])
def test_a_bot_that_signs_in_from_elsewhere_says_nothing_of_the_computers_sign_in(tmp_path, monkeypatch, where, line, elsewhere):
    bot = _refused_bot(tmp_path, monkeypatch, started=200)
    folder = {"bot": bot, "fleet": tmp_path / "local/f", "home": tmp_path / "home", "root": tmp_path}[where]
    with open(folder / ".env", "a") as file:
        file.write(line + "\n")
    os.utime(folder / ".env", (100, 100))
    assert (computer_signed_out(tmp_path, [bot]) is None) is (where in elsewhere)


@pytest.mark.parametrize("started, called, own, answer", [
    (200, 900, False, False),  # Claude answered another bot on the same sign-in after the refusal
    (200, 250, False, True),  # before it
    (50, 900, False, True),  # in a session on the sign-in before this one
    (950, 900, False, True),  # in a session that has ended: nobody knows which sign-in it had
    (200, 900, True, True)])  # on a sign-in of its own
def test_a_refusal_gives_way_to_a_later_answer_on_the_same_sign_in(tmp_path, monkeypatch, started, called, own, answer):
    bot = _refused_bot(tmp_path, monkeypatch, started=200)
    other = tmp_path / "local/g/runtime/bots/other"
    (other / "data").mkdir(parents=True)
    if own:
        (other / ".env").write_text("CLAUDE_CODE_OAUTH_TOKEN=x\n")
    for name, at in ((".spawn", started), (".last-tool-call", called)):
        (other / "data" / name).touch()
        os.utime(other / "data" / name, (at, at))
    assert (computer_signed_out(tmp_path, [other, bot]) is not None) is answer


@pytest.mark.parametrize("changed, answer", [(100, False), (500, True)])
def test_a_session_older_than_its_settings_proves_nothing(tmp_path, monkeypatch, changed, answer):
    """Its own key was taken out of the file at 500, and it still runs on that key."""
    bot = _refused_bot(tmp_path, monkeypatch, started=200)
    other = tmp_path / "local/g/runtime/bots/other"
    (other / "data").mkdir(parents=True)
    (other / ".env").write_text("A=1\n")
    for path, at in ((other / ".env", changed), (other / "data/.spawn", 200), (other / "data/.last-tool-call", 900)):
        path.touch()
        os.utime(path, (at, at))
    assert (computer_signed_out(tmp_path, [other, bot]) is not None) is answer


def test_one_folder_nobody_can_open_hides_no_other_bot(tmp_path, monkeypatch):
    bot = _refused_bot(tmp_path, monkeypatch, started=200)
    (bot / "bot.conf").touch()
    shut = bot.with_name("a-shut-one")
    shut.mkdir()
    real = Path.stat

    def answer(path, **options):  # as the system answers for a folder of mode 000, whoever runs the test
        if path.parent == shut:
            raise PermissionError(13, "Permission denied")
        return real(path, **options)
    monkeypatch.setattr(Path, "stat", answer)
    closed = set()
    assert [name for _, name, _ in discover_bot_dirs(tmp_path, shut=closed)] == ["b"]
    assert closed == {("f", "a-shut-one")}


def test_a_bot_whose_own_settings_cannot_be_read_says_nothing(tmp_path, monkeypatch):
    bot = _refused_bot(tmp_path, monkeypatch, started=200)
    os.mkfifo(bot / ".env")
    os.utime(bot / ".env", (100, 100))
    assert computer_signed_out(tmp_path, [bot]) is None


def _refused_bot(root, monkeypatch, *, started, restarted=None):
    monkeypatch.setenv("HOME", str(root / "home"))
    bot = root / "local/f/runtime/bots/b"
    (bot / "data").mkdir(parents=True)
    (root / "home").mkdir()
    (root / ".env").write_text(SAVED)
    os.utime(root / ".env", (100, 100))
    (bot / "data/.signed-out").write_text(f"1791578400\n{started * 10**9}\n")
    os.utime(bot / "data/.signed-out", (300, 300))
    (bot / "data/.spawn").touch()
    os.utime(bot / "data/.spawn", (restarted or started,) * 2)
    return bot


def test_a_replacement_is_offered_only_when_the_run_would_take_it(link_signin, monkeypatch):  # noqa: F811
    monkeypatch.setattr(owner_setup, "_linux", lambda: True)
    link, update = link_signin, link_signin.engine.root / "state/update.json"

    def offered():
        return _told(link).get("can_replace", "left out")
    for text, answer in (("export A=1\n", "left out"), (SAVED + "two words\n", "left out"),
                         ("CLAUDE_CODE_OAUTH_TOKEN=\n", True), (SAVED, True)):
        link.env.write_text(text)
        assert offered() == answer, text[:30]
    link.env.chmod(0o640)
    assert offered() == "left out"
    link.env.chmod(0o600)
    for record in ({"schema": 1, "phase": "quiesce", "maintenance": False}, {"schema": 1, "phase": "commit", "maintenance": True}):
        update.write_text(json.dumps(record))
        assert offered() == "left out", record
    update.unlink()
    assert offered() is True
    approval = approve_signin(link.engine.signin.link, link.scope, replaces=True)
    attempt = str(uuid4())
    link.engine.signin_begin(link.reader, approval.generation, attempt)
    _signin_until(link.engine, approval, link.reader, attempt, "waiting")
    assert offered() == "left out", "one is under way"
    link.engine.signin_cancel(link.reader, approval.generation, attempt)
    _signin_ended(link.engine, approval, link.reader, attempt)
    link.engine.signin._thread.join(30)
    assert offered() is True
    lease = link.engine.root / "state/provider-signin.lock"
    mode = lease.stat().st_mode & 0o777
    lease.chmod(0o644)
    assert offered() == "left out", "a lease nobody can read is not an error of the whole answer"
    lease.chmod(mode)
    monkeypatch.setattr(owner_setup, "_linux", lambda: False)
    assert offered() == "left out"


def test_the_overview_says_nothing_of_a_sign_in_it_cannot_tell(link_signin, monkeypatch):  # noqa: F811
    link, installation = link_signin, owner_setup.managed_setup(link_signin.access.root).installation
    assert signin_told(link.access, None) is None
    # Path.resolve raises a RuntimeError for a link to itself, up to Python 3.12.
    for error in (ValueError, RuntimeError, RecursionError, AttributeError):
        def broken(*_a, _error=error, **_more):
            raise _error("a synthetic refusal")
        with monkeypatch.context() as patch:
            patch.setattr("claudlobby.plane.provider_signin.saved_signin", broken)
            assert signin_told(link.access, installation) is None, error
    assert signin_told(link.access, installation) is not None


def test_a_replacing_sign_in_is_found_again_while_the_old_one_is_saved(replacing, monkeypatch):  # noqa: F811
    monkeypatch.setattr(owner_setup, "_linux", lambda: True)
    link = replacing

    def provider():
        return link.engine.state(link.reader)["provider"]
    approve_signin(link.engine.signin.link, link.scope)
    assert provider()["state"] == "linked" and "signin" not in provider(), "an ordinary approval: linked wins"
    approval = approve_signin(link.engine.signin.link, link.scope, replaces=True)
    part = provider()
    assert (part["state"], part["signin"]["phase"], part["signin"]["generation"]) == ("linked", "approved", approval.generation)
    attempt = str(uuid4())
    link.engine.signin_begin(link.reader, approval.generation, attempt)
    _signin_until(link.engine, approval, link.reader, attempt, "waiting")
    part = provider()
    assert (part["state"], part["signin"]["phase"], part["signin"]["attempt_id"]) == ("linked", "waiting", attempt)
    link.engine.signin_cancel(link.reader, approval.generation, attempt)
    _signin_ended(link.engine, approval, link.reader, attempt)
    assert provider()["signin"]["retryable"] is True
    second = str(uuid4())
    link.engine.signin_begin(link.reader, approval.generation, second)
    _signin_until(link.engine, approval, link.reader, second, "waiting")
    link.engine.signin_code(link.reader, approval.generation, second, CODE)
    _signin_until(link.engine, approval, link.reader, second, "connected")
    assert (provider()["state"], provider()["signin"]["state"]) == ("linked", "connected")
