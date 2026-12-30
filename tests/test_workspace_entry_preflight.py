"""The sealed root script's ingress check against a fixture Linux SYSTEM LocalAPI."""
from copy import deepcopy

import pytest

from claudlobby.plane import workspace_entry_preflight as preflight

DNS = "fixture.example.ts.net"
GENERATION = (2, 34, 123, "700")
FUNNEL_PORTS = "https://tailscale.com/cap/funnel-ports?ports="
HTTPS_ROUTE = {"HTTPS": True}


@pytest.fixture
def native(tmp_path, monkeypatch):
    monkeypatch.setattr(preflight.sys, "platform", "linux")
    socket = tmp_path / ".local/share/claudlobby-browser/data/state/owner/owner.sock"
    config = {"TCP": {"443": HTTPS_ROUTE.copy()}, "Web": {DNS + ":443": {
        "Handlers": {"/": {"Proxy": "unix:" + str(socket)}}}}}
    caps = {"https": None, "funnel": None, FUNNEL_PORTS + "443,8440-8444,10000": None}
    status = {"Version": "1.104.7-tfb3b9b296-g0651cc45e", "BackendState": "Running", "TUN": True,
              "Self": {"ID": "synthetic-host-id", "PublicKey": "nodekey:" + "a" * 64,
                       "DNSName": DNS + ".", "CapMap": caps}, "CertDomains": [DNS]}
    calls = []

    def get(endpoint, deadline):
        assert deadline > preflight.time.monotonic()
        calls.append(endpoint)
        if endpoint == "status?peers=false":
            return GENERATION, None, deepcopy(status)
        assert endpoint == "serve-config"
        return GENERATION, '"synthetic-etag"', deepcopy(config)

    monkeypatch.setattr(preflight, "_get", get)
    return status, config, calls, socket


def inspect(socket, relay_uid=1001):
    """The refusal's code, or "ready"."""
    try:
        preflight.inspect_workspace_entry(socket, relay_uid=relay_uid)
    except preflight.PreflightRefused as exc:
        return str(exc)
    return "ready"


def test_reads_exact_ingress_without_changing_it(native):
    _, config, calls, socket = native
    config["Foreground"] = {"unrelated": {"TCP": {"8080": {"HTTPS": True}}}}
    config["Services"] = {"svc:unrelated": {"TCP": {"8443": {"HTTPS": True}}}}
    before = deepcopy(config)
    assert inspect(socket) == "ready"
    assert calls == ["status?peers=false", "serve-config"] * 2
    assert config == before


@pytest.mark.parametrize("placement", ["background", "foreground"])
@pytest.mark.parametrize("kind, key, value", [
    ("TCP", "8443", HTTPS_ROUTE),
    ("Web", "other.example.ts.net:8443", {"Handlers": {}}),
    ("AllowFunnel", "other.example.ts.net:8443", True),
])
def test_reserved_port_conflicts_on_every_node_listener(native, placement, kind, key, value):
    _, config, _, _ = native
    listener = config if placement == "background" else config.setdefault("Foreground", {}).setdefault("fg", {})
    listener.setdefault(kind, {})[key] = value
    assert inspect(native[3]) == "occupied_8443"


@pytest.mark.parametrize("selected_account", [True, False])
def test_only_the_selected_account_s_owner_relay_is_its_route(native, selected_account):
    relay_uid = 1001 if selected_account else 1002
    native[1]["Web"][DNS + ":443"]["Handlers"]["/"]["Proxy"] = f"unix:/run/claudlobby-owner-{relay_uid}.sock"
    assert inspect(native[3]) == ("ready" if selected_account else "private_owner_route_required")


@pytest.mark.parametrize("relay", [False, True])
def test_a_socket_with_no_relay_requires_the_direct_route(native, tmp_path, relay):
    path = tmp_path / "custom" / "private.sock"
    target = "/run/claudlobby-owner-1001.sock" if relay else str(path)
    native[1]["Web"][DNS + ":443"]["Handlers"]["/"]["Proxy"] = "unix:" + target
    assert inspect(path, relay_uid=None) == ("private_owner_route_required" if relay else "ready")


