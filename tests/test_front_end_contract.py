"""Every sample the new front end is built on is what the real handler answers.

Each world below is one kind of computer, set up with invented names; it asks the real doors and keeps
their answers. ``test_the_samples_are_what_the_handlers_answer`` compares them with the JSON files in
``tests/fixtures/front_end_contract/``. After a deliberate change to an answer, write the files again
(the hand-written words are kept) and read the diff:

    FRONT_END_CONTRACT_WRITE=1 pytest tests/test_front_end_contract.py
"""
from __future__ import annotations

from contextlib import closing, contextmanager, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import select
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from claudlobby import answers_to_send, application_messages, application_questions, git_projects, key_problems, message_operations
from claudlobby import message_transport
from claudlobby import git_update as updater, page_picture, stop_request, task_operations as tasks, task_questions
from claudlobby import task_permissions as permissions, workstream_operations
from claudlobby.__main__ import main as cli
from claudlobby.bot_left import keys_of
from claudlobby.bot_operations import BotLifecycleError
from claudlobby.checkin_contract import DELTA_COUNTS
from claudlobby.checkin_operations import validate_content
from claudlobby.commands import host_owner_setup as guide, owner_stdio
from claudlobby.commands.owner_setup_consent import StdioGuideConsent
from claudlobby.commands.owner_stdio import OwnerStdio, StdioRefused
from claudlobby.config import (GITHUB_APP_ENV_VARS, BotConfig, ConnectorEntry, FleetConfig, ProjectConfig, SystemDefaultsConfig,
                               TelegramConfig)
from claudlobby.context import Context
from claudlobby.credentials import Declared, needed_by_the_app
from claudlobby.first_use import FirstUse
from claudlobby.git_update import UpdateError
from claudlobby.github_login import APP
from claudlobby.message_transport import SESSION_ABSENT, TransportOutcome
from claudlobby.paths import Paths
from claudlobby.plane import (connectors_read, owner_answers, owner_key_window, owner_source, problems_read, provider_signin,
                              registry_emit, starter_team, team_answer, team_lead, team_off, team_projects, view)
from claudlobby.plane.db import connect, connect_ro, db_file
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.identity import resolve, resolve_party
from claudlobby.plane.ids import ensure_host_uid, mint, mint_msg_id
from claudlobby.plane.owner_access import OwnerAccess
from claudlobby.plane.owner_setup import managed_setup
from claudlobby.plane.owner_source import bind_source
from claudlobby.plane.provider_signin import LinkStore, ProviderSignin
from claudlobby.report_payload import ReportPayload
from claudlobby.stdio_json import wire as frame_bytes
from claudlobby.stop_record import write_stop
from claudlobby.task_queries import list_task_escalations
from claudlobby.task_state import TASK_EMITTER
from claudlobby.team_from_choices import Differs, OneMore
from claudlobby.standalone.update_job import update_job_label
from claudlobby.update_services import WaitsAtFirstUse
from tests import (test_host_install as host, test_host_start_again as again, test_linux_system_preinstall as root_steps, test_owner_computer_run as link_run,
                   test_plane_owner_connected_actions_http as actions_door,
                   test_plane_owner_connected_http as reads_door, test_plane_owner_setup_http as setup_door,
                   test_key_problems as key_check, test_plane_problems_read as problem_rows,
                   test_projects_read as projects_read, test_team_answer as answer_run,
                   test_team_projects as project_run, test_team_run as team_run,
                   test_team_run_choices as by_choice,
                   test_fleet_stop as fleet_stop, test_team_running as running_team,
                   test_team_start as team_start)
from tests.connected_session import approve_signin, issue, session_headers
from tests.fixtures.fake_provider import decl
from tests.fixtures.key_crew import BEFORE, FLEET as CREW, KEY, NEW_KEY, OLD_KEY, Crew
from tests.front_end_contract import (NOW, WRITE, Moment, Samples, difference, ids, load, numbered, paths, sample_files,
                                      taken, write)
from tests.package_fixtures import source_package
from tests.plane_setup import initialize_plane
from tests.test_bot_off import off  # noqa: F401
from tests.test_first_colleague import ivo  # noqa: F401
from tests.test_plane_delivery import _nbytes, _sha
from tests.test_bot_operations import _worker_cli
from tests.test_host_install import local_install_source  # noqa: F401
from tests.test_plane_owner_connected_actions_http import active, cold, connected_actions, gateway, tmp_path  # noqa: F401
from tests.test_plane_owner_setup import _link_provider, _signin_ended, _signin_until, link_signin, setup_authority  # noqa: F401
from tests.test_plane_owner_setup_http import full_package  # noqa: F401
from tests.test_plane_owner_workspace_http import HOST, OWNER
from tests.test_plane_workspace_assertion import profile  # noqa: F401
from tests.test_replace_claude_signin import CODE, replacing  # noqa: F401
from tests.test_setup_commands import team_setup  # noqa: F401
from tests.test_task_operations import estate  # noqa: F401
from tests.test_team_bot import TEAM as SHOP, join, wanted  # noqa: F401
from tests.test_team_grows import chief, site  # noqa: F401
from tests.test_team_lead import leads  # noqa: F401
from tests.test_team_projects import running  # noqa: F401
from tests.test_team_run_choices import computer  # noqa: F401
from tests.test_stays_up import up  # noqa: F401
from tests.test_team_settings import press  # noqa: F401

READS, ACTIONS, SETUP = reads_door.PREFIX + "read/", actions_door.PREFIX, setup_door.PREFIX
#: Midnight in Berlin before the samples' own moment; a plus sign has to be written as %2B in an address.
TODAY = "finished?since=2027-01-15T00:00:00%2B01:00"
FLEET, PERSON, BOTS = "web-app", "human:sam", ("lead", "engineer", "reviewer")
DATA = "/home/claudlobby/.local/share/claudlobby-browser/data"
INSTALLED = "/home/claudlobby/.local/share/claudlobby-browser/install"


@pytest.fixture
def moment():
    moment = Moment()
    yield moment
    moment.restore()


@pytest.fixture
def owner_clock(monkeypatch):
    """The owner store's own clock, which dates every approval and card."""
    monkeypatch.setattr(OwnerAccess, "_now", lambda self: float(NOW))


# --- a team at work, read through the connected reads ----------------------------------------------

class Team:
    """The web-app team's records on one computer, written by the operations the bots run."""

    def __init__(self, root, moment, name=FLEET):
        self.root, self.moment, self.ids, self.name = root, moment, {}, name
        moment.ago(days=3)
        initialize_plane(root)
        host = ensure_host_uid(root / "state")
        self.conn = connect(db_file(root), synchronous="FULL")
        fleet_uid = resolve(self.conn, "fleet", name, now=moment.iso())
        actors = {}
        for bot in BOTS:
            moment.at += 1
            alias = f"bot:{name}/{bot}"
            actors[bot] = tasks.TaskActor(resolve_party(self.conn, alias, now=moment.iso(), fleet_uid=fleet_uid), alias)
        self.fleet = FleetConfig(name, name, "lead", display_name="Büro am Markt", mission="Build and look after the shop's website.", bots={
            "lead": BotConfig("lead", "lead", ["project-team"], mission="Plan the work and check it.",
                              manages=["engineer", "reviewer"], model="opus"),
            "engineer": BotConfig("engineer", "engineer", ["project-team"], display_name="Zoë", made_from="cast.ivo", mission="Write the code.",
                                  reports_to="lead", model="sonnet"),
            "reviewer": BotConfig("reviewer", "reviewer", ["project-team"], mission="Check every change.",
                                  reports_to="lead", model="sonnet")},
            projects={"first-project": ProjectConfig("first-project", "First project", repos=["first-project"])},
            system_defaults=SystemDefaultsConfig(enabled=False))  # a better library default is not a new answer
        lead = tasks.TaskOperationContext(Context(Paths(root=root, package=source_package()), self.fleet, {}),
                                          host, fleet_uid, actors["lead"], actors)
        self.bot = {bot: replace(lead, caller=actors[bot]) for bot in BOTS}

    def emit(self, kind, source=None, emitter="sample", **payload):
        (done,) = emit_batch(self.root, [{"event_type": kind, "emitter": emitter, "fleet": self.name,
                                          "occurred_at": self.moment.iso(), "payload": payload,
                                          **({"source_ref": source} if source else {})}])
        assert done.status in ("committed", "duplicate"), done  # duplicate: a scan that found this part unchanged

    def scan(self, library, model="sonnet"):
        """What publishing the team's configuration records, over a library of one part."""
        package = replace(source_package(), library=library, voices=library)
        paths, scan = Paths(root=self.root, package=package), uuid4().hex
        self.fleet.bots["engineer"].model = model
        rows = [("fleet", FLEET, registry_emit.fleet_payload(paths, self.fleet, None))]
        rows += [("bot", f"bot:{FLEET}/{bot}", registry_emit.bot_payload(paths, self.fleet, self.fleet.bots[bot], None))
                 for bot in BOTS]
        rows += [("project", f"{FLEET}/first-project", registry_emit.project_payload(
            paths, self.fleet, self.fleet.projects["first-project"], None))]
        rows += [("library_item", alias, payload) for alias, payload in registry_emit.library_items(paths, FLEET, None)[0]]
        for kind, alias, payload in rows:
            self.emit("registry_snapshot", entity_type=kind, entity_alias=alias, cause="generate", scan_id=scan, payload=payload)
        self.emit("declaration", event="scan_completed", subject_kind="host", subject="computer", scan_id=scan,
                  scope=FLEET, counts={}, complete=True)

    def message(self, sender, recipient, body, *, arrives=..., gives=None, reply_to=None, sent=True):
        """One message and its delivery facts: ``arrives`` is what the bot got (``None``: nothing came back yet).
        ``gives``: the assignment that it brings to its bot."""
        mid = mint_msg_id()
        self.emit("communication", msg_id=mid, sender=sender, recipient=recipient, body=body, privacy="full",
                  message_class="task_request" if gives else "chat", reply_to_msg_id=reply_to,
                  work_item_id=gives and gives.task_id, assignment_id=gives and gives.assignment_id,
                  command_type="task" if gives else None)
        wire = {"msg_id": mid, "attempt_no": 1, "carrier": "tmux", "destination": recipient}
        if sent:
            self.emit("transmission", **wire, state="pane_submitted", wire_bytes=_nbytes(body), wire_sha256=_sha(body))
        text = body if arrives is ... else arrives
        if sent and text is not None:
            self.emit("transmission", **wire, state="received", received_bytes=_nbytes(text), received_sha256=_sha(text))
        return mid

    def act(self, step, bot, *what, **words):
        """One step of a task, taken by ``bot`` under a request id of its own."""
        return step(self.bot[bot], str(uuid4()), *what, **words)

    def task(self, name, title, bot=None, **deadline):
        admitted = self.act(tasks.admit, "lead", title=title, project_key="first-project")
        self.ids[name] = admitted.task_id
        self.moment.at += 60
        return self.act(tasks.assign, "lead", admitted.task_id, bot_id=bot, **deadline) if bot else admitted

    def checkin(self, action, rationale, why):
        """The lead's own look round, as ``claudlobby checkin record`` keeps it."""
        name = mint("ck_")
        counts = {"open_tasks": 5, "stalls": 1, "unacked": 0, "issues_seen": 0, "issues_considered": 0, "knowledge_hits": 0}
        self.emit("system", f"checkin:{name}", event="checkin_decision", subject_kind="actor", subject=f"bot:{FLEET}/lead",
                  data=validate_content({
                      "prev_checkin_id": None, "inputs_seen": {**counts, "considered": [], "unavailable": []},
                      "delta": dict.fromkeys(DELTA_COUNTS, 0),
                      "action": action, "project_key": None, "rationale": rationale,
                      "raise": {"decided": action == "ask", "reason": why, "held": []}}, None, checkin_id=name))

    def heartbeat(self, bot, state, marker=None):
        self.emit("metric_sample", subject_kind="bot_instance", subject=f"bot:{FLEET}/{bot}", metric="bot.heartbeat",
                  value={"state": state, "marker_age_s": marker})

    def work(self):
        """Three days of it, oldest first: every state a task or a message can be in."""
        moment, act = self.moment, self.act
        moment.ago(hours=30)
        goal = self.message(PERSON, "bot:web-app/lead", "Build a small website for the shop.")
        done = self.task("completed", "Write the welcome page", "engineer")
        self.message("bot:web-app/lead", "bot:web-app/engineer", "Please write the welcome page.", gives=done)
        act(tasks.accept, "engineer", done.assignment_id)
        moment.ago(hours=27)
        act(tasks.complete, "engineer", done.assignment_id,
            ReportPayload("completed", summary="The welcome page is written and its test passes."))
        self.emit("system", emitter=TASK_EMITTER, event="project_merged", subject_kind="actor", subject="bot:web-app/lead",
                  data={"project": "first-project", "branch": "task/welcome-page", "task_id": done.task_id})
        self.message("bot:web-app/lead", PERSON, "The welcome page is ready.", reply_to=goal, sent=False)
        moment.ago(hours=26)
        late = self.task("overdue", "Shrink the photos", "engineer", expected_by=moment.iso(hours=2))
        act(tasks.accept, "engineer", late.assignment_id)
        moment.ago(hours=20)
        failed = self.task("failed", "Publish the site to the test address", "engineer")
        moment.ago(hours=19)
        act(tasks.fail, "engineer", failed.assignment_id,
            ReportPayload("failed", reason="The test address refused the upload: no permission."))
        moment.ago(hours=18)
        self.task("cancelled", "Add a guest book")
        act(tasks.withdraw, "lead", self.ids["cancelled"], reason="Not needed after all.")
        moment.ago(hours=6)
        blocked = self.task("blocked", "Connect the card reader", "engineer")
        act(tasks.accept, "engineer", blocked.assignment_id)
        moment.ago(hours=5, minutes=30)
        act(tasks.block, "engineer", blocked.assignment_id,
            ReportPayload("blocked", reason="The card reader's test account is closed."))
        moment.ago(hours=5)
        self.checkin("nothing", "Everything open has somebody on it.", "Nothing needs you yet.")
        active = self.task("active", "Add the contact form", "engineer", expected_by=moment.iso(hours=7))
        act(tasks.accept, "engineer", active.assignment_id)
        moment.ago(hours=4)
        asked = self.task("question", "List the shop's opening hours", "engineer")
        moment.ago(hours=3)
        merge = self.task("approval", "Add the prices page", "reviewer")
        moment.ago(hours=2)
        self.task("queued", "Pick a colour for the buttons")
        moment.ago(hours=1)
        act(tasks.progress, "engineer", active.assignment_id,
            ReportPayload("progress", summary="The form sends; checking the address is next.", percent=40))
        moment.ago(minutes=30)
        self.checkin("ask", "The opening hours page cannot be finished without an answer.", "Only you know the shop's hours.")
        act(tasks.escalate, "lead", asked.task_id, question="Is the shop open on Sundays?")
        moment.ago(minutes=20)
        act(permissions.request_permission, "lead", merge.task_id, reason="The reviewer approved it.",
            scope=git_projects.merge_scope("first-project", "task/prices-page", "b" * 40))
        moment.ago(minutes=10)
        long = "Use the darker blue for the buttons, and keep the logo on the left side of the page."
        self.message(PERSON, "bot:web-app/engineer", long, arrives=long[:40])
        moment.ago(minutes=8)
        self.message(PERSON, "bot:web-app/engineer", "Call it Opening times.", arrives="Call it opening times!")
        moment.ago(minutes=2)
        self.message(PERSON, "bot:web-app/lead", "How far along is the contact form?", arrives=None)
        for minutes in range(96, 1, -5):  # every five minutes, as keepalive does
            moment.ago(minutes=minutes)
            self.heartbeat("lead", "BUSY" if minutes > 80 else "IDLE", 5 if minutes > 80 else None)
            self.heartbeat("engineer", "BUSY" if minutes < 60 else "IDLE", 5 if minutes < 60 else None)
            if minutes > 40:
                self.heartbeat("reviewer", "IDLE")
        moment.ago(minutes=1)
        for metric, value in (("load", [0.4, 0.3, 0.3]), ("mem_available_mb", 5120), ("disk_free_gb", 81),
                              ("boot_time", moment.iso(days=-4)), ("plane_wal_bytes", 4096)):
            self.emit("metric_sample", subject_kind="host", subject="computer", metric="host." + metric, value=value)
        self.heartbeat("lead", "IDLE")
        self.heartbeat("engineer", "BUSY", 12)
        moment.at = NOW


