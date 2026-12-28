"""Internal gateway against real committed Git/Plane owners.

Only the native receiver is synthetic. No browser/Tailscale authentication or
real bot delivery is claimed. Its explicit received event is test data, not a
capture of an external hook. The canonical ingest and receipt join are real.
"""

from dataclasses import replace
from datetime import datetime, timezone
import fcntl
import hashlib
import sqlite3
from uuid import uuid4

import pytest

from claudlobby import application_messages, message_operations, operation_context
from claudlobby.activation_state import ActivationError
from claudlobby.caller_markers import ANY_FLEET_SETTING
from claudlobby.command_result import CommandFailure
from claudlobby.message_payload import MessagePayloadError
from claudlobby.message_transport import TransportOutcome
from claudlobby.plane.db import db_file
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.owner_access import AccessDenied, OwnerAccess, PrincipalRef, VerifiedReader
from claudlobby.plane.owner_messages import OwnerMessages
from claudlobby.request_queries import RequestNotFoundError
from claudlobby.request_receipts import ReceiptConflict, RequestStore
from claudlobby.recording_alerts import ChannelOutcome, RecordingAlertOutcome
from tests.connected_session import NEXT_OWNER, ask, connect, open_for, pair
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_task_read_cli import active  # noqa: F401
from tests.test_message_write_cli import _human
from tests.settle_clock import moving_catalog_gate


@pytest.fixture
def gateway(active, monkeypatch):  # noqa: F811
    root, host = active
    _human(monkeypatch, host.installation)
    monkeypatch.delenv("CLAUDLOBBY_INSTALLATION", raising=False)
    package = host.package
    ctx = operation_context.resolve_task_mutation_context(
        root=root, fleet="example", operator_alias="human:paired-owner", package=package)
    access = OwnerAccess.initialize(root)
    owner = pair(access)
    _, reader, authorization = connect(access, owner)
    adapter = OwnerMessages(root, package=package, authorization=authorization)
    options = dict(fleet="example", fleet_uid=ctx.fleet_uid,
                   recipient_uid=ctx.bots["worker"].uid, request_id=str(uuid4()))
    options["expected_grant"] = access.allow_messages(
        expected_owner=owner, fleet_uid=ctx.fleet_uid,
        actor_uid=ctx.caller.uid, actor_alias=ctx.caller.alias)
    # A future regression to OS attribution must fail before a send.
    monkeypatch.setattr(operation_context, "_local_operator_alias",
                        lambda: pytest.fail("gateway must not use the server OS account"))
    monkeypatch.setattr(message_operations, "read_recipient_box", lambda *a, **k: None)
    return adapter, reader, owner, ctx, options


def native_receiver(monkeypatch, *, received=True, altered=False, allow_degraded=False):
    calls = []
    original = message_operations.send_message

    def transport(package, destination, *, message_id, body, repeatable=False):
        calls.append((message_id, body))
        wire = body.encode("utf-8")
        digest = "sha256:" + hashlib.sha256(wire).hexdigest()
        if received:
            emit_batch(destination.root, [{
                "event_type": "transmission", "emitter": "synthetic-owner-receiver",
                "event_id": "ev_" + uuid4().hex,
                "occurred_at": datetime.now(timezone.utc).isoformat(),
                "fleet": destination.fleet,
                "payload": {"msg_id": message_id, "attempt_no": 1, "carrier": "tmux",
                            "destination": f"bot:{destination.fleet}/{destination.session}",
                            "state": "received", "received_bytes": len(wire),
                            "received_sha256": "sha256:" + "0" * 64 if altered else digest},
            }])
        return TransportOutcome("submitted", digest, len(wire), 0)

    def notify(*a, **k):
        assert allow_degraded, "unexpected recording alert"
        return RecordingAlertOutcome(ChannelOutcome("unconfigured", True),
                                     ChannelOutcome("unconfigured", True))

    def send(*a, **k):
        return original(*a, **k, transport=transport,
                        notify=notify, clear=lambda *a, **k: None)

    if not received:
        monkeypatch.setattr(application_messages, "_RECEIPT_WAIT_S", 0)  # none will come
    monkeypatch.setattr(message_operations, "send_message", send)
    return calls


def test_send_records_paired_actor_and_proves_receipt_then_recovers_without_resend(gateway, monkeypatch):
    adapter, reader, _, ctx, options = gateway
    calls = native_receiver(monkeypatch)
    output = adapter.send(reader, **options, text="Review the example draft")
    assert output.data["sender"] == {"uid": ctx.caller.uid, "alias": "human:paired-owner"}
    assert output.data["transport"] == "submitted" and output.data["delivery"] == "received"
    assert output.data["integrity_verdict"] == "delivered"
    # Discard the response, recreate the adapter as after a server restart.
    recovered = OwnerMessages(adapter.root, package=adapter.package,
                              authorization=adapter.access).inspect(reader, **options)
    assert recovered.request.message_id == output.data["message_id"]
    assert recovered.request.caller_uid == ctx.caller.uid
    assert recovered.receiver.integrity_verdict == "delivered"
    assert len(calls) == 1
    replay = adapter.send(reader, **options, text="Review the example draft")
    assert replay.data["replayed"] and len(calls) == 1
    with pytest.raises(ReceiptConflict):
        adapter.send(reader, **options, text="A different instruction")
    assert len(calls) == 1
    with sqlite3.connect(db_file(adapter.root)) as conn:
        assert conn.execute("SELECT sender_uid, sender_alias FROM communications").fetchall() == [
            (ctx.caller.uid, "human:paired-owner")]
    assert b"Review the example draft" not in adapter.access.access.path.read_bytes()
    stored = adapter.root / "state/requests" / ctx.fleet_uid / (options["request_id"] + ".json")
    assert b"Review the example draft" not in stored.read_bytes()


