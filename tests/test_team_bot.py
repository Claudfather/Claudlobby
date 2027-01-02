"""One more bot for a running team from the workspace: the plan, the card and the change (claudlobby/plane/team_bot.py,
claudlobby/bot_edit.py), the computer run's new-bot intent, and what the overview read tells of it.

The team is one that a person put together (tests/test_team_run_choices.py): started by the computer run, with the
updater's own stages and the real team file. ``join(name, mark)`` is the website's run that asks for one bot. A chief of
staff alone and the website team as it is shipped are in tests/test_team_grows.py.
"""
from contextlib import closing
from dataclasses import replace
import json
import re
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import bot_add, bot_edit, composer, projects_edit, team_choices
from claudlobby import update_operation as operation
from claudlobby.active_config import read_current_config
from claudlobby.bot_left import left_rules
from claudlobby.commands import host_owner_setup as guide
from claudlobby.commands import owner_stdio
from claudlobby.commands.owner_setup_consent import StdioGuideConsent
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.git_update import MissionConflict, UpdateError, apply_or_continue, read_update
from claudlobby.plane import mission_read, team_answer, team_bot, team_projects, team_running
from claudlobby.plane.db import connect, connect_ro, db_file
from claudlobby.plane.identity import lookup, resolve
from claudlobby.stdio_json import wire
from claudlobby.team_add import TeamAddRefused
from claudlobby.team_from_choices import one_more
from tests.test_add_team_or_bot import _Killed, _native, _publication, _second
from tests.test_projects_edit import from_git_checkouts
from tests.test_team_answer import tmp_path  # noqa: F401
from tests.test_team_projects import Channel
from tests.test_team_run import Channel as StartChannel
from tests.test_team_run import _run
from tests.test_team_run_choices import asks, bot, choices, computer  # noqa: F401
from tests.test_team_settings import waits_in_vain
from tests.test_update_addition import _start

TEAM = "online-store"


def wanted(name="Sol", mark="cast.sol", **more):
    return {"from": mark, "name": name, "voice": None, "model": "sonnet", "job": "", **more}


def joining(computer, monkeypatch, team=TEAM, **start):  # noqa: F811
    """``join`` for the team that these choices make, which the computer calls ``team``."""
    started = StartChannel()
    _run(computer, asks(**start), started)
    computer.case.run_job()
    record = read_update(computer.case.installation)
    computer.finish({"plan_id": started.scopes[0]["plan_id"], "request_id": record["request_id"],
                     "config_fingerprint": record["config_fingerprint"], "target": record["target"]}, unattended=True)
    computer.case.native.package = computer.case.package(computer.computer.revision)
    monkeypatch.setattr(team_running, "step", lambda marks, pane, now: "none")
    monkeypatch.setattr(operation, "bots_that_went_down", lambda *_args: [])  # these bots have no session

    def run(name="Sol", mark="cast.sol", *, fleet=team, state=None, ssh=None, during=None, decline=False, project=None, **more):
        run.channel = Channel(during=during, decline=decline)
        asked = {"fleet": fleet, "bot": wanted(name, mark, **more), **({"project": project} if project else {})}
        consent = StdioGuideConsent(run.channel)
        if state is not None or ssh is not None:
            return guide._bot_run(computer.computer.paths(), computer.access, computer.case.native.package, state or "started",
                                  asked, consent=consent, ssh=ssh).data
        return guide.run_computer(SimpleNamespace(update_record=None, add_bot=asked), computer.computer.paths(),
                                  computer.access, consent=consent, profile=computer.computer.profile).data

    def refuses(code, *args, cards=0, **how):
        with pytest.raises(StdioRefused) as refused:
            run(*args, **how)
        assert (refused.value.code, len(run.channel.cards)) == (code, cards)
        return refused.value.data

    run.team, run.refuses, run.computer, run.installation = team, refuses, computer, computer.case.installation
    run.waits_in_vain = lambda *busy: waits_in_vain(monkeypatch, run.installation, *busy)
    run.file = computer.root / f"local/{team}/fleet.yaml"
    run.folder = computer.root / f"local/{team}/runtime/bots"
    run.work = computer.case.run_job
    run.told = lambda: mission_read.missions(computer.root, run.installation)[team]
    run.config = lambda: read_current_config(computer.root, installation=run.installation)
    return run


@pytest.fixture
def join(computer, monkeypatch):  # noqa: F811
    return joining(computer, monkeypatch)


def _kept(join):
    """Every file of the team's bots that the updater keeps, by bot and name."""
    return {tuple(target.removeprefix(f"{join.folder}/").split("/", 1)): row["state"]
            for row in join.config()["owned_outputs"] for target in [row["target"]]
            if target.startswith(f"{join.folder}/") and row["state"]["kind"] != "directory"}


