import asyncio
from dataclasses import replace
import json
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import pytest

from claudlobby.plane.owner_access import AccessUnavailable
from claudlobby.plane.owner_read_entry import ExpectedEntryTicket, PREFIX, WorkspaceReadEntry, WorkspaceReadEntryConfig
from claudlobby.plane import workspace_membership as view


def test_workspace_peer_projection_keeps_linux_return_targets_and_qualifies_setup_separately():
    def peer(name, platform, **details):
        info = {"Hostname": name, "OS": platform}
        if ssh_keys := details.pop("ssh_keys", None):
            info["sshHostKeys"] = ssh_keys
        return {"Hostinfo": info, "Addresses": ["192.0.2.5/32"], "User": 42, **details}

    observed = {"Cached": False, "SelfNode": {"StableID": "nMember", "MachineAuthorized": True, "User": 42}, "Peers": [
        peer("online-linux", "linux", ssh_keys=["fixture"], Online=True, StableID="nLinux"),
        peer("offline-mac", "macOS", Online=False, StableID="nOffline"),
        peer("unknown-mac", "macOS", StableID="nUnknown"),
        peer("missing-ssh", "linux", Online=True, StableID="nReturn", Name="Missing-SSH.FIXTURE.TS.NET."),
        peer("invalid-ssh", "linux", Online=True, ssh_keys=[1], StableID="nInvalid"),
        peer("unconfirmed", "macOS", Online=True, StableID="wrong-shape", Name="invalid_alias.example.test."),
        peer("windows", "windows", Online=True),
        peer("expired", "macOS", Online=True, Expired=True),
        peer("untrusted%alias", "macOS", Online=True),
    ]}
    assert view._peers(observed, "nMember") == [
        {"name": "invalid-ssh", "os": "linux", "availability": "online", "peer_id": "nInvalid",
         "dns_name": None, "setup_eligible": False},
        {"name": "missing-ssh", "os": "linux", "availability": "online", "peer_id": "nReturn",
         "dns_name": "missing-ssh.fixture.ts.net", "setup_eligible": False},
        {"name": "offline-mac", "os": "macOS", "availability": "offline", "peer_id": "nOffline",
         "dns_name": None, "setup_eligible": False},
        {"name": "online-linux", "os": "linux", "availability": "online", "peer_id": "nLinux",
         "dns_name": None, "setup_eligible": True},
        {"name": "unconfirmed", "os": "macOS", "availability": "online", "peer_id": None,
         "dns_name": None, "setup_eligible": False},
        {"name": "unknown-mac", "os": "macOS", "availability": "unknown", "peer_id": "nUnknown",
         "dns_name": None, "setup_eligible": False},
    ]


def test_duplicate_display_names_stay_separate_only_with_exact_dns_and_provider_ids():
    base = {"Hostinfo": {"Hostname": "fixture", "OS": "macOS"}, "Online": True, "Addresses": ["127.0.0.1/32"],
            "User": 42}
    observed = {"Cached": False, "SelfNode": {"StableID": "nMember", "MachineAuthorized": True, "User": 42}, "Peers": [
        {**base, "Name": "fixture.second.ts.net.", "StableID": "nSecond"},
        {**base, "Name": "fixture.first.ts.net.", "StableID": "nFirst"},
    ]}
    assert view._peers(observed, "nMember") == [
        {"name": "fixture", "os": "macOS", "availability": "online", "peer_id": "nFirst",
         "dns_name": "fixture.first.ts.net", "setup_eligible": True},
        {"name": "fixture", "os": "macOS", "availability": "online", "peer_id": "nSecond",
         "dns_name": "fixture.second.ts.net", "setup_eligible": True},
    ]
    for name in ("192.0.2.2", "::1", "fixture.invalid.", "fixture.ts.net:443", "*.ts.net."):
        assert view._canonical_dns(name) is None


