#!/usr/bin/env python3
"""connector-launch.py: start one of a bot's local MCP servers (#3399, 1d and 1e).

Every server a bot runs on this computer starts through this file. The
composer writes each `.mcp.json` entry as

    command: <native dir>/connector-launch.py
    args:    [<server>, --needs A,B, --required A, --binary NAME, --as-of DATE,
              --wrapper PATH, --, <command>, <args>...]

so the entry itself says which variables the server reads (names only, never
values), which of them it cannot work without, the global binary its
fragment allows, the day its pin was last checked (the fragment's
`_resolve_as_of`, for an npx or uvx server), and the script, if any, that the
server starts inside (the fragment's `_wrapper`). The options are left out
when empty.

At each start it:

1. Reads the named variables from its own environment: the bot session's,
   which the server inherits, plus the entry's `env`, which Claude Code has
   already filled in. A variable Claude Code could not fill still holds the
   reference to itself (`NOTION_TOKEN=${NOTION_TOKEN}`, seen on a canary,
   2026-12-15), and counts as empty. A REQUIRED one that is empty starts
   nothing, because the server would start signed in as nobody and every call
   would fail. It says so on stderr, which Claude Code keeps for a failed
   server, and records a critical fleet event. One that is needed but not
   required is recorded, and the server starts as before. A key some check rejected still starts: that
   check may be out of date, and this file reads no check.
2. For an `npx` server, runs the fragment's exact pin from the copy
   `host cache warm` installs under `state/mcp/npm/`, else the fragment's
   global binary, and only then `npx`. `npx` keeps an `npm exec` process
   resident beside the server for the server's whole life: measured on the
   Pi, 2026-09-29, 41 of them held 45 MB private and 1,388 MB of swap. A fall
   back to `npx` is recorded with its reason.
3. With a date (1e), runs the copy installed as of that day: for `npx`, under
   `state/mcp/npm/<date>/`; for `uvx`, a virtual environment under
   `state/mcp/uv/<date>/`, whose Python this file runs on the entry's command
   itself, so no `uv` process stays beside the server. An exact pin fixes only
   its own package; the date fixes everything under it, so a new release of a
   dependency cannot change what runs (`mcp` 2.0 broke two pinned servers that
   way, #3494). When the copy is missing or its Python is gone, the server
   starts through `npx --before=<cutoff>` or `uvx --exclude-newer <cutoff>`,
   which resolve as of the same day, and the fall back is recorded with its
   reason. A dated server never runs the global binary: that is whatever
   version someone installed. A `uvx` server with no date starts as composed,
   as it did before 1e.
4. Replaces itself with the server (`exec`), so it adds no process, leaves
   the environment as it found it, and the server's exit status is the
   server's own. It puts no key on a command line. PostHog's bridge still
   carries its key in its own args, until phase 4 reaches PostHog by address.
   With `--wrapper`, it replaces itself with that script instead, given the
   server's command from steps 2 and 3 as its arguments: the GitHub App's
   token refresher (`github-app-mcp-wrapper.py`) runs the GitHub server as its
   child that way, from the same copy `github.json` starts, and respawns it
   with each new token.

Each start reports what is wrong at that start, so a problem is recorded once
for each session that meets it.

`host cache warm` and `host doctor` ask this same file how a server would start,
loading it through `claudlobby/mcp_direct.py`, and `check-npx-cache.sh` runs it
with `--cache-check`, so none of them can disagree with what a bot runs. Stdlib
only, Python 3.9.
"""

from __future__ import annotations

# Only what every start uses is imported here: each server start pays for
# these, so `subprocess`, `shutil` and `importlib` load where they are needed.
import json
import os
import re
import stat
import sys
from collections import namedtuple
from collections.abc import Callable
from pathlib import Path

FILENAME = "connector-launch.py"
GRAMMAR_FILENAME = "mcp-package-grammar.py"

