"""`claudlobby task review`: a bot's verdict on a pull request, posted, reported and shown on the commit (#2188).

`gh` is tests/fixtures/fake-gh-review.py, which keeps what it is sent. The Plane is real. Two tests run the command
through a whole installation with the real report commands; the others stand in for those with the same facts.
"""

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import github_signature, message_operations, review_queries, review_rules, runtime_admission
from claudlobby.__main__ import main
from claudlobby.activation_state import ActivationError
from claudlobby.command_result import CommandFailure
from claudlobby.commands import message_write, task_reviews, task_write
from claudlobby.config import BotConfig
from claudlobby.plane.emit_api import emit_batch
from claudlobby.task_queries import show_task
from tests.conftest import _write_exec
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 (short private root)
from tests.plane_fixtures import plane_root, ro
from tests.test_message_write_cli import _assigned, _generated
from tests.test_releases import installed  # noqa: F401 (cold dependency)
from tests.test_report_retry_uncertain import _QUIET, _SUBMITTED, _Pane
from tests.test_task_read_cli import active  # noqa: F401 (active private Plane)
from tests.test_who_reviewed import LPR, LPR_URL, LREPO, _reviewed, _review_url

FAKE = Path(__file__).parent / "fixtures" / "fake-gh-review.py"
HEAD, OLD = "a" * 40, "b" * 40
DAY = datetime.now(timezone.utc)
CREATED = (DAY - timedelta(days=1)).strftime("%Y-%m-%dT08:00:00Z")
ASG = f"asg_{1:032x}"
FOUND = "The reader drops the last line.\n\nSee `reader.py`."


class GitHub:
    """One open pull request, and the stand-in `gh` first on PATH."""

    def __init__(self, folder, monkeypatch):
        folder.mkdir()
        (folder / "bin").mkdir()
        self.path, self.body = folder / "state.json", folder / "body.md"
        _write_exec(folder / "bin" / "gh", f"#!/bin/sh\nexec {sys.executable} -S {FAKE} \"$@\"\n")
        monkeypatch.setenv("PATH", f"{folder / 'bin'}:{os.environ['PATH']}")
        monkeypatch.setenv("FAKE_GITHUB", str(folder))
        self.path.write_text(json.dumps({
            "repo": LREPO, "number": LPR, "head": HEAD, "state": "OPEN", "created": CREATED, "author": "someone",
            "me": "team-app", "reviews": [], "sent": [], "statuses": [], "calls": [], "broken": "", "signature": ""}))
        self.body.write_text(FOUND)

    def __getattr__(self, name):
        return json.loads(self.path.read_text())[name]

    def set(self, **fields):
        self.path.write_text(json.dumps({**json.loads(self.path.read_text()), **fields}))

    def seed(self, body, node="PRR_old", login="team-app"):
        self.set(reviews=[*self.reviews, {"id": node, "body": body, "author": {"login": login},
                                          "submittedAt": f"{CREATED[:11]}09:00:{len(self.reviews):02}Z"}])


def _argv(github, *more, verdict="--approve", commit=HEAD, request=None):
    return ["task", "review", LREPO, "--pr", str(LPR), "--commit", commit, verdict, "--body-file", str(github.body),
            "--request-id", request or str(uuid4()), *more]