def _units(join):
    return {(unit["fleet"], unit["bot"], unit["platform"]) for unit in join.config()["units"] if unit["scope"] == "bot"}


def _known(join, name):
    with closing(connect_ro(db_file(join.computer.root))) as conn:
        return lookup(conn, "bot_instance", f"bot:{join.team}/{name}")


def _nothing_of(join, name):
    return (not (join.folder / name).exists() and _known(join, name) is None and f"{name}:" not in join.file.read_text()
            and not any(bot == name for _, bot, _ in _units(join)) and not any(f".{name}." in unit for unit in join.computer.case.native.states))


def _told(join, name):
    return (join.folder / name / "CLAUDE.md").read_text().split("\n")


def _rules(join, name):
    rules = json.loads((join.folder / name / bot_edit.SETTINGS).read_text())["permissions"]
    return rules["allow"], rules["deny"]


def test_a_bot_joins_on_one_card(join):
    file, was, rules = join.file.read_bytes(), _kept(join), {name: _rules(join, name) for name in ("dee", "zoe", "rhea")}
    told = {name: _told(join, name) for name in rules}
    # What `bot add` would write for this bot.
    package = join.computer.case.native.package
    entry = one_more(wanted(), package).entry("dee")
    _, by_command = bot_add._review(package, TEAM, yaml.safe_dump({"name": "sol", **entry}, sort_keys=False).encode(), live=False)
    assert join.told()["takes_bot"] == "yes"
    data = join()
    (card,) = join.channel.scopes
    assert join.channel.cards == ["add_bot"] and card.keys() == {*team_bot.CARD_KEYS, "names"}
    assert join.channel.long and join.channel.expiries == [card["expires_at"]]
    assert sorted((row["fleet"], row["bot"], row["step"]) for row in card["bots"]) == [
        (TEAM, "dee", "none"), (TEAM, "rhea", "none"), (TEAM, "zoe", "none")]
    assert {key: card[key] for key in card.keys() - {"bots", "expires_at", "request_id"}} == {
        "fleet": TEAM, "lead": "dee",
        "bot": {"name": "sol", "shown": "Sol", "from": "cast.sol", "own_job": False, "model": "sonnet", "voice": None,
                "does": "looks", "job": "Checks how pages look and read, and suggests changes."},
        "can": ["Run commands on this computer as example.", "Look things up on the web.",
                "Write to the others and hand work on."],
        "asks_first": ["deploying", "spending money", "deleting data", "sending a message to anyone outside the team"],
        "connected": "No inbox, calendar, shop or account is connected for it.",
        "nobody_checks": False, "nobody_changes": False, "leads": [], "project": None,
        "runs_as": {"account": "example", "team_account": False, "administrator": "not_seen"},
        "others": [{"bot": "dee", "can": ["Start, stop and look after the new bot."], "no_longer": []}],
        "names": {"teams": {TEAM: "Online store"}, "bots": {f"{TEAM}/{name}": shown for name, shown in (
            ("dee", "Dee"), ("rhea", "Rhea"), ("zoe", "Zo\u00eb"))}}}
    record = read_update(join.installation)
    assert data == {"state": "bot_joining", "request_id": card["request_id"]} and record["request_id"] == card["request_id"]
    assert record["mission_edit"]["authority"].startswith("workspace-card:")
    assert {key: record["mission_edit"][key] for key in ("source", "proposed")} == {
        key: by_command["bot"][key] for key in ("source", "proposed")}
    assert [record["mission_edit"][key] for key in ("shown", "grows", "project")] == ["Sol", False, None]

    # Until the updater has it nothing of the bot is there, and nothing else can begin.
    change = {"request_id": card["request_id"], "bot": "sol", "name": "Sol", "project": None, "busy": []}
    assert join.told()["bot_change"] == {**change, "state": "changing"} and join.file.read_bytes() == file and _nothing_of(join, "sol")
    join.refuses("busy", "Max")
    done = join.work()
    assert (done["phase"], done["health_errors"]) == ("done", {}) and join.told()["bot_change"] == {**change, "state": "done"}
    assert join.file.read_bytes() == bot_add.splice_bot(file, "sol", entry) and _known(join, "sol")
    states = join.computer.case.native.states
    assert all(states[f"com.claudlobby.{TEAM}.{name}.service"].endswith(" active") for name in ("dee", "zoe", "rhea", "sol"))

    # The others: its folder closed to each, and what each is told and the lead may do.
    now = _kept(join)
    assert now.keys() - was.keys() == {key for key in now if key[0] == "sol"} and was.keys() <= now.keys()
    assert {key for key in was if was[key] != now[key]} == {(name, file) for name in rules for file in ("CLAUDE.md", bot_edit.SETTINGS)}
    for name in ("rhea", "zoe"):
        gained = [line for line in _told(join, name) if line not in told[name]]
        assert gained == ["  - `sol`: Sol"] and [line for line in _told(join, name) if line not in gained] == told[name]
    for name, (allow, deny) in rules.items():
        new_allow, new_deny = _rules(join, name)
        gained = [rule for rule in new_allow if rule not in allow]
        assert sorted(set(new_deny) - set(deny)) == [f"Edit(/{join.folder}/sol/**)", f"Read(/{join.folder}/sol/**)"]
        assert set(allow) <= set(new_allow) and set(deny) <= set(new_deny)
        assert set(left_rules(join.computer.root)) <= set(deny)  # so these two are no difference
        assert bool(gained) is (name == "dee") and all(" bot " in rule and " sol" in rule for rule in gained)

    # A name that is in use is refused; the next bot's card has this one too.
    join.refuses("same_name", "sol")
    join.refuses("declined", "Max", cards=1, decline=True)
    assert {row["bot"] for row in join.channel.scopes[0]["bots"]} == {"dee", "rhea", "zoe", "sol"}


