"""Private phase samples, never installed as a hook or used for scoring.

Run only under the canary environment's isolated interpreter. See
documentation/discovery-benchmark.md for invocation and attribution limits.
No argument, result, traceback or path belongs in the side file.
"""
from __future__ import annotations

from collections import Counter
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import threading
from time import perf_counter_ns


_PHASES = {
    ("claudlobby.commands.operator_context", "require_operator_context"): "gate",
    ("claudlobby.supervision_inventory", "one_pass"): "one_pass",
    ("claudlobby.remote_operator", "bound_host"): "binding",
    ("claudlobby.remote_operator", "_ssh"): "ssh",
    ("claudlobby.remote_operator", "_validate_directory"): "validation",
    ("claudlobby.commands.operator_stdio", "serve"): "destination",
    ("claudlobby.commands.operator_stdio", "_invoke"): "dispatch",
    ("claudlobby.commands.operator_stdio", "current_identity"): "identity",
    ("claudlobby.directory", "published_directory"): "publication",
    ("claudlobby.directory", "check"): "stamp",
    ("claudlobby.directory_observations", "probe"): "worker",
    ("claudlobby.directory_observations", "_heartbeats"): "sqlite",
    ("claudlobby.supervision_inventory", "plain_session"): "plain_session",
    ("claudlobby._runtime_scripts.bot-unit-owner", "owner_status"): "owner_in_process",
    ("_claudlobby_bot_unit_owner", "owner_status"): "owner_in_process",
    ("claudlobby.standalone.unit_owner", "owner_status"): "owner_in_process",
    ("claudlobby.commands.directory_read", "render"): "render",
    ("claudlobby.command_result", "emit"): "emit",
    ("claudlobby.stdio_json", "wire"): "encode",
}
_NATIVE = {"svc_bot_unit_owned_by": "owner", "svc_bot_session_observe": "session",
           "svc_activation_quiet": "quiet",
           "svc_activation_assert_external_each": "ancestry_batch",
           "svc_activation_assert_external": "ancestry"}


class Timings:
    """Inclusive per-call intervals. Worker intervals may overlap wall time."""

    def __init__(self):
        self.calls = Counter()
        self.ns = Counter()
        self.active = self.peak = self.misses = self.timeouts = 0
        self.lock = threading.Lock()
        self.started = perf_counter_ns()

    def phase(self, frame):
        module, name = frame.f_globals.get("__name__"), frame.f_code.co_name
        if (module, name) == ("claudlobby.__main__", "_run"):
            self.ns["runtime_startup"] = perf_counter_ns() - self.started
            self.parse_start = perf_counter_ns()
        if (module, name) == ("argparse", "parse_args") and hasattr(self, "parse_start"):
            return "parser"
        if (module, name) == ("claudlobby.directory_observations", "enroll"):
            return "enrollment_batch" if len(frame.f_locals["group"]) > 1 else "individual"
        if module == "claudlobby.standalone.supervision_inventory":
            if name == "session_state":
                return "session"
            if name == "plain_session":
                return "plain_session"
            if type(frame.f_locals.get("self")).__name__ == "OnePassAdapter":
                if name == "caller_statuses" and frame.f_locals["self"]._launchd_domain:
                    return "ancestry_batch"
                return None
            if name == "caller_statuses":
                return "ancestry_batch"
            if name == "caller_status":
                return "ancestry"
            if name == "observe_quiet":
                return "quiet"
            if name == "catalog":
                return "catalog_final" if self.calls["catalog_initial"] else "catalog_initial"
            if name == "properties":
                return "properties_batch" if len(frame.f_locals["names"]) > 1 else "properties"
        if module in {"claudlobby.supervision_inventory", "claudlobby.standalone.supervision_inventory"} and name == "call":
            args = frame.f_locals
            # The one-pass wrapper either handles ownership in Python or
            # forwards to Adapter.call. Count only the executing frame.
            if type(args["self"]).__name__ == "OnePassAdapter":
                return None
            function = args["function"]
            if function == "svc_inventory_catalog":
                return "catalog_final" if self.calls["catalog_initial"] else "catalog_initial"
            if function == "svc_inventory_properties":
                return "properties_batch" if len(args["args"]) > 1 else "properties"
            return _NATIVE.get(function)
        return _PHASES.get((module, name))

    def trace(self, frame, event, arg):
        phase = self.phase(frame)
        if phase is None:
            return None
        frame.f_trace_lines = False
        with self.lock:
            self.calls[phase] += 1
            if phase in ("worker", "sqlite"):
                self.active += 1
                self.peak = max(self.peak, self.active)
        start = self.parse_start if phase == "parser" else perf_counter_ns()

        def finish(frame, event, arg):
            if event == "exception" and phase in ("ssh", "plain_session", *_NATIVE.values(),
                                                   "catalog_initial", "catalog_final",
                                                   "properties", "properties_batch"):
                if isinstance(arg[1], (TimeoutError, subprocess.TimeoutExpired)):
                    with self.lock:
                        self.timeouts += 1
            if event == "return":
                elapsed = perf_counter_ns() - start
                with self.lock:
                    self.ns[phase] += elapsed
                    if phase in ("worker", "sqlite"):
                        self.active -= 1
                    if ((phase == "worker" and (not arg or arg[0] == "unknown"))
                            or (phase == "plain_session" and arg is None)):
                        self.misses += 1
        return finish

    def report(self):
        return {"calls": dict(self.calls), "peak_workers": self.peak,
                "inclusive_ms": {name: ns / 1e6 for name, ns in self.ns.items()},
                "misses": self.misses, "timeouts": self.timeouts,
                "runtime_ms": (perf_counter_ns() - self.started) / 1e6}


