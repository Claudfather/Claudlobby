"""Exercise operator sends through both parsers and a real disposable Plane."""

from dataclasses import asdict
import json
import shlex
import sys
from uuid import UUID, uuid4

import pytest

from claudlobby import message_operations, pending_requests, remote_operator
from claudlobby.stdio_json import wire
from claudlobby.__main__ import main
from claudlobby.command_result import CommandResult
from claudlobby.commands import operator_stdio
from claudlobby.request_receipts import RequestStore
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_task_read_cli import active  # noqa: F401
from tests.test_message_write_cli import _human
from tests.test_plane_owner_messages import native_receiver


def _run(capsys, args, expected=0):
    assert main(["--json", *args]) == expected
    out = capsys.readouterr().out
    assert "private fixture payload" not in out
    return json.loads(out)


@pytest.fixture
def machines(active, monkeypatch, tmp_path, capsys):
    root, host = active
    _human(monkeypatch, host.installation)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(operator_stdio, "_local_operator_alias", lambda: "human:operator")
    monkeypatch.setattr(remote_operator, "confirm", lambda preview: True)
    monkeypatch.setattr(message_operations, "read_recipient_box", lambda *a, **k: None)
    sent = native_receiver(monkeypatch)
    frames = []

    def exchange(target, payload, extra_wait=0):
        frames.append(json.loads(payload))
        output = operator_stdio.serve(root, payload)
        result = CommandResult(True, "host.operator-stdio", None, None, output.data, None)
        return 0, wire(asdict(result))

    monkeypatch.setattr(remote_operator, "_ssh", exchange)
    _run(capsys, ["host", "add", "mini"])
    return root, frames, sent


def _send(root, remote, request_id=None):
    prefix = ["--host", "mini"] if remote else ["--root", str(root)]
    return [*prefix, "--fleet", "example", "message", "send", "--to", "worker",
            "--text", "private fixture payload", *(["--request-id", request_id] if request_id else [])]


@pytest.mark.parametrize("remote", [False, True])
def test_interactive_confirmation_precedes_id_and_success_clears_reference(machines, remote, monkeypatch, capsys):
    root, frames, sent = machines
    args = _send(root, remote)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    _run(capsys, args, 2)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    previews = []
    monkeypatch.setattr(remote_operator, "confirm", lambda prompt: previews.append(prompt))
    assert _run(capsys, args, 2)["request_id"] is None
    assert "human:operator" in previews[0] and "bot:example/worker" in previews[0]
    assert not sent and len(frames) == 1
    monkeypatch.setattr(remote_operator, "confirm", lambda prompt: True)
    result = _run(capsys, args)
    assert str(UUID(result["request_id"])) == result["request_id"]
    assert result["data"]["delivery"] == "received"
    assert len(sent) == 1 and not pending_requests._all()
    assert main(args) == 0
    assert "Request " in capsys.readouterr().out and len(sent) == 2


@pytest.mark.parametrize("recipient", ["worker", "example/worker"])
def test_remote_text_confirmation_gives_a_working_inspection_command(machines, capsys, recipient):
    root, frames, sent = machines
    request_id = str(uuid4())
    args = _send(root, True, request_id)
    args[args.index("--to") + 1] = recipient
    assert main(args) == 0
    lines = capsys.readouterr().out.splitlines()
    command, = [line.removeprefix("Verify with ") for line in lines if line.startswith("Verify with ")]
    argv = shlex.split(command)
    assert argv == [
        "claudlobby", "--host", "mini", "--fleet", "example", "request", "show", request_id]
    inspected = _run(capsys, argv[1:])
    assert inspected["data"]["message"]["confirmed"]
    assert len(sent) == 1 and not pending_requests._all()
    assert [frame["operation"] for frame in frames] == ["identity", "message.send", "request.show"]