#: The computer's live look at each bot's terminal. ``down`` is a bot that is not running; its stop record says which kind.
PANES = [{"fleet": FLEET, "bot": "lead", "status": "up", "lines": "> ", "captured_ago_s": 1.0, "focused": False,
          "no_turn": True},
         {"fleet": FLEET, "bot": "engineer", "status": "up", "lines": "Editing contact.html", "captured_ago_s": 1.0,
          "focused": False},
         {"fleet": FLEET, "bot": "reviewer", "status": "down", "lines": "", "captured_ago_s": 1.0, "focused": False}]


@contextmanager
def connected(root, profile, panes):  # noqa: F811
    """The real owner door over ``root``, signed in as its paired owner: yields ``read(suffix, **headers)``."""
    clock = [float(NOW)]
    bind_source(root)
    store = OwnerAccess.initialize(root, clock=lambda: clock[0])
    owner = store.confirm_pairing(store.begin_pairing(OWNER).token, expected_principal=OWNER)
    store.workspace().initialize(expected_owner=owner)
    app, fixture = setup_door._link_app(SimpleNamespace(access=store, clock=clock, approval=None), profile,
                                        replace(source_package(), source_revision="a" * 40))
    app.read_app.app.state.sampler._panes = panes
    store.connected().initialize(expected_owner=reads_door.approve_workspace(fixture[:5]))
    with TestClient(app, base_url=HOST) as client:
        headers = reads_door.headers(reads_door.login(client, fixture[:5])["token"])

        def read(suffix, method="GET", **changes):
            sent = {key: value for key, value in {**headers, **changes}.items() if value is not None}
            return client.request(method, READS + suffix, headers=sent)
        yield read


