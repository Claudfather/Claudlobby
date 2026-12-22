"""What the setup read says of a saved Claude sign-in: saved, not saved, or that it can't tell; and a sign-in
that replaces a saved one, which a page that was closed must find again."""
import json
import os
from uuid import uuid4

import pytest

from claudlobby.plane import owner_setup
from claudlobby.plane.provider_signin import environment_linked, saved_signin
from tests.test_plane_owner_setup import (  # noqa: F401  (fixtures, and the helpers they come with)
    _signin_ended, _signin_until, link_signin, setup_authority, team_setup)
from tests.test_replace_claude_signin import CODE, replacing  # noqa: F401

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
    link.env.write_text(SAVED)
    os.utime(link.env, (100, 100))

    def refused(name, since):
        (bots / name / "data").mkdir(parents=True)
        (bots / name / "bot.conf").write_text(f"BOT_SERVICE=com.example.{name}\n")
        (bots / name / "data/.signed-out").write_text(since)
        (bots / name / "data/.spawn").touch()
        os.utime(bots / name / "data/.spawn", (200, 200))

    def provider():
        found = link.engine.state(link.reader)["provider"]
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

    def unreadable(root):
        raise PermissionError("a synthetic refusal")
    monkeypatch.setattr("claudlobby.plane.sampler.discover_bot_dirs", unreadable)
    assert provider() == ("linked", "left out")


def test_a_replacement_is_offered_only_when_the_run_would_take_it(link_signin, monkeypatch):  # noqa: F811
    monkeypatch.setattr(owner_setup, "_linux", lambda: True)
    link, update = link_signin, link_signin.engine.root / "state/update.json"

    def offered():
        return link.engine.state(link.reader)["provider"].get("can_replace", "left out")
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
    approval = link.engine.signin.link.write(link.scope, replaces=True)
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


def test_a_replacing_sign_in_is_found_again_while_the_old_one_is_saved(replacing, monkeypatch):  # noqa: F811
    monkeypatch.setattr(owner_setup, "_linux", lambda: True)
    link = replacing

    def provider():
        return link.engine.state(link.reader)["provider"]
    link.engine.signin.link.write(link.scope)
    assert provider()["state"] == "linked" and "signin" not in provider(), "an ordinary approval: linked wins"
    approval = link.engine.signin.link.write(link.scope, replaces=True)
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
