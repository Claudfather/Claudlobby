"""fleet.yaml → typed config objects.

Loads and normalises the manifest. Applies fleet.defaults to each bot,
flattens lists, and resolves team membership.
"""

from __future__ import annotations
import dataclasses
import difflib
import locale
import logging
import os
import re
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import Any, Callable, TextIO

import yaml

from . import defaults as _defaults
from . import github_login
from .github_login import GH_VARIABLES, Login
from .known_values import (
    AUTO_COMPACT_WINDOW_MAX,
    AUTO_COMPACT_WINDOW_MIN,
    DEFAULT_SKILL_OVERRIDES,
    KNOWN_EFFORTS,
    KNOWN_AGENT_CLIS,
    PROJECT_KEYS,
    SHELL_IDENT_RE,
    SKILL_OVERRIDE_STATES,
    VALID_PERMISSION_MODES,
    closest_match,
)
from .host_directory import validate_host_label
from .loader import DoubledKey, doubled_below
from .path_audit import ExternalDecl, parse_external_decls
from .shown_text import NOT_A_NAME, has_hidden, plain_start, shown_error, shown_key, shown_shape, something_to_see

log = logging.getLogger(__name__)


# The env var the telegram channel plugin reads its token from. A token_env that
# names this same var is "self-referential" (the documented default in
# fleet.yaml.example): the compositor must not scaffold an empty stub for it — a
# defined-but-empty value is authoritative to the poller and poisons it (#749/#750).
TELEGRAM_PLUGIN_TOKEN_VAR = "TELEGRAM_BOT_TOKEN"


@dataclass
class TelegramConfig:
    handle: str | None = None
    token_env: str | None = None
    require_mention: bool = True
    chat_id: str | None = None

    @property
    def token_env_is_self_referential(self) -> bool:
        """True when token_env names the plugin's own read var (TELEGRAM_BOT_TOKEN).

        Such a token's home is the plugin's channel-dir .env fallback, not a
        compositor-scaffolded bot .env stub: the compositor skips scaffolding it and
        the validator skips its "not set" warning (that tier is not one validate
        inspects), so neither ever emits the poisoning empty export (#750).
        """
        return self.token_env == TELEGRAM_PLUGIN_TOKEN_VAR


@dataclass
class ScopeConfig:
    """Org / repos / data sources the bot operates on. Optional."""

    org: str | None = None
    repos: list[str] = field(default_factory=list)
    snowflake_targets: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)  # any extra fields land here


@dataclass
class ModelStrategyConfig:
    """When and how to escalate / compact / restart. Optional."""

    base: str | None = None  # default model
    escalate_to: str | None = None  # e.g. "opus" if base is "sonnet"
    escalate_when: str | None = None  # human-readable rule
    compact_when: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolPermissionsConfig:
    """Tool allow/deny lists → .claude/settings.local.json permissions.

    fleet.yaml key: `tool_permissions:`. Controls which Claude Code tools a
    bot may use. Deny rules generate permission deny patterns like
    "Write(**)", enforcing bot roles at the platform level rather than
    relying on CLAUDE.md prose alone.
    """

    deny: list[str] = field(default_factory=list)
    allow: list[str] = field(default_factory=list)


@dataclass
class SystemDefaultsConfig:
    """Controls which system defaults are injected.

    ``system_defaults: false`` in fleet.yaml sets ``enabled=False``,
    disabling all injection.  Per-category bools allow surgical opt-out.

    KNOWN BOUND: the keys below are a fixed set, not "one per entity type".
    Seven of the eleven library entity types still have no opt-out, and an
    unrecognised key is ignored; ``config validate`` names it (#1807), so a
    fleet can tell a working opt-out from a typo. Adding a key here is what
    gives a type an opt-out; the check is in the code that consumes the default.
    """

    enabled: bool = True
    hooks: bool = True
    timers: bool = True
    observability: bool = True
    guardrails: bool = True
    # Consumed in composer.py, not in the load_fleet merge below, because the
    # protocols default is availability-gated on a Paths fact this layer cannot
    # see. See defaults.AVAILABILITY_GATES.
    protocols: bool = True
    # Also consumed in composer.py (resolve_effective_skills): the skills
    # default is role-scoped, so it is resolved per bot there. One bot can
    # switch it off for itself with BotSystemDefaultsConfig below.
    skills: bool = True
    # Consumed in the load_fleet merge below, beside guardrails: the resources
    # default has no availability gate and no role, so every reader of
    # `bot.resources` sees it.
    resources: bool = True


@dataclass
class BotSystemDefaultsConfig:
    """One bot can omit default skills or request the packaged Claude hooks.

    Omitting hooks here preserves the team's policy. A bot cannot turn off
    inherited hooks or enable injection when system defaults are disabled.
    """

    skills: bool = True
    hooks: bool = False


@dataclass
class ObservabilityConfig:
    """Fleet observability settings — pulse interval and the watchdog thresholds.

    Composed into bot.conf as env vars so bot-vitals.sh and fleet-pulse.sh
    can read them at runtime.  Fields use None sentinel so _merge_observability
    can distinguish "not set" from "explicitly set to the default value".
    ``retired`` names the keys a manifest still sets that nothing reads any
    more (see _RETIRED_OBSERVABILITY_KEYS) — carried so `validate` can say so,
    never consumed by a door.
    """

    pulse_interval: int | None = None  # seconds between heartbeat pulses
    # seconds of no tool-call activity (while not idle) before a bot is flagged
    # activity_stuck — catches an animated-but-hung session that pane_stuck misses
    activity_stuck_threshold: int | None = None
    # seconds after a manager dispatch before an unanswered task is flagged
    # overdue_dispatch (manager-side watchdog)
    dispatch_deadline: int | None = None
    # enable the keepalive bridge-heal ladder for this bot. Routed
    # through structured observability config — not fleet-tier .env — because
    # keepalive loads bot.conf only; this is the one path that reaches its gate.
    bridge_heal: bool | None = None
    # heal bounce cap before the ladder escalates to a human (keepalive default 3)
    bridge_heal_max_attempts: int | None = None
    # enable the #1024 mirror watchdog: flag a worker that reported terminal and
    # was never re-dispatched. Structured config rather than fleet-tier .env for
    # the same reason as bridge_heal, one door over — the composed fleet-pulse
    # unit carries four fixed Environment= lines and sources no .env, so bot.conf
    # is the only path that reaches the check.
    unassigned_check: bool | None = None
    # seconds since the terminal report before the worker is flagged unassigned
    unassigned_threshold: int | None = None
    # seconds past which a strand stops being reported: a long-idle bot is a
    # known state, not an event, and re-paging it forever is how the alert
    # becomes wallpaper. The trade is real in both directions — past this age
    # the check also clears its debounce, so the signal stops being
    # distinguishable from "resolved" and a strand outliving the window goes
    # quiet. <= 0 disables the cap and keeps reporting forever.
    unassigned_max_age: int | None = None
    # keys a manifest still sets that have no reader (disclosed by the validator)
    retired: tuple[str, ...] = ()


# Field -> environment variable, for the fleet-pulse escalation knobs (#1120).
# ONE definition: the composer emits from it and freshbox's .env rung denies
# from it, so the emitter and the guard against misplacing them cannot drift
# into disagreeing about which keys are involved.
FLEET_PULSE_ENV_KEYS: dict[str, str] = {
    "escalation_threshold": "FLEET_PULSE_ESCALATION_THRESHOLD",
    "escalation_window": "FLEET_PULSE_ESCALATION_WINDOW",
    "escalation_chat_id": "FLEET_PULSE_ESCALATION_CHAT_ID",
    "escalation_state_dir": "FLEET_PULSE_ESCALATION_STATE_DIR",
    "renotify_after_s": "FLEET_PULSE_RENOTIFY_AFTER_S",
    "rearm_window_s": "FLEET_PULSE_REARM_WINDOW_S",
    "stopped_remind_days": "FLEET_PULSE_STOPPED_REMIND_DAYS",
}


# fleet_pulse.timeout_s, validated and clamped to this range (seconds).
FLEET_PULSE_TIMEOUT_RANGE = (30, 3600)


@dataclass
class FleetPulseConfig:
    """Fleet-pulse escalation knobs — the alert-volume controls (#1120).

    **Fleet-scoped, not per-bot**, and that is what decides the transport.
    ``claudlobby/_runtime_scripts/fleet-pulse.sh`` resolves these once at top level, outside its per-bot
    loop, so ``bot.conf`` — the tier ``bridge_heal`` and ``unassigned_check``
    use, per the note on :class:`ObservabilityConfig` — cannot carry them
    without electing an arbitrary bot's conf. That is precisely the
    directory-order fragility ``FLEET_PULSE_ESCALATION_CHAT_ID`` exists to
    avoid, so reusing that tier would cure the silence and inherit the bug.

    They ride the composed timer unit's ``Environment=`` instead — the same door
    that already carries ``TELEGRAM_GROUP_CHAT_ID`` into a fleet timer, for the
    same reason (a scheduler starts with almost no environment). Absent block ⇒
    ``None`` ⇒ nothing emitted and the script keeps its own defaults.
    """

    escalation_threshold: int | None = None
    escalation_window: int | None = None
    escalation_chat_id: str | None = None
    # The escalation chat's SENDER: the channel state dir of a bot that is a
    # member of that chat (#1771). An escalation chat is by design nobody's own
    # group chat, so no bot can be matched to it; without this partner the
    # runtime REFUSES the escalation and names this variable, rather than send
    # with whichever bot's token a scan finds. Absolute once composed — a unit's
    # Environment= does not expand $HOME, so `~` / `$HOME` are expanded here.
    escalation_state_dir: str | None = None
    renotify_after_s: int | None = None
    rearm_window_s: int | None = None
    # Days a bot stopped through `bot stop` waits for a reminder push (#2243).
    stopped_remind_days: int | None = None
    # The sweep's time cap in seconds (#2059). Read by claudlobby/fleet_pulse.py
    # from this config, not the unit's Environment=, so a hand-run
    # `claudlobby fleet pulse` gets it too; unset, the cap scales with load.
    timeout_s: int | None = None

    def env(self) -> dict[str, str]:
        """The subset actually set, as ``VAR: value``. Unset stays unset so the
        script's own default remains the single definition of each default."""
        out: dict[str, str] = {}
        for field_name, var in FLEET_PULSE_ENV_KEYS.items():
            value = getattr(self, field_name)
            if value is not None and str(value) != "":
                out[var] = str(value)
        return out


@dataclass
class SweepConfig:
    """Fleet rolling code-audit sweep — opt-in via the fleet.yaml `sweep:` block.

    A fleet-level scheduled job like fleet-pulse or creds-check: the no-LLM selector
    claudlobby/_runtime_scripts/code-audit-sweep.sh picks the stalest repo by GitHub `auto-audit` issue
    timestamps and dispatches the audit into the owner bot's session.  Presence
    of the block is opt-in; absence ⇒ FleetConfig.sweep is None ⇒ nothing
    emitted (no env, no timer).
    """

    enabled: bool = False
    owner_bot: str | None = None
    repos: list[str] = field(default_factory=list)
    label: str = "auto-audit"
    schedule: str = "*-*-* 03:00:00"  # systemd OnCalendar; nightly 03:00
    audit_types: list[str] = field(default_factory=lambda: ["tech-debt"])


@dataclass
class BriefingConfig:
    """Bot-level ``briefing:`` feature stanza (#627).

    Presence equips the bot: the composer links the ``briefing`` skill those
    timers fire (``resolve_effective_skills``), expands each slot into a
    per-(bot,slot) OnCalendar timer (``<prefix>.briefing-<bot>-<slot>``) and
    emits ``BRIEFING_*`` into the bot's bot.conf. Slot names are free identifiers (a bot may run a
    custom ``analytics`` slot) but MUST be shell identifiers (known_values
    SHELL_IDENT_RE) — they become the ``BRIEFING_SECTIONS_<SLOT>`` env-var suffix
    — and each value is a systemd OnCalendar expression, never 5-field cron.
    """

    slots: dict[str, str] = field(default_factory=dict)  # slot -> OnCalendar
    sections: dict[str, list[str]] = field(default_factory=dict)  # slot -> sections
    sources: list[str] = field(default_factory=list)


@dataclass
class ProjectValidationConfig:
    """Per-project closure bar — what "done" requires (projects.yaml).

    Tier semantics: documentation/projects-yaml-schema.md (VALID_TIERS in
    known_values.py).
    """

    tier: str = "review"
    preview: dict[str, Any] = field(default_factory=dict)  # e.g. {source, require_ack}
    notes: str | None = None
    # Unrecognized validation-block keys — same .raw treatment as the top
    # level, so a tier typo ('teir') warns instead of silently defaulting.
    raw: dict[str, Any] = field(default_factory=dict)


_PROJECT_VALIDATION_KEYS = {"tier", "preview", "notes"}

#: A git project's name: the folder of each bot's copy (`projects/<name>`) and
#: its registry key, so it also satisfies the project-key slug.
PROJECT_NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,39}")
#: A local origin is written into bot.conf and cloned by start-bot.sh, so it
#: holds only characters no shell or space-separated list reads specially.
_PROJECT_PATH_RE = re.compile(r"/[A-Za-z0-9._/@+-]+")
GITHUB_REPO_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/(?!\.\.?$)[A-Za-z0-9_.-]{1,100}")
#: Account folders no project, or folder a person approves, may sit in or hold.
PROTECTED_HOME_NAMES = (".claude", ".ssh", ".config", ".local", "Library", ".codex", ".agents", ".aws", ".gnupg")
#: How work reaches a project's main branch. `ask`: after review, the lead asks
#: the owner and merges only an approved request (`claudlobby project merge`).
PROJECT_MERGE_SETTINGS = ("ask",)


@dataclass(frozen=True)
class GitProject:
    """One git project a bot keeps a copy of (`projects` in fleet.yaml).

    Exactly one origin: `local`, the absolute path of a shared bare repository
    on this computer, or `github`, OWNER/NAME. Each bot's own clone lives at
    `projects/<name>` in its folder; nothing else is shared.
    """

    name: str
    local: str | None = None
    github: str | None = None
    merge: str = "ask"

    @property
    def clone_url(self) -> str:
        return self.local if self.local is not None else f"https://github.com/{self.github}.git"

    @property
    def origin(self) -> dict[str, str]:
        return {"local": self.local} if self.local is not None else {"github": self.github}


def protected_home_places(home: Path) -> list[Path]:
    """The resolved account folders `PROTECTED_HOME_NAMES` names, and `CLAUDE_CONFIG_DIR`."""
    protected = [(home / name).resolve() for name in PROTECTED_HOME_NAMES]
    if configured := os.environ.get("CLAUDE_CONFIG_DIR"):
        protected.append(Path(configured).expanduser().resolve())
    return protected


def _local_origin(value: Any, where: str, home: Path, protected: list[Path]) -> str:
    """A real path inside the account's resolved *home*, outside its *protected* folders.

    Resolved first, as a mount's target is: `~` is the resolved home, and no
    link below it may lead the origin anywhere else.
    """
    text = value if isinstance(value, str) else ""
    path = os.path.normpath(str(home) + text[1:] if text == "~" or text.startswith("~/") else text)
    real = Path(path).resolve()
    if (not _PROJECT_PATH_RE.fullmatch(path) or Path(path) != real or not real.is_relative_to(home)
            or real == home or any(real.is_relative_to(p) or p.is_relative_to(real) for p in protected)):
        raise ValueError(f"{where}: a local project origin must be an absolute path inside the account's "
                         "home with no links, outside its protected folders, using letters, digits and "
                         "._/@+- only")
    return path


def _parse_projects(raw: Any, where: str) -> tuple[GitProject, ...]:
    """`projects: [{name, origin: {local: PATH} | {github: OWNER/NAME}, merge: ask}]`."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"{where}: projects must be a list of {{name, origin, merge}} mappings")
    projects: list[GitProject] = []
    home = Path.home().resolve()
    protected = protected_home_places(home) if raw else []
    for entry in raw:
        if not isinstance(entry, dict) or not {"name", "origin"} <= set(entry) <= {"name", "origin", "merge"}:
            raise ValueError(f"{where}: each project has exactly name, origin and optionally merge")
        name, origin, merge = entry["name"], entry["origin"], entry.get("merge", "ask")
        if not isinstance(name, str) or not PROJECT_NAME_RE.fullmatch(name):
            raise ValueError(f"{where}: project name must match [a-z][a-z0-9-]{{0,39}}")
        if any(project.name == name for project in projects):
            raise ValueError(f"{where}: project '{name}' is declared twice")
        if merge not in PROJECT_MERGE_SETTINGS:
            raise ValueError(f"{where}: project '{name}' merge must be one of {', '.join(PROJECT_MERGE_SETTINGS)}")
        if not isinstance(origin, dict) or len(origin) != 1 or not set(origin) <= {"local", "github"}:
            raise ValueError(f"{where}: project '{name}' origin is exactly one of local: PATH or github: OWNER/NAME")
        if "local" in origin:
            projects.append(GitProject(name, local=_local_origin(origin["local"], f"{where}: project '{name}'", home, protected),
                                       merge=merge))
        elif isinstance(origin["github"], str) and GITHUB_REPO_RE.fullmatch(origin["github"]):
            projects.append(GitProject(name, github=origin["github"], merge=merge))
        else:
            raise ValueError(f"{where}: project '{name}' github origin must be OWNER/NAME")
    return tuple(projects)


@dataclass
class ProjectConfig:
    """One entry in projects.yaml — the third config tier; see
    documentation/projects-yaml-schema.md. `repos` is the join key mapping
    work to this project's validation tier."""

    key: str  # dict key — slug, same charset as bot ids
    title: str
    repos: list[str] = field(default_factory=list)
    mission_file: str | None = None  # overlay-relative pointer to a PROJECT_MISSION.md
    validation: ProjectValidationConfig = field(default_factory=ProjectValidationConfig)
    # Unrecognized top-level keys, preserved verbatim so the validator can
    # warn on them (metrics: lives here — reserved for the metrics plan).
    raw: dict[str, Any] = field(default_factory=dict)
    # The local folder of a project derived from a bot's `project` mount
    # (derive_projects). Never read from projects.yaml. Such a project has no
    # repos: the folder, not a repo, is what work in it touches.
    directory: str | None = None
    # The git project a bot's `projects` entry declares (derive_projects).
    # Never read from projects.yaml.
    git: GitProject | None = None
    # True for an entry loaded from projects.yaml (even one a git project is
    # attached to); False for every derived or kept one.
    declared: bool = False

    @property
    def env_slug(self) -> str:
        """The PROJECT_TIER_<SLUG>/PROJECT_REPOS_<SLUG> env-name fragment.

        The one Python home for the kebab->ENV transform; later phases add
        the bash twin in lib-common (first consumer: fleet-pulse gate_pending).
        """
        return self.key.upper().replace("-", "_")


def _shaped(label: str, value: Any, want: type, example: str) -> Any:
    """Generic YAML shape guard: None -> the type's empty default; wrong
    type -> ValueError naming the field and the expected shape. One
    mechanism for the whole family (a bool where a mapping goes, a list
    where a string goes, …) instead of per-repro patches."""
    if value is None:
        return want()
    if want is str:
        # exact-type: YAML scalars like 123/true are NOT silently stringified
        if not isinstance(value, str):
            raise ValueError(
                f"{label} must be a string (e.g. {example}), got {type(value).__name__}"
            )
        return value
    if not isinstance(value, want):
        shape = "a mapping" if want is dict else "a list"
        raise ValueError(
            f"{label} must be {shape} (e.g. {example}), got {type(value).__name__}"
        )
    return value


