"""The package-side door onto the connector launcher, and the copies it runs (#3399, 1d, 1e).

Every local MCP server a bot runs starts through
`claudlobby/_runtime_scripts/connector-launch.py`; its header says how.
`host cache warm` and `host doctor` ask that same file, loaded here, so neither
can disagree with what a bot runs (#1604 kept this answer in the package, where
a bot could not use it at start).

This module **owns no start rule**. Like `mcp_grammar`, it refuses rather than
falling back: a local copy of the rules would be consulted exactly when the two
had diverged.

What stays here is what a bot never does at start: reading a fragment's date
(`fragment_as_of`) for the composer and warm, running an installer with only the
environment it needs (`installer_env`), and installing copies (`install_copy`):
a pinned npm package under ``state/mcp/npm/[<date>/]<name>@<version>/``, and a
dated uvx pin's virtual environment under
``state/mcp/uv/<date>/<name>@<version>/`` (1e). Those directories are
claudlobby's own, never npm's npx cache or uv's: ``~/.npm/_npx/<hash>/`` is
keyed by an npm-internal hash (the Pi holds one package under two of them).
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .connectors import Server
from .paths import Paths, load_lib_module

log = logging.getLogger(__name__)

#: The launcher, in the install's native files.
LAUNCHER_FILENAME = "connector-launch.py"

#: Not `--prefer-offline`: npm would then trust its cached list of a package's
#: versions however old it is, and never find a pin published since.
NPM_INSTALL_FLAGS = ("--no-audit", "--no-fund")

#: The variables an installer is given, by name and by prefix (`installer_env`).
_INSTALLER_VARS = frozenset(
    "PATH HOME USER LOGNAME SHELL TMPDIR LANG TZ "
    "HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy "
    "SSL_CERT_FILE SSL_CERT_DIR NODE_EXTRA_CA_CERTS NODE_USE_SYSTEM_CA NODE_OPTIONS".split()
)
_INSTALLER_VAR_PREFIXES = ("LC_", "XDG_", "npm_config_", "NPM_CONFIG_", "UV_")


def fragment_as_of(server: Server, paths: Paths) -> str:
    """A fragment's ``_resolve_as_of``, the day its pin was last checked (1e),
    or "" when it has none.

    A value that is not a real YYYY-MM-DD date is left out with a warning, so
    the server composes and starts as an undated one rather than not at all:
    the launcher refuses an entry whose date it cannot read. The launcher's own
    `is_date` decides, so the two cannot disagree; the composer and
    `host cache warm` both read the date here.
    """
    if server.as_of is None:
        return ""
    if launcher(paths).is_date(server.as_of):
        return server.as_of
    log.warning(
        "%s: _resolve_as_of %r is not a YYYY-MM-DD date; its server starts with no date",
        server.path,
        server.as_of,
    )
    return ""


def fragment_wrapper(server: Server, paths: Paths) -> str:
    """The install path of a fragment's ``_wrapper``, or "" when it has none: a
    script among the install's runtime scripts that starts in place of the server.

    The launcher resolves the server's command as for any other server (its
    dated copy, else npx or uvx as of the date) and then runs this script with
    that command as its arguments. The GitHub App's token refresher,
    `github-app-mcp-wrapper.py`, runs the GitHub server that way, so it starts
    from the same copy as `github.json` (#3399, 1e). A value that is not a
    plain file name, or names no file among the release's runtime scripts,
    stops the composition: a server meant to start inside its wrapper must
    never start without it. The file is looked for in the scripts this
    composition reads (``paths.lib``), which are the ones that land at the
    path written.
    """
    value = server.wrapper
    if value is None:
        return ""
    if (
        not isinstance(value, str)
        or Path(value).name != value
        or value in ("", ".", "..")
    ):
        raise ValueError(
            f"{server.path}: _wrapper {value!r} is not the file name of one of the "
            "install's runtime scripts"
        )
    if not (paths.lib / value).is_file():
        raise ValueError(
            f"{server.path}: _wrapper {value!r} names no file among the install's "
            f"runtime scripts ({paths.lib / value} is missing)"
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


#: How the lines that say why an install failed begin: npm's (whose last line
#: only names its log), and uv's.
_REASONS = ("npm error", "npm ERR!", "error:", "╰─▶", "hint:")


class InstallerMissing(RuntimeError):
    """npm, npx, uv or uvx, named by the message, is not on this computer."""


def _npmrc_vars() -> set[str]:
    """The variables the user's own ``.npmrc`` names as ``${NAME}``, such as a
    private registry's token: npm reads them itself, so they are its settings."""
    npm = {k.upper(): v for k, v in os.environ.items()}
    path = npm.get("NPM_CONFIG_USERCONFIG") or Path.home() / ".npmrc"
    try:
        return set(re.findall(r"\$\{(\w+)\??\}", Path(path).read_text()))
    except (OSError, UnicodeDecodeError):
        return set()


def installer_env(program: str) -> dict[str, str]:
    """The environment every npm, npx, uv and uvx child gets: what it needs to
    run and reach its registry, and npm's and uv's own settings. An allow-list,
    so any other variable, a connector's key included, stays out by default."""
    names = _INSTALLER_VARS | (_npmrc_vars() if program in ("npm", "npx") else set())
    kept = {
        name: value
        for name, value in os.environ.items()
        if name in names or name.startswith(_INSTALLER_VAR_PREFIXES)
    }
    return {**kept, "UV_NO_WRAP": "1"}  # uv then gives its reason on one line


@contextlib.contextmanager
def only_cache_warm(root: Path):
    """True for the one warm of this installation that may fill npx's and uvx's
    shared caches, False while another does. Copies are built without it: one of
    their own covers only the moment they are moved into place (`_move_in`).
    Taken without waiting, so a warm that never ends holds up no other fleet's
    copies."""
    path = root / "state" / "mcp" / ".cache-warm.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def _run(argv: list[str], what: str, cwd: Path | None = None) -> str:
    """Run one installer step; "" when it exited 0, else why it failed, in a
    line. No time limit: npm and uv each time out a network that stops
    answering. With no input to read, a step that asks a question fails rather
    than waits."""
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",  # what it prints is only ever quoted
            cwd=cwd,
            env=installer_env(argv[0]),
        )
    except FileNotFoundError as exc:
        raise InstallerMissing(argv[0]) from exc
    except OSError as exc:
        return f"{what} could not run: {exc}"
    if proc.returncode != 0:
        lines = [t for t in map(str.strip, (proc.stderr or proc.stdout or "").splitlines()) if t]
        said = [t for t in lines if t.startswith(_REASONS)][:2] or lines[-1:]
        return f"{what} exited {proc.returncode}: {'; '.join(said) or '(no output)'}"
    return ""


