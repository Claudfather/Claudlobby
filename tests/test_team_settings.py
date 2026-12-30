"""Changing a team or a bot from the workspace: the plan, the card and the change (claudlobby/plane/team_settings.py),
the computer run's settings intent (host_owner_setup._settings_run), and what the overview read tells of it.

The computer is tests/test_team_projects.py's ``running``: started by the computer run, with its first team running, the
updater's own stages, the real team file and the real reviewed updater (settings_edit). ``press`` with a text asks for that mission.
"""
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import git_update as updater
from claudlobby import mission_edit, mission_texts, settings_edit
from claudlobby import update_operation as operation
from claudlobby.commands import host_owner_setup as guide
from claudlobby.commands import owner_stdio
from claudlobby.commands.owner_setup_consent import StdioGuideConsent
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.git_update import UpdateError, UpdateStore, read_update
from claudlobby.plane import mission_read, projects_read, team_answer, team_projects, team_running, team_settings
from claudlobby.plane.owner_access import AccessDenied
from claudlobby.stdio_json import wire
from tests.test_team_answer import tmp_path  # noqa: F401
from tests.test_team_projects import Channel
from tests.test_team_projects import _project, running  # noqa: F401

TEXT = "Sell tea to people who like it, and answer them the same day."
ENGINEER = "bot:engineer"


@contextmanager
def native_job(monkeypatch):
    """The updater's job runs here from start to end, its closing included."""
    retained = updater._retained_job

    def job(store):
        jobs, *rest = retained(store)
        jobs.verify_update_job_runner = lambda *_args, **_kwargs: {"native_member": True}
        return jobs, *rest
    with monkeypatch.context() as patch:
        patch.setattr(updater, "_retained_job", job)
        patch.setattr(updater, "_send_notice", lambda *_args: ("carrier_accepted", "1"))
        patch.setattr(updater, "_record_event", lambda *_args: None)
        yield patch


def waits_in_vain(monkeypatch, installation, *busy):
    """The updater's job from start to end, when these bots are at work for the whole wait."""
    with native_job(monkeypatch) as patch:
        patch.setattr(operation, "_wait_for_all", lambda store, adapter, *rest, **how: operation._give_up(
            store, adapter, busy=list(busy), limit_s=1800))
        with pytest.raises(UpdateError, match="still at work"):
            updater._run_native_update(installation)


@pytest.fixture
def press(running, monkeypatch):  # noqa: F811
    """``press(wanted)``: the website's run of one change; the cards it showed are in ``press.channel``."""
    steps = {"engineer": "running"}
    monkeypatch.setattr(team_running, "step", lambda marks, pane, now: steps.get(pane["bot"], "none"))
    monkeypatch.setattr(operation, "bots_that_went_down", lambda *_args: [])  # these bots have no session

    def run(wanted, target="team", *, fleet="web-app", state=None, ssh=None, **channel):
        run.channel = Channel(**channel)
        asked = {"fleet": fleet, "target": target, "set": wanted if isinstance(wanted, dict) else {"mission": wanted}}
        consent = StdioGuideConsent(run.channel)
        if state is not None or ssh is not None:
            return guide._settings_run(running.computer.paths(), running.access, running.case.native.package,
                                      state or "started", asked, consent=consent, ssh=ssh).data
        return guide.run_computer(SimpleNamespace(update_record=None, settings=asked), running.computer.paths(),
                                  running.access, consent=consent, profile=running.computer.profile).data

    def refuses(code, *args, cards=0, **how):
        with pytest.raises(StdioRefused) as refused:
            run(*args, **how)
        assert (refused.value.code, len(run.channel.cards)) == (code, cards)

    run.refuses, run.computer, run.installation = refuses, running, running.case.installation
    run.waits_in_vain = lambda *busy: waits_in_vain(monkeypatch, run.installation, *busy)
    run.file = running.root / "local/web-app/fleet.yaml"
    run.told = lambda: mission_read.missions(running.root, running.case.installation)["web-app"]
    run.fleet = lambda: yaml.safe_load(run.file.read_bytes())["fleet"]
    return run


