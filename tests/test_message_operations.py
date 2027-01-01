"""Ordinary message effects use a private Plane and injected native carrier."""

from dataclasses import replace
from datetime import datetime, timezone
import json
import os
import shutil
import shlex
import sqlite3
from uuid import uuid4

import pytest

from claudlobby import message_operations as messages
from claudlobby import assignment_delivery as deliveries
from claudlobby.config import BotConfig, FleetConfig
from claudlobby.context import Context
from claudlobby.message_context import MessageRoute
from claudlobby.message_payload import MessageBody
from claudlobby.message_transport import TransportDestination, TransportOutcome, send as native_send
from claudlobby.paths import Paths
from claudlobby.plane import emit_api
from claudlobby.plane.db import connect, db_file
from claudlobby.plane.identity import resolve, resolve_party
from claudlobby.plane.ids import ensure_host_uid
from claudlobby.plane.ids import mint_msg_id, mint_event_id
from claudlobby.plane.queue_paths import spool_path, staged_dir
from claudlobby.request_facts import FactProof
from claudlobby.request_receipts import ReceiptConflict, RequestStore, locked_request
from claudlobby.report_payload import ReportPayload
from claudlobby.task_operations import TaskActor, TaskOperationContext
from claudlobby import task_operations as tasks
from tests.ingest_listener import listening_socket, short_socket_dir
from tests.package_fixtures import source_package
from tests.plane_setup import initialize_plane
from tests.test_recording_alerts import private_alert  # noqa: F401


@pytest.fixture
def estate(tmp_path):
    tmp_path = tmp_path.resolve()
    initialize_plane(tmp_path)
    host_uid = ensure_host_uid(tmp_path / "state")
    conn = connect(db_file(tmp_path), synchronous="FULL")
    fleet_uid = resolve(conn, "fleet", "example", now="2026-09-28T00:00:00Z")
    actors = {name: TaskActor(resolve_party(conn, "bot:example/" + name,
                                now="2026-09-28T00:00:00Z", fleet_uid=fleet_uid),
                              "bot:example/" + name)
              for name in ("caller", "worker", "manager")}
    fleet = FleetConfig("example", "example", "manager",
                        bots={name: BotConfig(name, name, []) for name in actors}, projects={})
    package = source_package()
    context = Context(Paths(root=tmp_path, package=package), fleet, {}, bot_id="caller")
    tmux_dir = tmp_path / "tmux"
    tmux_dir.mkdir()
    peer = TransportDestination(tmp_path, "example", "socket-worker", "worker", tmux_dir)
    manager = TransportDestination(tmp_path, "example", "socket-manager", "manager", tmux_dir)
    route = MessageRoute(context, context, context, "activation-1", "plan-1", "release-1",
                         host_uid, fleet_uid, fleet_uid, fleet_uid, actors["caller"],
                         actors["worker"], actors["manager"], peer, manager)
    yield route, package, conn
    conn.close()


def _call(route, package, request_id, *, body="Private SECRET body", kind="chat",
          transport=None, **options):
    return messages.send_message(route, package, MessageBody(body), request_id=request_id,
                                 kind=kind, trusted_tiers={},
                                 transport=transport or (lambda *a, **k: TransportOutcome("submitted",
                                                   "sha256:" + "a" * 64, 99, 0)),
                                 notify=lambda *a, **k: "alerted",
                                 clear=lambda *a, **k: None, **options)


def _counts(conn):
    return (conn.execute("SELECT count(*) FROM communications").fetchone()[0],
            conn.execute("SELECT count(*) FROM events WHERE kind='transmission'").fetchone()[0])


def _receipt(route, request_id):
    with locked_request(route.selected.paths.root, route.selected_fleet_uid, request_id) as store:
        return store.load()


@pytest.mark.parametrize("durable", [False, True])
def test_submitted_send_replay_has_one_native_effect_and_exact_facts(estate, durable):
    route, package, conn = estate
    request_id = str(uuid4())
    calls = []
    def transport(*args, **kwargs):
        calls.append(kwargs["body"])
        return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)
    first = _call(route, package, request_id, transport=transport, require_durable_request=durable)
    assert (first.delivery, first.recording, first.request_persisted, first.exit_code) == (
        "submitted", "committed", True, 0)
    assert _counts(conn) == (1, 1)
    second = _call(route, package, request_id, transport=transport, require_durable_request=durable)
    assert second.replayed and second.message_id == first.message_id
    assert _counts(conn) == (1, 1) and len(calls) == 1
    assert b"SECRET" not in _receipt(route, request_id).intent.semantic_sha256.encode()
    path = route.selected.paths.root / "state/requests" / route.selected_fleet_uid / (request_id + ".json")
    assert b"Private SECRET body" not in path.read_bytes()


@pytest.fixture
def refused_native(estate, tmp_path):
    """The shipped shell helper and transport, with a private read-only pane fake."""
    route, package, _ = estate
    native = tmp_path / "refused-native"
    native.mkdir()
    launches, writes = tmp_path / "launches", tmp_path / "writes"
    (native / "lib-common.sh").write_text(
        f". {shlex.quote(str(package.native / 'lib-common.sh'))}\n"
        f"printf 'launch\n' >> {shlex.quote(str(launches))}\n"
        "bot_tmux() {\n"
        "  shift\n"
        "  case \"$1\" in\n"
        "    has-session) [ \"${REFUSE_NO_SESSION:-}\" != 1 ] ;;\n"
        "    capture-pane) [ \"${REFUSE_NO_PANE:-}\" != 1 ] && printf '> PREEXISTING Esc to cancel\n' ;;\n"
        f"    send-keys) printf 'unexpected input\n' >> {shlex.quote(str(writes))} ;;\n"
        "  esac\n"
        "}\n")
    package = replace(package, native=native)
    selected = replace(route.selected, paths=Paths(root=route.selected.paths.root, package=package))
    return replace(route, origin=selected, selected=selected, peer_context=selected), package, launches, writes


@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize("refusal, stand_in, reason", [
    ("held", "", "recipient input already held text; nothing was sent"),
    ("no-session", "REFUSE_NO_SESSION=1", "native session precheck dropped the send"),
    ("unreadable", "REFUSE_NO_PANE=1", "recipient pane could not be read; nothing was sent")])
