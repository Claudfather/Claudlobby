"""Who got a fleet's work (#1541, #1643): counts, credit, times and what stays unknown.

A made-up record in memory: a lead that hands work out and three workers. Times are hours before NOW.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from claudlobby.task_state import TASK_EMITTER
from claudlobby.task_work_queries import _TOUCHING_SQL, read_fleet_work
from claudlobby.utilization import BotUtilization, format_work_table, got_nothing
from claudlobby.work_shares import LONGEST, WorkShare, work_shares
from tests.test_task_state import conn  # noqa: F401 — the migrated in-memory plane

NOW = datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc)
BOTS = ["ann", "ben", "cal", "lead"]


def _ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).isoformat()


class Record:
    def __init__(self, conn):  # noqa: F811
        self.conn, self.n = conn, 0
        for name in BOTS:
            self.bot(name)

    def bot(self, name, first_seen=_ago(9000)):
        self.conn.execute("INSERT INTO identity_registry (uid, kind, alias, provisional, first_seen, last_seen)"
                          " VALUES (?, 'actor', ?, 0, ?, ?)", (f"actor_{name}", f"bot:f/{name}", first_seen, _ago(0)))

    def _row(self, table, at, emitter=TASK_EMITTER, fleet="fleet_a", **fields):
        self.n += 1
        seq = self.conn.execute("INSERT INTO ingest_ledger (event_id, family, ingested_at) VALUES (?, ?, ?)",
                                (f"ledger_{self.n:05}", table, _ago(at))).lastrowid
        row = dict(ingest_seq=seq, event_id=f"event_{self.n:05}", schema_version="1.0.0", occurred_at=_ago(at),
                   ingested_at=_ago(at), host_uid="host_test", emitter=emitter, fleet_uid=fleet, **fields)
        self.conn.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                          tuple(row.values()))

    def give(self, task, to, at, by="lead"):
        """One more assignment of ``task``, admitted with its first; the one before must have ended."""
        if not self.conn.execute("SELECT 1 FROM work_items WHERE work_item_id = ?", (task,)).fetchone():
            self._row("work_items", at, work_item_id=task, title=task, created_by_uid="actor_lead")
        self.n += 1
        self._row("assignments", at, assignment_id=f"asg_{self.n:05}", work_item_id=task,
                  assignee_uid=f"actor_{to}", assigned_by_uid=f"actor_{by}")
        return f"asg_{self.n - 1:05}"

    def end(self, task, assignment, event, at, **fields):
        self._row("events", at, kind="task", work_item_id=task, assignment_id=assignment, event=event, **fields)

    def pass_on(self, task, assignment, to, at):
        self.end(task, assignment, "reassigned", at)
        return self.give(task, to, at)

    def close(self, task, assignment, at):
        """The manager's last step: it takes the task over and completes it."""
        self.end(task, self.pass_on(task, assignment, "lead", at), "completed", at)

    def work(self, bots=BOTS):
        return read_fleet_work(self.conn, fleet_uid="fleet_a", fleet="f", bot_names=list(bots), since=NOW - LONGEST)

    def share(self, bot, window="7d") -> WorkShare:
        return work_shares(self.work(), NOW)[bot][window]


@pytest.fixture
def record(conn):  # noqa: F811
    return Record(conn)


def _ends(share: WorkShare) -> dict:
    return {name: value for name in ("finished", "passed_on", "given_back", "failed", "taken_back")
            if (value := getattr(share, name))}


# ── who is credited ──────────────────────────────────────────────────────────

def test_engineer_then_reviewer_then_the_manager_closes(record):
    engineer = record.give("wi_1", "ann", 10)
    reviewer = record.pass_on("wi_1", engineer, "ben", 6)
    record.close("wi_1", reviewer, 5)
    ann, ben, lead = (record.share(bot) for bot in ("ann", "ben", "lead"))
    assert (ann.got, _ends(ann)) == (1, {"passed_on": 1})
    assert (ben.got, _ends(ben)) == (1, {"finished": 1})
    assert (lead.got, _ends(lead), lead.own) == (0, {}, 1)


