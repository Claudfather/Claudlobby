"""A paired person's connected session, for tests of what a session may do.

The website's signed statements are constructed directly and the local yes is the
store's own confirmation: no browser, issuer or network is involved.
"""
import asyncio
import json
from typing import NamedTuple
from uuid import uuid4

from fastapi.testclient import TestClient

from claudlobby.plane.owner_access import OwnerAccess, PrincipalRef, VerifiedReader
from claudlobby.plane.owner_action_authorization import ConnectedActionAuthorization
from claudlobby.plane.owner_browser import create_owner_browser_app
from claudlobby.plane.owner_workspace import WorkspaceBinding, link_code
from claudlobby.plane.owner_workspace_http import WorkspaceBootstrapConfig
from claudlobby.plane.session_assertion import SessionAttestation
from claudlobby.plane.workspace_assertion import WorkspaceAttestation
from tests.test_plane_two_fleets import _Sampler

OWNER = PrincipalRef("tailscale:controlplane.tailscale.com", "1001")
NEXT_OWNER = PrincipalRef(OWNER.namespace, "1002")
ISSUER = "https://accounts.example.test"
ORIGIN = "https://plane.example.test"
HOST = "https://host.example.test"
ACTIONS = "/api/owner/connected/actions/"


class Connected(NamedTuple):
    binding: WorkspaceBinding
    reader: VerifiedReader
    authorization: ConnectedActionAuthorization

    @property
    def token(self):
        return self.reader.token


def pair(access: OwnerAccess, principal: PrincipalRef = OWNER):
    challenge = access.begin_pairing(principal)
    return access.confirm_pairing(challenge.token, expected_principal=principal)


def issue(access: OwnerAccess, principal: PrincipalRef = OWNER, *, lent=False) -> VerifiedReader:
    """One more session for the workspace already linked; ``lent``: for a connection over the website's page."""
    store = access.connected()
    challenge = store.begin(principal, lent=lent)
    # Signed by the clock `issue` checks, after the challenge exists, as the website signs.
    now = int(access._now())
    attestation = SessionAttestation(challenge.expected, now, now + 120, str(uuid4()), lent)
    return VerifiedReader(principal, store.issue(attestation, principal).token)


def ask(access: OwnerAccess, person: PrincipalRef = OWNER, *, subject=None, workspace_id=None):
    """What a page does for a link: ask, have the website sign who asks, and hand that in."""
    workspace = access.workspace()
    challenge = workspace.begin(person, issuer=ISSUER, operational_origin=ORIGIN)
    # Signed by the clock `stage` checks, after the request exists, as a real website signs:
    # a time read before `begin` can fall a second behind the request on a real clock.
    now = int(access._now())
    return workspace.stage(WorkspaceAttestation(ISSUER, subject or str(uuid4()), workspace_id or str(uuid4()),
        challenge.owner.host_uid, challenge.nonce, ORIGIN, now, now + 120, str(uuid4())), person)


def code_of(proposal) -> str:
    """The eight digits its page shows for a staged request."""
    return link_code(proposal.digest, proposal.attestation.jti)


def open_for(access: OwnerAccess, person: PrincipalRef, **changed):
    """What the terminal does before `person` may ask for a link beside the connection that stands."""
    store = access.replacement()
    return store.open(person, **{"issuer": ISSUER, "operational_origin": ORIGIN,
                                 "expected": store.connection(), **changed})


def connect(access: OwnerAccess, owner) -> Connected:
    """Link one workspace to the paired owner and open a session for it."""
    workspace = access.workspace()
    workspace.initialize(expected_owner=owner)
    binding = workspace.confirm(expected_proposal=ask(access, owner.principal))
    access.connected().initialize(expected_owner=owner)
    return Connected(binding, issue(access, owner.principal),
                     ConnectedActionAuthorization(access, ISSUER, ORIGIN))


def renew(access: OwnerAccess, reader: VerifiedReader, owner) -> VerifiedReader:
    """Replace a session; the token in `reader` stops working."""
    session = access.connected().renew(reader.token, reader.principal,
        host_uid=owner.host_uid, operational_origin=ORIGIN)
    return VerifiedReader(reader.principal, session.token)


def session_headers(token):
    return {"Origin": ORIGIN, "Authorization": "Bearer " + token,
            "Content-Type": "application/json", "X-Claudlobby-Owner": "1"}


def owner_service(root, package, reader: VerifiedReader):
    """The service over `root` for one verified person, and a client that sends as the website does.

    The third value holds the person the verifier answers with, so a test can change it.
    """
    person = [reader.principal]

    async def verify(_scope):
        return person[0]

    app = create_owner_browser_app(root, verify_principal=verify, expected_origin=HOST,
        sampler=_Sampler([]), package=package, workspace_bootstrap=WorkspaceBootstrapConfig(ISSUER, ORIGIN))
    return app, TestClient(app, base_url=HOST, headers=session_headers(reader.token)), person


def post_action(client, action, payload, *, headers=None):
    """`payload` as JSON, or exactly the bytes given; `headers` replace the website's own."""
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return client.post(ACTIONS + action, content=body, headers=headers or {})


async def raw_http(app, path, *, headers, method="POST", chunks=None, receive=None):
    """One request whose headers and body chunks nothing normalizes."""
    remaining = iter(chunks if chunks is not None else [
        {"type": "http.request", "body": b"{}", "more_body": False}])
    messages = []

    async def next_chunk():
        try:
            return next(remaining)
        except StopIteration:
            await asyncio.Event().wait()

    async def send(message):
        messages.append(message)

    await app({"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "method": method,
               "scheme": "https", "path": path, "raw_path": path.encode(), "query_string": b"",
               "root_path": "", "headers": headers, "client": ("127.0.0.1", 12345),
               "server": ("127.0.0.1", 443), "http_version": "1.1", "extensions": {}},
              receive or next_chunk, send)
    return messages


def answered_unread(app, path, headers):
    """The status of a request that must be answered before its body is read."""
    asked = []

    async def receive():
        asked.append(path)
        return {"type": "http.disconnect"}

    messages = asyncio.run(raw_http(app, path, headers=headers, receive=receive))
    assert not asked, "the body was read"
    return next(m["status"] for m in messages if m["type"] == "http.response.start")


def raw_action(app, action, token, body):
    """`raw_http` for one action, carrying the website's headers."""
    host = ("Host", HOST.removeprefix("https://"))
    return raw_http(app, ACTIONS + action, chunks=[{"type": "http.request", "body": body, "more_body": False}],
        headers=[(name.lower().encode(), value.encode()) for name, value in (host, *session_headers(token).items())])


#: How a computer's connection changes while a card is open, for ``change_connection``.
CHANGES = ("another person", "the same person", "ended")


def change_connection(access: OwnerAccess, change: str) -> Connected | None:
    """End the connection, then pair and link this computer again, for whom ``change`` says."""
    owner = access.current_grant()
    access.workspace().revoke(expected_binding=access.workspace().status()[1], expected_owner=owner)
    access.revoke_owner(expected_revision=owner.revision)
    if change == "ended":
        return None
    person = owner.principal if change == "the same person" else PrincipalRef(OWNER.namespace, "1002")
    return connect(access, pair(access, person))


def approve_signin(links, scope, **kwargs):
    """The yes to a Claude sign-in card, under the connection that stands."""
    return links.write(scope, under=links.standing(), **kwargs)
