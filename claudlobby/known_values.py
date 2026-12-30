"""Known-good value sets and validation helpers for fleet.yaml fields.

Consolidates all known-value constants used by config.py (hard validation)
and validator.py (soft validation with suggestions). Single source of truth
for what values the compositor recognizes.
"""

from __future__ import annotations

import difflib
import re
from types import MappingProxyType

# Shell-identifier pattern — the SSOT for anything that becomes a shell variable
# name (bot.env keys, model-strategy tiers, briefing slot -> BRIEFING_SECTIONS_<SLOT>).
# Shared by config.py and composer.py so the rule can't drift between them.
SHELL_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")

# ── Models ───────────────────────────────────────────────────────
# What Claude Code's --model accepts, from code.claude.com/docs/en/model-config
# (read 2026-11-20), checked against `claude --help` (Claude Code 2.1.281),
# whose --model help names fable, opus, sonnet and claude-fable-5. A soft list:
# validator.py warns on a name outside it and passes the name through, since a
# newer Claude Code may know more. is_known_model() below adds the [1m] forms.
KNOWN_MODELS: frozenset[str] = frozenset(
    {
        # The page's model aliases. `default` returns to the account's default
        # model, `best` is opus, and `opusplan` plans on opus, then runs sonnet.
        "default",
        "best",
        "fable",
        "opus",
        "sonnet",
        "haiku",
        "opusplan",
        # Full model IDs. 5.6, from platform.claude.com/docs/en/models/overview
        # (read 2026-12-29). On the Anthropic API opus and sonnet resolve to these
        # models from Claude Code 2.1.354; its page names no 5.6 ID.
        "claude-opus-5-6",
        "claude-sonnet-5-6",
        # From platform.claude.com/docs/en/models/sonnet-5-5/overview (read
        # 2026-12-29).
        "claude-sonnet-5-5",
        # IDs that the Claude Code page names, ...
        "claude-opus-5-5",
        "claude-haiku-5-5",
        "claude-fable-5-2",
        # ... and the earlier models it still names.
        "claude-fable-5-1",
        "claude-fable-5",
        "claude-opus-5",
        "claude-sonnet-5",
        "claude-opus-4-8",
        "claude-opus-4-7",
        "claude-opus-4-6",
        "claude-sonnet-4-6",
        "claude-sonnet-4-5",
        "claude-sonnet-4-5-20250929",
        "claude-haiku-4-5",
        # Not on the page, and kept: the repo's own harness pins it.
        "claude-haiku-4-5-20251001",
        # Left out: claude-opus-4-1, which the page names only to say that a
        # session on it runs on the model `opus` resolves to, and provider or
        # gateway forms (us.anthropic.<id>, <id>@<date>, <gateway>/<id>).
    }
)

# A 1M context variant is a known name plus this suffix: one rule, in place of
# a doubled list. The page says to "append the `[1m]` suffix to a model alias or
# a full model name" (its examples: opus[1m], sonnet[1m], opusplan[1m] and
# claude-opus-4-6[1m]). `default` takes none: it is "not itself a model alias".
ONE_M_CONTEXT_SUFFIX = "[1m]"


def is_known_model(name: str) -> bool:
    """True for a KNOWN_MODELS name, or for one of them but `default` plus [1m]."""
    if name in KNOWN_MODELS:
        return True
    base = name.removesuffix(ONE_M_CONTEXT_SUFFIX)
    return base != name and base != "default" and base in KNOWN_MODELS


# ── Effort ───────────────────────────────────────────────────────
# What Claude Code's --effort accepts: low, medium, high, xhigh and max, in
# `claude --help` (Claude Code 2.1.281) and on code.claude.com/docs/en/
# model-config (read 2026-11-20). A hard enum: config._parse_enum refuses any
# other value. The composer passes the level as --effort, so the page's note
# that its effortLevel and modelSettings settings keys refuse max does not
# apply here. The page's `--effort ultracode`, which `claude --help` does not
# list, turns on the ultracode setting at xhigh; it stays out.
KNOWN_EFFORTS: frozenset[str] = frozenset({"low", "medium", "high", "xhigh", "max"})