def test_lost_reply_recovers_by_fresh_command_without_retransmission(machines, capsys, monkeypatch, tmp_path):
    root, frames, sent = machines
    exchange = remote_operator._ssh
    payload = tmp_path / "note.txt"
    payload.write_text("private fixture payload")

    def drop_reply(target, data, extra_wait=0):
        exchange(target, data)
        return 255, b""

    request_id = str(uuid4())
    args = _send(root, True, request_id)
    position = args.index("--text")
    args[position:position+2] = ["--file", str(payload)]
    monkeypatch.setattr(remote_operator, "_ssh", drop_reply)
    failure = _run(capsys, args, 5)
    assert failure["error"]["code"] == "delivery_unknown"
    assert request_id in failure["error"]["hint"]
    payload.unlink()
    assert str(payload) not in json.dumps(frames)
    assert len(sent) == 1
    monkeypatch.setattr(remote_operator, "_ssh", exchange)
    pending, = _run(capsys, ["request", "pending"])["data"]["items"]
    assert pending["request_id"] == request_id
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(remote_operator, "confirm", lambda prompt: pytest.fail("prompted before recovery"))
    _run(capsys, _send(root, True), 4)
    result = _run(capsys, shlex.split(pending["command"])[1:])
    message = result["data"]["message"]
    assert message["request_id"] == request_id
    assert message["recording"] == message["recording_proof"] == "committed"
    assert message["transport"] == "submitted"
    assert message["receipt_observation"] == "received"
    assert message["integrity_verdict"] == "delivered" and message["confirmed"] is True
    assert "route" not in json.dumps(result) and str(root) not in json.dumps(result)
    assert len(sent) == 1 and not pending_requests._all()
    assert [f["operation"] for f in frames] == ["identity", "message.send", "request.show"]


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("failure", ["pointer", "lock", "prepare", "reserve"])
def test_both_durable_stores_are_required(machines, capsys, monkeypatch, remote, failure):
    root, frames, sent = machines

    def unavailable(*args, **kwargs):
        raise OSError("private failure")

    target, method = {"pointer": (pending_requests, "_create"), "lock": (message_operations, "locked_request"),
                      "prepare": (RequestStore, "prepare"), "reserve": (RequestStore, "begin_native_attempt")}[failure]
    monkeypatch.setattr(target, method, unavailable)
    _run(capsys, _send(root, remote, str(uuid4())), 6 if failure == "pointer" else 4)
    assert not sent
    if failure == "pointer":
        assert len(frames) == 1


def test_lost_output_keeps_reference_and_conflicting_input_never_resends(machines, monkeypatch, capsys):
    root, frames, sent = machines
    args = _send(root, True, str(uuid4()))

    def broken():
        raise BrokenPipeError

    with monkeypatch.context() as patch:
        patch.setattr(sys.stdout, "flush", broken)
        with pytest.raises(BrokenPipeError):
            main(args)
    capsys.readouterr()
    pointer, = pending_requests._all()
    args[args.index("--text") + 1] = "changed payload"
    _run(capsys, args, 4)
    assert pending_requests._all() == [pointer] and len(sent) == 1


def test_remote_rejects_cross_fleet_retry_and_abbreviated_request(machines, capsys):
    root, frames, sent = machines
    args = _send(root, True, str(uuid4()))
    _run(capsys, args + ["--retry-uncertain"], 2)
    _run(capsys, _send(root, False, str(uuid4())) + ["--retry-uncertain"], 2)
    assert not pending_requests._all()
    args[args.index("worker")] = "other/worker"
    _run(capsys, args, 2)
    _run(capsys, ["--host", "mini", "--fleet", "example", "request", "show", "12345678"], 2)
    assert not sent and len(frames) == 1


@pytest.mark.parametrize("answer, approved", [(b"yes\n", True), (b"\x04", False)])
def test_confirmation_reads_only_a_controlling_terminal(answer, approved, monkeypatch):
    import io
    import os
    import pty
    import select
    from time import monotonic

    master, slave = pty.openpty()
    real_file = io.FileIO

    def controlling_terminal(path, mode):
        assert path == "/dev/tty" and mode == "r+"
        return real_file(os.dup(slave), mode)

    try:
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(io, "FileIO", controlling_terminal)
        os.write(master, answer)
        assert select.select([slave], [], [], 2)[0]
        assert remote_operator.confirm("Review fixture") is approved
        # A PTY can deliver the echoed answer before the prompt, in separate reads.
        deadline = monotonic() + 2
        output = bytearray()
        while b"Review fixture" not in output:
            remaining = deadline - monotonic()
            assert remaining > 0 and select.select([master], [], [], remaining)[0], output
            chunk = os.read(master, 8)  # Exercise a split prompt on every platform.
            assert chunk
            output.extend(chunk)
    finally:
        os.close(slave)
        os.close(master)


