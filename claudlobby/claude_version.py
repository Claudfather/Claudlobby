"""The Claude Code version, as the compositor sees it (#1772).

**This module owns no predicate.** It asks ``claudlobby/_runtime_scripts/claude-version.sh``, which is
``measure_claude_version`` in ``lib-common.sh``, the one reader every consumer
of the version shares, and reports what it says. A Python copy of "run it,
check the exit, parse the first line" would be a second reader to drift from
the first.

**Could-not-measure is a verdict, never a value.** :class:`Measurement` carries
a version or the reason there is none, never both. A door that cannot be
reached is one more such reason: the caller records it and carries on, and
nothing here falls back to reading the binary another way.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from .paths import Paths

#: Seconds to wait for the door: sourcing lib-common.sh plus one ``--version``
#: of a ~230 MB binary, which a loaded Raspberry Pi can take seconds over.
_DOOR_TIMEOUT_S = 30

#: X.Y.Z, the one shape a measured version has (the host contract anchors it).
VERSION_PATTERN = r"[0-9]+\.[0-9]+\.[0-9]+"
_VERSION = re.compile(VERSION_PATTERN)

#: The door's own prefix on its refusal, stripped so the reason reads once.
_REFUSAL_PREFIX = "claude-version: could not measure: "


class Measurement(NamedTuple):
    """The door's verdict: a version, or the reason there is none."""

    version: str | None  #: X.Y.Z, only when the binary ran and printed one
    why: str | None  #: why it could not be measured; None when it was

    @property
    def measured(self) -> bool:
        return self.version is not None


class Report(NamedTuple):
    """The door's account of the program a start runs (``--report``)."""

    source: str | None  #: env, setup, staged or path; None for a binary the caller named
    path: str | None  #: the file measured; None when nothing resolved
    launch_path: str | None  #: the PATH a bot session launches under
    state: str  #: measured, failed, unread (the measurement did not happen) or missing
    version: str | None  #: X.Y.Z, only when measured
    why: str | None  #: why there is no version; None when there is one


_STATES = ("measured", "failed", "unread", "missing")


def door_path(paths: Paths) -> Path:
    return paths.lib / "claude-version.sh"


def _run_door(paths: Paths, args: list[str], launch_path: str | None, *, unpinned: bool = False):
    """Run the door. Returns ``(process, None)``, or ``(None, why)`` when it could not run.

    The child's environment is built, not inherited, so a caller's own session
    cannot redirect the answer. ``CLAUDE_BIN`` passes through when set, because
    start-bot.sh launches it when set and the answer must be the runtime's.
    """
    script = door_path(paths)
    if not script.is_file():
        return None, f"the version door {script} is not there"
    env = {
        "PATH": launch_path if launch_path is not None else os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(Path.home())),
        "CLAUDLOBBY_ROOT": str(paths.root),
        "FLEET_ROOT": str(paths.fleet_config_dir),
    }
    installation = getattr(paths.package, "installation", None)
    if installation is not None:
        # The runtime's own context: a browser installation's units carry it,
        # and fleet_claude_bin selects that family's pinned provider from it.
        env["CLAUDLOBBY_INSTALLATION"] = str(installation.directory)
    if os.environ.get("CLAUDE_BIN") and not unpinned:
        env["CLAUDE_BIN"] = os.environ["CLAUDE_BIN"]
    try:
        proc = subprocess.run(  # noqa: S603 — fixed argv, no shell
            ["bash", str(script), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=_DOOR_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"could not run the version door {script}: {exc}"
    return proc, None


def measure(paths: Paths, binary: str | None = None, *, launch_path: str | None = None) -> Measurement:
    """Measure ``binary``, or with ``None`` the binary the fleet launches.

    A lifecycle caller can supply its composed launch PATH so version helpers
    and executable dependencies resolve as they do in that bot, not its updater.
    """
    proc, problem = _run_door(paths, [] if binary is None else [binary], launch_path)
    if proc is None:
        return Measurement(None, problem)
    out = proc.stdout.strip()
    if proc.returncode == 0 and _VERSION.fullmatch(out):
        return Measurement(out, None)
    err = proc.stderr.strip()
    if proc.returncode == 3 and err.startswith(_REFUSAL_PREFIX):
        return Measurement(None, err[len(_REFUSAL_PREFIX) :][:400])
    return Measurement(
        None,
        f"the version door {door_path(paths)} exited {proc.returncode}"
        f"{': ' + err[:400] if err else ''}"
        f"{' and printed ' + repr(out[:80]) if out else ''}",
    )


def report(paths: Paths, binary: str | None = None, *, launch_path: str | None = None,
           unpinned: bool = False) -> Report:
    """The program a start runs (or ``binary``), with its version or why it has none.

    A door that cannot be run, or that answers something else, is ``unread``:
    it says nothing about the program itself. ``unpinned`` leaves this
    process's own ``CLAUDE_BIN`` out: what a start picks when nothing names a
    program.
    """
    args = ["--report"] + ([] if binary is None else [binary])
    proc, problem = _run_door(paths, args, launch_path, unpinned=unpinned)
    if proc is None:
        return Report(None, binary, None, "unread", None, problem)
    rows = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
    state = rows.get("state")
    version = rows.get("version") if state == "measured" else None
    if proc.returncode != 0 or state not in _STATES or (
            state == "measured" and not _VERSION.fullmatch(version or "")):
        err = proc.stderr.strip()
        why = f"the version door {door_path(paths)} exited {proc.returncode}{': ' + err[:400] if err else ''}"
        return Report(None, binary, None, "unread", None, why)
    return Report(rows.get("source") or None, rows.get("path") or None, rows.get("launch_path") or None,
                  state, version, rows.get("why", "")[:400] or None)