# ── Agent CLI ────────────────────────────────────────────────────
# The agent CLI a bot runs under (fleet.yaml `agent_cli:`, and the same name in
# bot.conf, the bot keyframe and the session join key, #2145). `codex` is declared
# here so fleet.yaml, the plane and clauDNA share one spelling; composing or
# launching a codex bot is the execution-adapter companion's (#2149, F11).
KNOWN_AGENT_CLIS: frozenset[str] = frozenset({"claude", "codex"})

# ── Library model tiers (#3312) ──────────────────────────────────
# A library skill says how heavy a step is, never which vendor model runs it:
# `model_tier:` light | strong and `context:` inline | fork in its SKILL.md
# frontmatter. composer.skill_text_for_bot translates both per bot `agent_cli`
# into the bot's installed copy. This table is the ONE place a tier names a
# model, so a model rename never touches library/; why it is shaped this way
# (what each agent CLI can read) is in issue #3312.
LIBRARY_MODEL_TIERS: tuple[str, ...] = ("light", "strong")
LIBRARY_SKILL_CONTEXTS: tuple[str, ...] = ("inline", "fork")
MODEL_TIER_TRANSLATIONS = MappingProxyType(
    {
        # Claude Code skill frontmatter: `model`, plus `context: fork` and
        # `background: false` for a fork (code.claude.com/docs/en/skills, read
        # 2026-12-11). `strong` writes no `model`: the bot's own model runs it.
        # `families` ranks models cheapest first, for the ceiling: a tier never
        # moves a bot to a costlier family than its own `model`.
        "claude": MappingProxyType(
            {
                "active": True,
                "models": MappingProxyType({"light": "sonnet", "strong": None}),
                "families": ("haiku", "sonnet", "opus", "fable"),
            }
        ),
        # Declared, inactive: core composes no Codex bot yet (#2149), so nothing
        # reads this row. A Codex SKILL.md has no model or context field; per #3312
        # the tier will reach Codex as a `.codex/agents/<skill>.toml` `model`, or as
        # a separate `codex exec -m <id>` run for a step that must be pinned. The
        # id is from learn.chatgpt.com/docs/models (read 2026-12-11; Codex ids
        # change often, so check it when the adapter lands).
        "codex": MappingProxyType(
            {
                "active": False,
                "models": MappingProxyType({"light": "gpt-6.2-sol", "strong": None}),
                "families": (),
            }
        ),
    }
)

# ── Hook events ──────────────────────────────────────────────────
# The full authoritative Claude Code hook-event set. Unknown event = silently
# ignored hook, so this must stay COMPLETE — a missing name false-warns a valid
# hook (the clauDNA/Claudron vault integration rides SessionStart/SessionEnd/
# PreCompact). Refresh from the canonical reference when it grows:
# https://code.claude.com/docs/en/hooks.md
KNOWN_HOOK_EVENTS: frozenset[str] = frozenset(
    {
        "SessionStart",
        "Setup",
        "UserPromptSubmit",
        "UserPromptExpansion",
        "PreToolUse",
        "PermissionRequest",
        "PermissionDenied",
        "PostToolUse",
        "PostToolUseFailure",
        "PostToolBatch",
        "Notification",
        "MessageDisplay",
        "SubagentStart",
        "SubagentStop",
        "TaskCreated",
        "TaskCompleted",
        "Stop",
        "StopFailure",
        "TeammateIdle",
        "InstructionsLoaded",
        "ConfigChange",
        "CwdChanged",
        "FileChanged",
        "WorktreeCreate",
        "WorktreeRemove",
        "PreCompact",
        "PostCompact",
        "Elicitation",
        "ElicitationResult",
        "SessionEnd",
    }
)

# ── Tool types ───────────────────────────────────────────────────
# library/tools/<name>/tool.yaml `type:` values the compositor can render.
# `script`: render the tool's Jinja template into bot_dir/tools/ and chmod +x.
KNOWN_TOOL_TYPES: frozenset[str] = frozenset({"script"})