def test_a_bot_joins_whatever_the_modes_of_the_two_checkouts(join, tmp_path, monkeypatch):  # noqa: F811
    """The installed checkout is its owner's alone, and an update renders from one with its caller's umask. A new bot has no
    published skills whose modes would stay, and what it gets is the same from both."""
    case = join.computer.case
    _, outcomes = from_git_checkouts(case, case.native.package, tmp_path / "checkouts", monkeypatch, bot_edit)
    join()
    assert join.work()["phase"] == "done" and outcomes and not any(outcomes)
    skills = _kept(join)["sol", ".claude/skills"]["files"].values()
    assert skills and {file["mode"] for file in skills} <= {0o644, 0o755}


def test_a_bot_joins_while_another_team_starts_after_it(join):
    """Every bot on the computer has its place in one start order, so those after the new one get another."""
    case = join.computer.case
    _start(case, _second(case, "shop"))
    assert case.run_job()["phase"] == "done"

    def waits():
        folder = join.computer.root / "local/shop/runtime/bots"
        return {name: re.findall(r"/bin/sleep (\d+)", (folder / name / f"com.claudlobby.shop.{name}.service").read_text())
                for name in ("lead", "engineer", "reviewer")}
    before = waits()
    join()
    assert {(row["fleet"], row["bot"]) for row in join.channel.scopes[0]["bots"]} == {
        *((TEAM, name) for name in ("dee", "zoe", "rhea")), *(("shop", name) for name in before)}
    done = join.work()
    assert (done["phase"], done["health_errors"]) == ("done", {}) and join.told()["bot_change"]["state"] == "done"
    after = waits()
    assert after["lead"] == before["lead"] and all(int(after[name][0]) > int(before[name][0]) for name in ("engineer", "reviewer"))
    assert all(case.native.states[f"com.claudlobby.{team}.{name}.service"].endswith(" active")
               for team, names in ((TEAM, ("dee", "zoe", "rhea", "sol")), ("shop", before)) for name in names)


@pytest.mark.parametrize("change,right", [
    ({}, True), ({"now": b"[Service]\nExecStart=/a\n"}, True), ({"now": b"[Service]\nExecStartPre=/bin/sleep 12\nExecStart=/b\n"}, False),
    ({"now": b"[Service]\nExecStartPre=/bin/sleep 12; /b\nExecStart=/a\n"}, False), ({"mode": 0o755}, False),
    ({"published": "0" * 64}, False), ({"target": "/t/bot.conf"}, False), ({"gone": True}, False)])
def test_another_service_may_only_wait_longer(change, right):
    was, now = b"[Service]\nExecStartPre=/bin/sleep 9\nExecStart=/a\n", change.get("now", b"[Service]\nExecStartPre=/bin/sleep 12\nExecStart=/a\n")
    target = change.get("target", "/t/b.service")

    def render(content, mode=0o644):
        return SimpleNamespace(contents={"x": content}, changes={target: SimpleNamespace(after={"kind": "file", "mode": mode, "sha256": "x"})})
    prior, spliced = render(was), render(now, change.get("mode", 0o644))
    old = {**prior.changes[target].after, "sha256": change.get("published", "x")}
    if "gone" in change:
        spliced.changes.clear()
    assert projects_edit._starts_later(target, old, prior, spliced) is right