@pytest.fixture
def reads(tmp_path, profile, monkeypatch, moment):  # noqa: F811
    samples = Samples()

    def ask(read, case, *suffixes, **headers):
        for suffix in suffixes:
            name = suffix.split("?")[0]
            file = "reads/" + ("task" if name.startswith("tasks/") else name)
            answer = read(suffix, **headers)
            for mark, shown in (("marker_open", "\x01aaaaaaaa\x01"), ("marker_close", "\x02bbbbbbbb\x02")):
                if name == "search" and mark in answer.json()["data"]:  # random for each answer
                    samples.say(answer.json()["data"][mark], shown)
            sent = "".join(f", with {key}: {value}" for key, value in headers.items())
            samples.http(file, case, answer, "GET " + READS + suffix + sent)

    def computer(name):
        root = tmp_path / name
        root.mkdir()
        samples.say(root.resolve(), DATA)
        return root

    here = "?fleet=" + FLEET
    library = tmp_path / "library"
    (library / "expertise").mkdir(parents=True)
    (library / "expertise/project-team.md").write_text("# Project team\n")

    claude = {"state": "not_linked", "can_replace": False}  # this world has no installation to ask
    monkeypatch.setattr("claudlobby.plane.provider_signin.signin_told", lambda access, installation: dict(claude))
    new = computer("new")
    initialize_plane(new)
    ensure_host_uid(new / "state")
    with connected(new, profile, []) as read:
        ask(read, "no-team-yet", "summary", "overview", "fleets", "channel", "tasks", "waiting", TODAY, "identities", "inventory", "org",
            "utilization", "search?q=form", "grid", "presence", "trust", "stream?once=1")

    recorder = tmp_path / "recorder"  # from here on the computer's recorder is running
    recorder.touch()
    monkeypatch.setenv("PLANE_SOCKET", str(recorder))
    monkeypatch.setattr(view, "probe_daemon", lambda _: True)
    quiet = computer("quiet")
    team = Team(quiet, moment)
    monkeypatch.setattr(view, "missions", lambda root, installation: {  # this computer has no saved configuration
        FLEET: {"mission": "Keep the shop's website up to date.", "mission_more": False, "takes_bot": "yes", "takes_lead": "yes",
                "takes_off": "yes",
                "settings_change": None, "projects_change": None, "bot_change": None, "lead_change": None,
                "off_change": None}})
    claude.update(state="linked", can_replace=True)
    moment.ago(minutes=5)
    team.scan(library)
    moment.at = NOW
    with connected(quiet, profile, PANES) as read:
        ask(read, "a-team-with-no-work-yet", "overview", *(name + here for name in (
            "channel", "tasks", "utilization", "presence")))
        claude["state"] = "signed_out"
        ask(read, "claude-refused-its-sign-in", "overview")
        claude.update(state="linked", can_replace=False)  # a sign-in or an update is under way from here on
        made = [team.act(tasks.admit, "lead", title=f"Task {number + 1}", project_key="first-project").task_id for number in range(201)]
        first = read("tasks" + here)
        after = first.json()["data"]["task_page"]["next_cursor"]
        samples.say(after, "the-next-cursor-of-the-page-before")
        rest = read(f"tasks{here}&cursor={after}").json()["data"]["tasks"]

        def short(answer):
            left, cards = answer["data"]["tasks"], answer["data"]["tasks"] + rest  # both pages: every task, once
            assert len(left) == 200 and [(card["title"], card["task_id"]) for card in cards] == [
                (f"Task {number}", made[number - 1]) for number in range(201, 0, -1)]
            alike = [numbered({}, {**card, "title": ""}) for card in cards]
            assert not [line for card in alike for line in difference(alike[0], card)], "a card between is not like these"
            found = [ids(card) for card in cards]
            shared = set(found[0]).intersection(*found)
            assert len({tuple(one if one in shared else None for one in card) for card in found}) == 1, "one shares other ids"
            own = [one for card in found for one in set(card) - shared]
            assert len(own) == len(set(own)), "two cards share an id that is one card's own"
            del left[1:-1]
            return "The 198 tasks between these two are left out of data.tasks. They differ in title and ids only."

        samples.http("reads/tasks", "the-first-of-two-pages", first, "GET " + READS + "tasks" + here, short)
        ask(read, "the-second-page", f"tasks{here}&cursor={after}")
        ask(read, "nothing-finished-yet", TODAY)
        for number, task in enumerate(made[:51]):
            moment.ago(minutes=60 - number)
            given = team.act(tasks.assign, "lead", task, bot_id="engineer")
            team.act(tasks.complete, "engineer", given.assignment_id, ReportPayload("completed", summary=f"Task {number + 1} is done."))
        moment.at = NOW
        first = read(TODAY)
        after = first.json()["data"]["next_cursor"]
        samples.say(after, "the-next-cursor-of-the-page-before")

        def ends(answer):
            rows = answer["data"]["finished"]
            assert [row["task_title"] for row in rows] == [f"Task {number}" for number in range(51, 1, -1)]
            del rows[1:-1]
            return "The 48 tasks between these two are left out of data.finished."

        samples.http("reads/finished", "the-first-of-two-pages", first, "GET " + READS + TODAY, ends)
        ask(read, "the-second-page", f"{TODAY}&cursor={after}")
    team.conn.close()

    done = computer("done")
    team, shop = Team(done, moment), Team(done, moment, "shop")
    (done / "state/plane/capture.json").write_text(json.dumps({FLEET: "full", "shop": "metadata"}))

    def finish(team, title, summary, step=tasks.complete, **links):
        given = team.task(title, title, "engineer")
        report = {"summary": summary} if step is tasks.complete else {"reason": summary}
        team.act(step, "engineer", given.assignment_id,
                 ReportPayload("completed" if step is tasks.complete else "failed", **report, **links))

    moment.ago(hours=9, minutes=30)  # half past eleven in Berlin, the evening before
    finish(team, "Write the welcome page", "The welcome page is written.")
    moment.ago(hours=6)
    checked = team.task("prices", "Add the prices page", "reviewer")
    team.act(tasks.progress, "reviewer", checked.assignment_id,
             ReportPayload("progress", summary=f"APPROVE {'b' * 40}\nThe page is right and its test passes."))
    moment.ago(hours=5)
    given = team.act(tasks.reassign, "lead", checked.task_id, bot_id="engineer", reason="Checked. Please put it in.")
    pull = "https://github.com/example/first-project/pull/7"
    team.act(tasks.complete, "engineer", given.assignment_id, ReportPayload(
        "completed", summary="The prices page is in, with all twelve prices.", pr_url=pull, pr_role="authored",
        artifacts=("https://shop.example.test/prices",), issues=("https://github.com/example/first-project/issues/3",)))
    moment.ago(hours=4)
    finish(shop, "Count the stock", "Forty-one boxes.")
    moment.ago(hours=3)
    finish(team, "Compare three ways to take orders", "I compared three ways to take orders. " * 12)
    moment.ago(hours=2)
    finish(team, "Publish the site to the test address", "The test address refused the upload: no permission.", tasks.fail)
    moment.at = NOW
    with connected(done, profile, PANES) as read:
        ask(read, "since-midnight", TODAY)
        ask(read, "one-team", TODAY + "&fleet=shop")
        ask(read, "what-failed", TODAY + "&state=failed")
        ask(read, "a-time-without-a-zone", "finished?since=2027-01-15T00:00:00")
        emit_batch(done, [{"event_type": "system", "emitter": tasks.TASK_EMITTER, "fleet": "shop", "payload": {
            "event": "task_moved", "subject_kind": "fleet", "subject": "shop", "data": {"task_id": "not a move"}}}])
        ask(read, "a-team-it-cannot-read-in-full", TODAY)
    team.conn.close(), shop.conn.close()

    broken = computer("broken")
    team, shop = Team(broken, moment), Team(broken, moment, "shop")
    hourly, units = {FLEET: True, "shop": True}, []
    monkeypatch.setattr(problems_read, "_teams", lambda *_: hourly)
    monkeypatch.setattr("claudlobby.failed_units.read_failed_units", lambda *_, **__: {"units": units})

    def checked(which, *rows, **ago):
        moment.ago(**ago)
        run = key_check.Run(broken)
        run.context.fleet = SimpleNamespace(name=which.name, manager="lead", bots=which.fleet.bots)
        run(key_check.check(*rows), datetime.fromtimestamp(moment.at, timezone.utc))
        moment.at = NOW

    key, dead = key_check.row, problem_rows.dead
    checked(team, key(bot="engineer", level="host"), hours=3)
    checked(shop, key(bot="lead", level="host"), hours=3)
    with connected(broken, profile, PANES) as read:
        ask(read, "every-key-works", "keys")
        ask(read, "nothing-failed", "jobs")
        checked(team, dead(bot="engineer", level="host"), key(bot="lead"), hours=2)
        checked(shop, dead(bot="lead", level="host"), hours=1, minutes=55)
        checked(team, dead(bot="engineer", level="host"), dead(bot="lead", level="", key="SENTRY_AUTH_TOKEN", service="sentry",
                                                              result="missing"),
                key(bot="reviewer", key="NOTION_TOKEN", service="notion", result="no_answer"),
                key(bot="lead", key="POSTHOG_API_KEY", service="posthog"),
                key(bot="lead", key="NEWSLETTER_KEY", service="newsletter", result="unknown", checked=False), minutes=48)
        ask(read, "one-key-that-two-teams-use", "keys")
        ask(read, "one-team", "keys?fleet=shop")
        hourly["shop"] = False
        ask(read, "a-check-that-is-off", "keys")
        problem_rows.half_a_record(broken, "shop", moment.iso())
        ask(read, "a-team-it-cannot-read-in-full", "keys")
        units += [problem_rows.failed("claudlobby-disk-monitor.service"), problem_rows.between_starts("claudlobby-plane-daemon.service"),
                  problem_rows.failed("com.example.shop.creds-check.service", "fleet", "shop")]
        ask(read, "jobs-that-failed", "jobs")
        monkeypatch.setattr("claudlobby.failed_units.read_failed_units", problem_rows.refuses(OSError("gone")))
        ask(read, "it-cannot-tell", "jobs")
    team.conn.close(), shop.conn.close()

    # A team's connectors are listed by a process that the read starts for each answer. Here the team is the one of
    # ``tests/fixtures/key_crew.py``, with its real files, levels and records and a catalog of five services, and what
    # that process would print is made in this one.
    at_crew = tmp_path / "crew"
    crewed = at_crew / "root"
    crewed.mkdir(parents=True)
    samples.say(crewed.resolve(), DATA)
    initialize_plane(crewed)
    ensure_host_uid(crewed / "state")
    catalog = tmp_path / "catalog"
    for name, title, needs in (
            ("github", "GitHub MCP", {"GITHUB_PAT": True}),
            ("github-app", "GitHub MCP (App identity)", dict.fromkeys(GITHUB_APP_ENV_VARS, True)),
            ("linear", "Linear MCP", {KEY: True}), ("notion", "Notion MCP", {"NOTION_TOKEN": True}),
            ("railway", "Railway", {"RAILWAY_TOKEN": True, "RAILWAY_PROJECT_ID": False})):
        (catalog / "connectors" / name).mkdir(parents=True)
        (catalog / "connectors" / name / "connector.yaml").write_text(f"title: {title}\nkeys:\n" + "".join(
            f"  {key}:\n    description: A value of this service\n    secret: {str(secret).lower()}\n"
            for key, secret in needs.items()))
    (catalog / "tools/report").mkdir(parents=True)
    with monkeypatch.context() as staged:
        crew = Crew(at_crew, "http://127.0.0.1:9", staged.setattr, staged.setenv)
        crew.paths = crew.contexts[0].paths = replace(crew.paths, package=replace(crew.paths.package, library=catalog))
        staged.setattr(problems_read, "_teams", lambda *_: {CREW: True})

        def listed(root, _package, fleet, until):
            printed = io.StringIO()
            with redirect_stdout(printed):
                failed = cli(["--root", str(root), "--fleet", fleet, "connector", "keys", "list", "--json", "--for-screen"])
            return None if failed else printed.getvalue().encode()

        def tested(*rows, **ago):
            moment.ago(**ago)
            key_problems.report(SimpleNamespace(fleet=crew.fleet, paths=crew.paths), key_check.check(*rows),
                                now=datetime.fromtimestamp(moment.at, timezone.utc))
            moment.at = NOW

        staged.setattr(connectors_read, "_printed", listed)
        linear = [key_check.row(bot=bot) for bot in ("tester", "writer")]
        for bot in ("tester", "writer"):
            crew.fleet.bots[bot].connectors = [ConnectorEntry("linear")]
        tested(*linear, hours=3)
        with connected(crewed, profile, []) as read:
            its = "connectors?fleet=" + CREW
            ask(read, "a-team-whose-keys-work", its)
            crew.fleet.bots["lead"].connectors = [ConnectorEntry("railway")]
            crew.needs["lead"] = [decl("RAILWAY_TOKEN", "mcp/railway")]
            crew.level.write_text(BEFORE + "RAILWAY_TOKEN=made-up-railway-token\n")
            crew.started("lead")
            ask(read, "a-key-that-was-never-tested", its)
            railway = key_check.row(bot="lead", key="RAILWAY_TOKEN", service="railway")
            tested(*(replace(row, result="rejected", detail="HTTP 401") for row in linear), railway, minutes=50)
            ask(read, "a-key-with-an-open-problem", its)
            ask(read, "the-team-of-reads-connectors", "keys?fleet=" + CREW)
            crew.level.write_text(crew.level.read_text().replace(OLD_KEY, NEW_KEY))
            crew.started("writer")
            tested(*linear, railway, minutes=10)
            ask(read, "a-bot-that-runs-with-another-value", its)

            def only(*shown, rest_as_in):
                before = read(its).json()["data"]

                def short(answer):
                    rest = {part: held for part, held in answer["data"].items() if part not in shown}
                    assert rest == {part: before[part] for part in rest}
                    for part in rest.keys() - {"fleet"}:
                        del answer["data"][part]
                    return (f"Only {' and '.join('data.' + part for part in shown)} {'is' if len(shown) == 1 else 'are'} shown. "
                            f"The other parts are as in {rest_as_in}.")
                return short

            only_github = only("github", rest_as_in="a-bot-that-runs-with-another-value")

            (crew.paths.fleet_config_dir / "keys").mkdir()
            (crew.paths.fleet_config_dir / "keys/github-app.pem").write_text("made-up\n")
            for case, lines in (("github-waits-for-its-repositories", "GITHUB_APP_ID=1234567\nGITHUB_APP_PRIVATE_KEY_PATH="
                                 f"{crew.paths.fleet_config_dir}/keys/github-app.pem\n"),
                                ("github-linked-and-unused", "GITHUB_APP_INSTALLATION_ID=7654321\n")):
                crew.level.write_text(crew.level.read_text() + lines)
                samples.http("reads/connectors", case, read(its), "GET " + READS + its, only_github)
            crew.fleet.bots["writer"].connectors.append(ConnectorEntry("github", server=False, login=APP))
            crew.needs["writer"] = [*crew.needs["writer"], *needed_by_the_app()]
            crew.started("writer")
            ask(read, "github-in-use", its)
            the_rest = only("other_keys", "cannot_tell", rest_as_in="github-in-use")
            lead = crew.fleet.bots["lead"]
            lead.channels, lead.telegram = ["telegram"], TelegramConfig(handle="crew_lead_bot")
            (crew.home / ".claude/channels/telegram-crew_lead_bot").mkdir(parents=True)
            (crew.home / ".claude/channels/telegram-crew_lead_bot/.env").write_text("TELEGRAM_BOT_TOKEN=made-up-token\n")
            crew.needs["writer"] = Declared(crew.needs["writer"])
            crew.needs["writer"].unread["report"] = "made-up words of a file that can't be read"
            samples.http("reads/connectors", "a-key-of-no-connector", read(its), "GET " + READS + its, the_rest)
            ask(read, "no-team-named", "connectors")
            ask(read, "not-a-team-of-this-computer", "connectors?fleet=shop")
            staged.setattr(connectors_read, "_printed", lambda *_: None)
            ask(read, "it-cannot-tell", its)

    busy = computer("busy")
    team = Team(busy, moment)
    team.scan(library)
    moment.ago(days=2)
    team.scan(library, model="opus")
    team.work()
    last = team.conn.execute("SELECT max(ingest_seq) FROM ingest_ledger").fetchone()[0]
    panes = list(PANES)
    with connected(busy, profile, panes) as read:
        ask(read, "a-team-at-work", "summary", "overview", "fleets", "waiting", *(name + here for name in (
            "channel", "tasks", "identities", "inventory", "org", "utilization", "grid", "presence")),
            "equipment?alias=bot:web-app/engineer", "search?q=form&fleet=web-app", "trust", f"stream?cursor={last - 3}&once=1")
        for state in ("completed", "active", "failed", "blocked", "overdue", "cancelled", "queued", "question", "approval"):
            ask(read, state, f"tasks/{team.ids[state]}{here}")
        ask(read, "no-record-of-that-bot", "equipment?alias=bot:web-app/designer")
        ask(read, "a-short-page", "channel?fleet=web-app&limit=1")
        ask(read, "no-such-task", f"tasks/wi_{'f' * 32}{here}")
        ask(read, "no-team-named", f"tasks/{team.ids['active']}")
        ask(read, "a-page-that-lapsed", "tasks?fleet=web-app&cursor=an-old-cursor")
        ask(read, "no-words", "search?q=")
        ask(read, "coming-back", f"stream?cursor={last - 3}&once=1", **{"Last-Event-ID": str(last - 1)})

        def refuse(case, suffix, **more):
            samples.http("reads/refusals", case, read(suffix, **more), f"{more.get('method', 'GET')} {READS}{suffix}")

        refuse("an-unknown-question", "tasks?team=web-app")
        refuse("an-unknown-read", "bots")
        refuse("a-number-that-is-not-one", "channel?limit=ten")
        refuse("no-bot-named", "equipment")
        refuse("no-session", "tasks", Authorization=None)
        refuse("another-website", "tasks", Origin="https://other.example.test")
        refuse("a-write", "tasks", method="POST")
        refuse("no-such-team", "tasks?fleet=shop")
        with monkeypatch.context() as slow:
            slow.setattr(view, "_QUERY_SECONDS", -1.0)
            ask(read, "the-records-are-slow", f"stream?cursor={last}&once=1")
            refuse("the-records-are-slow", "tasks" + here)
            refuse("the-records-are-slow-overview", "overview")
            refuse("the-records-are-slow-presence", "presence" + here)
        for bot in BOTS:
            folder = busy / "local" / FLEET / "runtime/bots" / bot
            (folder / "data").mkdir(parents=True)
            (folder / "bot.conf").write_text(f"BOT_SERVICE=com.example.sample.{bot}\n")
        marks = busy / "local" / FLEET / "runtime/bots"
        (marks / "engineer/data/.turn-open").touch()
        came = marks / "engineer/data/.turn-input"
        came.touch()
        os.utime(came, (NOW - 45, NOW - 45))
        ended = marks / "lead/data/.turn-ended"
        ended.touch()
        os.utime(ended, (NOW - 600, NOW - 600))
        ask(read, "a-team-in-the-middle-of-a-step", "presence" + here)
        label, asked = "com.example.sample.engineer", (NOW - 240) * 10**9
        (busy / "state").mkdir(exist_ok=True)
        # Its turn is over and a command it started runs on: a turn still open would come first.
        (marks / "engineer/data/.turn-open").unlink()
        came.unlink()
        over = marks / "engineer/data/.turn-ended"
        over.touch()
        os.utime(over, (NOW - 60, NOW - 60))
        panes[:] = [{**pane, "lines": "> ", "no_turn": True} if pane["bot"] == "engineer" else pane for pane in PANES]
        stop_request.ask(busy, label, request_id="1", fleet=FLEET, bot="engineer", mode="after_step",
                         by="operator", now_ns=asked)
        stop_request.looked(busy, label, request_id="1", waits_for="background_command", waits_on="npm",
                            now_ns=(NOW - 20) * 10**9)
        ask(read, "a-bot-that-is-stopping", "presence" + here)
        stop_request.request_path(busy, label).write_text("{")
        ask(read, "a-bot-whose-stop-cannot-be-read", "presence" + here)
        stop_request.cancel(busy, label, by="operator")
        over.unlink()
        panes[:] = PANES
        refused = marks / "engineer/data/.signed-out"
        refused.write_text(f"{NOW - 1200}\n")
        ask(read, "a-bot-signed-out-of-claude", "presence" + here)
        panes[:] = [{**pane, "status": "down", "lines": ""} for pane in PANES]  # last: every terminal is gone
        (folder / "data/.stopped").write_text("half a rec")
        ask(read, "a-team-that-crashed", "presence" + here)
        for number, bot in enumerate(BOTS):
            write_stop(busy / "local" / FLEET / "runtime/bots" / bot, by="operator", reason="Back on Monday.",
                       request_id=f"stop-{number}", now=NOW - 3600 + number)
        ask(read, "a-team-stopped-on-purpose", "presence" + here)
        proof = json.loads(team.conn.execute("SELECT detail FROM events WHERE event='permission_requested'").fetchone()[0])
        (busy / "state/requests" / team.bot["lead"].fleet_uid / f"{proof['operation_request_id']}.json").write_text("{")
        ask(read, "a-team-it-cannot-read-in-full", "waiting")
        db_file(busy).rename(busy / "moved.db")
        refuse("the-records-cannot-be-read", "tasks" + here)
    team.conn.close()

    goals = computer("goals")
    team = Team(goals, moment)

    def goal(title):
        return workstream_operations.apply(team.bot["lead"], "open", {"title": title, "id": None, "project": "first-project",
                                           "owner": None, "next": None}, request_id=str(uuid4())).workstream_ids[0]

    def finish(name, words):
        moment.at += 3600
        team.act(tasks.accept, "engineer", team.ids[name + "_given"])
        moment.at += 3600
        team.act(tasks.complete, "engineer", team.ids[name + "_given"], ReportPayload("completed", summary=words))

    def give(name, title, toward):
        moment.at += 60
        task = team.act(tasks.admit, "lead", title=title, project_key="first-project", workstream_id=toward).task_id
        given = team.act(tasks.assign, "lead", task, bot_id="engineer")
        team.ids.update({name: task, name + "_given": given.assignment_id})
    moment.ago(days=2)
    photos = goal("Photos that load at once")
    give("small", "Shrink the photos", photos)
    finish("small", "Every photo is under 200 KB.")
    moment.ago(hours=9)
    booking = goal("Customers book online")
    give("form", "Write the booking form", booking)
    give("text", "Confirm a booking by email", booking)
    give("days", "List the days we are closed", booking)
    finish("form", "The form takes a day, a time and a name.")
    team.act(tasks.escalate, "lead", team.ids["days"], question="Are you closed on public holidays?")
    moment.ago(hours=1)
    goal("A page for each season")
    moment.at = NOW
    with connected(goals, profile, PANES) as read:
        ask(read, "a-team-with-goals", "tasks" + here)
        ask(read, "a-task-of-a-goal", f"tasks/{team.ids['form']}{here}")
        ask(read, "a-task-of-a-closed-goal", f"tasks/{team.ids['small']}{here}")
    team.conn.close()
    return samples


# --- a person's message, nudge or comment, sent through the connected actions --------------------------

