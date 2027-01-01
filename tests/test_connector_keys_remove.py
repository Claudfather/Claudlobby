"""`connector keys remove NAME [--bot BOT]` from start to end (#3401): what the bots get instead is told before the yes,
only that name's lines go, and an old key can be deleted at its provider once no bot of this installation has it.

The team is that of ``tests/fixtures/key_crew.py``, as for `connector keys set`. Every key is made up.
"""

from __future__ import annotations

from dataclasses import replace
from functools import partial
import json
import os
import signal

import pytest

from claudlobby import connector_changes, env_tiers, key_removal, leave_alone
from claudlobby.command_result import CommandFailure
from claudlobby.commands.operator_context import require_operator_context
from claudlobby.credentials import Declared
from claudlobby.dotenv import key_line
from claudlobby.key_removal import begin_remove
from tests.fixtures.fake_provider import bot, decl, fake  # noqa: F401 - a fixture
from tests.fixtures.key_crew import BEFORE, FLEET, KEY, NEW_KEY, OLD_KEY, tells_length
from tests.test_connector_keys import (  # noqa: F401 - fixtures
    CAN_GO, SHELLS, _events, _in_a_terminal, _line, _problem, _samples, _telegram_writer, _typed_while_asked, at_a_terminal,
    crew)

LINE = key_line(KEY, OLD_KEY) + "\n"
WRITERS = (KEY, "--bot", "writer")
ASKED = "Remove it?"
YES_OR_NO = "to change nothing: "


@pytest.fixture
def remove(at_a_terminal):  # noqa: F811
    return partial(at_a_terminal, "remove")


@pytest.fixture
def own(crew):  # noqa: F811
    """``writer`` has a key of its own, which works, and the team has another one."""
    path = crew.paths.bot_runtime("writer") / ".env"
    path.write_text(f"# its own\n{key_line(KEY, NEW_KEY)}\nA=1\n")
    crew.started("writer")
    return path


def _untouched(crew, *before) -> bool:  # noqa: F811
    return not _events(crew, "key_changed") and crew.restarts == [] and all(path.read_bytes() == was for path, was in before)


# --- start to end ------------------------------------------------------------


def test_a_teams_key_goes_and_what_stops_is_said_before_the_yes(crew, remove, fake):  # noqa: F811
    crew.started("lead", **{KEY: ""})
    status, out, shown = remove("yes", "writer")
    assert status == 0
    assert shown[:shown.index(ASKED)] == f"""Checking this computer's services first. This can take some seconds.
{KEY}, for the whole of crew

  Needed by  tester and writer, for linear
  Removes    {KEY}, ending in 0001
  From       the team: {crew.level}
  Instead    tester and writer get nothing, so linear stops working for them
  Message    the manager, the alert chat, tester and writer are told of this key problem, unless they were before
  Restart    tester and writer keep the old key until they restart, which is offered next

"""
    assert out == f"""{KEY} is removed for crew, from {crew.level}.
  tester runs with the old key. It reads no key when it is restarted: claudlobby --fleet crew bot restart tester
  writer was restarted and runs without {KEY}.
Keep the old {KEY} valid at its provider: tester runs with it.
"""
    assert crew.level.read_text() == BEFORE.replace(LINE, "") and crew.restarts == ["writer"] and fake.seen == []
    assert _events(crew, "key_changed") == [
        ("key_changed", {"key": KEY, "level": "fleet", "action": "removed", "by": "terminal"})]
    # As the hourly check would: the bots still say that they need it.
    assert [data["bots"] for _event, data in _events(crew, "key_problem_opened")] == [["tester", "writer"]]
    # Again, with nothing there: nothing is asked, changed or recorded.
    samples = _samples(crew)
    status, out, shown = remove()
    assert status == 0 and out.startswith(f"{KEY} is not set at the level of the team: {crew.level}, so there is nothing")
    assert "\n  Now        tester and writer get nothing, so linear does not work for them\n" in out
    assert len(_events(crew, "key_changed")) == 1 and _samples(crew) == samples and len(shown.splitlines()) == 1


def test_a_bots_own_key_goes_and_it_gets_the_teams(crew, own, remove, fake):  # noqa: F811
    status, out, shown = remove("yes", "yes", words=WRITERS)
    assert status == 0 and own.read_text() == "# its own\nA=1\n" and crew.level.read_text() == BEFORE
    summary = shown[:shown.index(ASKED)]
    assert f"""
  Needed by  writer, for linear
  Removes    {KEY}, ending in {NEW_KEY[-4:]}
  From       writer itself: {own}
  Instead    writer gets the key of the team: {crew.level}
  Test       works: HTTP 200 from {fake.base[7:]}
  Restart    writer keeps the old key until it restarts, which is offered next
""" in summary and f"{KEY}, for writer alone\n" in summary and "tester" not in summary
    assert [seen.headers["authorization"] for seen in fake.seen] == [OLD_KEY]  # what it gets, and not what goes
    assert out.startswith(f"{KEY} is removed for writer alone, from {own}.\n  writer was restarted and runs with the key of the "
                          "team.\nThe old LINEAR_API_KEY was not found. This looked at ") and CAN_GO in out
    assert _events(crew, "key_changed") == [
        ("key_changed", {"key": KEY, "level": "bot", "bot": "writer", "action": "removed", "by": "terminal"})]


@pytest.mark.parametrize("answer", ["", "no", "remove", KeyboardInterrupt()])
def test_anything_but_yes_changes_nothing(crew, own, remove, answer):  # noqa: F811
    before, samples = own.read_bytes(), _samples(crew)
    status, out, _shown = remove(answer, words=WRITERS)
    assert status == 0 and "othing was changed" in out
    assert _untouched(crew, (own, before)) and _samples(crew) == samples and crew.told == []


# --- only that name, at that level -------------------------------------------


def test_every_other_byte_and_level_stays(crew, remove):  # noqa: F811
    """Its lines go in each form that a shell takes. A comment with the name, and a name that contains it, are no lines."""
    others = (f"# {KEY}='in a comment'\r\n".encode(), f"MY_{KEY}=x\n{KEY}_2=y\n".encode(), b"A='two\nrows'\n",
              b"\xffnot text\n", b"  export B=1   # kept", )
    lines = (f"{KEY}=first\n", f"  export  {KEY} = \"{OLD_KEY}\"  # its comment\n", f"export\t{KEY}='{OLD_KEY}'\n")
    crew.level.write_bytes(b"".join(part for pair in zip(others, (*map(str.encode, lines), b"", b"")) for part in pair))
    elsewhere = {crew.home / ".env": b"HOST=1\n", crew.root / ".env": b"ROOT=1",
                 crew.paths.bot_runtime("tester") / ".env": b"BOT=1\n"}
    for path, text in elsewhere.items():
        path.write_bytes(text)
    status, _out, shown = remove("yes", "")
    assert status == 0 and f"  Removes    {KEY}, ending in 0001, and 2 more for it above that\n" in shown
    assert crew.level.read_bytes() == b"".join(others)
    assert {path: path.read_bytes() for path in elsewhere} == elsewhere


@pytest.mark.parametrize("text, said", [
    (None, "is not set at the level of"), ("A=1\n", "is not set at the level of"),
    (f"# {KEY}=lin-made-up\n", "is not set at the level of"), (f"export {KEY}=\n", "is empty already")])
