"""A workstream ID is one for the whole computer, though each team has its own registry (#4151).

The ``workstreams`` table lets an ID stand once, so two teams on one database never get the same
one. ``open`` looks among every team's IDs, archived ones included, and holds one lock of the
computer from that look to the write. It looks once more under the plane's write lock, for a writer
that took no such lock. Teams still list and count only their own workstreams.
"""
from contextlib import contextmanager
import threading
from uuid import uuid4

import pytest

from claudlobby import task_operations as tasks
from claudlobby import workstream_operations as ws
from claudlobby.config import BotConfig, FleetConfig
from claudlobby.context import Context
from claudlobby.paths import Paths
from claudlobby.plane import emit_api, workstream_import
from claudlobby.plane.db import db_file
from claudlobby.plane.identity import resolve, resolve_party
from tests.package_fixtures import source_package
from tests.test_task_operations import _receipt, estate  # noqa: F401 — private real-Plane fixture

TAKEN = "workstream ID is already taken; choose another --id"
ID_LOCK = "workstream-ids.lock"


def _team(conn, root, host, name):
    now = "2026-09-28T00:00:00Z"
    fleet_uid = resolve(conn, "fleet", name, now=now)
    alias = f"bot:{name}/manager"
    manager = tasks.TaskActor(resolve_party(conn, alias, now=now, fleet_uid=fleet_uid), alias)
    fleet = FleetConfig(name, name, "manager",
                        bots={"manager": BotConfig("manager", "manager", [])}, projects={})
    paths = Paths(root=root, package=source_package(), fleet_dir=root / "local" / name)
    return tasks.TaskOperationContext(Context(paths, fleet, {}), host, fleet_uid, manager,
                                      {"manager": manager})


@pytest.fixture
def teams(estate):
    """Two made-up teams on one database, each with its own folder and its own registry lock."""
    ctx, conn = estate
    return [_team(conn, ctx.root, ctx.host_uid, name) for name in ("alpha", "beta")] + [conn]


def _apply(ctx, verb, args, request_id=None):
    return ws.apply(ctx, verb, args, request_id=request_id or str(uuid4()))


def _open(ctx, title="Weekly review", wid=None, request_id=None):
    args = {"title": title, "id": wid, "project": None, "owner": None, "next": None}
    return _apply(ctx, "open", args, request_id)


def _listed(ctx):
    return set(ws._reader(ctx, 14, or_empty=True)["workstreams"])


def _rows(conn):
    return conn.execute("SELECT count(*) FROM workstreams").fetchone()[0]


def _retire(ctx, wid):
    _apply(ctx, "close", {"id": wid, "status": "done"})
    _apply(ctx, "prune", {})


def _id_lock(ctx):
    return workstream_import.registry_lock(ctx.root / "state" / ID_LOCK)


def test_two_teams_with_one_title_get_two_ids_and_each_reads_its_own(teams):
    alpha, beta, _conn = teams
    assert _open(alpha).workstream_ids == ("ws-weekly-review",)
    assert _open(beta).workstream_ids == ("ws-weekly-review-2",)
    assert _listed(alpha) == {"ws-weekly-review"}
    assert _listed(beta) == {"ws-weekly-review-2"}


def test_an_archived_id_is_not_used_again_by_any_team(teams):
    alpha, beta, _conn = teams
    _retire(alpha, _open(alpha).workstream_ids[0])
    assert _listed(alpha) == set()
    assert _open(beta).workstream_ids == ("ws-weekly-review-2",)
    assert _open(alpha).workstream_ids == ("ws-weekly-review-3",)