@pytest.fixture
def actions(connected_actions, monkeypatch):  # noqa: F811
    samples, door = Samples(), connected_actions
    for real, shown in (("example", FLEET), ("manager", "lead"), ("worker", "engineer")):
        samples.name(real, shown)

    def ask(file, case, operation, body, **headers):
        answer = actions_door.post(door, operation, body, **headers)
        samples.http("actions/" + file, case, answer, {"post": ACTIONS + operation, "body": body})
        return answer.json()

    def fresh(row):
        return {**row, "request_id": str(uuid4()), "submitted_at": "2027-01-15T08:00:00.000Z"}

    room, words = {"room": "example"}, "Please do the contact form first."
    ask("message", "not-allowed", "context", room)
    with monkeypatch.context() as launching:  # an older guided setup's own finish, which is not run here
        launching.setattr(OwnerAccess, "messages_pending", lambda self, fleet: True)
        ask("message", "an-older-guided-launch-is-finishing", "context", room)
    actions_door.allow(door, "message")
    ask("message", "who-can-get-one", "context", room)
    row = fresh(actions_door.row(door, "message"))
    with monkeypatch.context() as wire:
        actions_door.receiver(wire)
        ask("message", "delivered", "send", {**row, "body": words})
        ask("message", "delivered-receipt", "receipt", row)
        ask("message", "sent-again-with-other-words", "send", {**row, "body": "Something else."})
    with monkeypatch.context() as wire:
        actions_door.receiver(wire, received=False)
        wire.setattr(application_messages, "_RECEIPT_WAIT_S", 0)  # none will come
        row = fresh(row)
        ask("message", "recorded", "send", {**row, "body": words})
        ask("message", "recorded-receipt", "receipt", row)
    with monkeypatch.context() as wire:
        kept = message_operations.send_message
        wire.setattr(message_operations, "send_message", lambda *args, **more: kept(
            *args, **more, transport=lambda *_, **__: TransportOutcome("failed"), clear=lambda *_, **__: None))
        wire.setattr(message_operations, "read_recipient_box", lambda *_, **__: None)
        wire.setattr(application_messages, "_RECEIPT_WAIT_S", 0)
        row = fresh(row)
        ask("message", "recorded-and-the-send-failed", "send", {**row, "body": words})
        ask("message", "recorded-and-the-send-failed-receipt", "receipt", row)
    with monkeypatch.context() as wire:
        def lost(*_, **__):
            raise OSError("the terminal went away")
        wire.setattr(message_operations, "send_message", lost)
        row = fresh(row)
        ask("message", "unknown", "send", {**row, "body": words})
        ask("message", "unknown-receipt", "receipt", row)
    with monkeypatch.context() as wire:
        actions_door.receiver(wire)
        engine = door.app.connected_actions.actions
        run, row = engine.operation, fresh(row)

        def cut(*args):
            run(*args)
            raise OSError("the answer was lost after the send")
        wire.setattr(engine, "operation", cut)
        ask("message", "no-answer-after-it-started", "send", {**row, "body": words})
        wire.setattr(engine, "operation", run)
        ask("message", "the-receipt-that-settles-it", "receipt", row)
    row = fresh(row)
    ask("message", "nothing-to-prepare", "prepare", {**row, "body": words})
    ask("message", "a-field-too-many", "send", {**row, "body": words, "colour": "blue"})
    ask("message", "no-session", "send", {**row, "body": words}, Authorization="Bearer none")
    ask("message", "an-unknown-operation", "delete", row)
    door.access.revoke_messages(expected_owner=door.owner, fleet_uid=door.ctx.fleet_uid)
    ask("message", "no-longer-allowed", "send", {**row, "body": words})
    for kind, words in (("nudge", "Is this still moving?"), ("feedback", "The page reads well. Please use the darker blue.")):
        ask(kind, "not-allowed", "context", {**room, "kind": kind})
        actions_door.allow(door, kind)
        ask(kind, "who-can-get-one", "context", {**room, "kind": kind})
        row = fresh(actions_door.row(door, kind))
        with monkeypatch.context() as wire:
            actions_door.receiver(wire)
            ready = ask(kind, "prepared", "prepare", {**row, "body": words})
            ask(kind, "delivered", "send", {**ready, "body": words})
            ask(kind, "delivered-receipt", "receipt", ready)
        other = {**row["target"], "task_id": "wi_" + "f" * 32}
        ask(kind, "no-such-task", "prepare", {**fresh(row), "target": other, "body": words})
    return samples


# --- a pass for the window that takes a key -----------------------------------------------------------------

@pytest.fixture
def key_window(connected_actions, monkeypatch):  # noqa: F811
    samples, door = Samples(), connected_actions
    samples.name("example", FLEET)

    def ask(case, token=door[8], **row):
        body = {"fleet": "example", **({} if "link" in row else {"bot": None, "key": "LINEAR_API_KEY"}), **row}
        answer = door.client.post(owner_key_window.PASS_PATH, json=body, headers=session_headers(token))
        if answer.status_code == 200:
            samples.say(answer.json()["pass"], "p" * 43)
        samples.http("actions/key-window", case, answer, {"post": owner_key_window.PASS_PATH, "body": body})

    ask("for-one-key-of-a-team")
    ask("for-one-bot-alone", bot="lead")
    ask("for-several-keys", key=None)
    ask("for-a-github-app", link="github")
    ask("a-field-too-many", computer="https://studio.example.ts.net")
    ask("over-the-websites-page", token=issue(door.access, door.owner.principal, lent=True).token)
    ask("no-session", token="none")
    with monkeypatch.context() as broken:
        def lost(*_, **__):
            raise OSError("the disk went away")
        broken.setattr(door.app.key_pass, "_source", lost)
        ask("the-computer-can-not-say")
    return samples


# --- a person's answer to a bot's question ----------------------------------------------------------------

@pytest.fixture
def question_answers(connected_actions, moment, monkeypatch):  # noqa: F811
    samples, door = Samples(), connected_actions
    for real, shown in (("example", FLEET), ("manager", "lead"), ("worker", "engineer")):
        samples.name(real, shown)
    root, ctx = door.adapter.root, door.ctx
    samples.say(root.resolve(), DATA)
    samples.say("fleet=example", "fleet=" + FLEET)
    lead = replace(ctx, caller=ctx.bots["manager"], caller_fleet_uid=ctx.fleet_uid)
    team = dict(expected_owner=door.owner, fleet_uid=ctx.fleet_uid)

    def ask(case, operation, body):
        answer = actions_door.post(door, operation, body)
        samples.http("actions/answer", case, answer, {"post": ACTIONS + operation, "body": body})
        return answer.json()

    def read(name, case, suffix):
        answer = door.client.get(READS + suffix, headers={
            "Origin": actions_door.ORIGIN, "Authorization": "Bearer " + door[8]})
        samples.http("reads/" + name, case, answer, "GET " + READS + suffix)

    def question(words, title="Write the opening times page"):
        """A new task with one question on it, and the press that answers it."""
        moment.at += 60
        task = tasks.admit(lead, str(uuid4()), title=title).task_id
        done = tasks.escalate(lead, str(uuid4()), task, question=words)
        with closing(connect_ro(db_file(root))) as conn:
            asked = [item.event_id for item in list_task_escalations(conn, fleet_uid=ctx.fleet_uid).items
                     if item.task_id == done.task_id]
        return {"request_id": str(uuid4()), "kind": "answer", "scope": told["scope"], "submitted_at": moment.iso(),
                "target": {"recipient": lead.caller.uid, "task_id": task, "question_id": asked[-1]}}

    room, yes = {"room": "example", "kind": "answer"}, {"body": "Yes, until noon."}
    actions_door.allow(door, "message")
    ask("not-allowed", "context", room)
    actions_door.allow(door, "answer")
    told = ask("may-answer", "context", room)
    with monkeypatch.context() as wire:
        actions_door.receiver(wire)
        first = question("Is the shop open on Sundays?")
        ask("answered", "send", {**first, **yes})
        ask("answered-receipt", "receipt", first)
        ask("pressed-again", "send", {**first, **yes})
        answers_to_send.note(root, "example", first["target"]["question_id"], "manager")
        for case, word in (("an-update-holds-it", "held"), ("nobody-can-say-whether-it-arrived", "unknown")):
            with monkeypatch.context() as staged:
                staged.setattr(application_questions, "answer_reached", lambda *_, _word=word, **__: (_word, lead.caller.uid))
                ask(case, "receipt", first)
        answers_to_send.forget(root, "example", first["target"]["question_id"])
        ask("the-same-press-with-other-words", "send", {**first, "body": "No."})
        ask("already-answered", "send", {**first, "request_id": str(uuid4()), "body": "No."})
        gone = question("Which photo goes on top?")
        ask("too-long", "send", {**gone, "body": "a" * 4001})
        with monkeypatch.context() as held:
            def busy(*_, **__):
                raise task_questions.TaskBusyError("being changed")
            held.setattr(task_questions, "answer_question", busy)
            ask("busy", "send", {**gone, **yes})
        with monkeypatch.context() as broken:
            def lost(*_, **__):
                raise OSError("the disk went away")
            broken.setattr(task_questions, "answer_question", lost)
            ask("unknown", "send", {**gone, **yes})
        with monkeypatch.context() as unproven:
            unproven.setattr(task_questions, "_asker", lambda *_: None)
            ask("not-proven", "send", {**gone, **yes})
        task_questions.withdraw_question(lead, str(uuid4()), gone["target"]["question_id"])
        ask("taken-back", "send", {**gone, **yes})
        ask("no-such-question", "send", {**gone, "target": {**gone["target"], "question_id": "ev_" + "f" * 32}, **yes})
    with monkeypatch.context() as wire:
        kept = message_operations.send_message
        wire.setattr(message_operations, "send_message", lambda *args, **more: kept(
            *args, **more, transport=lambda *_, **__: TransportOutcome("failed", reason=SESSION_ABSENT),
            clear=lambda *_, **__: None))
        wire.setattr(message_operations, "read_recipient_box", lambda *_, **__: None)
        wire.setattr(message_transport, "place_for_a_message", lambda *_, **__: "unknown")
        waits = question("Shall the page show the holidays?")
        ask("saved-and-the-bot-is-stopped", "send", {**waits, **yes})
        wire.setattr(message_transport, "place_for_a_message", lambda *_, **__: "menu")
        ask("saved-and-the-bot-shows-a-menu", "receipt", waits)
        read("channel", "what-a-person-answered", "channel?fleet=example")
        read("task", "an-answer-that-waits", f"tasks/{waits['target']['task_id']}?fleet=example")
        ended = question("Shall the page have a map?")
        actions_door.post(door, "send", {**ended, **yes})
        tasks.withdraw(lead, str(uuid4()), ended["target"]["task_id"], reason="Not needed after all.")
        ask("the-task-ended-first", "receipt", ended)
        stuck = question("Shall the page show the staff?")
        actions_door.post(door, "send", {**stuck, **yes})
        answers_to_send.note(root, "example", stuck["target"]["question_id"], answers_to_send.STUCK)
        ask("it-can-not-be-sent-any-more", "receipt", stuck)
        door.access.revoke_answers(**team)
        ask("no-longer-allowed", "send", {**waits, **yes})
        actions_door.allow(door, "answer")
        told = actions_door.post(door, "context", room).json()  # its own words are in "may-answer"
        ask("saved-and-the-permission-was-removed", "receipt", {**waits, "scope": told["scope"]})
    (root / "state/plane/capture.json").write_text(json.dumps({"*": "metadata"}))
    with monkeypatch.context() as stopped:
        for module in (application_questions, owner_answers):
            stopped.setattr(module, "runs", lambda *_: False)
        private = question("Which price do we show?")
        ask("start-the-team-first", "send", {**private, **yes})
        read("waiting", "a-team-that-keeps-no-words-is-stopped", "waiting?fleet=example")
    return samples


# --- setting a computer up -----------------------------------------------------------------------------

TOKEN_LINE = "export CLAUDE_CODE_OAUTH_TOKEN='sk-ant-oat01-" + "x" * 80 + "'\n"


@contextmanager
def setup_session(samples, access, clock, profile, approval):  # noqa: F811
    """The setup door for a computer whose session can only set it up: yields ``ask`` and the app."""
    app, fixture = setup_door._link_app(SimpleNamespace(access=access, clock=clock, approval=approval), profile)
    with TestClient(app, base_url=HOST) as client:
        token = setup_door.session(client, fixture)["token"]

        def ask(file, case, operation, body=None, *, short=None, token=token, **headers):
            answer = setup_door.post(client, operation, token, body, headers)
            samples.http("setup/" + file, case, answer, {"post": SETUP + operation, "body": body or {}}, short)
            return answer.json()
        yield ask, app


@pytest.fixture
def setup(setup_authority, full_package, profile, tmp_path, monkeypatch):  # noqa: F811
    from claudlobby import git_update
    samples = Samples()
    store, access, repository, _, clock, _ = setup_authority
    home = (tmp_path / "home").resolve()
    (home / "website").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    for real, shown in ((home, "/home/claudlobby"), (access.root.resolve(), DATA), (repository.installation, INSTALLED),
                        ("example-org/shop", "example-org/website"), ("x" * 2001, "(a goal of 2,001 characters)")):
        samples.say(real, shown)
    samples.name("shop", FLEET)

    composed, compose = [], starter_team.starter_instructions
    monkeypatch.setattr(starter_team, "starter_instructions", lambda *args: composed.append(compose(*args)) or composed[-1])

    def first_words(answer):  # a better sentence in the library is not a new answer
        assert answer == composed[-1] and len(answer["text"]) > 10_000, "not the text the computer composed, whole"
        answer["text"] = answer["text"].split("\n", 1)[0] + "\n"
        return "text is the bot's whole instructions, tens of thousands of characters; only its first line is here."

    env = access.root / ".env"
    env.write_text("export ROUTE=private\n")
    env.chmod(0o600)
    with setup_session(samples, access, clock, profile, repository) as (ask, app):
        ask("state", "a-new-computer", "state")
        (access.root / "state/config.json").write_text("{")
        ask("state", "the-team-list-cannot-be-read", "state")
        (access.root / "state/config.json").unlink()
        ask("team", "before-anything-starts", "team")
        ask("instructions", "a-bot-s-instructions", "instructions", {"bot": "lead"}, short=first_words)
        ask("instructions", "no-such-bot", "instructions", {"bot": "designer"})
        ask("projects", "no-team-yet", "projects")
        ask("context", "nothing-approved", "context")
        team_run._linux(monkeypatch)
        with monkeypatch.context() as started:
            started.setattr(owner_source, "start_state", lambda *_: "started")
            ask("state", "started-and-claude-not-linked", "state")
            env.write_text(TOKEN_LINE)
            ask("state", "claude-linked", "state")
            env.write_text("export ROUTE=private\n")
        app.connected_setup.engine.store.allow(repository)
        ask("context", "approved-for-a-repository", "context")
        store.revoke(repository)
        ask("context", "an-approval-taken-back", "context")
        local = store.candidate(OWNER, template="local-project", fleet="shop", repository=None,
                                project_directory=str(home / "website"), install_directory=repository.install_directory)
        app.connected_setup.engine.store.allow(local)
        ask("context", "approved-for-a-folder", "context")
        goal = {"generation": local.generation, "goal": "Build a small website."}
        ask("preview", "a-goal-that-is-too-long", "preview", {**goal, "goal": "x" * 2001})
        plan = ask("preview", "prepared", "preview", goal)
        ask("context", "a-plan-is-ready", "context")
        ask("team", "once-something-is-planned", "team")
        request = setup_door.binding(plan)
        monkeypatch.setattr(git_update, "apply_or_continue", lambda installation, *, expected_request_id: {
            "update": git_update.read_update(installation), "dispatch": "submitted"})
        ask("launch", "a-field-that-is-wrong", "launch", {**request, "request_id": "the-first-one"})
        with monkeypatch.context() as busy:
            busy.setattr(app.connected_setup, "_workers", set(range(8)))
            ask("launch", "eight-jobs-already-run", "launch", request)
        ask("launch", "launched", "launch", request)
        ask("receipt", "the-same-launch", "receipt", request)
        ask("receipt", "another-request", "receipt", {**request, "request_id": str(uuid4())})
        ask("context", "launched", "context")
        ask("refusals", "no-session", "state", token="A" * 43)
        ask("refusals", "a-field-too-many", "state", {"room": "x"})
        ask("refusals", "an-unknown-operation", "teams")
        ask("refusals", "another-website", "state", Origin="https://other.example.test")
    return samples


