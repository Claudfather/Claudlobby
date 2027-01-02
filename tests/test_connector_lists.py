"""One list ``connectors:`` in place of ``mcp:`` and ``integrations:``, and a ``github`` line for each bot in it, in the text of
the file itself (#2156, #3402)."""

import random
from pathlib import Path
from textwrap import dedent, indent

import pytest

from claudlobby import connector_lists
from claudlobby.config import load_fleet_snapshot
from claudlobby.connector_lists import CannotRewrite, rewritten, with_logins
from claudlobby.github_login import APP, COMPUTER, Logins, named

#: The services that have a server here. `gmail`, `style` and a fleet's own guides have none.
SERVED = {"posthog", "gws", "linear", "notion", "github"}


def _file(body):
    return "fleet:\n  name: acme\n" + indent(dedent(body).strip("\n") + "\n", "  ")


def _new(text):
    result = rewritten(text.encode(), SERVED.__contains__)
    return None if result is None else result.decode()


@pytest.mark.parametrize(("before", "after"), [
    pytest.param("""
        defaults:
          mcp:   # the servers
            - posthog
            - gws: {instances: [personal]}   # mine
          skills: [a]
        bots:
          lead:
            integrations:
              - linear     # the guide
              - gmail
              - posthog
        """, """
        defaults:
          connectors:   # the servers
            - posthog
            - gws: {instances: [personal]}   # mine
          skills: [a]
        bots:
          lead:
            connectors:
              - linear: {server: false}     # the guide
              - gmail
              - posthog
        """, id="one list each"),
    pytest.param("""
        bots:
          lead:
            mcp:
              - posthog
              - gws:
                  instances:
                    - personal  # p
            # The guides
            integrations:   # guides alone
              - linear
              - posthog
              - gws   # again
            role: x
        """, """
        bots:
          lead:
            connectors:
              - posthog
              - gws:
                  instances:
                    - personal  # p
            # The guides
              # guides alone
              - linear: {server: false}
              # again
            role: x
        """, id="two that follow each other stay where they are"),
    pytest.param("""
        bots:
          lead:
            integrations:
            - linear   # l
            role: x

            # The servers
            mcp:
                - posthog
                - gws:
                    instances: [a]
            voice: y
        """, """
        bots:
          lead:
            connectors:
            - linear: {server: false}   # l
            # The servers
            - posthog
            - gws:
                instances: [a]
            role: x

            voice: y
        """, id="two apart come together, with the comment above"),
    pytest.param("""
        defaults:
          mcp: [posthog, {gws: {instances: [a]}}]   # s
          integrations: [linear, posthog, gmail]    # g
        bots:
          a: {mcp: [posthog], role: x, integrations: [notion]}
          b: {role: b, integrations: []}
        """, """
        defaults:
          connectors: [posthog, {gws: {instances: [a]}}, {linear: {server: false}}, gmail]   # s
          # g
        bots:
          a: {connectors: [posthog, {notion: {server: false}}], role: x}
          b: {role: b, connectors: []}
        """, id="in brackets"),
    pytest.param("""
        defaults:
          mcp: [posthog, github]
          integrations:
            - linear
            - posthog
        """, """
        defaults:
          connectors:
            - linear: {server: false}
            - posthog
            - github
        """, id="the list with a line each stays"),
    pytest.param("""
        defaults:
          mcp: []   # none yet
          integrations: []
        bots:
          a:
            mcp:
            integrations:
              - linear
          b:
            mcp:
              - posthog
              -
        """, """
        defaults:
          connectors: []   # none yet
        bots:
          a:
            connectors:
              - linear: {server: false}
          b:
            connectors:
              - posthog
        """, id="empty ones"),
    pytest.param("""
        bots:
          a:
            integrations: linear
        """, """
        bots:
          a:
            connectors: [{linear: {server: false}}]
        """, id="a word in place of a list"),
    pytest.param("""
        defaults:
          connectors: [linear, notion: {server: false}]
        bots:
          a:
            integrations: [linear, notion]
        """, """
        defaults:
          connectors: [linear, notion: {server: false}]
        bots:
          a:
            connectors: [linear, {notion: {server: false}}]
        """, id="the team has the one list already"),
])
def test_the_lists_become_one_in_their_own_text(before, after):
    text = _new(_file(before))
    assert text == _file(after)
    assert _new(text) is None


