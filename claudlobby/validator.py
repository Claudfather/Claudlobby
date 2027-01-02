"""fleet.yaml validation.

Permissive by default: warnings let `generate` proceed; errors block it.
Pass `--strict` to make warnings into errors (CI-friendly).
"""

from __future__ import annotations
import io
import json
import logging
import os
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

from . import claudron_compat, connectors, dotenv, github_login, tool_resolve
from .claudron_compat import CLAUDRON_INTEGRATION_URL, MigrationReader
from .config import (
    _RETIRED_BOT_KEYS,
    _RETIRED_BOT_NOTES,
    _RETIRED_OBSERVABILITY_KEYS,
    _PROJECT_VALIDATION_KEYS,
    _project_document,
    _qualified_repo,
    GITHUB_APP_ENV_VARS,
    AlertSender,
    FleetConfig,
    fleet_alert_sender,
    is_pos_int,
    load_projects,
    manager_alert_target,
    telegram_handle,
)
from .known_values import (
    AUTO_ELIGIBLE_SKILLS,
    BYPASS_ACTIONS,
    CLAUDNA_SKILL_RENAMES,
    CODE_AUDIT_BY_HAND_TYPES,
    CODE_AUDIT_RENAMED_TYPES,
    CODE_AUDIT_SWEEP_TYPES,
    DEPRECATED_ENV_TIERS,
    ENV_TIERS,
    EXPERTISE_CORE_TOOLS,
    KNOWN_CREDENTIAL_SOURCES,
    KNOWN_HOOK_EVENTS,
    KNOWN_MODELS,
    OUTCOME_ACTIONS,
    OUTCOME_KEYS,
    PROJECT_KEYS,
    RC_KILLING_ENV_VARS,
    VALID_TIERS,
    hint,
    is_known_model,
)
from .mcp_resolve import required_vars as _mcp_required_vars
from .paths import Paths, _iter_fleet_dirs, detect_vault
from .reference_hints import APPLY_SETTINGS
from .shown_text import plain_start, shown_key, shown_shape

_CADENCE_RE = re.compile(r"^\d+[mhd]$")
_ORG_REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")


def _env_has_value(effective_env: dict[str, str], var: str) -> bool:
    """True iff ``var`` resolves to a non-empty value in ``effective_env``.

    Value-based, not presence-based: the compositor scaffolds required env vars
    as empty ``export VAR=`` stubs and dotenv parses those to ``""``, so a bare
    ``var in effective_env`` is True-but-empty. A warning that keyed off mere
    presence fired once (the first cold generate, before the stub existed) then
    went permanently silent even if the operator never filled in a real value
    (#755). The single predicate behind all four "requires VAR but it is not
    set" validator warnings — MCP contract vars, tool env vars, telegram
    token_env, git_credentials, github_app — so a new site cannot reintroduce
    the fork.
    """
    return bool(effective_env.get(var))


def _git_config_probe(operator: Path | None, *query: str):
    """One ``git config --file <operator> --includes <query...>`` run, or None
    when the file or git is absent. Without ``operator`` it asks the computer's
    system-wide settings. ``--includes`` is NON-OPTIONAL and lives
    here so no probe can drop it: it is off by default for ``--file`` reads
    but ON when git reads the same file as global config — which is exactly
    how the bot will read it — so omitting it silently under-detects anything
    living one [include] deeper."""
    if operator and not operator.is_file() or not shutil.which("git"):
        return None
    return subprocess.run(
        ["git", "config", *(["--file", str(operator)] if operator else ["--system"]), "--includes", *query],
        capture_output=True,
        text=True,
    )


def _operator_git_identity_problem() -> str | None:
    """Why the composed ``.gitconfig``'s ``[include]`` would not yield a git
    identity, or None when it is fine.

    ``git_credentials`` composes an include of the operator's own ``~/.gitconfig``
    rather than a per-bot identity (the git-identity-no-overrides guardrail), and
    git ignores a missing or identity-less include SILENTLY: credential routing
    keeps working, ``user.email`` is simply never set, and the first commit dies
    with ``Author identity unknown``. Nothing in that failure points back here, so
    it is worth naming at validate time.

    Delegates the read to ``git config --file --includes`` rather than parsing the
    file, because an operator's identity legitimately lives one ``[include]``
    deeper and a hand-rolled parse would cry wolf. ``--includes`` is not optional
    here: it is off by default for ``--file`` reads, but ON when git reads the
    same file as global config — which is exactly how the bot will read it — so
    omitting it would warn about identities that resolve perfectly at runtime.
    """
    from .composer import _operator_gitconfig  # local: composer imports config, not us

    operator = _operator_gitconfig()
    if not operator.is_file():
        return f"{operator} does not exist"
    probe = _git_config_probe(operator, "--get", "user.email")
    if probe is None:
        return None  # cannot check; not the validator's business to guess
    if probe.returncode != 0 or not probe.stdout.strip():
        return f"{operator} sets no user.email"
    return None


#: The key of a git rewrite whose target is an SSH address: ``ssh://…`` or ``[user@]host:…``.
_SSH_TARGET = re.compile(r"url\.(?:[a-z+]*ssh[a-z+]*://|[^/:]+:(?!//))", re.IGNORECASE)


def _ssh_rewrites() -> list[tuple[str, bool, str]]:
    """The ssh-forcing GitHub rewrites in the system-wide and the operator's git config: the addresses each takes,
    whether git reads it before a bot's own gitconfig, and the words for it.

    The composed App routing works over https; a
    ``url."git@github.com:".insteadOf = https://github.com/`` (or
    ``pushInsteadOf``) in the INCLUDED operator config rewrites https remotes
    to ssh BEFORE the credential layer runs, bypassing it entirely (D6).
    Rewriting is single-pass, and that routing stands after the include, so it
    cannot undo one: it is named at validate time. What a ``github`` line
    composes stands before the include (``github_login.git_addresses``) and
    gives way to a longer one, and to one as long in the system-wide config,
    which git reads first. Same delegation posture as
    ``_operator_git_identity_problem``: ask git, never hand-parse the file.
    """
    from .composer import _operator_gitconfig  # local: composer imports config, not us

    found: dict[str, tuple[str, bool, str]] = {}
    for operator in (None, _operator_gitconfig()):
        probe = _git_config_probe(operator, "--get-regexp", r"url\..*\.(push)?insteadof")
        if probe is None or probe.returncode != 0:
            continue  # unprobeable, or no insteadOf config at all
        for line in probe.stdout.splitlines():
            key, _, value = line.partition(" ")
            if _SSH_TARGET.match(key) and ("https://github.com" in value.lower() or value.startswith(github_login.GITHUB)):
                where = operator or "the system-wide git config"
                found.setdefault(value, (value, operator is None, f"{where} carries '{key} = {value}'"))
    return list(found.values())


#: The root checkout's lib/ is retired (#1989); hook commands there run beside the release's copy (#2062).
RETIRED_HOOK_PREFIX = "$CLAUDLOBBY_ROOT/lib/"

#: The category of every warning ``validate`` emits, passed at the site that
#: raises it (``ValidationReport.warn``) and never derived from the message,
#: whose wording is free to improve. The slugs are an API: doctor's
#: ``fleet-yaml`` rung and ``validate --warn-baseline`` count by them and a
#: baseline file names them, so a slug is renamed only on purpose. A category
#: is a KIND of finding, grouped by remedy; the value is the one line a reader
#: gets when a category appears that a baseline did not have.
WARNING_CATEGORIES: dict[str, str] = {
    "claudna-env": "a clauDNA composed knob is assigned in .env or bot.env; move it to claudna:",
    # a declared reference that resolves to nothing
    "voice-missing": "a declared voice is not in any library/voices/",
    "voice-legacy-path": "a voice resolves from the overlay's old voices/; move it to library/voices/ before #2202 stops reading there",
    "skill-missing": "a declared skill or skill folder is not in any library/skills/",
    "connector-missing": "a declared connector is in neither library/connectors/ nor the fleet's own library/mcp/ or "
                         "library/integrations/",
    "connector-overruled": "a line about a connector asks for accounts, or for no server, and another line counts",
    "connectors-unread": "a fleet's own library/connectors/ is not read yet; use its library/mcp/ and library/integrations/",
    "mcp-deprecated": "a declared MCP fragment is marked deprecated; the warning names what replaces it",
    "guardrail-missing": "a declared guardrail is not in any library/guardrails/",
    "protocol-missing": "a declared protocol is not in any library/protocols/",
    "resource-missing": "a declared resource is not in any library/resources/",
    "lesson-missing": "a declared lesson is not in any library/lessons/",
    "post-action-missing": "a declared post_action is not in any library/post_actions/",
    "mount-left-out": "a bot has no folder at a mount: it leads out of the home folder, can't be followed, or its place is taken",
    # credentials
    "env-empty": "a required var is assigned the EMPTY string at some .env tier, which wins over any upstream value",
    "env-unset": "a required var resolves to no value at any .env tier",
    "env-not-text": "a team's or a bot's own .env is not text, so its settings are not checked",
    "credential-reserved": "credential_sources names a source no boot-time resolver reads",
    # grants
    "grant-broad": "a grant source hands out bare Bash, directly or through allow_all",
    "grant-malformed": "a grant is not an mcp__ glob, a Bash(...) grant or a bare tool name",
    "grant-migration": "an MCP fragment grants tools its paired integration does not carry as tool_grants",
    "grant-conflict": "tools.deny removes a tool the expertise needs, or a tool is both allowed and denied",
    "skill-grants": "a fleet's own copy of a shared skill lacks grants or rules that the shared one lists",
    # roles and names
    "checkin-role": "the checkin protocol is declared on a bot that is not a leaf manager",
    "topology": "reports_to, manages or a team member names a bot this fleet does not have",
    "name-collision": "a bot name is also used by another fleet on this host",
    "tool-shadowed": "a declared tool renders a file the composer writes into every bot's tools/, or has the name of a program on this computer, which it hides",
    # shared-config isolation (#1665 Layer 0b)
    "isolation-env-read": "a bot with shared-config isolation on is told to read ~/.env itself, a read its own rules deny",
    "isolation-gap": "a bot's shared-config isolation rules fall short of the host roster",
    # host facts every bot inherits
    "claudron-migration": "a session-loop vault has pending migrations or unequal vault and engine formats",
    "claudron-doctor": "a session-loop vault's migration state could not be checked",
    "claudron-path": "a vault is wired but the claudron CLI is not on PATH",
    "vault-path": "claudron_vault_path is not a full path, is not a directory, or does not resolve to a vault",
    "git-identity": "the operator gitconfig the composed .gitconfig includes sets no identity",
    "git-rewrite": "the operator gitconfig forces ssh for github.com, bypassing composed credentials",
    "github-app": "github_app routing is configured inconsistently",
    # values
    "retired-key": "a fleet.yaml key nothing reads any more",
    "dead-flag": "a .env flag no shipped door reads",
    "unknown-key": "a key the schema does not define",
    "doubled-key": "a key stands more than once in one table of a team's file, and only the last one counts",
    "obs-range": "an observability value outside its accepted range",
    "model-unknown": "a model name outside the known set (passed through as-is)",
    "hook-unknown": "a hook event Claude Code does not recognise",
    "hook-retired-path": "a hook command points into the retired root lib/; the release composes its own copy",
    "account-unknown": "a bot's account is not in fleet.accounts",
    "autonomous-runner": "an autonomous_runner field outside its expected shape",
    "briefing-no-source": "a briefing-equipped bot has no integration or MCP server to read",
    "repo-format": "a repos entry is not <org>/<repo>",
    "schedule-format": "sweep.schedule has no HH:MM time",
    "audit-type": "a sweep.audit_types entry is not a type code-audit-sweep runs",
    "mission-file": "a mission_file is absolute, escapes its directory, or is missing",
    # fleet wiring
    "plugin-config": "default plugins are off, or a plugin or marketplace name is malformed",
    "plugin-uninstalled": "a declared plugin is not installed on this host yet",
    "plugin-state-unknown": "the installed-plugins file could not be read",
    "job-unarmed": "manager-checkin is not armed on a fleet with a check-in-equipped leaf manager",
    "job-inert": "a timed job's line does nothing: manager-checkin armed with no leaf manager, or a job with no "
                 "settings",
    "alert-unpaired": "an alert chat has no sender that can post to it",
    "alert-pane-only": "fleet alerts have no Telegram target, so they reach the manager's pane only",
    "alert-sender": "fleet alerts are sent as a bot that is not the fleet manager",
    "ignition-unarmed": "no ignition door is armed, so nothing gives an idle bot a turn",
    # goal binding
    "projects-missing": "a check-in-equipped leaf manager has no Projects table to dispatch against",
    "project-overlap": "one repo is claimed by two projects of this fleet",
    "repo-overlap": "a repo is claimed by this fleet and another fleet on this host",
    "overlap-unchecked": "a sibling fleet's manifest could not be parsed, so overlap went unchecked",
    "draft-manifest": "the manifest still says DRAFT but bots are composed",
    # library and packages
    "library-unreadable": "a library file could not be read",
    "mcp-unpinned": "an MCP package is declared with no version",
    "mcp-unresolved": "an MCP package the registry does not have",
    "mcp-unchecked": "whether an MCP package resolves could not be checked",
}

#: A warning appended to ``ValidationReport.warnings`` directly, not through
#: ``warn``. Counted rather than dropped, so the category counts always sum to
#: the warnings; nothing in this module emits one.
UNCATEGORIZED = "uncategorized"

#: What a variable's name looks like. A person writes it into a file and can paste the token itself there, so
#: anything else is kept out of what a warning says without its text.
_VARIABLE = re.compile(r"[A-Z][A-Z0-9]*_[A-Z0-9_]*")

_REF_MISSING = {
    "guardrails": "guardrail-missing",
    "protocols": "protocol-missing",
    "resources": "resource-missing",
    "lessons": "lesson-missing",
    "post_actions": "post-action-missing",
}

#: A library file that is gone, and what a fleet file that still lists it should use.
_REPLACED = {"same-identity-fallback": "`claudlobby task review` delivers a bot's verdict now, so take this name out"}


@dataclass
class ValidationReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    #: What is so and is no fault: ``config validate`` says it. No exit status, count or other reader
    #: takes a note for a warning.
    notes: list[str] = field(default_factory=list)
    #: The check ended at an error before it looked for warnings: that ``warnings`` is empty says nothing.
    ended_early: bool = False
    # Each warning's category, keyed by its index in ``warnings``. Keyed, not a
    # parallel list, so a warning appended directly cannot shift every later
    # category onto the wrong message: it has no entry and reads UNCATEGORIZED.
    _kinds: dict[int, str] = field(default_factory=dict, repr=False)
    # The bots each warning is about and the variable it names, by the same index.
    _about: dict[int, tuple[list[str], str | None]] = field(default_factory=dict, repr=False)
    #: The bot whose own checks run now: a warning that names no other is about it.
    bot: str | None = None

    def warn(self, kind: str, message: str, *, bots: Iterable[str] = (), key: str | None = None) -> None:
        """Record a warning under its category slug (``WARNING_CATEGORIES``). ``key`` is the name of the
        variable that a check of a credential or a flag is about."""
        named = key if isinstance(key, str) and _VARIABLE.fullmatch(key) else None
        self._kinds[len(self.warnings)] = kind
        self._about[len(self.warnings)] = (list(bots) or [self.bot] * (self.bot is not None), named)
        self.warnings.append(message)

    def categorized(self) -> list[tuple[str, str]]:
        """``(category, message)`` for every warning, in the order raised."""
        return [
            (self._kinds.get(i, UNCATEGORIZED), w) for i, w in enumerate(self.warnings)
        ]

    def without_text(self, team: str) -> list[dict]:
        """Every warning of ``team`` as its category, that category's fixed line, its bots and the variable
        it names, for a place where the text must not go: it can quote what a person wrote."""
        rows = []
        for at, (kind, _) in enumerate(self.categorized()):
            bots, key = self._about.get(at, ([], None))
            rows.append({"category": kind, "meaning": WARNING_CATEGORIES.get(kind, "a warning of no known kind"),
                         "team": team, "bots": bots, "key": key})
        return rows

    @property
    def warning_categories(self) -> dict[str, int]:
        """``{category: count}``; the counts sum to ``len(warnings)``."""
        return dict(Counter(kind for kind, _ in self.categorized()))

    @property
    def has_errors(self) -> bool:
        return bool(self.errors)

    @property
    def has_issues(self) -> bool:
        return bool(self.errors or self.warnings)


def warning_summary(report: ValidationReport, top: int = 5) -> str:
    """``N warning(s): slug×n, …``, largest category first.

    The one rendering of a report's warnings by category: doctor's
    ``fleet-yaml`` rung and ``validate``'s closing line both print it, so the
    two cannot disagree about what a fleet is warning about. A bare count
    cannot show a new kind of warning arriving inside an old total; this can.
    """
    cats = sorted(report.warning_categories.items(), key=lambda kv: (-kv[1], kv[0]))
    shown = ", ".join(f"{kind}×{n}" for kind, n in cats[:top])
    rest = len(cats) - top
    more = f", and {rest} more categor{'y' if rest == 1 else 'ies'}" if rest > 0 else ""
    return f"{len(report.warnings)} warning(s): {shown}{more}"


def render_warnings(report: ValidationReport) -> list[str]:
    """Every warning as ``[category] message``, the form ``validate`` prints."""
    return [f"[{kind}] {message}" for kind, message in report.categorized()]


def _name_bots(bots: list[str], shown: int = 4) -> str:
    """``N bot(s): a, b, c, d (+K more)``; a cap is stated, never silent."""
    more = f" (+{len(bots) - shown} more)" if len(bots) > shown else ""
    return f"{len(bots)} bot(s): {', '.join(bots[:shown])}{more}"


