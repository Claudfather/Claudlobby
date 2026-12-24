"""The operator accepts only the observer's export of the live service ledger."""

import importlib
from pathlib import Path
import threading

import pytest


@pytest.fixture
def observer(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "harness/fleet-canary"))
    backend = importlib.import_module("backend")
    state = tmp_path / "state"
    exchange = tmp_path / "exchange"
    exchange.mkdir(mode=0o750)
    with backend.ThreadingHTTPServer(("127.0.0.1", 0), backend.Handler) as server:
        server.witness = backend.Witness(state, f"http://127.0.0.1:{server.server_port}/mcp")
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield backend, server.witness, state, exchange
        finally:
            server.shutdown()
            thread.join()
            for path in exchange.iterdir():
                if path.is_dir():
                    path.chmod(0o700)


def test_observer_handoff_binds_final_export_to_the_live_ledger(observer, monkeypatch):
    backend, service, state, exchange = observer
    initial, final = exchange / "initial", exchange / "final"
    backend.handoff(state, initial, final=False)
    with pytest.raises(ValueError, match="independent observer"):
        backend.observer_binding(initial, final=False)

    # Model the supervisor's UID for the unit test of the handoff protocol.
    monkeypatch.setattr(backend.os, "geteuid", lambda: exchange.stat().st_uid + 1)
    expected = backend.observer_binding(initial, final=False)
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "observe", "arguments": {"challenge": service.challenge}}}
    assert "result" in service.rpc(request, next(iter(service.principals.values())))
    with pytest.raises(ValueError, match="status differs"):
        backend.observer_binding(initial, final=False)
    backend.handoff(state, final, final=True)
    assert backend.observer_binding(final, final=True) == expected

    for name, contents, error in [
        ("sealed", b"", "invalid observer seal"),
        ("ledger.jsonl", b"", "status differs"),
    ]:
        member = final / name
        original = member.read_bytes()
        member.chmod(0o640)
        member.write_bytes(contents)
        member.chmod(0o440)
        with pytest.raises(ValueError, match=error):
            backend.observer_binding(final, final=True)
        member.chmod(0o640)
        member.write_bytes(original)
        member.chmod(0o440)


def test_observer_rejects_mutable_or_linked_handoff(observer, monkeypatch):
    backend, _, state, exchange = observer
    output = exchange / "initial"
    backend.handoff(state, output, final=False)
    monkeypatch.setattr(backend.os, "geteuid", lambda: exchange.stat().st_uid + 1)
    exchange.chmod(0o770)
    with pytest.raises(ValueError, match="independent observer"):
        backend.observer_binding(output, final=False)
    exchange.chmod(0o750)
    ready = output / "ready.json"
    ready.chmod(0o660)
    with pytest.raises(ValueError, match="invalid observer handoff member"):
        backend.observer_binding(output, final=False)
    output.chmod(0o750)
    ready.unlink()
    ready.symlink_to(state / "ready.json")
    output.chmod(0o550)
    with pytest.raises(ValueError, match="invalid observer handoff member"):
        backend.observer_binding(output, final=False)
