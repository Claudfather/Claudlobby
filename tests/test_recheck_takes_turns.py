"""A recheck digest names at most eight overdue tasks, so the tasks take turns (#4143).

First come the tasks nobody was asked about for their current assignment, then the one whose last
ask is the longest ago. Each case runs the real recheck on a private Plane, by a made-up clock; how
a digest's send ended is the only thing the case itself says.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import task_operations as tasks, task_questions, task_recheck
from claudlobby.plane import emit_api
from claudlobby.request_queries import read_request
from tests.test_recheck_ask_names_workstream import _timer
from tests.test_task_operations import _manager_route
from tests.test_task_operations import estate  # noqa: F401 — private real-Plane fixture

ALL = 41
START = datetime(2026, 9, 28, tzinfo=timezone.utc)


class Team:
    """A team with overdue tasks, and the timer that asks its manager about them."""

    def __init__(self, ctx, conn, monkeypatch):
        self.manager, self.conn, self.now, self.ends = ctx, conn, START, {}
        self.timer = _timer(ctx, conn)
        self.route = _manager_route(self.timer)
        team = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                team.now += timedelta(microseconds=1)  # no two looks at a clock read the same
                return team.now

        def with_its_end(root, fleet_uid, request_id):
            sent = SimpleNamespace(transport=SimpleNamespace(status=team.ends[request_id]))
            return replace(read_request(root, fleet_uid, request_id), transmissions=(sent,))

        for module in (emit_api, tasks, task_recheck):
            monkeypatch.setattr(module, "datetime", Clock)
        monkeypatch.setattr(task_recheck, "read_request", with_its_end)

    def overdue(self, count):
        """This many tasks, admitted one after the other nine days before the start."""
        self.now = START - timedelta(days=9)
        ids = [tasks.admit(self.manager, str(uuid4()), title=f"Task {number}").task_id for number in range(count)]
        self.now = START
        return ids

    def digest(self, hours, end="submitted", request_id=None):
        """The digest so many hours after the start; `end` is how its send ended, or says it by the tasks named."""
        self.now = START + timedelta(hours=hours)
        request_id = request_id or str(uuid4())
        result = task_recheck.recheck(self.timer, request_id, route=self.route, max_age_h=48, repeat_h=24)
        self.ends[request_id] = end(result.task_ids) if callable(end) else end
        return result

    def named(self, hours, end="submitted"):
        return list(self.digest(hours, end).task_ids)

    def asks(self):
        return self.conn.execute("SELECT COUNT(*) FROM communications WHERE source_ref LIKE 'task-recheck:%'"
                                 ).fetchone()[0]


@pytest.fixture
def team(estate, monkeypatch):  # noqa: F811
    return Team(*estate, monkeypatch)


def test_every_overdue_task_is_named_in_turn_and_the_turns_go_on(team):
    ids = team.overdue(ALL)
    digests = {hours: team.named(hours) for hours in range(0, 7 * 24, 6)}
    assert {name for hours in range(0, 36, 6) for name in digests[hours]} == set(ids), "all within six digests"
    assert {len(named) for named in digests.values()} == {8}
    in_a_row = [name for named in digests.values() for name in named]
    assert in_a_row == [ids[place % ALL] for place in range(len(in_a_row))], "and then round again, in turn"
    for name in ids:
        at = [hours for hours, named in digests.items() if name in named]
        assert len(at) >= 5 and min(later - earlier for earlier, later in zip(at, at[1:])) >= 24


def test_no_task_is_named_twice_inside_its_24_hours(team):
    ids = team.overdue(9)
    assert team.named(0) == ids[:8]
    second = team.digest(23)
    assert list(second.task_ids) == ids[8:] and second.selection.held == 8
    assert team.named(23.5) == []
    assert team.named(24.5) == ids[:8], "their 24 hours are over, those of the ninth are not"


def test_after_a_failed_send_its_tasks_may_be_asked_about_at_once_behind_those_that_waited_longer(team):
    ids = team.overdue(9)
    assert team.named(0, "failed") == ids[:8]
    assert team.named(0.1) == [ids[8], *ids[:7]]
    assert team.named(0.2) == [ids[7]]


def test_eight_tasks_whose_send_always_fails_do_not_hold_up_the_rest(team):
    ids = team.overdue(16)
    stuck, others = ids[:8], ids[8:]

    def end(named):
        return "failed" if set(named) & set(stuck) else "submitted"
    digests = [team.named(hours, end) for hours in range(0, 4 * 24, 6)]
    assert digests[:2] == [stuck, others]
    assert [place for place, named in enumerate(digests) if named == others] == [1, 6, 11]
    assert all(named in (stuck, others) for named in digests), "the eight are tried again in between"


def test_a_failed_ask_whose_time_cannot_be_read_costs_no_digest(team):
    ids = team.overdue(3)
    assert team.named(0, "failed") == ids
    team.conn.execute("UPDATE communications SET occurred_at='some day' WHERE work_item_id IN (?, ?)", ids[1:])
    assert team.named(6) == [ids[1], ids[2], ids[0]], "it counts as never asked"
    assert team.named(12) == []


def test_tasks_of_a_digest_whose_end_is_unclear_are_left_alone(team):
    ids = team.overdue(9)
    assert team.named(0, "unknown") == ids[:8]
    for hours in (6, 78):
        later = team.digest(hours)
        assert list(later.task_ids) == ids[8:] and later.selection.uncertain == 8


def test_a_task_that_waits_for_a_person_is_left_out_and_has_its_turn_after_the_answer(team):
    ids = team.overdue(9)
    tasks.escalate(team.manager, str(uuid4()), ids[8], question="Open on Sundays?")
    first = team.digest(0)
    assert list(first.task_ids) == ids[:8] and first.selection.waiting == 1
    question = team.conn.execute("SELECT event_id FROM events WHERE event='escalated'").fetchone()[0]
    task_questions.answer_question(team.timer, str(uuid4()), question, text="Yes.", keep_words=True)
    assert team.named(24.5) == [ids[8], *ids[:7]]


def test_a_persons_standing_goal_is_never_named(team):
    ids = team.overdue(9)
    tasks.assign(team.timer, str(uuid4()), ids[0], bot_id="worker", expected_by=tasks.OPEN_ENDED)
    for hours in (0, 24.5, 49):
        digest = team.digest(hours)
        assert list(digest.task_ids) == ids[1:] and digest.selection.standing_task_ids == (ids[0],)


def test_a_new_assignment_of_a_task_comes_first_again(team):
    ids = team.overdue(10)
    past = (START - timedelta(hours=1)).isoformat()
    tasks.assign(team.manager, str(uuid4()), ids[5], bot_id="worker", expected_by=past)
    assert team.named(0) == ids[:8] and team.named(6) == ids[8:]
    tasks.reassign(team.manager, str(uuid4()), ids[5], bot_id="other", reason="Next worker", expected_by=past)
    assert team.named(30.5) == [ids[5], *ids[:5], *ids[6:8]]


def test_the_same_request_again_names_the_same_tasks_and_takes_no_turn(team):
    ids, request_id = team.overdue(9), str(uuid4())
    assert list(team.digest(0, request_id=request_id).task_ids) == ids[:8] and team.asks() == 8
    again = team.digest(30, request_id=request_id)
    assert again.replayed and list(again.task_ids) == ids[:8] and team.asks() == 8
    assert team.named(30) == [ids[8], *ids[:7]]
