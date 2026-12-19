"""The package-side door onto the connector launcher, and the copies it runs (#3399, 1d, 1e).

Every local MCP server a bot runs starts through
`claudlobby/_runtime_scripts/connector-launch.py`; its header says how.
`warm-cache` and `doctor` ask that same file, loaded here, so neither can
disagree with what a bot runs (#1604 kept this answer in the package, where a
bot could not use it at start).

This module **owns no start rule**. Like `mcp_grammar`, it refuses rather than
falling back: a local copy of the rules would be consulted exactly when the two
had diverged.

What stays here is what a bot never does at start: reading a fragment's date
(`fragment_as_of`) for the composer and warm, and installing copies. `install`
puts a pinned npm package under ``state/mcp/npm/[<date>/]<name>@<version>/``,
and `install_uv` a dated uvx pin's virtual environment under
``state/mcp/uv/<date>/<name>@<version>/`` (1e). Those directories are
claudlobby's own, never npm's npx cache or uv's: ``~/.npm/_npx/<hash>/`` is
keyed by an npm-internal hash (the Pi holds one package under two of them).
"""

from __future__ import annotations

import datetime
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .paths import Paths, load_lib_module

log = logging.getLogger(__name__)

#: The launcher, in the install's native files.
LAUNCHER_FILENAME = "connector-launch.py"

#: `--prefer-offline` resolves from npm's cache first, which is where the npx
#: warm left the same tarballs, so the tree matches what npx runs where it can.
#: A dated install leaves it out: a packument cached without publish times
#: (npm caches the abbreviated one for npx) would make `--before` match every
#: version, silently, and the date, not npx's tree, decides what is installed.
NPM_INSTALL_FLAGS = ("--prefer-offline", "--no-audit", "--no-fund")
NPM_DATED_FLAGS = ("--no-audit", "--no-fund")
INSTALL_TIMEOUT_S = 300

#: The fragment key that dates its pin (1e): the day the pin was last checked.
AS_OF_KEY = "_resolve_as_of"
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def fragment_as_of(frag: dict, where: object = "") -> str:
    """A fragment's ``_resolve_as_of`` date, or "" when it has none.

    A value that is not a real YYYY-MM-DD date is left out with a warning, so
    the server composes and starts as an undated one rather than not at all:
    the launcher refuses an entry whose date it cannot read. Same rule as the
    launcher's `is_date`; the composer and `host cache warm` both read it here.
    """
    value = frag.get(AS_OF_KEY) if isinstance(frag, dict) else None
    if value is None:
        return ""
    if isinstance(value, str) and _DATE.fullmatch(value):
        try:
            datetime.date.fromisoformat(value)
            return value
        except ValueError:
            pass
    log.warning(
        "%s%s %r is not a YYYY-MM-DD date; its server starts with no date",
        f"{where}: " if where else "",
        AS_OF_KEY,
        value,
    )
    return ""


#: The fragment key naming a script among the install's runtime scripts that
#: the launcher starts in place of the server, handing it the server's command.
WRAPPER_KEY = "_wrapper"


def fragment_wrapper(frag: dict, paths: Paths, where: object = "") -> str:
    """The install path of a fragment's ``_wrapper`` script, or "" when it has none.

    The launcher resolves the server's command as for any other server (its
    dated copy, else npx or uvx as of the date) and then runs this script with
    that command as its arguments. The GitHub App's token refresher,
    `github-app-mcp-wrapper.py`, runs the GitHub server that way, so it starts
    from the same copy as `github.json` (#3399, 1e). A value that is not a
    plain file name stops the composition: a server meant to start inside its
    wrapper must never start without it.
    """
    value = frag.get(WRAPPER_KEY) if isinstance(frag, dict) else None
    if value is None:
        return ""
    if (
        not isinstance(value, str)
        or Path(value).name != value
        or value in ("", ".", "..")
    ):
        raise ValueError(
            f"{where}: {WRAPPER_KEY} {value!r} is not the file name of one of the "
            "install's runtime scripts"
        )
    return str(paths.package.runtime_native / value)


class LauncherUnavailable(RuntimeError):
    """The launcher could not be loaded from the package's native files."""


def launcher(paths: Paths):
    """The loaded launcher module, or raise. `load_lib_module` memoizes."""
    mod = load_lib_module(paths.lib, LAUNCHER_FILENAME)
    if mod is None:
        raise LauncherUnavailable(
            f"cannot load {paths.lib / LAUNCHER_FILENAME}: the install is incomplete. "
            "This refuses rather than guessing how a bot's servers start."
        )
    return mod