def test_disabled_public_route_does_not_occupy_port(native):
    native[1]["AllowFunnel"] = {DNS + ":8443": False}
    assert inspect(native[3]) == "ready"


@pytest.mark.parametrize("version, expected", [
    ("1.104.7-tfb3b9b296-g0651cc45e", "ready"),
    ("1.106.4-t1a2b3c4d5-g6e7f8a9b0", "ready"),
    ("1.106.6-1-t30c547a20-g232ccd588", "ready"),
    ("1.104.6-tfb3b9b296-g0651cc45e", "native_version_unqualified"),
    ("1.106.4-t1a2b3c4d5", "native_version_unqualified"),
    (None, "native_version_unqualified"),
])
def test_any_official_release_at_or_above_the_minimum_is_admitted(native, version, expected):
    native[0]["Version"] = version
    assert inspect(native[3]) == expected


@pytest.mark.parametrize("change", [
    {"TCP": {}},
    {"TCP": {"443": {"HTTPS": 1}}},
    {"Web": {DNS + ":443": {"Handlers": {"/": {"Proxy": "unix:/other.sock"}}}}},
    {"AllowFunnel": {"other.example.ts.net:443": True}},
    {"Foreground": {"shadow": {"Web": {DNS + ":443": {"Handlers": {}}}}}},
])
def test_existing_owner_route_must_be_exact_and_private(native, change):
    _, config, _, _ = native
    config.update(change)
    assert inspect(native[3]) == "private_owner_route_required"


@pytest.mark.parametrize("caps, code", [
    ({"funnel": None}, "native_https_capability_required"),
    ({"https": None}, "native_funnel_capability_required"),
    ({"https": None, "funnel": None, FUNNEL_PORTS + "443,8444-9000": None}, "native_funnel_8443_capability_required"),
    ({"https": None, "funnel": None, FUNNEL_PORTS + "8443&ports=": None}, "native_funnel_8443_capability_required"),
])
def test_effective_provider_caps_are_required(native, caps, code):
    status, _, _, _ = native
    status["Self"]["CapMap"] = caps
    assert inspect(native[3]) == code


@pytest.mark.parametrize("drift", ["version", "daemon", "node", "etag", "routes"])
def test_version_or_mid_read_drift_refuses(native, monkeypatch, drift):
    get = preflight._get
    calls = native[2]

    def changed(endpoint, deadline):
        daemon, etag, value = get(endpoint, deadline)
        if drift == "version" and len(calls) == 1:
            value["Version"] = "future-build"
        elif drift == "daemon" and len(calls) == 3:
            daemon = (*GENERATION[:3], "701")
        elif drift == "node" and len(calls) == 3:
            value["Self"]["ID"] = "different-node"
        elif drift == "etag" and len(calls) == 4:
            etag = '"different-etag"'
        elif drift == "routes" and len(calls) == 4:
            value["TCP"]["8443"] = HTTPS_ROUTE
        return daemon, etag, value

    monkeypatch.setattr(preflight, "_get", changed)
    expected = "native_version_unqualified" if drift == "version" else "native_state_changed"
    assert inspect(native[3]) == expected


def test_absence_after_funnel_permission_and_owner_route_removed(native, tmp_path):
    status, config, _, _ = native
    del status["Self"]["CapMap"]["funnel"]
    config.clear()
    with pytest.raises(preflight.PreflightRefused, match="native_funnel_capability_required"):
        preflight.inspect_workspace_entry(tmp_path)
    assert preflight.inspect_workspace_entry(tmp_path, absence_only=True).daemon == GENERATION
    config["Foreground"] = {"foreign": {"TCP": {"8443": HTTPS_ROUTE}}}
    with pytest.raises(preflight.PreflightRefused, match="occupied_8443"):
        preflight.inspect_workspace_entry(tmp_path, absence_only=True)
