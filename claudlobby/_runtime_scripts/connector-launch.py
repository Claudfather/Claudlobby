#!/usr/bin/env python3
"""connector-launch.py: start one of a bot's local MCP servers (#3399, 1d).

Every server a bot runs on this computer starts through this file. The
composer writes each `.mcp.json` entry as

    command: <native dir>/connector-launch.py
    args:    [<server>, --needs A,B, --required A, --binary NAME, --, <command>, <args>...]

so the entry itself says which variables the server reads (names only, never
values), which of them it cannot work without, and the global binary its
fragment allows. The options are left out when empty.

At each start it:

1. Reads the named variables from its own environment: the bot session's,
   which the server inherits, plus the entry's `env`, which Claude Code has
   already filled in. A REQUIRED one that is empty starts nothing, because the
   server would start signed in as nobody and every call would fail. It says so
   on stderr, which Claude Code keeps for a failed server, and records a
   critical fleet event. One that is needed but not required is recorded, and
   the server starts as before. A key some check rejected still starts: that
   check may be out of date, and this file reads no check.
2. For an `npx` server, runs the fragment's exact pin from the copy
   `host cache warm` installs under `state/mcp/npm/`, else the fragment's
   global binary, and only then `npx`. `npx` keeps an `npm exec` process
   resident beside the server for the server's whole life: measured on the
   Pi, 2026-09-29, 41 of them held 45 MB private and 1,388 MB of swap. A fall
   back to `npx` is recorded with its reason.
3. Replaces itself with the server (`exec`), so it adds no process, leaves
   the environment as it found it, and the server's exit status is the
   server's own. It puts no key on a command line. PostHog's bridge still
   carries its key in its own args, until phase 4 reaches PostHog by address.

Each start reports what is wrong at that start, so a problem is recorded once
for each session that meets it.

The package side asks this same file how a server would start: `warm-cache`
and `doctor` load it through `claudlobby/mcp_direct.py`, so neither can
disagree with what a bot runs. Stdlib only, Python 3.9.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, NamedTuple, Optional, Tuple

FILENAME = "connector-launch.py"
GRAMMAR_FILENAME = "mcp-package-grammar.py"

#: Under the data root. Per version, so a pin bump never rewrites a copy a
#: running server has open.
INSTALL_ROOT = ("state", "mcp", "npm")

#: The one reason `host cache warm` can fix. Every other reason is about the
#: package.
NOT_INSTALLED = "not installed"

#: A plain node script, so `node <path>` runs exactly what npx's `sh -c <bin>`
#: does. A shebang with arguments (`env -S node --flag`) would lose them under
#: `node <path>`, and a shell script is not node at all: both keep npx.
_NODE_SHEBANG = re.compile(r"#!\s*(?:/usr/bin/env\s+node|/\S*/node)\s*")

class UsageError(ValueError):
    """The arguments are not the shape the composer writes."""


class Entry(NamedTuple):
    """One composed entry, read back from its arguments."""

    server: str
    needs: Tuple[str, ...]
    required: Tuple[str, ...]
    binary: str
    command: str
    args: Tuple[str, ...]


class Launch(NamedTuple):
    """How a server starts: the argv to exec, and how it was chosen.

    ``how`` is ``pinned`` (the installed copy), ``global`` (the fragment's
    binary on PATH), ``npx`` (with ``reason`` saying why neither ran) or
    ``as-composed`` (any server that is not npx's).
    """

    argv: List[str]
    how: str
    spec: str
    reason: str


# --- the composed entry ---------------------------------------------------------


def parse(argv) -> Entry:
    """Read an entry's arguments back: the composer's form, or UsageError."""
    argv = list(argv)
    if not argv or not argv[0] or argv[0].startswith("-"):
        raise UsageError("the first argument is the server's name")
    server, rest = argv[0], argv[1:]
    found = {"--needs": "", "--required": "", "--binary": ""}
    while rest and rest[0] != "--":
        if rest[0] not in found or len(rest) < 2:
            raise UsageError(f"unexpected {rest[0]!r} before --")
        found[rest[0]] = rest[1]
        rest = rest[2:]
    if len(rest) < 2:
        raise UsageError("expected -- and then the server's command")

    def names(text: str) -> Tuple[str, ...]:
        return tuple(n for n in text.split(",") if n)

    needs, required = names(found["--needs"]), names(found["--required"])
    if not set(required) <= set(needs):
        raise UsageError("every --required name is also a --needs name")
    return Entry(server, needs, required, found["--binary"], rest[1], tuple(rest[2:]))


# --- the pinned copy ------------------------------------------------------------


def install_dir(root: Path, bare: str, version: str) -> Path:
    """The prefix one pinned package installs into."""
    return Path(root).joinpath(*INSTALL_ROOT) / f"{bare}@{version}"


def package_dir(root: Path, bare: str, version: str) -> Path:
    """The installed package itself, inside its prefix."""
    return install_dir(root, bare, version) / "node_modules" / bare


def pinned(g, spec: Optional[str]) -> Optional[Tuple[str, str]]:
    """``(bare, version)`` for an EXACT pin, else None: `is_pinned`'s rule, so
    a range or a dist-tag (whatever the registry serves today) is never
    installed as if it were a version."""
    if not spec or not g.is_pinned("npx", spec):
        return None
    bare = g.bare_name("npx", spec)
    version = spec[len(bare) + 1:]
    if not version or spec != f"{bare}@{version}":
        return None
    return bare, version


def entry_point(pkg_dir: Path, bare: str) -> Tuple[Optional[Path], str]:
    """The script npx would run for an installed package, or why there is none.

    npx's own rule (libnpmexec ``getBinFromManifest``): a single bin target,
    else the bin named after the unscoped package. Anything else is ambiguous,
    and npx itself refuses it.
    """
    pkg_dir = Path(os.path.normpath(pkg_dir))
    try:
        manifest = json.loads((pkg_dir / "package.json").read_text())
    except FileNotFoundError:
        return None, NOT_INSTALLED
    except (OSError, ValueError) as exc:
        return None, f"unreadable package.json ({exc.__class__.__name__})"
    unscoped = bare.split("/", 1)[-1]
    bins = manifest.get("bin") if isinstance(manifest, dict) else None
    if isinstance(bins, str):
        bins = {unscoped: bins}
    if not isinstance(bins, dict) or not bins:
        return None, "package.json declares no bin"
    if len(set(bins.values())) == 1:
        rel = next(iter(bins.values()))
    elif unscoped in bins:
        rel = bins[unscoped]
    else:
        return None, f"cannot tell which bin npx would run ({', '.join(sorted(bins))})"
    if not isinstance(rel, str) or not rel:
        return None, "package.json bin entry is not a path"
    path = Path(os.path.normpath(pkg_dir / rel))
    if pkg_dir not in path.parents:
        return None, "bin entry points outside the package"
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            first = fh.readline().rstrip("\r\n")
    except OSError:
        return None, "entry point missing"
    if not _NODE_SHEBANG.fullmatch(first):
        return None, f"entry point is not a plain node script (first line {first[:60]!r})"
    return path, ""


def resolve(
    command: str,
    args,
    root: Optional[Path],
    g,
    binary: str = "",
    which: Callable[[str], Optional[str]] = shutil.which,
) -> Launch:
    """How a server starts on this computer, and if it keeps npx, why.

    Only an `npx` server is changed. Its exact pin runs from the installed
    copy first: a global binary is whatever version someone installed, and the
    copy is the fragment's own pin. The fragment's global binary comes next,
    and npx last. ``g`` is the package grammar; ``root`` the data root, or None
    when it is not known.
    """
    args = list(args)
    if command != "npx":
        return Launch([command, *args], "as-composed", "", "")
    spec, rest = g.split_npx_args(args)
    if not spec:
        # Nothing is known to drop from the args, so no binary can stand in.
        return Launch([command, *args], "npx", "", "names no package")
    if root is None:
        reason = "CLAUDLOBBY_ROOT is not set, so the installed copy cannot be found"
    else:
        pin = pinned(g, spec)
        if pin is None:
            reason = "not an exact version pin"
        else:
            entry, reason = entry_point(package_dir(root, *pin), pin[0])
            if entry is not None:
                return Launch(["node", str(entry), *rest], "pinned", spec, "")
    found = which(binary) if binary else None
    if found:
        return Launch(["node", found, *rest], "global", spec, reason)
    return Launch([command, *args], "npx", spec, reason)


# --- reporting ------------------------------------------------------------------


def _emit(event: str, data: dict, withheld) -> None:
    """Best effort: one fleet event (registered in `claudlobby/plane/registries.py`)
    through the one door, in a detached shell
    this process never waits on. The variables in ``withheld``, and any other
    variable holding one of their values (an entry's `env` can copy a key
    under another name), are left out of that shell's environment, so no key
    this server reads reaches a process this file adds."""
    seam = os.environ.get("CONNECTOR_LAUNCH_EVENTS_FILE")
    if seam:
        with open(seam, "a") as fh:
            fh.write(json.dumps({"type": event, "data": data}, sort_keys=True) + "\n")
        return
    if os.environ.get("PLANE_EMIT_DISABLED") == "1":
        return
    # The lib-common of this file's own release. An explicitly empty bot dir and
    # the session's BOT_ID name the bot without trusting the working directory.
    lib = str(Path(__file__).resolve().parent)
    script = ('( . "$1/lib-common.sh" >/dev/null 2>&1 || exit 0; '
              'emit_fleet_event "$2" connector-launch "$3" "" "$4" ) '
              '</dev/null >/dev/null 2>&1 &')
    names = set(withheld)
    values = {os.environ[n] for n in names if os.environ.get(n)}
    env = {k: v for k, v in os.environ.items() if k not in names and v not in values}
    try:
        subprocess.run(
            ["bash", "-c", script, "connector-launch", lib, event,
             json.dumps(data, sort_keys=True), os.environ.get("BOT_ID", "")],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _say(text: str) -> None:
    print(f"connector-launch: {text}", file=sys.stderr, flush=True)


def _validate_line() -> str:
    fleet = os.environ.get("FLEET_NAME", "")
    return f"claudlobby --fleet {fleet} config validate" if fleet else "claudlobby config validate"


def _load_grammar():
    """The package grammar beside this file, or None when it cannot be read."""
    path = Path(__file__).resolve().parent / GRAMMAR_FILENAME
    try:
        spec = importlib.util.spec_from_file_location("mcp_package_grammar", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except (OSError, SyntaxError, ImportError):
        return None


def missing_copies(files, root: Path, g) -> List[str]:
    """The exact npx pins the bots' composed ``files`` start, with no copy
    under ``state/mcp/npm/``.

    Read from what the bots launch, not from the library: a pin no bot uses is
    never installed, and counting it would keep the probe failing for good. A
    copy that installed but cannot run (its entry point is a shell script, say)
    is there: `install` keeps it so its reason lasts, and asking again would
    never change the answer. A file that cannot be read is skipped; doctor
    names it.
    """
    out = set()
    for name in files:
        try:
            servers = json.loads(Path(name).read_text()).get("mcpServers") or {}
        except (OSError, ValueError, AttributeError):
            continue
        for server in servers.values():
            if not isinstance(server, dict) or Path(str(server.get("command", ""))).name != FILENAME:
                continue
            try:
                entry = parse(server.get("args") or [])
            except UsageError:
                continue
            if entry.command != "npx":
                continue
            spec, _rest = g.split_npx_args(list(entry.args))
            pin = pinned(g, spec)
            if pin and not (package_dir(root, *pin) / "package.json").is_file():
                out.add(spec)
    return sorted(out)


def _missing_copies_main(files) -> int:
    """`--missing-copies <.mcp.json>...`: one missing pin per line out.
    `check-npx-cache.sh` asks this, so its daily run installs a missing copy."""
    raw_root = os.environ.get("CLAUDLOBBY_ROOT", "")
    g = _load_grammar()
    if not os.path.isabs(raw_root) or g is None:
        _say("--missing-copies needs an absolute CLAUDLOBBY_ROOT and the package grammar")
        return 2
    for spec in missing_copies(files, Path(raw_root), g):
        print(spec)
    return 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--missing-copies"]:
        return _missing_copies_main(argv[1:])
    try:
        entry = parse(argv)
    except UsageError as exc:
        _say(f"{exc}. Usage: {FILENAME} <server> [--needs A,B] [--required A] "
             "[--binary NAME] -- <command> [args...]")
        return 2

    empty = [n for n in entry.needs if not os.environ.get(n)]
    missing = [n for n in empty if n in entry.required]
    if missing:
        fix = (f"Set {', '.join(missing)} in the fleet's .env or this bot's own, then restart "
               f"the bot. `{_validate_line()}` lists every empty key.")
        _say(f"{entry.server} not started: {', '.join(missing)} "
             f"{'is' if len(missing) == 1 else 'are'} empty, and it cannot work without "
             f"{'it' if len(missing) == 1 else 'them'}. {fix}")
        _emit("connector_not_started", {"server": entry.server, "empty": missing, "fix": fix},
              entry.needs)
        return 1
    if empty:
        fix = f"Set {', '.join(empty)} if this server needs it. `{_validate_line()}` lists every empty key."
        _say(f"{entry.server}: {', '.join(empty)} empty; starting anyway. {fix}")
        _emit("connector_key_empty", {"server": entry.server, "empty": empty, "fix": fix}, entry.needs)

    raw_root = os.environ.get("CLAUDLOBBY_ROOT", "")
    root = Path(raw_root) if os.path.isabs(raw_root) else None
    g = _load_grammar() if entry.command == "npx" else None
    if entry.command == "npx" and g is None:
        launch = Launch([entry.command, *entry.args], "npx", "",
                        f"{GRAMMAR_FILENAME} beside this file is unreadable")
    else:
        launch = resolve(entry.command, entry.args, root, g, entry.binary)
    if launch.how == "npx":
        fix = ("Run `claudlobby host cache warm`; the daily reload also runs it."
               if launch.reason == NOT_INSTALLED else
               "It keeps npx, which works but leaves an npm process resident beside it.")
        _say(f"{entry.server} starts through npx ({launch.spec or 'no package'}: "
             f"{launch.reason}). {fix}")
        _emit("connector_npx_fallback", {"server": entry.server, "package": launch.spec,
                          "reason": launch.reason, "fix": fix}, entry.needs)
    try:
        os.execvp(launch.argv[0], launch.argv)
    except OSError as exc:
        _say(f"{entry.server} could not start {launch.argv[0]!r}: {exc}")
        return 127


if __name__ == "__main__":
    sys.exit(main())