class Team:
    """Bot `w1` of fleet `f`, with a real Plane. Its report commands file the same facts and send nothing."""

    def __init__(self, tmp, monkeypatch, capsys):
        self.root, self.capsys, self.doors = plane_root(tmp, initialize=True), capsys, []
        self.github = GitHub(tmp / "github", monkeypatch)
        self.bot, self.door_fails, self.door_files = "w1", None, True
        bots = {"w1": BotConfig(bot_id="w1", name="Laura", expertise=[]), "w2": BotConfig(bot_id="w2", name="w2", expertise=[])}

        def scope(args):
            fleet = SimpleNamespace(name="f", manager="mgr", bots=bots)
            origin = SimpleNamespace(bot_id=self.bot, fleet=fleet) if self.bot else None
            return nullcontext(SimpleNamespace(root=self.root, package=None, fleet=fleet, origin=origin, release_id=None,
                                               selected=SimpleNamespace(provenance={}), bindings={}))

        def door(args):
            self.doors.append(args)
            if self.door_files:
                _reviewed(self.root, self.bot, datetime.now(timezone.utc).isoformat(), *args.artifact,
                          assignment=getattr(args, "assignment_id", None),
                          status="progress" if args.public_command == "assignment.progress" else "completed")
            if self.door_fails:
                raise CommandFailure(*self.door_fails)
        monkeypatch.setattr(task_reviews, "_scope", scope)
        monkeypatch.setattr(task_reviews, "_plane", lambda scope: ro(self.root))
        monkeypatch.setattr(task_reviews, "_post", lambda args, scope, commit, text:
                            review_queries.post_review(args.repo, args.pr, commit, text))
        monkeypatch.setattr(message_write, "dispatch", door)
        monkeypatch.setattr(task_write, "dispatch", door)

    def review(self, *more, expected=0, **given):
        assert main(["--json", *_argv(self.github, *more, **given)]) == expected
        return json.loads(self.capsys.readouterr().out)

    def said(self, *more, expected=0, **given):
        assert main(_argv(self.github, *more, **given)) == expected
        out = self.capsys.readouterr()
        return (out.out + out.err).strip()

    def opened(self, alias, url=LPR_URL, kind="pr create"):
        """What a bot's `gh pr create` leaves on the Plane."""
        fleet, bot = alias.removeprefix("bot:").split("/")
        who, digits = {"fleet": fleet, "bot": bot}, uuid4().hex
        emit_batch(self.root, [
            github_signature._event("github_post", who, {"id": f"gp_{digits}", "kind": kind, "repo": LREPO, "tasks": []},
                                    f"ev_{digits}"),
            github_signature._event("github_post_sent", who, {"id": f"gp_{digits}", "link": url})], require_commit=True)
        return digits

    def assessed(self):
        with ro(self.root) as conn:
            return review_queries.assess_payloads(conn, review_queries.fetch_payloads(LREPO, pr=LPR, limit=1), LREPO)["prs"][0]

    def untouched(self):
        github = self.github
        return not github.sent and not github.statuses and not self.doors


@pytest.fixture
def team(tmp_path, monkeypatch, capsys):  # noqa: F811
    return Team(tmp_path, monkeypatch, capsys)


# --- the review that is posted -----------------------------------------------------------------


@pytest.mark.parametrize("verdict, words, reads", [("--approve", "approve", review_rules.APPROVE),
                                                   ("--request-changes", "request changes", review_rules.BLOCK)])
def test_the_review_is_a_comment_on_the_commit_that_opens_with_the_verdict(team, verdict, words, reads):
    team.review(verdict=verdict)
    [sent] = team.github.sent
    assert (sent["event"], sent["commit_id"]) == ("COMMENT", HEAD)  # never GitHub's own approval
    first, _, said, _, *own = sent["body"].split("\n")
    assert first == f"**[w1] [VERDICT] {words}** — reviewed at {HEAD}"
    assert said == "A bot wrote this review. It is not a person's approval."
    assert "\n".join(own) == FOUND
    assert team.assessed()["resolved"]["bot:f/w1"] | {"ts": ""} == {"verdict": reads, "said": words, "anchor": HEAD, "ts": ""}


def test_a_bot_whose_id_has_capitals_is_read_as_itself(team):
    team.bot = "W1"
    assert team.review()["data"]["status"]["state"] == "success"


# --- nothing is sent -----------------------------------------------------------------------------