def _coerce_project(key: Any, d: Any) -> ProjectConfig:
    key = _shaped("project key", key, str, "acme-shop")
    d = _shaped(f"project '{key}'", d, dict, "a mapping of fields")
    v = _shaped(
        f"project '{key}': validation",
        d.get("validation"),
        dict,
        "validation: {tier: review}",
    )
    repos_raw = _shaped(
        f"project '{key}': repos", d.get("repos"), list, "repos: [org/repo]"
    )
    repos = [
        _shaped(f"project '{key}': repos entry", r, str, "org/repo") for r in repos_raw
    ]
    validation = ProjectValidationConfig(
        tier=_shaped(
            f"project '{key}': validation.tier", v.get("tier"), str, "tier: review"
        )
        or "review",
        preview=_shaped(
            f"project '{key}': validation.preview",
            v.get("preview"),
            dict,
            "preview: {source: vercel}",
        ),
        notes=_shaped(
            f"project '{key}': validation.notes",
            v.get("notes"),
            str,
            "notes: why this bar",
        )
        or None,
        raw={k: val for k, val in v.items() if k not in _PROJECT_VALIDATION_KEYS},
    )
    return ProjectConfig(
        key=key,
        title=_shaped(
            f"project '{key}': title", d.get("title"), str, "title: Acme Shop"
        )
        or key,
        repos=repos,
        mission_file=_shaped(
            f"project '{key}': mission_file",
            d.get("mission_file"),
            str,
            "missions/acme.md",
        )
        or None,
        validation=validation,
        raw={k: val for k, val in d.items() if k not in PROJECT_KEYS},
        declared=True,
    )


# A derived project key must satisfy every slug gate the estate already
# ships, or the derivation hands out a key the doors refuse: the validator's
# _PROJECT_KEY_RE, checkin_contract.SLUG_RE and dispatch-task.sh's
# --project check are three independent copies of ^[a-z][a-z0-9-]*$.
_DERIVED_SLUG_PREFIX = "p-"


def _slugify_repo_part(text: str) -> str:
    """Lowercase kebab slug that always satisfies ^[a-z][a-z0-9-]*$.

    The leading-letter rule is not cosmetic: a repo named `30-day-abs` slugs
    to `30-day-abs`, which the validator rejects as a project key and which
    both `dispatch-task.sh --project` and the check-in contract refuse — so a
    derivation that emitted it would produce a table whose rows cannot be
    dispatched. Such a slug is prefixed rather than dropped: losing a declared
    repo silently is the worse failure of the two.
    """
    slug = re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")
    if not slug:
        return ""
    if not slug[0].isalpha():
        slug = f"{_DERIVED_SLUG_PREFIX}{slug}"
    return slug


def _qualified_repo(repo: str, org: str | None) -> str:
    """`org/repo` for a bare scope entry; the entry verbatim once it has a `/`.

    scope.repos and projects.yaml `repos:` are the SAME join key read by the
    same doors, and they are written in two different shapes: every fleet on
    the reviewed host spells scope as bare names beside a separate `org:`,
    while every declared projects.yaml spells its repos `org/repo`. The
    derivation has to bridge that, because the check-in reads the composed
    Repos column straight into `gh issue list --repo <owner/name>` — a bare
    name there is not a repo, and it trips the validator's own org/repo
    format warning on every derived row. A bot with repos and no org keeps
    the bare value: inventing an owner is the one thing worse than warning.
    """
    if "/" in repo or not org:
        return repo
    return f"{org}/{repo}"


def scope_repos(bot) -> set[str]:
    """The repositories a bot's `scope` names, written the way a bot is joined
    to a project: `org/repo` (`_qualified_repo`), lower-cased, since GitHub
    names compare without case. `brief` and the credential walk join on it."""
    scope = getattr(bot, "scope", None)
    return {_qualified_repo(repo, scope.org).lower() for repo in scope.repos} if scope else set()


def shares_repo(bot, project) -> bool:
    """Whether a bot's `scope.repos` name one of a project's repositories."""
    return bool(scope_repos(bot) & {repo.lower() for repo in project.repos})


def _declared_git_projects(bots: dict[str, "BotConfig"]) -> dict[str, GitProject]:
    """The git projects the bots' fleet.yaml `projects` lists declare, by name."""
    git: dict[str, GitProject] = {}
    for bot in bots.values():
        for project in bot.projects:
            if git.setdefault(project.name, project) != project:
                raise ValueError(f"project '{project.name}' is declared with two different origins or merge settings")
    return git


def _git_project_configs(git: dict[str, GitProject]) -> dict[str, ProjectConfig]:
    return {
        name: ProjectConfig(
            key=name, title=name, repos=[project.github] if project.github else [],
            git=project, validation=ProjectValidationConfig(tier="review"),
        )
        for name, project in git.items()
    }


def keep_git_projects(declared: dict[str, ProjectConfig], bots: dict[str, "BotConfig"]) -> dict[str, ProjectConfig]:
    """A declared projects.yaml plus the git projects fleet.yaml `projects` names.

    projects.yaml cannot write a git project, and the bots clone these from
    `bot.projects` regardless, so dropping them left the lead's registry blind
    to work the bots were doing. Only these are kept: `scope.repos` and
    `mounts.project` stay replaced, the legacy sources a declared file overrides.
    A projects.yaml entry ADDS its bar to the team project of the same key: it
    keeps its title, tier, mission and extra fields, and the git project is
    attached to it. A git project whose GitHub repository a declared entry
    already lists is not kept under another key: the declared entry is the
    operator's word for that repository.
    """
    git = _declared_git_projects(bots)
    listed = {repo for entry in declared.values() for repo in entry.repos}
    merged = dict(declared)
    kept: dict[str, ProjectConfig] = {}
    for key, config in _git_project_configs(git).items():
        project = git[key]
        if key in declared:
            repos = list(declared[key].repos)
            if project.github and project.github not in repos:
                repos.append(project.github)
            merged[key] = dataclasses.replace(declared[key], git=project, repos=repos)
        elif not (project.github and project.github in listed):
            kept[key] = config
    return {**merged, **dict(sorted(kept.items()))}


def derive_projects(bots: dict[str, "BotConfig"]) -> dict[str, ProjectConfig]:
    """One project per repo any bot declares in `scope.repos`, one per folder
    any bot mounts as `project`, and one per git project any bot declares in
    `projects`, all at tier `review`.

    The fallback when a fleet ships no projects.yaml. A declared projects.yaml
    REPLACES the repo and folder derivation wholesale — never a merge: a
    half-declared registry is a closure bar nobody can read from the manifest.
    The git projects are the one exception (keep_git_projects).

    `review` is the tier because it is the only default that requires a second
    pair of eyes without requiring the operator (known_values.VALID_TIERS).
    """
    # A `projects` entry keeps its own name: it is the folder of every bot's
    # copy. Derived repo and folder keys yield to it, and a repo it already
    # covers derives nothing more.
    git = _declared_git_projects(bots)
    covered = {project.github for project in git.values() if project.github}

    # repo (qualified) -> the short slug it wants, then collide-aware naming.
    wanted: dict[str, str] = {}
    for bot in bots.values():
        org = bot.scope.org if bot.scope else None
        for raw in (bot.scope.repos if bot.scope else []):
            repo = _qualified_repo(raw, org)
            if repo not in covered:
                wanted.setdefault(repo, _slugify_repo_part(repo.split("/")[-1]))

    # Two orgs holding one repo NAME collide on the short slug. Qualify EVERY
    # member of a colliding group, not just the later one: an asymmetric pair
    # ('acme-fleet' and 'other-acme-fleet') reads as if the first owns
    # the plain name, which is exactly the ambiguity the qualification exists
    # to remove.
    by_short: dict[str, list[str]] = {}
    for repo, slug in wanted.items():
        by_short.setdefault(slug, []).append(repo)

    # EVERY repo gets exactly one key. The candidates run most-readable first
    # and end in a numeric tie-break, because the qualified form of one repo
    # can be the literal name of another (`acme/storefront` qualifies to
    # `acme-storefront`, which is also the short slug of `acme/acme-storefront`)
    # — and a dict write on a colliding key drops a declared repo with nothing
    # said. An ugly key is visible; a missing row is a silent hole in the
    # closure ladder, which is the failure this whole function exists to avoid.
    claims: dict[str, str] = {}
    for repo in sorted(wanted):
        short = wanted[repo]
        qualified = _slugify_repo_part(repo)
        contested = len(by_short.get(short, ())) > 1
        candidates = [] if (contested or not short) else [short]
        if qualified and qualified not in candidates:
            candidates.append(qualified)
        key = next((c for c in candidates if c not in claims and c not in git), None)
        if key is None:
            base = qualified or short or _DERIVED_SLUG_PREFIX.rstrip("-")
            n = 2
            while f"{base}-{n}" in claims or f"{base}-{n}" in git:
                n += 1
            key = f"{base}-{n}"
        claims[key] = repo

    projects = {
        slug: ProjectConfig(
            key=slug,
            title=repo,
            repos=[repo],
            validation=ProjectValidationConfig(tier="review"),
        )
        for slug, repo in claims.items()
    }
    projects.update(_git_project_configs(git))

    # A bot's `project` mount is the folder a person approved for local work
    # (the local-project team template writes it for every bot). Without a
    # project for it, the lead has nothing declared to admit work against, and
    # someone using only the website cannot write projects.yaml. Repo keys are
    # claimed first, so a fleet that mounts no `project` keeps exactly the
    # keys it had; a folder whose name is taken gets the next free number.
    folders = {
        folder
        for bot in bots.values()
        if (folder := project_mount_folder(bot.mounts.get("project"))) is not None
    }
    for folder in sorted(folders):
        base = _slugify_repo_part(os.path.basename(folder)) or "project"
        key, n = base, 2
        while key in projects:
            key, n = f"{base}-{n}", n + 1
        projects[key] = ProjectConfig(
            key=key,
            # The title renders into the lead's Projects table, which refuses
            # a newline or a pipe; such a folder is named by its key instead.
            title=key if "\n" in folder or "|" in folder else folder,
            directory=folder,
            validation=ProjectValidationConfig(tier="review"),
        )
    return dict(sorted(projects.items()))


def project_mount_folder(target: Any) -> str | None:
    """A bot's `project` mount as its derived project names the folder.

    `~` is expanded as the composer expands a mount target, then the path is
    normalised, so two spellings of one folder are one project.
    """
    if not isinstance(target, str) or not target.strip():
        return None
    return os.path.normpath(os.path.expanduser(target))


def derived_project_sources(projects: dict[str, ProjectConfig]) -> list[str]:
    """The bot fields a derived registry came from, as its composed labels name them.

    A registry derived from repos alone keeps the `scope.repos` label it has
    always had, so an unchanged fleet composes unchanged text. An empty
    registry also answers `scope.repos`; no label is composed for it.
    """
    folders = any(p.directory is not None for p in projects.values())
    git = any(p.git is not None for p in projects.values())
    repos = any(p.directory is None and p.git is None for p in projects.values())
    return ((["scope.repos"] if repos or not (folders or git) else [])
            + (["mounts.project"] if folders else []) + (["projects"] if git else []))


def declared_project_source(projects: dict[str, ProjectConfig]) -> str:
    """The label of a declared registry: `projects.yaml`, plus the team's
    projects list when some entries are git projects kept from fleet.yaml."""
    kept = any(not p.declared and p.git is not None for p in projects.values())
    return "projects.yaml and the team's projects list" if kept else "projects.yaml"


def _doubled_line(doubled: DoubledKey, file: str) -> str:
    """The sentence for a key that stands more than once in one table of ``file``. Never a value."""
    where = ".".join(map(shown_key, doubled.above))
    key = "<<" if doubled.merges else shown_key(doubled.key)
    lines = [str(line) for line in dict.fromkeys(doubled.lines)]
    said = (f"{where}: " if where else "") + (key if key == NOT_A_NAME else f"'{key}'")
    said += " stands " + ("twice" if len(doubled.lines) == 2 else f"{len(doubled.lines)} times")
    said += f", in line{'s' if lines[1:] else ''} " + " and ".join(filter(None, (", ".join(lines[:-1]), lines[-1])))
    if doubled.merges:
        return (f"{said} of {file}, but a table may have it once. Put the shared blocks into one list, from the last "
                "'<<' to the first: '<<: [*second, *first]'")
    return f"{said} of {file}: only the last one counts"


def _read_document(source: Any, file: str, doubled: list[tuple[bool, str]]) -> Any:
    """What ``yaml.safe_load`` gives for ``source``. For each key that stands more than once in one table it puts
    into ``doubled`` whether that is `<<`, and the sentence: once the document is built, the first one is gone."""
    loader = yaml.SafeLoader(source)
    try:
        top = loader.get_single_node()
        if top is None:
            return None
        doubled += [(found.merges, _doubled_line(found, file)) for found in doubled_below(top)]
        return loader.construct_document(top)
    finally:
        loader.dispose()


def load_projects(projects_yaml: Path, doubled: list[tuple[bool, str]] | None = None) -> dict[str, ProjectConfig]:
    """Parse projects.yaml (sits beside fleet.yaml). Absent file => {}. ``doubled`` as in ``_read_document``."""
    if not projects_yaml.is_file():
        return {}
    with projects_yaml.open() as f:
        doc = _read_document(f, projects_yaml.name, [] if doubled is None else doubled)
    return _project_document(projects_yaml, doc)


def _project_document(projects_yaml: Path, doc) -> dict[str, ProjectConfig]:
    if doc is None:
        return {}  # an all-comments file is still an optional file
    if not isinstance(doc, dict) or "projects" not in doc:
        raise ValueError(f"{projects_yaml}: top-level key 'projects' missing")
    projects = doc.get("projects") or {}
    if not isinstance(projects, dict):
        raise ValueError(
            f"{projects_yaml}: 'projects' must be a mapping of "
            f"<project-key>: <fields>, got {type(projects).__name__}"
        )
    return {key: _coerce_project(key, pdef) for key, pdef in projects.items()}


@dataclass
class SandboxConfig:
    """Sandbox network/filesystem settings → .claude/settings.local.json.

    Controls the Claude Code sandbox layer (separate from --dangerously-skip-permissions
    which controls tool-call permission prompts).
    """

    enabled: bool | None = None  # None = inherit from global settings
    network_allowed_domains: list[str] = field(default_factory=list)
    filesystem_allow_write: list[str] = field(default_factory=list)
    auto_allow_bash: bool | None = None  # None = inherit from fleet default


@dataclass
class ConnectorEntry:
    """One connector of a bot, from ``connectors:`` in fleet.yaml.

      - ``posthog``: its server and its guide, whichever of the two it has
      - ``gws: {instances: [personal, work]}``: a server for each instance, and the guide
      - ``notion: {server: false}``: the guide alone
      - ``github: {login: app, owners: {OneOrg: computer}}``: the login for ``gh`` and ``git``, without a server
      - ``github: {login: computer, guide: false}``: the login alone
    """

    name: str
    instances: list[str] = field(default_factory=lambda: ["default"])
    server: bool = True
    #: Of ``github`` alone, as are ``owners`` and a ``guide`` that is left out.
    login: Login | None = None
    owners: dict[str, Login] = field(default_factory=dict)
    guide: bool = True

    def instance_prefix(self, instance: str) -> str:
        """Env var prefix for an instance. E.g., gws/personal → GWS_PERSONAL_."""
        if instance == "default":
            return f"{self.name.upper().replace('-', '_')}_"
        return f"{self.name.upper().replace('-', '_')}_{instance.upper().replace('-', '_')}_"

    def output_name(self, instance: str) -> str:
        """Server name for an instance — the composed .mcp.json server key and the
        ``mcp__<name>__*`` grant prefix both derive from this one convention, so they
        stay in lockstep. E.g., gws/personal → ``gws-personal``; default → ``gws``."""
        return self.name if instance == "default" else f"{self.name}-{instance}"


@dataclass
class ToolEntry:
    """Parsed tools entry from fleet.yaml (library tools category ref).

    Supports two forms:
      - `"audit-tracker"` → name="audit-tracker", params={}
      - `{"portfolio-snapshot": {"params": {...}}}` → per-bot param overrides
    """

    name: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class AutonomousRunnerPicker:
    """Picker config for autonomous-runner. Selects work items per cadence tick."""

    type: str = "github_issues"
    label: str | None = None
    state: str = "open"
    score_by: str = "recency"


@dataclass
class AutonomousRunnerBypass:
    """Pre-flight risk-based bypass. See design spec §6.1.1."""

    risk_classifier: str = "structural_vs_mechanical"
    block_on: list[str] = field(default_factory=lambda: ["structural"])
    on_bypass: str = "comment_and_label"


@dataclass
class AutonomousRunnerConfig:
    """Configuration for the library/skills/autonomous-runner wrapper skill."""

    skill: str
    cadence: str
    target_repo: str
    args: str = ""
    picker: AutonomousRunnerPicker | None = None
    bypass: AutonomousRunnerBypass | None = None
    pre_hooks: list[str] = field(default_factory=list)
    post_hooks: list[str] = field(default_factory=list)
    on_outcome: dict[str, str] = field(default_factory=dict)


@dataclass
class GithubAppConfig:
    """Per-bot GitHub App git-auth routing (App-auth P3 #1273).

    The credential VALUES ride the ``GITHUB_APP_*`` env contract the
    ``github-app`` MCP fragment declares (fleet tier); this field only decides
    whether and how the composed per-bot gitconfig routes git auth through the
    App helper. ``slug`` + ``bot_user_id`` together arm the composed commit
    identity (F-identity variant a: the bot's name +
    ``<id>+<slug>[bot]@users.noreply.github.com``); omitting either keeps the
    operator identity flowing through the include (variant b) — one field
    pair, no code fork. ``slug`` alone names the App whose issues the intake
    takes as the team's. ``orgs`` scopes the App helper (and the ssh→https
    rewrite, and whether the gh fallback is kept) to those orgs; empty means
    host-generic github.com.
    """

    slug: str | None = None
    bot_user_id: int | None = None
    orgs: list[str] = field(default_factory=list)

    @property
    def host_generic(self) -> bool:
        """No org scoping: the App serves all of github.com. The composer keys
        the gh-fallback SUPPRESSION on this, and freshbox mirrors the same
        emission decision — one predicate so the audit and the artifact cannot
        drift apart."""
        return not self.orgs

    @property
    def composes_identity(self) -> bool:
        """Both identity fields set -> the composed [user] block arms
        (F-identity variant a). The freshbox D7 split and the validator's
        include-reliance warn both key on the same condition."""
        return bool(self.slug and self.bot_user_id)


# name -> operator-facing description, the ONE mapping every Python surface
# spells the App env trio from (composer registry, validator warns, freshbox
# key audit) — the same emitter-cannot-disagree-with-guard rule
# FLEET_PULSE_ENV_KEYS states. library/connectors/github-app/connector.yaml
# stays the contract-declaration surface; this is the code-side mirror.
GITHUB_APP_ENV_VARS: dict[str, str] = {
    "GITHUB_APP_ID": "GitHub App ID (numeric; git-auth routing)",
    "GITHUB_APP_INSTALLATION_ID": "GitHub App installation ID (git-auth routing)",
    "GITHUB_APP_PRIVATE_KEY_PATH": "Path to the App private-key .pem (0600; git-auth routing)",
}


@dataclass(frozen=True)
class IsolationConfig:
    """``isolation:`` at ``defaults:`` and ``bots.<bot>:`` (#1665 Layer 0b).

    ``shared_config`` arms the Layer 0b deny rules for the bot (opt-in; see
    ``isolation.py`` for what they name and what they cannot stop). ``exempt``
    names what the bot may still READ (``isolation.EXEMPTIONS``)."""

    shared_config: bool = False
    exempt: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ClaudnaConfig:
    """clauDNA session knobs; None composes the bot default, which is off for all
    three: summaries and harvest spend model calls, and the capture prompt
    refuses every other compaction until a capture nobody runs (#941)."""

    session_summary: bool | None = None
    harvest: bool | None = None
    precompact_reflect: bool | None = None


