"""#1053 PR 2: a bot's `bot compact` on itself records a request and types nothing.

The CLI runs over test_bot_operations' fake native adapter, which records every
native call, so "types nothing" is an empty call list. The plane is the fixture's
real plane: `_plane` keeps the rows it commits, so a replay reads `duplicate` only
where the plane itself says so.
"""

import json

import pytest

from claudlobby.compact_request import CLOSE_BY, record_own_compaction
from claudlobby.plane import emit_api
from claudlobby.plane.ids import derive_hex
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_bot_operations import _worker_cli

RID1 = "11111111-1111-4111-8111-111111111111"
RID2 = "22222222-2222-4222-8222-222222222222"
RID3 = "33333333-3333-4333-8333-333333333333"
RID4 = "44444444-4444-4444-8444-444444444444"


def _plane(monkeypatch, *, refuse=False):
    """The fixture's real plane, with the rows it committed kept in order; a row it
    already holds reads duplicate and is not kept. With `refuse`, no plane at all."""
    rows, real = [], emit_api.emit_batch

    def emit(root, events, require_commit=False):
        assert require_commit is True
        if refuse:
            raise OSError("the plane is unavailable")
        out = real(root, events, require_commit=require_commit)
        rows.extend(event for event, outcome in zip(events, out) if outcome.status == "committed")
        return out
    monkeypatch.setattr(emit_api, "emit_batch", emit)
    return rows


def _as(monkeypatch, worker, bot):
    """Run the CLI as the generated session of `bot` in the example fleet."""
    root = worker.root
    for key, value in (("FLEET_NAME", "example"), ("BOT_ID", bot),
                       ("BOT_DIR", str(root / f"runtime/bots/{bot}")), ("FLEET_ROOT", str(root)),
                       ("CLAUDLOBBY_ROOT", str(root)),
                       ("CLAUDLOBBY_INSTALLATION", str(worker.installation.directory))):
        monkeypatch.setenv(key, value)


def _record(worker, bot="worker"):
    path = worker.root / f"runtime/bots/{bot}/data/.compact-request"
    return json.loads(path.read_text()) if path.exists() else None


@pytest.fixture
def worker(cold, monkeypatch, capsys):  # noqa: F811
    cli = _worker_cli(cold, monkeypatch, capsys)
    cli.rows = _plane(monkeypatch)
    _as(monkeypatch, cli, "worker")
    cli.native.calls.clear()
    return cli


def test_a_bots_compact_on_itself_records_one_request_and_types_nothing(worker):
    data = worker.call("bot", "compact", "worker", "--request-id", RID1, use_root=False)["data"]
    assert (data["outcome"], data["control"], data["native_outcome"]) == ("requested", "compact", "unattempted")
    assert data["recording"] == "committed"
    saved = _record(worker)
    assert saved == data["request"]
    assert (saved["by"], saved["request_id"]) == ("bot:example/worker", RID1)
    assert saved["requested_at"].endswith("Z") and isinstance(saved["requested_epoch"], int)
    assert set(saved["context"]) == {"tokens", "at", "reason"}
    (row,) = worker.rows
    assert row["payload"]["event"] == "compact_requested"
    assert row["payload"]["subject"] == "bot:example/worker"
    assert row["payload"]["data"]["data"] == saved
    assert worker.native.calls == []  # no session read, no keys

    # The same call again, and another request ID while one is pending: both get the
    # pending request back, and neither records anything.
    for rid in (RID1, RID2):
        again = worker.call("bot", "compact", "worker", "--request-id", rid, use_root=False)["data"]
        assert (again["outcome"], again["request"], again["recording"]) == ("pending", saved, None)
    assert _record(worker) == saved and len(worker.rows) == 1
    assert worker.native.calls == []


def test_carry_on_is_a_field_of_the_request_and_of_its_row(worker):
    plain = worker.call("bot", "compact", "worker", "--request-id", RID1, use_root=False)["data"]
    assert "carry_on" not in plain["request"] and "carry_on" not in _record(worker)
    worker.call("bot", "compact", "worker", "--cancel", "--request-id", RID3, use_root=False)
    data = worker.call("bot", "compact", "worker", "--request-id", RID2, "--carry-on", use_root=False)["data"]
    assert data["outcome"] == "requested" and data["request"]["carry_on"] is True
    assert _record(worker) == data["request"] == worker.rows[-1]["payload"]["data"]["data"]
    assert worker.native.calls == []


