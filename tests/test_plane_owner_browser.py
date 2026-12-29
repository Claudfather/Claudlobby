"""Which addresses the owner service answers, and what each gives a person with no session.

Identities come from trusted test code and all authority is under a disposable root; this is not a
Tailscale ingress test.
"""
from pathlib import Path
import sqlite3

import pytest

pytest.importorskip("fastapi")
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from claudlobby.commands import owner_api_stdio as ssh
from claudlobby.plane import owner_connected_actions_http as actions
from claudlobby.plane import owner_connected_http as reads
from claudlobby.plane import owner_key_window as keys
from claudlobby.plane import owner_pairing_http as pairing
from claudlobby.plane import owner_setup_http as setup
from claudlobby.plane.owner_access import AccessUnavailable, OwnerAccess, SESSION_SECONDS, _digest
from claudlobby.plane.owner_browser import create_owner_browser_app
from claudlobby.plane.owner_source import bind_source
from claudlobby.plane.owner_workspace_http import WorkspaceBootstrapConfig
from tests.connected_session import HOST, ISSUER, ORIGIN, OWNER, connect, pair
from tests.package_fixtures import source_package
from tests.test_key_window_doors import page_with
from tests.test_plane_owner_connected_http import assertion
from tests.test_plane_owner_workspace_http import http, token as link_assertion
from tests.test_plane_two_fleets import _Sampler, _seed
from tests.test_plane_workspace_assertion import profile

ALIVE = "/owner"
WORKSPACE = "/api/owner/workspace/"
#: The only addresses that answer without a session: why, and everything such an answer holds.
#: (A browser's question before it asks, a preflight, is answered with no content at all.)
STARTS = {
    ALIVE: ("one fixed line, the same for everybody", None),
    pairing.PATH: ("asks to pair; the yes at the computer's terminal pairs",
        {"version", "state", "challenge", "principal", "expires_at", "expires_in"}),
    WORKSPACE + "challenge": ("asks to link the website, which has to sign this nonce",
        {"version", "state", "issuer", "host_uid", "nonce", "operational_origin", "expires_at"}),
    WORKSPACE + "stage": ("brings that signed statement; the yes at the computer's terminal links",
        {"version", "state", "expires_at"}),
    WORKSPACE + "link": ("asks whether the account and workspace it names are the linked ones",
        {"version", "state", "issuer", "host_uid"}),
    reads.PREFIX + "challenge": ("asks for a session, which the website has to sign for",
        {"version", "state", "nonce", "issuer", "host_uid", "operational_origin", "binding_revision",
         "binding_generation", "expires_at"}),
    reads.PREFIX + "issue": ("brings that signed statement and opens the session",
        {"version", "state", "token", "expires_in", "read_profile", "session_context"}),
    "/key/window.js": ("the program of the window that takes a key, the same for everybody", None),
    "/key/window.css": ("its look, the same for everybody", None),
}
#: What answers whoever asks, and whatever they bring.
FILES = {"/key/window.js", "/key/window.css"}
#: The page that a pass opens, also where GitHub sends it back to, and what it asks: the computer's own, so no other page's
#: program is told how to ask.
WINDOW = {keys.OPEN_PATH, keys.WINDOW_PATH, keys.RETURN_PATH, *FILES}
#: That page without a window: all that someone without a pass is shown.
CLOSED_PAGE = page_with()
TASK = "wi_" + "a" * 32
FLEET, ACTOR = "fleet_" + "1" * 32, "actor_" + "1" * 32
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
WEBSITE = {"Origin": ORIGIN, "Content-Type": "application/json", "X-Claudlobby-Owner": "1"}
#: What a page served by this computer itself used to send, with the cookie it held.
OLD_TOKEN = "A" * 43
OLD_PAGE = {"Origin": HOST, "Content-Type": "application/json", "X-Claudlobby-Owner": "1",
            "Sec-Fetch-Site": "same-origin", "Cookie": "__Host-claudlobby-owner=" + OLD_TOKEN}


async def is_owner(_scope):
    return OWNER


def app_for(root, *, configured=None, verify=is_owner):
    options = {"workspace": {"workspace_bootstrap": WorkspaceBootstrapConfig(ISSUER, ORIGIN)},
               "pairing": {"pairing_origin": ORIGIN}, None: {}}[configured]
    return create_owner_browser_app(root, verify_principal=verify, expected_origin=HOST,
                                    sampler=_Sampler([]), package=source_package(), **options)