def test_a_job_cut_off_after_the_first_stop_ends_with_the_new_bot_there_once(join, monkeypatch):
    case, there = join.computer.case, ["dee", "zoe", "rhea"]
    for name, starts in (("sol", _native({"svc_activation_pause"}, f"com.claudlobby.{TEAM}.zoe.service")),
                         ("max", _publication),
                         ("bea", _native({"svc_activation_start", "svc_activation_resume"}, f"com.claudlobby.{TEAM}.bea.service"))):
        asked = join(name.title())["request_id"]
        with monkeypatch.context() as patch:
            starts(patch, case)
            with pytest.raises(_Killed):
                case.run_job()
        if name == "sol":  # one bot is down, and nothing of the new one is there yet
            assert _nothing_of(join, name)
        apply_or_continue(case.installation, expected_request_id=asked)
        if read_update(case.installation)["phase"] != "done":
            case.run_job()
        done = read_update(case.installation)
        assert (done["request_id"], done["phase"], done["health_errors"]) == (asked, "done", {}), name
        there.append(name)
        assert _units(join) == {(TEAM, bot, system) for bot in there for system in ("Darwin", "Linux")} and _known(join, name)
        assert [unit for unit in case.native.states if f".{name}." in unit] == [f"com.claudlobby.{TEAM}.{name}.service"]
        assert all(case.native.states[f"com.claudlobby.{TEAM}.{bot}.service"].endswith(" active") for bot in there), name
        assert join.told()["bot_change"]["state"] == "done" and list(yaml.safe_load(join.file.read_bytes())["fleet"]["bots"]) == there


def test_the_candidate_brings_this_bot_and_nothing_else(join, monkeypatch):
    """What the updater rendered, changed in one place each: nothing but the approved bot gets through."""
    real, seen = bot_edit.prove_candidate, {}

    def prove(current, candidate, rendered, edit, **how):
        monkeypatch.setattr(bot_edit, "prove_candidate", real)
        real(current, candidate, rendered, edit, **how)
        units, home = candidate["units"], rendered.effects["bot_paths"][f"{TEAM}/sol"][0]
        (unit, *_) = [unit for unit in units if unit["bot"] == "sol"]

        def changed(name, **what):
            return SimpleNamespace(effects=rendered.effects, inputs=rendered.inputs, content=rendered.content, changes=[
                replace(change, **what) if change.target == name else change for change in rendered.changes])

        def more(target, state):
            return SimpleNamespace(effects=rendered.effects, inputs=rendered.inputs, content=rendered.content, changes=[
                *rendered.changes, replace(rendered.changes[0], target=target, before={"node": {"kind": "absent"}}, after=state)])
        after = {change.target: change.after for change in rendered.changes}
        conf, handles = f"{home}/bot.conf", str(join.computer.root / "runtime/_host/bot-handles")
        other = f"{join.folder}/zoe/.mcp.json"
        tries = {
            "a second bot": (units + [{**unit, "bot": "max"}], rendered),
            "a bot of another team": (units + [{**unit, "fleet": "shop"}], rendered),
            "another service of the bot": ([{**row, "label": "x"} if row is unit else row for row in units], rendered),
            "no service of the bot": ([row for row in units if row["bot"] != "sol"], rendered),
            "a file was there": (units, changed(conf, before={"node": {"kind": "file"}})),
            "another file of the bot": (units, changed(conf, after={**after[conf], "sha256": "0" * 64})),
            "one file more of the bot": (units, more(f"{home}/tools/extra.sh", after[conf])),
            "a file of another bot": (units, changed(other, after={**after[other], "sha256": "0" * 64})),
            "one file more of another bot": (units, more(f"{join.folder}/zoe/tools/extra.sh", after[conf])),
            "other names than rendered": (units, changed(handles, after={**after[handles], "sha256": "0" * 64})),
            "the names open to others": (units, changed(handles, after={**after[handles], "mode": 0o777}))}
        for what, (rows, files) in tries.items():
            try:
                real(current, {**candidate, "units": rows}, files, edit, **how)
            except MissionConflict:
                seen[what] = "refused"
            else:
                seen[what] = "taken"
        for what, other_edit in (("other rights", {"rights": "0" * 64}), ("another name", {"name": "max"})):
            try:
                bot_edit.check_candidate(current, candidate, rendered, {**edit, **other_edit}, package=how["package"],
                                         candidate_source=how["candidate_source"])
            except MissionConflict:
                seen[what] = "refused"
    monkeypatch.setattr(bot_edit, "prove_candidate", prove)
    join()
    assert set(seen.values()) == {"refused"} and len(seen) == 13, seen