def test_native_prewrite_refusal_records_failed_and_replay_is_pure(estate, refused_native, durable, refusal, stand_in,
                                                                   reason):
    _, _, conn = estate
    route, package, launches, writes = refused_native
    helper = package.native / "lib-common.sh"
    helper.write_text(f"{stand_in}\n" + helper.read_text())
    alerts = []
    def notify(*args, **kwargs):
        alerts.append(kwargs)
        return "unexpected alert"
    request_id = str(uuid4())
    def invoke():
        return messages.send_message(route, package, MessageBody("New private body"),
            request_id=request_id, kind="chat", trusted_tiers={}, transport=native_send,
            require_durable_request=durable, notify=notify, clear=lambda *a, **k: None)
    first = invoke()
    assert (first.delivery, first.recording, first.code, first.exit_code) == (
        "failed", "committed", "transport_failed", 5)
    assert first.request_persisted and first.alert is None and alerts == []
    saved = _receipt(route, request_id)
    observation = saved.message_attempts[0].observation
    assert (observation.status, observation.reason) == ("failed", reason)
    assert observation.native_returncode is observation.wire_sha256 is observation.wire_bytes is None
    assert saved.message_attempts[0].recording_status == "committed"
    assert _counts(conn) == (1, 1)
    assert [tuple(row) for row in conn.execute("SELECT event, json_extract(detail, '$.wire_sha256'), json_extract(detail, '$.wire_bytes') FROM events WHERE kind='transmission'")] == [("failed", None, None)]
    replay = invoke()
    assert replay.replayed and replay.message_id == first.message_id
    assert replay.delivery == "failed" and replay.recording == "committed"
    assert replay.alert is None and alerts == [] and _counts(conn) == (1, 1)
    assert launches.read_text().splitlines() == ["launch"] and not writes.exists()


def test_nonretained_native_refusal_still_commits_failed_transmission(estate, refused_native):
    _, _, conn = estate
    route, package, _, writes = refused_native
    request_id = str(uuid4())
    # Obtain the real operation owner's frozen intent/route, then exercise its
    # no-retention transmission leg. No malformed observation may degrade it.
    _call(route, package, request_id, transport=native_send, require_durable_request=True)
    intent = _receipt(route, request_id).intent
    result = messages.transmit_native_attempt(route, package, intent, request_id=request_id,
        reservation=messages.NativeAttemptReservation(2, mint_event_id(), None, True, False),
        envelope=messages.RenderedNativeEnvelope(intent.message_id, "New body"),
        modes=messages._load_capture_config(route.selected.paths.root),
        parties={route.caller.alias: route.caller.uid, route.peer.alias: route.peer.uid},
        persistence=[False], store=None, at=datetime.now(timezone.utc), transport=native_send)
    assert (result.delivery, result.transmission_recording, result.request_persisted) == ("failed", "committed", False)
    assert result.observation.native_returncode is result.observation.wire_sha256 is None
    assert not writes.exists()
    assert [row[0] for row in conn.execute("SELECT event FROM events WHERE kind='transmission'")] == ["failed", "failed"]


def test_recorder_outage_continues_one_disclosed_native_send(estate, monkeypatch):
    route, package, conn = estate
    original = messages.emit_batch
    def outage(root, raw, **kwargs):
        if raw[0]["event_type"] == "communication":
            raise sqlite3.OperationalError("private outage")
        return original(root, raw, **kwargs)
    monkeypatch.setattr(messages, "emit_batch", outage)
    calls = []
    result = _call(route, package, str(uuid4()), transport=lambda *a, **k: (
        calls.append(k["body"]) or TransportOutcome("submitted", native_returncode=0)))
    assert result.exit_code == 11 and result.code == "recording_degraded"
    assert not result.ok and not result.retryable and result.request_persisted
    assert result.delivery == "submitted" and result.recording == "unrecorded"
    assert result.alert == "alerted" and len(calls) == 1
    assert "Recording degraded" in calls[0]


@pytest.mark.parametrize("outage", [False, True], ids=["recorded", "outage"])
def test_a_compaction_may_refuse_a_send_only_while_its_request_is_on_record(estate, monkeypatch, outage):
    """#3041. A refused send waits for its sender to run it again, which needs the record of it."""
    route, package, _conn = estate
    if outage:
        monkeypatch.setattr(messages, "emit_batch", lambda *a, **k: (_ for _ in ()).throw(
            sqlite3.OperationalError("private outage")))
    asked = []
    result = _call(route, package, str(uuid4()), repeatable=True, transport=lambda *a, **k: (
        asked.append(k.get("repeatable", False)) or TransportOutcome("submitted", native_returncode=0)))
    assert asked == [not outage] and result.exit_code == (11 if outage else 0)


@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize("debounce", ["missing", "expired", "unavailable"])
def test_strict_degraded_replay_never_dispatches_alerts(estate, private_alert, monkeypatch, durable, debounce):
    """Real native debounce and private carrier stubs, never external pages."""
    from claudlobby.recording_alerts import notify_recording_degraded

    route, _, _ = estate
    _, package, _, tier = private_alert
    root = route.selected.paths.root
    selected = replace(route.selected, paths=Paths(root=root, package=package),
                       fleet=replace(route.selected.fleet, service_prefix="svc"))
    route = replace(route, origin=selected, selected=selected, peer_context=selected,
                    manager_destination=replace(route.manager_destination, socket="svc.manager"))
    original_emit = messages.emit_batch

    def outage(root, raw, **kwargs):
        if raw[0]["event_type"] == "communication":
            raise sqlite3.OperationalError("synthetic persistent recorder outage")
        return original_emit(root, raw, **kwargs)

    monkeypatch.setattr(messages, "emit_batch", outage)
    transport_calls, notify_calls = [], []

    def transport(*args, **kwargs):
        transport_calls.append(kwargs["message_id"])
        return TransportOutcome("submitted", native_returncode=0)

    def notify(*args, **kwargs):
        notify_calls.append(kwargs["request_id"])
        return notify_recording_degraded(*args, **kwargs)

    request_id = str(uuid4())
    options = dict(request_id=request_id, require_durable_request=durable,
                   trusted_tiers=tier, transport=transport, notify=notify,
                   clear=lambda *a, **k: pytest.fail("degraded recording must not clear alerts"))
    body = MessageBody("Synthetic degraded send")
    first = messages.send_message(route, package, body, **options)
    assert first.code == "recording_degraded" and first.exit_code == 11
    assert first.alert.manager.status == "submitted"
    assert first.alert.telegram.status == "carrier_accepted"
    assert len(notify_calls) == len(transport_calls) == 1
    state = root / "state/recording-alerts"
    if debounce == "expired":
        for channel in ("manager", "telegram"):
            os.utime(state / f"example.recording_degraded_{channel}", (1, 1))
    else:
        shutil.rmtree(state)
        if debounce == "unavailable":
            state.write_text("not a directory")
    replay = messages.send_message(route, package, body, **options)
    assert replay.replayed and replay.message_id == first.message_id
    assert replay.code == "recording_degraded" and replay.exit_code == 11
    assert not replay.ok and replay.recording == first.recording
    assert len(transport_calls) == 1
    expected_alerts = 1 if durable else 2
    assert len(notify_calls) == expected_alerts
    for channel in ("manager", "telegram"):
        assert len((root / f"{channel}-capture").read_text().splitlines()) == expected_alerts
    if durable:
        assert replay.alert is None
    else:
        assert replay.alert.manager.status == "submitted"
        assert replay.alert.telegram.status == "carrier_accepted"