#: Under the data root. Per version, and per date for a dated pin, so neither
#: a pin bump nor a date bump ever rewrites a copy a running server has open:
#: the new copy is installed beside the old one.
#: An npx pin's copy is an npm prefix; a uvx pin's, a virtual environment.
#: Its keys are the grammar's `WARM_RUNTIMES` (a test holds them equal), named
#: here too so a start whose grammar cannot be loaded still knows a dated server.
COPY_ROOTS = {"npx": ("state", "mcp", "npm"), "uvx": ("state", "mcp", "uv")}

#: What each runtime leaves resident beside a server it starts.
_RESIDENT = {"npx": "an npm process", "uvx": "a uv process"}

#: The reasons `host cache warm` can fix. Every other reason is about the
#: package or the fragment.
NOT_INSTALLED = "not installed"
PYTHON_GONE = "its Python is gone"
WARM_FIXES = frozenset({NOT_INSTALLED, PYTHON_GONE})

#: What a `cache_check` row names first when it names a missing copy, where any
#: other row names its runtime.
MISSING_COPY = "copy"

#: `_resolve_as_of`: a calendar date, YYYY-MM-DD.
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

#: A plain node script, so `node <path>` runs exactly what npx's `sh -c <bin>`
#: does. A shebang with arguments (`env -S node --flag`) would lose them under
#: `node <path>`, and a shell script is not node at all: both keep npx.
_NODE_SHEBANG = re.compile(r"#!\s*(?:/usr/bin/env\s+node|/\S*/node)\s*")

class UsageError(ValueError):
    """The arguments are not the shape the composer writes."""


#: One composed entry, read back from its arguments.
Entry = namedtuple("Entry", "server needs required binary command args as_of wrapper")

#: How a server starts: the argv to exec, and how it was chosen. ``how`` is
#: ``pinned`` (the installed copy), ``global`` (the fragment's binary on PATH),
#: ``npx`` or ``uvx`` (with ``reason`` saying why no copy ran) or
#: ``as-composed`` (any other server, and a uvx one with no date).
Launch = namedtuple("Launch", "argv how spec reason")

#: Why a server with a command is not read back: its file predates this one.
COMPOSED_BEFORE = "composed before the connector launcher"


# --- the composed entry ---------------------------------------------------------


def parse(argv) -> Entry:
    """Read an entry's arguments back: the composer's form, or UsageError."""
    argv = list(argv)
    if not argv or not argv[0] or argv[0].startswith("-"):
        raise UsageError("the first argument is the server's name")
    server, rest = argv[0], argv[1:]
    found = {"--needs": "", "--required": "", "--binary": "", "--as-of": "", "--wrapper": ""}
    while rest and rest[0] != "--":
        if rest[0] not in found or len(rest) < 2:
            raise UsageError(f"unexpected {rest[0]!r} before --")
        found[rest[0]] = rest[1]
        rest = rest[2:]
    if len(rest) < 2:
        raise UsageError("expected -- and then the server's command")

    def names(text: str) -> tuple[str, ...]:
        return tuple(n for n in text.split(",") if n)

    needs, required = names(found["--needs"]), names(found["--required"])
    if not set(required) <= set(needs):
        raise UsageError("every --required name is also a --needs name")
    if found["--as-of"] and not is_date(found["--as-of"]):
        raise UsageError(f"--as-of {found['--as-of']!r} is not a YYYY-MM-DD date")
    if found["--wrapper"] and not os.path.isabs(found["--wrapper"]):
        raise UsageError(f"--wrapper {found['--wrapper']!r} is not an absolute path")
    return Entry(server, needs, required, found["--binary"], rest[1], tuple(rest[2:]),
                 found["--as-of"], found["--wrapper"])


def is_date(text) -> bool:
    """Whether ``text`` is a real calendar date written YYYY-MM-DD. The composer
    asks this too (`claudlobby/mcp_direct.py::fragment_as_of`), so it never
    writes a date this file refuses."""
    if not isinstance(text, str) or not _DATE.fullmatch(text):
        return False
    import datetime

    try:
        datetime.date.fromisoformat(text)
    except ValueError:
        return False
    return True


