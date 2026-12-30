"""One owner connection replaces another in a single write. Synthetic identities and statements only."""
from dataclasses import replace
from functools import partial
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from claudlobby.plane.ids import ensure_host_uid
from claudlobby.plane.owner_access import (ACTION_DENIALS, ACTION_TABLES, AccessDenied, AccessUnavailable, OwnerAccess,
                                           OwnerGrant, PrincipalRef)
from claudlobby.plane.owner_connected import OwnerConnected
from claudlobby.plane.owner_consent import WorkspaceConsentChanged, preview_workspace_binding
from claudlobby.plane.owner_replacement import OPEN_SECONDS, Connection
from claudlobby.plane.owner_setup import setup_still_stands
from claudlobby.plane.team_start import _PLANS
from tests.connected_session import ISSUER, NEXT_OWNER, ORIGIN, OWNER, ask, code_of, issue, open_for, pair
from tests.test_plane_owner_workspace import USER, WORKSPACE, local, proposed  # noqa: F401

NEW = {"subject": "00000000-0000-4000-8000-00000000000a", "workspace_id": "00000000-0000-4000-8000-00000000000b"}
FLEET = "fleet_" + "a" * 32
GRANTS = {"message": "allow_messages", "nudge": "allow_nudges", "feedback": "allow_feedback",
          "answer": "allow_answers", "permission": "allow_permissions", "mission": "allow_mission",
          "merge": "allow_checked_merges"}


def reads(access, reader):
    host_uid = access.replacement().connection().owner.host_uid
    try:
        return access.connected().authorize(reader.token, reader.principal, host_uid=host_uid,
                                            operational_origin=ORIGIN).owner
    except AccessDenied:
        return None


def rows(access, *tables):
    with sqlite3.connect(access.path) as conn:
        return {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in tables}


@pytest.fixture
def used(local):
    """A connection in use: a session, a right for each action in one team, and requests that still wait."""
    access, workspace, owner, clock = local
    binding = workspace.confirm(expected_proposal=proposed(local))
    access.connected().initialize(expected_owner=owner)
    reader = issue(access)
    for allow in GRANTS.values():
        getattr(access, allow)(expected_owner=owner, fleet_uid=FLEET, actor_uid="actor_" + "b" * 32,
                               actor_alias="human:first")
    access.connected().begin(OWNER)
    with access._connection(write=True) as conn:  # a team card nobody answered
        conn.execute(_PLANS)
        conn.execute("INSERT INTO team_plans VALUES('plan',0,1e12,'{}')")
    return SimpleNamespace(access=access, workspace=workspace, owner=owner, clock=clock, binding=binding, reader=reader)


def test_another_person_takes_over_and_nothing_of_the_first_one_is_left(used):
    access, workspace = used.access, used.workspace
    now_open = open_for(access, NEXT_OWNER)
    assert now_open.previous == Connection(used.owner, used.binding)
    assert now_open.owner == OwnerGrant(used.owner.host_uid, NEXT_OWNER, used.owner.revision + 1, False)
    proposal = ask(access, NEXT_OWNER, **NEW)
    assert (proposal.previous_state, proposal.previous_binding) == ("active", used.binding)
    # Until the yes, the first person's connection works and the next one's reads nothing.
    assert reads(access, used.reader) == used.owner
    assert access.connected().authorize_action("message", used.reader.token, OWNER, host_uid=used.owner.host_uid,
                                               fleet_uid=FLEET, operational_origin=ORIGIN)
    with pytest.raises(AccessDenied, match="owner_not_paired"):
        access.connected().begin(NEXT_OWNER)
    assert access.current_grant() == used.owner and workspace.status() == ("active", used.binding)

    started = access.replacement().replace(now_open, expected_proposal=workspace.inspect_code(code_of(proposal)))

    assert started.owner == replace(now_open.owner, active=True) == access.current_grant()
    assert workspace.status() == ("active", started.binding) and started == access.replacement().connection()
    assert (started.binding.subject, started.binding.workspace_id) == tuple(NEW.values())
    assert started.binding.revision == used.binding.revision + 1 and started.binding.generation != used.binding.generation
    assert reads(access, used.reader) is None
    for refused in (access.connected().begin, workspace.active_binding, workspace.admit_asker):
        with pytest.raises(AccessDenied, match="owner_not_paired"):
            refused(OWNER)
    fresh = issue(access, NEXT_OWNER)
    assert reads(access, fresh) == started.owner
    for kind, code in ACTION_DENIALS.items():
        with pytest.raises(AccessDenied, match=code):
            access.connected().authorize_action(kind, fresh.token, NEXT_OWNER, host_uid=used.owner.host_uid,
                                                fleet_uid=FLEET, operational_origin=ORIGIN)
    assert set(rows(access, *ACTION_TABLES, "challenges", "workspace_challenges", "connected_challenges", "sessions",
                    "team_plans", "connection_replacement").values()) == {0}
    assert rows(access, "connected_sessions", "grants", "workspace_bindings") == {
        "connected_sessions": 1, "grants": 2, "workspace_bindings": 2}, "only the new session, and the history of both"