@pytest.mark.parametrize("platform", ["linux", "macOS"])
@pytest.mark.parametrize("member,peer,eligible", [
    ({"User": 1}, {"User": 1}, True),
    ({"User": 1}, {"User": 1, "Tags": []}, True),
    ({"User": 1}, {"User": 2}, False),
    ({"User": 1}, {"User": 1, "Tags": ["tag:fixture"]}, False),
    ({}, {"User": 1}, False),
    ({"User": 1}, {}, False),
    ({"User": 0}, {"User": 0}, False),
    ({"User": True}, {"User": 1}, False),
    ({"User": 1}, {"User": True}, False),
    ({"User": 1}, {"User": "1"}, False),
    ({"User": 1}, {"User": 1, "Tags": None}, False),
    ({"User": 1}, {"User": 1, "Tags": ""}, False),
    ({"User": 2**63}, {"User": 2**63}, False),
])
def test_visible_peer_setup_requires_same_native_owner_and_no_tags(platform, member, peer, eligible):
    observed = {
        "Cached": False,
        "SelfNode": {"StableID": "nMember", "MachineAuthorized": True, **member},
        "Peers": [{"Hostinfo": {"Hostname": "fixture", "OS": platform, "sshHostKeys": ["fixture"]},
                   "Online": True, "StableID": "nFixture", **peer}],
    }
    assert view._peers(observed, "nMember") == [
        {"name": "fixture", "os": platform, "availability": "online", "peer_id": "nFixture",
         "dns_name": None, "setup_eligible": eligible},
    ]


@pytest.mark.parametrize("change", ["cached", "identity", "too_many"])
def test_unknown_visibility_refuses_cached_wrong_identity_or_overflow(change):
    observed = {"Cached": change == "cached", "SelfNode": {
        "StableID": "nOther" if change == "identity" else "nMember", "MachineAuthorized": True},
        "Peers": [{}] * (view.MAX_PEERS + 1 if change == "too_many" else 0)}
    with pytest.raises(AccessUnavailable, match="workspace_visibility_unknown"):
        view._peers(observed, "nMember")


def test_native_explicit_empty_slice_is_visible_but_missing_or_locked_map_is_unknown():
    observed = {"Cached": False, "SelfNode": {"StableID": "nMember", "MachineAuthorized": True}, "Peers": None}
    assert view._peers(observed, "nMember") == []
    with pytest.raises(AccessUnavailable):
        view._peers({**observed, "TKAEnabled": True}, "nMember")
    del observed["Peers"]
    with pytest.raises(AccessUnavailable):
        view._peers(observed, "nMember")


@pytest.fixture
def receiver(monkeypatch, tmp_path):
    origin, service = "https://shell.example", "https://network.example"
    scope = view.Attachment(origin, str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4()), service)
    key = Ed25519PrivateKey.generate()
    kid = str(uuid4())
    public = json.loads(jwt.algorithms.OKPAlgorithm.to_jwk(key.public_key()))
    keyset = json.dumps({"keys": [{**public, "kid": kid, "alg": "EdDSA"}]}).encode()
    calls, provider = [], []
    statuses = []

    class Keys:
        async def get(self, ticket):
            return keyset

    def introspection(request):
        calls.append(request)
        return httpx.Response(statuses.pop(0), headers={"Cache-Control": "private, no-store",
                                                      "Set-Cookie": "fixture=cannot-leak"})

    async def native(*args):
        provider.append(args)
        return [{"name": "fixture", "os": "macOS", "availability": "online",
                 "peer_id": "nFixture", "dns_name": "fixture.test.ts.net", "setup_eligible": True}]

    monkeypatch.setattr(view, "native_membership", native)
    app = view.WorkspaceMembership(scope, tailscale_binary=None, daemon_socket=tmp_path / "daemon.sock",
        stable_node="nFixture", keys=Keys(), resolver=object(),
        introspection=view.AttachmentIntrospection(origin, transport=httpx.MockTransport(introspection)))

    def ticket(**changes):
        now = int(time.time())
        return jwt.encode({"iss": origin, "sub": scope.subject, "workspace_id": scope.workspace_id,
            "attachment_id": scope.attachment_id, "generation": scope.generation, "aud": service + view.PATH,
            "purpose": view.PURPOSE, "iat": now, "nbf": now, "exp": now + 30, "jti": str(uuid4()), **changes},
            key, algorithm="EdDSA", headers={"kid": kid})

    def call(method="GET", *, url=view.PATH, headers=None, mounted=None):
        async def send():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mounted or app), base_url=service) as client:
                return await client.request(method, url, headers=headers if headers is not None
                                            else {"Origin": origin, "Authorization": "Bearer " + ticket()})
        return asyncio.run(send())

    call.app = app
    return scope, ticket, call, calls, provider, statuses