class _Fold:
    """Per-bot findings whose CAUSE is not the bot's own.

    A key the defaults block merges into every bot, a value one ``.env`` tier
    above the bot, a fact about the host: each is one cause, and reporting it
    once per bot turned a single stale key into eight lines and made the wall
    grow with the fleet. Collected during the per-bot loop and emitted once
    after it, naming how many bots each reaches.

    Only for a shared cause. A finding caused by the bot's own declaration (its
    grants, its own stanza, its own ``.env``) stays per bot: folded, eight
    separate causes would read as one.
    """

    def __init__(self) -> None:
        self._bots: dict[tuple[str, str, str | None], list[str]] = {}

    def add(self, kind: str, message: str, bot: str, *, key: str | None = None) -> None:
        self._bots.setdefault((kind, message, key), []).append(bot)

    def emit(self, report: ValidationReport) -> None:
        for (kind, message, key), bots in self._bots.items():
            report.warn(kind, f"{message} — affects {_name_bots(bots)}", bots=bots, key=key)


def _available_names(paths: Paths, kind: str) -> set[str]:
    """Scan library search dirs for available file stems of a given kind."""
    names: set[str] = set()
    for d in paths.library_search_dirs(kind):
        if d.is_dir():
            names |= {p.stem for p in d.glob("*.md")}
    return names


# Grant grammar (F3(a)): a well-formed grant is exactly one of three kinds —
#   1. an exact-prefix ``mcp__`` glob whose only wildcard, if any, is a trailing
#      ``*`` (F5: no mid-string wildcards);
#   2. a scoped ``Bash(<command pattern>)`` grant;
#   3. a bare CamelCase tool name (e.g. ``Read``, ``WebFetch``, ``Bash``).
# One regex per kind keeps each shape independently checkable.
_GRANT_MCP_RE = re.compile(r"^mcp__[^*]*\*?$")
_GRANT_BASH_RE = re.compile(r"^Bash\(.+\)$")
_GRANT_BARE_RE = re.compile(r"^[A-Z][A-Za-z0-9]*$")


def _grant_wellformed(grant: object) -> bool:
    """True when ``grant`` matches the F3(a) grant grammar (mcp glob | Bash(..) | bare tool)."""
    return isinstance(grant, str) and bool(
        _GRANT_MCP_RE.match(grant)
        or _GRANT_BASH_RE.match(grant)
        or _GRANT_BARE_RE.match(grant)
    )


#: A permission rule carrying a path argument, e.g. ``Read(/a/b/**)``.
_PATH_RULE = re.compile(r"^(Read|Edit|Write|MultiEdit|Glob|Grep)\((/[^/].*)\)$")


def _inert_path_errors(
    bot_name: str, source_kind: str, source_name: str, grants: list[str]
) -> list[str]:
    """Hard errors for path rules that can never match (#1312).

    A permission-rule path with a SINGLE leading slash anchors at the SETTINGS
    SOURCE, not the filesystem root, so an absolute path names a directory that
    never exists and the rule silently permits exactly what it names. Measured in
    a scratch project, with a no-rule control and the mechanism shown directly:
    ``Read(/target/**)`` BLOCKS ``<project>/target/inside.txt``, while
    ``Read(/abs/target/**)`` does not block ``/abs/target/secret.txt`` and
    ``Read(//abs/target/**)`` does.

    This is an ERROR rather than a warning, and both halves of that are deliberate.

    **Error, because the class is always a no-op.** There is no bare-absolute path
    rule that works, so there is nothing to weigh — unlike an over-broad grant,
    which is a judgement call. A rule that looks like a constraint and enforces
    nothing is worse than no rule, because it is counted as coverage.

    **And because a warning would not be seen.** ``validate`` now emits a warning
    per bare-``Bash`` expertise grant (#1315), 19 of them on this host. A new
    warning class would arrive inside that wall. The failure this guards is
    silent by construction; its report must not be.

    Blast radius measured before choosing ERROR: **zero** declared bare-absolute
    path rules exist in ``library/``, in any fleet overlay, or in any
    ``fleet.yaml`` on this host. The composer was the only producer, and it no
    longer is. So this cannot fail an existing fleet — it exists to stop the class
    being reintroduced by hand.
    """
    out: list[str] = []
    for grant in grants:
        if not isinstance(grant, str):
            continue
        match = _PATH_RULE.match(grant.strip())
        if match:
            out.append(
                f"bot '{bot_name}': {source_kind} '{source_name}' rule '{grant}' can "
                "never match — a single leading slash anchors at the settings "
                "source, not the filesystem root. Use "
                f"'{match.group(1)}(/{match.group(2)})' for an absolute path."
            )
    return out


def _warn_grant_shapes(
    report: ValidationReport,
    bot_name: str,
    source_kind: str,
    source_name: str,
    grants: list[str],
    *,
    allow_side: bool,
) -> None:
    """Grammar (F3(a)) + missing-scoped-Bash warnings for a list of declared grants.

    ``allow_side`` gates the bare-``Bash`` warning: *granting* bare ``Bash`` is
    over-broad (a specific ``Bash(<cmd> *)`` is missing), but *denying* bare
    ``Bash`` (deny-all shell) is legitimate, so it is not flagged.
    """
    for grant in grants:
        if not _grant_wellformed(grant):
            report.warn(
                "grant-malformed",
                f"bot '{bot_name}': {source_kind} '{source_name}' grant '{grant}' is "
                "malformed — must be an mcp__ glob, a Bash(...) grant, or a bare tool name",
            )
        elif allow_side and grant == "Bash":
            report.warn(
                "grant-broad",
                f"bot '{bot_name}': {source_kind} '{source_name}' grants bare 'Bash' — "
                "scope it to Bash(<cmd> *) so the contract is specific (missing scoped Bash(...))",
            )


#: The GitHub App token wrapper. Since #3399 1e the connector launcher starts it
#: (a fragment's `_wrapper`) and hands it the server's command.
GITHUB_APP_WRAPPER = "github-app-mcp-wrapper.py"


def _starts_the_app_wrapper_itself(fragment: connectors.Server) -> bool:
    """Whether a fragment's server names the GitHub App token wrapper in its
    ``command`` or ``args``: github-app.json's shape before 1e
    (``/bin/sh -c 'exec .../github-app-mcp-wrapper.py'``). The wrapper now
    takes the server's command from the launcher, so started that way it gets
    none and exits at every start."""
    for server in fragment.entries.values():
        args = server.get("args")
        words = [server.get("command"), *(args if isinstance(args, list) else [])]
        if any(isinstance(w, str) and GITHUB_APP_WRAPPER in w for w in words):
            return True
    return False


def _each_file_once(found: list) -> list:
    """What the reader found, without the second name of any file."""
    by_file: dict[Path, object] = {}
    for service in found:
        by_file.setdefault(service.path.resolve(), service)
    return list(by_file.values())


def _env_contract_errors(contract: object, where: str) -> list[str]:
    """Shape errors in one env contract, from EITHER declaration surface.

    Two rules, both hard errors:

    - every entry declares ``secret`` (bool). Required rather than inferred
      because a name heuristic re-derives a fact the contract author already
      knows, and its failures are silent in BOTH directions — a mislabelled
      secret never fires the credential alert, and a mislabelled config fires
      forever until someone suppresses the rung and loses the real alerts with
      it (fork F4).
    - ``source``, when present, is a whole identifier in the closed registry.
      Rejecting an unregistered value is what keeps fork F5's injection
      guarantee true: the resolver dispatches on the entire string through a
      fixed per-entry ``case`` arm, so an unrecognised value must never reach
      it rather than being passed through as command text.

    Surface-agnostic by design: MCP fragments and integration-doc frontmatter
    declare the same facts, so one rule serves both and neither can drift.
    *where* is the caller's label for the declaring file.

    Takes the PARSED contract: this is a property of the file, and the caller
    scans the library once rather than re-reading per equipping bot.
    """
    if not isinstance(contract, dict):
        return []

    errors: list[str] = []
    for var_name, meta in contract.items():
        if not isinstance(meta, dict):
            continue
        # A per-var label, NEVER rebinding the loop-invariant `where`. Rebinding
        # it made each error append the previous var's name, so the eighth error
        # on a file read "var 'A' var 'B' ... var 'H'" and pointed a reader at
        # seven vars that were fine. A message that names the wrong location is
        # worse than a terse one — it sends someone to edit the wrong line.
        at = f"{where} var '{var_name}'"
        if "secret" not in meta:
            errors.append(
                f"{at}: env contract entry is missing required 'secret' "
                f"(bool). The test: can the integration AUTHENTICATE without "
                f"this value? No -> true. Yes -> false (e.g. a shop id is "
                f"false — you still authenticate, you just cannot target a "
                f"shop). Note 'source' is OPTIONAL and must be omitted unless "
                f"the value is machine-resolvable; never invent a source."
            )
        elif not isinstance(meta["secret"], bool):
            errors.append(
                f"{at}: 'secret' must be true or false, got "
                f"{type(meta['secret']).__name__}."
            )
        if "tier" in meta:
            errors.append(
                f"{at}: 'tier' was renamed to 'default_tier' (#1226). Left as-is "
                f"it is silently ignored and the var falls back to the 'fleet' "
                f"default — so this must fail here rather than at runtime, where "
                f"a mis-tiered var still resolves from wherever a value happens "
                f"to sit and nothing looks wrong. Rename the key; the meaning "
                f"also changed, from THE location to a placement DEFAULT"
            )
        declared_tier = meta.get("default_tier")
        if declared_tier is not None and declared_tier not in ENV_TIERS:
            errors.append(
                f"{at}: unknown level {declared_tier!r} (`default_tier` in a fleet's own file) — one of: "
                f"{', '.join(ENV_TIERS)}. This is a PLACEMENT DEFAULT, not the "
                f"resolution location: the runtime cascades all four tiers and "
                f"the most specific one that sets the var wins"
                f"{hint(str(declared_tier), ENV_TIERS)}"
            )
        elif declared_tier in DEPRECATED_ENV_TIERS:
            # Warned, not rejected: the tier is real and the register must be
            # able to report a value found there. Discouraging a NEW declaration
            # is a different act from refusing to describe the estate as it is.
            errors.append(
                f"{at}: level '{declared_tier}' (`default_tier` in a fleet's own file) is the host-shared "
                f"repo-root .env, which is being wound down — declare 'fleet' "
                f"(or 'host' for a genuinely machine-wide identity) instead"
            )
        source = meta.get("source")
        if source is not None and source not in KNOWN_CREDENTIAL_SOURCES:
            known = ", ".join(sorted(KNOWN_CREDENTIAL_SOURCES))
            errors.append(
                f"{at}: unregistered source {source!r} — 'source' is a closed "
                f"framework-owned registry, one of: {known}. Omit it entirely to "
                f"mean 'a human supplies this value'"
                f"{hint(source, KNOWN_CREDENTIAL_SOURCES)}"
            )
    return errors


def _validate_env_contracts(paths: Paths, report: ValidationReport) -> None:
    """Gate BOTH env-contract surfaces — library altitude, not per-bot.

    The two surfaces are MCP fragments (``_env_contract``) and integration-doc
    frontmatter (``env_contract:``). They declare the same facts and are held to
    the same rule, because **gating only one is how the detector ends up not
    covering the case it was built for**: 10 of the 21 vars on the integration
    surface have no paired MCP fragment at all (`type: cli` integrations —
    neon, railway, snowflake), so an MCP-only gate is not merely deferred for
    them, it is structurally unreachable forever. Among those are
    ``RAILWAY_PERSONAL_TOKEN``, ``RAILWAY_PERSONAL_PROJECT_TOKEN``, ``NEON_API_KEY`` and the
    two Snowflake key vars — the exact credentials whose silent blanking
    started this workstream.

    A var declared on BOTH surfaces must agree, or ``required_vars`` yields two
    records disagreeing about whether it is a credential and the fail-loud rung
    reads whichever it happens to see first.

    Deliberately NOT wired into the per-bot equipment loop, and the placement is
    load-bearing in three ways an earlier draft got wrong:

    - **An unequipped fragment must still be checked.** The closed registry's
      whole purpose is that an unregistered ``source`` never reaches the
      resolver; a gate that only fires when some bot happens to equip the
      fragment leaves a malformed one sitting in the library, clean, until the
      day someone equips it.
    - **The defect is a property of the FILE, so the message must name the
      file.** Prefixing it with a bot name sends the reader to `fleet.yaml`
      when the fix is a one-line library edit.
    - **One defect, one error.** Per-bot, a single missing ``secret`` on a
      fragment every bot equips produced one identical error per bot — 21 lines
      for one typo on a 21-bot fleet.

    Scans base and overlay libraries exactly as
    :func:`_validate_library_frontmatter` does, so a fleet overlay that shadows
    a library file is held to the same rule — which is what makes the registry
    closed "at any tier" rather than only in this repo.
    """
    labels: dict[str, list[tuple[str, bool]]] = {}

    # A guide in a folder is not checked here. The install's files come first.
    top = [guide for guide in connectors.all_guides(paths) if "/" not in guide.name]
    found = [*_each_file_once(connectors.servers(paths)), *_each_file_once(top)]
    for service in sorted(found, key=lambda s: not s.shipped):
        is_server = isinstance(service, connectors.Server)
        try:
            contract = service.keys
        except ValueError as exc:
            # compose refuses a broken fragment, or a guide whose contract is no
            # table, but validate exists to say so first. A guide that can't be
            # parsed (it has a cause) is _validate_library_frontmatter's to report;
            # saying it twice would read as two unrelated defects.
            if is_server or exc.__cause__ is None:
                report.errors.append(str(exc))
            continue
        where = f"{'mcp fragment' if is_server else 'integration'} '{service.file}'"
        report.errors.extend(_env_contract_errors(contract, where))
        for var, meta in contract.items():
            if isinstance(meta, dict) and isinstance(meta.get("secret"), bool):
                labels.setdefault(var, []).append((where, meta["secret"]))

    for var, decls in sorted(labels.items()):
        values = {secret for _, secret in decls}
        if len(values) > 1:
            detail = ", ".join(f"{where} says {str(s).lower()}" for where, s in decls)
            report.errors.append(
                f"env var '{var}' is declared on more than one surface with "
                f"DIFFERENT 'secret' values ({detail}) — required_vars yields "
                f"both records, so the fail-loud rung would read whichever it "
                f"saw first. Make them agree."
            )


def _env_settings(path: Path, report: ValidationReport, *, check_lines: bool) -> dict[str, str]:
    """An explicit config check names every unsupported row without quoting the line.

    A render must still be able to proceed with a file that contains a non-text row.
    The updater checks for an unreadable file separately before it stops any bot.
    """
    from .standalone import env_files

    try:
        if not check_lines:
            return dotenv.read(path)
        skipped: list[int] = []
        values = env_files.read(path, skipped=skipped)
    except UnicodeDecodeError as exc:
        report.warn("env-not-text", f"{exc}: its settings are not checked")
        return {}
    except OSError:
        if not check_lines:
            raise
        report.errors.append(f"{path} could not be read")
        return {}
    for number in skipped:
        report.errors.append(f"{path} line {number} is unsupported. Use one literal NAME='VALUE' per line.")
    return values


