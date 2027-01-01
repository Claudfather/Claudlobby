"""Claude command availability for explicit handoff, fresh resume and briefing."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import sys
import time


HANDOFF = "/claudna:session handoff --auto"


def _disabled(skill: str, sources: set[str], account: Path, bot: Path) -> bool:
    """A command names no marketplace. Every possible copy must be explicitly off."""
    try:
        enabled = json.loads((bot / ".claude/settings.local.json").read_bytes())["enabledPlugins"]
        prefix = skill + "@"
        matches = {name[len(prefix):]: value for name, value in enabled.items() if name.startswith(prefix)}
        if not sources.issubset(matches) or any(value is not False for value in matches.values()):
            return False
        profile = account / "settings.json"
        if profile.exists() and json.loads(profile.read_bytes()).get("env", {}).get("CLAUDE_CODE_PLUGIN_DIRS"):
            return False
        for base in (account / "skills", bot / ".claude/skills", account / "plugins/synced"):
            if any(base.glob("*/.claude-plugin/plugin.json")):
                return False
        return not any((account / "plugins/synced").glob("*/*/.claude-plugin/plugin.json"))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def status(command: str, account: Path, bot_dir: Path | None, *, flags="", plugin_dirs="") -> str:
    """Only suppress an empty command or a known absent or disabled provider."""
    if not command:
        return "no-command"
    first = command.partition(" ")[0]
    if first.startswith("/"):
        skill, colon, _ = first[1:].partition(":")
        if colon:
            base = account / "plugins"
            sources = {source.name for layout in ("cache", "marketplaces")
                       for source in (base / layout).glob("*")
                       if not source.name.startswith(".") and (source / skill).is_dir()}
            if (base / "cache" / skill).is_dir():
                sources.add("cache")
            if not sources:
                return f"provider-absent:{skill}"
            if (bot_dir and not plugin_dirs and "--plugin-" not in flags and "--setting" not in flags
                    and _disabled(skill, sources, account, bot_dir)):
                return f"plugin-off:{skill}"
            return "available"
        if bot_dir and (bot_dir / ".claude/skills" / skill).exists():
            return "available"
    return "unverifiable"


def handoff_epoch(path: Path) -> int | None:
    """The capture time survives a file touch. Legacy notes use their write time."""
    if not path.is_file():
        return None
    try:
        with path.open("rb") as stream:
            for line in stream:
                if line.startswith(b"last_updated:"):
                    stamp = line.partition(b":")[2].strip().decode("ascii")
                    instant = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    if instant.tzinfo is not None:
                        return int(instant.timestamp())
                    break
    except (OSError, ValueError, OverflowError):
        pass
    try:
        return int(path.stat().st_mtime)
    except OSError:
        return None


def fresh_handoff(path: Path, max_age: str, command: str, account: Path, bot_dir: Path, **options):
    """Use the same decision before stopping and when the new session starts."""
    limit = int(max_age) if max_age.isascii() and max_age.isdecimal() else 86400
    saved = handoff_epoch(path)
    if saved is None or saved < 0:
        return "none", None, limit, ""
    age = int(time.time()) - saved
    if age >= limit:
        return "too_old", age, limit, ""
    capability = status(command, account, bot_dir, **options)
    decision = "read" if capability in {"available", "unverifiable"} else "no_command"
    return decision, age, limit, capability


if __name__ == "__main__":
    account = Path(sys.argv[1])
    bot = Path(sys.argv[2]) if sys.argv[2] else None
    options = dict(flags=os.environ.get("CLAUDE_FLAGS", ""), plugin_dirs=os.environ.get("CLAUDE_CODE_PLUGIN_DIRS", ""))
    if len(sys.argv) == 5:
        verdict, age, limit, capability = fresh_handoff(
            Path(sys.argv[3]), sys.argv[4], sys.stdin.read(), account, bot, **options)
        print(verdict, limit, "-" if age is None else age, capability, sep="\t")
    else:
        print(status(sys.stdin.read(), account, bot, **options))
