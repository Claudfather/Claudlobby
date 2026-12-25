"""Exercise the shared task ledger below execution admission, with an injected test transport.

These cases say nothing about a provider's authority or readiness. They check
that CLI choices load correctly, assignments overlap and supplied routes hold
through the task loop without another transport attempt on exact replay.
"""
import hashlib
from dataclasses import replace
from uuid import uuid4

import pytest
import yaml

from claudlobby import assignment_delivery, message_operations, task_operations as tasks
from claudlobby.commands.task_write import _report_envelope
from claudlobby.config import load_fleet
from claudlobby.message_payload import MessageBody
from claudlobby.message_transport import TransportOutcome
from claudlobby.report_payload import ReportPayload
from claudlobby.request_receipts import locked_request
from claudlobby.task_queries import show_assignment
from tests.test_message_operations import estate as estate


@pytest.fixture
def fixture_receiver():
    """Return a synthetic submission. Private probes override this fixture to inspect the exact input."""
    def submit(cli, name, message_id, body):
        assert f"Message: {message_id}\n" in body
        assert f"To: bot:example/{name}\n" in body
        wire = body.encode()
        return TransportOutcome("submitted", "sha256:" + hashlib.sha256(wire).hexdigest(), len(wire), 0)
    return submit


@pytest.mark.parametrize("manager,workers", [
    ("claude", {"worker": "claude"}),
    ("claude", {"worker": "codex"}),
    ("codex", {"worker": "claude"}),
    ("codex", {"worker": "codex"}),
    ("codex", {"worker": "claude", "caller": "codex"}),
], ids=["claude-only", "codex-worker", "codex-manager", "codex-only", "codex-manager-mixed-workers"])
def test_assignment_and_linked_report(estate, fixture_receiver, manager, workers):
    route, package, conn = estate
    bots = {"manager": {"expertise": ["canary"], "manages": list(workers)}}
    for name, cli in workers.items():
        bots[name] = {"expertise": ["canary"], "reports_to": "manager"}
        if cli != manager:
            bots[name]["agent_cli"] = cli
    spec = {"name": "example", "manager": "manager", "bots": bots}
    if manager != "claude":
        spec["defaults"] = {"agent_cli": manager}
    manifest = route.selected.paths.root / "fleet.yaml"
    manifest.write_text(yaml.safe_dump({"fleet": spec}))
    fleet, _ = load_fleet(manifest)
    selected = replace(route.selected, bot_id=None, fleet=fleet)
    actors = {"manager": route.manager, "worker": route.peer, "caller": route.caller}
    ctx = tasks.TaskOperationContext(selected, route.host_uid, route.selected_fleet_uid,
                                     route.manager, {name: actors[name] for name in bots})
    sent = []

    def transport(package, destination, *, message_id, body, **_):
        name = destination.session
        cli = fleet.bots[name].agent_cli
        sent.append((cli, destination, message_id))
        return fixture_receiver(cli, name, message_id, body)

    active = []
    expected = []
    routes = {}
    for name, cli in workers.items():
        peer = actors[name]
        outgoing = replace(route, selected=selected, peer_context=selected,
                           origin=replace(selected, bot_id="manager"), caller=ctx.caller, peer=peer,
                           peer_destination=replace(route.peer_destination, session=name, socket="socket-" + name))
        task = tasks.admit(ctx, str(uuid4()), title="Fixture for " + name)
        aid = tasks.assign(ctx, str(uuid4()), task.task_id, bot_id=name).assignment_id
        delivery = (ctx, outgoing, package, str(uuid4()), aid, MessageBody("Observe fixture " + name))
        first = assignment_delivery.deliver(*delivery, transport=transport)
        assert first.transmission_recording == "committed" and first.delivery == "submitted"
        expected.append((cli, outgoing.peer_destination, first.message_id))
        routes[first.message_id] = (ctx.caller.uid, peer.uid, task.task_id, aid)
        worker = replace(ctx, caller=peer)
        accepted = tasks.accept(worker, str(uuid4()), aid)
        active.append((worker, outgoing, delivery, accepted))

    assert sent == expected
    for worker, _, _, accepted in active:
        view = show_assignment(conn, accepted.assignment_id, fleet_uid=ctx.fleet_uid)
        assert view.task.state == "active" and view.assignment.assignee_uid == worker.caller.uid
    for worker, outgoing, delivery, accepted in reversed(active):
        assert tasks.accept(worker, accepted.request_id, accepted.assignment_id).replayed
        back = replace(outgoing, origin=replace(selected, bot_id=outgoing.peer_destination.session),
                       caller=worker.caller, peer=route.manager, peer_destination=route.manager_destination)
        request = str(uuid4())
        report = ReportPayload("completed", summary="Checked " + worker.caller.alias)
        completion = (worker, request, accepted.assignment_id, report)
        result = tasks.complete(*completion, route=back.receipt_binding())
        assert result.task_id == accepted.task_id and result.task.state == "completed"
        expected.append((manager, route.manager_destination, result.message_id))
        routes[result.message_id] = (worker.caller.uid, ctx.caller.uid, accepted.task_id, accepted.assignment_id)
        envelope = message_operations.RenderedNativeEnvelope(result.message_id, _report_envelope(result, back, report))
        with locked_request(ctx.root, ctx.fleet_uid, request) as store:
            for replay in (False, True):
                attempt = message_operations.send_committed_native_attempt(
                    back, package, store, store.load(), envelope, request_id=request, transport=transport)
                assert attempt.replayed is replay and attempt.transmission_recording == "committed"
                assert attempt.delivery == "submitted"
        assert tasks.complete(*completion, route=back.receipt_binding()).replayed
        assert assignment_delivery.deliver(*delivery, transport=transport).replayed
    assert sent == expected
    rows = conn.execute("SELECT msg_id, sender_uid, recipient_uid, work_item_id, assignment_id FROM communications")
    assert len(routes) == len(expected)
    assert {mid: tuple(link) for mid, *link in rows} == routes