# --- the date ---------------------------------------------------------------------


def cutoff(as_of: str) -> str:
    """The last second of the as-of day, in UTC: the one instant npm's `--before`
    and uv's `--exclude-newer` are both given.

    Not the bare date. npm reads `2026-05-09` as the START of that day in UTC
    (`new Date("2026-05-09")`), which would leave out a pin published that day;
    uv reads it as the END of that day in the computer's own time zone. One UTC
    instant gives every computer the same tree, the point of the date."""
    return f"{as_of}T23:59:59Z"


def dated(command: str, as_of: str) -> list[str]:
    """The options that make `npx` or `uvx` resolve as of ``as_of``: none
    without a date, or for any other command."""
    if not as_of:
        return []
    if command == "npx":
        return [f"--before={cutoff(as_of)}"]
    if command == "uvx":
        return ["--exclude-newer", cutoff(as_of)]
    return []


# --- the pinned copy ------------------------------------------------------------


def copy_dir(root: Path, runtime: str, bare: str, version: str, as_of: str = "") -> Path:
    """Where one exact pin's copy lives: ``<name>@<version>`` under its
    runtime's root, and under its date when it has one."""
    base = Path(root).joinpath(*COPY_ROOTS[runtime])
    return (base / as_of if as_of else base) / f"{bare}@{version}"


def package_dir(root: Path, bare: str, version: str, as_of: str = "") -> Path:
    """An npm copy's installed package itself, inside its prefix."""
    return copy_dir(root, "npx", bare, version, as_of) / "node_modules" / bare


def copy_state(root: Path, runtime: str, bare: str, version: str, as_of: str = "") -> str | None:
    """None when the copy can run, else why not. A reason in `WARM_FIXES` is
    one `host cache warm` fixes by installing; any other is about the package,
    and an install would end the same way."""
    if runtime == "npx":
        why = entry_point(package_dir(root, bare, version, as_of), bare)[1]
    else:
        why = uv_copy_state(copy_dir(root, runtime, bare, version, as_of))
    return why or None


def copy_label(spec: str, as_of: str = "") -> str:
    """How warm and the cache check name a copy: its pin, and its date."""
    return f"{spec} as of {as_of}" if as_of else spec


def pinned(g, spec: str | None) -> tuple[str, str] | None:
    """``(bare, version)`` for an EXACT pin, else None: `is_pinned`'s rule, so
    a range or a dist-tag (whatever the registry serves today) is never
    installed as if it were a version."""
    version = g.pinned_version("npx", spec) if spec else None
    if version is None:
        return None
    bare = g.bare_name("npx", spec)
    return (bare, version) if spec == f"{bare}@{version}" else None


def entry_point(pkg_dir: Path, bare: str) -> tuple[Path | None, str]:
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


# --- the uv copy (1e) -------------------------------------------------------------

#: A PEP 508 name with no extras: the copy holds exactly this package.
_PYPI_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")


def uv_pinned(g, spec: str | None) -> tuple[str, str] | None:
    """``(bare, version)`` for a plain ``name==version`` pin, else None: a
    range is whatever the index serves today, and extras would make two pins
    of one version different copies."""
    version = g.pinned_version("uvx", spec) if spec else None
    if version is None:
        return None
    # The name is all before the first "=": anything else there (extras, a
    # range ahead of the pin) is not one package at one version.
    name = spec[:spec.index("=")].strip()
    return (g.bare_name("uvx", name), version) if _PYPI_NAME.fullmatch(name) else None


def _mode(path: Path) -> int | None:
    """The mode of what ``path`` names, following links, or None when nothing
    is there. Any other failure (a directory on the way this user cannot
    search) raises OSError: pathlib's `is_file` and `exists` swallow that on
    some Pythons and raise it on others, so this asks `os.stat` itself."""
    try:
        return os.stat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None