# ── Permission modes ─────────────────────────────────────────────
# Valid values for BotConfig.permission_mode.
VALID_PERMISSION_MODES: frozenset[str] = frozenset(
    {"default", "acceptEdits", "bypassPermissions", "plan", "dontAsk", "auto"}
)

# ── Skill overrides (settings.local.json) ────────────────────────
# Claude Code's skillOverrides states; a skill absent from the map reads as
# "on". BotConfig.skill_overrides starts from the default below (#1388): "off"
# removes /auto-mode-setup and the end-of-turn offer to run it, which an
# unattended bot never answers.
SKILL_OVERRIDE_STATES: frozenset[str] = frozenset(
    {"on", "name-only", "user-invocable-only", "off"}
)
DEFAULT_SKILL_OVERRIDES = MappingProxyType({"auto-mode-setup": "off"})

# ── Autocompact window (settings.local.json) ─────────────────────
# Claude Code's autoCompactWindow takes a whole number of tokens from 100000
# to 1000000 (per model also "auto") and drops any other value without a word.
# Its end-of-turn autocompact offer appears only on a model with a native 1M
# window: these, the `native_1m` models in Claude Code 2.1.316's registry, plus
# the 5.6 models, Fable 5.2 and Mythos 5.2, which Anthropic's model pages give a 1M
# window.
# 2.1.358's registry can no longer be read from the program.
# With auto_compact_window: auto, a bot's settings name each of them "auto" in
# modelSettings (#1388), and a model Claude Code adds later can show the offer
# until it is added here. A number, the default included, blocks it on every model.
AUTO_COMPACT_WINDOW_MIN = 100_000
AUTO_COMPACT_WINDOW_MAX = 1_000_000
NATIVE_1M_MODELS: tuple[str, ...] = (
    "claude-haiku-5-5",
    "claude-sonnet-5",
    "claude-sonnet-5-5",
    "claude-sonnet-5-6",
    "claude-opus-4-7",
    "claude-opus-4-8",
    "claude-opus-5",
    "claude-opus-5-5",
    "claude-opus-5-6",
    "claude-fable-5",
    "claude-fable-5-1",
    "claude-fable-5-2",
    "claude-mythos-5",
    "claude-mythos-5-1",
    "claude-mythos-5-2",
)

# ── Headless env vars (bot.conf) ─────────────────────────────────
# Two sets, split by effect on Claude Code's --remote-control: HEADLESS_TRIM
# vars are safe to emit, RC_KILLING vars must never be. Empirically verified
# on Claude Code 2.1.198 (2026-07-09, Pi fleet): each HEADLESS_TRIM var alone
# AND all together leave remote-control active, while either RC_KILLING var
# suppresses it — RC is feature-flag-gated and flag evaluation rides the
# telemetry channel, so disabling telemetry silently drops every channel reply
# while inbound still arrives (the July 2026 fleet-wide Telegram outage, #533).
#
# Emitted by the composer when disable_nonessential_traffic is true. Both
# survey spellings are set — the documented name drifts across binary versions.
HEADLESS_TRIM_VARS: tuple[str, ...] = (
    "DISABLE_AUTOUPDATER",
    "DISABLE_ERROR_REPORTING",
    "DISABLE_BUG_COMMAND",
    "DISABLE_FEEDBACK_SURVEY",
    "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY",
)

# Never composed; the validator errors when a bot that needs remote-control
# carries one in its env (#533 guard).
RC_KILLING_ENV_VARS: tuple[str, ...] = (
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    "DISABLE_TELEMETRY",
)

# ── Projects tier (projects.yaml) ────────────────────────────────
# Validation tiers — alternatives, not levels; each is a complete condition.
# Semantics live in documentation/projects-yaml-schema.md. Tuple: error
# messages join them in this stable order, which is not a ranking.
VALID_TIERS: tuple[str, ...] = ("auto", "review", "preview", "human")