# The autocompact window a bot composes when neither its entry nor the fleet's
# defaults set one, in tokens: a bound on how far one conversation grows before
# Claude Code compacts it, the same on any host (#1053). "auto" leaves the
# window to Claude Code.
DEFAULT_AUTO_COMPACT_WINDOW = 700_000


@dataclass
class BotConfig:
    bot_id: str  # dict key — immutable system slug
    name: str  # what it signs and is addressed as: letters, digits, - and _ (defaults to bot_id)
    expertise: list[str]  # list of library/expertise/<name>.md
    role: str | None = None  # what it does: signs its GitHub posts, and its instructions may name it; its fleet sets "manager" or "worker" when unset
    voice: str | None = None
    mission: str | None = None  # one-paragraph charter
    reports_to: str | None = None  # bot_id this bot reports to
    manages: list[str] | None = None  # bot_ids this bot manages
    scope: ScopeConfig | None = None
    display_name: str | None = None  # the name a person gave it, any script; shown, and told to the bots
    # Which offered bot a person chose it as, so that a screen keeps its face. Never a source of a rule, a
    # permission or a job: those are in the team file itself.
    made_from: str | None = None
    # org -> env var NAME; see _parse_git_credentials
    git_credentials: dict[str, str] = field(default_factory=dict)
    # GitHub App git-auth routing (App-auth P3 #1273, fork F8: a dedicated
    # field, never a git_credentials value form — that parser hard-rejects
    # non-identifier values by design). None = App mode off for this bot.
    github_app: GithubAppConfig | None = None
    # env var NAME -> credential source identifier. The per-scope override the
    # tier ruling requires (#1214 F6c): a contract declares where a value comes
    # from BY DEFAULT, and a fleet or a single bot may say otherwise for itself
    # — "(a) should work if configured at bot, fleet, or host level".
    # Fleet-then-bot merged, bot winning, exactly as git_credentials is.
    # SCHEMA ONLY in this phase: nothing resolves these yet (F1(a) ships `cli`
    # and the start-bot.sh resolver is a later phase). Declaring one today
    # records intent and shows up in the register; it does not fetch anything.
    credential_sources: dict[str, str] = field(default_factory=dict)
    # Equipment names (MCP + integration) this bot declares ITSELF, as opposed
    # to inheriting from `fleet.defaults`. The merge that builds `connectors`
    # is flat, so it destroys this — and it
    # is exactly what decides which `.env` a var's stub belongs in (#1214 F3a:
    # "tier follows the equipment"). A GitHub App given to ONE bot is that
    # bot's equipment; its var stub belongs in that bot's .env, not the fleet's.
    bot_attached_equipment: frozenset[str] = field(default_factory=frozenset)
    model_strategy: ModelStrategyConfig | None = None
    account: str = "default"
    model: str | None = None
    effort: str | None = None
    # claude | codex — #2145; see known_values.KNOWN_AGENT_CLIS. The same name in
    # bot.conf (CLAUDLOBBY_AGENT_CLI), the bot keyframe and the session join key.
    agent_cli: str = "claude"
    # Bot-level keys that have no reader (config._RETIRED_BOT_KEYS) and their
    # values — carried so `validate` can say so, never consumed by a door.
    retired_keys: dict[str, Any] = field(default_factory=dict)
    # Claude Code CLI flags — composed into CLAUDE_FLAGS in bot.conf.
    # --remote-control. Unset (None) takes the role default when FleetConfig is
    # built: on for a Claude fleet manager only.
    remote_control: bool | None = None
    # False writes Claude Code's `disableClaudeAiConnectors: true` into the bot's
    # settings: the connections of the claude.ai account it runs on are not loaded.
    # Unset or True writes nothing, since a false there cannot turn them back on.
    account_connectors: bool | None = None
    # Conservative default: with neither field set the composer emits
    # `--permission-mode acceptEdits` (see compose_bot_conf). dangerously_skip is
    # an explicit opt-in.
    dangerously_skip_permissions: bool = False  # --dangerously-skip-permissions
    permission_mode: str | None = None  # --permission-mode (wins over the skip flag)
    # First-run consent skip-flags → settings.local.json. Distinct from the
    # --dangerously-skip-permissions CLI flag above: these suppress the interactive
    # first-run permission prompts a headless bot would otherwise hang on. Default
    # True = skip the prompts.
    # settings.local.json skipAutoPermissionPrompt
    skip_auto_permission_prompt: bool = True
    # settings.local.json skipDangerousModePermissionPrompt
    skip_dangerous_mode_permission_prompt: bool = True
    channels: list[str] = field(
        default_factory=lambda: ["plugin:telegram@claude-plugins-official"]
    )  # --channels <name>
    prompt_suggestions: bool = False  # CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION
    # Headless config defaults (fleet.yaml-overridable per bot) — trim Claude Code
    # affordances a supervised, non-interactive bot never uses.
    # CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC (bot.conf env)
    disable_nonessential_traffic: bool = True
    spinner_tips_enabled: bool = False  # settings.local.json spinnerTipsEnabled
    # settings.local.json preferredNotifChannel
    preferred_notif_channel: str = "notifications_disabled"
    prefers_reduced_motion: bool = True  # settings.local.json prefersReducedMotion
    # settings.local.json skillOverrides: skill name -> SKILL_OVERRIDE_STATES,
    # merged per skill (built-in, fleet defaults, bot). The built-in turns
    # /auto-mode-setup and its end-of-turn offer off (#1388).
    skill_overrides: dict[str, str] = field(
        default_factory=lambda: dict(DEFAULT_SKILL_OVERRIDES)
    )
    # settings.local.json autocompact window: a whole number of tokens sets the
    # window for every model, capped at each model's own; the default bounds how
    # far a conversation grows before Claude Code compacts it (#1053). "auto"
    # keeps Claude Code's own window instead. Either blocks Claude Code's
    # end-of-turn autocompact offer (#1388).
    auto_compact_window: str | int = DEFAULT_AUTO_COMPACT_WINDOW
    extra_flags: list[str] = field(default_factory=list)  # any other claude CLI args
    skills: list[str] = field(default_factory=list)
    connectors: list[ConnectorEntry] = field(default_factory=list)  # one entry a name, in the order of the names
    guardrails: list[str] = field(default_factory=list)
    protocols: list[str] = field(default_factory=list)
    principles: list[str] = field(default_factory=list)
    permissions: list[str] = field(default_factory=list)
    resources: list[str] = field(default_factory=list)
    lessons: list[str] = field(default_factory=list)
    post_actions: list[str] = field(default_factory=list)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    tools: list[ToolEntry] = field(default_factory=list)
    tool_permissions: ToolPermissionsConfig = field(
        default_factory=ToolPermissionsConfig
    )
    hooks: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    observability: ObservabilityConfig = field(default_factory=ObservabilityConfig)
    mounts: dict[str, str] = field(default_factory=dict)  # name → absolute host path
    # Git projects this bot keeps its own clone of, at projects/<name>
    # (start-bot.sh clones a missing one; nothing else is shared).
    projects: tuple[GitProject, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    # What is said of an `env:` that fleet.yaml writes as no mapping; `env` is then empty.
    env_refusal: str | None = None
    # ENV_VAR → fleet-relative path of a secret file (service-account keys,
    # credentials living inside the fleet). The composer anchors the value on
    # FLEET_ROOT so the path is derived, never hand-typed absolute; the secret
    # VALUES stay in .env. Fleet-relative by contract — an absolute path is
    # rejected at compose.
    secret_files: dict[str, str] = field(default_factory=dict)
    # Absolute paths OUTSIDE the fleet overlay that a compose source may
    # legitimately reference — a genuine external dependency (a mount source, a
    # system tool tree). Each is a {path, purpose} declaration; the L1 source
    # guard denies any absolute that is neither anchored on a composer path
    # (FLEET_ROOT / BOT_DIR / CLAUDLOBBY_ROOT) nor blessed here.
    external_paths: list[ExternalDecl] = field(default_factory=list)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    startup_prompt: str | None = None
    # Ecosystem-aware fields — optional integration with clauDNA, Claudron, Claudosseum
    claudna_version: str | None = None
    claudron_vault_path: str | None = None
    # Wire the Claudron session loop (L2): the composer installs the engine's
    # SessionStart/PreCompact/SessionEnd hooks + narrow verb grants. Tri-state:
    # None = unset → defaults True when claudron_vault_path is set, False
    # otherwise (resolved in composer._session_loop_enabled); an explicit bool
    # overrides that default.
    claudron_session_loop: bool | None = None
    claudosseum_tenant_id: str | None = None
    autonomous_runner: AutonomousRunnerConfig | None = None
    briefing: BriefingConfig | None = None  # equippable briefing feature (#627)
    # Per-bot choices from the system defaults. See the class.
    system_defaults: BotSystemDefaultsConfig = field(
        default_factory=BotSystemDefaultsConfig
    )
    # #904 M1 (epic #1102 R3, fork R3-F1): SessionStart boot brief. Default off;
    # arming is additionally gated at compose time on the installed CLI exposing
    # `brief --boot` (composed settings outlive installs on this estate).
    brief_on_start: bool = False
    # #1686, opt-in per bot: run the bot's heavy Bash commands under the host's
    # heavy-job slot, a PreToolUse hook composed for this bot only
    # (composer._with_heavy_slot_hook).
    heavy_slot: bool = False
    # Opt-in per bot: refuse a GitHub-bound write that would put a term from the
    # host's list (~/.config/claudlobby/public-write-terms) into a PUBLIC
    # repository, a PreToolUse hook composed for this bot only
    # (composer._with_public_write_guard_hook).
    public_write_guard: bool = False
    # #1665 Layer 0b, opt-in per bot: deny rules on the shared config dir, the
    # .env tiers and the install's code (composer.compose_settings_local).
    isolation: IsolationConfig = field(default_factory=IsolationConfig)
    claudna: ClaudnaConfig = field(default_factory=ClaudnaConfig)


@dataclass
class TeamConfig:
    name: str
    manager: str
    workers: list[str] = field(default_factory=list)


@dataclass
class PluginsConfig:
    marketplaces: dict[str, dict] = field(default_factory=dict)
    required: list[str] = field(default_factory=list)
    include_defaults: bool = True
    startup_policy: str = "manage"


# Built-in defaults — installed + enabled on every bot unless
# plugins.include_defaults is false. claudna carries the fleet skill set;
# superpowers carries the process skills every bot relies on (brainstorming,
# TDD, systematic-debugging), so a fresh box must restore it too — not only
# claudna. The telegram channel plugin is NOT listed here: it is derived
# per-bot from `channels` (composer._channel_plugins) so each fleet restores
# whichever telegram marketplace its `--channels` flag actually pins.
DEFAULT_MARKETPLACES: dict[str, dict] = {
    "Claudfather": {"source": {"source": "github", "repo": "Claudfather/clauDNA"}},
    "claude-plugins-official": {
        "source": {"source": "github", "repo": "anthropics/claude-plugins-official"}
    },
}

# The authored resume default for newly composed bots. bot.conf uses a
# presence-based fallback so inherited/.env overrides (including empty) retain
# their precedence. lib-common keeps its fallback for old generated configs.
DEFAULT_SESSION_RESUME_COMMAND = "/claudna:session resume --auto"


DEFAULT_PLUGINS: list[str] = [
    "claudna@Claudfather",
    "superpowers@claude-plugins-official",
]

# Guardrails composed onto every bot unless system_defaults.guardrails is false.
#
# DECLARED IN claudlobby/defaults.py, not here (#1168). That module's REGISTRY
# is the single source for every entity type's compositor-side default, and this
# is a re-export so existing importers keep working. It is imported rather than
# restated deliberately: a constant declared in two places drifts, and the test
# then passes against whichever copy is not the one that composes — the failure
# behind #1046 and #892/#1143.
#
# The membership test this entry had to clear, and the tier it belongs to, live
# beside it in the registry.
DEFAULT_GUARDRAILS = _defaults.DEFAULT_GUARDRAILS
DEFAULT_RESOURCES = _defaults.DEFAULT_RESOURCES


@dataclass
class WorkstreamsConfig:
    """fleet.workstreams knobs — the anti-rot bounds for the P5 registry.

    max_active: the manager-attention-span cap on concurrently active
    workstreams (the canonical workstream open/unblock operations refuse past it). lease_days:
    how long a workstream keeps its slot without progress before the
    (follow-up PR) fleet-pulse stall check will flag it. Both compose into
    every bot.conf as WORKSTREAM_MAX_ACTIVE / WORKSTREAM_LEASE_DAYS so the
    single-writer helper (and the future pulse checks) read one fleet-wide
    value. `raw` keeps the original block for validation.
    """

    max_active: int = 12
    lease_days: int = 14
    raw: dict = field(default_factory=dict)


@dataclass
class FleetConfig:
    name: str
    service_prefix: str
    manager: str
    telegram_group_chat_id: str | None = None
    human_telegram_id: str | None = None
    accounts: dict[str, str] = field(default_factory=lambda: {"default": "~/.claude"})
    plugins: PluginsConfig = field(default_factory=PluginsConfig)
    system_defaults: SystemDefaultsConfig = field(default_factory=SystemDefaultsConfig)
    defaults: dict[str, Any] = field(default_factory=dict)
    display_name: str | None = None  # the name a person gave the team, any script; shown, and told to its bots
    teams: dict[str, TeamConfig] = field(default_factory=dict)
    bots: dict[str, BotConfig] = field(default_factory=dict)
    sweep: SweepConfig | None = None
    fleet_pulse: FleetPulseConfig | None = None
    projects: dict[str, ProjectConfig] = field(default_factory=dict)
    # True when `projects` came from derive_projects() rather than a declared
    # projects.yaml. Composed output says so: a derived tier is the
    # framework's default, not the operator's declaration, and a reader who
    # cannot tell them apart cannot know whether the closure bar was chosen.
    projects_derived: bool = False
    # Fleet-level mission: `mission` is the one-paragraph anchor EVERY bot
    # receives; `mission_file` points at a fuller charter (fleet-relative)
    # composed for managers only; mission_file REQUIRES mission (validator-
    # enforced). Rationale + locked decisions (F6/B2):
    # documentation/plans/2026-07-06-goal-aware-fleet-portfolio.md
    mission: str | None = None
    mission_file: str | None = None
    # Workstream registry bounds (P5). Always present (defaults apply when the
    # fleet omits the block) so the composer can emit WORKSTREAM_* unconditionally.
    workstreams: WorkstreamsConfig = field(default_factory=WorkstreamsConfig)
    # Names alone travel in the manifest. Routes belong to the initiating account.
    external_hosts: list[str] = field(default_factory=list)
    #: One line for each key of the file that nothing reads; ``config validate`` warns each.
    unknown_keys: tuple[str, ...] = ()
    #: One line for each key that stands more than once in one table of the team's files; ``config validate``
    #: warns each. A second ``<<`` in a table is an error there.
    doubled_keys: tuple[str, ...] = ()
    doubled_merges: tuple[str, ...] = ()
    #: One line for each entry of a connector that another entry overrules; ``config validate`` warns each.
    overruled_connectors: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.external_hosts, list):
            raise ValueError("fleet.external_hosts must be a list of host labels")
        if len({validate_host_label(name) for name in self.external_hosts}) != len(self.external_hosts):
            raise ValueError("fleet.external_hosts must contain distinct host labels")
        if not isinstance(self.manager, str) or not self.manager.strip():
            raise ValueError("fleet.manager is required and must be a local bot ID")
        if self.manager not in self.bots:
            raise ValueError(
                f"fleet.manager '{self.manager}' is not in fleet.bots"
            )
        for team in self.teams.values():
            if team.manager != self.manager:
                raise ValueError(
                    f"team '{team.name}': manager '{team.manager}' must match "
                    f"fleet.manager '{self.manager}'"
                )
        # Bots are coerced before their fleet exists, so a role default can
        # only be applied here. An explicit bot or `defaults:` value is
        # already set and stays as declared.
        managers = self.manager_bots()
        for bot in self.bots.values():
            if bot.remote_control is None:
                bot.remote_control = bot.agent_cli == "claude" and bot.bot_id in managers
            if bot.role is None:
                bot.role = "manager" if bot.bot_id in managers else "worker"

    def sweep_enabled(self) -> bool:
        """True when the opt-in code-audit sweep is configured and enabled."""
        return bool(self.sweep and self.sweep.enabled)

    def briefing_enabled(self) -> bool:
        """True when any bot equips the briefing feature (bots.<bot>.briefing)."""
        return any(b.briefing and b.briefing.slots for b in self.bots.values())

    def manager_bots(self) -> set[str]:
        """The declared owner of this fleet's intake, routing and follow-up.

        Teams group workers under this manager. ``manages`` and ``reports_to``
        retain reporting metadata, including cross-fleet relationships, without
        granting another bot ownership of this fleet's tasks.
        """
        return {self.manager}

    def leaf_manager_bots(self) -> set[str]:
        """The fleet manager when it has at least one other local bot to route.

        Every other local bot belongs to this manager, whether grouped into a
        team or not. A singleton fleet with only cross-fleet reporting links has
        no local worker and does not receive the leaf-manager defaults.
        """
        return {self.manager} if self.bots.keys() - {self.manager} else set()

    def teams_for_manager(self, bot_name: str) -> list[TeamConfig]:
        return [team for team in self.teams.values() if team.manager == bot_name]


# ----------------------------------------------------------------------
# Telegram identity
# ----------------------------------------------------------------------
# Plain facts about a bot's Telegram channel. They live here rather than in
# the composer, so a runtime reader such as the alert path (#2654) needs no
# compositor; the composer imports them from here.


def _has_telegram_channel(channels: list[str]) -> bool:
    """True when a bot launches with a Telegram channel.

    A channel entry names the channel either bare (``telegram``) or as a
    marketplace-pinned plugin ref (``plugin:telegram@claude-plugins-official``);
    both mean the same channel. ``channels: []`` — the documented way to declare
    a bot with no channel — yields False.
    """
    return any(
        chan.removeprefix("plugin:").split("@", 1)[0] == "telegram" for chan in channels
    )


def telegram_channel_rel(handle: str) -> str:
    """A channel bot's Telegram state dir, relative to the home dir: the ONE
    definition behind its consumers (#1786), which need it in two forms.
    ``bot.conf`` exports it as ``$HOME/<this>`` for the shell to expand, and that
    exact KEY=VALUE is a contract lib-common's poller-ownership check greps for
    (#976); ``access.json`` and ``fleet_alert_sender`` take it absolute, as
    ``Path.home() / <this>``."""
    return f".claude/channels/telegram-{handle}"


def telegram_handle(bot: BotConfig) -> str | None:
    """This bot's Telegram handle, or None when it is not a channel bot.

    ``handle`` is optional and ``fleet.yaml`` documents the default plainly —
    "handle defaults to bot_id". TELEGRAM_STATE_DIR has applied that default
    since #43; the readers of the handle VARIABLE never did. So a fleet using
    the documented default composed a working state dir, a live bridge, and no
    TELEGRAM_BOT_HANDLE — and every consumer keyed off that variable concluded
    the bot had no channel at all: bridge_state returned `no_handle` for a
    provably live bridge, halting rolling-restart on its first bot (#1107), and
    creds-check's Telegram probe skipped every bot on the host (#1097). One
    resolver, so the default cannot drift apart again.

    Returns None for a bot with no Telegram channel AND no declared handle —
    the genuine non-channel class, which must stay expressible because
    `bridge_state`'s `no_handle` and the restart gates' non-channel contract
    (#901) both rest on it. An explicitly declared handle still wins outright,
    channel or not: it names an existing state dir, and silently re-pointing
    that path would orphan a live channel.
    """
    if bot.telegram.handle:
        return bot.telegram.handle
    if _has_telegram_channel(bot.channels):
        return bot.bot_id
    return None