def test_an_approval_given_under_the_old_link_stops_standing(used):
    pinned = SimpleNamespace(binding_snapshot=OwnerConnected._snapshot(used.binding))
    def stands():
        with used.access._connection() as conn:
            return setup_still_stands(used.access, conn, 1, pinned)
    assert stands() is None
    now_open = open_for(used.access, OWNER)
    assert stands() is None
    used.access.replacement().replace(now_open, expected_proposal=ask(used.access, OWNER))
    assert stands() == "stale_binding"


def test_the_same_person_moves_to_another_workspace_and_says_again_who_may_be_messaged(used):
    access = used.access
    mine = {"issuer": ISSUER, "operational_origin": ORIGIN, "subject": USER, "workspace_id": WORKSPACE}
    theirs = {**mine, **NEW}
    now_open = open_for(access, OWNER)
    assert used.workspace.link_state(OWNER, **mine)[0] == used.workspace.link_state(OWNER, **theirs)[0] == "not_linked"
    started = access.replacement().replace(now_open, expected_proposal=ask(access, OWNER, **NEW))
    assert used.workspace.link_state(OWNER, **mine)[0] == "other_link"
    assert used.workspace.link_state(OWNER, **theirs)[0] == "linked"
    assert reads(access, used.reader) is None
    assert started.owner.principal == OWNER and started.owner.revision == used.owner.revision + 1
    status = access.local_action_status()
    assert status.message_grants == status.nudge_grants == status.permission_grants == ()


def test_a_computer_nobody_was_paired_with_is_prepared_and_connected(tmp_path):
    ensure_host_uid(tmp_path / "state")
    access = OwnerAccess.initialize(tmp_path)
    assert access.replacement().connection() == Connection(None, None)
    now_open = open_for(access, OWNER)
    assert access.connected().preparation_state() == "ready" and access.current_grant() is None
    started = access.replacement().replace(now_open, expected_proposal=ask(access, OWNER))
    assert (started.owner.revision, started.binding.revision) == (1, 1)
    assert reads(access, issue(access)) == started.owner


@pytest.mark.parametrize("why", ["closed", "ran out", "clock set back", "opened again", "pairing ended", "link ended"])
def test_without_a_yes_in_time_nothing_changes(used, why):
    access, store = used.access, used.access.replacement()
    now_open = open_for(access, NEXT_OWNER)
    proposal = ask(access, NEXT_OWNER)
    owner, binding = used.owner, used.binding
    if why == "closed":
        store.close(now_open)
        assert rows(access, "workspace_challenges", "connection_replacement") == {
            "workspace_challenges": 0, "connection_replacement": 0}
    elif why == "ran out":
        used.clock[0] += OPEN_SECONDS
        assert reads(access, used.reader) is None  # its own fifteen minutes
    elif why == "clock set back":
        used.clock[0] -= 1
    elif why == "opened again":
        again = open_for(access, NEXT_OWNER)
        store.close(now_open)  # the first terminal gives up; the second one's stays open
        assert ask(access, NEXT_OWNER).owner == again.owner
    elif why == "pairing ended":
        owner = access.revoke_owner(expected_revision=owner.revision)
    else:
        binding = used.workspace.revoke(expected_binding=binding, expected_owner=owner)
    with pytest.raises(AccessDenied, match="workspace_replacement_changed"):
        store.replace(now_open, expected_proposal=proposal)
    assert store.connection() == Connection(owner, binding)
    if why != "opened again":
        with pytest.raises(AccessDenied, match="owner_not_paired"):
            used.workspace.admit_asker(NEXT_OWNER)
    if why in ("closed", "opened again"):
        assert reads(access, used.reader) == owner


