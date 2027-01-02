"""Shared fixtures for claudlobby tests."""

from __future__ import annotations
import argparse
import hashlib
import http.server
import json
import os
import shutil
import shlex
import socketserver
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from textwrap import dedent

import pytest

import claudlobby

_TEST_TREE = Path(__file__).resolve().parent.parent
REALBOOT_HOST_CREDS = Path.home() / ".claude" / ".credentials.json"
if Path(claudlobby.__file__).resolve().parent != _TEST_TREE / "claudlobby":
    raise pytest.UsageError("test package origin does not match the tree under test")

from claudlobby.config import DEFAULT_GUARDRAILS, DEFAULT_RESOURCES


def _require_prepared_resources():
    package = _TEST_TREE / "claudlobby"
    metadata = package / "_artifact.json"
    guidance = "prepare resources in this disposable checkout with tests/prepare_resources.py"
    try:
        manifest = json.loads(metadata.read_text())
        sources = manifest["resource_sources"]
        if not isinstance(sources, list) or not sources:
            raise ValueError("missing source inventory")
        indexed = subprocess.check_output(
            ["git", "ls-files", "-z", "--", "claudlobby/_runtime_scripts", "library",
             "templates", "fleet.yaml.seed", "fleet.yaml.example",
             "projects.yaml.seed", ".env.seed.example", "missions/fleet.md.seed",
             "examples/teams/*/fleet.yaml"],
            cwd=_TEST_TREE, timeout=10).decode().split("\0")
        indexed = {name for name in indexed if name and name not in {
            "claudlobby/_runtime_scripts/CLAUDE.md",
            "claudlobby/_runtime_scripts/personal/finance-presync.sh"}}
        if indexed != set(sources):
            raise ValueError("prepared resource inventory differs from the source index")
        for name in sources:
            source = _TEST_TREE / name
            # Runtime scripts are authored at their installed package path.
            target = (source if name.startswith("claudlobby/_runtime_scripts/")
                      else package / "_resources" / "seeds" / name if name in {
                          "fleet.yaml.seed", "fleet.yaml.example", "projects.yaml.seed",
                          ".env.seed.example", "missions/fleet.md.seed"} or name.startswith("examples/teams/")
                      else package / "_resources" / name)
            if (not source.is_file() or not target.is_file()
                    or hashlib.sha256(source.read_bytes()).digest() != hashlib.sha256(target.read_bytes()).digest()
                    or source.stat().st_mode & 0o111 != target.stat().st_mode & 0o111):
                raise ValueError(f"stale prepared resource: {name}")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        raise pytest.UsageError(f"{guidance}: {exc}") from exc


# The variables git itself scopes to one repository.
_GIT_REPOSITORY_VARIABLES = subprocess.check_output(
    ["git", "rev-parse", "--local-env-vars"], text=True, timeout=10).split()


def _forget_ambient_git(patch):
    """Drop the repository variables the suite inherited.

    An exported GIT_DIR, GIT_WORK_TREE or GIT_INDEX_FILE (from a hook, a wrapper
    or a test runner) redirects every repository a fixture builds, and
    GIT_CONFIG_COUNT adds config above every composed gitconfig; either failure
    reads as a flake or a stale checkout (#1015). The list is git's own: a
    caller's GIT_CONFIG_GLOBAL or GIT_TRACE is not on it, and stays theirs."""
    for key in _GIT_REPOSITORY_VARIABLES:
        patch.delenv(key, raising=False)


# The resource check runs git before any fixture exists to isolate it.
with pytest.MonkeyPatch.context() as _import_patch:
    _forget_ambient_git(_import_patch)
    _require_prepared_resources()


_HOME_KEYS = ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "TMPDIR")


def _short_test_directory(prefix):
    candidates = (os.environ.get("CLAUDLOBBY_TEST_TMPDIR"), "/tmp", os.environ.get("TMPDIR"))
    for candidate in dict.fromkeys(candidates):
        if not candidate:
            continue
        try:
            return Path(tempfile.mkdtemp(prefix=prefix, dir=candidate)).resolve()
        except OSError:
            continue
    raise pytest.UsageError("no writable short test temp root; set CLAUDLOBBY_TEST_TMPDIR")


def _isolate_home(patch, base):
    for key, name in zip(_HOME_KEYS, ("home", "config", "cache", "state", "data", "tmp")):
        directory = base / name
        directory.mkdir(parents=True, exist_ok=True)
        patch.setenv(key, str(directory))
    patch.setattr(tempfile, "tempdir", str(base / "tmp"))


def _silence_plane(patch):
    patch.setenv("PLANE_EMIT_DISABLED", "1")
    for key in ("CLAUDLOBBY_ROOT", "CLAUDLOBBY_CLI", "PLANE_SOCKET", "PLANE_EMIT_CLI",
                "FLEET_NAME", "CLAUDLOBBY_FLEET"):
        patch.delenv(key, raising=False)


# A failed session leaves this file in the root it keeps (#3102).
_KEPT_MARKER = ".retained"
# Failed sessions' roots kept, this session's included, as pytest's own
# tmp_path_retention_count counts its base temps.
_KEPT_ROOTS = 3
# A running session makes a t-* directory in its root for every test, so a
# root unchanged this long belongs to a session that was killed (or ran
# before roots were marked).
_STALE_ROOT_SECONDS = 6 * 60 * 60


