"""What a queued batch's name says about the transmissions in it (#2430).

The receipt check passes over an entry, and replay puts it behind the rest, on
its writer's word in the name. So a name must never set aside an entry that the
receipt check's own match would find. These pin the grammar, both writers and
the operator door that reads the names."""

import json
import random
import re
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby import message_queries
from claudlobby.plane import queue_names as names
from claudlobby.plane.fleet_events import fleet_event_request
from claudlobby.plane.spool import spool_write

CLIENT = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts/plane-socket-client.py"
LEAD = "ev_" + "0" * 32
SAID = "0123456789abcdef"  # what a spool entry says, as its name carries it


def message(number):
    return f"msg_{number:032x}"


def tag_for(number):
    return ".m" + message(number)[len("msg_"):]


def transmission(msg_id, state="received"):
    return {"event_type": "transmission", "emitter": "dispatch-in-hook", "fleet": "a",
            "payload": {"msg_id": msg_id, "attempt_no": 1, "carrier": "tmux",
                        "destination": "worker", "state": state}}


def tool_call(number=0):
    return fleet_event_request("tool_call", fleet="a", subject_kind="actor", subject="bot:a/worker",
                               source="vitals", data={"event": "PreToolUse", "tool": "Bash", "n": number})


def nested(*events, kind=list):
    """A system event whose data carries copies of others, as a door may record:
    in a list, or in a tuple, which json writes as a list."""
    return {**tool_call(), "payload": {"event": "copied", "data": {"events": kind(events)}}}


#: Levels of object and array, 500 containers: past the depth the name walk
#: reaches (about 340), within what json reads (about 990).
PAST_THE_WALK = 250


def deep(event, levels=PAST_THE_WALK):
    """A system event carrying a copy of event nested `levels` objects and
    arrays deep. No door builds one today (#2446)."""
    for _ in range(levels):
        event = {"data": [event]}
    return {**tool_call(), "payload": {"event": "copied", "data": event}}


@pytest.mark.parametrize("events, tag", [
    ([], ".np"),
    ([tool_call()], ".np"),
    ([tool_call(), transmission(message(1))], tag_for(1)),
    ([transmission(message(1)), transmission(message(1), "pane_submitted")], tag_for(1)),
    ([transmission(message(1)), transmission(message(2))], ""),
    ([transmission("msg_1")], ""),
    ([transmission(None)], ""),
    ([{"event_type": "transmission", "payload": "not an object"}], ""),
    ([nested(transmission(message(3)))], tag_for(3)),
    ([nested(transmission(message(3))), transmission(message(1))], ""),
    ([nested(transmission(message(3)), kind=tuple)], tag_for(3)),
    ([deep(transmission(message(3)))], ""),
    ([deep(tool_call())], ""),
], ids=["empty", "no-transmission", "one-message", "one-message-twice", "two-messages",
        "short-id", "no-id", "no-payload", "nested", "nested-and-another", "nested-in-a-tuple",
        "past-the-walk", "other-work-past-the-walk"])
def test_a_tag_says_which_message_a_batchs_transmissions_name(events, tag):
    assert names.name_tag(events) == tag


@pytest.mark.parametrize("name, for_message_1, for_any", [
    (f"1-{LEAD}.np.batch", False, False),
    (f"1-{LEAD}{tag_for(1)}.batch", True, True),
    (f"1-{LEAD}{tag_for(2)}.batch", False, True),
    (f".1-{LEAD}.np.batch.42.tmp", False, False),
    (f".1-{LEAD}{tag_for(2)}.batch.42.tmp", False, True),
    (f"{LEAD}.np.json", False, False),
    (f"{LEAD}{tag_for(1)}.json", True, True),
    (f"{LEAD}{tag_for(2)}.json.inflight.42.ab12", False, True),
    (f"{LEAD}.np.{SAID}.json", False, False),
    (f"{LEAD}{tag_for(1)}.{SAID}.json", True, True),
    (f"{LEAD}{tag_for(2)}.{SAID}.json.inflight.42.ab12", False, True),
    # A name with no tag, or one outside the grammar, says nothing: it is read.
    (f"1-{LEAD}.batch", True, True),
    (f".1-{LEAD}.batch.42.tmp", True, True),
    (f"{LEAD}.json", True, True),
    (f"{LEAD}.{SAID}.json", True, True),
    (f"{LEAD}.np.{SAID[:-1]}.json", True, True),
    (f"1-{LEAD}.np.{SAID}.batch", True, True),
    (f".{LEAD}.tmp", True, True),
    ("1-ev_x.np.batch", True, True),
    (f"1-{LEAD}.m{'0' * 29}ABC.batch", True, True),
    (f"1-{LEAD}.np.batch.tmp", True, True),
    (f"1-{LEAD}.np.json", True, True),
    (f"{LEAD}.np.batch", True, True),
], ids=["staged-none", "staged-this", "staged-other", "temp-none", "temp-other", "spool-none",
        "spool-this", "claimed-other", "spool-said-none", "spool-said-this", "claimed-said-other",
        "staged-untagged", "temp-untagged", "spool-untagged", "spool-said-untagged", "said-too-short", "staged-said",
        "older-temp", "lead-not-an-id", "upper-case-tag", "temp-without-pid", "staged-prefix-spool-suffix",
        "spool-prefix-staged-suffix"])