@dataclass(frozen=True)
class AlertSender:
    """The bot a fleet alert to one chat is sent as, and its channel state dir (#3127)."""

    bot_id: str
    state_dir: str
    #: Empty when the fleet manager sends; else why it does not, for the line saying so.
    manager_why: str = ""


def _own_chat(fleet: FleetConfig, bot: BotConfig) -> str:
    """The chat a bot is composed with: its ``telegram.chat_id``, else the fleet chat."""
    return str(bot.telegram.chat_id or fleet.telegram_group_chat_id or "")


#: The file in a channel state dir that tg-post reads the bot's token from
#: (lib-common's ``channel_state_token``).
CHANNEL_TOKEN_FILE = ".env"


def alert_sender_candidates(fleet: FleetConfig, chat: str) -> tuple[list[tuple[str, str]], str]:
    """The bots that can send this fleet's alerts to ``chat``, in the order one is
    chosen, each with its channel state dir, and why the manager is not among
    them ("" when it is). A bot fits when it is a channel bot whose own chat
    (``_own_chat``) is ``chat``; the manager comes first, then the others by bot
    id. ``fleet_alert_sender`` and the key check (``key_checks``, which also
    skips a bot whose token does not work) both choose from this one list."""
    if not chat:
        return [], ""
    manager = fleet.manager
    fit: list[tuple[str, str]] = []
    manager_why = ""
    for bot_id in [manager, *sorted(b for b in fleet.bots if b != manager)]:
        bot = fleet.bots[bot_id]
        handle = telegram_handle(bot)
        if handle is None:
            why = "is not a Telegram channel bot"
        elif _own_chat(fleet, bot) != str(chat):
            why = "is not in this alert chat: its own chat is another, or none"
        else:
            fit.append((bot_id, str(Path.home() / telegram_channel_rel(handle))))
            continue
        if bot_id == manager:
            manager_why = f"{manager} {why}"
    return fit, manager_why


def fleet_alert_sender(fleet: FleetConfig, chat: str, *,
                       require_token_file: bool = False) -> AlertSender | None:
    """The bot that sends this fleet's alerts to ``chat``, or None when none can (#3127).

    The rule lib-common's ``_bot_with_own_chat`` applies when it sends, read from
    the configuration: a bot can be paired with the chat when it is a channel bot
    whose own chat (``_own_chat``) is ``chat``, since a bot's own chat is one it is
    in (#1771). Of those, the fleet manager first and then the others by bot id,
    the sender is the first whose channel state dir holds ``CHANNEL_TOKEN_FILE``
    (looked for only with ``require_token_file``, never read), else the first.
    Without it, as at generate time, where no channel dir is there to look at,
    the manager sends whenever it can be paired.
    """
    fit, manager_why = alert_sender_candidates(fleet, chat)
    if not fit:
        return None
    manager = fleet.manager
    bot_id, state_dir = next(
        (pair for pair in fit if not require_token_file
         or os.path.isfile(os.path.join(pair[1], CHANNEL_TOKEN_FILE))), fit[0])
    why = "" if bot_id == manager else manager_why or (
        f"the channel state dir of {manager} holds no {CHANNEL_TOKEN_FILE}, "
        "where tg-post reads the token")
    return AlertSender(bot_id, state_dir, why)


def manager_alert_target(fleet: FleetConfig, *, require_token_file: bool = False,
                         ) -> tuple[str, AlertSender] | None:
    """Where a fleet alert goes with no ``fleet_pulse`` pair, and who sends it, or None.

    The chat the manager is composed with (``_own_chat``: its ``telegram.chat_id``,
    else ``telegram_group_chat_id``, as ``_bot_template_context`` writes it into
    its ``bot.conf``, #2654), sent as ``fleet_alert_sender`` picks: the manager's
    own bot when it can send there, else the first other channel bot in that chat
    (#3127). Chat and sender are one pair from one source (#1771). Nothing here
    reads a token: tg-post reads the sender's from its dir, as for a declared
    pair. None when the manager has no chat, or no channel bot is in it.
    """
    chat = _own_chat(fleet, fleet.bots[fleet.manager])
    sender = fleet_alert_sender(fleet, chat, require_token_file=require_token_file)
    return None if sender is None else (chat, sender)


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def _merge_lists(*lists) -> list[str]:
    """Concat lists, dedupe preserving first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for lst in lists:
        for item in lst or []:
            if item not in seen:
                seen.add(item)
                out.append(item)
    return out


def _as_list(v) -> list[str]:
    """Accept str or list[str]; return list[str]."""
    if v is None:
        return []
    if isinstance(v, str):
        return [v]
    return list(v)


def _connectors_of(holder: dict, *, where: str) -> list[ConnectorEntry]:
    """The connectors that a bot's stanza, or ``defaults:``, names itself.

    A file from before the one list has two: ``mcp:`` for a server with its guide, and ``integrations:`` for a guide
    alone. They are read as they always were. A holder with both forms is refused, since nothing says which one counts.
    An old list with nothing in it, as in the ready-made teams, takes nothing from the new one."""
    old = [key for key in ("mcp", "integrations") if holder.get(key)]
    if "connectors" not in holder:
        return [*_parse_mcp_list(holder.get("mcp")),
                *(ConnectorEntry(str(name), server=False) for name in holder.get("integrations") or [])]
    if old:
        raise ValueError(f"{where}: `connectors:` takes the place of `mcp:` and `integrations:`. "
                         f"Move what `{old[0]}:` lists to it, and remove `{old[0]}:`")
    raw, entries = holder["connectors"], []
    if not isinstance(raw, (list, type(None))):
        raise ValueError(f"{where}: `connectors:` must be a list, such as `connectors: [posthog]`")
    for number, item in enumerate(raw or [], 1):
        name, more = next(iter(item.items())) if isinstance(item, dict) and len(item) == 1 else (item, None)
        more = {} if more is None else more
        if name == "github" and isinstance(more, dict) and set(more) - {"instances", "server"}:
            entries.append(_github_line(more, where=f"{where}: entry {number} of `connectors:`"))
            continue
        if not (isinstance(name, str) and name.strip() and isinstance(more, dict) and set(more) <= {"instances", "server"}
                and type(more.get("server", True)) is bool and _instance_names(more.get("instances", []))
                and not ("instances" in more and more.get("server") is False)):
            raise ValueError(f"{where}: entry {number} of `connectors:` can't be read. Write `posthog`, or "
                             "`gws: {instances: [work]}` for its accounts, or `notion: {server: false}` for the guide alone")
        entries.append(ConnectorEntry(name, list(more.get("instances", ["default"])), more.get("server", True)))
    if len([entry for entry in entries if entry.login]) > 1:
        raise ValueError(f"{where}: two lines of `connectors:` name a GitHub login. Write one `github` line")
    return entries


def _github_line(more: dict, *, where: str) -> ConnectorEntry:
    """A ``github`` line that names whose login the bot has. Neither message says what stands there: it can be a key."""
    owners = more.get("owners", {})
    if ("login" not in more or not set(more) <= {"login", "owners", "guide"} or not isinstance(owners, dict)
            or not all(isinstance(one, str) for one in owners) or type(more.get("guide", True)) is not bool):
        raise ValueError(f"{where} can't be read. Write `github: {{login: app}}`, or with other logins for some owners "
                         "`github: {login: computer, owners: {OneOrg: app}}`. `login:` always stands there: it is the login "
                         "for every other owner, and none is taken that nobody chose")
    read = {}
    for number, (owner, login) in enumerate(owners.items(), 1):
        _check_org_name(owner, where=where, field=f"owner {number}")
        read[owner] = _github_login(login, where=f"{where}: the login of owner {number}")
        if read[owner].key in GH_VARIABLES:
            raise ValueError(f"{where}: {read[owner].key} can't be the login of one owner, since `gh` would use it for all. "
                             "Save that key under another name")
    if len({owner.lower() for owner in read}) < len(read):
        raise ValueError(f"{where} names an owner twice, since GitHub makes no difference between capitals and small letters")
    return ConnectorEntry("github", server=False, owners=read, guide=more.get("guide", True),
                          login=_github_login(more["login"], where=f"{where}: `login`"))


def _github_login(raw: Any, *, where: str) -> Login:
    if raw in ("computer", "app"):
        return Login(raw)
    key = raw.get("key") if isinstance(raw, dict) and len(raw) == 1 else None
    # A token is a valid name too, and would then stand in a file that others can read.
    if isinstance(key, str) and SHELL_IDENT_RE.match(key) and not _GITHUB_TOKEN_RE.match(key):
        return Login("key", key)
    raise ValueError(f"{where} must be `computer`, `app` or `{{key: NAME}}`, where NAME is the name of a saved key and never "
                     "the key itself")


def _instance_names(raw: Any) -> bool:
    return isinstance(raw, list) and all(isinstance(name, str) and name.strip() for name in raw)


def _merge_connectors(*lists: list[ConnectorEntry]) -> list[ConnectorEntry]:
    """One entry a connector, in the order of the names, so the order of a list means nothing. It has its server when
    one of its entries has, with the instances of the first that does.

    A ``github`` line with a login brings no server, since that would be a second login. The bot's takes the place of the
    team's, whole, so either says by itself what every owner has."""
    entries, merged = list(chain.from_iterable(lists)), {}
    for entry in entries:
        if entry.name not in merged or entry.server and not merged[entry.name].server:
            merged[entry.name] = entry
    if lines := [entry for entry in entries if entry.login]:
        merged["github"] = lines[-1]
    return sorted(merged.values(), key=lambda entry: entry.name)


def overruled_connectors(fleet: dict) -> list[str]:
    """What a line about a connector asks for and the bot doesn't get, since another line counts: one text each.

    A bot that adds the server to its team's guide overrules nothing, so the team's lines count among themselves."""
    lines, defaults = [], fleet.get("defaults") or {}
    for name, bot in (fleet.get("bots") or {}).items():
        team, own = _connectors_of(defaults, where=""), _connectors_of(bot or {}, where="")
        for holder, listed, beside in ((defaults, team, [team]), (bot or {}, own, [team, own])):
            counts = {entry.name: entry for entry in _merge_connectors(*beside)}
            for entry in listed:
                if counts[entry.name].login:
                    if entry.server and "connectors" not in holder:
                        lines.append(f"bot '{name}': connector '{entry.name}' has no server in spite of `mcp:`, since a line that "
                                     "names a GitHub login brings none. Take it off that list")
                    elif not entry.login and not counts[entry.name].guide:
                        lines.append(f"bot '{name}': connector '{entry.name}' has no guide in spite of the line for it, since "
                                     "the one that names a GitHub login says `guide: false`. Take that out there")
                    continue
                has = counts[entry.name].instances
                missing = [instance for instance in entry.instances if instance not in has]
                if entry.server and missing and entry.instances != ["default"]:
                    lines.append(f"bot '{name}': connector '{entry.name}' has the accounts {', '.join(has) or 'none'}, not "
                                 f"{', '.join(missing)}. The first line that gives its server counts, the team's before the "
                                 "bot's. Name all its accounts there")
                elif "connectors" in holder and not entry.server and counts[entry.name].server:
                    lines.append(f"bot '{name}': connector '{entry.name}' has its server in spite of `server: false`, since "
                                 "another line lists it with the server, in `defaults:` or on the bot. Change that line")
    return lines


def _parse_mcp_list(raw_list: list | None) -> list[ConnectorEntry]:
    """The ``mcp:`` list of a file from before ``connectors:``.

    Accepts:
      - "github"                          → ConnectorEntry(name="github", instances=["default"])
      - {"notion": {"instances": [...]}}  → ConnectorEntry(name="notion", instances=[...])
    """
    if not raw_list:
        return []
    entries: list[ConnectorEntry] = []
    for item in raw_list:
        if isinstance(item, str):
            entries.append(ConnectorEntry(name=item))
        elif isinstance(item, dict):
            for name, config in item.items():
                instances = (
                    config.get("instances", ["default"]) if config else ["default"]
                )
                # Accept both list of strings and list of dicts (future: per-instance config)
                parsed_instances = []
                for inst in instances:
                    if isinstance(inst, str):
                        parsed_instances.append(inst)
                    elif isinstance(inst, dict):
                        # Future: per-instance config like {personal: {port: 8001}}
                        parsed_instances.extend(inst.keys())
                entries.append(ConnectorEntry(name=str(name), instances=parsed_instances))
    return entries


def _parse_tools_list(raw_list, *, where: str) -> list[ToolEntry]:
    """Parse the `tools:` list (library tool refs) into ToolEntry objects.

    Accepts:
      - "audit-tracker"                       → ToolEntry(name, params={})
      - {"portfolio-snapshot": {"params": {...}}} → per-bot param overrides

    A mapping (the pre-rename allow/deny permissions shape) is a hard error
    with a migration message — no shim.
    """
    if not raw_list:
        return []
    if isinstance(raw_list, dict):
        raise ValueError(
            f"{where}: 'tools:' is now the tool-attachment list — move the "
            "allow/deny block to 'tool_permissions:'"
        )
    entries: list[ToolEntry] = []
    seen: set[str] = set()
    for n, item in enumerate(raw_list, 1):
        if isinstance(item, str):
            name, params = item, {}
        elif isinstance(item, dict) and len(item) == 1:
            name, cfg = next(iter(item.items()))
            cfg = cfg or {}
            if not isinstance(cfg, dict):
                raise ValueError(f"{where}: tools entry {n} ({shown_key(name)}): "
                                 f"the settings must be a mapping, got {shown_shape(cfg)}")
            params = dict(cfg.get("params") or {})
        else:
            raise ValueError(f"{where}: tools entry {n} has no usable form, got {shown_shape(item)}; "
                             "write a name, or one name with its settings")
        if name in seen:
            continue
        seen.add(name)
        entries.append(ToolEntry(name=name, params=params))
    return entries


def _merge_tool_lists(
    default: list[ToolEntry], override: list[ToolEntry]
) -> list[ToolEntry]:
    """Merge tools lists by name (defaults-first order); when both declare a
    tool, per-bot params override defaults per key."""
    merged: dict[str, ToolEntry] = {}
    for entry in [*default, *override]:
        if entry.name in merged:
            merged[entry.name] = ToolEntry(
                name=entry.name,
                params={**merged[entry.name].params, **entry.params},
            )
        else:
            merged[entry.name] = ToolEntry(name=entry.name, params=dict(entry.params))
    return list(merged.values())


_PLUGINS_KEYS = frozenset({
    "additional", "include_defaults", "marketplaces", "required", "startup_policy",
})


def _coerce_plugins(raw: dict | None) -> PluginsConfig:
    include_defaults = True
    additional: list[str] = []
    extra_marketplaces: dict[str, dict] = {}
    startup_policy = (raw or {}).get("startup_policy", "manage")
    if startup_policy not in ("manage", "verify-existing"):
        raise ValueError("plugins.startup_policy must be manage or verify-existing")

    if raw:
        include_defaults = bool(raw.get("include_defaults", True))
        additional = _as_list(raw.get("additional"))
        if "required" in raw and "additional" not in raw:
            log.warning("plugins.required is deprecated — rename to plugins.additional")
            additional = _as_list(raw.get("required"))
        extra_marketplaces = raw.get("marketplaces") or {}

    if include_defaults:
        required = list(DEFAULT_PLUGINS)
        marketplaces = dict(DEFAULT_MARKETPLACES)
    else:
        required = []
        marketplaces = {}

    for plugin in additional:
        if plugin not in required:
            required.append(plugin)

    marketplaces.update(extra_marketplaces)

    return PluginsConfig(
        marketplaces=marketplaces,
        required=required,
        include_defaults=include_defaults,
        startup_policy=startup_policy,
    )


def _coerce_scope(raw: dict | None) -> ScopeConfig | None:
    if not raw:
        return None
    return ScopeConfig(
        org=raw.get("org"),
        repos=list(raw.get("repos") or []),
        snowflake_targets=list(raw.get("snowflake_targets") or []),
        raw={
            k: v
            for k, v in raw.items()
            if k not in {"org", "repos", "snowflake_targets"}
        },
    )


# GitHub's documented token prefixes, and the 40 hex digits of a token from
# before them. A token can be a valid shell identifier, so this is the only way
# to tell a pasted secret from an env var name.
_GITHUB_TOKEN_RE = re.compile(r"gh[pousr]_|github_pat_|[0-9a-f]{40}\Z", re.IGNORECASE)

# GitHub org/user login charset (GitHub's own rule: alphanumerics and single
# hyphens, no leading/trailing/double hyphen). An org name is interpolated
# UNESCAPED into composed .gitconfig subsection headers and insteadOf values,
# so an unvalidated value (a quote, a newline, a `#`) is a config-injection
# sink — the ceiling is a composed core.sshCommand, i.e. RCE at the next git
# call. The `/`-only rejection both git-routing parsers had cannot catch it.
_GITHUB_ORG_RE = re.compile(r"[A-Za-z0-9](?:-?[A-Za-z0-9])*\Z")


def _check_org_name(org: str, *, where: str, field: str) -> None:
    """Reject an org value that is not a real GitHub login (config-injection
    guard shared by git_credentials and github_app.orgs)."""
    if not _GITHUB_ORG_RE.match(org):
        raise ValueError(
            f"{where}: {field} is not a valid GitHub org name "
            "(letters, digits, single hyphens) — it is interpolated into the "
            "composed .gitconfig and must not carry config-control characters"
        )


def _parse_credential_sources(raw: object, *, where: str) -> dict[str, str]:
    """Validate one scope's ``credential_sources`` block (VAR -> source id).

    One scope at a time with a ``where`` label so a mistake in fleet defaults is
    not reported against a bot; callers dict-merge fleet then bot. The
    ``_parse_git_credentials`` precedent, deliberately — a second shape for the
    same job is how two blocks that must merge identically stop doing so.

    Keys are env var NAMES and must satisfy the same ``SHELL_IDENT_RE`` contract
    as every other composed env-var name. Values are source identifiers; that
    they are members of the CLOSED registry is checked by the validator, on the
    same footing as a contract's own ``source``, so both surfaces produce one
    error shape and neither can be widened without the other.
    """
    mapping = _shaped(
        f"{where}: credential_sources", raw, dict, "{GITHUB_PAT: cli:gh-token}"
    )
    out: dict[str, str] = {}
    for n, (key, source) in enumerate(mapping.items(), 1):
        var = str(key)
        if not SHELL_IDENT_RE.fullmatch(var):
            raise ValueError(
                f"{where}: credential_sources key {n} ({shown_key(var)}) must be an env var NAME "
                f"(letters, digits, underscore; not starting with a digit)"
            )
        if not isinstance(source, str) or not source:
            raise ValueError(
                f"{where}: credential_sources['{var}'] must be a source identifier "
                f"string from the closed registry (e.g. 'cli:gh-token', 'literal'), "
                f"got {type(source).__name__}"
            )
        out[var] = source
    return out