@pytest.mark.parametrize("target", ["team", ENGINEER])
def test_a_mission_changes_on_one_card(press, target):
    before = press.fleet()
    old = before.get("mission", "") if target == "team" else before["bots"]["engineer"].get("mission", "")
    data = press(TEXT, target)
    (card,) = press.channel.scopes
    assert press.channel.cards == ["change_settings"] and tuple(sorted(card)) == team_settings.CARD_KEYS
    assert press.channel.long and press.channel.expiries == [card["expires_at"]]
    assert (card["fleet"], card["target"], card["changes"]) == (
        "web-app", target, {"mission": {"old": old, "new": TEXT, "more": False}})
    assert sorted((row["fleet"], row["bot"], row["step"]) for row in card["bots"]) == [
        ("web-app", "engineer", "running"), ("web-app", "lead", "none"), ("web-app", "reviewer", "none")]
    record = read_update(press.installation)
    assert data == {"state": "settings_changing", "request_id": card["request_id"]}
    assert record["request_id"] == card["request_id"]
    owner = team_answer._owner(press.computer.access)
    assert record["mission_edit"]["authority"] == "workspace-card:" + hashlib.sha256(json.dumps(
        [owner[0], owner[1], card["request_id"], press.channel.approved], separators=(",", ":")).encode()).hexdigest()

    change = {"request_id": card["request_id"], "target": target, "set": {"mission": TEXT}, "busy": []}
    assert press.told()["settings_change"] == {**change, "state": "changing"}
    press.refuses("busy", "Something else")
    assert press.computer.case.run_job()["phase"] == "done"
    after = press.fleet()
    (after if target == "team" else after["bots"]["engineer"])["mission"] = old
    assert {**after, "mission": after.get("mission") or ""} == {**before, "mission": before.get("mission") or ""}
    assert press.told() == {"mission": TEXT if target == "team" else before.get("mission") or "", "mission_more": False,
                            "takes_bot": "made_another_way", "takes_lead": "made_another_way",
                            "takes_off": "made_another_way",
                            "settings_change": {**change, "state": "done"},
                            "projects_change": None, "bot_change": None, "lead_change": None, "off_change": None,
                            "checkers": ["reviewer"]}
    kept = mission_texts.texts(press.installation, "web-app", target)[0]
    assert (kept["mission"], kept["by"]) == (TEXT, team_settings.BY)
    press.refuses("already_set", f" {TEXT} ", target)


def _published(press):
    """Every file of the team's bots that the updater keeps, by bot and name."""
    from claudlobby.active_config import read_current_config
    folders = press.computer.root / "local/web-app/runtime/bots"
    return {(target.removeprefix(f"{folders}/").split("/", 1)[0], target.split("/", len(folders.parts) + 1)[-1]): row["state"]
            for row in read_current_config(press.computer.root, installation=press.installation)["owned_outputs"]
            for target in [row["target"]] if target.startswith(f"{folders}/") and row["state"]["kind"] != "directory"}


def _changed(before, after):
    assert before.keys() == after.keys()
    return {key for key in before if before[key] != after[key]}


def test_four_things_change_on_one_card_and_what_the_bot_may_do_stays(press):
    before, was = press.fleet(), _published(press)
    old = before["bots"]["engineer"]
    wanted = {"mission": TEXT, "name": "Zo\u00eb", "voice": "deadpan-wit", "model": "haiku"}
    asked = press(wanted, ENGINEER)["request_id"]
    (card,) = press.channel.scopes
    assert card["changes"] == {
        "mission": {"old": old.get("mission", ""), "new": TEXT, "more": False}, "name": {"old": None, "new": "Zo\u00eb"},
        "voice": {"old": None, "new": "deadpan-wit"}, "model": {"old": before["defaults"]["model"], "new": "haiku"}}
    assert press.computer.case.run_job()["phase"] == "done"
    after = press.fleet()
    assert after["bots"]["engineer"] == {**old, "mission": TEXT, "display_name": "Zo\u00eb", "voice": "voices/deadpan-wit.md",
                                         "model": "haiku"}
    after["bots"]["engineer"] = old
    assert after == before
    assert press.told()["settings_change"] == {"request_id": asked, "target": ENGINEER, "set": wanted, "state": "done", "busy": []}
    now = _published(press)
    # Its instructions and its start; the lead's table names each model; everybody is told its new name. What any of them may
    # do is the same.
    assert _changed(was, now) == {("engineer", "bot.conf"), *((bot, "CLAUDE.md") for bot in ("engineer", "lead", "reviewer"))}
    folder = press.computer.root / "local/web-app/runtime/bots/engineer"
    assert "  - `engineer`: Zo\u00eb" in (folder.parent / "reviewer/CLAUDE.md").read_text().split("\n")
    assert "--model haiku" in (folder / "bot.conf").read_text() and TEXT in (folder / "CLAUDE.md").read_text()

    # What is set already is not on the next card, and with nothing left there is none. The card says the given names.
    press({**wanted, "voice": None}, ENGINEER)
    (card,) = press.channel.scopes
    assert card["changes"] == {"voice": {"old": "deadpan-wit", "new": None}}
    assert card["names"] == {"teams": {}, "bots": {"web-app/engineer": "Zo\u00eb"}}
    assert press.computer.case.run_job()["phase"] == "done"
    assert "voice" not in {key for key, value in press.fleet()["bots"]["engineer"].items() if value is not None}
    press.refuses("already_set", {**wanted, "voice": None}, ENGINEER)