def _unreadable(exc: OSError) -> str:
    """Why a copy this user cannot read does not run. Not a reason warm fixes:
    it would replace a copy it cannot read."""
    return f"copy unreadable ({exc.__class__.__name__})"


def uv_copy_state(copy: Path) -> str:
    """"" when ``copy`` is a virtual environment whose Python is still there,
    else why not. Its `bin/python` links to one of uv's managed Pythons, so the
    copy lasts only as long as that Python does."""
    try:
        cfg = _mode(Path(copy) / "pyvenv.cfg")
        if cfg is None or not stat.S_ISREG(cfg):
            return NOT_INSTALLED
        if _mode(Path(copy) / "bin" / "python") is None:  # follows the link
            return PYTHON_GONE
    except OSError as exc:
        return _unreadable(exc)
    return ""


def uv_entry(copy: Path, entry: str) -> tuple[list[str] | None, str]:
    """The argv that runs ``entry`` from a uv copy, or why it cannot.

    The copy's own Python runs the command's script, so the shebang written
    while the copy sat in its temporary directory never matters."""
    state = uv_copy_state(copy)
    if state:
        return None, state
    if Path(entry).name != entry or entry in (".", ".."):
        return None, f"{entry!r} is not a command name"
    script = Path(copy) / "bin" / entry
    try:
        mode = _mode(script)
    except OSError as exc:
        return None, _unreadable(exc)
    if mode is None or not stat.S_ISREG(mode):
        return None, f"the copy has no {entry!r} command"
    return [str(Path(copy) / "bin" / "python"), str(script)], ""


# --- either copy ------------------------------------------------------------------


def _split(g, command: str, args: list) -> tuple[str, str, list]:
    """``(spec, entry, rest)``: the package, the command a uvx copy runs ("" for
    npx, whose copy names its own), and what goes to the server."""
    if command == "npx":
        spec, rest = g.split_npx_args(args)
        return spec or "", "", rest
    return g.split_uvx_args(args) or ("", "", [])


def _pin(g, command: str, spec: str) -> tuple[str, str] | None:
    return pinned(g, spec) if command == "npx" else uv_pinned(g, spec)


def _copy_argv(root: Path, command: str, bare: str, version: str, as_of: str,
               entry: str) -> tuple[list[str] | None, str]:
    """The argv that runs a copy, before the server's own args, or why none."""
    if command == "npx":
        script, why = entry_point(package_dir(root, bare, version, as_of), bare)
        return (["node", str(script)] if script is not None else None), why
    return uv_entry(copy_dir(root, command, bare, version, as_of), entry)


def copy_pin(g, command: str, args, as_of: str = "") -> tuple[str, str, str] | None:
    """``(spec, bare, version)`` of the copy a server runs from, or None when it
    runs from none (`resolve` says why). An `npx` exact pin has a copy, dated
    or not; a `uvx` exact pin has one only with a date. `host cache warm` and
    `cache_check` ask this, so they install and count exactly what starts."""
    if command not in COPY_ROOTS or (command == "uvx" and not as_of):
        return None
    spec = _split(g, command, list(args))[0]
    pin = _pin(g, command, spec) if spec else None
    return (spec, *pin) if pin else None


