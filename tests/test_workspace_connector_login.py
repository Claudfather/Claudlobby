"""Initial selected-account login, without a real daemon or provider."""
import asyncio
from types import SimpleNamespace

import pytest

from claudlobby.commands.owner_stdio import StdioRefused, _workspace_connector_login
from claudlobby.plane import owner_connector_observation as observed
from claudlobby.plane.owner_access import AccessDenied

URL = "https://login.tailscale.com/a/fixture"
ORIGIN = "https://controlplane.tailscale.com"


class Dedicated:
    def __init__(self, state="NoState", url=None, *, control="", tags=None, node=None):
        self.state, self.url, self.control, self.tags, self.node = state, url, control, tags, node

    async def _bounded(self, operation):
        return await operation()

    async def _command(self, *args):
        if args == ("debug", "prefs"):
            return {"ControlURL": self.control, "AdvertiseTags": self.tags}
        assert args == ("status", "--json", "--peers=false")
        return {"BackendState": self.state, "AuthURL": self.url, "Self": self.node}


def test_fresh_login_requests_fixed_tag_and_returns_only_current_approval_url(monkeypatch):
    dedicated = Dedicated()
    monkeypatch.setattr(observed, "_login_socket_identity", lambda: "same")

    async def start(current, *, carrier):
        assert current is dedicated and carrier is False
        current.state = "NeedsLogin"
        current.control = ORIGIN
        current.tags = [observed.CONNECTOR_TAG]
        current.url = URL

    monkeypatch.setattr(observed, "_start_login", start)
    assert asyncio.run(observed._login_offer(dedicated, start=False, identity="same")) == ("new", None)
    assert asyncio.run(observed._login_offer(dedicated, start=True, identity="same")) == ("approval", URL)


def test_managed_login_checks_native_socket_again_after_persisting_claim(monkeypatch):
    identities = iter(("same", "replaced"))
    monkeypatch.setattr(observed, "_login_socket_identity", lambda: next(identities))
    monkeypatch.setattr(observed, "_start_login", lambda *_args, **_kwargs: pytest.fail("login dispatched"))
    claimed = []
    with pytest.raises(AccessDenied, match="workspace_connector_socket_refused"):
        asyncio.run(observed._login_offer(Dedicated(), start=True, identity="same",
                                          carrier=True, before_start=claimed.append))
    assert claimed == ["same"]


@pytest.mark.parametrize("dedicated", [
    Dedicated("NeedsLogin", "https://login.tailscale.com/a/fixture?q=unexpected", control=ORIGIN,
              tags=[observed.CONNECTOR_TAG]),
    Dedicated("NeedsLogin", URL, control=ORIGIN, tags=["tag:other"]),
    Dedicated("NeedsLogin", URL, control="https://other.example", tags=[observed.CONNECTOR_TAG]),
    Dedicated("NeedsLogin", URL, control=ORIGIN, tags=[observed.CONNECTOR_TAG], node={"ID": "retained"}),
])
def test_refuses_changed_profile_and_noncanonical_links(dedicated):
    with pytest.raises(AccessDenied):
        asyncio.run(observed._login_offer(dedicated, start=False, identity="same"))


def test_guide_rechecks_workspace_after_explicit_login_approval(monkeypatch):
    binding = SimpleNamespace(owner=SimpleNamespace(host_uid="fixture"), revision=1, generation=1)
    current = [binding, None]
    calls = []
    profile = SimpleNamespace(runtime=None, origin=lambda: "https://fixture.example.ts.net")
    workspace = {"subject": "fixture"}
    monkeypatch.setattr(observed, "connector_login_offer",
                        lambda *, start=False: calls.append(start) or (("approval", URL) if start else ("new", None)))

    def approve(action, scope):
        assert action == "start_workspace_connector_login"
        assert scope["workspace"] is workspace and scope["tag"] == observed.CONNECTOR_TAG
        current[0] = None

    channel = SimpleNamespace(approve=approve, check_cancel=lambda: None)
    with pytest.raises(StdioRefused, match="workspace_connector_changed"):
        _workspace_connector_login(channel, workspace, profile, lambda: tuple(current), binding, None)
    assert calls == [False]


def test_existing_link_is_only_in_transient_guide_result(monkeypatch):
    binding = SimpleNamespace(owner=SimpleNamespace(host_uid="fixture"), revision=1, generation=1)
    profile = SimpleNamespace(runtime=None, origin=lambda: "https://fixture.example.ts.net")
    calls = []
    monkeypatch.setattr(observed, "connector_login_offer",
                        lambda *, start=False: calls.append(start) or ("approval", URL))
    channel = SimpleNamespace(approve=lambda *_: pytest.fail("existing link should not start another login"))
    result = _workspace_connector_login(channel, {}, profile, lambda: (binding, None), binding, None)
    assert result == {"state": "workspace_connector_login_required", "approval_url": URL}
    assert calls == [False]


def test_retained_grant_never_reauthenticates(monkeypatch):
    binding = SimpleNamespace(owner=SimpleNamespace(host_uid="fixture"), revision=1, generation=1)
    profile = SimpleNamespace(runtime=None, origin=lambda: "https://fixture.example.ts.net")
    call = []
    monkeypatch.setattr(observed, "connector_login_offer",
                        lambda *, start=False: call.append(start) or ("new", None))
    grant = SimpleNamespace(peer=object())
    with pytest.raises(StdioRefused, match="workspace_connector_changed"):
        _workspace_connector_login(None, {}, profile, lambda: (binding, grant), binding, grant)
    assert call == [False]


@pytest.mark.parametrize("state", ["Starting", "NeedsMachineAuth"])
def test_transient_native_admission_never_returns_stale_link_or_restarts(monkeypatch, state):
    dedicated = Dedicated(state, URL, control=ORIGIN, tags=[observed.CONNECTOR_TAG])
    monkeypatch.setattr(observed, "_start_login", lambda *_: pytest.fail("another login was requested"))
    assert asyncio.run(observed._login_offer(dedicated, start=True, identity="same")) == ("pending", None)


def test_pending_native_login_result_contains_no_link(monkeypatch):
    binding = SimpleNamespace()
    profile = SimpleNamespace(runtime=None, origin=lambda: "https://fixture.example.ts.net")
    monkeypatch.setattr(observed, "connector_login_offer", lambda **_: ("pending", None))
    result = _workspace_connector_login(None, {}, profile, lambda: (binding, None), binding, None)
    assert result == {"state": "workspace_connector_login_pending"}
