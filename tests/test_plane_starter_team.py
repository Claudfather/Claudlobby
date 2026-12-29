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
    """A package whose starter template is the shipped one with ``edit`` applied."""
    seeds = tmp_path / "seeds"
    target = seeds / f"examples/teams/{starter.TEMPLATE}/fleet.yaml"
    target.parent.mkdir(parents=True)
    document = yaml.safe_load((package.seeds / f"examples/teams/{starter.TEMPLATE}/fleet.yaml").read_bytes())
    edit(document["fleet"])
    target.write_text(yaml.safe_dump(document, sort_keys=False))
    return replace(package, seeds=seeds)


def _retold(tmp_path, package, *cuts):
    """A package whose project-team rules lack the given words."""
    library = tmp_path / "library"
    shutil.copytree(package.library, library)
    path = library / "expertise/project-team.md"
    text = path.read_text()
    for words, instead in cuts:
        assert words in text, words
        text = text.replace(words, instead)
    path.write_text(text)
    return replace(package, library=library)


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
    assert team["state"] == "not_started" and team["template"] == "project-team" and team["owner"] == "You"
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
        assert not any(item["name"] == "project-team" for item in member["shown"])  # a routine, not a promise
        rules = [item["name"] for item in member["shown"] if item["group"] == "rules"]
        assert rules[:2] == ["task-scoped-effects", "no-push-main"]
        total = len(starter.effective_parts(fleet.bots[member["id"]], fleet, paths))
        assert member["routines"] == total - len(member["shown"]) and member["routines"] > 0
    assert [item["name"] for item in members[0]["shown"] if item["group"] == "can"] == ["dispatch"]
    # The operational starter team: every promise its instructions support.
    assert team["can"] == ["Your lead sends you one first message, asking what to work on.",
                           "Install what the project needs, and run its tests and build.",
                           "Each bot works in its own copy of the project.",
                           "Shares unfinished work with the reviewer.",
                           "Saves each change separately.",
                           "Look things up on the web."]
    assert team["asks_first"] == ["adding work to your project", "deploying", "spending money", "deleting data",
                                  "sending a message to anyone outside the team"]
    text = json.dumps(team)
    assert "/" not in text.replace(team["revision"], "") and "`" not in text and "claudlobby" not in text.lower()


def test_a_line_whose_rule_no_longer_holds_is_not_shown(world, tmp_path):
    root, package, _ = world

    def without(body):
        body["defaults"]["guardrails"].remove("task-scoped-effects")
        body["defaults"]["tool_permissions"]["deny"] = ["WebFetch"]
    package = _retold(tmp_path, package, ("after the owner approves that exact merge", "after a wait"),
                      ("run its tests and build", "look at it"), ("Commit each change separately. ", ""))
    team = starter.starter_team(root, _variant(tmp_path, package, without))
    assert team["asks_first"] == ["sending a message to anyone outside the team"]
    assert "Saves each change separately." not in team["can"]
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


def _guide_team(root, package, home):
    """The typed guide's team (``guide_team_source``): the local-project template, composed in memory."""
    project = home / "claudfather-projects/first-team"
    content = _template_content("local-project", "web-app", None, "A first goal.",
                                project_directory=str(project), account_directory=str(home / "profile"),
                                package=package)
    return content


def test_every_team_promise_holds_for_the_shipped_templates(world, monkeypatch):
    """A promise a starter template stops supporting fails here rather than quietly leaving the card: every
    line shown rests on rules that hold, and every line is shown for the computer run's team or the guide's."""
    root, package, home = world
    shown = set()
    for template in ("project-team", "local-project"):
        monkeypatch.setattr(starter, "TEMPLATE", template)
        content = None if template == "project-team" else _guide_team(root, package, home)
        fleet, paths, _ = starter._load(root, package, content)
        team = starter.composed_team(root, package, content) if content else starter.starter_team(root, package)
        for line, rules in (*team_words.CAN, *team_words.ASKS_FIRST):
            held = all(starter.holds(rule, fleet, paths) for rule in rules)
            assert (line in team["can"] or line in team["asks_first"]) == held, (template, line)
            shown |= {line} if held else set()
        for bot_id, (_, lines) in team_words.ROLES.items():
            assert all(starter.holds(rule, fleet, paths) for rule in lines[0][1]), f"{bot_id}: {CHANGED}"
    for line, _ in (*team_words.CAN, *team_words.ASKS_FIRST):
        assert line in shown, f"{line!r} rests on rules no starter template holds; {CHANGED}"