@pytest.mark.parametrize("received,altered,code", [
    (False, False, "delivery_unknown"), (True, True, "delivery_failed"),
])
def test_submission_is_not_receiver_delivery(gateway, monkeypatch, received, altered, code):
    adapter, reader, _, _, options = gateway
    calls = native_receiver(monkeypatch, received=received, altered=altered)
    with pytest.raises(CommandFailure) as error:
        adapter.send(reader, **options, text="Check this synthetic work")
    assert error.value.error.code == code
    assert error.value.data["delivery"] != "received" and len(calls) == 1
    observed = adapter.inspect(reader, **options)
    assert observed.receiver.integrity_verdict != "delivered" and len(calls) == 1


@pytest.mark.parametrize("failure", ["ungranted", "expired", "wrong_principal", "wrong_fleet",
    "wrong_recipient", "actor_rebound", "revoked", "new_host", "unknown_fleet"])
def test_invalid_authority_or_binding_has_no_effect(gateway, monkeypatch, failure):
    adapter, reader, owner, ctx, options = gateway
    calls = native_receiver(monkeypatch)
    if failure == "ungranted":
        adapter.access.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    elif failure == "expired":
        adapter.access.access._clock = lambda: 9_000_000_000.0
    elif failure == "wrong_principal":
        reader = VerifiedReader(PrincipalRef("synthetic-verifier", "other-owner"), reader.token)
    elif failure == "wrong_fleet":
        options["fleet_uid"] = "fleet_" + "f" * 32
    elif failure == "wrong_recipient":
        options["recipient_uid"] = "actor_" + "f" * 32
    elif failure == "actor_rebound":
        adapter.access.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
        adapter.access.access.allow_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid,
                                      actor_uid="actor_" + "f" * 32, actor_alias=ctx.caller.alias)
    elif failure == "revoked":
        adapter.access.access.revoke_owner(expected_revision=owner.revision)
    elif failure == "new_host":
        (adapter.root / "state/host-uid").write_text("host_" + "f" * 32 + "\n")
    elif failure == "unknown_fleet":
        options["fleet"] = ""
    with pytest.raises(AccessDenied):
        adapter.send(reader, **options, text="Must not send")
    assert calls == []
    assert not list((adapter.root / "state/requests").glob("*/*.json"))


@pytest.mark.parametrize("carrier", (*ANY_FLEET_SETTING, "CLAUDLOBBY_ROOT", "CLAUDLOBBY_RELEASE_ID"))
def test_generated_environment_never_overrides_owner(gateway, monkeypatch, carrier):
    adapter, reader, _, _, options = gateway
    calls = native_receiver(monkeypatch)
    monkeypatch.setenv(carrier, "")
    with pytest.raises(AccessDenied, match="generated_context_refused"):
        adapter.send(reader, **options, text="Must not send")
    assert calls == []


@pytest.mark.parametrize("what,refusal", [("grant", "messages_not_allowed"), ("connection", "owner_not_paired")])
def test_revocation_during_route_lookup_refuses_dispatch(gateway, monkeypatch, what, refusal):
    from claudlobby.plane import owner_messages
    adapter, reader, owner, ctx, options = gateway
    original = owner_messages.resolve_message_route
    access = adapter.access.access
    if what == "connection":
        opened, asked = open_for(access, NEXT_OWNER), ask(access, NEXT_OWNER)

    def resolve(*a, **k):
        route = original(*a, **k)
        if what == "grant":
            access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
        else:
            access.replacement().replace(opened, expected_proposal=asked)
        return route

    monkeypatch.setattr(owner_messages, "resolve_message_route", resolve)
    calls = native_receiver(monkeypatch)
    with pytest.raises(AccessDenied, match=refusal):
        adapter.send(reader, **options, text="Must not send")
    assert calls == []


def test_request_read_requires_original_parties_and_current_grant(gateway, monkeypatch):
    adapter, reader, owner, ctx, options = gateway
    calls = native_receiver(monkeypatch)
    adapter.send(reader, **options, text="Synthetic body")
    with pytest.raises(AccessDenied, match="request_scope_mismatch"):
        adapter.inspect(reader, **{**options, "recipient_uid": ctx.bots["manager"].uid})
    adapter.access.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    with pytest.raises(AccessDenied, match="messages_not_allowed"):
        adapter.inspect(reader, **options)
    assert len(calls) == 1


def test_rebound_human_cannot_read_previous_actors_request(gateway, monkeypatch):
    adapter, reader, owner, ctx, options = gateway
    calls = native_receiver(monkeypatch)
    adapter.send(reader, **options, text="Original owner's work")
    other = operation_context.resolve_task_mutation_context(root=adapter.root, fleet="example",
                operator_alias="human:other-actor", package=adapter.package)
    adapter.access.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
    options["expected_grant"] = adapter.access.access.allow_messages(
        expected_owner=owner, fleet_uid=ctx.fleet_uid,
        actor_uid=other.caller.uid, actor_alias=other.caller.alias)
    with pytest.raises(AccessDenied, match="request_scope_mismatch"):
        adapter.inspect(reader, **options)
    assert len(calls) == 1


@pytest.mark.parametrize("boundary", ["before_bind", "route", "inspect", "send_return"])
@pytest.mark.parametrize("same_actor", [False, True])
def test_expected_grant_cannot_change_during_owner_operation(gateway, monkeypatch, boundary, same_actor):
    from claudlobby.plane import owner_messages
    adapter, reader, owner, ctx, options = gateway
    calls = native_receiver(monkeypatch)
    other = operation_context.resolve_task_mutation_context(
        root=adapter.root, fleet="example", operator_alias="human:replacement", package=adapter.package)

    def regrant():
        adapter.access.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
        adapter.access.access.allow_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid,
                                      actor_uid=ctx.caller.uid if same_actor else other.caller.uid,
                                      actor_alias=ctx.caller.alias if same_actor else other.caller.alias)

    if boundary == "inspect":
        adapter.send(reader, **options, text="Original message")
        from claudlobby import message_observation
        original = message_observation.receipt

        def read(*a, **k):
            result = original(*a, **k)
            regrant()
            return result

        monkeypatch.setattr(message_observation, "receipt", read)
    elif boundary == "before_bind":
        original = adapter._bind

        def bind(*a, **k):
            regrant()
            return original(*a, **k)

        monkeypatch.setattr(adapter, "_bind", bind)
    else:
        name = "resolve_message_route" if boundary == "route" else "deliver_bound_message"
        original = getattr(owner_messages, name)

        def resolve_or_send(*a, **k):
            result = original(*a, **k)
            regrant()
            return result

        monkeypatch.setattr(owner_messages, name, resolve_or_send)
    with pytest.raises(AccessDenied, match="message_binding_changed"):
        if boundary == "inspect":
            adapter.inspect(reader, **options)
        else:
            adapter.send(reader, **options, text="Original message")
    assert len(calls) == (1 if boundary in {"inspect", "send_return"} else 0)
    if not calls:
        assert not list((adapter.root / "state/requests").glob("*/*.json"))