def _parse_git_credentials(raw: object, *, where: str) -> dict[str, str]:
    """Validate one tier's ``git_credentials`` block (org -> env var NAME).

    One tier at a time, with a ``where`` label, so a mistake in fleet defaults is
    not reported against a bot (the ``_parse_tools_list`` precedent). Callers
    dict-merge the tiers.

    Values are env var NAMES, never tokens: names are contracts and belong in
    git, values live in the gitignored .env. The name is interpolated into a
    shell function in the composed .gitconfig, so it must satisfy the same
    SHELL_IDENT_RE contract as every other composed env-var name (bot.env keys,
    secret_files keys, project tier vars).
    """
    mapping = _shaped(
        f"{where}: git_credentials", raw, dict, "{MyOrg: MYORG_GITHUB_PAT}"
    )
    out: dict[str, str] = {}
    for n, (key, env_name) in enumerate(mapping.items(), 1):
        org = str(key)
        named = f"git_credentials key {n} ({shown_key(org)})"
        if "/" in org:
            raise ValueError(
                f"{where}: {named} must be an org name, not "
                f"'org/repo' — credential routing is org-scoped and a repo-scoped "
                f"key would silently never match"
            )
        _check_org_name(org, where=where, field=named)
        if not isinstance(env_name, str) or not SHELL_IDENT_RE.match(env_name):
            raise ValueError(
                f"{where}: git_credentials['{shown_key(org)}'] must be an env var NAME "
                f"(e.g. MYORG_GITHUB_PAT), not the token itself"
            )
        # SHELL_IDENT_RE alone cannot catch this: a real token like
        # "ghp_xxx" / "github_pat_xxx" IS a valid shell identifier, so it would
        # pass as a "name" and then be interpolated verbatim into the composed,
        # world-readable .gitconfig. Refuse the known GitHub token prefixes —
        # the one place a leak could be introduced by a plausible typo.
        if _GITHUB_TOKEN_RE.match(env_name):
            raise ValueError(
                f"{where}: git_credentials['{shown_key(org)}'] looks like a TOKEN VALUE, not "
                f"an env var name. Put the value in .env and name the var here"
            )
        out[org] = env_name
    return out


def _check_token_env(raw: object, *, where: str) -> None:
    """Check one scope's ``telegram.token_env`` (#2972).

    The value is the NAME of the env var holding the bot's Telegram token,
    never the token. It is written into bot.conf, and start-bot.sh and the
    key check look the token up by that name. So it must satisfy the
    same SHELL_IDENT_RE contract as every other composed env-var name, checked
    here at load one tier at a time with a ``where`` label, as
    ``_parse_git_credentials`` checks its names, so a mistake in fleet defaults
    is not reported against a bot. Absent or empty is no name: every reader
    already reads an empty one as not set (the composer, the declarations walk,
    the validator and start-bot.sh), so it loads as absent. The refusal does
    not repeat the value: a Telegram bot token always has a colon, so one
    written in place of a name is refused, and the message would otherwise
    print it.
    """
    if raw is None or raw == "":
        return
    if not isinstance(raw, str) or not SHELL_IDENT_RE.match(raw):
        raise ValueError(
            f"{where}: telegram.token_env must be an env var NAME (letters, digits, "
            f"underscore; not starting with a digit, e.g. TELEGRAM_TOKEN_MYBOT), not "
            f"the token itself"
        )


def _one_github_login(bot: BotConfig) -> BotConfig:
    """``bot``, refused when its ``github`` line names its login and another setting names one too."""
    if github_login.named(bot) is None:
        return bot
    second = [what for what, there in (
        ("`git_credentials:`", bot.git_credentials), ("`orgs:` of `github_app:`", bot.github_app and bot.github_app.orgs),
        ("the connector `github-app`", any(entry.name == "github-app" and entry.server for entry in bot.connectors)),
    ) if there]
    if second:
        raise ValueError(f"bot '{bot.bot_id}': its `github` line names its GitHub login, so {' and '.join(second)} can't name "
                         "another one, here or in `defaults:`. Write each owner under `owners:` of that line, and remove the rest")
    return bot


_GITHUB_APP_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _parse_github_app(raw: object, *, where: str) -> dict:
    """Validate one tier's ``github_app`` block into a plain field dict.

    Returns a DICT (not the dataclass) so the fleet→bot merge is per-field:
    a bot restating one key must not silently reset the others to defaults.
    Strict-bool ``enabled`` per the ``_parse_brief`` arming-knob precedent —
    this knob changes how every git push authenticates, and a typo must not
    arm it. Org entries reuse the no-``/`` rule from ``_parse_git_credentials``
    (credential routing is org-scoped; a repo-scoped key silently never
    matches).
    """
    if raw is None:
        return {}
    raw = _shaped(f"{where}: github_app", raw, dict, "{slug: my-app, bot_user_id: 123}")
    out: dict = {}
    if "enabled" in raw:
        out["enabled"] = _strict_bool(f"{where}: github_app.enabled", raw["enabled"])
    if "slug" in raw and raw["slug"] is not None:
        slug = raw["slug"]
        if not isinstance(slug, str) or not _GITHUB_APP_SLUG_RE.match(slug):
            raise ValueError(
                f"{where}: github_app.slug must be the App URL slug "
                f"(lowercase letters, digits, hyphens)"
            )
        out["slug"] = slug
    if "bot_user_id" in raw and raw["bot_user_id"] is not None:
        if not is_pos_int(raw["bot_user_id"]):
            raise ValueError(
                f"{where}: github_app.bot_user_id must be a positive integer "
                f"(the App BOT USER id, not the App id), got {shown_shape(raw['bot_user_id'])}"
            )
        out["bot_user_id"] = raw["bot_user_id"]
    if "orgs" in raw and raw["orgs"] is not None:
        orgs = raw["orgs"]
        if not isinstance(orgs, list):
            raise ValueError(
                f"{where}: github_app.orgs must be a list of org names, got {shown_shape(orgs)}"
            )
        for n, org in enumerate(orgs, 1):
            if not isinstance(org, str) or not org:
                raise ValueError(f"{where}: github_app.orgs entry {n} must be an org name, got {shown_shape(org)}")
            if "/" in org:
                raise ValueError(
                    f"{where}: github_app.orgs entry {n} must be an org name, "
                    "not 'org/repo' — credential routing is org-scoped and a "
                    "repo-scoped key would silently never match"
                )
            _check_org_name(org, where=where, field=f"github_app.orgs entry {n}")
        # De-dup while preserving order: a repeated org would compose duplicate
        # credential/insteadOf sections.
        out["orgs"] = list(dict.fromkeys(orgs))
    unknown = set(raw) - {"enabled", "slug", "bot_user_id", "orgs"}
    if unknown:
        raise ValueError(
            f"{where}: github_app has unknown key(s) {sorted(shown_key(k) for k in unknown)!r} — "
            "known: enabled, slug, bot_user_id, orgs"
        )
    return out


def _merge_github_app(defaults_raw: object, bot_raw: object, *, bot_name: str):
    """Fleet-defaults → bot per-field merge; ``enabled: false`` after the
    merge normalizes to None (a per-bot opt-out of a fleet-wide default)."""
    merged = {
        **_parse_github_app(defaults_raw, where="fleet defaults"),
        **_parse_github_app(bot_raw, where=f"bot '{bot_name}'"),
    }
    if not merged:
        return None
    if merged.get("enabled") is False:
        return None
    merged.pop("enabled", None)
    return GithubAppConfig(**merged)


def is_pos_int(v: object) -> bool:
    """True for a positive int. bool is excluded — it is an int subclass, so
    `True`/`False` would otherwise slip through as 1/0. Shared by the tolerant
    loader (below) and the validator so 'valid' is defined in exactly one place."""
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _coerce_workstreams(raw: dict | None) -> WorkstreamsConfig:
    """Parse fleet.workstreams. Tolerant: a bad value falls back to the default
    so `generate` never crashes — `claudlobby config validate` surfaces the error."""
    if not raw:
        return WorkstreamsConfig()

    def _pos_int(key: str, default: int) -> int:
        val = raw.get(key, default)
        return val if is_pos_int(val) else default

    return WorkstreamsConfig(
        max_active=_pos_int("max_active", WorkstreamsConfig.max_active),
        lease_days=_pos_int("lease_days", WorkstreamsConfig.lease_days),
        raw=dict(raw),
    )


# explore, plan and general are read by the composer, from ``raw``.
_MODEL_STRATEGY_KEYS = frozenset({
    "base", "compact_when", "escalate_to", "escalate_when", "explore", "general", "plan",
})


def _coerce_model_strategy(raw: dict | None) -> ModelStrategyConfig | None:
    if not raw:
        return None
    return ModelStrategyConfig(
        base=raw.get("base"),
        escalate_to=raw.get("escalate_to"),
        escalate_when=raw.get("escalate_when"),
        compact_when=raw.get("compact_when"),
        raw={
            k: v
            for k, v in raw.items()
            if k not in {"base", "escalate_to", "escalate_when", "compact_when"}
        },
    )


_SANDBOX_KEYS = frozenset({
    "auto_allow_bash", "enabled", "filesystem_allow_write", "network_allowed_domains",
})


def _coerce_sandbox(raw: dict | None) -> SandboxConfig:
    if not raw:
        return SandboxConfig()
    enabled_raw = raw.get("enabled")
    auto_allow_raw = raw.get("auto_allow_bash")
    return SandboxConfig(
        enabled=bool(enabled_raw) if enabled_raw is not None else None,
        network_allowed_domains=list(raw.get("network_allowed_domains") or []),
        filesystem_allow_write=list(raw.get("filesystem_allow_write") or []),
        auto_allow_bash=bool(auto_allow_raw) if auto_allow_raw is not None else None,
    )


def _merge_sandbox(default: SandboxConfig, override: SandboxConfig) -> SandboxConfig:
    """Merge sandbox configs — lists are unioned, bools use override value when not None."""
    return SandboxConfig(
        enabled=override.enabled if override.enabled is not None else default.enabled,
        network_allowed_domains=_merge_lists(
            default.network_allowed_domains, override.network_allowed_domains
        ),
        filesystem_allow_write=_merge_lists(
            default.filesystem_allow_write, override.filesystem_allow_write
        ),
        auto_allow_bash=override.auto_allow_bash
        if override.auto_allow_bash is not None
        else default.auto_allow_bash,
    )


_TOOL_PERMISSIONS_KEYS = frozenset({
    "allow", "deny",
})


def _coerce_tool_permissions(raw: dict | None) -> ToolPermissionsConfig:
    if not raw:
        return ToolPermissionsConfig()
    return ToolPermissionsConfig(
        deny=list(raw.get("deny") or []),
        allow=list(raw.get("allow") or []),
    )


def _merge_tool_permissions(
    default: ToolPermissionsConfig, override: ToolPermissionsConfig
) -> ToolPermissionsConfig:
    """Merge tool-permission configs — lists are unioned, deduplicated."""
    return ToolPermissionsConfig(
        deny=_merge_lists(default.deny, override.deny),
        allow=_merge_lists(default.allow, override.allow),
    )


#: Keys a bot stanza or `defaults:` may still set that nothing reads, each with
#: the key that is read instead. An unknown bot key is otherwise ignored, and a
#: key that reads like a setting must not be a silent no-op (validator:
#: `retired-key`, or an error when its value would change what the bot runs).
_RETIRED_BOT_KEYS: dict[str, str] = {
    # #2145 Q1 (operator, 2026-10-06): the draft spelling of `agent_cli:`; it
    # never shipped, but plans and drafts carried it.
    "runtime": "agent_cli",
}

#: Keys a bot stanza or `defaults:` may still set whose job moved elsewhere,
#: each with what does it now. Loaded, never refused (an old fleet.yaml must
#: load), and reported by the validator (`retired-key`) as doing nothing.
_RETIRED_BOT_NOTES: dict[str, str] = {
    # #3399, 1d: every bot's npx servers start from the pinned copy now.
    "mcp_direct_launch": (
        "every bot's local servers start through the connector launcher, which runs "
        "an npx server from its pinned copy whenever `host cache warm` installed one (#3399)"
    ),
}

# Nothing reads `bench:` since #1858, which said a file that still sets it needs
# no edit: it is known here, and nothing warns about it.
_SILENT_BOT_KEYS = ("bench",)

# Keys that once meant something and now have no reader. `observability.reap_days`
# aged the per-bot event files (fleet-pulse's reap_events, keepalive's own
# reaper); the F18 closure (#1467) removed the files and the reapers with them,
# and the plane's `plane prune` retention took over. A manifest that still sets
# one is not refused (the loader must not crash on an old fleet.yaml) — it is
# RECORDED here and `claudlobby config validate` warns, naming the key.
_RETIRED_OBSERVABILITY_KEYS: dict[str, str] = {
    "reap_days": "no reader since the F18 closure (#1467) — the event files it aged are gone;"
                 " the plane's `plane prune` retention replaced them",
}


_OBSERVABILITY_KEYS = frozenset({
    "activity_stuck_threshold", "bridge_heal", "bridge_heal_max_attempts", "dispatch_deadline",
    "pulse_interval", "unassigned_check", "unassigned_max_age", "unassigned_threshold",
})


def _coerce_observability(raw: dict | None) -> ObservabilityConfig:
    if not raw:
        return ObservabilityConfig()
    pi = raw.get("pulse_interval")
    ast = raw.get("activity_stuck_threshold")
    dd = raw.get("dispatch_deadline")
    bh = raw.get("bridge_heal")
    bhma = raw.get("bridge_heal_max_attempts")
    uc = raw.get("unassigned_check")
    ut = raw.get("unassigned_threshold")
    uma = raw.get("unassigned_max_age")
    return ObservabilityConfig(
        pulse_interval=int(pi) if pi is not None else None,
        activity_stuck_threshold=int(ast) if ast is not None else None,
        dispatch_deadline=int(dd) if dd is not None else None,
        bridge_heal=bool(bh) if bh is not None else None,
        bridge_heal_max_attempts=int(bhma) if bhma is not None else None,
        unassigned_check=bool(uc) if uc is not None else None,
        unassigned_threshold=int(ut) if ut is not None else None,
        unassigned_max_age=int(uma) if uma is not None else None,
        retired=tuple(k for k in _RETIRED_OBSERVABILITY_KEYS if k in raw),
    )


_SWEEP_KEYS = frozenset({
    "audit_types", "enabled", "label", "owner_bot", "repos", "schedule",
})


def _coerce_sweep(raw: dict | None) -> SweepConfig | None:
    """Coerce the fleet.yaml `sweep:` block. None when absent (opt-out)."""
    if not raw:
        return None
    repos = [str(r) for r in (raw.get("repos") or [])]
    audit_types = [str(t) for t in (raw.get("audit_types") or [])] or ["tech-debt"]
    return SweepConfig(
        enabled=bool(raw.get("enabled", True)),  # presence of the block = opt-in
        owner_bot=raw.get("owner_bot"),
        repos=repos,
        label=str(raw.get("label", "auto-audit")),
        schedule=str(raw.get("schedule", "*-*-* 03:00:00")),
        audit_types=audit_types,
    )


_FLEET_PULSE_KEYS = frozenset({
    "escalation_chat_id", "escalation_state_dir", "escalation_threshold", "escalation_window",
    "rearm_window_s", "renotify_after_s", "stopped_remind_days", "timeout_s",
})


def _coerce_fleet_pulse(raw: dict | None) -> FleetPulseConfig | None:
    """Coerce the fleet-level ``fleet_pulse:`` block. None when absent."""
    if not isinstance(raw, dict):
        return None

    def _int(key: str) -> int | None:
        v = raw.get(key)
        return None if v is None or v == "" else int(v)

    chat = raw.get("escalation_chat_id")
    sender = raw.get("escalation_state_dir")
    if sender is not None and str(sender) != "":
        sender = str(sender)
        if sender.startswith("$HOME/"):
            sender = str(Path.home() / sender[len("$HOME/"):])
        sender = str(Path(sender).expanduser())
    return FleetPulseConfig(
        escalation_threshold=_int("escalation_threshold"),
        escalation_window=_int("escalation_window"),
        escalation_chat_id=None if chat is None else str(chat),
        escalation_state_dir=None if sender in (None, "") else sender,
        renotify_after_s=_int("renotify_after_s"),
        rearm_window_s=_int("rearm_window_s"),
        stopped_remind_days=_int("stopped_remind_days"),
        timeout_s=_int("timeout_s"),
    )


_BRIEFING_KEYS = frozenset({
    "sections", "slots", "sources",
})


def _coerce_briefing(raw: dict | None) -> BriefingConfig | None:
    """Coerce a bot's ``briefing:`` block. None when absent (opt-out).

    Hard-rejects at parse time (surfaced friendly by ``_load_fleet_or_exit``) so
    a bad stanza fails ``validate`` AND ``generate`` before it can corrupt
    bot.conf or a timer: empty/non-map slots, a non-shell-identifier slot name
    (would break ``BRIEFING_SECTIONS_<SLOT>`` sourcing), or a 5-field cron value
    (the timer chain speaks OnCalendar, not cron).
    """
    if not raw:
        return None
    raw = _shaped("briefing", raw, dict, "briefing: {slots: {morning: ...}}")
    slots_raw = _shaped(
        "briefing.slots", raw.get("slots"), dict, "slots: {morning: '*-*-* 08:30:00'}"
    )
    if not slots_raw:
        raise ValueError(
            "briefing.slots must declare at least one slot "
            "(e.g. slots: {morning: '*-*-* 08:30:00'})"
        )
    sections_raw = _shaped(
        "briefing.sections",
        raw.get("sections"),
        dict,
        "sections: {morning: [overnight]}",
    )
    for name in map(str, [*slots_raw, *sections_raw]):
        if not SHELL_IDENT_RE.match(name):
            raise ValueError(
                f"briefing slot name {name!r} is not a shell identifier "
                "([A-Za-z_][A-Za-z0-9_]*) — it becomes the BRIEFING_SECTIONS_<SLOT> "
                "env-var suffix"
            )
    slots: dict[str, str] = {}
    for name, expr in slots_raw.items():
        name = str(name)
        expr = _shaped(f"briefing.slots.{name}", expr, str, "'*-*-* 08:30:00'")
        if len(expr.split()) == 5:
            raise ValueError(
                f"briefing slot {name!r} value {expr!r} looks like 5-field cron; "
                "use a systemd OnCalendar expression (e.g. '*-*-* 08:30:00')"
            )
        slots[name] = expr
    sections = {
        str(k): [
            str(s) for s in _shaped(f"briefing.sections.{k}", v, list, "[overnight]")
        ]
        for k, v in sections_raw.items()
    }
    sources = [
        str(s) for s in _shaped("briefing.sources", raw.get("sources"), list, "[gmail]")
    ]
    return BriefingConfig(slots=slots, sections=sections, sources=sources)


def _merge_observability(
    default: ObservabilityConfig, override: ObservabilityConfig
) -> ObservabilityConfig:
    """Merge observability — override wins when not None, else default."""
    return ObservabilityConfig(
        pulse_interval=override.pulse_interval
        if override.pulse_interval is not None
        else default.pulse_interval,
        activity_stuck_threshold=override.activity_stuck_threshold
        if override.activity_stuck_threshold is not None
        else default.activity_stuck_threshold,
        dispatch_deadline=override.dispatch_deadline
        if override.dispatch_deadline is not None
        else default.dispatch_deadline,
        bridge_heal=override.bridge_heal
        if override.bridge_heal is not None
        else default.bridge_heal,
        bridge_heal_max_attempts=override.bridge_heal_max_attempts
        if override.bridge_heal_max_attempts is not None
        else default.bridge_heal_max_attempts,
        unassigned_check=override.unassigned_check
        if override.unassigned_check is not None
        else default.unassigned_check,
        unassigned_threshold=override.unassigned_threshold
        if override.unassigned_threshold is not None
        else default.unassigned_threshold,
        unassigned_max_age=override.unassigned_max_age
        if override.unassigned_max_age is not None
        else default.unassigned_max_age,
        retired=tuple(dict.fromkeys(default.retired + override.retired)),
    )


def _coerce_hooks(raw: dict | None) -> dict[str, list[dict[str, Any]]]:
    """Parse hooks from fleet.yaml into {event_name: [hook_entry, ...]}."""
    if not raw or not isinstance(raw, dict):
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    for event, entries in raw.items():
        if not isinstance(entries, list):
            continue
        out[event] = [e for e in entries if isinstance(e, dict)]
    return out