def _read_only(args):
    if args in (["gate"], ["host", "operator-stdio", "--json"]):
        return True
    if args[:1] == ["--host"]:
        args = args[2:]
    if args[:1] != ["--json"]:
        return False
    args = args[1:]
    if args[:1] == ["--fleet"]:
        args = args[2:]
    return args in (["fleet", "list"], ["bot", "list"], ["bot", "list", "--running"])


def trace(cli, side, args):
    if not _read_only(args):
        raise ValueError("expected an inventory command")
    # Run the installed runtime half under the launcher's own shared lock
    # and maintenance checks. The outer launcher remains in ordinary samples.
    launcher = runpy.run_path(str(cli))
    install = launcher["read_installation"](cli.parent.parent)
    if (not sys.flags.isolated or cli != install.cli or
            Path(sys.executable).absolute() != install.environment / "bin/python"):
        raise ValueError("use the selected isolated canary interpreter")
    launcher["_check_maintenance"](install)
    fd = launcher["_runtime_lock"](install)
    timings = Timings()
    with os.fdopen(os.open(side, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
        sys.settrace(timings.trace)
        threading.settrace(timings.trace)
        try:
            if args in (["gate"], ["host", "operator-stdio", "--json"]):
                os.environ.update(launcher["_launch_environment"](install, os.environ))
                sys.path.insert(0, str(install.source))
            if args == ["host", "operator-stdio", "--json"]:
                # The installed server checks the decoded operation against this tuple
                # before dispatch. Only narrow its capabilities in this one child.
                from claudlobby.commands import operator_stdio
                operator_stdio.OPERATIONS = tuple(op for op in operator_stdio.OPERATIONS
                                                  if op in ("identity", "fleet.list", "bot.list"))
            if args == ["gate"]:
                # Matched read-only positive control. No mutation command is invoked.
                from claudlobby.commands.operator_context import require_operator_context
                require_operator_context(install.data_root)
                return 0
            return launcher["_launch"](["--_source-runtime", str(fd), *args])
        finally:
            threading.settrace(None)
            sys.settrace(None)
            json.dump(timings.report(), output)


if __name__ == "__main__":
    sys.exit(trace(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3:]))