def download(argv: list[str]) -> tuple[str, str]:
    """Run the grammar's `download_argv`: ``("downloaded", "")``, or
    ``("failed", why)``. Raises `InstallerMissing`."""
    why = _run(argv, argv[0])
    return ("failed", why) if why else ("downloaded", "")


def install_copy(
    launch,
    runtime: str,
    root: Path,
    spec: str,
    bare: str,
    version: str,
    as_of: str = "",
) -> tuple[str, str]:
    """Install the copy the launcher's `copy_pin` named, with its runtime's
    installer. ``launch`` is the loaded launcher, whose layout and runnable
    rule the installers follow. Returns `_install_beside`'s ``(outcome, detail)``,
    or raises `InstallerMissing`.
    """
    if runtime == "npx":
        return install(launch, root, bare, version, as_of)
    return install_uv(launch, root, spec, bare, version, as_of)


def _remove_abandoned(parent: Path) -> None:
    """Remove the temporary folders in ``parent`` whose install was killed, and
    the copies it had set aside: the process in the name is gone, and only it
    could have moved the folder into place. One whose process still answers, or
    cannot be asked, stays."""
    try:
        folders = list(parent.iterdir())
    except OSError:  # not made yet, or not this user's to list
        return
    for folder in folders:
        made = re.fullmatch(r"\..+\.pid([0-9]+)\.\w+", folder.name)
        if made:
            try:
                os.kill(int(made[1]), 0)
            except ProcessLookupError:
                shutil.rmtree(folder, ignore_errors=True)
            except OSError:
                pass


