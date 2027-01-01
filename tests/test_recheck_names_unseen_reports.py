"""The recheck's digest also names the reports to the manager whose notice has no receipt (#2842).

Each case runs the real recheck on a private Plane, by a made-up clock. The case says how a digest's send ended and
which receipts came; everything else is what the recheck recorded.
"""
from datetime import timedelta
import json
from pathlib import Path
from uuid import uuid4

import pytest

from claudlobby import application_tasks, message_operations, operation_context, task_operations as tasks, task_recheck
from claudlobby.message_transport import TransportOutcome
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.ids import mint_msg_id
from claudlobby.plane.view import _fetch_channel
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — for active
from tests.plane_fixtures import ro
from tests.test_recheck_takes_turns import START, Team
from tests.test_releases import installed  # noqa: F401 — dependency of cold
from tests.test_task_operations import estate  # noqa: F401 — private real-Plane fixture
from tests.test_task_recheck import _admit, _recheck
from tests.test_task_write_cli import active  # noqa: F401 — shared private activated fixture

FLEET = "example"
WIRE = "sha256:" + "a" * 64
LIST = "List them with claudlobby --json fleet reports list --unacknowledged."


def _emit(root, event_type, at, payload, *, emitter="t", ref=None):
    emit_batch(root, [{"event_type": event_type, "emitter": emitter, "fleet": FLEET, "occurred_at": at.isoformat(),
                       **({"source_ref": ref} if ref else {}), "payload": payload}], require_commit=True)


def _report(root, at, *, to="manager", status="completed"):
    """A report as the report door lands it: its message, then the row that names its status."""
    msg = mint_msg_id()
    ref = f"report-back:{msg}"
    _emit(root, "communication", at, {
        "msg_id": msg, "sender": f"bot:{FLEET}/worker", "recipient": f"bot:{FLEET}/{to}", "recipient_raw": to,
        "message_class": "report", "body": "words of a worker"}, emitter="report-back", ref=ref)
    _emit(root, "system", at, {"event": "report_status", "subject_kind": "actor", "subject": f"bot:{FLEET}/worker",
                               "data": {"status": status, "msg_id": msg}}, emitter="report-back", ref=ref)
    return msg


def _transmission(msg, state, *, to="manager"):
    proof = {"received_bytes": 99, "received_sha256": WIRE} if state == "received" else {
        "wire_bytes": 99, "wire_sha256": WIRE}
    return {"msg_id": msg, "attempt_no": 1, "carrier": "tmux", "destination": to, "state": state, **proof}


def _arrives(root, msg, at, *, to="manager"):
    _emit(root, "transmission", at, _transmission(msg, "pane_submitted", to=to))
    _emit(root, "transmission", at, _transmission(msg, "received", to=to))


class Reports(Team):
    """The team of the turns' tests, with reports to its manager and no overdue task."""

    def __init__(self, ctx, conn, monkeypatch):
        super().__init__(ctx, conn, monkeypatch)
        self.root = ctx.root
        self.a_receipt(-48)

    def at(self, hours):
        return START + timedelta(hours=hours)

    def a_receipt(self, hours, *, to="manager"):
        """A message this bot received, so that a missing receipt means something."""
        msg = mint_msg_id()
        _emit(self.root, "communication", self.at(hours), {
            "msg_id": msg, "sender": f"bot:{FLEET}/worker", "recipient": f"bot:{FLEET}/{to}", "recipient_raw": to,
            "message_class": "chat", "body": "hello"})
        _arrives(self.root, msg, self.at(hours), to=to)

    def report(self, hours, **more):
        return _report(self.root, self.at(hours), **more)

    def arrives(self, digest):
        _arrives(self.root, digest.message_id, self.now)

    def told(self, hours, end="submitted", *, arrives=False):
        """The reports this round's digest names, or None when it sent no digest."""
        digest = self.digest(hours, end)
        if digest.message_id is None:
            return None
        if arrives:
            self.arrives(digest)
        assert digest.body.startswith(task_recheck.DIGEST_OPENING) and "words of a worker" not in digest.body
        named = digest.body.partition("their notice arrived: ")[2].partition(".")[0]
        return named.replace(" and ", ", ").split(", ") if named else []


@pytest.fixture
def team(estate, monkeypatch):  # noqa: F811
    return Reports(*estate, monkeypatch)


def test_a_round_without_a_due_task_names_the_report_and_only_once(team):
    msg = team.report(-1)
    digest = team.digest(0)
    assert digest.task_ids == () and digest.body == (
        "[Claudlobby task recheck] example: no task to ask about this time for current manager manager; requested by"
        f" human:operator. 1 report(s) to this manager have no proof that their notice arrived: {msg}. {LIST}")
    team.arrives(digest)
    assert team.told(6) is None and team.told(200) is None


def test_a_report_too_young_for_one_digest_is_named_by_the_next(team):
    """Its receipt may still be on its way for a quarter of an hour. The next digest starts at that line of the last
    one that arrived, not at its time, so nothing falls between the two."""
    old, young = team.report(-1), team.report(-14 / 60)
    assert team.told(0, arrives=True) == [old]
    assert team.told(6, arrives=True) == [young]
    assert team.told(12) is None


