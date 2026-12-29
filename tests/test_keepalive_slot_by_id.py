"""keepalive.sh names the bot by its ID to the compaction slot and to its guard, whatever the bot is called.

Who asks the slot whether a bot compacts asks for its ID, and what was delivered to a bot is on record
under its ID. The made-up bot here has the ID b1, and its name is another word. The real keepalive.sh runs
with the real compaction-slot.py and compact-guard.py, in the rigs that test the compaction, the later
Enter and the restart for a new sign-in.
"""

from __future__ import annotations

import json
import subprocess
import time

import pytest

from tests.test_keepalive_compact import LIB, _sent, rig  # noqa: F401
from tests.test_keepalive_later_press import MSG, _logged
from tests.test_keepalive_later_press import rig as press  # noqa: F401
from tests.test_signin_restart import rig as signed_out  # noqa: F401

NAME = "Nova"
INSTRUCTIONS = {"message_class": "task_request", "command_type": "task"}


def _compacts(rig) -> tuple[bool, bool]:  # noqa: F811
    """What b1's readers are told: does a lease name it, and is it busy. The pane alone shows an idle prompt."""
    said = []
    for ask in ("compaction_lease_left kfleet b1", 'bot_is_busy "$(tmux_socket_for_bot "$2")" b1 "$2"'):
        ran = subprocess.run(["bash", "-c", f'. "$1"; {ask}', "_", str(LIB / "lib-common.sh"), str(rig.bot)],
                             env=rig.env, capture_output=True, text=True, timeout=60)
        assert ran.returncode in (0, 1), ran.stderr
        said.append(ran.returncode == 0)
    return tuple(said)


def _somebody_compacts_it(rig) -> None:  # noqa: F811
    taken = subprocess.run(["python3", "-S", "-E", str(LIB / "compaction-slot.py"), "take",
                            "--fleet", "kfleet", "--bot", "b1", "--json"],
                           capture_output=True, text=True, env=rig.env, timeout=30)
    assert taken.returncode == 0, taken.stderr
    assert json.loads(taken.stdout)["lease"]


@pytest.mark.parametrize("name, own_id", [(NAME, "b1"), (NAME, None), ("b1", "b1")],
                         ids=["its-id", "its-folder", "the-same-word"])
def test_a_bot_reads_busy_under_its_id_until_its_compaction_is_done(rig, name, own_id):  # noqa: F811
    rig.conf.update(BOT_NAME=name, BOT_ID=own_id)
    rig.request()
    rig.tick()
    assert _sent(rig.keys()) == 1
    rig.show("compacted-idle")
    assert rig.slot()["lease"]["bot"] == "b1" and _compacts(rig) == (True, True)
    rig.boundary(time.time() + 1)
    rig.tick()
    assert len(rig.rows("compaction_proven")) == 1
    assert rig.slot()["state"] == "free" and _compacts(rig) == (False, False)


@pytest.mark.parametrize("name", [NAME, "b1"], ids=["another-word", "the-same-word"])
def test_instructions_that_came_after_the_request_drop_it(rig, name):  # noqa: F811
    rig.conf.update(BOT_NAME=name, BOT_ID="b1")
    rig.request(ago=60)
    rig.message(**INSTRUCTIONS)
    rig.tick()
    assert rig.keys() == [] and not rig.pending()
    [row] = rig.rows("compaction_skipped")
    assert row["data"]["reason"] == "delivered_since_request"


def test_instructions_for_a_bot_whose_id_is_that_name_do_not_drop_it(rig):  # noqa: F811
    rig.conf.update(BOT_NAME=NAME, BOT_ID="b1")
    rig.request(ago=60)
    rig.message(recipient=f"bot:kfleet/{NAME}", **INSTRUCTIONS)
    rig.tick()
    assert _sent(rig.keys()) == 1 and rig.rows("compaction_skipped") == []


def test_no_later_enter_while_it_compacts(press):  # noqa: F811
    press.conf.update(BOT_NAME=NAME, BOT_ID="b1")
    press.look_twice()
    _somebody_compacts_it(press)
    press.tick()
    assert press.sent() == b"" and _logged(press, f"no Enter for {MSG}: compacting")


def test_no_restart_for_a_new_sign_in_while_it_compacts(signed_out):  # noqa: F811
    signed_out.conf.update(BOT_NAME=NAME, BOT_ID="b1")
    _somebody_compacts_it(signed_out)
    signed_out.tick()
    assert signed_out.kicks() == [] and "the restart waits" in signed_out.log()


def test_neither_the_slot_nor_its_guard_is_handed_the_name():
    """For a call added later."""
    lines = (LIB / "keepalive.sh").read_text().replace("\\\n", " ").splitlines()
    asks = [line for line in lines
            if not line.lstrip().startswith("#") and ("--bot " in line or "compaction_lease_left " in line)]
    assert asks
    assert [line for line in asks if "BOT_NAME" in line] == []
