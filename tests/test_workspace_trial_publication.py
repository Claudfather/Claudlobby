"""Fixture-only foreground Serve lifecycle; no daemon or external connection."""
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby.preinstall import workspace_trial_publication as pub
from claudlobby.plane import workspace_entry_preflight as pf


@pytest.mark.parametrize("scenario", ["expires", "conflict", "daemon", "entry_changed", "unknown_post",
                                       "profile_changed", "occupied_during_apply", "foreign_change", "owner_route_changed"])
@pytest.mark.parametrize("relay", [False, True])
def test_once_only_foreground_lease(monkeypatch, scenario, relay):
    dns = "owner.fixture.ts.net"
    owner = Path("/run/fixture/owner.sock")
    target = "/run/claudlobby-owner-1234.sock" if relay else str(owner)
    previous = {"TCP": {"443": {"HTTPS": True}}, "Web": {dns + ":443": {
        "Handlers": {"/": {"Proxy": "unix:" + target}}}}, "Foreground": {"foreign": {"TCP": {"8080": {"HTTP": True}}}}}
    current = deepcopy(previous)
    generation = (1, 2, 3, "4")
    approved = pf.Observation(("nFixture", "synthetic-key", dns), generation, '"original"', previous)
    now = [1]
    records, writes, checks = [], [], []
    session = "1234567890abcdef"
    request_id = str(uuid4())
    rejection = scenario != "expires"

    def inspect(path, *, relay_uid):
        assert path == owner and relay_uid == 1234
        pf._routes(current, dns, path, relay_uid=relay_uid)
        return approved

    @contextmanager
    def pinned(pin, uid, authority, unit):
        assert pin.name == request_id + ".sock" and (uid, authority) == (1234, dns + ":8443")
        def check():
            checks.append(1)
            if scenario == "entry_changed" and len(checks) > 1:
                raise pub.PublicationRefused("entry_listener_changed")
        check()
        yield check

    class Reply:
        status = 200
        def readline(self, limit):
            return (json.dumps({"SessionID": session}) + "\n").encode()

    @contextmanager
    def connection(end, expected_daemon):
        assert expected_daemon == generation and end > now[0]
        method = []
        def request(verb, path, body=None, headers=None):
            method.append(verb)
            if verb == "GET":
                assert path == "/localapi/v0/watch-ipn-bus?mask=2"
            else:
                assert path == "/localapi/v0/serve-config"
                assert headers["If-Match"] == approved.etag
                writes.append(1)
                if scenario == "conflict":
                    return
                current.update(json.loads(body))
                if scenario == "unknown_post":
                    raise TimeoutError
        reply = Reply()
        def response():
            if method == ["POST"] and scenario == "conflict":
                reply.status = 412
            return nullcontext(reply)
        try:
            yield SimpleNamespace(request=request, getresponse=response, sock=SimpleNamespace(dup=lambda: nullcontext(None))), generation
        finally:
            if method == ["GET"]:
                current["Foreground"].pop(session, None)

    def record(state, sid, pin_identity):
        assert pin_identity == (1, 2)
        assert sid == session
        records.append(state)
        if scenario == "occupied_during_apply" and state == "publishing":
            current["TCP"]["8443"] = {"HTTPS": True}
        if state == "published" and scenario == "foreign_change":
            current["Foreground"]["foreign"]["TCP"]["8443"] = {"HTTPS": True}

        if state == "published" and scenario == "owner_route_changed":
            alternate = str(owner) if relay else "/run/claudlobby-owner-1234.sock"
            current["Web"][dns + ":443"]["Handlers"]["/"]["Proxy"] = "unix:" + alternate

    monkeypatch.setattr(pub, "time", SimpleNamespace(monotonic=lambda: now[0],
                                                     sleep=lambda delay: now.__setitem__(0, now[0] + delay)))
    monkeypatch.setattr(Path, "lstat", lambda path: SimpleNamespace(st_dev=1, st_ino=2))
    monkeypatch.setattr(pub, "_wait_for_watch", lambda _, end: pub.time.sleep(min(1, end - now[0])))
    monkeypatch.setattr(pub, "_pinned_listener", pinned)
    monkeypatch.setattr(pf, "inspect_workspace_entry", inspect)
    monkeypatch.setattr(pf, "native_connection", connection)
    def read(endpoint, deadline):
        if scenario == "expires":
            now[0] += 0.2
            assert now[0] < deadline
        return (0 if scenario == "daemon" else generation, None,
                approved.node if endpoint.startswith("status") else deepcopy(current))
    monkeypatch.setattr(pf, "_get", read)
    monkeypatch.setattr(pf, "_node", lambda n: n)
    profile = lambda: not (scenario == "profile_changed" and records)
    with pytest.raises((pub.PublicationRefused, pf.PreflightRefused, TimeoutError)) if rejection else nullcontext():
        pub.run_publication(pf, owner, approved, 1234, None, profile, record, 4.1, request_id)
    assert len(writes) <= 1
    assert "foreign" in current["Foreground"] and session not in current["Foreground"]
    if scenario != "owner_route_changed":
        assert current["Web"] == previous["Web"]
    assert current["TCP"]["443"] == previous["TCP"]["443"]
    if not rejection:
        assert records == ["publishing", "published"] and current == previous
    if scenario in {"entry_changed", "profile_changed", "occupied_during_apply"}:
        assert not writes


