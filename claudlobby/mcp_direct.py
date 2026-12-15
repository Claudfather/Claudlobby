"""The package-side door onto the connector launcher, and the copies it runs (#3399, 1d).

Every local MCP server a bot runs starts through
`claudlobby/_runtime_scripts/connector-launch.py`, which decides at each start
how an `npx` server runs: from the pinned copy under ``state/mcp/npm/``, from
the fragment's global binary, or through npx, with the reason. `warm-cache`
and `doctor` ask that same file, loaded here, so neither can disagree with what
a bot runs (#1604 kept this answer in the package, where a bot could not use it
at start).

This module **owns no start rule**. Like `mcp_grammar`, it refuses rather than
falling back: a local copy of the rules would be consulted exactly when the two
had diverged.

What stays here is the one thing a bot never does at start: `install`, which
puts a pinned package under ``state/mcp/npm/<name>@<version>/``. That directory
is claudlobby's own, never npm's npx cache: ``~/.npm/_npx/<hash>/`` is keyed by
an npm-internal hash (the Pi holds one package under two of them).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from .paths import load_lib_module

if TYPE_CHECKING:
    from .paths import Paths

#: The launcher, in the install's native files.
LAUNCHER_FILENAME = "connector-launch.py"

#: `--prefer-offline` resolves from npm's cache first, which is where the npx
#: warm left the same tarballs, so the tree matches what npx runs where it can.
NPM_INSTALL_FLAGS = ("--prefer-offline", "--no-audit", "--no-fund")
INSTALL_TIMEOUT_S = 300


class LauncherUnavailable(RuntimeError):
    """The launcher could not be loaded from the package's native files."""


def launcher(paths: "Paths"):
    """The loaded launcher module, or raise. `load_lib_module` memoizes."""
    mod = load_lib_module(paths.lib, LAUNCHER_FILENAME)
    if mod is None:
        raise LauncherUnavailable(
            f"cannot load {paths.lib / LAUNCHER_FILENAME}: the install is incomplete. "
            "This refuses rather than guessing how a bot's servers start."
        )
    return mod


def install(launch, root: Path, bare: str, version: str) -> tuple[str, str]:
    """Put ``<bare>@<version>`` under ``state/mcp/npm``, atomically.

    ``launch`` is the loaded launcher, whose layout and entry-point rule this
    follows. Returns ``(outcome, detail)``: ``present`` (a runnable copy is
    there), ``installed``, ``unusable`` (the package installs but cannot run
    from a copy, so it keeps npx; ``detail`` says why) or ``failed``.

    npm installs into a temporary SIBLING that is renamed into place only once
    npm has finished, so a torn install is never what a start finds, and a
    failure leaves nothing behind. An install that cannot run from a copy is
    kept: its reason then lasts for the launcher and `doctor`, and the cache
    probe does not ask for an install that would end the same way each day.
    """
    final = launch.install_dir(root, bare, version)
    entry, why = launch.entry_point(launch.package_dir(root, bare, version), bare)
    if entry is not None:
        return "present", str(entry)
    if final.exists():
        if why != launch.NOT_INSTALLED:
            return "unusable", why
        # No package.json, so nothing starts from it: a copy someone emptied.
        # Replaced, or the probe would ask for it every day and never get it.
        shutil.rmtree(final, ignore_errors=True)
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{final.name}.", dir=final.parent))
    try:
        argv = [
            "npm",
            "install",
            "--prefix",
            str(tmp),
            *NPM_INSTALL_FLAGS,
            f"{bare}@{version}",
        ]
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, timeout=INSTALL_TIMEOUT_S
            )
        except subprocess.TimeoutExpired:
            return "failed", f"npm install timed out after {INSTALL_TIMEOUT_S}s"
        except FileNotFoundError:
            return "failed", "npm not found — install Node.js first"
        except (subprocess.SubprocessError, OSError) as exc:
            return "failed", f"npm install could not run: {exc}"
        if proc.returncode != 0:
            out = (proc.stderr or proc.stdout or "").strip().splitlines()
            last = out[-1].strip() if out else "(no output)"
            return "failed", f"npm install exited {proc.returncode}: {last}"
        entry, why = launch.entry_point(tmp / "node_modules" / bare, bare)
        if entry is None and why == launch.NOT_INSTALLED:
            return "failed", "npm install finished without the package's package.json"
        try:
            os.rename(tmp, final)
        except OSError as exc:
            # A concurrent warm got there first: theirs is as good as ours.
            theirs, their_why = launch.entry_point(
                launch.package_dir(root, bare, version), bare
            )
            if theirs is not None:
                return "present", "installed concurrently"
            if final.exists():
                return "unusable", their_why
            return "failed", f"could not move the install into place: {exc}"
        if entry is None:
            return "unusable", why
        return "installed", str(launch.package_dir(root, bare, version))
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
