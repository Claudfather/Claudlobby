"""Exercise receipt inspect/apply/worker/status on synthetic Ubuntu and LocalAPI seams."""

from contextlib import contextmanager, nullcontext
from copy import deepcopy
import json
import os
import pytest
from pathlib import Path
import socket
import tempfile
from threading import Thread
import time
from types import SimpleNamespace
from uuid import uuid4

from tests.test_linux_system_preinstall import (
    approval,
    payload,
    root_fixture,
    selection,
)


def test_publish_and_remove_via_original_receipts(tmp_path, monkeypatch):
    m = payload()
    pf = m.publication_preflight
    real_inspect, real_bind, real_derive = m.inspect_plan, m.binding, m.derive_selection
    source, req, _ = root_fixture(m, tmp_path, monkeypatch, "workspace-entry-publish")
    m.inspect_plan, m.binding, m.derive_selection = real_inspect, real_bind, real_derive
    user = selection()
    user["uid"] = os.getuid() or 1001
    req["selection"]["uid"] = user["uid"]
    account = SimpleNamespace(
        pw_name=user["account"],
        pw_uid=user["uid"],
        pw_gid=user["gid"],
        pw_dir=user["home"],
        pw_shell="/bin/bash",
    )
    monkeypatch.setattr(m.pwd, "getpwnam", lambda _: account)
    monkeypatch.setattr(m.os, "geteuid", lambda: 0)
    monkeypatch.setattr(m.platform, "system", lambda: "Linux")
    monkeypatch.setattr(m.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(pf, "sys", SimpleNamespace(platform="linux"))
    real_bytes = Path.read_bytes
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda p: b"fixture-machine" if str(p) == "/etc/machine-id" else real_bytes(p),
    )
    real_read = Path.read_text

    def files(p, *a, **kw):
        if str(p) == "/etc/os-release":
            return 'ID=ubuntu\nVERSION_ID="24.04"\n'
        if str(p) == "/etc/machine-id":
            return "a" * 32
        return real_read(p, *a, **kw)

    monkeypatch.setattr(Path, "read_text", files)
    dns = "owner.fixture.ts.net"
    node = {
        "Version": "1.104.7-tfb3b9b296-g0651cc45e",
        "BackendState": "Running",
        "TUN": True,
        "Self": {
            "ID": "nFixture",
            "PublicKey": user["node_key"],
            "DNSName": dns + ".",
            "CapMap": {
                "https": None,
                "funnel": None,
                pf._CAP_PORTS + "?ports=8443": None,
            },
        },
        "CertDomains": [dns],
    }
    profile = {"ID": user["profile_id"]}
    owner = m._owner_sock(user)
    native = {
        "TCP": {"443": {"HTTPS": True}},
        "Web": {dns + ":443": {"Handlers": {"/": {"Proxy": "unix:" + str(owner)}}}},
    }
    original = deepcopy(native)
    generation = (1, 2, 3, "4")

    def get(endpoint, _):
        data = {
            "status": node,
            "status?peers=false": node,
            "profiles/current": profile,
            "serve-config": native,
        }
        return generation, '"fixture"', deepcopy(data[endpoint])

    class Control:
        identity = {"pid": 12, "start": "1"}

        def __call__(self, method, endpoint):
            assert method == "GET"
            _, etag, body = get(endpoint, 0)
            return 200, etag, body

    api = Control()
    monkeypatch.setattr(pf, "_get", get)
    session = "0123456789abcdef"
    writes = []

    @contextmanager
    def connect(end, daemon):
        assert daemon == generation

        class Client:
            def request(self, verb, path, body=None, headers=None):
                self.verb = verb
                if verb == "POST":
                    assert headers["If-Match"] == '"fixture"'
                    assert path == "/localapi/v0/serve-config"
                    native.update(json.loads(body))
                    writes.append(1)
                else:
                    assert path == "/localapi/v0/watch-ipn-bus?mask=2"

            def getresponse(self):
                return nullcontext(
                    SimpleNamespace(
                        status=200,
                        readline=lambda _: (
                            json.dumps({"SessionID": session}).encode() + b"\n"
                        ),
                    )
                )

        client = Client()
        client.sock = SimpleNamespace(dup=lambda: nullcontext(None))
        try:
            yield client, daemon
        finally:
            if client.verb == "GET":
                native.get("Foreground", {}).pop(session, None)
                if not native.get("Foreground"):
                    native.pop("Foreground", None)

    monkeypatch.setattr(pf, "native_connection", connect)
    monkeypatch.setattr(m, "_wait_for_watch", lambda *_: time.sleep(0.05))
    entry_unit = "claudlobby-workspace-read-entry.service"
    units = {
        entry_unit: {
            "LoadState": "loaded",
            "ActiveState": "active",
            "SubState": "running",
            "DropInPaths": "",
            "FragmentPath": "/etc/systemd/system/" + entry_unit,
            "InvocationID": "a" * 32,
            "MainPID": "321",
        }
    }
    gone = {"LoadState": "not-found", "ActiveState": "inactive", "MainPID": "0"}

    def command(argv, effect=False):
        if argv[0] == "/usr/bin/systemd-run":
            rid = argv[-1]
            units[m.unit_name(rid)] = {
                "LoadState": "loaded",
                "ActiveState": "active",
                "SubState": "running",
                "MainPID": str(os.getpid()),
                "InvocationID": rid.replace("-", ""),
            }
            return ""
        assert argv[:2] == [m.SYSTEMCTL, "show"]
        return "\n".join(f"{k}={v}" for k, v in units.get(argv[2], gone).items())

    monkeypatch.setattr(m, "native", command)
    monkeypatch.setattr(m, "UNIT_DIR", tmp_path)
    for name, unit_data in m.unit_plan(user).items():
        (tmp_path / name).write_bytes(unit_data)
        (tmp_path / name).chmod(0o644)
    finish_by = time.monotonic() + 12

    def health(pin, uid, pid, authority):
        assert pin.is_socket() and (uid, pid, authority) == (
            user["uid"],
            321,
            dns + ":8443",
        )
        if time.monotonic() > finish_by:
            raise TimeoutError("fixture cleanup")

    monkeypatch.setattr(m, "_check_listener", health)

    def action(verb, value):
        return m.execute(verb, value, source, api)

    def status(value):
        while time.monotonic() < finish_by:
            try:
                return action("status", {k: v for k, v in value.items() if k != "kind"})
            except m.Refusal as exc:
                if exc.code != "transition_busy":
                    raise
                time.sleep(0.01)
        raise TimeoutError("fixture status deadline")

    def work(value):
        rid = value["request_id"]
        os.environ["INVOCATION_ID"] = rid.replace("-", "")
        m.private_worker(rid, m.artifact_path(value["artifact_sha256"]), api)
        units[m.unit_name(rid)] = gone

    monkeypatch.setenv("INVOCATION_ID", "")
    with (
        tempfile.TemporaryDirectory(dir="/tmp") as scratch,
        socket.socket(socket.AF_UNIX) as listener,
    ):
        runtime = Path(scratch)
        folder = runtime / "entry"
        folder.mkdir(mode=0o700)
        entry = folder / "entry.sock"
        listener.bind(str(entry))
        entry.chmod(0o600)
        monkeypatch.setattr(m, "_TRIAL_ENTRY", entry)
        monkeypatch.setattr(m, "_TRIAL_PIN_DIR", runtime / "lease")
        plan = action("inspect", req)
        assert status(req)["observation"]["publication_state"] == "pending"
        dispatched = action("apply", approval(req, plan))
        assert dispatched["state"] == "dispatched" and "publication" not in dispatched
        outcomes = []

        def remove():
            try:
                while time.monotonic() < finish_by:
                    response = status(req)
                    if response["observation"]["publication_state"] == "published":
                        break
                    time.sleep(0.02)
                assert response["observation"] == {
                    "state": "running",
                    "receipt_state": "running",
                    "never_replay": True,
                    "publication_state": "published",
                }
                assert "publication" not in response["record"]
                uid = units[m.unit_name(req["request_id"])]["InvocationID"]
                units[m.unit_name(req["request_id"])]["InvocationID"] = "b" * 32
                assert status(req)["observation"]["publication_state"] == "unknown"
                units[m.unit_name(req["request_id"])]["InvocationID"] = uid
                stop = {
                    **req,
                    "kind": "workspace-entry-unpublish",
                    "request_id": str(uuid4()),
                }
                removal = action("inspect", stop)
                assert removal["proposal"]["target"]["request_id"] == req["request_id"]
                action("apply", approval(stop, removal))
                work(stop)
                assert status(stop)["observation"]["publication_state"] == "absent"
                outcomes.append(True)
            except BaseException as e:
                outcomes.append(e)

        actor = Thread(target=remove, daemon=True)
        actor.start()
        work(req)
        actor.join(14)
        assert outcomes == [True], repr(outcomes)
        assert status(req)["observation"]["publication_state"] == "absent"
        assert len(writes) == 1 and native == original

        # A stale pin after death precludes claiming absence even when native 8443 is empty.
        m._TRIAL_PIN_DIR.mkdir(mode=0o700)
        assert status(req)["observation"]["publication_state"] == "unknown"
        m._TRIAL_PIN_DIR.rmdir()
        for _ in range(2):
            gone_req = {
                **req,
                "kind": "workspace-entry-unpublish",
                "request_id": str(uuid4()),
            }
            clean = action("inspect", gone_req)
            assert clean["proposal"]["target"] == {"state": "absent"}
            assert clean["proposal"]["no_op"] is True
            done = action("apply", approval(gone_req, clean))
            assert (
                done["effect"] == "none_workspace_publication_absent"
                and "dispatch" not in done
            )
            assert status(gone_req)["observation"]["publication_state"] == "absent"
        native["TCP"]["8443"] = {"HTTPS": True}
        assert status(gone_req)["observation"]["publication_state"] == "unknown"
        assert status(req)["observation"]["publication_state"] == "unknown"

        with pytest.raises(m.Refusal) as refused:
            action("inspect", {**req, "request_id": str(uuid4())})
        assert refused.value.code == "occupied_8443"