def test_pinned_socket_cannot_follow_a_replaced_entry(monkeypatch, tmp_path):
    import os
    import socket
    import tempfile

    with tempfile.TemporaryDirectory(dir="/tmp") as scratch:
        base = Path(scratch)
        origin = base / "service"
        origin.mkdir(mode=0o700)
        entry = origin / "entry.sock"
        parent = base / "pinned"
        pin = parent / "receipt.sock"
        monkeypatch.setattr(pub, "_TRIAL_ENTRY", entry)
        monkeypatch.setattr(pub, "_TRIAL_PIN_DIR", parent)
        uid = os.getuid()
        monkeypatch.setattr(pub.os, "geteuid", lambda: 0)
        monkeypatch.setattr(pub, "_entry_generation", lambda _: ("fixture", 123))
        monkeypatch.setattr(pub, "_check_listener", lambda *_: None)
        with socket.socket(socket.AF_UNIX) as original, socket.socket(socket.AF_UNIX) as replacement:
            original.bind(str(entry))
            entry.chmod(0o600)
            original.listen()
            before = entry.stat()
            with pub._pinned_listener(pin, uid, "owner.fixture.ts.net:8443", None) as check:
                entry.unlink()
                replacement.bind(str(entry))
                assert os.path.samestat(before, pin.stat()) and not os.path.samestat(entry.stat(), pin.stat())
                with socket.socket(socket.AF_UNIX) as proof:
                    proof.connect(str(pin))
                    connected, _ = original.accept()
                    connected.close()
                with pytest.raises(pub.PublicationRefused, match="entry_listener_changed"):
                    check()
            assert not parent.exists() and entry.is_socket()