def test_nothing_to_remove_changes_and_asks_nothing(crew, remove, fake, text, said):  # noqa: F811
    crew.level.write_text(text) if text else crew.level.unlink()
    status, out, shown = remove()
    assert status == 0 and said in out and "there is nothing to remove. Nothing was changed." in out and ASKED not in shown
    assert (crew.level.read_text() == text) if text else not crew.level.exists()
    assert _untouched(crew) and fake.seen == []


def test_a_line_that_is_no_plain_value_is_shown_without_an_ending(crew, remove):  # noqa: F811
    """What a shell makes of it is not known, so neither is which key can be deleted."""
    crew.level.write_text(f"{KEY}={OLD_KEY}\n{KEY}=$THE_OTHER_ONE\n")
    for name in ("tester", "writer"):
        crew.unseen(name)
    out, shown = remove("yes", "")[1:]
    assert f"  Removes    {KEY}, set, and 1 more for it above that\n" in shown and "_ONE" not in out + shown
    assert crew.level.read_bytes() == b"" and f"what it was cannot be told from {crew.level}" in out and CAN_GO not in out


def test_a_bot_with_no_line_of_its_own_is_told_what_it_has(crew, remove):  # noqa: F811
    crew.fleet.bots["tester"].env[KEY] = "lin-made-up-third-key"
    out = remove(words=WRITERS)[1]
    assert "at the level of writer itself: " in out and f"\n  Now        writer gets the key of the team: {crew.level}\n" in out
    assert "\n  Unchanged  tester keeps a value of its own, in the env: of tester in" in remove(words=(KEY, "--bot", "tester"))[1]


def test_an_empty_line_that_hides_the_teams_key_can_go(crew, own, remove):  # noqa: F811
    own.write_text(f"export {KEY}=\n")
    crew.started("writer")
    status, out, shown = remove("yes", "yes", words=WRITERS)
    assert status == 0 and own.read_text() == "" and f"  Removes    {KEY}, an empty line\n" in shown
    assert "  Restart    writer reads the change only at a restart, which is offered next\n" in shown
    assert "writer was restarted and runs with the key of the team." in out and "at its provider" not in out


@pytest.mark.parametrize("words", [(KEY,), WRITERS])
def test_a_linked_file_is_refused_before_anything_is_asked(crew, own, remove, tmp_path, words):  # noqa: F811
    path, real = own if "--bot" in words else crew.level, tmp_path / "elsewhere.env"
    path.rename(real)
    path.symlink_to(real)
    before = real.read_bytes()
    status, out, shown = remove(words=words)
    assert status == 4 and "symlink" in out and len(shown.splitlines()) == 1 and _untouched(crew, (real, before))


def test_a_line_with_more_than_the_key_in_it_is_refused(crew, remove):  # noqa: F811
    crew.level.write_text(f"A=1\n{KEY}={OLD_KEY} OTHER=2\n")
    status, out, _shown = remove()
    assert status == 4 and "line 2 of" in out and "OTHER" in out and OLD_KEY not in out and _untouched(crew)


def test_a_team_in_the_installations_own_folder_has_one_file_for_two_levels(crew, at_a_terminal):  # noqa: F811
    """What goes there does not come back from the level behind it, which is the same file."""
    _in_the_installations_own_folder(crew)
    shown = at_a_terminal("set", NEW_KEY, "")[2]
    assert "Hides" not in shown and "Also" not in shown
    out, shown = at_a_terminal("remove", "yes", "")[1:]
    assert f"  From       the team: {crew.root / '.env'}\n  Instead    tester and writer get nothing, so linear stops" in shown
    assert "It reads no key when it is restarted" in out and (crew.root / ".env").read_bytes() == b"" and "Also" not in shown


def _in_the_installations_own_folder(crew) -> None:  # noqa: F811
    crew.contexts[0].paths = paths = replace(crew.paths, fleet_dir=None)
    crew.level.unlink()
    (crew.root / ".env").write_text(LINE)
    for name in list(crew.needs):
        (paths.bot_runtime(name) / "data").mkdir(parents=True)
        (paths.bot_runtime(name) / "bot.conf").write_text(f"TMUX_SOCKET=t-{name}\n")
        crew.started(name)


@pytest.mark.parametrize("theirs, said", [
    ("reads it there", "dan of others, for linear"), ("is not running", "dan of others, for linear"),
    ("has its own", None), ("does not use it", None),
    ("has a tool that cannot be read", "perhaps dan of others (which keys its tool bank reads cannot be told)"),
    ("cannot be read", "perhaps the team others (its keys cannot be read)"),
    ("cannot be looked up", "perhaps another team (the teams could not be looked up)")])
def test_another_team_that_reads_the_same_file_is_named_before_the_yes(crew, at_a_terminal, monkeypatch, theirs, said):  # noqa: F811
    """The file of a team in the installation's own folder is the whole installation's level."""
    _in_the_installations_own_folder(crew)
    crew.another_team("dan")
    crew.needs["dan"] = Declared([decl(KEY if theirs in ("reads it there", "is not running", "has its own") else "SECOND",
                                       "mcp/linear")])
    if theirs == "has a tool that cannot be read":
        crew.needs["dan"].unread = {"bank": "made up"}
    if theirs == "has its own":
        (crew.contexts[1].paths.fleet_config_dir / ".env").write_text(key_line(KEY, NEW_KEY) + "\n")
    crew.started("dan", team="others")
    if theirs == "is not running":
        crew.down("dan", team="others")
    if theirs == "cannot be read":
        real = connector_changes.declared_and_resolved
        monkeypatch.setattr(connector_changes, "declared_and_resolved", lambda fleet, paths: real(
            fleet, paths, resolve=_unavailable if fleet.name == "others" else None))
    elif theirs == "cannot be looked up":
        monkeypatch.setattr(connector_changes, "_sessions", lambda *_a: ((), {}))
    for verb, so, *answers in (("set", "this reaches them too\n", NEW_KEY, ""),
                               ("remove", "they lose it there too, and no restart is offered for them here\n", "")):
        shown = at_a_terminal(verb, *answers)[2]
        assert ("  Also " in shown) == bool(said)
        assert not said or f"  Also       {said}: every team of this installation reads this file, so {so}" in shown
    assert ("             What each has then: claudlobby --fleet others connector keys list\n" in shown) == ("linear" in (said or ""))
    if theirs in ("does not use it", "has a tool that cannot be read"):
        crew.down("dan", team="others")  # it has the key, as each bot of the installation has
    out = at_a_terminal("remove", "yes", "yes")[1]
    why = {"reads it there": f"dan of others runs with it, as {KEY}",
           "is not running": "dan of others is not running, so what it gets has not been seen",
           "has a tool that cannot be read": "whether dan of others uses it is not known: which keys its tool bank reads",
           "cannot be read": "whether the team others uses it is not known: its keys cannot be read",
           "cannot be looked up": "whether another team uses it is not known: the teams could not be looked up"}.get(theirs)
    assert (CAN_GO in out) == (why is None) and (why or "") in out.partition(f"Keep the old {KEY} valid")[2]


def _unavailable(*_args, **_kwargs):
    raise env_tiers.ResolverUnavailable("made up")


# --- what applies instead ----------------------------------------------------