@pytest.fixture
def projects(setup_authority, full_package, profile, tmp_path, monkeypatch):  # noqa: F811
    samples = Samples()
    _, access, grant, _, clock, _ = setup_authority
    computer = setup_door._computer(tmp_path, monkeypatch, access)
    samples.say(computer.home, "/home/claudlobby")
    first, notes = (projects_read.shared(computer.home, name) for name in ("first-project", "notes"))
    computer.team(FLEET, [projects_read.local_entry(first, "first-project"),
                          {"name": "website", "origin": {"github": "example-org/website"}}])
    projects_read.clone(first, computer.bot(FLEET, "lead") / "projects/first-project")
    projects_read.clone(notes, computer.bot(FLEET, "engineer") / "projects/first-project")
    with setup_session(samples, access, clock, profile, grant) as (ask, _):
        ask("projects", "a-team-with-two-projects", "projects")
        ask("instructions", "once-a-team-is-set-up", "instructions", {"bot": "lead"})
        computer.record = {"request_id": str(uuid4()), "phase": "quiesce", "mission_edit": {"kind": "projects", "fleet": FLEET}}
        ask("projects", "while-a-change-runs", "projects")
        ask("state", "while-a-project-change-runs", "state")
    return samples


class Turns:
    """Stands in for ``select`` in the sign-in's worker, which looks at Claude's program once each time round:
    held, the worker waits there, and what the door answers does not depend on how fast the program was."""

    def __init__(self):
        self.free, self.waiting, self.turn = threading.Event(), threading.Event(), threading.Semaphore(0)
        self.free.set()

    def __enter__(self):
        return self

    def __exit__(self, *_):  # a worker still held would keep the app from closing after a failure
        self.free.set()

    def select(self, *args):
        if not self.free.is_set():
            self.waiting.set()
            while not self.free.is_set() and not self.turn.acquire(timeout=.01):
                pass
        return select.select(*args)

    def hold(self):
        self.waiting.clear()
        self.free.clear()

    def reached(self):
        assert self.waiting.wait(8), "the sign-in's worker never came round"

    def once(self):
        self.waiting.clear()
        self.turn.release()
        self.reached()


@pytest.fixture
def signin(link_signin, profile, monkeypatch):  # noqa: F811
    samples, turns = Samples(), Turns()
    team_run._linux(monkeypatch)
    monkeypatch.setattr(provider_signin, "select", turns)
    samples.say(link_signin.access.root.resolve(), DATA)
    with setup_session(samples, link_signin.access, link_signin.clock, profile, link_signin.approval) as (ask, app), turns:
        def attempt():
            return {"generation": link_signin.approval.generation, "attempt_id": str(uuid4())}

        def until(args, state):
            turns.free.set()
            _signin_until(app.connected_setup.engine, link_signin.approval, link_signin.reader, args["attempt_id"], state)

        ask("signin", "state-once-approved", "state")
        args = attempt()
        turns.hold()
        ask("signin", "begun", "signin-begin", args)
        until(args, "waiting")
        ask("signin", "waiting-for-the-code", "signin-status", args)
        ask("signin", "state-while-waiting", "state")
        ask("signin", "a-second-attempt-at-once", "signin-begin", attempt())
        ask("signin", "a-code-that-is-not-one", "signin-code", {**args, "code": "not-a-code"})
        ask("signin", "cancelled", "signin-cancel", args)
        ask("signin", "state-once-cancelled", "state")
        args = attempt()
        turns.hold()
        ask("signin", "begun-again", "signin-begin", args)
        until(args, "waiting")
        turns.hold()
        turns.reached()
        ask("signin", "code-sent", "signin-code", {**args, "code": "accepted#" + "b" * 32})
        turns.once()
        ask("signin", "code-taken", "signin-status", args)
        until(args, "connected")
        app.connected_setup.engine.signin._thread.join(30)  # its lease is closed just after the last word
        ask("signin", "connected", "signin-status", args)
        ask("signin", "state-once-connected", "state")
    return samples


@pytest.fixture
def replacement(replacing, profile, monkeypatch):  # noqa: F811
    """Linking again on a computer whose saved sign-in Claude refused, by a program that says what Claude said."""
    link, samples, turns = replacing, Samples(), Turns()
    team_run._linux(monkeypatch)
    monkeypatch.setattr(provider_signin, "select", turns)
    samples.say(link.access.root.resolve(), DATA)
    os.utime(link.env, (100, 100))
    # Beside the computer's folder: a bot inside it needs a team's own session, and this is the one for no team.
    lead = link.access.root.parent / f"with-a-team/{FLEET}/runtime/bots/lead"
    monkeypatch.setattr("claudlobby.plane.sampler.discover_bot_dirs", lambda root: [(FLEET, "lead", lead)])
    monkeypatch.setenv("HOME", str(link.access.root.parent / "a-home"))
    # An approval names the home it was given for.
    link.scope = provider_signin.approved_scope(link.program, link.access.root, link.scope["account_directory"])
    link.approval = approve_signin(link.engine.signin.link, link.scope, replaces=True)
    (lead / "data").mkdir(parents=True)
    (lead / "bot.conf").write_text("BOT_SERVICE=com.example.lead\n")
    (lead / "data/.signed-out").write_text(f"{NOW - 3600}\n")
    (lead / "data/.spawn").touch()
    os.utime(lead / "data/.spawn", (200, 200))
    with setup_session(samples, link.access, link.clock, profile, link.approval) as (ask, app), turns:
        engine, approval = app.connected_setup.engine, link.approval

        def begin(case):
            args = {"generation": approval.generation, "attempt_id": str(uuid4())}
            turns.hold()
            ask("replacement", case, "signin-begin", args)
            turns.free.set()
            _signin_until(engine, approval, link.reader, args["attempt_id"], "waiting")
            return args

        def ends(args, case, said):
            link.answer(said)
            engine.signin_code(link.reader, approval.generation, args["attempt_id"], CODE)
            _signin_ended(engine, approval, link.reader, args["attempt_id"])
            engine.signin._thread.join(30)
            ask("replacement", case, "signin-status", args)

        ask("replacement", "state-with-a-refused-sign-in", "state")
        first = begin("begun")
        ask("replacement", "waiting-for-the-code", "signin-status", first)
        ask("replacement", "a-second-tab-while-the-first-goes-on", "signin-begin", {**first, "attempt_id": str(uuid4())})
        ask("replacement", "cancelled-halfway", "signin-cancel", first)
        ask("replacement", "state-once-cancelled", "state")
        second = begin("the-second-tab-once-the-first-has-ended")
        ends(second, "claude-refused-the-new-one", '{"type":"result","is_error":true,"api_error_status":401}')
        ask("replacement", "state-with-the-old-one-kept", "state")
        approval = approve_signin(engine.signin.link, link.scope, replaces=True)
        ends(begin("begun-after-another-yes"), "claude-did-not-answer",
             '{"type":"result","is_error":true,"api_error_status":529}')
        approval = approve_signin(engine.signin.link, link.scope, replaces=True)
        ends(begin("begun-a-third-time"), "connected", '{"type":"result","is_error":false}')
        ask("replacement", "state-once-replaced", "state")
    return samples


# --- the runs the website starts, on the computer's side ------------------------------------------------

def ran(samples, file, case, asked, seen, run):
    """One run: what it was asked, every card ``seen`` with all the card says, and how it ended."""
    try:
        ending = {"answer": run()}
    except StdioRefused as refused:
        ending = {"refused": {"code": refused.code, "data": refused.data or {}}}
    channel = seen()
    samples.add("runs/" + file, case, request=asked,
                cards=[{"action": action, "scope": scope} for action, scope in zip(channel.cards, channel.scopes)], **ending)


class Guide(OwnerStdio):
    """The computer guide's real channel, with a page at the other end that asks for ``intent`` and says yes (or no: ``yes``).

    ``frames`` is every line of it in order, by who sent it. ``presses`` are what the person does next, in order: the
    state each waits for, and the line it sends or what happens then instead.
    """

    def __init__(self, **intent):
        (incoming, self._page), (heard, outgoing) = os.pipe(), os.pipe()
        super().__init__(incoming, outgoing)
        self._heard, self._intent, self.frames, self.presses = os.fdopen(heard), intent, [], []
        self.yes = True

    def emit(self, kind, **body):
        super().emit(kind, **body)
        frame = json.loads(self._heard.readline())
        self.frames.append({"computer": frame})
        if kind == "hello":
            says = {"type": "start", "profile": frame["profile"], "expected_uid": 1000, "source_revision": "a" * 40,
                    "binding_sha256": None, "finish_setup": None, "update_record": None, **self._intent}
        elif kind == "proposal":
            says = {"type": "decide", "proposal_id": frame["proposal_id"], "digest": frame["digest"], "approve": self.yes,
                    **({"actor_alias": frame["proposal"]["scope"]["alias"]} if "alias" in frame["proposal"]["scope"] else {}),
                    **({"now": frame["proposal"]["scope"]["now"]} if frame["proposal"]["action"] == "stop_team" else {})}
        elif self.presses and frame.get("state") == self.presses[0][0]:
            says = dict(self.presses.pop(0)[1])
            if callable(says.get("type")):
                return says["type"]()
        else:
            return
        says.update(version=1, seq=sum("page" in line for line in self.frames) + 1, session_id=frame["session_id"])
        self._say(says)

    def _say(self, says):
        self.frames.append({"page": says})
        os.write(self._page, frame_bytes(says))

    def close(self):
        self._heard.close()
        for end in (self.incoming, self.outgoing, self._page):
            os.close(end)


class Looks(Guide):
    """The same page, whose person looks at all that comes beside the card and then closes it without an answer."""
    _later = None

    def _say(self, says):
        if says["type"] == "decide":
            self._later = {**says, "approve": False, "actor_alias": None}
        else:
            super()._say(says)

    def _wait(self, remaining):
        while self._beside is not None:
            if line := self._next_beside():
                os.write(self.outgoing, line)
                self.frames.append({"computer": json.loads(self._heard.readline())})
        if self._later:
            later, self._later = self._later, None
            super()._say(later)
        return super()._wait(remaining)


class Pictures:
    """What ``page_picture.Beside`` says of a small page: that it starts, and one picture in one piece."""

    def __init__(self, _root, _repository, commit):
        picture = page_picture.Picture("phone", 780, 1688, False, b"RIFF....WEBP, the picture's bytes")
        self._bodies = [{"commit": commit, "none": "taking"},
                        *({"commit": commit, **body} for body in page_picture.pieces(page_picture.Page("index.html", 1), picture)), None]

    def next(self):
        return self._bodies.pop(0)

    def close(self):
        pass


def message_context(samples, computer, profile):  # noqa: F811
    """What message ``context`` answers on a computer the run fixtures set up, asked by its paired owner."""
    def read(case):
        app, fixture = setup_door._link_app(SimpleNamespace(access=computer.access, clock=[float(NOW)], approval=None), profile)
        app.connected_actions.actions.package = managed_setup(computer.root)  # the run fixture's own installation
        with TestClient(app, base_url=HOST) as client:
            sent, body = setup_door.headers(setup_door.session(client, fixture)["token"]), {"room": FLEET}
            answer = client.post(ACTIONS + "context", json=body, headers={**sent, "X-Claudlobby-Owner": "1"})
            samples.http("actions/message", case, answer, {"post": ACTIONS + "context", "body": body})
    return read


def setup_reads(samples, access, profile):  # noqa: F811
    """The setup door of a computer the run fixtures set up, asked by its paired owner; ``live`` is the look at terminals."""
    def read(case, operation="state", live="up", down=()):
        with setup_session(samples, access, [float(NOW)], profile, None) as (ask, app):
            app.connected_setup.engine.live = lambda fleet: {"live": live, "down": list(down)}
            ask(operation, case, operation)
    return read


