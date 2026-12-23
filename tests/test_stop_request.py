"""The record of a stop that waits for the bot to finish its step (claudlobby/stop_request.py)."""

import json
import threading

import pytest

from claudlobby import stop_request
from claudlobby.stop_request import AFTER_STEP, NOW, StopRequestDenied, StopRequestError

LABEL = "com.example.worker"
LEAD = "bot:example/manager"


@pytest.fixture
def root(tmp_path):
    (tmp_path / "state").mkdir()
    return tmp_path


def ask(root, request_id="one", *, by="operator", mode=AFTER_STEP, at=100, reason=None, label=LABEL):
    return stop_request.ask(root, label, request_id=request_id, fleet="example", bot="worker",
                            mode=mode, by=by, reason=reason, now_ns=at)


def test_a_request_reads_back_whole_beside_another_bots(root):
    assert stop_request.read_request(root, LABEL) is None
    asked = ask(root, reason="parked until the review lands")
    assert stop_request.read_request(root, LABEL) == asked
    assert (asked.mode, asked.by, asked.begun, asked.waits_for) == (AFTER_STEP, "operator", False, None)
    ask(root, "two", label="com.example.other")
    assert stop_request.read_request(root, "com.example.other").request_id == "two"
    folder = stop_request.request_path(root, LABEL).parent
    assert folder.stat().st_mode & 0o777 == 0o700
    assert sorted(path.name for path in folder.iterdir()) == ["com.example.other.json", LABEL + ".json"]


def test_asking_again_joins_the_request_and_now_stays_asked(root):
    ask(root, at=100, reason="first")
    joined = ask(root, "two", at=200)
    assert (joined.request_id, joined.requested_ns, joined.asked_ns, joined.reason) == ("one", 100, 200, "first")
    assert ask(root, "three", mode=NOW, at=300).mode == NOW
    assert ask(root, "four", mode=AFTER_STEP, at=400).mode == NOW


def test_a_person_takes_over_a_bots_request_and_a_bot_changes_nothing_of_a_persons(root):
    ask(root, by=LEAD, reason="worker is idle")
    taken = ask(root, "two", at=200)
    assert (taken.request_id, taken.by, taken.reason) == ("one", "operator", None)
    assert ask(root, "three", by=LEAD, mode=NOW, at=300, reason="hurry") == taken
    assert stop_request.read_request(root, LABEL) == taken


def test_cancel_answers_what_happened(root):
    assert stop_request.cancel(root, LABEL, by="operator") == ("none_pending", None)
    asked = ask(root)
    with pytest.raises(StopRequestDenied):
        stop_request.cancel(root, LABEL, by=LEAD)
    assert stop_request.cancel(root, LABEL, by="operator") == ("cancelled", asked)
    assert stop_request.read_request(root, LABEL) is None
    ask(root, by=LEAD)
    assert stop_request.cancel(root, LABEL, by=LEAD)[0] == "cancelled"


def test_a_stop_that_has_begun_cannot_be_cancelled_and_one_cancelled_cannot_begin(root):
    ask(root)
    begun = stop_request.begin(root, LABEL, request_id="one", mode=AFTER_STEP)
    assert begun.begun and stop_request.cancel(root, LABEL, by="operator") == ("begun", begun)
    # Cut short here: the request is still found, begun, under the same ID.
    assert stop_request.read_request(root, LABEL) == begun
    again = stop_request.begin(root, LABEL, request_id="one", mode=AFTER_STEP)
    assert again.begun and again.looked_ns >= begun.looked_ns  # each try is stamped
    begun = again
    stop_request.withdraw(root, LABEL, asked=begun)  # a refused call never removes one that began
    assert stop_request.read_request(root, LABEL) == begun
    stop_request.withdraw(root, LABEL)
    assert stop_request.read_request(root, LABEL) is None

    ask(root, "two")
    stop_request.cancel(root, LABEL, by="operator")
    assert stop_request.begin(root, LABEL, request_id="two", mode=AFTER_STEP) is None
    ask(root, "three")
    assert stop_request.begin(root, LABEL, request_id="two", mode=AFTER_STEP) is None
    assert not stop_request.read_request(root, LABEL).begun