def test_only_the_next_owner_may_ask_while_one_is_open(used):
    access, workspace = used.access, used.workspace
    now_open = open_for(access, NEXT_OWNER)
    for refused in (lambda: workspace.begin(OWNER, issuer=ISSUER, operational_origin=ORIGIN),
                    lambda: workspace.admit_asker(OWNER),
                    lambda: workspace.link_state(OWNER, issuer=ISSUER, operational_origin=ORIGIN, subject=USER,
                                                 workspace_id=WORKSPACE),
                    lambda: workspace.admit_asker(PrincipalRef(OWNER.namespace, "1003")),
                    lambda: workspace.begin(NEXT_OWNER, issuer="https://wrong.example.test", operational_origin=ORIGIN),
                    lambda: workspace.begin(NEXT_OWNER, issuer=ISSUER, operational_origin="https://wrong.example.test")):
        with pytest.raises(AccessDenied, match="workspace_replacement_open"):
            refused()
    access.replacement().close(now_open)
    with pytest.raises(AccessDenied, match="owner_not_paired"):
        workspace.admit_asker(NEXT_OWNER)
    workspace.admit_asker(OWNER)


@pytest.mark.parametrize("before", ["never paired", "pairing ended"])
def test_pairing_the_ordinary_way_ends_a_replacement_and_its_request(tmp_path, before):
    """Both would give the next owner the same revision, so the request must not pass for an ordinary one."""
    ensure_host_uid(tmp_path / "state")
    access = OwnerAccess.initialize(tmp_path)
    if before == "pairing ended":
        access.revoke_owner(expected_revision=pair(access).revision)
    now_open = open_for(access, OWNER)
    proposal = ask(access, OWNER)
    paired = access.confirm_pairing(access.begin_pairing(OWNER).token, expected_principal=OWNER)
    assert paired.revision == now_open.owner.revision
    for refused in (access.workspace().confirm, partial(access.replacement().replace, now_open)):
        with pytest.raises(AccessDenied, match="workspace_request_expired|workspace_replacement_changed"):
            refused(expected_proposal=proposal)
    assert access.replacement().connection() == Connection(paired, None)


def test_one_that_ran_out_leaves_the_next_ordinary_link_alone(local):
    access, workspace, owner, clock = local
    now_open = open_for(access, NEXT_OWNER)
    clock[0] += OPEN_SECONDS
    asked = ask(access, OWNER)
    clock[0] -= 1  # the clock is set back a little: it stays closed
    with pytest.raises(AccessDenied, match="owner_not_paired"):
        workspace.admit_asker(NEXT_OWNER)
    clock[0] += 1
    access.replacement().close(now_open)
    assert workspace.confirm(expected_proposal=asked).owner == owner


def test_the_ordinary_yes_never_replaces_a_connection(used):
    """`host owner confirm-workspace` tells a person about one more link, not that another one ends."""
    access, workspace = used.access, used.workspace
    open_for(access, NEXT_OWNER)
    proposal = ask(access, NEXT_OWNER)
    with pytest.raises(AccessDenied, match="workspace_replacement_open"):
        workspace.confirm(expected_proposal=proposal)
    with pytest.raises(WorkspaceConsentChanged):
        preview_workspace_binding(access, code_of(proposal), by_link_code=True, expected_owner=used.owner,
                                  expected_binding=workspace.status())
    assert access.replacement().connection() == Connection(used.owner, used.binding)


