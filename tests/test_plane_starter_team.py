"""The starter team read (plane/starter_team.py) and its plain words (plane/team_words.py).

Pure reads over a test package: no listener, no approval, nothing written.
"""
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import threading
import time

import pytest
import yaml

from claudlobby.commands.setup import _template_config, _template_content
from claudlobby.command_result import CommandFailure
from claudlobby.plane import starter_team as starter, team_words
from tests.package_fixtures import git_package

CHANGED = "the starter template changed; update claudlobby/plane/team_words.py in the same PR"


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    root = tmp_path / "data"
    root.mkdir()
    return root, git_package(root), home


def _variant(tmp_path, package, edit):
    """A package whose local-project template is the shipped one with ``edit`` applied."""
    seeds = tmp_path / "seeds"
    target = seeds / "examples/teams/local-project/fleet.yaml"
    target.parent.mkdir(parents=True)
    document = yaml.safe_load((package.seeds / "examples/teams/local-project/fleet.yaml").read_bytes())
    edit(document["fleet"])
    target.write_text(yaml.safe_dump(document, sort_keys=False))
    return replace(package, seeds=seeds)


def _listing(*folders):
    out = []
    for folder in folders:
        for path in sorted(Path(folder).rglob("*")):
            info = path.lstat()
            out.append((str(path), info.st_size, info.st_mtime_ns, path.is_dir()))
    return out


def test_the_team_is_a_lead_over_two_workers_in_plain_words(world):
    root, package, _ = world
    team = starter.starter_team(root, package)
    assert team["state"] == "not_started" and team["template"] == "local-project" and team["owner"] == "You"
    assert team["revision"].startswith(package.source_revision + ":")
    members = team["members"]
    assert [m["id"] for m in members] == ["lead", "engineer", "reviewer"]
    assert [m["title"] for m in members] == ["Lead", "Engineer", "Reviewer"]
    assert [m["reports_to"] for m in members] == [None, "lead", "lead"]
    assert [m["model"] for m in members] == ["Claude Opus", "Claude Sonnet", "Claude Sonnet"]
    assert members[1]["line"] == "Does the work in your project: changes files, installs what's needed, runs the tests."
    fleet, paths, _ = starter._load(root, package)
    for member in members:
        assert member["line"] and 0 < len(member["shown"]) <= starter.MAX_SHOWN
        # By group, then in the words table's order: the rule about asking first leads its group.
        assert member["shown"] == sorted(member["shown"], key=lambda item: team_words.rank(item["group"], item["name"]))
        assert member["shown"][0] == {"group": "knows", "name": "local-project",
                                      "line": team_words.PARTS[("expertise", "local-project")][0]}
        rules = [item["name"] for item in member["shown"] if item["group"] == "rules"]
        assert rules[:2] == ["task-scoped-effects", "no-push-main"]
        total = len(starter.effective_parts(fleet.bots[member["id"]], fleet, paths))
        assert member["routines"] == total - len(member["shown"]) and member["routines"] > 0
    assert [item["name"] for item in members[0]["shown"] if item["group"] == "can"] == ["dispatch"]
    # The operational starter team: every promise its instructions support.
    assert team["can"] == ["Change files in your project folder.",
                           "Install what the project needs, and run its tests and build.",
                           "Keep its work in git, on its own branches.",
                           "Push branches and open pull requests where your project is already set up for it.",
                           "Look things up on the web."]
    assert team["asks_first"] == ["merging into the main branch", "deploying", "spending money", "deleting data",
                                  "sending a message to anyone outside the team"]
    text = json.dumps(team)
    assert "/" not in text.replace(team["revision"], "") and "`" not in text and "claudlobby" not in text.lower()