def addresses(app):
    """Each address `app` answers and the method it takes, from the tables the service dispatches on.

    A prefix that is not named here fails the lookup: what lies beneath a new one has to be added.
    """
    beneath = {
        reads.PREFIX: {**reads._METHODS, **{"read/" + name: "GET" for name in (*reads._READS, "tasks/" + TASK)}},
        actions.PREFIX: dict.fromkeys(actions._OPERATIONS, "POST"),
        setup.PREFIX: dict.fromkeys(setup.OPERATIONS, "POST"),
    }
    found = {}
    for address, _door in app.routes:
        if address.endswith("/"):
            found.update({address + name: method for name, method in beneath[address].items()})
        else:
            found[address] = "GET" if address in {ALIVE, keys.RETURN_PATH, *FILES} else "POST"
    return found


def view_addresses(app):
    """The private view's own addresses, which only a connected read may reach."""
    return [route.path.replace("{task_id}", TASK) for route in app.read_app.app.routes]


@pytest.fixture
def paired(tmp_path):
    """One paired and linked person, allowed every action, with a live session that no request sends."""
    _seed(tmp_path)
    bind_source(tmp_path)
    store = OwnerAccess.initialize(tmp_path)
    apps = {"pairing": app_for(tmp_path, configured="pairing")}  # It starts only before a person is paired.
    owner = pair(store)
    connect(store, owner)
    binding = dict(expected_owner=owner, fleet_uid=FLEET, actor_uid=ACTOR, actor_alias="human:owner")
    store.allow_actions(actions=("message", "nudge", "feedback"), **binding)
    store.allow_permissions(**binding)
    store.allow_mission(**binding)
    return store, {**apps, "workspace": app_for(tmp_path, configured="workspace"), "neither": app_for(tmp_path)}


def sessions(store):
    with sqlite3.connect(store.path) as conn:
        return tuple(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                     for table in ("sessions", "connected_sessions"))


def assert_refused(answer, *asked):
    assert answer.status_code in {400, 403, 404, 405}, (*asked, answer.status_code, answer.text)
    assert "set-cookie" not in answer.headers and "location" not in answer.headers, asked
    if answer.content and answer.text != CLOSED_PAGE:
        assert answer.json() in ({"state": "denied"}, {"state": "invalid_request"},
            {"state": "denied", "effect": "not_started"},
            {"state": "denied", "remediation": "A current owner read session is required."}), (*asked, answer.text)


@pytest.mark.parametrize("key", [{}, {"Authorization": "Bearer " + OLD_TOKEN}], ids=["no key", "an invented key"])
@pytest.mark.parametrize("mode", ["workspace", "pairing", "neither"])
def test_no_address_serves_the_paired_person_without_a_session(paired, mode, key):
    store, apps = paired
    app = apps[mode]
    before = store.path.read_bytes()
    everywhere = {address: method for each in apps.values() for address, method in addresses(each).items()}
    assert STARTS.keys() <= everywhere.keys()
    # The website's own addresses start a connection only where it is configured, and only for a
    # request that brings no key. A person who is already paired cannot ask to pair.
    starts = {ALIVE} if mode != "workspace" else {ALIVE, *FILES} if key else STARTS.keys() - {pairing.PATH}
    with TestClient(app, base_url=HOST, headers={**WEBSITE, **key}) as client:
        for address, own in everywhere.items():
            if address in starts:
                continue
            for method in METHODS:
                answer = client.request(method, address, content=b"{}")
                assert_refused(answer, method, address)
                if method == own:
                    assert answer.status_code == 403, (method, address)
        for address in view_addresses(app):
            for path in (address, reads.PREFIX + "read/" + address.removeprefix("/api/")):
                assert_refused(client.get(path), "GET", path)
    assert store.path.read_bytes() == before


@pytest.mark.parametrize("mode", ["workspace", "pairing", "neither"])
def test_a_preflight_says_how_to_ask_and_nothing_else(paired, mode):
    store, apps = paired
    before = store.path.read_bytes()
    everywhere = {address: method for each in apps.values() for address, method in addresses(each).items()}
    refused = {pairing.PATH, *WINDOW, *(actions.PREFIX + name for name in actions._NOT_CARRIED)}
    with TestClient(apps[mode], base_url=HOST, headers={"Origin": ORIGIN}) as client:
        for address, own in everywhere.items():
            if address == ALIVE:
                continue
            fields = (["authorization"] if own == "GET" else
                      ["content-type", "x-claudlobby-owner"] + ([] if address in STARTS else ["authorization"]))
            answer = client.options(address, headers={"Access-Control-Request-Method": own,
                                                      "Access-Control-Request-Headers": ", ".join(fields)})
            assert "set-cookie" not in answer.headers and "location" not in answer.headers, address
            if mode == "workspace" and address not in refused:
                assert (answer.status_code, answer.content) == (204, b""), address
            else:
                assert_refused(answer, "OPTIONS", address)
    assert store.path.read_bytes() == before