def _run(argv: list[str], what: str, hint: str, cwd: Path | None = None) -> str:
    """Run one install step; "" when it exited 0, else why it failed, in a line."""
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=INSTALL_TIMEOUT_S, cwd=cwd
        )
    except subprocess.TimeoutExpired:
        return f"{what} timed out after {INSTALL_TIMEOUT_S}s"
    except FileNotFoundError:
        return f"{argv[0]} not found — {hint}"
    except (subprocess.SubprocessError, OSError) as exc:
        return f"{what} could not run: {exc}"
    if proc.returncode != 0:
        out = (proc.stderr or proc.stdout or "").strip().splitlines()
        last = out[-1].strip() if out else "(no output)"
        return f"{what} exited {proc.returncode}: {last}"
    return ""


def install(
    launch, root: Path, bare: str, version: str, as_of: str = ""
) -> tuple[str, str]:
    """Put ``<bare>@<version>`` under ``state/mcp/npm``, atomically, as of its
    date when it has one.

    ``launch`` is the loaded launcher, whose layout and entry-point rule this
    follows. Returns ``(outcome, detail)``: ``present`` (a runnable copy is
    there), ``installed``, ``unusable`` (the package installs but cannot run
    from a copy, so it keeps npx; ``detail`` says why) or ``failed``.

    npm installs into a temporary SIBLING that is renamed into place only once
    npm has finished, so a torn install is never what a start finds, and a
    failure leaves nothing behind. An install that cannot run from a copy is
    kept: its reason then lasts for the launcher and `doctor`, and the cache
    probe does not ask for an install that would end the same way each day.
    A dated copy lives under its date, so a copy for another date is never
    rewritten: the new one is installed beside it.
    """
    final = launch.install_dir(root, bare, version, as_of)
    entry, why = launch.entry_point(
        launch.package_dir(root, bare, version, as_of), bare
    )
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
        flags = (
            [*NPM_DATED_FLAGS, *launch.dated("npx", as_of)]
            if as_of
            else NPM_INSTALL_FLAGS
        )
        failed = _run(
            ["npm", "install", "--prefix", str(tmp), *flags, f"{bare}@{version}"],
            "npm install",
            "install Node.js first",
        )
        if failed:
            return "failed", failed
        entry, why = launch.entry_point(tmp / "node_modules" / bare, bare)
        if entry is None and why == launch.NOT_INSTALLED:
            return "failed", "npm install finished without the package's package.json"
        try:
            os.rename(tmp, final)
        except OSError as exc:
            # A concurrent warm got there first: theirs is as good as ours.
            theirs, their_why = launch.entry_point(
                launch.package_dir(root, bare, version, as_of), bare
            )
            if theirs is not None:
                return "present", "installed concurrently"
            if final.exists():
                return "unusable", their_why
            return "failed", f"could not move the install into place: {exc}"
        if entry is None:
            return "unusable", why
        return "installed", str(launch.package_dir(root, bare, version, as_of))
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)


def install_uv(
    launch, root: Path, spec: str, bare: str, version: str, as_of: str
) -> tuple[str, str]:
    """Put a dated uvx pin's virtual environment under ``state/mcp/uv/<date>``,
    atomically (1e).

    ``uv venv --managed-python`` makes the environment on one of uv's own
    Pythons, which a system package upgrade cannot remove, and
    ``uv pip install --exclude-newer`` installs ``spec`` and everything under it
    as of the date. Returns ``(outcome, detail)``: ``present``, ``installed``
    or ``failed``.

    As `install` does, it builds in a temporary sibling and renames the
    environment into place only when both steps finished, so a start never
    finds a half-made copy. ``--relocatable`` keeps the scripts uv writes
    working after that rename; the launcher runs the copy's Python on the
    command's script either way. A copy whose Python is gone is replaced: no
    server can start from it. uv runs from the copies' own directory, so no
    project or `.python-version` file where warm was started changes the copy.
    """
    final = launch.uv_copy_dir(root, bare, version, as_of)
    state = launch.uv_copy_state(final)
    if not state:
        return "present", str(final)
    if final.exists():
        # Emptied, or its Python is gone: nothing starts from it.
        shutil.rmtree(final, ignore_errors=True)
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{final.name}.", dir=final.parent))
    venv = tmp / "venv"  # a path uv creates, so no uv version refuses it as existing
    try:
        failed = _run(
            ["uv", "venv", "--managed-python", "--relocatable", str(venv)],
            "uv venv",
            "install uv first",
            cwd=final.parent,
        )
        if not failed:
            failed = _run(
                [
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    str(venv / "bin" / "python"),
                    *launch.dated("uvx", as_of),
                    spec,
                ],
                "uv pip install",
                "install uv first",
                cwd=final.parent,
            )
        if failed:
            return "failed", failed
        if launch.uv_copy_state(venv):
            return "failed", "uv venv finished without a virtual environment"
        try:
            os.rename(venv, final)
        except OSError as exc:
            if not launch.uv_copy_state(final):
                return "present", "installed concurrently"
            return "failed", f"could not move the install into place: {exc}"
        return "installed", str(final)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