@pytest.mark.parametrize("code", ["recording_degraded", "delivery_failed", "delivery_unknown"])
@pytest.mark.parametrize("change", ["unchanged", "revoke", "expire", "reallow"])
def test_failure_outcome_is_withheld_when_authority_changes(gateway, monkeypatch, code, change):
    from claudlobby.plane import owner_messages
    adapter, reader, owner, ctx, options = gateway
    outcome = CommandFailure(code, "Synthetic retained outcome", data={"message_id": "sensitive-outcome"})

    def deliver(*a, **k):
        if change in {"revoke", "reallow"}:
            adapter.access.access.revoke_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid)
            if change == "reallow":
                adapter.access.access.allow_messages(expected_owner=owner, fleet_uid=ctx.fleet_uid,
                                              actor_uid=ctx.caller.uid, actor_alias=ctx.caller.alias)
        elif change == "expire":
            adapter.access.access._clock = lambda: 10**12
        raise outcome

    monkeypatch.setattr(owner_messages, "deliver_bound_message", deliver)
    with pytest.raises(CommandFailure if change == "unchanged" else AccessDenied) as error:
        adapter.send(reader, **options, text="Synthetic message")
    if change == "unchanged":
        assert error.value is outcome
    else:
        assert not hasattr(error.value, "data")


def test_owner_replay_never_repeats_held_enter_repair(gateway, monkeypatch):
    from claudlobby import message_queries
    from claudlobby.message_queries import MessageIdentity, ReceiptObservation
    adapter, reader, _, ctx, options = gateway
    calls = native_receiver(monkeypatch, received=False)
    repairs = []

    def receipt(_ctx, message_id, **kwargs):
        return ReceiptObservation(message_id=message_id, root=str(adapter.root),
            sender=MessageIdentity(ctx.caller.uid, ctx.caller.alias, ctx.caller_fleet_uid),
            destination=MessageIdentity(ctx.bots["worker"].uid, ctx.bots["worker"].alias, ctx.fleet_uid),
            receipt_observation="missing", integrity_verdict="unknown", exit_code=5,
            code="delivery_unknown", reason="Synthetic held input")

    def repair(*a, first, **k):
        repairs.append(a[2])
        return None, first

    monkeypatch.setattr(message_queries, "receipt", receipt)
    monkeypatch.setattr(message_operations, "repair_held_delivery", repair)
    for _ in range(2):
        with pytest.raises(CommandFailure) as error:
            adapter.send(reader, **options, text="Held input")
        assert error.value.error.code == "delivery_unknown"
    assert len(calls) == 1
    assert len(repairs) == 1, "a strict replay must not enter the native Enter-repair owner"


@pytest.mark.parametrize("operation", ["send", "inspect"])
def test_owner_operation_requires_exact_expected_grant(gateway, monkeypatch, operation):
    adapter, reader, _, _, options = gateway
    calls = native_receiver(monkeypatch)
    options["expected_grant"] = replace(options["expected_grant"],
        owner=replace(options["expected_grant"].owner, revision=999))
    with pytest.raises(AccessDenied, match="message_binding_changed"):
        getattr(adapter, operation)(reader, **options, **({"text": "Must not send"} if operation == "send" else {}))
    assert calls == []


@pytest.mark.parametrize("failure", ["lock", "prepare", "reserve"])
def test_owner_send_requires_durable_preparation_and_reservation(gateway, monkeypatch, failure):
    adapter, reader, _, _, options = gateway
    calls = native_receiver(monkeypatch)

    def unavailable(*a, **k):
        raise OSError("synthetic request persistence failure")

    if failure == "lock":
        monkeypatch.setattr(message_operations, "locked_request", unavailable)
    else:
        monkeypatch.setattr(RequestStore, "prepare" if failure == "prepare" else "begin_native_attempt", unavailable)
    with pytest.raises(ReceiptConflict, match="durable"):
        adapter.send(reader, **options, text="Must not send without retained reservation")
    assert calls == []


def test_owner_outcome_persistence_failure_stays_unknown_and_never_resends(gateway, monkeypatch):
    adapter, reader, _, _, options = gateway
    calls = native_receiver(monkeypatch, received=False, allow_degraded=True)
    original = RequestStore._save

    def fail_observation(self, retained):
        if retained.message_attempts and retained.message_attempts[-1].observation is not None:
            raise OSError("synthetic outcome persistence failure")
        return original(self, retained)

    monkeypatch.setattr(RequestStore, "_save", fail_observation)
    with pytest.raises(CommandFailure) as failure:
        adapter.send(reader, **options, text="Retain the original UUID")
    assert failure.value.error.code == "recording_degraded"
    observed = adapter.inspect(reader, **options)
    assert observed.request.transmissions[0].transport is None
    assert observed.receiver.integrity_verdict in {"unknown", "unconfirmed"}
    with pytest.raises(CommandFailure) as replay:
        adapter.send(reader, **options, text="Retain the original UUID")
    assert replay.value.error.code == "delivery_unknown"
    assert len(calls) == 1