def test_the_nearest_of_the_wider_levels_applies_and_its_answer_is_shown(crew, own, remove, fake):  # noqa: F811
    """The computer's key, which its provider refuses. So the one that is removed is still worth something."""
    crew.level.write_text("A=1\n")
    (crew.home / ".env").write_text(key_line(KEY, "lin-made-up-refused") + "\n")
    out, shown = remove("yes", "yes", words=WRITERS)[1:]
    assert f"  Instead    writer gets the key of this computer: {crew.home / '.env'}\n  Test       the provider refuses" in shown
    assert [seen.headers["authorization"] for seen in fake.seen] == ["lin-made-up-refused"]
    assert "writer was restarted and runs with the key of this computer." in out
    assert out.splitlines()[-1] == f"Keep the old {KEY} valid at its provider: the one that applies instead is not known to work."
    # An empty line on the way there is what applies then.
    own.write_text(key_line(KEY, NEW_KEY) + "\n")
    crew.level.write_text(f"{KEY}=\n")
    out, shown = remove("yes", "yes", words=WRITERS)[1:]
    assert f"writer gets nothing (the line for it in {crew.level} is empty), so linear stops working for it\n" in shown
    assert "  Test " not in shown and f"writer was restarted and runs without {KEY}." in out


@pytest.mark.parametrize("also_old", [None, "in a session", "above it in the file", "at the team's level"])
def test_the_same_key_at_the_wider_level_is_not_let_go(crew, own, remove, also_old):  # noqa: F811
    """Nor when there is another old one, which no bot has any more after the restart."""
    own.write_text((key_line(KEY, "lin-made-up-third-key") + "\n") * (also_old == "above it in the file") + LINE)
    crew.started("writer", **({KEY: "lin-made-up-third-key"} if also_old in ("in a session", "at the team's level") else {}))
    if also_old == "at the team's level":
        own.unlink()
        (crew.home / ".env").write_text(LINE)
    out, shown = remove("yes", *(["yes"] if also_old in ("in a session", "at the team's level") else []),
                        words=(KEY,) if also_old == "at the team's level" else WRITERS)[1:]
    assert ("Restart" in shown) == (also_old in ("in a session", "at the team's level"))
    assert "runs with the key of " + ("this computer.\n" if also_old == "at the team's level" else "the team.\n") in out
    assert out.splitlines()[-1] == f"Keep the old {KEY} valid at its provider: the one that applies instead looks like the same key."


def test_a_bot_that_keeps_a_value_of_its_own_loses_nothing(crew, own, remove):  # noqa: F811
    (crew.paths.bot_runtime("tester") / ".env").write_text(f"{KEY}=\n")
    crew.started("tester")
    out, shown = remove("yes", "yes")[1:]
    assert "  Needed by  no bot from here: each one that uses it has a line of its own for it\n" in shown
    assert f"  Unchanged  writer keeps a value of its own, in {own}\n" in shown and "Instead" not in shown
    assert f"  No key     tester: an empty line in {crew.paths.bot_runtime('tester') / '.env'} gives it none, whatever" in shown
    assert f"  writer runs with the value of its own in {own}.\n" in out and "Delete that line" not in out
    assert crew.told == [] and crew.restarts == ["lead"] and CAN_GO in out


def test_the_other_key_of_a_pair_is_named_when_a_bot_has_it(crew, at_a_terminal, remove):  # noqa: F811
    path, key = "SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY"
    crew.needs["writer"] = [decl(path, "mcp/snowflake"), decl(key, "mcp/snowflake")]
    crew.level.write_text(f"{path}=/home/example/none.pem\n{key}=made-up-private-key\n")
    crew.started("writer")
    out, shown = remove("", words=(path,))[1:]
    assert f"  Instead    writer gets nothing, and has {key} in its place\n" in shown and "stops" not in shown
    # The file may hold the very key that goes.
    (file := crew.home / "a-key").write_text("\nmade-up-private-key\n")
    says = f"  - {file} has it too, and a file that the bots start from names that one, so give it another one first."
    for verb, *answers in (("remove", "yes", "yes"), ("set", "made-up-other-private-key", "", "yes", "yes")):
        crew.level.write_text(f"{path}={file}\n{key}=made-up-private-key\n")  # `set` asks for the account too
        assert says in at_a_terminal(verb, *answers, words=(key,))[1]


@pytest.mark.parametrize("other, works", [(NEW_KEY, True), ("lin-made-up-refused", False)])
def test_the_other_key_of_a_pair_is_tested_before_this_one_is_let_go(crew, remove, fake, other, works):  # noqa: F811
    crew.needs["writer"] = [decl("PAIRED_KEY", "mcp/paired"), decl("PAIRED_FILE", "mcp/paired")]
    crew.level.write_text(f"PAIRED_KEY=made-up-paired-key-0001\nPAIRED_FILE={other}\n")
    crew.started("writer")
    out, shown = remove("yes", "yes", words=("PAIRED_KEY",))[1:]
    assert "  Instead    writer gets nothing, and has PAIRED_FILE in its place\n" in shown
    assert "  Test       PAIRED_FILE, which is in its place, " + ("works: " if works else "the provider refuses it: ") in shown
    assert [seen.headers["authorization"] for seen in fake.seen] == [other]
    assert _line(out, "writer") == "  writer was restarted and runs without PAIRED_KEY, and has PAIRED_FILE in its place."
    assert (CAN_GO in out) == works and ("the one that applies instead is not known to work" in out) == (not works)


def test_a_key_that_two_services_use_is_only_in_the_place_that_the_other_one_fills(crew, remove):  # noqa: F811
    crew.needs["writer"] = [decl("PAIRED_KEY", "mcp/paired"), decl("PAIRED_FILE", "mcp/paired"), decl("PAIRED_KEY", "mcp/linear")]
    crew.level.write_text(f"PAIRED_KEY={OLD_KEY}\nPAIRED_FILE={NEW_KEY}\nREGIONAL_KEY={OLD_KEY}\nREGIONAL_PLACE=us\n")
    crew.started("writer")
    assert ("  Instead    writer gets nothing, and has PAIRED_FILE in its place for paired, so linear stops working for it\n"
            in remove("", words=("PAIRED_KEY",))[2])
    crew.needs["writer"] = [decl("REGIONAL_KEY", "mcp/regional"), decl("REGIONAL_PLACE", "mcp/regional", secret=False),
                            decl("REGIONAL_PLACE", "mcp/linear", secret=False)]
    assert ("  Instead    writer gets nothing, which regional can do without, so linear stops working for it\n"
            in remove("", words=("REGIONAL_PLACE",))[2])


@pytest.mark.parametrize("folder_has_one", [True, False])
def test_a_telegram_bot_falls_back_to_its_channels_folder(crew, remove, fake, folder_has_one):  # noqa: F811
    path = _telegram_writer(crew, fake)
    if not folder_has_one:
        path.unlink()
    crew.level.write_text("WRITER_TG=made-up-own-token\n")
    crew.started("writer")
    out, shown = remove("yes", "yes", words=("WRITER_TG",))[1:]
    assert "  Instead    writer gets " + (
        f"the key of the Telegram channel of writer: {path}\n  Test       works: " if folder_has_one else
        "nothing, so Telegram stops working for it\n") in shown
    assert _line(out, "writer") == "  writer was restarted and runs without WRITER_TG" + (
        ", so its Telegram channel reads the key in its own folder." if folder_has_one else ".")
    assert CAN_GO in out