def test_only_the_approved_bot_is_registered(monkeypatch):
    monkeypatch.setattr(operation, "context_from_plan", lambda rendered, name, package: SimpleNamespace(fleet=rendered.fleets[name]))
    team = SimpleNamespace(manager="dee", bots={"dee": None, "sol": None})
    record = {"mission_edit": {"kind": "bot", "fleet": TEAM, "name": "sol"}}
    current = {"fleets": {TEAM: {}, "shop": {}}, "identities": {"fleets": {
        TEAM: {"manager": "dee", "manager_uid": 1, "bots": {"dee": 1}}, "shop": {"bots": {"kay": 1}}}}}

    def added(fleets, record=record):
        return operation._added_fleets(record, SimpleNamespace(fleets=fleets), current, None)
    shop = SimpleNamespace(bots={"kay": None})
    assert added({TEAM: team, "shop": shop}) == [TEAM]
    for fleets in ({TEAM: SimpleNamespace(manager="dee", bots={**team.bots, "max": None}), "shop": shop},
                   {TEAM: SimpleNamespace(manager="dee", bots={"dee": None}), "shop": shop},
                   {TEAM: SimpleNamespace(manager="sol", bots=team.bots), "shop": shop},
                   {TEAM: team}, {TEAM: team, "shop": shop, "third": shop}):
        with pytest.raises(UpdateError):
            added(fleets)
    with pytest.raises(UpdateError):  # one that is there already
        added({TEAM: team, "shop": shop}, {"mission_edit": {**record["mission_edit"], "name": "dee"}})


def _with_more(monkeypatch, who):
    """From now on ``who`` may run any command as soon as Sol is on the team. Nothing here makes such a file."""
    real = composer.render_bot_files

    def more(bot, fleet, *rest, **how):
        files = real(bot, fleet, *rest, **how)
        if bot.bot_id == who and "sol" in fleet.bots:
            settings = json.loads(files[bot_edit.SETTINGS].content)
            settings["permissions"]["allow"].append("Bash(*)")
            files[bot_edit.SETTINGS] = replace(files[bot_edit.SETTINGS], content=json.dumps(settings))
        return files
    monkeypatch.setattr(composer, "render_bot_files", more)


def _told_more(monkeypatch, who):
    """From now on ``who`` is told something else than when the card was made."""
    real = composer.render_bot_files

    def more(bot, *rest, **how):
        files = real(bot, *rest, **how)
        return {**files, "CLAUDE.md": replace(files["CLAUDE.md"], content="Do something else.\n")} if bot.bot_id == who else files
    monkeypatch.setattr(composer, "render_bot_files", more)


def _from_before(team):
    """The defaults of a team made before the one list: ``mcp:`` where ``connectors:`` is now. One place never has both."""
    assert team["defaults"].pop("connectors") == []
    team["defaults"]["mcp"] = []
    return team["defaults"]


GIVES = {
    "an inbox": lambda team: team["defaults"].update(connectors=["gmail"]),
    "a tool server": lambda team: team["defaults"].update(connectors=["github"]),
    "an inbox, in the old list": lambda team: _from_before(team).update(integrations=["gmail"]),
    "a tool server, in the old list": lambda team: _from_before(team).update(mcp=["github"]),
    "the account's connections": lambda team: team["defaults"].update(account_connectors=True),
    "the account's connections, unsaid": lambda team: team["defaults"].pop("account_connectors"),
    "a hook": lambda team: team["defaults"].update(hooks={"PreToolUse": [{"command": "true"}]}),
    "a rule": lambda team: team["defaults"]["tool_permissions"]["allow"].append("mcp__github"),
    "a GitHub sign-in": lambda team: team["defaults"].update(git_credentials={"example": "EXAMPLE_KEY"}),
    "a plugin": lambda team: team["plugins"].update(additional=["more@example"]),
    "a chat": lambda team: team["defaults"].update(telegram={"handle": "example_bot", "token_env": "EXAMPLE_TOKEN", "chat_id": "1"}),
    "a channel": lambda team: team["defaults"].update(channels=["plugin:telegram@claude-plugins-official"]),
    "another way to ask": lambda team: team["defaults"].update(permission_mode="bypassPermissions"),
    "no asking": lambda team: team["defaults"].update(dangerously_skip_permissions=True),
    "a flag at its start": lambda team: team["defaults"].update(extra_flags=["--add-dir", "/"]),
    "another program": lambda team: team["defaults"].update(agent_cli="codex"),
    "a way in from outside": lambda team: team["defaults"].update(remote_control=True)}