@pytest.fixture
def team(owner_clock, profile, tmp_path, monkeypatch):  # noqa: F811
    samples = Samples()
    samples.say(tmp_path.resolve() / "home", "/home/claudlobby")

    def run(computer, case, intent, channel=None):
        channel = channel or team_run.Channel(answer=PERSON)
        ran(samples, "team", case, {"start_team": intent}, lambda: channel, lambda: team_run._run(computer, intent, channel))

    goal = {"goal": "Build a small website for the shop."}
    computer = team_start.Started(tmp_path, monkeypatch)
    team_run._linux(monkeypatch)
    state, messages = setup_reads(samples, computer.access, profile), message_context(samples, computer, profile)
    state("started-and-no-team-yet", "projects")
    env = computer.root / ".env"
    linked = env.read_text()
    env.write_text("# nothing saved\n")
    run(computer, "claude-is-not-linked", goal)
    env.write_text(linked)
    run(computer, "a-goal-it-cannot-carry", {"goal": "One line,\tthen a tab"})
    with team_start.team_start._planning(computer.root):
        state("a-plan-is-being-made")
    run(computer, "said-no", goal, team_run.Channel(decline=True))
    computer.plan()
    state("a-plan-waits-for-a-yes")
    run(computer, "said-no-with-no-goal", {}, team_run.Channel(decline=True))
    run(computer, "said-yes", goal)
    state("a-team-is-starting")
    messages("the-team-is-being-made")
    computer.case.run_job()
    state("its-goal-is-not-sent-yet")
    messages("the-team-is-up-and-its-start-is-not-finished")
    run(computer, "sends-the-goal", {})
    state("a-team-is-running")
    state("a-team-with-a-bot-that-is-down", down=["reviewer"])
    state("a-team-that-stopped", live="down", down=["lead", "engineer", "reviewer"])
    with team_start._broken(computer.root / "state/update.json"):
        state("the-last-start-cannot-be-read")
    run(computer, "there-is-a-team-already", goal)

    def another(name):
        (tmp_path / name).mkdir()
        samples.say((tmp_path / name).resolve() / "home", "/home/claudlobby")
        return team_start.Started(tmp_path / name, monkeypatch)

    quiet = another("quiet")
    run(quiet, "said-yes-with-no-goal", {})
    quiet.case.run_job()
    state = setup_reads(samples, quiet.access, profile)
    state("started-with-no-goal-and-not-finished")
    run(quiet, "finishes-a-start-with-no-goal", {})
    state("a-team-with-no-goal-is-running")
    failed = another("failed")
    team_start._stopped(failed, monkeypatch, "after dispatch")
    team_start._saved(failed, job_clock={"pending_at": 1})  # and then the computer restarted
    setup_reads(samples, failed.access, profile)("a-start-that-failed")
    run(failed, "the-last-start-failed", goal)
    down = another("down")
    samples.say(str(down.root.resolve()), DATA)
    down.start()
    team_start._bots_that_stay_down(down, monkeypatch, {
        "lead": WaitsAtFirstUse(FirstUse("text-style", "/home/claudlobby/claude")), "engineer": UpdateError("synthetic")})
    setup_reads(samples, down.access, profile)("a-start-whose-bots-did-not-come-up")
    cut = another("cut")
    team_start._stopped(cut, monkeypatch, "after finalizing")
    setup_reads(samples, cut.access, profile)("a-start-that-never-began")
    run(cut, "starts-after-one-that-never-began", goal)
    changed = another("changed")
    team_run._changed_and_cleared(changed, monkeypatch)
    samples.say(str(changed.root.resolve()), DATA.replace("/home/claudlobby", "~"))  # as a person's own folder shows
    setup_reads(samples, changed.access, profile)("a-start-that-left-a-changed-file")
    run(changed, "starts-again-past-a-changed-file", {**goal, "again": True})
    return samples


@pytest.fixture
def choices(owner_clock, tmp_path, monkeypatch):  # noqa: F811
    """The team run with a team a person put together. ``by_choice`` holds the bots."""
    from claudlobby import git_update
    samples = Samples()
    samples.say(tmp_path.resolve() / "home", "/home/claudlobby")

    def run(computer, case, intent, channel=None):
        channel = channel or team_run.Channel(answer=PERSON)
        ran(samples, "choices", case, {"start_team": intent}, lambda: channel, lambda: team_run._run(computer, intent, channel))

    computer = team_start.Started(tmp_path, monkeypatch)
    team_run._linux(monkeypatch)
    shop, bots = by_choice.asks(), by_choice.choices()["bots"]
    run(computer, "a-name-that-is-too-long", by_choice.asks(name="Online store " * 5))
    run(computer, "a-bot-with-a-persons-name", by_choice.asks(bots=[*bots[:2], {**bots[2], "name": "Owner"}]))
    run(computer, "a-newer-form", by_choice.asks(form=3))
    computer.take("shop")
    run(computer, "a-project-name-that-is-taken", by_choice.asks(projects=["shop"]))
    run(computer, "a-card-that-also-lets-the-person-answer", by_choice.asks(**by_choice.ANSWERS), team_run.Channel(decline=True))
    run(computer, "one-bot-alone", by_choice.asks(**by_choice.ALONE), team_run.Channel(decline=True))
    run(computer, "the-computer-changed-while-the-card-was-open", shop,
        team_run.Channel(answer=PERSON, during=lambda: (computer.root / "local/online-store").mkdir(parents=True)))
    (computer.root / "local/online-store").rmdir()
    run(computer, "said-yes", shop)
    run(computer, "asked-for-again-while-it-starts", shop)
    computer.case.run_job()
    run(computer, "asked-for-again-before-it-is-finished", shop)
    run(computer, "another-team-before-the-first-is-finished", by_choice.asks(by_choice.OTHER))
    run(computer, "finished-by-hand", {})
    run(computer, "asked-for-again-once-it-runs", shop)
    run(computer, "another-team-once-there-is-one", by_choice.asks(by_choice.OTHER))
    (tmp_path / "changed").mkdir()
    samples.say((tmp_path / "changed").resolve() / "home", "/home/claudlobby")
    changed = team_start.Started(tmp_path / "changed", monkeypatch)
    by_choice._cut_off(changed, monkeypatch, "after the team file")
    by_choice._changed(changed)
    git_update.apply_or_continue(changed.case.installation)
    samples.say(str(changed.root.resolve()), DATA.replace("/home/claudlobby", "~"))  # as a person's own folder shows
    run(changed, "the-last-start-left-a-changed-file", shop)
    run(changed, "starts-again-past-a-changed-file", {**shop, "again": True})
    return samples


@pytest.fixture
def link(tmp_path, monkeypatch):  # noqa: F811
    samples = Samples()
    computer = link_run.LinkComputer(tmp_path, monkeypatch, installed=False)
    samples.say(computer.computer.case.root.resolve(), DATA)
    samples.say(tmp_path.resolve() / "home", "/home/claudlobby")
    samples.say(Path.home(), "/home/claudlobby")

    def run(case, **ending):
        ran(samples, "link", case, {"link_claude": True}, lambda: computer.computer.channel, lambda: computer.run(**ending).data)

    run("said-no-to-installing", decline={"install_provider"})
    run("said-no-after-installing", decline={"link_provider"})
    run("said-yes")
    env = computer.computer.case.root / ".env"
    env.write_text("CLAUDE_CODE_OAUTH_TOKEN=synthetic\n")
    env.chmod(0o600)
    run("linked-already")

    def again(case, **ending):
        channel = link_run.Channel(computer.computer.codes, **ending)
        ran(samples, "link", case, {"link_claude": "replace"}, lambda: channel, lambda: guide.run_computer(
            SimpleNamespace(update_record=None, link_claude=True, replace_claude=True), computer.computer.paths(),
            computer.computer.access, consent=StdioGuideConsent(channel), profile=computer.computer.profile).data)

    again("said-no-to-a-replacement", decline={"link_provider"})
    again("said-yes-to-a-replacement")
    return samples


@pytest.fixture
def link_over_run(tmp_path, monkeypatch):  # noqa: F811
    """Claude's sign-in over the run itself, from the start to its result: only the page and Claude are stand-ins."""
    samples = Samples()
    link = link_run.LinkComputer(tmp_path, monkeypatch)
    computer, root = link.computer, link.computer.case.root
    samples.say(root.resolve(), DATA)
    samples.say(tmp_path.resolve() / "home", "/home/claudlobby")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(computer.access, "_clock", lambda: float(NOW))
    scope, program, _, env = _link_provider(computer.access, monkeypatch, tmp_path)
    computer.profile.provider.write_bytes(program.read_bytes())

    def run(case, word, *presses):
        channel = Guide(link_claude=word, binding_sha256="b" * 64)
        channel.presses = [(state, {"type": kind, **body}) for state, kind, body in presses]
        with monkeypatch.context() as clock:
            clock.setattr(owner_stdio, "time", SimpleNamespace(time=lambda: float(NOW), monotonic=time.monotonic))
            channel.hello()
            asked = channel.start(computer=True)["link_claude"]
            try:
                channel.emit("result", **guide.run_computer(
                    SimpleNamespace(update_record=None, link_claude=True, replace_claude=asked == "signin_replace", link_signin=True),
                    computer.paths(), computer.access, consent=StdioGuideConsent(channel), profile=computer.profile).data)
            except StdioRefused as refused:  # both as owner_stdio.dispatch sends them
                channel.emit("error", code=refused.code, state="stopped", retry=False, **refused.data)
        assert not channel.presses, channel.frames
        channel.close()
        samples.add("runs/signin", case, request={"link_claude": asked}, frames=channel.frames)

    run("the-person-stops-before-a-code", "signin", ("signin_waiting", "cancel", {}))
    with monkeypatch.context() as short:
        short.setattr(provider_signin, "SECONDS", provider_signin.CODE_MARGIN + 2)
        run("a-link-that-ran-out-and-another", "signin", ("signin_ended", "new_code", {}), ("signin_waiting", "cancel", {}))
    links = LinkStore(computer.access)
    elsewhere, attempt = ProviderSignin(links), str(uuid4())
    approval = approve_signin(links, scope, over_run=True)
    elsewhere.begin(None, approval, attempt)
    end = time.monotonic() + 15
    while elsewhere.status(None, approval, attempt)["state"] != "waiting":
        assert time.monotonic() < end, "the other run's sign-in never waited for a code"
        time.sleep(0.02)

    def code_sent(sent):
        with computer.access._connection(write=True) as conn:
            conn.execute("UPDATE setup_provider SET code_delivered=? WHERE attempt_id=?", (sent, attempt))
    code_sent(1)
    run("another-one-is-being-checked", "signin")
    code_sent(0)
    run("a-yes-ends-one-that-waits-for-its-code", "signin", ("signin_waiting", "cancel", {}))
    elsewhere.shutdown()
    run("every-frame-of-a-sign-in", "signin", ("signin_waiting", "submit_code", {"code": "only-a-part"}),
        ("signin_code_refused", "submit_code", {"code": CODE}))
    assert "CLAUDE_CODE_OAUTH_TOKEN=" in env.read_text()
    run("signed-in-already", "signin")
    update = root / "state/update.json"
    before = update.read_text()
    run("an-update-ends-one-with-no-code", "signin_replace", ("signin_waiting", lambda: update.write_text(
        json.dumps({**json.loads(before), "maintenance": False, "phase": "quiesce"})), {}))
    update.write_text(before)
    with computer.access._connection(write=True) as conn:  # as a run that was killed while Claude checked its code
        conn.execute("UPDATE setup_provider SET state='waiting', reason=NULL WHERE retired=0")
    run("nobody-knows-how-the-last-one-ended", "signin_replace", ("signin_waiting", "cancel", {}))
    return samples


@pytest.fixture
def first_setup(owner_clock, tmp_path, monkeypatch):
    """The computer guide on a computer nobody has set up yet, from its first card to its last."""
    from claudlobby.standalone.update_job import RESTART_NOTICE, RUN
    samples, website = Samples(), guide._WORKSPACE_ORIGINS
    computer = link_run.Computer(tmp_path, monkeypatch)
    case, home = computer.case, tmp_path / "home"
    # The user's own unit folder, which a new computer doesn't have yet.
    units = case.directory = case.native.directory = computer.profile.units = home / ".config/systemd/user"
    case.scope["directory"] = str(units)
    for word in (RUN, RESTART_NOTICE):
        samples.say(update_job_label(case.installation, word),
                    update_job_label(SimpleNamespace(directory=INSTALLED), word))
    samples.say(case.installation.directory, INSTALLED)
    samples.say(case.root.resolve(), DATA)
    samples.say(case.settings, str(computer.profile.policy))
    samples.say(home, "/home/claudlobby")
    samples.say(guide.LINUX_TAILSCALE, "/usr/bin/tailscale")
    for stand_in, real in zip(guide._WORKSPACE_ORIGINS, website):
        samples.say(stand_in, real)

    def run(name, **ending):
        ran(samples, "computer", name, {}, lambda: computer.channel, lambda: computer.run(**ending).data)

    run("said-no-to-the-start", decline={"start_workspace"})
    run("only-the-start-is-left")
    written, asked = case.settings.read_text(), computer.channel.scopes[0]["settings"]
    assert hashlib.sha256(written.encode()).hexdigest() == asked["sha256"]
    samples.texts("runs/computer", "only-the-start-is-left", {asked["path"]: written})
    return samples


@pytest.fixture
def root(tmp_path, monkeypatch):
    """The root step on a new Ubuntu computer: what it says it will do, before anybody says yes."""
    samples = Samples()
    with monkeypatch.context() as patched:  # its stand-ins for root's files go before the samples are read
        module = root_steps.payload()
        computer = root_steps.Computer(module, patched, tmp_path)
        patched.setattr(module.time, "time", lambda: float(NOW))

        def plan(case, kind):
            request = {"schema_version": 1, "request_id": str(uuid4()), "artifact_sha256": computer.sha, "kind": kind,
                       "selection": {"account": "claudlobby", "uid": 1002, "node_key": root_steps.NODE_KEY}}
            answer = module.execute("inspect", request, computer.source, computer.daemon)
            samples.add("setup/root", case, request=request, answer=answer)
            return answer["proposal"]

        native, installed = module.native, root_steps.INSTALLED.replace("ii  gh 2.45.0-1ubuntu0.3 amd64\n", "")
        jq, gh = root_steps.SIMULATED, "Inst gh (2.45.0-1ubuntu0.3 Ubuntu:24.04/noble [amd64])\n"
        offered = True

        def apt(argv, effect=False):
            """The packages of this computer, and whether Ubuntu's lists have gh."""
            if argv[0] == "/usr/bin/dpkg-query":
                return installed
            if argv[:2] == ["/usr/bin/apt-cache", "policy"]:
                return "gh:\n  Installed: (none)\n  Candidate: (none)\n"
            if "--simulate" not in argv:
                return native(argv, effect)
            names = argv[argv.index("--") + 1:]
            if "gh" in names and not offered:
                raise module.Refusal("native_inspection_failed")
            return (jq if "jq" in names else "") + (gh if "gh" in names else "") + (root_steps.PAGE_LIBRARIES if "libnss3" in names else "")

        patched.setattr(module, "native", apt)
        plan("read-the-package-lists-again", "index-refresh")
        plan("prepare-the-system", "system")
        offered = False
        plan("prepare-the-system-without-gh", "system")
        offered = True
        computer.add_team(1002)
        plan("prepare-the-system-after-the-packages-failed", "system")
        installed = root_steps.INSTALLED + "ii  jq 1.7.1-3build1 amd64\nii  libjq1 1.7.1-3build1 amd64\n"
        manager = module.manager_plan
        patched.setattr(module, "manager_plan", lambda selected: {**manager(selected), "linger": True})
        patched.setattr(module, "relay_state", lambda *_: "present")
        relay = plan("prepare-the-system-again", "system")["relay"]
        units = module.relay_units(1002, "claudlobby", "/home/claudlobby")
        assert relay["units"] == {name: hashlib.sha256(text.encode()).hexdigest() for name, text in units.items()}
        samples.texts("setup/root", "prepare-the-system-again", units)
        computer.daemon.serve = plan("open-the-private-address", "ingress")["after"]
        plan("open-the-private-address-again", "ingress")
    return samples