def test_the_same_token_in_the_channels_folder_is_not_let_go(crew, remove, fake):  # noqa: F811
    path = _telegram_writer(crew, fake)
    crew.level.write_text("WRITER_TG=made-up-old-token\n")
    crew.started("writer")
    out, shown = remove("yes", words=("WRITER_TG",))[1:]
    assert "Restart" not in shown and "  writer runs with the key of the Telegram channel of writer.\n" in out
    assert out.splitlines()[-1] == "Keep the old WRITER_TG valid at its provider: the one that applies instead looks like the same key."
    assert path.read_text() == "TELEGRAM_BOT_TOKEN=made-up-old-token\n"


def test_a_place_that_cannot_be_read_is_not_called_nothing(crew, own, remove):  # noqa: F811
    crew.level.write_text(f"true; {KEY}={OLD_KEY}\n")
    shown = remove("", words=WRITERS)[2]
    assert f"  Instead    what writer gets is not known: a line in {crew.level} may set {KEY} in a form" in shown
    crew.level.write_text(f"OTHER='{OLD_KEY}'\n{KEY}=$OTHER\n")
    out, shown = remove("yes", "yes", words=WRITERS)[1:]
    assert f"writer gets the key of the team: {crew.level}. Whether that is a value is not known: {KEY} names" in shown
    assert "is not known to work" in out and CAN_GO not in out


STOPS = "OTHER=your(token)\n"  # bash reads nothing below it, and zsh reads on


def _stops(path) -> str:
    return f"line 1 of {path} stops a bot's shell from reading the lines below it, if that is bash. It gets "


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("teams", [OLD_KEY, ""])
def test_what_a_bot_gets_is_not_known_where_its_shell_may_stop(crew, own, remove, fake, shell, teams):  # noqa: F811
    """Below that line is the team's key, or an empty line. The computer has one that is refused, which bash gets to."""
    crew.shell, host = shell, crew.home / ".env"
    crew.level.write_text(f"{STOPS}{KEY}={teams}\n")
    host.write_text(key_line(KEY, "lin-made-up-refused") + "\n")
    out, shown = remove("yes", "yes", words=WRITERS)[1:]
    assert (f"  Instead    what writer gets is not known: {_stops(crew.level)}what {host} has then, and "
            f"{f'what {crew.level} has' if teams else 'nothing'} otherwise\n") in shown
    assert "  Test " not in shown and fake.seen == []  # no answer that may be about another key than the bot's
    has = crew.variables[crew.process[FLEET, "writer"]][KEY]
    assert has == ("lin-made-up-refused" if shell == "bash" else teams)
    assert _line(out, "writer").startswith("  writer was restarted and runs with" + ("" if has else "out"))
    assert "the one that applies instead is not known to work" in out and CAN_GO not in out


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("own_value, computers", [(NEW_KEY, False), ("", False), (NEW_KEY, True)])
def test_a_line_of_its_own_that_a_bots_shell_may_not_reach_keeps_nothing(  # noqa: F811
        crew, own, remove, shell, own_value, computers):  # noqa: F811
    """With bash, ``writer`` has the team's key now. Without that one, start-bot.sh gives it its own again, unless the
    computer has one too."""
    crew.shell, host = shell, crew.home / ".env"
    own.write_text(f"{STOPS}{KEY}={own_value}\n")
    if computers:
        host.write_text(key_line(KEY, "lin-made-up-refused") + "\n")
    crew.started("writer")
    out, shown = remove("yes", "yes")[1:]
    assert "  Needed by  tester and writer, for linear\n" in shown and "Unchanged" not in shown and "No key " not in shown
    assert (f"what writer gets is not known: {_stops(own)}what {host} has then, and what {own} has otherwise\n" if computers else
            f"writer gets the key of writer itself: {own}\n" if own_value else
            f"tester gets nothing, so linear stops working for it\n             writer gets nothing (the line for it in {own} "
            "is empty), so linear stops working for it\n") in shown
    assert (CAN_GO in out) == (not computers)
    assert not any("it gets this one" in text for name, text in crew.told if name == "tester")  # which gets none
    if own_value and not computers:
        assert f"  writer {'was restarted and ' if shell == 'bash' else ''}runs with the key of writer itself.\n" in out


def test_a_plain_telegram_bot_needs_the_token_that_its_plugin_reads(crew, remove, fake):  # noqa: F811
    """No line of fleet.yaml names that variable."""
    fake.on("GET", r"/tg/bot.+/getMe", 200, {"ok": True, "result": {"username": "writer"}})
    crew.fleet.bots["writer"], crew.needs["writer"] = bot("writer", telegram=True, handle="writer"), []
    token, own = "TELEGRAM_BOT_TOKEN", crew.paths.bot_runtime("writer") / ".env"
    for path, words in ((own, (token, "--bot", "writer")), (crew.level, (token,))):
        path.write_text(f"{token}=made-up-own-token\n")
        crew.started("writer")
        out, shown = remove("yes", "yes", words=words)[1:]
        assert "  Needed by  writer, for Telegram\n" in shown
        assert "  Instead    writer gets nothing, so Telegram stops working for it\n" in shown
        assert "  Restart    writer keeps the old key until it restarts, which is offered next\n" in shown
        assert _line(out, "writer") == f"  writer was restarted and runs without {token}." and CAN_GO in out


def test_a_telegram_bot_whose_own_name_has_no_token_gets_the_plugins(crew, remove, fake):  # noqa: F811
    """start-bot.sh leaves the plugin's variable as the levels give it, which may be another bot's token, and the channel's
    folder is read after that."""
    _telegram_writer(crew, fake)
    crew.level.write_text("WRITER_TG=made-up-own-token\nTELEGRAM_BOT_TOKEN=made-up-teams-token\n")
    crew.started("writer")
    out, shown = remove("yes", "yes", words=("WRITER_TG",))[1:]
    assert (f"  Instead    what writer gets is not known: TELEGRAM_BOT_TOKEN in {crew.level} takes its place, and whose token "
            "that is was not looked at\n") in shown and "  Test " not in shown and fake.seen == []
    assert _line(out, "writer") == "  writer was restarted and runs without WRITER_TG."
    assert "the one that applies instead is not known to work" in out and CAN_GO not in out
    # Then that one is what it needs, and the folder's is next.
    out, shown = remove("yes", "yes", words=("TELEGRAM_BOT_TOKEN",))[1:]
    assert "  Needed by  writer, for Telegram\n" in shown and "writer gets the key of the Telegram channel of writer: " in shown
    assert "  Test       WRITER_TG, which is tested with it, works: " in shown


def test_the_plugins_leftover_token_goes_without_a_word_on_a_bots_own(crew, remove, fake):  # noqa: F811
    """start-bot.sh gives a channel its bot's own token by that name too, which so is not the one that goes."""
    path = _telegram_writer(crew, fake)
    path.unlink()
    crew.level.write_text("WRITER_TG=made-up-own-token\nTELEGRAM_BOT_TOKEN=made-up-leftover\n")
    for name in crew.needs:
        crew.started(name)
    out, shown = remove("yes", "yes", words=("TELEGRAM_BOT_TOKEN",))[1:]
    assert "  Unchanged  writer gets its own token by this name too, from WRITER_TG\n" in shown
    assert "writer keeps the old key" not in shown and crew.restarts == ["lead", "tester"]
    assert "WRITER_TG" not in out and "writer" not in out and CAN_GO in out
    # Where its own one is the same, it is the old one, and a restart gives it that again.
    crew.level.write_text("WRITER_TG=made-up-leftover\nTELEGRAM_BOT_TOKEN=made-up-leftover\n")
    for name in crew.needs:
        crew.started(name)
    out = remove("yes", "", words=("TELEGRAM_BOT_TOKEN",))[1]
    assert f"  - {crew.level} has it, in line 1, so replace or delete it there first." in out and CAN_GO not in out