def test_a_team_gets_a_name_and_the_next_cards_say_it(press):
    was = _published(press)
    press({"name": "B\u00fcro am Markt"})
    assert "names" not in press.channel.scopes[0]
    assert press.computer.case.run_job()["phase"] == "done"
    assert press.fleet()["display_name"] == "B\u00fcro am Markt"
    assert _changed(was, _published(press)) == {(bot, "CLAUDE.md") for bot in ("engineer", "lead", "reviewer")}
    plan = team_running.plan_running(press.computer.access, press.computer.case.native.package, "web-app", "stop")
    assert plan.card["names"] == {"teams": {"web-app": "B\u00fcro am Markt"}, "bots": {}}
    channel = Channel()
    _project(press.computer, "new_project", "notes", channel)
    assert channel.scopes[0]["names"] == plan.card["names"]


def test_another_model_for_the_lead_reaches_the_skills_that_ask_for_a_light_one(press):
    was = _published(press)
    now_haiku = press.fleet()["bots"]["lead"].get("model") == "haiku"
    press({"model": "opus" if now_haiku else "haiku"}, "bot:lead")
    assert press.computer.case.run_job()["phase"] == "done"
    now = _published(press)
    assert ("lead", ".claude/skills") in now
    assert _changed(was, now) <= {("lead", "CLAUDE.md"), ("lead", ".claude/skills"), ("lead", "bot.conf")}


@pytest.mark.parametrize("code,wanted,target", [
    ("name_text", "x" * 41, ENGINEER), ("name_text", "x" * 61, "team"), ("name_text", "a\u200bb", ENGINEER),
    ("name_text", "Two\nlines", "team"), ("name_text", "@max", ENGINEER), ("name_text", " ", ENGINEER),
    ("name_reads_as_person", "You", ENGINEER), ("name_reads_as_person", "Y0u", ENGINEER),
    ("same_name", "Reviewer", ENGINEER), ("same_name", " LEAD ", ENGINEER), ("no_bot", "Max", "bot:nobody")])
def test_a_name_that_is_refused(press, code, wanted, target):
    before, file = read_update(press.installation), press.file.read_bytes()
    press.refuses(code, {"name": wanted, "mission": TEXT}, target)
    assert (read_update(press.installation), press.file.read_bytes()) == (before, file)


def test_two_teams_on_a_computer_and_two_bots_of_a_team_never_share_a_name():
    team = SimpleNamespace(bots={"ivo": SimpleNamespace(name="ivo", display_name="Max"),
                                 "kay-2": SimpleNamespace(name="kay-2", display_name="Zo\u00eb")})
    fleets = {"shop": {"fleet": "fleet: {name: shop}"}, "web-app": {"fleet": "fleet: {name: web-app, display_name: Tea}"}}

    def free(name, member=None):
        return (settings_edit._team_name(name, {"fleets": fleets}, "shop") if member is None
                else settings_edit.bot_name(name, team, member))
    assert settings_edit.bot_name(" Zoe ", team) == "Zoe"
    with pytest.raises(mission_edit.MissionError):  # a new bot has no name of its own yet that it may keep
        settings_edit.bot_name("Ivo", team)
    assert (free(" Zoe ", "ivo"), free("Ivo", "ivo"), free("Shop"), free("Max")) == ("Zoe", "Ivo", "Shop", "Max")
    for name, member in (("max", "kay-2"), ("IVO", "kay-2"), ("Kay 2", "ivo"), ("zo\u00eb", "ivo"), ("tea", None), ("Web  App", None)):
        with pytest.raises(mission_edit.MissionError) as refused:
            free(name, member)
        assert refused.value.code == "same_name"