# ── .env tiers (#1214 / #1226) ───────────────────────────────────
# The four tiers start-bot.sh sources, in CASCADE ORDER, least specific first.
# Later wins, so the most specific tier that ASSIGNS a key decides its value —
# including assigning it empty, which blanks an upstream secret rather than
# falling through to it.
#
# This tuple is a NAME registry for validating a declaration. It is not the
# resolver and must never become one: the order and the paths live in
# `env_tier_rows` (lib-common.sh), which the runtime itself sources.
# `test_env_cascade.py::test_the_tier_registry_matches_the_resolver` pins these
# names against what that function actually emits, so the two cannot fork.
ENV_TIERS: tuple[str, ...] = ("host", "root", "fleet", "bot")

# The repo-root tier is real — start-bot.sh sources it — but it is shared by
# every fleet on the host and is being wound down in favour of the fleet tier.
# Declarable so the register can report a value found there; warned on so a new
# contract does not scaffold into it.
DEPRECATED_ENV_TIERS: frozenset[str] = frozenset({"root"})

# ── Credential sources (#1214 Phase 1) ───────────────────────────
# The CLOSED, framework-owned registry of values an ``_env_contract`` entry's
# ``source`` may take. A contract declares WHO needs a var and at WHICH tier;
# ``source`` is the third fact — where the value comes from — so the system can
# supply it at boot instead of a human pasting it into a ``.env``.
#
# Entries are WHOLE identifiers, not a kind plus a free parameter, and that is a
# security property rather than a style choice (fork F5). The resolver dispatches
# on the entire string via a fixed ``case`` arm per entry, so a contract value
# selects a framework-authored command and can never contribute text to one.
# Admitting ``cli:<anything>`` would put contract text in command position and
# turn every fragment — including a fleet-overlay fragment — into an injection
# surface at boot. Widening the registry therefore means adding an arm here and
# in the resolver, deliberately, and never accepting a caller-supplied command.
#
# ``source`` is OPTIONAL. Its absence means "a human supplies this value", which
# is how 49 of the 50 declarations behave today. ``literal`` is the EXPLICIT spelling
# of that same opt-out, for a fleet or bot that wants to state on the line that
# this scope declines automatic resolution (fork F6's per-tier opt-out).
KNOWN_CREDENTIAL_SOURCES: frozenset[str] = frozenset(
    {
        # No resolution — a human supplies the value. Same effect as omitting
        # `source`; spelled out when a tier wants to decline resolution visibly.
        "literal",
        # `gh auth token` — the host default GitHub identity.
        "cli:gh-token",
        # RESERVED, and deliberately unresolvable: no resolver arm reads this.
        # Fleet-scope GitHub App minting SHIPPED as the use-time helper
        # (claudlobby/_runtime_scripts/git-credential-github-app + claudlobby/_runtime_scripts/mint-github-token.sh, App-auth
        # P1 #1271) rather than as this boot-time resolver — a resolver would
        # put ~1h tokens at rest in the launch env, the exact hazard #1214 F5
        # names. The arm stays reserved for #252's per-bot sidecar, where a
        # per-bot vending process changes the shape. Registered so the schema
        # is proven against the harder class and adding that arm later is one
        # change rather than a migration of every contract entry.
        "mint:github-app",
    }
)

# The v1 project schema — config.py splits unknown keys into .raw with
# this set; validator.py uses the same set for did-you-mean suggestions.
PROJECT_KEYS: frozenset[str] = frozenset(
    {"title", "repos", "mission_file", "validation"}
)