@pytest.mark.parametrize("durable", [False, True])
def test_receipt_write_outage_reports_plane_truth_without_second_send(estate, monkeypatch, durable):
    route, package, conn = estate
    request_id = str(uuid4())
    import claudlobby.request_receipts as receipts
    original = receipts.RequestStore._save
    def fail_observation(self, receipt):
        if receipt.message_attempts and receipt.message_attempts[-1].observation is not None:
            raise OSError("private receipt outage")
        return original(self, receipt)
    monkeypatch.setattr(receipts.RequestStore, "_save", fail_observation)
    calls = []
    result = _call(route, package, request_id, require_durable_request=durable, transport=lambda *a, **k: (
        calls.append(k["body"]) or TransportOutcome("submitted", native_returncode=0)))
    assert len(calls) == 1 and _counts(conn) == (1, 1)
    assert result.recording == "committed" and not result.request_persisted
    assert result.exit_code == 11 and result.alert == "alerted"
    assert _receipt(route, request_id).message_attempts[0].observation is None
    with pytest.raises(ReceiptConflict, match="recorded submission"):
        _call(route, package, request_id, retry_uncertain=True, require_durable_request=durable,
              transport=lambda *a, **k: pytest.fail("unobserved recorded attempt must not resend"))
    assert len(calls) == 1


@pytest.mark.parametrize("failure", ["lock", "prepare", "prepare_saved", "reserve", "reserve_saved"])
def test_durable_admission_refuses_persistence_failure_before_any_native_effect(estate, monkeypatch, failure):
    route, package, conn = estate
    request_id = str(uuid4())
    calls = []

    def transport(*a, **k):
        calls.append(k["body"])
        return TransportOutcome("submitted", native_returncode=0)

    with monkeypatch.context() as patch:
        if failure == "lock":
            def unavailable(*a, **k):
                raise OSError("synthetic lock failure")
            patch.setattr(messages, "locked_request", unavailable)
        else:
            method = "prepare" if failure.startswith("prepare") else "begin_native_attempt"
            original = getattr(RequestStore, method)

            def unavailable(self, *a, **k):
                if failure.endswith("_saved"):
                    original(self, *a, **k)
                raise OSError("synthetic persistence failure")

            patch.setattr(RequestStore, method, unavailable)
        with pytest.raises(ReceiptConflict, match="durable"):
            _call(route, package, request_id, transport=transport, require_durable_request=True)
    assert calls == [] and _counts(conn) == (0, 0)
    if failure == "reserve_saved":
        # The retained reservation is uncertain, even though this process knows
        # its synthetic failure preceded transport. A fresh invocation cannot.
        replay = _call(route, package, request_id, transport=transport, require_durable_request=True)
        assert replay.replayed and replay.delivery == "unknown"
    elif failure in {"prepare_saved", "reserve"}:
        with pytest.raises(ReceiptConflict, match="prepared message"):
            _call(route, package, request_id, transport=transport, require_durable_request=True)
    assert calls == []


def test_existing_submitted_send_reconciles_prepared_recording_without_resend(estate, monkeypatch):
    route, package, conn = estate
    route = replace(route, session_uid="sess_" + "a" * 32)
    request_id = str(uuid4())
    import claudlobby.request_receipts as receipts
    original = receipts.RequestStore.outcome
    def fail_once(self, index, status):
        if index == 0:
            monkeypatch.setattr(receipts.RequestStore, "outcome", original)
            raise OSError("private receipt write outage")
        return original(self, index, status)
    monkeypatch.setattr(receipts.RequestStore, "outcome", fail_once)
    calls = []
    def transport(*a, **k):
        calls.append(1)
        return TransportOutcome("submitted", native_returncode=0)
    first = _call(route, package, request_id, transport=transport)
    assert first.recording == "committed" and not first.request_persisted
    assert _receipt(route, request_id).stages[0].status == "unknown"
    second = replace(route, session_uid="sess_" + "b" * 32)
    replay = _call(second, package, request_id, transport=transport)
    assert replay.recording == "committed" and replay.request_persisted
    assert replay.message_id == first.message_id
    assert [r[0] for r in conn.execute("SELECT sender_session_uid FROM communications")] == [route.session_uid]
    assert _receipt(route, request_id).stages[0].status == "committed"
    assert len(calls) == 1


def test_unavailable_new_receipt_path_degrades_but_existing_path_refuses(estate, monkeypatch):
    route, package, _ = estate
    real_lock = messages.locked_request
    def unavailable(*a, **k):
        raise OSError("private request store outage")
    monkeypatch.setattr(messages, "locked_request", unavailable)
    calls = []
    result = _call(route, package, str(uuid4()), transport=lambda *a, **k: (
        calls.append(k["body"]) or TransportOutcome("submitted", native_returncode=0)))
    assert result.exit_code == 11 and not result.request_persisted
    assert result.recording == "committed" and len(calls) == 1
    assert "Recording degraded" in calls[0]
    monkeypatch.setattr(messages, "locked_request", real_lock)
    existing_id = str(uuid4())
    _call(route, package, existing_id)
    monkeypatch.setattr(messages, "locked_request", unavailable)
    with pytest.raises(ReceiptConflict):
        _call(route, package, existing_id, transport=lambda *a, **k: pytest.fail("resend"))


def test_unknown_result_needs_explicit_retry_and_preserves_first_attempt(estate):
    route, package, _ = estate
    request_id = str(uuid4())
    calls = []
    def transport(*args, **kwargs):
        calls.append(1)
        return TransportOutcome("unknown") if len(calls) == 1 else TransportOutcome("submitted", native_returncode=0)
    first = _call(route, package, request_id, transport=transport)
    assert first.delivery == "unknown" and len(calls) == 1
    replay = _call(route, package, request_id, transport=transport)
    assert replay.delivery == "unknown" and len(calls) == 1
    second = _call(route, package, request_id, transport=transport, retry_uncertain=True)
    assert second.delivery == "submitted" and len(calls) == 2
    saved = _receipt(route, request_id)
    assert len(saved.message_attempts) == 2
    assert saved.message_attempts[0].observation.status == "unknown"
    assert saved.message_attempts[1].observation.status == "submitted"


