"""The update actions asked with closed_version: what they say of an update that closed itself."""

import json
import os

import pytest

from claudlobby import git_update as updater
from claudlobby import local_files
from claudlobby.standalone.installation import Installation
from tests import test_update_later_version
from tests.test_host_install import (NOW, REQUEST_ID, ROOT, STATUS_KEYS, SUMMARY_BASE, _commit, _installation,
                                     _launched, _prepared, _record, invoke_update, local_install_source,  # noqa: F401
                                     payload, update_frame)

case = test_update_later_version.case
CLOSED = "00000000-0000-4000-8000-0000000000c1"
OTHER = "00000000-0000-4000-8000-0000000000c2"
DONE = {**SUMMARY_BASE, "phase": "done", "health_errors": {}}
GONE = {**SUMMARY_BASE, "request_id": CLOSED, "target": "c" * 40}


def _note(store, record, *, stands, **how):
    """The updater's own note of a closing, for an update that had replaced ``stands``."""
    updater._write(updater.replaced_record(store, record["request_id"]), json.dumps(stands).encode())
    updater._note_closing(store, record, "The team's file names no such voice.", **how)
    updater.replaced_record(store, record["request_id"]).unlink()
    return updater._closed_path(store.state, record["request_id"])


@pytest.fixture
def store(tmp_path, monkeypatch):
    (tmp_path / "data/state").mkdir(parents=True, mode=0o700)
    ticks = iter(range(NOW, NOW + 100, 10))
    monkeypatch.setattr(updater, "_epoch", lambda: next(ticks))
    return updater.UpdateStore(Installation(tmp_path / "install", tmp_path / "data"))


REFUSED, TIMED_OUT = {"by_itself": True, "refused": True}, {"by_itself": True, "down": ["a-bot"]}
# The closings in their order, each with the record it left standing; the record that stands now; what is told.
CLOSINGS = {
    "refused": ([(GONE, DONE, REFUSED)], DONE, ("update", "refused")),
    "needs_a_yes": ([({**GONE, "needs_yes": True}, DONE, REFUSED)], DONE, ("update", "needs_yes")),
    "timed_out": ([(GONE, DONE, TIMED_OUT)], DONE, ("update", "timed_out")),
    "a_wait_that_ran_out_needs_no_yes": ([({**GONE, "needs_yes": True}, DONE, TIMED_OUT)], DONE, ("update", "timed_out")),
    "an_addition": ([({**GONE, "addition_scope": {"manifests": {}}}, DONE, TIMED_OUT)], DONE,
                    ("addition", "timed_out")),
    "no_update_before_it": ([(GONE, None, REFUSED)], None, ("update", "refused")),
    "the_newest_counts": ([({**GONE, "request_id": OTHER}, DONE, {}), (GONE, DONE, REFUSED)], DONE,
                          ("update", "refused")),
    "closed_by_a_person": ([(GONE, DONE, {})], DONE, None),
    "a_person_closed_the_newest": ([({**GONE, "request_id": OTHER}, DONE, REFUSED), (GONE, DONE, {})], DONE, None),
    "another_update_since": ([(GONE, DONE, REFUSED)], {**DONE, "request_id": OTHER}, None),
    "one_is_under_way": ([(GONE, DONE, REFUSED)], SUMMARY_BASE, None),
    "one_left_a_service_down": ([(GONE, DONE, REFUSED)], {**DONE, "health_errors": {"a.service": "x"}}, None),
    "nothing_closed": ([], DONE, None),
}


@pytest.mark.parametrize("name", CLOSINGS)
def test_an_update_that_closed_itself_is_told_as_long_as_the_updater_tells_it(store, name):
    closings, standing, told = CLOSINGS[name]
    module, at = payload(), None
    for record, stands, how in closings:
        at = json.loads(_note(store, record, stands=stands, **how).read_bytes())["at"]
    answer = module.closed_since(module.closed_notes(store.root), module.summary(standing))
    assert answer == (told and {"request_id": CLOSED, "target": GONE["target"], "kind": told[0], "why": told[1],
                                "at": at})
    # The updater's own words come and go with it.
    assert (updater._closed_since(store, standing) is not None) == (answer is not None)


@pytest.mark.parametrize("how, more, why", [
    (REFUSED, {"needs_yes": True}, "needs_yes"), (REFUSED, {"needs_yes": False}, "refused"),
    (REFUSED, {"needs_yes": True, "reason": updater.FILES_CHANGED}, "needs_yes"),
    # An older updater's note: the refusal comes from the new version, and the word for it is not in the note.
    (REFUSED, {"reason": local_files.untold(account=False)}, "needs_yes"),
    (REFUSED, {"reason": local_files.untold(account=True)}, "needs_yes"),
    (REFUSED, {"reason": local_files.NOT_TAKEN}, "needs_yes"),
    (REFUSED, {"reason": local_files.why_unproven({"leads": {"mounts/disk -> /": None}}, "/data")}, "needs_yes"),
    (REFUSED, {"needs_yes": "yes"}, "refused"), (REFUSED, {"needs_yes": 1}, "refused"),
    (TIMED_OUT, {"needs_yes": True}, "timed_out"), (REFUSED, {"refused": "yes", "needs_yes": True}, "timed_out")])