def test_only_a_whole_tagged_name_sets_an_entry_aside(name, for_message_1, for_any):
    assert names.may_hold_transmission(name, message(1)) is for_message_1
    assert names.may_hold_any_transmission(name) is for_any


def test_no_name_sets_aside_an_entry_the_receipt_checks_own_match_finds():
    """The property both readers rely on, over 2000 seeded batches of tool
    calls, transmissions of three messages and nested copies, in lists and in
    tuples: wherever the receipt check's own match (_queued_proof) finds a
    message's proof in a file as each writer lays it out, that file's name
    leaves room for it."""
    rng = random.Random(0)

    def event():
        roll = rng.random()
        if roll < 0.5:
            return tool_call(rng.randrange(9))
        proof = transmission(message(rng.randrange(1, 4)), rng.choice(["received", "pane_submitted"]))
        return proof if roll < 0.9 else nested(proof, kind=rng.choice((list, tuple)))

    found = 0
    for _ in range(2000):
        events = [event() for _ in range(rng.randrange(1, 4))]
        tag = names.name_tag(events)
        spooled = {"event_ids": [LEAD], "error": "database is locked", "history": [], "requests": events}
        for name, content in ((f"1-{LEAD}{tag}.batch", {"events": events}),
                              (f".1-{LEAD}{tag}.batch.7.tmp", {"events": events}),
                              (f"{LEAD}{tag}.json", spooled),
                              (f"{LEAD}{tag}.{SAID}.json", spooled),
                              (f"{LEAD}{tag}.{SAID}.json.inflight.7.ab", spooled)):
            parsed = json.loads(json.dumps(content))
            for number in range(1, 4):
                if message_queries._queued_proof(parsed, message(number)):
                    found += 1
                    assert names.may_hold_transmission(name, message(number)), (name, events)
                    assert names.may_hold_any_transmission(name), (name, events)
    assert found > 1000  # the property was exercised, not vacuously true


def test_both_writers_name_their_batches_by_the_messages_named(tmp_path):
    """The socket client's stage and the spool, each as its owner writes it."""
    client = runpy.run_path(str(CLIENT))
    staged = tmp_path / "state/plane/staged"
    for events in ([tool_call()], [transmission(message(1))],
                   [transmission(message(1)), transmission(message(2))]):
        assert client["_stage_pending"](str(staged), client["_finalize"](events), "test") == 7
    first, second, third = sorted(path.name for path in staged.iterdir())  # staged in this order
    assert re.fullmatch(r"\d+-ev_[0-9a-f]{32}\.np\.batch", first), first
    assert re.fullmatch(rf"\d+-ev_[0-9a-f]{{32}}{re.escape(tag_for(1))}\.batch", second), second
    assert re.fullmatch(r"\d+-ev_[0-9a-f]{32}\.batch", third), third
    other = spool_write(tmp_path, client["_finalize"]([tool_call()]), "database is locked").name
    proof = spool_write(tmp_path, client["_finalize"]([transmission(message(2))]), "database is locked").name
    assert re.fullmatch(r"ev_[0-9a-f]{32}\.np\.[0-9a-f]{16}\.json", other), other
    assert re.fullmatch(rf"ev_[0-9a-f]{{32}}{re.escape(tag_for(2))}\.[0-9a-f]{{16}}\.json", proof), proof


def test_a_batch_nested_past_the_walk_is_written_under_a_name_that_says_nothing(tmp_path):
    """#2446. json reads about 990 levels of nesting, and the name walk gave out
    near 340 with a RecursionError that neither writer caught: the socket
    client's stage failed, and so did a spool write after a database error, so
    the batch was recorded nowhere. A name that cannot say, says nothing: the
    batch is written untagged, and every reader reads it."""
    client = runpy.run_path(str(CLIENT))
    staged = tmp_path / "state/plane/staged"
    events = [deep(transmission(message(1)))]
    assert client["_stage_pending"](str(staged), client["_finalize"](events), "test") == 7
    [name] = [path.name for path in staged.iterdir()]
    assert re.fullmatch(r"\d+-ev_[0-9a-f]{32}\.batch", name), name
    spooled = spool_write(tmp_path, client["_finalize"](events), "database is locked").name
    assert re.fullmatch(r"ev_[0-9a-f]{32}\.[0-9a-f]{16}\.json", spooled), spooled


def test_the_spool_door_reads_an_entry_under_its_tagged_name(tmp_path, monkeypatch):
    from claudlobby.commands import plane_maintenance
    written = spool_write(tmp_path, [{**transmission(message(1)), "event_id": LEAD}], "database is locked")
    name, older = written.name, f"{LEAD}{tag_for(1)}.json"
    assert re.fullmatch(rf"{LEAD}{re.escape(tag_for(1))}\.[0-9a-f]{{16}}\.json", name), name
    written.with_name(older).write_bytes(written.read_bytes())
    monkeypatch.setattr(plane_maintenance, "_root", lambda _args: tmp_path)
    for one in (name, older):
        shown = plane_maintenance.spool(SimpleNamespace(spool_action="inspect", name=one))
        assert shown.data["name"] == one and shown.data["entry"]["event_ids"] == [LEAD]
        assert plane_maintenance._SPOOL_NAME.fullmatch(one)
        assert plane_maintenance._QUARANTINED_NAME.fullmatch(one)
    assert plane_maintenance._QUARANTINED_NAME.fullmatch(f"1-{LEAD}.np.batch.42.json")