@pytest.mark.parametrize("body", ["defaults: {role: x}\nbots:\n  a: {role: x}", "defaults:\n  connectors: [posthog]",
                                  "more: &all\n  a: {role: x}\nbots:\n  <<: *all"])
def test_a_file_without_the_two_lists_is_left_alone(body):
    assert _new(_file(body)) is None


@pytest.mark.parametrize(("body", "why"), [
    ("bots:\n  a:\n    mcp:\n      - gws: {instances: [a]}\n        notion:", "line 6 has an entry that `connectors:`"),
    ("bots:\n  a:\n    mcp:\n      - gws: {instances: a}", "line 6 has an entry"),
    ("bots:\n  a:\n    mcp: {posthog: null}", "line 5 has an entry"),
    ("bots:\n  a:\n    integrations: [linear, # why\n      null]", "line 5 has a comment inside a list in brackets"),
    ("defaults: &all\n  mcp: [posthog]\nbots:\n  a:\n    <<: *all", "`a:` takes a list from another place of the file"),
    ("bots:\n  a:\n    mcp: &list\n      - posthog\n  b:\n    integrations: *list", "in a place that two bots share"),
])
def test_a_text_that_cannot_be_rewritten_says_where(body, why):
    with pytest.raises(CannotRewrite, match=why):
        _new(_file(body))


@pytest.mark.parametrize(("said", "wrong"), [("posthog", "gws"), ("role: x", "role: y"), ("# s", "")])
def test_a_result_that_is_not_the_same_is_never_used(monkeypatch, said, wrong):
    body = "bots:\n  a:\n    mcp: [posthog]   # s\n    role: x"
    assert _new(_file(body)) == _file(body.replace("mcp", "connectors"))
    applied = connector_lists._Edits.applied
    monkeypatch.setattr(connector_lists._Edits, "applied", lambda self, *part: applied(self, *part).replace(said, wrong))
    with pytest.raises(CannotRewrite, match="in a way that an update can't change in place"):
        _new(_file(body))
    with pytest.raises(CannotRewrite, match="in a way that an update can't change in place"):
        with_logins(_file(body.replace("mcp", "connectors")).encode(), {"a": {"login": "computer"}})


#: The lines of these two bots, wherever they stand.
LINES = {"ada": {"login": "computer", "guide": False}, "bo": {"login": {"key": "GH_TOKEN"}}}
ADAS, BOS = "github: {login: computer, guide: false}", "github: {login: {key: GH_TOKEN}}"


@pytest.mark.parametrize(("before", "after"), [
    pytest.param("""
        bots:
          ada:
            expertise: [x]   # why

          # The second one
          bo:
            mission: |
              A line.

            tools:
              - t
          cy: {role: x}
        """, f"""
        bots:
          ada:
            expertise: [x]   # why
            connectors:
              - {ADAS}

          # The second one
          bo:
            mission: |
              A line.

            tools:
              - t
            connectors:
              - {BOS}
          cy: {{role: x}}
        """, id="a bot without a list"),
    pytest.param("""
        bots:
          ada:
            connectors:
            - posthog   # numbers
            # - gws
            role: x
          bo:
            role: x
            connectors:
              - github:
                  server: false  # reads
              - linear
              - github   # again
        """, f"""
        bots:
          ada:
            connectors:
            - posthog   # numbers
            - {ADAS}
            # - gws
            role: x
          bo:
            role: x
            connectors:
              - {BOS}  # reads
              - linear
              # again
        """, id="a list with a line each"),
    pytest.param("""
        bots:
          ada: {role: x, connectors: []}
          bo: {connectors: [posthog, {github: {server: false}}, linear], role: x}   # b
        """, f"""
        bots:
          ada: {{role: x, connectors: [{{{ADAS}}}]}}
          bo: {{connectors: [posthog, {{{BOS}}}, linear], role: x}}   # b
        """, id="in brackets"),
    pytest.param("""
        bots:
          ada: {role: x}
          bo:
            connectors:
            role: x
        """, f"""
        bots:
          ada: {{role: x, connectors: [{{{ADAS}}}]}}
          bo:
            connectors: [{{{BOS}}}]
            role: x
        """, id="nothing in it yet"),
])
def test_each_bot_gets_its_line_in_the_files_own_text(before, after):
    for ending in ("\n", "\r\n"):
        text = _file(before).replace("\n", ending).encode()
        assert with_logins(text, LINES).decode() == _file(after).replace("\n", ending)
    assert with_logins(_file(after).encode(), LINES).decode() == _file(after)


