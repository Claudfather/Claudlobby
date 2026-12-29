"""Every event that keepalive.sh writes names the bot by its ID, whatever the bot is called (#1563).

`event list --bot` looks for the ID. The made-up bot here has the ID b1, and its name is another word.
The real keepalive.sh runs with the real emit_fleet_event; where no database is needed, only the
hand-over of the finished row is caught, so each row names whom the script named.
"""

from __future__ import annotations

import json
import re
import subprocess

import pytest

from claudlobby import leave_alone
from claudlobby.plane.db import connect_ro, db_path
from tests.conftest import load_lib_module, replay_staged
from tests.test_keepalive_compact import LIB, Rig, _compacted
from tests.test_keepalive_later_press import rig as press  # noqa: F401
from tests.test_keepalive_usage_limit import Rig as LimitRig
from tests.test_keepalive_usage_limit import _frame, _past_reset
from tests.test_plane_events_door import _serving
from tests.test_plane_keepalive_door import _rig, _tick

KEEPALIVE = LIB / "keepalive.sh"
NAME = "Nova"
WHO = "bot:kfleet/b1"

# The real library; the two ways out of it write the finished rows of events to a file, and drop samples.
HANDED_OVER = r'''. "{real}"
plane_emit_bounded() {{ printf '%s\n' "$3" >> "$ROWS_SEEN"; PLANE_EMIT_LAST_RC=0; }}
plane_emit_events() {{ cat > /dev/null; PLANE_EMIT_LAST_RC=0; }}
'''


def _catch(rig) -> None:
    lib = rig.lib / "lib-common.sh"
    lib.unlink()  # in one rig a link to the real file
    lib.write_text(HANDED_OVER.format(real=LIB / "lib-common.sh"))
    rig.env["ROWS_SEEN"] = str(rig.tmp / "rows.jsonl")
    rig.env.pop("PLANE_EMIT_DISABLED")


def _caught(rig) -> list[dict]:
    seen = rig.tmp / "rows.jsonl"
    payloads = [event["payload"] for line in (seen.read_text().splitlines() if seen.exists() else [])
                for event in json.loads(line)["events"]]
    return [{"type": p["event"], "who": p["subject"], "data": p["data"]["data"]} for p in payloads]


class Named(Rig):
    """The compaction tests' bot, with a name that is not its ID, and rows that say whom they name."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        _catch(self)
        self.conf.update(BOT_NAME=NAME, BOT_ID="b1")
        self.env["PANE_SEND_CHUNK_BYTES"] = "4000"

    def rows(self, kind=None):
        return [row for row in _caught(self) if kind in (None, row["type"])]


@pytest.fixture
def rig(tmp_path):
    return Named(tmp_path)


def _older(note, seconds: int) -> None:
    fields = note.read_text().split("\t")
    fields[0] = str(int(fields[0]) - seconds)
    note.write_text("\t".join(fields))


# --- one bot, one way through the script each, and the rows it leaves ---------------------------------

def _proven_with_its_line(rig):
    _compacted(rig, carry_on=True)
    rig.tick()
    return ["compaction_sent", "compaction_proven", "compaction_carry_on_sent"]


def _line_not_needed(rig):
    _compacted(rig, carry_on=True, marker=".turn-input")
    rig.tick()
    return ["compaction_sent", "compaction_proven", "compaction_carry_on_skipped"]


def _line_failed(rig):
    _compacted(rig, pane="question-menu", carry_on=True)
    _older(rig.data / ".compact-carry-on", 601)
    rig.tick()
    return ["compaction_sent", "compaction_proven", "compaction_carry_on_failed"]


def _not_proven(rig):
    rig.request()
    rig.tick()
    _older(rig.data / ".compact-sent", 601)
    rig.tick()
    return ["compaction_sent", "compaction_not_proven"]


def _request_too_old(rig):
    rig.request(ago=7200)
    rig.tick()
    return ["compaction_skipped"]


def _hook_refuses(rig):
    rig.conf["CLAUDRON_SESSION_LOOP"] = "1"
    rig.engine("echo claudron 0.6.1")
    rig.request()
    rig.tick()
    return ["compaction_skipped"]


def _left_alone(rig):
    rig.request()
    leave_alone.leave(rig.bot, by="operator", reason="a look", seconds=3600)
    rig.tick()
    return ["compaction_skipped"]


def _owed_a_prompt(rig):
    rig.show("idle-before-turn", on_submit="running-turn")
    (rig.data / ".interrupted").touch()
    rig.tick()
    return ["work_resume_prompt"]


@pytest.mark.parametrize("way", [
    _proven_with_its_line, _line_not_needed, _line_failed, _not_proven, _request_too_old, _hook_refuses, _left_alone,
    _owed_a_prompt], ids=lambda way: way.__name__.strip("_"))
def test_a_tick_names_the_bot_by_its_id(rig, way):
    expected = way(rig)
    assert [(row["type"], row["who"]) for row in rig.rows()] == [(kind, WHO) for kind in expected]


def test_the_prompt_after_a_usage_limit_names_the_bot_by_its_id(tmp_path):
    rig = LimitRig(tmp_path, {}, armed=True)
    _catch(rig)
    with (rig.bot / "bot.conf").open("a") as conf:
        conf.write(f"BOT_NAME={NAME}\nexport BOT_ID=b1\n")
    hit, reset = _past_reset()
    rig.show(_frame("held", reset), on_submit=_frame("resumed", reset))
    rig.hook_record(hit)
    rig.tick()
    assert [(row["type"], row["who"]) for row in _caught(rig)] == [("keepalive_limit_resume", WHO)]


@pytest.mark.parametrize("own_id", ["BOT_ID=b1", ""], ids=["its-id", "its-folder"])
def test_the_four_events_of_a_change_name_the_bot_by_its_id(tmp_path, own_id):
    """emit_keepalive_event itself, on a bot.conf with an ID and on one without, where the folder's name is the ID."""
    text = re.search(r"^emit_keepalive_event\(\) \{\n.*?^\}\n", KEEPALIVE.read_text(), re.M | re.S).group()
    rig = Named(tmp_path)
    script = f'''. "$1"
{text}
BOT_DIR="$2" BOT_NAME={NAME} FLEET_NAME=kfleet {own_id}
for change in RESTART BRIDGE_HEAL SKIP RELOAD; do emit_keepalive_event "$change" "made up"; done
'''
    ran = subprocess.run(["bash", "-c", script, "_", str(rig.lib / "lib-common.sh"), str(rig.bot)],
                         env=rig.env, capture_output=True, text=True, timeout=60)
    assert ran.returncode == 0, ran.stderr
    assert rig.rows() == [{"type": kind, "who": WHO, "data": {"detail": "made up"}} for kind in (
        "keepalive_restart", "bridge_heal", "keepalive_skip", "keepalive_reload")]