def test_a_token_that_nothing_declares_may_be_the_one_that_a_channel_runs_with(crew, remove, fake):  # noqa: F811
    """What its folder gave it at its start is in no session, and in no file any more."""
    token = "12345678:made-up-telegram-token"
    path = _telegram_writer(crew, fake)
    path.write_text(f"TELEGRAM_BOT_TOKEN={token}\n")
    crew.level.write_text("A=1\n")
    for name in crew.needs:
        crew.started(name)
    path.unlink()
    crew.level.write_text(f"RETIRED_TG={token}\n")
    out = remove("yes", words=("RETIRED_TG",))[1]
    assert out.splitlines()[-1] == (
        "Keep the old RETIRED_TG valid at its provider: what writer's Telegram channel runs with is not in its session, and it read "
        "its token when it started, so restart it: claudlobby --fleet crew bot restart writer.")


def test_another_teams_telegram_bot_that_gets_the_shared_token_is_named(crew, at_a_terminal, fake):  # noqa: F811
    """It has a name of its own for it that has no value, so start-bot.sh leaves it the one that every channel reads."""
    _telegram_writer(crew, fake).unlink()
    _in_the_installations_own_folder(crew)
    (crew.root / ".env").write_text("TELEGRAM_BOT_TOKEN=made-up-shared-token\n")
    crew.another_team("dan", telegram=True, handle="dan", token_env="DAN_TG")
    crew.needs["dan"] = Declared([decl("DAN_TG", "telegram/dan")])
    for name in ("lead", "tester", "writer"):
        crew.started(name)
    crew.started("dan", team="others")
    out, shown = at_a_terminal("remove", "yes", "yes", words=("TELEGRAM_BOT_TOKEN",))[1:]
    assert ("  Also       dan of others, for Telegram: every team of this installation reads this file, so they lose it there too, "
            "and no restart is offered for them here\n") in shown
    assert "dan of others runs with it, as TELEGRAM_BOT_TOKEN, until it restarts" in out and CAN_GO not in out


@pytest.mark.parametrize("lines, can_go", [((f"{KEY}=lin\\-made-up-one",), True),
                                           ((f"{KEY}=lin\\-made-up-one", f"{KEY}=lin\\-made-up-two"), False)])
def test_a_bot_settles_one_line_that_only_a_shell_reads_and_not_two(crew, remove, lines, can_go):  # noqa: F811
    """It was seen with what the last one gives, and nothing tells what the other one gave."""
    crew.shell = SHELLS[0]
    crew.level.write_text("\n".join(lines) + "\n")
    for name in crew.needs:
        crew.started(name)
    out = remove("yes", "yes")[1]
    assert (CAN_GO in out) == can_go and (f"what it was cannot be told from {crew.level}" in out) == (not can_go)


@pytest.mark.parametrize("shell", SHELLS)
def test_a_key_that_works_for_one_bot_says_nothing_of_what_another_one_gets(crew, own, remove, shell):  # noqa: F811
    """The computer's key works for ``tester``, and ``writer`` may get its own instead, which nobody asked about."""
    crew.shell = shell
    (crew.home / ".env").write_text(key_line(KEY, NEW_KEY) + "\n")
    own.write_text(f"{STOPS}{KEY}=lin-made-up-refused\n")
    for name in crew.needs:
        crew.started(name)
    out, shown = remove("yes", "yes")[1:]
    assert "  Test       works: " in shown and "what writer gets is not known: " in shown
    assert "the one that applies instead is not known to work" in out and CAN_GO not in out


def test_the_other_key_of_a_pair_is_read_again_too(crew, remove):  # noqa: F811
    crew.needs["writer"] = [decl("PAIRED_KEY", "mcp/paired"), decl("PAIRED_FILE", "mcp/paired")]
    crew.level.write_text(f"PAIRED_KEY=made-up-paired-key-0001\nPAIRED_FILE={NEW_KEY}\n")
    for name in crew.needs:
        crew.started(name)

    def meanwhile() -> str:
        crew.level.write_text("PAIRED_FILE=lin-made-up-refused\n")
        return "yes"

    out = remove("yes", meanwhile, words=("PAIRED_KEY",))[1]
    assert "what the bots get instead has changed since it was tested" in out and CAN_GO not in out


def test_the_json_has_what_the_bots_get_as_it_was_read_last(crew, own, remove):  # noqa: F811
    def meanwhile() -> str:
        crew.level.write_text("A=1\n")
        return "yes"

    out = json.loads(remove("yes", meanwhile, words=WRITERS, as_json=True)[1])
    assert [(one["bot"], one["set"]) for one in out["data"]["keys"][0]["instead"]] == [("writer", False)]


def test_what_a_service_can_do_without_does_not_stop_it(crew, remove, fake):  # noqa: F811
    crew.needs["writer"] = [decl("REGIONAL_KEY", "mcp/regional"), decl("REGIONAL_PLACE", "mcp/regional", secret=False)]
    crew.level.write_text(f"REGIONAL_KEY={OLD_KEY}\nREGIONAL_PLACE=us\n")
    crew.started("writer")
    out, shown = remove("yes", "yes", words=("REGIONAL_PLACE",))[1:]
    assert ("  Instead    writer gets nothing, which regional can do without\n"
            f"  Test       REGIONAL_KEY, which is tested with it, works: HTTP 200 from {fake.base[7:]}\n") in shown
    assert [seen.headers["region"] for seen in fake.seen] == ["eu"] and "Message" not in shown
    assert out.endswith("  writer was restarted and runs without REGIONAL_PLACE.\n") and crew.told == []


@pytest.mark.parametrize("line, shown_as", [(f"{KEY} = lin-made-up-with-spaces", "set"), (f"{KEY}= # to fill in", None)])
def test_a_line_that_gives_a_shell_nothing_is_not_called_a_way_to_get_the_key(crew, remove, line, shown_as):  # noqa: F811
    crew.level.write_text(f"{line}\n")
    out, shown = remove(*(["yes", "yes"] if shown_as else []))[1:]
    if shown_as:
        assert f"  Removes    {KEY}, set\n" in shown and "get nothing, so linear stops working for them\n" in shown
        assert crew.level.read_text() == "" and "not known: a line" not in shown
    else:
        assert "is empty already, so there is nothing to remove." in out and _untouched(crew, (crew.level, f"{line}\n".encode()))


# --- a name that no bot uses --------------------------------------------------


