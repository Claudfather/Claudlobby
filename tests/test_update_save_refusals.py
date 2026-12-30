"""What ``UpdateStore.save`` refuses to write over the update on record, where no other test asks.

Each record here is valid by itself: only what is on record already makes the save wrong.
They call ``save`` directly, because the update's own steps never write such a record.
"""

from copy import deepcopy

import pytest

from claudlobby.git_update import UpdateError, UpdateStore
from tests.test_git_update import (  # noqa: F401 — `update` is the real managed checkout
    _MISSION_EDIT,
    LOCK,
    SHA,
    _run,
    prepare,
    update,
)

FIRST, SECOND = (f"00000000-0000-4000-8000-00000000000{number}" for number in (1, 2))


def _refused(store, record, why):
    """The save is refused for `why`, and the update on record stays byte for byte."""
    path = store.state / "update.json"
    before = path.read_bytes()
    with pytest.raises(UpdateError, match=f"^{why}$"):
        store.save(record)
    assert path.read_bytes() == before


@pytest.mark.parametrize("change", [
    {"mission_edit": {**_MISSION_EDIT, "mission": "Another mission"}},
    {"settled_before": True},
], ids=["mission", "settled_before"])
def test_a_reviewed_mission_edit_cannot_change_during_its_update(update, change):
    installation, revision, _, _ = update
    with UpdateStore(installation) as store:
        record = store.prepare_target(revision, request_id=FIRST, mission_edit=_MISSION_EDIT)
        assert record["settled_before"] is False  # nothing was on record before it
        _refused(store, {**deepcopy(record), **change}, "frozen mission edit changed")
        store.save(record)


@pytest.mark.parametrize("key", ["before", "target"])
def test_the_dependency_lock_cannot_change_during_its_update(update, key):
    installation, before, _, commit = update
    (installation.source / "requirements-runtime.lock").write_bytes(LOCK.replace(b"1.0", b"2.0"))
    target = commit("Changed dependencies")
    _run(["git", "-C", installation.source, "checkout", "--quiet", before], installation.data_root)
    with UpdateStore(installation) as store:
        record = prepare(store, target)
        changed = deepcopy(record)
        changed["dependencies"][key] = "d" * 64
        _refused(store, changed, "frozen dependency intent changed")
        store.save(record)


def test_an_update_is_not_finalized_in_the_save_that_leaves_preparation(update):
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        staged = store.prepare_target(target, request_id=FIRST)
        final = {**staged, "finalized": True, "config_fingerprint": SHA, "scope": {"example.service": SHA}}
        _refused(store, {**final, "phase": "quiesce"}, "update consent can only finalize during preparation")
        store.save(final)
        store.save({**final, "phase": "quiesce"})


def test_a_refused_mission_edit_is_not_finalized_where_it_stands(update):
    installation, revision, _, _ = update
    with UpdateStore(installation) as store:
        record = store.prepare_target(revision, request_id=FIRST, mission_edit=_MISSION_EDIT)
        record.update(phase="done", mission_refused=True)
        store.save(record)
        final = {**record, "finalized": True, "config_fingerprint": SHA}
        final.pop("mission_refused")
        _refused(store, final, "update consent can only finalize during preparation")


def test_a_new_update_never_replaces_one_that_left_a_bot_unhealthy(update):
    installation, _, target, _ = update
    with UpdateStore(installation) as store:
        done = prepare(store, target)
        done.update(phase="done", health_errors={"example.service": "unknown native start"})
        store.save(done)
        new = {**deepcopy(done), "request_id": SECOND, "phase": "prepare",
               "finalized": False, "config_fingerprint": None, "scope": {}}
        new.pop("health_errors")
        _refused(store, new, "prior consumer health/unknown-effect evidence must be reconciled")
        store.save({**done, "health_errors": {}})
        store.save(new)