@pytest.mark.parametrize(("body", "why"), [
    ("bots:\n  ada: &all\n    connectors: [posthog]\n  bo:\n    <<: *all", "`bo:` takes a list from another place of the file"),
    ("bots:\n  ada:\n    connectors: &list [posthog]\n  bo:\n    connectors: *list", "in a place that two bots share"),
    ("bots:\n  ada:\n    connectors:\n      - github:  # reads\n          server: false\n  bo: {role: x}", "its bots are written"),
    ("bots:\n  ada: {role: x}", "its bots are written in a way"),
    ("bots:\n  ada: {role: x}\n  bo:", "its bots are written in a way"),
])
def test_lines_that_cannot_all_be_written_are_not_written(body, why):
    with pytest.raises(CannotRewrite, match=why):
        with_logins(_file(body).encode(), LINES)


def _entries(chance, key):
    names = SERVED if key == "mcp" else SERVED | {"gmail", "own/notes", "own/"}
    for name in chance.sample(sorted(names), chance.randint(1, 4)):
        plain = key != "mcp" or chance.random() < .7
        yield name if plain else name + chance.choice([": {instances: [a, b]}", ":\n    instances:\n      - a"])


def _list(chance, key, pad):
    """One of the two lists as a person may have written it."""
    said = chance.choice(["", f"  # why {key}"])
    if chance.random() < .2:
        return f"{pad}{key}:{chance.choice(['', ' []'])}{said}\n"
    entries = list(_entries(chance, key))
    if chance.random() < .3:
        one_line = (f"{{{entry}}}" if ":" in entry else entry for entry in entries if "\n" not in entry)
        return f"{pad}{key}: [{', '.join(one_line)}]{said}\n"
    out, inner = f"{pad}{key}:{said}\n", pad + " " * chance.choice([0, 2, 4])
    for entry in entries:
        out += chance.choice(["", "", f"{inner}# of the next\n", "\n"])
        out += indent(f"- {entry}", inner) + chance.choice(["", "  # note"]) + "\n"
    return out


def _holder(chance, pad):
    parts = [_list(chance, key, pad) for key in ("mcp", "integrations") if chance.random() < .8]
    parts += [f"{pad}skills: [x]\n", f"{pad}env:\n{pad}  A: 'x # y'\n", chance.choice(["", "\n", f"{pad}# alone\n"])]
    chance.shuffle(parts)
    return "".join(parts)


def _gets(content):
    """What each bot has: its servers with their accounts, and its guides."""
    team, _ = load_fleet_snapshot(Path("/data/fleet.yaml"), content, None)
    return {name: ({(one.name, *one.instances) for one in bot.connectors if one.server and one.name in SERVED},
                   {one.name for one in bot.connectors}) for name, bot in team.bots.items()}


def test_each_bot_keeps_its_servers_and_guides_however_the_lists_are_written():
    for seed in range(150):
        chance = random.Random(seed)
        text = "fleet:\n  name: acme\n  manager: lead\n  defaults:\n" + _holder(chance, "    ") + "  bots:\n"
        for name in ("lead", "ada"):
            text += f"    {name}:\n      expertise: [x]\n" + _holder(chance, "      ")
        text = text.rstrip("\n") if seed % 3 == 0 else text.replace("\n", "\r\n") if seed % 7 == 0 else text
        new = rewritten(text.encode(), SERVED.__contains__)
        assert new is None or _gets(new) == _gets(text.encode()), f"seed {seed}\n{text}\n{new.decode()}"
        assert new is None or "\r\n" not in text or new.count(b"\n") == new.count(b"\r\n"), f"seed {seed}"
        # And with a login for each bot, that and nothing else is new.
        old, new = new or text.encode(), with_logins(new or text.encode(), {"lead": {"login": "app"}, "ada": LINES["ada"]})
        team, _ = load_fleet_snapshot(Path("/data/fleet.yaml"), new, None)
        assert {name: named(bot) for name, bot in team.bots.items()} == {"lead": Logins(APP), "ada": Logins(COMPUTER)}
        assert _without_github(new) == _without_github(old), f"seed {seed}\n{old.decode()}\n{new.decode()}"
        assert old.count(b"#") == new.count(b"#") and new.count(b"\r\n") in (0, new.count(b"\n")), f"seed {seed}"


def _without_github(content):
    return {name: ({one for one in servers if one[0] != "github"}, guides - {"github"})
            for name, (servers, guides) in _gets(content).items()}