def test_a_key_that_nothing_declares_any_more_can_go(crew, remove, fake):  # noqa: F811
    """Its connector may be gone, and `set` would refuse the name."""
    line = key_line("RETIRED_KEY", NEW_KEY) + "\n"
    crew.level.write_text(BEFORE + line)
    crew.started("lead")
    status, out, shown = remove("yes", "", words=("RETIRED_KEY",))
    assert status == 0 and crew.level.read_text() == BEFORE and fake.seen == []
    assert "  Needed by  not known: no bot of crew declares it, but something else may read it\n" in shown
    assert "  Instead    lead, tester and writer get nothing\n" in shown
    assert "  Restart    lead keeps the old key until it restarts, which is offered next\n" in shown
    # What a bot runs with is in use, whatever reads it there.
    assert out.splitlines()[-1] == "Keep the old RETIRED_KEY valid at its provider: lead runs with it."
    crew.level.write_text(BEFORE + line)
    out = remove("yes", "yes", words=("RETIRED_KEY",))[1]
    assert crew.restarts == ["lead"] and CAN_GO in out
    crew.level.write_text(BEFORE + line)
    crew.down("tester")
    assert ("tester is not running, so what it gets has not been seen: `claudlobby --fleet crew connector keys list` "
            "says that once it runs.") in remove("yes", words=("RETIRED_KEY",))[1]


@pytest.mark.parametrize("name", ["RETIRED_ACCOUNT_ID", "SENTRY_URL", "TZ", "MONKEY_NAME"])
def test_what_no_bot_declares_and_is_not_named_like_a_key_is_no_key(crew, remove, name):  # noqa: F811
    """So nothing is said of deleting it at a provider."""
    crew.level.write_text(f"{name}=made-up-value-0042\n")
    out = remove("yes", words=(name,))[1]
    assert out.startswith(f"{name} is removed for {FLEET}, from {crew.level}.\n") and "provider" not in out


@pytest.mark.parametrize("text, elsewhere", [
    ("RETIRED_KEY=made-up-retired-key\n. /made-up/secrets.env\n", ""), ("RETIRED_KEY=made-up-retired-key\n", "true; RETIRED_KEY=x\n"),
    ("RETIRED_KEY=made-up-retired-key\n", "RETIRED_KEY=made-up-of-the-computer\n")])
def test_a_key_that_nothing_declares_is_not_let_go_for_one_that_is_not_known(crew, remove, text, elsewhere):  # noqa: F811
    """Another file may give it, or the computer does and nothing can test that one."""
    crew.level.write_text(text)
    (crew.home / ".env").write_text(elsewhere)
    out, shown = remove("yes", "", words=("RETIRED_KEY",))[1:]
    assert ("lead, tester and writer get the key of this computer: " if "computer" in elsewhere else
            "what lead, tester and writer get is not known: ") in shown
    assert "the one that applies instead is not known to work" in out and CAN_GO not in out


@pytest.mark.parametrize("wins", [None, "fleet.yaml", "a stopped shell"])
def test_a_key_that_nothing_declares_goes_from_the_one_bot_that_has_it(crew, own, remove, wins):  # noqa: F811
    """What reads it there is not known, so the bot counts as one that uses it."""
    own.write_text(key_line("RETIRED_KEY", NEW_KEY) + "\n")
    if wins == "fleet.yaml":
        crew.fleet.bots["writer"].env["RETIRED_KEY"] = "made-up-in-fleet-yaml"
    (crew.home / ".env").write_text("RETIRED_KEY=made-up-of-the-computer\n")
    if wins == "a stopped shell":
        crew.level.write_text(f"{STOPS}RETIRED_KEY=made-up-of-the-team\n")
    crew.started("writer", **({"RETIRED_KEY": "made-up-in-fleet-yaml"} if wins == "fleet.yaml" else {}))
    out, shown = remove("yes", *([] if wins == "fleet.yaml" else [""]), words=("RETIRED_KEY", "--bot", "writer"))[1:]
    assert "  Needed by  not known: writer does not declare it, but something else may read it\n" in shown
    if wins == "fleet.yaml":
        assert "  Unchanged  writer keeps a value of its own, in the env: of writer in" in shown and "Instead" not in shown
        assert "Restart" not in shown and CAN_GO in out
    else:
        assert ("  Instead    writer gets the key of this computer: " if wins is None else
                "  Instead    what writer gets is not known: line 1 of ") in shown
        assert "  Restart    writer keeps the old key until it restarts" in shown and "  - writer runs with it." in out


def test_where_a_whole_teams_shell_may_stop_that_is_said_of_an_undeclared_key_too(crew, own, remove):  # noqa: F811
    _in_the_installations_own_folder(crew)
    (crew.home / ".env").write_text("RETIRED_KEY=made-up-of-the-computer\n")
    (crew.root / ".env").write_text("RETIRED_KEY=made-up-retired-key\n")
    assert "  Instead    lead, tester and writer get the key of this computer: " in remove("", words=("RETIRED_KEY",))[2]
    (crew.root / ".env").write_text(f"{STOPS}RETIRED_KEY=made-up-retired-key\n")
    assert "  Instead    lead, tester and writer get the key of this computer: " in remove("", words=("RETIRED_KEY",))[2]


@pytest.mark.parametrize("words", [("AKIA0MADEUPKEY00",), (KEY, NEW_KEY), (f"{KEY}={NEW_KEY}",), (NEW_KEY,),
                                   (KEY, "--bot", "writer", NEW_KEY)])
@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("verb", ["set", "remove"])
def test_a_value_on_the_command_line_is_refused_and_not_repeated(crew, at_a_terminal, verb, words, as_json):  # noqa: F811
    status, out, shown = at_a_terminal(verb, words=words, as_json=as_json)
    assert status in (2, 3) and _untouched(crew, (crew.level, BEFORE.encode())) and ASKED not in shown
    assert not any(word.removeprefix(KEY).strip("=") in out + shown for word in words if word not in (KEY, "--bot", "writer"))
    assert KEY not in words or "create another one at its provider and save that" in out


@pytest.mark.parametrize("words, said", [(("--fleet", "crew"), True), (("--fleet=crew",), True), (("--bots", "x"), False),
                                         (("--dry-run",), False), (("-----BEGIN PRIVATE KEY-----",), False)])
def test_an_option_after_the_name_is_told_where_it_goes(crew, remove, words, said):  # noqa: F811
    status, out, _shown = remove(words=(KEY, *words))
    assert status == 2 and "only --bot and --json after it; nothing was changed" in out and _untouched(crew)
    assert ("`--fleet` goes before `connector`" in out) == said and "If a key was in what you just typed" in out
    assert not any(word in out for word in words if word != "--fleet")


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"])
def test_what_claude_signs_in_with_is_left_to_a_person(crew, remove, name):  # noqa: F811
    crew.needs["writer"].append(decl(name, "mcp/linear"))
    crew.level.write_text(before := f"{name}=made-up-sign-in\n")
    status, out, _shown = remove(words=(name,))
    assert status == 4 and "connector keys list" in out and f"delete its line in {crew.level} yourself" in out
    assert _untouched(crew, (crew.level, before.encode()))


# --- who still has it ---------------------------------------------------------


@pytest.mark.parametrize("which, why", [
    ("another team's", "dan of others runs with it, as THIRD"), ("not running", "tester is not running, so what it gets"),
    ("not seen", "what tester runs with could not be seen"), ("a file", "has it, in line 1, so replace or delete it there")])