@pytest.mark.parametrize("case, says", [
    ("a person", "A person approves the pull request on GitHub"),
    ("an older commit", f"Review the newest: {HEAD}"),
    ("a closed pull request", "isn't open"),
    ("its own pull request", "you opened this pull request")])
def test_a_review_that_may_not_be_sent_is_refused_and_nothing_goes_out(team, case, says):
    if case == "a person":
        team.bot = None
    elif case == "a closed pull request":
        team.github.set(state="MERGED")
    elif case == "its own pull request":
        team.opened("bot:f/w1")
    error = team.review(expected=4, commit=OLD if case == "an older commit" else HEAD)["error"]
    assert error["code"] == "conflict" and says in error["message"]
    assert team.untouched()


@pytest.mark.parametrize("body, says", [
    ("", "the review is empty"), (" \n", "the review is empty"),
    ("**[w1] [VERDICT] approve** — reviewed at " + OLD, "a verdict line of its own"),
    ("Found one thing.\n\n**Request changes** until it is fixed.", "a verdict line of its own"),
    ("x" * 65001, "over 65,000 characters")])
def test_a_body_that_is_empty_too_long_or_has_its_own_verdict_is_refused(team, body, says):
    team.github.body.write_text(body)
    error = team.review(expected=2)["error"]
    assert error["code"] == "invalid_argument" and says in error["message"]
    assert team.untouched() and not team.github.calls


@pytest.mark.parametrize("given", [{"commit": HEAD[:12]}, {"request": "not-a-uuid"}])
def test_a_short_commit_or_a_bad_request_id_is_refused_first(team, given):
    team.review(expected=2, **given)
    assert not team.github.calls


@pytest.mark.parametrize("broken, says, again", [
    ({"broken": "review"}, "GitHub refused the review: gh exit 1, HTTP 422", False),
    ({"broken": "answer"}, "GitHub did not confirm the review: gh exit 1.", True),
    ({"broken": "login"}, "GitHub did not confirm the review: gh exit 1, HTTP 401.", True),
    ({"elsewhere": 5}, "GitHub did not confirm the review", True)])
def test_without_a_confirmed_address_nothing_is_reported_or_set(team, broken, says, again):
    team.github.set(**broken)
    error = team.review(expected=6)["error"]
    assert says in error["message"]
    assert (error["retryable"], "Run the same command again" in (error["hint"] or "")) == (again, again)
    assert not team.doors and not team.github.statuses


# --- the report ---------------------------------------------------------------------------------


@pytest.mark.parametrize("more, command", [((), "assignment.progress"), (("--ends-task",), "assignment.complete")])
def test_the_report_names_the_review_and_goes_where_the_bot_said(team, more, command):
    data = team.review()["data"]
    team.github.set(head=OLD)
    team.review("--assignment", ASG, *more, commit=OLD, verdict="--request-changes")
    to_manager, on_task = team.doors
    assert (to_manager.public_command, to_manager.status) == ("fleet.reports.submit", "completed")
    assert (on_task.public_command, on_task.assignment_id) == (command, ASG)
    assert (to_manager.artifact, on_task.artifact) == ([_review_url(1)], [_review_url(2)])
    assert to_manager.pr == on_task.pr == [LPR_URL] and to_manager.pr_role == on_task.pr_role == "reviewed"
    assert to_manager.summary == f"APPROVE {HEAD}, the review of {LREPO}#{LPR}"
    assert on_task.summary == f"CHANGES {OLD}, the review of {LREPO}#{LPR}"
    assert data["review_url"] == _review_url(1) and data["report_id"].startswith("msg_")


@pytest.mark.parametrize("more, says", [
    (("--ends-task",), "--ends-task needs --assignment"),
    (("--assignment", ""), "needs the full assignment ID"), (("--assignment", ASG[:12]), "needs the full assignment ID")])
def test_an_assignment_that_is_missing_or_not_named_in_full_is_refused_first(team, more, says):
    error = team.review(*more, expected=2)["error"]
    assert error["code"] == "invalid_argument" and says in error["message"]
    assert team.untouched() and not team.github.calls