def _validate_bots(
    fleet: FleetConfig,
    paths: Paths,
    fleet_env: dict[str, str],
    report: ValidationReport,
    *, migration_reader: MigrationReader | None = None, check_env_lines: bool = False,
) -> None:
    """Per-bot validation: expertise, voice, skills, MCP, env vars, integrations, etc."""
    if migration_reader is None:
        migration_reader = claudron_compat.vault_migration_reader()
    # Pre-compute available names for suggestion hints (avoids per-bot re-scan)
    avail_expertise = _available_names(paths, "expertise")
    avail_connectors = {found.name for found in (*connectors.servers(paths), *connectors.all_guides(paths))}
    avail_tools = set(paths.library_dir_names("tools", "tool.yaml"))

    # The claudron CLI door is host state, not per-bot state — probe once.
    claudron_on_path = shutil.which("claudron") is not None
    # Same shape: the operator's git identity is one host file every bot's
    # composed .gitconfig includes, and the probe shells out — so resolve it once,
    # and only when some bot actually declares git_credentials.
    git_identity_problem = (
        _operator_git_identity_problem()
        if any(not github_login.of_git(b).plain for b in fleet.bots.values())
        else None
    )
    # D6 (App-auth P3): an operator ~/.gitconfig carrying an ssh-FORCING
    # rewrite (url."git@github.com:".insteadOf/pushInsteadOf = https://...)
    # defeats the composed App routing — URL rewriting is single-pass, so its
    # git@→https rule cannot chain to undo it. A warning at validate time is
    # the only place the failure points back to its cause. Probed once per run.
    ssh_rewrites = (
        _ssh_rewrites()
        if any(b.github_app or github_login.named(b) and not github_login.of_git(b).plain for b in fleet.bots.values())
        else []
    )
    # Vault resolution is a full walk-up + scan per call, and `claudron_vault_path`
    # falls back to a fleet-wide default (config.py) — so every bot in a fleet
    # typically resolves the *same* path. Memo per run, same reason as above.
    vault_resolutions: dict[str, bool] = {}

    # Grant-contract readers (folder-aware; shared with the P2 composer resolvers).
    from .loader import (
        iter_expertise_permissions,
        iter_guardrail_permissions,
        iter_skill_grants,
        skill_copy_lacks,
    )

    # The L1 source guard runs at generate-time (composer.compose_bot); mirror it
    # here so `validate` ≡ `generate` for the deny-by-default path rule — an
    # unanchored, undeclared absolute in a bot source is a hard error, surfaced
    # before generate is ever attempted. Two source classes need two calls: the
    # dataclass / MCP-fragment leaves via audit_bot_sources, and the grant paths
    # (which live in the composed settings.local.json allow-list, not on BotConfig)
    # via compose_settings_local — the same pure builder generate raises from (#704).
    from .composer import (
        GITHUB_SIGNATURE_FILENAME,
        _load_bot_fragments,
        compose_settings_local,
    )
    from .path_audit import audit_bot_sources

    # Findings raised per bot whose cause is shared, emitted once after the
    # loop (see _Fold). What `defaults.observability` sets is merged into every
    # bot, so a finding about it is one cause however many bots inherit it.
    shared = _Fold()
    defaults_obs = fleet.defaults.get("observability")
    if not isinstance(defaults_obs, dict):
        defaults_obs = {}

    for bot_name, bot in fleet.bots.items():
        report.bot = bot_name
        bot_env = _env_settings(paths.bot_runtime(bot_name) / ".env", report, check_lines=check_env_lines)
        effective_env: dict[str, str] = {**os.environ, **fleet_env, **bot_env}

        for sf in audit_bot_sources(bot, fleet, paths, _load_bot_fragments(bot, paths)):
            report.errors.append(
                f"bot '{bot_name}': {sf.source} — {sf.reason}: "
                f"{sf.shown}" + (" (anchor on FLEET_ROOT/BOT_DIR/CLAUDLOBBY_ROOT, declare "
                "in external_paths, or write a plain path)" if sf.of_a_path else
                " (write a plain path from the team's folder)" if sf.plain_only else "")
            )

        # Grant-path parity: the allow-list L1 deny (a foreign absolute in
        # tool_permissions.allow or an expertise/guardrail/skill/integration grant)
        # fires inside the composer's settings assembly, never in audit_bot_sources
        # — grant strings are EXEMPT on the walk, classified at the settings choke.
        # Run that pure, zero-write builder so the census catches what generate
        # would; collect-all — convert its raise to a report error, never abort.
        try:
            compose_settings_local(bot, fleet, paths)
        except ValueError as exc:
            report.errors.append(f"bot '{bot_name}': {exc}")

        # Expertise — at least one must exist (HARD)
        if not bot.expertise:
            report.errors.append(
                f"bot '{bot_name}': expertise list is empty — need at least one entry from library/expertise/"
            )
        for area in bot.expertise:
            if paths.find_library_file("expertise", area, ".md") is None:
                report.errors.append(
                    f"bot '{bot_name}': expertise '{area}' not found in overlay or base library"
                    f"{hint(area, avail_expertise)}"
                )

        # Voice (warn)
        if bot.voice:
            voice_file = paths.find_voice_file(bot.voice)
            if voice_file is None:
                report.warn(
                    "voice-missing",
                    f"bot '{bot_name}': voice file '{bot.voice}' not found — bare expertise will be used"
                )
            elif voice_file.is_relative_to(paths.legacy_overlay_voices):
                # One file, one line: every bot that declares it folds in.
                shared.add(
                    "voice-legacy-path",
                    f"voice file {voice_file} is at the old voices/ path; "
                    f"move it to {paths.overlay_voices}/",
                    bot_name,
                )

        # Skills (warn). Accepts:
        #   name        — skills/name/
        #   dir/name    — skills/dir/name/
        #   dir/        — folder expansion (skills/dir/**)
        #
        # Checked against the EFFECTIVE set (declared plus every requires.skills
        # entry of the bot's effective protocols and integrations, spec §10) —
        # never bot.skills alone — so a protocol or integration requiring a skill
        # that has since gone missing is reported here too, not only in the
        # grant loop further down.
        from .composer import resolve_effective_skills

        effective_skills = resolve_effective_skills(
            bot, fleet, paths, is_manager=bot.bot_id in fleet.manager_bots()
        )
        for skill in effective_skills:
            if skill.endswith("/"):
                dir_name = skill.rstrip("/")
                if not paths.expand_skill_folder(dir_name):
                    report.warn(
                        "skill-missing",
                        f"bot '{bot_name}': skill folder '{skill}' empty or missing in any library/skills/ — no skills will be linked"
                    )
            elif paths.find_library_dir("skills", skill) is None:
                report.warn(
                    "skill-missing",
                    f"bot '{bot_name}': skill '{skill}' not in any library/skills/ — symlink will be skipped"
                )

        # Leaf-manager check-in surface (warn, no silent switches — spec §10,
        # §5 step 1). The `manager-checkin` trigger injects into any idle
        # MANAGER equipped with the checkin skill: `bot_is_manager` reads
        # true for a coordinator too, so that gate alone cannot tell a leaf
        # manager from a coordinator — by DEFAULT only a leaf manager is
        # equipped (`fleet.leaf_manager_bots()`), but a hand declaration
        # equips a coordinator just the same, and the beat then injects into
        # it too. A worker that declares `checkin` gets an injection that
        # will never come (`bot_is_manager` is false for it); a coordinator
        # that declares it gets one the DEFAULT withheld but the declaration
        # itself grants. Both warn, never error, and each says which.
        if "checkin" in bot.protocols and bot.bot_id not in fleet.leaf_manager_bots():
            if bot.bot_id in fleet.manager_bots():
                # A coordinator is NOT excluded from injection the way a
                # worker is: `bot_is_manager` reads true for it too, and
                # declaring the protocol here is what links the skill (the
                # other gate). Once both pass, the beat WILL inject — this
                # warning says why the DEFAULT skipped it, never that the
                # trigger never will.
                report.warn(
                    "checkin-role",
                    f"bot '{bot_name}': protocol 'checkin' declared, but "
                    "checkin is a leaf-manager default and this bot is a "
                    "manager with no local workers, so it does not "
                    "receive it by default. "
                    "Because it is declared here, the skill links and the "
                    "beat WILL inject into it once the fleet arms "
                    "manager-checkin (the trigger selects manager + "
                    "equipped), but it has no local workers to dispatch to."
                )
            else:
                report.warn(
                    "checkin-role",
                    f"bot '{bot_name}': protocol 'checkin' declared, but "
                    "this bot is a worker (not a manager) — the "
                    "manager-checkin trigger will never inject into it. "
                    "The skill still links, so /checkin runs by hand; only "
                    "the automatic injection is withheld."
                )

        # Connector existence (warn). An entry is a service, a fleet's own
        # `dir/name`, or `dir/` for every guide of its own below that folder.
        for entry in bot.connectors:
            server = connectors.find_server(paths, entry.name) if entry.server else None
            if server is None:
                if not connectors.guides(paths, [entry.name]):
                    has_server = not entry.server and connectors.find_server(paths, entry.name) is not None
                    report.warn(
                        "connector-missing",
                        f"bot '{bot_name}': connector '{entry.name}' " + (
                            "has no guide, and `server: false` leaves out its server" if has_server else
                            "is in neither library/connectors/ nor the fleet's library/mcp/ or library/integrations/, "
                            f"so the bot goes without it{hint(entry.name, avail_connectors)}")
                    )
                elif entry.server and entry.instances != ["default"]:
                    report.warn(
                        "connector-missing",
                        f"bot '{bot_name}': connector '{entry.name}' has a guide and no server, so its `instances:` do nothing"
                    )
            else:
                if _starts_the_app_wrapper_itself(server):
                    # A fleet's own copy of github-app.json from before 1e.
                    shared.add(
                        "github-app",
                        f"mcp fragment '{server.path}' starts {GITHUB_APP_WRAPPER} itself, "
                        "but the wrapper now takes the server's command from the connector "
                        "launcher, so started this way it exits at every start. Give the "
                        "fragment the shipped shape: the npx server plus "
                        f'"_wrapper": "{GITHUB_APP_WRAPPER}" (library/connectors/README.md)',
                        bot_name,
                    )
                if server.deprecated is not None:
                    # One fragment, one line: every bot that lists it folds in. Its
                    # grants are not meant to migrate, so the gap check is skipped.
                    shared.add(
                        "mcp-deprecated",
                        f"mcp fragment '{server.file}' is deprecated: {server.deprecated}",
                        bot_name,
                    )
                    continue
                # Migration-gap warning (remove with the P8 _permissions_contract cut):
                # a fragment that still grants tools whose paired integration hasn't
                # been given covering tool_grants would be dropped by the eventual
                # cut. A read-only-split fragment must NOT be covered by a wildcard —
                # the hint mirrors what compose will actually accept.
                guide = connectors.find_guide(paths, entry.name)
                if server.tools and not (guide and guide.tool_grants):
                    remedy = (
                        f"mirror its read_only_tools as exact mcp__{entry.name}__<tool> entries"
                        if server.read_only is not None
                        else f'add tool_grants: ["mcp__{entry.name}__*"]'
                    )
                    report.warn(
                        "grant-migration",
                        f"bot '{bot_name}': mcp '{entry.name}' grants tools via _permissions_contract "
                        f"but the paired integration '{entry.name}.md' has no tool_grants — the grant "
                        f"won't migrate ({remedy})"
                    )

        # Authored tiers only: an operator's os.environ is not fleet config.
        from .env_tiers import ResolverUnavailable, resolve as resolve_claudna_tiers
        try:
            claudna_tiers = resolve_claudna_tiers(paths, bot_name=bot_name, fleet_name=fleet.name)
        except ResolverUnavailable:
            claudna_tiers = {}
            shared.add("claudna-env", "authored .env tiers could not be resolved; claudna: override coverage is unknown", bot_name)
        for key in ("CLAUDNA_STATE_DIR", "CLAUDNA_SESSION_SUMMARY", "CLAUDNA_HARVEST",
                    "CLAUDNA_PRECOMPACT_REFLECT"):
            resolution = claudna_tiers.get(key)
            if resolution is not None:
                # bot.conf carries no CLAUDNA_HARVEST line while claudna.harvest is unset.
                effect = ("reaches the bot, as claudna.harvest is unset"
                          if key == "CLAUDNA_HARVEST" and bot.claudna.harvest is None and key not in bot.env
                          else "is overridden by bot.conf")
                finding = (f"{key} assigned in {resolution.tier} tier ({resolution.path}) {effect}; "
                           "use claudna: as the one knob")
                if resolution.tier == "bot":
                    report.warn("claudna-env", f"bot '{bot_name}': {finding}")
                else:
                    shared.add("claudna-env", finding, bot_name)
            if key in bot.env:
                report.warn("claudna-env", f"bot '{bot_name}': env: assigns {key} after the composed lines "
                            "and overrides the claudna: mapping; move it to claudna:")

        # MCP env-contract check (warn) — uses the canonical instance-renamed
        # var names (the same names composer puts into the rendered
        # `.mcp.json`), and looks across the full 3-tier env (host →
        # fleet/.env → bot/.env). Replaces a fragile placeholder-scan that
        # didn't know about instance scoping or bot-tier .env files.
        for req in _mcp_required_vars(bot, paths):
            if _env_has_value(effective_env, req.name):
                continue
            inst_note = f" (instance: {req.instance})" if req.instance else ""
            # The consequence is stated per what happens, not per what the name
            # suggests (#1214 F8). A shipped fragment's secret var is required:
            # the connector launcher starts nothing while it is empty (#3399,
            # 1d). Any other server still starts: the client expands the unset
            # placeholder to the empty string, and a secret one then serves
            # ANONYMOUSLY — measured before the launcher, 11 live servers held
            # an empty token and none the literal placeholder.
            if req.required:
                consequence = "the connector launcher will not start this MCP server"
            elif req.secret:
                consequence = "MCP server will start and serve ANONYMOUSLY (unauthenticated), not fail"
            else:
                consequence = "MCP server will start with this unset"
            # Names the CONVENTIONAL tier, and says it is one of four. The old
            # wording — "add to <tier>-tier .env" — read the declared default as
            # THE location, which is the #1226 defect in one sentence: it sends
            # an operator to the fleet file for a var that would resolve just as
            # well from ~/.env, and it is why a value already placed at the host
            # or bot tier still reads as missing here.
            # SET-BUT-EMPTY is a different defect from ABSENT and needs the
            # opposite remedy. `_env_has_value` correctly treats both as "no
            # value", but telling an operator to ADD a var that is already
            # assigned-empty sends them to write it at the very tier whose empty
            # assignment is blanking it. That is not hypothetical: two fleets
            # carry a pristine `export GITHUB_PAT=` scaffold stub, and under
            # shell assignment semantics that stub WINS over anything upstream.
            if req.name in effective_env:
                env_kind = "env-empty"
                remedy = (
                    f"it is SET BUT EMPTY — some tier assigns it the empty "
                    f"string, which under shell sourcing WINS over any value at "
                    f"a less specific tier. Fill it in or delete the assignment; "
                    f"adding it again at the same tier changes nothing"
                )
            else:
                env_kind = "env-unset"
                remedy = (
                    f"no .env tier sets it — add it at any tier "
                    f"({', '.join(ENV_TIERS)}); conventionally {req.default_tier}. "
                    f"The most specific tier that sets it wins"
                )
            finding = (
                f"{req.origin}{inst_note} requires {req.name} but {remedy} ({consequence})"
            )
            if req.name in bot_env:
                # The bot's OWN .env assigns it: that line is this bot's cause.
                report.warn(env_kind, f"bot '{bot_name}': {finding}", key=req.name)
            else:
                # Assigned above the bot tier, or nowhere: one cause, and one
                # line fixes it for every bot that equips the server.
                shared.add(env_kind, finding, bot_name, key=req.name)

        # Per-scope credential source overrides (#1214 F6c). Held to the SAME
        # closed registry as a contract's own `source`, and that is the point:
        # fork F5's injection guarantee is that the resolver dispatches on a
        # whole registered identifier through a fixed `case` arm, so a value
        # arriving from fleet.yaml must be no more admissible than one arriving
        # from a library fragment. A second, laxer door into the same resolver
        # would void the guarantee for both.
        for var_name, source in sorted(bot.credential_sources.items()):
            if source not in KNOWN_CREDENTIAL_SOURCES:
                known = ", ".join(sorted(KNOWN_CREDENTIAL_SOURCES))
                report.errors.append(
                    f"bot '{bot_name}': credential_sources['{var_name}'] = "
                    f"{source!r} is not in the closed source registry, one of: "
                    f"{known}{hint(source, KNOWN_CREDENTIAL_SOURCES)}"
                )
            elif source == "mint:github-app":
                # Registered but deliberately unresolvable: no boot-time
                # resolver reads it, and that is a design decision, not a gap
                # (a resolver would put ~1h tokens at rest in the launch env).
                # Fleet-scope App minting ships as the USE-TIME helper instead.
                # Declaring it is legal and records intent; saying so here is
                # what stops someone waiting for a value that is never coming.
                report.warn(
                    "credential-reserved",
                    f"bot '{bot_name}': credential_sources['{var_name}'] = "
                    f"'mint:github-app' is RESERVED — no boot-time resolver "
                    f"reads it (deliberate; App-auth mints at use time via "
                    f"claudlobby/_runtime_scripts/git-credential-github-app, see connectors: [github-app] "
                    f"and claudlobby/_runtime_scripts/mint-github-token.sh). Supply {var_name} in a "
                    f".env tier or adopt App mode; the resolver arm belongs "
                    f"to #252's per-bot sidecar",
                    key=var_name,
                )

        # Grant contracts on equipped sources — expertise (deny-capable
        # permissions:), integrations (additive tool_grants), skills (additive
        # tool_grants), guardrails (deny-capable permissions:) — all validated
        # against the single F3(a) grammar via _warn_grant_shapes.
        # connectors.guides folder-expands dir/ equips so a contract nested in
        # an expanded folder is not silently skipped (same guarantee as skills).
        #
        # Expertise is checked here because it was the ONE grant-declaring source
        # the shape check never ran on, and it is the source the shipped library
        # actually uses to grant bare 'Bash' (#913). Three doors were policed and
        # the fourth, unpoliced one is where the library does the thing the other
        # three forbid. allow_all gets its own warning rather than riding the
        # bare-'Bash' one: the parse keeps it as a separate flag and never expands
        # it into .allow (loader._parse_expertise_permissions), so the expansion to
        # ALL_TOOLS — bare 'Bash' included — happens later in the composer and is
        # invisible to a check that only reads .allow.
        from .composer import resolve_effective_integrations

        for area, xperms in iter_expertise_permissions(paths, bot.expertise):
            if xperms is None:
                continue
            _warn_grant_shapes(
                report, bot_name, "expertise", area, xperms.allow, allow_side=True
            )
            report.errors.extend(
                _inert_path_errors(bot_name, "expertise", area, xperms.allow)
                + _inert_path_errors(bot_name, "expertise", area, xperms.deny)
            )
            _warn_grant_shapes(
                report, bot_name, "expertise", area, xperms.deny, allow_side=False
            )
            if xperms.allow_all:
                report.warn(
                    "grant-broad",
                    f"bot '{bot_name}': expertise '{area}' declares allow_all — expands "
                    "to ALL_TOOLS including bare 'Bash', which subsumes every "
                    "Bash(<cmd> *) grant composed beside it"
                )

        guides = connectors.guides(paths, resolve_effective_integrations(bot, paths))
        for name, grants in [(guide.name, guide.tool_grants) for guide in guides]:
            _warn_grant_shapes(
                report, bot_name, "integration", name, grants, allow_side=True
            )
            report.errors.extend(
                _inert_path_errors(bot_name, "integration", name, grants)
            )
            if bot.account_connectors is False and any(
                    str(grant).startswith("mcp__claude_ai_") for grant in grants):
                report.errors.append(
                    f"bot '{bot_name}': integration '{name}' uses a connection of the Claude account, and "
                    "account_connectors: false turns those off. Remove the integration, or set "
                    "account_connectors: true for this bot"
                )
        for name, grants in iter_skill_grants(paths, effective_skills):
            _warn_grant_shapes(
                report, bot_name, "skill", name, grants, allow_side=True
            )
            report.errors.extend(_inert_path_errors(bot_name, "skill", name, grants))
        # A skill's neutral model_tier/context (#3312): a value the install
        # could not translate for this bot stops validate before it stops the
        # install.
        from .composer import resolve_skill_sources, translated_skill_md

        for leaf, source in resolve_skill_sources(paths, effective_skills, lambda _m: None).items():
            try:
                translated_skill_md(source, bot, leaf)
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                report.errors.append(f"bot '{bot_name}': {exc}")
            lacks = skill_copy_lacks(paths, source)
            if lacks:
                counts = " and ".join(f"{len(entries)} of its {key}" for key, entries in lacks.items())
                shared.add(
                    "skill-grants",
                    f"skill '{leaf}': the fleet's own copy at {source} replaces the shared skill and lacks "
                    f"{counts} — its bots do not get them from this skill: add them to the copy's SKILL.md, "
                    "or remove the copy",
                    bot_name,
                )
        # ask_grants and deny_grants (#2476). The reader refuses a list that would
        # not compose as written, naming its source, and compose_settings_local
        # above meets the same refusal, so each is reported once. A list that reads
        # is held to the path rule tool_grants are; a bare 'Bash' is legitimate in
        # either (ask about, or refuse, every shell command) and is not flagged.
        for key in ("ask_grants", "deny_grants"):
            for kind, declare in (
                ("integration", lambda: [(guide.name, getattr(guide, key)) for guide in guides]),
                ("skill", lambda: iter_skill_grants(paths, effective_skills, key=key)),
            ):
                try:
                    declared = declare()
                except ValueError as exc:
                    refusal = f"bot '{bot_name}': {exc}"
                    if refusal not in report.errors:
                        report.errors.append(refusal)
                    continue
                for name, rules in declared:
                    report.errors.extend(_inert_path_errors(bot_name, kind, name, rules))
        for name, gperms in iter_guardrail_permissions(paths, bot.guardrails):
            if gperms is None:
                continue
            _warn_grant_shapes(
                report, bot_name, "guardrail", name, gperms.allow, allow_side=True
            )
            _warn_grant_shapes(
                report, bot_name, "guardrail", name, gperms.deny, allow_side=False
            )
            report.errors.extend(
                _inert_path_errors(bot_name, "guardrail", name, gperms.allow)
                + _inert_path_errors(bot_name, "guardrail", name, gperms.deny)
            )

        # Briefing source coverage (warn). A briefing-equipped bot with no
        # connectors has nothing to summarize — the skill
        # would render only self-derivable sections. Parse-time already
        # hard-rejects malformed slot names / cron (config._coerce_briefing).
        if bot.briefing and not bot.connectors:
            report.warn(
                "briefing-no-source",
                f"bot '{bot_name}': briefing equipped but no connectors "
                "to read from — sections that read external data will be empty"
            )

        # Guardrails / protocols / resources / lessons / post_actions (warn).
        # Each entry can be `name`, `dir/name`, or `dir/` (folder expansion).
        for ref, kind in [
            (bot.guardrails, "guardrails"),
            (bot.protocols, "protocols"),
            (bot.resources, "resources"),
            (bot.lessons, "lessons"),
            (bot.post_actions, "post_actions"),
        ]:
            for item in ref:
                if item.endswith("/"):
                    dir_name = item.rstrip("/")
                    if not paths.expand_library_folder(kind, dir_name):
                        report.warn(
                            _REF_MISSING[kind],
                            f"bot '{bot_name}': {kind[:-1]} folder '{item}' empty or missing in any library/{kind}/ — no items will be loaded"
                        )
                elif paths.find_library_file(kind, item, ".md") is None:
                    report.warn(
                        _REF_MISSING[kind],
                        f"bot '{bot_name}': {kind[:-1]} '{item}' not in any library/{kind}/ — section will be skipped"
                        + (f". {_REPLACED[item]}" if item in _REPLACED else "")
                    )

        # Tools (library/tools/ refs). Ref/manifest/param defects are HARD
        # errors — generate would raise on the same defect, and a bad param
        # means a broken 0755 executable. The env contract mirrors the MCP
        # check above: warn only, the script fails at runtime.
        tool_targets: dict[str, str] = {}  # target filename → tool name
        for tool_entry in bot.tools:
            tool_dir = paths.find_library_dir("tools", tool_entry.name)
            if tool_dir is None:
                report.errors.append(
                    f"bot '{bot_name}': tool '{tool_entry.name}' not in any library/tools/"
                    f"{hint(tool_entry.name, avail_tools)}"
                )
                continue
            try:
                manifest = tool_resolve.load_tool_manifest(tool_dir)
                template_path = tool_resolve.tool_template_path(tool_dir, manifest)
                tool_resolve.resolve_tool_params(
                    tool_entry.name, manifest, tool_entry.params, bot.external_paths
                )
            except ValueError as e:
                report.errors.append(f"bot '{bot_name}': {e}")
                continue
            target = tool_resolve.tool_target_name(template_path)
            if target in tool_targets:
                report.errors.append(
                    f"bot '{bot_name}': tools '{tool_targets[target]}' and "
                    f"'{tool_entry.name}' both render '{target}' — generate would fail"
                )
            else:
                tool_targets[target] = tool_entry.name
            # Every bot gets these from the composer, which writes over a declared
            # tool of the same name. tools/ comes first on every bot's PATH, so a
            # tool with a program's name runs in its place.
            if target in ("gh", GITHUB_SIGNATURE_FILENAME):
                report.warn(
                    "tool-shadowed",
                    f"bot '{bot_name}': tool '{tool_entry.name}' renders '{target}', which "
                    f"the composer writes into every bot's tools/, so the tool is not "
                    "installed — rename it"
                )
            elif hidden := tool_resolve.installed_program(target):
                report.warn(
                    "tool-shadowed",
                    f"bot '{bot_name}': tool '{tool_entry.name}' renders '{target}', the name "
                    f"of {hidden} on this computer; tools/ comes first on the bot's PATH, so "
                    f"the bot runs the tool where it would run {hidden} — rename it unless "
                    "that is meant"
                )
            for var in manifest.get("env") or []:
                if not _env_has_value(effective_env, var):
                    report.warn(
                        "env-unset",
                        f"bot '{bot_name}': tool '{tool_entry.name}' requires {var} but it's not set — "
                        f"add to a .env tier (script will fail at runtime)",
                        key=var,
                    )

        # Telegram token env (warn). Value-based, not mere presence: warn when the
        # token_env resolves EMPTY or absent, so a scaffolded-but-unfilled stub
        # still nudges. A presence check fires once (the first cold generate,
        # before the stub exists) then goes permanently silent even if the operator
        # never fills in a real value (#755). Reading effective_env lets bot-tier
        # .env values count (the common case — per-bot Telegram tokens live in
        # runtime/bots/<bot>/.env so multi-bot fleets don't cross-wire). Skip the
        # self-referential case (token_env == TELEGRAM_BOT_TOKEN): the compositor
        # deliberately does not scaffold it and its home is the plugin's channel-dir
        # .env, which is not a tier we inspect — so the check would false-alarm on
        # the documented default (#750).
        if (
            bot.telegram.token_env
            and not bot.telegram.token_env_is_self_referential
            and not _env_has_value(effective_env, bot.telegram.token_env)
        ):
            report.warn(
                "env-unset",
                f"bot '{bot_name}': telegram.token_env '{bot.telegram.token_env}' not set in any tier of .env — bot won't connect to Telegram",
                key=bot.telegram.token_env,
            )

        # Git credential env (warn, never fail). Same value-based shape as
        # telegram.token_env above: a declared org whose token is missing or empty
        # composes valid routing that then presents no credential, so git silently
        # falls through to the host default and the push fails with a 403 that reads
        # like a permissions problem. A missing token is an operator gap, not a
        # composition error — warn and still generate.
        for org, env_name in sorted(bot.git_credentials.items()):
            if not _env_has_value(effective_env, env_name):
                report.warn(
                    "env-unset",
                    f"bot '{bot_name}': git_credentials['{org}'] names '{env_name}', "
                    f"not set in any tier of .env — the org helper answers with an "
                    f"EMPTY password, which git presents and GitHub 401s; later "
                    f"helpers (App or host default) are NOT consulted (D2: a "
                    f"declared org wins by declaration, not by having a value)",
                    key=env_name,
                )

        # The other half of the same declaration: routing composes an [include] of
        # the operator's ~/.gitconfig for identity, and git ignores a missing or
        # identity-less include silently — so the bot pushes fine and then cannot
        # commit at all. Warn (never fail): it is an operator-side host gap, same
        # severity as the missing token above.
        if bot.git_credentials and git_identity_problem:
            shared.add(
                "git-identity",
                f"git_credentials composes an [include] for git "
                f"identity, but {git_identity_problem} — credential routing will work "
                f"while every commit fails 'Author identity unknown'",
                bot_name,
            )

        # The login that a `github` line names (#3402). It never gives way to another one, so what is missing
        # stops the bot's `gh` and `git` there. Nothing here stops the bot.
        line, app = github_login.named(bot), bot.github_app
        for owner, env_name in (line.keys if line else {}).items():
            if not _env_has_value(effective_env, env_name):
                report.warn(
                    "env-unset",
                    f"bot '{bot_name}': {env_name}, the GitHub login that its `github` line names"
                    f"{'' if owner == '*' else f' for {owner}'}, is not set in any tier of .env. `gh` and `git` refuse "
                    f"there until it is, and use no other login. A person sets it with: "
                    f"claudlobby --fleet {fleet.name} connector keys set {env_name}",
                    key=env_name,
                )
        if line and not line.plain:
            has_identity = bot.projects or line.usual == github_login.APP and app and app.composes_identity
            if git_identity_problem and not has_identity:
                shared.add("git-identity", "commits have this computer's git identity for want of another, but "
                           f"{git_identity_problem}, so they fail 'Author identity unknown'", bot_name)
            apart = {owner.lower(): login for owner, login in line.apart.items()}
            for taken, read_first, rewrite in ssh_rewrites:
                ours = next((way for way in github_login.GITHUB if taken.startswith(way)), None)  # git tells capitals apart
                if ours is None or len(taken) + read_first <= len(ours):
                    continue
                owner, whole, _rest = taken[len(ours):].lower().partition("/")
                logins = [apart.get(owner, line.usual)] if whole else [
                    line.usual, *(login for name, login in apart.items() if name.startswith(owner))]
                if any(login != github_login.COMPUTER for login in logins):
                    shared.add("git-rewrite", "the GitHub login of a `github` line is defeated by this computer's git "
                               f"settings: {rewrite}. That sends git to SSH there, which no key or App can sign in to. "
                               "Remove it", bot_name)

        # GitHub App routing (App-auth P3 #1273) — all warn, never fail.
        if github_login.uses_app(bot):
            for var_name in GITHUB_APP_ENV_VARS:
                if not _env_has_value(effective_env, var_name):
                    report.warn(
                        "env-unset",
                        f"bot '{bot_name}': {'github_app routing' if line is None else 'its GitHub App login'} "
                        f"requires {var_name}, not set in any tier of .env — the composed helper will "
                        f"fail loudly (quit=1) at the first git auth; set it, or "
                        + ("run claudlobby host github-app setup (its config-file fallback "
                           "covers operator shells only, never bot sessions)" if line is None else
                           f"run claudlobby --fleet {fleet.name} connector link github --existing"),
                        key=var_name,
                    )
        if app:
            if bool(app.slug) != bool(app.bot_user_id):
                have, need = (
                    ("slug", "bot_user_id") if app.slug else ("bot_user_id", "slug")
                )
                report.warn(
                    "github-app",
                    f"bot '{bot_name}': github_app declares {have} without {need} — "
                    f"the App commit identity composes only when BOTH are set, so "
                    f"commits will carry the operator identity (get both from "
                    + ("claudlobby host github-app setup output)" if line is None else
                       f"claudlobby --fleet {fleet.name} connector link github --existing)")
                )
        if app and line is None:
            if git_identity_problem and not app.composes_identity:
                shared.add(
                    "git-identity",
                    f"github_app without a composed App identity "
                    f"relies on the operator include for user.email, but "
                    f"{git_identity_problem} — commits will fail 'Author identity "
                    f"unknown'",
                    bot_name,
                )
            for shadow in ("GH_TOKEN", "GITHUB_TOKEN"):
                if _env_has_value(effective_env, shadow):
                    report.warn(
                        "github-app",
                        f"bot '{bot_name}': {shadow} is set in a .env tier while "
                        f"github_app is declared — the composed tools/gh wrapper "
                        f"mints only when neither GH_TOKEN nor GITHUB_TOKEN is "
                        f"set, so an ambient value silently makes `gh` run as "
                        f"THAT identity, not the App (the silent operator-"
                        f"identity substitution the wrapper exists to stop)",
                        key=shadow,
                    )
            if https := [rewrite for taken, _first, rewrite in ssh_rewrites if "https://github.com" in taken.lower()]:
                shared.add(
                    "git-rewrite",
                    f"github_app routing is defeated by this computer's "
                    f"git settings: {https[0]} — an "
                    f"ssh-forcing rewrite bypasses the credential layer entirely "
                    f"(URL rewriting is single-pass; the composed git@->https "
                    f"rule cannot undo it); remove it or scope it away from "
                    f"github.com",
                    bot_name,
                )

        # Observability config (warn). Fields may be None (= use hardcoded default);
        # only validate when explicitly set.
        obs = bot.observability
        if obs.pulse_interval is not None:
            if obs.pulse_interval <= 0:
                report.warn(
                    "obs-range",
                    f"bot '{bot_name}': observability.pulse_interval must be > 0 (got {obs.pulse_interval})"
                )
            elif obs.pulse_interval > 3600:
                report.warn(
                    "obs-range",
                    f"bot '{bot_name}': observability.pulse_interval > 3600s (1h) is unusually long — got {obs.pulse_interval}"
                )
        for retired_key in obs.retired:
            # A key nothing reads is a lie in the config surface: said, never
            # silently ignored (and never refused — an old manifest must load).
            why = _RETIRED_OBSERVABILITY_KEYS.get(retired_key, "retired")
            if retired_key in defaults_obs:
                shared.add(
                    "retired-key",
                    f"defaults.observability.{retired_key} has no reader since the"
                    f" F18 closure — remove it ({why})",
                    bot_name,
                )
            else:
                report.warn(
                    "retired-key",
                    f"bot '{bot_name}': observability.{retired_key} has no reader"
                    f" since the F18 closure — remove it ({why})",
                )
        if obs.bridge_heal_max_attempts is not None and not (
            1 <= obs.bridge_heal_max_attempts <= 10
        ):
            report.warn(
                "obs-range",
                f"bot '{bot_name}': observability.bridge_heal_max_attempts must be "
                f"1..10 (got {obs.bridge_heal_max_attempts})"
            )

        if bot.agent_cli != "claude":
            from .codex_config import settings_holds

            holds = settings_holds(bot, fleet, paths) if bot.agent_cli == "codex" else ("agent_cli",)
            if holds:
                reason = ("execution adapter not shipped for this build" if "agent_cli" in holds
                          else "unsupported settings: " + ", ".join(holds))
                report.errors.append(
                    f"bot '{bot_name}': agent_cli '{bot.agent_cli}' — {reason}. "
                    "Use config validate --render to preview authored files. "
                    "Publication and launch require the qualified adapter (#2149)."
                )

        # A key nothing reads, in the bot's stanza or under `defaults:` (#2145
        # Q1: `runtime:` is the draft spelling of `agent_cli:`). Said, never
        # silently ignored; and refused when its value names a CLI other than
        # the one the bot will run — `runtime: codex` must not quietly run claude.
        # A key whose job moved elsewhere (_RETIRED_BOT_NOTES) is only said.
        for key in (*_RETIRED_BOT_KEYS, *_RETIRED_BOT_NOTES):
            own = key in bot.retired_keys
            if not own and key not in fleet.defaults:
                continue
            value = bot.retired_keys[key] if own else fleet.defaults[key]
            where = f"bot '{bot_name}': {key}" if own else f"defaults.{key}"
            read_instead = _RETIRED_BOT_KEYS.get(key)
            if read_instead is None:
                finding = f"{where} does nothing: {_RETIRED_BOT_NOTES[key]}; remove it"
            elif value is not None and value != getattr(bot, read_instead):
                refusal = (
                    f"{where} is {value!r}, but nothing reads it — the key is {read_instead}:, "
                    f"so this would run {getattr(bot, read_instead)!r}. Rename it to {read_instead}: "
                    f"(#2145)."
                )
                if refusal not in report.errors:
                    report.errors.append(refusal)
                continue
            else:
                finding = (f"{where} has no reader — the key is {read_instead}: (#2145); "
                           f"rename or remove it")
            if own:
                report.warn("retired-key", finding)
            else:
                shared.add("retired-key", finding, bot_name)

        # The known-model vocabulary and suggestions belong to Claude Code.
        # Other CLIs validate their own model and effort in the launch translator.
        if bot.agent_cli != "claude":
            from .agent_cli import for_bot

            try:
                for_bot(bot).session_args(bot)
            except ValueError:
                report.errors.append(f"bot '{bot_name}': check model and effort for {bot.agent_cli}")
        elif bot.model and not is_known_model(bot.model):
            report.warn(
                "model-unknown",
                f"bot '{bot_name}': model '{bot.model}' not in known models{hint(bot.model, KNOWN_MODELS)}. "
                f"Known: {', '.join(sorted(KNOWN_MODELS))}. "
                f"Passing through as-is (may be a new model)."
            )

        # model_strategy.base and escalate_to (warn + suggest)
        if bot.agent_cli == "claude" and bot.model_strategy:
            for field_name, val in [
                ("base", bot.model_strategy.base),
                ("escalate_to", bot.model_strategy.escalate_to),
            ]:
                if val and not is_known_model(val):
                    report.warn(
                        "model-unknown",
                        f"bot '{bot_name}': model_strategy.{field_name} '{val}' not in known models"
                        f"{hint(val, KNOWN_MODELS)}"
                    )

        # Hook event keys, and hook commands under the retired root lib/ (warn).
        # Dedup keys on (command, matcher), so a retired-lib command never folds
        # into the release's $CLAUDLOBBY_NATIVE_DIR copy and both run (#2062).
        for event, entries in bot.hooks.items():
            for entry in entries or []:
                command = str((entry or {}).get("command", ""))
                if RETIRED_HOOK_PREFIX in command:
                    report.warn(
                        "hook-retired-path",
                        f"bot '{bot_name}': {event} hook '{command}' points into the retired root lib/ — "
                        f"delete it from fleet.yaml; the release composes its own "
                        f"$CLAUDLOBBY_NATIVE_DIR copy, so both run (#2062)"
                    )
            if event not in KNOWN_HOOK_EVENTS:
                report.warn(
                    "hook-unknown",
                    f"bot '{bot_name}': hook event '{event}' not recognized{hint(event, KNOWN_HOOK_EVENTS)}. "
                    f"Known events: {', '.join(sorted(KNOWN_HOOK_EVENTS))}. "
                    f"This hook will be silently ignored by Claude Code."
                )


        # RC-killing env vs remote-control/channels (error, #533). extra_flags
        # is checked too so a raw "--remote-control" there gets the same guard.
        # See RC_KILLING_ENV_VARS for why these vars break channel replies.
        # Scope: bot.env is exactly what composes today (config.py doesn't merge
        # defaults.env; the composer emits only bot.env) — if defaults.env ever
        # merges, this check must follow it or it becomes a silent hole.
        needs_rc = (
            bot.remote_control
            or bot.channels
            or any("--remote-control" in f for f in bot.extra_flags)
        )
        if needs_rc:
            for var in RC_KILLING_ENV_VARS:
                if var in bot.env:
                    report.errors.append(
                        f"bot '{bot_name}': env sets {var} but the bot uses "
                        f"remote-control/channels — this var disables Claude Code's "
                        f"feature-flag evaluation and with it remote-control, so "
                        f"channel replies are silently dropped (#533). Remove it, or "
                        f"set remote_control: false and channels: [] if this bot "
                        f"genuinely needs it."
                    )

        # Ecosystem: the Claudron door a vault-wired bot actually walks through
        # is the CLI (Claudron's CLI_CONTRACT is the consumption ABI) — never an
        # MCP server. Warn, never error: a fleet is legitimately composed on a
        # host that has no claudron installed yet.
        if bot.claudron_vault_path:
            if not claudron_on_path:
                shared.add(
                    "claudron-path",
                    f"claudron_vault_path is set but the claudron CLI "
                    f"is not on PATH — bots reach the vault through the CLI "
                    f"(see {CLAUDRON_INTEGRATION_URL})",
                    bot_name,
                )
            vault_path = Path(bot.claudron_vault_path).expanduser()
            if not os.path.isabs(bot.claudron_vault_path) or "${" in bot.claudron_vault_path:
                # Whether it is found from here says nothing: a bot looks from other folders (#1941).
                shared.add(
                    "vault-path",
                    f"claudron_vault_path "
                    f"'{bot.claudron_vault_path}' is not a full path — a bot's claudron CLI takes it as "
                    f"written, from the folder it runs in, and fills in neither '~' nor '${{...}}': "
                    f"write it out from '/' on (see {CLAUDRON_INTEGRATION_URL})",
                    bot_name,
                )
            elif not vault_path.is_dir():
                shared.add(
                    "vault-path",
                    f"claudron_vault_path "
                    f"'{bot.claudron_vault_path}' is not a directory on this host — "
                    f"the bots naming it get no vault (see {CLAUDRON_INTEGRATION_URL})",
                    bot_name,
                )
            if vault_path.is_dir():
                # Memo the scan, not just its result: guard the call so
                # detect_vault (a full walk-up) runs once per distinct path, not
                # once per bot. `setdefault(k, detect_vault(...))` evaluates the
                # default eagerly every iteration and would not save the scan.
                key = bot.claudron_vault_path
                if key not in vault_resolutions:
                    vault_resolutions[key] = detect_vault(vault_path) is not None
                if not vault_resolutions[key]:
                    shared.add(
                        "vault-path",
                        f"claudron_vault_path "
                        f"'{bot.claudron_vault_path}' does not resolve to a vault — "
                        f"no '_shared/' (or 'shared/') hub there and no "
                        f"'.claudron-vault' identity file found walking up "
                        f"(see {CLAUDRON_INTEGRATION_URL})",
                        bot_name,
                    )
                elif claudron_on_path:
                    from .composer import _session_loop_enabled

                    if _session_loop_enabled(bot):
                        state = migration_reader(key)
                        if state.status in ("pending", "old_format"):
                            ids = ", ".join(ident for ident, _ in state.pending) or "see D001"
                            count = len(state.pending) or sum(code == "D001" for code, _ in state.findings)
                            said = (
                                f"has {count} pending migration(s) ({ids}) — the session loop would run hooks on an "
                                f"unmigrated vault. Once per vault, from one clone, a human runs "
                                f"`claudron doctor --fix --json --vault {key}` (it commits), then pulls on every clone "
                                "(vault-sync), then plans again."
                                if state.status == "pending" else
                                f"records vault format {state.vault_format} but the engine is at {state.engine_format}, "
                                "and no migration is pending — check that this Claudron and the vault fit together "
                                f"(`claudron doctor --vault {key}`)."
                            )
                            shared.add("claudron-migration", f"claudron_vault_path '{key}' {said}", bot_name)
                        elif state.status == "unknown":
                            shared.add("claudron-doctor", state.detail, bot_name)

        # Ecosystem: the session loop (L2) needs a vault to run against. An
        # explicit `claudron_session_loop: true` with no `claudron_vault_path` is
        # an error — its hooks (pull/recall/push) and narrow verb grants are
        # meaningless without one. Left UNSET the loop defaults on only when a
        # vault is wired (composer._session_loop_enabled), so this never fires on
        # the default path — only on an opt-in that cannot work. (Loop enabled +
        # vault set but claudron CLI absent is covered by the L1 PATH warning above.)
        if bot.claudron_session_loop is True and not bot.claudron_vault_path:
            report.errors.append(
                f"bot '{bot_name}': claudron_session_loop is true but "
                f"claudron_vault_path is unset — the session loop has no vault to "
                f"pull, recall, or push against. Set claudron_vault_path, or remove "
                f"claudron_session_loop (see {CLAUDRON_INTEGRATION_URL})"
            )

        # Account (warn)
        if bot.account not in fleet.accounts:
            report.warn(
                "account-unknown",
                f"bot '{bot_name}': account '{bot.account}' not in fleet.accounts — falling back to 'default'"
            )

        # Tool deny vs expertise conflict (warn). Flag when a denied tool is
        # core to the bot's expertise — the bot won't be able to do its job.
        if bot.tool_permissions.deny:
            denied = set(bot.tool_permissions.deny)
            for area in bot.expertise:
                core = EXPERTISE_CORE_TOOLS.get(area, set())
                conflict = denied & core
                if conflict:
                    report.warn(
                        "grant-conflict",
                        f"bot '{bot_name}': tools.deny includes {sorted(conflict)} "
                        f"but expertise '{area}' typically requires them"
                    )
            # The one source a human hand-writes, so the one most likely to
            # acquire a bare-absolute path rule now the composer cannot emit one.
            report.errors.extend(
                _inert_path_errors(
                    bot_name, "fleet.yaml", "tools.allow", bot.tool_permissions.allow
                )
                + _inert_path_errors(
                    bot_name, "fleet.yaml", "tools.deny", bot.tool_permissions.deny
                )
            )

            # Also warn if same tool appears in both allow and deny
            if bot.tool_permissions.allow:
                overlap = denied & set(bot.tool_permissions.allow)
                if overlap:
                    report.warn(
                        "grant-conflict",
                        f"bot '{bot_name}': tools {sorted(overlap)} appear in both allow and deny lists"
                    )

        # Autonomous-runner block (Phase 4). Soft validation: mostly warnings
        # since the wrapper at runtime is more authoritative than this static
        # checker. One hard error: github_issues picker without a label.
        ar = bot.autonomous_runner
        if ar is not None:
            if ar.skill not in AUTO_ELIGIBLE_SKILLS:
                # A renamed-away skill names its successor; a similarity match
                # misses /claudna:implement-plan -> /claudna:build (#2543).
                renamed = CLAUDNA_SKILL_RENAMES.get(ar.skill)
                suffix = (f" — clauDNA renamed it to '{renamed}'" if renamed
                          else hint(ar.skill, AUTO_ELIGIBLE_SKILLS))
                report.warn(
                    "autonomous-runner",
                    f"bot '{bot_name}': autonomous_runner.skill '{ar.skill}' is not on the "
                    f"--auto-eligible list — the wrapper will still invoke it, but unknown "
                    f"clauDNA skills may not emit a structured result{suffix}"
                )

            if not _CADENCE_RE.match(ar.cadence):
                report.warn(
                    "autonomous-runner",
                    f"bot '{bot_name}': autonomous_runner.cadence '{ar.cadence}' doesn't match "
                    f"<N><m|h|d> — the bot may not fire on the expected interval"
                )

            if "/" not in ar.target_repo or ar.target_repo.count("/") != 1:
                report.warn(
                    "autonomous-runner",
                    f"bot '{bot_name}': autonomous_runner.target_repo '{ar.target_repo}' "
                    f"should be 'org/repo' format"
                )

            if ar.picker is not None:
                if ar.picker.type == "github_issues" and not ar.picker.label:
                    report.errors.append(
                        f"bot '{bot_name}': autonomous_runner.picker.label is required when "
                        f"type='github_issues'"
                    )

            if ar.bypass is not None:
                if ar.bypass.on_bypass not in BYPASS_ACTIONS:
                    report.warn(
                        "autonomous-runner",
                        f"bot '{bot_name}': autonomous_runner.bypass.on_bypass "
                        f"'{ar.bypass.on_bypass}' not in known set "
                        f"({sorted(BYPASS_ACTIONS)})"
                    )

            for k, v in ar.on_outcome.items():
                if k not in OUTCOME_KEYS:
                    report.warn(
                        "autonomous-runner",
                        f"bot '{bot_name}': autonomous_runner.on_outcome key '{k}' is not a "
                        f"known outcome (expected one of {sorted(OUTCOME_KEYS)})"
                    )
                if v not in OUTCOME_ACTIONS:
                    report.warn(
                        "autonomous-runner",
                        f"bot '{bot_name}': autonomous_runner.on_outcome action '{v}' is not "
                        f"a known action (expected one of {sorted(OUTCOME_ACTIONS)})"
                    )

            for hook in ar.pre_hooks + ar.post_hooks:
                if not hook.startswith("/claudna:"):
                    report.warn(
                        "autonomous-runner",
                        f"bot '{bot_name}': autonomous_runner hook '{hook}' is not a "
                        f"/claudna: skill — hooks should be clauDNA skill names"
                    )

    report.bot = None
    shared.emit(report)