# ── clauDNA skill renames ────────────────────────────────────────
# Canonical dead -> live map for clauDNA's verb-mode consolidation, which
# collapsed standalone skills into engine verbs (/claudna:security-audit ->
# /claudna:audit security) with no aliases. Single source of truth: the
# --auto-eligible subset below and both dead-name CI guards
# (tests/test_no_dead_claudna_refs.py, tests/test_no_dead_session_command.py)
# derive from this map, so one clauDNA consolidation updates one list.
#
# Every key is a name that actually shipped and was renamed away, verified
# against the installed plugin's "Replaces" lists. Hyphen-typos of live verbs
# that never existed as skills (e.g. /claudna:session-checkpoint — `checkpoint`
# is a net-new verb, not a rename) are pattern policy the guards cover with
# family globs, never entries here. NB the live token is not the dead name
# minus prefix (security-audit -> `security`, docs-review -> `docs`,
# frontend-performance-audit -> `frontend-perf`).
CLAUDNA_SKILL_RENAMES: dict[str, str] = {
    # audit engine lenses
    "/claudna:security-audit": "/claudna:audit security",
    "/claudna:tech-debt": "/claudna:audit tech-debt",
    "/claudna:docs-review": "/claudna:audit docs",
    "/claudna:design-review": "/claudna:audit design",
    "/claudna:data-model-audit": "/claudna:audit data-model",
    "/claudna:access-path-audit": "/claudna:audit access-path",
    "/claudna:frontend-performance-audit": "/claudna:audit frontend-perf",
    "/claudna:repo-health": "/claudna:audit repo-health",
    # session engine verbs
    "/claudna:session-handoff": "/claudna:session handoff",
    "/claudna:session-resume": "/claudna:session resume",
    "/claudna:name-session": "/claudna:session name",
    # whole-skill successors
    "/claudna:review-pr": "/claudna:review-work",
    "/claudna:review-changes": "/claudna:review-work",
    "/claudna:skill-health": "/claudna:using-claudna",
    "/claudna:product-brainstorm": "/claudna:product-vision",
    "/claudna:implement-plan": "/claudna:build",
    # qa engine modes
    "/claudna:visual-crawl": "/claudna:qa crawl",
}

# Live clauDNA skills that library/ content is permitted to reference by name
# (#1253). Maintained beside the rename map above, because a clauDNA
# consolidation is the one event that changes both: a name leaves this set at
# the same moment it gains a CLAUDNA_SKILL_RENAMES entry.
#
# Deliberately a DECLARATION, not a scan of the installed plugin. Reading the
# plugin tree to learn what it ships is consuming a sibling by assertion —
# correct today, silently wrong the next time clauDNA moves, and unavailable in
# CI where no plugin is installed. Every entry below is backed by a real
# reference in library/; adding a new reference means adding a line here once.
#
# NOT validated against a local clauDNA checkout, and that is deliberate. The
# obvious-looking improvement -- reuse test_rename_map_gate's resolver and
# assert each name exists as a skills/<name>/ dir -- was measured and rejected:
# both checkouts on this host lack skills/audit/ and skills/capture/, which are
# unambiguously live, because one is 130 commits behind and the other's origin
# is stale. Eight of the fourteen below would have failed against a stale
# oracle. That gate resolves only narrow paths and SKIPS otherwise for exactly
# this reason; its CI leg clones fresh, which is the only trustworthy oracle.
CLAUDNA_LIVE_SKILLS: frozenset[str] = frozenset(
    {
        "/claudna:audit",
        "/claudna:build",
        "/claudna:capture",
        "/claudna:claudron",
        "/claudna:development-retro",
        "/claudna:forge",
        "/claudna:index",
        "/claudna:ironclad",
        "/claudna:modal",
        "/claudna:neon",
        "/claudna:product-enhance",
        "/claudna:product-vision",
        "/claudna:publish",
        "/claudna:railway",
        "/claudna:recall",
        "/claudna:vercel",
    }
)

# ── Autonomous runner ────────────────────────────────────────────
# The --auto-eligible subset of the renamed skills; the live values are what
# validator.py exact-matches. Selected from the canonical
# map by key so the two can never disagree — a dropped or misspelled key here
# fails loudly at import.
_AUTO_ELIGIBLE_RENAMES: dict[str, str] = {
    k: CLAUDNA_SKILL_RENAMES[k]
    for k in (
        "/claudna:security-audit",
        "/claudna:tech-debt",
        "/claudna:docs-review",
        "/claudna:access-path-audit",
        "/claudna:frontend-performance-audit",
        "/claudna:session-handoff",
        "/claudna:implement-plan",
        "/claudna:visual-crawl",
    )
}

# --auto-capable clauDNA skills that were NOT consolidated (still invoked by
# their own name). Kept separate from the rename map so their live names never
# read as a dead-form value.
_AUTO_ELIGIBLE_STANDALONE: frozenset[str] = frozenset(
    {
        "/claudna:product-enhance",
        "/claudna:product-vision",
    }
)