def test_the_old_key_is_let_go_only_when_no_bot_of_the_computer_has_it(crew, remove, which, why):  # noqa: F811
    if which == "another team's":
        crew.another_team("dan")
        crew.started("dan", team="others", THIRD=OLD_KEY)
    elif which == "not running":
        crew.down("tester")
    elif which == "a file":
        (crew.home / ".env").write_text(f"SECOND={OLD_KEY}\n")
    if which == "not seen":
        crew.unseen("tester")
    out, shown = remove("yes", "writer" if which == "not seen" else "yes")[1:]
    assert why in out.splitlines()[-1] and out.count(f"Keep the old {KEY} valid") == 1 and CAN_GO not in out
    if which == "not running":
        assert "  Stopped    tester reads the change when started\n" in shown and crew.restarts == ["lead", "writer"]


@pytest.mark.parametrize("name", [KEY, "RETIRED_KEY"])
def test_nothing_is_let_go_when_no_bot_could_be_looked_at(crew, remove, monkeypatch, name):  # noqa: F811
    """There may be another team, whose bots then are not known. A key that none of this team's declares is no other case."""
    crew.level.write_text(key_line(name, OLD_KEY) + "\n")
    monkeypatch.setattr(connector_changes, "_sessions", lambda *_a: ((), {}))
    out = remove("yes", "", words=(name,))[1]
    assert "whether a bot of another team runs with it is not known: no running bot could be looked at." in out
    assert CAN_GO not in out


def test_the_look_that_was_cut_off_says_nothing_of_the_file_before(crew, remove, monkeypatch):  # noqa: F811
    look, looks = connector_changes.KeyChanges.look, []

    def interrupted(changes):
        if changes.is_done:
            looks.append(changes)
            raise KeyboardInterrupt
        look(changes)

    monkeypatch.setattr(connector_changes.KeyChanges, "look", interrupted)
    status, out, _shown = remove("yes")
    assert status == 0 and looks and f"{crew.level} has it" not in out and CAN_GO not in out
    assert "what tester runs with could not be seen" in out and "no running bot could be looked at" in out


@pytest.mark.parametrize("asked, now", [
    *((asked, now) for asked in ("the removal", "the restart") for now in ("gone", "another one", "not to be read")),
    ("the restart", "back in its own file")])
def test_the_old_key_stays_when_what_was_tested_is_not_there_any_more(crew, own, remove, monkeypatch, asked, now):  # noqa: F811
    """The team's key, which was tested before the yes, is another one or gone when the bot starts, by itself or not."""
    def meanwhile() -> str:
        if now == "not to be read":
            monkeypatch.setattr(key_removal, "read_for", _unavailable)
        elif now == "back in its own file":
            own.write_text(LINE)
        else:
            crew.level.write_text("A=1\n" if now == "gone" else key_line(KEY, "lin-made-up-refused") + "\n")
        crew.started("writer")
        return "yes"

    out = remove(*((meanwhile, "yes") if asked == "the removal" else ("yes", meanwhile)), words=WRITERS)[1]
    why = "could not be read again (ResolverUnavailable)" if now == "not to be read" else "has changed since it was tested"
    assert f"what the bots get instead {why}." in out and CAN_GO not in out
    if now in ("gone", "another one"):
        assert _line(out, "writer").endswith("runs without LINEAR_API_KEY." if now == "gone" else "runs with the key of the team.")


def test_the_token_that_a_channel_reads_instead_is_read_again_too(crew, remove, fake):  # noqa: F811
    path = _telegram_writer(crew, fake)
    crew.level.write_text("WRITER_TG=made-up-own-token\n")
    crew.started("writer")

    def meanwhile() -> str:
        path.write_text("TELEGRAM_BOT_TOKEN=made-up-another-token\n")
        return "yes"

    out = remove("yes", meanwhile, words=("WRITER_TG",))[1]
    assert "what the bots get instead has changed since it was tested" in out and CAN_GO not in out


def test_a_stopping_bot_is_not_offered_a_restart(crew, remove):  # noqa: F811
    crew.stop("tester")
    out, shown = remove("yes", "yes")[1:]
    assert "  Stopping   tester reads the change at the next start after the stop\n" in shown and crew.restarts == ["lead", "writer"]
    assert "tester runs with the old key, and is stopping. It reads no key at its next start." in out


def test_a_bot_that_is_left_alone_is_not_offered_a_restart(crew, remove):  # noqa: F811
    note = leave_alone.leave(crew.paths.bot_runtime("tester"), by="operator", reason="a look", seconds=3600)
    out, shown = remove("yes", "yes")[1:]
    assert ("  Left alone tester is left alone for now and reads the change at its next restart after that\n" in shown
            and crew.restarts == ["lead", "writer"])
    assert f"tester runs with the old key, and is left alone until {note.end}. It reads no key at its next restart" in out


def test_a_bot_that_gets_it_from_another_file_after_its_restart_is_named(crew, remove):  # noqa: F811
    conf = crew.paths.bot_runtime("writer") / "bot.conf"
    conf.write_text(f"export {KEY}='{OLD_KEY}'\n")
    crew.started("writer")
    out = remove("yes", "yes")[1]
    assert "writer was restarted and runs with the old key, so something in the files it starts from still gives it that." in out
    assert f"- {conf} has it, in line 1," in out and CAN_GO not in out


# --- the write, and after it --------------------------------------------------


@pytest.mark.parametrize("how", ["disk full", "Ctrl-C", "a new line meanwhile"])
def test_a_removal_that_is_cut_off_leaves_the_file_whole(crew, remove, monkeypatch, how):  # noqa: F811
    replace, before = os.replace, crew.level.read_bytes()

    def cut_off(source, target):
        if str(target) != str(crew.level):
            return replace(source, target)
        raise OSError(28, "No space left on device") if how == "disk full" else KeyboardInterrupt

    def answer():
        nonlocal before
        if how == "a new line meanwhile":
            before = before.replace(OLD_KEY.encode(), NEW_KEY.encode())
            crew.level.write_bytes(before)
        else:
            monkeypatch.setattr(os, "replace", cut_off)
        return "yes"

    status, out, shown = remove(answer)
    assert status == {"disk full": 6, "Ctrl-C": 4, "a new line meanwhile": 4}[how] and "Removed." not in shown
    assert {"disk full": "was not removed (No space left", "Ctrl-C": "nothing was changed",
            "a new line meanwhile": "changed after you were asked; nothing was removed"}[how] in out
    assert _untouched(crew, (crew.level, before)) and not list(crew.level.parent.glob(".env.tmp*"))


def test_ctrl_c_just_after_the_file_was_replaced_does_not_say_nothing_changed(crew, remove, monkeypatch):  # noqa: F811
    from claudlobby import dotenv

    take_out = dotenv.remove_key

    def interrupted_after(*args, **kwargs):
        done = take_out(*args, **kwargs)
        if not kwargs.get("check_only"):
            raise KeyboardInterrupt
        return done

    monkeypatch.setattr(dotenv, "remove_key", interrupted_after)
    status, out, _shown = remove("yes", "")
    assert status == 0 and out.startswith(f"{KEY} is removed for crew") and _events(crew, "key_changed")