@pytest.mark.parametrize("flags", [["--model opus"], ["--model=opus"], ["--verbose", "--model", "opus"]])
def test_a_model_that_would_change_nothing_is_not_offered(flags):
    bot = SimpleNamespace(agent_cli="claude", extra_flags=flags)
    team = SimpleNamespace(bots={"ivo": bot})
    with pytest.raises(mission_edit.MissionError) as refused:
        settings_edit._has_effect(team, "ivo", {"model": "haiku"}, None)
    assert refused.value.code == "not_editable"
    settings_edit._has_effect(team, "ivo", {"name": "Max"}, None)
    bot.extra_flags = ["--models-of-the-world"]
    settings_edit._has_effect(team, "ivo", {"model": "haiku"}, None)
    bot.agent_cli = "codex"
    with pytest.raises(mission_edit.MissionError):
        settings_edit._has_effect(team, "ivo", {"model": "haiku"}, None)


def test_a_voice_that_the_instructions_leave_out_is_not_offered(press, monkeypatch):
    from claudlobby import composer
    real = composer.compose_claude_md
    monkeypatch.setattr(composer, "compose_claude_md", lambda bot, *rest: real(replace(bot, voice=None), *rest))
    press.refuses("not_editable", {"voice": "deadpan-wit"}, ENGINEER)


@pytest.mark.parametrize("what", [".claude/settings.local.json", "tools/extra.sh", "another bot's rights", "bot.conf"])
def test_a_change_that_would_let_a_bot_do_more_is_a_conflict(press, monkeypatch, what):
    """Nothing here makes such a file from a name, a voice or a model. If something ever does, no yes covers it."""
    from claudlobby import composer
    real, before = composer.render_bot_files, read_update(press.installation)

    def more(bot, fleet, *rest, **how):
        files = real(bot, fleet, *rest, **how)
        who = "reviewer" if what == "another bot's rights" else "engineer"
        if bot.bot_id == who and fleet.bots["engineer"].voice is not None:
            name = what if what.startswith("tools/") or what == "bot.conf" else ".claude/settings.local.json"
            files[name] = replace(files["bot.conf"], content=files["bot.conf"].content + "export MORE=1\n") if name == what == "bot.conf" \
                else replace(files[".claude/settings.local.json"], content='{"permissions": {"allow": ["Bash(*)"]}}')
        return files
    monkeypatch.setattr(composer, "render_bot_files", more)
    press.refuses("preview_lapsed", {"voice": "deadpan-wit"}, ENGINEER, cards=1)
    assert press.fleet()["bots"]["engineer"].get("voice") is None and before is not None
    # Refused so again, another try would not help: something else waits on this computer.
    press.refuses("needs_update", {"voice": "deadpan-wit"}, ENGINEER, cards=1)
    monkeypatch.undo()


def test_what_stays_in_the_files_that_a_change_may_reach():
    def start(flags, more=b""):
        return b"BOT_NAME=ivo\nCLAUDE_FLAGS='" + flags + b"'\n" + more

    def skill(head, text=b"Do it.\nmodel: any\n"):
        return b"---\nname: x\n" + head + b"---\n" + text
    stays = settings_edit._stays
    plain = stays("bot.conf", start(b"--permission-mode auto"))
    assert plain == stays("bot.conf", start(b"--permission-mode auto --model opus")) == stays(
        "bot.conf", start(b"--permission-mode auto --model claude-opus[1m]"))
    assert stays("bot.conf", start(b"--permission-mode auto --model opus --effort high")) != plain
    assert stays("bot.conf", start(b"--permission-mode bypassPermissions --model opus")) != plain
    assert stays("bot.conf", start(b"--permission-mode auto", b"export MORE=1\n")) != plain
    light = stays("x/SKILL.md", skill(b"model: haiku\n"))
    assert light == stays("x/SKILL.md", skill(b"")) != stays("x/SKILL.md", skill(b"allowed-tools: Bash\n"))
    assert light != stays("x/SKILL.md", skill(b"", b"Do it.\nmodel: other\n"))
    assert stays("x/run.sh", b"one") != stays("x/run.sh", b"two")
    assert stays("CLAUDE.md", b"one") == stays("CLAUDE.md", b"two")