def test_the_line_between_two_digests_leaves_out_nothing_and_names_nothing_twice(team):
    """Reports on both sides of the line, a millionth of a second apart: a digest that is stamped with a later look at
    the clock than its reports were chosen by would lose those between the two."""
    around = [team.report(-0.25 + moment / 3.6e9) for moment in (*range(40), 100, 1000)]
    first = team.digest(0)
    team.arrives(first)
    second = team.digest(6)
    assert first.selection.reports and second.selection.reports
    assert first.selection.reports + second.selection.reports == tuple(around)


def test_a_refused_digest_names_its_report_again_in_the_next_round(team):
    msg = team.report(-1)
    assert team.told(0, "failed") == [msg] and team.told(6, "failed") == [msg]
    assert team.told(12, arrives=True) == [msg]
    assert team.told(18) is None


@pytest.mark.parametrize("end", ["submitted", "unknown"])
def test_a_digest_without_a_receipt_is_repeated_after_the_repeat_window(team, end):
    msg = team.report(-1)
    assert team.told(0, end) == [msg]
    held = team.digest(18)
    assert held.message_id is None and held.selection.reports == () and held.selection.reports_held == 1
    assert team.told(24.1, end) == [msg]


def test_a_digest_that_goes_out_anyway_names_the_waiting_report_too(team):
    """Otherwise its own receipt would end the wait of a report that only an unproven digest had named."""
    first = team.report(-1)
    assert team.told(0) == [first]
    second = team.report(2)
    assert team.told(6, arrives=True) == [first, second]
    assert team.told(12) is None and team.told(30) is None


def test_the_sentence_ends_a_digest_that_asks_about_tasks_and_changes_nothing_else_in_it(team):
    task = team.overdue(1)[0]
    alone = team.digest(0)
    assert alone.task_ids == (task,) and "report(s)" not in alone.body
    team.arrives(alone)
    msg = team.report(20)
    both = team.digest(25)
    assert both.task_ids == (task,)
    assert both.body == (f"{alone.body} 1 report(s) to this manager have no proof that their notice arrived:"
                         f" {msg}. {LIST}")


@pytest.mark.parametrize(("count", "end"), [(5, ""), (6, " and 1 more"), (8, " and 3 more")])
def test_the_five_oldest_are_named_and_the_rest_is_counted(team, count, end):
    ids = [team.report(-10 + number) for number in range(count)]
    digest = team.digest(0)
    assert digest.selection.reports == tuple(ids)
    assert digest.body.endswith(f" {count} report(s) to this manager have no proof that their notice arrived:"
                                f" {', '.join(ids[:5])}{end}. {LIST}")


def _received(team):
    _arrives(team.root, team.report(-1), team.at(-1))


def _acknowledged(team):
    msg = team.report(-1)
    with ro(team.root) as conn:
        seq = conn.execute("SELECT ingest_seq FROM communications WHERE msg_id=?", (msg,)).fetchone()[0]
    _emit(team.root, "system", team.at(-0.5), {
        "event": "reports_acked", "subject_kind": "actor", "subject": f"bot:{FLEET}/manager",
        "data": {"acked_through_seq": seq, "acked_through_ts": team.at(-1).isoformat(), "count": 1}}, emitter="brief")


def _checked_in(team, hours=-0.5):
    _emit(team.root, "system", team.at(hours), {
        "event": "checkin_triggered", "subject_kind": "actor", "subject": f"bot:{FLEET}/manager",
        "data": {"source": "manager-checkin", "data": {"bot": "manager"}}}, emitter="manager-checkin",
        ref="fleet-events:sha:" + uuid4().hex)


@pytest.mark.parametrize("what", [
    _received, _acknowledged, lambda team: (team.report(-1), _checked_in(team)),
    lambda team: team.report(-1, status="progress"),
    lambda team: (team.a_receipt(-40, to="other"), team.report(-1, to="other")),
], ids=["its receipt is there", "acknowledged", "a check-in has shown it", "a progress note", "to another bot"])
def test_a_report_the_manager_knows_of_sends_no_digest(team, what):
    what(team)
    assert team.told(0) is None
    assert team.told(6) is None


def test_a_report_after_the_newest_check_in_is_named(team):
    _checked_in(team, -2)
    msg = team.report(-1)
    assert team.told(0) == [msg]


def test_a_manager_that_never_recorded_a_receipt_is_told_nothing(estate, monkeypatch):  # noqa: F811
    monkeypatch.setattr(Reports, "a_receipt", lambda *a, **k: None)
    team = Reports(*estate, monkeypatch)
    team.report(-1)
    assert team.told(0) is None


@pytest.mark.parametrize(("state", "named"), [("received", False), ("pane_submitted", True)])
def test_a_receipt_that_still_waits_in_the_queue_counts_as_there(team, state, named):
    msg = team.report(-1)
    queue = team.root / "state" / "plane" / "spool"
    queue.mkdir(parents=True, exist_ok=True)
    (queue / f"{uuid4().hex}.json").write_text(json.dumps(
        {"requests": [{"event_type": "transmission", "payload": _transmission(msg, state)}]}))
    assert team.told(0) == ([msg] if named else None)