def _validate_teams(fleet: FleetConfig, report: ValidationReport) -> None:
    """Org structure integrity and team membership checks."""
    # Org structure integrity (warn — bot_ids may reference other fleets)
    for bot_name, bot in fleet.bots.items():
        if bot.reports_to and bot.reports_to not in fleet.bots:
            report.warn(
                "topology",
                f"bot '{bot_name}': reports_to '{bot.reports_to}' not found in fleet.bots",
                bots=[bot_name],
            )
        if bot.manages:
            for managed_id in bot.manages:
                if managed_id not in fleet.bots:
                    report.warn(
                        "topology",
                        f"bot '{bot_name}': manages '{managed_id}' not found in fleet.bots",
                        bots=[bot_name],
                    )

    # Team integrity (warn)
    for team in fleet.teams.values():
        if team.manager not in fleet.bots:
            report.warn(
                "topology",
                f"team '{team.name}': manager '{team.manager}' is not in fleet.bots"
            )
        for worker in team.workers:
            if worker not in fleet.bots:
                report.warn(
                    "topology",
                    f"team '{team.name}': worker '{worker}' is not in fleet.bots"
                )


def _check_relative_file(
    label: str, value: str, base: Path, report: ValidationReport, *, hard: bool = False
) -> None:
    """Shared check for config paths defined as relative-to-their-config-file
    (fleet.mission_file, project mission_file): warn on absolute (pathlib's
    / operator would silently discard base), on `..` components (escapes the
    overlay the same way), and on a missing target.

    ``hard=True`` routes the absolute-path case to ``report.errors`` instead of
    ``warnings`` — the L1 deny-by-default posture for fleet.mission_file, whose
    absolute the composer emits into every bot's CLAUDE.md. The `..`/missing
    branches stay warnings (both hard and soft callers share them)."""
    p = Path(value)
    if p.is_absolute():
        msg = f"{label} '{value}' is absolute — must be relative to {base}"
        if hard:
            report.errors.append(msg)
        else:
            report.warn("mission-file", msg)
    elif ".." in p.parts:
        report.warn(
            "mission-file",
            f"{label} '{value}' contains '..' — must stay under {base}"
        )
    elif not (base / value).is_file():
        report.warn("mission-file", f"{label} '{value}' not found under {base}")