def _hook_key(entry: dict) -> tuple[str, str]:
    """Identity key for hook deduplication."""
    return (entry.get("command", ""), entry.get("matcher", ""))


def _merge_hooks_dedup(
    base: dict[str, list[dict[str, Any]]],
    override: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    """Merge hooks, deduplicating by (command, matcher). Override wins on collision.

    Preserves base-first ordering: base entries appear first,
    override entries appended after. When a collision occurs (same
    command+matcher in both layers), the override version replaces the
    base version in-place.
    """
    merged: dict[str, list[dict[str, Any]]] = {}
    for event in sorted(set(base) | set(override)):
        override_map: dict[tuple[str, str], dict] = {}
        for e in override.get(event, []):
            override_map[_hook_key(e)] = e

        seen: set[tuple[str, str]] = set()
        entries: list[dict] = []
        for e in base.get(event, []):
            key = _hook_key(e)
            if key not in seen:
                seen.add(key)
                entries.append(override_map.get(key, e))
        for e in override.get(event, []):
            key = _hook_key(e)
            if key not in seen:
                seen.add(key)
                entries.append(e)
        merged[event] = entries
    return merged


_RUNNER_KEYS = frozenset({
    "args", "bypass", "cadence", "on_outcome", "picker", "post_hooks", "pre_hooks", "skill",
    "target_repo",
})
_PICKER_KEYS = frozenset({
    "label", "score_by", "state", "type",
})
_BYPASS_KEYS = frozenset({
    "block_on", "on_bypass", "risk_classifier",
})


def _coerce_autonomous_runner(
    raw: dict | None, bot_name: str
) -> AutonomousRunnerConfig | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(
            f"bot '{bot_name}': autonomous_runner must be a mapping, got {type(raw).__name__}"
        )
    for required in ("skill", "cadence", "target_repo"):
        if not raw.get(required):
            raise ValueError(
                f"bot '{bot_name}': autonomous_runner missing required field '{required}'"
            )

    picker = None
    if raw.get("picker"):
        p = raw["picker"]
        picker = AutonomousRunnerPicker(
            type=p.get("type", "github_issues"),
            label=p.get("label"),
            state=p.get("state", "open"),
            score_by=p.get("score_by", "recency"),
        )

    bypass = None
    if raw.get("bypass"):
        b = raw["bypass"]
        bypass = AutonomousRunnerBypass(
            risk_classifier=b.get("risk_classifier", "structural_vs_mechanical"),
            block_on=list(b.get("block_on") or ["structural"]),
            on_bypass=b.get("on_bypass", "comment_and_label"),
        )

    return AutonomousRunnerConfig(
        skill=raw["skill"],
        cadence=raw["cadence"],
        target_repo=raw["target_repo"],
        args=raw.get("args", "") or "",
        picker=picker,
        bypass=bypass,
        pre_hooks=list(raw.get("pre_hooks") or []),
        post_hooks=list(raw.get("post_hooks") or []),
        on_outcome=dict(raw.get("on_outcome") or {}),
    )


def _strict_bool(label: str, value: object) -> bool:
    """Arming-knob boolean: only a real YAML bool passes (#904 M1 precedent).

    The loose bool() coercion the cosmetic knobs use would arm on any typo —
    a YAML string is truthy — and a silently armed knob is the
    no-silent-switches failure exactly."""
    if not isinstance(value, bool):
        raise ValueError(
            f"{label} must be a YAML boolean, got {value!r} — "
            "an arming knob must not switch on via a typo"
        )
    return value


_BRIEF_KEYS = frozenset({"on_start"})


def _parse_brief(raw: Any) -> bool:
    """Parse the bot-level ``brief:`` stanza (#904 M1) to its arming bool.

    STRICT on purpose: this knob arms runtime behavior (a composed SessionStart
    hook), and the loose ``bool()`` coercion the cosmetic knobs use would arm it
    on any typo — ``on_start: tue`` is a YAML *string*, truthy under ``bool()``,
    and a silently armed knob is the no-silent-switches failure exactly. Only a
    real YAML boolean arms; anything else is a parse error naming the value.
    """
    raw = _shaped("brief", raw, dict, "{on_start: true}")
    return _strict_bool("'brief.on_start'", raw.get("on_start", False))


_ISOLATION_KEYS = ("shared_config", "exempt")


def _parse_isolation(defaults_raw: Any, bot_raw: Any, name: str) -> IsolationConfig:
    """Parse ``isolation:`` from ``defaults:`` and ``bots.<name>:`` (#1665).

    ``shared_config`` arms deny rules, so it is STRICT (a YAML boolean or an
    error, the ``brief.on_start`` rule), and the bot's value wins over the
    fleet's. ``exempt`` is the union of both tiers. Every key and every
    exemption must be one that ships: a typo silently ignored would leave a
    bot denied with nothing to say why, and one silently honoured is worse."""
    from .isolation import EXEMPTIONS

    shared = False
    exempt: set[str] = set()
    for where, raw in (
        ("defaults.isolation", defaults_raw),
        (f"bots.{name}.isolation", bot_raw),
    ):
        if raw is None:
            continue
        raw = _shaped(f"'{where}'", raw, dict, "{shared_config: true}")
        unknown = sorted(shown_key(k) for k in raw if k not in _ISOLATION_KEYS)
        if unknown:
            raise ValueError(
                f"'{where}': unknown key(s) {', '.join(unknown)} — accepted:"
                f" {', '.join(_ISOLATION_KEYS)}"
            )
        if "shared_config" in raw:
            shared = _strict_bool(f"'{where}.shared_config'", raw["shared_config"])
        for item in _shaped(f"'{where}.exempt'", raw.get("exempt"), list,
                            "[account_config]"):
            if not isinstance(item, str) or item not in EXEMPTIONS:
                raise ValueError(
                    f"'{where}.exempt': unknown exemption {item!r} — accepted:"
                    f" {', '.join(sorted(EXEMPTIONS))} (an exemption only ever"
                    " restores a read)"
                )
            exempt.add(item)
    return IsolationConfig(shared_config=shared, exempt=frozenset(exempt))


def _parse_enum(label: str, value: str | None, known: frozenset[str]) -> str | None:
    """Validate a string field against a known set. Returns value or raises."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(
            f"Invalid {label} {value!r}: expected a string. "
            f"Must be one of: {', '.join(sorted(known))}"
        )
    if value not in known:
        suggestion = closest_match(value, known)
        hint = f" Did you mean '{suggestion}'?" if suggestion else ""
        raise ValueError(
            f"Invalid {label} '{value}'.{hint} "
            f"Must be one of: {', '.join(sorted(known))}"
        )
    return value


def _select_bot_scalar(raw: dict, defaults: dict, key: str, fallback=None) -> tuple[Any, str]:
    """The presence-based scalar choice shared by coercion and provenance."""
    if key in raw:
        return raw[key], "bot"
    if key in defaults:
        return defaults[key], "fleet.defaults"
    return fallback, "built_in"


def _parse_strict_mapping(raw: Any, where: str, fields: dict[str, Callable[[str, Any], Any]]) -> dict:
    """Parse only fields this tier sets; null inherits from the next tier."""
    if raw is None:
        return {}
    raw = _shaped(f"'{where}'", raw, dict, "{" + next(iter(fields)) + ": …}")
    unknown = sorted(shown_key(k) for k in raw if k not in fields)
    if unknown:
        raise ValueError(f"'{where}': unknown key(s) {', '.join(unknown)} — accepted: {', '.join(fields)}")
    return {k: parse(f"{where}.{k}", raw[k]) for k, parse in fields.items() if raw.get(k) is not None}


def _parse_skill_overrides(defaults_raw: Any, bot_raw: Any, name: str) -> dict[str, str]:
    """``skill_overrides``, merged per skill: built-in, then fleet ``defaults:``,
    then the bot, so a fleet that sets one skill keeps the default for the rest."""
    merged = dict(DEFAULT_SKILL_OVERRIDES)
    states = ", ".join(sorted(SKILL_OVERRIDE_STATES))
    for where, layer in (("defaults.skill_overrides", defaults_raw),
                         (f"bots.{name}.skill_overrides", bot_raw)):
        if layer is None:
            continue
        if not isinstance(layer, dict):
            raise ValueError(f"'{where}' must be a mapping of skill name to one of: {states}")
        for skill, state in layer.items():
            if not isinstance(skill, str) or not skill:
                raise ValueError(f"'{where}': a skill name must be a non-empty string, not {skill!r}")
            if isinstance(state, bool) or state is None:
                raise ValueError(f"'{where}.{skill}': YAML read {state!r}, not a state; quote "
                                 f"one of: {states} (a bare on or off reads as a boolean)")
            merged[skill] = _parse_enum(f"{where}.{skill}", state, SKILL_OVERRIDE_STATES)
    return merged


def _parse_auto_compact_window(raw: dict, defaults: dict, name: str) -> str | int:
    """``auto_compact_window``: "auto", or a whole number of tokens Claude Code
    accepts (100000 to 1000000). Claude Code drops any other value without a word,
    which would bring back the offer the default blocks (#1388)."""
    value, source = _select_bot_scalar(raw, defaults, "auto_compact_window", DEFAULT_AUTO_COMPACT_WINDOW)
    if value == "auto":
        return "auto"
    if (isinstance(value, bool) or not isinstance(value, int)
            or not AUTO_COMPACT_WINDOW_MIN <= value <= AUTO_COMPACT_WINDOW_MAX):
        where = ("defaults.auto_compact_window" if source == "fleet.defaults"
                 else f"bots.{name}.auto_compact_window")
        raise ValueError(
            f"'{where}' must be \"auto\" or a whole number of tokens from "
            f"{AUTO_COMPACT_WINDOW_MIN} to {AUTO_COMPACT_WINDOW_MAX}, not {value!r}")
    return value


def _merge_fieldwise(cls, defaults_raw: Any, bot_raw: Any, name: str, key: str, fields: dict):
    """Bot over defaults over built-in, independently for each field."""
    return cls(**{**_parse_strict_mapping(defaults_raw, f"defaults.{key}", fields),
                  **_parse_strict_mapping(bot_raw, f"bots.{name}.{key}", fields)})


_CLAUDNA_FIELDS = {
    "session_summary": lambda where, v: _strict_bool(f"'{where}'", v),
    "harvest": lambda where, v: _strict_bool(f"'{where}'", v),
    "precompact_reflect": lambda where, v: _strict_bool(f"'{where}'", v),
}
_STRICT_MAPPING_FIELDS: dict[str, dict] = {"claudna": _CLAUDNA_FIELDS}


def _check_claudna(cfg: ClaudnaConfig, where: str) -> ClaudnaConfig:
    if cfg.harvest is True and cfg.session_summary is False:
        raise ValueError(f"'{where}': claudna.harvest: true needs session_summary unset or true — "
                         "clauDNA's gate never summarizes a bot on harvest alone")
    return cfg


#: The longest shown name of a team and of a bot, in characters.
TEAM_SHOWN_MAX = 60
BOT_SHOWN_MAX = 40


def _display_name(where: str, raw: Any, most: int) -> str | None:
    """``display_name``: the name a person gave, in any script. People see it and the team's bots are told it; it is
    never a key, a path or a command."""
    if raw is None:
        return None
    text = _shaped(f"{where}: display_name", raw, str, "Zoë").strip()
    if len(text) > most or has_hidden(text) or not something_to_see(text):
        raise ValueError(f"{where}: display_name must be one line of 1 to {most} characters that can be seen")
    return text


#: The mark of an offered bot, such as ``cast.kay``.
MADE_FROM_RE = re.compile(r"[a-z][a-z0-9.-]{0,39}")


def _made_from(raw: Any, *, bot: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not MADE_FROM_RE.fullmatch(raw):
        raise ValueError(f"bot '{bot}': made_from must be 1 to 40 lowercase letters, digits, dots or hyphens, "
                         "the first a letter (e.g. cast.kay)")
    return raw


def _bot_role(raw: Any, *, bot: str) -> str | None:
    """A bot's own ``role`` line. It ends up in public text, on one line of it."""
    role = _shaped(f"bot '{bot}': role", raw, str, "reviewer").strip()
    if not role.isprintable():
        raise ValueError(f"bot '{bot}': role must be one line of text (e.g. reviewer)")
    return role or None


_TELEGRAM_KEYS = frozenset({
    "chat_id", "handle", "require_mention", "token_env",
})
# The stanza keys that `defaults:` passes on to every bot, and those read on a bot only.
_PASSED_ON_KEYS = frozenset({
    "account", "account_connectors", "agent_cli", "auto_compact_window", "brief", "channels",
    "claudna", "claudna_version", "claudosseum_tenant_id", "claudron_session_loop",
    "claudron_vault_path", "connectors", "credential_sources", "dangerously_skip_permissions",
    "disable_nonessential_traffic", "effort", "expertise", "external_paths", "extra_flags",
    "git_credentials", "github_app", "guardrails", "heavy_slot", "hooks", "integrations",
    "isolation", "lessons", "mcp", "mission", "model", "model_strategy", "mounts", "observability",
    "permission_mode", "permissions", "post_actions", "preferred_notif_channel",
    "prefers_reduced_motion", "principles", "projects", "prompt_suggestions", "protocols",
    "public_write_guard", "remote_control", "resources", "sandbox", "scope", "secret_files",
    "skill_overrides", "skills", "skip_auto_permission_prompt",
    "skip_dangerous_mode_permission_prompt", "spinner_tips_enabled", "telegram", "tool_permissions",
    "tools",
})
_BOT_ONLY_KEYS = frozenset({
    "autonomous_runner", "briefing", "display_name", "env", "made_from", "manages", "name",
    "persona", "reports_to", "role", "startup_prompt", "system_defaults", "voice",
})
_BOT_KEYS = _PASSED_ON_KEYS | _BOT_ONLY_KEYS
# `jobs` is read by the composer, from the merged defaults.
_DEFAULTS_KEYS = _PASSED_ON_KEYS | {"jobs"}


def _selected_cli(raw: dict, defaults: dict) -> str:
    # An explicit null selects the built-in CLI. Validate every other
    # value, including false and the empty string, before choosing defaults.
    value, _ = _select_bot_scalar(raw, defaults, "agent_cli")
    return _parse_enum("agent_cli", value, KNOWN_AGENT_CLIS) or "claude"


def _coerce_bot(name: str, raw: dict[str, Any], defaults: dict[str, Any]) -> BotConfig:
    raw = raw or {}
    for whose, place, written in (
        ("fleet defaults", "fleet.defaults.secret_files", defaults.get("secret_files")),
        (f"bot '{name}'", f"bots.{name}.secret_files", raw.get("secret_files")),
    ):
        if written and not isinstance(written, dict):
            raise NoMappingError(whose, place, "file paths", written)
    env, env_refusal = raw.get("env", {}) or {}, None
    if not isinstance(env, dict):
        # Loading goes on: `config validate`, `config explain` and composing say it.
        env, env_refusal = {}, str(NoMappingError(f"bot '{name}'", f"bots.{name}.env", "values", env))
    tg_defaults = defaults.get("telegram", {}) or {}
    tg_bot = raw.get("telegram", {}) or {}
    tg_raw = {**tg_defaults, **tg_bot}
    # Each tier's token_env is checked where it is written, so a mistake in fleet
    # defaults is not reported against a bot that only inherited it (#2972).
    _check_token_env(tg_defaults.get("token_env"), where="fleet defaults")
    _check_token_env(tg_bot.get("token_env"), where=f"bot '{name}'")

    # `expertise` accepts a list or a single string. Required field.
    # Backwards-compat: accept `persona:` for one or two more refactor cycles.
    expertise_raw = raw.get("expertise") or raw.get("persona")
    if raw.get("persona") and not raw.get("expertise"):
        log.warning(
            "bot '%s': 'persona' is deprecated, use 'expertise' (a list) instead", name
        )
    if not expertise_raw:
        raise ValueError(f"bot '{name}': missing required field 'expertise'")

    def _bool(key: str, fallback: bool) -> bool:
        return bool(_select_bot_scalar(raw, defaults, key, fallback)[0])

    def _role_bool(key: str) -> bool | None:
        """`_bool` without a fixed fallback: unset stays None for FleetConfig's
        role default. Presence-based like `_bool`, so `config explain` names
        the same source the loader used."""
        value, source = _select_bot_scalar(raw, defaults, key)
        return None if source == "built_in" else bool(value)

    def _str(key: str, fallback: str) -> str:
        return str(_select_bot_scalar(raw, defaults, key, fallback)[0])

    def _tristate(key: str) -> bool | None:
        """Presence-based tri-state: an explicit *non-null* bot/fleet value wins,
        else None — the unset sentinel the composer resolves to its vault-presence
        default (unlike `_bool`, which collapses unset to a fixed fallback). A
        YAML null (`key:` with no value) is treated as unset, not False, so a bare
        key never silently disables a vault-wired loop (the sibling string fields
        like `claudron_vault_path` fall through on null the same way)."""
        inherited = defaults.get(key)
        if inherited is not None:
            inherited = _strict_bool(f"fleet defaults '{key}'", inherited)
        if raw.get(key) is not None:
            return _strict_bool(f"bot '{name}' '{key}'", raw[key])
        return inherited

    selected_cli = _selected_cli(raw, defaults)
    own_connectors = _connectors_of(raw, where=f"bot '{name}'")
    team_connectors = _connectors_of(defaults, where="fleet defaults")
    return _one_github_login(BotConfig(
        bot_id=name,
        name=raw.get("name", name),
        expertise=_merge_lists(
            _as_list(defaults.get("expertise")), _as_list(expertise_raw)
        ),
        display_name=_display_name(f"bot '{name}'", raw.get("display_name"), BOT_SHOWN_MAX),
        made_from=_made_from(raw.get("made_from"), bot=name),
        role=_bot_role(raw.get("role"), bot=name),
        voice=raw.get("voice"),
        mission=raw.get("mission") or defaults.get("mission"),
        reports_to=raw.get("reports_to"),
        manages=_as_list(raw.get("manages")) or None,
        scope=_coerce_scope(raw.get("scope") or defaults.get("scope")),
        git_credentials={
            **_parse_git_credentials(
                defaults.get("git_credentials"), where="fleet defaults"
            ),
            **_parse_git_credentials(raw.get("git_credentials"), where=f"bot '{name}'"),
        },
        github_app=_merge_github_app(
            defaults.get("github_app"), raw.get("github_app"), bot_name=name
        ),
        credential_sources={
            **_parse_credential_sources(
                defaults.get("credential_sources"), where="fleet defaults"
            ),
            **_parse_credential_sources(
                raw.get("credential_sources"), where=f"bot '{name}'"
            ),
        },
        model_strategy=_coerce_model_strategy(
            raw.get("model_strategy") or defaults.get("model_strategy")
        ),
        account=_select_bot_scalar(raw, defaults, "account", "default")[0],
        model=_select_bot_scalar(raw, defaults, "model")[0],
        effort=_parse_enum(
            "effort", _select_bot_scalar(raw, defaults, "effort")[0], KNOWN_EFFORTS
        ),
        agent_cli=selected_cli,
        retired_keys={
            key: raw[key] for key in (*_RETIRED_BOT_KEYS, *_RETIRED_BOT_NOTES) if key in raw
        },
        remote_control=_role_bool("remote_control"),
        account_connectors=_tristate("account_connectors"),
        dangerously_skip_permissions=_bool("dangerously_skip_permissions", False),
        permission_mode=_parse_enum(
            "permission_mode",
            raw.get("permission_mode") or defaults.get("permission_mode"),
            VALID_PERMISSION_MODES,
        ),
        skip_auto_permission_prompt=_bool("skip_auto_permission_prompt", True),
        skip_dangerous_mode_permission_prompt=_bool(
            "skip_dangerous_mode_permission_prompt", True
        ),
        prompt_suggestions=_bool("prompt_suggestions", False),
        disable_nonessential_traffic=_bool("disable_nonessential_traffic", True),
        spinner_tips_enabled=_bool("spinner_tips_enabled", False),
        preferred_notif_channel=_str(
            "preferred_notif_channel", "notifications_disabled"
        ),
        prefers_reduced_motion=_bool("prefers_reduced_motion", True),
        skill_overrides=_parse_skill_overrides(
            defaults.get("skill_overrides"), raw.get("skill_overrides"), name
        ),
        auto_compact_window=_parse_auto_compact_window(raw, defaults, name),
        # Only Claude gets its stock Telegram plugin. Keep explicit and
        # inherited channels (including []) for validation by the provider.
        channels=_as_list(_select_bot_scalar(
            raw, defaults, "channels", "plugin:telegram@claude-plugins-official" if selected_cli == "claude" else []
        )[0]),
        extra_flags=_merge_lists(defaults.get("extra_flags"), raw.get("extra_flags")),
        skills=_merge_lists(defaults.get("skills"), raw.get("skills")),
        connectors=_merge_connectors(team_connectors, own_connectors),
        # The bot's own ONLY — `defaults` is the fleet-attached half by
        # definition, and including it would make every bot claim every piece
        # of fleet equipment as its own. Nor does a line count that gives the bot
        # no more than a login, with or without the guide from `defaults`.
        bot_attached_equipment=frozenset(
            entry.name.split("/")[-1] for entry in own_connectors
            if not entry.login or entry.guide and entry.name not in {one.name for one in team_connectors}),
        guardrails=_merge_lists(defaults.get("guardrails"), raw.get("guardrails")),
        protocols=_merge_lists(defaults.get("protocols"), raw.get("protocols")),
        principles=_merge_lists(defaults.get("principles"), raw.get("principles")),
        permissions=_merge_lists(defaults.get("permissions"), raw.get("permissions")),
        resources=_merge_lists(defaults.get("resources"), raw.get("resources")),
        lessons=_merge_lists(defaults.get("lessons"), raw.get("lessons")),
        post_actions=_merge_lists(
            defaults.get("post_actions"), raw.get("post_actions")
        ),
        sandbox=_merge_sandbox(
            _coerce_sandbox(defaults.get("sandbox")),
            _coerce_sandbox(raw.get("sandbox")),
        ),
        tools=_merge_tool_lists(
            _parse_tools_list(defaults.get("tools"), where="defaults"),
            _parse_tools_list(raw.get("tools"), where=f"bot '{name}'"),
        ),
        tool_permissions=_merge_tool_permissions(
            _coerce_tool_permissions(defaults.get("tool_permissions")),
            _coerce_tool_permissions(raw.get("tool_permissions")),
        ),
        hooks=_merge_hooks_dedup(
            _coerce_hooks(defaults.get("hooks")),
            _coerce_hooks(raw.get("hooks")),
        ),
        observability=_merge_observability(
            _coerce_observability(defaults.get("observability")),
            _coerce_observability(raw.get("observability")),
        ),
        mounts={str(mount): target for mount, target in {**(defaults.get("mounts") or {}), **(raw.get("mounts") or {})}.items()},
        # A bot's own list replaces the fleet's, as `channels` does.
        projects=(_parse_projects(raw["projects"], f"bot '{name}'") if "projects" in raw
                  else _parse_projects(defaults.get("projects"), "fleet defaults")),
        env=env,
        env_refusal=env_refusal,
        secret_files={
            **(defaults.get("secret_files") or {}),
            **(raw.get("secret_files") or {}),
        },
        # Union defaults ∪ bot, each list validated on its own, so that a refusal
        # numbers an entry as it stands in the file. A list of {path, purpose}
        # mappings — not a dict — so it concatenates rather than dict-spreads.
        external_paths=list(dict.fromkeys([
            *parse_external_decls(defaults.get("external_paths") or [], where="defaults: "),
            *parse_external_decls(raw.get("external_paths") or [], where=f"bot '{name}': "),
        ])),
        telegram=TelegramConfig(
            handle=tg_raw.get("handle"),
            token_env=tg_raw.get("token_env") or None,  # empty is absent (#2972)
            require_mention=bool(tg_raw.get("require_mention", True)),
            chat_id=tg_raw.get("chat_id"),
        ),
        startup_prompt=raw.get("startup_prompt"),
        claudna_version=raw.get("claudna_version") or defaults.get("claudna_version"),
        claudron_vault_path=raw.get("claudron_vault_path")
        or defaults.get("claudron_vault_path"),
        claudron_session_loop=_tristate("claudron_session_loop"),
        claudosseum_tenant_id=raw.get("claudosseum_tenant_id")
        or defaults.get("claudosseum_tenant_id"),
        autonomous_runner=_coerce_autonomous_runner(raw.get("autonomous_runner"), name),
        briefing=_coerce_briefing(raw.get("briefing")),
        system_defaults=_coerce_bot_system_defaults(raw.get("system_defaults"), name),
        brief_on_start=_parse_brief(raw.get("brief", defaults.get("brief"))),
        heavy_slot=_strict_bool(
            "'heavy_slot'",
            raw.get("heavy_slot", defaults.get("heavy_slot", False)),
        ),
        public_write_guard=_strict_bool(
            "'public_write_guard'",
            raw.get("public_write_guard", defaults.get("public_write_guard", False)),
        ),
        claudna=_check_claudna(_merge_fieldwise(ClaudnaConfig, defaults.get("claudna"), raw.get("claudna"),
                                                name, "claudna", _CLAUDNA_FIELDS), f"bots.{name}"),
        isolation=_parse_isolation(
            defaults.get("isolation"), raw.get("isolation"), name
        ),
    ))


_SYSTEM_DEFAULTS_KEYS = frozenset({
    "enabled", "guardrails", "hooks", "observability", "protocols", "resources", "skills", "timers",
})


def _coerce_system_defaults(raw: Any) -> SystemDefaultsConfig:
    """Parse the ``fleet.system_defaults`` field.

    Accepts ``false`` (kill switch), ``true`` (all on), or a mapping
    with per-category booleans.
    """
    if raw is None or raw is True:
        return SystemDefaultsConfig()
    if raw is False:
        return SystemDefaultsConfig(enabled=False)
    if isinstance(raw, dict):
        return SystemDefaultsConfig(
            enabled=bool(raw.get("enabled", True)),
            hooks=bool(raw.get("hooks", True)),
            timers=bool(raw.get("timers", True)),
            observability=bool(raw.get("observability", True)),
            guardrails=bool(raw.get("guardrails", True)),
            protocols=bool(raw.get("protocols", True)),
            skills=bool(raw.get("skills", True)),
            resources=bool(raw.get("resources", True)),
        )
    return SystemDefaultsConfig()


_BOT_SYSTEM_DEFAULT_KEYS = ("skills", "hooks")


def _coerce_bot_system_defaults(raw: Any, bot_name: str) -> BotSystemDefaultsConfig:
    """Parse ``bots.<name>.system_defaults``: a mapping of the per-bot keys to
    YAML booleans. Refuses anything else by name, since the loose ``bool()``
    the fleet-wide mapping uses would read a typo or an unsupported key as a
    working opt-out."""
    if raw is None:
        return BotSystemDefaultsConfig()
    where = f"bot '{bot_name}': system_defaults"
    if not isinstance(raw, dict):
        raise ValueError(
            f"{where} must be a mapping such as {{skills: false}}, got {shown_shape(raw)}; "
            "the fleet-wide switches live under fleet.system_defaults"
        )
    unknown = sorted(shown_key(k) for k in set(raw) - set(_BOT_SYSTEM_DEFAULT_KEYS))
    if unknown:
        raise ValueError(
            f"{where} accepts only {', '.join(_BOT_SYSTEM_DEFAULT_KEYS)}, got {', '.join(unknown)}"
        )
    if "hooks" in raw and raw["hooks"] is not True:
        raise ValueError(f"{where}.hooks accepts only true to add package hooks. "
                         "Omit it to inherit the team's settings.")
    return BotSystemDefaultsConfig(
        skills=_strict_bool(f"{where}.skills", raw.get("skills", True)),
        hooks="hooks" in raw,
    )


def _resolve_system_yaml(pkg_dir: Path) -> Path | None:
    """Locate the package-owned system.yaml.

    Returns the path, or ``None`` when absent. Fails loud when a stale
    ``system_defaults.yaml`` lingers (the file was renamed to ``system.yaml``):
    silently ignoring it would drop every default hook / observability / job.
    """
    path = pkg_dir / "system.yaml"
    if path.is_file():
        return path
    stale = pkg_dir / "system_defaults.yaml"
    if stale.is_file():
        raise RuntimeError(
            f"{stale} is stale -- system defaults were renamed to system.yaml. "
            "Remove the old system_defaults.yaml."
        )
    return None


#: Why every torn read of system.yaml refuses instead of answering ``{}``.
#: One sentence, three raises -- the diagnosis differs (missing / unreadable /
#: empty) but the reason is identical, and two hand-typed copies of it had
#: already started to drift.
_SYSTEM_YAML_REFUSAL = (
    "this file is package-owned and every default job, hook, host job and boot "
    "policy comes from it. Refusing to compose from empty defaults: an empty "
    "result here is indistinguishable from a fleet that declared "
    "system_defaults: false, and would license deleting that fleet's composed "
    "job units."
)


def _load_system_defaults(_cache: dict = {}) -> dict:  # noqa: B006
    """Load system.yaml from the package directory (cached).

    **REFUSES rather than returning ``{}``** when the package's own system.yaml
    is absent or holds nothing (#1765 review). This file is package-owned, not
    operator config: there is no install in which "no system defaults" is a
    legitimate answer, so an empty return is always a torn read — and an empty
    dict is indistinguishable, three layers downstream, from a fleet that
    deliberately declared ``system_defaults: false``.

    That collapse had teeth. ``merged_defaults["jobs"]`` goes empty for any
    fleet with no fleet-level ``defaults.jobs`` of its own (the common case),
    ``compose_fleet_timers`` reads that as "this fleet composes no job timers",
    and the #1764 prune deletes every already-composed job unit for the fleet —
    a silent data-source failure licensing a wholesale delete, which is exactly
    what #1146 rules out. **Measured, and the route is real rather than
    theoretical: a built wheel shipped NO system.yaml at all** (it was missing
    from ``package-data``, fixed in the same change), so every non-editable
    install produced this state on its first generate.

    Loudness here mirrors :func:`_resolve_system_yaml`'s existing RuntimeError
    for the adjacent stale-rename case — the rarer failure was already loud
    while the likelier one, nothing there at all, was silent. The locator keeps
    returning ``None`` (one caller legitimately asks "is there one?"); it is the
    LOADER, whose job is to hand back defaults, that must not hand back a void
    dressed as data. Nothing is cached on refusal, so a repaired install works
    on the next call rather than inheriting a poisoned cache.
    """
    if "data" not in _cache:
        path = _resolve_system_yaml(Path(__file__).parent)
        if path is None:
            raise RuntimeError(
                f"{Path(__file__).parent / 'system.yaml'} is missing -- "
                f"{_SYSTEM_YAML_REFUSAL} Likely an incomplete or non-editable "
                "install, or a pull interrupted mid-write; reinstall the "
                "package from its pinned release artifact."
            )
        try:
            with path.open() as f:
                data = yaml.safe_load(f) or {}
        except (OSError, yaml.YAMLError) as exc:
            # Present but unreadable or unparseable. Named like its siblings on
            # purpose: a bare OSError here would be the one torn-read path that
            # escapes without the diagnosis the other two give.
            raise RuntimeError(
                f"{path} could not be read ({exc.__class__.__name__}: {exc}) -- "
                f"{_SYSTEM_YAML_REFUSAL} Check the file's permissions and that "
                "it holds valid YAML."
            ) from exc
        if not isinstance(data, dict) or not data:
            raise RuntimeError(
                f"{path} is empty or parses to nothing (expected a nonempty mapping) -- "
                f"{_SYSTEM_YAML_REFUSAL} Likely a truncated write or a corrupted "
                "checkout; restore the file or reinstall the package."
            )
        _cache["data"] = data
    return _cache["data"]


#: Names a different host override file (the test suite points it at nothing,
#: so the suite never reads the operator's real one).
HOST_OVERRIDE_ENV = "CLAUDLOBBY_HOST_SYSTEM_YAML"
_HOST_UNIT_PREFIX = "claudlobby"
_HOST_UNIT_PREFIX_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,47}")


def host_override_path() -> Path:
    """Where THIS host's override of ``host.jobs`` lives (#1251).

    ``~/.config/claudlobby/system.yaml`` -- the directory the GitHub App config
    already uses (``github_app_conf_path`` in lib-common.sh) -- unless
    ``$CLAUDLOBBY_HOST_SYSTEM_YAML`` names another file. It sits outside every
    tracked tree on purpose: host-local state inside the install makes the tree
    dirty, and a pull then has to carry it or refuse.
    """
    named = os.environ.get(HOST_OVERRIDE_ENV)
    return Path(named) if named else Path.home() / ".config" / "claudlobby" / "system.yaml"


#: ``unit: updater`` in ``host.jobs``: the end of an update puts this one in (``update_job``), not the composer.
_UPDATER_UNIT = "updater"


def load_host_jobs() -> dict:
    """Return the jobs of ``host.jobs`` the composer makes a unit of, with THIS host's override applied."""
    return composed_host_jobs(load_all_host_jobs())


def composed_host_jobs(jobs: dict) -> dict:
    """The jobs the composer makes a unit of. An update stops each of those and moves its unit away, so the
    one that tells people of an update that was cut off can't be among them."""
    return {name: cfg for name, cfg in jobs.items() if cfg.get("unit") != _UPDATER_UNIT}


def load_all_host_jobs() -> dict:
    """Return ``host.jobs`` from system.yaml, with THIS host's override applied.

    Host jobs are host-global singletons (one instance per host, default
    ``claudlobby-<name>`` unit identity) and deliberately bypass the fleet
    defaults merge -- a fleet does not override platform equipment. A host
    does, through ``host_override_path()``; every reader of host jobs comes
    through here, so the override is applied here and not in
    ``_load_system_defaults``, whose other caller (``load_fleet``) reads only
    ``defaults`` and should not stop on a host-local file it never uses.
    """
    packaged = (_load_system_defaults().get("host") or {}).get("jobs") or {}
    return _apply_host_override(packaged, host_override_path())


def load_host_unit_prefix() -> str:
    """Validated native namespace for this host's singleton jobs."""
    return _read_host_override(host_override_path())[1]


def host_unit_name(name: str, *, prefix: str | None = None) -> str:
    """One native label codec for host jobs, preserving the shipped default."""
    prefix = load_host_unit_prefix() if prefix is None else prefix
    if not isinstance(prefix, str) or not _HOST_UNIT_PREFIX_RE.fullmatch(prefix):
        raise RuntimeError("host.unit_prefix must be 1-48 ASCII letters, digits or hyphens, starting with a letter")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", name):
        raise RuntimeError(f"invalid host job name {name!r}")
    return f"{prefix}-{name}"


def _read_host_override(path: Path) -> tuple[dict, str]:
    if not path.is_file():
        return {}, _HOST_UNIT_PREFIX
    with path.open() as f:
        return _parse_host_override(path, f)


def _parse_host_override(path: Path, f: TextIO | str) -> tuple[dict, str]:
    """Validate the host override identically from an open file or its captured text."""
    where = f"{path} (this host's override of system.yaml host)"
    try:
        override = yaml.safe_load(f) or {}
    except yaml.YAMLError as exc:
        raise RuntimeError(f"{where} does not parse: {shown_error(exc)}") from exc
    host = override.get("host") or {} if isinstance(override, dict) else None
    if not (isinstance(host, dict) and set(override) <= {"host"}
            and set(host) <= {"jobs", "unit_prefix"}):
        raise RuntimeError(f"{where}: only host.jobs and host.unit_prefix are read")
    prefix = host.get("unit_prefix", _HOST_UNIT_PREFIX)
    if not isinstance(prefix, str) or not _HOST_UNIT_PREFIX_RE.fullmatch(prefix):
        raise RuntimeError(f"{where}: host.unit_prefix must be 1-48 ASCII letters, digits or hyphens, starting with a letter")
    jobs = host.get("jobs") or {}
    if not isinstance(jobs, dict):
        raise RuntimeError(f"{where}: host.jobs must map job names to their fields")
    return jobs, prefix


_HOST_JOB_TIMING_FIELDS = frozenset({"schedule", "interval", "startup_delay", "persistent", "randomized_delay"})


def host_jobs_snapshot(path: Path, content: bytes | None, *, published_times=None) -> tuple[dict, str]:
    """Apply one captured override to every job, including the updater's own."""
    packaged = (_load_system_defaults().get("host") or {}).get("jobs") or {}
    if published_times is not None:
        # A calendar schedule and an interval are alternatives. Keep the original
        # timing fields as a group, before applying the host's own overrides.
        packaged = dict(packaged)
        for name, timing in published_times.items():
            if name == "update-restart-notice" and timing is None:
                packaged.pop(name, None)
            elif name in packaged and isinstance(timing, dict) and timing.keys() <= _HOST_JOB_TIMING_FIELDS:
                packaged[name] = {k: v for k, v in packaged[name].items() if k not in _HOST_JOB_TIMING_FIELDS} | timing
            else:
                raise RuntimeError("cannot verify published host schedules")
    text = (content or b"").decode(locale.getpreferredencoding(False))
    override = _parse_host_override(path, text)
    return _apply_host_override(packaged, path, override=override), override[1]


def _apply_host_override(packaged: dict, path: Path, *, override=None) -> dict:
    """Overlay the override's ``host.jobs`` onto *packaged*, per job and per field.

    The override names only what it changes. A job it does not name keeps its
    packaged config, and a field it does not name keeps its packaged value. A
    wholesale replacement would let an override that arms one job drop every
    other host job, and with them the schedules and enroll states the host
    runs on. Packaged jobs carry no nested mappings, so a field is the unit.

    The file is written by hand, outside review, so a shape this cannot apply
    is refused (RuntimeError naming the file) rather than skipped: a skipped
    pause re-enrolls the job it paused. That covers a field no host job has (a
    misspelt ``enrol`` would otherwise be merged and read by nothing) and an
    ``enroll`` that is not a boolean: the composer enrolls a timer on anything
    but a literal False, so ``enroll: "false"`` would enroll the job while the
    switch table reported it off. A job this install does not ship is logged
    and ignored, not refused: the file outlives the install it was written
    against, and a pull that retires a job must not stop every host-timers run.
    """
    where = f"{path} (this host's override of system.yaml host.jobs)"
    jobs, prefix = _read_host_override(path) if override is None else override
    names = [host_unit_name(name, prefix=prefix) for name in packaged]
    if len(set(names)) != len(names):
        raise RuntimeError(f"{where}: host unit labels collide")
    fields_known = {"enroll"}.union(*(cfg.keys() for cfg in packaged.values()))
    merged = {name: dict(cfg) for name, cfg in packaged.items()}
    for name, fields in jobs.items():
        if name not in packaged:
            near = difflib.get_close_matches(str(name), packaged, n=1)
            log.warning("%s: host.jobs.%s is not a job this install ships -- ignored%s",
                        where, shown_key(name), f" (did you mean {near[0]}?)" if near else "")
            continue
        if not isinstance(fields, dict):
            raise RuntimeError(f"{where}: host.jobs.{name} must map fields to values")
        unknown = sorted(map(shown_key, set(fields) - fields_known))
        if unknown:
            raise RuntimeError(f"{where}: host.jobs.{name}: no host job has such a field: {', '.join(unknown)}")
        if "enroll" in fields and not isinstance(fields["enroll"], bool):
            raise RuntimeError(f"{where}: host.jobs.{name}.enroll must be true or false, got {shown_shape(fields['enroll'])}")
        if _UPDATER_UNIT in (packaged[name].get("unit"), fields.get("unit")) and set(fields) - {"enroll"}:
            raise RuntimeError(f"{where}: host.jobs.{name}: the updater's own unit has one setting, enroll, and no "
                               "other job can become one")
        merged[name].update(fields)
    return merged


def load_host_boot() -> dict:
    """Return ``host.boot`` from system.yaml (``{}`` when absent).

    Boot policy is host-scoped exactly like ``host.jobs`` above -- one set
    of admission/timeout values per host, not layered per fleet -- so this
    mirrors ``load_host_jobs`` rather than flowing through the fleet
    defaults merge. See ``claudlobby.boot`` for what these values become.
    """
    return (_load_system_defaults().get("host") or {}).get("boot") or {}


def _shallow_merge(base: dict | None, override: dict | None) -> dict:
    """Shallow dict merge by key -- override wins on collision."""
    return {**(base or {}), **(override or {})}


def _merge_system_into_defaults(system: dict, defaults: dict) -> dict:
    """Merge system defaults under fleet defaults. Fleet defaults win."""
    merged = {}
    all_keys = set(system) | set(defaults)

    for key in all_keys:
        sys_val = system.get(key)
        usr_val = defaults.get(key)

        if key == "hooks":
            merged[key] = _merge_hooks_dedup(sys_val or {}, usr_val or {})
        elif key == "jobs":
            # Merge by job-name; sibling jobs are preserved (not hook-style
            # dedup). Within a job, fleet fields overlay the system entry
            # (field-level spread) so a one-line toggle like
            # `weekly-worker-restart: { enroll: true }` opts in without
            # re-declaring the job's script/schedule.
            merged_jobs = dict(sys_val or {})
            for jname, jval in (usr_val or {}).items():
                base = merged_jobs.get(jname)
                if isinstance(base, dict) and isinstance(jval, dict):
                    merged_jobs[jname] = _shallow_merge(base, jval)
                else:
                    merged_jobs[jname] = jval
            merged[key] = merged_jobs
        elif key == "observability":
            merged[key] = _shallow_merge(sys_val, usr_val)
        elif usr_val is not None:
            merged[key] = usr_val
        else:
            merged[key] = sys_val

    return merged


class EmptyFleetConfigError(ValueError):
    """fleet.yaml holds no YAML document: zero bytes, whitespace or comments (#2267).

    Carries only the path and the byte count, which hold no authored value.
    """

    def __init__(self, path: Path, size: int):
        self.path, self.size = path, size
        super().__init__(f"{path}: fleet configuration holds no YAML document ({size} bytes)")


class NoMappingError(ValueError):
    """``env:`` or ``secret_files:`` in fleet.yaml is written as no mapping.

    The sentence holds the place and the kind of what was written, never a value.
    """

    def __init__(self, whose: str, place: str, held: str, written: object):
        super().__init__(f"{whose}: {place} — a mapping of names to {held} is needed: {shown_shape(written)}")


def load_fleet(fleet_yaml: Path, *, projects_yaml: Path | None = None) -> tuple[FleetConfig, dict]:
    """Parse fleet.yaml into a FleetConfig; returns (fleet, merged_defaults)."""
    if not fleet_yaml.is_file():
        raise FileNotFoundError(f"fleet.yaml not found at {fleet_yaml}")

    content = fleet_yaml.read_bytes()
    # Whitespace is judged on the bytes: PyYAML refuses a tab where no token may start.
    if not content.strip():
        raise EmptyFleetConfigError(fleet_yaml, len(content))
    # Decode as open() did, so a bad encoding stays a UnicodeDecodeError (a ValueError).
    text = content.decode(locale.getpreferredencoding(False))
    doubled: list[tuple[bool, str]] = []
    doc = _read_document(text, fleet_yaml.name, doubled)
    if doc is None and yaml.compose(text) is None:  # comments only; `---` or `null` is a document
        raise EmptyFleetConfigError(fleet_yaml, len(content))
    return _fleet_document(fleet_yaml, doc, lambda: load_projects(
        projects_yaml if projects_yaml is not None else fleet_yaml.parent / "projects.yaml", doubled), doubled)


_EXPLAIN_FLEET_SCALARS = frozenset({
    "name", "display_name", "service_prefix", "manager", "telegram_group_chat_id",
    "human_telegram_id", "mission", "mission_file",
})
_EXPLAIN_BOT_INHERITED_SCALARS = frozenset({
    "account", "model", "effort", "agent_cli", "remote_control", "dangerously_skip_permissions",
    "skip_auto_permission_prompt", "skip_dangerous_mode_permission_prompt",
    "prompt_suggestions", "disable_nonessential_traffic", "spinner_tips_enabled",
    "preferred_notif_channel", "prefers_reduced_motion", "auto_compact_window",
    "account_connectors",
})
_EXPLAIN_BOT_LOCAL_SCALARS = frozenset({"name", "display_name", "made_from", "role", "voice", "reports_to", "startup_prompt"})
# Inherited scalars whose built-in default follows the bot's role, which
# `fleet.manager` decides (FleetConfig.__post_init__).
_EXPLAIN_BOT_ROLE_DEFAULTS = frozenset({"remote_control"})
# Inherited scalars whose null means unset, so the next tier decides (_tristate).
_EXPLAIN_BOT_NULL_INHERITS = frozenset({"account_connectors"})


def scalar_config_origin(fleet_yaml: Path, merged_defaults: dict, field: str,
                         *, bot: str | None = None) -> tuple[str, str | None]:
    """Name the authored source of supported scalar fields; never return values.

    Scalars and registered strict-mapping subfields have known selection paths.
    Complex unions and composer-resolved defaults remain unsupported.
    """
    with fleet_yaml.open() as source:
        raw_fleet = yaml.safe_load(source)["fleet"]
    if bot is None:
        if field not in _EXPLAIN_FLEET_SCALARS:
            raise NotImplementedError
        return ("fleet", f"fleet.{field}") if field in raw_fleet else ("built_in", None)
    raw_bot = (raw_fleet.get("bots") or {}).get(bot) or {}
    if field in _EXPLAIN_BOT_INHERITED_SCALARS:
        if field in _EXPLAIN_BOT_NULL_INHERITS:
            raw_bot, merged_defaults = (
                {key: value for key, value in tier.items() if value is not None}
                for tier in (raw_bot, merged_defaults))
        _, source = _select_bot_scalar(raw_bot, merged_defaults, field)
        if source == "built_in" and field in _EXPLAIN_BOT_ROLE_DEFAULTS:
            if field == "remote_control" and _selected_cli(raw_bot, merged_defaults) != "claude":
                return "built_in", None
            return "role_default", "fleet.manager"
        if source == "fleet.defaults" and field not in (raw_fleet.get("defaults") or {}):
            source = "system_defaults"
        declaration = (f"fleet.bots.{bot}.{field}" if source == "bot" else
                       f"fleet.defaults.{field}" if source == "fleet.defaults" else
                       f"system.yaml.defaults.{field}" if source == "system_defaults" else None)
        return source, declaration
    if field in _EXPLAIN_BOT_LOCAL_SCALARS:
        if field in raw_bot:
            return "bot", f"fleet.bots.{bot}.{field}"
        return ("role_default", "fleet.manager") if field == "role" else ("built_in", None)
    head, dot, sub = field.partition(".")
    if dot and sub in _STRICT_MAPPING_FIELDS.get(head, {}):
        for source, mapping, declaration in (
            ("bot", raw_bot, f"fleet.bots.{bot}.{field}"),
            ("fleet.defaults", raw_fleet.get("defaults") or {}, f"fleet.defaults.{field}"),
        ):
            if (mapping.get(head) or {}).get(sub) is not None:
                return source, declaration
        return "built_in", None
    raise NotImplementedError


def load_fleet_snapshot(fleet_yaml: Path, fleet_content: bytes,
                        projects_content: bytes | None) -> tuple[FleetConfig, dict]:
    """Decode sealed active inputs with the same model/defaults as authoring.

    No mutable source is read. System defaults remain owned by the executing
    sealed package; callers must bind that package to the active plan.
    """
    return decode_fleet_snapshot(fleet_yaml, fleet_content, projects_content)[0]


def decode_fleet_snapshot(fleet_yaml: Path, fleet_content: bytes, projects_content: bytes | None):
    """Return the loaded model and its original document from a single parse.

    Host guards need declaration fields such as github.mention_allowlist that
    are intentionally absent from FleetConfig.
    """
    doubled: list[tuple[bool, str]] = []
    document = _read_document(fleet_content, fleet_yaml.name, doubled)
    projects = fleet_yaml.parent / "projects.yaml"
    model = _fleet_document(fleet_yaml, document, lambda: _project_document(
        projects, _read_document(projects_content, projects.name, doubled) if projects_content is not None else None),
        doubled)
    return model, document


_FLEET_KEYS = frozenset({
    "accounts", "bots", "defaults", "display_name", "external_hosts", "fleet_pulse", "github",
    "human_telegram_id", "manager", "mission", "mission_file", "name", "plugins", "service_prefix",
    "sweep", "system_defaults", "teams", "telegram_group_chat_id", "workstreams",
})
_TEAM_KEYS = frozenset({
    "manager", "workers",
})
# ``fleet.github`` is read by the composer (the public-write guard's allowlist).
_GITHUB_KEYS = frozenset({
    "mention_allowlist",
})

# A name is suggested only when it is this close: a looser guess misleads.
_NEAR_KEY = 0.8


def _unread(where: str, raw: Any, known: frozenset[str], left_alone: tuple[str, ...] = ()) -> list[str]:
    """One line for each key of a mapping that nothing reads. Never a value."""
    if not isinstance(raw, dict):
        return []
    lines = []
    for key in (k for k in raw if k not in known and k not in left_alone):
        shown = shown_key(key)
        near = closest_match(plain_start(key), known, cutoff=_NEAR_KEY)
        said = shown if shown == NOT_A_NAME else f"unknown key '{shown}'"
        lines.append(f"{where}: {said} is ignored" + (f" — did you mean '{near}'?" if near else ""))
    return lines


def _stanza_lines(where: str, stanza: Any, known: frozenset[str]) -> list[str]:
    """The unread keys of a bot's stanza, or of ``defaults:``, and of the blocks in it."""
    if not isinstance(stanza, dict):
        return []
    misplaced = [k for k in stanza if k in _BOT_KEYS and k not in known]
    lines = [f"{where}: '{k}' is read on a bot only, so it is ignored here" for k in misplaced]
    left_alone = (*misplaced, *_RETIRED_BOT_KEYS, *_RETIRED_BOT_NOTES, *_SILENT_BOT_KEYS)
    lines += _unread(where, stanza, known, left_alone)
    blocks = {
        "telegram": _TELEGRAM_KEYS, "sandbox": _SANDBOX_KEYS, "tool_permissions": _TOOL_PERMISSIONS_KEYS,
        "model_strategy": _MODEL_STRATEGY_KEYS, "observability": _OBSERVABILITY_KEYS,
        "briefing": _BRIEFING_KEYS, "brief": _BRIEF_KEYS, "autonomous_runner": _RUNNER_KEYS,
    }
    for key, keys in blocks.items():
        if key in known:
            retired = tuple(_RETIRED_OBSERVABILITY_KEYS) if key == "observability" else ()
            lines += _unread(f"{where}.{key}", stanza.get(key), keys, retired)
    runner = stanza.get("autonomous_runner") if "autonomous_runner" in known else None
    if isinstance(runner, dict):
        lines += _unread(f"{where}.autonomous_runner.picker", runner.get("picker"), _PICKER_KEYS)
        lines += _unread(f"{where}.autonomous_runner.bypass", runner.get("bypass"), _BYPASS_KEYS)
    return lines


def unknown_fleet_keys(doc: Any) -> list[str]:
    """The keys of a fleet.yaml document that nothing reads, one line each (#1807).

    A wrong shape is left to the parser, which refuses it. A map whose keys are
    names (``env``, ``mounts``, ``accounts``, ...) is not looked into, and nor is
    ``scope``, whose other keys are shown in the bot's instructions.
    """
    fleet = doc.get("fleet") if isinstance(doc, dict) else None
    if not isinstance(fleet, dict):
        return []
    # Any other top-level key may hold a YAML anchor, so only a fleet's own is named.
    lines = [f"'{k}:' is outside 'fleet:', so it is ignored" for k in doc if k in _FLEET_KEYS]
    lines += _unread("fleet", fleet, _FLEET_KEYS)
    for key, known in (("plugins", _PLUGINS_KEYS), ("system_defaults", _SYSTEM_DEFAULTS_KEYS),
                       ("sweep", _SWEEP_KEYS), ("fleet_pulse", _FLEET_PULSE_KEYS),
                       ("github", _GITHUB_KEYS)):
        lines += _unread(f"fleet.{key}", fleet.get(key), known)
    teams, bots = fleet.get("teams"), fleet.get("bots")
    for name, team in teams.items() if isinstance(teams, dict) else ():
        lines += _unread(f"fleet.teams.{shown_key(name)}", team, _TEAM_KEYS)
    lines += _stanza_lines("fleet.defaults", fleet.get("defaults"), _DEFAULTS_KEYS)
    for name, bot in bots.items() if isinstance(bots, dict) else ():
        lines += _stanza_lines(f"fleet.bots.{shown_key(name)}", bot, _BOT_KEYS)
    return lines


def _fleet_document(fleet_yaml: Path, doc, projects_reader, doubled=()) -> tuple[FleetConfig, dict]:
    """``projects_reader`` adds the doubled keys of projects.yaml to ``doubled``, so they are taken after it."""
    if not isinstance(doc, dict) or "fleet" not in doc:
        raise ValueError(f"{fleet_yaml}: top-level key 'fleet' missing")

    fleet = doc["fleet"]

    teams_raw = fleet.get("teams", {}) or {}
    teams = {}
    for team_name, team_def in teams_raw.items():
        if not isinstance(team_def, dict) or "manager" not in team_def:
            raise ValueError(f"team '{team_name}': missing required 'manager' field")
        teams[team_name] = TeamConfig(
            name=team_name,
            manager=team_def["manager"],
            workers=list(team_def.get("workers", []) or []),
        )

    defaults = fleet.get("defaults", {}) or {}

    # System defaults tier
    system_defaults_cfg = _coerce_system_defaults(fleet.get("system_defaults"))
    # Only ASK for the package defaults when this fleet actually consumes them.
    # The loader refuses a torn read rather than answering {} (#1765), and an
    # unconditional call here would take a fleet that declared
    # `system_defaults: false` down with a file it asked for nothing from --
    # breaking `status`, `validate` and `diff` on exactly the broken-install
    # host an operator is running them to diagnose. Host-scoped readers
    # (`load_host_jobs`, `load_host_boot`) keep calling it unconditionally,
    # correctly: no fleet flag can opt a HOST out of its own platform
    # equipment, so a torn read there must still be fatal.
    #
    # This cannot reopen the prune hole it was written for: with `enabled`
    # false the merged job set is empty BECAUSE the fleet said so, which is the
    # deliberate teardown `jobs_declaration_torn` is built to let through.
    raw_system = _load_system_defaults() if system_defaults_cfg.enabled else {}

    system_section = raw_system.get("defaults", {}) or {}
    if not system_defaults_cfg.enabled:
        effective_system: dict = {}
    else:
        effective_system = {}
        if system_defaults_cfg.hooks:
            effective_system["hooks"] = system_section.get("hooks", {})
        if system_defaults_cfg.observability:
            effective_system["observability"] = system_section.get("observability", {})
        if system_defaults_cfg.timers:
            # jobs flow through the defaults merge so fleet.yaml can override an
            # individual job by name; compose_fleet_timers reads merged["jobs"].
            effective_system["jobs"] = system_section.get("jobs", {})
    merged_defaults = _merge_system_into_defaults(effective_system, defaults)

    # Applied AFTER the system.yaml merge, and unioned rather than assigned.
    # fleet.yaml.seed ships a `defaults.guardrails` list, so every newly
    # seeded fleet supplies one — and the merge above replaces a fleet-set
    # key rather than combining it, which would drop these for exactly the
    # new fleets the default exists to protect. The defaults go AHEAD of the
    # fleet's own list. Opting out is `system_defaults.<type>: false`, visible
    # in fleet.yaml; declaring a list is not an opt-out and must not act as one.
    for key, enabled, registered in (
        ("guardrails", system_defaults_cfg.guardrails, DEFAULT_GUARDRAILS),
        ("resources", system_defaults_cfg.resources, DEFAULT_RESOURCES),
    ):
        if system_defaults_cfg.enabled and enabled:
            merged_defaults[key] = _merge_lists(registered, merged_defaults.get(key))

    bots = {
        bot_name: _coerce_bot(bot_name, bot_def, merged_defaults)
        for bot_name, bot_def in (fleet.get("bots", {}) or {}).items()
    }
    for bot_name, bot in bots.items():
        if bot.system_defaults.hooks:
            where = f"bot '{bot_name}': system_defaults.hooks"
            if bot.agent_cli != "claude":
                raise ValueError(f"{where} requests Claude Code hooks for {bot.agent_cli}. "
                                 "Omit this setting for the bot's native hooks.")
            if not system_defaults_cfg.enabled or not system_section.get("hooks"):
                raise ValueError(f"{where} requires enabled system defaults and the package hook definitions.")
            if not system_defaults_cfg.hooks:
                bot.hooks = _merge_hooks_dedup(system_section["hooks"], bot.hooks)
        bot.expertise = _defaults.with_lead_expertise(bot.expertise, manager=bot_name == fleet.get("manager"))

    # projects.yaml is the OVERRIDE, not the prerequisite: a fleet that never
    # wrote one still gets a registry derived from the repos its bots already
    # declare, so the check-in's `dispatch` action (which needs --project) is
    # available. Replacement, never a merge — see derive_projects.
    projects = projects_reader()
    projects_derived = not projects
    if projects_derived:
        projects = derive_projects(bots)
    else:
        projects = keep_git_projects(projects, bots)

    fleet_cfg = FleetConfig(
        name=fleet.get("name", "unnamed-fleet"),
        service_prefix=fleet.get("service_prefix", "claudlobby"),
        manager=fleet.get("manager"),
        telegram_group_chat_id=fleet.get("telegram_group_chat_id"),
        human_telegram_id=fleet.get("human_telegram_id"),
        accounts=fleet.get("accounts", {"default": "~/.claude"})
        or {"default": "~/.claude"},
        plugins=_coerce_plugins(fleet.get("plugins")),
        system_defaults=system_defaults_cfg,
        defaults=merged_defaults,
        teams=teams,
        bots=bots,
        sweep=_coerce_sweep(fleet.get("sweep")),
        fleet_pulse=_coerce_fleet_pulse(fleet.get("fleet_pulse")),
        projects=projects,
        projects_derived=projects_derived,
        mission=_shaped(
            "fleet.mission", fleet.get("mission"), str, "mission: one paragraph"
        )
        or None,
        mission_file=_shaped(
            "fleet.mission_file", fleet.get("mission_file"), str, "missions/fleet.md"
        )
        or None,
        workstreams=_coerce_workstreams(fleet.get("workstreams")),
        external_hosts=fleet.get("external_hosts", []),
        display_name=_display_name("fleet", fleet.get("display_name"), TEAM_SHOWN_MAX),
        unknown_keys=tuple(unknown_fleet_keys(doc)),
        doubled_keys=tuple(line for merges, line in doubled if not merges),
        doubled_merges=tuple(line for merges, line in doubled if merges),
        overruled_connectors=tuple(overruled_connectors(fleet)),
    )
    return fleet_cfg, merged_defaults
