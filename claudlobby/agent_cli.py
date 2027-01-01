"""Native CLI dialects. Selection never authorizes launch, trust or grants."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID
import json

import yaml

from .loader import _split_frontmatter

if TYPE_CHECKING:
    from pathlib import Path
    from .config import BotConfig
    from .paths import Paths


@dataclass(frozen=True)
class AgentCLI:
    """A provider translates resolved bot settings, never the fleet manifest."""

    instructions: str
    skills: str
    skill_prefix: str
    shell_tool: str
    instruction_limit: int | None = None
    claude_compat: bool = False
    project_settings: str | None = None
    project_rules: str | None = None

    @property
    def project_policy(self) -> tuple[str, ...]:
        return tuple(path for path in (self.project_settings, self.project_rules) if path)

    def private_hook_file(self, paths: Paths, bot_id: str) -> Path | None:
        """Only a separate managed hook file belongs here, never a native home."""
        return None

    def account_settings(self, bot, fleet, paths: Paths) -> Path:
        """Read-only input for settings comparison and the restore fence."""
        raise ValueError("no account settings for this CLI")

    def policy_files(self, paths: Paths, bot_id: str) -> dict[str, tuple[Path, ...]]:
        if not self.project_settings:
            raise ValueError("no native project settings for this CLI")
        directory = paths.bot_runtime(bot_id)
        settings = tuple(directory / path for path in self.project_policy)
        hook = self.private_hook_file(paths, bot_id)
        if hook is not None:
            settings += (hook,)
        return {"instructions": (directory / self.instructions,), "settings": settings}

    def preview_runtime(self, context, *, delay, skills, cascade):
        raise ValueError(f"bot {context.bot_id!r}: no native file renderer for this CLI")

    def skill_text(self, text: str, *, bot: BotConfig, skill: str, log) -> str:
        """Portable inline bundles carry discovery metadata and their resources."""
        fm, body, error = _split_frontmatter(text)
        if error:
            raise ValueError(f"skill {skill!r}: {error}")
        if fm.get("name") != skill:
            raise ValueError(f"skill {skill!r}: set name to the public skill directory name")
        description = fm.get("description")
        if not isinstance(description, str) or not description.strip() or not body.strip():
            raise ValueError(f"skill {skill!r}: provide a description and instructions")
        if fm.get("context", "inline") != "inline" or {"model_tier", "model", "background"} & fm.keys():
            raise ValueError(f"skill {skill!r}: {bot.agent_cli} model and fork routing is not available (#3312)")
        if skill == "fleet-ops":
            body = body.replace("`.claude/skills/fleet-ops/command-reference.md`",
                                f"`{self.skills}/fleet-ops/command-reference.md`")
            body = body.replace("its own Bash tool call", f"its own {self.shell_tool} tool call")
        header = yaml.safe_dump({"name": skill, "description": description}, sort_keys=False,
                                allow_unicode=True, width=4096)
        return f"---\n{header}---\n{body}"

    def session_startup(self, fleet, bot_id, *, root, cwd, homes, resume, binary=None):
        raise ValueError(f"bot {bot_id!r}: no private bot launcher for this CLI")

    def session_args(self, bot: BotConfig, *, resume: str | None = None) -> tuple[str, ...]:
        """Only model selection and continuation. The launcher owns policy and the executable."""
        raise ValueError(f"bot {bot.bot_id!r}: no session translation for {bot.agent_cli!r}")


def _session_id(value: str) -> str:
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("expected the original native session UUID")
    return value


class ClaudeCode(AgentCLI):
    def account_settings(self, bot, fleet, paths):
        from .composer import account_settings_path
        return account_settings_path(bot, fleet, paths)

    def skill_text(self, text, *, bot, skill, log):
        from .composer import skill_text_for_bot

        return skill_text_for_bot(text, bot, skill=skill, log=log)

    def session_args(self, bot, *, resume=None):
        args = ("--model", bot.model) if bot.model else ()
        if bot.effort:
            args += ("--effort", bot.effort)
        if resume is not None:
            args += ("--resume", _session_id(resume))
        return args


class Codex(AgentCLI):
    def account_settings(self, bot, fleet, paths):
        return self.private_hook_file(paths, bot.bot_id).with_name("config.toml")

    def private_hook_file(self, paths: Paths, bot_id: str) -> Path:
        return paths.fleet_state / "codex" / bot_id / "hooks.json"

    def preview_runtime(self, context, *, delay, skills, cascade):
        from .codex_config import render

        return render(context, delay=delay, skills=skills, cascade=cascade)

    def session_startup(self, fleet, bot_id, *, root, cwd, homes, resume, binary=None):
        from .codex_startup import prepare

        return prepare(self, fleet, bot_id, root=root, cwd=cwd, homes=homes, resume=resume, binary=binary)

    def session_args(self, bot, *, resume=None):
        from .known_values import is_known_model

        args = ()
        if bot.model is not None:
            if (not isinstance(bot.model, str) or not bot.model or bot.model.startswith("-")
                    or any(c.isspace() or not c.isprintable() for c in bot.model)
                    or is_known_model(bot.model) or bot.model.startswith("claude-")):
                raise ValueError(f"bot {bot.bot_id!r}: select a Codex model or omit model")
            args += ("--model", bot.model)
        if bot.effort is not None:
            if bot.effort not in ("low", "medium", "high", "xhigh"):
                raise ValueError(f"bot {bot.bot_id!r}: unsupported Codex effort")
            args += ("-c", "model_reasoning_effort=" + json.dumps(bot.effort))
        if resume is not None:
            args += ("resume", _session_id(resume))
        return args


# Registration and admission are separate. A renderer alone cannot run a bot.
CLAUDE = ClaudeCode("CLAUDE.md", ".claude/skills", "/", "Bash", claude_compat=True,
                    project_settings=".claude/settings.local.json")
_PROVIDERS = {
    "claude": CLAUDE,
    "codex": Codex("AGENTS.md", ".agents/skills", "$", "shell", instruction_limit=32 * 1024,
                   project_settings=".codex/config.toml",
                   project_rules=".codex/rules/claudlobby.rules"),
}


def for_cli(name: str) -> AgentCLI:
    try:
        return _PROVIDERS[name]
    except KeyError:
        raise ValueError(f"no CLI translation for {name!r}") from None


def for_bot(bot: BotConfig) -> AgentCLI:
    return for_cli(bot.agent_cli)