def test_a_task_that_comes_back_for_another_round_counts_each_time(record):
    first = record.give("wi_1", "ann", 20)
    review = record.pass_on("wi_1", first, "ben", 16)
    again = record.pass_on("wi_1", review, "ann", 14)
    record.close("wi_1", again, 10)
    ann, ben = record.share("ann"), record.share("ben")
    assert (ann.got, _ends(ann)) == (2, {"passed_on": 1, "finished": 1})
    assert (ben.got, _ends(ben)) == (1, {"passed_on": 1})


def test_the_manager_between_two_bots_takes_no_credit(record):
    first = record.give("wi_1", "ann", 20)
    held = record.pass_on("wi_1", first, "lead", 18)
    second = record.pass_on("wi_1", held, "ben", 12)
    record.close("wi_1", second, 10)
    assert _ends(record.share("ann")) == {"passed_on": 1} and _ends(record.share("ben")) == {"finished": 1}


@pytest.mark.parametrize("event, counted", [
    ("completed", "finished"), ("failed", "failed"), ("returned_blocked", "given_back"),
    ("cancelled", "taken_back"), ("expired", "taken_back"), ("superseded", "taken_back"),
])
def test_what_each_end_counts_as(record, event, counted):
    record.end("wi_1", record.give("wi_1", "ann", 10), event, 5)
    assert _ends(record.share("ann")) == {counted: 1}


@pytest.mark.parametrize("last, counted", [("failed", "failed"), ("cancelled", "taken_back"), (None, "taken_back")])
def test_a_task_the_manager_took_over_counts_by_how_the_task_ended(record, last, counted):
    taken = record.pass_on("wi_1", record.give("wi_1", "ann", 10), "lead", 5)
    if last:
        record.end("wi_1", taken if last == "failed" else None, last, 4)
    assert _ends(record.share("ann")) == {counted: 1}


def test_a_task_handed_on_to_the_bot_that_already_has_it_stays_one_piece_of_work(record):
    again = record.pass_on("wi_1", record.give("wi_1", "ann", 20), "ann", 16)
    record.close("wi_1", again, 10)
    ann = record.share("ann")
    assert (ann.got, _ends(ann), ann.median_secs_to_end) == (1, {"finished": 1}, 10 * 3600)
    again = record.pass_on("wi_2", record.give("wi_2", "cal", 20), "cal", 16)
    record.close("wi_2", record.pass_on("wi_2", again, "ben", 12), 10)
    assert (record.share("cal").got, _ends(record.share("cal"))) == (1, {"passed_on": 1})
    record.pass_on("wi_3", record.give("wi_3", "lead", 5, by="lead"), "lead", 4)
    assert record.share("lead").own == 3  # two closes and wi_3, which it gave itself twice in a row


def test_a_task_the_manager_took_and_gave_to_the_same_bot_again_was_not_passed_on(record):
    held = record.pass_on("wi_1", record.give("wi_1", "ann", 20), "lead", 18)
    record.close("wi_1", record.pass_on("wi_1", held, "ann", 12), 10)
    ann = record.share("ann")
    assert (ann.got, _ends(ann)) == (2, {"taken_back": 1, "finished": 1})


# ── windows and times ────────────────────────────────────────────────────────

def test_got_goes_by_the_assignment_and_finished_by_the_end(record):
    record.end("wi_old", record.give("wi_old", "ann", 200), "completed", 30)
    record.give("wi_new", "ann", 3)
    week, day = record.share("ann"), record.share("ann", "24h")
    assert (week.got, week.finished) == (1, 1)
    assert (day.got, day.finished) == (1, 0)


def test_the_median_has_the_wait_before_the_bot_accepted_and_leaves_out_what_was_taken_back(record):
    for task, given, ended in (("wi_1", 50, 49), ("wi_2", 40, 37)):
        assignment = record.give(task, "ann", given)
        record.end(task, assignment, "accepted", ended + 0.5)
        record.end(task, assignment, "completed", ended)
    record.end("wi_3", record.give("wi_3", "ann", 160), "expired", 2)
    assert record.share("ann").median_secs_to_end == 2 * 3600
    assert record.share("ben").median_secs_to_end is None