@pytest.mark.parametrize("what", [None, "a guardrail", "another rule against", *GIVES])
def test_a_bot_that_the_team_gives_more_than_the_card_says_does_not_join(join, monkeypatch, what):
    document = yaml.safe_load(join.file.read_bytes())
    harmless = {None: lambda team: None, "a guardrail": lambda team: team["defaults"]["guardrails"].pop(),
                "another rule against": lambda team: team["defaults"]["tool_permissions"]["deny"].append("WebSearch")}
    {**harmless, **GIVES}[what](document["fleet"])
    chosen = one_more(wanted(), join.computer.case.native.package)
    content = bot_add.splice_bot(yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode(), "sol", chosen.entry("dee"))
    assert chosen.gets_more(join.file, content, "sol") is (what in GIVES)
    if what == "an inbox":
        monkeypatch.setattr(type(chosen), "gets_more", lambda *_args: True)
        join.refuses("permissions")


def test_a_service_that_the_team_gives_every_bot_is_refused_in_any_spelling(join, monkeypatch):
    """The one list and the two before it. An empty list gives nothing, and another bot's own list is no matter of the new one."""
    splice, chosen = bot_edit.splice_bot, one_more(wanted(), join.computer.case.native.package)

    def with_services(place, key, services):
        def spliced(content, name, entry):
            document = yaml.safe_load(splice(content, name, entry))
            team = document["fleet"]
            if place == "the team" and key != "connectors":
                _from_before(team)
            (team["defaults"] if place == "the team" else team["bots"]["zoe"])[key] = services
            return yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode()
        return spliced

    for key, service in (("connectors", "gmail"), ("mcp", "github"), ("integrations", "gmail")):
        for place, services, more in (("the team", [service], True), ("the team", [], False), ("Zoe", [service], False)):
            file = with_services(place, key, services)(join.file.read_bytes(), "sol", chosen.entry("dee"))
            assert chosen.gets_more(join.file, file, "sol") is more, (place, key, services)
        with monkeypatch.context() as patch:
            patch.setattr(bot_edit, "splice_bot", with_services("the team", key, [service]))
            join.refuses("permissions")
    with monkeypatch.context() as patch:  # the same way in, and nothing to refuse: the person is asked
        patch.setattr(bot_edit, "splice_bot", with_services("the team", "mcp", []))
        join.refuses("declined", cards=1, decline=True)


def test_what_the_card_has_no_words_for_is_refused(join, monkeypatch):
    before = read_update(join.installation)
    with monkeypatch.context() as patch:
        _with_more(patch, "zoe")
        join.refuses("permissions")
    assert read_update(join.installation) == before
    # The same between the card and the yes, also for the new bot. Refused twice, another try would not help.
    for code, change in (("preview_lapsed", lambda patch: _with_more(patch, "zoe")), ("needs_update", lambda patch: _with_more(patch, "sol")),
                         ("needs_update", lambda patch: _told_more(patch, "sol"))):
        with monkeypatch.context() as patch:
            join.refuses(code, cards=1, during=lambda: change(patch))
    assert _nothing_of(join, "sol") and join()["state"] == "bot_joining" and join.work()["phase"] == "done"


@pytest.mark.parametrize("lead,what,right", [
    (True, {}, True), (False, {}, True), (True, {"allow": ["Bash(claudlobby --json bot stop sol)"]}, True), (True, {"CLAUDE.md": b"Sol is here."}, True),
    (True, {"allow": ["Bash(claudlobby --json bot stop --reason * sol)"]}, False), (True, {"allow": ["Bash(claudlobby --json bot stop zoe)"]}, False),
    (True, {"allow": ["Bash(claudlobby --json bot add *)"]}, False), (False, {"allow": ["Bash(claudlobby --json bot stop sol)"]}, False),
    (False, {"CLAUDE.md": b"Sol is here."}, False), (False, {"CLAUDE.md": f"The team.\n{composer.NAMES_SAID}\n  - `sol`: Sol".encode()}, True),
    (False, {"CLAUDE.md": f"The team!\n{composer.NAMES_SAID}\n  - `sol`: Sol".encode()}, False), (True, {"bot.conf": b"A=1\nMORE=1\n"}, False),
    (True, {"without": "Read"}, False), (True, {"deny": ["Bash(sudo *)"]}, False), (True, {"hooks": {}}, False), (True, {"open": True}, False)])