def test_a_report_filed_elsewhere_does_not_stand_in_for_the_one_asked_for(team):
    """On the assignment after one to the manager, and one that ends it after one that left it open."""
    for more, reported in ((), True), (("--assignment", ASG), True), (("--assignment", ASG), False), \
            (("--assignment", ASG, "--ends-task"), True), (("--assignment", ASG, "--ends-task"), False), \
            (("--assignment", ASG), False), ((), False):
        assert team.review(*more)["data"]["reported_now"] == reported, more
    assert len(team.github.sent) == 1 and [door.public_command for door in team.doors] == [
        "fleet.reports.submit", "assignment.progress", "assignment.complete"]


def test_a_report_that_was_not_filed_leaves_no_status(team):
    team.door_files, team.door_fails = False, ("conflict", "the assignment is not yours")
    out = team.review("--assignment", ASG, expected=4)
    assert "its report was not filed" in out["error"]["message"] and "the assignment is not yours" in out["error"]["message"]
    assert out["data"]["review_url"] == _review_url(1) and out["data"]["report_id"] is None
    assert not team.github.statuses
    team.door_files, team.door_fails = True, None
    out = team.review()  # without the assignment
    assert out["data"]["report_id"] and len(team.github.sent) == 1 and len(team.github.statuses) == 1


def test_a_filed_report_whose_notice_failed_still_gets_its_status(team):
    team.door_fails = ("notification_failed", "the manager was not told")
    out = team.review(expected=5)
    assert out["error"]["code"] == "notification_failed" and "stand" in out["error"]["message"]
    assert out["data"]["report_id"] and out["data"]["status"]["state"] == "success"


# --- the status ---------------------------------------------------------------------------------


def _other(team, bot, verdict, commit, fleet="f", report=True):
    n = len(team.github.reviews) + 1
    team.github.seed(f"**[{bot}] [VERDICT] {verdict}** — reviewed at {commit}", node=f"PRR_{n}")
    if report:
        _reviewed(team.root, bot, f"{CREATED[:11]}09:00:30Z", _review_url(n), fleet=fleet)


@pytest.mark.parametrize("case, verdict, state, words", [
    ("another login", "--approve", "success", "Laura (a bot) approved this commit"),
    ("another bot's record", "--approve", "success", "Laura (a bot) approved this commit"),
    ("nothing says who", "--approve", "pending", "Laura (a bot) approved; who opened this isn't recorded"),
    ("", "--request-changes", "failure", "Laura (a bot) asked for changes"),
    ("an older block", "--approve", "failure", "W2 (a bot) asked for changes"),
    ("a block with no report", "--approve", "failure", "A review with no report on record asks for changes")])
def test_the_status_says_what_task_reviews_resolves(team, case, verdict, state, words):
    if case in ("another bot's record", "nothing says who"):
        team.github.set(author="app/team-app")  # as `gh pr view` spells the App that also posts the review
    if case == "another bot's record":
        team.opened("bot:f/w2")
    if case == "an older block":
        _other(team, "w2", "request changes", OLD)
    if case == "a block with no report":
        _other(team, "w2", "request changes", OLD, report=False)
    data = team.review(verdict=verdict)["data"]
    [status] = team.github.statuses
    assert status == {"commit": HEAD, "context": "Team review", "state": state, "description": words,
                      "target_url": data["review_url"]}
    assert data["status"] == {"context": "Team review", "state": state, "description": words}


def test_a_bots_new_approval_lifts_its_own_older_block(team):
    _other(team, "w1", "request changes", OLD)
    assert team.review()["data"]["status"]["state"] == "success"