@pytest.mark.parametrize("cli", ["claude", "codex"])
def test_a_typed_but_unsubmitted_send_keeps_its_wire_proof_and_replays_purely(estate, cli):
    """#3001: native rc 3 (typed into the box, not submitted) stays `unknown`,
    and the transport's wire proof rides that row, so a receipt recorded once
    the text is submitted later can be judged against it."""
    route, package, conn = estate
    route = replace(route, peer_destination=replace(route.peer_destination, agent_cli=cli))
    request_id = str(uuid4())
    proof, calls = "sha256:" + "c" * 64, []
    def transport(*args, **kwargs):
        calls.append(1)
        return TransportOutcome("unknown", proof, 77, 3)
    first = _call(route, package, request_id, transport=transport, require_durable_request=True)
    assert first.delivery == "unknown"
    assert [tuple(row) for row in conn.execute(
        "SELECT event, carrier, json_extract(detail, '$.wire_sha256'), json_extract(detail, '$.wire_bytes')"
        " FROM events WHERE kind='transmission'")] == [("unknown", "tmux", proof, 77)]
    replay = _call(route, package, request_id, transport=transport, require_durable_request=True)
    assert replay.replayed and replay.delivery == "unknown"
    assert len(calls) == 1 and _counts(conn) == (1, 1)