def test_two_teams_that_open_at_once_get_two_ids(teams, monkeypatch):
    alpha, beta, _conn = teams
    looked, go_on, other_waits_or_is_done = threading.Event(), threading.Event(), threading.Event()
    real_plan, real_lock = ws._plan, workstream_import.registry_lock
    got = {}

    def plan(ctx, *args, **kwargs):
        planned = real_plan(ctx, *args, **kwargs)
        if ctx is alpha:
            looked.set()
            assert go_on.wait(20)
        return planned

    @contextmanager
    def lock(path, **kwargs):
        if path.name == ID_LOCK and threading.current_thread().name == "beta":
            other_waits_or_is_done.set()
        with real_lock(path, **kwargs):
            yield

    def run(name, ctx):
        try:
            got[name] = _open(ctx).workstream_ids[0]
        except ws.WorkstreamError as exc:
            got[name] = str(exc)
        finally:
            if name == "beta":
                other_waits_or_is_done.set()

    monkeypatch.setattr(ws, "_plan", plan)
    monkeypatch.setattr(workstream_import, "registry_lock", lock)
    first = threading.Thread(target=run, args=("alpha", alpha), name="alpha")
    second = threading.Thread(target=run, args=("beta", beta), name="beta")
    first.start()
    assert looked.wait(20)
    second.start()
    assert other_waits_or_is_done.wait(20)
    go_on.set()
    first.join(30)
    second.join(30)
    assert got == {"alpha": "ws-weekly-review", "beta": "ws-weekly-review-2"}


@pytest.mark.parametrize("holder", ["another team's", "its own", "its own, archived",
                                    "another team's, archived"])
def test_a_taken_id_is_refused_in_one_sentence_before_anything_is_kept(teams, holder):
    alpha, beta, conn = teams
    owner = alpha if holder.startswith("its own") else beta
    _open(owner, wid="ws-shared")
    if holder.endswith("archived"):
        _retire(owner, "ws-shared")
    before, request_id = _rows(conn), str(uuid4())
    with pytest.raises(ws.WorkstreamError) as refused:
        _open(alpha, title="Something else", wid="ws-shared", request_id=request_id)
    assert (refused.value.code, str(refused.value)) == ("conflict", TAKEN)
    assert _rows(conn) == before
    assert _receipt(alpha, request_id) is None


def test_an_id_that_a_writer_without_the_lock_took_writes_nothing(teams, monkeypatch):
    alpha, beta, conn = teams
    real_plan = ws._plan

    def plan(ctx, *args, **kwargs):
        planned = real_plan(ctx, *args, **kwargs)
        if ctx is alpha:
            monkeypatch.setattr(ws, "_plan", real_plan)
            raw = ws._event(beta, str(uuid4()), 0, "workstream",
                            {"workstream_id": planned[0][0], "title": "Imported",
                             "opened_by": beta.caller.alias}, "2026-09-28T00:00:00+00:00")
            emit_api.emit_batch(beta.root, [raw], require_commit=True)
        return planned

    monkeypatch.setattr(ws, "_plan", plan)
    request_id = str(uuid4())
    with pytest.raises(ws.WorkstreamError) as refused:
        _open(alpha, request_id=request_id)
    assert (refused.value.code, str(refused.value)) == ("conflict", TAKEN)
    assert _rows(conn) == 1 and _listed(alpha) == set()
    assert _receipt(alpha, request_id).stages[0].status == "unrecorded"
    assert _open(alpha).workstream_ids == ("ws-weekly-review-2",)


def test_a_repeat_answers_without_the_id_lock_and_only_open_takes_it(teams, monkeypatch):
    alpha, _beta, conn = teams
    real = workstream_import._flock_lock
    monkeypatch.setattr(workstream_import, "_flock_lock",
                        lambda path, wait_s: real(path, 0.5 if path.name == ID_LOCK else wait_s))
    request_id = str(uuid4())
    first = _open(alpha, request_id=request_id)
    with _id_lock(alpha):
        again = _open(alpha, request_id=request_id)
        assert (again.workstream_ids, again.replayed) == (first.workstream_ids, True)
        _apply(alpha, "close", {"id": "ws-weekly-review", "status": "done"})
        before = _rows(conn)
        with pytest.raises(ws.WorkstreamError) as busy:
            _open(alpha, title="Another")
        assert (busy.value.code, str(busy.value)) == ("conflict", "workstream registry is busy")
        assert _rows(conn) == before


def test_with_no_database_an_open_refuses_as_before_and_makes_none(teams):
    alpha, _beta, conn = teams
    conn.close()
    db_file(alpha.root).unlink()
    with pytest.raises(ws.WorkstreamError) as refused:
        _open(alpha)
    assert refused.value.code == "unavailable"
    assert not db_file(alpha.root).exists()