@pytest.fixture
def project(owner_clock, running, press, profile, tmp_path, monkeypatch):  # noqa: F811
    samples = Samples()
    samples.say(tmp_path.resolve() / "home", "/home/claudlobby")
    state = setup_reads(samples, running.access, profile)

    def run(case, intent, name, channel=None):
        channel = channel or project_run.Channel()
        ran(samples, "project", case, {"project": {"intent": intent, "fleet": FLEET, "name": name}},
            lambda: channel, lambda: project_run._project(running, intent, name, channel))

    run("the-last-one-stays", "remove_project", "first-project")
    run("said-no", "new_project", "notes", project_run.Channel(decline=True))
    run("a-new-project", "new_project", "notes")
    told = {"changing": press.told()}
    state("a-project-change-runs")
    running.case.run_job()
    told["done"] = press.told()
    state("a-project-change-finished")
    state("the-first-team-with-two-projects", "projects")
    run("added-already", "new_project", "notes")
    with monkeypatch.context() as open_work:
        open_work.setattr(team_projects, "_in_use", lambda *_, **__: "Add the contact form")
        run("work-is-open-in-it", "remove_project", "notes")
    run("taken-off", "remove_project", "notes")
    running.case.run_job()
    run("added-from-this-computer", "add_project", "notes")
    press.waits_in_vain("web-app/engineer")
    told["refused"] = press.told()
    samples.add("runs/project", "what-the-overview-says", **told)
    return samples


@pytest.fixture
def settings(owner_clock, up):  # noqa: F811
    samples, press, job = Samples(), up, up.computer.case.run_job

    def run(case, wanted, target="team", **how):
        ran(samples, "settings", case, {"settings": {"fleet": FLEET, "target": target, "set": wanted}},
            lambda: press.channel, lambda: press(wanted, target, **how))
        return press.told()

    words = {"mission": "Sell tea to people who like it."}
    run("said-no", words, decline=True)
    told = {"changing": run("a-teams-mission", words)}
    run("a-change-already-runs", {"mission": "Sell coffee."})
    job()
    told["done"] = press.told()
    run("the-same-words", words)
    run("four-things-of-a-bot", {"mission": "Build what the lead asks for.", "name": "Zo\u00eb", "voice": "deadpan-wit",
                                 "model": "haiku"}, "bot:engineer")
    job()
    run("a-name-another-has", {"name": "Reviewer"}, "bot:engineer")
    run("a-name-that-reads-like-the-person", {"name": "You"}, "bot:engineer")
    run("a-teams-name", {"name": "B\u00fcro am Markt"})
    job()
    run("two-paragraphs", {"mission": "Sell tea.\n\nSell coffee."})
    run("could-not-start", {"voice": None}, "bot:engineer")
    press.waits_in_vain("web-app/engineer")
    told["refused"] = press.told()
    samples.add("runs/settings", "what-the-overview-says", **told)
    return samples


@pytest.fixture
def more_bot(owner_clock, join):  # noqa: F811
    samples = Samples()

    def run(case, name, mark="cast.sol", *, decline=False, **more):
        ran(samples, "add-bot", case, {"add_bot": {"fleet": SHOP, "bot": wanted(name, mark, **more)}},
            lambda: join.channel, lambda: join(name, mark, decline=decline, **more))
        return join.told()

    run("said-no", "Sol", decline=True)
    told = {"changing": run("a-bot-joins", "Sol")}
    run("one-joins-already", "Max")
    join.work()
    told["done"] = join.told()
    run("a-name-another-has", "Sol")
    run("a-name-that-reads-like-the-person", "You")
    run("could-not-start", "Pat", "cast.nova", voice="deadpan-wit", model="opus", job="Water the plants.")
    join.waits_in_vain(f"{SHOP}/zoe")
    told["refused"] = join.told()
    samples.add("runs/add-bot", "what-the-overview-says", **told)
    return samples


def _first_other(samples, join, case, name, mark, **how):
    ran(samples, "add-bot", case, {"add_bot": {"fleet": join.team, "bot": wanted(name, mark), **(
        {"project": how["project"]} if "project" in how else {})}}, lambda: join.channel, lambda: join(name, mark, **how))


@pytest.fixture
def first_bot(owner_clock, chief, monkeypatch):  # noqa: F811
    samples = Samples()
    team_projects.project_path("tea-shop").mkdir(parents=True)
    _first_other(samples, chief, "a-first-other-bot", "Ivo", "cast.ivo", decline=True)
    _first_other(samples, chief, "a-project-that-is-there", "Ivo", "cast.ivo", project="tea-shop")
    with monkeypatch.context() as by_hand:
        def differs(*_):
            raise Differs("max", "startup_prompt")
        by_hand.setattr(OneMore, "grown", differs)
        _first_other(samples, chief, "a-file-that-differs", "Ivo", "cast.ivo")
    _first_other(samples, chief, "a-first-project-with-a-name", "Ivo", "cast.ivo", project="errands")
    samples.add("runs/add-bot", "a-first-project-in-the-overview", changing=chief.told())
    return samples


@pytest.fixture
def first_lead(owner_clock, ivo, monkeypatch):  # noqa: F811
    samples, told = Samples(), {"alone": ivo.told()}
    _first_other(samples, ivo, "a-bot-that-is-made-to-lead", "Dee", "cast.dee", decline=True)
    _first_other(samples, ivo, "one-that-is-not-made-to-lead", "Sol", "cast.sol")

    def waits(*_):
        raise team_lead.RequestWaits("Add the shop page")
    with monkeypatch.context() as asked:
        asked.setattr(team_lead, "_work", waits)
        _first_other(samples, ivo, "a-request-waits", "Dee", "cast.dee")
        asked.setattr(team_lead, "_work", lambda *_: (None, {"perm_1": "Add the shop page"}, {}))
        _first_other(samples, ivo, "something-was-approved", "Dee", "cast.dee")
    told["changing"] = ivo.told()
    ivo.work()
    samples.add("runs/add-bot", "a-first-lead-in-the-overview", **told, done=ivo.told())
    return samples


@pytest.fixture
def another_lead(owner_clock, leads, monkeypatch):  # noqa: F811
    samples = Samples()

    def run(case, lead, **how):
        ran(samples, "set-lead", case, {"set_lead": {"fleet": SHOP, "lead": lead}}, lambda: leads.channel, lambda: leads(lead, **how))
        return leads.told()

    def waits(*_):
        raise team_lead.RequestWaits("Add the shop page")
    run("said-no", "zoe", decline=True)
    with monkeypatch.context() as asked:
        asked.setattr(team_lead, "_work", waits)
        run("a-request-waits", "zoe")
        asked.setattr(team_lead, "_work", lambda *_: (
            {"all": 4, "lead": 1, "was": 2}, {"perm_1": "Add the shop page"}, {"perm_2": "Fix the opening hours"}))
        run("something-was-approved", "zoe", decline=True)
    told = {"changing": run("another-lead", "zoe")}
    run("a-change-already-runs", "rhea")
    leads.work()
    told["done"] = leads.told()
    run("leads-already", "zoe")
    run("could-not-start", "rhea")
    leads.waits_in_vain(f"{SHOP}/zoe")
    told["refused"] = leads.told()
    samples.add("runs/set-lead", "what-the-overview-says", **told)
    return samples


@pytest.fixture
def one_less(owner_clock, off, monkeypatch):  # noqa: F811
    samples = Samples()

    def run(case, bot, **how):
        ran(samples, "take-off", case, {"take_off": {"fleet": SHOP, "bot": bot}}, lambda: off.channel, lambda: off(bot, **how))
        return off.told()

    def waits(*_):
        raise team_lead.RequestWaits("Add the shop page")
    told, zoe = {"stopped": off.told()}, f"com.claudlobby.{SHOP}.zoe.service"
    run("a-bot-with-nothing-left-to-do", "zoe", decline=True)
    run("runs-the-team", "dee")
    keys = keys_of(off.computer.root, SHOP, "rhea")
    keys.mkdir(parents=True)
    (keys / "shop.json").write_text("{}")
    (off.folder / "rhea/projects" / SHOP).mkdir(parents=True)
    with monkeypatch.context() as asked:
        asked.setattr(team_off, "_work", waits)
        run("a-request-waits", "rhea")
        asked.setattr(team_off, "_work", lambda *_: (2, {"perm_1": ("Add the prices page", "0" * 64)}))
        asked.setattr(team_answer, "_aliases", lambda *_: ({SHOP: "human:owner"}, {SHOP}))
        asked.setattr(team_answer, "_context", lambda *_: None)
        run("work-an-approval-and-keys", "rhea", decline=True)
    off.down.discard((SHOP, "zoe"))
    run("the-team-runs", "rhea")
    off.down.add((SHOP, "zoe"))
    run("the-team-was-started-again", "rhea")
    off.native.states[zoe] = "enabled loaded active"
    off.ends("was not stopped")
    told["refused"] = off.told()
    off.native.states.pop(zoe)
    told["changing"] = run("a-bot-leaves", "rhea")
    run("a-change-already-runs", "zoe")
    off.work()
    told["done"] = off.told()
    run("two-bots", "zoe")
    samples.add("runs/take-off", "what-the-overview-says", **told)
    return samples


@pytest.fixture
def website_bot(owner_clock, site):  # noqa: F811
    samples = Samples()
    _first_other(samples, site, "the-website-team", "Sol", "cast.sol", decline=True)
    return samples


@pytest.fixture
def answers(moment, setup_authority, profile, estate, tmp_path, monkeypatch):  # noqa: F811
    samples = Samples()
    records = answer_run.Team(estate, tmp_path, monkeypatch)
    records.access._now = lambda: float(NOW)
    team_run._linux(monkeypatch)
    for real, shown in (("example", FLEET), ("manager", "lead"), ("human:owner", PERSON), ("shop", "first-project")):
        samples.name(real, shown)

    _, access, repository, _, clock, _ = setup_authority
    requests = team_answer.waiting

    def waiting(case):
        """A real door, in front of these records: the fixture that makes them has no owner to sign in."""
        with monkeypatch.context() as behind, setup_session(samples, access, clock, profile, repository) as (ask, _):
            behind.setattr(team_answer, "waiting", lambda *_: requests(records.access, records.package))
            ask("requests", case, "requests")

    def answered(asked, consent):
        return guide._answer_run(SimpleNamespace(root=records.access.root), records.access, records.package, "started",
                                 asked, consent=consent, ssh=None).data

    def run(case, permission_id, decision="approve", channel=None):
        channel, asked = channel or team_run.Channel(answer=answer_run.ALIAS), {"permission_id": permission_id, "decision": decision}
        ran(samples, "answer", case, {"answer": asked}, lambda: channel, lambda: answered(asked, channel))

    waiting("nothing-waits")
    moment.ago(minutes=20)
    _, _, merge = answer_run._merge_request(records, "APPROVE {commit}\nThe page is right and its test passes.")
    moment.ago(minutes=5)
    deploy = records.ask(records.task("Put the site online"), "deploy", "the site to the public address", "Only this version")
    moment.at = NOW
    waiting("two-wait")
    with team_start._broken(answer_run._receipt(records, deploy)):
        waiting("a-team-it-cannot-read-in-full")
    run("said-no-to-the-card", merge.permission_id, channel=team_run.Channel(decline=True))
    channel = Looks(answer={"permission_id": merge.permission_id, "decision": "approve", "pictures": True})
    with monkeypatch.context() as shown:
        shown.setattr(owner_stdio, "time", SimpleNamespace(time=lambda: float(NOW), monotonic=time.monotonic))
        shown.setattr(page_picture, "Beside", Pictures)
        channel.hello()
        asked = channel.start(computer=True)["answer"]
        with pytest.raises(StdioRefused, match="declined"):
            answered(asked, StdioGuideConsent(channel))
    channel.close()
    samples.add("runs/answer", "a-picture-beside-the-card", request={"answer": asked}, frames=channel.frames)
    run("yes-to-a-merge", merge.permission_id)
    run("yes-to-something-else", deploy.permission_id)
    spend = records.ask(records.task("Buy a web address"), "spend", "12 USD for one year", "Once")
    run("not-yet", spend.permission_id, "decline")
    run("answered-already", spend.permission_id)
    run("no-such-request", "perm_" + "0" * 32)

    def whole(case, asks, yes):
        channel = Guide(answer={"permission_id": asks.permission_id, "decision": "approve"})
        channel.yes = yes
        with monkeypatch.context() as clock:
            clock.setattr(owner_stdio, "time", SimpleNamespace(time=lambda: float(NOW), monotonic=time.monotonic))
            channel.hello()
            asked = channel.start(computer=True)["answer"]
            channel.emit("result", **answered(asked, StdioGuideConsent(channel)))  # as owner_stdio.dispatch sends it
        channel.close()
        samples.add("runs/answer", case, request={"answer": asked}, frames=channel.frames)

    whole("every-frame-of-a-yes", records.ask(records.task("Remove last year's photos"), "delete", "the folder photos/last-year",
                                              "Only that folder"), True)
    whole("every-frame-of-a-no", records.ask(records.task("Order new stickers"), "spend", "40 USD, once", "Once"), False)
    return samples


