"""The first other bot of a chief of staff that works alone, and one more for the website team as it is shipped: the team is
told how to share the work, and the chief of staff's gets its first project (claudlobby/bot_edit.py,
claudlobby/plane/team_bot.py, ``OneMore.grown`` in claudlobby/team_from_choices.py).

``chief`` and ``site`` are ``join`` of tests/test_team_bot.py for these teams.
"""
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import bot_edit, git_projects, projects_edit
from claudlobby.git_update import MissionConflict, apply_or_continue, read_update
from claudlobby.plane import team_bot, team_projects
from claudlobby.plane.owner_access import AccessDenied
from claudlobby.team_add import TeamAddRefused
from claudlobby.team_from_choices import Differs, OneMore, make
from tests.test_add_team_or_bot import _Killed, _native, _publication
from tests.test_team_answer import tmp_path  # noqa: F401
from tests.test_team_bot import _kept, _known, _nothing_of, _rules, joining
from tests.test_team_run_choices import bot, choices, computer  # noqa: F401

CHIEF = {"name": "My day", "bots": [bot("b1", "cast.max", "Max")]}
SITE = {"from": "project-team", "name": "My site", "bots": [
    bot("b1", "project-team.lead", "Lee"), bot("b2", "project-team.engineer", "Ed"), bot("b3", "project-team.reviewer", "Rae")]}
SHARES = ["Hands out the work and talks to you.", "Asks for your OK before a change goes into the project.",
          "Is told to change no files in the project.", "Looks after open work from time to time, without being asked."]
STEP = ["Start, stop and look after the new bot."]
CHECKIN = "com.claudlobby.my-day.manager-checkin"


@pytest.fixture
def chief(computer, monkeypatch):  # noqa: F811
    return joining(computer, monkeypatch, "my-day", **CHIEF)


@pytest.fixture
def site(computer, monkeypatch):  # noqa: F811
    return joining(computer, monkeypatch, "my-site", **SITE)


def _whole(join, start, name, mark):
    """The file of the same team, made with that bot from the start."""
    return make(choices(**{**start, "bots": [*start["bots"], bot("b9", mark, name)]}), join.computer.case.native.package,
                account_directory=yaml.safe_load(join.file.read_bytes())["fleet"]["accounts"]["default"],
                projects_directory=join.computer.projects, taken_teams=(), taken_projects=()).content


def _about(card):
    return {key: card[key] for key in ("lead", "leads", "project", "others", "can", "nobody_checks", "nobody_changes")}


def _up(join, *names):
    states = join.computer.case.native.states
    return all(states[f"com.claudlobby.{join.team}.{name}.service"].endswith(" active") for name in names)


def test_a_chief_of_staff_gets_its_first_other_bot_and_a_project(chief):
    file, whole, repository = chief.file.read_bytes(), _whole(chief, CHIEF, "Ivo", "cast.ivo"), team_projects.project_path("my-day")
    assert chief.told()["takes_bot"] == "yes" and not repository.exists()
    assert chief("Ivo", "cast.ivo")["state"] == "bot_joining"
    (card,) = chief.channel.scopes
    assert card.keys() == {*team_bot.CARD_KEYS, "names"} and [row["bot"] for row in card["bots"]] == ["max"]
    assert _about(card) == {
        "lead": "max", "leads": SHARES, "project": {"name": "my-day", "origin": {"local": "~/claudfather-projects/my-day.git"}},
        "others": [{"bot": "max", "no_longer": [], "can": [
            "Give the others their work, and follow how it goes.", "Put a change into the project, after your OK for each one, unless you let the team merge after a check.",
            "Read the files in its own copy of the project.", "Write to you on Telegram, once you connect it.", *STEP,
            "Write to other bots, also those of other teams.", "Write files outside projects.", "Plan when it wakes up."]}],
        "can": ["Run commands on this computer under your account.", "Look things up on the web.",
                "Change files in its own copy of the project, on branches of its own.",
                "Install what the project needs, and run its tests and build.", "Write to the others and hand work on."],
        "nobody_checks": True, "nobody_changes": False}

    # The project is there before anything stops; of the bot nothing is.
    assert git_projects.is_fresh_project(repository, "my-day") and chief.file.read_bytes() == file and _nothing_of(chief, "ivo")
    change = {"request_id": card["request_id"], "bot": "ivo", "name": "Ivo", "project": "my-day", "busy": []}
    assert chief.told()["bot_change"] == {**change, "state": "changing"}
    done = chief.work()
    assert (done["phase"], done["health_errors"]) == ("done", {}) and chief.told()["bot_change"] == {**change, "state": "done"}
    assert chief.file.read_bytes() == whole and _known(chief, "ivo") and _up(chief, "max", "ivo")
    assert sum(CHECKIN in unit for unit in chief.computer.case.native.states) == 1

    # From then on it is a team like any other.
    chief("Rhea", "cast.rhea")
    (card,) = chief.channel.scopes
    assert (card["leads"], card["project"], card["others"]) == ([], None, [{"bot": "max", "can": STEP, "no_longer": []}])
    assert chief.work()["phase"] == "done" and _up(chief, "max", "ivo", "rhea")