def test_a_typed_send_whose_record_fails_queues_nothing_and_a_replay_records_it(estate, monkeypatch):
    """#3003. The `unknown` row of a send typed into the box and not submitted
    carries the transport's wire proof (#3001). The native door records it with
    `require_commit`, so a record that fails on a storage error writes no spool
    or staged entry for a receipt check to count as proof pending ingest. The
    request keeps the attempt, and a replay records the row and sends nothing."""
    route, package, conn = estate
    root = route.selected.paths.root
    request_id, proof, calls = str(uuid4()), "sha256:" + "c" * 64, []
    def transport(*args, **kwargs):
        calls.append(1)
        return TransportOutcome("unknown", proof, 77, 3)
    def refuse(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")  # retryable: spooled unless the caller needs the commit
    record = messages.emit_batch
    def fail_the_transmission(root_, raw, **kwargs):
        if raw[0]["event_type"] != "transmission":
            return record(root_, raw, **kwargs)
        with monkeypatch.context() as outage:
            outage.setattr(emit_api, "ingest_many", refuse)
            return record(root_, raw, **kwargs)
    monkeypatch.setattr(messages, "emit_batch", fail_the_transmission)
    first = _call(route, package, request_id, transport=transport, require_durable_request=True)
    assert first.delivery == "unknown" and len(calls) == 1 and _counts(conn) == (1, 0)
    queued = [path for directory in (staged_dir(root), spool_path(root)) if directory.exists()
              for path in directory.rglob("*") if path.is_file()]
    assert queued == []
    monkeypatch.setattr(messages, "emit_batch", record)
    replay = _call(route, package, request_id, transport=transport, require_durable_request=True)
    assert replay.replayed and len(calls) == 1 and _counts(conn) == (1, 1)
    assert [tuple(row) for row in conn.execute(
        "SELECT event, json_extract(detail, '$.wire_sha256') FROM events WHERE kind='transmission'")] == [("unknown", proof)]


def test_a_replay_keeps_an_unknown_row_retained_without_its_wire_proof(estate, monkeypatch):
    """A release before #3001 recorded an `unknown` row without the wire proof.
    A replay of that request keeps the projection it retained: no conflict, no
    second row, and nothing sent again."""
    route, package, conn = estate
    request_id = str(uuid4())
    calls = []
    def transport(*args, **kwargs):
        calls.append(1)
        return TransportOutcome("unknown", "sha256:" + "c" * 64, 77, 3)
    encode = messages.encode_transmission
    def before_3001(intent, observation, **kwargs):
        raw = encode(intent, observation, **kwargs)
        for key in ("wire_sha256", "wire_bytes"):
            raw["payload"].pop(key, None)
        return raw
    monkeypatch.setattr(messages, "encode_transmission", before_3001)
    first = _call(route, package, request_id, transport=transport, require_durable_request=True)
    monkeypatch.setattr(messages, "encode_transmission", encode)
    replay = _call(route, package, request_id, transport=transport, require_durable_request=True)
    assert replay.replayed and replay.message_id == first.message_id and replay.delivery == "unknown"
    assert len(calls) == 1 and _counts(conn) == (1, 1)
    assert [tuple(row) for row in conn.execute(
        "SELECT event, json_extract(detail, '$.wire_sha256') FROM events WHERE kind='transmission'")] == [
        ("unknown", None)]


def _retained_by_another_release(route, package, conn, monkeypatch, outcome, rewrite):
    """Send once through an encoder that `rewrite`s the transmission payload it
    encodes, as another release would have recorded it, then put the encoder
    back. Returns the request, its transport and the transport's calls."""
    request_id, calls = str(uuid4()), []
    def transport(*args, **kwargs):
        calls.append(1)
        return outcome
    encode = messages.encode_transmission
    def recorded_by_another_release(intent, observation, **kwargs):
        raw = encode(intent, observation, **kwargs)
        rewrite(raw["payload"])
        return raw
    monkeypatch.setattr(messages, "encode_transmission", recorded_by_another_release)
    _call(route, package, request_id, transport=transport, require_durable_request=True)
    monkeypatch.setattr(messages, "encode_transmission", encode)
    assert _counts(conn) == (1, 1)
    return request_id, transport, calls


def _without_wire_proof(payload):
    for key in ("wire_sha256", "wire_bytes"):
        payload.pop(key, None)


@pytest.mark.parametrize("outcome, rewrite", [
    (TransportOutcome("unknown", "sha256:" + "c" * 64, 77, 3),
     lambda payload: payload.update(wire_sha256="sha256:" + "d" * 64, wire_bytes=5)),
    (TransportOutcome("unknown", "sha256:" + "c" * 64, 77, 3),
     lambda payload: (_without_wire_proof(payload), payload.update(destination="elsewhere"))),
    (TransportOutcome("submitted", "sha256:" + "c" * 64, 77, 0), _without_wire_proof),
], ids=["another-proof", "another-destination", "submitted-without-proof"])
def test_a_replay_refuses_any_difference_but_a_missing_proof_on_an_unknown_row(
        estate, monkeypatch, outcome, rewrite):
    """The one difference a replay absolves is an `unknown` row retained without
    its wire proof (the test above). Any other difference between the retained
    projection and the one this release encodes still refuses, sends nothing
    again and records no second row."""
    route, package, conn = estate
    request_id, transport, calls = _retained_by_another_release(
        route, package, conn, monkeypatch, outcome, rewrite)
    with pytest.raises(ReceiptConflict, match="retained transmission projection changed"):
        _call(route, package, request_id, transport=transport, require_durable_request=True)
    assert len(calls) == 1 and _counts(conn) == (1, 1)


def test_uncertain_retry_refuses_staged_or_uninspectable_receiver_proof_only(estate, monkeypatch):
    from claudlobby.plane import daemon
    route, package, conn = estate
    root = route.selected.paths.root
    staged = root / "state/plane/staged"
    staged.mkdir(parents=True, exist_ok=True)

    def stage(message_id, name):
        # The receiver hook's batch, as plane-emit.sh stages it while ingest is down.
        (staged / name).write_text(json.dumps({"events": [{
            "event_type": "transmission", "emitter": "dispatch-in-hook", "fleet": "example",
            "event_id": "ev_" + mint_msg_id()[4:], "occurred_at": "2026-09-28T00:00:00Z",
            "payload": {"msg_id": message_id, "attempt_no": 1, "carrier": "tmux",
                        "destination": "worker", "state": "received",
                        "received_sha256": "sha256:" + "a" * 64, "received_bytes": 99}}]}) + "\n")

    # Staged handshake, no live ingest daemon: a first O1 send is never gated.
    stage(mint_msg_id(), "1-ev_unrelated.batch")
    request_id = str(uuid4())
    calls = []
    def transport(*args, **kwargs):
        calls.append(1)
        return TransportOutcome("unknown") if len(calls) == 1 else TransportOutcome(
            "submitted", "sha256:" + "a" * 64, 99, 0)
    first = _call(route, package, request_id, transport=transport)
    assert first.delivery == "unknown" and len(calls) == 1
    stage(first.message_id, "2-ev_receiver.batch")
    with pytest.raises(ReceiptConflict, match="recorded submission"):
        _call(route, package, request_id, transport=transport, retry_uncertain=True)
    (staged / "2-ev_receiver.batch").unlink()
    spool = db_file(root).parent / "spool"
    spool.write_text("not a directory")  # relevant pending evidence cannot be inspected
    with pytest.raises(ReceiptConflict, match="recorded submission"):
        _call(route, package, request_id, transport=transport, retry_uncertain=True)
    spool.unlink()
    # Only unrelated work is queued, but the dead daemon may hold unstaged proof.
    with pytest.raises(ReceiptConflict, match="recorded submission"):
        _call(route, package, request_id, transport=transport, retry_uncertain=True)
    assert len(calls) == 1 and len(_receipt(route, request_id).message_attempts) == 1
    directory = short_socket_dir("mo-")
    try:  # healthy ingest: a listener that gives the daemon's own answer
        with listening_socket(directory / "s") as sock:
            monkeypatch.setattr(daemon, "socket_path", lambda _root: sock)
            retried = _call(route, package, request_id, transport=transport, retry_uncertain=True)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    assert retried.delivery == "submitted" and len(calls) == 2
    assert (staged / "1-ev_unrelated.batch").is_file()  # the gate never drains a queue


def test_interrupted_send_replay_is_delivery_unknown_without_false_outage(estate):
    route, package, conn = estate
    request_id = str(uuid4())

    class Interrupted(BaseException):
        pass

    def interrupted(*args, **kwargs):
        raise Interrupted()

    with pytest.raises(Interrupted):
        _call(route, package, request_id, transport=interrupted)
    assert _receipt(route, request_id).message_attempts[0].observation is None
    result = _call(route, package, request_id,
                   transport=lambda *a, **k: pytest.fail("must not resend"))
    assert (result.delivery, result.recording, result.exit_code) == ("unknown", "committed", 5)
    assert result.replayed and result.request_persisted and result.alert is None
    assert _counts(conn) == (1, 0)


@pytest.mark.parametrize("durable", [False, True])
def test_same_uuid_refuses_changed_route_and_semantics_before_native_effect(estate, durable):
    route, package, _ = estate
    request_id = str(uuid4())
    _call(route, package, request_id, require_durable_request=durable)
    def forbidden(*args, **kwargs):
        raise AssertionError("must not send")
    with pytest.raises(ReceiptConflict):
        _call(route, package, request_id, body="Changed private body", transport=forbidden,
              require_durable_request=durable)
    with pytest.raises(ReceiptConflict):
        _call(replace(route, peer_destination=replace(route.peer_destination, socket="other-socket")), package, request_id,
              transport=forbidden, require_durable_request=durable)
    assert _call(replace(route, manager=route.peer), package, request_id, transport=forbidden,
                 require_durable_request=durable).replayed, "another lead: the same message, and it isn't typed again"
    with pytest.raises(messages.MessageConflict):
        _call(replace(route, peer_destination=replace(route.peer_destination, fleet="other")),
              package, request_id, transport=forbidden, require_durable_request=durable)


def test_selected_release_change_preserves_receipt_and_requires_explicit_retry(estate):
    route, package, conn = estate
    request_id = str(uuid4())
    calls = []
    def transport(*args, **kwargs):
        calls.append(kwargs["body"])
        return TransportOutcome("unknown") if len(calls) == 1 else TransportOutcome(
            "submitted", native_returncode=0)
    first = _call(route, package, request_id, transport=transport)
    original = _receipt(route, request_id)
    assert first.delivery == "unknown" and len(calls) == 1
    changed = replace(route, activation_id="activation-2", plan_id="plan-2", release_id="release-2")
    replay = _call(changed, package, request_id, transport=transport)
    assert replay.replayed and replay.delivery == "unknown" and len(calls) == 1
    assert _receipt(route, request_id) == original
    retried = _call(changed, package, request_id, transport=transport, retry_uncertain=True)
    saved = _receipt(route, request_id)
    assert retried.delivery == "submitted" and retried.message_id == first.message_id
    assert len(calls) == 2 and len(saved.message_attempts) == 2
    assert saved.intent == original.intent
    assert saved.message_attempts[0].observation.status == "unknown"
    assert saved.message_attempts[1].observation.status == "submitted"
    assert _counts(conn) == (1, 2)


def test_reply_freezes_parent_answer_and_replays_without_resend(estate):
    route, package, conn = estate
    request_id = str(uuid4())
    parent_id = mint_msg_id()
    calls = []
    def transport(*args, **kwargs):
        calls.append(kwargs["body"])
        return TransportOutcome("submitted", native_returncode=0)
    first = _call(route, package, request_id, kind="answer",
                  parent_message_id=parent_id, transport=transport)
    row = conn.execute("SELECT message_class, reply_to_msg_id FROM communications WHERE msg_id=?",
                       (first.message_id,)).fetchone()
    assert tuple(row) == ("answer", parent_id)
    assert f"Reply to: {parent_id}" in calls[0]
    replay = _call(route, package, request_id, kind="answer",
                   parent_message_id=parent_id, transport=transport)
    assert replay.replayed and replay.message_id == first.message_id and len(calls) == 1
    with pytest.raises(ReceiptConflict):
        _call(route, package, request_id, kind="answer",
              parent_message_id=mint_msg_id(), transport=lambda *a, **k: pytest.fail("retargeted"))


def test_unlinked_report_records_atomic_marker_without_task_effect(estate):
    route, package, conn = estate
    route = replace(route, peer=route.manager, peer_destination=route.manager_destination)
    report = ReportPayload("progress", summary="Private report evidence", percent=25)
    request_id = str(uuid4())
    calls = []
    def transport(*args, **kwargs):
        calls.append(kwargs["body"])
        return TransportOutcome("submitted", native_returncode=0)
    first = messages.send_unlinked_report(route, package, report, request_id=request_id,
                                          trusted_tiers={}, transport=transport,
                                          notify=lambda *a, **k: "alerted",
                                          clear=lambda *a, **k: None)
    assert first.recording == "committed" and first.delivery == "submitted"
    comm = conn.execute("SELECT message_class, body FROM communications WHERE msg_id=?",
                        (first.message_id,)).fetchone()
    marker = conn.execute("SELECT detail FROM events WHERE event='report_status'").fetchone()
    assert comm[0] == "report" and json.loads(comm[1])["summary"] == report.summary
    assert json.loads(marker[0])["msg_id"] == first.message_id
    assert conn.execute("SELECT count(*) FROM work_items").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM assignments").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM events WHERE kind='task'").fetchone()[0] == 0
    assert len(calls) == 1 and "Private report evidence" in calls[0]
    saved = _receipt(route, request_id)
    assert saved.intent.operation == "fleet.reports.submit"
    assert len(saved.intent.stages[0].facts) == 2
    assert b"Private report evidence" not in (
        route.selected.paths.root / "state/requests" / route.selected_fleet_uid / (request_id + ".json")
    ).read_bytes()
    replay = messages.send_unlinked_report(route, package, report, request_id=request_id,
                                           trusted_tiers={}, transport=transport,
                                           notify=lambda *a, **k: "alerted",
                                           clear=lambda *a, **k: None)
    assert replay.replayed and replay.message_id == first.message_id and len(calls) == 1