def test_runtime_exclusion_blocks_authorized_message(gateway, monkeypatch):
    adapter, reader, _, _, options = gateway
    calls = native_receiver(monkeypatch)
    with (adapter.root / "state/runtime-use.lock").open("a") as marker:
        fcntl.flock(marker, fcntl.LOCK_EX)
        with pytest.raises(ActivationError, match="runtime is in use"):
            adapter.send(reader, **options, text="Wait for update")
    assert calls == []


@pytest.mark.parametrize("given, look", [("gateway", False), ("native_owner_gateway", True)])
def test_a_send_runs_while_the_runtime_is_held(request, monkeypatch, given, look):
    """The send holds it by itself, and the service through the look as well."""
    from claudlobby.plane import owner_messages
    found = request.getfixturevalue(given)
    adapter, reader, _, _, options = found if given == "gateway" else found[0]
    native_receiver(monkeypatch)
    seen = []
    def held():
        with (adapter.root / "state/runtime-use.lock").open("a") as marker:
            try:
                fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False
    def noting(original):
        return lambda *a, **k: (seen.append(held()), original(*a, **k))[1]
    monkeypatch.setattr(owner_messages, "deliver_bound_message", noting(owner_messages.deliver_bound_message))
    monkeypatch.setattr(OwnerMessages, "_inspect", noting(OwnerMessages._inspect))
    adapter.send_and_inspect(reader, **options, text="Held while it is sent")
    assert seen == [True, look] and not held()


def test_unknown_request_is_not_permission_to_send(gateway, monkeypatch):
    adapter, reader, _, _, options = gateway
    calls = native_receiver(monkeypatch)
    with pytest.raises(RequestNotFoundError):
        adapter.inspect(reader, **options)
    assert calls == []


@pytest.mark.parametrize("crash", [True, False])
def test_missing_communication_keeps_prepared_or_transmitted_evidence(gateway, monkeypatch, crash):
    adapter, reader, _, _, options = gateway
    calls = native_receiver(monkeypatch, allow_degraded=True)
    original = message_operations.emit_batch

    def fail_recording(root, events, **kwargs):
        if events[0]["event_type"] == "communication":
            if crash:
                raise KeyboardInterrupt("synthetic crash after durable preparation")
            raise sqlite3.OperationalError("synthetic communication recording failure")
        return original(root, events, **kwargs)

    monkeypatch.setattr(message_operations, "emit_batch", fail_recording)
    with pytest.raises(KeyboardInterrupt if crash else CommandFailure):
        adapter.send(reader, **options, text="Retain evidence across recording failure")
    assert len(calls) == (0 if crash else 1)
    observed = adapter.inspect(reader, **options)
    assert observed.request.message_id is not None
    assert observed.request.transmissions
    assert observed.receiver.receipt_observation == "unavailable"
    assert observed.receiver.integrity_verdict == "unknown"
    if crash:
        assert observed.request.transmissions[0].transport is None
    else:
        assert observed.request.transmissions[0].transport.status == "submitted"
    assert len(calls) == (0 if crash else 1)


@pytest.mark.parametrize("text", ["", " ", "x" * 2001, None])
def test_invalid_message_never_sends(gateway, monkeypatch, text):
    adapter, reader, _, _, options = gateway
    calls = native_receiver(monkeypatch)
    with pytest.raises((ValueError, MessagePayloadError)):
        adapter.send(reader, **options, text=text)
    assert calls == []


@pytest.mark.parametrize("field", ["native", "artifact_id"])
def test_send_admits_the_pinned_package_before_transport(gateway, monkeypatch, field):
    adapter, reader, _, _, options = gateway
    calls = native_receiver(monkeypatch)
    changed = (adapter.package.native / "foreign") if field == "native" else "foreign-artifact"
    adapter.package = replace(adapter.package, **{field: changed})
    with pytest.raises(AccessDenied, match="generated_context_refused"):
        adapter.send(reader, **options, text="Must not use unadmitted scripts")
    assert calls == []
    assert not list((adapter.root / "state/requests").glob("*/*.json"))


@pytest.mark.parametrize("mismatch", ["missing_human", "wrong_actor", "generated_with_context"])
def test_shared_delivery_refuses_conflicting_caller_before_any_effect(gateway, monkeypatch, mismatch):
    from claudlobby.commands.message_write import deliver_bound_message
    from claudlobby.message_context import resolve_message_route
    from claudlobby.message_payload import MessageBody
    adapter, _, _, ctx, options = gateway
    route = resolve_message_route("worker", root=adapter.root, fleet="example",
                                  package=adapter.package, caller_context=ctx)
    caller = ctx
    if mismatch == "missing_human":
        caller = None
    elif mismatch == "wrong_actor":
        caller = replace(ctx, caller=ctx.bots["manager"])
    else:
        route = replace(route, origin=ctx.context)
    calls = native_receiver(monkeypatch)
    with pytest.raises(CommandFailure, match="caller context differs"):
        deliver_bound_message(route, body=MessageBody.from_input("Must not send"),
                              request_id=options["request_id"], caller_context=caller)
    assert calls == []
    assert not list((adapter.root / "state/requests").glob("*/*.json"))