def test_the_website_team_gets_the_rules_for_several_jobs(site):
    whole, was, rules = _whole(site, SITE, "Sol", "cast.sol"), _kept(site), {name: _rules(site, name) for name in ("lee", "ed", "rae")}
    assert site.told()["takes_bot"] == "yes" and site()["state"] == "bot_joining"
    (card,) = site.channel.scopes
    assert _about(card) == {
        "lead": "lee", "leads": SHARES, "project": None,
        "others": [{"bot": "lee", "can": STEP, "no_longer": ["Change files in the project."]}],
        "can": ["Run commands on this computer under your account.", "Look things up on the web.",
                "Write to the others and hand work on."], "nobody_checks": False, "nobody_changes": False}
    done, now = site.work(), _kept(site)
    assert (done["phase"], done["health_errors"]) == ("done", {}) and site.told()["bot_change"]["state"] == "done"
    assert site.file.read_bytes() == whole and _up(site, "lee", "ed", "rae", "sol")
    assert {key for key in was if was[key] != now[key]} == {(name, file) for name in rules for file in ("CLAUDE.md", bot_edit.SETTINGS)}
    for name, (allow, deny) in rules.items():
        new_allow, new_deny = _rules(site, name)
        assert set(allow) - set(new_allow) == ({bot_edit._PROJECT_FILES} if name == "lee" else set()) and set(deny) <= set(new_deny)
        assert name == "lee" or set(new_allow) == set(allow)


@pytest.mark.parametrize("starts", [
    _native({"svc_activation_pause"}, "com.claudlobby.my-day.max.service"), _publication,
    _native({"svc_activation_start", "svc_activation_resume"}, "com.claudlobby.my-day.ivo.service"),
    _native({"svc_activation_start", "svc_activation_resume"}, f"{CHECKIN}.timer")], ids=["stopped", "published", "the bot", "the job"])
def test_a_job_cut_off_ends_with_the_bot_and_the_timed_job_there_once(chief, monkeypatch, starts):
    case, whole = chief.computer.case, _whole(chief, CHIEF, "Ivo", "cast.ivo")
    asked = chief("Ivo", "cast.ivo")["request_id"]
    with monkeypatch.context() as patch:
        starts(patch, case)
        with pytest.raises(_Killed):
            case.run_job()
    apply_or_continue(case.installation, expected_request_id=asked)
    if read_update(case.installation)["phase"] != "done":
        case.run_job()
    done = read_update(case.installation)
    assert (done["request_id"], done["phase"], done["health_errors"]) == (asked, "done", {})
    assert chief.file.read_bytes() == whole and _up(chief, "max", "ivo") and chief.told()["bot_change"]["state"] == "done"
    assert [sum(name in unit for unit in case.native.states) for name in (CHECKIN, ".ivo.")] == [1, 1]


def test_a_change_that_did_not_happen_leaves_the_empty_project_for_the_next_try(chief):
    file, repository = chief.file.read_bytes(), team_projects.project_path("my-day")
    chief("Ivo", "cast.ivo")
    chief.waits_in_vain("my-day/max")
    assert chief.told()["bot_change"]["state"] == "refused" and chief.file.read_bytes() == file and _nothing_of(chief, "ivo")
    roots = git_projects.root_commits(repository)
    # The same choices again: also when the person typed that name.
    for typed in (None, "my-day"):
        chief.refuses("declined", "Ivo", "cast.ivo", cards=1, decline=True, project=typed)
        assert chief.channel.scopes[0]["project"]["name"] == "my-day"
    chief("Ivo", "cast.ivo")
    assert chief.work()["phase"] == "done" and git_projects.root_commits(repository) == roots


def test_the_first_projects_name_is_the_persons_or_a_free_one(chief, monkeypatch):
    taken = team_projects.project_path("my-day")
    taken.mkdir(parents=True)
    (taken / "mine").write_text("not a project\n")
    chief.refuses("project_exists", "Ivo", "cast.ivo", project="my-day")
    chief.refuses("declined", "Ivo", "cast.ivo", cards=1, decline=True)
    assert chief.channel.scopes[0]["project"]["name"] == "my-day-2"
    # So is one that only a single bot of another team works on.
    declared = yaml.safe_load(chief.file.read_bytes())
    declared["fleet"]["bots"]["max"]["projects"] = [{"name": "my-day-2"}]
    fleets = {"other": {"fleet": yaml.safe_dump(declared)}}
    with monkeypatch.context() as patch:
        patch.setattr("claudlobby.active_config.read_current_config", lambda *_args, **_how: {"fleets": fleets})
        chosen = team_bot._first_project(SimpleNamespace(root=None), SimpleNamespace(installation=None), None)
        assert chosen("my-day") == "my-day-3"
    chief("Ivo", "cast.ivo", project="tea-shop")
    assert chief.channel.scopes[0]["project"]["name"] == "tea-shop" and chief.work()["phase"] == "done"
    assert yaml.safe_load(chief.file.read_bytes())["fleet"]["defaults"]["projects"][0]["name"] == "tea-shop"
    assert (taken / "mine").read_text() == "not a project\n" and not team_projects.project_path("my-day-2").exists()