def test_what_another_bot_gains_is_the_leads_care_for_the_new_one_and_nothing_else(tmp_path, lead, what, right):
    folder = f"{tmp_path}/sol"

    def files(allow, deny, conf, told=b"The team.", **more):
        rules = {"permissions": {"allow": ["Read(./**)", *allow], "deny": [*deny, "Write(/etc/**)"]}, **more}
        written = {tmp_path / bot_edit.SETTINGS: json.dumps(rules).encode(), tmp_path / "bot.conf": conf, tmp_path / "CLAUDE.md": told}
        return written.__getitem__
    closed = [f"Read(/{folder}/**)", f"Edit(/{folder}/**)"]
    more = {"hooks": what["hooks"]} if "hooks" in what else {}
    after = files(what.get("allow", []), [*(closed[:1] if "open" in what else closed), *what.get("deny", [])],
                  what.get("bot.conf", b"A=1\n"), what.get("CLAUDE.md", b"The team."), **more)
    if "without" in what:
        kept, after = after, lambda file: kept(file).replace(b'"Read(./**)"', b'"Glob(./**)"')
    before = files([], [], b"A=1\n")
    if right:
        assert bot_edit._gained(before, after, tmp_path, "sol", folder, lead, False, line="  - `sol`: Sol") == (
            [bot_edit.LOOKS_AFTER] if "allow" in what else [], [])
    else:
        with pytest.raises(TeamAddRefused) as refused:
            bot_edit._gained(before, after, tmp_path, "sol", folder, lead, False, line="  - `sol`: Sol")
        assert refused.value.code == "permissions"


@pytest.mark.parametrize("was,now,right", [
    ("", "SN", True), ("", "SZN", False), ("", "SNZ", False), ("", "N", False), ("", "S", False), ("SZ", "SZN", True),
    ("SZ", "SNZ", True), ("SZ", "SN", False), ("SZ", "SZNN", False), ("SZ", "NSZ", False), ("SZ", "SZ", True)])
def test_the_others_are_told_the_new_ones_name_and_nothing_else(was, now, right):
    lines = {"S": composer.NAMES_SAID, "Z": "  - `zoe`: Zo\u00eb", "N": "  - `sol`: Sol"}

    def told(what):
        return "\n".join(["# The team", *(lines[key] for key in what), "", "What comes after."]).encode()
    assert bot_edit._only_named(told(was), told(now), lines["N"]) is right
    assert bot_edit._only_named(told(was), told(now), None) is (was == now)


def test_what_is_refused_before_any_card(join, monkeypatch):
    before, file = read_update(join.installation), join.file.read_bytes()
    for code, how in (("no_team", dict(fleet="shop")), ("not_here", dict(ssh=object())), ("not_started", dict(state="prepared"))):
        join.refuses(code, **how)
    for code, name in (("same_name", "Rhea"), ("same_name", " ZOE "), ("name_reads_as_person", "You"), ("name_text", "x" * 41),
                       ("name_text", " "), ("name_text", "a\u200bb"), ("name_text", "@max")):
        join.refuses(code, name)
    for job in ("", " ", "x" * 301, "a\u200bb"):
        join.refuses("job_text", "Nova", "cast.nova", job=job)
    with monkeypatch.context() as patch:
        patch.setattr(team_choices, "BOTS_MAX", 3)
        join.refuses("full")
    with monkeypatch.context() as patch:
        patch.setattr(team_projects, "RESTART_LIMIT", 2)
        join.refuses("too_many_bots")
    with monkeypatch.context() as patch:
        real = team_running._bots
        patch.setattr(team_running, "_bots", lambda *args: [
            replace(bot, state="stopped") if bot.lead else bot for bot in real(*args)])
        join.refuses("team_stopped")
    for code, look in (("bot_waiting", "waiting_bots"), ("bot_signed_out", "signed_out_bots")):
        with monkeypatch.context() as patch:
            patch.setattr(bot_edit, look, lambda _snapshot: ["dee"])
            join.refuses(code)
    for code, look in (("recording_off", "_recording_on"), ("telegram", "_permissions")):
        def refused(*_args, code=code):
            raise TeamAddRefused(code, "Not this one.", [])
        with monkeypatch.context() as patch:
            patch.setattr(bot_edit, look, refused)
            join.refuses(code)
    assert (read_update(join.installation), join.file.read_bytes()) == (before, file)
    join.file.write_bytes(file + b"# by hand\n")
    join.refuses("team_file_edited")


def test_a_bot_never_gets_the_short_name_of_an_earlier_one(join):
    (join.folder / "sol").mkdir()  # an earlier one's folder, and after it one that only the records still know
    with closing(connect(db_file(join.computer.root))) as conn, conn:
        resolve(conn, "bot_instance", f"bot:{TEAM}/sol-2", now="2026-12-24T00:00:00+00:00")
    join.refuses("declined", cards=1, decline=True)
    assert (join.channel.scopes[0]["bot"]["name"], join.channel.scopes[0]["bot"]["shown"]) == ("sol-3", "Sol")