def _validate_mission(
    fleet: FleetConfig, paths: Paths, report: ValidationReport
) -> None:
    """Fleet mission — pairing rule: the charter file requires the paragraph,
    so the every-bot anchor can never be starved by a file-only config."""
    if fleet.mission_file and not fleet.mission:
        report.errors.append(
            "fleet.mission_file requires fleet.mission (the one-paragraph "
            "anchor every bot receives)"
        )
    if fleet.mission and "\n" in fleet.mission.strip():
        # .strip(): a YAML folded scalar (mission: >) legitimately ends with
        # a chomped newline — only INTERIOR newlines are the corruption.
        report.errors.append(
            "fleet.mission must be a single paragraph without newlines — it "
            "is rendered into every bot's composed CLAUDE.md (put long-form "
            "content in mission_file)"
        )
    if fleet.mission_file:
        _check_relative_file(
            "fleet.mission_file",
            fleet.mission_file,
            paths.fleet_config_dir,
            report,
            hard=True,
        )


_WORKSTREAMS_KEYS = {"max_active", "lease_days"}


def _validate_workstreams(fleet: FleetConfig, report: ValidationReport) -> None:
    """fleet.workstreams — positive-int bounds; unknown keys warn. The loader is
    tolerant (a bad value falls back to the default); this is where the operator
    hears about it."""
    raw = fleet.workstreams.raw
    if not raw:
        return
    for key in sorted(_WORKSTREAMS_KEYS):
        if key in raw and not is_pos_int(raw[key]):
            report.errors.append(
                f"fleet.workstreams.{key} must be a positive integer, got "
                f"{raw[key]!r} (the default was used instead)"
            )
    for unknown in sorted(k for k in raw if k not in _WORKSTREAMS_KEYS):
        report.warn(
            "unknown-key",
            f"fleet.workstreams: unknown key '{shown_key(unknown)}'"
            f"{hint(plain_start(unknown), _WORKSTREAMS_KEYS)}"
        )


def _validate_fleet(fleet: FleetConfig, report: ValidationReport) -> None:
    """Fleet-level dependency checks."""
    report.errors.extend(fleet.doubled_merges)
    for line in fleet.doubled_keys:
        report.warn("doubled-key", line)
    for line in fleet.unknown_keys:
        report.warn("unknown-key", line)
    for line in fleet.overruled_connectors:
        report.warn("connector-overruled", line)
    # Warn about disabling defaults — unusual, worth flagging
    if not fleet.plugins.include_defaults:
        report.warn(
            "plugin-config",
            "plugins.include_defaults is false — default plugins (claudna) will not be installed"
        )

    # Plugin name format: must be name@marketplace
    for plugin in fleet.plugins.required:
        if not re.match(r"^[\w-]+@[\w-]+$", plugin):
            report.warn(
                "plugin-config",
                f"plugin '{plugin}' does not match expected name@marketplace format"
            )

    # Marketplace source format: github repos must be org/repo
    for mp_name, mp_config in fleet.plugins.marketplaces.items():
        src = mp_config.get("source", {})
        if isinstance(src, dict):
            src_type = src.get("source", "")
            src_repo = src.get("repo", "")
            if src_type == "github" and not _ORG_REPO_RE.match(src_repo):
                report.warn(
                    "plugin-config",
                    f"marketplace '{mp_name}': repo '{src_repo}' does not match "
                    "expected <org>/<repo> format"
                )

    if not fleet.plugins.required:
        return

    # Check installed_plugins.json for declared plugins
    config_dir = Path.home() / ".claude"
    installed_path = config_dir / "plugins" / "installed_plugins.json"

    if not installed_path.is_file():
        report.warn(
            "plugin-uninstalled",
            f"plugins declared in fleet.yaml but {installed_path} not found — "
            "run 'claude plugin install <plugin>' for each declared plugin, or "
            "set CLAUDE_CODE_SYNC_PLUGIN_INSTALL=1 to auto-install on first bot start"
        )
        return

    try:
        installed = json.loads(installed_path.read_text())["plugins"]
        # The question a bot's start asks (_plugin_user_entry): an entry for one directory is no install.
        missing = [plugin for plugin in fleet.plugins.required
                   if not any(entry["scope"] == "user" for entry in installed.get(plugin, []))]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        report.warn(
            "plugin-state-unknown",
            f"could not read {installed_path}: {exc!r} — plugin state unknown"
        )
        return

    for plugin in fleet.plugins.required:
        if plugin in missing:
            # Say when it resolves itself. Declared-but-absent is the NORMAL
            # state before a bot has ever started: start-bot.sh installs declared
            # plugins at launch. Without that context the warning reads as a
            # contradiction of the documented "auto-installed as a fleet default,
            # no manual setup needed", and sends users to install by hand.
            report.warn(
                "plugin-uninstalled",
                f"plugin '{plugin}' declared in fleet.yaml but not installed at user scope yet — "
                "bots install declared plugins at startup, so this usually clears "
                "on the next start; to install now, run "
                f"'claude plugin install {plugin}'"
            )