def test_a_card_says_a_name_only_where_nobody_else_goes_by_it():
    _, team, bots, takes = mission_read._written(yaml.safe_dump({"fleet": {
        "name": "shop", "display_name": "  Tea\n", "bots": {
            "ivo": {"display_name": " Zo\u00eb  "}, "kay": {"display_name": "Rhea"}, "rhea": None,
            "max": {"display_name": "Max"}, "b2": {"name": "two", "display_name": "Mia  S"}, "b3": {"display_name": "mia-s"},
            "b4": {"display_name": "two"}}}}))
    assert (team, bots["ivo"], bots["rhea"], takes) == (["shop", "Tea"], ["ivo", "Zo\u00eb"], ["rhea", ""], {
        "takes_bot": "made_another_way", "takes_lead": "made_another_way",
        "takes_off": "made_another_way"})
    assert mission_read._own(bots) == {"ivo": "Zo\u00eb", "max": "Max"}
    assert mission_read._own({"shop": team, "tea": ["tea", ""]}) == {}


def test_a_no_changes_nothing(press):
    before, file = read_update(press.installation), press.file.read_bytes()
    press.refuses("declined", TEXT, cards=1, decline=True)
    assert (read_update(press.installation), press.file.read_bytes()) == (before, file)
    assert press.told()["settings_change"] is None


def test_what_is_refused_before_any_card(press, monkeypatch):
    for code, args in (("no_team", dict(fleet="shop")), ("no_bot", dict(target="bot:nobody")),
                       ("not_here", dict(ssh=object())), ("not_started", dict(state="prepared"))):
        press.refuses(code, TEXT, **args)
    for text in ("Two\nlines", " ", "a\u200bb", "x" * 2001, "a\u3164b", "tea\U000e0101", "\u2800", "tea\u00a0"):
        press.refuses("mission_text", text)
    monkeypatch.setattr(team_projects, "RESTART_LIMIT", 2)
    press.refuses("too_many_bots", TEXT)
    kept = mission_texts._folder(press.installation) / "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.json"
    kept.parent.mkdir(mode=0o700, exist_ok=True)
    kept.write_text("{")
    press.refuses("not_editable", TEXT)
    kept.unlink()
    with press.file.open("a") as file:
        file.write("# by hand\n")
    press.refuses("team_file_edited", TEXT)


@pytest.mark.parametrize("change", ["file", "owner", "after_the_yes"])
def test_what_changed_while_the_card_was_open_changes_nothing(press, monkeypatch, change):
    real, before = team_answer._owner, read_update(press.installation)

    def meanwhile():
        if change == "file":
            press.file.write_bytes(press.file.read_bytes() + b"# by hand\n")
        elif change == "owner":
            monkeypatch.setattr(team_answer, "_owner", lambda access: ("another", "binding"))
        else:
            seen = []
            monkeypatch.setattr(team_answer, "_owner", lambda access: seen.append(1) or (
                real(access) if len(seen) == 1 else ("another", "binding")))
    press.refuses("preview_lapsed", TEXT, cards=1, during=meanwhile)
    assert read_update(press.installation) == before


def test_a_change_that_could_not_start_is_told_with_its_words_and_the_next_one_may_follow(press):
    asked = press(TEXT)["request_id"]
    press.waits_in_vain("web-app/engineer")
    assert press.told()["projects_change"] is None and press.told()["settings_change"] == {
        "request_id": asked, "target": "team", "set": {"mission": TEXT}, "state": "refused", "busy": ["web-app/engineer"]}
    assert press.told()["mission"] == (press.fleet().get("mission") or "") != TEXT
    again = press(TEXT)["request_id"]
    assert again != asked and press.computer.case.run_job()["phase"] == "done"
    assert (press.told()["mission"], press.told()["settings_change"]["request_id"]) == (TEXT, again)


