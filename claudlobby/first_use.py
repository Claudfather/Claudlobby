"""Claude's first-use screens: what Claude Code shows before its first prompt, waiting for a key that nobody presses.

Two of them show until a person has opened Claude once on the account: `claude auth login` signs in without them, so a
bot's window can be the first to show them. The third asks whether to trust the bot's folder. A start enters that answer
before it launches Claude, so it only shows when the entry went missing in between. lib-common.sh's `pane_first_use`
knows the three, and a start answers with the line of its `bot_first_use`. This module reads that line, and has the
words for a person.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shlex
import subprocess

SCREENS = {"text-style": "the text style", "security-notes": "the security notes",
           "trust-folder": 'the question "Trust this folder?"'}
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
        """What a person does before the bot is started again, or "" when that start is all it takes."""
        return "" if self.screen == "trust-folder" else f"open {self.command} once in a terminal on this computer, {DO}"

    def then_start(self, bot: str, fleet: str | None) -> str:
        """The same, and the command that starts the bot again after it."""
        start = f"run claudlobby {f'--fleet {fleet} ' if fleet else ''}bot start {bot}"
        return f"{self.way_on}; then {start}" if self.way_on else f"{start}, which enters its folder as trusted again"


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