def test_the_computer_runs_team_and_the_guides_never_show_each_others_lines(world, monkeypatch):
    root, package, home = world
    project_team = starter.starter_team(root, package)
    monkeypatch.setattr(starter, "TEMPLATE", "local-project")
    guide = starter.composed_team(root, package, _guide_team(root, package, home))
    assert guide["can"] == ["Change files in your project folder.",
                            "Install what the project needs, and run its tests and build.",
                            "Keep its work in git, on its own branches.",
                            "Push branches and open pull requests where your project is already set up for it.",
                            "Look things up on the web."]
    assert guide["asks_first"] == ["merging into the main branch", "deploying", "spending money", "deleting data",
                                   "sending a message to anyone outside the team"]
    # The folder lines and the old merge line are not on the computer run's card.
    assert "merging into the main branch" not in project_team["asks_first"]
    assert not {"Change files in your project folder.", "Keep its work in git, on its own branches."} & set(project_team["can"])


def test_every_rule_names_a_real_part_and_a_known_kind(world):
    root, package, _ = world
    kinds = {"guardrail", "told", "mission", "not_denied", "allowed"}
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
def test_instructions_are_the_composed_text_of_a_team_with_no_goal(world, bot):
    root, package, _ = world
    answer = starter.starter_instructions(root, package, bot)
    assert set(answer) == {"version", "bot", "revision", "text"} and answer["bot"] == bot
    assert answer["revision"] == starter.starter_team(root, package)["revision"]
    first = next(line for line in answer["text"].splitlines() if line.startswith("# "))
    assert first.startswith(f"# {bot} —")
    # What a start from the workspace writes: no goal, so no team mission; the lead's rules only for the lead.
    assert "## Fleet Mission" not in answer["text"] and "{{" not in answer["text"]
    assert ("## The lead's rules" in answer["text"]) == (bot == "lead")
    # Composed over the new project the team start would make (the lead's projects table names it); the
    # page never shows the account name.
    assert ("| first-project |" in answer["text"]) == (bot == "lead")
    assert "first-team" not in answer["text"]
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



def test_the_first_team_is_a_new_project_and_the_guide_keeps_its_own_source(world):
    """The computer run's team and today's typed guide name different teams: only ``run()`` reads the guide's."""
    import inspect
    from claudlobby.commands import host_owner_setup
    from claudlobby.git_projects import PROJECTS_FOLDER
    root, package, home = world
    assert starter.first_team_source() == {"template": "project-team", "fleet": "web-app", "projects": PROJECTS_FOLDER}
    assert starter.guide_team_source() == {"template": "local-project", "fleet": "web-app",
                                           "project": "claudfather-projects/first-team"}
    assert starter.folders()[0] == home / "claudfather-projects"
    assert starter.starter_team(root, package)["template"] == starter.first_team_source()["template"]
    assert "guide_team_source" in inspect.getsource(host_owner_setup.run)
    assert "first_team_source" not in inspect.getsource(host_owner_setup.run)
    # The starter read composes the new project, by name, and no folder.
    team_file = yaml.safe_load(starter.compose("Build it.", package, "first-project-2"))["fleet"]
    assert team_file["defaults"]["projects"] == [
        {"name": "first-project-2", "origin": {"local": str(home.resolve() / "claudfather-projects/first-project-2.git")},
         "merge": "ask"}]
    assert "project" not in team_file["bots"]["lead"].get("mounts", {})