@pytest.fixture
def run_team(cold, monkeypatch, capsys):  # noqa: F811
    """A lead and an engineer: real stops on record, and what each bot is doing as the case says. The start's
    own process is only noted."""
    samples = Samples()
    for real, shown in (("example", FLEET), ("manager", "lead"), ("worker", "engineer")):
        samples.name(real, shown)
    monkeypatch.setattr(fleet_stop, "BOTS", ("worker", "manager"))
    team = fleet_stop.Team(_worker_cli(cold, monkeypatch, capsys))
    monkeypatch.setattr("claudlobby.bot_operations.set_bot_running", team.stop)
    press = running_team.Pressed(team, cold[3].package, monkeypatch)
    press.access._now = lambda: float(NOW)

    def run(case, do, **how):
        ran(samples, "run-team", case, {"run_team": {"fleet": "example", "do": do}}, lambda: press.channel,
            lambda: press.run(do, **how))

    run("said-no", "stop", decline=True)
    with monkeypatch.context() as updating:
        updating.setattr("claudlobby.git_update.read_update", lambda installation: {"phase": "quiesce"})
        run("an-update-runs", "stop")
    team.looks["worker"], press.steps["worker"] = "step", "running"
    channel = Guide(run_team={"fleet": "example", "do": "stop"})
    with monkeypatch.context() as clock:
        clock.setattr(owner_stdio, "time", SimpleNamespace(time=lambda: float(NOW), monotonic=time.monotonic))
        channel.hello()
        asked = channel.start(computer=True)["run_team"]
        channel.emit("result", **press.over(asked, StdioGuideConsent(channel)))  # as owner_stdio.dispatch sends it
    channel.close()
    samples.add("runs/run-team", "every-frame-of-a-yes", request={"run_team": asked}, frames=channel.frames)
    run("pressed-again-while-it-stops", "stop")
    run("kept", "keep")
    run("nothing-to-take-back", "keep")
    press.steps["worker"] = "cant_tell"
    run("a-bot-finishes-its-step", "stop")
    press.run("keep")
    team.fails["worker"], press.steps["worker"] = BotLifecycleError("private detail", unavailable=True), "running"
    run("a-bot-cannot-be-stopped", "stop")
    team.fails.clear()
    run("stopped-now", "stop_now", now=True)
    run("stopped-already", "stop")
    started = []
    monkeypatch.setattr("claudlobby.plane.team_running._start_alone", lambda *asked: started.append(asked))
    run("a-start-said-no", "start", decline=True)
    assert started == []
    run("started-again", "start")
    assert len(started) == 1
    with monkeypatch.context() as under_way:
        under_way.setattr("claudlobby.plane.team_running._starting", lambda root: "example")
        run("pressed-again-while-it-starts", "start")
        under_way.setattr("claudlobby.plane.team_running._end_start", lambda root, fleet: True)
        (team.dir("worker") / "data/.stopped").unlink()  # the engineer is up, and the lead is coming up
        team.looks["worker"], press.steps["worker"], press.up = None, "none", {"worker"}
        run("a-stop-while-it-starts", "stop")
        press.up = set()
        under_way.setattr("claudlobby.plane.team_running._starting", lambda root: "another")
        run("another-team-starts", "start")
    (team.dir("worker") / "data/.stopped").unlink()
    press.up = {"worker"}
    run("only-the-engineer-came-up", "start", decline=True)
    (team.dir("manager") / "data/.stopped").unlink()
    press.up = {"worker", "manager"}
    run("runs-already", "start")
    return samples


@pytest.fixture
def updates(local_install_source, tmp_path):  # noqa: F811
    samples = Samples()
    _, _, revision = local_install_source

    def run(file, case, at, home, action, updater=None, source=host.UPDATE_DRIVER, **asked):
        result, answer, _ = host.invoke_update(at, home, action, host.update_frame(**asked), updater, source=source)
        samples.add("runs/" + file, case, request={"action": action, "input": {"schema_version": 1, "expected_uid": 1000, **asked}},
                    exit=result.returncode, answer=answer)

    bare = tmp_path / "bare"  # the website always names its own version, as ``compare_revision``
    (bare / "account").mkdir(parents=True, mode=0o700)
    (bare / "account").chmod(0o700)
    run("check", "nothing-installed", bare, bare / "account", "update-status", compare_revision=revision)
    looks = {"compare_revision": revision, "detail_version": 1}  # as setup looks at a computer
    run("check", "setup-looks-at-a-new-computer", bare, bare / "account", "update-status", **looks)
    run("update", "nothing-to-update", bare, bare / "account", "update", expected_installed_revision="a" * 40,
        target_revision="b" * 40)
    cut = tmp_path / "cut"
    cut.mkdir()
    home = cut / "account"
    home.mkdir(mode=0o700)
    host.invoke_fixture(cut, home, local_install_source, "prepare", fail_download=True)
    run("check", "an-install-was-cut-off", cut, home, "update-status", **looks)
    run("check", "an-install-of-another-version-was-cut-off", cut, home, "update-status",
        **{**looks, "compare_revision": "f" * 40})
    host.invoke_fixture(cut, home, local_install_source, "prepare")
    family = home / ".local/share/claudlobby-browser"
    record = host._record(home, revision, "start")
    run("check", "a-start-never-handed-over", cut, home, "update-status", **looks)
    run("update", "a-start-goes-on", cut, home, "update-continue", {"continue": [0, host._outcome(record)]},
        request_id=record["request_id"])
    (family / "notes").mkdir(mode=0o700)
    run("check", "setups-folder-holds-something-else", cut, home, "update-status", **looks)
    home, family = host._prepared(tmp_path, local_install_source, setup="started")
    later, _ = host._commit(family / "install/src", "HEAD")
    pair = {"expected_installed_revision": revision, "target_revision": later}
    run("check", "up-to-date", tmp_path, home, "update-status", compare_revision=revision)
    done = host._record(home, revision, phase="done", job_dispatch={"state": "finished", "attempt": 1})
    root_steps = {"ingress_node_key": "nodekey:" + "a" * 64, "system_leaf_sha256": "b" * 64}  # as before an update
    for case, system in (("an-update-can-start", "settled"), ("setup-has-to-come-first", "unsettled")):
        looks = f"m.Runner=LocalRunner\nm.ingress=lambda *_: 'exact'\nm.system_settled=lambda *_: {system!r}\n"
        run("check", case, tmp_path, home, "update-status", compare_revision=later, **root_steps,
            source=host.UPDATE_DRIVER.replace("m.Runner=LocalRunner\n", looks))
    (host._installation(home).data_root / "state/update.json").unlink()
    record = {**host._record_shape(home, revision), "target": later}
    run("update", "already-current", tmp_path, home, "update", **{**pair, "target_revision": revision})
    run("update", "started", tmp_path, home, "update", {"apply": [0, host._outcome(record)]}, **pair)
    host._record(home, later, phase="environment", job_dispatch={"state": "entered", "attempt": 1})
    run("check", "an-update-is-running", tmp_path, home, "update-status", compare_revision=later)
    run("check", "an-update-to-another-version-is-running", tmp_path, home, "update-status", compare_revision=revision)
    run("update", "one-is-running", tmp_path, home, "update", **{**pair, "target_revision": "e" * 40})
    (host._installation(home).data_root / "state/update.json").unlink()
    stopped = host._record(home, revision, phase="done", job_dispatch={"state": "finished", "attempt": 1},
                           health_errors={"web-app.lead.service": "x"})
    run("check", "an-update-left-a-bot-down", tmp_path, home, "update-status", compare_revision=revision)
    run("update", "continued", tmp_path, home, "update-continue", {"continue": [0, host._outcome(stopped)]},
        request_id=stopped["request_id"])
    run("update", "nothing-by-that-id", tmp_path, home, "update-continue", request_id="00000000-0000-4000-8000-0000000000ff")
    (host._installation(home).data_root / "state/update.json").unlink()
    done = host._record(home, revision, phase="done", job_dispatch={"state": "finished", "attempt": 1})
    gone = "00000000-0000-4000-8000-0000000000c1"
    note = {"request_id": gone, "target": later, "addition": False, "at": host.NOW, "file": None, "by_itself": True,
            "reason": "The team's file names no such voice.", "down": [], "refused": True, "stands": done["request_id"]}
    kept = updater._closed_path(host._installation(home).data_root / "state", gone)
    kept.parent.mkdir(mode=0o700)
    run("update", "refused-and-closed", tmp_path, home, "update", {"apply": [6, "", [str(kept), json.dumps(note)]]},
        closed_version=1, **pair)
    run("check", "an-update-closed-itself", tmp_path, home, "update-status", compare_revision=later, closed_version=1)
    run("update", "that-one-was-closed", tmp_path, home, "update-continue", request_id=gone, closed_version=1)
    kept.write_text(json.dumps({**note, "needs_yes": True}))
    run("check", "an-update-needs-a-yes", tmp_path, home, "update-status", compare_revision=later, closed_version=1)
    # Asked with ``bots_version``: which bots a team's start has brought up. The lead's service waits the fewest seconds
    # before it starts, so it is first in the list, though the record keeps its units by name.
    pulse = f"{FLEET}.pulse.timer"

    def units(**marks):
        bots = dict(host._bot(FLEET, bot, wait, **marks.get(bot, {})) for bot, wait in zip(BOTS, (0, 3, 6)))
        timer = {"intent": {"target": pulse, "bot_binding": None, "disposition": "resident"}, **marks.get("pulse", {})}
        return dict(sorted({**bots, pulse: timer}.items()))

    back, entered = {"restore": "done"}, {"state": "entered", "attempt": 1}
    for case, changes in (
            ("a-start-before-its-bots-come-up", dict(phase="environment", job_dispatch=entered, consumers=units())),
            ("a-start-with-its-lead-up", dict(phase="restore", job_dispatch=entered, consumers=units(lead=back, pulse=back))),
            ("a-start-that-left-a-bot-down", dict(
                phase="done", job_dispatch={"state": "finished", "attempt": 1},
                health_errors={f"{FLEET}.reviewer.service": "x"},
                consumers=units(lead=back, engineer=back, pulse=back,
                                reviewer={"restore": "pending", "restore_error": "x"})))):
        (host._installation(home).data_root / "state/update.json").unlink()
        host._record(home, revision, "first_team", **changes)
        run("check", case, tmp_path, home, "update-status", compare_revision=revision, bots_version=1)
    return samples


@pytest.fixture
def start_again(tmp_path, monkeypatch):  # noqa: F811
    """A computer that was prepared and never started, as the test of its removal stages one."""
    samples = Samples()
    before = os.umask(0o077)

    def run(case, at, home, action):
        code, answer = again.invoke_start(at, home, action, host.frame(source_revision=again.NEW, expected_uid=os.geteuid()), commits=False)
        samples.add("runs/start-again", case, exit=code, answer=answer, request={
            "action": action, "input": {"schema_version": 1, "expected_uid": 1000, "source_revision": again.NEW}})

    def computer(name):
        at = tmp_path / name
        at.mkdir()
        with monkeypatch.context() as patch:
            _, home, family, _ = again.world(at, patch)
        return at, home, family

    try:
        at, home, family = computer("prepared")
        run("it-can-start-again", at, home, "start-again-status")
        run("cleared", at, home, "start-again")
        run("nothing-left-to-clear", at, home, "start-again")
        at, home, family = computer("cut-off")
        again.cut_off(family, 1)
        look = {"compare_revision": again.NEW, "detail_version": 1}
        result, answer, _ = host.invoke_update(at, home, "update-status", host.update_frame(**look))
        samples.add("runs/check", "a-removal-was-cut-off", exit=result.returncode, answer=answer, request={
            "action": "update-status", "input": {"schema_version": 1, "expected_uid": 1000, **look}})
        run("a-removal-was-cut-off", at, home, "start-again-status")
        run("the-second-press-finishes-it", at, home, "start-again")
        at, home, family = computer("cut-off-start")
        again.written_start(family)
        run("a-start-was-never-handed-over", at, home, "start-again-status")
        at, home, family = computer("finished-start")
        again.written_start(family, phase="done", job_dispatch={"state": "finished", "attempt": 1}, health_errors={})
        run("a-start-that-finished", at, home, "start-again-status")
        at, home, family = computer("started")
        again.put(family / "data/state/config.json", b"{}")
        run("a-team-was-started", at, home, "start-again-status")
        at, home, family = computer("written")
        again.put(family / "data/fleet.yaml", b"bots: {}\n")
        run("somebody-wrote-a-team", at, home, "start-again-status")
    finally:
        os.umask(before)
    return samples


WORLDS = ("reads", "actions", "key_window", "setup", "projects", "signin", "replacement", "team", "choices", "link", "link_over_run", "first_setup", "root", "project",
          "settings", "more_bot", "first_bot", "first_lead", "website_bot", "another_lead", "one_less", "answers", "question_answers", "run_team", "updates", "start_again")


@pytest.mark.parametrize("world", WORLDS)
def test_the_samples_are_what_the_handlers_answer(world, request):
    sample = taken(world)
    answered = numbered(sample, request.getfixturevalue(world).files)
    if os.environ.get(WRITE):
        write(world, answered)
        pytest.skip(f"wrote the {world} samples")
    problems = difference(sample, answered)
    assert not problems, "\n".join(problems[:40])


@pytest.mark.parametrize("file", sample_files())
def test_every_sample_says_what_it_is(file):
    """The words a screen builder reads beside the answers, and that each guess names a field that is there."""
    sample = load(file)
    assert all(sample[word] for word in ("door", "about", "command_line")), "the file's head has an empty part"
    for name, case in sample["cases"].items():
        assert case["about"], f"{name} does not say what it is"
        assert ("by_hand" in case) != (case.get("world") in WORLDS), f"{name} is neither a handler's answer nor said to be by hand"
    known = {path for case in sample["cases"].values() for path in paths(case)}
    assert all(sample["guesses"].values()) and not sample["guesses"].keys() - known, "a guess names no field, or gives no reason"