@pytest.mark.parametrize("session_claim", [{}, {"sid": "abcde123-0000-4000-8000-000000000001"}])
def test_exact_workspace_http_read_rechecks_fixed_issuer_and_never_forwards_browser_headers(receiver, session_claim):
    scope, ticket, call, checks, native_reads, statuses = receiver
    statuses.extend((204, 204))
    auth = "Bearer " + ticket(**session_claim)
    response = call(headers={"Origin": scope.issuer, "Authorization": auth})
    assert response.status_code == 200
    assert response.headers["Access-Control-Allow-Origin"] == scope.issuer
    assert response.json() == {"peers": [{"name": "fixture", "os": "macOS", "availability": "online",
                 "peer_id": "nFixture", "dns_name": "fixture.test.ts.net", "setup_eligible": True}]}
    assert len(native_reads) == 1 and len(checks) == 2
    for request in checks:
        assert request.method == "HEAD" and str(request.url) == scope.issuer + view.INTROSPECTION_PATH
        assert request.headers["Authorization"] == auth
        assert not request.content and "cookie" not in request.headers and "origin" not in request.headers


@pytest.mark.parametrize("changed", ["sub", "workspace_id", "attachment_id", "generation", "aud", "purpose"])
def test_signed_wrong_identity_refuses_before_any_issuer_or_native_read(receiver, changed):
    scope, ticket, call, checks, native_reads, _ = receiver
    response = call(headers={"Origin": scope.issuer, "Authorization": "Bearer " + ticket(**{changed: str(uuid4())})})
    assert response.status_code == 403 and not checks and not native_reads


@pytest.mark.parametrize("changes", [{"sid": None}, {"sid": 1}, {"sid": "ABCDe123-0000-4000-8000-000000000001"},
    {"sid": "not-a-session-id"}, {"sid": "abcde123-0000-4000-8000-000000000001", "extra": True}])
def test_directory_refuses_invalid_session_claim_or_extra_fields(receiver, changes):
    scope, ticket, call, checks, native_reads, _ = receiver
    response = call(headers={"Origin": scope.issuer, "Authorization": "Bearer " + ticket(**changes)})
    assert response.status_code == 403 and not checks and not native_reads


@pytest.mark.parametrize("checks_http,expected,provider_count", [
    ([403], 403, 0), ([204, 403], 403, 1), ([302], 503, 0), ([503], 503, 0), ([204, 503], 503, 1),
])
def test_withdrawal_or_unavailable_introspection_never_publishes_peer_results(receiver, checks_http, expected, provider_count):
    _, _, call, checks, native_reads, statuses = receiver
    statuses.extend(checks_http)
    response = call()
    assert response.status_code == expected and "peers" not in response.json()
    assert len(checks) == len(checks_http) and len(native_reads) == provider_count


def test_preflight_exact_origin_and_method_and_unrecognized_path_never_calls_provider(receiver):
    scope, _, call, checks, native_reads, _ = receiver
    preflight = {"Origin": scope.issuer, "Access-Control-Request-Headers": "authorization",
                 "Access-Control-Request-Method": "GET"}
    result = call("OPTIONS", headers=preflight)
    assert result.status_code == 204 and result.headers["Access-Control-Allow-Origin"] == scope.issuer
    assert "Access-Control-Allow-Credentials" not in result.headers
    assert call("OPTIONS", headers={**preflight, "Origin": "https://other.example"}).status_code == 403
    assert call("OPTIONS", headers={**preflight, "Access-Control-Request-Headers": "authorization,x-other"}).status_code == 403
    assert call("POST", headers={"Origin": scope.issuer}).status_code == 405
    assert call("HEAD").status_code == 405
    assert call(url=view.PATH + "?other=1").status_code == 404
    assert not checks and not native_reads