def test_hours_without_open_work_count_an_overlap_once(record):
    record.end("wi_1", record.give("wi_1", "ann", 100), "completed", 80)
    record.end("wi_2", record.give("wi_2", "ann", 90), "completed", 70)
    record.end("wi_3", record.give("wi_3", "ann", 300), "completed", 160)
    record.give("wi_4", "ann", 10)
    ann = record.share("ann")
    assert ann.secs_counted == 168 * 3600
    assert ann.secs_without_open_work == (168 - 8 - 30 - 10) * 3600
    assert record.share("ben").secs_without_open_work == 168 * 3600


def test_a_task_the_bot_gave_itself_is_open_work(record):
    record.give("wi_1", "lead", 500, by="lead")
    lead = record.share("lead")
    assert (lead.got, lead.own, lead.secs_without_open_work) == (0, 0, 0)


def test_a_new_bot_is_counted_from_its_first_day(record):
    record.bot("new", first_seen=_ago(30))
    share = work_shares(record.work([*BOTS, "new"]), NOW)["new"]
    assert share["7d"].secs_counted == share["7d"].secs_without_open_work == 30 * 3600
    assert share["24h"].secs_counted == 24 * 3600


# ── what is read, and what can't be ──────────────────────────────────────────

def test_only_tasks_open_in_the_window_are_read(record):
    for n in range(5):
        record.end(f"wi_old{n}", record.give(f"wi_old{n}", "ann", 900 + n), "completed", 800)
    record.give("wi_still_open", "ann", 900)
    record.end("wi_ended", record.give("wi_ended", "ben", 900), "completed", 100)
    assert {task.task_id for task in record.work().tasks} == {"wi_still_open", "wi_ended"}
    assert record.work().bots["ann"].open_assignments == 1


def test_the_read_goes_through_indexes(record):
    plan = [row[3] for row in record.conn.execute("EXPLAIN QUERY PLAN " + _TOUCHING_SQL, {
        "bots": '["actor_ann"]', "fleet": "fleet_a", "floor": "2026-09-12", "ends": '["completed"]',
        "old_ends": '["completed"]', "tasks": TASK_EMITTER})]
    assert any("idx_assignments_assignee (assignee_uid=?)" in step for step in plan)
    assert any("idx_events_task_assignment (assignment_id=?)" in step for step in plan)
    assert not [step for step in plan if step.startswith(("SCAN a", "SCAN t", "SCAN w"))]


def _all_unknown(record, bots=BOTS):
    return {bot: windows["7d"] for bot, windows in work_shares(record.work(bots), NOW).items()}


def test_a_broken_link_reads_unknown_and_never_zero(record):
    record.give("wi_1", "ann", 10)
    record.end("wi_1", "asg_missing", "progress", 5)
    assert set(_all_unknown(record).values()) == {WorkShare()}


def test_an_assignment_without_its_task_reads_unknown(record):
    record._row("assignments", 400, assignment_id="asg_alone", work_item_id="wi_gone",
                assignee_uid="actor_ann", assigned_by_uid="actor_lead")
    work = record.work()
    assert [(issue.code, issue.assignment_id) for issue in work.issues] == [("dangling_assignment", "asg_alone")]
    assert _all_unknown(record)["ann"] == WorkShare()


def _lost(record, *end, task="wi_gone", fleet="fleet_a"):
    record._row("assignments", 900, fleet=fleet, assignment_id="asg_alone", work_item_id=task,
                assignee_uid="actor_ann", assigned_by_uid="actor_lead")
    if end:
        record.end(task, "asg_alone", *end)


def _missing_and_ended_in_the_window(record):
    _lost(record, "completed", 50)


def _missing_and_rejected_long_ago(record):
    _lost(record, "rejected", 800)


def _missing_and_withdrawn(record):
    _lost(record)
    record.end("wi_gone", None, "cancelled", 50)


def _missing_and_not_ended(record):
    _lost(record)


def _of_another_team(record):
    record._row("work_items", 900, fleet="fleet_b", work_item_id="wi_theirs", title="t", created_by_uid="actor_x")
    _lost(record, task="wi_theirs")


def _without_a_team(record):
    record._row("work_items", 900, work_item_id="wi_ours", title="t", created_by_uid="actor_lead")
    _lost(record, task="wi_ours", fleet=None)


def _without_a_team_and_ended(record):
    _without_a_team(record)
    record.end("wi_ours", "asg_alone", "completed", 50)