def resolve(
    command: str,
    args,
    root: Path | None,
    g,
    binary: str = "",
    which: Callable[[str], str | None] | None = None,
    as_of: str = "",
) -> Launch:
    """How a server starts on this computer, and if it keeps npx or uvx, why.

    An `npx` server's exact pin runs from its installed copy first, the copy
    for its date when it has one: a global binary is whatever version someone
    installed, and the copy is the fragment's own pin. With no date the
    fragment's global binary comes next, and npx last. A `uvx` server with a
    date runs its exact pin from its copy, then uvx. npx and uvx are given the
    date, so they resolve as of the same day. Every other server, and a uvx one
    with no date, starts as composed. ``g`` is the package grammar, or None
    when it could not be loaded; ``root`` the data root, or None when it is not
    known.
    """
    args = list(args)
    if command not in COPY_ROOTS or (command == "uvx" and not as_of):
        return Launch([command, *args], "as-composed", "", "")
    fallback = [command, *dated(command, as_of), *args]
    if g is None:
        return Launch(fallback, command, "", f"{GRAMMAR_FILENAME} beside this file cannot be loaded")
    spec, entry, rest = _split(g, command, args)
    if not spec:
        # Nothing is known to drop from the args, so no copy or binary can stand in.
        return Launch(fallback, command, "", "names no package")
    pin = _pin(g, command, spec)
    if root is None:
        reason = "CLAUDLOBBY_ROOT is not set, so the installed copy cannot be found"
    elif pin is None:
        reason = "not an exact version pin"
    else:
        argv, reason = _copy_argv(root, command, *pin, as_of, entry)
        if argv is not None:
            return Launch([*argv, *rest], "pinned", spec, "")
    if command == "npx" and not as_of and binary:
        if which is None:
            import shutil

            which = shutil.which
        found = which(binary)
        if found:
            return Launch(["node", found, *rest], "global", spec, reason)
    return Launch(fallback, command, spec, reason)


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
    import subprocess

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


def _report(event: str, entry, said: str, fix: str, **data) -> None:
    """Say it on stderr, which Claude Code keeps for a server, and record it."""
    _say(f"{said} {fix}")
    _emit(event, {"server": entry.server, **data, "fix": fix}, entry.needs)


def _data_root() -> Path | None:
    raw = os.environ.get("CLAUDLOBBY_ROOT", "")
    return Path(raw) if os.path.isabs(raw) else None


def _validate_line() -> str:
    fleet = os.environ.get("FLEET_NAME", "")
    return f"claudlobby --fleet {fleet} config validate" if fleet else "claudlobby config validate"


