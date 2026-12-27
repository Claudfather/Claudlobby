"""Public request inspection retains read-only scope when Plane is absent."""

import builtins
import json
import sqlite3
from uuid import uuid4

import pytest

from claudlobby import context
from claudlobby.__main__ import main
from claudlobby.plane.db import db_file
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — activation and short socket root
from tests.test_releases import installed  # noqa: F401 — dependency of cold


@pytest.fixture
def active(cold, monkeypatch):  # noqa: F811 — pytest fixture parameter
    root, _, plan, host = cold
    for key in ("FLEET_NAME", "CLAUDLOBBY_FLEET", "BOT_ID", "BOT_NAME", "BOT_DIR", "FLEET_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(context, "get_resources", lambda: host.package)
    return root, host


def _call(capsys, root, *argv, expected=0):
    assert main(["--root", str(root), "--json", *argv]) == expected
    result = json.loads(capsys.readouterr().out)
    assert result["schema_version"] == 1 and result["ok"] is (expected == 0)
    request_id = argv[argv.index("--request-id") + 1] if "--request-id" in argv else None
    assert result["request_id"] == request_id
    return result


def _counts(root):
    with sqlite3.connect(db_file(root)) as conn:
        return (conn.execute("SELECT COUNT(*) FROM identity_registry").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM ingest_ledger").fetchone()[0])


def test_task_request_shows_recorded_and_independent_proof_even_when_plane_disappears(active, capsys):
    root, host = active
    request_id = str(uuid4())
    admitted = _call(capsys, root, "task", "admit", "--title", "Inspect retained work",
                     "--request-id", request_id)
    task_id = admitted["data"]["task_id"]
    before = _counts(root)
    directory = root / "state/requests"
    before_paths = tuple(sorted(str(path) for path in directory.rglob("*")))
    shown = _call(capsys, root, "request", "show", request_id)
    assert shown["release_id"] == None
    assert shown["data"]["fleet"] == "example"
    view = shown["data"]["request"]
    assert view["request_id"] == request_id and view["operation"] == "task.admit"
    assert view["operation_version"] == 1 and view["task_id"] == task_id
    assert view["stages"][0]["recorded_status"] == "committed"
    assert view["stages"][0]["proof"]["status"] == "committed"
    assert view["transmissions"] == [] and _counts(root) == before
    assert tuple(sorted(str(path) for path in directory.rglob("*"))) == before_paths

    from claudlobby.commands.request_read import remote_show
    from claudlobby.command_result import CommandFailure
    with pytest.raises(CommandFailure) as refused:
        remote_show(root, "example", request_id, {"host_uid": view["host_uid"], "operator": "human:operator"})
    assert refused.value.error.code == "conflict"

    db_file(root).rename(root / "plane-offline")
    offline = _call(capsys, root, "request", "show", request_id)["data"]["request"]
    assert offline["stages"][0]["recorded_status"] == "committed"
    assert offline["stages"][0]["proof"]["status"] == "unknown"
    assert not db_file(root).exists()


def test_missing_receipt_and_bad_uuid_do_not_create_request_paths_or_identity(active, capsys):
    root, host = active
    requests = root / "state/requests"
    assert not requests.exists()
    before = _counts(root)
    missing = _call(capsys, root, "request", "show", str(uuid4()), expected=3)
    assert missing["release_id"] == None
    assert missing["error"]["code"] == "not_found" and missing["data"] == {}
    assert "cannot prove" in missing["error"]["hint"]
    invalid = _call(capsys, root, "request", "show", "not-a-uuid", expected=2)
    assert invalid["error"]["code"] == "invalid_argument" and invalid["data"] == {}
    assert not requests.exists() and _counts(root) == before


def test_foreign_or_corrupt_receipt_never_exposes_data(active, capsys):
    root, _ = active
    request_id = str(uuid4())
    _call(capsys, root, "task", "admit", "--title", "Bound work", "--request-id", request_id)
    matches = list((root / "state/requests").glob(f"*/{request_id}.json"))
    assert len(matches) == 1
    path = matches[0]
    raw = json.loads(path.read_bytes())
    actual = raw["intent"]["host_uid"]
    raw["intent"]["host_uid"] = next("host_" + digit * 32 for digit in "01"
                                        if "host_" + digit * 32 != actual)
    path.write_text(json.dumps(raw))
    foreign = _call(capsys, root, "request", "show", request_id, expected=4)
    assert foreign["error"]["code"] == "conflict" and foreign["data"] == {}
    path.write_text("{")
    corrupt = _call(capsys, root, "request", "show", request_id, expected=4)
    assert corrupt["error"]["code"] == "conflict" and corrupt["data"] == {}


def test_request_help_and_syntax_remain_dependency_light(monkeypatch, capsys):
    original = builtins.__import__

    def reject(name, *args, **kwargs):
        if name.split(".")[0] in {"yaml", "jinja2", "pydantic"} or name.endswith(".request_read"):
            raise ImportError("blocked request read dependency")
        return original(name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "__import__", reject)
        with pytest.raises(SystemExit) as exited:
            main(["request", "show", "--help"])
        assert exited.value.code == 0
        assert "REQUEST_ID" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exited:
        main(["--json", "request", "show", "--bad=private-value"])
    output = capsys.readouterr().out
    assert exited.value.code == 2 and "private-value" not in output
    assert json.loads(output)["command"] == "request.show"


def test_git_request_read_uses_committed_provenance_without_historical_selection(active, monkeypatch, capsys):
    from tests.test_task_read_cli import _use_git_current
    root = active[0]
    request_id = str(uuid4())
    _call(capsys, root, "task", "admit", "--title", "Retained Git read", "--request-id", request_id)
    root, package, snapshot = _use_git_current(active, monkeypatch)
    before = _counts(root)
    shown = _call(capsys, root, "request", "show", request_id)
    assert shown["release_id"] is None
    assert shown["data"]["request"]["request_id"] == request_id
    assert shown["data"]["source_revision"] == package.source_revision
    assert shown["data"]["config_fingerprint"] == snapshot["fingerprint"]
    assert _counts(root) == before


def test_a_bot_reads_who_the_recipient_is_not_the_way_to_its_window(active, monkeypatch, capsys):
    from claudlobby import message_operations
    from tests.test_message_write_cli import _generated, _human
    from tests.test_plane_owner_messages import native_receiver

    root, host = active
    _generated(monkeypatch, root, host.installation)
    monkeypatch.setattr(message_operations, "read_recipient_box", lambda *a, **k: None)
    native_receiver(monkeypatch, received=True)
    request_id = str(uuid4())
    _call(capsys, root, "message", "send", "--to", "worker", "--text", "made-up text", "--request-id", request_id)

    shown = _call(capsys, root, "request", "show", request_id)["data"]["request"]
    route = shown["route"]
    assert (route["caller_alias"], route["recipient_alias"]) == ("bot:example/manager", "bot:example/worker")
    assert not {"peer_destination", "manager_destination"} & set(route)
    assert str(root) not in json.dumps(shown)
    assert shown["transmissions"][0]["transport"]["status"] == "submitted"

    _human(monkeypatch, host.installation)
    whole = _call(capsys, root, "--fleet", "example", "request", "show", request_id)["data"]["request"]
    for way in ("peer_destination", "manager_destination"):
        assert whole["route"].pop(way)["root"] == str(root)
    assert whole == shown


def test_a_bot_reads_a_connected_request_without_its_account(active, monkeypatch, capsys):
    from dataclasses import replace
    from claudlobby import request_queries
    from tests.test_message_write_cli import _generated

    root, host = active
    request_id, read = str(uuid4()), request_queries.read_request
    _call(capsys, root, "task", "admit", "--title", "Inspect retained work", "--request-id", request_id)
    sent = {"carrier": "connected", "account": "00000000-0000-4000-8000-0000000000aa", "binding_revision": 3}
    monkeypatch.setattr(request_queries, "read_request", lambda *a, **k: replace(read(*a, **k), provenance=sent))

    def shown():
        provenance = _call(capsys, root, "request", "show", request_id)["data"]["request"]["provenance"]
        assert main(["--root", str(root), "request", "show", request_id]) == 0
        return provenance, next(x for x in capsys.readouterr().out.splitlines() if x.startswith("provenance"))

    assert shown() == (sent, f"provenance\tcarrier=connected\taccount={sent['account']}\tbinding_revision=3")
    _generated(monkeypatch, root, host.installation)
    assert shown() == ({"carrier": "connected", "binding_revision": 3},
                       "provenance\tcarrier=connected\tbinding_revision=3")


@pytest.mark.parametrize("received", [True, False])
def test_operator_recovers_only_the_bound_message(active, monkeypatch, capsys, received):
    from dataclasses import replace
    from claudlobby import message_observation, message_operations, operation_context
    from claudlobby.command_result import CommandFailure
    from claudlobby.commands.request_read import remote_show
    from claudlobby.message_queries import MessageUnavailableError
    from tests.test_message_write_cli import _human
    from tests.test_plane_owner_messages import native_receiver

    root, host = active
    _human(monkeypatch, host.installation)
    monkeypatch.setattr(message_operations, "read_recipient_box", lambda *a, **k: None)
    calls = native_receiver(monkeypatch, received=received)
    request_id = str(uuid4())
    sent = _call(capsys, root, "--fleet", "example", "message", "send", "--to", "worker",
                 "--text", "private fixture text", "--request-id", request_id,
                 expected=0 if received else 5)
    before = _counts(root)
    local = _call(capsys, root, "--fleet", "example", "request", "show", request_id)["data"]
    actor = "human:operator"
    peer = "bot:example/worker"
    identity = {"operator": actor, "host_uid": local["request"]["host_uid"],
                "launcher": str(host.installation.cli)}
    summary = remote_show(root, "example", request_id, identity, recipient=peer)
    assert summary == local["message"] == remote_show(root, "example", request_id, identity)
    assert summary == {
        "fleet": "example", "request_id": request_id, "message_id": sent["data"]["message_id"],
        "sender": actor, "recipient": peer, "recording": "committed", "recording_proof": "committed", "transport": "submitted",
        "receipt_observation": "received" if received else "no_history",
        "integrity_verdict": "delivered" if received else "unconfirmed", "confirmed": received,
    }
    assert str(root) not in json.dumps(local)
    assert "private fixture text" not in json.dumps(local)
    for change in ({"operator": "human:other"}, {"host_uid": "different"}):
        with pytest.raises(CommandFailure):
            remote_show(root, "example", request_id, {**identity, **change})
    with pytest.raises(CommandFailure):
        remote_show(root, "example", request_id[:8], identity)
    with pytest.raises(CommandFailure):
        remote_show(root, "example", request_id, identity, recipient="bot:example/manager")
    with monkeypatch.context() as other:
        other.setattr(operation_context, "_local_operator_alias", lambda: "human:other")
        assert "message" not in _call(capsys, root, "request", "show", request_id)["data"]
        with pytest.raises(CommandFailure):
            remote_show(root, "example", request_id, identity)

    from claudlobby import message_context
    current = message_context.resolve_message_route
    with monkeypatch.context() as moved:
        def reroute(*args, **kwargs):
            route = current(*args, **kwargs)
            return replace(route, peer_destination=replace(route.peer_destination, socket="changed"))
        moved.setattr(message_context, "resolve_message_route", reroute)
        with pytest.raises(CommandFailure):
            remote_show(root, "example", request_id, identity)
    original = message_observation.receipt
    with monkeypatch.context() as stale:
        def mismatched(*args, **kwargs):
            return replace(original(*args, **kwargs), message_id="another-message")
        stale.setattr(message_observation, "receipt", mismatched)
        with pytest.raises(CommandFailure):
            remote_show(root, "example", request_id, identity)

    def unavailable(*args, **kwargs):
        raise MessageUnavailableError("offline")
    monkeypatch.setattr(message_observation, "receipt", unavailable)
    assert remote_show(root, "example", request_id, identity) == {
        **summary, "receipt_observation": "unavailable", "integrity_verdict": "unknown",
        "confirmed": False}
    with monkeypatch.context() as offline:
        from claudlobby import operation_context, request_queries

        def no_plane(*args, **kwargs):
            raise sqlite3.OperationalError("offline")

        offline.setattr(operation_context, "connect_ro", no_plane)
        offline.setattr(request_queries, "connect_ro", no_plane)
        retained = remote_show(root, "example", request_id, identity, recipient=peer)
        assert retained == {**summary, "recording_proof": "unknown", "receipt_observation": "unavailable",
                            "integrity_verdict": "unknown", "confirmed": False}
        with pytest.raises(CommandFailure):
            remote_show(root, "example", request_id, identity, recipient="bot:example/manager")
    assert len(calls) == 1 and _counts(root) == before