@pytest.mark.parametrize("leftover, answers", [
    (_missing_and_ended_in_the_window, True), (_missing_and_rejected_long_ago, True), (_missing_and_withdrawn, True),
    (_missing_and_not_ended, False), (_of_another_team, True), (_without_a_team, False),
    (_without_a_team_and_ended, True),
])
def test_a_leftover_row_reads_as_in_the_whole_read(record, leftover, answers):
    record.give("wi_1", "ann", 10)
    leftover(record)
    whole = read_fleet_work(record.conn, fleet_uid="fleet_a", fleet="f", bot_names=BOTS)
    seen = [{name: (bot.unavailable, bot.open_assignments) for name, bot in work.bots.items()}
            for work in (whole, record.work())]
    assert seen[0] == seen[1]
    assert seen[1]["ann"][1] == (1 if answers else None)
    assert (record.share("ben").got == 0) is answers


def test_an_old_end_by_an_unknown_producer_is_not_taken_for_an_end(record):
    record.end("wi_1", record.give("wi_1", "ann", 900), "completed", 800, emitter="claudlobby.tasks.v9")
    assert _all_unknown(record)["ann"] == WorkShare()


def test_a_bot_the_record_does_not_know_reads_unknown(record):
    shares = _all_unknown(record, [*BOTS, "nobody"])
    assert shares["nobody"] == WorkShare() and shares["ann"].got == 0


# ── the text ─────────────────────────────────────────────────────────────────

def _bot(name, got, **fields):
    share = WorkShare() if got is None else WorkShare(
        got=got, finished=got, passed_on=fields.pop("passed_on", 0), given_back=0,
        failed=0, taken_back=0, own=fields.pop("own", 0),
        median_secs_to_end=5400.0 if got else None, secs_without_open_work=144000.0, secs_counted=604800.0)
    return BotUtilization(name=name, busy_pct_7d=46.2, observed_secs_7d=600000.0,
                          open_assignments=None if got is None else 2, work={"24h": share, "7d": share}, **fields)


def test_the_sentences_say_who_got_nothing_and_that_the_manager_is_not_counted():
    results = [_bot("ann", 0), _bot("ben", 4), _bot("cal", None), _bot("lead", 0, own=9)]
    assert got_nothing(results, "lead") == (["ann"], ["cal"])
    text = format_work_table(results, "lead")
    assert text[0] == "The last 7 days, and OPEN as it is now (the last 24 hours: --json)"
    assert "Got nothing in the last 7 days, the manager not counted: ann." in text
    assert "Unknown, the record could not answer: cal." in text
    assert "Tasks a bot gave itself are not in GOT: lead 9." in text
    everyone = format_work_table([_bot("ann", 1), _bot("ben", 4), _bot("lead", 0)], "lead")
    assert everyone[-1] == "Every bot but the manager got work in the last 7 days."
    assert format_work_table([_bot("ann", 1)], None)[-1] == "Every bot got work in the last 7 days."
    assert not [line for line in format_work_table(results[2:], "lead") if line.startswith("Every bot")]


def test_a_manager_the_record_cannot_answer_for_is_named_as_unknown():
    results = [_bot("ann", 1), _bot("lead", None)]
    assert got_nothing(results, "lead") == ([], ["lead"])
    assert format_work_table(results, "lead")[-2:] == [
        "Every bot but the manager got work in the last 7 days.", "Unknown, the record could not answer: lead."]


def test_the_table_fits_100_columns_and_starts_with_the_two_that_matter():
    results = [_bot("a-bot-with-a-very-long-name-indeed", 12345, passed_on=77), _bot("ben", None), _bot("lead", 0)]
    _, head, *rows = format_work_table(results, "lead")[:5]
    assert head.split()[:5] == ["BOT", "GOT", "NO", "OPEN", "WORK"]
    assert {len(line) for line in (head, *rows)} == {len(head)} and len(head) <= 100
    assert rows[0].split()[1:5] == ["12345", "40h", "of", "168h"]
    assert "FINISHED  PASSED ON" in head and rows[0].split()[5:7] == ["12345", "77"]
    assert rows[1].split()[1:4] == ["unknown"] * 3
