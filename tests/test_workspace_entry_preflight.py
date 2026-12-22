"""Installed owner status against a fixture Linux SYSTEM LocalAPI."""
from copy import deepcopy
import json

import pytest

from claudlobby.__main__ import main
from claudlobby import config as host_config
from claudlobby.command_result import CommandFailure
from claudlobby.commands import host_owner, host_owner_setup, operator_context
from claudlobby.plane import workspace_entry_preflight as preflight

DNS = "fixture.example.ts.net"
GENERATION = (2, 34, 123, "700")
FUNNEL_PORTS = "https://tailscale.com/cap/funnel-ports?ports="
HTTPS_ROUTE = {"HTTPS": True}


@pytest.fixture
def native(tmp_path, monkeypatch):
    for name in host_owner._GENERATED:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(preflight.sys, "platform", "linux")
    monkeypatch.setenv("HOME", str(tmp_path))
    socket = tmp_path / ".local/share/claudlobby-browser/data/state/owner/owner.sock"
    monkeypatch.setattr(host_config, "load_host_jobs", lambda: {"plane-owner": {
        "enroll": True, "unit": "service", "script": "$CLAUDLOBBY_CLI",
        "socket": str(socket), "origin": "https://" + DNS}})
    monkeypatch.setattr(host_owner_setup, "_ready",
                        lambda path, origin: path == socket and origin == "https://" + DNS)
    config = {"TCP": {"443": HTTPS_ROUTE.copy()}, "Web": {DNS + ":443": {
        "Handlers": {"/": {"Proxy": "unix:" + str(socket)}}}}}
    caps = {"https": None, "funnel": None, FUNNEL_PORTS + "443,8440-8444,10000": None}
    status = {"Version": "1.104.7-tfb3b9b296-g0651cc45e", "BackendState": "Running", "TUN": True,
              "Self": {"ID": "synthetic-host-id", "PublicKey": "nodekey:" + "a" * 64,
                       "DNSName": DNS + ".", "CapMap": caps}, "CertDomains": [DNS]}
    calls = []
    checked = []
    monkeypatch.setattr(operator_context, "require_operator_context", checked.append)

    def get(endpoint, deadline):
        assert deadline > preflight.time.monotonic()
        calls.append(endpoint)
        if endpoint == "status?peers=false":
            return GENERATION, None, deepcopy(status)
        assert endpoint == "serve-config"
        return GENERATION, '"synthetic-etag"', deepcopy(config)

    monkeypatch.setattr(preflight, "_get", get)
    return status, config, calls, checked