def test_unlinked_report_o1_replays_missing_batch_without_second_send(estate, monkeypatch):
    route, package, conn = estate
    route = replace(route, peer=route.manager, peer_destination=route.manager_destination)
    route = replace(route, session_uid="sess_" + "a" * 32)
    report = ReportPayload("blocked", reason="Private blocker")
    request_id = str(uuid4())
    original = messages.emit_batch
    def outage(root, raws, **kwargs):
        if raws[0]["event_type"] == "communication":
            raise sqlite3.OperationalError("private report recorder outage")
        return original(root, raws, **kwargs)
    monkeypatch.setattr(messages, "emit_batch", outage)
    calls = []
    def transport(*args, **kwargs):
        calls.append(kwargs["body"])
        return TransportOutcome("submitted", native_returncode=0)
    first = messages.send_unlinked_report(route, package, report, request_id=request_id,
                                          trusted_tiers={}, transport=transport,
                                          notify=lambda *a, **k: "alerted",
                                          clear=lambda *a, **k: None)
    assert first.exit_code == 11 and first.code == "recording_degraded"
    assert len(calls) == 1 and "Recording degraded" in calls[0]
    assert conn.execute("SELECT count(*) FROM communications").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM events WHERE event='report_status'").fetchone()[0] == 0
    monkeypatch.setattr(messages, "emit_batch", original)
    route = replace(route, session_uid="sess_" + "b" * 32)
    replay = messages.send_unlinked_report(route, package, report, request_id=request_id,
                                           trusted_tiers={}, transport=transport,
                                           notify=lambda *a, **k: "alerted",
                                           clear=lambda *a, **k: None)
    assert replay.replayed and replay.recording == "committed" and len(calls) == 1
    assert replay.message_id == first.message_id
    assert [r[0] for r in conn.execute("SELECT sender_session_uid FROM communications")] == [route.session_uid]
    assert conn.execute("SELECT count(*) FROM events WHERE event='report_status'").fetchone()[0] == 1


@pytest.mark.parametrize("manager_cli", ["claude", "codex"])
def test_linked_report_notifies_after_exact_commit_with_operation_attempt_two(estate, monkeypatch, manager_cli):
    route, package, conn = estate
    route = replace(route, manager_destination=replace(route.manager_destination, agent_cli=manager_cli))
    actors = {"caller": route.caller, "worker": route.peer, "manager": route.manager}
    manager_ctx = TaskOperationContext(route.selected, route.host_uid,
                                       route.selected_fleet_uid, route.manager, actors)
    task = tasks.admit(manager_ctx, str(uuid4()), title="Native report notification")
    assignment = tasks.assign(manager_ctx, str(uuid4()), task.task_id, bot_id="worker")
    worker_ctx = replace(manager_ctx, caller=route.peer)
    native_route = replace(route, caller=route.peer, peer=route.manager,
                           peer_destination=route.manager_destination)
    request_id = str(uuid4())
    reported = tasks.progress(worker_ctx, request_id, assignment.assignment_id,
                              ReportPayload("progress", summary="Started"),
                              route=native_route.receipt_binding())
    assert reported.recording == "committed" and reported.notification == "pending"
    calls = []
    def transport(*args, **kwargs):
        assert kwargs.get("wait_for_turn", False) is (manager_cli == "codex")
        calls.append(kwargs["body"])
        return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)
    envelope = messages.RenderedNativeEnvelope(reported.message_id, "Private report prompt")
    with locked_request(route.selected.paths.root, route.selected_fleet_uid, request_id) as store:
        with monkeypatch.context() as patch:
            patch.setattr(messages, "reconcile_facts", lambda *_: FactProof("unknown", "private outage"))
            with pytest.raises(messages.MessageConflict, match="strict recording fact is absent"):
                messages.send_committed_native_attempt(
                    native_route, package, store, store.load(), envelope,
                    request_id=request_id, transport=transport)
        assert store.load().attempt == 1 and calls == []
        first = messages.send_committed_native_attempt(
            native_route, package, store, store.load(), envelope,
            request_id=request_id, transport=transport)
        assert first.attempt_no == 2 and first.delivery == "submitted"
        assert first.transmission_recording == "committed" and first.request_persisted
        replay = messages.send_committed_native_attempt(
            native_route, package, store, store.load(), envelope,
            request_id=request_id, transport=transport)
        assert replay.replayed and replay.attempt_no == 2 and replay.delivery == "submitted"
        saved = store.load()
        assert saved.stages[0].status == "committed" and saved.stages[0].attempt == 1
        assert saved.stages[1].status == "submitted" and saved.stages[1].attempt == 2
        assert len(saved.message_attempts) == 1 and saved.message_attempts[0].attempt_no == 2
        assert saved.message_attempts[0].recording_status == "committed"
    assert len(calls) == 1 and _counts(conn)[1] == 1
    path = route.selected.paths.root / "state/requests" / route.selected_fleet_uid / (request_id + ".json")
    assert b"Private report prompt" not in path.read_bytes()