def test_starting_a_connection_gives_nothing_until_the_website_signs(http):
    app, access, *_ = http
    access.connected().initialize(expected_owner=access.current_grant())
    unlinked = access.workspace().status()
    subject, workspace = (http[4][3][name] for name in ("sub", "workspace_id"))
    mine, someone_else = ({"subject": subject, "workspace_id": workspace}, {"subject": workspace, "workspace_id": workspace})
    foreign = (*http[:4], (Ed25519PrivateKey.generate(), *http[4][1:]))

    def start(address, body, status):
        answer = client.post(address, json=body)
        assert answer.status_code == status, answer.text
        if status == 403:
            assert answer.json() == {"state": "denied"}
        else:
            assert answer.json().keys() == STARTS[address][1]
        return answer.json()

    def refuses_other_statements(address, asked, signed):
        for statement in ("unsigned", signed(foreign, asked)):
            start(address, {"nonce": asked["nonce"], "assertion": statement}, 403)

    with TestClient(app, base_url=HOST, headers=WEBSITE) as client:
        assert start(WORKSPACE + "link", mine, 200)["state"] == "not_linked"
        link = start(WORKSPACE + "challenge", {}, 202)
        refuses_other_statements(WORKSPACE + "stage", link, link_assertion)
        staged = start(WORKSPACE + "stage", {"nonce": link["nonce"], "assertion": link_assertion(http, link)}, 202)
        assert staged["state"] == "awaiting_local_approval" and access.workspace().status() == unlinked
        start(reads.PREFIX + "challenge", {}, 403)  # No session until the yes at the computer's terminal:
        assert start(WORKSPACE + "link", mine, 200)["state"] == "not_linked"
        access.workspace().confirm(expected_proposal=access.workspace().inspect(link["nonce"]))
        start(WORKSPACE + "challenge", {}, 403)  # A linked computer takes no second link.
        assert start(WORKSPACE + "link", mine, 200)["state"] == "linked"
        assert start(WORKSPACE + "link", someone_else, 200)["state"] == "other_link"
        session = start(reads.PREFIX + "challenge", {}, 202)
        refuses_other_statements(reads.PREFIX + "issue", session, assertion)
        assert sessions(access) == (0, 0)
        start(reads.PREFIX + "issue", {"nonce": session["nonce"], "assertion": assertion(http, session)}, 200)
        assert sessions(access) == (0, 1)


def test_asking_to_pair_gives_nothing_until_the_yes_at_the_terminal(tmp_path):
    _seed(tmp_path)
    bind_source(tmp_path)
    store = OwnerAccess.initialize(tmp_path)
    with TestClient(app_for(tmp_path, configured="pairing"), base_url=HOST, headers=WEBSITE) as client:
        asked = client.post(pairing.PATH, content=b"{}")
        assert asked.status_code == 202 and asked.json().keys() == STARTS[pairing.PATH][1]
        assert asked.json()["state"] == "awaiting_local_approval"
        assert store.current_grant() is None


def test_the_ssh_carrier_sends_only_the_start_of_a_connection_without_a_session():
    """It compiles each named operation into one of the same addresses, for the same service."""
    values = {"nonce": OLD_TOKEN, "assertion": "unsigned"}
    sent = set()
    for operation, fields in ssh._FIELDS.items():
        payload = {field: values.get(field) for field in fields}
        if operation in ssh._PUBLIC:
            sent.add(ssh.operation_request(operation, payload, None, None)[1])
        else:
            with pytest.raises(ValueError, match="invalid owner token"):
                ssh.operation_request(operation, payload, None, None)
    assert sent == STARTS.keys() - {ALIVE, *FILES, WORKSPACE + "link"}  # It doesn't carry that question yet.


@pytest.mark.parametrize("mode", ["workspace", "pairing", "neither"])
def test_removed_addresses_and_the_old_cookie_get_the_refusal_of_any_unknown_address(paired, mode):
    store, apps = paired
    with sqlite3.connect(store.path) as conn:
        revision, now = store.current_grant().revision, store._now()
        conn.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", (_digest(OLD_TOKEN), revision, now, now + SESSION_SECONDS))
    before = store.path.read_bytes()
    removed = ["/api/owner/" + name for name in ("status", "pair", "login", "renew", "logout",
        "actions/context", "actions/prepare", "actions/send", "actions/receipt", "actions/mission-read")]
    with TestClient(apps[mode], base_url=HOST) as client:
        unknown = client.post("/api/owner/anything-else", content=b"{}")
        assert unknown.status_code == 403 and unknown.json() == {"state": "denied"}
        assert set(unknown.headers) == {"cache-control", "referrer-policy", "content-length", "content-type"}
        for path in [*removed, *view_addresses(apps[mode]), "/", "/?next=https://other.example.test", "/index.html"]:
            for method in ("GET", "POST", "OPTIONS"):
                for headers in ({}, OLD_PAGE):
                    answer = client.request(method, path, content=b"{}", headers=headers, follow_redirects=False)
                    assert (answer.status_code, answer.content, answer.headers) == (
                        unknown.status_code, unknown.content, unknown.headers), (method, path)
        for address, method in addresses(apps[mode]).items():
            if address not in {ALIVE, *FILES}:
                answer = client.request(method, address, content=b"{}", headers={**OLD_PAGE, "Origin": ORIGIN})
                assert_refused(answer, method, address)
    assert store.path.read_bytes() == before