def _move_in(launch, root: Path, final: Path, state, built: Path, aside: Path) -> str:
    """Move the finished copy ``built`` to ``final``; "" when it is there, else
    why not.

    Another install can have put a copy in place since this one looked, so it
    looks again, under a lock that every install of this root takes for this
    step alone. No download and no deletion runs inside it, and a bot's start
    never takes it. Only a copy that an install can repair makes room: it is
    set ``aside``, goes back when ``built`` cannot move in, and is deleted once
    the lock is given back.
    """
    try:
        with open(root / "state" / "mcp" / ".copy-swap.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if state() not in launch.WARM_FIXES:
                return "another install put a copy in place first"
            made_room = os.path.lexists(final)
            if made_room:
                os.rename(final, aside)
            try:
                os.rename(built, final)
            except OSError as exc:
                why = f"could not move the install into place: {exc}"
                try:
                    if made_room:
                        os.rename(aside, final)
                except OSError as back:
                    why += f"; the copy that was there could not be put back: {back}"
                return why
    except OSError as exc:
        return f"could not move the install into place: {exc}"
    shutil.rmtree(aside, ignore_errors=True)
    return ""


def _install_beside(
    launch, root: Path, final: Path, state, build, inner: str = ""
) -> tuple[str, str]:
    """Build one copy in a temporary sibling of ``final``, then move it into place.

    ``state()`` is the launcher's `copy_state` for ``final``: None when a copy
    there can run, else why not. ``build(tmp)`` installs into the empty
    directory ``tmp`` and returns "" or why it failed; ``inner`` is what it
    built inside ``tmp`` ("" for ``tmp`` itself), the part moved. Only a
    finished build is moved (`_move_in`), so a start never finds a torn copy,
    and a failure leaves what was there as it was; what a killed install left,
    the next one here removes.

    Returns ``(outcome, detail)``: ``present`` (a runnable copy is there),
    ``installed``, ``unusable`` (the package installs but cannot run from a
    copy, so its servers keep npx; ``detail`` says why) or ``failed``. A copy
    that cannot run is kept: its reason then lasts for the launcher and
    `doctor`, and the cache probe does not ask for an install that would end
    the same way each day. One whose reason warm fixes (emptied, or its Python
    gone) is replaced: nothing starts from it. One that can run is never
    removed: when another install finished it meanwhile, it is ``present``, also
    when this one's own build failed. A dated copy lives under its date, so a
    copy for another date is never rewritten.
    """
    _remove_abandoned(final.parent)
    why = state()
    if why is None:
        return "present", str(final)
    if why not in launch.WARM_FIXES:
        return "unusable", why
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{final.name}.pid{os.getpid()}.", dir=final.parent))
    try:
        # A name that `_remove_abandoned` knows, for a run killed during the move.
        aside = tmp.with_name(f"{tmp.name}_old")
        failed = build(tmp) or _move_in(launch, root, final, state, tmp / inner, aside)
        why = state()
        if why is None:
            return ("present", "installed concurrently") if failed else ("installed", str(final))
        if failed and why in launch.WARM_FIXES:
            return "failed", failed
        return "unusable", why
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)


def install(
    launch, root: Path, bare: str, version: str, as_of: str = ""
) -> tuple[str, str]:
    """Put ``<bare>@<version>`` under ``state/mcp/npm``, as of its date when it
    has one: an npm prefix built by `_install_beside`."""

    def build(tmp: Path) -> str:
        flags = [*NPM_INSTALL_FLAGS, *launch.dated("npx", as_of)]
        failed = _run(
            ["npm", "install", "--prefix", str(tmp), *flags, f"{bare}@{version}"],
            "npm install",
        )
        why = launch.entry_point(tmp / "node_modules" / bare, bare)[1]
        if not failed and why == launch.NOT_INSTALLED:
            return "npm install finished without the package's package.json"
        return failed

    return _install_beside(
        launch,
        root,
        launch.copy_dir(root, "npx", bare, version, as_of),
        lambda: launch.copy_state(root, "npx", bare, version, as_of),
        build,
    )


def install_uv(
    launch, root: Path, spec: str, bare: str, version: str, as_of: str
) -> tuple[str, str]:
    """Put a dated uvx pin's virtual environment under ``state/mcp/uv/<date>``
    (1e), built by `_install_beside`.

    ``uv venv --managed-python`` makes the environment on one of uv's own
    Pythons, which a system package upgrade cannot remove, and
    ``uv pip install --exclude-newer`` installs ``spec`` and everything under it
    as of the date. The environment is ``venv`` inside the temporary
    directory, a path uv creates, so no uv version refuses it as existing.
    ``--relocatable`` keeps the scripts uv writes working after the rename; the
    launcher runs the copy's Python on the command's script either way. uv runs
    from the copies' own directory, so no project or `.python-version` file
    where warm was started changes the copy.
    """
    final = launch.copy_dir(root, "uvx", bare, version, as_of)

    def build(tmp: Path) -> str:
        venv = tmp / "venv"
        failed = _run(
            ["uv", "venv", "--managed-python", "--relocatable", str(venv)],
            "uv venv",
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
                cwd=final.parent,
            )
        if not failed and launch.uv_copy_state(venv):
            return "uv venv finished without a virtual environment"
        return failed

    return _install_beside(
        launch,
        root,
        final,
        lambda: launch.copy_state(root, "uvx", bare, version, as_of),
        build,
        inner="venv",
    )
