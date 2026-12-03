"""Exercise the managed read-entry route with signed tickets and private state."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import sys
from time import time
from types import SimpleNamespace
import hashlib
import json
from uuid import uuid4

import jwt
from fastapi.testclient import TestClient

from claudlobby.plane import owner_connector_observation, owner_managed_attachment as managed, workspace_membership as membership
from claudlobby.plane.owner_connector_observation import CarrierStatus
from claudlobby.preinstall.workspace_holder_provisioning import ManagedConsentConfig
from tests.test_owner_workspace_attachment import carrier
from tests.test_plane_workspace_assertion import profile


def _setup(carrier, monkeypatch):
    root, _, workspace, _, proof, _, policy = carrier
    directory = root / "managed"
    directory.mkdir(mode=0o700)
    origin = "https://dedicated.example.test"
    config = ManagedConsentConfig(**workspace, operational_origin=policy.operational_origin, entry_origin=origin)
    monkeypatch.setattr(managed, "CONNECTOR_STATE", directory)
    for module in (managed, owner_connector_observation):
        monkeypatch.setattr(module, "_BINARY", sys.executable)

    async def keys(self, ticket):
        assert self.url == policy.issuer + "/api/auth/jwks"
        from claudlobby.commands.owner_workspace_attachment import _keys
        return _keys(policy.issuer, ticket)

    monkeypatch.setattr(managed.WorkspaceKeyset, "get", keys)
    daemon = (1, 2, 3)
    fresh = CarrierStatus(daemon, "NeedsLogin", None, None, False, False, None, "")
    native = [fresh]
    events = []
    approval = "https://login.tailscale.com/a/fixture"
    approval_digest = hashlib.sha256(approval.encode("ascii")).hexdigest()

    def status():
        async def observe():
            events.append("status")
            return native[0]

        # Like the native observer, the synchronous public function owns its loop.
        return asyncio.run(observe())

    def login(*, start=False, carrier, before_start=None):
        assert carrier
        if start:
            events.append("start")
            before_start(daemon)
            claim = json.loads((directory / "managed-attachment.json").read_text())
            assert claim["daemon"] == list(daemon) and claim["approval_sha256"] is None
            native[0] = replace(fresh, pending_approval_sha256=approval_digest)
        if native[0].pending_approval_sha256:
            return "approval", approval
        return "new", None

    monkeypatch.setattr(managed, "carrier_status", status)
    monkeypatch.setattr(managed, "connector_login_offer", login)

    def request(client, *, empty=False, signed=None, nonce=None, **changes):
        signed = signed or proof(**{"aud": origin + managed.ENROLLMENT_PATH, **changes})
        headers = {"Origin": policy.issuer, "X-Claudlobby-Workspace-Access": signed["ticket"]}
        body = {} if empty else {"json": {"response": nonce if nonce is not None else signed["response"]}}
        return client.post(managed.ENROLLMENT_PATH, headers=headers, **body), signed

    async def local_membership(resolver, node, socket):
        events.append("inventory")
        assert node == native[0].node and socket == managed.CONNECTOR_SOCKET
        return [{"name": "fixture", "os": "Linux", "availability": "online",
                 "peer_id": "nFixture", "dns_name": "fixture.test.ts.net", "setup_eligible": True}]

    monkeypatch.setattr(managed, "native_membership", local_membership)
    monkeypatch.setattr(membership, "native_membership", local_membership)

    def entry(*, trusted=True, **scope):
        selection = replace(config, **scope)
        def require_current():
            if not trusted:
                raise ValueError("custody changed")

        holder = SimpleNamespace(config=selection, require_current=require_current)
        return TestClient(managed.ManagedConsentEntry(holder), base_url=origin)

    return entry, request, native, events, fresh, approval, directory


def test_managed_entry_denies_other_scope_and_resumes_pending_consent(carrier, monkeypatch):
    entry, request, native, events, fresh, approval, directory = _setup(carrier, monkeypatch)
    with entry() as client:
        for invalid in ({"workspace_id": str(uuid4())}, {"sub": str(uuid4())},
                        {"aud": "https://foreign.example.test" + managed.ENROLLMENT_PATH},
                        {"nonce": "X" * 43},
                        {"iat": int(time()) - 120, "nbf": int(time()) - 120, "exp": int(time()) - 1}):
            assert request(client, **invalid)[0].status_code == 403
        assert events == [] and not list(directory.iterdir())
        result, first = request(client)
        assert result.json() == {"state": "approval", "approval_url": approval}
        assert request(client, empty=True, signed=first)[0].status_code == 403

    with entry() as client:
        assert request(client)[0].json() == {"state": "approval", "approval_url": approval}
        assert events.count("start") == 1
    assert (directory / "managed-attachment.json").stat().st_mode & 0o777 == 0o600


def test_managed_consent_never_adopts_unclaimed_pending_or_restarts_unknown_start(carrier, monkeypatch):
    entry, request, native, events, fresh, approval, directory = _setup(carrier, monkeypatch)
    with entry() as client:
        native[0] = replace(fresh, pending_approval_sha256="a" * 64)
        assert request(client)[0].status_code == 403
        native[0] = replace(fresh, state="Running", online=True, user="1001", node="nNativeCarrier")
        assert request(client)[0].status_code == 403
        assert "start" not in events
        native[0] = fresh

        def interrupted(*, start=False, carrier, before_start=None):
            if start:
                events.append("start")
                before_start(fresh.daemon)
                raise OSError
            return "new", None

        monkeypatch.setattr(managed, "connector_login_offer", interrupted)
        assert request(client)[0].status_code == 503

    with entry() as client:
        assert request(client)[0].status_code == 503

        # Even if the provider later reports the original attempt's link, the
        # crashed listener never witnessed and saved it.
        native[0] = replace(fresh, pending_approval_sha256=hashlib.sha256(approval.encode("ascii")).hexdigest())
        monkeypatch.setattr(managed, "connector_login_offer", lambda **_: ("approval", approval))
        assert request(client)[0].status_code == 403
        assert json.loads((directory / "managed-attachment.json").read_bytes())["approval_sha256"] is None
        assert events.count("start") == 1
        native[0] = replace(fresh, state="Running", online=True, user="1001", node="nNativeCarrier")
        assert request(client)[0].status_code == 403
        native[0] = replace(native[0], daemon=(4, 5, 6))
        assert request(client)[0].status_code == 403


def test_a_second_valid_provisioning_cannot_claim_the_same_native_member(carrier, monkeypatch):
    entry, request, native, events, fresh, approval, _ = _setup(carrier, monkeypatch)
    with entry() as client:
        assert request(client)[0].json() == {"state": "approval", "approval_url": approval}
    foreign_workspace = str(uuid4())
    native[0] = fresh
    with entry(workspace_id=foreign_workspace) as foreign:
        assert request(foreign, workspace_id=foreign_workspace)[0].status_code == 403
    assert events.count("start") == 1


def test_running_profile_without_trusted_custody_cannot_seal_or_redeem(carrier, monkeypatch):
    entry, request, native, events, fresh, approval, directory = _setup(carrier, monkeypatch)
    with entry() as client:
        result, signed = request(client)
        assert result.json() == {"state": "approval", "approval_url": approval}
    claim_path = directory / "managed-attachment.json"
    claim = claim_path.read_bytes()
    native[0] = replace(fresh, state="Running", online=True, user="1001", node="nUnlinkedProfile")
    with entry(trusted=False) as client:
        assert request(client)[0].status_code == 403
        assert request(client, empty=True, signed=signed)[0].status_code == 403
    assert claim_path.read_bytes() == claim
    assert events.count("start") == 1


def test_original_approval_redeems_and_reads_the_same_member_after_reload(carrier, profile, monkeypatch):
    entry, request, native, events, fresh, approval, _ = _setup(carrier, monkeypatch)
    policy = carrier[-1]
    with entry() as client:
        assert request(client)[0].json() == {"state": "approval", "approval_url": approval}

    native[0] = replace(fresh, state="Running", online=True, user="1001", node="nNativeCarrier")
    with entry() as client:
        staged, signed = request(client)
        assert staged.json() == {"state": "staged"}
        redeemed = request(client, empty=True, signed=signed)[0]
        assert redeemed.status_code == 200 and redeemed.json()["response"] == signed["response"]

    current = True

    async def introspect(self, ticket):
        if not current:
            raise managed.AccessDenied("workspace_attachment_denied")

    monkeypatch.setattr(membership.AttachmentIntrospection, "__call__", introspect)
    native[0] = replace(native[0], daemon=(4, 5, 6))

    def read(client, **changes):
        now = profile[3]["iat"]
        ticket = jwt.encode({
            "iss": policy.issuer, "sub": policy.subject, "workspace_id": policy.workspace_id,
            "attachment_id": policy.attachment_id, "generation": policy.attachment_generation,
            "aud": str(client.base_url).rstrip("/") + membership.PATH, "purpose": membership.PURPOSE,
            "iat": now, "nbf": now, "exp": now + 30, "jti": str(uuid4()), **changes,
        }, profile[0], algorithm="EdDSA", headers={"kid": profile[1]["kid"]})
        return client.get(membership.PATH, headers={"Origin": policy.issuer, "Authorization": "Bearer " + ticket})

    with entry() as client:
        inventories = events.count("inventory")
        directory = read(client)
        assert events.count("inventory") == inventories + 1
        assert directory.status_code == 200, directory.text
        assert directory.json()["peers"][0]["peer_id"] == "nFixture"
        assert read(client, sub=str(uuid4())).status_code == 403
        current = False
        assert read(client).status_code == 403
        current = True
        original = native[0]
        native[0] = replace(original, node="nReplacement")
        assert request(client, empty=True, signed=signed)[0].status_code == 403
        assert read(client).status_code == 403
        native[0] = replace(original, state="Stopped")
        assert read(client).status_code == 403
        native[0] = replace(original, online=False)
        assert read(client).status_code == 503
    assert events.count("start") == 1



def test_new_challenge_renews_the_bound_member_after_receipt_expires(carrier, profile, monkeypatch):
    entry, request, native, events, fresh, approval, directory = _setup(carrier, monkeypatch)
    expires = profile[3]["iat"] + 20
    with entry() as client:
        assert request(client)[0].json() == {"state": "approval", "approval_url": approval}
        native[0] = replace(fresh, state="Running", online=True, user="1001", node="nNativeCarrier")
        staged, old = request(client, exp=expires)
        assert staged.json() == {"state": "staged"}
        assert request(client)[0].json() == {"state": "pending"}
        monkeypatch.setattr(managed, "time", lambda: expires + 1)
        staged, renewed = request(client)
        assert staged.json() == {"state": "staged"}
        assert request(client, empty=True, signed=old)[0].status_code == 403
        assert request(client, empty=True, signed=renewed)[0].status_code == 200
        durable = (directory / "managed-attachment.json").read_text()
        assert approval not in durable and renewed["ticket"] not in durable
    assert events.count("start") == 1


def test_another_pending_approval_on_the_same_daemon_cannot_be_reused(carrier, monkeypatch):
    entry, request, native, events, fresh, approval, _ = _setup(carrier, monkeypatch)
    with entry() as client:
        assert request(client)[0].json() == {"state": "approval", "approval_url": approval}
    other = "https://login.tailscale.com/a/another"
    native[0] = replace(fresh, pending_approval_sha256=hashlib.sha256(other.encode("ascii")).hexdigest())
    monkeypatch.setattr(managed, "connector_login_offer", lambda **_: ("approval", other))
    with entry() as client:
        assert request(client)[0].status_code == 403
    native[0] = replace(fresh, state="Running", online=True, user="1001", node="nReplacement")
    with entry() as client:
        assert request(client)[0].status_code == 403
    assert events.count("start") == 1



def test_replacement_observed_during_final_check_invalidates_the_claim(carrier, monkeypatch):
    entry, request, native, _, fresh, approval, _ = _setup(carrier, monkeypatch)
    with entry() as client:
        assert request(client)[0].json() == {"state": "approval", "approval_url": approval}
        original = replace(fresh, state="Running", online=True, user="1001", node="nNativeCarrier")
        native[0] = original

        async def replacement(*_args):
            native[0] = replace(fresh, pending_approval_sha256="a" * 64)

        monkeypatch.setattr(managed, "native_membership", replacement)
        assert request(client)[0].status_code == 403
        native[0] = original
        assert request(client)[0].status_code == 403


def test_in_flight_login_only_reports_pending_for_the_same_binding(carrier, monkeypatch):
    entry, request, _, events, _, approval, _ = _setup(carrier, monkeypatch)
    original_login = managed.connector_login_offer
    starting, resume = Event(), Event()

    def blocked_login(**arguments):
        if arguments.get("start"):
            starting.set()
            assert resume.wait(5)
        return original_login(**arguments)

    monkeypatch.setattr(managed, "connector_login_offer", blocked_login)
    with entry() as client, ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(request, client)
        try:
            assert starting.wait(5)
            same_binding, _ = request(client)
            assert same_binding.status_code == 200
            assert same_binding.json() == {"state": "pending"}
            changed, _ = request(client, attachment_generation=str(uuid4()))
            assert changed.status_code == 403
        finally:
            resume.set()
        result, _ = first.result(timeout=5)
        assert result.json() == {"state": "approval", "approval_url": approval}
    assert events.count("start") == 1