def test_pty_automation_supplies_its_own_id(machines, capsys, monkeypatch):
    root, _, sent = machines
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(remote_operator, "confirm", lambda *_: pytest.fail("unexpected prompt"))
    request_id = str(uuid4())
    result = _run(capsys, _send(root, True, request_id))
    assert result["request_id"] == request_id and len(sent) == 1


def test_local_recovery_names_the_original_launcher_and_refuses_replacement(
        machines, active, monkeypatch, capsys):
    root, frames, sent = machines
    request_id = str(uuid4())
    with monkeypatch.context() as patch:
        patch.setattr(sys.stdout, "flush", lambda: (_ for _ in ()).throw(BrokenPipeError()))
        with pytest.raises(BrokenPipeError):
            main(_send(root, False, request_id))
    capsys.readouterr()
    pointer, = pending_requests._all()
    launcher, *args = shlex.split(pointer.command)
    assert launcher == str(active[1].installation.cli)
    from claudlobby.command_result import CommandFailure
    with pytest.raises(CommandFailure, match="identity changed"):
        pending_requests.check_local_identity(launcher, "host_" + "1" * 32, "example", request_id)
    # The installed launcher always injects its own data root.
    result = _run(capsys, ["--root", str(root), *args])
    assert result["data"]["message"]["confirmed"]
    assert not pending_requests._all() and len(sent) == 1


@pytest.mark.parametrize("remote", [False, True])
def test_pending_uuid_never_authorizes_delivery_without_a_receipt(machines, monkeypatch, capsys, remote):
    root, frames, sent = machines
    args = _send(root, remote, str(uuid4()))

    def unavailable(*a, **kw):
        raise OSError("no destination preparation")

    with monkeypatch.context() as patch:
        patch.setattr(RequestStore, "prepare", unavailable)
        _run(capsys, args, 4)
    pointer, = pending_requests._all()
    args[args.index("--text") + 1] = "changed intent"
    _run(capsys, args, 4)
    assert not sent and pending_requests._all() == [pointer]


def test_second_alias_for_the_same_installation_cannot_bypass_pending(machines, monkeypatch, capsys):
    root, frames, sent = machines
    _run(capsys, ["host", "add", "other"])
    with monkeypatch.context() as patch:
        patch.setattr(remote_operator, "_ssh", lambda *args: (255, b""))
        _run(capsys, _send(root, True, str(uuid4())), 5)
    args = _send(root, True)
    args[1] = "other"
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(remote_operator, "confirm", lambda *_: pytest.fail("unexpected prompt"))
    assert "--host mini" in _run(capsys, args, 4)["error"]["hint"]
    assert not sent and len(frames) == 2


def test_direct_local_and_forwarded_inventory_agree_before_messaging(machines, capsys, monkeypatch):
    from claudlobby import directory_observations
    root, frames, sent = machines

    def observations(directory, targets, deadline, pool):
        return {(ctx.fleet.name, bot): pool.submit(lambda: ("ready", False)) for ctx, bot in targets}

    monkeypatch.setattr(directory_observations, "_sessions", observations)
    for command in (["fleet", "list"], ["bot", "list", "--running"]):
        results = []
        for prefix in (["--root", str(root)], ["--root", str(root), "--host", "local"], ["--host", "mini"]):
            data = _run(capsys, [*prefix, *command])["data"]
            assert data.pop("observed_at")
            for item in data["items"]:
                assert item.pop("host") == ("mini" if "mini" in prefix else "local")
                item.pop("observed_at", None)
            results.append(data)
        assert results[0] == results[1] == results[2]
    assert [frame["operation"] for frame in frames] == ["identity", "fleet.list", "bot.list"]
    assert not sent


def test_generated_request_read_does_not_consult_account_pointers(active, monkeypatch, capsys):
    from tests.test_message_write_cli import _generated
    root, host = active
    _generated(monkeypatch, root, host.installation)
    monkeypatch.setattr(pending_requests, "check_local_identity", lambda *a: pytest.fail("private account"))
    _run(capsys, ["--root", str(root), "--host", "local", "--fleet", "example",
                  "request", "show", str(uuid4())], 3)