def inspect(tmp_path, capsys):
    assert main(["--root", str(tmp_path), "host", "owner", "workspace-status",
                 "--entry-preflight", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["command"] == "host.owner.workspace-status"
    assert not list(tmp_path.iterdir())
    return result["data"]


def test_existing_status_reads_exact_ingress_without_staging(native, tmp_path, capsys):
    _, config, calls, checked = native
    config["Foreground"] = {"unrelated": {"TCP": {"8080": {"HTTPS": True}}}}
    config["Services"] = {"svc:unrelated": {"TCP": {"8443": {"HTTPS": True}}}}
    before = deepcopy(config)
    assert inspect(tmp_path, capsys) == {"state": "ready"}
    assert calls == ["status?peers=false", "serve-config"] * 2
    assert config == before and checked == [tmp_path]


@pytest.mark.parametrize("placement", ["background", "foreground"])
@pytest.mark.parametrize("kind, key, value", [
    ("TCP", "8443", HTTPS_ROUTE),
    ("Web", "other.example.ts.net:8443", {"Handlers": {}}),
    ("AllowFunnel", "other.example.ts.net:8443", True),
])
def test_reserved_port_conflicts_on_every_node_listener(native, tmp_path, capsys, placement, kind, key, value):
    _, config, _, _ = native
    listener = config if placement == "background" else config.setdefault("Foreground", {}).setdefault("fg", {})
    listener.setdefault(kind, {})[key] = value
    assert inspect(tmp_path, capsys) == {"state": "blocked", "code": "occupied_8443"}


@pytest.mark.parametrize("selected_account", [True, False])
def test_existing_status_checks_the_exact_selected_owner_relay(native, tmp_path, capsys, monkeypatch, selected_account):
    monkeypatch.setattr(host_owner_setup.os, "geteuid", lambda: 1001)
    relay_uid = 1001 if selected_account else 1002
    native[1]["Web"][DNS + ":443"]["Handlers"]["/"]["Proxy"] = f"unix:/run/claudlobby-owner-{relay_uid}.sock"
    expected = {"state": "ready"} if selected_account else {"state": "blocked", "code": "private_owner_route_required"}
    assert inspect(tmp_path, capsys) == expected


@pytest.mark.parametrize("relay", [False, True])
def test_custom_owner_socket_requires_the_direct_route(native, tmp_path, capsys, monkeypatch, relay):
    path = tmp_path / "custom" / "private.sock"
    jobs = host_config.load_host_jobs()
    jobs["plane-owner"]["socket"] = str(path)
    monkeypatch.setattr(host_config, "load_host_jobs", lambda: jobs)
    monkeypatch.setattr(host_owner_setup, "_ready", lambda socket, origin: socket == path and origin == "https://" + DNS)
    monkeypatch.setattr(host_owner_setup.os, "geteuid", lambda: 1001)
    target = "/run/claudlobby-owner-1001.sock" if relay else str(path)
    native[1]["Web"][DNS + ":443"]["Handlers"]["/"]["Proxy"] = "unix:" + target
    expected = {"state": "blocked", "code": "private_owner_route_required"} if relay else {"state": "ready"}
    assert inspect(tmp_path, capsys) == expected


def test_disabled_public_route_does_not_occupy_port(native, tmp_path, capsys):
    native[1]["AllowFunnel"] = {DNS + ":8443": False}
    assert inspect(tmp_path, capsys) == {"state": "ready"}


@pytest.mark.parametrize("version, expected", [
    ("1.104.7-tfb3b9b296-g0651cc45e", {"state": "ready"}),
    ("1.106.4-t1a2b3c4d5-g6e7f8a9b0", {"state": "ready"}),
    ("1.106.6-1-t30c547a20-g232ccd588", {"state": "ready"}),
    ("1.104.6-tfb3b9b296-g0651cc45e", {"state": "blocked", "code": "native_version_unqualified"}),
    ("1.106.4-t1a2b3c4d5", {"state": "blocked", "code": "native_version_unqualified"}),
    (None, {"state": "blocked", "code": "native_version_unqualified"}),
])
def test_any_official_release_at_or_above_the_minimum_is_admitted(native, tmp_path, capsys, version, expected):
    native[0]["Version"] = version
    assert inspect(tmp_path, capsys) == expected


def test_private_listener_must_respond(native, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(host_owner_setup, "_ready", lambda *args: False)
    assert inspect(tmp_path, capsys) == {"state": "blocked", "code": "owner_service_unavailable"}


def test_unverified_operator_stops_before_network_read(native, tmp_path, capsys, monkeypatch):
    def refuse(_):
        raise CommandFailure("unavailable", "private cause")

    monkeypatch.setattr(operator_context, "require_operator_context", refuse)
    assert inspect(tmp_path, capsys) == {"state": "blocked", "code": "operator_context_required"}
    assert native[2] == []


def test_configured_origin_must_match_private_route(native, tmp_path, capsys, monkeypatch):
    jobs = host_config.load_host_jobs()
    jobs["plane-owner"]["origin"] = "https://other.example.ts.net"
    monkeypatch.setattr(host_config, "load_host_jobs", lambda: jobs)
    assert inspect(tmp_path, capsys) == {"state": "blocked", "code": "private_owner_route_required"}


@pytest.mark.parametrize("change", [
    {"TCP": {}},
    {"TCP": {"443": {"HTTPS": 1}}},
    {"Web": {DNS + ":443": {"Handlers": {"/": {"Proxy": "unix:/other.sock"}}}}},
    {"AllowFunnel": {"other.example.ts.net:443": True}},
    {"Foreground": {"shadow": {"Web": {DNS + ":443": {"Handlers": {}}}}}},
])
def test_existing_owner_route_must_be_exact_and_private(native, tmp_path, capsys, change):
    _, config, _, _ = native
    config.update(change)
    assert inspect(tmp_path, capsys) == {"state": "blocked", "code": "private_owner_route_required"}


@pytest.mark.parametrize("caps, code", [
    ({"funnel": None}, "native_https_capability_required"),
    ({"https": None}, "native_funnel_capability_required"),
    ({"https": None, "funnel": None, FUNNEL_PORTS + "443,8444-9000": None}, "native_funnel_8443_capability_required"),
    ({"https": None, "funnel": None, FUNNEL_PORTS + "8443&ports=": None}, "native_funnel_8443_capability_required"),
])
def test_effective_provider_caps_are_required(native, tmp_path, capsys, caps, code):
    status, _, _, _ = native
    status["Self"]["CapMap"] = caps
    assert inspect(tmp_path, capsys) == {"state": "blocked", "code": code}


@pytest.mark.parametrize("drift", ["version", "daemon", "node", "etag", "routes"])
def test_version_or_mid_read_drift_refuses(native, tmp_path, capsys, monkeypatch, drift):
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
    assert inspect(tmp_path, capsys) == {"state": "blocked", "code": expected}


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