def _sweep_session_roots(parent, own, now):
    """Bound the ct-* roots that earlier sessions left in *parent* (#3102).

    Keeps the newest _KEPT_ROOTS - 1 marked roots (with *own*, _KEPT_ROOTS
    failed sessions' files), and removes unmarked roots unchanged for
    _STALE_ROOT_SECONDS. Never touches *own*, another user's directory, or
    a ct-* entry that is not a session root."""
    marked, stale = [], []
    for root in parent.glob("ct-*"):
        try:
            if (root == own or root.is_symlink() or not (root / "home").is_dir()
                    or root.stat().st_uid != os.getuid()):
                continue
            marker = root / _KEPT_MARKER
            if marker.is_file():
                marked.append((marker.stat().st_mtime, root))
            elif now - root.stat().st_mtime > _STALE_ROOT_SECONDS:
                stale.append(root)
        except OSError:
            continue
    marked.sort(reverse=True)
    for root in [root for _, root in marked[_KEPT_ROOTS - 1:]] + stale:
        # Another session may be sweeping the same root. Python 3.11 then still raises, whatever
        # ignore_errors says, when a folder goes between its open and its fstat. Another session's
        # leftovers are no reason to fail a test.
        with suppress(OSError):
            shutil.rmtree(root, ignore_errors=True)


# Set to 1 where the host itself is thrown away after the run (test.yml). A
# passed session then leaves its root behind: deleting every test's files took
# a Linux shard up to 80 seconds, charged to whichever test ran last.
_DISPOSABLE_HOST = "CLAUDLOBBY_TEST_DISPOSABLE_HOST"

# The session directory a failed session kept, for pytest_terminal_summary to name.
_KEPT_SESSION_DIRECTORY = pytest.StashKey[Path]()


@pytest.fixture(scope="session", autouse=True)
def _isolate_plane_session(tmp_path_factory, request):
    """Guard session fixtures too; undo only our changes when pytest exits.

    Collection-time subprocesses must use constructed_env themselves: no
    fixture can protect code that ran before fixture setup.
    """
    # Keep Unix socket paths short and environment state outside tests' data
    # directories. A nested pytest tmp_path can exceed sun_path before tmux
    # even opens its socket, and adding children changes directory-scan tests.
    base = _short_test_directory("ct-")
    _sweep_session_roots(base.parent, own=base, now=time.time())
    with pytest.MonkeyPatch.context() as patch:
        _isolate_home(patch, base)
        _silence_plane(patch)
        _forget_ambient_git(patch)
        # Installed-wheel subprocesses must import their own package, not a
        # source tree inherited from the parent validation environment (#1316).
        patch.delenv("PYTHONPATH", raising=False)
        # Pytest chooses this lazily. Initialize it while TMPDIR belongs to
        # the session, before a function fixture selects a shorter-lived dir.
        tmp_path_factory.getbasetemp()
        yield base
    if request.session.testsfailed:
        # Kept to be read. pytest usually runs this teardown inside the last
        # test's, with output captured, so a line printed here showed only when
        # that test failed (#3102); pytest_terminal_summary names it instead.
        (base / _KEPT_MARKER).touch()
        request.config.stash[_KEPT_SESSION_DIRECTORY] = base
    elif os.environ.get(_DISPOSABLE_HOST) != "1":
        shutil.rmtree(base)


def pytest_terminal_summary(terminalreporter, config):
    """Name the directory a failed session kept, whichever test ran last.

    The terminal reporter writes outside output capture, once every test and
    every session fixture has finished."""
    kept = config.stash.get(_KEPT_SESSION_DIRECTORY, None)
    if kept is not None:
        terminalreporter.write_line(f"retained failed-test files: {kept}")


@pytest.fixture(scope="session", autouse=True)
def _web_servers_start_without_a_name_lookup():
    """A web server that a test starts in this process would look up the name of its address,
    which no test reads. Where that lookup gets no answer it takes 35 seconds, as on GitHub's
    Macs."""
    def bind(server):
        socketserver.TCPServer.server_bind(server)
        server.server_name, server.server_port = server.server_address[:2]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(http.server.HTTPServer, "server_bind", bind)
        yield


@pytest.fixture(autouse=True)
def _path_is_left_as_found():
    """A test that changes PATH for good fails itself, not the later tests in its
    process that then cannot find a program. The fixtures below ask for this one
    before monkeypatch, so that monkeypatch has already put its own changes back."""
    before = os.environ.get("PATH")
    yield
    after = os.environ.get("PATH")
    if after != before:
        if before is None:
            del os.environ["PATH"]
        else:
            os.environ["PATH"] = before
        pytest.fail(f"this test left PATH changed\nbefore: {before}\nafter:  {after}", pytrace=False)


@pytest.fixture(autouse=True)
def _cards_name_the_same_account(_path_is_left_as_found, monkeypatch):
    """A card says which account the bots run in, and what it has of administrator rights. That is the account of whoever
    runs the tests, so every test gets the same one. A test of the look itself calls what is behind ``facts``.

    It asks for ``_path_is_left_as_found`` before ``monkeypatch``, as every fixture here that uses monkeypatch does."""
    from claudlobby import runs_as
    monkeypatch.setattr(runs_as, "facts", lambda: {"account": "example", "team_account": False, "administrator": "not_seen"})


