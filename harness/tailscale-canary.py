"""Tailscale canary: does the newest official Tailscale still answer what setup reads?

.github/workflows/tailscale-canary.yml runs it weekly on a fresh Ubuntu 24.04
runner, after Tailscale's own installer put the newest stable release there.

  root: sudo /usr/bin/python3 -I -B harness/tailscale-canary.py root claudlobby/preinstall/linux-system-v1.sh
        Loads the sealed SYSTEM artifact exactly as root runs it and reads the real
        daemon through that artifact's own LocalAPI door, so the daemon identity
        checks (root peer, /proc exe named tailscaled under root-owned folders,
        binary hash), the endpoint allow-list and the response bound all run.
  user: .venv/bin/python harness/tailscale-canary.py user
        Reads the same daemon as an ordinary account through the installed
        workspace entry preflight's reader (root peer, socket folders, process start).

Both check, with no sign-in: the Version is an official stamp that
plane/native_versions.py admits (the sealed copy, for root), status keeps
BackendState (text) and TUN (true or false), profiles/current is an object, and
serve-config answers with the ETag its compare-and-set needs and a config the
reader's own schema accepts. What needs a signed-in node is NOT checked: Running,
Self, CertDomains, CapMap and a serve-config POST.

Prints one JSON line (mode, version, admitted, failures) and exits 0 when every
check passed, 1 otherwise. Stdlib only, apart from the installed package in user mode.
"""
import json
from pathlib import Path
import shlex
import sys
import time
import types


def sealed_leaf(path):
    """The Python program linux-system-v1.sh runs as root, loaded without running main."""
    shell = Path(path).read_text()
    command = shell[shell.index("exec /usr/bin/python3 -I -S -B -c "):]
    module = types.ModuleType("tailscale_canary_leaf")
    exec(compile(shlex.split(command)[6], str(path), "exec"), module.__dict__)
    return module


def check_status(status, qualified):
    if type(status) is not dict:
        return ["status_shape"]
    failures = []
    if not qualified(status.get("Version")):
        failures.append("version_not_admitted")
    if type(status.get("BackendState")) is not str:
        failures.append("backend_state_shape")
    if type(status.get("TUN")) is not bool:
        failures.append("tun_shape")
    return failures


def check_serve(etag, config, schema):
    failures = []
    if type(etag) is not str or not 0 < len(etag) <= 256 or "\r" in etag or "\n" in etag:
        failures.append("serve_config_etag_missing")
    try:
        if config is not None:
            schema(config)
    except Exception:
        failures.append("serve_config_schema")
    return failures


def version_of(status):
    version = status.get("Version") if type(status) is dict else None
    return version if type(version) is str and len(version) <= 64 and version.isprintable() else None


def root_checks(leaf):
    module = sealed_leaf(leaf)
    api, failures, status = module.LocalAPI(), [], None
    try:
        _, status = module.api_get(api, "status")
        failures += check_status(status, module.native_versions.qualified)
        _, profile = module.api_get(api, "profiles/current")
        if type(profile) is not dict:
            failures.append("profile_shape")
        etag, config = module.api_get(api, "serve-config")
        failures += check_serve(etag, config, module.serve_schema)
    except module.Refusal as error:
        failures.append("refused:" + error.code)
    except Exception as error:
        failures.append("unavailable:" + type(error).__name__)
    return status, module.native_versions.qualified, failures


def user_checks():
    from claudlobby.plane import native_versions
    from claudlobby.plane import workspace_entry_preflight as preflight
    failures, status = [], None

    def schema(config):
        preflight._routes(config, "", Path("/nonexistent"), require_private_owner=False)
    try:
        _, _, status = preflight._get("status?peers=false", time.monotonic() + 4)
        failures += check_status(status, native_versions.qualified)
        _, etag, config = preflight._get("serve-config", time.monotonic() + 4)
        failures += check_serve(etag, config, schema)
    except preflight.PreflightRefused as error:
        failures.append("refused:" + str(error))
    except Exception as error:
        failures.append("unavailable:" + type(error).__name__)
    return status, native_versions.qualified, failures


def main(argv):
    if argv[1:2] == ["root"] and len(argv) == 3:
        status, qualified, failures = root_checks(argv[2])
    elif argv[1:] == ["user"]:
        status, qualified, failures = user_checks()
    else:
        print(__doc__, file=sys.stderr)
        return 2
    version = version_of(status)
    print(json.dumps({"mode": argv[1], "version": version, "admitted": bool(qualified(version)),
                      "failures": failures}, sort_keys=True))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
