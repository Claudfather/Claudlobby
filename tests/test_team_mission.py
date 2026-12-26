"""Changing a mission from the workspace: the plan, the card and the change (claudlobby/plane/team_mission.py), the
computer run's mission intent (host_owner_setup._mission_run), and what the overview read tells of it.

The computer is tests/test_team_projects.py's ``running``: started by the computer run, with its first team running, the
updater's own stages, the real team file and the real reviewed updater (mission_edit).
"""
import hashlib
import json
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import git_update as updater
from claudlobby import mission_edit, mission_texts
from claudlobby import update_operation as operation
from claudlobby.commands import host_owner_setup as guide
from claudlobby.commands import owner_stdio
from claudlobby.commands.owner_setup_consent import StdioGuideConsent
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.git_update import UpdateError, UpdateStore, read_update
from claudlobby.plane import mission_read, projects_read, team_answer, team_mission, team_projects, team_running
from claudlobby.plane.owner_access import AccessDenied
from claudlobby.stdio_json import wire
from tests.test_team_answer import tmp_path  # noqa: F401
from tests.test_team_projects import Channel
from tests.test_team_projects import _project, running  # noqa: F401

TEXT = "Sell tea to people who like it, and answer them the same day."
ENGINEER = "bot:engineer"


@pytest.fixture
def press(running, monkeypatch):  # noqa: F811
    """``press(text)``: the website's run of one mission change; the cards it showed are in ``press.channel``."""
    steps = {"engineer": "running"}
    monkeypatch.setattr(team_running, "step", lambda marks, pane, now: steps.get(pane["bot"], "none"))
    monkeypatch.setattr(operation, "bots_that_went_down", lambda *_args: [])  # these bots have no session

    def run(text, target="team", *, fleet="web-app", state=None, ssh=None, **channel):
        run.channel = Channel(**channel)
        asked = {"fleet": fleet, "target": target, "text": text}
        consent = StdioGuideConsent(run.channel)
        if state is not None or ssh is not None:
            return guide._mission_run(running.computer.paths(), running.access, running.case.native.package,
                                      state or "started", asked, consent=consent, ssh=ssh).data
        return guide.run_computer(SimpleNamespace(update_record=None, mission=asked), running.computer.paths(),
                                  running.access, consent=consent, profile=running.computer.profile).data

    def refuses(code, *args, cards=0, **how):
        with pytest.raises(StdioRefused) as refused:
            run(*args, **how)
        assert (refused.value.code, len(run.channel.cards)) == (code, cards)

    def waits_in_vain(*busy):
        """The updater's job from start to end, when these bots are at work for the whole wait."""
        retained = updater._retained_job

        def job(store):
            jobs, *rest = retained(store)
            jobs.verify_update_job_runner = lambda *_args, **_kwargs: {"native_member": True}
            return jobs, *rest
        with monkeypatch.context() as patch:
            patch.setattr(updater, "_retained_job", job)
            patch.setattr(updater, "_send_notice", lambda *_args: ("carrier_accepted", "1"))
            patch.setattr(updater, "_record_event", lambda *_args: None)
            patch.setattr(operation, "_wait_for_all", lambda store, adapter, *rest, **how: operation._give_up(
                store, adapter, busy=list(busy), limit_s=1800))
            with pytest.raises(UpdateError, match="still at work"):
                updater._run_native_update(run.installation)

    run.refuses, run.computer, run.installation = refuses, running, running.case.installation
    run.waits_in_vain = waits_in_vain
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
    assert press.channel.cards == ["change_mission"] and tuple(sorted(card)) == team_mission.CARD_KEYS
    assert press.channel.long and press.channel.expiries == [card["expires_at"]]
    assert (card["fleet"], card["target"], card["old"], card["new"], card["more"]) == (
        "web-app", target, old, TEXT, False)
    assert sorted((row["fleet"], row["bot"], row["step"]) for row in card["bots"]) == [
        ("web-app", "engineer", "running"), ("web-app", "lead", "none"), ("web-app", "reviewer", "none")]
    record = read_update(press.installation)
    assert data == {"state": "mission_changing", "request_id": card["request_id"]}
    assert record["request_id"] == card["request_id"]
    owner = team_answer._owner(press.computer.access)
    assert record["mission_edit"]["authority"] == "workspace-card:" + hashlib.sha256(json.dumps(
        [owner[0], owner[1], card["request_id"], press.channel.approved], separators=(",", ":")).encode()).hexdigest()

    change = {"request_id": card["request_id"], "target": target, "text": TEXT, "busy": []}
    assert press.told()["mission_change"] == {**change, "state": "changing"}
    press.refuses("busy", "Something else")
    assert press.computer.case.run_job()["phase"] == "done"
    after = press.fleet()
    (after if target == "team" else after["bots"]["engineer"])["mission"] = old
    assert {**after, "mission": after.get("mission") or ""} == {**before, "mission": before.get("mission") or ""}
    assert press.told() == {"mission": TEXT if target == "team" else before.get("mission") or "", "mission_more": False,
                            "mission_change": {**change, "state": "done"}, "projects_change": None}
    kept = mission_texts.texts(press.installation, "web-app", target)[0]
    assert (kept["mission"], kept["by"]) == (TEXT, team_mission.BY)
    press.refuses("already_set", f" {TEXT} ", target)