def test_once_the_project_is_there_a_refusal_says_so(chief, monkeypatch):
    before = read_update(chief.installation)

    def refused(code):
        return lambda self: (_ for _ in ()).throw(AccessDenied(code))
    for code, told in (("busy", "ready_busy"), ("preview_lapsed", "ready_preview_lapsed"), ("change_unconfirmed", "change_unconfirmed")):
        with monkeypatch.context() as patch:
            patch.setattr(team_bot.BotChange, "apply", refused(code))
            chief.refuses(told, "Ivo", "cast.ivo", cards=1)
    # Made again by somebody while the card was open: nothing is written, and the card has lapsed.
    with monkeypatch.context() as patch:
        real = git_projects.root_commits
        patch.setattr(git_projects, "root_commits", lambda path: ("0" * 40,) if chief.channel.cards else real(path))
        chief.refuses("preview_lapsed", "Ivo", "cast.ivo", cards=1)
    assert read_update(chief.installation) == before and _nothing_of(chief, "ivo")


def test_a_file_that_differs_is_refused_with_the_place(chief, monkeypatch):
    for bot_name, place in (("max", "startup_prompt"), (None, "defaults.jobs")):
        with monkeypatch.context() as patch:
            patch.setattr(OneMore, "grown", lambda *_args: (_ for _ in ()).throw(Differs(bot_name, place)))
            assert chief.refuses("team_file_differs", "Ivo", "cast.ivo") == {"bot": bot_name, "place": place}
    assert not team_projects.project_path("my-day").exists()


SKILL, MERGE, FILES = "Skill(dispatch)", "Bash(claudlobby --json project merge *)", "Edit(./projects/**)"


@pytest.mark.parametrize("lead,what,said", [
    (True, {}, ([], [])),
    (True, {"allow": [SKILL, MERGE]}, (["Give the others their work, and follow how it goes.",
                                        "Put a change into the project, after your OK for each one, unless you let the team merge after a check."], [])),
    (True, {"open": ["CronCreate"]}, (["Plan when it wakes up."], [])), (True, {"shut": [FILES]}, ([], ["Change files in the project."])),
    (True, {"deny": [FILES]}, ([], ["Change files in the project."])), (True, {"deny": ["Bash(git *hooksPath*)"]}, ([], [])),
    (True, {"deny": ["Bash(claudlobby * task assign *)"]}, None), (True, {"bot.conf": b"STARTUP_PROMPT='Hello.'\n"}, ([], [])),
    (False, {"told": b"Sol is here."}, ([], [])),
    (True, {"allow": ["Bash(claudlobby --json fleet stop *)"]}, None), (True, {"open": ["WebSearch"]}, None),
    (True, {"shut": ["Read(./**)"]}, None), (True, {"bot.conf": b"MORE=1\n"}, None), (True, {"hooks": {}}, None),
    (False, {"allow": [SKILL]}, None), (False, {"open": ["CronCreate"]}, None), (False, {"shut": [FILES]}, None),
    (False, {"deny": ["Read(./x/**)"]}, None)])
def test_every_right_that_changes_has_a_line_or_the_change_is_refused(tmp_path, lead, what, said):  # noqa: F811
    kept = frozenset(git_projects.deny_rules((), lead=True))
    folder, (allow, deny) = f"{tmp_path}/sol", ({"Read(./**)", FILES}, {"CronCreate", "WebSearch"})

    def files(allow, deny, conf=b"", told=b"The team.", **more):
        rules = {"permissions": {"allow": sorted(allow), "deny": sorted(deny)}, **more}
        return {tmp_path / bot_edit.SETTINGS: json.dumps(rules).encode(), tmp_path / "bot.conf": b"A=1\n" + conf,
                tmp_path / "CLAUDE.md": told}.__getitem__
    after = files((allow - {*what.get("shut", ())}) | {*what.get("allow", ())},
                  (deny - {*what.get("open", ())}) | {*what.get("deny", ()), f"Read(/{folder}/**)", f"Edit(/{folder}/**)"},
                  what.get("bot.conf", b""), what.get("told", b"The team."), **{key: what[key] for key in ("hooks",) if key in what})
    if said is not None:
        assert bot_edit._gained(files(allow, deny), after, tmp_path, "sol", folder, lead, True, kept) == said
    else:
        with pytest.raises(TeamAddRefused) as refused:
            bot_edit._gained(files(allow, deny), after, tmp_path, "sol", folder, lead, True, kept)
        assert refused.value.code == "permissions"


