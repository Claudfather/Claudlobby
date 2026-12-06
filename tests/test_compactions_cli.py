"""#2206 through the public CLI on a selected root: `fleet compactions
record` parses, takes the selected fleet from the activation like every
scope door, and records a compaction once on that root's Plane. The row is
read back through the legacy renderer `event list` shares (this fixture seals
no event matcher)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from claudlobby.__main__ import main
from claudlobby.isolation import transcript_slug
from tests.conftest import read_fleet_events, write_jsonl
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — selected activation and short paths
from tests.test_releases import installed  # noqa: F401 — cold fixture dependency
from tests.test_task_write_cli import active  # noqa: F401 — real selected activation fixture


def _call(capsys, *argv):
    code = main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def test_the_public_command_records_a_compaction_once_on_a_selected_root(active, capsys):  # noqa: F811
    root, _release = active
    transcripts = Path.home() / ".claude/projects" / transcript_slug(root / "runtime/bots/worker")
    transcripts.mkdir(parents=True)
    # An hour ago, whenever the suite runs: the row's time rides the event.
    at = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    write_jsonl(transcripts / "s1.jsonl", [{
        "parentUuid": None, "logicalParentUuid": "p0", "isSidechain": False, "type": "system",
        "subtype": "compact_boundary", "content": "Conversation compacted", "level": "info",
        "compactMetadata": {"trigger": "manual", "preTokens": 503386, "postTokens": 17666},
        "uuid": "u1", "timestamp": at, "sessionId": "s1"},
        {"type": "assistant", "isSidechain": False, "sessionId": "s1", "timestamp": at,
         "message": {"role": "assistant", "model": "m", "content": [],
                     "usage": {"input_tokens": 3, "cache_creation_input_tokens": 17000,
                               "cache_read_input_tokens": 900, "output_tokens": 9}}}])

    code, first = _call(capsys, "--root", str(root), "--json", "fleet", "compactions", "record")
    assert code == 0, first
    assert first["command"] == "fleet.compactions.record" and first["data"]["recorded"] == 1
    rows = {row["bot"]: row for row in first["data"]["bots"]}
    assert rows["worker"]["recorded"] == 1
    assert (first["data"]["first_calls"], rows["worker"]["first_calls"],
            rows["worker"]["pending"]) == (1, 1, [])
    # The manager has no transcript: named, and nothing recorded for it.
    assert rows["manager"]["reason"] == "transcript_directory_missing_or_untrusted"

    code, again = _call(capsys, "--root", str(root), "--json", "fleet", "compactions", "record")
    assert (code, again["data"]["recorded"], again["data"]["first_calls"]) == (0, 0, 0)
    # The text names the first calls beside the compactions.
    code = main(["--root", str(root), "fleet", "compactions", "record"])
    text = capsys.readouterr().out
    assert code == 0 and "0 compaction(s) recorded, 0 first call(s) recorded" in text

    rows = [json.loads(line) for line in read_fleet_events(root).splitlines()
            if '"type":"compaction"' in line]
    assert [(row["bot"], row["data"]) for row in rows] == [
        ("worker", {"trigger": "manual", "pre_tokens": 503386, "post_tokens": 17666,
                    "session": "s1"})]
    calls = [json.loads(line) for line in read_fleet_events(root).splitlines()
             if '"type":"compaction_first_call"' in line]
    assert [(row["bot"], row["data"]["tokens"], row["data"]["boundary"]) for row in calls] == [
        ("worker", 17903, "u1")]


def _boundary(uuid, at, trigger="manual"):
    return {"parentUuid": None, "logicalParentUuid": "p0", "isSidechain": False, "type": "system",
            "subtype": "compact_boundary", "content": "Conversation compacted", "level": "info",
            "compactMetadata": {"trigger": trigger, "preTokens": 503386, "postTokens": 17666},
            "uuid": uuid, "timestamp": at, "sessionId": "s1"}


def _first_call(at):
    return {"type": "assistant", "isSidechain": False, "sessionId": "s1", "timestamp": at,
            "message": {"role": "assistant", "model": "m", "content": [],
                        "usage": {"input_tokens": 3, "cache_creation_input_tokens": 17000,
                                  "cache_read_input_tokens": 900, "output_tokens": 9}}}


def _worker_transcript(root, rows):
    transcripts = Path.home() / ".claude/projects" / transcript_slug(root / "runtime/bots/worker")
    transcripts.mkdir(parents=True, exist_ok=True)
    write_jsonl(transcripts / "s1.jsonl", rows)
    return transcripts / "s1.jsonl"


def _compaction_events(root):
    """The root's compaction and first-call rows; none before it has a Plane."""
    return [line for line in read_fleet_events(root, allow_absent=True).splitlines()
            if '"type":"compaction' in line]


RECORD = ("fleet", "compactions", "record")
DRY_RUN = (*RECORD, "--dry-run")