# --- the real record, and who finds a row there --------------------------------------------------------

def _asked(root, ask):
    replay_staged(root)
    conn = connect_ro(db_path(root))
    try:
        return ask(load_lib_module("plane-readers"), conn)
    finally:
        conn.close()


def _found(root, bot: str) -> list[str]:
    """As `event list --bot` asks."""
    return _asked(root, lambda readers, conn: [row["type"] for row in readers.fleet_events(conn, "kfleet", bot=bot)])


@pytest.mark.parametrize("name", [NAME, "b1"], ids=["another-word", "the-same-word"])
def test_the_restart_of_a_dead_session_is_found_under_the_id(tmp_path, scratch_plane_env, name):
    lib, bot, env = _rig(tmp_path, has_session=False, scratch_plane_env=scratch_plane_env)
    with (bot / "bot.conf").open("a") as conf:
        conf.write(f"BOT_NAME={name}\nexport BOT_ID=b1\n")
    assert _tick(lib, bot, env).returncode == 0
    assert _found(tmp_path, "b1") == ["keepalive_restart"]
    assert _found(tmp_path, NAME) == []
    counted = _asked(tmp_path, lambda readers, conn: readers.keepalive_restarts(conn, "kfleet", None))
    assert list(counted) == [WHO]  # as `fleet uptime` asks


@pytest.mark.parametrize("own_id", ["b1", None], ids=["its-id", "its-folder"])
def test_the_later_enter_is_written_and_read_back_under_the_id(press, scratch_plane_env, own_id):  # noqa: F811
    """No Enter without its row read back: the look asks for the word that the row was written under."""
    own = {key: press.env[key] for key in ("PATH", "HOME", "TMUX_BIN")}
    press.env.pop("PLANE_EMIT_DISABLED")
    press.env.update(scratch_plane_env(press.tmp, initialize=True), RIG_PLANE="real", **own)
    press.conf.update(BOT_NAME=NAME, BOT_ID=own_id)
    with _serving(press.tmp, scratch_plane_env) as socket:
        press.env["PLANE_SOCKET"] = str(socket)
        press.look_twice()
        press.tick()
    assert press.sent() == b"\r", press.press_log()
    assert _found(press.tmp, "b1") == ["delivery_enter_repaired"]
    assert _found(press.tmp, NAME) == []


def test_no_event_of_keepalive_is_handed_the_name():
    """For a call added later: the bot's name goes to no event, as the row's bot or in its place."""
    lines = KEEPALIVE.read_text().replace("\\\n", " ").splitlines()
    call = re.compile(r"[^#]*\b(emit_fleet_event|fleet_event_commit|fleet_event_recorded) \S+ ")
    calls = [line for line in lines if call.match(line)]
    assert calls
    assert [line for line in calls if "BOT_NAME" in line] == []