def _load_grammar():
    """The package grammar beside this file, or None when it cannot be read or
    fails as it loads. Any failure at all: a start without the grammar falls
    back loudly, and a traceback here would start no server."""
    import importlib.util

    path = Path(__file__).resolve().parent / GRAMMAR_FILENAME
    try:
        spec = importlib.util.spec_from_file_location("mcp_package_grammar", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


def local_servers(servers):
    """Each server of a composed ``mcpServers`` map that starts on this computer
    (one with a ``command``), read back: ``(name, entry, "")``, or
    ``(name, None, why)`` when it was `COMPOSED_BEFORE` this file or its
    arguments are not the composer's shape. `doctor` walks the same way."""
    for name, server in (servers or {}).items():
        if not isinstance(server, dict) or not server.get("command"):
            continue  # reached by address: nothing starts here
        if Path(str(server["command"])).name != FILENAME:
            yield name, None, COMPOSED_BEFORE
            continue
        try:
            yield name, parse(server.get("args") or []), ""
        except UsageError as exc:
            yield name, None, str(exc)


def cache_check(files, root: Path, g) -> list[tuple[str, ...]]:
    """What the bots' composed ``files`` start from that may still have to be
    downloaded, sorted, each row once however many servers share it:

    * ``(MISSING_COPY, label)``: a copy `host cache warm` would install,
      because it is missing or its Python is gone. Named with its date.
    * ``(runtime, spec, bare)``: a package that starts through npx's or uvx's
      cache, because it has no copy pin, or because its copy installed but
      cannot run (`install_copy` keeps such a copy, so its reason lasts).

    Read from what the bots launch, not from the library: warm downloads only
    what a declared bot uses, so counting any other package would keep the
    check failing for good. A file that cannot be read is skipped, and so is a
    server composed before this file; doctor names both.
    """
    out = set()
    for name in files:
        try:
            servers = json.loads(Path(name).read_text()).get("mcpServers")
        except (OSError, ValueError, AttributeError):
            continue
        for _name, entry, _why in local_servers(servers):
            spec = g.package_spec(entry.command, list(entry.args)) if entry else None
            if spec is None:
                continue
            pin = copy_pin(g, entry.command, entry.args, entry.as_of)
            why = copy_state(root, entry.command, *pin[1:], entry.as_of) if pin else "no copy pin"
            if why in WARM_FIXES:
                out.add((MISSING_COPY, copy_label(spec, entry.as_of)))
            elif why is not None:
                out.add((entry.command, spec, g.bare_name(entry.command, spec)))
    return sorted(out)


def _cache_check_main(files) -> int:
    """`--cache-check <.mcp.json>...`: `cache_check`'s rows, tab-separated, for
    `check-npx-cache.sh`. Exit 2 when it cannot answer."""
    root, g = _data_root(), _load_grammar()
    if root is None or g is None:
        _say("--cache-check needs an absolute CLAUDLOBBY_ROOT and the package grammar")
        return 2
    for row in cache_check(files, root, g):
        print(*row, sep="\t")
    return 0


def is_empty(name: str, environ=None) -> bool:
    """Whether a variable the server reads has no value: unset, empty, or
    still a reference to itself. Claude Code fills an entry's `env` from the
    session and leaves `${NAME}` as written when NAME is not set there, so an
    entry that passes a key under its own name hands the server those
    characters as its key."""
    value = (os.environ if environ is None else environ).get(name, "")
    return not value or "${" + name + "}" in value


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--cache-check"]:
        return _cache_check_main(argv[1:])
    try:
        entry = parse(argv)
    except UsageError as exc:
        _say(f"{exc}. Usage: {FILENAME} <server> [--needs A,B] [--required A] "
             "[--binary NAME] [--as-of YYYY-MM-DD] [--wrapper PATH] -- <command> [args...]")
        return 2

    empty = [n for n in entry.needs if is_empty(n)]
    missing = [n for n in empty if n in entry.required]
    if missing:
        one = len(missing) == 1
        _report("connector_not_started", entry,
                f"{entry.server} not started: {', '.join(missing)} {'is' if one else 'are'} "
                f"empty, and it cannot work without {'it' if one else 'them'}.",
                f"Set {', '.join(missing)} in the fleet's .env or this bot's own, then restart "
                f"the bot. `{_validate_line()}` lists every empty key.", empty=missing)
        return 1
    if empty:
        _report("connector_key_empty", entry,
                f"{entry.server}: {', '.join(empty)} empty; starting anyway.",
                f"Set {', '.join(empty)} if this server needs it. `{_validate_line()}` lists "
                "every empty key.", empty=empty)

    g = _load_grammar() if entry.command in COPY_ROOTS else None
    launch = resolve(entry.command, entry.args, _data_root(), g, entry.binary, as_of=entry.as_of)
    if launch.how in COPY_ROOTS:
        dated_as = {"as_of": entry.as_of} if entry.as_of else {}
        # Both names written out: the event registry test reads them here.
        _report("connector_npx_fallback" if launch.how == "npx" else "connector_uvx_fallback", entry,
                f"{entry.server} starts through {launch.how} "
                f"({launch.spec or 'no package'}: {launch.reason}).",
                "Run `claudlobby host cache warm`; the daily connector-copies job also runs it."
                if launch.reason in WARM_FIXES else
                f"It keeps {launch.how}, which works but leaves {_RESIDENT[launch.how]} "
                "resident beside it.",
                package=launch.spec, reason=launch.reason, **dated_as)
    # A wrapper runs the server as its child, so it is given the command this
    # start resolved: the same copy, or the same dated fall back, as without it.
    argv = [entry.wrapper, *launch.argv] if entry.wrapper else launch.argv
    try:
        os.execvp(argv[0], argv)
    except OSError as exc:
        _say(f"{entry.server} could not start {argv[0]!r}: {exc}")
        return 127


if __name__ == "__main__":
    sys.exit(main())