# clauDNA skills known to support --auto (validator.py checks
# autonomous_runner.skill against this). Derived from the rename map's live
# values + the un-consolidated standalones, so the consolidated space-forms
# validate and the dead hyphen-names cannot.
AUTO_ELIGIBLE_SKILLS: frozenset[str] = (
    frozenset(_AUTO_ELIGIBLE_RENAMES.values()) | _AUTO_ELIGIBLE_STANDALONE
)

OUTCOME_KEYS: frozenset[str] = frozenset(
    {"completed", "bypassed", "needs_input", "blocked", "partial"}
)
OUTCOME_ACTIONS: frozenset[str] = frozenset({"report", "report_and_pause", "silent"})
BYPASS_ACTIONS: frozenset[str] = frozenset(
    {"comment_and_label", "comment_only", "exit_silent"}
)

# ── Rolling code-audit sweep (fleet.sweep.audit_types) ───────────
# The audit types the code-audit-sweep skill runs, in the order of its table
# (library/skills/code-audit-sweep/SKILL.md). For any other name the skill runs
# no audit and emits audit_failed; validator.py warns on such an entry in
# fleet.sweep.audit_types. tests/test_code_audit_sweep.py pins this tuple to the
# table, so the two cannot drift apart unnoticed.
CODE_AUDIT_SWEEP_TYPES: tuple[str, ...] = (
    "tech-debt",
    "security",
    "docs",
    "product-enhance",
)

# Audit lenses the skill says run only by hand, because an --auto run of them
# reports `blocked`. They are not in the table, so a rotation entry for one audits
# nothing; the warning says that instead of suggesting a spelling.
CODE_AUDIT_BY_HAND_TYPES: frozenset[str] = frozenset({"data-model"})

# Names the skill's table listed until #2991: it renamed two rows (security-audit is
# now security, docs-review is docs) and dropped a third, because that lens runs only
# by hand (data-model-audit is now data-model). A manifest written against the old
# table can still hold one, and a similarity match misses two of the three:
# docs-review scores 0.53 against docs, under closest_match's 0.6 cutoff, and
# data-model-audit is close to none of the types the skill runs. validator.py reads
# this map before it suggests a closest type, as it reads CLAUDNA_SKILL_RENAMES for a
# renamed skill (#2543). tests/test_code_audit_sweep.py pins each replacement to a
# type in CODE_AUDIT_SWEEP_TYPES or CODE_AUDIT_BY_HAND_TYPES.
CODE_AUDIT_RENAMED_TYPES: dict[str, str] = {
    "security-audit": "security",
    "docs-review": "docs",
    "data-model-audit": "data-model",
}

# ── Expertise → core tools ──────────────────────────────────────
# Which tools each expertise area typically requires.
EXPERTISE_CORE_TOOLS: dict[str, set[str]] = {
    "software-engineering": {"Write", "Edit"},
    "frontend-design": {"Write", "Edit"},
    "data-engineering": {"Write", "Edit"},
    "pipeline-engineering": {"Write", "Edit"},
    "orchestration": {"Agent", "Bash"},
}


# ── Helpers ──────────────────────────────────────────────────────


def closest_match(
    value: str,
    known: set[str] | frozenset[str],
    n: int = 1,
    cutoff: float = 0.6,
) -> str | None:
    """Return the closest known value, or None if nothing is close enough.

    Case-insensitive comparison: lowercases both the input and the known
    set for matching, then returns the original-cased known value.
    """
    lower_to_original = {k.lower(): k for k in known}
    matches = difflib.get_close_matches(
        value.lower(), sorted(lower_to_original.keys()), n=n, cutoff=cutoff
    )
    return lower_to_original[matches[0]] if matches else None


def hint(value: str, known: set[str] | frozenset[str] | tuple[str, ...]) -> str:
    """The " — did you mean 'x'?" suffix, or "" when nothing is close.

    One home for the suggestion voice (the closest_match + f-string pair
    is copy-pasted ~10x across validator.py/config.py; new call sites use
    this, old ones migrate opportunistically).
    """
    suggestion = closest_match(value, set(known))
    return f" — did you mean '{suggestion}'?" if suggestion else ""