def test_the_words_of_a_status_fit_githubs_limit():
    resolved = {"bot:f/w1": {"verdict": review_rules.APPROVE, "anchor": HEAD}}
    for blocking, known in ((["bot:f/w1"], True), ([], True), ([], False)):
        said = review_queries.team_status({"blocking": blocking, "resolved": resolved}, "bot:f/w1", HEAD, known,
                                          lambda alias: "L" * 200)
        assert len(said[1]) == 140


def test_an_approval_of_another_commit_or_one_not_counted_is_no_status():
    for resolved in ({}, {"bot:f/w1": {"verdict": review_rules.APPROVE, "anchor": OLD}}):
        assert review_queries.team_status({"blocking": [], "resolved": resolved}, "bot:f/w1", HEAD, True, str) is None


@pytest.mark.parametrize("broken", ["no right", "not shown"])
def test_a_login_that_may_not_set_a_status_ends_well_and_says_so(team, broken):
    team.github.set(broken=broken)
    said = team.said()
    assert 'No "Team review" status: this GitHub login may not set one on org/repo.' in said
    assert "The review and the report stand." in said and "Commit statuses: read and write" in said
    data = team.review()["data"]
    assert data["status"] is None and data["no_status"] in said


@pytest.mark.parametrize("broken", ["status", "limit"])
def test_a_status_that_failed_for_another_reason_is_set_by_the_next_run(team, broken):
    team.github.set(broken=broken)
    out = team.review(expected=6)
    assert out["data"]["review_url"] and out["data"]["report_id"] and out["error"]["retryable"]
    team.github.set(broken="")
    assert team.review()["data"]["status"]["state"] == "success"
    assert len(team.github.sent) == len(team.doors) == 1


def test_a_status_that_github_refuses_is_not_asked_for_again(team):
    team.github.set(broken="refused")
    out = team.review(expected=6)
    assert "the review and the report stand, but no status was set: gh exit 1, HTTP 422" in out["error"]["message"]
    assert (out["error"]["retryable"], out["error"]["hint"]) == (False, None) and out["data"]["report_id"]


# --- running it again ----------------------------------------------------------------------------


def test_a_second_run_repeats_nothing_and_sets_the_status_again(team):
    team.github.set(signature=f"\n\n— Laura, reviewer\n<!-- claudlobby:gp_{uuid4().hex} -->")
    team.github.body.write_text("Thanks @someone.\n\n```\nleft open")
    first = team.review()["data"]
    # GitHub holds what the signer made of the text: no handle that notifies, and the code block closed
    [posted] = team.github.reviews
    posted["body"] = posted["body"].replace("@someone", "`someone`").replace("left open", "left open\n```")
    team.github.set(reviews=[posted])
    second = team.review()["data"]
    assert (first["posted_now"], first["reported_now"]) == (True, True)
    assert (second["posted_now"], second["reported_now"]) == (False, False)
    assert (second["review_url"], second["report_id"]) == (first["review_url"], first["report_id"])
    assert len(team.github.sent) == len(team.doors) == 1 and len(team.github.statuses) == 2


def test_a_review_whose_answer_was_lost_is_found_again_even_when_the_pull_request_moved_on(team):
    team.github.set(broken="answer")
    team.review(expected=6)
    team.github.set(broken="", head=OLD)
    data = team.review()["data"]
    assert not data["posted_now"] and data["reported_now"] and len(team.github.sent) == 1
    assert team.github.statuses[0]["commit"] == HEAD


@pytest.mark.parametrize("change", ["words", "verdict", "superseded", "another team's bot"])
def test_only_this_bots_newest_review_with_this_text_counts_as_posted(team, change):
    if change == "another team's bot":
        digits = team.opened("bot:g/w1", url=_review_url(1), kind="review")
        team.github.set(signature=f"\n\n— Laura\n<!-- claudlobby:gp_{digits} -->")
    team.review()
    if change == "words":
        team.github.body.write_text(FOUND + " And one more.")
    if change == "superseded":
        _other(team, "w1", "request changes", HEAD)
        team.github.set(reviews=[team.github.reviews[0], {**team.github.reviews[1], "submittedAt": f"{CREATED[:11]}13:00:00Z"}])
    team.review(verdict="--request-changes" if change == "verdict" else "--approve")
    assert len(team.github.sent) == 2


