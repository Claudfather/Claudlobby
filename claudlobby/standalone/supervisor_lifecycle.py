"""Shared definition and private-server operations for both native managers."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil

from .supervisor_socket import tmux_socket_for_bot
from .supervision_inventory import private_socket_path
from .supervision_runtime import RuntimeEvidenceError, assert_private_endpoint_quiet
from .supervisor import ActivationResult, Read, SupervisorRefused, UnitRef


def definition(source: Path, unit: UnitRef, *, install=False) -> bool:
    """Require the selected bytes. Only enrollment may create a missing file."""
    file = Path(unit.file)
    if (not source.is_absolute() or not file.is_absolute() or source.name != file.name
            or not file.parent.is_dir() or file.parent.is_symlink()
            or not source.is_file() or source.is_symlink() or file.is_symlink()):
        raise SupervisorRefused("invalid unit definition or installed placement")
    if install and not file.exists():
        with source.open("rb") as src, file.open("xb") as dest:
            shutil.copyfileobj(src, dest)
        shutil.copystat(source, file)
        return True
    if not file.is_file() or source.read_bytes() != file.read_bytes():
        raise SupervisorRefused("installed unit definition differs from source")
    return False


@dataclass(frozen=True)
class PrivateServer:
    directory: Path
    label: str
    tmpdir: str

    def __post_init__(self):
        if (not self.directory.is_absolute() or not self.directory.name
                or not Path(self.tmpdir).is_absolute() or re.search(r"[\n\t]", self.tmpdir)
                or not re.fullmatch(r"[a-zA-Z0-9_.-]+", self.label)):
            raise SupervisorRefused("invalid private server binding")

    def stop(self, read: Read, *, retired=False, if_present=False) -> ActivationResult:
        endpoint = private_socket_path(self.tmpdir, self.label)
        if if_present and not endpoint.is_socket():
            return ActivationResult(False, 0)
        try:
            configured = tmux_socket_for_bot(self.directory) or "tmux-" + self.directory.name
        except ValueError as exc:
            raise SupervisorRefused("unknown bot socket") from exc
        if configured != self.label:
            raise SupervisorRefused("private server binding differs from bot configuration")
        tmux = (os.environ.get("TMUX_BIN") or shutil.which("tmux")
                or shutil.which("tmux", path="/usr/bin:/usr/local/bin:/opt/homebrew/bin") or "/usr/bin/tmux")
        command = [tmux, "-L", self.label]
        result = read.run([*command, "list-sessions", "-F", "#{session_name}"], tmux_tmpdir=self.tmpdir)
        if result.returncode:
            # A full backlog can also produce no-server text. Require independent
            # evidence for this exact endpoint and never unlink a stale socket.
            diagnostic = (result.stdout + result.stderr).rstrip("\n")
            physical = private_socket_path(str(Path(self.tmpdir).resolve()), self.label)
            if not retired or not any(diagnostic in (
                f"no server running on {path}",
                f"error connecting to {path} (No such file or directory)",
            ) for path in (endpoint, physical)):
                raise SupervisorRefused("private server identity unverified")
            try:
                assert_private_endpoint_quiet(endpoint, target=self.label)
            except RuntimeEvidenceError as exc:
                raise SupervisorRefused("private server still unverified") from exc
            return ActivationResult(False, 0)
        if result.stderr or result.stdout.rstrip("\n") != self.directory.name:
            raise SupervisorRefused("private server does not contain only the selected session")
        killed = read.run([*command, "kill-server"], tmux_tmpdir=self.tmpdir)
        return ActivationResult(True, 3 if killed.returncode else 0)

    def finish(self, read: Read) -> ActivationResult:
        """After native retirement, clean up only this bot's environment."""
        try:
            result = self.stop(read, retired=True, if_present=True)
        except SupervisorRefused:
            return ActivationResult(True, 3)
        if not result.returncode:
            (self.directory / ".tmux-env").unlink(missing_ok=True)
        return ActivationResult(True, result.returncode)


class Lifecycle:
    def __init__(self, read: Read):
        self.read = read

    def stop_private_server(self, server: PrivateServer) -> ActivationResult:
        return server.stop(self.read)