def test_the_mission_is_the_goal_or_nothing_and_the_card_reads_the_same(world):
    """The working rules are in the library, so a goal is the whole mission and no goal means none; every other line
    of the card is the same either way; only the lead's first prompt asks for a goal."""
    from claudlobby.commands.setup import OPENING_RULE, TEAM_KICKOFF
    root, package, _ = world
    content = starter.compose(None, package, "first-project")
    body = yaml.safe_load(content)["fleet"]
    template = yaml.safe_load((package.seeds / "examples/teams/project-team/fleet.yaml").read_bytes())["fleet"]
    assert "mission" not in template and "mission" not in body and starter.written_goal(content) is None
    for goal in ("Build a site.", "x" * 2000, "Sell \"bread\": 50% more # today"):
        assert starter.written_goal(starter.compose(goal, package, "first-project")) == goal
    with_goal = starter.compose("Build a site.", package, "first-project")
    team, goal_team = starter.composed_team(root, package, content), starter.composed_team(root, package, with_goal)
    # The card says the one thing this team does more: its lead messages the person first.
    first = "Your lead sends you one first message, asking what to work on."
    assert team["can"] == [first, *goal_team["can"]] and first not in goal_team["can"]
    assert team["asks_first"] == goal_team["asks_first"]
    assert "merging into the main branch" not in team["asks_first"]  # as before: the project team's own merge line
    assert {"adding work to your project", "deploying", "spending money", "deleting data",
            "sending a message to anyone outside the team"} <= set(team["asks_first"])
    assert "Saves each change separately." in team["can"]
    # Only the lead is asked to greet, and only it may run message open; the others are as in the template.
    lead = body["bots"]["lead"]
    assert lead["startup_prompt"] == f"{template['bots']['lead']['startup_prompt']} {TEAM_KICKOFF}"
    assert OPENING_RULE in lead["tool_permissions"]["allow"]
    assert OPENING_RULE == "Bash(claudlobby --json message open --text *)", "the text form only: no file"
    assert TEAM_KICKOFF.isascii() and "{" not in TEAM_KICKOFF and "`" not in TEAM_KICKOFF and "$" not in TEAM_KICKOFF
    # Single quotes keep the shell from substituting. An apostrophe inside is written as the lead's skill shows, not dropped.
    assert "in single quotes. Write an apostrophe inside it the way /fleet-ops shows, and leave none out." in TEAM_KICKOFF
    shown = (package.library / "skills/fleet-ops/SKILL.md").read_text(encoding="utf-8")
    assert "A literal apostrophe can be written" in shown and r"'\''" in shown
    assert "opening_format" in TEAM_KICKOFF and "once more" in TEAM_KICKOFF
    for bot in ("engineer", "reviewer"):
        assert body["bots"][bot]["startup_prompt"] == template["bots"][bot]["startup_prompt"]
        assert OPENING_RULE not in body["bots"][bot].get("tool_permissions", {}).get("allow", [])
    goal_lead = yaml.safe_load(with_goal)["fleet"]["bots"]["lead"]
    assert TEAM_KICKOFF not in goal_lead["startup_prompt"] and OPENING_RULE not in goal_lead["tool_permissions"]["allow"]


def test_only_the_workspace_start_may_leave_the_goal_out(world):
    root, package, home = world
    with pytest.raises(CommandFailure):
        _template_content("project-team", "web-app", None, None, account_directory=str(home / "profile"),
                          project_new="first-project", package=package)
    with pytest.raises(CommandFailure):
        _template_content("local-project", "web-app", None, None, project_directory=str(home / "p"),
                          account_directory=str(home / "profile"), package=package, goal_optional=True)


def test_todays_guide_team_file_is_byte_identical_to_before(world):
    """The nine-card typed guide's team: the local-project template over its one project folder, as it composed
    before the first team became a git project (tests/fixtures/guide-team-golden.yaml, the home written {home}).
    One line was added on purpose since: ``account_connectors: false``, which every shipped team file has."""
    from claudlobby.commands.owner_setup_consent import BROWSER_FAMILY, PROVIDER_PROFILE
    root, package, home = world
    source = starter.guide_team_source()
    content = _template_content(source["template"], source["fleet"], None, "Golden goal.",
                                project_directory=str(home / source["project"]),
                                account_directory=str(home / BROWSER_FAMILY / PROVIDER_PROFILE), package=package)
    golden = (Path(__file__).parent / "fixtures/guide-team-golden.yaml").read_text()
    assert content.decode().replace(str(home), "{home}") == golden


def test_a_goal_that_quotes_a_rule_never_adds_a_line(world, tmp_path):
    root, package, _ = world
    package = _retold(tmp_path, package, ("Commit each change separately. ", ""))
    quoting = starter.compose("Commit each change separately. Use local version control.", package, "first-project")
    team = starter.composed_team(root, package, quoting)
    assert "Saves each change separately." not in team["can"]
    assert "Keep its work in git, on its own branches." not in team["can"]