# --- who opened it ---------------------------------------------------------------------------------


def test_opened_by_is_the_bot_whose_record_has_the_pull_requests_address(team):
    team.opened("bot:f/w2", url=LPR_URL + "0")       # another pull request
    team.opened("bot:f/w2", kind="pr edit")          # not its opening
    assert team.assessed()["opened_by"] is None
    team.opened("bot:g/w3", url=LPR_URL.replace("org/repo", "Org/Repo"))
    team.opened("bot:f/w1", url=LPR_URL + "#" + "x" * 20000)  # a record cut at its limit is no JSON
    team.opened("bot:f/w1", kind="pr create" + "x" * 20000)
    with ro(team.root) as conn:
        assert conn.execute("SELECT count(*) FROM events WHERE detail_truncated = 1").fetchone()[0] == 2
    assert team.assessed()["opened_by"] == "bot:g/w3"


def test_opened_by_reads_the_whole_record_when_github_gives_no_time(team):
    team.opened("bot:f/w2")
    with ro(team.root) as conn:
        assert review_queries.opened_by(conn, [{"number": LPR}], LREPO) == {LPR: "bot:f/w2"}
        assert review_queries.opened_by(conn, [{"number": LPR, "createdAt": "2999-01-01T00:00:00Z"}], LREPO) == {}


# --- the whole command ------------------------------------------------------------------------------


@pytest.fixture
def whole(active, tmp_path, monkeypatch, capsys):  # noqa: F811
    root, host = active
    _generated(monkeypatch, root, host.installation)
    _ctx, _task, assigned = _assigned(root)
    _generated(monkeypatch, root, host.installation, bot="worker")
    pane = _Pane(monkeypatch, _SUBMITTED, _SUBMITTED)
    pane.native(monkeypatch, message_operations, "send_committed_native_attempt")
    pane.native(monkeypatch, message_operations, "send_unlinked_report", **_QUIET)
    github = GitHub(tmp_path / "github", monkeypatch)

    def run(*argv, expected=0):
        assert main(["--root", str(root), "--json", *argv]) == expected
        return json.loads(capsys.readouterr().out)
    return SimpleNamespace(root=root, github=github, run=run, assignment=assigned.assignment_id, pane=pane)


@pytest.mark.parametrize("more, state", [((), "active"), (("--ends-task",), "closed")])
def test_a_review_on_an_assignment_leaves_it_open_unless_it_ends_the_task(whole, more, state):
    given = _argv(whole.github, "--assignment", whole.assignment, *more)
    out = whole.run(*given)
    assert out["data"]["status"] == {"context": "Team review", "state": "success",
                                     "description": "Worker (a bot) approved this commit"}
    shown = whole.run("assignment", "show", whole.assignment)["data"]["assignment"]
    assert shown["state"] == state and whole.pane.sends == [out["data"]["report_id"]]  # the manager is told
    read = whole.run("task", "reviews", LREPO, "--pr", str(LPR))["data"]
    assert read["prs"][0]["resolved"]["bot:example/worker"]["verdict"] == review_rules.APPROVE
    assert read["prs"][0]["opened_by"] is None and read["attribution_events"][0]["events"][0]["method"] == "url"
    for same in given, _argv(whole.github, "--assignment", whole.assignment, *more):  # this request again, and a new one
        again = whole.run(*same)["data"]
        assert (again["posted_now"], again["reported_now"], again["report_id"]) == (False, False, out["data"]["report_id"])
    assert len(whole.github.sent) == len(whole.pane.sends) == 1


