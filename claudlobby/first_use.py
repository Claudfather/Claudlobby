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
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys

SCREENS = {"text-style": "the text style", "security-notes": "the security notes",
           "trust-folder": "the question whether to trust the folder",
           "outside-files": "the question about files outside the bot's folder"}
DO = "keep the text style and press Enter past the security notes"
ANSWER = "and answer the question: No keeps those files out, Yes lets the bot read them"


def _state_file(conf: str) -> Path:
    """Read the composed account selector without sourcing bot.conf. See claude_config_json in lib-common.sh."""
    selections = [line.partition("=")[2] for line in conf.splitlines()
                  if line.strip().removeprefix("export ").startswith("CLAUDE_CONFIG_DIR=")]
    home = Path.home()
    if selections:
        value, = selections
        directory, = shlex.split(value)
        profile = Path(directory)
        if not profile.is_absolute():
            raise ValueError("ambiguous account")
    else:
        profile = home / ".claude"
    current = (profile if selections else home) / ".claude.json"
    legacy = profile / ".config.json"
    # The only safe linked layout uses the implicit file outside that link.
    if (profile.is_symlink() and (selections or os.path.lexists(legacy))) or current.is_symlink():
        raise ValueError("redirected profile")
    try:
        info = legacy.lstat()
    except FileNotFoundError:
        return current
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("ambiguous legacy profile")
    # Where neither is populated no choice of empty file can provide an answer.
    return legacy if info.st_size else current


def _answers(path: Path) -> dict:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("unreadable profile")
        data = json.load(stream)
    if not isinstance(data, dict) or not isinstance(data.get("projects", {}), dict):
        raise ValueError("malformed profile")
    return data


def restart_problem(directory: Path, conf: str, profiles: dict, *, levels=()) -> str | None:
    """One redacted remedy. Answers are shared only within this look, never across a wait."""
    try:
        # An explicit ~/.claude and an unset selector read different state files.
        # Follow the restore policy without sourcing the bot's environment.
        if levels:
            from claudlobby.dotenv import ACCOUNT_SELECTORS, assignment_names
            for level in levels:
                names = assignment_names(level)
                for key in ACCOUNT_SELECTORS:
                    if key in names:
                        return f"Remove the {key} override from .env and select the account in fleet settings."
        directory = directory.resolve(strict=True)
        workspace = directory
        for folder in (directory, *directory.parents):
            try:
                marker = (folder / ".git").lstat()
            except FileNotFoundError:
                continue
            # A dangling gitfile or an empty .git directory is not proof that
            # Claude will ask about this folder. Never borrow its trust.
            if not (stat.S_ISDIR(marker.st_mode) or stat.S_ISREG(marker.st_mode)):
                raise ValueError("ambiguous Git marker")
            top = subprocess.run(
                ["git", "-C", directory, "rev-parse", "--show-toplevel"],
                env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5)
            if top.returncode or top.stdout != os.fsencode(folder) + b"\n":
                raise ValueError("cannot verify Git root")
            workspace = folder
            break
        path = _state_file(conf)
        if path not in profiles:
            profiles[path] = _answers(path)
        state = profiles[path]
        entry = state.get("projects", {}).get(str(workspace), {})
        setup = state.get("hasCompletedOnboarding") is True
        trusted = isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True
        if setup and trusted:
            return None
        where = "the enclosing Git root" if workspace != directory else "the bot folder"
        why = "Claude setup is incomplete" if not setup else "Claude trust is missing"
        return f"{why}. Open claude as this bot's account at {where}, finish setup and review trust before retrying."
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        return "Cannot verify Claude setup and trust. Check this bot's account files and workspace before retrying."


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


if __name__ == "__main__":
    # rolling-restart.sh uses this as a stdlib-only reader, before its first restart.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    levels = [Path(line) for line in sys.stdin.read().splitlines() if line]
    profiles = {}
    for arg in sys.argv[1:]:
        folder = Path(arg)
        try:
            conf = (folder / "bot.conf").read_text()
        except (OSError, ValueError):
            print(f"{folder.name}: Cannot read bot.conf to check Claude setup. Check the bot's published settings.")
            sys.exit(1)
        if problem := restart_problem(folder, conf, profiles, levels=levels):
            print(f"{folder.name}: {problem}")
            sys.exit(1)
