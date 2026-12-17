"""Private cold-start instrument behind coldstart-harness.sh (#3070).

The arm runs in a separate interactive session. Keep the original snapshot
layout and run.env fields outside its export so status, reap and transcript
still work after the tree disappears. The shell owns the native supervisor.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

HOME = Path.home()
STATE = Path(os.getenv("COLDSTART_STATE_DIR") or HOME / ".claudlobby-coldstart")
SNAP = STATE / "snapshot"
RECORD = STATE / "run.env"
SHELL = Path(__file__).with_name("coldstart-harness.sh")
CONTAMINANTS = (".git", "local", ".venv", ".env", "fleet.yaml", "runtime", "state")


def say(message: str) -> None:
    print(f"coldstart: {message}")


def preflight() -> None:
    warnings = []
    if root := os.getenv("CLAUDLOBBY_ROOT"):
        warnings.append(f"CLAUDLOBBY_ROOT is set ({root}) — unset it before the run")
    if os.getenv("CLAUDRON_VAULT_PATH"):
        warnings.append("CLAUDRON_VAULT_PATH is set — unset it before the run")
    if (HOME / ".claude/CLAUDE.md").is_file():
        warnings.append("a user-level ~/.claude/CLAUDE.md exists — it leaks context into the cold session")
    config = Path(os.getenv("CLAUDE_CONFIG_DIR") or HOME / ".claude")
    try:
        perms = json.loads((config / "settings.json").read_text()).get("permissions") or {}
        rules = perms.get("allow") or []
        if (any(rule in ("Bash", "Bash(*)", "Bash(:*)") for rule in rules)
                or perms.get("defaultMode") == "bypassPermissions"):
            warnings.append("your Claude Code user settings allow every shell command. "
                            "Use the launch line below to omit user settings.")
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    if shutil.which("sudo") and subprocess.run(
        ["sudo", "-n", "true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ).returncode == 0:
        warnings.append("sudo runs here without a password (sudo -n true succeeded). "
                        "The launch line puts a refusing sudo first on PATH.")
    for warning in warnings:
        say(f"WARN: {warning}")
    if not warnings:
        say("preflight: clean (no inherited root, vault or user CLAUDE.md)")


def encloses(real: Path, *paths: Path) -> bool:
    """True when any path is, or lies inside, the resolved directory."""
    return any(path.resolve().is_relative_to(real) for path in paths)


def check_tree(tree: Path, source: Path) -> None:
    """Keep the home, current directory, source and state out of removals."""
    real = tree.resolve()
    if (not tree.is_absolute() or tree.is_symlink() or ".." in tree.parts
            or encloses(real, Path.cwd(), HOME, source, STATE)
            or real.is_relative_to(STATE.resolve())
            or any(not str(path).isprintable() for path in (tree, real, source, STATE))):
        raise ValueError(f"refusing unsafe export path: {tree}")


def directory_id(path: Path) -> str:
    info = path.stat()
    return f"{info.st_dev}-{info.st_ino}"


def inventory(units: Path, sockets: Path) -> dict[str, set[str]]:
    def entries(directory: Path) -> set[str]:
        try:
            return {p.name for p in directory.iterdir() if not p.name.startswith(".")}
        except FileNotFoundError:
            return set()  # A fresh account can lack both directories.

    observed = {
        "units": set(sys.stdin.read().splitlines()) - {""},
        "unitfiles": entries(units),
        "sockets": entries(sockets),
    }
    for names in observed.values():
        if any(not name.isprintable() or name in (".", "..") or "/" in name for name in names):
            raise ValueError("unsafe name in host inventory")
    return observed


def write_snapshot(snapshot: Path, units: Path, now: dict[str, set[str]]) -> None:
    saved = snapshot / "hostunits"
    saved.mkdir(parents=True)
    for kind, names in now.items():
        (snapshot / f"{kind}.txt").write_text("".join(f"{name}\n" for name in sorted(names)))
    # A changed fixed-name host unit is invisible to the name comparison.
    for name in now["unitfiles"]:
        if name.startswith("claudlobby-") and (units / name).is_file():
            shutil.copy(units / name, saved / name)
    say(f"snapshot: {len(now['units'])} units, {len(now['unitfiles'])} unit files, "
        f"{len(now['sockets'])} tmux sockets")
    captures = sorted(saved.iterdir())
    if captures:
        say(f"WARNING: {len(captures)} pre-existing claudlobby-* host unit(s) on this machine.")
        say("  A cold arm that enrolls host jobs will re-point them at its own tree.")
        say("  Content is snapshotted and reap will restore any it captures:")
        for capture in captures:
            say(f"    {capture.name}")


def restore(units: Path) -> None:
    restored = 0
    for saved in sorted((SNAP / "hostunits").glob("claudlobby-*")):
        target = units / saved.name
        if target.is_file() and target.read_bytes() == saved.read_bytes():
            continue
        if target.is_symlink() or saved.is_symlink():
            raise ValueError(f"refusing to restore through a symlink: {saved.name}")
        reason = "overwrote" if target.is_file() else "deleted"
        units.mkdir(parents=True, exist_ok=True)
        shutil.copy(saved, target)
        say(f"RESTORED host unit (the run {reason} it): {saved.name}")
        restored += 1
    if restored:
        say(f"restored {restored} captured host unit(s) from the pre-run snapshot")


def record() -> dict[str, str]:
    """Also read older runs. The values are literal paths, never shell input."""
    fields = {}
    for line in RECORD.read_text().splitlines():
        key, sep, value = line.partition("=")
        if not sep or key in fields:
            raise ValueError("malformed cold-start run.env")
        fields[key] = value
    if not fields.get("tree"):
        raise ValueError("missing export path in run.env")
    return fields


def save_run(source: Path, sha: str, tree: Path, units: Path, now: dict[str, set[str]]) -> None:
    """Publish only after a clean export and a complete snapshot."""
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    fence = STATE / "fence"
    if fence.is_symlink():
        raise ValueError("refusing symlinked cold-start fence")
    fence.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=STATE) as scratch:
        stage = Path(scratch)
        write_snapshot(stage / "snapshot", units, now)
        (stage / "run.env").write_text(
            f"ref={sha}\ntree={tree}\ntree_real={tree.resolve()}\nsrc={source}\n"
            f"tree_id={directory_id(tree)}\n"
        )
        sudo = stage / "sudo"
        sudo.write_text('#!/bin/sh\necho "sudo: refused by the cold-start fence '
                        '(no root during the cold run)" >&2\nexit 1\n')
        sudo.chmod(0o755)
        sudo.replace(fence / "sudo")
        # A second run must neither restore stale units nor erase the earlier
        # record. Move both out first so interruption leaves no mixed pair.
        if SNAP.exists() or RECORD.exists():
            previous = Path(tempfile.mkdtemp(prefix="previous-", dir=STATE))
            if RECORD.exists():
                RECORD.rename(previous / RECORD.name)
            if SNAP.exists():
                SNAP.rename(previous / SNAP.name)
        (stage / "snapshot").rename(SNAP)
        (stage / "run.env").replace(RECORD)


def reaped() -> bool:
    done = SNAP / "reaped"
    return (RECORD.is_file() and done.is_file() and not done.is_symlink()
            and done.read_bytes() == RECORD.read_bytes())


def state_directory(source: Path, command: str) -> None:
    if (not STATE.is_absolute() or ":" in str(STATE) or STATE.is_symlink()
            or not str(STATE).isprintable() or encloses(STATE.resolve(), HOME, Path.cwd(), source)):
        raise ValueError(f"refusing unsafe state path: {STATE}")
    if command == "prepare":
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not STATE.is_dir():
        raise ValueError("no snapshot — run 'prepare' first")
    print(STATE)


def prepare(source: Path, units: Path, now: dict[str, set[str]], args: list[str]) -> None:
    parser = argparse.ArgumentParser(prog=f"{SHELL.name} prepare", allow_abbrev=False)
    parser.add_argument("--ref", default="HEAD")
    base = Path(os.getenv("TMPDIR") or "/tmp")
    parser.add_argument("--dir", type=Path, default=base / "claudlobby-coldstart/tree")
    options = parser.parse_args(args)
    tree = options.dir
    check_tree(tree, source)
    git = ["git", "-C", str(source)]
    ref = subprocess.run([*git, "rev-parse", "--verify", "--end-of-options", options.ref],
                         text=True, capture_output=True)
    if ref.returncode or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", ref.stdout.strip()):
        raise ValueError(f"not a valid ref: {options.ref}")
    sha = ref.stdout.strip()
    if RECORD.exists() or SNAP.exists():
        # An absent export says nothing about host-unit restoration. The
        # completion receipt moves with the archived snapshot on the next run.
        if not reaped() or os.path.lexists(record()["tree"]):
            raise ValueError("previous run needs reap — use a separate COLDSTART_STATE_DIR")
    preflight()
    # Allocate a new directory exclusively. Never clear a caller-provided path.
    tree.mkdir(mode=0o700, parents=True)
    try:
        with tempfile.TemporaryFile(dir=tree.parent) as archive:
            subprocess.run([*git, "archive", sha], stdout=archive, check=True)
            archive.seek(0)
            subprocess.run(["tar", "-x", "-C", str(tree)], stdin=archive, check=True)
        carried = [name for name in CONTAMINANTS if os.path.lexists(tree / name)]
        if carried:
            raise ValueError("export is contaminated, carries: " + " ".join(carried))
        save_run(source, sha, tree, units, now)
    except BaseException:
        shutil.rmtree(tree)
        raise

    count = sum(p.is_file() and not p.is_symlink() for p in tree.rglob("*"))
    say(f"exported {options.ref} -> {tree} ({count} files, no history)")
    print("\n  Run the cold session in a NEW terminal:\n")
    path = re.sub(r'([\\$"`])', r'\\\1', str(STATE / "fence"))
    print(f'    cd {shlex.quote(str(tree))} && PATH="{path}:$PATH" '
          'claude --setting-sources project,local --strict-mcp-config\n')
    print("  Then type /setup and nothing else.")
    print("  (No user settings, and sudo refused: a plain claude would inherit your allow rules and plugins.)\n")
    print(f"  When it finishes (or you stop it):  {shlex.quote(str(SHELL))} reap\n")


def changes(now: dict[str, set[str]]) -> dict[str, set[str]]:
    new = {kind: names - set((SNAP / f"{kind}.txt").read_text().splitlines())
           for kind, names in now.items()}
    # Ignore transient agents. Only a new unit backed by a new file qualifies.
    new["units"] = {
        unit for unit in new["units"]
        if not unit.startswith(("com.apple.", "-"))
        and {unit, f"{unit}.plist", f"{unit}.service"} & new["unitfiles"]
    }
    return new


def processes(tree: Path) -> list[str]:
    # Quote POSIX ERE metacharacters for pgrep, not Python-only escapes.
    pattern = re.sub(r"([][(){}.^$*+?|\\])", r"\\\1", str(tree))
    match = subprocess.run(["pgrep", "-f", pattern],
                           text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if match.returncode == 1:
        return []
    match.check_returncode()
    pids = match.stdout.splitlines()
    if any(not re.fullmatch("[1-9][0-9]*", pid) for pid in pids):
        raise ValueError("unexpected process inventory")
    return pids


def status(new: dict[str, set[str]]) -> None:
    tree = Path(record()["tree"]) if RECORD.exists() else None
    present = "present" if tree and tree.is_dir() else "gone"
    say(f"tree: {tree or '<unknown>'} ({present})")
    for kind, names in new.items():
        print(f"  new {kind:<10} {len(names)}")
        for name in sorted(names):
            print(f"      + {name}")
    if tree:
        print(f"  processes referencing the tree: {len(processes(tree))}")


def checked_tree(source: Path) -> Path:
    run = record()
    tree = Path(run["tree"])
    check_tree(tree, source)
    if (run.get("tree_real") != str(tree.resolve()) or run.get("src") != str(source)
            or (tree.exists() and run.get("tree_id") != directory_id(tree))):
        raise ValueError("refusing to reap a different tree or checkout")
    return tree


def plan(source: Path, new: dict[str, set[str]]) -> None:
    if reaped():
        raise ValueError("already reaped — refusing to remove later host changes")
    tree = checked_tree(source)
    # Stop watchdogs first, then remove their files, sockets, processes and tree.
    for name in sorted(new["units"], reverse=True):
        print(f"unit {name}")
    for name in sorted(new["unitfiles"]):
        print(f"file {name}")
    for name in sorted(new["sockets"]):
        print(f"socket {name}")
    if pids := processes(tree):
        print("pids", *pids)
    if tree.is_dir():
        print(f"tree {tree}")


def stop_processes(tree: Path) -> None:
    """Never use preview PIDs after stopping units and sockets."""
    pattern = re.compile(r"""(?:^|[\s="'])""" + re.escape(str(tree)) + r"""(?=$|[\s/"'])""")
    for item in processes(tree):
        pid = int(item)
        if pid in (1, os.getpid(), os.getppid()):
            continue
        # On Linux pin the process before inspecting its command. On macOS
        # check the live command immediately before the individual signal.
        handle = None
        try:
            if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
                handle = os.pidfd_open(pid)
            command = subprocess.run(["ps", "-ww", "-p", item, "-o", "command="],
                                     text=True, capture_output=True)
            if command.returncode or not pattern.search(command.stdout):
                continue
            if handle is None:
                os.kill(pid, signal.SIGTERM)
            else:
                signal.pidfd_send_signal(handle, signal.SIGTERM)
        except ProcessLookupError:
            continue
        finally:
            if handle is not None:
                os.close(handle)


def transcript() -> None:
    if not RECORD.is_file():
        raise ValueError("no run recorded — run 'prepare' first")
    run = record()
    tree = run["tree"]
    real = run.get("tree_real") or str(Path(tree).resolve())
    projects = HOME / ".claude/projects"
    # Only exact project keys. The common basename 'tree' also matches worktrees.
    # Match claudlobby.isolation.transcript_slug without importing the package
    # on a cold host. Retain the older slash-only keys for existing runs.
    keys = [key for path in (real, tree)
            for key in (re.sub(r"[^A-Za-z0-9]", "-", path), path.replace("/", "-"))]
    for key in dict.fromkeys(keys):
        project = projects / key
        if project.is_dir():
            say("transcripts for the cold run:")
            sys.stdout.flush()
            for item in sorted(project.rglob("*.jsonl")):
                subprocess.run(["ls", "-la", str(item)], check=True)
            for bot in sorted(projects.iterdir()):
                if bot.is_dir() and bot.name.startswith(project.name + "-"):
                    print(f"  bot session: {bot}")
            return
    raise ValueError(f"no transcript dir for {tree} (looked for key {keys[0]})")


def main(source: str, units: str, command: str, *args: str) -> None:
    if command == "state-dir":
        state_directory(Path(source), args[0])
    elif command == "lock":
        if not os.path.samestat(os.fstat(9), STATE.stat()):
            raise ValueError("cold-start state directory changed")
        try:
            fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("cold-start state busy") from error
    elif command == "transcript":
        transcript()
    elif command == "restore":
        restore(Path(units))
    elif command == "stop-processes":
        stop_processes(checked_tree(Path(source)))
    elif command == "remove-tree":
        tree = checked_tree(Path(source))
        if tree.is_dir():
            shutil.rmtree(tree)
    else:
        now = inventory(Path(units), Path(args[0]))
        if command == "prepare":
            prepare(Path(source), Path(units), now, list(args[1:]))
        elif not SNAP.is_dir():
            raise ValueError("no snapshot — run 'prepare' first")
        elif command == "status":
            status(changes(now))
        elif command == "plan":
            plan(Path(source), changes(now))
        elif command == "complete":
            tree = checked_tree(Path(source))
            if tree.exists() or any(changes(now).values()) or processes(tree):
                raise ValueError("cleanup incomplete — inspect status before another prepare")
            with tempfile.NamedTemporaryFile(dir=SNAP, delete=False) as receipt:
                receipt.write(RECORD.read_bytes())
            os.replace(receipt.name, SNAP / "reaped")
        else:
            raise ValueError(f"unknown command: {command}")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"coldstart: {error}")