def _manager_delivery(estate):
    route, package, conn = estate
    origin = replace(route.origin, bot_id="manager")
    context = replace(route.selected, bot_id=None)  # bind_task_context selects the fleet, not a bot.
    route = replace(route, origin=origin, selected=context, peer_context=context,
                    caller=route.manager)
    actors = {"caller": estate[0].caller, "worker": route.peer, "manager": route.manager}
    ctx = TaskOperationContext(context, route.host_uid, route.selected_fleet_uid,
                               route.manager, actors)
    task = tasks.admit(ctx, str(uuid4()), title="Deliver private assignment")
    assignment = tasks.assign(ctx, str(uuid4()), task.task_id, bot_id="worker")
    return ctx, route, package, conn, task, assignment


def test_assignment_delivery_records_intent_then_sends_once_even_after_task_closes(estate, monkeypatch):
    ctx, route, package, conn, task, assignment = _manager_delivery(estate)
    request_id = str(uuid4())
    calls = []
    def transport(*args, **kwargs):
        calls.append(kwargs["body"])
        return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)
    body = MessageBody("Private assignment body")
    first = deliveries.deliver(ctx, route, package, request_id, assignment.assignment_id,
                               body, transport=transport)
    assert first.recording == first.transmission_recording == "committed"
    assert first.delivery == "submitted" and first.request_persisted and not first.replayed
    assert first.task_id == task.task_id and first.message_id in calls[0]
    assert assignment.assignment_id in calls[0] and len(calls) == 1
    assert _counts(conn) == (1, 1)
    original_outcome = RequestStore.outcome
    def lost_receipt_outcome(self, index, status):
        if index == 0 and status == "committed":
            raise OSError("private receipt outage after Plane commit")
        return original_outcome(self, index, status)
    with monkeypatch.context() as patch:
        patch.setattr(RequestStore, "outcome", lost_receipt_outcome)
        partial = deliveries.deliver(ctx, route, package, str(uuid4()), assignment.assignment_id,
                                     MessageBody("Second private assignment"), transport=transport)
    assert partial.recording == "committed" and partial.delivery == "not_requested"
    assert not partial.request_persisted and partial.message_id and len(calls) == 1
    assert _counts(conn) == (2, 1)
    tasks.withdraw(ctx, str(uuid4()), task.task_id, reason="Finished elsewhere")
    replay = deliveries.deliver(ctx, route, package, request_id, assignment.assignment_id,
                                body, transport=transport)
    assert replay.replayed and replay.message_id == first.message_id
    assert replay.delivery == "submitted" and len(calls) == 1
    receipt = _receipt(route, request_id)
    assert receipt.intent.task_id == task.task_id and receipt.intent.assignment_id == assignment.assignment_id
    assert receipt.stages[0].status == "committed" and receipt.message_attempts[0].attempt_no == 2
    path = route.selected.paths.root / "state/requests" / route.selected_fleet_uid / (request_id + ".json")
    assert b"Private assignment body" not in path.read_bytes()


def _interrupted_recording(monkeypatch, failure, call):
    """Interrupt one call's recording; ``lost_ack`` commits the batch first."""
    emit = messages.emit_batch

    def interrupt(*args, **kwargs):
        if failure == "lost_ack":
            emit(*args, **kwargs)
        raise RuntimeError("interrupted recording")

    with monkeypatch.context() as patch:
        patch.setattr(messages, "emit_batch", interrupt)
        with pytest.raises(RuntimeError, match="interrupted recording"):
            call()


@pytest.mark.parametrize("failure", ["before_commit", "lost_ack", "legacy"])
def test_assignment_delivery_preserves_first_committer_on_resume(estate, monkeypatch, failure):
    ctx, route, package, conn, _, assignment = _manager_delivery(estate)
    request_id = str(uuid4())
    calls = []

    def transport(*args, **kwargs):
        calls.append(kwargs["body"])
        return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)

    def send(session):
        return deliveries.deliver(
            replace(ctx, session_uid=session), replace(route, session_uid=session),
            package, request_id, assignment.assignment_id, MessageBody("Delivery"),
            transport=transport)

    first, second = "sess_" + "a" * 32, "sess_" + "b" * 32
    if failure == "legacy":
        send(None)
        expected = None
    else:
        _interrupted_recording(monkeypatch, failure, lambda: send(first))
        assert not calls
        expected = second if failure == "before_commit" else first

    intent = _receipt(route, request_id).intent
    resumed = send(second)
    assert resumed.message_id == intent.message_id and resumed.delivery == "submitted"
    assert _receipt(route, request_id).intent == intent
    assert len(calls) == 1 and _counts(conn) == (1, 1)
    assert [row[0] for row in conn.execute("SELECT sender_session_uid FROM communications")] == [expected]


def test_assignment_delivery_retry_across_release_keeps_receipt_and_native_target(estate):
    ctx, route, package, conn, task, assignment = _manager_delivery(estate)
    request_id = str(uuid4())
    calls = []
    def transport(*args, **kwargs):
        calls.append(kwargs["body"])
        return TransportOutcome("unknown") if len(calls) == 1 else TransportOutcome(
            "submitted", native_returncode=0)
    body = MessageBody("Private delivery")
    first = deliveries.deliver(ctx, route, package, request_id, assignment.assignment_id,
                               body, transport=transport)
    original = _receipt(route, request_id)
    changed = replace(route, activation_id="activation-2", plan_id="plan-2", release_id="release-2")
    replay = deliveries.deliver(ctx, changed, package, request_id, assignment.assignment_id,
                                body, transport=transport)
    assert first.delivery == replay.delivery == "unknown"
    assert replay.replayed and len(calls) == 1 and _receipt(route, request_id) == original
    retried = deliveries.deliver(ctx, changed, package, request_id, assignment.assignment_id,
                                 body, retry_uncertain=True, transport=transport)
    saved = _receipt(route, request_id)
    assert retried.delivery == "submitted" and len(calls) == 2
    assert saved.intent == original.intent and len(saved.message_attempts) == 2
    assert _counts(conn) == (1, 2)
    with pytest.raises(ReceiptConflict):
        deliveries.deliver(ctx, replace(changed, peer_destination=replace(
            changed.peer_destination, socket="other-socket")), package, request_id,
            assignment.assignment_id, body,
            transport=lambda *a, **k: pytest.fail("retargeted delivery"))