def test_a_request_from_before_never_gets_the_yes(local):
    """A person who is asked to type a code must see one that was made for this replacement."""
    access, workspace, owner, _ = local
    before = proposed(local)
    now_open = open_for(access, OWNER)
    with pytest.raises(AccessDenied, match="workspace_request_expired"):
        workspace.inspect_code(code_of(before))
    with pytest.raises(AccessDenied, match="workspace_request_expired"):
        access.replacement().replace(now_open, expected_proposal=before)
    asked = ask(access, OWNER)
    with pytest.raises(AccessDenied, match="workspace_proposal_changed"):
        access.replacement().replace(now_open, expected_proposal=replace(asked, expires_at=asked.expires_at - 1))
    assert access.current_grant() == owner


def test_opening_needs_a_tailscale_person_a_real_address_and_what_was_shown(used):
    access, store = used.access, used.access.replacement()
    shown = store.connection()
    before = access.path.read_bytes()
    with pytest.raises(AccessDenied, match="workspace_native_owner_required"):
        open_for(access, PrincipalRef("other-verifier", "1002"))
    for name in ("issuer", "operational_origin"):
        with pytest.raises(AccessDenied, match="invalid_workspace_configuration"):
            open_for(access, NEXT_OWNER, **{name: "http://plain.example.test"})
    for wrong in (None, Connection(None, None), replace(shown, binding=None)):
        with pytest.raises(AccessDenied, match="connection_changed"):
            open_for(access, NEXT_OWNER, expected=wrong)
    assert access.path.read_bytes() == before


def test_ending_a_connection_starts_nothing_and_keeps_its_history(used):
    access, store = used.access, used.access.replacement()
    shown = store.connection()
    now_open = open_for(access, NEXT_OWNER)
    proposal = ask(access, NEXT_OWNER)
    ended = store.end(expected=shown)
    assert ended.owner == replace(used.owner, revision=used.owner.revision + 1, active=False)
    assert not ended.binding.active and ended.binding.revision == used.binding.revision + 1
    assert reads(access, used.reader) is None
    with pytest.raises(AccessDenied, match="workspace_replacement_changed"):
        store.replace(now_open, expected_proposal=proposal)
    for person in (OWNER, NEXT_OWNER):
        with pytest.raises(AccessDenied, match="owner_not_paired"):
            used.workspace.admit_asker(person)
    assert set(rows(access, *ACTION_TABLES, "workspace_challenges", "connected_challenges", "connected_sessions",
                    "team_plans", "connection_replacement").values()) == {0}
    assert rows(access, "grants", "workspace_bindings") == {"grants": 2, "workspace_bindings": 2}
    with pytest.raises(AccessDenied, match="connection_changed"):
        store.end(expected=shown)
    assert store.end(expected=ended) == ended, "again: there is nothing left to end"
    again = open_for(access, NEXT_OWNER)
    assert store.replace(again, expected_proposal=ask(access, NEXT_OWNER)).owner.revision == used.owner.revision + 2


@pytest.mark.parametrize("what", ["replace", "end"])
@pytest.mark.parametrize("fails", ["grants", "workspace_bindings"])
def test_a_write_that_fails_halfway_leaves_the_old_connection_whole(used, what, fails):
    access, store = used.access, used.access.replacement()
    now_open = open_for(access, NEXT_OWNER)
    proposal = ask(access, NEXT_OWNER)
    with sqlite3.connect(access.path) as conn:
        conn.execute(f"CREATE TRIGGER fails BEFORE INSERT ON {fails} BEGIN SELECT RAISE(ABORT,'fixture'); END")
    with pytest.raises(AccessUnavailable):
        store.replace(now_open, expected_proposal=proposal) if what == "replace" else store.end(expected=now_open.previous)
    assert store.connection() == Connection(used.owner, used.binding)
    assert reads(access, used.reader) == used.owner
    assert set(rows(access, *ACTION_TABLES, "team_plans").values()) == {1}


def test_a_write_also_syncs_its_folder_before_it_is_reported(used):
    with used.access._connection(write=True) as conn:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 3  # EXTRA