@pytest.mark.parametrize("then", ["another mission", "a project"])
@pytest.mark.parametrize("cut_off", ["before its closing", "in its closing"])
def test_a_change_that_could_not_start_stands_in_nobodys_way_before_it_is_closed(press, monkeypatch, cut_off, then):
    asked, stage = press(TEXT)["request_id"], updater._application_stage

    def killed(store, name, *args, **how):
        if name == ("check-inputs" if cut_off == "before its closing" else "retire-render"):
            raise UpdateError("cut off")
        return stage(store, name, *args, **how)
    with monkeypatch.context() as patch:
        patch.setattr(updater, "_application_stage", killed)
        press.waits_in_vain("web-app/engineer")
    record = read_update(press.installation)
    assert record["phase"] != "done" and not record.get("mission_refused")
    assert (updater.closing_update(UpdateStore(press.installation), record) is None) is (cut_off == "before its closing")
    assert press.told()["settings_change"] == {
        "request_id": asked, "target": "team", "set": {"mission": TEXT}, "state": "refused", "busy": ["web-app/engineer"]}
    again = (_project(press.computer, "new_project", "notes") if then == "a project" else press(TEXT))["request_id"]
    assert again != asked and press.computer.case.run_job()["phase"] == "done"
    told = press.told()
    if then == "a project":
        assert (told["settings_change"], told["projects_change"]["state"]) == (None, "done") and told["mission"] != TEXT
    else:
        assert (told["mission"], told["settings_change"]["state"]) == (TEXT, "done")


@pytest.mark.parametrize("why", ["a bot was stopped", "only this change can start a bot again"])
def test_a_change_whose_run_ended_and_that_stays_open_needs_somebody(press, why):
    asked = press(TEXT)["request_id"]
    with UpdateStore(press.installation) as store:
        record = store.load()
        name = next(iter(record["consumers"]))
        stands = ({"consumers": {**record["consumers"], name: {**record["consumers"][name], "stop": "done"}}}
                  if why == "a bot was stopped" else {"looked": {"can_close": False}})
        store.save({**record, "phase": "quiesce", **stands, "job_outcome": {
            "attempt": record["job_dispatch"]["attempt"], "at": 1, "result": "unfinished"}})
    told = press.told()["settings_change"]
    assert (told["request_id"], told["state"], told["busy"]) == (asked, "failed", [])
    press.refuses("busy", "Something else")
    with pytest.raises(AccessDenied, match="^busy$"):  # and so does a project change
        team_projects._waiting(press.computer.access, press.installation)


def _entered(press, **more):
    """The record of a change whose job has begun, as this process or as one that is gone."""
    with UpdateStore(press.installation) as store:
        record = store.load()
        store.save({**record, "phase": "quiesce", "job_dispatch": {**record["job_dispatch"], "state": "entered"}, **more})


@pytest.mark.parametrize("runs,state", [(True, "changing"), (None, "changing"), (False, "failed")])
def test_a_change_whose_run_was_cut_off_needs_somebody(press, monkeypatch, runs, state):
    """``runs`` None: the computer can't list what runs, so nothing says that the run is gone."""
    asked = press(TEXT)["request_id"]
    monkeypatch.setattr(updater, "job_now", lambda installation, record: {
        True: {"running": {"message": "at work", "can_end": True}}, None: {}, False: {"stopped": {}}}[runs])
    _entered(press)
    told = press.told()["settings_change"]
    assert (told["request_id"], told["state"], told["busy"]) == (asked, state, [])
    press.refuses("busy", "Something else")


@pytest.mark.parametrize("looked,state", [(None, "failed"), ({"can_close": False}, "failed"), ({"can_close": True}, "refused")])
def test_a_change_that_waited_while_a_bot_went_down_is_refused_only_once_the_bots_were_looked_at(press, looked, state):
    press(TEXT)
    with UpdateStore(press.installation) as store:
        attempt = store.load()["job_dispatch"]["attempt"]
    waited = {"busy": ["web-app/engineer"], "limit_s": 1800, "down": ["reviewer"], "can_close": False}
    _entered(press, waited_out=waited, job_outcome={"attempt": attempt, "at": 1, "result": "unfinished"},
             **({"looked": looked} if looked else {}))
    told = press.told()["settings_change"]
    assert (told["state"], told["busy"]) == (state, ["web-app/engineer"] if state == "refused" else [])


def test_a_change_that_left_a_bot_unwell_needs_somebody(press):
    press(TEXT)
    assert press.computer.case.run_job()["phase"] == "done"
    with UpdateStore(press.installation) as store:
        store.save({**store.load(), "health_errors": {"bot:web-app/engineer": "did not come up"}})
    assert (press.told()["mission"], press.told()["settings_change"]["state"]) == (TEXT, "failed")
    press.refuses("busy", "Something else")