def test_a_line_whose_rule_no_longer_holds_is_not_shown(world, tmp_path):
    root, package, _ = world

    def without(body):
        body["mission"] = body["mission"].replace("Nobody pushes to the main branch", "Nobody waits")
        body["mission"] = body["mission"].replace("install the project's dependencies, run its tests and build, ", "")
        body["defaults"]["guardrails"].remove("task-scoped-effects")
        body["defaults"]["tool_permissions"]["deny"] = ["WebFetch"]
    team = starter.starter_team(root, _variant(tmp_path, package, without))
    assert team["asks_first"] == ["sending a message to anyone outside the team"]
    assert "Look things up on the web." not in team["can"]
    assert "Install what the project needs, and run its tests and build." not in team["can"]
    assert team["members"][1]["line"] == "Does the work in your project and reports it to the lead."
    # Each line is shown exactly when every rule it names holds, on the shipped template and on the variant.
    for selected in (package, _variant(tmp_path / "again", package, without)):
        shipped = starter.starter_team(root, selected)
        fleet, paths, _ = starter._load(root, selected)
        for line, rules in (*team_words.CAN, *team_words.ASKS_FIRST):
            shown = line in shipped["can"] or line in shipped["asks_first"]
            assert shown == all(starter.holds(rule, fleet, paths) for rule in rules), line


def test_every_part_the_starter_team_uses_has_a_line(world):
    root, package, _ = world
    fleet, paths, _ = starter._load(root, package)
    for bot in fleet.bots.values():
        for kind, name in starter.effective_parts(bot, fleet, paths):
            assert (kind, name) in team_words.PARTS, f"{bot.bot_id}: {kind}/{name} has no line; {CHANGED}"
        assert bot.bot_id in team_words.ROLES, f"{bot.bot_id} has no role line; {CHANGED}"


def test_every_team_promise_holds_for_the_shipped_template(world):
    """A promise the starter template stops supporting fails here rather than quietly leaving the card."""
    root, package, _ = world
    fleet, paths, _ = starter._load(root, package)
    for line, rules in (*team_words.CAN, *team_words.ASKS_FIRST):
        for rule in rules:
            assert starter.holds(rule, fleet, paths), f"{line!r} rests on {rule}, which no longer holds; {CHANGED}"
    for bot_id, (_, lines) in team_words.ROLES.items():
        assert all(starter.holds(rule, fleet, paths) for rule in lines[0][1]), f"{bot_id}: {CHANGED}"


def test_every_rule_names_a_real_part_and_a_known_kind(world):
    root, package, _ = world
    kinds = {"guardrail", "mission", "not_denied", "allowed"}
    for _, rules in (*team_words.CAN, *team_words.ASKS_FIRST,
                     *[line for _, lines in team_words.ROLES.values() for line in lines]):
        for kind, value in rules:
            assert kind in kinds
            if kind == "guardrail":
                assert (package.library / "guardrails" / f"{value}.md").is_file(), value
    with pytest.raises(ValueError):
        starter.holds(("guess", "x"), *starter._load(root, package)[:2])


def test_the_words_hold_no_code_or_path():
    lines = [line for line, _ in team_words.PARTS.values()]
    lines += [line for line, _ in (*team_words.CAN, *team_words.ASKS_FIRST)]
    lines += [line for title, options in team_words.ROLES.values() for line, _ in options] + list(team_words.ROLES)
    lines += [heading for _, heading in team_words.GROUPS]
    for line in lines:
        assert "/" not in line and "`" not in line and "claudlobby" not in line.lower() and "{" not in line, line
    assert team_words.part("skills", "made-up_part") == ("Made up part", None)
    assert team_words.role("helper") == ("Helper", "A member of your team.")
    assert team_words.model_words("claude-opus-4") == "Claude Opus" and team_words.model_words(None) == "Claude"


@pytest.mark.parametrize("bot", ["lead", "engineer", "reviewer"])
def test_instructions_are_the_composed_text_with_the_goal_marked(world, bot):
    root, package, _ = world
    answer = starter.starter_instructions(root, package, bot)
    assert set(answer) == {"version", "bot", "revision", "text"} and answer["bot"] == bot
    assert answer["revision"] == starter.starter_team(root, package)["revision"]
    first = next(line for line in answer["text"].splitlines() if line.startswith("# "))
    assert first.startswith(f"# {bot} —")
    assert f"Approved goal: {starter.GOAL_PLACEHOLDER}." in answer["text"] and "{{" not in answer["text"]
    # Composed where Launch would put the team: the fixed profile's project folder under this home (the
    # lead's projects table names it), written from ~ so the page never shows the account name.
    assert ("~/claudfather-projects/first-team" in answer["text"]) == (bot == "lead")
    assert str(Path.home()) not in answer["text"]