@pytest.fixture
def native_owner_gateway(cold, monkeypatch, *, with_template=False):
    """Real committed units/admission, with synthetic native manager observations."""
    from copy import deepcopy
    from pathlib import Path
    import plistlib
    import shlex
    import subprocess
    from claudlobby import active_config, runtime_admission, supervision_inventory
    from claudlobby.config_units import current_git_declarations, template_units, unit_family
    from tests.test_supervision_inventory import Observations

    root, installation, _, host = cold
    snapshot = deepcopy(host.snapshot)
    env = {'CLAUDLOBBY_ROOT': str(root), 'CLAUDLOBBY_INSTALLATION': str(installation.directory),
           'CLAUDLOBBY_CLI': str(installation.cli), 'CLAUDLOBBY_NATIVE_DIR': str(installation.native),
           'CLAUDLOBBY_LIBRARY_DIR': str(installation.source / 'library')}
    stem = 'example-private-owner'
    socket_directory = root / 'private-owner'
    socket_directory.mkdir(mode=0o700)
    destination = root / 'runtime/_host/timers'
    destination.mkdir(parents=True, exist_ok=True)
    def family(label, environment, command, scope, fleet=None):
        output = destination if scope == 'host' else root / 'runtime/fleet/timers'
        output.mkdir(parents=True, exist_ok=True)
        argv = runtime_admission.wrap_unit_argv(environment, unit=label, phase='producers',
                                               mode='exec', argv=command)
        files = {label + '.plist': (plistlib.dumps({'Label': label, 'WorkingDirectory': str(root),
            'EnvironmentVariables': environment, 'ProgramArguments': list(argv)}), 0o644),
            label + '.service': ((f'[Service]\nWorkingDirectory={root}\n' +
                ''.join(runtime_admission.unit_systemd_environment(k, v) + '\n' for k, v in environment.items()) +
                f'ExecStart={runtime_admission.unit_systemd_command(argv)}\n'
                '[Install]\nWantedBy=default.target\n').encode(), 0o644)}
        rows = unit_family(files, destination=output, scope=scope, phase='producers', fleet=fleet)
        for name, (content, mode) in files.items():
            path = output / name
            path.write_bytes(content)
            path.chmod(mode)
        snapshot['units'].extend(rows)
        return rows
    family(stem, env, [str(installation.cli), '--root', str(root), 'host', 'owner', 'serve',
        '--origin', 'https://host.example.test', '--tailscale', '/example/tailscale',
        '--socket', str(socket_directory / 'owner.sock')], 'host')
    if with_template:
        fleet_env = {**env, 'FLEET_ROOT': str(root)}
        jobs = family('com.example.fixture-job', fleet_env,
            [str(installation.native / 'data-sweep.sh')], 'fleet', 'example')
        name = 'com.example.job-failed@.service'
        content = (f'[Service]\nWorkingDirectory={root}\n' +
            ''.join(runtime_admission.unit_systemd_environment(k, v) + '\n' for k, v in fleet_env.items()) +
            'ExecStart=/bin/false\n').encode()
        output = root / 'runtime/fleet/timers'
        (output / name).write_bytes(content)
        (output / name).chmod(0o644)
        snapshot['units'].extend(template_units({name: (content, 0o644)}, jobs,
            destination=output, scope='fleet', fleet='example'))
    old_sources = {item['source'] for item in host.snapshot['units']}
    snapshot['owned_outputs'].extend({'target': item['source'],
        'state': {'kind': 'file', 'mode': item['mode'], 'sha256': item['sha256']}}
        for item in snapshot['units'] if item['source'] not in old_sources)
    snapshot['fingerprint'] = active_config._fingerprint(snapshot)
    active_config.publish_current_config(snapshot, installation=installation,
                                         expected_previous=host.snapshot['fingerprint'])
    host.snapshot = snapshot
    result = gateway.__wrapped__((root, host), monkeypatch)

    # Reuse recorded manager shapes and the canonical native ownership reader;
    # collect_enrollment and runtime admission are never substituted.
    observations_dir = root.parent / 'owner-observations'
    observations_dir.mkdir()
    obs = Observations(observations_dir)
    obs.root, obs.installed, obs.package = root, host.directory, host.package
    obs.search_dirs = [host.directory]
    owner_installed = host.directory / (stem + '.service')
    owner_installed.write_bytes((destination / owner_installed.name).read_bytes())
    owner_installed.chmod(0o644)
    obs.properties[owner_installed.name] = {
        'Id': owner_installed.name, 'LoadState': 'loaded', 'ActiveState': 'active',
        'UnitFileState': 'enabled', 'FragmentPath': str(owner_installed),
        'WorkingDirectory': str(root), 'Environment': shlex.join(f'{k}={v}' for k,v in env.items()),
        'ExecStart': 'owner', 'DropInPaths': '', 'NeedDaemonReload': 'no',
        'Triggers': '', 'TriggeredBy': ''}
    native = supervision_inventory.Adapter(host.package)
    native.directory, native.package = host.directory, host.package
    native.external_result, native.calls = 1, []
    metadata = {item['source']: item for item in snapshot['units']}
    native.by_name = {item.source.name: (item, metadata[str(item.source)])
                      for item in current_git_declarations(snapshot, 'Linux')}
    def runner(command, **kwargs):
        function, args = command[5], command[6:]
        native.calls.append((function, tuple(args)))
        if function == 'svc_activation_assert_external':
            rc = native.external_result if Path(args[0]) == owner_installed else 3
            return subprocess.CompletedProcess(command, rc, '', '')
        return obs.runner(command, **kwargs)
    native.runner = runner
    monkeypatch.setattr(supervision_inventory, 'Adapter', lambda *a, **k: native)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return result, native, stem


def test_native_owner_service_can_send_once_with_exact_grant(native_owner_gateway, monkeypatch):
    (adapter, reader, owner, ctx, options), host, stem = native_owner_gateway
    calls = native_receiver(monkeypatch)
    observation = adapter.send(reader, text='native owner message', **options)
    assert observation.data['sender'] == {'uid': ctx.caller.uid, 'alias': ctx.caller.alias}
    assert observation.data['delivery'] == 'received'
    assert len(calls) == 1
    ancestry = [args for name, args in host.calls if name == 'svc_activation_assert_external']
    assert len(ancestry) == 1, 'process proof belongs to this invocation, not each grant recheck'
    assert ancestry[0][0] == str(host.directory / (stem + '.service'))
    assert ancestry[0][0] != str(adapter.root / 'runtime/_host/timers' / (stem + '.service'))
    assert ancestry[0][1] == stem + '.service'
    with pytest.raises(AccessDenied, match='generated_context_refused'):
        adapter._authorize(reader, options['fleet_uid'], options['expected_grant'])
    host.external_result = 0
    with pytest.raises(AccessDenied, match='generated_context_refused'):
        adapter.inspect(reader, **options)
    assert len(calls) == 1
    assert all(stem in args[0] for name, args in host.calls
               if name in {'svc_inventory_properties', 'svc_bot_unit_owned_by'})