def test_a_dry_run_records_nothing_and_creates_no_cursor(active, capsys):  # noqa: F811
    """#3281: `record --dry-run` reads what a pass would read and records
    nothing: no event reaches the Plane and a cursor that does not exist is not
    created. The pass that follows records what the dry run listed."""
    root, _release = active
    at = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    _worker_transcript(root, [_boundary("u1", at), _first_call(at)])

    code, dry = _call(capsys, "--root", str(root), "--json", *DRY_RUN)
    assert code == 0, dry
    data = dry["data"]
    assert (dry["command"], data["dry_run"], data["recorded"], data["first_calls"]) == (
        "fleet.compactions.record", True, None, None)
    assert data["found"] == {"compactions": 1, "first_calls": 1}
    worker = {row["bot"]: row for row in data["bots"]}["worker"]
    assert (worker["rows"], worker["found"], worker["pending"], worker["cursor"]) == (
        1, {"compactions": 1, "first_calls": 1}, [], None)
    assert (worker["recorded"], worker["first_calls"], worker["duplicates"]) == (None, None, None)
    cursor = Path(data["cursor"])
    assert data["cursor_exists"] is False and not cursor.exists()
    assert _compaction_events(root) == []
    # The text form says so, and records nothing either.
    code = main(["--root", str(root), *DRY_RUN])
    text = capsys.readouterr().out
    assert code == 0 and "dry run, nothing recorded" in text and "no cursor yet" in text
    assert not cursor.exists() and _compaction_events(root) == []

    code, first = _call(capsys, "--root", str(root), "--json", *RECORD)
    assert code == 0, first
    # The pass records what the dry run listed, and saves the cursor.
    assert (first["data"]["recorded"], first["data"]["first_calls"]) == (1, 1)
    assert cursor.exists() and len(_compaction_events(root)) == 2


def test_a_dry_run_leaves_a_saved_cursor_byte_for_byte(active, capsys):  # noqa: F811
    """#3281: with a saved cursor, a dry run reads what was appended since,
    prints the cursor's pass time and offsets and leaves the file as it is; the
    next pass records the row it listed and keeps the same boundary pending."""
    root, _release = active
    at = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    transcript = _worker_transcript(root, [_boundary("u1", at), _first_call(at)])
    code, first = _call(capsys, "--root", str(root), "--json", *RECORD)
    assert code == 0 and first["data"]["recorded"] == 1, first
    cursor = Path(first["data"]["cursor"])
    saved, mtime, events = cursor.read_bytes(), cursor.stat().st_mtime_ns, _compaction_events(root)
    offset = transcript.stat().st_size
    # A second compaction whose first call is not written yet.
    later = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(_boundary("u2", later, trigger="auto")) + "\n")

    code, dry = _call(capsys, "--root", str(root), "--json", *DRY_RUN)
    assert code == 0, dry
    assert (dry["data"]["cursor_exists"], dry["data"]["cursor_reset"]) == (True, False)
    worker = {row["bot"]: row for row in dry["data"]["bots"]}["worker"]
    assert (worker["rows"], worker["found"]) == (1, {"compactions": 1, "first_calls": 0})
    assert [entry["boundary"] for entry in worker["pending"]] == ["u2"]
    assert worker["cursor"]["offsets"] == {"s1.jsonl": offset} and worker["cursor"]["pass_at"]
    assert (cursor.read_bytes(), cursor.stat().st_mtime_ns) == (saved, mtime)
    assert _compaction_events(root) == events

    code, second = _call(capsys, "--root", str(root), "--json", *RECORD)
    assert code == 0, second
    assert (second["data"]["recorded"], second["data"]["first_calls"]) == (1, 0)
    after = {row["bot"]: row for row in second["data"]["bots"]}["worker"]
    assert after["pending"] == worker["pending"]


def test_a_dry_run_leaves_an_unreadable_cursor_in_place(active, capsys):  # noqa: F811
    """#3281: a pass sets an unreadable cursor aside and saves a new one; a dry
    run says it would (`cursor_reset`) and leaves the file as it is."""
    root, _release = active
    at = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    _worker_transcript(root, [_boundary("u1", at), _first_call(at)])
    code, dry = _call(capsys, "--root", str(root), "--json", *DRY_RUN)
    assert code == 0, dry
    cursor = Path(dry["data"]["cursor"])
    cursor.parent.mkdir(parents=True, exist_ok=True)
    cursor.write_text("not a cursor", encoding="utf-8")

    code, dry = _call(capsys, "--root", str(root), "--json", *DRY_RUN)
    assert code == 0, dry
    assert (dry["data"]["cursor_exists"], dry["data"]["cursor_reset"]) == (True, True)
    assert dry["data"]["found"] == {"compactions": 1, "first_calls": 1}
    assert cursor.read_text(encoding="utf-8") == "not a cursor"

    code, first = _call(capsys, "--root", str(root), "--json", *RECORD)
    assert code == 0 and first["data"]["cursor_reset"] is True, first
    assert json.loads(cursor.read_text(encoding="utf-8"))["v"] == 1