@pytest.mark.parametrize("remote", [False, True])
def test_unknown_recipient_does_not_leave_a_new_pending_send(machines, capsys, remote):
    root, _, sent = machines
    args = _send(root, remote, str(uuid4()))
    args[args.index("--to") + 1] = "unpublished"
    assert _run(capsys, args, 3)["data"]["transport"] == "not_attempted"
    assert not sent and not pending_requests._all()


def test_preflight_refusal_does_not_retire_an_older_unknown_send(machines, capsys, monkeypatch):
    root, _, sent = machines
    args = _send(root, True, str(uuid4()))
    args[args.index("--to") + 1] = "unpublished"
    with monkeypatch.context() as patch:
        patch.setattr(remote_operator, "_ssh", lambda *args: (255, b""))
        _run(capsys, args, 5)
    original, = pending_requests._all()
    _run(capsys, args, 3)
    assert pending_requests._all() == [original] and not sent


def test_send_allows_compaction_native_and_repair_time(machines, capsys, monkeypatch):
    root, _, sent = machines
    exchange = remote_operator._ssh

    def staged(target, payload, extra_wait=0):
        # A healthy destination may need every stage before it confirms.
        for seconds in (5, 60, 30, 10, 15, 12, 15, 12):
            extra_wait -= seconds
            if extra_wait < 0:
                raise TimeoutError
        return exchange(target, payload)

    monkeypatch.setattr(remote_operator, "_ssh", staged)
    assert _run(capsys, _send(root, True, str(uuid4())))["data"]["delivery"] == "received"
    assert len(sent) == 1


def test_recovery_cannot_retire_a_replaced_pointer(machines, active, monkeypatch, capsys):
    from types import SimpleNamespace
    from claudlobby.commands import request_read

    root, _, sent = machines
    request_id = str(uuid4())
    with monkeypatch.context() as patch:
        patch.setattr(sys.stdout, "flush", lambda: (_ for _ in ()).throw(BrokenPipeError()))
        with pytest.raises(BrokenPipeError):
            main(_send(root, False, request_id))
    capsys.readouterr()
    original, = pending_requests._all()
    from claudlobby import request_queries
    read = request_queries.read_request
    replacement = None

    def replace_during_read(*args, **kwargs):
        nonlocal replacement
        result = read(*args, **kwargs)
        assert pending_requests.complete(original)
        fields = asdict(original)
        fields.pop("created_at")
        replacement, replay = pending_requests.reserve(**fields, implicit=False)
        assert not replay and replacement != original
        return result

    monkeypatch.setattr(request_queries, "read_request", replace_during_read)
    result = request_read.dispatch(SimpleNamespace(
        root=root, fleet="example", request_id=request_id, seed=False, operator_host="local"))
    assert result.data["message"]["confirmed"]
    result.after_flush()
    assert pending_requests._all() == [replacement] and len(sent) == 1


def test_show_after_pointer_cleanup_preserves_prefix_and_delivery_evidence(machines, capsys):
    root, frames, sent = machines
    request_id = str(uuid4())
    _run(capsys, _send(root, True, request_id))
    assert not _run(capsys, ["request", "pending"])["data"]["items"]
    lookup = ["--fleet", "example", "request", "show", request_id]
    proof = ("human:operator -> bot:example/worker  recording=committed  proof=committed  "
             "transport=submitted  receipt=received  integrity=delivered")
    assert main(["--host", "mini", *lookup]) == 0
    assert capsys.readouterr().out.splitlines() == [f"{request_id}  {proof}"]
    assert main(["--root", str(root), *lookup]) == 0
    local = capsys.readouterr().out.splitlines()
    assert local[0].startswith(request_id + "\tmessage.send/v")
    assert local[-1] == proof
    assert len(sent) == 1
    assert [f["operation"] for f in frames] == ["identity", "message.send", "request.show"]


@pytest.mark.parametrize(("argv", "terms"), [
    (["message", "send"], ("request pending", "original UUID", "Do not resend")),
    (["request", "show"], ("recording_proof", "data.message.confirmed", "integrity=delivered")),
    (["request", "pending"], ("without a host or fleet selector", "empty list cannot prove delivery")),
])
def test_recovery_help_is_offline(capsys, monkeypatch, argv, terms):
    monkeypatch.setattr(remote_operator, "_ssh", lambda *_: pytest.fail("help contacted destination"))
    with pytest.raises(SystemExit) as exc:
        main([*argv, "--help"])
    assert exc.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert all(term in help_text for term in terms)