def test_a_stop_that_waits_for_the_step_cannot_begin_as_a_stop_now(root):
    ask(root)
    assert stop_request.begin(root, LABEL, request_id="one", mode=NOW) is None
    ask(root, "two", mode=NOW)
    assert stop_request.begin(root, LABEL, request_id="one", mode=NOW).begun


@pytest.mark.parametrize("take_back", ["cancel", "start"])
def test_a_cancel_or_a_start_racing_the_stop_has_one_true_answer(root, take_back):
    for attempt in range(25):
        ask(root, str(attempt))
        gate, answers = threading.Barrier(2), {}

        def stop():
            gate.wait()
            answers["stop"] = stop_request.begin(root, LABEL, request_id=str(attempt), mode=AFTER_STEP)

        def undo():
            gate.wait()
            answers["undo"] = stop_request.cancel(root, LABEL, by="operator")[0]
        if take_back == "start":
            def undo():
                gate.wait()
                answers["undo"] = stop_request.clear_for_start(root, LABEL, by="operator", asked_ns=200)
        threads = [threading.Thread(target=stop), threading.Thread(target=undo)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        left = stop_request.read_request(root, LABEL)
        if take_back == "cancel":
            assert (answers["undo"] == "begun") is (answers["stop"] is not None) is (left is not None)
            stop_request.withdraw(root, LABEL)
        else:  # the start clears it either way; the lifecycle lock keeps a running stop out
            assert answers["undo"] is None and left is None


def test_a_start_without_the_lifecycle_lock_leaves_a_stop_that_has_begun(root):
    ask(root)
    begun = stop_request.begin(root, LABEL, request_id="one", mode=AFTER_STEP)
    started = {"by": "operator", "asked_ns": 200}
    assert stop_request.clear_for_start(root, LABEL, locked=False, **started) == begun
    assert stop_request.clear_for_start(root, LABEL, **started) is None
    ask(root, "two")
    assert stop_request.clear_for_start(root, LABEL, locked=False, **started) is None
    assert stop_request.read_request(root, LABEL) is None


@pytest.mark.parametrize("damage", [{"waits_for": []}, {"waits_for": {}}, {"requested_ns": 10**40},
                                    {"looked_ns": 10**40}, {"mode": []}, {"by": 1}])
def test_a_record_with_wrong_values_is_unreadable_and_breaks_no_view(root, damage):
    ask(root)
    path = stop_request.request_path(root, LABEL)
    path.write_text(json.dumps({**json.loads(path.read_text()), **damage}))
    bot = root / "worker"
    bot.mkdir()
    (bot / "bot.conf").write_text(f"BOT_SERVICE={LABEL}\n")
    assert stop_request.on_record(root, bot) == stop_request.UNREADABLE


@pytest.mark.parametrize("asked, started, stands", [(100, 200, False), (200, 100, True), (200, 200, True)])
def test_the_later_of_a_stop_and_a_start_wins(root, asked, started, stands):
    request = ask(root, at=asked)
    assert stop_request.clear_for_start(root, LABEL, by="operator", asked_ns=started) == (request if stands else None)
    assert (stop_request.read_request(root, LABEL) is not None) is stands


def test_a_stop_pressed_again_after_a_start_still_wins(root):
    ask(root, at=100)
    ask(root, "two", at=300)
    assert stop_request.clear_for_start(root, LABEL, by="operator", asked_ns=200).asked_ns == 300


def test_a_bot_cannot_start_past_a_persons_stop(root):
    ask(root, at=100)
    with pytest.raises(StopRequestDenied):
        stop_request.clear_for_start(root, LABEL, by=LEAD, asked_ns=200)
    assert stop_request.read_request(root, LABEL) is not None


def test_a_look_says_what_the_stop_waits_for_and_leaves_the_request_as_it_was(root):
    asked = ask(root)
    seen = stop_request.looked(root, LABEL, request_id="one", waits_for="background_command",
                               waits_on="npm", now_ns=500)
    assert (seen.waits_for, seen.waits_on, seen.looked_ns) == ("background_command", "npm", 500)
    assert (seen.mode, seen.asked_ns, seen.begun) == (asked.mode, asked.asked_ns, False)
    assert stop_request.looked(root, LABEL, request_id="one", waits_for="step", now_ns=600).waits_on is None
    assert stop_request.looked(root, LABEL, request_id="gone", waits_for="step") is None
    with pytest.raises(StopRequestError):
        stop_request.looked(root, LABEL, request_id="one", waits_for="a reason nobody wrote words for")


@pytest.mark.parametrize("damage", ["torn", "list", "extra", "mode", "writable", "link"])
def test_a_request_that_cannot_be_trusted_is_never_carried_out_and_can_be_replaced(root, damage):
    ask(root)
    path = stop_request.request_path(root, LABEL)
    value = json.loads(path.read_text())
    if damage == "torn":
        path.write_text(path.read_text()[:20])
    elif damage == "list":
        path.write_text("[]")
    elif damage == "extra":
        path.write_text(json.dumps({**value, "more": 1}))
    elif damage == "mode":
        path.write_text(json.dumps({**value, "mode": "soon"}))
    elif damage == "writable":
        path.chmod(0o666)
    else:
        path.rename(root / "elsewhere")
        path.symlink_to(root / "elsewhere")
    for act in (lambda: stop_request.read_request(root, LABEL),
                lambda: stop_request.begin(root, LABEL, request_id="one", mode=AFTER_STEP),
                lambda: stop_request.clear_for_start(root, LABEL, by="operator", asked_ns=900),
                lambda: stop_request.cancel(root, LABEL, by=LEAD),
                lambda: ask(root, "two", by=LEAD)):
        with pytest.raises(StopRequestError):
            act()
    bot = root / "worker"
    bot.mkdir()
    assert stop_request.on_record(root, bot) is None  # a bot with no name of its own
    (bot / "bot.conf").write_text(f"BOT_SERVICE={LABEL}\n")
    assert stop_request.on_record(root, bot) == stop_request.UNREADABLE
    assert ask(root, "two").request_id == "two"
    assert stop_request.read_request(root, LABEL).request_id == "two"


def test_a_person_can_cancel_a_request_that_cannot_be_read(root):
    ask(root)
    stop_request.request_path(root, LABEL).write_text("{")
    assert stop_request.cancel(root, LABEL, by="operator") == ("cancelled", None)
    assert stop_request.read_request(root, LABEL) is None


@pytest.mark.parametrize("label", ["", "../worker", ".hidden", "a/b", "a\nb", None])
def test_a_label_that_is_not_one_service_name_is_refused(root, label):
    with pytest.raises(StopRequestError):
        stop_request.request_path(root, label)


@pytest.mark.parametrize("mode", [0o755, 0o555, 0o500])
def test_a_folder_with_a_restored_mode_is_put_right_and_the_stop_goes_on(root, mode):
    ask(root)
    folder = stop_request.request_path(root, LABEL).parent
    folder.chmod(mode)
    assert ask(root, "two", mode=NOW).mode == NOW
    assert folder.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("mode", [0o770, 0o777, 0o702])
def test_a_folder_others_can_change_is_refused_and_left_alone(root, mode):
    ask(root)
    folder = stop_request.request_path(root, LABEL).parent
    folder.chmod(mode)
    with pytest.raises(StopRequestError, match="state/stop-requests"):
        ask(root, "two")
    assert folder.stat().st_mode & 0o777 == mode