#: Where the public-write guard finds its Python and this computer's list.
_PUBLIC_WRITE_GUARD_NEEDS = frozenset(
    {"BASH_ENV", "HOME", "PYTHONHOME", "PYTHONPATH"})


def _validate_reserved_env(fleet: FleetConfig, report: ValidationReport) -> None:
    """Refuse a bot env:/secret_files: key that would override a composed value.

    Both blocks are emitted after everything else in bot.conf, so the same key
    there silently wins at source time (last assignment wins). Reserved, hard
    error: the composer's invariants (``COMPOSED_INVARIANT_ENV``), the public-write
    guard's own names and the mention rule's (``GH_MENTION_``) always, what that
    guard needs (``_PUBLIC_WRITE_GUARD_NEEDS``) for a bot that has it, and the
    projects tier map's namespace when projects.yaml composes one.
    """
    from .composer import COMPOSED_INVARIANT_ENV  # local: composer imports config, not us

    project_prefixes = ("PROJECT_TIER_", "PROJECT_REPOS_") if fleet.projects else ()
    for bot_name, bot in fleet.bots.items():
        for block, keys in (("env", bot.env), ("secret_files", bot.secret_files)):
            for key in keys:
                if key.startswith("PUBLIC_WRITE_GUARD_"):
                    report.errors.append(
                        f"bot '{bot_name}': {block} key '{shown_key(key)}' can't be set in a team's file. The list of "
                        "words to keep out of public places belongs to this computer. Remove the key"
                    )
                elif key.startswith("GH_MENTION_"):
                    report.errors.append(
                        f"bot '{bot_name}': {block} key '{shown_key(key)}' can't be set in a team's file. To let bots "
                        "mention somebody on GitHub, use github.mention_allowlist. Remove the key"
                    )
                elif bot.public_write_guard and key in _PUBLIC_WRITE_GUARD_NEEDS:
                    report.errors.append(
                        f"bot '{bot_name}': {block} key '{shown_key(key)}' can't be set for a bot that has "
                        "public_write_guard on, because the guard needs this computer's own value. Remove the key"
                    )
                elif key in COMPOSED_INVARIANT_ENV:
                    report.errors.append(
                        f"bot '{bot_name}': {block} key '{shown_key(key)}' is reserved. Claudlobby sets "
                        "it itself for every bot. Remove the key"
                    )
                elif project_prefixes and key.startswith(project_prefixes):
                    report.errors.append(
                        f"bot '{bot_name}': {block} key '{shown_key(key)}' is in the reserved projects "
                        "namespace — it would clobber the tier map composed from projects.yaml"
                    )


# projects.yaml keys become PROJECT_TIER_<SLUG> env names — same charset as
# bot ids so ProjectConfig.env_slug always yields a shell identifier.
_PROJECT_KEY_RE = re.compile(r"^[a-z][a-z0-9-]*$")


def _validate_projects(
    fleet: FleetConfig, paths: Paths, report: ValidationReport
) -> None:
    """Validate the optional projects.yaml tier (goal-aware fleet, P2)."""
    # A bot env:/secret_files: key in the PROJECT_TIER_/PROJECT_REPOS_ namespace is
    # refused by _validate_reserved_env, with the composer's other reserved names.
    repo_owners: dict[str, str] = {}
    # A derived registry is validated exactly like a declared one — the tier,
    # slug and whitespace rules are properties of what composes, not of who
    # wrote it — but every message says which it is, or it sends the operator
    # looking for a projects.yaml entry they never wrote.
    # A git project from fleet.yaml `projects` is derived even beside a declared file.
    for key, project in fleet.projects.items():
        derived = fleet.projects_derived or not project.declared
        label = f"{'derived project' if derived else 'project'} '{key}'"

        if not _PROJECT_KEY_RE.match(key):
            report.errors.append(
                f"project key '{key}' is invalid — use lowercase kebab-case "
                f"([a-z][a-z0-9-]*), it becomes the PROJECT_TIER_* env name"
            )

        # title renders verbatim into the manager's composed CLAUDE.md table:
        # a newline is a prompt-injection surface (fake sections in the
        # agent's own instructions), a pipe breaks the table. Corruption
        # class -> error, with a composer backstop for unvalidated paths.
        if "\n" in project.title or "|" in project.title:
            report.errors.append(
                f"{label}: title must not contain newlines or '|' — it is "
                f"rendered into the composed CLAUDE.md projects table"
            )

        if project.validation.tier not in VALID_TIERS:
            report.errors.append(
                f"{label}: validation.tier '{project.validation.tier}' is not "
                f"one of {'/'.join(VALID_TIERS)}"
                f"{hint(project.validation.tier, VALID_TIERS)}"
            )

        # A project derived from a `project` mount is joined by its folder; a git project kept on this
        # computer (no GitHub repository) by its own name.
        if not project.repos and project.directory is None and project.git is None:
            report.errors.append(
                f"{label}: repos is empty — repos is the join key that maps "
                f"work to this project's closure bar"
            )
        for repo in project.repos:
            if any(c.isspace() for c in repo):
                # PROJECT_REPOS_* is word-split when consumed in shell — an
                # embedded space silently corrupts the list.
                report.errors.append(
                    f"{label}: repos entry '{repo}' contains whitespace — "
                    f"it would word-split when PROJECT_REPOS_* is consumed"
                )
            elif not _ORG_REPO_RE.match(repo):
                report.warn(
                    "repo-format",
                    f"{label}: repos entry '{repo}' does not match <org>/<repo> format"
                )
            elif repo in repo_owners and repo_owners[repo] != key:
                report.warn(
                    "project-overlap",
                    f"repo '{repo}' is claimed by both '{repo_owners[repo]}' "
                    f"and '{key}' — tier resolution is ambiguous"
                )
            else:
                repo_owners[repo] = key

        if project.mission_file:
            _check_relative_file(
                f"{label}: mission_file",
                project.mission_file,
                paths.fleet_config_dir,
                report,
            )

        for unknown in sorted(project.raw):
            if unknown == "metrics":
                report.warn(
                    "unknown-key",
                    f"{label}: 'metrics' is reserved for the metrics plan and "
                    f"not part of the v1 schema — ignored"
                )
            else:
                report.warn(
                    "unknown-key",
                    f"{label}: unknown key '{shown_key(unknown)}'{hint(plain_start(unknown), PROJECT_KEYS)}"
                )

        for unknown in sorted(project.validation.raw):
            report.warn(
                "unknown-key",
                f"{label}: unknown validation key "
                f"'{shown_key(unknown)}'{hint(plain_start(unknown), _PROJECT_VALIDATION_KEYS)}"
            )


def _validate_sweep(fleet: FleetConfig, report: ValidationReport) -> None:
    """Validate the opt-in fleet.sweep (rolling code-audit) block."""
    sweep = fleet.sweep
    if sweep is None or not sweep.enabled:
        return

    # owner_bot must name a real bot in this fleet
    if not sweep.owner_bot:
        report.errors.append("sweep.owner_bot is required when sweep is enabled")
    elif sweep.owner_bot not in fleet.bots:
        report.errors.append(
            f"sweep.owner_bot '{sweep.owner_bot}' is not a bot in this fleet"
            f"{hint(sweep.owner_bot, set(fleet.bots))}"
        )

    # Repos: an explicit sweep.repos list OR the owner's scope.repos must exist,
    # else the selector has nothing to audit.
    owner = fleet.bots.get(sweep.owner_bot) if sweep.owner_bot else None
    owner_scope = owner.scope.repos if (owner and owner.scope) else []
    if not sweep.repos and not owner_scope:
        report.errors.append(
            f"sweep is enabled but has no repos — set sweep.repos or give owner "
            f"'{sweep.owner_bot}' a scope.repos list"
        )

    for repo in sweep.repos:
        if not _ORG_REPO_RE.match(repo):
            report.warn(
                "repo-format",
                f"sweep.repos entry '{repo}' does not match <org>/<repo> format"
            )

    # schedule is a systemd OnCalendar expression — light sanity check only.
    if not re.search(r"\d{1,2}:\d{2}", sweep.schedule):
        report.warn(
            "schedule-format",
            f"sweep.schedule '{sweep.schedule}' has no HH:MM time — expected a "
            f"systemd OnCalendar expression like '*-*-* 03:00:00'"
        )

    _validate_sweep_audit_types(sweep.audit_types, report)


def _validate_sweep_audit_types(audit_types: list[str], report: ValidationReport) -> None:
    """Warn on each ``sweep.audit_types`` entry the code-audit-sweep skill does not run.

    The selector hands the skill one entry per run, by day of year. The skill runs
    the types in its table (``CODE_AUDIT_SWEEP_TYPES``); for any other name it
    audits nothing and emits ``audit_failed`` (a ``notice``) on the day the rotation
    picks that entry. Said here instead, once per name, so it is read before any
    run; a warning, never an error: an old manifest must load, as with a retired
    key (#2992).

    A name the skill's table listed before #2991 names the type that replaced it
    (``CODE_AUDIT_RENAMED_TYPES``), read before the closest-type suggestion, which
    misses two of the three.
    """
    runs = ", ".join(CODE_AUDIT_SWEEP_TYPES)
    for entry in dict.fromkeys(audit_types):
        if entry in CODE_AUDIT_SWEEP_TYPES:
            continue
        successor = CODE_AUDIT_RENAMED_TYPES.get(entry)
        lens = successor or entry
        if lens in CODE_AUDIT_BY_HAND_TYPES:
            report.warn(
                "audit-type",
                f"sweep.audit_types entry '{entry}' runs only by hand, as "
                f"/claudna:audit {lens} in an attended session: code-audit-sweep "
                f"runs {runs}, so a run that picks it audits nothing and emits "
                f"audit_failed",
            )
        else:
            suffix = (
                f" — the skill renamed it to '{successor}'"
                if successor
                else hint(entry, CODE_AUDIT_SWEEP_TYPES)
            )
            report.warn(
                "audit-type",
                f"sweep.audit_types entry '{entry}' is not a type code-audit-sweep "
                f"runs ({runs}): a run that picks it audits nothing and emits "
                f"audit_failed{suffix}",
            )


def _manifest_leading_comment(fleet_yaml: Path, published=None) -> str:
    """The run of `#` lines at the top of a manifest, before any YAML.

    Read as TEXT rather than through yaml.safe_load, because a comment is
    exactly what the parser throws away — and the status a fleet writes about
    itself ("DRAFT", "not spun up") lives nowhere else.
    """
    out: list[str] = []
    try:
        with (fleet_yaml.open() if published is None else io.StringIO(published[fleet_yaml]["fleet"])) as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    if out:
                        break
                    continue
                if not stripped.startswith("#"):
                    break
                out.append(stripped)
    except OSError:
        return ""
    return "\n".join(out)


def _fleet_repo_claims(fleet_dir: Path, published=None) -> tuple[set[str], bool]:
    """Every repo a fleet claims, as ``org/repo``, read from its own files.

    The union of its ``projects.yaml`` repos and the ``scope.repos`` of its
    manifest's ``defaults`` and ``bots`` blocks — the same two sources the
    derivation bridges, normalised through the same ``_qualified_repo`` so a
    bare ``scope`` entry and a qualified ``projects.yaml`` entry compare
    like for like. Without that, the two shapes never collide and the rung
    is dead code.

    Returns ``(claims, readable)``. ``readable`` is False when the manifest
    could not be parsed: absence of evidence must not license a claim
    (#1146), so the caller stays silent and discloses rather than reporting
    an overlap it could not compute.
    """
    claims: set[str] = set()
    fleet_yaml = fleet_dir / "fleet.yaml"
    if published is not None and fleet_yaml not in published:
        raise ValueError("a local fleet is outside the published roster")
    try:
        doc = yaml.safe_load(fleet_yaml.read_text() if published is None else published[fleet_yaml]["fleet"]) or {}
    except (OSError, yaml.YAMLError):
        return claims, False
    if not isinstance(doc, dict):
        return claims, False
    fleet_block = doc.get("fleet")
    if not isinstance(fleet_block, dict):
        return claims, False

    def _harvest(scope: Any) -> None:
        if not isinstance(scope, dict):
            return
        org = scope.get("org")
        org = org if isinstance(org, str) else None
        repos = scope.get("repos")
        if not isinstance(repos, list):
            return
        for repo in repos:
            if isinstance(repo, str) and repo:
                claims.add(_qualified_repo(repo, org))

    fleet_defaults = fleet_block.get("defaults")
    if isinstance(fleet_defaults, dict):
        _harvest(fleet_defaults.get("scope"))
    bots = fleet_block.get("bots")
    if isinstance(bots, dict):
        for bot_def in bots.values():
            if isinstance(bot_def, dict):
                _harvest(bot_def.get("scope"))

    # A declared projects.yaml is already org/repo by convention; run it
    # through the same normaliser anyway so an unqualified entry there is
    # not silently a different repo from the same name in scope.
    try:
        path = fleet_dir / "projects.yaml"
        projects = (load_projects(path) if published is None else
                    _project_document(path, yaml.safe_load(published[fleet_yaml]["projects"] or "")))
        for project in projects.values():
            for repo in project.repos:
                claims.add(_qualified_repo(repo, None))
    except (OSError, yaml.YAMLError, ValueError):
        # A broken projects.yaml is _validate_projects' to report for THIS
        # fleet and not ours to report for a sibling; the scope half still
        # stands, so this is a narrowing of evidence, not a loss of it.
        pass
    return claims, True


def _checkin_equipped_leaf_managers(fleet: FleetConfig, paths: Paths) -> list[str]:
    """The leaf managers this fleet actually composes the check-in onto.

    One definition because TWO rungs need it and they need it for opposite
    reasons (#1680): `_validate_goal_binding` warns when such a bot exists with
    no Projects table to dispatch against, and `_validate_ignition` must know
    whether that warning is firing before it may name it as a co-requisite.
    Hand-writing the second as `not fleet.projects` shipped an ignition warning
    pointing at a goal-binding warning that was not in the output — the exact
    failure the cross-reference exists to prevent, inverted.
    """
    from .composer import resolve_effective_protocols  # local: composer imports config, not us

    equipped = []
    for name in sorted(fleet.leaf_manager_bots()):
        bot = fleet.bots.get(name)
        if bot is None:
            continue
        try:
            protocols = resolve_effective_protocols(bot, fleet, paths, is_manager=True)
        except Exception:  # a compose-time problem is not this rung's to report
            continue
        if "checkin" in protocols:
            equipped.append(name)
    return equipped


def _validate_goal_binding(
    fleet: FleetConfig,
    paths: Paths,
    report: ValidationReport,
    doors: list | None = None,
    published=None,
) -> None:
    """The three gaps that let a fleet ship with no goal binding at all.

    Each is a WARNING and none may become an error: two fleets touching one
    repo is a legitimate configuration a warning may name and nothing may
    refuse, and a DRAFT header is a fact about intent that only a human can
    resolve.

    ``doors`` is passed by a caller that has already resolved them — see
    :func:`ignition.ignition_gap`.
    """
    # --- an equipped leaf manager with no composable Projects table --------
    if not fleet.projects:
        equipped = _checkin_equipped_leaf_managers(fleet, paths)
        if equipped:
            from .ignition import NO_DOOR_CO_REQUISITE, ignition_gap

            report.warn(
                "projects-missing",
                f"bot(s) {', '.join(equipped)} are check-in-equipped but no "
                f"'## Projects' table can compose: this fleet declares no "
                f"projects.yaml and no bot declares scope.repos or a project "
                f"mount, so the derivation had nothing to derive from — the "
                f"check-in's 'dispatch' action needs --project and is "
                f"unavailable. Give a bot a 'scope: {{org: <org>, repos: "
                f"[<repo>]}}' block or a 'mounts: {{project: <folder>}}' entry, "
                f"or declare projects.yaml beside fleet.yaml"
                + (
                    NO_DOOR_CO_REQUISITE
                    if ignition_gap(fleet, paths, doors)
                    else ""
                )
            )

    # --- a repo claimed by two fleets on one host --------------------------
    ours = {repo for p in fleet.projects.values() for repo in p.repos}
    local_dir = paths.root / "local"
    current_fleet = paths.fleet_dir.name if paths.fleet_dir else None
    if ours and local_dir.is_dir():
        for fleet_dir in _iter_fleet_dirs(local_dir):
            if fleet_dir.name == current_fleet:
                continue
            # PRESENCE, not emptiness (source_state.py's rule): _iter_fleet_dirs
            # yields SYSTEM CONTAINERS as well as fleets, and a dir with no
            # manifest is not a fleet that failed to parse — it is not a fleet.
            # Disclosing it would page the operator about `local/<system>/` on
            # every run and train them to ignore the real disclosure.
            if not (fleet_dir / "fleet.yaml").is_file():
                continue
            theirs, readable = _fleet_repo_claims(fleet_dir, published)
            if not readable:
                report.warn(
                    "overlap-unchecked",
                    f"fleet '{fleet_dir.name}': manifest could not be parsed, "
                    f"so its repo claims were NOT compared against this "
                    f"fleet's — this is an unchecked overlap, not a clean one"
                )
                continue
            for repo in sorted(ours & theirs):
                report.warn(
                    "repo-overlap",
                    f"repo '{repo}' is claimed by both this fleet "
                    f"('{current_fleet or fleet.name}') and fleet "
                    f"'{fleet_dir.name}' on this host — decide which fleet "
                    f"owns it; both managers may otherwise dispatch and close "
                    f"work in it"
                )

    # --- a DRAFT manifest that has already shipped -------------------------
    if paths.fleet_dir:
        header = _manifest_leading_comment(paths.fleet_yaml, published)
        if "DRAFT" in header:
            bots_dir = paths.fleet_dir / "runtime" / "bots"
            composed = (
                [d.name for d in sorted(bots_dir.iterdir())
                 if d.is_dir() and (d / "bot.conf").is_file()]
                if bots_dir.is_dir()
                else []
            )
            if composed:
                report.warn(
                    "draft-manifest",
                    f"fleet.yaml's leading comment still says DRAFT, but "
                    f"{len(composed)} bot(s) are composed ({', '.join(composed)}) "
                    f"— the manifest describes a fleet that has shipped; drop "
                    f"the DRAFT header or say what is still undecided"
                )


