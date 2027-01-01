"""An alert or a notice records, besides its sentence, the bots that the sentence is about (#1585).

lib-common.sh's own door (emit_failure_alert, emit_fleet_notice) in /bin/bash, under the settings its callers run
with. The row is read from a served scratch plane. Stubbed as in test_launch_refused.py: the two calls beneath the
line typed to the lead, and the send to Telegram. The callers' own names stand in the tests of their scripts.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from claudlobby.plane.db import connect_ro
from claudlobby.plane.registries import SYSTEM_EVENT_NAMED_BOTS
from tests.conftest import constructed_env, load_lib_module, read_fleet_events
from tests.test_launch_refused import PRELUDE, _rig
from tests.test_maintenance_jobs import _captured, _native_fixture
from tests.test_plane_events_door import _serving

SAYS = 'w1: "half" of it \\ stopped, über 80 %'
ALERT, NOTICE = ("emit_failure_alert", "restart_failed"), ("emit_fleet_notice", "briefing_missed")


@pytest.fixture
def raised(tmp_path, scratch_plane_env):
    """Raise each (door and type, sentence, names) in turn. Returns the rows' data, the lines typed to the lead and
    the texts sent to Telegram."""
    root, worker, _cli = _rig(tmp_path)
    native, record = _native_fixture(tmp_path), tmp_path / "record"

    def go(*calls):
        with _serving(root, scratch_plane_env) as socket:
            env = constructed_env(
                **scratch_plane_env(root, socket=socket), FLEET_NAME="tf", BOT_ID="worker", BOT_DIR=worker,
                NATIVE=native, RECORD=record, TG_CAPTURE=tmp_path / "tg-capture", TMUX_TMPDIR=tmp_path / "tmux",
                PLANE_SOCKET_DEADLINE_BACKGROUND_S=30)  # a machine that stands still for seconds isn't what this tests
            for (door, event), says, names in calls:
                run = subprocess.run(
                    ["/bin/bash", "-c", PRELUDE + '"$1" "${BOT_DIR%/*}" "${@:2}"; echo "went on"', "_", door, event,
                     says, *names], env=env, cwd=worker, capture_output=True, text=True, timeout=60)
                assert (run.returncode, run.stdout, run.stderr) == (0, "went on\n", "")
        rows = [json.loads(line) for line in read_fleet_events(root).splitlines()]
        assert [(row["type"], row["bot"]) for row in rows] == [(event, "fleet") for (_, event), _, _ in calls]
        return ([row["data"] for row in rows], record.read_text().splitlines(),
                [line.split("|", 2)[2] for line in _captured(tmp_path).splitlines()])

    return go


@pytest.mark.parametrize("kind, word", [(ALERT, "ALERT"), (NOTICE, "NOTICE")], ids=["alert", "notice"])
def test_the_names_are_recorded_and_the_messages_stay_as_they_are(raised, kind, word):
    names = ["w1", "w2-b", "w10"]
    rows, typed, sent = raised((kind, SAYS, names), (kind, SAYS, names[:1]), (kind, SAYS, []))
    assert rows == [{"reason": SAYS, "bots": names}, {"reason": SAYS, "bots": ["w1"]}, {"reason": SAYS}]
    assert typed == [f"pane lead-socket lead: [FLEET-{word}] {kind[1]}: {SAYS}"] * 3
    assert sent == [f"FLEET {word} [{kind[1]}]: {SAYS}"] * 3


def test_the_list_of_a_bots_events_finds_the_row_by_each_name(raised, tmp_path):
    raised((ALERT, SAYS, ["w1", "w2-b"]), (NOTICE, SAYS, ["w1"]), (NOTICE, SAYS, []))
    reader, conn = load_lib_module("plane-readers"), connect_ro(tmp_path / "root" / "state" / "plane" / "plane.db")
    try:
        found = {bot: [(row["type"], row["_match"]) for row in reader.fleet_events(
            conn, "tf", bot=bot, named_in=SYSTEM_EVENT_NAMED_BOTS)] for bot in ("w1", "w2-b", "w2")}
    finally:
        conn.close()
    assert found == {"w1": [(ALERT[1], "names"), (NOTICE[1], "names")], "w2-b": [(ALERT[1], "names")], "w2": []}


def test_names_that_would_make_the_row_too_long_are_left_out_together(raised):
    """The plane keeps 16,384 bytes of a row's details: a sentence that fits today must still be there."""
    team = [f"worker-{n:03}" for n in range(400)]
    long = "x" * 16_000
    rows, _typed, sent = raised((ALERT, "a whole team", team), (ALERT, long, ["w1"]), (ALERT, "a part", team[:200]))
    assert rows == [{"reason": "a whole team"}, {"reason": long}, {"reason": "a part", "bots": team[:200]}]
    assert sent[1].endswith(long)


def test_a_sentence_in_wide_letters_is_kept_with_a_name(raised):
    says = "\N{GRINNING FACE}" * 3_900
    [row], _typed, _sent = raised((ALERT, says, ["w1"]))
    assert row["reason"] == says


def test_a_name_that_is_none_leaves_the_field_out(raised):
    odd = ["", 'w"2', "w\\2", "w\n2"]
    rows, _typed, sent = raised(*[(ALERT, SAYS, ["w1", name, "w3"]) for name in odd])
    assert rows == [{"reason": SAYS}] * len(odd) and len(sent) == len(odd)