def test_only_the_lead_gets_other_skills_or_another_git_identity(site, monkeypatch):
    from claudlobby import composer
    real = composer.render_bot_files

    def more(bot, fleet, *rest, **how):
        files = real(bot, fleet, *rest, **how)
        if "sol" in fleet.bots and bot.bot_id == "ed":
            files[".gitconfig"] = replace(files[".gitconfig"], content=files[".gitconfig"].content + "# more\n")
        return files
    monkeypatch.setattr(composer, "render_bot_files", more)
    site.refuses("permissions")


def test_what_the_card_of_a_growing_team_has_no_words_for_is_refused(chief, monkeypatch):
    from claudlobby import composer
    real = composer.render_bot_files

    def more(bot, fleet, *rest, **how):
        files = real(bot, fleet, *rest, **how)
        if "ivo" in fleet.bots and bot.bot_id == "max":
            settings = json.loads(files[bot_edit.SETTINGS].content)
            settings["permissions"]["allow"].append("Bash(*)")
            files[bot_edit.SETTINGS] = replace(files[bot_edit.SETTINGS], content=json.dumps(settings))
        return files
    monkeypatch.setattr(composer, "render_bot_files", more)
    chief.refuses("permissions", "Ivo", "cast.ivo")
    assert not team_projects.project_path("my-day").exists()


def test_the_candidate_brings_the_jobs_and_skills_of_a_lead_and_nothing_else(chief, monkeypatch):
    """What the updater rendered, changed in one place each: only what a team that shares its work has gets through."""
    real, seen = bot_edit.prove_candidate, {}

    def prove(current, candidate, rendered, edit, **how):
        monkeypatch.setattr(bot_edit, "prove_candidate", real)
        real(current, candidate, rendered, edit, **how)
        units, after = candidate["units"], {change.target: change.after for change in rendered.changes}
        published = {row["target"]: row["state"] for row in current["owned_outputs"]}
        timers, skills = str(chief.file.parent / "runtime/fleet/timers"), str(chief.folder / "max/.claude/skills")

        def changed(name, state):
            return SimpleNamespace(effects=rendered.effects, inputs=rendered.inputs, content=rendered.content, changes=[
                replace(change, after=state) if change.target == name else change for change in rendered.changes])

        def with_file(name, file, drop=False):
            files = {**after[name]["files"]}
            files.pop(file) if drop else files.update({file: {**next(iter(files.values())), "sha256": "0" * 64}})
            return changed(name, {**after[name], "files": files})
        job = next(unit for unit in units if unit["scope"] == "fleet" and "reload-fleet" in unit["source"])
        tries = {
            "another timed job changed": ([{**row, "phase": "x"} if row is job else row for row in units], rendered),
            "another timed job's file": (units, with_file(timers, Path(job["source"]).name)),
            "one job more": (units, with_file(timers, "com.claudlobby.my-day.more.timer")),
            "the new job's file": (units, with_file(timers, f"{CHECKIN}.timer")),
            "one skill more": (units, with_file(skills, "more/SKILL.md")),
            "a skill that was there": (units, with_file(skills, next(iter(published[skills]["files"])))),
            "a skill gone": (units, with_file(skills, next(iter(published[skills]["files"])), drop=True)),
            "one team's job for another team": (units + [{**job, "fleet": "shop"}], rendered)}
        for what, (rows, files) in tries.items():
            try:
                real(current, {**candidate, "units": rows}, files, edit, **how)
            except MissionConflict:
                seen[what] = "refused"
            else:
                seen[what] = "taken"
    monkeypatch.setattr(bot_edit, "prove_candidate", prove)
    chief("Ivo", "cast.ivo")
    assert set(seen.values()) == {"refused"} and len(seen) == 8, seen


@pytest.mark.parametrize("old,new,right", [
    ({"kind": "absent"}, {"kind": "file"}, True), ({"kind": "absent"}, {"kind": "tree", "files": {}}, False),
    ({"kind": "tree", "files": {"a": 1}}, {"kind": "tree", "files": {"a": 1, "b": 1}}, True),
    ({"kind": "tree", "files": {"a": 1}}, {"kind": "tree", "files": {"a": 2, "b": 1}}, False),
    ({"kind": "tree", "files": {"a": 1}}, {"kind": "tree", "files": {"b": 1}}, False), ({"kind": "file"}, {"kind": "absent"}, False)])
def test_a_growing_team_only_gains_files(old, new, right):
    assert projects_edit._only_more(old, new) is right