def _validate_cross_fleet_collisions(
    fleet: FleetConfig, paths: Paths, report: ValidationReport
) -> None:
    """Warn when bot names collide with bots in other fleets on the same host.

    tmux session names are derived from the bot directory basename, so two
    fleets with a bot named 'alex' would fight over the same tmux session.
    Fleets are enumerated at both depths (flat ``local/<fleet>/`` and nested
    ``local/<system>/<fleet>/``), so a nested sibling is not invisible to the
    scan.
    """
    local_dir = paths.root / "local"
    if not local_dir.is_dir():
        return

    current_fleet = paths.fleet_dir.name if paths.fleet_dir else None
    bot_names = set(fleet.bots)

    for fleet_dir in _iter_fleet_dirs(local_dir):
        if fleet_dir.name == current_fleet:
            continue
        other_bots_dir = fleet_dir / "runtime" / "bots"
        if not other_bots_dir.is_dir():
            continue
        for bot_dir in sorted(other_bots_dir.iterdir()):
            if not bot_dir.is_dir() or not (bot_dir / "bot.conf").is_file():
                continue
            if bot_dir.name in bot_names:
                report.warn(
                    "name-collision",
                    f"bot '{bot_dir.name}' also exists in fleet '{fleet_dir.name}' "
                    f"— tmux session names will collide on this host",
                    bots=[bot_dir.name],
                )


def _validate_job_enroll(fleet: FleetConfig, paths: Paths, report: ValidationReport) -> None:
    """Refuse a job that is no mapping of settings, and an ``enroll`` that is not ``true`` or ``false`` (#4149).

    The composer can't read a job that is no mapping, and it asks only whether ``enroll`` is empty, so a quoted
    "false" switches on a job that is off by default. A name with nothing after it is only warned about where the
    default jobs are off: nothing reads it there, and such a team updates as it is. The check is here, not in
    ``load_fleet``: a computer that runs with such a line must still be read and repaired."""
    jobs_on = fleet.system_defaults.enabled and fleet.system_defaults.timers
    for name, job in fleet.defaults.get("jobs", {}).items():
        if not isinstance(job, dict):
            said = (f"{paths.fleet_yaml}: defaults.jobs.{shown_key(name)} must be a mapping of the job's settings, got "
                    f"{shown_shape(job)}; write them as lines under its name, such as enroll: true, or leave the job "
                    "out for its default")
            if job is None and not jobs_on:
                report.warn("job-inert", said)
            else:
                report.errors.append(said)
        elif "enroll" in job and not isinstance(job["enroll"], bool):
            report.errors.append(
                f"{paths.fleet_yaml}: defaults.jobs.{shown_key(name)}.enroll must be true or false, got "
                f"{shown_shape(job['enroll'])}; write true or false without quotes, or leave the line out for the "
                "job's own default")


def _validate_timers(fleet: FleetConfig, report: ValidationReport) -> None:
    """Grant `validate` ≡ `generate` for timer scripts: a raw absolute in a fleet
    job's ``script`` fails generate (compose_fleet_timers), so the census must catch
    it too. Reads the fleet's own merged defaults (``fleet.defaults`` — the dict
    ``load_fleet`` builds and stores on the fleet), so the check runs on every
    surface that calls ``validate`` and cannot be silently skipped by a caller that
    forgets to thread it in. Gated on the composer's own emit condition (system
    defaults enabled + timers on) so validate never flags a job generate would not
    emit — a false positive there would itself break the zero-FP bar (#704)."""
    sd = fleet.system_defaults
    if not (sd.enabled and sd.timers):
        return
    from .path_audit import timer_script_findings

    jobs = fleet.defaults.get("jobs", {})
    for sf in timer_script_findings(jobs):
        report.errors.append(
            f"{sf.source} — {sf.reason}: {sf.shown} "
            "(anchor the script on $CLAUDLOBBY_ROOT)"
        )
    for name, job in jobs.items():
        delay = job.get("startup_delay") if isinstance(job, dict) else None
        if delay is None:
            continue
        try:
            in_range = 1 <= int(delay) <= 3600
        except (TypeError, ValueError):
            in_range = False
        if not in_range:
            report.warn(
                "obs-range",
                f"jobs.{name}.startup_delay must be 1-3600 seconds (got {delay!r}): for an "
                "interval that keeps OnUnitActiveSec= (one that does not divide an hour or a "
                "day), 0 starts the job with every other producer, and a long delay postpones "
                "its first run after every manager restart",
            )

    # An armed beat on a leafless fleet warns rather than staying silent. The
    # compose-time job gate (composer.LEAF_MANAGER_GATED_JOBS) filters
    # `manager-checkin` out of `timers` BEFORE anything reads `enroll` — see
    # compose_fleet_timers — so an operator who arms it
    # (`defaults.jobs.manager-checkin.enroll: true`) on a fleet with no leaf
    # manager gets total silence: no unit composes, and nothing said why.
    # Never an error: the fleet.yaml line is well-formed and would fire the
    # moment the fleet gained a leaf manager.
    mc = jobs.get("manager-checkin")
    if "manager-checkin" in jobs and not isinstance(mc, dict):
        return  # neither armed nor unarmed: _validate_job_enroll says what is wrong with the line
    armed = mc is not None and mc.get("enroll", True)
    if armed and not fleet.leaf_manager_bots():
        report.warn(
            "job-inert",
            "manager-checkin is armed (defaults.jobs.manager-checkin.enroll: "
            "true) but this fleet has no local workers — its declared "
            "manager is the only bot — so no "
            "unit is composed and nothing will fire."
        )

    # The mirror (fix wave B item 1d): a fleet WITH a leaf manager the
    # check-in default equipped (system_defaults.protocols) where
    # manager-checkin was never armed gets total silence too — the composed
    # CLAUDE.md tells that bot "silence is the default" while nothing ever
    # triggers a check-in, and nothing here said so. Same jobs dict and
    # fleet.leaf_manager_bots() as the warning above — these two are each
    # other's mirror. Suppressed when system_defaults.protocols is off:
    # nobody was equipped by default, so there is nothing to warn about.
    leaf_managers = fleet.leaf_manager_bots()
    if leaf_managers and not armed and sd.protocols:
        n = len(leaf_managers)
        report.warn(
            "job-unarmed",
            f"manager-checkin is not armed, but this fleet has {n} leaf "
            f"manager{'' if n == 1 else 's'} equipped with the check-in by "
            "default — no beat runs, and a check-in happens only when the "
            "operator sends /checkin by hand. Arm it with `defaults: { "
            "jobs: { manager-checkin: { enroll: true } } }` in fleet.yaml, "
            "then ask the operator to apply it with "
            f"`{APPLY_SETTINGS}`."
        )


def _validate_alert_pair(fleet: FleetConfig, report: ValidationReport) -> None:
    """Warn where a fleet timer's alert chat has no sender to pair with (#1771).

    The runtime resolves (chat, sender) as one pair and REFUSES a chat whose
    sender it cannot name, so both gaps are loud there — this says so before
    the first alert rather than at it. Gated like ``_validate_timers``: only a
    fleet whose timers are emitted has a fleet-timer alert to deliver."""
    if not _fleet_timers_emitted(fleet):
        return
    chat = fleet.telegram_group_chat_id
    if chat and fleet_alert_sender(fleet, str(chat)) is None:
        report.warn(
            "alert-unpaired",
            "telegram_group_chat_id: no declared channel bot is in the fleet chat "
            "(none has it as its own chat), so fleet-timer alerts to it will be "
            "REFUSED at runtime (#1771)"
        )
    fp = fleet.fleet_pulse
    if fp is not None and fp.escalation_chat_id and not fp.escalation_state_dir:
        report.warn(
            "alert-unpaired",
            "fleet_pulse.escalation_chat_id is set without "
            "fleet_pulse.escalation_state_dir: escalation pages will be REFUSED at "
            "runtime. Set escalation_state_dir (FLEET_PULSE_ESCALATION_STATE_DIR) "
            "to the channel state dir of a bot that is a member of the escalation "
            "chat (#1771)"
        )


def _fleet_timers_emitted(fleet: FleetConfig) -> bool:
    """Whether this fleet's timers are composed, so it has fleet-timer alerts to send."""
    sd = fleet.system_defaults
    return bool(sd.enabled and sd.timers)


def _validate_alert_sender(fleet: FleetConfig, report: ValidationReport) -> None:
    """Warn where a fleet alert is sent as a bot that is not the fleet manager (#3127).

    The sender is ``fleet_alert_sender``'s. The timers alert the fleet chat;
    `fleet notify`, a failed job and a failed message write alert the manager's
    own chat. A declared ``fleet_pulse`` pair sends those three, and fleet-pulse's
    alerts: the one timer unit it is composed into. The other timers still alert
    the fleet chat as this sender, so they are still warned.
    This reads the configuration only: at send time the runtime also passes over
    a manager whose channel state dir holds no token file, and logs that line."""
    fp = fleet.fleet_pulse
    declared_pair = fp is not None and bool(fp.escalation_chat_id)
    uses: dict[str, tuple[AlertSender, list[str]]] = {}
    chat = fleet.telegram_group_chat_id
    if chat and _fleet_timers_emitted(fleet):
        sender = fleet_alert_sender(fleet, str(chat))
        if sender is not None and sender.bot_id != fleet.manager:
            uses.setdefault(sender.bot_id, (sender, []))[1].append(
                "the fleet-timer alerts to the fleet chat"
                + (" other than fleet-pulse's" if declared_pair else ""))
    target = None if declared_pair else manager_alert_target(fleet)
    if target is not None and target[1].bot_id != fleet.manager:
        uses.setdefault(target[1].bot_id, (target[1], []))[1].append(
            "`fleet notify`, a failed job and a failed message write")
    for bot_id, (sender, what) in uses.items():
        report.warn(
            "alert-sender",
            f"{' and '.join(what)} are sent as '{bot_id}', not the fleet manager "
            f"'{fleet.manager}': {sender.manager_why}. To send them as the manager, make "
            "it a Telegram channel bot whose own chat is that chat (#3127)"
        )


def _validate_alert_target(fleet: FleetConfig, report: ValidationReport) -> None:
    """Warn where a fleet that uses Telegram leaves its alerts no Telegram target (#2654).

    `fleet notify`, a failed job's alert and a failed message write's alert go to
    the declared ``fleet_pulse`` pair, else to the manager's own chat, sent as
    the manager's own bot or, when the manager cannot send there, the first other
    channel bot in it (``manager_alert_target``, #3127). With neither they reach
    the manager's pane only, which nobody reads when the manager's session is
    what is down (#997). A chat declared without its sender is
    ``alert-unpaired``'s. A fleet that configures no Telegram (no fleet chat, and
    no bot declares a handle, a chat or a token) is not warned: its bots take the
    Telegram channel by default, so the channel alone says nothing about whether
    Telegram is set up, and a warning on every minimal manifest would be noise."""
    fp = fleet.fleet_pulse
    if (fp is not None and fp.escalation_chat_id) or manager_alert_target(fleet) is not None:
        return
    if not fleet.telegram_group_chat_id and not any(
            bot.telegram.handle or bot.telegram.chat_id or bot.telegram.token_env
            for bot in fleet.bots.values()):
        return
    if telegram_handle(fleet.bots[fleet.manager]) is None:
        why, fix = "is not a Telegram channel bot, nor is any other bot in its chat,", ""
    else:
        why = "has no Telegram chat (its telegram.chat_id or the fleet's telegram_group_chat_id)"
        fix = "set one of those, or "
    report.warn(
        "alert-pane-only",
        f"fleet manager '{fleet.manager}' {why} and the fleet declares no fleet_pulse "
        "escalation pair, so `fleet notify`, a failed job and a failed message write "
        "alert its pane only, unless its .env tiers set TELEGRAM_GROUP_CHAT_ID and "
        f"TELEGRAM_STATE_DIR. To reach Telegram, {fix}declare "
        "fleet_pulse.escalation_chat_id and escalation_state_dir (#2654)"
    )


def _validate_fleet_pulse_cap(fleet: FleetConfig, report: ValidationReport) -> None:
    """fleet_pulse.timeout_s caps the pulse sweep; the sweep clamps it to the same range."""
    from .config import FLEET_PULSE_TIMEOUT_RANGE

    low, high = FLEET_PULSE_TIMEOUT_RANGE
    cap = getattr(fleet.fleet_pulse, "timeout_s", None)
    if cap is not None and not low <= cap <= high:
        report.warn("obs-range", f"fleet_pulse.timeout_s must be {low}-{high} seconds (got {cap}); it is clamped")


def _validate_ignition(
    fleet: FleetConfig,
    paths: Paths,
    report: ValidationReport,
    doors: list | None = None,
) -> None:
    """The same composite ignition question as doctor's ``check_ignition``,
    at compose time too (#1633) — the same predicate, one warning, beside
    the manager-checkin pair above.

    Deliberately a SIBLING of :func:`_validate_timers`, not nested inside
    it: that function returns early when ``not (sd.enabled and sd.timers)``,
    which is correct for its own two warnings (both are about the
    ``manager-checkin`` job, which exists only as a ``defaults.jobs`` entry
    when system-defaults timers compose it) but would be wrong here —
    ``briefing.slots`` and ``brief.on_start`` are per-bot fleet.yaml fields
    with nothing to do with system-defaults timers, so a fleet that disabled
    those timers could still validly have one configured directly, and
    nesting this check there would silently suppress the warning for it.

    Declared state only; an armed-but-unenrolled door is #839/#1040's gap,
    named in the warning's own text rather than answered here.
    """
    from .ignition import ignition_doors, ignition_gap, ignition_warning_tail

    if doors is None and fleet.leaf_manager_bots():
        doors = ignition_doors(fleet, paths)
    if not ignition_gap(fleet, paths, doors):
        return
    cheapest = next(d for d in doors if d.name == "briefing.slots")
    # The co-requisite names `_validate_goal_binding`'s warning, so it must
    # ask THAT warning's condition and not a look-alike (#1680). At validate()
    # time the no-projects finding additionally requires a CHECK-IN-EQUIPPED
    # leaf manager; a plain `not fleet.projects` here shipped an ignition
    # warning pointing at a goal-binding warning that was not in the output —
    # measured on a fleet with `system_defaults.protocols: false`.
    goal_binding_warns = bool(
        not fleet.projects and _checkin_equipped_leaf_managers(fleet, paths)
    )
    report.warn(
        "ignition-unarmed",
        "no ignition door is armed on this fleet — nothing gives an idle "
        "bot a turn (declared state; this does not check whether an armed "
        "door is actually enrolled — see #839/#1040)."
        + ignition_warning_tail(
            cheapest.arm_line, goal_binding_warns=goal_binding_warns
        )
    )


def _validate_library_frontmatter(paths: Paths, report: ValidationReport) -> None:
    """Fail loud on malformed YAML frontmatter in any library ``.md`` file.

    ``loader.parse_frontmatter`` degrades safely at compose (it drops an
    unparseable block), so a malformed library file would otherwise silently
    lose its frontmatter — and, before the loader was hardened, leak the raw
    ``---`` block into every equipping bot's composed CLAUDE.md. Catching it
    here blocks ``validate`` (and ``generate``) until the file is fixed.

    Scans every ``.md`` under the base library and the fleet overlay (READMEs
    excepted); ``.json`` MCP fragments and ``tool.yaml`` templates carry no
    markdown frontmatter and are out of scope.
    """
    from .loader import frontmatter_error

    roots = [paths.base_library, paths.overlay_library]
    seen = set()
    for root in roots:
        if root is None or not root.is_dir():
            continue
        for md in sorted(root.rglob("*.md")):
            if md.name.startswith("README"):
                continue
            resolved = md.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            try:
                text = paths.library_text(md)
            except OSError as exc:
                report.warn("library-unreadable", f"library file unreadable: {md} ({exc})")
                continue
            err = frontmatter_error(text)
            if err is not None:
                try:
                    rel = md.relative_to(root)
                except ValueError:
                    rel = md
                report.errors.append(
                    f"malformed frontmatter in library file '{rel}': {err}"
                )


