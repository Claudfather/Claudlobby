"""The plain lines of `fleet reports list`: what a person reads of a report, of an empty answer and under a page.

`--json` is pinned by the other report tests; nothing here changes it."""

from __future__ import annotations

from uuid import uuid4
from zoneinfo import ZoneInfo

from claudlobby.__main__ import main
from claudlobby.plane.emit_api import emit_batch
from claudlobby.report_payload import ReportLink, ReportPayload, encode_report_facts
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — activation and short socket root
from tests.test_message_read_cli import _generated, _readers_for_test_process
from tests.test_releases import installed  # noqa: F401 — dependency of cold
from tests.test_task_read_cli import active  # noqa: F401 — active release fixture

TASK, ASSIGNMENT = "wi_" + "a" * 32, "asg_" + "b" * 32
PULL = "https://github.com/example/repo/pull/7"
MORE = "More reports follow, not shown yet: add --cursor "
THEN = ", or, once you have acknowledged, run the read again without one."
MARK = "To mark as read what this read has shown so far, and nothing after it: claudlobby --json fleet reports ack --through "
NEW = " --request-id NEW_UUID"


def _setup(active, monkeypatch, capsys):  # noqa: F811
    root, host = active
    _readers_for_test_process(host.package, monkeypatch)
    monkeypatch.setattr("claudlobby.plain_words.local_zone", lambda: ZoneInfo("America/New_York"))
    (root / "state/plane/capture.json").write_text('{"*":"full"}')

    def shown(*argv):
        assert main(["--root", str(root), "fleet", "reports", *argv]) == 0
        return capsys.readouterr().out.splitlines()

    return root, shown


def _report(root, number, report, link=None):
    emit_batch(root, encode_report_facts(
        report, fleet="example", sender="bot:example/worker", recipient="bot:example/manager",
        msg_id=f"msg_{number:032x}", event_ids=(f"ev_{number * 2:032x}", f"ev_{number * 2 + 1:032x}"),
        occurred_at=f"2026-09-28T12:0{number}:00Z", link=link), require_commit=True)


def test_a_report_line_says_when_for_which_task_and_where_and_each_text_stands_on_one_line(
        active, monkeypatch, capsys):  # noqa: F811
    root, shown = _setup(active, monkeypatch, capsys)
    long = "Checked the links.\n" + "x" * 400
    _report(root, 1, ReportPayload("completed", summary=long, pr_url=PULL, pr_role="authored"),
            ReportLink(TASK, ASSIGNMENT, "completed"))
    _report(root, 2, ReportPayload("failed", reason="Two\nlines\x1b[2J"))

    # Whole, not cut: this is where a report is read before it is acknowledged.
    assert shown("list") == [
        f"msg_{1:032x}\tworker\tcompleted\t2026-09-28 08:01 EDT\t{TASK}\t{PULL}\t" + " ".join(long.split()),
        f"msg_{2:032x}\tworker\tfailed\t2026-09-28 08:02 EDT\t—\t—\tTwo lines\\u001b[2J"]


def test_an_empty_report_list_says_so_and_names_the_filters(active, monkeypatch, capsys):  # noqa: F811
    root, shown = _setup(active, monkeypatch, capsys)
    assert shown("list") == ["No reports in fleet example."]
    since = "2026-09-28T00:00:00Z"
    assert shown("list", "--bot", "worker", "--status", "failed", "--since", since) == [
        f"No report in fleet example matches --bot worker --status failed --since {since}."]
    _generated(monkeypatch, root, "manager")
    assert shown("list", "--unacknowledged") == ["No report in fleet example matches --unacknowledged."]


def test_the_lines_under_a_page_say_that_more_follow_and_acknowledge_only_what_was_shown(
        active, monkeypatch, capsys):  # noqa: F811
    root, shown = _setup(active, monkeypatch, capsys)
    for number in (1, 2, 3):
        _report(root, number, ReportPayload("completed", summary=f"Result {number}"))

    # A filtered read says that there is more, and offers no acknowledgement.
    _, second, more = shown("list", "--bot", "worker", "--limit", "2")
    assert second.startswith(f"msg_{2:032x}\t") and more.startswith(MORE) and "acknowledge" not in more

    _generated(monkeypatch, root, "manager")
    assert [line for line in shown("list", "--unacknowledged", "--bot", "worker") if line.startswith(MARK)] == []

    report, more, mark = shown("list", "--unacknowledged", "--limit", "1")
    assert report.startswith(f"msg_{1:032x}\t")
    cursor = mark.removeprefix(MARK).removesuffix(NEW)
    assert mark == MARK + cursor + NEW and more == MORE + cursor + THEN

    # A later page's line covers the pages before it too, and the read past the last one says there is no further.
    report, more, mark = shown("list", "--unacknowledged", "--limit", "1", "--cursor", cursor)
    assert report.startswith(f"msg_{2:032x}\t")
    report, mark = shown("list", "--unacknowledged", "--limit", "1", "--cursor", more.removeprefix(MORE).removesuffix(THEN))
    assert report.startswith(f"msg_{3:032x}\t")
    cursor = mark.removeprefix(MARK).removesuffix(NEW)
    assert shown("list", "--unacknowledged", "--cursor", cursor) == [
        "No further report in fleet example matches --unacknowledged.", MARK + cursor + NEW]


def test_the_printed_acknowledgement_leaves_the_reports_not_shown_unread(active, monkeypatch, capsys):  # noqa: F811
    root, shown = _setup(active, monkeypatch, capsys)
    for number in (1, 2):
        _report(root, number, ReportPayload("completed", summary=f"Result {number}"))
    _generated(monkeypatch, root, "manager")
    mark = shown("list", "--unacknowledged", "--limit", "1")[-1]
    command = mark.split(": claudlobby --json fleet reports ")[1].removesuffix(NEW).split()
    assert command[:2] == ["ack", "--through"]
    assert main(["--root", str(root), "--json", "fleet", "reports", *command, "--request-id", str(uuid4())]) == 0
    capsys.readouterr()

    (left,) = shown("list", "--unacknowledged")[:-1]
    assert left.startswith(f"msg_{2:032x}\t")