@pytest.mark.parametrize("by", [None, CLOSE_BY + "asg_1"], ids=["its-own", "a-closes"])
def test_carry_on_is_added_to_the_request_that_is_pending(worker, by):
    """A close asks by itself and knows nothing of the bot's other work, so the bot adds the line in one call."""
    record_own_compaction(worker.root, fleet="example", bot="worker", bot_dir=worker.root / "runtime/bots/worker",
                          request_id=RID1, cancel=False, context=dict, by=by)
    before = _record(worker)
    data = worker.call("bot", "compact", "worker", "--request-id", RID2, "--carry-on", use_root=False)["data"]
    assert (data["outcome"], data["recording"]) == ("pending", None)
    assert _record(worker) == data["request"] == {**before, "carry_on": True}
    # Asked once more without the flag: the line stays.
    worker.call("bot", "compact", "worker", "--request-id", RID3, use_root=False)
    assert _record(worker)["carry_on"] is True
    assert len(worker.rows) == 1 and worker.native.calls == []


def test_a_pending_request_that_cannot_be_read_stays_as_it_is(worker):
    path = worker.root / "runtime/bots/worker/data/.compact-request"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{")
    data = worker.call("bot", "compact", "worker", "--request-id", RID1, "--carry-on", use_root=False)["data"]
    assert (data["outcome"], data["request"]) == ("pending", {}) and path.read_text() == "{"


def test_carry_on_for_another_bot_is_refused_in_plain_words(worker, monkeypatch):
    _as(monkeypatch, worker, "manager")
    refused = worker.call("bot", "compact", "worker", "--carry-on", expected=4, use_root=False)
    assert "--carry-on" in refused["error"]["message"] and "own compaction" in refused["error"]["message"]
    assert "svc_bot_control_exact" not in worker.native.calls
    assert _record(worker) is None and worker.rows == []


def test_carry_on_does_not_go_with_cancel(worker):
    worker.call("bot", "compact", "worker", "--request-id", RID1, "--carry-on", use_root=False)
    with pytest.raises(SystemExit) as refused:
        worker.call("bot", "compact", "worker", "--request-id", RID3, "--carry-on", "--cancel", use_root=False)
    assert refused.value.code == 2 and _record(worker)["request_id"] == RID1


@pytest.mark.parametrize("outcome,carry_on,said", [
    ("requested", True, "then sends you one line to carry on"),
    ("requested", None, "you then stay idle until somebody writes to you"),
    ("pending", True, "is already pending, with --carry-on"),
    ("pending", None, "is already pending, without --carry-on"),
])
def test_the_answer_says_what_follows_the_compaction(outcome, carry_on, said):
    """Whether the line follows is said of the request that stands, not of the call."""
    from types import SimpleNamespace

    from claudlobby.commands.bot_runtime import own_compaction_lines

    request = {"request_id": RID1, **({"carry_on": carry_on} if carry_on else {})}
    (line,) = own_compaction_lines(SimpleNamespace(fleet="example", bot="worker", outcome=outcome,
                                                   request=request, recording="committed"))
    assert said in line and RID1 in line


def test_cancel_withdraws_the_pending_request_with_its_own_row(worker):
    worker.call("bot", "compact", "worker", "--request-id", RID1, use_root=False)
    saved = _record(worker)
    data = worker.call("bot", "compact", "worker", "--cancel", "--request-id", RID3,
                       use_root=False)["data"]
    assert (data["outcome"], data["request"], data["recording"]) == ("cancelled", saved, "committed")
    assert _record(worker) is None
    assert not list((worker.root / "runtime/bots/worker/data").glob(".compact-request*"))
    row = worker.rows[-1]
    assert row["payload"]["event"] == "compact_cancelled"
    assert row["payload"]["data"]["data"]["cancelled_request_id"] == RID1
    assert row["payload"]["data"]["data"]["request_id"] == RID3

    nothing = worker.call("bot", "compact", "worker", "--cancel", "--request-id", RID3,
                          use_root=False)["data"]
    assert (nothing["outcome"], nothing["request"], nothing["recording"]) == ("none_pending", None, None)
    assert len(worker.rows) == 2 and worker.native.calls == []


def test_a_request_id_the_plane_holds_records_nothing_once_its_request_is_gone(worker):
    worker.call("bot", "compact", "worker", "--request-id", RID1, use_root=False)
    worker.call("bot", "compact", "worker", "--cancel", "--request-id", RID3, use_root=False)
    replayed = worker.call("bot", "compact", "worker", "--request-id", RID1, use_root=False)["data"]
    assert (replayed["outcome"], replayed["request"], replayed["recording"]) == ("replayed", None, None)
    assert _record(worker) is None and len(worker.rows) == 2
    # The plane keeps one row per event ID, and the request's is derived from its
    # request ID: that is what refuses the replay.
    assert worker.rows[0]["event_id"] == "ev_" + derive_hex(f"compact_requested:{RID1}")
    listed = worker.call("event", "list", "--type", "compact_requested", "--bot", "worker",
                         "--since", "1h", use_root=False)["data"]["items"]
    assert len(listed) == 1
    # A new request ID asks again.
    fresh = worker.call("bot", "compact", "worker", "--request-id", RID2, use_root=False)["data"]
    assert fresh["outcome"] == "requested" and _record(worker)["request_id"] == RID2
    assert len(worker.rows) == 3


def test_a_cancel_retried_under_its_cancel_id_takes_nothing(worker):
    worker.call("bot", "compact", "worker", "--request-id", RID1, use_root=False)
    worker.call("bot", "compact", "worker", "--cancel", "--request-id", RID3, use_root=False)
    worker.call("bot", "compact", "worker", "--request-id", RID2, use_root=False)
    later = _record(worker)
    retried = worker.call("bot", "compact", "worker", "--cancel", "--request-id", RID3,
                          use_root=False)["data"]
    assert (retried["outcome"], retried["request"], retried["recording"]) == ("replayed", None, None)
    assert _record(worker) == later and len(worker.rows) == 3
    data = worker.root / "runtime/bots/worker/data"
    assert [p.name for p in data.glob(".compact-request*")] == [".compact-request"]
    # A new cancel ID withdraws it.
    cancelled = worker.call("bot", "compact", "worker", "--cancel", "--request-id", RID4,
                            use_root=False)["data"]
    assert (cancelled["outcome"], cancelled["request"]) == ("cancelled", later)
    assert _record(worker) is None and len(worker.rows) == 4
    assert worker.native.calls == []


def test_a_plane_that_refuses_the_row_leaves_the_request_standing(worker, monkeypatch):
    _plane(monkeypatch, refuse=True)
    data = worker.call("bot", "compact", "worker", "--request-id", RID1, use_root=False)["data"]
    assert (data["outcome"], data["recording"]) == ("requested", "degraded")
    assert _record(worker)["request_id"] == RID1 and worker.native.calls == []


def test_a_self_call_without_a_request_id_is_refused_and_records_nothing(worker):
    refused = worker.call("bot", "compact", "worker", expected=4, use_root=False)
    assert refused["error"]["code"] == "conflict"
    assert "--request-id" in refused["error"]["message"]
    bad = worker.call("bot", "compact", "worker", "--request-id", "not-a-uuid", expected=2,
                      use_root=False)
    assert bad["error"]["code"] == "invalid_argument"
    assert _record(worker) is None and worker.rows == [] and worker.native.calls == []


def test_a_worker_naming_another_bot_is_still_refused(worker):
    for extra in ((), ("--request-id", RID1)):
        refused = worker.call("bot", "compact", "manager", *extra, expected=4, use_root=False)
        assert refused["error"]["code"] == "conflict"
    assert "svc_bot_control_exact" not in worker.native.calls
    assert _record(worker) is None and _record(worker, "manager") is None and worker.rows == []


def test_a_managers_call_on_its_worker_still_types_and_on_itself_records(worker, monkeypatch):
    _as(monkeypatch, worker, "manager")
    submitted = worker.call("bot", "compact", "worker", use_root=False)["data"]
    assert (submitted["outcome"], submitted["native_outcome"]) == ("submitted", "submitted")
    assert worker.native.calls.count("svc_bot_control_exact") == 1
    assert _record(worker) is None and worker.rows == []
    refused = worker.call("bot", "compact", "worker", "--cancel", "--request-id", RID1, expected=4,
                          use_root=False)
    assert "own compaction" in refused["error"]["message"]
    assert worker.native.calls.count("svc_bot_control_exact") == 1

    own = worker.call("bot", "compact", "manager", "--request-id", RID2, use_root=False)["data"]
    assert own["outcome"] == "requested" and _record(worker, "manager")["by"] == "bot:example/manager"
    assert worker.native.calls.count("svc_bot_control_exact") == 1


def test_the_request_file_is_created_only_where_none_is_pending(tmp_path):  # noqa: F811
    """The race the CLI tests cannot reach: a second create finds the name taken and
    leaves the first request as it was, and no temporary file stays behind."""
    from claudlobby.compact_request import read_request, write_request

    assert write_request(tmp_path, {"request_id": RID1}) is True
    assert write_request(tmp_path, {"request_id": RID2}) is False
    assert read_request(tmp_path) == {"request_id": RID1}
    assert [p.name for p in (tmp_path / "data").iterdir()] == [".compact-request"]


def test_of_two_takers_one_gets_the_request(tmp_path):  # noqa: F811
    from claudlobby.compact_request import take_request, write_request

    write_request(tmp_path, {"request_id": RID1})
    assert take_request(tmp_path) == {"request_id": RID1}
    assert take_request(tmp_path) is None
    (tmp_path / "data/.compact-request").write_text("not json\n")
    assert take_request(tmp_path) == {}  # an unreadable request is still taken
    assert list((tmp_path / "data").iterdir()) == []