def _proofs(host):
    return [name for name, _ in host.calls].count('svc_activation_assert_external')


def test_a_send_and_the_look_at_its_proof_share_one_process_proof_and_no_other_does(
        native_owner_gateway, monkeypatch):
    (adapter, reader, _, _, options), host, _ = native_owner_gateway
    calls = native_receiver(monkeypatch)
    observed = adapter.send_and_inspect(reader, text='one request', **options)
    assert observed.receiver.integrity_verdict == 'delivered' and _proofs(host) == 1
    # Nothing of it is left for whoever asks next, on the same object either.
    with pytest.raises(AccessDenied, match='generated_context_refused'):
        adapter._authorize(reader, options['fleet_uid'], options['expected_grant'])
    adapter.inspect(reader, **options)
    assert _proofs(host) == 2
    adapter.send_and_inspect(reader, text='one request', **options)
    assert _proofs(host) == 3 and len(calls) == 1
    host.external_result = 0
    for look in (lambda: adapter.inspect(reader, **options),
                 lambda: adapter.send_and_inspect(reader, text='one request', **options)):
        with pytest.raises(AccessDenied, match='generated_context_refused'):
            look()
    assert len(calls) == 1


@pytest.mark.parametrize('selector', ['CLAUDLOBBY_ROOT', 'CLAUDLOBBY_CLI', 'BOT_ID'])
def test_a_selector_that_changes_after_the_send_refuses_the_look_at_its_proof(
        native_owner_gateway, monkeypatch, selector):
    (adapter, reader, _, _, options), host, _ = native_owner_gateway
    calls = native_receiver(monkeypatch)
    look = OwnerMessages._inspect
    def changed(self, *args, **kwargs):
        monkeypatch.setenv(selector, 'wrong')
        return look(self, *args, **kwargs)
    monkeypatch.setattr(OwnerMessages, '_inspect', changed)
    with pytest.raises(AccessDenied, match='generated_context_refused'):
        adapter.send_and_inspect(reader, text='sent before the change', **options)
    assert len(calls) == 1 and _proofs(host) == 1


@pytest.mark.parametrize('failure', ['send', 'proof'])
def test_the_look_after_a_failed_send_proves_the_process_itself(native_owner_gateway, monkeypatch, failure):
    (adapter, reader, _, _, options), host, _ = native_owner_gateway
    calls = native_receiver(monkeypatch, received=False)
    monkeypatch.setattr(OwnerMessages, '_inspect', lambda *a, **k: pytest.fail('looked inside the failed send'))
    if failure == 'proof':
        host.external_result = 0
    with pytest.raises(CommandFailure if failure == 'send' else AccessDenied):
        adapter.send_and_inspect(reader, text='not confirmed', **options)
    assert len(calls) == (1 if failure == 'send' else 0) and _proofs(host) == 1
    host.external_result = 0
    with pytest.raises(AccessDenied, match='generated_context_refused'):
        adapter.inspect(reader, **options)
    assert _proofs(host) == 2


def test_two_requests_at_the_same_moment_never_share_a_process_proof(native_owner_gateway, monkeypatch):
    """One waits between its send and its look; the other meets no proof but its own."""
    from concurrent.futures import ThreadPoolExecutor
    import threading
    (adapter, reader, _, _, options), host, _ = native_owner_gateway
    native_receiver(monkeypatch)
    sent, go_on, look = threading.Event(), threading.Event(), OwnerMessages._inspect
    first = threading.local()
    def held(self, *args, **kwargs):
        if getattr(first, 'is_it', False):
            sent.set()
            assert go_on.wait(20)
        return look(self, *args, **kwargs)
    monkeypatch.setattr(OwnerMessages, '_inspect', held)
    def send():
        first.is_it = True
        return adapter.send_and_inspect(reader, text='the first one', **options)
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(send)
        try:
            assert sent.wait(20) and _proofs(host) == 1
            with pytest.raises(AccessDenied, match='generated_context_refused'):
                adapter._authorize(reader, options['fleet_uid'], options['expected_grant'])
            assert adapter.inspect(reader, **options).receiver.integrity_verdict == 'delivered'
            assert _proofs(host) == 2
            host.external_result = 0
            with pytest.raises(AccessDenied, match='generated_context_refused'):
                adapter.inspect(reader, **options)
        finally:
            go_on.set()
        assert waiting.result(20).receiver.integrity_verdict == 'delivered'
    assert _proofs(host) == 3


@pytest.fixture
def native_owner_gateway_with_template(cold, monkeypatch):
    return native_owner_gateway.__wrapped__(cold, monkeypatch, with_template=True)


def test_native_owner_service_acts_beside_a_failure_template_in_committed_config(
        native_owner_gateway_with_template, monkeypatch):
    """#2522: the committed failure template has no admission or owner authority."""
    from claudlobby.active_config import read_current_config
    (adapter, reader, owner, ctx, options), host, stem = native_owner_gateway_with_template
    snapshot = read_current_config(adapter.root, installation=adapter.package.installation)
    assert [item['admission'] for item in snapshot['units']
            if item['source'].endswith('/com.example.job-failed@.service')] == [None]
    calls = native_receiver(monkeypatch)
    observation = adapter.send(reader, text='native owner message', **options)
    assert observation.data['delivery'] == 'received'
    assert len(calls) == 1


@pytest.mark.parametrize('defect', ['root', 'release', 'external', 'unknown', 'missing',
                                  'changed', 'drift', 'cli', 'native', 'artifact', 'BOT_ID', 'BOT_NAME', 'BOT_DIR',
                                  'FLEET_ROOT', 'FLEET_NAME', 'CLAUDLOBBY_FLEET',
                                  'BOT_SERVICE', 'CLAUDLOBBY_TIMER_CONTEXT'])