def test_assignment_delivery_refuses_recorder_outage_and_stale_first_send(estate, monkeypatch):
    ctx, route, package, conn, task, assignment = _manager_delivery(estate)
    original = messages.emit_batch
    def outage(root, raws, **kwargs):
        if raws[0]["event_type"] == "communication":
            raise sqlite3.OperationalError("private recorder outage")
        return original(root, raws, **kwargs)
    monkeypatch.setattr(messages, "emit_batch", outage)
    calls = []
    request_id = str(uuid4())
    with pytest.raises(tasks.TaskRecordingError):
        deliveries.deliver(ctx, route, package, request_id, assignment.assignment_id,
                           MessageBody("Private delivery"),
                           transport=lambda *a, **k: calls.append(k["body"]))
    assert calls == [] and _counts(conn) == (0, 0)
    assert _receipt(route, request_id).message_attempts == ()
    tasks.withdraw(ctx, str(uuid4()), task.task_id, reason="Cancelled before delivery")
    with pytest.raises(tasks.TaskConflictError, match="stale|closed"):
        deliveries.deliver(ctx, route, package, request_id, assignment.assignment_id,
                           MessageBody("Private delivery"),
                           transport=lambda *a, **k: pytest.fail("stale assignment must not send"))


@pytest.mark.parametrize("record_transmission", [True, False])
def test_lost_delivery_observation_preserves_proof_and_refuses_received_retry(
        estate, monkeypatch, record_transmission):
    ctx, route, package, conn, task, assignment = _manager_delivery(estate)
    request_id, body = str(uuid4()), MessageBody("Private delivery")
    original_save, original_emit = RequestStore._save, messages.emit_batch

    def fail_observation(self, receipt):
        if receipt.message_attempts and receipt.message_attempts[-1].observation is not None:
            raise OSError("receipt disk full after send")
        return original_save(self, receipt)

    def emit(root, raws, **kwargs):
        if raws[0]["event_type"] == "transmission" and not record_transmission:
            raise sqlite3.OperationalError("sender recording unavailable")
        return original_emit(root, raws, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(RequestStore, "_save", fail_observation)
        patch.setattr(messages, "emit_batch", emit)
        result = deliveries.deliver(ctx, route, package, request_id, assignment.assignment_id,
            body, transport=lambda *a, **k: TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0))
    assert not result.request_persisted and result.delivery == "submitted"
    assert result.transmission_recording == ("committed" if record_transmission else "unrecorded")
    assert _receipt(route, request_id).message_attempts[-1].observation is None
    original_emit(ctx.root, [{"event_type": "transmission", "fleet": "example",
        "emitter": "receiver", "payload": {"msg_id": result.message_id, "attempt_no": 1,
        "carrier": "tmux", "destination": "worker", "state": "received",
        "received_sha256": "sha256:" + "a" * 64, "received_bytes": 99}}], require_commit=True)
    with pytest.raises(ReceiptConflict, match="recorded submission"):
        deliveries.deliver(ctx, route, package, request_id, assignment.assignment_id, body,
            retry_uncertain=True, transport=lambda *a, **k: pytest.fail("receiver already proved delivery"))


@pytest.mark.parametrize("door", ["message", "report"])
@pytest.mark.parametrize("crash", [False, True])
@pytest.mark.parametrize("old_rule", [False, True])
def test_message_doors_record_the_committing_session_and_replay_across_clear(estate, monkeypatch, door, crash, old_rule):
    from claudlobby import message_transport, request_facts
    route, package, conn = estate
    reads = []

    def read_box(package, destination, *, busy):
        assert destination == route.manager_destination
        reads.append(busy)
        return "empty"

    monkeypatch.setattr(message_transport, "read_box", read_box)
    if door == "report":
        route = replace(route, peer=route.manager, peer_destination=route.manager_destination)
    session_a, session_b = "sess_" + "a" * 32, "sess_" + "b" * 32
    route_a = replace(route, session_uid=None if old_rule else session_a)
    request_id, calls = str(uuid4()), []
    idle_retry = door == "report" and crash

    def transport(*a, **k):
        calls.append(k.get("idle_only", False))
        return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)
    def call(selected):
        if door == "report":
            return messages.send_unlinked_report(selected, package,
                ReportPayload("progress", summary="Session evidence"), request_id=request_id,
                retry_uncertain=crash, trusted_tiers={}, transport=transport,
                notify=lambda *a, **k: "alerted", clear=lambda *a, **k: None)
        return _call(selected, package, request_id, transport=transport, retry_uncertain=crash,
                     require_durable_request=True)
    with monkeypatch.context() as patch:
        if old_rule:
            patch.setattr(request_facts, "_SESSION_COLUMNS", ())
        if crash:
            def fail(*a, **k):
                raise RuntimeError("crash before native attempt")
            patch.setattr(RequestStore, "begin_native_attempt", fail)
            with pytest.raises(RuntimeError, match="crash before native"):
                call(route_a)
        else:
            call(route_a)
    frozen = _receipt(route, request_id).intent
    result = call(replace(route, session_uid=session_b))
    assert result.replayed is (not crash)
    assert reads == ([True] if idle_retry else [])
    assert calls == [idle_retry]
    assert result.message_id == frozen.message_id
    assert _receipt(route, request_id).intent == frozen
    committed = session_b if crash else route_a.session_uid
    assert [r[0] for r in conn.execute("SELECT sender_session_uid FROM communications")] == [committed]


@pytest.mark.parametrize("failure", [None, "before_commit", "lost_ack"])
def test_human_reply_records_the_committing_session_and_replays(estate, monkeypatch, failure):
    from claudlobby.message_context import HumanReplyRoute
    route, package, conn = estate
    human_uid = resolve_party(conn, "human:operator", now="2026-09-28T00:00:00Z")
    human = TaskActor(human_uid, "human:operator")
    reply = HumanReplyRoute(route.origin, route.selected, route.activation_id, route.plan_id,
        route.release_id, route.host_uid, route.caller_fleet_uid, route.selected_fleet_uid,
        route.caller, human, session_uid="sess_" + "a" * 32)
    request_id, parent = str(uuid4()), mint_msg_id()
    def call(selected):
        return messages.record_reply_to_human(selected, package, MessageBody("Session answer"),
            request_id=request_id, parent_message_id=parent)
    if failure:
        _interrupted_recording(monkeypatch, failure, lambda: call(reply))
    else:
        call(reply)
    original = _receipt(route, request_id).intent
    second = replace(reply, session_uid="sess_" + "b" * 32)
    result = call(second)
    assert result.recording == "committed" and result.message_id == original.message_id
    assert _receipt(route, request_id).intent == original
    committed = second.session_uid if failure == "before_commit" else reply.session_uid
    assert [r[0] for r in conn.execute("SELECT sender_session_uid FROM communications")] == [committed]
