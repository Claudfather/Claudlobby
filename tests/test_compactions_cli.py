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