def test_native_owner_process_proof_fails_closed(native_owner_gateway, monkeypatch, defect):
    (adapter, reader, owner, ctx, options), host, stem = native_owner_gateway
    calls = native_receiver(monkeypatch)
    if defect in {'root', 'release'}:
        monkeypatch.setenv('CLAUDLOBBY_ROOT' if defect == 'root' else 'CLAUDLOBBY_RELEASE_ID', 'wrong')
    elif defect in {'cli', 'native', 'artifact'}:
        key = {'cli': 'CLAUDLOBBY_CLI', 'native': 'CLAUDLOBBY_NATIVE_DIR',
               'artifact': 'CLAUDLOBBY_ARTIFACT_ID'}[defect]
        monkeypatch.setenv(key, 'wrong')
    elif defect in {'external', 'unknown'}:
        host.external_result = 0 if defect == 'external' else 3
    elif defect == 'missing':
        (host.directory / (stem + '.service')).unlink()
    elif defect == 'drift':
        original_call = host.call
        catalogs = 0
        def drift(function, *args, **kwargs):
            nonlocal catalogs
            if function == 'svc_inventory_catalog':
                catalogs += 1
                if catalogs == 2:
                    declaration, item = host.by_name[stem + '.service']
                    for path in (declaration.source, host.directory / (stem + '.service')):
                        path.write_bytes(path.read_bytes() + b'# concurrent drift\n')
            return original_call(function, *args, **kwargs)
        monkeypatch.setattr(host, 'call', drift)
    elif defect == 'changed':
        declaration, item = host.by_name[stem + '.service']
        declaration.source.write_text(declaration.source.read_text() + '# changed\n')
    else:
        monkeypatch.setenv(defect, '')
    with pytest.raises(AccessDenied, match='generated_context_refused'):
        adapter.send(reader, text='must not send', **options)
    assert calls == []


@pytest.mark.parametrize('defect', [None, 'external', 'unknown', 'file', 'selector'])
def test_git_owner_service_uses_committed_native_binding_and_keeps_process_gate(
        native_owner_gateway, monkeypatch, defect):
    """Process admission grants no workspace capability and lasts one invocation."""
    from claudlobby.plane import owner_service
    (adapter, _, _, _, _), host, stem = native_owner_gateway
    declaration, _ = host.by_name[stem + '.service']
    if defect in {'external', 'unknown'}:
        host.external_result = 0 if defect == 'external' else 3
    elif defect == 'file':
        declaration.source.write_text('drifted native binding\n')
    elif defect == 'selector':
        monkeypatch.setenv('BOT_ID', '')
    class Probe:
        @owner_service.admitted_action
        def authorize(self):
            owner_service.check_action_process(self.root, self.package)
            return 'service-bound'
    probe = Probe()
    probe.root, probe.package = adapter.root, adapter.package
    if defect is None:
        assert probe.authorize() == 'service-bound'
    else:
        with pytest.raises(AccessDenied, match='generated_context_refused'):
            probe.authorize()
    with pytest.raises(AccessDenied, match='generated_context_refused'):
        owner_service.check_action_process(adapter.root, adapter.package)


@pytest.fixture
def git_gateway(gateway):
    from claudlobby.active_config import read_current_config
    adapter, reader, owner, ctx, options = gateway
    snapshot = read_current_config(adapter.root, installation=adapter.package.installation)
    return adapter, reader, owner, ctx, options, snapshot


@pytest.mark.parametrize('received', [True, False])
def test_git_owner_message_uses_canonical_request_and_does_not_resend_unknown(git_gateway, monkeypatch, received):
    import json
    from claudlobby import activation_state
    adapter, reader, owner, ctx, options, snapshot = git_gateway
    monkeypatch.setattr(activation_state, 'read_selection', lambda *_: pytest.fail('sealed routing selection read'))
    calls = native_receiver(monkeypatch, received=received)
    def send():
        return adapter.send(reader, **options, text='Synthetic current Git message')
    if received:
        result = send()
        assert result.release_id is None and result.data['delivery'] == 'received'
    else:
        with pytest.raises(CommandFailure) as unknown:
            send()
        assert unknown.value.error.code == 'delivery_unknown'
    observed = adapter.inspect(reader, **options)
    assert observed.request.caller_uid == ctx.caller.uid
    assert observed.request.route.release_id is None
    assert observed.request.route.revision == snapshot['revision']
    assert observed.request.route.config_fingerprint == snapshot['fingerprint']
    if received:
        assert send().data['replayed']
    else:
        with pytest.raises(CommandFailure):
            send()
    assert len(calls) == 1
    raw = json.loads((adapter.root / 'state/requests' / ctx.fleet_uid / (options['request_id'] + '.json')).read_bytes())
    assert raw['intent']['route']['activation_id'] is None
    assert raw['intent']['route']['plan_id'] is None
    assert raw['intent']['route']['revision'] == snapshot['revision']
    with pytest.raises(ReceiptConflict):
        adapter.send(reader, **options, text='Changed synthetic request')
    assert len(calls) == 1

    # A later committed configuration cannot relabel this original receipt or
    # turn an unknown submission into permission to send again.
    from copy import deepcopy
    from claudlobby import active_config
    updated = deepcopy(snapshot)
    updated['fleets']['example']['fleet'] += '\n# later approved configuration\n'
    updated['fingerprint'] = active_config._fingerprint(updated)
    active_config.publish_current_config(updated, installation=adapter.package.installation,
                                         expected_previous=snapshot['fingerprint'])
    historical = adapter.inspect(reader, **options)
    assert historical.request.route.config_fingerprint == snapshot['fingerprint']
    assert historical.request.route.config_fingerprint != updated['fingerprint']
    assert len(calls) == 1
    if not received:
        with pytest.raises(CommandFailure):
            send()
        assert len(calls) == 1


