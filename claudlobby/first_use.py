"""Claude's first-use screens: what Claude Code shows until a person has opened it once on the account.

`claude auth login` signs in without them, so a bot's window can be the first to show them. It then waits for an
Enter that nobody presses, and its session never starts. lib-common.sh's `pane_first_use` knows the two screens, and a
start answers with the line of its `bot_first_use`. This module reads that line, and has the words for a person.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shlex
import subprocess

SCREENS = {"text-style": "the text style", "security-notes": "the security notes"}
DO = "keep the text style and press Enter past the security notes"


@dataclass(frozen=True)
class FirstUse:
    """The screen a bot's window waits at, and the account folder that bot gives Claude ("" for the usual one)."""
    screen: str
    folder: str = ""

    def __str__(self) -> str:
        return f"waits at Claude's first-use screen ({SCREENS[self.screen]})"

    @property
    def command(self) -> str:
        """What a person opens Claude with, on the bot's own account."""
        return f"CLAUDE_CONFIG_DIR={shlex.quote(self.folder)} claude" if self.folder else "claude"

    @property
    def way_on(self) -> str:
        return f"open {self.command} once in a terminal on this computer, {DO}"

    def then_start(self, bot: str, fleet: str | None) -> str:
        """The same, and the command that starts the bot again after it."""
        return f"{self.way_on}; then run claudlobby {f'--fleet {fleet} ' if fleet else ''}bot start {bot}"


def answered(line: str) -> FirstUse | None:
    """The screen that a readiness answer names, or None for any other answer."""
    word, screen, folder = (line.strip("\n").split("\t") + ["", ""])[:3]
    return FirstUse(screen, folder) if word == "first-use" and screen in SCREENS else None


def waiting(adapter, bot_dir: Path) -> FirstUse | None:
    """The first-use screen this bot's window waits at now.

    Only a launch whose session has not reported its start is looked at: Claude reports it once the screens are past.
    None too when nobody can tell.
    """
    from .native_session import NativeSessionError, read
    try:
        launch = read(Path(bot_dir))
        if launch is None or not launch["pending"]:
            return None
        seen = adapter.call("svc_bot_first_use", bot_dir, launch["tmpdir"])
    except (NativeSessionError, OSError, subprocess.SubprocessError):
        return None
    return answered(seen.stdout) if seen.returncode == 0 else None
