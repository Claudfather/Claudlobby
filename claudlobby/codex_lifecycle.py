"""Codex binding for the existing private native-session entry and receipt.

A terminal can be identified before the provider writes its first transcript.
SessionStart can be delayed until the first input. An exact retained
writer can prove a resume before input. A fresh launch still needs the hook
or the separate checkpoint recovery for its first transcript.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

from . import agent_cli, codex_permissions, composer, native_session as native
from .codex_hook_trust import require_definition, require_review
from .codex_startup import Continuation, SessionLaunch, require_instructions, terminal_id, validate_session
from .context import Context, native_environment
from .native_session import NativeSessionError
from .standalone.supervisor_caller import ancestry
from .supervision import build_supervision_spec, render_launchd_plist, render_systemd_unit


# OS and SHA-256 of the qualified CLI and its tool host. The CLI alone can
# sign in, resume and read instructions even when no tool can run.
QUALIFIED_WORKERS: frozenset[tuple[str, str, str]] = frozenset()
QUALIFIED_COORDINATORS: frozenset[tuple[str, str, str]] = frozenset()


def _digest(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("expected an executable file")
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _service_path(paths):
    # Hooks inherit the worker's private HOME. Use the service account for
    # executable lookup at every phase, never a bot-controlled PATH or HOME.
    from .standalone.installation import _account_home

    return composer._scheduler_tool_path(paths, account_home=_account_home())


def qualified_binary(paths, fleet, bot_id, path: str | None = None) -> Path | None:
    """Admission follows the committed fleet role, never a bot name or shell flag."""
    releases = QUALIFIED_COORDINATORS if bot_id in fleet.manager_bots() else QUALIFIED_WORKERS
    if not releases or paths.package.installation is None:
        return None
    name = shutil.which("codex", path=path if path is not None else _service_path(paths))
    if not name:
        return None
    try:
        binary = Path(name).resolve(strict=True)
        if binary.is_relative_to(paths.root):
            return None
        # The Mac app resolves its helper from the enclosing CLI package.
        # Check exactly that location, never an unrelated helper on PATH.
        directory = binary.parent
        if sys.platform == "darwin" and binary.parts[-4:] == ("CodexCLI.app", "Contents", "MacOS", "codex"):
            directory = binary.parents[3] / "bin"
            if directory.is_symlink() or directory.is_relative_to(paths.root):
                return None
        host = directory / "codex-code-mode-host"
        release = (sys.platform, _digest(binary), _digest(host))
    except (OSError, RuntimeError, ValueError):
        return None
    return binary if release in releases else None


def _session_hook(spec):
    env = spec.environment
    command = shlex.join([env["CLAUDLOBBY_CLI"], "--root", env["CLAUDLOBBY_ROOT"],
                          "_native-session", "capture", str(spec.bot_dir), spec.label,
                          env["TMUX_TMPDIR"]])
    hook = {"type": "command", "command": command, "timeout": 12}
    receipt = shlex.join(["/bin/bash", str(Path(env["CLAUDLOBBY_NATIVE_DIR"]) / "plane-dispatch-in.sh")])
    hooks = {"SessionStart": [{"hooks": [hook]}]}
    hooks["UserPromptSubmit"] = [{"hooks": [{"type": "command", "command": receipt}]}]
    # The terminal exposes its own thread and worktree operations even
    # without connectors. Return a fixed decision, independent of tool input.
    server = codex_permissions.TERMINAL_SERVER
    denial = json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": f"Managed bots cannot use the {server} server.",
    }})
    hooks["PreToolUse"] = [{
        "matcher": f"^mcp__{server}__.*$",
        "hooks": [{"type": "command", "command": shlex.join(["/usr/bin/printf", "%s", denial])}],
    }]
    return json.dumps({"hooks": hooks}, indent=2) + "\n"


def render_session(context: Context) -> dict[Path, tuple[str, int]]:
    """Private qualification only. Render service inputs without installing or trusting them."""
    bot = validate_session(context.fleet, context.bot_id)
    agent_cli.for_bot(bot).session_args(bot)
    return render_service(context)


def render_service(context: Context, *, delay=0, cascade=None) -> dict[Path, tuple[str, int]]:
    """Render service files for inspection. Both roles require the same native identity and input hooks."""
    fleet, paths = context.fleet, context.paths
    bot = fleet.bots[context.bot_id]
    if bot.agent_cli != "codex":
        raise ValueError("expected a Codex bot")
    spec = build_supervision_spec(bot, fleet, paths)
    lines = composer._bot_identity_lines(bot, fleet, paths)
    lines.extend(composer._fleet_identity_lines(bot, fleet, paths))
    lines.extend(composer._operating_policy_lines(bot, fleet, paths, cascade))
    lines.extend(composer.bot_conf_lines(composer._bot_boot_policy(bot, fleet)))
    hooks = agent_cli.for_bot(bot).private_hook_file(paths, bot.bot_id)
    return {
        spec.bot_dir / "bot.conf": ("\n".join(lines) + "\n", 0o600),
        spec.bot_dir / f"{spec.label}.service": (render_systemd_unit(spec, boot_delay_s=delay), 0o644),
        spec.bot_dir / f"{spec.label}.plist": (render_launchd_plist(spec), 0o644),
        hooks: (_session_hook(spec), 0o600),
    }


def _retained(value, cwd, home, label, tmpdir):
    if value is None:
        return None
    if (value["cwd"], value["account"], value["label"], value["tmpdir"]) != (
            str(cwd), str(home), label, str(tmpdir)):
        raise NativeSessionError("Codex session belongs to another service, socket or home")
    if not value["transcript"]:
        if value["pending"]:
            return None
        raise NativeSessionError("Codex session has no transcript")
    return Continuation(home, cwd, value["session_id"], Path(value["transcript"]), value["checkpoint"])


def _command(context, spec, home, binary, path, retained):
    bot = context.fleet.bots[context.bot_id]
    plan = agent_cli.for_bot(bot).session_startup(
        context.fleet, context.bot_id, root=context.paths.root, cwd=spec.bot_dir,
        homes=home.parent, resume=retained, binary=binary)
    if retained is None:
        # First use can open the native review screen before readiness.
        require_definition(home, _session_hook(spec))
    else:
        require_review(home, spec.bot_dir, _session_hook(spec), root=context.paths.root)
    env = native_environment(context.paths)
    if os.environ.get("PLANE_EMIT_DISABLED") == "1":
        env["PLANE_EMIT_DISABLED"] = "1"
    command_path = os.pathsep.join((str(spec.bot_dir / ".cli/bin"), str(spec.bot_dir / "tools"), path))
    env.update(plan.env, PATH=command_path, HOME=str(home), TMPDIR=os.environ.get("TMPDIR", "/tmp"),
               LANG="en_US.UTF-8", TERM="xterm-256color", SHELL="/bin/sh",
               WAYLAND_DISPLAY="", BROWSER="true", TMUX_TMPDIR=spec.environment["TMUX_TMPDIR"],
               FLEET_NAME=context.fleet.name, BOT_ID=context.bot_id, BOT_DIR=str(spec.bot_dir),
               BOT_SERVICE=spec.label, CLAUDLOBBY_AGENT_CLI="codex")
    # No inherited user credentials or tmux server environment. One argv,
    # shell-quoted once at the existing bot_session_spawn boundary.
    command = shlex.join(["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in env.items()),
                          str(binary), *plan.args])
    if any(c in command for c in "\t\r\n"):
        raise NativeSessionError("unrepresentable Codex launch argument")
    return "exec " + command


def _screen(package, spec, path):
    script = '. "$1" >/dev/null && bot_tmux "$2" capture-pane -p -e -t "=$3:0.0"'
    result = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-c", script, "codex-terminal",
         str(package.native / "lib-common.sh"), spec.label, spec.bot_dir.name],
        env={"PATH": path, "TMUX_TMPDIR": spec.environment["TMUX_TMPDIR"],
             "PLANE_EMIT_DISABLED": "1"}, capture_output=True, timeout=5)
    if result.returncode:
        raise NativeSessionError("Codex terminal is not available")
    return result.stdout.decode("utf-8")


def _identity(adapter, spec, tmpdir, binary):
    observation = native.observe(adapter, spec.bot_dir, spec.label, tmpdir, process_start=True)
    pid = int(observation["process"].split(":")[1])
    if sys.platform == "darwin":
        result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "comm="],
                                check=True, capture_output=True, text=True, timeout=5)
        actual = Path(result.stdout.strip())
    elif sys.platform == "linux":
        actual = Path(os.readlink(f"/proc/{pid}/exe"))
    else:
        raise NativeSessionError("unsupported native process observation")
    if not actual.is_absolute() or actual.resolve(strict=True) != binary:
        raise NativeSessionError("the session process is not the selected Codex executable")
    return observation["process"], observation["process_start"], pid


def _target(context, directory, label, tmpdir):
    bot = validate_session(context.fleet, context.bot_id)
    home = agent_cli.for_bot(bot).private_hook_file(context.paths, context.bot_id).parent
    spec = build_supervision_spec(bot, context.fleet, context.paths)
    if (spec.bot_dir != Path(directory) or label != spec.label
            or str(tmpdir) != spec.environment["TMUX_TMPDIR"]):
        raise NativeSessionError("Codex target differs from the supervised bot")
    return bot, home, spec, _service_path(context.paths)


def at_rest(context, directory, label, tmpdir, prior, process):
    """Pre-stop poll only. The checkpoint still verifies the live executable and generation."""
    bot, home, spec, path = _target(context, directory, label, tmpdir)
    if (prior["process"], prior["label"], prior["tmpdir"], prior["account"]) != (
            process, label, str(tmpdir), str(home)):
        raise NativeSessionError("Codex idle observation differs from the retained service")
    try:
        terminal_id(_screen(context.paths.package, spec, path), bot.model, bot.effort, prior["session_id"])
    except native.NativeSessionPending:
        return False
    return True


def _service(context, directory, label, tmpdir):
    bot, home, spec, path = _target(context, directory, label, tmpdir)
    binary = qualified_binary(context.paths, context.fleet, bot.bot_id, path)
    if binary is None:
        raise NativeSessionError("Codex CLI or codex-code-mode-host missing or unqualified on the service path")
    return bot, home, spec, path, binary


def verify_checkpoint(cwd, value):
    """Recheck the original transcript after stop, allowing an appended session end."""
    if (not value or value["pending"] or not value.get("provider_start")
            or not value["process"] or not value["transcript"] or not value["checkpoint"]):
        raise NativeSessionError("Codex needs a confirmed session before restart")
    home = Path(value["account"])
    retained = _retained(value, cwd, home, value["label"], value["tmpdir"])
    retained.verify(home, cwd)


_PROC = Path("/proc")


def _live_writer(pid, home, session_id, *, optional=False):
    """Bind the provider to its open transcript. Never search session history."""
    proc = _PROC / str(pid)
    writers = []
    for fd in (proc / "fd").iterdir():
        try:
            path = Path(os.readlink(fd))
        except FileNotFoundError:
            continue  # An unrelated descriptor can close while listing the table.
        if not path.is_relative_to(home / "sessions") or not path.name.endswith(f"-{session_id}.jsonl"):
            continue
        info = (proc / "fdinfo" / fd.name).read_text().splitlines()
        flags = [int(line.split()[1], 8) for line in info if line.startswith("flags:")]
        if len(flags) != 1 or flags[0] & os.O_ACCMODE not in (os.O_WRONLY, os.O_RDWR):
            continue
        stat = fd.stat()
        if not fd.samefile(native._plain(path)) or os.readlink(fd) != str(path):
            raise NativeSessionError("Codex writer changed during checkpoint")
        writers.append((str(path), stat.st_dev, stat.st_ino))
    if optional and not writers:
        return None
    if len(writers) != 1:
        raise NativeSessionError("Codex needs one live transcript writer for the pending session")
    return writers[0]


def _mac_writer(pid, retained):
    """Observe just this process and the retained file, with NUL-delimited lsof fields."""
    try:
        result = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-F0pfatDin", "--", str(retained.transcript)],
            capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode or result.stderr:
        return False
    fields = result.stdout.split(b"\0")
    if len(fields) != 8:
        return False
    process, fd, access, kind, device, inode, path, end = fields
    return (process == f"p{pid}".encode() and fd.startswith(b"\nf") and fd[2:].isdigit()
            and access in (b"aw", b"au") and kind == b"tREG"
            and device == f"D{retained.checkpoint['device']:#x}".encode()
            and inode == f"i{retained.checkpoint['inode']}".encode()
            and path == b"n" + os.fsencode(retained.transcript) and end == b"\n")


def _resumed_writer(pid, retained):
    """A replacement must already own the verified file, not just display its ID."""
    if retained is None:
        return False
    if sys.platform == "darwin":
        if not _mac_writer(pid, retained):
            return False
        retained.verify(retained.home, retained.cwd)
        if not _mac_writer(pid, retained):
            raise NativeSessionError("Codex resume writer changed during confirmation")
        return True
    if sys.platform != "linux":
        return False
    try:
        writer = _live_writer(pid, retained.home, retained.session_id, optional=True)
    except FileNotFoundError:
        return False
    if writer is None:
        return False
    retained.verify(retained.home, retained.cwd)
    if writer != (str(retained.transcript), retained.checkpoint["device"], retained.checkpoint["inode"]):
        raise NativeSessionError("Codex resume writer differs from the original transcript")
    if _live_writer(pid, retained.home, retained.session_id) != writer:
        raise NativeSessionError("Codex resume writer changed during confirmation")
    return True


def checkpoint_session(context, cwd, label, tmpdir, adapter, value):
    """Check the same idle process and retained session around the transcript read."""
    bot, home, spec, path, binary = _service(context, cwd, label, tmpdir)
    if not value or (value["label"], value["tmpdir"], value["account"]) != (label, str(tmpdir), str(home)):
        raise NativeSessionError("Codex checkpoint requires the original service, socket and home")
    adopting = (sys.platform == "linux" and value.get("agent_cli") == "codex"
                and value["pending"] and not value["transcript"] and value["checkpoint"] is None
                and value["provider_start"].startswith("Linux:"))
    if not adopting:
        verify_checkpoint(cwd, value)
    require_instructions(agent_cli.for_bot(bot), cwd, home)
    require_review(home, cwd, _session_hook(spec), root=context.paths.root)

    def idle():
        process, start, pid = _identity(adapter, spec, tmpdir, binary)
        if (process, start) != (value["process"], value["provider_start"]):
            raise NativeSessionError("Codex process changed before stop")
        try:
            terminal_id(_screen(adapter.package, spec, path), bot.model, bot.effort, value["session_id"])
        except native.NativeSessionPending as exc:
            raise native.NativeSessionBusy("Codex session is busy or has queued input") from exc
        return _live_writer(pid, home, value["session_id"]) if adopting else None

    writer = idle()
    session = dict(value, transcript=writer[0], pending=False) if writer else value
    image = native._image(session)
    result = dict(session, checkpoint=image)
    if writer:
        verify_checkpoint(cwd, result)
        if writer[1:] != (image["device"], image["inode"]):
            raise NativeSessionError("Codex transcript differs from the live writer")
    if idle() != writer or native.read(cwd) != value:
        raise NativeSessionError("Codex session changed during checkpoint observation")
    return result


def entry(context: Context, args, adapter) -> int:
    bot, home, spec, path, binary = _service(context, args.directory, args.label, args.tmpdir)
    # The supervisor confirms from outside the unit. Its committed target
    # selects the provider, but only the unit can bind a new process.
    provider = os.environ.get("CLAUDLOBBY_AGENT_CLI")
    observing = args.action == "confirm" and provider is None
    if not observing and provider != bot.agent_cli:
        raise NativeSessionError("provider differs from the supervised bot")
    cwd, tmpdir = spec.bot_dir, Path(args.tmpdir)
    prior = native.read(cwd)
    retained = _retained(prior, cwd, home, spec.label, tmpdir)
    if args.action == "launch":
        if prior is not None and prior["pending"]:
            raise NativeSessionError("previous Codex launch is unconfirmed; reconcile before restarting")
        command = _command(context, spec, home, binary, path, retained)
        print(("resume" if retained else "fresh") + "\t" + command)
        return 0

    if args.action == "confirm":
        # First-run trust and hook review can precede a usable input box.
        expected = terminal_id(_screen(adapter.package, spec, path), bot.model, bot.effort,
                               prior["session_id"] if prior else None)
    process, start, pid = _identity(adapter, spec, tmpdir, binary)
    if args.action == "confirm":
        capture = _screen(adapter.package, spec, path)
        sid = terminal_id(capture, bot.model, bot.effort, expected)
        # Codex may already show an empty input box with unreviewed hooks.
        require_instructions(agent_cli.for_bot(bot), cwd, home)
        require_review(home, cwd, _session_hook(spec), root=context.paths.root)
        if (prior and prior.get("agent_cli") == bot.agent_cli
                and (prior["process"], prior.get("provider_start")) == (process, start)):
            value = prior
        else:
            if observing:
                raise NativeSessionError("Codex process does not match the supervised launch")
            if prior and prior["pending"]:
                raise NativeSessionError("another Codex process owns the pending session")
            resumed = (prior is not None and prior.get("agent_cli") == "codex"
                       and prior["process"] != process and prior["provider_start"] != start
                       and _resumed_writer(pid, retained))
            value = dict(schema=1, agent_cli="codex", session_id=sid, cwd=str(cwd), account=str(home), label=spec.label,
                         tmpdir=str(tmpdir), transcript=prior["transcript"] if prior else "",
                         process=process, provider_start=start, pending=not resumed,
                         checkpoint=prior["checkpoint"] if prior else None)
    elif args.action == "capture":
        if (not prior or prior["process"] != process
                or prior.get("provider_start") != start):
            raise NativeSessionError("SessionStart does not match the pending Codex process")
        if pid not in ancestry(os.getpid()):
            raise NativeSessionError("SessionStart is outside the Codex process tree")
        if not prior["pending"] and not _resumed_writer(pid, retained):
            raise NativeSessionError("late SessionStart requires the original Codex writer")
        plan = SessionLaunch(cwd, home, (), bot.model, bot.effort, retained)
        proof = plan.confirm(prior["session_id"], json.load(sys.stdin))
        value = dict(prior, transcript=str(proof.transcript), checkpoint=proof.checkpoint, pending=False)
    else:
        raise NativeSessionError("unknown Codex session operation")
    if _identity(adapter, spec, tmpdir, binary) != (process, start, pid):
        raise NativeSessionError("Codex process changed during observation")
    if value is not prior:
        native._write(cwd, value, expected=prior)
    return 0