def test_only_a_refusal_that_needs_a_yes_says_so(store, how, more, why):
    """Whatever else a note holds, the answer has its five fields, and every other note is told as before."""
    _change(**more)(_note(store, GONE, stands=DONE, **how))
    module = payload()
    answer = module.closed_since(module.closed_notes(store.root), module.summary(DONE))
    assert answer["why"] == why and set(answer) == {"request_id", "target", "kind", "why", "at"}


@pytest.mark.parametrize("name,text,why", [
    ("account/settings.json", '{"permissions": {"allow": ["Bash(ls)"]}}', "account_changed"),
    (".gitconfig", "[user]\n\tname = A person\n", "files_changed")])
def test_a_file_that_changed_since_it_was_published_has_its_own_word(case, tmp_path, name, text, why):  # noqa: F811
    """From the updater's own refusal: the script knows it by the sentence, and both come with the same version."""
    path = tmp_path / "home" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    with pytest.raises(updater.UpdateError):
        test_update_later_version._apply(case, target=case.later)
    module, root = payload(), case.installation.data_root
    told = module.closed_since(module.closed_notes(root), module.summary(updater.read_update(case.installation)))
    assert (told["target"], told["kind"], told["why"]) == (case.later, "update", why)
    assert module.CHANGED_FILES == {"account_changed": updater.ACCOUNT_CHANGED, "files_changed": updater.FILES_CHANGED}


def _link(path):
    path.rename(path.with_suffix(".kept"))
    path.symlink_to(path.with_suffix(".kept"))


def _change(**changes):
    return lambda path: path.write_text(json.dumps({**json.loads(path.read_bytes()), **changes}))


@pytest.mark.parametrize("damage", [
    _link, lambda path: path.chmod(0o666), lambda path: path.write_text("{"), lambda path: path.write_text("[]"),
    lambda path: path.write_text("[" * 60000), lambda path: path.write_text(" " * 65537),
    lambda path: path.write_bytes(b"\xff"), lambda path: path.rename(path.with_name(f"{OTHER}.json")),
    _change(at="soon"), _change(at=True), _change(target="main"), _change(target=None), _change(request_id="../up"),
], ids=["a_link", "anyone_may_write", "cut", "a_list", "deep", "too_long", "no_text", "another_name", "no_time",
        "not_a_time", "no_commit", "no_target", "no_id"])
def test_a_note_that_is_not_the_updaters_is_left_out(store, damage):
    bad, good = _note(store, GONE, stands=DONE, **REFUSED), "00000000-0000-4000-8000-0000000000c3"
    _note(store, {**GONE, "request_id": good}, stands=DONE, **REFUSED)
    module = payload()
    assert set(module.closed_notes(store.root)) == {CLOSED, good}
    damage(bad)
    assert set(module.closed_notes(store.root)) == {good}


def test_a_computer_without_notes_or_without_an_update_has_nothing_closed(tmp_path):
    module = payload()
    assert module.closed_notes(tmp_path) == {}
    assert module.unrecorded({"closed_version": 1}, "absent")["closed"] is None
    assert "closed" not in module.unrecorded({}, "absent")


def test_a_client_that_asks_is_told_of_an_update_that_closed_itself(tmp_path, local_install_source):  # noqa: F811
    """One computer: an update refused while it is prepared, then the same questions with the key and without."""
    _remote, _wheels, revision = local_install_source
    home, family = _prepared(tmp_path, local_install_source, setup="started")
    later, _git = _commit(family / "install/src", "HEAD")
    done = _record(home, revision, phase="done")
    path = _note(updater.UpdateStore(_installation(home)), {**GONE, "target": later}, stands=done, **REFUSED)
    note = path.read_text()
    path.unlink()

    def ask(action, updater=None, **asked):
        result, answer, children = invoke_update(tmp_path, home, action, update_frame(**asked), updater)
        assert answer.pop("schema_version") == 1 and answer.pop("operation")
        return result.returncode, answer, children

    refused, unknown = (4, {"state": "refused", "code": "closed"}), (4, {"state": "refused", "code": "no_such_request"})
    unavailable = 6, {"state": "unavailable", "code": "unavailable"}
    update = {"expected_installed_revision": revision, "target_revision": later}
    closes = {"apply": [6, "", [str(path), note]]}
    # Nothing is said of a closing that was there before this update.
    path.write_text(note)
    path.chmod(0o600)
    assert ask("update", {"apply": [6, ""]}, closed_version=1, **update)[:2] == unavailable
    path.unlink()
    *answer, children = ask("update", closes, closed_version=1, **update)
    assert tuple(answer) == refused and _launched(children, "apply") == [["apply", later]]
    path.unlink()
    assert ask("update", closes, **update)[:2] == unavailable

    code, plain, _children = ask("update-status")
    assert code == 0 and set(plain) == STATUS_KEYS - {"schema_version", "operation"}
    code, answer, _children = ask("update-status", closed_version=1)
    assert code == 0 and answer == {**plain, "closed": {
        "request_id": CLOSED, "target": later, "kind": "update", "why": "refused", "at": json.loads(note)["at"]}}
    assert answer["update"]["request_id"] == done["request_id"] and answer["update"]["phase"] == "done"

    assert ask("update-continue", closed_version=1, request_id=CLOSED)[:2] == refused
    assert ask("update-continue", request_id=CLOSED)[:2] == unknown
    assert ask("update-continue", closed_version=1, request_id=OTHER)[:2] == unknown

    # Refused only when it goes on: the record it replaced is back by the time the script looks.
    record = _installation(home).data_root / "state/update.json"
    standing = record.read_text()
    going = json.dumps({**json.loads(standing), "request_id": CLOSED, "target": later, "phase": "quiesce"},
                       sort_keys=True)
    record.write_text(going)
    back = {"continue": [6, "", [str(record), standing]]}
    *answer, children = ask("update-continue", back, closed_version=1, request_id=CLOSED)
    assert tuple(answer) == refused and len(_launched(children, "continue")) == 1
    # A closing that stopped part way leaves the update on record: it is not over.
    path.unlink()
    record.write_text(going)
    assert ask("update", closes, closed_version=1, **update)[:2] == unavailable
    assert ask("update-status", closed_version=1)[1]["closed"] is None