def test_only_the_home_folder_itself_becomes_a_tilde(monkeypatch, tmp_path):
    home = tmp_path / "chris"
    monkeypatch.setenv("HOME", str(home))
    text = f"{home}/a\n{home}\n({home}) {home}2/b {home}.old {home}-x"
    assert starter._plain_home(text) == f"~/a\n~\n(~) {home}2/b {home}.old {home}-x"
    monkeypatch.setenv("HOME", "/")
    assert starter._plain_home("/a/b") == "/a/b"


def test_the_lead_fits_with_room_to_spare(world):
    root, package, _ = world
    size = len(starter.body_bytes(starter.starter_instructions(root, package, "lead")))
    assert size < starter.INSTRUCTIONS_MAX // 2, size


def test_the_cap_is_measured_on_the_serialized_body(world, monkeypatch):
    from claudlobby import composer
    root, package, _ = world
    # Quotes, backslashes and control characters each grow when serialized.
    heavy = '"\\\x01' * (starter.INSTRUCTIONS_MAX // 4)
    assert len(heavy.encode()) < starter.INSTRUCTIONS_MAX
    monkeypatch.setattr(composer, "compose_claude_md", lambda bot, fleet, paths: heavy)
    answer = starter.starter_instructions(root, package, "lead")
    assert answer == {"version": 1, "bot": "lead", "revision": answer["revision"], "too_long": True}
    monkeypatch.setattr(composer, "compose_claude_md", lambda bot, fleet, paths: "é" * 1000)
    assert starter.starter_instructions(root, package, "lead")["text"] == "é" * 1000


@pytest.mark.parametrize("bot", ["boss", "Lead", "lead ", "", None, "a" * 41])
def test_instructions_refuse_a_bot_that_is_not_a_starter_member(world, bot):
    root, package, _ = world
    with pytest.raises(starter.StarterRefused) as refused:
        starter.starter_instructions(root, package, bot)
    assert refused.value.code == "starter_bot_unknown"


def test_the_reads_write_nothing(world, tmp_path):
    root, package, home = world
    assert not (home / "claudfather-projects").exists() and not (root / "local").exists()
    before = _listing(tmp_path)
    starter.starter_team(root, package)
    for bot in ("lead", "engineer", "reviewer"):
        starter.starter_instructions(root, package, bot)
    assert _listing(tmp_path) == before


def test_one_compose_at_a_time(world, monkeypatch):
    from claudlobby import composer
    root, package, _ = world
    active, most = [0], [0]
    lock = threading.Lock()

    def slow(bot, fleet, paths):
        with lock:
            active[0] += 1; most[0] = max(most[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return "# lead — x"
    monkeypatch.setattr(composer, "compose_claude_md", slow)
    threads = [threading.Thread(target=starter.starter_instructions, args=(root, package, "lead")) for _ in range(3)]
    for thread in threads: thread.start()
    for thread in threads: thread.join()
    assert most[0] == 1


def test_template_content_is_what_template_config_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    project = tmp_path / "project"; project.mkdir()
    account = tmp_path / "account"; account.mkdir()
    assert _template_config("local-project", "web-app", None, "Do it", project_directory=str(project),
                            account_directory=str(account)) == _template_content(
        "local-project", "web-app", None, "Do it", project_directory=str(project), account_directory=str(account))
    assert _template_config("revenue-web-app", "shop", "example-org/shop", "Do it") == _template_content(
        "revenue-web-app", "shop", "example-org/shop", "Do it")


def test_template_content_needs_neither_folder_but_still_checks_the_path(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    absent = tmp_path / "claudfather-projects/first-team"
    content = _template_content("local-project", "web-app", None, "Do it", project_directory=str(absent),
                                account_directory=str(tmp_path / "no-profile"))
    assert str(absent) in content.decode() and not absent.exists()
    with pytest.raises(CommandFailure):
        _template_config("local-project", "web-app", None, "Do it", project_directory=str(absent))
    for bad in ("relative/project", str(tmp_path), str(tmp_path / ".ssh/project"), str(tmp_path / "a/../b")):
        with pytest.raises(CommandFailure):
            _template_content("local-project", "web-app", None, "Do it", project_directory=bad)