def test_a_bot_that_runs_and_is_not_on_the_card_ends_the_change(press, monkeypatch):
    before, bots, looks = read_update(press.installation), team_settings.restarting, []

    def one_starts(*args):
        looks.append(1)
        return [row for row in bots(*args) if len(looks) > 1 or row["bot"] != "reviewer"]
    monkeypatch.setattr(team_settings, "restarting", one_starts)
    monkeypatch.setattr(team_projects, "restarting", one_starts)
    press.refuses("preview_lapsed", TEXT, cards=1)
    assert [row["bot"] for row in press.channel.scopes[0]["bots"]] == ["engineer", "lead"] and len(looks) == 2
    assert read_update(press.installation) == before


def test_a_project_change_that_could_not_start_says_which_bots_were_at_work(press):
    asked = _project(press.computer, "new_project", "notes")["request_id"]
    press.waits_in_vain("web-app/engineer")
    told = press.told()
    assert told["settings_change"] is None and told["projects_change"] == {
        "request_id": asked, "does": "add", "name": "notes", "state": "refused", "busy": ["web-app/engineer"]}
    assert projects_read.change_record(press.installation, press.computer.root) == (
        "web-app", "refused", asked, None, ["web-app/engineer"])
    assert _project(press.computer, "new_project", "notes")["request_id"] != asked


def test_a_mission_nobody_can_read_is_not_told_as_none(press, monkeypatch):
    (press.computer.root / "state/update.json").write_text("{")
    assert mission_read.missions(press.computer.root, press.installation) == {}
    assert mission_read.missions(press.computer.root, None) == {}
    assert mission_read.NOT_TOLD["mission"] is None


def test_the_longest_card_fits_one_line():
    bots = [{"bot": f"{n:02}" + "b" * 62, "fleet": "f" * 64, "step": "cant_tell"} for n in range(team_projects.RESTART_LIMIT)]
    words = {key: {"old": "\U0001f375" * most, "new": "\U0001f375" * most} for key, most in (("mission", 2000), ("name", 40))}
    names = {"teams": {"f" * 64: "\U0001f375" * 60}, "bots": {f"{'f' * 64}/{bot['bot']}": "\U0001f375" * 40 for bot in bots}}
    card = dict.fromkeys(team_settings.CARD_KEYS, "x" * 80) | {"changes": words, "bots": bots, "names": names}
    line = wire({"type": "proposal", "action": team_settings.ACTION, "scope": card, "digest": "0" * 64})
    assert len(line) < owner_stdio.CHOICES_BYTES


@pytest.mark.parametrize("target,wanted,right", [
    ("team", {"mission": "Sell tea."}, True), ("team", {"mission": "x" * 2000, "name": "Tea & Co"}, True),
    (ENGINEER, {"mission": "Sell tea.", "name": "Max", "voice": None, "model": "opus"}, True),
    (ENGINEER, {"voice": "deadpan-wit"}, True), (ENGINEER, {"voice": "voices/deadpan-wit.md"}, False),
    ("engineer", {"mission": "Sell tea."}, False), ("team", {"voice": None}, False), ("team", {"model": "opus"}, False),
    (ENGINEER, {"model": None}, False), (ENGINEER, {"model": "claude-opus-5-5"}, False), (ENGINEER, {"name": None}, False),
    ("team", {"mission": "x" * 2001}, False), ("team", {"mission": ""}, False), ("team", {"name": "a\0b"}, False),
    ("team", {"name": "\ud83c"}, False), ("team", {}, False), ("team", {"mission": "Sell tea.", "lead": "x"}, False),
    ("team", {"mission": ["Sell tea."]}, False), (ENGINEER, {"voice": ["x"]}, False), ("team", None, False)])
def test_the_start_carries_one_change(target, wanted, right):
    value = {"fleet": "web-app", "target": target, "set": wanted}
    assert owner_stdio._settings_intent(value) is right
    assert not any(map(owner_stdio._settings_intent, (
        {**value, "more": 1}, {**value, "fleet": "../web-app"}, {"fleet": "web-app", "target": target}, True)))


def test_a_refusal_has_a_word_of_its_own():
    assert mission_edit.MissionError("x").code == "not_editable"
    assert {mission_edit._mission_refusal(code, "x").code for code in ("busy", "changed", "approval", "conflict")} == {
        "busy", "preview_lapsed"}