# The ``requires.<kind>`` keys the composer reads, per library kind:
# resolve_effective_skills reads ``skills`` from protocols and integrations,
# and resolve_effective_protocols reads ``protocols`` from integrations.
_REQUIRES_READ = {
    "protocols": ("skills",),
    "integrations": ("skills", "protocols"),
}


def _requirement_resolvable(paths: Paths, kind: str, name: str) -> bool:
    """Whether a ``requires.<kind>`` entry names an item some library holds."""
    if kind == "skills":
        if name.endswith("/"):
            return bool(paths.expand_skill_folder(name.rstrip("/")))
        return paths.find_library_dir("skills", name) is not None
    if name.endswith("/"):
        return bool(paths.expand_library_folder(kind, name.rstrip("/")))
    return paths.find_library_file(kind, name, ".md") is not None


def _validate_library_requires(paths: Paths, report: ValidationReport) -> None:
    """Fail loud on a malformed or unresolvable ``requires:`` entry (spec §10).

    The scope is what the composer reads (``_REQUIRES_READ``): protocols ->
    skills, and integrations -> skills and protocols. An entry naming an item
    absent from the library is an error. Library-wide and scanned ONCE
    PER FILE — never once per equipping bot — the same "one defect, one error"
    rule :func:`_validate_env_contracts` states in its docstring
    (`validator.py:383-396`): the defect is a property of the library FILE,
    so an unequipped item with a broken requirement is still caught, and a
    fleet where several bots equip it gets one message, not several.

    Also reports a non-string entry (``requires: {skills: [3]}``) — one error
    per file, same rule. ``loader.requires_in`` drops a non-string entry
    rather than raising (the ``_read_tool_grants`` posture), which means the
    filtered dict this function otherwise reads has already lost the fact that
    something was dropped; catching it here means reading the RAW frontmatter
    block beside the filtered one, or the drop stays silent.
    """
    from .loader import parse_frontmatter, requires_in

    heads: list[tuple[str, object, dict]] = []  # library kind, file, frontmatter
    seen: set[Path] = set()
    for root in (paths.base_library, paths.overlay_library):
        for md in sorted((root / "protocols").rglob("*.md")):
            if md.name.startswith("README") or md.resolve() in seen:
                continue
            seen.add(md.resolve())
            try:
                fm, _ = parse_frontmatter(md.read_text(encoding="utf-8"))
            except OSError:
                continue
            heads.append(("protocols", md.relative_to(root), fm))
    for guide in _each_file_once(connectors.all_guides(paths)):
        try:
            file = f"connectors/{guide.file}" if guide.shipped else f"integrations/{guide.name}.md"
            heads.append(("integrations", file, guide.head))
        except ValueError:
            continue

    for kind, rel, fm in heads:
        raw_requires = fm.get("requires")
        if isinstance(raw_requires, dict) and any(
            isinstance(v, list) and any(not isinstance(x, str) for x in v)
            for v in raw_requires.values()
        ):
            report.errors.append(
                f"{kind[:-1]} '{rel}' requires: block holds a non-string "
                "entry — every name in a requires.<kind> list must be a "
                "string; the non-string entry was dropped"
            )

        requires = requires_in(fm)
        for read_key in _REQUIRES_READ[kind]:
            for name in requires.get(read_key, []):
                if not _requirement_resolvable(paths, read_key, name):
                    report.errors.append(
                        f"{kind[:-1]} '{rel}' requires {read_key[:-1]} "
                        f"'{name}', which is not in any "
                        f"library/{read_key}/ — the requirement cannot "
                        "be satisfied"
                    )


# Literal placeholder tokens shipped in fleet.yaml.seed (three of them). Reaching
# validate() with one still in place means the template was copied but never
# filled in.
#
# This is an ERROR, never a warning. getting-started.md §4 tells the user that a
# run with "warnings only" is a success, so a warning here reads as "fine" — the
# user generates, spins the bot up, and claudfather tries to post to chat id
# REPLACE_ME. The failure then surfaces much later as a Telegram API error, far
# from its cause. Catching it pre-flight turns the most likely first-run mistake
# into an actionable message.
_PLACEHOLDER_TOKENS = {"replace_me", "change_me"}


def _is_placeholder(value: object) -> bool:
    return isinstance(value, str) and value.strip().lower() in _PLACEHOLDER_TOKENS


def _validate_placeholders(fleet: FleetConfig, report: ValidationReport) -> None:
    """Hard-fail on unreplaced template placeholders."""
    if _is_placeholder(fleet.telegram_group_chat_id):
        report.errors.append(
            f"fleet.telegram_group_chat_id is still the template placeholder "
            f"'{fleet.telegram_group_chat_id}' — set your Telegram group id "
            "(add @RawDataBot to the group; it is a negative number — "
            "-100... for a supergroup, plain negative for a basic group)"
        )
    if _is_placeholder(fleet.human_telegram_id):
        report.errors.append(
            f"fleet.human_telegram_id is still the template placeholder "
            f"'{fleet.human_telegram_id}' — set your Telegram user id "
            "(message @userinfobot to get it)"
        )

    for bot_name, bot in fleet.bots.items():
        if _is_placeholder(bot.telegram.handle):
            report.errors.append(
                f"bot '{bot_name}': telegram.handle is still the template placeholder "
                f"'{bot.telegram.handle}' — set the handle BotFather gave the bot, "
                f"WITHOUT the leading @ (e.g. my_bot): a bare @ cannot start a "
                f"YAML scalar, so 'handle: @my_bot' fails to parse"
            )
        if _is_placeholder(bot.telegram.chat_id):
            report.errors.append(
                f"bot '{bot_name}': telegram.chat_id is still the template placeholder "
                f"'{bot.telegram.chat_id}' — set the bot's Telegram chat id"
            )


def _warn_dead_flags(fleet_env: dict, paths: Paths, report: ValidationReport) -> None:
    """Warn on every ``.env`` flag no shipped door reads any more.

    A flag with no reader is a lie in the config surface: it looks like a
    control, it is written down as if it were one, and nothing on the host
    consults it. The estate already had two — the F18 closure deleted the
    shadow while ``PLANE_SHADOW_ENABLED`` kept sitting in a live engineering
    ``.env``, and the two cutover prefixes outlived their readers by a release.

    Three tiers, deliberately, because they carry different amounts of
    knowledge and the message should say which:

    1. A RETIRED name gets its own sentence — we know what it used to do and
       when it stopped, and telling someone that is what turns "delete this
       line" from an instruction into a decision they can check.
    2. A retired PREFIX covers a whole family without listing it.
    3. Anything else spelled ``<NS>_..._ENABLED`` in one of OUR namespaces —
       derived from :func:`switches.namespaces`, never listed — that no
       registered switch claims. This is the tier that keeps working: delete a
       door tomorrow, forget to touch this file, and its flag still warns.

    Bounded to claudlobby's own namespaces on purpose. A fleet's ``.env`` is
    also where its own tooling keeps ``MYTOOL_ENABLED``; warning about that
    would be wrong, and it would train operators to skim past the check, which
    costs more than the flag it caught.

    Warned, never refused: an old tier must still load, and a stale flag is
    inert by definition — the harm is the belief, not the value.
    """
    from . import switches as _sw

    known = _sw.env_names()
    namespaces = _sw.namespaces()
    for key in sorted(fleet_env):
        if key in known:
            continue
        if key in _sw.RETIRED:
            report.warn(
                "dead-flag",
                f"{paths.env_file}: {key} is a DEAD flag — {_sw.RETIRED[key]};"
                " remove the line",
                key=key,
            )
            continue
        prefix_hit = next(
            (why for pre, why in _sw.RETIRED_PREFIXES if key.startswith(pre)),
            None,
        )
        if prefix_hit:
            report.warn(
                "dead-flag",
                f"{paths.env_file}: {key} is {prefix_hit} — remove the line",
                key=key,
            )
            continue
        if key.endswith("_ENABLED") and key.split("_", 1)[0] in namespaces:
            report.warn(
                "dead-flag",
                f"{paths.env_file}: {key} is a DEAD flag — no shipped door"
                " reads it (every switch claudlobby ships is listed by"
                " `claudlobby host doctor --switches`); remove the line, or fix the"
                " spelling if you meant one of those",
                key=key,
            )


def _validate_mcp_packages(
    fleet: FleetConfig, paths: Paths, report: ValidationReport
) -> None:
    """Does every MCP fragment this fleet declares name a package that exists?

    Two signals, both WARNINGS and never errors — a fleet must not fail to
    compose because npm is slow, unreachable, or having an outage. See
    ``mcp_packages`` for why the cheap offline one is the better of the two.

    The network signal is opt-in (``CLAUDLOBBY_MCP_PROBE_ENABLED``) because a
    generate must stay offline by default. Every state it can end in is
    disclosed: a probe that could not answer says so rather than passing
    quietly, and so does a run that could not even determine whether it was
    armed. `source_state.py`'s rule — unreachable is not "resolves".
    """
    from . import env_tiers as _et
    from . import mcp_packages as _mp
    from .mcp_grammar import GrammarUnavailable, grammar

    # Is there anything to check at all? Asked BEFORE reaching for the grammar:
    # a fleet that declares no MCP server has nothing to check, and announcing
    # that a check of nothing did not run is noise, not disclosure.
    if not _mp.declared_servers(fleet, paths):
        return

    try:
        gram = grammar(paths)
    except GrammarUnavailable:
        # Disclosed, never silent: this module refuses to carry a second copy
        # of the grammar, so "cannot check" is the honest outcome and saying
        # nothing would read as "every package is fine". The exception's own
        # text is deliberately NOT interpolated — it carries an absolute path,
        # which makes the warning long and (measured) collides with the
        # substring assertions other validator tests make against a tmp root
        # whose name they chose.
        report.warn(
            "mcp-unchecked",
            "MCP package check did not run — the shared package grammar "
            "(claudlobby/_runtime_scripts/mcp-package-grammar.py) could not be loaded from this root, "
            "so whether the declared packages resolve is UNKNOWN"
        )
        return

    rows = _mp.fleet_declarations(fleet, paths, gram)
    if not rows:
        return

    mcp_kind = {
        _mp.UNPINNED: "mcp-unpinned",
        _mp.MISSING: "mcp-unresolved",
        _mp.UNCHECKED: "mcp-unchecked",
    }
    for finding in _mp.pinning_findings(rows):
        report.warn(mcp_kind.get(finding.kind, UNCATEGORIZED), finding.message())

    try:
        armed = _et.armed(_et.resolve(paths, fleet_name=fleet.name), _mp.PROBE_FLAG)
    except Exception:  # noqa: BLE001 — never forward private details of a failed read
        report.warn(
            "mcp-unchecked",
            f"could not read whether {_mp.PROBE_FLAG} is armed — runtime .env "
            "tier resolution failed. Check file access with claudlobby host env tiers. "
            "The registry check did NOT run; this is not a "
            "statement that the declared packages resolve"
        )
        return
    if not armed:
        return

    for finding in _mp.resolution_findings(rows):
        report.warn(mcp_kind.get(finding.kind, UNCATEGORIZED), finding.message())


def _note_sandbox_off(fleet: FleetConfig, report: ValidationReport) -> None:
    """One note for the team, naming the bots that declare a sandbox list while their sandbox is off (#1667).
    No warning: the lists are composed as declared, and a team may keep them while the sandbox is off."""
    bots = [name for name, bot in fleet.bots.items()
            if not bot.sandbox.enabled
            and (bot.sandbox.network_allowed_domains or bot.sandbox.filesystem_allow_write)]
    if not bots:
        return
    if len(bots) > 4:
        named = f"{', '.join(bots[:4])} and {len(bots) - 4} more"
    else:
        named = " and ".join(filter(None, (", ".join(bots[:-1]), bots[-1])))
    whose, need = ("its", "this bot needs") if len(bots) == 1 else ("their", "these bots need")
    report.notes.append(f"sandbox.enabled is off for {named}, so {whose} sandbox lists are not applied. "
                        f"Turn it on once the lists name everything {need}, or remove the lists.")


def validate(
    fleet: FleetConfig, paths: Paths, *, migration_reader: MigrationReader | None = None,
    published: dict[Path, dict] | None = None, check_env_lines: bool = False,
) -> ValidationReport:
    """Validate a fleet against the library (env vars, MCP refs, scopes); returns a ValidationReport."""
    report = ValidationReport()

    if not fleet.bots:
        report.errors.append("fleet.bots is empty — nothing to compose")

    from .path_audit import settings_without_text

    unread = [bot.env_refusal for bot in fleet.bots.values() if bot.env_refusal]
    unread += [f"bot '{one.bot_id}': {one.source} — {one.reason}: {one.shown}"
               for bot in fleet.bots.values() for one in settings_without_text(bot)]
    if unread:
        report.errors.extend(unread)
        report.ended_early = True
        return report  # every look below reads these as texts

    _validate_placeholders(fleet, report)

    if check_env_lines:
        levels = dict.fromkeys(t.path for t in paths.env_tiers() if t.exists)
        settings = {path: _env_settings(path, report, check_lines=True) for path in levels}
        fleet_env = {name: value for level in settings.values() for name, value in level.items()}
        _warn_dead_flags(settings.get(paths.env_file, {}), paths, report)
    else:
        fleet_env = _env_settings(paths.env_file, report, check_lines=False)
        _warn_dead_flags(fleet_env, paths, report)
    if migration_reader is None:
        migration_reader = claudron_compat.vault_migration_reader()
    _validate_bots(fleet, paths, fleet_env, report, migration_reader=migration_reader, check_env_lines=check_env_lines)
    _validate_teams(fleet, report)
    _validate_fleet(fleet, report)
    _validate_timers(fleet, report)
    _validate_job_enroll(fleet, paths, report)
    _validate_alert_pair(fleet, report)
    _validate_alert_target(fleet, report)
    _validate_alert_sender(fleet, report)
    _validate_fleet_pulse_cap(fleet, report)
    # Resolved once for both rungs that ask (#1680).
    # Gated on a leaf manager because neither rung can reach a doors-consuming
    # branch without one.
    _ign_doors = None
    if fleet.leaf_manager_bots():
        from .ignition import ignition_doors as _ignition_doors

        try:
            _ign_doors = _ignition_doors(fleet, paths)
        except Exception:  # noqa: BLE001 — each rung re-raises at its own place
            _ign_doors = None
    _validate_ignition(fleet, paths, report, doors=_ign_doors)
    _validate_mission(fleet, paths, report)
    _validate_workstreams(fleet, report)
    _validate_sweep(fleet, report)
    _validate_reserved_env(fleet, report)
    _validate_projects(fleet, paths, report)
    _validate_goal_binding(fleet, paths, report, doors=_ign_doors, published=published)
    _validate_cross_fleet_collisions(fleet, paths, report)
    _validate_library_frontmatter(paths, report)
    _validate_library_requires(paths, report)
    _validate_env_contracts(paths, report)
    if (unread := connectors.unread_folder(paths)) is not None:
        report.warn("connectors-unread", f"{unread} is not read: a fleet's own files for a service belong in "
                    "library/mcp/<name>.json and library/integrations/<name>.md")
    _validate_mcp_packages(fleet, paths, report)
    _validate_isolation(fleet, paths, report, published=published)
    _validate_mounts(fleet, paths, report)
    _note_sandbox_off(fleet, report)

    return report


def _validate_mounts(fleet: FleetConfig, paths: Paths, report: ValidationReport) -> None:
    """Name every mount that a render leaves out or that nobody can follow. Its bot starts without the folder, and nothing
    else says so."""
    from .composer import resolve_mount_sources
    from .standalone.installation import mount_destination

    shared = _Fold()
    for bot in fleet.bots.values():
        placed = resolve_mount_sources(bot, paths.bot_runtime(bot.bot_id), lambda _: None)
        for name, target in bot.mounts.items():
            if name not in placed or mount_destination(placed[name]) is None:
                shared.add("mount-left-out", f"there is no folder at mount '{name}' ({target}): it leads out of the home folder, "
                           "it can't be followed, or something else stands at the link's place", bot.bot_id)
    shared.emit(report)


def _validate_isolation(fleet: FleetConfig, paths: Paths, report: ValidationReport, *, published=None) -> None:
    """For every bot with shared-config isolation on (#1665 Layer 0b): say
    where its rules fall short, and name every composed file that tells it to
    read ``~/.env`` itself.

    The second is the failure the switch creates. Row E denies that read, so a
    skill or overlay that still says ``source ~/.env`` breaks on the day its
    fleet opts in, and nothing records a denied tool call. The variables are
    already in the session env, so the fix is to drop the line. A file shared
    by several bots is ONE cause and reads as one line."""
    from .composer import composed_text_sources
    from .isolation import env_reads, host_roster, layer0b

    armed = [b for b in fleet.bots.values() if b.isolation.shared_config]
    if not armed:
        return
    shared = _Fold()
    home = Path.home()
    roster = host_roster(fleet, paths, home=home, published=published)
    for bot in armed:
        for note in layer0b(bot, fleet, paths, home=home, roster=roster).notes:
            shared.add("isolation-gap", f"shared-config isolation: {note}", bot.bot_id)
        for source, text in composed_text_sources(bot, fleet, paths):
            for number, line in env_reads(text, home=home):
                shared.add(
                    "isolation-env-read",
                    f"{source}:{number} tells the bot to read ~/.env itself"
                    f" ({line[:80]}) — shared-config isolation denies that read;"
                    " the variables are already in the session env, so drop"
                    " the line",
                    bot.bot_id,
                )
    shared.emit(report)