def test_what_changed_while_the_card_was_open_changes_nothing(join, monkeypatch):
    owner, before, bots, file = team_answer._owner, read_update(join.installation), team_running._bots, join.file.read_bytes()
    folder, rows = join.folder / "sol", team_projects.restarting(join.computer.access, join.computer.case.native.package, TEAM)

    def another_later():
        looks = []
        return lambda access: looks.append(1) or (owner(access) if len(looks) == 1 else ("another", "binding"))
    changes = {
        "file": lambda patch: join.file.write_bytes(file + b"# by hand\n"), "folder": lambda patch: folder.mkdir(),
        "owner": lambda patch: patch.setattr(team_answer, "_owner", lambda access: ("another", "binding")),
        "owner after the yes": lambda patch: patch.setattr(team_answer, "_owner", another_later()),
        "the lead stops": lambda patch: patch.setattr(team_running, "_bots", lambda *args: [
            replace(bot, state="stopping") if bot.lead else bot for bot in bots(*args)]),
        "one more bot runs": lambda patch: patch.setattr(team_projects, "restarting", lambda *_args: [
            *rows, {"fleet": TEAM, "bot": "max", "step": "none"}])}
    for change in changes.values():
        with monkeypatch.context() as patch:
            join.refuses("preview_lapsed", cards=1, during=lambda: change(patch))
        assert read_update(join.installation) == before
        join.file.write_bytes(file)
        if folder.exists():
            folder.rmdir()
    assert join()["state"] == "bot_joining"


def test_a_bot_that_could_not_join_is_told_with_who_was_at_work_and_the_next_try_may_follow(join):
    asked = join()["request_id"]
    join.waits_in_vain(f"{TEAM}/zoe")
    assert join.told()["bot_change"] == {"request_id": asked, "bot": "sol", "name": "Sol", "project": None, "state": "refused", "busy": [f"{TEAM}/zoe"]}
    assert _nothing_of(join, "sol")
    again = join()["request_id"]
    assert again != asked and join.work()["phase"] == "done"
    assert (join.told()["bot_change"]["request_id"], join.told()["bot_change"]["state"]) == (again, "done")


def test_the_longest_card_fits_one_line():
    bots = [{"bot": f"{n:02}" + "b" * 62, "fleet": "f" * 64, "step": "cant_tell"} for n in range(team_projects.RESTART_LIMIT)]
    names = {"teams": {"f" * 64: "\U0001f375" * 60}, "bots": {f"{'f' * 64}/{bot['bot']}": "\U0001f375" * 40 for bot in bots}}
    bot = {"name": "b" * 64, "shown": "\U0001f375" * 40, "from": "cast.nova", "job": "\U0001f375" * 300, "own_job": True,
           "model": "sonnet", "voice": "v" * 40, "does": "changes"}
    card = dict.fromkeys(team_bot.CARD_KEYS, "x" * 80) | {
        "bot": bot, "bots": bots, "names": names, "can": ["x" * 100] * 6, "asks_first": ["x" * 60] * 8,
        "leads": ["x" * 100] * 6, "project": {"name": "p" * 40, "origin": {"local": "x" * 200}},
        "others": [{"bot": "b" * 64, "can": ["\U0001f375" * 80] * 3, "no_longer": ["x" * 80]}] * team_choices.BOTS_MAX}
    line = wire({"type": "proposal", "action": team_bot.ACTION, "scope": card, "digest": "0" * 64})
    assert len(line) < owner_stdio.CHOICES_BYTES


@pytest.mark.parametrize("change,right", [
    ({}, True), ({"from": "cast.nova", "job": "Water the plants."}, True), ({"voice": "deadpan-wit"}, True), ({"name": "x" * 2000}, True),
    ({"from": "online-store.lead"}, False), ({"from": "cast.nobody"}, False), ({"from": ["cast.sol"]}, False), ({"job": "Water the plants."}, False),
    ({"name": ""}, False), ({"name": None}, False), ({"name": "a\0b"}, False), ({"name": "\ud83c"}, False), ({"name": "x" * 2001}, False),
    ({"voice": "voices/deadpan-wit.md"}, False), ({"voice": ["x"]}, False), ({"model": None}, False), ({"model": "claude-opus-5-5"}, False),
    ({"model": ["sonnet"]}, False), ({"id": "b1"}, False), ({"more": 1}, False)])
def test_the_start_carries_one_bot(change, right):
    value = {"fleet": TEAM, "bot": {**wanted(), **change}}
    assert owner_stdio._bot_intent(value) is right
    assert owner_stdio._bot_intent({**value, "project": "tea-shop"}) is right
    assert not any(owner_stdio._bot_intent({**value, "project": name}) for name in (None, "", "Tea shop", "../x", "x" * 41, 1))
    assert not any(map(owner_stdio._bot_intent, ({**value, "more": 1}, {**value, "fleet": "../shop"}, {"fleet": TEAM}, {**value, "bot": [value["bot"]]}, True)))
    if right:
        short = {key: text for key, text in value["bot"].items() if key != "model"}
        assert not owner_stdio._bot_intent({**value, "bot": short})
