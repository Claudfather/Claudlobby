"""Codex side of a private, read-only bot launch. No supervision or admission.

The launcher supplies the bot root and a fleet-private directory of Codex homes.
Only the terminal ID is available before input. A SessionStart hook can arrive
on the first turn, so obtain continuation evidence separately. The lifecycle
owner must authenticate the process and hook caller and retain the receipt.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re

from . import codex_permissions, native_session
from .codex_hook_trust import require_launch_policy
from .config import SandboxConfig, TelegramConfig
from .native_session import NativeSessionError, NativeSessionPending
from .standalone import codex_pane


def _check_location(home: Path, session_id: str, transcript: Path) -> None:
    if (not native_session._uuid(session_id) or not isinstance(transcript, Path)
            or not transcript.is_relative_to(home / "sessions")
            or not transcript.name.endswith(f"-{session_id}.jsonl")):
        raise NativeSessionError("unexpected Codex transcript")


@dataclass(frozen=True)
class Continuation:
    home: Path
    cwd: Path
    session_id: str
    transcript: Path
    checkpoint: dict

    def verify(self, home: Path, cwd: Path) -> None:
        """Read only the retained native file, never search for a recent one."""
        if self.home != home or self.cwd != cwd:
            raise NativeSessionError("Codex session does not belong to this bot")
        _check_location(home, self.session_id, self.transcript)
        try:
            size = self.checkpoint["size"]
            if type(size) is not int or size <= 0:
                raise ValueError()
            # Reuse the lifecycle owner's bounded prefix check. A new turn
            # can append to the original transcript, never replace it.
            if native_session._image({"transcript": self.transcript}, prefix=size) != self.checkpoint:
                raise ValueError()
            fd = os.open(self.transcript, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (info.st_dev, info.st_ino) != (self.checkpoint["device"], self.checkpoint["inode"]):
                    raise ValueError()
                line = stream.readline(1024 * 1024)
            if not line.endswith(b"\n"):
                raise ValueError()
            event = json.loads(line)
            meta = event["payload"]
            if (event["type"] != "session_meta" or meta["source"] != "cli"
                    or meta["id"] != self.session_id or meta["session_id"] != self.session_id
                    or meta["cwd"] != str(cwd)):
                raise ValueError()
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise NativeSessionError("cannot verify the original Codex transcript") from exc


@dataclass(frozen=True)
class SessionLaunch:
    cwd: Path
    home: Path
    args: tuple[str, ...]
    model: str
    effort: str
    resume: Continuation | None

    @property
    def env(self) -> dict[str, str]:
        """Apply to the launcher's clean child environment only."""
        return {"CODEX_HOME": str(self.home)}

    def terminal_id(self, capture: str) -> str:
        """Identify the idle terminal without typing a prompt or running a turn."""
        return terminal_id(capture, self.model, self.effort, self.resume.session_id if self.resume else None)

    def confirm(self, terminal_id: str, payload: dict) -> Continuation:
        """Cross-check the observed terminal with its authenticated launch hook."""
        if (not isinstance(payload, dict) or payload.get("hook_event_name") != "SessionStart"
                or payload.get("source") != ("resume" if self.resume else "startup")
                or payload.get("model") != self.model or payload.get("cwd") != str(self.cwd)
                or payload.get("session_id") != terminal_id
                or not isinstance(payload.get("transcript_path"), str)):
            raise NativeSessionError("Codex SessionStart disagrees with launch")
        transcript = Path(payload["transcript_path"])
        _check_location(self.home, terminal_id, transcript)
        if self.resume is not None:
            if (self.resume.session_id, self.resume.transcript) != (terminal_id, transcript):
                raise NativeSessionError("Codex resumed a different transcript")
            self.resume.verify(self.home, self.cwd)
        try:
            checkpoint = native_session._image({"transcript": transcript})
        except OSError as exc:
            raise NativeSessionError("cannot checkpoint Codex transcript") from exc
        receipt = Continuation(self.home, self.cwd, terminal_id, transcript, checkpoint)
        receipt.verify(self.home, self.cwd)
        return receipt