def test_owner_answers_one_plain_line_without_private_authority(paired):
    # A setup command of any version asks this to see whether the service is up (host_owner_setup._ready).
    async def nobody(_scope):
        pytest.fail("the line does not ask who is there")

    store, _ = paired
    client = TestClient(app_for(store.root, configured="workspace", verify=nobody), base_url=HOST)
    store.path.unlink()  # Unavailable authority must not make a running service look down.
    response = client.get("/owner", follow_redirects=False)
    assert response.status_code == 200
    assert response.text == "This computer's private Claudlobby service is running.\n"
    assert response.headers["content-type"].startswith("text/plain")
    assert "<" not in response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"
    policy = response.headers["content-security-policy"]
    assert "default-src 'none'" in policy and "frame-ancestors 'none'" in policy
    assert "unsafe-inline" not in policy and "unsafe-eval" not in policy
    assert "set-cookie" not in response.headers
    head = client.head("/owner")
    assert head.status_code == 200 and head.content == b""
    assert head.headers["content-length"] == response.headers["content-length"]


def test_owner_line_rejects_query_method_and_foreign_boundary(paired):
    client = TestClient(paired[1]["workspace"], base_url=HOST)
    for method in ["GET", "HEAD"]:
        assert client.request(method, "/owner?next=/").status_code == 403
    assert client.get("/owner", headers={"Host": "other.example.test"}).status_code == 403
    assert client.get("/owner", headers={"Origin": "https://other.example.test"}).status_code == 403
    for method in ["POST", "PUT", "DELETE", "OPTIONS"]:
        response = client.request(method, "/owner")
        assert response.status_code == 405
        assert response.headers["allow"] == "GET, HEAD"
        assert "access-control-allow-origin" not in response.headers


def test_owner_line_opens_no_private_route(paired):
    client = TestClient(paired[1]["workspace"], base_url=HOST)
    assert client.get("/owner").status_code == 200
    for path in ["/", "/api/tasks", "/owner/", "/owner.html"]:
        assert client.get(path, follow_redirects=False).status_code == 403


def test_the_window_s_program_and_look_are_the_same_for_everybody(paired):
    """Nobody is asked who they are, and nothing of the computer or of the person is in them."""
    async def nobody(_scope):
        pytest.fail("a file does not ask who is there")

    store, _ = paired
    client = TestClient(app_for(store.root, configured="workspace", verify=nobody), base_url=HOST)
    for address in sorted(FILES):
        stands = (Path(keys.__file__).parent / "key_window" / address.rpartition("/")[2]).read_bytes()
        for headers in ({}, OLD_PAGE, {"Authorization": "Bearer " + OLD_TOKEN}):
            answer = client.get(address, headers=headers)
            assert (answer.status_code, answer.content) == (200, stands), address
            assert "set-cookie" not in answer.headers and answer.headers["cache-control"] == "no-store"
        assert_refused(client.get(address + "?next=/"), address)
        assert_refused(client.get(address, headers={"Host": "other.example.test"}), address)


def test_a_websocket_is_closed(paired):
    client = TestClient(paired[1]["workspace"], base_url=HOST)
    for path in ("/api/stream", reads.PREFIX + "read/stream"):
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(path):
                pytest.fail("websocket admitted")
        assert closed.value.code == 1008


def test_unprepared_computer_answers_only_the_line_and_nothing_is_created(tmp_path):
    client = TestClient(app_for(tmp_path), base_url=HOST)
    assert client.get("/owner").status_code == 200
    assert client.get("/api/tasks").status_code == 403
    for configured in ("workspace", "pairing"):
        with pytest.raises(AccessUnavailable):
            app_for(tmp_path, configured=configured)
    assert not (tmp_path / "state").exists()


def test_the_service_needs_a_verifier_and_one_exact_https_origin(tmp_path):
    with pytest.raises(ValueError):
        create_owner_browser_app(tmp_path, verify_principal=None, expected_origin=HOST, package=source_package())
    for origin in ("http://host.example.test", HOST + "/", HOST + "@other.example.test", HOST + ":443"):
        with pytest.raises(ValueError):
            create_owner_browser_app(tmp_path, verify_principal=is_owner, expected_origin=origin,
                                     package=source_package())