def test_sealed_system_receipt_starts_and_closes_its_own_watcher(monkeypatch):
    selection = {"uid": 123, "home": str(Path("/home") / "fixture"), "profile_id": "fixture", "node_key": "key"}
    record = {"selection": selection, "request_id": str(uuid4()),
              "proposal": {"kind": "workspace-entry-publish", "binding": {"profile_digest": "profile"},
                           "snapshot_digest": "snapshot", "entry_generation": ["invocation", 321], "max_seconds": pub.PUBLICATION_MAX_SECONDS}}
    record["dispatch"] = {"submitted_at": int(pub.time.time()) - 60}
    approved = SimpleNamespace(daemon=(1, 2, 3, "4"))
    observed = []
    def require(ok, reason):
        if not ok:
            raise pub.PublicationRefused(reason)
    for name, value in {
        "require": require, "binding": lambda *_: record["proposal"]["binding"],
        "publication_preflight": SimpleNamespace(_get=lambda *_: (approved.daemon, None, {"ID": "fixture"})),
        "digest": lambda _: "profile", "unit_state": lambda _: {"InvocationID": "invocation", "MainPID": "321"},
        "load": lambda _: record,
    }.items():
        monkeypatch.setattr(pub, name, value, raising=False)
    monkeypatch.setattr(pub, "publication_plan", lambda *_: record["proposal"])
    monkeypatch.setattr(pub, "_approved_observation", lambda _: approved)
    monkeypatch.setattr(pub, "_snapshot_digest", lambda _: "snapshot")
    monkeypatch.setattr(pub, "_publication_mark", lambda actual, *args: observed.append((actual, args)))
    def run(pf, owner, actual, uid, unit, held, save, until, req):
        assert pub.PUBLICATION_MAX_SECONDS - 63 < until - pub.time.monotonic() < pub.PUBLICATION_MAX_SECONDS - 59
        assert req == record["request_id"] and actual is approved and uid == selection["uid"]
        assert unit("fixture")["MainPID"] == "321" and held()
        save("published", "fixture-session", (1, 2))
        record["publication_stop"] = str(uuid4())
        held()
    monkeypatch.setattr(pub, "run_publication", run)
    ended = []
    monkeypatch.setattr(pub, "confirm_unpublication", lambda _pf, _path, _a, stable: ended.append(stable()))
    pub.publication_worker(record, None)
    assert ended == [True] and observed == [(record, ("published", "fixture-session", (1, 2)))]


@pytest.mark.parametrize("previous_state", ["running", "failed_partial"])
def test_existing_stop_can_only_be_observed_after_prior_worker_ends(monkeypatch, previous_state):
    import os
    target = {"request_id": str(uuid4()), "state": "active"}
    selected = {"home": "/fixture"}
    stop_id = str(uuid4())
    plan = {"kind": "workspace-entry-unpublish", "target": target}
    record = {"request_id": str(uuid4()), "proposal": plan, "selection": selected}
    earlier = {"proposal": plan, "selection": selected, "state": previous_state}
    original = {"proposal": {"native_identity": "identity"}, "state": "running", "publication_stop": stop_id}
    def read(key):
        return earlier if key == stop_id else original
    def require(value, code):
        if not value:
            raise pub.PublicationRefused(code)
    for name, fn in {
        "require": require, "load": read, "TERMINAL": {"failed_partial", "completed"},
        "unit_state": lambda _: {"LoadState": "not-found", "ActiveState": "inactive", "MainPID": "0"},
        "unit_name": str, "lock_store": lambda **_: os.open(os.devnull, os.O_RDONLY),
        "digest": lambda _: "identity", "save": lambda _: pytest.fail("stop must not be repeated"),
    }.items():
        monkeypatch.setattr(pub, name, fn, raising=False)
    monkeypatch.setattr(pub, "_current_publisher", lambda _: target)
    monkeypatch.setattr(pub, "require_unpublished", lambda: None)
    monkeypatch.setattr(pub, "_absence_observation", lambda _: SimpleNamespace(node=1, daemon=2))
    monkeypatch.setattr(pub.time, "sleep", lambda _: original.update(state="completed"))
    with pytest.raises(pub.PublicationRefused, match="publisher_changed") if previous_state == "running" else nullcontext():
        pub.publication_worker(record, None)



def test_idle_wait_drains_notifications_and_detects_closed_watcher():
    import socket
    reader, writer = socket.socketpair()
    with reader, writer:
        writer.sendall(b"fixture notification")
        pub._wait_for_watch(reader, pub.time.monotonic() + 0.05)
        reader.setblocking(False)
        with pytest.raises(BlockingIOError):
            reader.recv(1)
        writer.shutdown(socket.SHUT_WR)
        with pytest.raises(pub.PublicationRefused, match="native_watch_closed"):
            pub._wait_for_watch(reader, pub.time.monotonic() + 1)