def terminal_id(capture: str, model: str, effort: str, expected: str | None) -> str:
    footer = codex_pane.idle_footer(capture)
    if footer is None:
        raise NativeSessionPending("Codex needs an idle terminal")
    session_id, _, settings = footer.partition(" · ")
    # Codex 0.179 shows the catalog display name in its status line. Keep
    # the actual model slug for launch and accept only the observed spelling.
    display = {"gpt-6.3-astra": "GPT-6.3-Astra"}.get(model, model)
    if not native_session._uuid(session_id) or settings not in (f"{model} {effort}", f"{display} {effort}"):
        raise NativeSessionError("unexpected Codex session or model settings")
    if expected is not None and session_id != expected:
        raise NativeSessionError("Codex did not resume the original session")
    return session_id


def validate_session(fleet, bot_id):
    bot = fleet.bots[bot_id]
    if (bot.agent_cli != "codex" or bot_id != bot.bot_id
            or not re.fullmatch(r"[a-z][a-z0-9_-]*", bot_id)):
        raise ValueError("expected a Codex bot")
    if (bot.channels or bot.telegram != TelegramConfig() or bot.connectors or bot.env_refusal
            or bot.account_connectors is not None
            or bot.remote_control or bot.extra_flags or bot.permission_mode is not None
            or bot.dangerously_skip_permissions or bot.sandbox != SandboxConfig()
            or not codex_permissions.supports_task_denials(bot.tool_permissions) or bot.permissions
            or bot.hooks or bot.isolation.shared_config or bot.startup_prompt
            or bot.env or bot.secret_files or bot.account != "default" or bot.model_strategy):
        raise ValueError("unsupported settings for the private read-only bot")
    if not bot.model or not bot.effort:
        raise ValueError("select an explicit model and effort for the private bot")
    return bot


def instruction_conflicts(cli, cwd: Path, home: Path) -> list[str]:
    """Report competing guidance without reading or claiming operator files."""
    conflicts = []
    for directory, name, scope in ((cwd, "AGENTS.override.md", "bot root"),
                                   (home, "AGENTS.override.md", "private home"),
                                   (home, cli.instructions, "private home")):
        try:
            (directory / name).lstat()
        except FileNotFoundError:
            continue
        conflicts.append(f"unexpected {name} in the {scope}")
    return conflicts


def require_instructions(cli, cwd: Path, home: Path) -> None:
    native_session._plain(cwd, directory=True)
    native_session._plain(home, directory=True)
    if home.stat().st_mode & 0o077 or home.is_relative_to(cwd) or cwd.is_relative_to(home):
        raise NativeSessionError("expected a private Codex home outside the workspace")
    conflicts = instruction_conflicts(cli, cwd, home)
    if conflicts:
        raise NativeSessionError(conflicts[0])
    guidance = native_session._plain(cwd / cli.instructions)
    with guidance.open("rb") as stream:
        content = stream.read(cli.instruction_limit + 1)
    try:
        if len(content) > cli.instruction_limit or not content.decode("utf-8").strip():
            raise NativeSessionError("empty or oversized Codex guidance")
    except UnicodeDecodeError:
        raise NativeSessionError("unreadable Codex guidance") from None


def prepare(cli, fleet, bot_id, *, root: Path, cwd: Path, homes: Path,
            resume: Continuation | None, binary: Path | None = None) -> SessionLaunch:
    """Require an explicit fresh or retained launch, with no automatic fallback."""
    bot = validate_session(fleet, bot_id)
    home = homes / bot_id
    try:
        require_instructions(cli, cwd, home)
    except OSError as exc:
        raise NativeSessionError("missing bot root, guidance or Codex home") from exc
    require_launch_policy(home, cwd, root)
    if resume is not None:
        if not isinstance(resume, Continuation):
            raise NativeSessionError("expected the original Codex receipt")
        resume.verify(home, cwd)
    elif ((cwd / "data/.spawn").exists() or (home / "sessions").exists()
          or native_session.read(cwd) is not None):
        raise NativeSessionError("existing bot needs a retained Codex receipt")

    # The bot directory is the launch root. A surrounding Git checkout
    # must not contribute other instructions or project configuration.
    # Select the verified permissions explicitly on fresh and resumed turns.
    args = ("--no-daemon", "--no-alt-screen", "--strict-config",
            *codex_permissions.launch_args(root, cwd, binary=binary), "--ask-for-approval", "never",
            "-c", "project_root_markers=[]",
            "-c", 'tui.status_line=["session-id","model-with-reasoning"]')
    args += cli.session_args(bot, resume=resume.session_id if resume else None)
    return SessionLaunch(cwd, home, args, bot.model, bot.effort, resume)