def test_an_update_answers_closed_only_for_what_the_status_then_names(tmp_path, local_install_source):  # noqa: F811
    """One `apply` can close an older update and put a new one on record, and somebody else can close one meanwhile."""
    _remote, _wheels, revision = local_install_source
    home, family = _prepared(tmp_path, local_install_source, setup="started")
    later, _git = _commit(family / "install/src", "HEAD")
    done, record = _record(home, revision, phase="done"), _installation(home).data_root / "state/update.json"
    finished = record.read_text()

    def pending(request_id, target=later):
        return json.dumps({**json.loads(finished), "request_id": request_id, "target": target, "phase": "quiesce"},
                          sort_keys=True)

    def answer(before, target, how, after, code=6):
        """The answer to an update to ``later`` whose apply leaves a note of a closing and the record ``after``."""
        path = _note(updater.UpdateStore(_installation(home)), {**GONE, "target": target}, stands=done, **how)
        note = path.read_text()
        path.unlink()
        record.write_text(before)
        asked = update_frame(closed_version=1, expected_installed_revision=revision, target_revision=later)
        left = {"apply": [code, "", [str(path), note], [str(record), after]]}
        code = invoke_update(tmp_path, home, "update", asked, left)[1]["code"]
        path.unlink()
        return code

    older, team = pending(CLOSED), updater.NOT_CONTINUABLE_EXIT
    assert {
        "a new one to this commit is on record": answer(older, later, TIMED_OUT, pending(OTHER)),
        "a team's preparation is on record": answer(older, later, TIMED_OUT, pending(OTHER), team),
        "a file had changed and the new one was never on record": answer(older, later, {}, finished),
        "its wait had run out and the new one was never on record": answer(older, later, TIMED_OUT, finished),
        "it was closed, and then edits kept the new one out": answer(
            older, later, TIMED_OUT, finished, updater.EDITS_PENDING_EXIT),
        "another commit was asked for, which closed this one": answer(finished, later, {}, pending(OTHER, "d" * 40)),
        "one to another commit closed itself": answer(finished, "d" * 40, REFUSED, finished),
    } == {
        "a new one to this commit is on record": "unavailable",
        "a team's preparation is on record": "update_in_progress",
        "a file had changed and the new one was never on record": "unavailable",
        "its wait had run out and the new one was never on record": "closed",
        "it was closed, and then edits kept the new one out": "edits_pending",
        "another commit was asked for, which closed this one": "unavailable",
        "one to another commit closed itself": "unavailable",
    }


@pytest.mark.parametrize("action, keys", [
    ("update-status", {}), ("update-continue", {"request_id": REQUEST_ID}),
    ("update", {"expected_installed_revision": "a" * 40, "target_revision": "b" * 40})])
def test_only_version_1_is_read_and_never_beside_the_progress_view(action, keys):
    module = payload()
    base = {"schema_version": 1, "expected_uid": os.getuid(), **keys}
    assert module.update_request(action, base) and module.update_request(action, {**base, "closed_version": 1})
    for value in (2, 0, "1", True, None):
        assert not module.update_request(action, {**base, "closed_version": value})
    assert not module.update_request(action, {**base, "closed_version": 1, "browser_status_version": 2})
    both = module.update_request(action, {**base, "closed_version": 1, "detail_version": 1})
    assert both == (action == "update-status")


def test_the_carrier_document_names_what_a_client_can_be_told():
    text = (ROOT / "documentation/architecture/owner-ssh-carrier.md").read_text()
    section = text.split("### Asking about an update that closed itself\n", 1)[1].split("\n#", 1)[0]
    words = {"closed_version", "closed", "request_id", "target", "kind", "update", "addition", "why", "refused",
             "needs_yes", "timed_out", "account_changed", "files_changed", "at"}
    assert {word for word in words if f"`{word}`" not in section} == set()