def test_a_no_changes_nothing(press):
    before, file = read_update(press.installation), press.file.read_bytes()
    press.refuses("declined", TEXT, cards=1, decline=True)
    assert (read_update(press.installation), press.file.read_bytes()) == (before, file)
    assert press.told()["mission_change"] is None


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
    assert press.told()["projects_change"] is None and press.told()["mission_change"] == {"request_id": asked, "target": "team", "text": TEXT, "state": "refused",
                                              "busy": ["web-app/engineer"]}
    assert press.told()["mission"] == (press.fleet().get("mission") or "") != TEXT
    again = press(TEXT)["request_id"]
    assert again != asked and press.computer.case.run_job()["phase"] == "done"
    assert (press.told()["mission"], press.told()["mission_change"]["request_id"]) == (TEXT, again)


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
    assert press.told()["mission_change"] == {"request_id": asked, "target": "team", "text": TEXT, "state": "refused",
                                              "busy": ["web-app/engineer"]}
    again = (_project(press.computer, "new_project", "notes") if then == "a project" else press(TEXT))["request_id"]
    assert again != asked and press.computer.case.run_job()["phase"] == "done"
    told = press.told()
    if then == "a project":
        assert (told["mission_change"], told["projects_change"]["state"]) == (None, "done") and told["mission"] != TEXT
    else:
        assert (told["mission"], told["mission_change"]["state"]) == (TEXT, "done")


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
    told = press.told()["mission_change"]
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
    told = press.told()["mission_change"]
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
    told = press.told()["mission_change"]
    assert (told["state"], told["busy"]) == (state, ["web-app/engineer"] if state == "refused" else [])


def test_a_change_that_left_a_bot_unwell_needs_somebody(press):
    press(TEXT)
    assert press.computer.case.run_job()["phase"] == "done"
    with UpdateStore(press.installation) as store:
        store.save({**store.load(), "health_errors": {"bot:web-app/engineer": "did not come up"}})
    assert (press.told()["mission"], press.told()["mission_change"]["state"]) == (TEXT, "failed")
    press.refuses("busy", "Something else")


def test_a_bot_that_runs_and_is_not_on_the_card_ends_the_change(press, monkeypatch):
    before, bots, looks = read_update(press.installation), team_mission.restarting, []

    def one_starts(*args):
        looks.append(1)
        return [row for row in bots(*args) if len(looks) > 1 or row["bot"] != "reviewer"]
    monkeypatch.setattr(team_mission, "restarting", one_starts)
    monkeypatch.setattr(team_projects, "restarting", one_starts)
    press.refuses("preview_lapsed", TEXT, cards=1)
    assert [row["bot"] for row in press.channel.scopes[0]["bots"]] == ["engineer", "lead"] and len(looks) == 2
    assert read_update(press.installation) == before


def test_a_project_change_that_could_not_start_says_which_bots_were_at_work(press):
    asked = _project(press.computer, "new_project", "notes")["request_id"]
    press.waits_in_vain("web-app/engineer")
    told = press.told()
    assert told["mission_change"] is None and told["projects_change"] == {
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
    card = dict.fromkeys(team_mission.CARD_KEYS, "x" * 80) | {"old": "\U0001f375" * 2000, "new": "\U0001f375" * 2000,
                                                                "bots": bots}
    line = wire({"type": "proposal", "action": team_mission.ACTION, "scope": card, "digest": "0" * 64})
    assert len(line) < owner_stdio.CHOICES_BYTES


@pytest.mark.parametrize("value,right", [
    ({"fleet": "web-app", "target": "team", "text": "Sell tea."}, True),
    ({"fleet": "web-app", "target": ENGINEER, "text": "x" * 2000}, True),
    ({"fleet": "web-app", "target": "engineer", "text": "Sell tea."}, False),
    ({"fleet": "web-app", "target": "team", "text": "x" * 2001}, False),
    ({"fleet": "web-app", "target": "team", "text": ""}, False),
    ({"fleet": "web-app", "target": "team", "text": "a\0b"}, False),
    ({"fleet": "web-app", "target": "team", "text": "\ud83c"}, False),
    ({"fleet": "../web-app", "target": "team", "text": "Sell tea."}, False),
    ({"fleet": "web-app", "target": "team", "text": "Sell tea.", "more": 1}, False),
    ({"fleet": "web-app", "target": "team"}, False), (True, False)])
def test_the_start_carries_one_mission(value, right):
    assert owner_stdio._mission_intent(value) is right


def test_a_refusal_has_a_word_of_its_own():
    assert mission_edit.MissionError("x").code == "not_editable"
    assert {mission_edit._mission_refusal(code, "x").code for code in ("busy", "changed", "approval", "conflict")} == {
        "busy", "preview_lapsed"}
