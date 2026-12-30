"""Claude's first-use screens: what Claude Code shows before its first prompt, waiting for a key that nobody presses.

Two of them show until a person has opened Claude once on the account: `claude auth login` signs in without them, so a
bot's window can be the first to show them. The third asks whether to trust the bot's folder. A start enters it as
trusted before it launches Claude, so it only asks when that entry could not be made or went missing, or when the folder
lies in a git repository: then it asks about the repository. The fourth asks whether the bot's instructions may bring in
files from outside its folder, and only a person answers that. A start reports the screen in its readiness
answer. For a pending launch, read its current pane before telling a person how to proceed.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shlex
import subprocess

SCREENS = {"text-style": "the text style", "security-notes": "the security notes",
           "trust-folder": "the question whether to trust the folder",
           "outside-files": "the question about files outside the bot's folder"}
DO = "keep the text style and press Enter past the security notes"
ANSWER = "and answer the question: No keeps those files out, Yes lets the bot read them"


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

    def way_on(self, bot: str, fleet: str | None, bot_dir: Path) -> str:
        """What a person does, and the command that starts the bot again."""
        start = f"run claudlobby {f'--fleet {fleet} ' if fleet else ''}bot start {bot}"
        if self.screen == "trust-folder":  # often the start is enough, but not in a git repository
            return (f"{start}; if it asks again, open {self.command} once in {shlex.quote(str(bot_dir))}, answer Yes, and "
                    "run it again")
        if self.screen == "outside-files":
            return f"open {self.command} once in {shlex.quote(str(bot_dir))} {ANSWER}; then {start}"
        return f"open {self.command} once in a terminal on this computer, {DO}; then {start}"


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
    from .paths import tmux_socket_for_bot
    from .standalone.pane_state import first_use_screen

    bot_dir = Path(bot_dir)
    try:
        launch = read(bot_dir)
        if launch is None or not launch["pending"]:
            return None
        label = tmux_socket_for_bot(bot_dir)
        if not label or label != launch["label"]:
            return None
        frame = adapter.session_screen(bot_dir, label, launch["tmpdir"])
        if not frame or not (screen := first_use_screen(frame.splitlines())):
            return None
        # An old screen must not authorize replacing a session that just reported its start.
        if read(bot_dir) != launch:
            return None
        # Keep the default account implicit, just as the compositor does. Use the
        # pending launch's actual account for an explicit selector.
        conf = (bot_dir / "bot.conf").read_text()
        own = any(line.strip().removeprefix("export ").startswith("CLAUDE_CONFIG_DIR=")
                  for line in conf.splitlines())
        return FirstUse(screen, launch["account"] if own else "")
    except (NativeSessionError, OSError, ValueError, subprocess.SubprocessError):
        return None