@pytest.fixture(autouse=True)
def _umask_is_put_back():
    """The product's own jobs and installers set umask 077 for good, which is right for a process of
    their own. A test that calls one in this process would leave it to every later test, whose files
    then get other permissions."""
    before = os.umask(0o077)  # it can only be read by setting it
    os.umask(before)
    yield
    os.umask(before)


@pytest.fixture(autouse=True)
def _isolate_claudlobby_root(_path_is_left_as_found, monkeypatch, _isolate_plane_session):
    """Reset the default for each test; explicit local overrides still win."""
    # The session owns cleanup after every test monkeypatch has been undone.
    # Deleting here runs before this dependent monkeypatch fixture tears down;
    # source-state tests deliberately replace os.scandir and break rmtree then.
    base = Path(tempfile.mkdtemp(prefix="t-", dir=_isolate_plane_session)).resolve()
    _isolate_home(monkeypatch, base)
    _silence_plane(monkeypatch)
    from claudlobby import paths
    original = paths._is_host_data_root

    def refuse_source_checkout(path):
        resolved = Path(path).resolve()
        if resolved == _TEST_TREE or resolved.is_relative_to(_TEST_TREE):
            raise AssertionError("cwd discovery reached the source checkout; pass a private --root")
        return original(path)

    monkeypatch.setattr(paths, "_is_host_data_root", refuse_source_checkout)
    yield base


@pytest.fixture(autouse=True)
def _isolate_host_override(_path_is_left_as_found, monkeypatch):
    """A host that runs the suite may carry a real host override
    (~/.config/claudlobby/system.yaml, #1251). Point the loader at a file that
    does not exist, or every host-job assertion reads that host's pauses."""
    monkeypatch.setenv("CLAUDLOBBY_HOST_SYSTEM_YAML", "/nonexistent/claudlobby-host-override.yaml")