def test_foreground_launcher_context_sends_and_inspects_with_external_ancestry(gateway, monkeypatch):
    from claudlobby.commands import operator_context
    from claudlobby.plane.owner_service import check_action_process
    adapter, reader, _, _, options = gateway
    installation = adapter.package.installation
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(adapter.root))
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(installation.directory))
    checks = []
    monkeypatch.setattr(operator_context, "require_operator_context", lambda root, **_k: checks.append(root))
    calls = native_receiver(monkeypatch)
    result = adapter.send(reader, **options, text="Review this private draft")
    observed = adapter.inspect(reader, **options)
    assert result.data["integrity_verdict"] == observed.receiver.integrity_verdict == "delivered"
    assert checks == [adapter.root, adapter.root] and len(calls) == 1
    # The call-local proof cannot leak into a later authorization.
    with pytest.raises(AccessDenied, match="generated_context_refused"):
        check_action_process(adapter.root, adapter.package)


def test_a_foreground_action_s_gate_answers_within_its_settle_budget(gateway, monkeypatch):
    """Over the owner API on SSH the page gives up after 15 s (45 s for a send, whose own work needs most of
    that): a foreground action's gate reads again for at most ``ACTION_GATE_SETTLE_S`` while the unit catalog
    still moves, then refuses, and nothing is sent."""
    from claudlobby.plane import owner_service
    adapter, reader, _, _, options = gateway
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(adapter.root))
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(adapter.package.installation.directory))
    reads, waits = moving_catalog_gate(monkeypatch, moves=None)
    calls = native_receiver(monkeypatch)
    with pytest.raises(AccessDenied, match="generated_context_refused"):
        adapter.send(reader, **options, text="Must not send")
    assert sum(waits) == owner_service.ACTION_GATE_SETTLE_S == 5 and set(reads) == {adapter.root}
    assert calls == [] and not list((adapter.root / "state/requests").glob("*/*.json"))
    reads, waits = moving_catalog_gate(monkeypatch, moves=1)
    result = adapter.send(reader, **options, text="Review this private draft")
    assert result.data["integrity_verdict"] == "delivered" and waits == [1.0] and len(calls) == 1


@pytest.mark.parametrize("carrier,value", [
    ("CLAUDLOBBY_ROOT", None), ("CLAUDLOBBY_ROOT", "/wrong-root"),
    ("CLAUDLOBBY_INSTALLATION", None), ("CLAUDLOBBY_INSTALLATION", "/wrong-installation"),
    ("CLAUDLOBBY_CLI", ""), ("CLAUDLOBBY_NATIVE_DIR", "/wrong-native"),
    ("CLAUDLOBBY_LIBRARY_DIR", ""), ("BOT_SERVICE", ""),
    ("CLAUDLOBBY_TIMER_CONTEXT", ""),
])
def test_foreground_context_refuses_partial_tampered_or_generated_identity(gateway, monkeypatch, carrier, value):
    from claudlobby.commands import operator_context
    adapter, reader, _, _, options = gateway
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(adapter.root))
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(adapter.package.installation.directory))
    if value is None:
        monkeypatch.delenv(carrier)
    else:
        monkeypatch.setenv(carrier, value)
    monkeypatch.setattr(operator_context, "require_operator_context", lambda root, **_k: pytest.fail("invalid context reached ancestry"))
    calls = native_receiver(monkeypatch)
    for method, extra in ((adapter.send, {"text": "Must not send"}), (adapter.inspect, {})):
        with pytest.raises(AccessDenied, match="generated_context_refused"):
            method(reader, **options, **extra)
    assert calls == []
    assert not list((adapter.root / "state/requests").glob("*/*.json"))


@pytest.mark.parametrize("code", ["conflict", "unavailable"])
def test_foreground_context_requires_positive_external_ancestry(gateway, monkeypatch, code):
    from claudlobby.commands import operator_context
    adapter, reader, _, _, options = gateway
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(adapter.root))
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(adapter.package.installation.directory))
    checks = []
    def refuse(root, **_k):
        checks.append(root)
        raise CommandFailure(code, "private native ancestry refusal")
    monkeypatch.setattr(operator_context, "require_operator_context", refuse)
    calls = native_receiver(monkeypatch)
    for method, extra in ((adapter.send, {"text": "Must not send"}), (adapter.inspect, {})):
        with pytest.raises(AccessDenied, match="generated_context_refused"):
            method(reader, **options, **extra)
    assert checks == [adapter.root, adapter.root] and calls == []


@pytest.mark.parametrize("failure_type", ["command", "os"])
def test_foreground_context_preserves_message_failure_and_clears_proof(gateway, monkeypatch, failure_type):
    from claudlobby.commands import operator_context
    from claudlobby.plane import owner_messages
    from claudlobby.plane.owner_service import check_action_process
    adapter, reader, _, _, options = gateway
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(adapter.root))
    monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(adapter.package.installation.directory))
    monkeypatch.setattr(operator_context, "require_operator_context", lambda root, **_k: None)
    failure = (CommandFailure("delivery_unknown", "Retain the original request")
               if failure_type == "command" else OSError("Private transport failed"))
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr(owner_messages, "deliver_bound_message", fail)
    with pytest.raises(type(failure)) as raised:
        adapter.send(reader, **options, text="Private draft")
    assert raised.value is failure
    with pytest.raises(AccessDenied, match="generated_context_refused"):
        check_action_process(adapter.root, adapter.package)


def _stored_receipt(adapter, ctx, request_id):
    import json
    path = adapter.root / "state/requests" / ctx.fleet_uid / (request_id + ".json")
    return json.loads(path.read_bytes())


def test_a_send_from_the_computer_records_no_provenance(gateway, monkeypatch):
    from claudlobby.application_messages import deliver_bound_message
    from claudlobby.message_context import resolve_message_route
    from claudlobby.message_payload import MessageBody
    adapter, _, _, ctx, _ = gateway
    calls = native_receiver(monkeypatch)
    route = resolve_message_route("worker", root=adapter.root, fleet="example",
                                  package=adapter.package, caller_context=ctx)
    computer = str(uuid4())
    deliver_bound_message(route, body=MessageBody.from_input("Computer example"),
                          request_id=computer, caller_context=ctx)
    assert "provenance" not in _stored_receipt(adapter, ctx, computer)
    assert len(calls) == 1