def test_a_bot_that_paused_for_a_refused_key_is_not_told_to_go_on_without_one(crew, own, remove):  # noqa: F811
    _problem(crew, bots=("tester",))
    remove("yes", "")
    assert [text for name, text in crew.told if name == "tester"] and not any(
        "Take up the work" in text for name, text in crew.told if name == "tester")
    assert {name for name, _text in crew.told} == {"key_problem_opened", "key_problem_recovered", "tester"}
    # One that gets a working key instead goes on with that, from its next start.
    _problem(crew, bots=("writer",))
    crew.level.write_text(BEFORE)
    remove("yes", "", words=WRITERS)
    told = [text for name, text in crew.told if name == "writer" and "Take up the work" in text]
    assert len(told) == 1 and told[0].endswith("before another one was removed, it gets this one when it next starts.")


def test_a_bot_that_gets_a_working_key_of_its_own_goes_on_while_the_others_wait(crew, at_a_terminal):  # noqa: F811
    crew.level.write_text(key_line(KEY, "lin-made-up-refused") + "\n")
    _problem(crew)
    at_a_terminal("set", NEW_KEY, "yes", "", words=WRITERS)
    assert [name for name, _text in crew.told] == ["key_problem_reminded", "writer"]
    assert "no longer for writer: " in crew.told[0][1] and "Bots: tester. " in crew.told[0][1]
    assert "Take up the work you paused for it." in crew.told[1][1] and "still does not work, but you have another" in crew.told[1][1]
    assert _events(crew, "key_problem_reminded")[0][1]["bots"] == ["tester"]


def test_a_bot_that_gets_a_key_with_an_open_problem_is_told_to_pause(crew, own, remove):  # noqa: F811
    """``tester`` was told when it was opened, and ``writer`` had a working key until now."""
    crew.level.write_text(key_line(KEY, "lin-made-up-refused") + "\n")
    _problem(crew, bots=("tester",))
    remove("yes", "", words=WRITERS)
    assert [(name, "Pause the work" in text) for name, text in crew.told] == [("key_problem_reminded", False), ("writer", True)]
    assert "now for writer too" in crew.told[0][1] and "Bots: tester, writer." in crew.told[0][1]
    assert _events(crew, "key_problem_reminded")[0][1]["bots"] == ["tester", "writer"]


def test_a_bot_with_neither_key_of_a_pair_is_not_told_to_go_on(crew, remove, fake):  # noqa: F811
    path, key = "SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY"
    crew.needs["writer"] = [decl(path, "mcp/snowflake"), decl(key, "mcp/snowflake")]
    for name in (path, key):
        crew.level.write_text(f"{name}=/made-up/refused\n")
        crew.started("writer")
        _problem(crew, key=name, bots=("writer",))
        remove("yes", "", words=(name,))
        assert not any("Take up the work" in text for _name, text in crew.told)
        assert any(name == "writer" and "Pause the work" in text for name, text in crew.told)
        crew.told.clear()


# --- who may do it, and what leaves the terminal ------------------------------


@pytest.mark.parametrize("terminal", [True, False])
def test_a_bot_is_refused_with_or_without_a_terminal(crew, remove, monkeypatch, capsys, terminal):  # noqa: F811
    from claudlobby.__main__ import main

    monkeypatch.setattr("claudlobby.commands.operator_context.require_operator_context", require_operator_context)
    monkeypatch.setenv("BOT_ID", "writer")
    if terminal:
        status, out, shown = remove()
        assert KEY not in shown
    else:
        status = main(["--root", str(crew.root), "--fleet", FLEET, "connector", "keys", "remove", KEY])
        out = capsys.readouterr().err
    assert status == 4 and "generated bot context" in out and _untouched(crew, (crew.level, BEFORE.encode()))


def test_without_a_terminal_nothing_is_removed(crew, capsys):  # noqa: F811
    from claudlobby.__main__ import main

    assert main(["--root", str(crew.root), "--fleet", FLEET, "connector", "keys", "remove", KEY]) == 2
    assert "terminal" in capsys.readouterr().err and _untouched(crew, (crew.level, BEFORE.encode()))


@pytest.mark.parametrize("script, code", [
    ([(YES_OR_NO, "")], 0), ([(YES_OR_NO, b"\x03")], 0), ([(YES_OR_NO, signal.SIGHUP)], 128 + signal.SIGHUP),
    ([(YES_OR_NO, "yes"), ("leave them running: ", "")], 0)])
def test_a_yes_at_a_real_terminal_and_nothing_else_removes_it(tmp_path, crew, fake, script, code):  # noqa: F811
    status, shown = _in_a_terminal(tmp_path, fake.base, KEY, script, shell=":", verb="remove")
    assert "the terminal is as it was" in shown and status == code, shown
    assert crew.level.read_bytes() == BEFORE.replace(*((LINE, "") if script[0][1] == "yes" else ("", ""))).encode()


def test_a_yes_typed_before_the_question_removes_nothing(tmp_path, crew, fake):  # noqa: F811
    """As when a person types on while the provider is asked about the computer's key."""
    (crew.home / ".env").write_text(key_line(KEY, NEW_KEY) + "\n")
    terminal = _typed_while_asked(fake, "yes\nyes\n")
    status, shown = _in_a_terminal(tmp_path, fake.base, KEY, [(YES_OR_NO, "")], terminal, verb="remove")
    assert status == 0 and "Nothing was changed." in shown and crew.level.read_bytes() == BEFORE.encode(), shown


def test_a_window_closed_after_the_yes_loses_neither_record(tmp_path, crew, fake):  # noqa: F811
    _status, shown = _in_a_terminal(tmp_path, fake.base, KEY, [(YES_OR_NO, "yes"), ("Removed.", None)], verb="remove")
    assert "Removed." in shown and crew.level.read_bytes() == BEFORE.replace(LINE, "").encode()
    assert _events(crew, "key_changed")[0][1]["action"] == "removed" and _events(crew, "key_problem_opened")


def test_only_the_terminal_shows_the_last_four_characters(crew, own, remove):  # noqa: F811
    status, out, shown = remove("yes", "yes", words=WRITERS, as_json=True)
    data = json.loads(out)["data"]
    (its,) = data["keys"]
    assert status == 0 and NEW_KEY[-4:] in shown and not any(end in out for end in (NEW_KEY[-4:], OLD_KEY[-4:]))
    assert NEW_KEY not in shown and OLD_KEY not in shown and not tells_length(shown, NEW_KEY)
    assert (data["level"], data["bot"], data["file"]) == ("bot", "writer", str(own))
    assert {name: its[name] for name in ("key", "removed", "keep_the_old_one", "instead")} == {
        "key": KEY, "removed": True, "keep_the_old_one": [], "instead": [
            {"bot": "writer", "level": "fleet", "set": True, "problem": None, "in_its_place": None}]}
    assert [(row["bot"], row["reads"], row["runs_with"]) for row in its["bots"]] == [("writer", "fleet", "new")]
    own.write_text(f"{KEY}=short-7q9z\n")
    assert f"  Removes    {KEY}, set\n" in remove("", words=WRITERS)[2]


def test_a_part_that_fails_says_no_part_of_a_value(crew, own):  # noqa: F811
    own.write_text(f"{KEY}='{NEW_KEY}\nB=2\n")
    with pytest.raises(CommandFailure) as refused:
        begin_remove(root=crew.root, fleet=FLEET, name=KEY, bot="writer")
    (change,) = begin_remove(root=crew.root, fleet=FLEET, name=KEY).keys
    assert NEW_KEY[:12] not in f"{refused.value.error}" and OLD_KEY not in repr(change)