def test_mount_preserves_one_listener_and_separates_shell_and_plane_origins(receiver):
    scope, ticket, call, checks, native_reads, statuses = receiver
    plane = "https://plane.example"
    config = WorkspaceReadEntryConfig(
        ExpectedEntryTicket(scope.issuer, scope.subject, scope.workspace_id, str(uuid4()), 1, plane, scope.service_origin),
        "https://fixture.ts.net", "host_" + "a" * 32, str(uuid4()), str(call.app.daemon_socket),
    )
    headers = {"Origin": scope.issuer, "Authorization": "Bearer " + ticket()}
    assert call(headers=headers, mounted=WorkspaceReadEntry(config)).status_code == 404
    mounted = WorkspaceReadEntry(config, membership=call.app)
    assert call(headers={**headers, "Origin": plane}, mounted=mounted).status_code == 403
    assert not native_reads and not checks
    statuses.extend((204, 204))
    assert call(headers=headers, mounted=mounted).status_code == 200
    preflight = {"Origin": plane, "Access-Control-Request-Method": "POST",
                 "Access-Control-Request-Headers": "content-type,x-claudlobby-owner,x-claudlobby-workspace-access"}
    result = call("OPTIONS", url=PREFIX + "challenge", headers=preflight, mounted=mounted)
    assert result.status_code == 204 and result.headers["Access-Control-Allow-Origin"] == plane
    assert call("OPTIONS", url=PREFIX + "challenge", headers={**preflight, "Origin": scope.issuer},
                mounted=mounted).status_code == 403

    with pytest.raises(ValueError):
        WorkspaceReadEntry(replace(config, connector_socket="/different/private.sock"), membership=call.app)
    with pytest.raises(ValueError):
        WorkspaceReadEntry(replace(config, ticket=replace(config.ticket, workspace_id=str(uuid4()))), membership=call.app)


@pytest.mark.parametrize(("before", "after", "socket_changed"), [
    (True, True, False), (False, True, False), (True, False, False), (True, None, False), (True, True, True),
])
def test_native_control_poll_continuity_distinguishes_stale_map_from_peer_offline(
        before, after, socket_changed, tmp_path, monkeypatch):
    sock = tmp_path / "daemon.sock"
    identities = iter(((1, 2, 3), (1, 2, 4 if socket_changed else 3)))
    monkeypatch.setattr(view, "_socket_identity", lambda _: next(identities))
    statuses = iter((before, after))
    recorded = []

    async def command(*args):
        recorded.append(args)
        if args[:2] == ("debug", "netmap"):
            return {"Cached": False, "SelfNode": {"StableID": "nMember", "MachineAuthorized": True},
                    "Peers": [{"Hostinfo": {"Hostname": "fixture", "OS": "macOS"}, "Online": False}]}
        return {"BackendState": "Running", "Self": {"ID": "nMember", "Online": next(statuses)}}

    async def realm():
        return None

    async def bounded(fn):
        return await fn()

    resolver = SimpleNamespace(socket_option="--socket=" + str(sock), _realm=realm, _command=command, _bounded=bounded)
    if before is True and after is True and not socket_changed:
        assert asyncio.run(view.native_membership(resolver, "nMember", sock)) == [
            {"name": "fixture", "os": "macOS", "availability": "offline",
             "peer_id": None, "dns_name": None, "setup_eligible": False}]
    else:
        with pytest.raises(AccessUnavailable, match="workspace_visibility_unknown"):
            asyncio.run(view.native_membership(resolver, "nMember", sock))
    assert recorded == [("status", "--json", "--peers=false"), ("debug", "netmap"),
                        ("status", "--json", "--peers=false")]