# Stops the write dead at its nth statement, in a process of its own, for every n. SQLite gets a cache of
# one page, so it puts changed pages into the file long before the commit, as a kill during the commit finds them.
_STOPPED = """
from contextlib import contextmanager
import json, os, shutil, sys
from pathlib import Path
from claudlobby.plane.owner_access import AccessDenied, AccessUnavailable, OwnerAccess, PrincipalRef
from tests.connected_session import NEXT_OWNER, ORIGIN, OWNER

base, now, token, digest, what = Path(sys.argv[1]), float(sys.argv[2]), *sys.argv[3:]

def write(root, stop):
    access = OwnerAccess(root, clock=lambda: now)
    store, plain = access.replacement(), access._connection
    with plain() as conn:
        from claudlobby.plane.owner_replacement import open_replacement
        opened = open_replacement(access, conn)
        proposal = access.workspace()._proposal(conn, digest)
    @contextmanager
    def stopping(*, write=False):
        with plain(write=write) as conn:
            conn.execute("PRAGMA cache_size=1")
            left = [stop]
            def statement(_):
                left[0] -= 1
                if not left[0]:
                    os._exit(9)
            conn.set_trace_callback(statement)
            yield conn
    access._connection = stopping
    store.replace(opened, expected_proposal=proposal) if what == "replace" else store.end(expected=opened.previous)

def state(root):
    access = OwnerAccess(root, clock=lambda: now)
    def works(check):
        try:
            check()
            return True
        except AccessDenied:
            return False
        except AccessUnavailable as exc:
            return repr(exc.__cause__)
    host = access.root.joinpath("state/host-uid").read_text().strip()
    return {"old": works(lambda: access.connected().authorize(token, OWNER, host_uid=host, operational_origin=ORIGIN)),
            "new": works(lambda: access.workspace().active_binding(NEXT_OWNER))}

found, stop, status = [], 0, 9
while status == 9:
    stop += 1
    root = base.parent / f"{base.name}-{stop}"
    shutil.copytree(base, root)
    child = os.fork()
    if not child:
        write(root, stop)
        os._exit(0)
    status = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    journal = root / "state/plane/owner-access.db-journal"
    halfway = journal.exists() and journal.stat().st_size > 0
    found.append({"stopped": status == 9, "halfway": halfway, **state(root)})
print(json.dumps(found))
"""


def test_the_service_s_storage_is_made_without_letting_anybody_ask(tmp_path):
    ensure_host_uid(tmp_path / "state")
    access = OwnerAccess.initialize(tmp_path)
    empty = access.replacement().connection()
    access.replacement().prepare(expected=empty)
    access.replacement().prepare(expected=empty)  # a second time finds it there
    assert access.workspace().status() and access.replacement().connection() == empty
    with pytest.raises(AccessDenied):
        ask(access, OWNER, **NEW)


def test_making_the_storage_keeps_a_connection_and_refuses_a_changed_one(used):
    store, before = used.access.replacement(), used.access.replacement().connection()
    store.prepare(expected=before)
    assert store.connection() == before and reads(used.access, used.reader) == used.owner
    with pytest.raises(AccessDenied, match="connection_changed"):
        store.prepare(expected=replace(before, binding=None))

@pytest.mark.parametrize("what,afterwards", [("replace", (False, True)), ("end", (False, False))])
def test_a_kill_at_any_moment_leaves_the_old_connection_or_the_new_one(used, tmp_path_factory, what, afterwards):
    access = used.access
    open_for(access, NEXT_OWNER)
    proposal = ask(access, NEXT_OWNER)
    base = tmp_path_factory.mktemp("stopped") / "root"
    shutil.copytree(access.root, base)
    ran = subprocess.run([sys.executable, "-c", _STOPPED, str(base), str(used.clock[0]), used.reader.token,
                          proposal.digest, what], capture_output=True, text=True, timeout=120,
                         cwd=Path(__file__).parents[1], env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])})
    assert ran.returncode == 0, ran.stderr
    found = json.loads(ran.stdout)
    assert len(found) > 1 and any(one["halfway"] for one in found), "it was stopped with the file half written"
    assert [(one["old"], one["new"]) for one in found if one["stopped"]] == [(True, False)] * (len(found) - 1)
    assert not found[-1]["stopped"] and (found[-1]["old"], found[-1]["new"]) == afterwards