def test_one_request_id_for_leaving_the_task_open_and_then_ending_it_ends_nothing(whole):
    given = _argv(whole.github, "--assignment", whole.assignment)
    whole.run(*given)
    error = whole.run(*given, "--ends-task", expected=4)["error"]
    assert "its report was not filed" in error["message"] and "a new --request-id" in error["hint"]
    assert whole.run("assignment", "show", whole.assignment)["data"]["assignment"]["state"] == "active"
    assert len(whole.github.sent) == len(whole.pane.sends) == 1


def _reviewed_task(whole):
    """The task of the assignment, and the bot that reported on it."""
    task_id = whole.run("assignment", "show", whole.assignment)["data"]["assignment"]["task_id"]
    with ro(whole.root) as conn:
        [(uid, fleet_uid)] = conn.execute("SELECT DISTINCT actor_uid, fleet_uid FROM events"
                                          " WHERE event IN ('progress', 'completed')").fetchall()
        return show_task(conn, task_id, fleet_uid=fleet_uid), uid


@pytest.mark.parametrize("more", [(), ("--ends-task",)])
@pytest.mark.parametrize("verdict, reads", [("--approve", "approve"), ("--request-changes", "changes")])
def test_an_approval_card_and_the_finished_list_read_the_commands_own_report(whole, verdict, reads, more):
    """Both go by the opening of a report by one of the team's checkers, whatever that bot is called."""
    whole.run(*_argv(whole.github, "--assignment", whole.assignment, *more, verdict=verdict, commit=HEAD.upper()))
    task, uid = _reviewed_task(whole)
    bot, _event, _words, said = review_queries.review_of(task, {"worker": uid}, HEAD)
    newest = review_queries.newest_review(task, {"worker": uid})
    assert (bot, said) == (newest["by"], newest["verdict"]) == ("worker", reads) and newest["commit"] == HEAD
    assert review_queries.review_of(task, {"worker": uid}, OLD) is None  # a newer commit, which nobody reviewed yet
    assert review_queries.review_of(task, {}, HEAD) is None  # the bot is no checker of its team


def test_changes_asked_after_an_approval_stand_on_the_card_and_in_the_finished_list(whole):
    for verdict in "--approve", "--request-changes":
        assert whole.run(*_argv(whole.github, "--assignment", whole.assignment, verdict=verdict))["data"]["reported_now"]
    task, uid = _reviewed_task(whole)
    assert review_queries.review_of(task, {"worker": uid}, HEAD)[3] == "changes"
    assert review_queries.newest_review(task, {"worker": uid})["verdict"] == "changes"


def test_a_checker_that_ends_its_work_in_other_words_keeps_its_verdict(whole):
    for verb, words in ("progress", f"APPROVE {HEAD} reads well"), ("complete", f"Done, {HEAD} is reviewed"):
        whole.run("assignment", verb, whole.assignment, "--summary", words, "--request-id", str(uuid4()))
    task, uid = _reviewed_task(whole)
    assert review_queries.review_of(task, {"worker": uid}, HEAD)[3] == "approve"
    assert review_queries.newest_review(task, {"worker": uid})["verdict"] == "approve"


def test_a_review_without_an_assignment_reports_to_the_manager(whole, monkeypatch):
    def refused(*_, **__):
        raise ActivationError("an update is running")
    with monkeypatch.context() as during:  # its report would be refused, so nothing is posted
        during.setattr(runtime_admission, "mutation_admission", refused)
        held = whole.run(*_argv(whole.github, verdict="--request-changes"), expected=4)
    assert "host update status" in held["error"]["hint"] and not whole.github.sent
    data = whole.run(*_argv(whole.github, verdict="--request-changes"))["data"]
    assert data["status"]["state"] == "failure" and whole.pane.sends == [data["report_id"]]
    sent = json.dumps(whole.run("message", "show", data["report_id"])["data"])
    assert "bot:example/manager" in sent and data["review_url"] in sent