from tests.quarantine_policy import pytest_collection_modifyitems  # noqa: F401


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Say which list a failed ``pin`` test holds, and where its refresh steps are."""
    report = (yield).get_result()
    mark = item.get_closest_marker("pin")
    if mark is not None and report.failed:
        name, steps = "".join(mark.args[:1]), mark.kwargs.get("steps")
        report.sections.append(("Pinned list", f"{name}. If the change is meant, refresh it: {steps}."))


# Captures chat id, the (expanded) state dir the caller resolved, and the
# message — the observation point for the emit_* fleet-signal paths.
TG_STUB = (
    "#!/bin/bash\n"
    'printf "%s|%s|%s\\n" "$TELEGRAM_GROUP_CHAT_ID" "$TELEGRAM_STATE_DIR" "$1" >> "$TG_CAPTURE"\n'
)


def read_fleet_events(root, *, allow_absent=False):
    """Every fleet event on the plane under <root>, rendered as the legacy
    JSONL rows (compact, one per line, oldest first). An absent or staged-only
    plane is a test setup error unless the caller explicitly allows it.
    F18 closure R1: the state/events/ file this once
    concatenated is gone; the rows a door lands (bot-, fleet- or
    host-anchored) come back in the exact row shape the file had, so an
    assertion like `'"type":"disk_high"' in read_fleet_events(root)` keeps
    its meaning. Negative reads require a served recording channel: staged
    batches have not become queryable facts and must not count as silence."""
    plane = Path(root) / "state" / "plane"
    staged = tuple((plane / "staged").glob("*.batch"))
    if staged:
        raise AssertionError(f"{len(staged)} plane batch(es) staged but not committed")
    db = plane / "plane.db"
    if not db.exists():
        if allow_absent:
            return ""
        raise AssertionError("plane database is absent; enable fixture recording before reading events")
    from claudlobby.plane.db import connect_ro
    pr = load_lib_module("plane-readers")
    conn = connect_ro(db)
    try:
        rows = conn.execute(
            "SELECT e.occurred_at, e.event, e.severity, e.subject_kind, e.subject_alias,"
            " e.detail, e.detail_truncated, f.alias FROM events e"
            " LEFT JOIN identity_registry f ON f.uid = e.fleet_uid"
            " WHERE e.source_ref LIKE 'fleet-events:%' ORDER BY e.ingest_seq").fetchall()
    finally:
        conn.close()
    return "".join(
        json.dumps(pr.public(pr.legacy_event_row(*row)), separators=(",", ":")) + "\n"
        for row in rows)


def socket_misses(root):
    """Why each door under <root> that tried the daemon had to stage, oldest first."""
    log = Path(root) / "state/plane/.socket-arms"
    return [row.split("\t")[5] for row in log.read_text().splitlines()] if log.exists() else []


def replay_staged(root, *, served_after=None):
    """Record what the doors under <root> staged, as a daemon's next start does.
    A door that waits out its one-second deadline stages its batch, and so do the
    doors in the cooldown that follows. A fixture that stops its daemon beats the
    replay that would record them, so it calls this before a test reads rows.

    A fixture that served a daemon passes how many misses preceded it. Only a
    slow daemon may cause one after that: a door that could not reach the daemon,
    or was refused, must not pass because its batch is replayed here."""
    if served_after is not None:
        misses = socket_misses(root)[served_after:]
        assert set(misses) <= {"timeout"}, misses
    if not any((Path(root) / "state/plane/staged").glob("*.batch")):
        return
    from claudlobby.plane.daemon import PlaneDaemon
    daemon = PlaneDaemon(root)
    try:
        report = daemon._replay_staged()
        assert not report.error and not report.quarantined and not report.spooled, report
    finally:
        daemon.writer.close()


class ScratchPlaneEnv:
    """Couple a recording opt-in to storage and transports owned by pytest."""

    def __init__(self, base: Path, cli: Path):
        self.base = base.resolve()
        self.cli = cli.resolve()
        self._socket_dirs = []

    def _owned(self, path: Path, label: str, *, sockets=False) -> Path:
        resolved = Path(path).resolve()
        owners = [self.base]
        if sockets:
            owners.extend(d.resolve() for d in self._socket_dirs)
        if not any(resolved != owner and resolved.is_relative_to(owner) for owner in owners):
            raise ValueError(f"{label} must be inside a fixture-owned directory: {path}")
        return resolved

    def socket_dir(self) -> Path:
        """Allocate and register one short directory for a real Unix daemon.

        macOS sun_path cannot hold pytest's long basetemp paths. This owns
        exactly the mkdtemp directory, never all of /tmp.
        """
        directory = _short_test_directory("pe-")
        self._socket_dirs.append(directory)
        return directory

    def close(self):
        for directory in self._socket_dirs:
            shutil.rmtree(directory)

    def __call__(self, root: Path, *, socket: Path | None = None,
                 cli: Path | None = None, initialize: bool = False) -> dict[str, str]:
        root = self._owned(root, "Plane root")
        source = Path(__file__).resolve().parent.parent
        if root == source or root.is_relative_to(source):
            raise ValueError("Plane root must not be the source checkout")
        default_socket = socket is None
        socket = self._owned(socket if socket is not None else root / "no-daemon.sock",
                             "Plane socket", sockets=True)
        if default_socket and socket.exists():
            raise ValueError(f"default Plane socket must be absent: {socket}")
        if cli is None:
            cli = self.cli
        elif Path(cli).resolve() != self.cli:
            cli = self._owned(cli, "Plane CLI")
        if initialize:
            from tests.plane_setup import initialize_plane
            initialize_plane(root)
        return {"CLAUDLOBBY_ROOT": str(root), "PLANE_EMIT_DISABLED": "0",
                "PLANE_SOCKET": str(socket), "PLANE_EMIT_CLI": str(cli)}


def _names_this_python(script: Path) -> bool:
    """For a path that is long or holds a space, pip writes a `/bin/sh` launcher: it names its Python on line 2."""
    return str(Path(sys.executable)) in "\n".join(script.read_text().splitlines()[:2])


@pytest.fixture(scope="session")
def test_cli(_isolate_plane_session, tmp_path_factory):
    """Refuse a globally installed CLI or an editable install of another tree."""
    cli = Path(sys.executable).parent / "claudlobby"
    assert sys.prefix != sys.base_prefix, "CLI tests require a dedicated venv"
    assert cli.is_file(), f"install this checkout in the test venv: {cli}"
    repo = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [sys.executable, "-c", "import claudlobby; print(claudlobby.__file__)"],
        cwd=tmp_path_factory.mktemp("plane-cli-preflight"),
        env=constructed_env(), text=True, capture_output=True, check=True,
    )
    assert Path(result.stdout.strip()).resolve().parent == repo / "claudlobby"
    # The console script must use THIS interpreter, not an ambient installation.
    assert _names_this_python(cli)
    return cli


@pytest.fixture
def selected_test_cli(test_cli, monkeypatch, _isolate_claudlobby_root):
    """Explicit CLI selection for non-recording source harnesses (#1316)."""
    monkeypatch.setenv("CLAUDLOBBY_CLI", str(test_cli))
    return test_cli


@pytest.fixture(scope="session")
def built_test_cli(tmp_path_factory):
    """A private wheel CLI for source instruments that need built resources."""
    from tests.prepare_resources import _copy_indexed_source
    from tests.test_package_resources import _copy_installed_dependencies

    owned = tmp_path_factory.mktemp("built-cli")
    source = owned / "source"
    source.mkdir()
    env = constructed_env(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                          GIT_TERMINAL_PROMPT="0")
    # Use the same history-free source snapshot as prepare_resources. Building
    # the checkout directly adds its HEAD to the artifact ID in CI, so its wheel
    # correctly fails the harness's prepared-artifact identity check.
    _copy_indexed_source(_TEST_TREE, source, env)
    dist = owned / "dist"
    subprocess.run([sys.executable, "-m", "build", "--no-isolation", "--wheel",
                    "--outdir", str(dist), str(source)], check=True,
                   capture_output=True, text=True, env=env)
    wheel, = dist.glob("*.whl")
    venv = owned / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    python = venv / "bin/python"
    # The source test process may export PYTHONPATH; pip must not mistake that
    # checkout for a wheel already installed in this otherwise empty venv.
    subprocess.run([python, "-I", "-m", "pip", "install", "--no-index", "--no-deps",
                    "--no-compile", str(wheel)], check=True,
                   capture_output=True, text=True)
    installed = Path(subprocess.check_output(
        [python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True).strip())
    _copy_installed_dependencies(wheel, installed)
    return venv / "bin/claudlobby"


@pytest.fixture
def scratch_plane_env(tmp_path_factory, test_cli):
    """Explicit opt-in for intentional recording; use with constructed_env."""
    builder = ScratchPlaneEnv(tmp_path_factory.getbasetemp(), test_cli)
    yield builder
    builder.close()


def _scrubbed_env(**overrides):
    """os.environ minus the bot-session vars that would short-circuit chat
    resolution (FLEET_PULSE_ESCALATION_CHAT_ID et al), repoint the root, or
    reroute per-bot socket/identity resolution (BOT_*).

    DENYLIST — inherit-and-subtract, only as complete as this prefix list
    (#846). constructed_env below is the ratified inverse default; migrating
    this helper's importers onto it is the named follow-up. New tests should
    not add call sites here."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("TELEGRAM", "CLAUDLOBBY", "FLEET", "BOT_", "PLANE_"))
    }
    env["PLANE_EMIT_DISABLED"] = "1"
    env.update({k: str(v) for k, v in overrides.items()})
    return env


def equip_grammar(root: Path) -> Path:
    """Put the install's REAL `mcp-package-grammar.py` under ``root/lib/``.

    Opt-in, per test module, rather than a side effect of `fleet_dir`: the
    grammar is needed by the four modules that drive composition or
    warm-cache, and planting a one-file `claudlobby/_runtime_scripts/` in all 71 fixtures to serve 4
    is what made `claudlobby/_runtime_scripts/` EXIST without being WIRED. Helpers across the
    suite linked the real tree only when `root / "lib"` did not exist; a partial
    one made them skip, and the test then ran against doors it could not read
    (#1633's ignition tests, where `task-recheck` fell back to ARMED and every
    scenario passed vacuously). No helper asks that any more (#1689).

    Copied real, never stubbed: `mcp_grammar` REFUSES when it cannot load the
    grammar — a fallback would be the second copy it exists to prevent — so a
    module that needs this and omits it FAILS LOUDLY here rather than quietly
    testing a broken install.
    """
    lib = root / "lib"
    lib.mkdir(exist_ok=True)
    repo = Path(__file__).resolve().parent.parent
    dest = lib / "mcp-package-grammar.py"
    shutil.copy(repo / "claudlobby/_runtime_scripts" / "mcp-package-grammar.py", dest)
    return dest


def connector_launcher():
    """The repo's real `connector-launch.py`, loaded as a module (#3399, 1d).

    Loaded from this checkout's native files, never a stub: the composer, doctor
    and warm-cache all ask this one file how a server starts, so a test of any
    of them that read a copy would pass exactly when the two had diverged.
    """
    from claudlobby.paths import load_lib_module

    repo = Path(__file__).resolve().parent.parent
    mod = load_lib_module(repo / "claudlobby" / "_runtime_scripts", "connector-launch.py")
    assert mod is not None, "claudlobby/_runtime_scripts/connector-launch.py did not load"
    return mod


def write_npm_package(
    pkg_dir: Path,
    *,
    name: str,
    version: str = "1.2.3",
    bin_field=None,
    entry: str = "dist/index.js",
    first_line: str = "#!/usr/bin/env node",
) -> Path:
    """Lay out an installed package the way npm leaves one; return its entry script."""
    pkg_dir.mkdir(parents=True, exist_ok=True)
    if bin_field is None:
        bin_field = {name.rsplit("/", 1)[-1]: entry}
    (pkg_dir / "package.json").write_text(
        json.dumps({"name": name, "version": version, "bin": bin_field})
    )
    path = pkg_dir / entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(first_line + "\nconsole.log('server')\n")
    return path


def launched(name: str, *command: str, as_of: str = "") -> dict:
    """A composed `.mcp.json` entry: ``command`` started through the connector
    launcher, in the shape the composer writes."""
    dated = ["--as-of", as_of] if as_of else []
    return {"command": "/install/claudlobby/_runtime_scripts/connector-launch.py",
            "args": [name, *dated, "--", *command]}


def write_bot_mcp(root: Path, servers: dict[str, dict], bot: str = "lead") -> Path:
    """The composed `.mcp.json` of ``bot`` under the data ``root``."""
    path = root / "runtime" / "bots" / bot / ".mcp.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers}))
    return path


def constructed_env(**overrides):
    """Minimal CONSTRUCTED child env (#846): built from nothing, never from an
    os.environ copy. Inheriting ambient env makes isolation a denylist — every
    production-pointing variable (FLEET_STATE_PATH, escalation chat ids,
    BOT_DIR) must be remembered and subtracted, and the one nobody thought of
    is the one that leaks. Built minimal, a new isolation-sensitive variable
    is absent by construction. PATH deliberately inherits host tools; pass
    PATH=... to prepend stub dirs. HOME/XDG/TMPDIR carry the
    shared fixtures' private directories; explicit overrides still win.
    LANG pins UTF-8 semantics: with
    no locale at all, grep/awk match the UTF-8 pane-fixture glyphs bytewise and
    lib-common's pane classifiers flip one verdict (test_keepalive_classify /
    test_pane_is_idle, measured). Values are str()-coerced so Paths pass
    through."""
    env = {"PATH": os.environ["PATH"], "LANG": "C.UTF-8",
           "PLANE_EMIT_DISABLED": "1"}
    env.update({key: os.environ[key] for key in _HOME_KEYS if key in os.environ})
    env.update({k: str(v) for k, v in overrides.items()})
    return env


def git_isolation_env(cfg, base=None, **extra):
    """Subprocess env for driving real git against a COMPOSED gitconfig only.

    One owner of the isolation contract (GIT_CONFIG_GLOBAL + system config off
    + no terminal prompts) — it exists in several batteries and a drifted copy
    weakens an assertion silently (dropping GIT_TERMINAL_PROMPT would hang a
    harness rather than fail a check). ``base`` replaces ``os.environ`` for a
    caller that builds its env from nothing (``constructed_env``)."""
    return {
        **(os.environ if base is None else base),
        **extra,
        "GIT_CONFIG_GLOBAL": str(cfg),
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }


def _write_exec(path, content):
    """Write a stub script and set its exec bits (shared shell-test harness helper)."""
    with open(path, "w") as f:
        f.write(content)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def booby_trap_git(bindir):
    """Plant a `git` that records any invocation; returns the sentinel path.

    The App-auth D10 helper-direct pin: token acquisition must never consult
    git (a pathless `git credential fill` silently serves whatever identity
    ambient config answers). Callers put `bindir` first on PATH with
    STUB_DIR=bindir in the env, run the surface under test, and assert the
    returned sentinel does not exist. Shared because trap and assert are
    stringly coupled through the sentinel name — one owner keeps every
    battery's pin identical.
    """
    _write_exec(
        Path(bindir) / "git",
        '#!/bin/bash\ntouch "$STUB_DIR/git-was-called"\nexit 1\n',
    )
    return Path(bindir) / "git-was-called"


def fake_tmux_input_box(path, state, *, echoes=True):
    """Plant a fake `tmux` whose pane is an idle Claude Code input box.

    The send presses Enter only once the box SHOWS the payload (#1236), so a
    test that drives a real send through a fake TMUX_BIN needs a box that does:
    each typed `send-keys` chunk is appended and drawn after a "> " prompt, and
    Enter submits it, leaving the box empty. echoes=False is a TUI that never
    draws what is typed, so the send must withhold its Enter. A leading
    "-L <socket>" is skipped, has-session succeeds, display-message answers a pane in no tmux
    mode (#3301), anything else exits 0.
    Shared so every such test models one box, not its own variant of it.
    """
    typed = 'printf %s "${@: -1}" >> "$S"' if echoes else ":"
    _write_exec(Path(path), (
        "#!/bin/bash\n"
        f"S={shlex.quote(str(state))}\n"
        '[ "$1" = "-L" ] && shift 2\n'
        'case "$1" in\n'
        "    has-session) exit 0 ;;\n"
        "    display-message) echo 0 ;;\n"
        "    capture-pane) printf '> %s\\n' \"$(cat \"$S\" 2>/dev/null)\" ;;\n"
        '    send-keys) if [ "${@: -1}" = Enter ]; then : > "$S"; else ' + typed + "; fi ;;\n"
        "esac\n"
        "exit 0\n"))
    return Path(path)

_SYSTEM_BIN_DIRS = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")


@pytest.fixture(scope="session")
def sysbin_excluding(tmp_path_factory):
    """Build a mirror of the host's system bin dirs with named tools absent.

    A test that asserts what happens when a tool is MISSING cannot put the real
    system bin dirs on PATH: whether the branch runs then depends on what the
    host happens to have installed. `claude` at /usr/bin/claude turns such a
    test into a false result — the tool resolves, the absent-tool branch never
    executes, and the test reports on a path it never took.

    Mirroring by exclusion keeps every other utility resolvable (no whitelist to
    fall out of date as the scripts under test grow) while making the excluded
    name genuinely unresolvable. Returns a builder; results are cached per name
    set and the mirror is built once per session (~1.9k symlinks, ~0.25s).
    """
    cache: dict[tuple[str, ...], Path] = {}

    def _build(*names: str) -> Path:
        key = tuple(sorted(names))
        if key in cache:
            return cache[key]
        mirror = tmp_path_factory.mktemp("sysbin")
        excluded = set(names)
        for src in _SYSTEM_BIN_DIRS:
            src_dir = Path(src)
            if not src_dir.is_dir():
                continue
            for entry in src_dir.iterdir():
                if entry.name in excluded:
                    continue
                link = mirror / entry.name
                if link.exists() or link.is_symlink():
                    continue  # first dir on the list wins, as PATH order would
                try:
                    link.symlink_to(entry)
                except OSError:
                    pass  # unreadable/racing entry — not worth failing a test over
        for name in excluded:
            assert not (mirror / name).exists(), f"{name} leaked into the mirror"
        cache[key] = mirror
        return mirror

    return _build


@pytest.fixture(scope="session")
def native_stand_ins(tmp_path_factory):
    """`bun` and `claude` stand-ins for node, built once per session and shared by
    every test that needs a native process by those names
    (tests/stand_in_fixtures.py). A test keeps its own scripts and state under
    its own tmp_path."""
    from tests.stand_in_fixtures import NODE, make_stand_ins

    if NODE is None:
        pytest.skip("native stand-ins need node (a claudlobby prerequisite)")
    return make_stand_ins(tmp_path_factory.mktemp("native-bins"), NODE)


def call_lib_fn(fn: str, value: str) -> str:
    """Source lib-common.sh and call one function on a single value, returning
    stdout. The value travels as a positional arg so the shell never
    interprets it."""
    lib = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts" / "lib-common.sh"
    r = subprocess.run(
        ["bash", "-c", f'. "{lib}"; {fn} "$1"', "_", value],
        capture_output=True,
        text=True,
        env=dict(os.environ),
        timeout=10,
    )
    assert r.returncode == 0, r.stderr
    return r.stdout


def load_lib_module(name: str, *, directory: str = "claudlobby/_runtime_scripts"):
    """Import an un-packaged runtime or harness script as a module."""
    import importlib.util

    if directory not in {"claudlobby/_runtime_scripts", "harness"}:
        raise ValueError("unknown source script directory")
    spec = importlib.util.spec_from_file_location(
        name.replace("-", "_"), Path(__file__).parent.parent / directory / f"{name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def call_script_fn(script: Path, fn: str, *args: str, env: dict | None = None) -> str:
    """Source a bash script (guarded-main style) and call one of its functions,
    returning stdout. Args travel as positionals so the shell never interprets
    the values. Generalizes call_lib_fn to scripts beyond lib-common.sh.
    env: child environment for the call — pass constructed_env(...) for #846
    isolation; default inherits os.environ (legacy callers)."""
    argv = ["bash", "-c", f'. "{script}"; {fn} "$@"', "_", *args]
    r = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        env=dict(os.environ) if env is None else env,
        timeout=30,
    )
    assert r.returncode == 0, r.stderr
    return r.stdout


def realboot_skip_reason(opt_in_env: str, extra_bins: tuple[str, ...] = ()) -> str:
    """Shared gate for the opt-in real-boot harness tests (freshbox idiom):
    returns the pytest skip reason, or '' to run. Base deps are the real-boot
    contract — claude binary, jq, claudron, host auth; extra_bins adds
    harness-specific binaries. The credential path is captured at import,
    before HOME is isolated, and is the path handed to both harnesses."""
    import shutil

    if os.environ.get(opt_in_env) != "1":
        return f"gated — set {opt_in_env}=1 to run the real-boot harness"
    missing = [
        b for b in ("claude", "jq", "claudron", *extra_bins) if shutil.which(b) is None
    ]
    if not REALBOOT_HOST_CREDS.is_file():
        missing.append(f"auth {REALBOOT_HOST_CREDS}")
    return f"real-boot harness needs: {', '.join(missing)}" if missing else ""


def write_jsonl(path: Path, rows: list) -> None:
    import json

    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def dispatch_row(bot, dispatched_at, expected_by, task_id=None, **extra):
    """Ledger-schema fixture for dispatch-log.jsonl rows (task_id optional)."""
    row = {
        "ts": "2026-05-27T10:00:00Z",
        "manager": "lead",
        "bot": bot,
        "task": "do x",
        "dispatched_at": dispatched_at,
        "expected_by": expected_by,
    }
    if task_id is not None:
        row["task_id"] = task_id
    row.update(extra)
    return row


def report_row(bot, ts, status="completed", task_id=None, **extra):
    """Ledger-schema fixture for report-back.jsonl rows (task_id optional)."""
    row = {
        "ts": ts,
        "bot": bot,
        "status": status,
        "summary": "done",
        "pr_url": "",
        "issues": "",
        "skill": "",
    }
    if task_id is not None:
        row["task_id"] = task_id
    row.update(extra)
    return row


def write_default_stubs(library: Path) -> None:
    """Stub every list default that `load_fleet` merges onto every bot.

    A minimal library must carry them, or the validator warns per bot about an
    item it cannot resolve. Call it before a fixture writes its own copy of one,
    so that copy's text wins.
    """
    for kind, names in (("guardrails", DEFAULT_GUARDRAILS), ("resources", DEFAULT_RESOURCES)):
        (library / kind).mkdir(parents=True, exist_ok=True)
        for name in names:
            (library / kind / f"{name}.md").write_text(f"---\ntitle: {name}\n---\n\nDefault stub.\n")


def load_test_fleet(fleet_dir: Path):
    """load_fleet against a fleet_dir fixture, returning just the FleetConfig."""
    from claudlobby.config import load_fleet

    fleet, _md = load_fleet(fleet_dir / "fleet.yaml")
    return fleet


def make_paths(fleet_dir: Path):
    """Paths rooted at a fleet_dir fixture (root == fleet_dir)."""
    from claudlobby.paths import Paths

    from tests.package_fixtures import source_package

    return Paths(root=fleet_dir, fleet_dir=fleet_dir, package=source_package())


def shipped_servers() -> dict:
    """The servers of the repo's own library, by name."""
    from claudlobby import connectors

    return {server.name: server for server in connectors.servers(make_paths(_TEST_TREE)) if server.shipped}


def install_real_template(root: Path) -> None:
    """Overwrite a test root's stub claude.md.j2 with the repo's real template.

    The fleet_dir fixture ships a minimal stub; tests asserting real template
    sections (Projects table, Fleet You Manage, …) install the real one.
    """
    (root / "templates").mkdir(exist_ok=True)
    (root / "templates" / "claude.md.j2").write_text(
        (Path(__file__).parent.parent / "templates" / "claude.md.j2").read_text()
    )


MINIMAL_FLEET_YAML = dedent("""\
    fleet:
      name: test-fleet
      manager: lead
      service_prefix: com.test
      telegram_group_chat_id: "-100999"

      accounts:
        default: ~/.claude

      defaults:
        model: opus
        guardrails: [no-push-main]
        protocols: [report-back]

      teams:
        eng:
          manager: lead
          workers: [worker-1]

      bots:
        lead:
          expertise: [orchestration]
          telegram:
            handle: lead_bot
            token_env: TELEGRAM_TOKEN_LEAD
            require_mention: false
        worker-1:
          expertise: [software-engineering]
          telegram:
            handle: worker1_bot
            token_env: TELEGRAM_TOKEN_WORKER1
""")


@pytest.fixture
def fleet_dir(tmp_path: Path) -> Path:
    """Create a minimal fleet layout under tmp_path and return the root."""
    root = tmp_path / "claudlobby"
    root.mkdir()

    # fleet.yaml
    (root / "fleet.yaml").write_text(MINIMAL_FLEET_YAML)

    # Minimal library
    for kind in (
        "expertise",
        "guardrails",
        "protocols",
        "integrations",
        "mcp",
        "skills",
        "resources",
        "lessons",
    ):
        (root / "library" / kind).mkdir(parents=True)

    # Expertise files the fleet references
    (root / "library" / "expertise" / "orchestration.md").write_text(
        "# Orchestrator\n\nManage the team.\n"
    )
    (root / "library" / "expertise" / "software-engineering.md").write_text(
        "# Engineer\n\nBuild things.\n"
    )

    write_default_stubs(root / "library")
    # A guardrail and protocol the defaults reference
    (root / "library" / "guardrails" / "no-push-main.md").write_text(
        "---\ntitle: No push to main\n---\n\nNever push to main.\n"
    )
    (root / "library" / "protocols" / "report-back.md").write_text(
        "---\ntitle: Report-Back Protocol\n---\n\nReport back when done.\n"
    )

    # MCP fragment
    mcp_frag = {
        "github": {"command": "gh", "args": ["mcp"]},
        "_env_contract": {
            # `secret` is required on every entry since #1214 Phase 1 — a
            # fragment without it is rejected, so the shared fixture carries it
            # or every test using this fleet fails on a well-formed fragment.
            "GITHUB_PAT": {
                "description": "GitHub PAT",
                "default_tier": "fleet",
                "secret": True,
            },
        },
    }
    (root / "library" / "mcp" / "github.json").write_text(json.dumps(mcp_frag))

    # Integration doc with env_contract
    (root / "library" / "integrations" / "github.md").write_text(
        dedent("""\
        ---
        title: GitHub MCP
        env_contract:
          GITHUB_PAT:
            description: GitHub personal access token
            default_tier: fleet
            secret: true
        ---

        # GitHub MCP

        Use GitHub MCP for repo operations.
    """)
    )

    # Template
    (root / "templates").mkdir()
    (root / "templates" / "claude.md.j2").write_text(
        "# {{ bot.name }}\n\n{{ expertise_body }}\n"
    )

    # Voices dir
    (root / "library" / "voices").mkdir(parents=True, exist_ok=True)

    # Runtime dir
    (root / "runtime" / "bots").mkdir(parents=True)

    return root


def equip_bot_with_mcp(fleet_dir: Path, fragments: dict[str, dict | None]) -> Path:
    """Write each MCP fragment into the fleet library and equip the lead bot.

    A fragment given as None is equipped by name only, so the shipped
    library's file is the one composed.

    The replace below is coupled to MINIMAL_FLEET_YAML's indentation, which is
    why it asserts: a silent no-op leaves the fleet with no MCP servers at all,
    so the command under test returns early and every assertion downstream reads
    the empty path instead of the code. Kept here in ONE copy so a change to the
    template breaks one place, and the failure text says which.
    """
    for name, server in fragments.items():
        if server is None:
            continue
        (fleet_dir / "library" / "mcp" / f"{name}.json").write_text(
            json.dumps({name: server})
        )
    fy = fleet_dir / "fleet.yaml"
    before = fy.read_text()
    after = before.replace(
        "    lead:\n      expertise: [orchestration]\n",
        f"    lead:\n      expertise: [orchestration]\n      connectors: [{', '.join(fragments)}]\n",
    )
    assert after != before, (
        "MINIMAL_FLEET_YAML indentation changed — equip_bot_with_mcp no longer equips the bot"
    )
    fy.write_text(after)
    return fleet_dir


def warm_cache_args(root: Path, dry_run: bool = False) -> argparse.Namespace:
    """The argparse namespace cmd_warm_cache reads."""
    return argparse.Namespace(root=str(root), fleet=None, seed=False, dry_run=dry_run)


class SubprocessRecorder:
    """Stand in for subprocess.run and keep every argv it was handed.

    `missing` names a binary to raise FileNotFoundError for, so a test can model
    an absent toolchain without touching PATH.
    """

    def __init__(
        self, returncode: int = 0, stderr: str = "", missing: str | None = None
    ):
        self.calls: list[list[str]] = []
        self.kwargs: list[dict] = []
        self.returncode = returncode
        self.stderr = stderr
        self.missing = missing

    def __call__(self, argv, *a, **kw):
        self.calls.append(list(argv))
        self.kwargs.append(kw)
        if self.missing is not None and argv[0] == self.missing:
            raise FileNotFoundError(2, "No such file or directory", self.missing)
        return subprocess.CompletedProcess(
            args=argv, returncode=self.returncode, stdout="", stderr=self.stderr
        )

    def argv_for(self, runtime: str) -> list[list[str]]:
        """Every recorded argv whose binary is `runtime`."""
        return [c for c in self.calls if c and c[0] == runtime]