def test_the_same_request_again_sends_nothing_and_names_no_task(team):
    team.report(-1)
    request_id = str(uuid4())
    first = team.digest(0, request_id=request_id)
    again = team.digest(1, request_id=request_id)
    assert first.message_id is not None and first.task_ids == ()
    assert again.replayed and again.message_id == first.message_id and again.task_ids == () and again.body is None


def test_no_digest_goes_out_when_the_reports_cannot_be_read(team, monkeypatch):
    """One that arrived without its reports would end their wait."""
    team.overdue(1)
    team.report(-1)
    beside = Path(task_recheck.__file__).with_name("_runtime_scripts")
    readers = task_recheck.load_lib_module(beside, "plane-readers.py")

    def unreadable(*_, **__):
        raise readers.PlaneUnreachable("no reports")

    monkeypatch.setattr(readers, "report_rows", unreadable)
    monkeypatch.setattr(task_recheck, "load_lib_module", lambda *_: readers)
    before = team.asks()
    with pytest.raises(tasks.TaskOperationUnavailableError, match="reports cannot be read"):
        team.digest(0)
    assert team.asks() == before


def _sends(monkeypatch, outcome):
    """Every send ends like this, and nobody waits for a receipt. Returns the bodies that were sent."""
    monkeypatch.setattr(operation_context, "_local_operator_alias", lambda: "human:operator")
    monkeypatch.setattr(application_tasks, "_RECEIPT_WAIT_S", 0)
    strict, sent = message_operations.send_committed_native_attempt, []

    def send(*args, **kwargs):
        def native(*_, **options):
            sent.append(options["body"])
            return outcome
        return strict(*args, transport=native, **kwargs)

    monkeypatch.setattr(message_operations, "send_committed_native_attempt", send)
    return sent


def _old_report(root):
    """A manager that has received something before, and an old report to it."""
    known = mint_msg_id()
    _emit(root, "communication", START, {
        "msg_id": known, "sender": f"bot:{FLEET}/worker", "recipient": f"bot:{FLEET}/manager",
        "recipient_raw": "manager", "message_class": "chat", "body": "hello"})
    _arrives(root, known, START)
    return _report(root, START)


def test_a_preview_shows_the_digest_and_records_nothing(active, monkeypatch, capsys):  # noqa: F811
    root, _release = active
    sent = _sends(monkeypatch, TransportOutcome("failed"))
    msg = _old_report(root)
    count = "SELECT COUNT(*) FROM ingest_ledger"
    with ro(root) as conn:
        before = conn.execute(count).fetchone()[0]
    data = _recheck(capsys, root, dry_run=True)["data"]
    assert data["task_ids"] == [] and data["reports_without_receipt"] == {"count": 1, "message_ids": [msg], "held": 0}
    assert data["digest"].endswith(f"their notice arrived: {msg}. {LIST}")
    with ro(root) as conn:
        assert conn.execute(count).fetchone()[0] == before
    real = _recheck(capsys, root, expected=5)["data"]
    assert len(sent) == 1 and data["digest"].partition("; requested by ")[0] in sent[0]
    assert real["task_ids"] == [] and real["reports_without_receipt"] == data["reports_without_receipt"]


@pytest.mark.parametrize(("outcome", "state"), [
    (TransportOutcome("failed"), "not_sent"),
    (TransportOutcome("submitted", WIRE, 99, 0), "sent"),
])
def test_a_screen_shows_a_digest_for_reports_alone_as_a_recheck(  # noqa: F811
        active, monkeypatch, capsys, outcome, state):  # noqa: F811
    root, _release = active
    _sends(monkeypatch, outcome)
    _old_report(root)
    digest = _recheck(capsys, root, expected=5)["data"]["message_id"]
    with ro(root) as conn:
        threads = _fetch_channel(conn, {}, 120, FLEET)["threads"]
    shown = {m["msg_id"]: m.get("recheck") for thread in threads for m in thread["messages"] if m.get("recheck")}
    assert shown == {digest: {"state": state}}


def test_a_digest_with_a_task_and_a_report_says_both_in_its_result(active, monkeypatch, capsys):  # noqa: F811
    root, _release = active
    _sends(monkeypatch, TransportOutcome("submitted", WIRE, 99, 0))
    msg, task = _old_report(root), _admit(capsys, root, "Needs review")
    data = _recheck(capsys, root, expected=5)["data"]
    assert data["task_ids"] == [task] and data["bookkeeping_asks"] == 1
    assert data["reports_without_receipt"] == {"count": 1, "message_ids": [msg], "held": 0}
    held = _recheck(capsys, root)["data"]
    assert held["message_id"] is None and held["held"] == 1
    assert held["reports_without_receipt"] == {"count": 0, "message_ids": [], "held": 1}
    assert any("1 report(s)" in note and "24h" in note for note in held["selection_notes"])
