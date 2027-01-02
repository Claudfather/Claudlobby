"""Template-driven composition.

Reads `templates/claude.md.j2`, loads library files via the frontmatter-aware
loader, renders the bot's instructions. Library files are pure content — the
template owns all top-level structure.
"""

from __future__ import annotations
import copy
import datetime
import functools
import hashlib
import json
import logging
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

_log = logging.getLogger(__name__)

import jinja2
import yaml
from jinja2.sandbox import SandboxedEnvironment

from . import agent_cli, connectors, defaults, dotenv, github_login, mcp_direct, tool_resolve
from . import switches as _switches
from .boot import BootPolicy, bot_conf_lines, resolve_boot_policy
from .bot_left import left_rules
from .context import native_environment
from .git_projects import commit_identity, commit_title
from .standalone.installation import _SWAP_WAIT_S
from .standalone.resources import selected_cli
from .config import (
    GITHUB_APP_ENV_VARS,
    _has_telegram_channel,
    telegram_channel_rel,
    telegram_handle,
    DEFAULT_SESSION_RESUME_COMMAND,
    BotConfig,
    ConnectorEntry,
    FleetConfig,
    declared_project_source,
    derived_project_sources,
    load_fleet,
    composed_host_jobs,
    load_host_boot,
    load_host_jobs,
    load_host_unit_prefix,
    host_unit_name,
    HOST_OVERRIDE_ENV,
    host_override_path,
)
from .known_values import (
    ENV_TIERS,
    HEADLESS_TRIM_VARS,
    LIBRARY_MODEL_TIERS,
    LIBRARY_SKILL_CONTEXTS,
    MODEL_TIER_TRANSLATIONS,
    NATIVE_1M_MODELS,
    SHELL_IDENT_RE,
)
from .loader import (
    ExpertisePermissions,
    LibraryItem,
    _demote_headings,
    _split_frontmatter,
    iter_guardrail_permissions,
    iter_library_requires,
    iter_skill_grants,
    load_library_item,
    load_library_items_overlay,
    load_voice,
    parse_expertise_file,
)
from .mcp_resolve import (
    ExpandedMcp,
    canonical_var_name,
    expand_mcp_entries,
    iter_operator_contract_vars,
    referenced_vars,
    resolve_placeholders,
)
from .paths import Paths, _iter_fleet_dirs
from .reference_hints import APPLY_SETTINGS
from .supervision import build_supervision_spec, render_launchd_plist, render_systemd_unit
from .runtime_admission import (
    RESIDENT_UNIT_PHASES, unit_systemd_command, unit_systemd_environment, wrap_unit_argv,
)
from .shown_text import has_hidden


# ----------------------------------------------------------------------
# Templating
# ----------------------------------------------------------------------


def _expand(text: str, ctx: dict[str, str]) -> str:
    """Replace {{KEY}} placeholders. Used for non-Jinja substitution within
    library bodies (e.g., `{{BOT_NAME}}` inside a protocol). Missing keys
    are left as-is."""
    out = text
    for k, v in ctx.items():
        out = out.replace("{{" + k + "}}", v)
    return out


def _bot_template_context(
    bot: BotConfig, fleet: FleetConfig, paths: Paths
) -> dict[str, str]:
    bot_dir = paths.bot_runtime(bot.bot_id)
    return {
        "BOT_ID": bot.bot_id,
        "BOT_ID_UPPER": bot.bot_id.upper(),
        "BOT_NAME": bot.name,
        "BOT_NAME_UPPER": bot.name.upper(),
        "BOT_ROLE": bot.role or "",
        "FLEET_NAME": fleet.name,
        "SERVICE_PREFIX": fleet.service_prefix,
        **native_environment(paths),
        "BOT_DIR": str(bot_dir),
        "TELEGRAM_GROUP_CHAT_ID": (
            bot.telegram.chat_id or fleet.telegram_group_chat_id or ""
        ),
        "SHARED_DOCS_PATH": str(paths.shared_docs) if paths.shared_docs else "",
    }


def _expand_item(item: LibraryItem, ctx: dict[str, str]) -> LibraryItem:
    return LibraryItem(
        title=_expand(item.title, ctx),
        description=_expand(item.description, ctx) if item.description else None,
        body=_expand(item.body, ctx),
        source_path=item.source_path,
    )


# ----------------------------------------------------------------------
# Expertise composition (special — provides H1 label + base body)
# ----------------------------------------------------------------------


def _compose_expertise(
    bot: BotConfig, paths: Paths, ctx: dict[str, str]
) -> tuple[str | None, str]:
    """Return (title_label, expertise_body).

    First expertise file's H1 (if present) provides the title_label. Subsequent
    expertise files' H1s are stripped; their bodies are concatenated.

    Overlay-aware: looks in `local/<fleet>/library/expertise/` first, then
    in the public `library/expertise/`.
    """
    if not bot.expertise:
        raise ValueError(f"bot '{bot.bot_id}': expertise list is empty")

    first_label: str | None = None
    body_chunks: list[str] = []
    for i, area in enumerate(bot.expertise):
        path = paths.find_library_file("expertise", area, ".md")
        if path is None:
            if not agent_cli.for_bot(bot).claude_compat:
                raise ValueError(f"bot {bot.bot_id!r}: missing expertise {area!r}")
            continue
        item = parse_expertise_file(path)
        if item is None:
            continue
        if i == 0:
            first_label = item.title_label
        body_chunks.append(item.body)
    expertise_body = "\n\n".join(b for b in body_chunks if b).rstrip()
    return first_label, _expand(expertise_body, ctx)


# ----------------------------------------------------------------------
# Jinja2 environment
# ----------------------------------------------------------------------


_BLOCK = re.compile(r" {0,3}<(?:[?!]|(?:script|pre|style|textarea)(?:[\s>]|$))", re.IGNORECASE)
_FENCE = re.compile(r"( {0,3})(`{3,}|~{3,})(.*)")
_TAG = re.compile(r" {0,3}</?[A-Za-z]")
_ONE_LINE = re.compile(r"""[ ]{0,3}(?:\#{1,6}(?:\s|$)
    |\[(?:[^\[\]\\]|\\.)+\]:\s*(?:<[^<>]*>|[^\s<]\S*)(?:\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?\s*$)""", re.VERBOSE)


def _keeps_to_its_part(text: str) -> bool:
    """Whether this text, as it was written, is one part of the file and no more."""
    lines, opened, fenced, tagged = re.split(r"\r\n?|\n", text), None, False, False
    for line in lines:
        if opened is None and _BLOCK.match(line):
            return False
        tagged = tagged or opened is None and _TAG.match(line) is not None
        if fence := _FENCE.match(line):
            margin, marks, rest = fence.groups()
            if opened is None:
                opened = marks if marks[0] == "~" or "`" not in rest else None
            elif marks.startswith(opened) and not rest.strip(" \t"):
                opened = None
            fenced = True
            if margin and len(lines) > 1:  # it may belong to a list
                return False
    return opened is None and not (fenced and tagged) and not (len(lines) == 1 and _ONE_LINE.match(text))


def _own_words(text: str) -> str:
    """A mission or a job as its owner wrote it, as plain words in a bot's instructions, always kept to its own part.

    One with signs of markup stands in a code block. Any other stays as it is, so no other team's file changes."""
    if "@" not in text and "<!--" not in text and _keeps_to_its_part(text):
        return text
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", text)), default=0))
    return f"{fence}\n{text}\n{fence}"


def _build_jinja_env(paths: Paths) -> jinja2.Environment:
    """Jinja env with overlay-aware template loader.

    A fleet can override the master template by placing
    `local/<fleet>/templates/claude.md.j2`.
    """
    search = []
    if paths.overlay_templates.is_dir():
        search.append(str(paths.overlay_templates))
    search.append(str(paths.base_templates))
    env = SandboxedEnvironment(
        loader=jinja2.FileSystemLoader(search),
        autoescape=False,
        trim_blocks=False,
        lstrip_blocks=False,
        keep_trailing_newline=True,
    )
    env.filters["quote_backtick"] = lambda s: f"`{s}`"
    env.filters["own_words"] = _own_words
    return env


# ----------------------------------------------------------------------
# .mcp.json merge
# ----------------------------------------------------------------------


def _mcp_identities_by_fragment(entries: list[ConnectorEntry]) -> dict[str, list[ExpandedMcp]]:
    """Keep empty declarations distinct from absent ones while grouping identities."""
    identities: dict[str, list[ExpandedMcp]] = {entry.name: [] for entry in entries}
    for identity in expand_mcp_entries(entries):
        identities[identity.name].append(identity)
    return identities


def _load_bot_fragments(bot: BotConfig, paths: Paths) -> dict[str, dict]:
    """Every present MCP fragment for a bot, keyed by its file — the ``{file: frag}``
    dict the L1 source guard classifies. The one assembly point shared by
    compose_bot, the validator, and freshbox."""
    return {
        f"library/{'connectors' if server.shipped else 'mcp'}/{server.file}": server.document
        for _entry, server in connectors.wired(paths, bot.connectors)
    }


#: The fields of a server entry that may hold ``${VAR}`` placeholders.
_MCP_VALUE_FIELDS = ("env", "url", "args", "headers")


def compose_mcp_json(bot: BotConfig, paths: Paths) -> dict:
    """Compose one bot's .mcp.json from its merged MCP fragments; returns the config dict.

    A server that runs on the computer (one with a ``command``) starts through
    the connector launcher (#3399, 1d), by its absolute path in the install, so
    starting one needs no variable from the session. The launcher's header says
    what the arguments written here carry and what it does with them. A server
    reached by address (``url``) is written as it is.
    """
    return {"mcpServers": {key: item.definition for key, item in resolve_mcp_servers(bot, paths).items()}}


@dataclass(frozen=True)
class ResolvedServer:
    """One launcher definition and its matching source metadata. No credential values."""

    definition: dict
    source: connectors.Server
    public_arguments: frozenset[str]
    wrapper_variables: frozenset[str]


def resolve_mcp_servers(bot: BotConfig, paths: Paths) -> dict[str, ResolvedServer]:
    """Keep instance identities and launcher arguments identical for both providers."""
    from .mcp_grammar import grammar

    launcher = str(paths.package.runtime_native / mcp_direct.LAUNCHER_FILENAME)
    merged = {}
    wired = connectors.wired(paths, bot.connectors)
    identities = _mcp_identities_by_fragment([entry for entry, _server in wired])
    for entry, server in wired:
        instances = identities.pop(entry.name, None)
        if instances is None:
            continue
        as_of = mcp_direct.fragment_as_of(server, paths)
        # The commands that resolve a package, so only they carry a date.
        dated_runtimes = grammar(paths).WARM_RUNTIMES if as_of else {}
        wrapper = mcp_direct.fragment_wrapper(server, paths)
        # Operator-supplied variables, by canonical name: composer-provided ones
        # (the install's own paths) are not the operator's to fill in.
        required = {
            var.canonical_name: var.required
            for var in iter_operator_contract_vars(server.keys, entry, shipped=server.shipped)
        }
        if server.wire is None:
            continue

        # Generate one server entry per instance
        for identity in instances:
            output_name = identity.output_name

            instance_config = copy.deepcopy(server.wire)

            # Resolve ${VAR} placeholders (instance-scoped vars get prefixed)
            for field in _MCP_VALUE_FIELDS:
                if field in instance_config:
                    instance_config[field] = resolve_placeholders(
                        instance_config[field], server.keys, entry, identity.instance
                    )

            command = instance_config.get("command")
            if command:
                needs = sorted(
                    referenced_vars([instance_config.get(f) for f in _MCP_VALUE_FIELDS])
                    & required.keys()
                )
                launch = [output_name]
                if needs:
                    launch += ["--needs", ",".join(needs)]
                if must := [name for name in needs if required[name]]:
                    launch += ["--required", ",".join(must)]
                # A dated server never runs a global binary (whatever version
                # someone installed), so only an undated one names it.
                if server.global_binary and command == "npx" and not as_of:
                    launch += ["--binary", server.global_binary]
                # The day the pin was last checked (#3399, 1e): the launcher
                # runs the copy installed as of that day.
                if command in dated_runtimes:
                    launch += ["--as-of", as_of]
                # A script the launcher starts in place of the server, with the
                # server's resolved command as its arguments (github-app).
                if wrapper:
                    launch += ["--wrapper", wrapper]
                instance_config["command"] = launcher
                instance_config["args"] = [*launch, "--", command, *instance_config.get("args", [])]

            contract = server.keys
            public_args = frozenset(
                canonical_var_name(key, contract, entry, identity.instance)
                for key, meta in contract.items()
                if isinstance(meta, dict) and meta.get("secret") is False
                and meta.get("provided_by") != "composer"
            )
            # An installed wrapper can read its own declared inputs without
            # mentioning them in the wrapped server's argv or environment.
            wrapper_vars = frozenset(
                var.canonical_name for var in iter_operator_contract_vars(contract, entry, shipped=server.shipped)
                if var.instance in (None, identity.instance)
            ) if wrapper else frozenset()
            merged[output_name] = ResolvedServer(instance_config, server, public_args, wrapper_vars)

    return merged


def _granting_server(paths: Paths, name: str) -> connectors.Server | None:
    """The server *name*, for the tools it grants, or ``None`` when there is none.

    Malformed JSON (logged) also reads as ``None``: a guide whose server the bot
    doesn't run still composes. :func:`compose_mcp_json` refuses that fragment.

    A declared ``read_only_tools`` subset must sit inside the declared
    ``tools`` universe: an entry outside it is a typo or an upstream tool
    rename, and would silently grant a tool that does not exist — so every
    grant gets the invariant checked here, and compose fails loudly.
    """
    server = connectors.find_server(paths, name)
    if server is None:
        return None
    try:
        unknown = sorted(set(server.read_only or []) - set(server.tools))
    except ValueError as exc:
        if not isinstance(exc.__cause__, json.JSONDecodeError):
            raise
        _log.warning("skipping MCP permissions for %s: malformed JSON: %s", server.path, exc.__cause__)
        return None
    if unknown:
        raise ValueError(
            f"mcp fragment {name!r}: read_only_tools entries {unknown} are not in "
            "the contract's tools list — declare the full tool universe in tools "
            "and keep read_only_tools a subset of it."
        )
    return server


def _resolve_mcp_permissions(bot: BotConfig, paths: Paths) -> list[str]:
    """Resolve MCP permission patterns from fragment _permissions_contract fields.

    For each server the bot has, reads the fragment contract and generates
    permission patterns per instance:

    - ``read_only_tools`` declared — one exact ``mcp__<server>__<tool>`` entry
      per read-only tool. The server-level wildcard is never emitted for these
      servers: it would auto-approve the contract's remaining (write) tools,
      which must keep prompting (#661).
    - otherwise, non-empty ``tools`` — a single ``mcp__<server>__*`` wildcard.
      This keeps settings.local.json compact and prevents staleness when the
      server adds new tools.
    """
    entries = [entry for entry, _server in connectors.wired(paths, bot.connectors)]
    identities = _mcp_identities_by_fragment(entries)
    patterns: list[str] = []
    for entry in entries:
        instances = identities.pop(entry.name, None)
        if instances is None:
            continue
        server = _granting_server(paths, entry.name)
        if server is None:
            continue
        for identity in instances:
            output_name = identity.output_name
            if server.read_only is not None:
                patterns.extend(f"mcp__{output_name}__{tool}" for tool in server.read_only)
            elif server.tools:
                patterns.append(f"mcp__{output_name}__*")
    return patterns


def _assert_read_only_grants(name: str, tool_grants: list[str], paths: Paths) -> None:
    """Fail compose unless an integration's grants mirror its read-only set exactly.

    A fragment contract that declares ``read_only_tools`` splits its tool
    universe into reads (auto-grantable) and writes (must keep prompting).
    The paired integration's ``tool_grants`` is the composed grant surface, so
    it must be the exact ``mcp__<name>__<tool>`` mirror of the read set:

    - an entry beyond it (server wildcard, write tool) would silently
      auto-approve mutations for every bot that equips the integration;
    - a missing read entry would leave that safe read prompting forever —
      the wedged-headless-worker symptom this contract exists to end (#661).

    The equality check is what keeps the mirror maintained once the legacy
    ``_resolve_mcp_permissions`` grant role (and its superset gate) is cut:
    add a tool upstream and the directional error here names the fix. A bot
    that genuinely needs a write tool gets it explicitly via fleet.yaml
    ``tool_permissions.allow``; that operator path is untouched here.
    """
    server = _granting_server(paths, name)
    if server is None or server.read_only is None:
        return
    mirror = {f"mcp__{name}__{tool}" for tool in server.read_only}
    extra = sorted(set(tool_grants) - mirror)
    if extra:
        raise ValueError(
            f"integration {name!r}: tool_grants {extra} not auto-grantable — the mcp "
            f"fragment declares read_only_tools, so grants must be exact "
            f"mcp__{name}__<tool> entries from that read-only set. Writes stay "
            "prompt-gated; grant one per-bot via tool_permissions.allow if genuinely needed."
        )
    missing = sorted(mirror - set(tool_grants))
    if missing:
        raise ValueError(
            f"integration {name!r}: tool_grants is missing read entries {missing} — "
            f"add them so the fragment's read_only_tools compose (a missing read "
            "prompts forever on headless bots)."
        )


def _assert_no_write_autoallows(
    bot: BotConfig, paths: Paths, allow_patterns: list[str]
) -> None:
    """Fail compose when ANY library-derived allow covers a write of a read-only server.

    :func:`_assert_read_only_grants` polices the integration grant surface, but
    expertise ``permissions.allow``, guardrail allows, and skill ``tool_grants``
    merge into the same allow list — a skill declaring ``mcp__shopify__*``
    would otherwise compose every catalog write into each equipping bot. This
    is the union-layer invariant: for every attached server whose contract
    declares ``read_only_tools``, no accumulated pattern may reach beyond the
    read set. Runs before fleet.yaml ``tool_permissions.allow`` is appended — that layer
    is the operator's deliberate, auditable escape hatch and stays exempt.
    """
    for entry, _server in connectors.wired(paths, bot.connectors):
        granting = _granting_server(paths, entry.name)
        if granting is None or granting.read_only is None:
            continue
        for instance in entry.instances:
            server = entry.output_name(instance)
            prefix = f"mcp__{server}__"
            permitted = {f"{prefix}{tool}" for tool in granting.read_only}
            bad = sorted(
                p
                for p in allow_patterns
                if (p == f"mcp__{server}" or p.startswith(prefix))
                and p not in permitted
            )
            if bad:
                raise ValueError(
                    f"bot {bot.bot_id!r}: allow patterns {bad} cover non-read tools "
                    f"of read-only server {server!r} — no library-derived layer "
                    "(integration, skill, expertise, guardrail) may auto-allow a "
                    "write. Grant it per-bot via fleet.yaml tool_permissions.allow if "
                    "genuinely needed."
                )


def _resolve_integration_grants(bot: BotConfig, paths: Paths) -> list[str]:
    """Resolve MCP tool-permission grants from equipped integrations' ``tool_grants``.

    Reads ``tool_grants`` frontmatter from each of the bot's effective
    integrations (see :func:`resolve_effective_integrations`) and expands it
    into settings.local.json allow entries. One rule produces three shapes,
    keyed on whether the bot's connector of that name has its server (a
    fragment-backed integration is named after its mcp server):

    - **fragment-backed** with the server — the
      ``mcp__<name>__`` prefix is rewritten per instance (``default`` →
      ``mcp__<name>__``; named → ``mcp__<name>-<instance>__``), reproducing
      :func:`_resolve_mcp_permissions` output byte-for-byte;
    - **fragment-backed without the server** (``server: false``) — the grant is
      emitted literally (the default ``mcp__<name>__*``);
    - **connector-backed** (no server, e.g. ``mcp__claude_ai_*``) —
      emitted literally;
    - **CLI-backed** (no ``tool_grants``) — nothing.
    """
    # Refuse ambiguous wiring before any grant is rewritten (#1808): _instance_rules
    # rewrites one entry at a time, so it cannot tell when two identities name one server.
    expand_mcp_entries([entry for entry, _server in connectors.wired(paths, bot.connectors)])
    grants: list[str] = []
    # Folder-aware (dir/ expansion) so generate resolves the same grant set the
    # validator shape-checks — the reader is shared with validator.py.
    for guide in connectors.guides(paths, resolve_effective_integrations(bot, paths)):
        if not guide.tool_grants:
            continue
        _assert_read_only_grants(guide.name, guide.tool_grants, paths)
        grants.extend(_instance_rules(bot, guide.name, guide.tool_grants))
    return grants


def _instance_rules(bot: BotConfig, name: str, rules: list[str]) -> list[str]:
    """``rules`` with each ``mcp__<name>__`` prefix rewritten per instance.

    ``default`` stays ``mcp__<name>__``, and a named one is ``mcp__<name>-<instance>__``.
    Every other rule is kept as written, and so is each rule of a guide without a
    server, which has no accounts.
    """
    entry = next((e for e in bot.connectors if e.name == name), None)
    if entry is None:
        return list(rules)
    prefix = f"mcp__{name}__"
    out: list[str] = []
    for rule in rules:
        if rule.startswith(prefix):
            rest = rule[len(prefix) :]
            for instance in entry.instances:
                out.append(f"mcp__{entry.output_name(instance)}__{rest}")
        else:
            out.append(rule)
    return out


def _resolve_integration_rules(bot: BotConfig, paths: Paths, key: str) -> list[str]:
    """The ``ask_grants`` or ``deny_grants`` (``key``) of the bot's effective integrations.

    #2476. An ``mcp__<name>__`` rule is rewritten per instance, as a grant is in
    :func:`_resolve_integration_grants`, so it names the server the bot runs: a
    rule left naming another server would never match, and an ask or deny that
    never matches fails open. The read-only contract does not apply: asking about
    or refusing a write tool is what these lists are for.
    """
    rules: list[str] = []
    for guide in connectors.guides(paths, resolve_effective_integrations(bot, paths)):
        rules.extend(_instance_rules(bot, guide.name, getattr(guide, key)))
    return rules


# ----------------------------------------------------------------------
# bot.conf
# ----------------------------------------------------------------------

_SAFE_NAME_RE = re.compile(r"[A-Za-z0-9_-]+\Z")
_SHELL_IDENT_RE = SHELL_IDENT_RE  # canonical in known_values (shared with config)
# Telegram handle: must start alnum/underscore, then alnum/underscore/dash.
# One canonical rule used by both compose_bot_conf and compose_bot.
_TELEGRAM_HANDLE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*\Z")

# Pinned fleet-wide tmux tmpdir. Per-bot sockets are reached via
# `tmux -L <socket>`, which resolves to "$TMUX_TMPDIR/tmux-$(id -u)/<socket>".
# Pinning one explicit value (tmux's own built-in default is /tmp) guarantees
# every script and unit resolves the same `-L <name>` to the same server —
# drift here would silently spawn a second server for the same socket name.
_TMUX_TMPDIR = "/tmp"

# THE composed dispatch deadline when a fleet declares none (chunk M-A, #1481;
# ruled: 24h). SECONDS — the unit `OBSERVABILITY_DISPATCH_DEADLINE` has always
# carried and `dispatch-task.sh` adds to `now`; 24h is 1440 MINUTES, and
# composing that number here would make every dispatch overdue in 24 minutes.
# A fleet's own `dispatch_deadline` overrides; `0` disables (the door mints no
# `expected_by`, so the row is open-ended and never pages).
DEFAULT_DISPATCH_DEADLINE_S = 86_400


def _shq(v: object) -> str:
    """Shell-quote a value for safe embedding in sourced bash scripts.

    Uses shlex.quote (single-quoting) so $, `, \\, and " are literal.
    """
    return shlex.quote(str(v))


def _startup_prompt_line(prompt: str) -> str:
    """The bot.conf line that gives a bot its start prompt, word for word.

    The prompt is typed into the session as one line, so line breaks and other control characters become a space.
    Escaped for double quotes.
    """
    text = re.sub(r"\s*[\x00-\x1f\x7f-\x9f\u2028\u2029]\s*", " ", prompt).strip()
    return 'STARTUP_PROMPT="' + re.sub(r'([\\"$`])', r"\\\1", text) + '"'


def _root_anchored(path: Path, paths: Paths) -> str:
    """Shell RHS for a fleet path: anchored on ``$CLAUDLOBBY_ROOT`` when it lives
    under the install root, else an absolute ``_shq`` value (vault mode). The one
    place the "anchor a fleet path for bot.conf" rule lives — BOT_DIR and
    FLEET_ROOT both route through it, so the two anchors path_audit trusts to
    resolve to the composer's real locations cannot silently drift apart."""
    try:
        rel = path.relative_to(paths.root)
    except ValueError:
        return _shq(str(path))
    # rel == "." only for a root-mode fleet (fleet_config_dir == root); BOT_DIR,
    # always runtime/bots/<id>, never hits it.
    return '"$CLAUDLOBBY_ROOT"' if rel == Path(".") else f'"$CLAUDLOBBY_ROOT/{rel}"'


def _channel_plugins(channels: list[str]) -> list[str]:
    """Plugin install-IDs a bot's ``--channels`` flag depends on.

    A channel entry ``plugin:<name>@<marketplace>`` means the session launches
    with that plugin, so it must be installed for the channel to work on a cold
    box. Returns the ``<name>@<marketplace>`` install-IDs in order, skipping any
    channel that is not a marketplace-pinned plugin ref. The marketplace itself
    must still be declared in ``plugins.marketplaces`` (its source repo cannot
    be inferred from the ref) for start-bot to register it.
    """
    plugins: list[str] = []
    for chan in channels:
        if chan.startswith("plugin:"):
            ref = chan.removeprefix("plugin:")
            if "@" in ref and ref not in plugins:
                plugins.append(ref)
    return plugins


def required_plugins(bot: BotConfig, fleet: FleetConfig) -> list[str]:
    """Fleet declarations followed by this bot's additional channel plugins."""
    required = list(fleet.plugins.required)
    for ref in _channel_plugins(bot.channels):
        if ref not in required:
            required.append(ref)
    return required


def account_dir(bot: BotConfig, fleet: FleetConfig) -> str:
    """The Claude config dir *bot* runs with, as the manifest spells it (often
    ``~/.claude``): its account's dir, else the fleet's default account. One
    expression for its two consumers: ``bot.conf``'s ``CLAUDE_CONFIG_DIR`` line
    and the Layer 0b rules that name the dir (#1665)."""
    return fleet.accounts.get(bot.account, fleet.accounts.get("default", "~/.claude"))


def account_settings_path(bot: BotConfig, fleet: FleetConfig, paths: Paths) -> Path:
    """The selected Claude account settings read by this bot at session start."""
    directory = Path(account_dir(bot, fleet)).expanduser()
    if not directory.is_absolute():
        directory = paths.bot_runtime(bot.bot_id) / directory
    return directory / "settings.json"


def _account_enabled_plugins(bot: BotConfig, fleet: FleetConfig, paths: Paths) -> set[str]:
    """Plugin keys inherited from the selected account, never another account."""
    source = account_settings_path(bot, fleet, paths)
    try:
        settings = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read selected account settings at {source}: {exc}") from exc
    if not isinstance(settings, dict):
        raise ValueError(f"selected account settings at {source} must be an object")
    enabled = settings.get("enabledPlugins", {})
    if not isinstance(enabled, dict) or any(
        not isinstance(key, str) or not isinstance(value, bool)
        for key, value in enabled.items()
    ):
        raise ValueError(f"selected account enabledPlugins at {source} must map names to booleans")
    return set(enabled)


GITCONFIG_FILENAME = ".gitconfig"
# The bot's own clauDNA root, relative to BOT_DIR (#2145 F14). Readers that need a bot's
# store build it from bot_runtime(b) / CLAUDNA_STATE_SUBDIR, never from bot.conf's
# "$BOT_DIR/..." text, which only a sourcing shell expands.
CLAUDNA_STATE_SUBDIR = "data/claudna"
# Env names compose_bot_conf exports for every bot as invariants. bot.env/secret_files
# are emitted after them, so the validator reserves these names (_validate_reserved_env).
COMPOSED_INVARIANT_ENV = frozenset({"CLAUDLOBBY_ROOT", "CLAUDNA_STATE_DIR", "CLAUDLOBBY_NATIVE_DIR"})
# Sibling of the composed .gitconfig holding ONLY the App [user] block, pulled
# in by a per-org `includeIf hasconfig:remote.*.url` from the main file when an
# App declares `orgs:` + an identity (#1300). Kept separate because includeIf
# includes a FILE; referenced relatively so no absolute path is baked.
GH_APP_IDENTITY_FILENAME = ".gitconfig-github-app-id"
# The name and role a bot signs its GitHub posts with, beside its tools/gh
# wrapper. claudlobby/github_signature.py reads it on each post.
GITHUB_SIGNATURE_FILENAME = tool_resolve.SIGNATURE_FILENAME

# GitHub ignores the username when the password is a PAT; this is its documented
# placeholder. Hardcoding a real login here would be both PII and wrong for any
# other operator, and asking fleet.yaml for a username would be a field that can
# only ever hold one value.
_GIT_CRED_USERNAME = github_login.TOKEN_USER


@functools.cache
def _resolve_gh_executable() -> str | None:
    """Absolute ``gh`` path for the composed gitconfig fallback helper, or None.

    Cached for the same reason as _resolve_claudron_executable: the location is
    host-invariant, so the per-bot compose loop resolves it once per process
    instead of re-walking PATH for every bot. Returns None rather than a bare
    ``gh`` because this lands in a gitconfig consulted by a non-login git
    process, where an unresolvable helper is a silent auth failure — omitting
    the fallback line entirely is the honest degradation.

    The key check looks for the same gh the same way: a bot's own tools/gh
    wrapper, first on its PATH, is passed over, so the composed file names the
    installed gh.
    """
    return tool_resolve.installed_program("gh")


def _operator_gitconfig() -> Path:
    """The operator's own ~/.gitconfig, included by each composed bot gitconfig.

    A named seam rather than an inline Path.home() so tests can point the include
    at a fixture instead of string-editing composed output.
    """
    return Path.home() / ".gitconfig"


def _push_addresses_set() -> bool:
    """Whether the computer's system-wide git config or the operator's own has a ``pushInsteadOf``. True also where that
    can't be told: git can't read a file, or a part of it counts in some checkouts alone (``includeIf``)."""
    from .validator import _git_config_probe  # local: validator imports from here in the same way

    operator = _operator_gitconfig()
    for config in (None, operator) if operator.is_file() else (None,):
        try:
            probe = _git_config_probe(config, "--name-only", "--get-regexp", r"^(url\..*\.pushinsteadof|includeif\..*\.path)$")
        except (OSError, ValueError):  # the second is for a name that is no text
            return True
        if probe is None or probe.returncode != 1:  # git's word for none, also of a file that isn't there
            return True
    return False


def _user_block(name: str, email: str) -> str:
    quoted = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'[user]\n\tname = "{quoted}"\n\temail = {email}\n'


def _gh_app_user_block(bot: BotConfig) -> str:
    """The ``[user]`` lines of a commit made through the App: the bot's name with
    the App's noreply email, so GitHub shows the App and the commit names the bot.
    Shared by the inline (host-generic) and fragment (per-org) identity paths so
    they cannot drift."""
    app = bot.github_app
    return _user_block(
        commit_title(bot.bot_id, bot.name),
        f"{app.bot_user_id}+{app.slug}[bot]@users.noreply.github.com",
    )


def compose_bot_gitconfig_app_identity(bot: BotConfig) -> str | None:
    """The App ``[user]`` fragment for an ORG-SCOPED App identity, or None.

    Returned as its own file only when the bot's ``github_app`` declares BOTH
    an identity (slug + bot_user_id) AND ``orgs``, or its ``github`` line has the
    App for some ``owners`` alone — the per-org case, where
    ``compose_bot_gitconfig`` references it from a ``includeIf`` keyed on the
    repo remote. A host-generic App keeps its identity inline in the main
    gitconfig (no fragment), and a bot with no App identity has none.
    """
    app = bot.github_app
    if not (app and app.composes_identity and (app.orgs or _app_owners(bot))):
        return None
    return (
        "# Generated by claudlobby — do not hand-edit. Pulled in by a per-org\n"
        "# includeIf from .gitconfig for repos whose remote is an App org.\n"
        + _gh_app_user_block(bot)
    )


def _app_identity_includes(org: str, ways: tuple[str, ...] = github_login.GITHUB[:3]) -> str:
    """The includes that give the App's identity to the repositories of ``org``, a name or a pattern of git's.

    hasconfig matches the RAW remote.*.url, NOT the insteadOf-rewritten transport — so a checkout whose remote is still
    ssh-form (git@github.com:org/… or ssh://…) pushes fine via the App helper but would otherwise author as the operator.
    Match every spelling so identity follows the org regardless of how the remote was cloned.
    """
    return "".join(f"""
# App commit identity, scoped to {org} repos by their remote URL.
[includeIf "hasconfig:remote.*.url:{way}{org}/**"]
\tpath = ./{GH_APP_IDENTITY_FILENAME}
""" for way in ways)


def _app_owners(bot: BotConfig) -> list[str]:
    """The owners for whom alone the bot's ``github`` line names the App."""
    line = github_login.named(bot)
    return [owner for owner, login in line.apart.items() if login == github_login.APP] if line else []


def _project_identity_block(bot: BotConfig, fleet_name: str | None) -> str:
    """A git-project bot's commit identity: its title and `<bot>@<fleet>.invalid`.

    Composed, never set by the bot (the git-identity-no-overrides guardrail).
    ``.invalid`` never resolves, so the address reaches no one.
    """
    if fleet_name is None:
        raise ValueError(f"bot '{bot.bot_id}': a project bot's commit identity needs its fleet name")
    return (
        "\n# Commit identity for this bot's git projects, AFTER the operator "
        "include, so these keys win.\n"
        + _user_block(*commit_identity(bot.bot_id, bot.name, fleet_name))
    )


def _compose_project_gitconfig(bot: BotConfig, fleet_name: str | None) -> str:
    """The gitconfig of a bot whose only git need is its declared projects."""
    out = f"""# Generated by claudlobby — do not hand-edit (the next host update replaces it).
# Git projects: this bot's commit identity.

# The operator's own config first — aliases and everything else.
[include]
\tpath = {_operator_gitconfig()}
"""
    gh_bin = any(project.github for project in bot.projects) and _resolve_gh_executable()
    if gh_bin:
        out += f"""
# A GitHub project is cloned over HTTPS with the host's own gh sign-in.
[credential "https://github.com"]
\thelper =
\thelper = !{gh_bin} auth git-credential
"""
    return out + _project_identity_block(bot, fleet_name)


def _compose_login_gitconfig(bot: BotConfig, paths: Paths, logins: github_login.Logins, fleet_name: str | None) -> str | None:
    """The gitconfig of a bot whose ``github`` line names its login. With this computer's alone it is that of a bot that
    names none. A commit has the App's identity where the App is the usual login, and else for the App's owners alone."""
    if logins.plain:
        return _compose_project_gitconfig(bot, fleet_name) if bot.projects else None
    if fleet_name is None:
        raise ValueError(f"bot '{bot.bot_id}': the GitHub logins of its `github` line need its fleet name")
    out = f"""# Generated by claudlobby — do not hand-edit (the next host update replaces it).
# The GitHub login that this bot's `github` line names: `claudlobby connector keys list` shows it.
{github_login.git_addresses(pushes_too=_push_addresses_set())}
# The operator's own config — identity, aliases, everything else.
[include]
\tpath = {_operator_gitconfig()}
""" + github_login.git_part(logins, fleet_name, gh=_resolve_gh_executable(),
                            app_helper=str(paths.package.runtime_native / "git-credential-github-app"))
    app = bot.github_app if bot.github_app and bot.github_app.composes_identity else None
    if app and logins.usual == github_login.APP:
        return out + "\n# App commit identity, AFTER the operator include, so these keys win.\n" + _gh_app_user_block(bot)
    if bot.projects:
        out += _project_identity_block(bot, fleet_name)
    return out + "".join(_app_identity_includes(github_login.any_case(owner), github_login.GITHUB)
                         for owner in (_app_owners(bot) if app else ()))


def compose_bot_gitconfig(bot: BotConfig, paths: Paths, fleet_name: str | None = None) -> str | None:
    """Render one bot's git credential routing, or None when it declares none.

    A bot with ``projects`` also gets its commit identity here (after the
    operator include, so it wins), unless a GitHub App composes one; a bot
    whose only git need is its projects gets just that identity
    (``_compose_project_gitconfig``). ``fleet_name`` names the identity's
    address; a bot without projects never reads it.

    A bot whose ``github`` line names its login has a file of its own form
    (``_compose_login_gitconfig``). All below is about the two older settings.

    Covers BOTH declaration surfaces: per-org PAT routing (``git_credentials``)
    and GitHub App routing (``github_app``, App-auth P3 #1273). The App block
    references ``claudlobby/_runtime_scripts/git-credential-github-app`` by BAKED ABSOLUTE PATH (the
    same precedent as the operator-gitconfig include and the resolved gh
    fallback — gitconfig files do not expand env vars), with no storing helper
    in front of it: each git connection mints its own token, as ``gh`` already
    does at each call, so no token is kept and one bot is never handed another
    App's token (#3399, 1c; #1286). It also
    adds the ssh→https ``insteadOf`` rewrite (App tokens are HTTPS-only; an
    ssh remote would silently bypass the helper), and — iff ``slug`` AND
    ``bot_user_id`` are both declared — overrides the commit identity to the
    bot's name with the App's noreply email, AFTER the operator include (later
    keys win; F-identity variant a, #3405). PAT-beats-App falls out of section ORDER (first-both-fields
    wins): explicit per-org PAT sections precede the App block.

    The gh fallback is emitted ONLY when the App block is org-scoped: for a
    host-generic App, gh could only ever answer after an App-helper failure —
    silently substituting the operator identity, the exact class D11/quit=1
    exists to stop. (The helper also emits ``quit=1`` on hard failure, so even
    org-scoped chains fail loudly for App-covered URLs.)

    Why this exists: fine-grained PATs are single-resource-owner, so a bot that
    pushes to two orgs needs two tokens — and ``gh auth setup-git`` installs a
    host-wide helper for ``https://github.com`` that answers first for every org,
    presenting the wrong token as a misleading 403. Full root cause:
    documentation/plans/archive/2026-07-27-per-org-git-credential-routing.md.

    Three ORDERING properties are load-bearing; a reorder breaks routing
    SILENTLY, so tests/test_composer.py pins each one separately:

    1. ``[include]`` of the operator's config FIRST — preserves user.name /
       user.email per the git-identity-no-overrides guardrail. Replacing global
       config instead of extending it would violate it.
    2. An empty ``helper =`` reset AFTER that include — the include drags in
       gh's own reset+helper pair, and without re-resetting, gh's helper is
       first in the list and wins for every org.
    3. Org-scoped helper BEFORE the generic fallback — git takes the first
       helper that answers. Ordering *is* the selection mechanism; there is no
       most-specific-wins rule.

    Ordering-sensitivity is safe to build on because both semantics it rests on
    are git's DOCUMENTED contract, not incidental behaviour — ``gitcredentials``
    specifies first-both-fields-wins and empty-resets-the-list, with wording
    unchanged from v2.20.0 to today, and ``credential_apply_config()`` sets
    ``select_fn = select_all``, explicitly opting credential config out of
    urlmatch's most-specific-wins arbitration.

    ``useHttpPath = true`` is a fourth line but is NOT one of the three: it does
    not decide whether an org-scoped section matches. The repo path is already in
    the credential context at match time, because ``credential_apply_config()``
    reads config — and does its URL matching — BEFORE the ``!use_http_path`` strip
    that follows it. That read-then-strip order is a git *internal*, though, where
    the two semantics above are documented; setting ``useHttpPath`` turns the one
    undocumented dependency in this design into a configured guarantee. Its actual
    effect is to forward ``path=`` to the helper, which reads only ``host``.

    The helper embeds ``$VAR``, never a token: the value is read from the
    process env at push time, so this file carries no secret.

    The ``[include]`` target is an EXTERNAL host file this composed artifact
    depends on. git ignores a missing include path silently, which would leave
    routing working while ``user.email`` vanished, so its existence is asserted
    by freshbox (fail) and by the validator (warn) rather than left to surface as
    a confusing ``rc=128`` at the first commit.
    """
    if (line := github_login.named(bot)) is not None:
        return _compose_login_gitconfig(bot, paths, line, fleet_name)
    if not (bot.git_credentials or bot.github_app):
        return _compose_project_gitconfig(bot, fleet_name) if bot.projects else None

    out = f"""# Generated by claudlobby — do not hand-edit (the next host update replaces it).
# Per-org / GitHub App git credential routing. See
# documentation/plans/archive/2026-07-27-per-org-git-credential-routing.md

# The operator's own config first — identity, aliases, everything else.
[include]
\tpath = {_operator_gitconfig()}

# Keep the repo path in the credential context and forward it to helpers, then
# discard whatever helper the include installed (gh auth setup-git writes its
# own reset + helper pair in there).
[credential "https://github.com"]
\tuseHttpPath = true
\thelper =
"""
    for org, env_name in sorted(bot.git_credentials.items()):
        out += f"""
# {org} -> ${env_name} (value read from the env at push time).
[credential "https://github.com/{org}"]
\thelper = "!f(){{ echo username={_GIT_CRED_USERNAME}; echo password=${env_name}; }};f"
"""
    app = bot.github_app
    if app:
        app_helper = paths.package.runtime_native / "git-credential-github-app"
        # One fork for every scoped-vs-generic artifact below: None = all of
        # github.com. App tokens are HTTPS-only either way, which is what the
        # insteadOf rewrites are for.
        scopes = sorted(app.orgs) or [None]
        out += """
# GitHub App routing: the helper mints a token for each git connection and
# nothing stores it, so a replaced key counts at once and no bot is handed
# another App's token. It is referenced by absolute path so nothing needs to
# be on PATH. On hard failure it emits quit=1 (loud, never a fall-through to
# another identity).
"""
        for org in scopes:
            target = f"https://github.com/{org}" if org else "https://github.com"
            out += f"""[credential "{target}"]
\thelper = {app_helper}
"""
        if app.composes_identity:
            if app.orgs:
                # PER-ORG identity (#1300): the App identity applies ONLY in
                # repos whose remote is one of the App's orgs; every other repo
                # keeps the operator identity from the include above. Keyed on
                # the repo REMOTE via `includeIf hasconfig:remote.*.url` (git
                # >= 2.36), not the checkout path — so a multi-org bot commits
                # with the App's email on its org and as the operator elsewhere,
                # WITHOUT the App needing access to those other orgs. The
                # identity lives in a sibling fragment file (compose_bot writes
                # it); the include is relative so no absolute path is baked.
                out += "".join(map(_app_identity_includes, sorted(app.orgs)))
            else:
                # Host-generic App: the whole host is the App, so the identity
                # is global (AFTER the operator include, so these keys win). The
                # noreply address maps to the App bot user, so commits attribute
                # to the App, not the operator.
                out += (
                    "\n# App commit identity (F-identity variant a) — AFTER the "
                    "operator include, so these keys win.\n"
                    + _gh_app_user_block(bot)
                )
        for org in scopes:
            prefix = f"{org}/" if org else ""
            # Both remote spellings bypass the https credential layer: scp-form
            # (git@github.com:org/) and ssh:// (ssh://git@github.com/org/).
            out += f"""
[url "https://github.com/{prefix}"]
\tinsteadOf = git@github.com:{prefix}
\tinsteadOf = ssh://git@github.com/{prefix}
"""

    # Omitted when gh is absent rather than emitting a bare name a non-login git
    # process would fail to resolve (_resolve_claudron_executable pattern).
    # Also omitted for a HOST-GENERIC App block: there gh could only answer
    # after an App-helper failure — a silent operator-identity substitution.
    gh_bin = _resolve_gh_executable()
    if gh_bin and not (app and app.host_generic):
        out += f"""
# Every other org keeps the host default (gh's own credential helper).
[credential "https://github.com"]
\thelper = !{gh_bin} auth git-credential
"""
    if bot.projects and not (app and app.composes_identity):
        out += _project_identity_block(bot, fleet_name)
    return out


def _bot_conf_cascade(paths: Paths, fleet: FleetConfig,
                      cascade: dict | None) -> dict:
    """The fleet's .env cascade for a bot.conf render — threaded when the
    caller already read it, resolved here otherwise, and EMPTY (never a
    guess) when the resolver is unreachable: an unresolvable tier stamps
    nothing, which leaves each door at its own default rather than composing
    a value nobody wrote."""
    if cascade is not None:
        return cascade
    from . import env_tiers as _env_tiers

    try:
        return _env_tiers.cascade(
            _env_tiers.read_tiers(paths, fleet_name=fleet.name))
    except _env_tiers.ResolverUnavailable as exc:
        _log.warning("bot.conf: env resolver unreachable (%s) — composing no"
                     " switch carriers (each door keeps its own default)", exc)
        return {}


def _host_cpu_count() -> int | None:
    """The host's CPU count, as boot-policy admission-slot derivation sees it.

    A named seam (mirrors ``_operator_gitconfig`` above) rather than an
    inline ``os.cpu_count()`` call in ``compose_bot_conf``, so a test can pin
    a deterministic count for ``resolve_boot_policy``'s ``auto`` derivation
    without patching the stdlib ``os`` module for every consumer of it.
    """
    return os.cpu_count()


def _bot_boot_policy(bot: BotConfig, fleet: FleetConfig) -> BootPolicy:
    """This bot's BootPolicy (claudlobby.boot, design doc §6.1) — the package
    ``host.boot`` block plus this host's own CPU count, resolved once here so
    ``compose_bot_conf`` has a single call site rather than re-reading either."""
    return resolve_boot_policy(
        bot, fleet, load_host_boot(), cpu_count=_host_cpu_count()
    )


def effective_permission_mode(bot: BotConfig) -> str | None:
    """None denotes the separate --dangerously-skip-permissions flag."""
    if bot.permission_mode:
        return bot.permission_mode
    return None if bot.dangerously_skip_permissions else "acceptEdits"


def _claude_flags(bot: BotConfig) -> list[str]:
    # Assemble the full claude CLI flag set. claudlobby/_runtime_scripts/start-bot.sh reads
    # CLAUDE_FLAGS verbatim and appends only --name <session>.
    flags: list[str] = []
    for ch in bot.channels:
        flags.append(f"--channels {ch}")
    if bot.remote_control:
        flags.append("--remote-control")
    mode = effective_permission_mode(bot)
    flags.append(f"--permission-mode {mode}" if mode else "--dangerously-skip-permissions")
    if bot.model:
        flags.append(f"--model {bot.model}")
    if bot.effort:
        flags.append(f"--effort {bot.effort}")
    flags.extend(bot.extra_flags)
    return flags


def _bot_identity_lines(bot: BotConfig, fleet: FleetConfig, paths: Paths) -> list[str]:
    # Defense-in-depth: validate identifiers embedded in double-quoted lines
    # that require shell variable expansion ($HOME, $CLAUDLOBBY_ROOT).
    if not _SAFE_NAME_RE.match(bot.bot_id):
        raise ValueError(f"bot_id {bot.bot_id!r} contains shell-unsafe characters")
    if not _SAFE_NAME_RE.match(bot.name):
        raise ValueError(f"bot name {bot.name!r} contains shell-unsafe characters")
    bot_dir = paths.bot_runtime(bot.bot_id)
    bot_dir_line = f"BOT_DIR={_root_anchored(bot_dir, paths)}"
    # BOT_SERVICE is the bot's host-wide-unique, fleet-prefixed identity. It
    # names the systemd/launchd unit AND the per-bot tmux server socket — one
    # value, two of the three identity axes (the third is the dir-slug session).
    bot_service = f"{fleet.service_prefix}.{bot.bot_id}"
    return [
        f"# Generated by claudlobby — do not hand-edit. Edit fleet.yaml or the team's own library, then run {APPLY_SETTINGS}.",
        f"# Bot: {bot.bot_id}",
        "",
        f"export CLAUDLOBBY_ROOT={_shq(str(paths.root))}",
        *(f"export {key}={_shq(value)}" for key, value in native_environment(paths).items()
          if key not in {"CLAUDLOBBY_ROOT", "FLEET_ROOT"}),
        "",
        f"export BOT_ID={_shq(bot.bot_id)}",
        f"BOT_NAME={_shq(bot.name)}",
        f"BOT_SERVICE={_shq(bot_service)}",
        # Per-bot tmux server socket (the `-L` name) — equals BOT_SERVICE so one
        # server's death drops only this bot. Resolved for peer bots via
        # tmux_socket_for_bot() (claudlobby/_runtime_scripts/lib-common.sh).
        f"TMUX_SOCKET={_shq(bot_service)}",
        f"BOT_LABEL={_shq(bot.bot_id.upper())}",
        bot_dir_line,
    ]


def fleet_charter(fleet: FleetConfig, paths: Paths) -> Path | None:
    """Use the same validated paragraph and file pair for service and restore."""
    if fleet.mission and fleet.mission_file:
        return paths.fleet_config_dir / fleet.mission_file
    return None


def _fleet_identity_lines(bot: BotConfig, fleet: FleetConfig, paths: Paths) -> list[str]:
    lines = []
    lines.append("# Exports for skills + scripts")
    lines.append(f"export FLEET_NAME={_shq(fleet.name)}")
    # #2145 §2.2: the doors derive the caller's session uid from its agent CLI's
    # session-id env; this names the agent CLI so they derive with the right rule.
    lines.append(f"export CLAUDLOBBY_AGENT_CLI={_shq(bot.agent_cli)}")
    # Nothing here says which fleet.yaml this file came from: composed.json does. A hash of the
    # whole file would change every bot's bot.conf with any edit, and so restart bots that the
    # edit doesn't touch (`stays_up`).
    lines.append(f"export SERVICE_PREFIX={_shq(fleet.service_prefix)}")
    # Pin the tmux tmpdir so `tmux -L <socket>` resolves to the same server in
    # every bot process (start parent, session, watchdog, cross-socket peers) —
    # drift would silently spawn a duplicate server for the same socket name.
    lines.append(f"export TMUX_TMPDIR={_shq(_TMUX_TMPDIR)}")
    lines.append('export FLEET_STATE_PATH="$CLAUDLOBBY_ROOT/state/fleet-state.json"')
    # FLEET_ROOT — the fleet-scoped sibling of CLAUDLOBBY_ROOT. It is the fleet
    # overlay root (the dir holding fleet.yaml, nested-aware), so every
    # fleet-relative path (secret-file paths, per-bot MCP build dirs) anchors on
    # it and moves with the fleet instead of dangling after a re-nest.
    lines.append(f"export FLEET_ROOT={_root_anchored(paths.fleet_config_dir, paths)}")
    if charter := fleet_charter(fleet, paths):
        lines.append(f"export FLEET_MISSION_FILE={_shq(str(charter))}")
    return lines


def _operating_policy_lines(bot: BotConfig, fleet: FleetConfig, paths: Paths, cascade: dict | None) -> list[str]:
    """Shared fleet policy read by the host, independent of the interactive CLI."""
    lines = []
    # Observability — pulse interval and the watchdog thresholds.
    # Values may be None when system defaults are disabled via system_defaults: false.
    # The block is UNCONDITIONAL since chunk M-A (#1481): the dispatch
    # deadline is composed for every bot, so there is no longer a shape of
    # fleet.yaml that yields no observability section.
    obs = bot.observability
    lines.append("")
    lines.append("# Observability")
    if obs.pulse_interval is not None:
        lines.append(
            f"export OBSERVABILITY_PULSE_INTERVAL={_shq(obs.pulse_interval)}"
        )
    if obs.activity_stuck_threshold is not None:
        lines.append(
            f"export OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD={_shq(obs.activity_stuck_threshold)}"
        )
    # A DEADLINE BY DEFAULT (chunk M-A, #1481). An unset value used to
    # write no line at all, leaving the door on its own literal — so the
    # one fact the overdue watchdog reads depended on whether the system
    # defaults tier happened to be on. It is composed either way now:
    # 24h, the ruled default, in the SECONDS this variable has always
    # carried (1440 MINUTES — writing 1440 here would be 24 minutes and
    # would page the whole fleet). A fleet's own `dispatch_deadline`
    # still wins, and `0` composes as `0`, which the door reads as an
    # open-ended dispatch.
    deadline = (DEFAULT_DISPATCH_DEADLINE_S if obs.dispatch_deadline is None
                else obs.dispatch_deadline)
    lines.append(f"export OBSERVABILITY_DISPATCH_DEADLINE={_shq(deadline)}")
    if obs.bridge_heal is not None:
        # keepalive.sh gates on the string "1"; emit a shell boolean (1/0),
        # NOT _shq(bool) which renders "True"/"False" and would leave the
        # gate closed.
        lines.append(
            f"export OBSERVABILITY_BRIDGE_HEAL={'1' if obs.bridge_heal else '0'}"
        )
    if obs.bridge_heal_max_attempts is not None:
        lines.append(
            f"export BRIDGE_HEAL_MAX_ATTEMPTS={_shq(obs.bridge_heal_max_attempts)}"
        )
    if obs.unassigned_check is not None:
        # Same shell-boolean rule as bridge_heal above: fleet-pulse gates on
        # the string "1", so _shq(bool) would render "True" and leave the
        # check silently off.
        lines.append(
            f"export OBSERVABILITY_UNASSIGNED_CHECK={'1' if obs.unassigned_check else '0'}"
        )
    if obs.unassigned_threshold is not None:
        lines.append(
            f"export OBSERVABILITY_UNASSIGNED_THRESHOLD={_shq(obs.unassigned_threshold)}"
        )
    if obs.unassigned_max_age is not None:
        lines.append(
            f"export OBSERVABILITY_UNASSIGNED_MAX_AGE={_shq(obs.unassigned_max_age)}"
        )

    # Project validation tiers (projects.yaml) — the repo -> closure-bar map,
    # emitted into EVERY bot's conf: any sprint/runner bot must resolve a
    # working repo's tier locally (there is no "sprint owner" concept).
    if fleet.projects:
        lines.append("")
        source = (
            "derived from " + " and ".join(derived_project_sources(fleet.projects))
            if fleet.projects_derived
            else declared_project_source(fleet.projects)
        )
        lines.append(f"# Projects ({source}) — repo -> validation tier")
        for key, project in sorted(fleet.projects.items()):
            tier_var = f"PROJECT_TIER_{project.env_slug}"
            if not _SHELL_IDENT_RE.match(tier_var):
                raise ValueError(
                    f"project key '{key}' does not yield a valid env name "
                    f"(run claudlobby config validate)"
                )
            for repo in project.repos:
                # Emit-time corruption backstop (mirrors the slug raise
                # above): the value is a space-delimited list by contract,
                # so an entry containing whitespace cannot be represented.
                if any(c.isspace() for c in repo):
                    raise ValueError(
                        f"project '{key}': repos entry '{repo}' contains "
                        f"whitespace (run claudlobby config validate)"
                    )
            lines.append(f"export {tier_var}={_shq(project.validation.tier)}")
            lines.append(
                f"export PROJECT_REPOS_{project.env_slug}="
                f"{_shq(' '.join(project.repos))}"
            )

    # THE ESTATE SILENCER, carried to the session (F2). start-bot.sh sources
    # the .env tiers BEFORE `set -a`, so a bare `PLANE_EMIT_DISABLED=1` in a
    # tier is assigned unexported and dies with that shell — it never reaches
    # `claude`, its hooks, or any claudlobby/_runtime_scripts/ door a bot runs itself. bot.conf IS the
    # session carrier, so the composer bridges the tier's resolved value here.
    # Stamped only when a tier actually says 0 or 1: an unset flag must leave
    # the door's own default as the ONE place the answer lives (an empty
    # assignment wins at its tier, #1213, but is neither value).
    _silencer = _switch_env(_bot_conf_cascade(paths, fleet, cascade),
                            ("PLANE_EMIT_DISABLED",))
    if _silencer:
        lines.append("")
        lines.append("# Plane recording (the estate silencer; claudlobby host doctor --switches)")
        for _k, _v in _silencer.items():
            lines.append(f"export {_k}={_shq(_v)}")

    # The canonical writer reads selected fleet policy. Keep the lease carrier
    # for current session readers that resolve the brief's boot observations.
    lines.append("")
    lines.append("# Workstream registry (fleet.workstreams)")
    lines.append(f"export WORKSTREAM_MAX_ACTIVE={_shq(fleet.workstreams.max_active)}")
    lines.append(f"export WORKSTREAM_LEASE_DAYS={_shq(fleet.workstreams.lease_days)}")

    # Rolling code-audit sweep — emitted only into the owner bot's conf, so the
    # fleet-level selector (claudlobby/_runtime_scripts/code-audit-sweep.sh) resolves exactly one owner.
    # repos default to the owner's scope.repos when sweep.repos is unset.
    if fleet.sweep_enabled() and fleet.sweep.owner_bot == bot.bot_id:
        sweep_repos = fleet.sweep.repos or (bot.scope.repos if bot.scope else [])
        lines.append("")
        lines.append("# Code-audit sweep (owner)")
        lines.append(f"export SWEEP_OWNER_BOT={_shq(bot.bot_id)}")
        lines.append(f"export SWEEP_REPOS={_shq(' '.join(sweep_repos))}")
        lines.append(f"export SWEEP_LABEL={_shq(fleet.sweep.label)}")
        lines.append(
            f"export SWEEP_AUDIT_TYPES={_shq(' '.join(fleet.sweep.audit_types))}"
        )

    # Equippable briefing (bots.<bot>.briefing) — emitted into the equipped bot's
    # own conf, mirroring SWEEP_*. The composed timer passes the slot to the
    # trigger as an ExecStart arg; these vars let the in-session /briefing skill
    # read the bot's personalization. Per-slot sections use an UPPER-CASED slot
    # suffix (BRIEFING_SECTIONS_<SLOT>) per shell-var convention — the skill
    # upper-cases the dispatched slot name to read the matching var.
    if bot.briefing:
        lines.append("")
        lines.append("# Briefing (equipped via bots.<bot>.briefing)")
        lines.append(f"export BRIEFING_SLOTS={_shq(' '.join(bot.briefing.slots))}")
        if bot.briefing.sources:
            lines.append(
                f"export BRIEFING_SOURCES={_shq(' '.join(bot.briefing.sources))}"
            )
        for slot, sections in bot.briefing.sections.items():
            if sections:
                lines.append(
                    f"export BRIEFING_SECTIONS_{slot.upper()}="
                    f"{_shq(' '.join(sections))}"
                )

    return lines


def compose_bot_conf(bot: BotConfig, fleet: FleetConfig, paths: Paths,
                     *, cascade: dict | None = None) -> str:
    """Render one bot's bot.conf (env exports sourced at startup); returns the file text.

    ``cascade`` is the fleet's resolved ``.env`` tier cascade, threaded by
    ``compose_fleet`` so one generate reads the resolver once. A caller with
    none (``generate --bot``, ``diff``, a test) gets it resolved here, which
    keeps THIS function the single definition of what lands in bot.conf — a
    diff that resolved differently from a generate would report drift that
    does not exist.
    """
    lines = _bot_identity_lines(bot, fleet, paths)
    # Resolved once, consumed by both the state-dir path and the handle export
    # below — a second hand-rolled `handle or bot_id` here is exactly the drift
    # that produced #1097/#1107. `tg_channel_handle` is None for a bot with no
    # Telegram channel; `tg_handle` is the slug, which the state-dir path always
    # needs a value for even then.
    tg_channel_handle = telegram_handle(bot)
    tg_handle = tg_channel_handle or bot.bot_id
    if not _TELEGRAM_HANDLE_RE.match(tg_handle):
        raise ValueError(
            f"telegram handle {tg_handle!r} contains shell-unsafe characters"
        )

    ctx = _bot_template_context(bot, fleet, paths)
    bot_dir = paths.bot_runtime(bot.bot_id)
    config_dir = str(account_settings_path(bot, fleet, paths).parent)

    lines.extend([
        # Exported, unlike the bot.conf vars above: claudlobby/_runtime_scripts/ reads those from the
        # file via bot_conf_get, but this one must reach the `claude` CHILD
        # process environment. The telegram plugin resolves its state dir from
        # process.env.TELEGRAM_STATE_DIR and silently falls back to the shared
        # ~/.claude/channels/telegram when unset — which parks bot.pid outside
        # this bot's dir, and the plugin enforces a singleton per state dir, so
        # only one bot per host can then hold a poller. lib-common.sh's ownership
        # check greps the poller's environ for this exact KEY=VALUE, so the
        # export is a contract between compositor and consumer (#976).
        f'export TELEGRAM_STATE_DIR="$HOME/{telegram_channel_rel(tg_handle)}"',
        "",
        "# Claude Code config dir (multi-account support)",
    ])
    # A custom default needs the same selector as a named account. Leave the
    # conventional default unset: Claude distinguishes implicit and explicit dirs.
    if bot.account != "default" or config_dir != str(Path.home() / ".claude"):
        lines.append(f"CLAUDE_CONFIG_DIR={_shq(config_dir)}")
    else:
        lines.append(f"# CLAUDE_CONFIG_DIR={_shq(config_dir)}  # default account")
    lines.append("")

    lines.append(f"CLAUDE_FLAGS={_shq(' '.join(_claude_flags(bot)))}")
    lines.append("")

    # Prompt suggestions — off by default for headless bots.
    lines.append(
        f"export CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION={_shq(str(bot.prompt_suggestions).lower())}"
    )
    # Headless traffic trim — kills the satisfaction survey, /bug, Sentry
    # error reporting, and the auto-updater (claudlobby self-manages updates).
    # Granular by design: see HEADLESS_TRIM_VARS / RC_KILLING_ENV_VARS for why
    # the umbrella vars stay off (they break remote-control, #533). Presence
    # flags — an override to false omits them, never emits "=0".
    if bot.disable_nonessential_traffic:
        for var in HEADLESS_TRIM_VARS:
            lines.append(f"export {var}=1")
    lines.append("")
    lines.extend(_fleet_identity_lines(bot, fleet, paths))
    chat_id = ctx["TELEGRAM_GROUP_CHAT_ID"]
    if chat_id:
        lines.append(f"export TELEGRAM_GROUP_CHAT_ID={_shq(str(chat_id))}")
    if bot.telegram.token_env:
        lines.append(f"export TELEGRAM_TOKEN_ENV_NAME={_shq(bot.telegram.token_env)}")
    if bot.telegram.require_mention is not None:
        lines.append(
            f"export TELEGRAM_REQUIRE_MENTION={_shq(str(bot.telegram.require_mention).lower())}"
        )
    # Resolved, not raw: a fleet that relies on the documented "handle defaults
    # to bot_id" otherwise composes no handle at all, and every consumer reading
    # this variable then classifies a live channel bot as non-channel (#1097,
    # #1107). A bot with no Telegram channel still emits nothing — that is the
    # signal `bridge_state`'s `no_handle` and #901's gate contract rest on.
    if tg_channel_handle:
        lines.append(f"export TELEGRAM_BOT_HANDLE={_shq(tg_channel_handle)}")

    # Model strategy — config-driven model escalation / compaction / subagent models.
    if bot.model_strategy:
        ms = bot.model_strategy
        lines.append("")
        lines.append("# Model strategy")
        if ms.base:
            lines.append(f"export MODEL_STRATEGY_BASE={_shq(ms.base)}")
        if ms.escalate_to:
            lines.append(f"export MODEL_STRATEGY_ESCALATE_TO={_shq(ms.escalate_to)}")
        if ms.escalate_when:
            lines.append(
                f"export MODEL_STRATEGY_ESCALATE_WHEN={_shq(ms.escalate_when)}"
            )
        if ms.compact_when:
            lines.append(f"export MODEL_STRATEGY_COMPACT_WHEN={_shq(ms.compact_when)}")
        # Subagent model preferences (from raw extras)
        for key in ("explore", "plan", "general"):
            val = ms.raw.get(key)
            if val:
                lines.append(f"export MODEL_STRATEGY_{key.upper()}={_shq(val)}")

    lines.extend(_operating_policy_lines(bot, fleet, paths, cascade))

    # Ecosystem — the per-bot clauDNA root (an invariant, #2145 F14; bot.conf is
    # sourced after the .env tiers, so it wins), then the optional pins.
    lines.append("")
    lines.append("# Ecosystem")
    lines.append(f'export CLAUDNA_STATE_DIR="$BOT_DIR/{CLAUDNA_STATE_SUBDIR}"')
    if bot.claudna_version:
        lines.append(f"export CLAUDNA_VERSION={_shq(bot.claudna_version)}")
    if bot_is_vault_wired(bot):
        lines.append(f"export CLAUDRON_VAULT_PATH={_shq(bot.claudron_vault_path)}")
    if bot.claudosseum_tenant_id:
        lines.append(
            f"export CLAUDOSSEUM_TENANT_ID={_shq(bot.claudosseum_tenant_id)}"
        )

    # #2145 P3: clauDNA reads these at session open. Its summary_gate checks
    # SESSION_SUMMARY before the bot/headless gate (project.py): harvest alone
    # cannot summarize a bot. Always compose 0 for an unarmed bot (disabled).
    lines.append(f"export CLAUDNA_SESSION_SUMMARY={1 if (bot.claudna.session_summary or bot.claudna.harvest) else 0}")
    if bot.claudna.harvest is not None:
        lines.append(f"export CLAUDNA_HARVEST={1 if bot.claudna.harvest else 0}")
    # #941: clauDNA's PreCompact hook refuses every other compaction until
    # /claudna:capture runs, and nobody at a bot's pane runs it. Its own default
    # is on, so compose 0 unless the fleet arms it.
    lines.append(f"export CLAUDNA_PRECOMPACT_REFLECT={1 if bot.claudna.precompact_reflect else 0}")
    # #1053: 1 where this compose adds the engine's session-loop hooks, PreCompact
    # among them, by the same test as the hook merge, so the two cannot disagree.
    lines.append(f"export CLAUDRON_SESSION_LOOP={1 if claudron_session_loop_composed(bot, bot_dir) else 0}")

    # Default only when absent: inherited values and later .env tiers keep
    # their existing precedence, including explicit-empty resume disabling.
    # An authored bot.env assignment below retains its existing literal form.
    if "SESSION_RESUME_COMMAND" not in bot.env:
        lines.append('export SESSION_RESUME_COMMAND="${SESSION_RESUME_COMMAND-'
                     + _configured_resume_command(bot) + '}"')

    # Plugin sync — restore third-party plugins on session start. Union the
    # plugins this bot's channels pin (see _channel_plugins) so a cold box
    # installs them alongside the fleet's declared plugins.
    plugins_required = required_plugins(bot, fleet)
    if fleet.plugins.startup_policy not in ("manage", "verify-existing"):
        raise ValueError("plugins.startup_policy must be manage or verify-existing")
    if fleet.plugins.startup_policy == "verify-existing":
        lines.append("export FLEET_PLUGIN_STARTUP_POLICY=verify-existing")
    if plugins_required:
        if fleet.plugins.startup_policy == "manage":
            lines.append('export CLAUDE_CODE_SYNC_PLUGIN_INSTALL="1"')
        lines.append(
            f"export FLEET_PLUGINS_REQUIRED={_shq(' '.join(plugins_required))}"
        )
    if fleet.plugins.marketplaces:
        # Encode as "Name=github:Owner/Repo Name2=github:Owner2/Repo2"
        pairs = []
        for name, meta in fleet.plugins.marketplaces.items():
            src = meta.get("source", {})
            src_type = src.get("source", "github")
            src_repo = src.get("repo", "")
            pairs.append(f"{name}={src_type}:{src_repo}")
        lines.append(f"export FLEET_PLUGINS_MARKETPLACES={_shq(' '.join(pairs))}")

    # The issue intake counts what the team's App filed as the team's own, whatever this bot signs in with (#3403). The App
    # has a setting of its own: a person's list can stand in an .env level, and a list written here would take its place.
    if bot.github_app and bot.github_app.slug:
        lines.append(f"export ISSUE_INTAKE_TEAM_APP={_shq(bot.github_app.slug + '[bot]')}")

    # A well-formed anchored path (${FLEET_ROOT}/x, $BOT_DIR/y — anchor head, then
    # only path-safe segments) emits DOUBLE-quoted so the shell expands the
    # composer anchor at source time — mirrors the secret_files precedent below.
    # The default single-quoted _shq sink would freeze the anchor as a literal,
    # leaving the 'anchor it' remediation inert. Gating on is_safe_anchored_path
    # (not the looser is_anchor_headed) is the emission-side of #731: an
    # anchor-headed value with a shell metacharacter after the anchor is denied at
    # the source guard, but if one ever reaches here it falls back to the frozen
    # _shq sink rather than a double-quoted line that would execute on source.
    # Every non-anchor value stays _shq (byte-identical to before).
    from .path_audit import is_safe_anchored_path
    from .shown_text import shown_key

    for k, v in bot.env.items():
        if not _SHELL_IDENT_RE.match(k):
            raise ValueError(f"bot {bot.bot_id!r}: env key {shown_key(k)!r} is not a valid shell identifier")
        rhs = f'"{v}"' if is_safe_anchored_path(v) else _shq(v)
        lines.append(f"export {k}={rhs}")

    # Secret-file paths: fleet-relative by contract, anchored on FLEET_ROOT so the
    # path is composer-derived and moves with the fleet. An absolute (or
    # parent-escaping) value is the exact hand-typed dangling-path smell this
    # closes → reject it loudly rather than bake it in. The path is emitted
    # double-quoted, so a shell metacharacter in the subpath would execute when
    # bot.conf is sourced — is_safe_relative_subpath closes that too (#731).
    from .path_audit import is_safe_relative_subpath, why_no_path

    for var, subpath in bot.secret_files.items():
        if not _SHELL_IDENT_RE.match(var):
            raise ValueError(
                f"bot {bot.bot_id!r}: secret_files key {shown_key(var)!r} is not a valid shell identifier"
            )
        if (
            subpath.startswith(("/", "~"))
            or ".." in Path(subpath).parts
            or not is_safe_relative_subpath(subpath)
        ):
            raise ValueError(
                f"bot {bot.bot_id!r}: secret_files[{shown_key(var)!r}] must be a fleet-relative path of plain "
                f"path segments: {why_no_path(subpath)} — no absolute/~ head, no '..', and "
                "no shell metacharacter (the composer anchors it on FLEET_ROOT and "
                "emits it double-quoted; a $() or backtick would execute on source)"
            )
        lines.append(f'export {var}="$FLEET_ROOT/{subpath}"')

    lines.append("")

    # The fleet has one declared manager. Team grouping and reports_to are
    # organizational metadata, never an alternative task/report destination.
    lines.append(f"export MANAGER_TMUX={_shq(fleet.manager)}")
    lines.append(
        f"export MANAGER_TMUX_SOCKET={_shq(f'{fleet.service_prefix}.{fleet.manager}')}"
    )

    # Git credential routing — point git at the composed per-org gitconfig. Only
    # when the bot declares credentials, so fleets that declare none compose
    # byte-identically to before. The composed file re-includes the operator's
    # ~/.gitconfig, so this extends global config rather than replacing it.
    line = github_login.named(bot)
    routed = not github_login.of_git(bot).plain
    if line is not None:
        # git asks gh for this computer's sign-in, and gh would answer with one of these.
        others = [name for name in github_login.GH_VARIABLES if name != line.usual.key]
        lines += ["", "# GitHub — the bot's `github` line names its login, so another one that gh would take is taken away",
                  f"unset {' '.join(others)}"]
    if routed or bot.projects:
        lines.append("")
        lines.append("# Git — per-org / GitHub App credential routing (composed .gitconfig)" if routed
                     else "# Git — this bot's commit identity for its projects (composed .gitconfig)")
        lines.append(f'export GIT_CONFIG_GLOBAL="$BOT_DIR/{GITCONFIG_FILENAME}"')
    if bot.projects:
        # start-bot.sh clones each missing copy into projects/<name> (clone_project_copies).
        sources = " ".join(f"{project.name}={project.clone_url}" for project in bot.projects)
        lines.append(f"export CLAUDLOBBY_PROJECTS={_shq(sources)}")
    # The composed tools/gh wrapper must SHADOW the system gh, so the mention rule,
    # signing a post and per-call App minting (#1283 R6) are mechanical, not remembered.
    lines.append("# tools/ first: its gh wrapper shadows the system gh")
    lines.append('export PATH="$BOT_DIR/tools:$PATH"')

    lines.append("")
    if bot.startup_prompt:
        rendered = _render_startup_prompt(bot.startup_prompt, bot, fleet)
        lines.append(_startup_prompt_line(rendered))
    else:
        # A bot with no declared prompt begins through the universal fleet-ops
        # skill, whose exact grants cover context show and brief. Two forms,
        # because the brief can arrive two ways:
        #   - brief.on_start armed: reuse the hook's usable payload, with one
        #     bounded normal read only when that payload did not arrive.
        #   - otherwise: ask for the canonical brief read after context show.
        preface = (
            "Welcome back. Read your CLAUDE.md, including its automatically supplied "
            "fleet-ops section. If that section is unavailable, invoke /fleet-ops; "
            "reconsult /fleet-ops when needed. "
            "Run claudlobby --json context show to confirm your generated "
            "fleet and bot. If a read refuses, report its error and stop; "
            "do not guess context from environment variables. "
        )
        if _boot_brief_armed(bot):
            default = (
                preface + "Then read the fleet-brief you were given at session "
                "start. Reuse a usable injected brief even if individual sections "
                "are unavailable. Only if no usable boot payload arrived or the "
                "hook printed fleet-brief unavailable (rc ...), run "
                "claudlobby --json brief --startup-wait 120 once with a Bash tool "
                "timeout of 180000 ms. If that read refuses, report its error and "
                "stop; do not activate or resend anything. If the brief shows open rows of "
                "yours, continue them and report; if anything is blocked, "
                "say so. Otherwise idle and await messages."
            )
        else:
            default = (
                preface + "Then run claudlobby --json brief --startup-wait 120 "
                "once with a Bash tool timeout of 180000 ms. Act on what it "
                "shows: continue your own open rows, report anything "
                "blocked, then idle and await messages."
            )
        lines.append(_startup_prompt_line(default))

    # Boot policy (design doc 2026-09-20-boot-admission-and-supervision-
    # consolidation-design.md §6.1) — computed once per bot, rendered here
    # exactly once; both supervisor units carry none of it.
    lines.append("")
    lines.append(
        "# Boot policy (documentation/plans/2026-09-20-boot-admission-and-"
        "supervision-consolidation-design.md §6.1)"
    )
    lines.extend(bot_conf_lines(_bot_boot_policy(bot, fleet)))

    return "\n".join(lines) + "\n"


def _boot_brief_armed(bot: BotConfig) -> bool:
    """Whether this bot's SessionStart hook already injects its own brief.

    A named seam rather than a bare ``bot.brief_on_start`` read at the call
    site: the default boot prompt only needs to know whether a brief is
    already in context by the time it acts, and keeping that question here
    means the prompt logic never has to change if what counts as "armed"
    ever does.
    """
    return bot.brief_on_start


def _render_startup_prompt(prompt: str, bot: BotConfig, fleet: FleetConfig) -> str:
    """Render jinja placeholders in startup_prompt against fleet/bot context.

    Exposed variables (each is an empty string when not configured):
      - {{ bot_id }}                  — bot.bot_id (the fleet.yaml key —
                                         what `claudlobby brief --bot` takes;
                                         bot_name below is a display name and
                                         may differ)
      - {{ bot_name }}                — bot.name
      - {{ fleet_name }}              — fleet.name
      - {{ telegram_group_chat_id }}  — fleet.telegram_group_chat_id
      - {{ telegram_handle }}         — bot.telegram.handle

    Lets fleet.yaml authors stop hand-duplicating identifiers — e.g.
    chat_id literals that already live in fleet.telegram_group_chat_id.
    """
    env = SandboxedEnvironment()
    return env.from_string(prompt).render(
        bot_id=bot.bot_id,
        bot_name=bot.name,
        fleet_name=fleet.name,
        telegram_group_chat_id=fleet.telegram_group_chat_id or "",
        telegram_handle=(bot.telegram.handle if bot.telegram else "") or "",
    )


# ----------------------------------------------------------------------
# Service units
# ----------------------------------------------------------------------


def _scheduler_tool_path(paths: Paths | None = None, *, account_home: Path | None = None) -> str:
    """PATH for composed timer units so their jobs can resolve fleet tools.

    systemd and launchd hand a scheduled job a minimal PATH that excludes
    Homebrew and the per-user npm/bun/.local bins where ``claude`` and
    ``claudlobby`` install — so a timer that shells out to them (e.g.
    reload-fleet's ``claude plugin update``) dies 'command not found' and fires
    a false failure alert. Mirror fleet_launch_path (lib-common), the PATH
    start-bot.sh exports, so a tool resolves identically under a timer as in a
    bot session (tests/test_claude_version.py pins the two), resolved at
    compose time: ``$HOME`` → the composing user's home; Homebrew → the host
    layout (claudlobby/_runtime_scripts/lib-common.sh detect_os — /opt/homebrew on Apple Silicon,
    /usr/local on Intel, absent off macOS). On Intel the Homebrew segment
    intentionally re-collides with the leading /usr/local/bin, matching
    fleet_launch_path's own duplication — a harmless, deliberate mirror.

    The selected release console directory comes first; ambient executables
    cannot override its CLI. Other tool directories preserve their ordering.
    """
    installation = paths.package.installation if paths is not None else None
    managed = None
    if installation is not None:
        from .standalone.installation import managed_browser_environment
        managed = managed_browser_environment(installation)
    home = Path(managed["HOME"]) if managed is not None else (account_home or Path.home())
    cli = selected_cli(installation=installation) if installation is not None else selected_cli()
    segments = [
        str(cli.parent),
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        f"{home}/.local/bin",
        f"{home}/.bun/bin",
        f"{home}/.npm-global/bin",
    ]
    if platform.system() == "Darwin":
        segments.append(
            "/opt/homebrew/bin" if Path("/opt/homebrew").is_dir() else "/usr/local/bin"
        )
    if managed is not None:
        # This directory contains only Python/Git/tmux/jq, never claude.
        segments.insert(1, managed["PATH"].split(":", 1)[0])
    return ":".join(segments)


def compose_systemd_unit(
    bot: BotConfig, fleet: FleetConfig, paths: Paths, *, boot_delay_s: int = 0
) -> str:
    """Thin wrapper: builds the spec, renders it. See `claudlobby/supervision.py`
    for the template text and the boundary this and `compose_launchd_plist`
    share (#1573, design doc §6.6) — every template value must come from the
    spec, never from `bot`/`fleet`/`paths` directly, which is why those three
    are read here and nowhere past `build_supervision_spec`."""
    spec = build_supervision_spec(bot, fleet, paths)
    return render_systemd_unit(spec, boot_delay_s=boot_delay_s)


def compose_launchd_plist(bot: BotConfig, fleet: FleetConfig, paths: Paths) -> str:
    """Thin wrapper: builds the spec, renders it. See `claudlobby/supervision.py`."""
    spec = build_supervision_spec(bot, fleet, paths)
    return render_launchd_plist(spec)


# ----------------------------------------------------------------------
# Skill symlinks
# ----------------------------------------------------------------------


def link_skills(bot: BotConfig, paths: Paths, log, *, skills: list[str]) -> None:
    """Symlink each skill into the bot's runtime .claude/skills/.

    Overlay-aware: looks in `local/<fleet>/library/skills/` first, then in
    public `library/skills/`.

    ``skills`` is KEYWORD-ONLY and REQUIRED — never defaulted to ``bot.skills``.
    Callers must pass the EFFECTIVE set (:func:`resolve_effective_skills`, spec
    §10): a default here is exactly how the linked set and the granted set
    (:func:`compose_settings_local`) would silently diverge again, which is the
    failure this resolver exists to prevent.

    Each skill entry can be:
      - `name`       — single skill at `skills/name/`
      - `dir/name`   — nested skill at `skills/dir/name/`
      - `dir/`       — folder expansion: every skill subdir under `skills/dir/`
                       (recursive; overlay wins per leaf name).

    Symlinks are created under the skill's leaf name in `.claude/skills/`
    (Claude Code looks up skills by directory name, not nested path).
    Collisions (two source dirs with the same leaf) are first-wins; the
    second is logged and skipped. A skill whose SKILL.md carries the library's
    neutral `model_tier:` or `context:` is copied instead, its SKILL.md
    translated for this bot's agent CLI (:func:`skill_text_for_bot`, #3312).
    """
    bot_skills_dir = paths.bot_runtime(bot.bot_id) / ".claude" / "skills"
    if bot_skills_dir.exists():
        for entry in bot_skills_dir.iterdir():
            if entry.is_symlink():
                entry.unlink()
            elif entry.is_dir():
                shutil.rmtree(entry)
    bot_skills_dir.mkdir(parents=True, exist_ok=True)
    for leaf, src in resolve_skill_sources(paths, skills, log).items():
        handed = translated_skill_md(src, bot, leaf, log=log)
        if handed is None:
            (bot_skills_dir / leaf).symlink_to(src.resolve())
            continue
        shutil.copytree(src.resolve(), bot_skills_dir / leaf, symlinks=True)
        (bot_skills_dir / leaf / "SKILL.md").write_text(handed)


def translated_skill_md(src: Path, bot: BotConfig, leaf: str, *, log=None) -> str | None:
    """*src*'s SKILL.md as *bot* is handed it, or None when the bot gets the
    library file unchanged (no SKILL.md, or nothing to translate). The read
    and translate step :func:`link_skills` and ``validate`` share."""
    try:
        text = (src / "SKILL.md").read_text()
    except FileNotFoundError:
        return None
    handed = skill_text_for_bot(text, bot, skill=leaf, log=log)
    return None if handed == text else handed


_NEUTRAL_SKILL_KEYS = ("model_tier", "context")
_PLAIN_YAML_SCALAR = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _tier_model(row, tier: str, bot_model) -> str | None:
    """The model a tier runs on for one bot: the row's model for the tier,
    unless the bot's own model ranks at or below it, when the bot keeps its
    own (a tier is a ceiling, never a floor). A model the row cannot rank (no
    model set, `default`, a name it does not know, a name with two families
    in it) takes the tier's model."""
    target = row["models"][tier]
    if target is None:
        return None

    def rank(model) -> int | None:
        name = str(model or "").strip().lower()
        hits = [i for i, family in enumerate(row["families"]) if family in name]
        return hits[0] if len(hits) == 1 else None

    own, ceiling = rank(bot_model), rank(target)
    if own is not None and ceiling is not None and own <= ceiling:
        return str(bot_model).strip()
    return target


def skill_text_for_bot(text: str, bot: BotConfig, *, skill: str, log=None) -> str:
    """The SKILL.md text a bot is handed, its library metadata translated (#3312).

    A library skill may say how heavy it is and where it runs, never which
    vendor model: ``model_tier:`` (light | strong) and ``context:`` (inline |
    fork). For a bot whose ``agent_cli`` is ``claude`` those lines become
    Claude Code's own frontmatter, written where they stood: ``model:`` from
    ``known_values.MODEL_TIER_TRANSLATIONS`` (never above the bot's own model,
    :func:`_tier_model`), and for a fork ``context: fork`` with ``background:
    false``, so the invoking turn waits for the fork's result and the fork
    keeps the full tool set. Every other byte is kept. An agent CLI whose row
    is inactive (codex, #2149) or missing gets the text as authored, and *log*
    (the install's, when given) says so once for the skill, since the bot then
    runs it inline on its own model. A skill without the
    neutral keys is returned unchanged; a value outside the vocabulary, or a
    neutral key beside the ``model:`` or ``background:`` it would write,
    raises ``ValueError`` naming the skill."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        return text
    close = next((i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") == "---"), None)
    if close is None:
        return text
    neutral = [i for i in range(1, close) if lines[i].split(":", 1)[0] in _NEUTRAL_SKILL_KEYS]
    if not neutral:
        return text
    where = f"skill {skill!r}"
    if any(not lines[i].split(":", 1)[1].strip() for i in neutral):
        raise ValueError(f"{where}: write model_tier and context as one-line values")
    fm, _body, err = _split_frontmatter(text)
    if err is not None:
        raise ValueError(f"{where}: {err}")
    tier, context = fm.get("model_tier"), fm.get("context", "inline")
    if "model_tier" in fm and tier not in LIBRARY_MODEL_TIERS:
        raise ValueError(f"{where}: model_tier {tier!r} is not one of {', '.join(LIBRARY_MODEL_TIERS)}")
    if context not in LIBRARY_SKILL_CONTEXTS:
        raise ValueError(f"{where}: context {context!r} is not one of {', '.join(LIBRARY_SKILL_CONTEXTS)}")
    clash = sorted({"model", "background"} & fm.keys())
    if clash:
        raise ValueError(
            f"{where}: {', '.join(clash)} beside model_tier/context; a library skill carries "
            "the neutral keys only, and core writes the agent CLI's own")
    row = MODEL_TIER_TRANSLATIONS.get(bot.agent_cli)
    if row is None or not row["active"]:
        if log is not None:
            log(f"  skill '{skill}': model_tier/context are not translated for agent_cli "
                f"'{bot.agent_cli}' yet (#3312); it runs as written, inline on the bot's own model")
        return text
    written = []
    model = _tier_model(row, tier, bot.model) if tier is not None else None
    if model is not None:
        written.append(f"model: {model if _PLAIN_YAML_SCALAR.fullmatch(model) else json.dumps(model)}\n")
    if context == "fork":
        written += ["context: fork\n", "background: false\n"]
    kept = [line for i, line in enumerate(lines[:close]) if i not in neutral]
    first = neutral[0]  # nothing before the first neutral line is dropped
    return "".join(kept[:first] + written + kept[first:] + lines[close:])


def resolve_skill_sources(paths: Paths, skills: list[str], log) -> dict[str, Path]:
    """Leaf name -> source dir for every entry of *skills*, the way
    :func:`link_skills` links them (first wins on a leaf collision, which is
    logged). One resolution for the linker and for the readers that must see
    the same files a bot is handed (the Layer 0b ``~/.env`` scan)."""
    linked: dict[str, Path] = {}  # leaf name → source dir, for collision detection

    def _add(leaf: str, src: Path) -> None:
        if leaf in linked:
            log(f"  skill '{leaf}' already linked from {linked[leaf]} — skipping {src}")
            return
        linked[leaf] = src

    for skill in skills:
        if skill.endswith("/"):
            dir_name = skill.rstrip("/")
            collected = paths.expand_skill_folder(dir_name)
            if not collected:
                log(f"  skill folder '{skill}' empty or missing — skipped")
                continue
            for leaf, src in collected.items():
                _add(leaf, src)
        else:
            src = paths.find_library_dir("skills", skill)
            if src is None:
                log(f"  skill '{skill}' missing — skipped")
                continue
            _add(src.name, src)
    return linked


def compose_fleet_ops_orientation(bot: BotConfig, fleet: FleetConfig, paths: Paths) -> str:
    """Load the effective guide as library prose, without frontmatter or grants."""
    skills = resolve_effective_skills(bot, fleet, paths,
                                      is_manager=bot.bot_id in fleet.manager_bots())
    source = resolve_skill_sources(paths, skills, _log.warning).get("fleet-ops")
    if source is None:
        raise ValueError("the universal fleet-ops skill is unavailable")
    item = load_library_item(source / "SKILL.md")
    if item is None or not item.body.strip():
        raise ValueError("the universal fleet-ops guide is empty")
    return item.body


def link_mounts(bot: BotConfig, bot_dir: Path, log) -> None:
    """Create symlinks for declared mounts.

    Each mount maps a local name to an absolute host path.
    Symlinks are placed under bot_dir/mounts/<name>.
    Stale symlinks (removed from config) are cleaned up.
    """
    mounts_dir = bot_dir / "mounts"
    mounts_dir.mkdir(exist_ok=True)

    # Clean stale symlinks
    for entry in mounts_dir.iterdir():
        if entry.is_symlink() and entry.name not in bot.mounts:
            entry.unlink()

    for name, target_path in resolve_mount_sources(bot, bot_dir, log).items():
        link = mounts_dir / name
        if link.is_symlink():
            if os.path.realpath(link) == os.path.realpath(target_path):
                continue
            link.unlink()
        link.symlink_to(target_path)


def resolve_mount_sources(bot: BotConfig, bot_dir: Path, log) -> dict[str, Path]:
    """Return allowed mount targets without changing links or creating directories."""
    sources: dict[str, Path] = {}
    for name, target in bot.mounts.items():
        try:
            target_path = Path(target).expanduser()
            resolved = target_path.resolve()
            if not resolved.is_relative_to(Path.home()) and not resolved.is_relative_to(
                bot_dir
            ):
                log(
                    f"  mount '{name}': target {target_path} escapes home and bot dir — skipping"
                )
                continue
        except (TypeError, ValueError, OSError, RuntimeError):
            # TypeError: no text, as after an empty `name:`. RuntimeError: links in a circle, or no such account behind a ~.
            log(f"  mount '{name}': could not resolve target {target} — skipping")
            continue
        link = bot_dir / "mounts" / name
        # os.path, because pathlib raises below a folder that can't be opened, and before Python 3.13 for links in a circle.
        if os.path.islink(link):
            if os.path.realpath(link) == os.path.realpath(target_path):
                sources[name] = target_path
                continue  # already correct
        elif os.path.exists(link):
            log(f"  mount '{name}': non-symlink already exists at {link} — skipping")
            continue
        if not os.path.exists(target_path):
            log(
                f"  mount '{name}' target does not exist: {target_path} — creating dangling symlink"
            )
        sources[name] = target_path
    return sources


# ----------------------------------------------------------------------
# Tools — composited scripts (library/tools/<name>/ → bot_dir/tools/)


@dataclass(frozen=True)
class RenderedFile:
    """One generated artifact's complete content and intended permission mode."""

    content: str
    mode: int = 0o644


def compose_tool_outputs(
    bot: BotConfig, fleet: FleetConfig, paths: Paths, bot_dir: Path
) -> dict[str, str]:
    """Render the bot's attached library tools → {target_filename: content}.

    Pure (no writes) so generate and diff share one implementation. Tool
    templates render with StrictUndefined — a missing/undeclared variable is
    a hard error, never a silently-empty executable. Params are compose-time
    structure; secrets never enter the context (rendered files are 0755 —
    tools read secrets from os.environ at runtime, declared in tool.yaml
    `env:`).
    """
    outputs: dict[str, str] = {}
    env = SandboxedEnvironment(
        undefined=jinja2.StrictUndefined, keep_trailing_newline=True
    )
    for entry in bot.tools:
        tool_dir = paths.find_library_dir("tools", entry.name)
        if tool_dir is None:
            raise ValueError(
                f"bot '{bot.bot_id}': tool '{entry.name}' not in any library/tools/"
            )
        manifest = tool_resolve.load_tool_manifest(tool_dir)
        template_path = tool_resolve.tool_template_path(tool_dir, manifest)
        target_name = tool_resolve.tool_target_name(template_path)
        if target_name in outputs:
            raise ValueError(
                f"bot '{bot.bot_id}': tools render duplicate target '{target_name}'"
            )
        params = tool_resolve.resolve_tool_params(
            entry.name, manifest, entry.params, bot.external_paths
        )
        context = tool_resolve.tool_context(
            params,
            bot_id=bot.bot_id,
            bot_name=bot.name,
            fleet_name=fleet.name,
            bot_dir=str(bot_dir),
            data_dir=str(bot_dir / "data"),
        )
        try:
            content = env.from_string(template_path.read_text()).render(context)
        except jinja2.exceptions.UndefinedError as e:
            raise ValueError(
                f"tool '{entry.name}': template references an "
                f"undeclared/unset variable — {e}"
            ) from None
        outputs[target_name] = content

    # Every bot's gh wrapper (#3405): the mention rule and a signature on what it
    # sends, and for an App bot the App's token, minted per call. Each must be
    # MECHANICAL, not remembered: a forgotten GH_TOKEN prefix on an App bot silently
    # rides the operator PAT otherwise (App-auth P3, #1283 R6). Composer-owned
    # content, like the gitconfig. A declared tool of either name gives way to it,
    # and `config validate` says so.
    if (line := github_login.named(bot)) is not None:
        outputs["gh"] = _GH_FIND.replace(_GH_KEEPS, _GH_IS_GIVEN) + github_login.gh_part(line, fleet.name) + _GH_RUN
    else:
        outputs["gh"] = _GH_FIND + (_GH_APP_MINT if bot.github_app else "") + _GH_RUN
    outputs[GITHUB_SIGNATURE_FILENAME] = json.dumps({
        "bot": bot.bot_id,
        "fleet": fleet.name,
        "name": commit_title(bot.bot_id, bot.name),
        "role": bot.role,
        **({"public_write_guard": True} if bot.public_write_guard else {}),
    }, indent=2, ensure_ascii=False) + "\n"
    return outputs


def _rendered_tools(outputs: dict[str, str]) -> dict[str, RenderedFile]:
    """Each tool with its mode: all are programs but the signature's data file."""
    return {name: RenderedFile(content, 0o644 if name == GITHUB_SIGNATURE_FILENAME else 0o755)
            for name, content in outputs.items()}


_GH_KEEPS = "# call keeps the login it would have without this file."
_GH_IS_GIVEN = "# call has the login that the bot's settings name, and no other."

# The composed tools/gh wrapper. Runtime-only logic (no Jinja): the native
# scripts resolve through $CLAUDLOBBY_NATIVE_DIR (exported in bot.conf). It
# starts no process to find the real gh or to choose a road.
_GH_FIND = """#!/bin/bash
# __MARK__ — do not hand-edit (the next host update replaces it).
# gh for this bot: what it sends gets the mention rule and its signature. Each
# call keeps the login it would have without this file.
set -euo pipefail
# The real gh, found on PATH at run time: the first gh that is not a claudlobby
# wrapper, told apart by the line above. A host that installs gh after the
# composition then works with no change, and a host without gh fails here,
# before an App bot spends a mint on a call that cannot run.
case "${BASH_SOURCE[0]}" in */*) _self_dir=${BASH_SOURCE[0]%/*} ;; *) _self_dir=. ;; esac
_real='' _rest="$PATH:"
while [ -n "$_rest" ]; do
    _dir=${_rest%%:*}
    _rest=${_rest#*:}
    [ -n "$_dir" ] && [ -f "$_dir/gh" ] && [ -x "$_dir/gh" ] || continue
    _head=''
    IFS= read -r -d '' -n 200 _head 2>/dev/null <"$_dir/gh" || true
    case "$_head" in *"__MARK__"*) continue ;; esac
    _real="$_dir/gh"
    break
done
if [ -z "$_real" ]; then
    printf 'gh (bot wrapper): no real gh on PATH beyond this wrapper\\n' >&2
    exit 127
fi
""".replace("__MARK__", tool_resolve.COMPOSED_MARK)

# Mint failure is LOUD (exit 1) — falling through to gh's own keychain auth
# would be the silent operator-identity substitution the helper's quit=1
# exists to stop, one surface over.
_GH_APP_MINT = """# The App identity, mechanically (App-auth P3). Mints per call (F5): the
# token dies in about an hour, so nothing is exported at boot.
if [ -z "${GH_TOKEN:-}${GITHUB_TOKEN:-}" ]; then
""" + textwrap.indent(github_login.mint(), "    ") + "fi\n"

# Straight to gh only what cannot carry text: a pr, issue or release verb that sends
# text only through a flag, given none of them; gh api with GET (the last method
# given), with no field, or a GraphQL query that names no mutation and reads no
# file. Anything else that may send text goes through gh-post.sh, which runs it as
# typed when it has nothing to do.
_GH_RUN = """# The road: through the signer when the command may send text, else straight to gh.
_group='' _sends='' _edit='' _text='' _fields='' _method='' _graphql='' _unsure='' _prev=''
for _arg in "$@"; do
    case "$_group:$_arg" in
    :pr | :issue | :release | :api) _group=$_arg ;;
    pr:create | pr:new | pr:comment | pr:review | issue:create | issue:new | issue:comment) _sends=1 ;;
    release:create | release:new) _sends=1 ;;
    pr:edit | pr:close | pr:reopen | pr:merge | pr:revert | issue:edit | issue:close | issue:reopen) _edit=1 ;;
    release:edit) _edit=1 ;;
    pr:--title* | pr:--body* | pr:--subject* | pr:--comment* | issue:--title* | issue:--body* | issue:--comment*) _text=1 ;;
    release:--title* | release:--notes*) _text=1 ;;
    pr:--* | issue:--* | release:--*) ;;
    pr:-*[tbFc]* | issue:-*[tbFc]* | release:-*[tnF]*) _text=1 ;;
    api:graphql) _graphql=1 ;;
    api:--input*) _fields=1 _unsure=1 ;;
    api:--field* | api:--raw-field*) _fields=1 ;;
    api:--method=*) _method=${_arg#--method=} ;;
    api:-X?*) _method=${_arg#-X} _method=${_method#=} ;;
    api:--*) ;;
    api:-*[fF]*) _fields=1 ;;
    esac
    case "$_group:$_prev" in api:-X | api:--method) _method=$_arg ;; esac
    case "$_group:$_arg" in api:*mutation* | api:*=@*) _unsure=1 ;; esac
    _prev=$_arg
done
_via=''
case "$_group" in
pr | issue | release) if [ -n "$_sends" ] || { [ -n "$_edit" ] && [ -n "$_text" ]; }; then _via=1; fi ;;
api)
    case "$_method" in [Gg][Ee][Tt]) _fields='' ;; esac
    if [ -n "$_fields" ] && { [ -z "$_graphql" ] || [ -n "$_unsure" ]; }; then _via=1; fi
    ;;
esac
if [ -n "$_via" ]; then
    if [ -x "${CLAUDLOBBY_NATIVE_DIR:-}/gh-post.sh" ]; then
        exec "$CLAUDLOBBY_NATIVE_DIR/gh-post.sh" "$_real" "$_self_dir" "$@"
    fi
    printf 'gh (bot wrapper): no gh-post.sh in CLAUDLOBBY_NATIVE_DIR, so this runs as typed, unsigned and unchecked for mentions\\n' >&2
fi
exec "$_real" "$@"
"""


def compose_tools(
    bot: BotConfig, fleet: FleetConfig, paths: Paths, bot_dir: Path
) -> None:
    """Write rendered tools into bot_dir/tools/ (0755) and reconcile.

    tools/ is compositor-owned like CLAUDE.md — never hand-edited. Files for
    detached tools are removed on every generate; a tool's runtime outputs
    (snapshots, ledgers) belong in data/, which this never touches.
    """
    _write_tool_outputs(bot_dir, _rendered_tools(compose_tool_outputs(bot, fleet, paths, bot_dir)))


def _write_tool_outputs(bot_dir: Path, outputs: dict[str, RenderedFile]) -> None:
    """Write and reconcile already-rendered tools; never render against a staging path."""
    tools_dir = bot_dir / "tools"
    if outputs:
        tools_dir.mkdir(exist_ok=True)
    for target_name, rendered in outputs.items():
        target = tools_dir / target_name
        target.write_text(rendered.content)
        target.chmod(rendered.mode)
    if tools_dir.is_dir():
        for existing in sorted(tools_dir.iterdir()):
            if existing.is_file() and existing.name not in outputs:
                existing.unlink()


# ----------------------------------------------------------------------
# Org structure
# ----------------------------------------------------------------------


def _compose_org_structure(bot: BotConfig, fleet: FleetConfig) -> str | None:
    """Name the fleet task owner; reporting metadata does not change routing."""

    def _ref(bot_id: str) -> str:
        b = fleet.bots.get(bot_id)
        if b and b.name != b.bot_id:
            return f"{b.name} (`{bot_id}`)"
        return bot_id

    lines = [f"- **Fleet manager:** {_ref(fleet.manager)} (routes fleet-owned work)."]
    if bot.reports_to:
        lines.append(f"- **Reports to (organizational):** {_ref(bot.reports_to)}")
    if bot.manages:
        lines.append("- **Direct reports (organizational):**")
        for mid in bot.manages:
            lines.append(f"  - {_ref(mid)}")

    # The names that a person typed. They come last and by their own rules: a name is any text on one line,
    # also in a file that nobody checked, and here it is a name and nothing else.
    said = [line for line in (
        name_line(f"You (`{bot.bot_id}`)", bot.display_name), name_line(f"This team (`{fleet.name}`)", fleet.display_name),
        *(name_line(f"`{bot_id}`", other.display_name) for bot_id, other in fleet.bots.items() if bot_id != bot.bot_id),
    ) if line]
    if said:
        lines.extend((NAMES_SAID, *said))
    return "\n".join(lines)


#: What stands above the names that a person typed.
NAMES_SAID = ("- **What people call you all:** People see the names below. Use them when you write to a person, "
              "and yours when you tell one who you are or sign a message: letter for letter, with every mark, "
              "also a dot at the end. The short ones stay for everything else: commands, files, "
              "messages between bots and anything on GitHub. A bot without a name below goes by its short one.")


def name_line(whose: str, name: str | None) -> str | None:
    """The line there for one typed name; None where nobody typed one, or nothing of it is left to say."""
    plain = _plain_name(name)
    return f"  - {whose}: {plain}" if plain else None


#: What means something in Markdown, in HTML or to Claude Code inside a line.
_NAME_SIGNS = frozenset("`*_~[]<>\\|@{};")


def _plain_name(name: str | None) -> str:
    """A typed name as plain words on one line: each sign of markup, line break or hidden character is a space.

    The joiners that emoji and some scripts need stay, wherever they stand."""
    kept = (" " if char in _NAME_SIGNS or has_hidden(f"a{char}a") else char for char in name or "")
    return " ".join("".join(kept).split())


# ----------------------------------------------------------------------
# Telegram access.json
# ----------------------------------------------------------------------


def compose_access_json(bot: BotConfig, fleet: FleetConfig) -> dict | None:
    """Generate Telegram channel access.json from fleet.yaml.

    Returns None if the bot has no telegram config. The generated config
    controls DM policy, group requireMention, and human allowlisting.

    Written to ~/.claude/channels/telegram-<handle>/access.json so the
    Telegram plugin picks up correct settings on first boot — preventing
    the default-config bug where requireMention defaults to false.
    """
    # DELIBERATELY the raw handle, not telegram_handle(bot) — do not "fix" this
    # to match the other three sites without reading #1107 first. Composing
    # access.json for a fleet that never had one is not additive: the reconcile
    # path below OVERWRITES groups.<chat_id>.requireMention from fleet config.
    # Measured on a live 9-bot fleet, applying the default here flipped the
    # manager's own group from requireMention:false to true — a manager that no
    # longer sees un-mentioned messages is a dispatch outage. Extending the
    # default here therefore needs each fleet's require_mention reconciled to
    # its live access.json FIRST. Tracked separately; the other sites only ever
    # add capability, which is why they lead and this one does not.
    if not bot.telegram or not bot.telegram.handle:
        return None

    chat_id = bot.telegram.chat_id or fleet.telegram_group_chat_id
    if not chat_id:
        return None

    access: dict = {
        "dmPolicy": "allowlist",
        "allowFrom": [],
        "groups": {
            chat_id: {
                "requireMention": bot.telegram.require_mention,
                "allowFrom": [],
            }
        },
        "pending": {},
    }

    if fleet.human_telegram_id:
        access["allowFrom"] = [fleet.human_telegram_id]

    return access


# ----------------------------------------------------------------------
# Integration resolution
# ----------------------------------------------------------------------


def default_roles(bot: BotConfig, fleet: FleetConfig, *, is_manager: bool) -> tuple[str, ...]:
    """The roles a bot holds for the defaults registry's role overlays: every
    manager, and the leaf managers among them (``defaults.DETECTABLE_ROLES``).
    ONE derivation for every entity type's overlay, so the protocols and
    skills defaults can never disagree about who is a manager."""
    return ((defaults.ROLE_MANAGER,) if is_manager else ()) + (
        (defaults.ROLE_LEAF_MANAGER,) if bot.bot_id in fleet.leaf_manager_bots() else ()
    )


def resolve_effective_protocols(
    bot: BotConfig, fleet: FleetConfig, paths: Paths, *, is_manager: bool
) -> list[str]:
    """The protocols a bot is ACTUALLY composed with: the declared list plus
    the system defaults that are available to this fleet (manager-role
    defaults only for a manager) and the ``requires.protocols`` entries of
    its effective integrations, then the fleet-fit exclusions applied to
    the FINAL list. ONE definition: the compose path and the plane's
    registry keyframe both call this, so what the registry records is what
    the bot runs with — a keyframe of the declared-only list read every
    default protocol as "unused" on every overlay fleet (#1405 gauntlet).

    The exclusions run OUTSIDE the defaults branch, because the hazard is
    the DECLARED half — which the availability gate never sees. Measured
    before that line existed: a vault-wired fleet declaring
    `shared-documentation` composed the hand-scan form, the vault form and
    the template's vault section — three `Shared Documentation` headings
    with opposite instructions (#1172 in a worse form). Opting out of the
    defaults must not re-admit a declared form that does not fit the fleet.
    """
    facts = defaults.Facts(
        shared_docs=paths.shared_docs is not None,
        vault_wired=bot_is_vault_wired(bot),
        telegram_channel=_has_telegram_channel(bot.channels),
    )
    protocol_names = list(bot.protocols)
    sd = fleet.system_defaults
    if sd.enabled and sd.protocols:
        roles = default_roles(bot, fleet, is_manager=is_manager)
        for name in defaults.resolve("protocols", roles):
            if defaults.available(name, facts) and name not in protocol_names:
                protocol_names.append(name)
    # An integration brings the protocols its ``requires.protocols`` names, so
    # one ``connectors:`` line equips them and deleting the line removes
    # them. They join before the exclusions, which apply to them as they do
    # to a declared protocol.
    for guide in connectors.guides(paths, resolve_effective_integrations(bot, paths)):
        for required in guide.requires.get("protocols", []):
            if required not in protocol_names:
                protocol_names.append(required)
    return defaults.resolve_exclusions(protocol_names, facts)


def resolve_effective_integrations(bot: BotConfig, paths: Paths) -> list[str]:
    """The entries of the bot's ``connectors`` that give it a guide, by name: ``name``, ``dir/name`` or ``dir/``."""
    return [entry.name for entry in bot.connectors if connectors.guides(paths, [entry.name])]


def resolve_effective_skills(
    bot: BotConfig, fleet: FleetConfig, paths: Paths, *, is_manager: bool
) -> list[str]:
    """The skills a bot is ACTUALLY composed with: declared, the universal
    ``fleet-ops`` guide, ``briefing`` when it equips a ``briefing:`` stanza,
    the registry's skill defaults for the bot's roles (``status`` for every
    manager, #2010) unless the fleet or the bot switched them off, and every
    ``requires.skills`` entry of its EFFECTIVE protocols and integrations
    (spec §10).

    ONE definition, for the reason ``resolve_effective_protocols`` states two
    functions up: the compose path, the validator, freshbox and the plane's
    registry keyframe all call this, so a required skill is linked, GRANTED and
    recorded as equipment rather than reading "unused" in the inventory (#1405).
    Declared entries keep their order and come first; a requirement already
    declared is not duplicated.
    """
    skills = list(bot.skills)
    # The operating guide is part of every bot's CLI surface, even when the
    # manifest disables optional system defaults. Explicit equipment stays
    # first and is never duplicated.
    if "fleet-ops" not in skills:
        skills.append("fleet-ops")
    # The stanza's timers fire /briefing into the bot's own session; without the
    # skill Claude Code rejects the command locally and the send reads OK (#1819).
    if bot.briefing and bot.briefing.slots and "briefing" not in skills:
        skills.append("briefing")
    sd = fleet.system_defaults
    if sd.enabled and sd.skills and bot.system_defaults.skills:
        # Gate each skill default on availability, as the protocol defaults are
        # (resolve_effective_protocols): a role default naming a skill the
        # library lacks must not compose, or it dangles and the validator flags
        # skill-missing (#2010 follow-up). `status` is available only where the
        # library provides it.
        facts = defaults.Facts(
            shared_docs=paths.shared_docs is not None,
            vault_wired=bot_is_vault_wired(bot),
            available_skills=frozenset(paths.expand_skill_folder("")),
            telegram_channel=_has_telegram_channel(bot.channels),
        )
        for name in defaults.resolve(
            "skills", default_roles(bot, fleet, is_manager=is_manager)
        ):
            if defaults.available(name, facts) and name not in skills:
                skills.append(name)
    protocol_names = resolve_effective_protocols(
        bot, fleet, paths, is_manager=is_manager
    )
    for requires in (
        *(requires for _name, requires in iter_library_requires(paths, "protocols", protocol_names)),
        *(g.requires for g in connectors.guides(paths, resolve_effective_integrations(bot, paths))),
    ):
        for required in requires.get("skills", []):
            if required not in skills:
                skills.append(required)
    return skills


# ----------------------------------------------------------------------
# CLAUDE.md composition (template-driven)
# ----------------------------------------------------------------------


def claude_md_items(
    bot: BotConfig, paths: Paths, ctx: dict[str, str], *, protocol_names: list[str]
) -> dict[str, list[LibraryItem]]:
    """The library items a bot's CLAUDE.md composes, by template slot, each
    expanded and carrying its ``source_path``. One definition for the render
    and for :func:`composed_text_sources`, so what the scan reads is what the
    bot is told."""

    def _items(names: list[str], kind: str) -> list[LibraryItem]:
        return [
            _expand_item(it, ctx)
            for it in load_library_items_overlay(names, paths, kind)
        ]

    return {
        "resources": _items(bot.resources, "resources"),
        # By name, so a guide that two entries name composes once.
        "integrations": [_expand_item(item, ctx) for item in {
            guide.name: guide.item
            for guide in connectors.guides(paths, resolve_effective_integrations(bot, paths))
        }.values()],
        "principles": _items(bot.principles, "principles"),
        "permissions": _items(bot.permissions, "permissions"),
        "protocols": _items(protocol_names, "protocols"),
        "guardrails": _items(bot.guardrails, "guardrails"),
        "lessons": _items(bot.lessons, "lessons"),
        "post_actions": _items(bot.post_actions, "post_actions"),
    }


def composed_text_sources(
    bot: BotConfig, fleet: FleetConfig, paths: Paths
) -> list[tuple[Path, str]]:
    """``(source file, text)`` for everything a bot is TOLD: the expertise,
    voice and library items its CLAUDE.md composes, the charter a manager
    composes, every markdown file of every skill it is linked and the shared
    partials beside those skills (the text a skill hands the model). Scripts
    are left out on purpose: the model runs a script, it does not retype its
    lines, and a deny rule never gates what a script does itself."""
    ctx = _bot_template_context(bot, fleet, paths)
    is_manager = bot.bot_id in fleet.manager_bots()
    out: list[tuple[Path, str]] = []
    seen: set[Path] = set()

    def _add_file(told: Path | None) -> None:
        if told is not None and told.is_file() and told not in seen:
            seen.add(told)
            try:
                out.append((told, paths.library_text(told)))
            except (OSError, UnicodeDecodeError):
                pass

    for area in bot.expertise:
        _add_file(paths.find_library_file("expertise", area, ".md"))
    if bot.voice:
        _add_file(paths.find_voice_file(bot.voice))
    protocol_names = resolve_effective_protocols(
        bot, fleet, paths, is_manager=is_manager
    )
    # The FILE, not the loaded body: a finding must point at the file's own
    # line, and the loader strips the frontmatter and the H1 above it.
    for items in claude_md_items(
        bot, paths, ctx, protocol_names=protocol_names
    ).values():
        for it in items:
            _add_file(it.source_path)
    if fleet.mission_file and is_manager:
        _add_file(paths.fleet_config_dir / fleet.mission_file)
    skills = resolve_effective_skills(bot, fleet, paths, is_manager=is_manager)
    for src in resolve_skill_sources(paths, skills, lambda _msg: None).values():
        for md in sorted(src.rglob("*.md")):
            _add_file(md)
    for partial in paths.skill_partials().values():
        _add_file(partial)
    return out


def compose_claude_md(bot: BotConfig, fleet: FleetConfig, paths: Paths,
                      fleet_ops_body: str | None = None) -> str:
    """Compose one bot's CLAUDE.md from expertise, voice, protocols, and guardrails; returns the markdown."""
    if fleet_ops_body is None:
        fleet_ops_body = compose_fleet_ops_orientation(bot, fleet, paths)
    return _compose_instructions(bot, fleet, paths, fleet_ops_body)


def _compose_instructions(bot: BotConfig, fleet: FleetConfig, paths: Paths,
                          fleet_ops_body: str) -> str:
    """Render all template slots using the selected bot's operating guide."""
    ctx = _bot_template_context(bot, fleet, paths)

    title_label, expertise_body = _compose_expertise(bot, paths, ctx)

    voice_item: LibraryItem | None = None
    if bot.voice:
        voice_path = paths.find_voice_file(bot.voice)
        if voice_path is None and not agent_cli.for_bot(bot).claude_compat:
            raise ValueError(f"bot {bot.bot_id!r}: missing voice {bot.voice!r}")
        if voice_path is not None:
            voice_item = load_voice(voice_path)
            if voice_item is not None:
                voice_item = _expand_item(voice_item, ctx)

    teams = fleet.teams_for_manager(bot.bot_id)
    org_structure = _compose_org_structure(bot, fleet)

    is_manager = bot.bot_id in fleet.manager_bots()
    # The role test compose_settings_local denies the sudo family on.
    privilege_runners = () if is_manager else PRIVILEGE_RUNNERS

    # INSTRUCT-tier protocol defaults, resolved from defaults.REGISTRY rather
    # than named here. This used to be a literal `append("shared-documentation")`
    # sitting downstream of the merge the registry feeds, which made it a default
    # no fleet could see and none could switch off (#1168 Phase 3, finding 1).
    #
    # Applied HERE and not in load_fleet's merge — where `guardrails` is applied
    # — because these entries are availability-gated on facts the config layer
    # never receives. Root mode has no shared docs, so an ungated default would
    # newly instruct every root-mode bot.
    #
    # `vault_wired` reads the same field `claude.md.j2` branches on, and the two
    # must not diverge on WHICH FORM a bot is told to use: divergence means the
    # vault section beside the hand-scan protocol, which is #1172. The template
    # carries the reciprocal note.
    #
    # They are NOT the same condition, deliberately. The template is
    # `vault else shared_docs`; this gate is `shared_docs and vault`. Root mode
    # plus a vault therefore composes the door section and no protocol — correct,
    # since root mode has no fleet doc tree, and stated here because a comment
    # claiming the two predicates are identical would mislead exactly when it
    # matters. `tests/test_shared_docs_default.py` pins the agreement on the
    # composed FILE rather than at the predicate, so it holds however either
    # side is spelled.
    protocol_names = resolve_effective_protocols(
        bot, fleet, paths, is_manager=is_manager)

    # Projects table composes for managers only (F6-style context budget:
    # workers resolve tiers from the bot.conf env map, not prose).
    projects = (
        sorted(fleet.projects.values(), key=lambda p: p.key) if is_manager else []
    )
    for p in projects:
        # Emit-time corruption backstop (validator owns the UX error): a
        # newline in a title would inject fake sections into the composed
        # instructions; a pipe breaks the table.
        if "\n" in p.title or "|" in p.title:
            raise ValueError(
                f"project '{p.key}': title contains newline or '|' — refusing "
                f"to render it into CLAUDE.md (run claudlobby config validate)"
            )

    # Fleet-mission extra content under the paragraph, decided in ONE place:
    # managers compose the full charter body (headings demoted, like every
    # composed library body); workers — and a manager whose charter file is
    # missing (validator already warned; benign absence) — get a pointer to
    # $FLEET_MISSION_FILE. None when no mission_file is configured.
    fleet_mission_extra = None
    if fleet.mission and "\n" in fleet.mission.strip():
        # Emit-time corruption backstop (validator owns the UX error): a
        # multi-line mission would inject sections into EVERY bot's
        # composed instructions.
        raise ValueError(
            "fleet.mission contains newlines — refusing to render it into "
            "CLAUDE.md (run claudlobby config validate)"
        )
    if fleet.mission_file:
        charter = paths.fleet_config_dir / fleet.mission_file
        if is_manager and charter.is_file():
            # Double demote: the body nests under the H2 "## Fleet Mission"
            # section, so the charter's own H1 must land at H3 (a single
            # demote would leave it an H2 sibling, escaping the section).
            fleet_mission_extra = _demote_headings(
                _demote_headings(charter.read_text())
            )
        else:
            fleet_mission_extra = (
                "Full charter: read $FLEET_MISSION_FILE when picking or "
                "prioritizing work."
            )

    env = _build_jinja_env(paths)
    template = env.get_template("claude.md.j2")
    rendered = template.render(
        cli=agent_cli.for_bot(bot),
        bot=bot,
        fleet=fleet,
        title_label=title_label,
        expertise_body=expertise_body,
        voice=voice_item,
        teams=teams,
        projects=projects,
        projects_derived=fleet.projects_derived,
        projects_sources=derived_project_sources(fleet.projects),
        projects_declared_source=declared_project_source(fleet.projects),
        fleet_mission_extra=fleet_mission_extra,
        org_structure=org_structure,
        privilege_runners=privilege_runners,
        fleet_ops_body=fleet_ops_body,
        shared_docs_path=str(paths.shared_docs) if paths.shared_docs else None,
        **claude_md_items(bot, paths, ctx, protocol_names=protocol_names),
    )
    # Collapse 3+ blank lines → 2 to keep output tidy.
    while "\n\n\n\n" in rendered:
        rendered = rendered.replace("\n\n\n\n", "\n\n\n")
    return rendered


# ----------------------------------------------------------------------
# Main entry: compose one bot
# ----------------------------------------------------------------------


def _compose_hooks(hooks: dict[str, list[dict[str, Any]]]) -> dict[str, list]:
    """Transform fleet.yaml hook entries into Claude Code settings.local.json format.

    Fleet.yaml uses a flat format per entry:
        {command: "script.sh", matcher: "Bash", timeout: 10}

    Claude Code expects nested matcher groups:
        [{matcher: "Bash", hooks: [{type: "command", command: "script.sh", timeout: 10}]}]

    Entries with the same matcher within one event are grouped together.
    """
    if not hooks:
        return {}
    out: dict[str, list] = {}
    for event, entries in hooks.items():
        if not entries:
            continue
        # Group entries by matcher value
        by_matcher: dict[str, list[dict]] = {}
        for entry in entries:
            matcher = entry.get("matcher", "")
            if matcher not in by_matcher:
                by_matcher[matcher] = []
            # Build the hook object — everything except "matcher" is a hook field
            hook = {k: v for k, v in entry.items() if k != "matcher"}
            if "type" not in hook:
                hook["type"] = "command"
            by_matcher[matcher].append(hook)
        # Build matcher groups
        groups = []
        for matcher, hook_list in by_matcher.items():
            group: dict[str, Any] = {"hooks": hook_list}
            if matcher:
                group["matcher"] = matcher
            groups.append(group)
        out[event] = groups
    return out


# --- #904 M1: the SessionStart boot brief (epic #1102 R3, locked fork R3-F1) --


# The platform default hook timeout is 600s; an explicit budget keeps a hung
# door from delaying context assembly for ten minutes. 10s is ~11x the measured
# warm floor; whether it survives host-reboot load is what the canary's
# per-boot hook p95 measures (R3-F1 correction: measure-then-gate — if p95
# approaches this, the held #1123 lazy-import branch lands before arming).
BRIEF_HOOK_TIMEOUT_S = 10

#: Seconds for the hook that notes which conversation a bot is in. It is a claudlobby command, so it can have to wait while
#: a change of a team puts its files in place. Cut off then, a bot that has just cleared its conversation would go back to
#: the one before at its next start.
_CAPTURE_HOOK_TIMEOUT_S = _SWAP_WAIT_S + 15

#: The heavy-job slot's PreToolUse hook (#1686), composed for a bot that set
#: `heavy_slot: true` and for no other. Its script and the wrapper it inserts
#: are the selected release's native code, like every other composed bot hook;
#: the slot itself is host state under the data root.
HEAVY_SLOT_HOOK = "$CLAUDLOBBY_NATIVE_DIR/heavy-slot-guard.sh"

#: The public-write guard's PreToolUse hook, composed for a bot that set
#: `public_write_guard: true` and for no other. It matches Bash and every
#: GitHub MCP tool. Its script and decider are the selected release's native
#: code; the host's list, its off switch and its cache are read per use.
PUBLIC_WRITE_GUARD_HOOK = "$CLAUDLOBBY_NATIVE_DIR/public-write-guard.sh"
PUBLIC_WRITE_GUARD_MATCHER = "Bash|mcp__.*github.*"


@functools.cache
def _brief_cli_probe(installation=None, source: Path | None = None) -> tuple[str | None, str]:
    """Certify and pin the selected release CLI, never a stale PATH entry."""
    try:
        exe = str(selected_cli(installation=installation) if installation is not None else selected_cli())
    except RuntimeError as exc:
        return None, str(exc)
    try:
        # Probe candidate code, but emit the stable destination. The active
        # installation may still be running the previous commit during render.
        argv = [exe, "brief", "--help"]
        if installation is not None:
            argv = [sys.executable, "-I", "-B", "-c",
                    "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
                    "runpy.run_module('claudlobby',run_name='__main__')",
                    str(source), "brief", "--help"]
        r = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"probing `claudlobby brief --help` failed: {e}"
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()
        return None, (
            tail[-1] if tail else f"`claudlobby brief --help` exited {r.returncode}"
        )
    if "--boot" not in r.stdout:
        return None, "installed `claudlobby brief` predates the --boot mode"
    return exe, ""


def _with_brief_boot_hook(
    hooks: dict[str, list[dict[str, Any]]],
    bot_id: str,
    exe: str,
    fleet: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return a copy of the flat fleet.yaml-shaped hooks with the boot-brief
    SessionStart entries appended (matchers ``startup`` and ``compact`` only —
    resume is #986's lane, /clear is deferred with an un-cut condition, and
    ``fork`` is excluded deliberately; fork R3-F1 rule 9).

    The command is fail-open BY SHAPE: the platform cannot let a SessionStart
    hook block the session, but a non-zero exit discards stdout — so the door
    failing must itself exit 0 with one line naming the door, or the boot
    carries nothing at all. `$?` expands at hook runtime, in the hook's shell.

    ``fleet`` is the overlay name for overlay-mode composes, None in root
    mode. It must be threaded into the command as the global ``--fleet``
    flag: fleet selection has no env or cwd fallback (#1197), so a flagless
    door on an overlay estate resolves root-mode and exits 1 on every boot.
    """
    # The EXECUTED path is the certified absolute exe (C2: hook context is not
    # a login shell, PATH frequently omits a venv/pipx install — see
    # _resolve_claudron_executable); the human-facing fallback text keeps the
    # bare name, since it is an instruction to a reader, not an invocation —
    # but both carry --fleet, or the instruction teaches a broken door (#1197).
    fleet_arg = f" --fleet {fleet}" if fleet else ""
    fallback = (
        f'echo "fleet-brief unavailable (rc $?) — '
        f'claudlobby{fleet_arg} brief --bot {bot_id} --startup-wait 120; '
        f'use a Bash tool timeout of 180000 ms for this one read"'
    )
    cmd = f"{exe}{fleet_arg} brief --bot {bot_id} --boot || {fallback}"
    out = {k: list(v) for k, v in hooks.items()}
    entries = out.setdefault("SessionStart", [])
    for matcher in ("startup", "compact"):
        entries.append(
            {"command": cmd, "matcher": matcher, "timeout": BRIEF_HOOK_TIMEOUT_S}
        )
    return out


def _with_heavy_slot_hook(
    hooks: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    """Return a copy of the flat fleet.yaml-shaped hooks with the heavy-job
    slot's PreToolUse entry appended, matcher ``Bash`` (#1686).

    Composed only for a bot whose ``heavy_slot`` is true: a composed hook is
    live on every bot the moment ``generate`` writes it (#1310), so composing
    it per bot is what makes the manifest key a canary, and a bot that did not
    opt in runs no process for it at all."""
    out = {k: list(v) for k, v in hooks.items()}
    out.setdefault("PreToolUse", []).append({"command": HEAVY_SLOT_HOOK, "matcher": "Bash"})
    return out


def _with_public_write_guard_hook(
    hooks: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    """Return a copy of the flat fleet.yaml-shaped hooks with the public-write
    guard's PreToolUse entry appended, matched on Bash and the GitHub MCP tools.

    Composed only for a bot whose ``public_write_guard`` is true, for the same
    reason as the heavy-job slot: a composed hook is live on every bot the
    moment ``generate`` writes it (#1310), so the manifest key is the canary."""
    out = {k: list(v) for k, v in hooks.items()}
    out.setdefault("PreToolUse", []).append(
        {"command": PUBLIC_WRITE_GUARD_HOOK, "matcher": PUBLIC_WRITE_GUARD_MATCHER})
    return out


# ----------------------------------------------------------------------
# Claudron session loop (L2) — engine hooks + narrow verb grants per vault-wired
# bot. The hook entries are a RENDERED COPY of a Claudron-owned contract surface
# (CLI_CONTRACT.md §Session-loop protocol, "The hook-settings snippet — normative
# shape"); tests/test_claudron_loop.py carries the required drift gate against the
# pinned engine's `claudron.hooks.settings_snippet()` (register rule R3).
# ----------------------------------------------------------------------

# Narrow, per-verb grants for the model-initiated CLI calls the loop enables (the
# query-before wedge; /claudna:capture shelling `claudron capture`). NEVER a
# Bash(claudron *) wildcard — that would grant the human-gated curation verbs
# (promote/plug/unplug/config/migrate; boundary spec §8) and defeat curation. The
# settings-installed hooks are harness-executed and pass through no permission
# check, so they need no grant; these cover only calls the model itself makes.
CLAUDRON_LOOP_GRANTS = [
    "Bash(claudron lookup *)",
    "Bash(claudron recall *)",
    "Bash(claudron capture *)",
    "Bash(claudron status *)",
]

# The three session-loop events → the engine's `hook <event>` dispatch verb.
_CLAUDRON_HOOK_EVENTS = {
    "SessionStart": "session-start",
    "PreCompact": "pre-compact",
    "SessionEnd": "session-end",
}


def bot_is_vault_wired(bot: BotConfig) -> bool:
    """Whether this bot reaches knowledge through a Claudron vault.

    Trivial, and it exists because its ABSENCE was the finding (#1172). Three
    places decide this one fact — `claude.md.j2`'s Shared Documentation branch,
    the `CLAUDRON_VAULT_PATH` export in `bot.conf`, and the availability gate on
    the `shared-documentation*` protocol defaults — and they must agree. When
    they disagree the bot is told to use the vault door AND to hand-scan the
    tree the door forbids opening, which is the defect this named the fix for.

    NOT `_session_loop_enabled`, which is a different question wearing a similar
    shape: that one is tri-state and an explicit `claudron_session_loop: false`
    wins over a wired vault. Gating the protocol on it would give a vault-wired
    bot with the session loop off `shared_docs and not vault_wired` — the
    HAND-SCAN form. That does not merely drop the vault protocol; it re-creates
    #1172 exactly, on the bots least likely to be looked at.
    """
    return bool(bot.claudron_vault_path)


def _session_loop_enabled(bot: BotConfig) -> bool:
    """Resolve the tri-state ``claudron_session_loop``: an explicit value wins;
    unset defaults True exactly when the bot is vault-wired.

    The fallback goes through ``bot_is_vault_wired`` so "exactly when the bot is
    vault-wired" is true by construction rather than by two copies of the same
    expression agreeing today. `validator.py` already resolves a vault a richer
    way (`detect_vault`); if that ever becomes the definition, this follows.
    """
    if bot.claudron_session_loop is not None:
        return bot.claudron_session_loop
    return bot_is_vault_wired(bot)


@functools.cache
def _resolve_claudron_executable() -> tuple[str, str | None]:
    """Absolute ``claudron`` path for the composed hook commands, resolved on the
    compose host. Returns ``(executable, warning)``.

    Hook context is not a login shell — PATH frequently omits a venv/pipx install
    — so an absolute path is the contract (C2). A bare-``claudron`` fallback is
    permitted only *with* a warning, because the loop would be wired-but-dead if
    PATH does not carry it at runtime. Resolution is `shutil.which` at compose
    time; we never shell out to ``claudron`` itself (composition must work on a
    CLI-less host).

    Cached: the executable's PATH location is host-invariant, so the per-bot
    compose loop resolves it once per process instead of re-walking PATH for
    every vault-wired bot. The caller emits the warning per bot, so operators
    still see which bots are affected.
    """
    resolved = shutil.which("claudron")
    if resolved:
        return resolved, None
    return (
        "claudron",
        "claudron is not on PATH at compose time — the session-loop hooks fall "
        "back to a bare 'claudron' command that may not resolve in hook context "
        "(hook PATH is not login-shell PATH). Install claudron on the compose/run "
        "host so the hook command resolves to an absolute executable.",
    )


def _claudron_hook_vault_root(bot: BotConfig, bot_dir: Path) -> str | None:
    """The absolute vault root a vault-wired bot's hook commands name, or None.

    ``~`` is expanded here because nothing downstream expands it: the engine
    reads the address as ``Path(hint).resolve()``, and a shell does not expand
    a quoted ``~``, so ``~/vault`` would name a directory called ``~`` under
    the hook's cwd. A relative path is anchored at the bot dir, where a
    session runs and so where its ``CLAUDRON_VAULT_PATH`` export resolves it.
    Symlinks are left to the engine, which resolves them at run time.
    """
    if not bot.claudron_vault_path:
        return None
    return str(bot_dir / Path(bot.claudron_vault_path).expanduser())


def claudron_session_loop_composed(bot: BotConfig, bot_dir: Path) -> bool:
    """Whether a compose adds the engine's session-loop hooks, its ``hook
    pre-compact`` among them, to this bot's settings (#1053).

    One test for the three places that state it: the hook merge in
    ``compose_settings_local``, ``CLAUDRON_SESSION_LOOP`` in ``bot.conf``, and
    ``bot show``'s ``precompact`` block. The loop resolves on and a vault root
    resolves; an explicit ``claudron_session_loop: true`` with no vault composes
    no hook, so it reads false here too.
    """
    return _session_loop_enabled(bot) and _claudron_hook_vault_root(bot, bot_dir) is not None


def _claudron_hook_entries(executable: str, vault_root: str) -> dict[str, list]:
    """The engine's session-loop hook entries in Claude Code settings shape.

    Emitted INLINE (never by shelling ``claudron hooks install``) so composition
    works on a CLI-less host. Byte-for-byte identical to the pinned engine's
    ``claudron.hooks.settings_snippet(executable, vault_root)["hooks"]`` — the
    parity gate in tests/test_claudron_loop.py enforces that.

    Each command names its vault with the global ``--vault``, ahead of the
    ``hook <event>`` identity suffix (Claudron #183): walk-up binds only a
    directory carrying ``.claudron-vault``, so an address is what makes the
    hook independent of the environment and cwd it was launched with. The
    root is shell-quoted, because Claude Code runs the command through a
    shell; the executable is not, as in the engine, which treats it as a
    command prefix.
    """
    prefix = f"{executable} --vault {shlex.quote(vault_root)}"
    return {
        event: [
            {
                "matcher": "",
                "hooks": [{"type": "command", "command": f"{prefix} hook {event_cmd}"}],
            }
        ]
        for event, event_cmd in _CLAUDRON_HOOK_EVENTS.items()
    }


def _is_claudron_hook_entry(group: dict, event_cmd: str) -> bool:
    """A claudron entry's identity is its ``hook <event>`` command SUFFIX, not the
    full string (mirrors the engine's ``merge_settings`` key). Keying on the full
    string would append a duplicate whenever the resolved executable or the
    bot's vault moved."""
    return any(
        str(h.get("command", "")).endswith(f"hook {event_cmd}")
        for h in (group.get("hooks") or [])
    )


def _merge_claudron_hooks(
    hooks: dict[str, list], executable: str, vault_root: str
) -> dict[str, list]:
    """Merge the engine's session-loop entries into a composed hooks block.

    Self-replacing per event (a stale claudron entry for the same event is
    dropped, so a moved executable path never accumulates) while foreign entries
    — a fleet's own SessionStart hook, say — are preserved. Mirrors the engine's
    ``claudron.hooks.merge_settings`` so an engine-installed loop and a
    composer-installed loop converge on the same file. Idempotent.
    """
    merged = dict(hooks)
    for event, entries in _claudron_hook_entries(executable, vault_root).items():
        event_cmd = _CLAUDRON_HOOK_EVENTS[event]
        kept = [
            g
            for g in (merged.get(event) or [])
            if not _is_claudron_hook_entry(g, event_cmd)
        ]
        merged[event] = kept + entries
    return merged


_TELEGRAM_PLUGIN_TOOLS = [
    "mcp__plugin_telegram_telegram__reply",
    "mcp__plugin_telegram_telegram__edit_message",
    "mcp__plugin_telegram_telegram__react",
    "mcp__plugin_telegram_telegram__download_attachment",
]


def _resolve_channel_permissions(bot: BotConfig) -> list[str]:
    """Auto-derive tool permissions from configured channels.

    Keyed off the CHANNEL, not the handle: the precondition for granting the
    Telegram plugin tools is that the plugin is loaded, which is what `channels`
    says. Gating on the handle field was wrong in both directions — it granted
    nothing to a fleet using the documented handle default (these tools reached
    zero bots, masked only by permission-mode auto), and it would over-grant to
    a bot that keeps a declared handle while turning its channel off.
    """
    tools: list[str] = []
    if _has_telegram_channel(bot.channels):
        tools.extend(_TELEGRAM_PLUGIN_TOOLS)
    return tools


def _configured_resume_command(bot: BotConfig) -> str:
    """Authored command, not runtime discovery; preserve explicit empty."""
    return bot.env.get("SESSION_RESUME_COMMAND", DEFAULT_SESSION_RESUME_COMMAND)


def _resolve_resume_permission(bot: BotConfig, fleet: FleetConfig, paths: Paths,
                               effective_skills: list[str]) -> list[str]:
    """Grant only the configured entry's whole Skill invocation.

    Equipment is authored here; installed/callable proof remains the runtime
    capability owner's job. No .env/account reads or native permission matcher.
    A runtime-only override needs its own explicit tool_permissions.allow.
    """
    first = _configured_resume_command(bot).partition(" ")[0]
    if not re.fullmatch(r"/[A-Za-z0-9_-]+(?::[A-Za-z0-9_-]+)?", first):
        return []
    name = first[1:]
    if ":" in name:
        plugin = name.split(":", 1)[0]
        selected = set(fleet.plugins.required) | set(_channel_plugins(bot.channels))
        if not any(ref.split("@", 1)[0] == plugin for ref in selected):
            return []
    elif name not in resolve_skill_sources(paths, effective_skills, _log.warning):
        return []
    return [f"Skill({name})"]


def _resolve_skill_permissions(skills: list[str]) -> list[str]:
    """Auto-derive Skill() permission patterns from a resolved skill list.

    Each skill needs both Skill(<name>) and Skill(<name>:*) for full operation.
    Takes the EFFECTIVE skill list (:func:`resolve_effective_skills`), never
    ``bot.skills`` directly — a required-but-undeclared skill must be granted
    exactly like a declared one, or it is linked but not usable (cycle-1 B8).
    """
    patterns: list[str] = []
    for skill in skills:
        patterns.append(f"Skill({skill})")
        patterns.append(f"Skill({skill}:*)")
    return patterns


def _resolve_skill_grants(
    skills: list[str], paths: Paths, key: str = "tool_grants"
) -> list[str]:
    """Additive ``tool_grants`` declared by the resolved skill list (F2/F6).

    :func:`_resolve_skill_permissions` grants only ``Skill(<name>)`` invocation;
    a skill's ``SKILL.md`` separately declares the ``Bash(...)`` / ``mcp__...`` /
    bare tools its body actually runs. This resolves those additive grants —
    folder entries (``dir/``) expanded to every member — so a skill ships
    self-contained with the tools it needs. Joins integrations on the additive
    ``tool_grants`` path; de-duplication against the allow list happens in
    :func:`compose_settings_local`. Takes the EFFECTIVE skill list
    (:func:`resolve_effective_skills`), never ``bot.skills`` directly — same
    reason as :func:`_resolve_skill_permissions`. ``key`` reads the skills'
    ``ask_grants`` or ``deny_grants`` instead (#2476).
    """
    return [
        grant
        for _name, grants in iter_skill_grants(paths, skills, key=key)
        for grant in grants
    ]


def _resolve_fleet_ops_grants(bot: BotConfig, fleet: FleetConfig) -> list[str]:
    """Narrow work and lifecycle grants for the selected bot's fleet role.

    The CLI resolves generated bot origin and task ownership; these exact
    command prefixes do not grant an explicit ``--fleet`` target, a host verb,
    or a general shell. Keep this named resolver visible to freshbox's
    independent source audit, rather than adding grants only at compose time.
    """
    grants = [
        "Bash(claudlobby --json config validate)",
        "Bash(claudlobby --json task admit *)",
        "Bash(claudlobby --json assignment accept *)",
        "Bash(claudlobby --json assignment progress *)",
        "Bash(claudlobby --json assignment block *)",
        "Bash(claudlobby --json assignment return *)",
        "Bash(claudlobby --json assignment complete *)",
        "Bash(claudlobby --json assignment fail *)",
        "Bash(claudlobby --json workstream list)",
        "Bash(claudlobby --json workstream show *)",
    ]
    if bot.bot_id in fleet.manager_bots():
        grants.extend((
            "Bash(claudlobby --json task assign *)",
            "Bash(claudlobby --json assignment deliver *)",
            "Bash(claudlobby --json task withdraw *)",
            "Bash(claudlobby --json task reassign *)",
            "Bash(claudlobby --json assignment reschedule *)",
            "Bash(claudlobby --json task escalate *)",
            "Bash(claudlobby --json task question show *)",
            "Bash(claudlobby --json task question withdraw *)",
            "Bash(claudlobby --json task nudge *)",
            "Bash(claudlobby --json task move *)",
            "Bash(claudlobby --json workstream open *)",
            "Bash(claudlobby --json workstream progress *)",
            "Bash(claudlobby --json workstream renew *)",
            "Bash(claudlobby --json workstream block *)",
            "Bash(claudlobby --json workstream unblock *)",
            "Bash(claudlobby --json workstream close *)",
            "Bash(claudlobby --json workstream prune *)",
        ))
    if bot.bot_id == fleet.manager:
        grants.append("Bash(claudlobby --json fleet reload)")
        grants.append("Bash(claudlobby --json fleet pulse)")
        grants.append("Bash(claudlobby --json event list)")
        grants.append("Bash(claudlobby --json event list *)")
        grants.append("Bash(claudlobby --json event show *)")
        grants.append("Bash(claudlobby --json fleet logs)")
        grants.append("Bash(claudlobby --json fleet logs --lines *)")
        grants.append("Bash(claudlobby --json fleet notify --level * --event * --message *)")
        for verb in ("start", "stop", "restart"):
            grants.append(f"Bash(claudlobby --json fleet {verb} --workers)")
        grants.append("Bash(claudlobby --json fleet stop --workers --now)")
        grants.append("Bash(claudlobby --json fleet stop --workers --cancel)")
        # The public lifecycle guard admits only this exact manager operating
        # another declared bot. Enumerate targets to avoid a wildcard mutation.
        for target in fleet.bots:
            if target == bot.bot_id:
                continue
            grants.append(f"Bash(claudlobby --json bot session {target})")
            grants.append(f"Bash(claudlobby --json bot logs {target})")
            grants.append(f"Bash(claudlobby --json bot logs {target} --lines *)")
            grants.append(f"Bash(claudlobby --json bot handoff {target})")
            grants.append(f"Bash(claudlobby --json bot handoff {target} --check)")
            grants.append(f"Bash(claudlobby --json bot interrupt {target})")
            grants.append(f"Bash(claudlobby --json bot compact {target})")
            for verb in ("start", "stop", "restart"):
                grants.append(f"Bash(claudlobby --json bot {verb} {target})")
            grants.append(f"Bash(claudlobby --json bot stop {target} --reason *)")
            grants.append(f"Bash(claudlobby --json bot stop {target} --now)")
            grants.append(f"Bash(claudlobby --json bot stop {target} --now --reason *)")
            grants.append(f"Bash(claudlobby --json bot stop {target} --cancel)")
            grants.append(f"Bash(claudlobby --json bot restart {target} --ceiling *)")
            grants.append(f"Bash(claudlobby --json bot restart {target} --fresh)")
    # Any generated bot can request only its own restart: continuing its session,
    # or into a fresh one that resumes from its saved handoff (#2696), and only its
    # own compaction, which records a request and types nothing (#1053).
    grants.append(f"Bash(claudlobby --json bot session {bot.bot_id})")
    grants.append(f"Bash(claudlobby --json bot logs {bot.bot_id})")
    grants.append(f"Bash(claudlobby --json bot logs {bot.bot_id} --lines *)")
    grants.append(f"Bash(claudlobby --json bot restart {bot.bot_id})")
    grants.append(f"Bash(claudlobby --json bot restart {bot.bot_id} --fresh)")
    grants.append(f"Bash(claudlobby --json bot compact {bot.bot_id} --request-id *)")
    return grants


# Full tool set an ``allow_all`` permission profile expands to.
ALL_TOOLS = [
    "Read",
    "Write",
    "Edit",
    "Bash",
    "Agent",
    "Grep",
    "Glob",
    "WebFetch",
    "WebSearch",
    "NotebookEdit",
]


def _append_unique(target: list[str], items: Iterable[str]) -> None:
    """Append each item to ``target`` in order, skipping ones already present.

    The composed allow/deny lists are order-preserving de-duplicated unions;
    this is the single expression of that idiom across the permission layers.
    """
    for item in items:
        if item not in target:
            target.append(item)


def _merge_permission_profiles(
    profiles: Iterable[ExpertisePermissions | None],
) -> tuple[list[str], list[str]]:
    """Fold deny-capable permission profiles into (allow, deny) pattern lists.

    Shared by expertise and guardrail resolution — both declare the same
    deny-capable ``permissions:{}`` schema (F2). ``allow`` and ``deny`` are
    unioned across profiles, ``allow_all`` expands to :data:`ALL_TOOLS`,
    ``bash_allow`` entries become ``Bash(<cmd> *)`` allows, and deny wins over
    allow within the merged set (CC also enforces deny-wins at runtime across
    layers). ``None`` profiles (prose-only sources) are skipped.
    """
    merged_allow: list[str] = []
    merged_deny: list[str] = []
    merged_bash: list[str] = []
    has_allow_all = False

    for p in profiles:
        if p is None:
            continue
        if p.allow_all:
            has_allow_all = True
        _append_unique(merged_allow, p.allow)
        _append_unique(merged_deny, p.deny)
        _append_unique(merged_bash, p.bash_allow)

    if has_allow_all:
        _append_unique(merged_allow, ALL_TOOLS)

    # Deny wins within the merged set.
    merged_allow = [t for t in merged_allow if t not in merged_deny]

    allow_patterns = list(merged_allow)
    for cmd in merged_bash:
        allow_patterns.append(f"Bash({cmd} *)")
    return allow_patterns, list(merged_deny)


def _resolve_expertise_permissions(
    bot: BotConfig,
    paths: Paths,
) -> tuple[list[str], list[str]]:
    """Merge permission profiles from all expertise files for a bot.

    Returns (allow_patterns, deny_patterns) — see :func:`_merge_permission_profiles`
    for the fold semantics (allow/deny union, allow_all expansion, bash_allow,
    deny-wins).
    """
    profiles: list[ExpertisePermissions | None] = []
    for area in bot.expertise:
        path = paths.find_library_file("expertise", area, ".md")
        if path is None:
            continue
        item = parse_expertise_file(path)
        if item is None:
            continue
        profiles.append(item.permissions)
    return _merge_permission_profiles(profiles)


def _resolve_guardrail_permissions(
    bot: BotConfig,
    paths: Paths,
) -> tuple[list[str], list[str]]:
    """Merge deny-capable ``permissions:{}`` blocks from the bot's guardrails (F2).

    Guardrails share the expertise permission schema; a guardrail typically
    declares only ``deny`` (a safety rule). Prose-only guardrails contribute
    nothing. Folder entries (``dir/``) are expanded so nested guardrails are not
    silently skipped. Joins expertise on the deny-capable ``permissions:{}`` path.
    """
    profiles = [
        perms for _name, perms in iter_guardrail_permissions(paths, bot.guardrails)
    ]
    return _merge_permission_profiles(profiles)


# Minimal base tools every bot needs for read-only operation.
# Expertise profiles add Write, Edit, Bash, etc. in Phase 2.
BASE_TOOLS = ["Read", "Grep", "Glob"]


#: The sudo family, which a worker may not run and its fleet manager may: a
#: worker's settings deny each command (``WORKER_SUDO_DENY``), and its
#: CLAUDE.md names them with what to do when the deny refuses one.
PRIVILEGE_RUNNERS = ("sudo", "sudoedit", "su", "pkexec", "doas", "run0")

#: The sudo family a worker's settings deny, each command by bare name and by
#: absolute path. A guard rail, not a wall: the routes it cannot see are in
#: ``documentation/decisions/permissions-model.md`` (Workers' privilege denies).
WORKER_SUDO_DENY = tuple(
    f"Bash({prefix}{name} *)"
    for name in PRIVILEGE_RUNNERS
    for prefix in ("", "/usr/bin/", "/bin/")
)


def _assert_grant_superset(bot_id: str, legacy: list[str], new: list[str]) -> None:
    """Fail generation unless the new integration ``tool_grants`` cover every legacy grant.

    The migration keeps both grant sources live (see :func:`compose_settings_local`),
    so no live grant can vanish mid-window even if the new resolver has an edge bug.
    This gate proves the *stronger* property the ``_permissions_contract`` cut depends
    on: the new :func:`_resolve_integration_grants` output alone is already a superset
    of :func:`_resolve_mcp_permissions`. Compared as normalized sets (order-independent)
    and raised before any settings.local.json is written.
    """
    missing = sorted(set(legacy) - set(new))
    if missing:
        raise ValueError(
            f"bot {bot_id!r}: integration tool_grants would drop legacy MCP grants "
            f"{missing} — every fragment-backed mcp entry needs a paired integration "
            "file whose tool_grants cover it before the _permissions_contract cut."
        )


# Operator-only doors, destructive or deciding for a human, are never bot
# equipment. These narrow command denies catch ordinary direct invocations
# before the CLI guard; native ancestry still supplies the selected-host
# accidental-context check. A bot's own permission verbs (request, check,
# show) stay reachable.
OPERATOR_ONLY_DENY = (
    "Bash(claudlobby bot remove *)", "Bash(claudlobby * bot remove *)",
    "Bash(claudlobby fleet move *)", "Bash(claudlobby * fleet move *)",
    "Bash(claudlobby host job run *)", "Bash(claudlobby * host job run *)",
    "Bash(claudlobby host repos pull *)", "Bash(claudlobby * host repos pull *)",
    "Bash(claudlobby host channels approve*)", "Bash(claudlobby * host channels approve*)",
    "Bash(claudlobby host owner *)", "Bash(claudlobby * host owner *)",
    "Bash(claudlobby task permission approve*)", "Bash(claudlobby * task permission approve*)",
    "Bash(claudlobby task permission decline*)", "Bash(claudlobby * task permission decline*)",
    "Bash(claudlobby task permission revoke*)", "Bash(claudlobby * task permission revoke*)",
    "Bash(claudlobby task question answer*)", "Bash(claudlobby * task question answer*)",
)


def resolve_tool_permissions(bot: BotConfig, fleet: FleetConfig, paths: Paths, *,
                             effective_skills: list[str] | None = None, published=None) -> dict[str, list[str]]:
    """Resolve the shared grant layers before translating to a CLI's enforcement mechanisms."""
    # Build permissions block — layered composition
    deny_patterns = list(OPERATOR_ONLY_DENY)

    # Workers may not raise their own privileges; the fleet manager may.
    is_manager = bot.bot_id in fleet.manager_bots()
    if not is_manager:
        deny_patterns.extend(WORKER_SUDO_DENY)

    # Layer 0: Sibling isolation — deny reading OR mutating another bot's runtime
    # dir. Two rules, both DOUBLE-slash, and every part of that shape is a fix
    # for a measured defect (#1312, #873).
    #
    # WHY `//` (#1312). A permission-rule path with a SINGLE leading slash anchors
    # at the SETTINGS SOURCE, not the filesystem root — so an absolute path names
    # a directory that never exists and the rule is inert. Measured directly in a
    # scratch project with a trust seed and a no-rule control:
    #
    #   Read(/target/**)      vs  <project>/target/inside.txt  -> BLOCKED
    #       ^ the mechanism: a bare /path really is project-relative
    #   Read(/abs/target/**)  vs  /abs/target/secret.txt       -> NOT blocked
    #   Read(//abs/target/**) vs  /abs/target/secret.txt       -> BLOCKED
    #   Read(//abs/target/**) vs  /abs/target/nested/deep.txt  -> BLOCKED
    #
    # WHY NO `Write(...)` (#873). Claude Code accepts a Write(path) rule and never
    # consults it — file permission checks read Read and Edit only, and it says so
    # in a warning on every boot, once per sibling. Dropping it removes N-1
    # warnings per bot per boot and loses no enforcement: Edit rules cover every
    # file-editing tool, Write included.
    #
    # WHAT #873's "isolation is intact" GOT HALF RIGHT, measured: bare-absolute
    # EDIT is NOT inert — it blocks (twice, with a no-rule control proving the rule
    # caused it, not a workspace boundary). So on a trusted workspace the integrity
    # half held all along via the Edit rule; it was the confidentiality half that
    # was missing, because bare-absolute Read is inert. Read and Edit do not
    # resolve a bare-absolute path the same way.
    siblings = [bid for bid in fleet.bots if bid != bot.bot_id]
    for sibling in siblings:
        sibling_dir = str(paths.bot_runtime(sibling))
        deny_patterns.extend(
            (
                f"Read(/{sibling_dir}/**)",
                f"Edit(/{sibling_dir}/**)",
            )
        )
    # What bots left behind when they were taken off a team, on every team's bots.
    deny_patterns.extend(left_rules(paths.root))

    # Layer 0b: shared-config isolation (#1665), OPT-IN per bot. The bot dir
    # Layer 0 names is not where most cross-bot content lives: transcripts,
    # the prompt history, the credential, the account config, the .env tiers,
    # the install's code and the shared settings surfaces do. isolation.py
    # derives the rules and states their bound: they gate Claude's own tool
    # calls, never a process, so they reduce accidental reads and are not
    # confidentiality. Every note is a place the set falls short, said here
    # on every generate and by freshbox and validate.
    if bot.isolation.shared_config:
        from .isolation import host_roster, layer0b

        roster = host_roster(fleet, paths, home=Path.home(), published=published)
        result = layer0b(bot, fleet, paths, roster=roster)
        for note in result.notes:
            _log.warning("bot %s: Layer 0b: %s", bot.bot_id, note)
        _append_unique(deny_patterns, result.deny)

    # Layer 0c: git projects. Only the lead runs `project merge`, and no bot
    # changes a shared repository by hand; guards against mistakes only, since
    # every bot runs as the same account (git_projects.deny_rules).
    if bot.projects:
        from .git_projects import deny_rules

        _append_unique(deny_patterns, deny_rules(bot.projects, lead=bot.bot_id == fleet.manager))

    # Layer 1: Guardrail permissions (deny-capable safety rules; shared expertise
    # schema). Guardrails are usually deny-only; their rare allows join Layer 2.
    guardrail_allow, guardrail_deny = _resolve_guardrail_permissions(bot, paths)
    deny_patterns.extend(guardrail_deny)

    # Layer 2: Expertise permissions (from library/expertise/ frontmatter)
    expertise_allow, expertise_deny = _resolve_expertise_permissions(bot, paths)
    deny_patterns.extend(expertise_deny)

    # Layer 7: Bot-level deny (from fleet.yaml tools.deny) — wins over everything
    for tool in bot.tool_permissions.deny:
        deny_patterns.append(tool)

    # Build allow list: layers 2-7
    allow_patterns: list[str] = []

    # Layer 2: Expertise allow (plain tool names + bash command patterns)
    allow_patterns.extend(expertise_allow)

    # Layer 1: Guardrail allow (rare — guardrails are usually deny-only)
    _append_unique(allow_patterns, guardrail_allow)

    # Layer 3: MCP tool grants — union of the legacy fragment _permissions_contract
    # resolver and the new integration tool_grants resolver. Both stay live through
    # the migration window (belt-and-suspenders — no live grant can vanish even if the
    # new resolver has an edge bug). _assert_grant_superset proves the new resolver
    # alone already covers legacy, the precondition for cutting _permissions_contract.
    legacy_grants = _resolve_mcp_permissions(bot, paths)
    integration_grants = _resolve_integration_grants(bot, paths)
    # A deprecated fragment keeps granting its reads from its own contract until it
    # is removed, and no integration is meant to cover them, so the gate skips it.
    deprecated = tuple(
        f"mcp__{entry.output_name(instance)}__"
        for entry, server in connectors.wired(paths, bot.connectors)
        if server.deprecated is not None
        for instance in entry.instances
    )
    _assert_grant_superset(
        bot.bot_id,
        [g for g in legacy_grants if not g.startswith(deprecated)],
        integration_grants,
    )
    _append_unique(allow_patterns, (*legacy_grants, *integration_grants))

    # Layer 4: Channel/plugin tools (auto-derived from config)
    allow_patterns.extend(_resolve_channel_permissions(bot))

    # Layer 5: Skill patterns (auto-derived from the EFFECTIVE skill set —
    # declared, plus every requires.skills entry of the bot's effective
    # protocols and integrations, spec §10 — computed once and shared with
    # layer 5b so a required skill is granted exactly like a declared one,
    # never only linked (cycle-1 B8)).
    if effective_skills is None:
        effective_skills = resolve_effective_skills(bot, fleet, paths, is_manager=is_manager)
    allow_patterns.extend(_resolve_skill_permissions(effective_skills))
    _append_unique(allow_patterns, _resolve_resume_permission(bot, fleet, paths, effective_skills))

    # Layer 5b: Skill tool_grants — the Bash/mcp/bare tools a skill body actually
    # runs, declared on its SKILL.md (F2/F6). Joins integration grants on the
    # additive path; Skill(<name>) above only grants invocation.
    _append_unique(allow_patterns, _resolve_skill_grants(effective_skills, paths))
    _append_unique(allow_patterns, _resolve_fleet_ops_grants(bot, fleet))

    # Layer 5c: Claudron session-loop verb grants (L2) — the NARROW allowlist for
    # the model-initiated CLI calls the loop enables (query wedge, /claudna:capture).
    # Never a Bash(claudron *) wildcard (see CLAUDRON_LOOP_GRANTS). Gated on the
    # same switch as the hooks below, so `claudron_session_loop: false` composes
    # neither — a clean, single off-switch for a bot's Claudron loop wiring.
    if _session_loop_enabled(bot):
        _append_unique(allow_patterns, CLAUDRON_LOOP_GRANTS)

    # Union-layer write guardrail: with every library-derived layer accumulated
    # (and before the operator's tool_permissions.allow escape hatch below), nothing may
    # cover a non-read tool of a read-only-contracted server (#661).
    _assert_no_write_autoallows(bot, paths, allow_patterns)

    # Layer 6/7: Explicit tool_permissions.allow from fleet defaults + bot config
    _append_unique(allow_patterns, bot.tool_permissions.allow)

    # Bot-level deny wins over all allow layers
    bot_deny_plain = set(bot.tool_permissions.deny)
    allow_patterns = [p for p in allow_patterns if p not in bot_deny_plain]

    # Ask and deny rules that skills and integrations declare (#2476). An ask
    # rule prompts in every permission mode, auto included, even where an allow
    # rule also matches, so no library grant can allow what a source asks about.
    # The fleet grants an asked rule by naming it, exactly, under
    # tool_permissions.allow, which drops it from the ask list. A list that would
    # not compose as written raises ValueError naming its source
    # (loader._read_tool_grants), so no rule of it reaches the settings.
    fleet_allow = set(bot.tool_permissions.allow)
    ask_patterns: list[str] = []
    _append_unique(
        ask_patterns, _resolve_skill_grants(effective_skills, paths, key="ask_grants")
    )
    _append_unique(ask_patterns, _resolve_integration_rules(bot, paths, "ask_grants"))
    ask_patterns = [p for p in ask_patterns if p not in fleet_allow]
    _append_unique(
        deny_patterns, _resolve_skill_grants(effective_skills, paths, key="deny_grants")
    )
    _append_unique(deny_patterns, _resolve_integration_rules(bot, paths, "deny_grants"))

    # Ensure base tools are present whenever allow list is non-empty
    # (allow lists union with the shared global; these keep basic access without relying on it)
    if allow_patterns:
        for t in BASE_TOOLS:
            if t not in allow_patterns and t not in bot_deny_plain:
                allow_patterns.insert(0, t)

    # L1 source guard (#702) — an ALLOW grant carrying an absolute path must
    # anchor it (${FLEET_ROOT}/…) or declare it (external_paths), same as any
    # other source value: granting access to a raw absolute is the self-containment
    # violation (it dangles the moment the fleet runs elsewhere). An ASK rule is
    # held to the same line (#2476): one that dangles stops matching, and the
    # command it gated then runs unasked, by the classifier in auto. Deny grants are
    # restrictions, not wiring-to-a-path, so they are not classified — which also
    # sidesteps the composer-derived sibling-isolation denies above (a resolved
    # absolute the composer emits, never a source). No composer-derived allow layer
    # emits an absolute, so every flagged allow traces to a real source. Fires
    # before the settings file is written; the whole-bot no-partial-output
    # guarantee is the dataclass+fragment gate before mkdir, and generate is
    # idempotent (mkdir exist_ok, writes overwrite) with compose_fleet surfacing
    # every offending bot, so a late-caught grant re-generates cleanly once fixed.
    from .path_audit import (
        SourceFinding,
        classify_grant_paths,
        source_findings_error,
    )

    grant_findings: list[SourceFinding] = []
    for grant in allow_patterns + ask_patterns:
        for denied in classify_grant_paths(grant, bot.external_paths):
            grant_findings.append(
                SourceFinding(
                    bot_id=bot.bot_id,
                    source=f"bots.{bot.bot_id} grant {grant}",
                    value=grant,
                    path=denied,
                    reason="grant path",
                )
            )
    if grant_findings:
        raise source_findings_error(bot.bot_id, grant_findings)

    # Keys in evaluation order: deny, then ask, then allow. ``ask`` is written
    # only when a rule survives, so a bot with none keeps the old file shape.
    permissions: dict = {}
    if deny_patterns:
        permissions["deny"] = deny_patterns
    if ask_patterns:
        permissions["ask"] = ask_patterns
    if allow_patterns:
        permissions["allow"] = allow_patterns
    return permissions


def compose_settings_local(
    bot: BotConfig,
    fleet: FleetConfig,
    paths: Paths,
    mcp_server_names: list[str] | None = None,
    *, published=None,
) -> dict:
    """Generate .claude/settings.local.json with memory dir, sibling isolation, tools, sandbox, and hooks.

    ``mcp_server_names`` is the bot's composed project MCP-server set (the keys of
    :func:`compose_mcp_json`), threaded in from :func:`compose_bot` so it is computed
    once. When non-empty it is emitted as ``enabledMcpjsonServers`` — a per-server trust
    allowlist that pre-approves exactly the fleet-configured servers, so a headless
    ``claude`` boot never stalls on the interactive MCP-approval prompt (``--permission-mode
    auto`` does not answer it). Because this file is fully overwritten every generate, this
    key is what makes MCP trust durable: it is re-derived each run rather than preserved as
    runtime state. The set comes from fleet config, not the on-disk ``.mcp.json``, so a
    server absent from fleet config stays untrusted and a regenerate drops any entry added
    to the on-disk file (fails closed). The blanket ``enableAllProjectMcpServers`` is
    deliberately NOT emitted: it would trust any server present on disk, including one
    carried by a checked-out repo's ``.mcp.json``.
    """
    bot_dir = paths.bot_runtime(bot.bot_id)
    memory_dir = str(bot_dir / "memory")

    settings: dict = {
        "autoMemoryDirectory": memory_dir,
        # The data root's developer guide is outside the bot's sealed release.
        # Exclude only that file, preserving bot and project instructions (#2057).
        "claudeMdExcludes": [str(paths.root / "CLAUDE.md")],
    }

    permissions = resolve_tool_permissions(bot, fleet, paths, published=published)
    if permissions:
        settings["permissions"] = permissions

    # Sandbox: enabled toggle + network + filesystem allowlists + bash auto-allow
    sandbox_cfg: dict = {}
    sandbox = bot.sandbox
    # Sandbox is disabled by default as a low-friction system default; a fleet or
    # bot opts in with `sandbox.enabled: true`. None is the internal unset/inherit
    # sentinel, resolved to the system default (False) here at the compose boundary
    # so `enabled` is always emitted (a fresh box never runs unsandboxed by omission).
    sandbox_cfg["enabled"] = sandbox.enabled if sandbox.enabled is not None else False
    if sandbox.network_allowed_domains:
        sandbox_cfg["network"] = {"allowedDomains": sandbox.network_allowed_domains}
    if sandbox.filesystem_allow_write:
        sandbox_cfg["filesystem"] = {"allowWrite": list(sandbox.filesystem_allow_write)}
    if sandbox.auto_allow_bash is not None:
        sandbox_cfg["autoAllowBashIfSandboxed"] = sandbox.auto_allow_bash

    # Inject shared docs write access
    if paths.shared_docs:
        fs = sandbox_cfg.setdefault("filesystem", {})
        aw = fs.setdefault("allowWrite", [])
        shared_str = str(paths.shared_docs)
        if shared_str not in aw:
            aw.append(shared_str)

    if sandbox_cfg:
        settings["sandbox"] = sandbox_cfg

    # Hooks: fleet.yaml lifecycle hooks (PreToolUse/PostToolUse/…) plus, when the
    # bot is wired to the Claudron session loop (L2), the engine's
    # SessionStart/PreCompact/SessionEnd entries merged in per the C2 contract's
    # normative snippet shape. The merge preserves a fleet's own entries for those
    # events and replaces only a stale claudron entry (self-replacing by suffix).
    # No claim env is composed: F1 is STRUCTURAL — the single capture prompt is
    # claimed by clauDNA's hook detecting the engine's `hook pre-compact` entry,
    # not by any composed CLAUDRON_CAPTURE_OWNER-style variable.
    bot_hooks = bot.hooks
    if bot.brief_on_start:
        installation = paths.package.installation
        exe, why = (_brief_cli_probe(installation, paths.package.system_yaml.parent.parent)
                    if installation is not None else _brief_cli_probe())
        if exe is None:
            raise ValueError(
                f"bot {bot.bot_id}: brief.on_start is set but the installed "
                f"CLI cannot serve the hook ({why}). Composed settings outlive "
                "installs on this estate — arming now would compose a hook "
                "whose every boot prints a failure line instead of a brief. "
                "Pull/install a claudlobby with `brief --boot`, or disarm the "
                "knob."
            )
        # Bare overlay name, not fleet.name: --fleet resolves the DIRECTORY
        # (F5 global uniqueness is _find_fleet_dir's own contract), and the
        # two are not guaranteed equal.
        bot_hooks = _with_brief_boot_hook(
            bot_hooks,
            bot.bot_id,
            exe,
            fleet=paths.fleet_dir.name if paths.fleet_dir else None,
        )
    if bot.heavy_slot:
        bot_hooks = _with_heavy_slot_hook(bot_hooks)
    if bot.public_write_guard:
        bot_hooks = _with_public_write_guard_hook(bot_hooks)
    # Native continuation metadata is lifecycle state, independent of optional
    # model skills/brief hooks. The hook is silent and never requests a turn.
    installation = paths.package.installation
    if installation is not None:
        bot_hooks = {key: list(value) for key, value in bot_hooks.items()}
        capture = shlex.join([str(installation.cli), "--root", str(paths.root), "_native-session", "capture",
                              str(bot_dir), f"{fleet.service_prefix}.{bot.bot_id}", _TMUX_TMPDIR])
        bot_hooks.setdefault("SessionStart", []).append({"command": capture, "timeout": _CAPTURE_HOOK_TIMEOUT_S})
    hooks = _compose_hooks(bot_hooks)
    # No vault, no hooks: an explicit `claudron_session_loop: true` with no
    # `claudron_vault_path` has no address to render. The engine refuses to
    # install such a loop (Claudron #183), and the validator errors on it, so
    # generate stops before it gets here; the loud refusal is the validator's.
    vault_root = _claudron_hook_vault_root(bot, bot_dir)
    if claudron_session_loop_composed(bot, bot_dir):
        executable, warning = _resolve_claudron_executable()
        if warning:
            _log.warning("bot %s: %s", bot.bot_id, warning)
        hooks = _merge_claudron_hooks(hooks, executable, vault_root)
    if hooks:
        settings["hooks"] = hooks

    # A local settings file inherits account-level plugin enablement. Bind every
    # inherited key to this bot's selected equipment instead of allowing a
    # channel-less bot to load a host-enabled channel plugin.
    selected_plugins = set(fleet.plugins.required) | set(_channel_plugins(bot.channels))
    inherited_plugins = _account_enabled_plugins(bot, fleet, paths)
    settings["enabledPlugins"] = {
        plugin: plugin in selected_plugins
        for plugin in sorted(inherited_plugins | selected_plugins)
    }
    if fleet.plugins.marketplaces and fleet.plugins.startup_policy == "manage":
        settings["extraKnownMarketplaces"] = dict(fleet.plugins.marketplaces)

    # MCP trust allowlist — see docstring for the derive-and-fail-closed rationale.
    if mcp_server_names:
        settings["enabledMcpjsonServers"] = sorted(mcp_server_names)

    # Claude Code obeys a true from any settings file, so only a true is written.
    if bot.account_connectors is False:
        settings["disableClaudeAiConnectors"] = True

    # Headless UX defaults (fleet.yaml-overridable per bot): silence the spinner
    # tip lines, disable the notification prompts, and prefer reduced motion — safe
    # now that keepalive liveness is marker-based rather than spinner-based.
    settings["spinnerTipsEnabled"] = bot.spinner_tips_enabled
    settings["preferredNotifChannel"] = bot.preferred_notif_channel
    settings["prefersReducedMotion"] = bot.prefers_reduced_motion

    # First-run consent skip-flags (fleet.yaml-overridable per bot): suppress the
    # interactive first-run permission prompts so a headless bot boots without
    # hanging. Distinct from the --dangerously-skip-permissions CLI flag, which
    # composes into CLAUDE_FLAGS.
    settings["skipAutoPermissionPrompt"] = bot.skip_auto_permission_prompt
    settings["skipDangerousModePermissionPrompt"] = (
        bot.skip_dangerous_mode_permission_prompt
    )

    # #1388: once auto mode has blocked several actions, Claude Code ends a turn
    # on "Teach auto mode about your environment?", which nobody at a bot's pane
    # answers, and an accepted draft would land in the host-shared
    # ~/.claude/settings.json. "off" removes /auto-mode-setup and that offer.
    # fleet.yaml-overridable per skill, under defaults: or per bot.
    if bot.skill_overrides:
        settings["skillOverrides"] = dict(bot.skill_overrides)

    # #1388: on a model with a native 1M window, Claude Code can end a turn past
    # 200k tokens on "Want to autocompact at 400k tokens instead?", which nobody
    # at a bot's pane answers. The answer is kept per account and model, so a
    # new one asks again. A window set outside user settings stops the asking.
    # "auto" names Claude Code's own window for each model it can ask about, the
    # window it uses with nothing set; a number caps every model's window.
    if bot.auto_compact_window == "auto":
        settings["modelSettings"] = {
            model: {"autoCompactWindow": "auto"} for model in NATIVE_1M_MODELS
        }
    else:
        settings["autoCompactWindow"] = bot.auto_compact_window

    return settings


def _write_atomic(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` so a write that fails part-way leaves the old file whole.

    The file keeps the mode it had, and a new one is created 0600, as the Telegram plugin
    creates access.json. The temporary file is new and uniquely named, because the plugin
    writes ``access.json.tmp`` itself, and it has that mode before any text reaches it, so
    the rename never hands the file the default mode.
    """
    try:
        mode = path.stat().st_mode & 0o7777
    except FileNotFoundError:
        mode = 0o600
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    os.close(fd)
    tmp = Path(name)
    try:
        os.chmod(tmp, mode)
        tmp.write_text(text)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _reconcile_access_json(
    access_path: Path,
    fresh: dict,
    bot: BotConfig,
    fleet: FleetConfig,
    log=None,
) -> None:
    """Update fleet-derived fields in an existing access.json, preserving runtime state.

    Fleet-controlled fields (updated every generate):
      - dmPolicy, groups.<chat_id>.requireMention, allowFrom (human ID)

    Runtime state (preserved):
      - pending, extra groups added at runtime, extra allowFrom entries
    """
    try:
        existing = json.loads(access_path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        msg = f"  WARNING: {access_path} is unreadable ({exc}), leaving unchanged"
        _log.warning("%s is unreadable: %s, leaving unchanged", access_path, exc)
        if log is not None:
            log(msg)
        return

    if not isinstance(existing, dict):
        msg = f"  WARNING: {access_path} is not a JSON object, leaving unchanged"
        _log.warning("%s is not a JSON object, leaving unchanged", access_path)
        if log is not None:
            log(msg)
        return

    reconciled = reconcile_access_content(existing, fresh, bot, fleet)
    _write_atomic(access_path, json.dumps(reconciled, indent=2) + "\n")


def reconcile_access_content(
    existing: dict, fresh: dict, bot: BotConfig, fleet: FleetConfig,
) -> dict:
    """Reconcile fleet-controlled Telegram fields without mutating either input."""
    reconciled = copy.deepcopy(existing)
    chat_id = bot.telegram.chat_id or fleet.telegram_group_chat_id
    reconciled["dmPolicy"] = fresh["dmPolicy"]

    if chat_id:
        reconciled.setdefault("groups", {})
        if chat_id in reconciled["groups"]:
            reconciled["groups"][chat_id]["requireMention"] = bot.telegram.require_mention
        else:
            reconciled["groups"][chat_id] = {
                "requireMention": bot.telegram.require_mention,
                "allowFrom": [],
            }

    if fleet.human_telegram_id:
        allow = reconciled.setdefault("allowFrom", [])
        if fleet.human_telegram_id not in allow:
            allow.append(fleet.human_telegram_id)

    return reconciled


def render_bot_files(
    bot: BotConfig,
    fleet: FleetConfig,
    paths: Paths,
    *,
    boot_delay_s: int | None = None,
    cascade: dict | None = None,
    published=None,
    project_only: bool = False,
    fleet_ops_body: str | None = None,
) -> dict[str, RenderedFile | None]:
    """Render and validate bot-relative artifacts without changing files or config.

    Paths describe the real destination even when a caller will stage the bytes
    elsewhere. None means an optional git artifact must be absent. Links and
    Telegram state are reconciled separately by their owners.
    """
    files = render_runtime_files(bot, fleet, paths, boot_delay_s=boot_delay_s, cascade=cascade,
                                 published=published, project_only=project_only)
    if fleet_ops_body is None:
        fleet_ops_body = compose_fleet_ops_orientation(bot, fleet, paths)
    files.update(render_equipment_files(bot, fleet, paths, fleet_ops_body))
    return files


class InstructionLimitExceeded(ValueError):
    """Only the size and public file name belong in this diagnostic."""


def render_equipment_files(bot: BotConfig, fleet: FleetConfig, paths: Paths,
                           fleet_ops_body: str) -> dict[str, RenderedFile]:
    """Instructions and executable tools only. This has no launch authority."""
    layout = agent_cli.for_bot(bot)
    bot_dir = paths.assert_writable(paths.bot_runtime(bot.bot_id))
    instructions = (compose_claude_md if layout.claude_compat else _compose_instructions)(
        bot, fleet, paths, fleet_ops_body)
    # The default project instruction budget covers the entire discovery chain.
    # This checks the bot file alone. Parent and override discovery is a native check.
    if layout.instruction_limit is not None:
        size = len(instructions.encode())
        if size > layout.instruction_limit:
            raise InstructionLimitExceeded(
                f"bot {bot.bot_id!r}: {layout.instructions} exceeds {layout.instruction_limit} bytes "
                f"({size} bytes rendered). Shorten the selected instructions.")
    files = {layout.instructions: RenderedFile(instructions)}
    files.update({
        f"tools/{name}": rendered
        for name, rendered in _rendered_tools(compose_tool_outputs(bot, fleet, paths, bot_dir)).items()
    })
    _check_rendered_paths(bot, fleet, paths, bot_dir, files)
    return files


def render_runtime_files(
    bot: BotConfig,
    fleet: FleetConfig,
    paths: Paths,
    *,
    boot_delay_s: int | None = None,
    cascade: dict | None = None,
    project_only: bool = False,
    published=None,
) -> dict[str, RenderedFile | None]:
    """Only the supported execution adapter may supply settings and launch files."""
    from .path_audit import assert_bot_sources

    if bot.agent_cli != "claude":
        raise ValueError(f"bot {bot.bot_id!r}: no execution adapter for {bot.agent_cli!r}")

    bot_dir = paths.assert_writable(paths.bot_runtime(bot.bot_id))
    for name in (".claude", ".claude/skills", ".cli", ".cli/bin", "memory", "projects",
                 "data", "data/events", "logs", "tools"):
        paths.assert_writable(bot_dir / name)
    assert_bot_sources(bot, fleet, paths, _load_bot_fragments(bot, paths))
    mcp = compose_mcp_json(bot, paths)
    files: dict[str, RenderedFile | None] = {
        ".mcp.json": RenderedFile(json.dumps(mcp, indent=2) + "\n"),
        ".claude/settings.local.json": RenderedFile(json.dumps(
            compose_settings_local(bot, fleet, paths, list(mcp["mcpServers"]), published=published),
            indent=2,
        ) + "\n"),
    }
    if not project_only:
        if boot_delay_s is None:
            boot_delay_s = bot_boot_delay_s(bot, fleet, paths)
        files["bot.conf"] = RenderedFile(compose_bot_conf(
            bot, fleet, paths, cascade=cascade))
        label = f"{fleet.service_prefix}.{bot.bot_id}"
        files[label + ".service"] = RenderedFile(
            compose_systemd_unit(bot, fleet, paths, boot_delay_s=boot_delay_s))
        files[label + ".plist"] = RenderedFile(compose_launchd_plist(bot, fleet, paths))
    for name, content in (
        (GITCONFIG_FILENAME, compose_bot_gitconfig(bot, paths, fleet.name)),
        (GH_APP_IDENTITY_FILENAME, compose_bot_gitconfig_app_identity(bot)),
    ):
        files[name] = RenderedFile(content) if content is not None else None
    _check_rendered_paths(bot, fleet, paths, bot_dir, files)
    return files


def _check_rendered_paths(bot, fleet, paths, bot_dir, files):
    from .path_audit import _wiring_files, _without_deny_rules, improper_fleet_paths
    from .shown_text import shown_path

    for name in files:
        paths.assert_writable(bot_dir / name)

    # The same L2 predicate and exclusions as the postwrite audit, applied to
    # rendered bytes so staging cannot approve wiring that generate would reject.
    findings: list[str] = []
    for name in (*_wiring_files(bot, fleet), *(n for n in files if n.startswith("tools/"))):
        rendered = files.get(name)
        if rendered is None:
            continue
        text = rendered.content
        if name == ".claude/settings.local.json":
            text = _without_deny_rules(text)
        for path, reason in improper_fleet_paths(text, bot, paths):
            findings.append(f"  {name}: {shown_path(path)}\n      {reason}")
    if findings:
        raise ValueError(
            f"bot {bot.bot_id!r}: improper absolute fleet path(s) in rendered wiring:\n"
            + "\n".join(findings)
        )


def compose_bot(
    bot: BotConfig,
    fleet: FleetConfig,
    paths: Paths,
    log=None,
    *,
    boot_delay_s: int | None = None,
    cascade: dict | None = None,
) -> Path:
    """Compose one bot's full runtime dir (CLAUDE.md, bot.conf, .mcp.json, units, skill symlinks); returns bot_dir.

    ``boot_delay_s`` defaults to this bot's own rung on the host boot ladder,
    DERIVED rather than threaded: every caller that composes a single bot
    (``generate --bot`` and ``move-bot``) would otherwise silently
    write a unit with no stagger at all, collapsing that bot to rung 0 and
    re-creating the collision the ladder exists to prevent (#1002). Pass an
    explicit value only to compose a unit off the host ladder, e.g. in tests.
    """
    files = render_bot_files(bot, fleet, paths, boot_delay_s=boot_delay_s, cascade=cascade)
    bot_dir = paths.assert_writable(paths.bot_runtime(bot.bot_id))

    bot_dir.mkdir(parents=True, exist_ok=True)
    (bot_dir / ".claude").mkdir(exist_ok=True)
    (bot_dir / "memory").mkdir(exist_ok=True)
    (bot_dir / "projects").mkdir(exist_ok=True)
    (bot_dir / "data").mkdir(exist_ok=True)
    (bot_dir / "data" / "events").mkdir(exist_ok=True)
    (bot_dir / "logs").mkdir(exist_ok=True)

    for name, rendered in files.items():
        if name.startswith("tools/"):
            continue
        target = bot_dir / name
        if rendered is None:
            target.unlink(missing_ok=True)
        else:
            target.write_text(rendered.content)
            target.chmod(rendered.mode)

    _emit = log if log is not None else _log.info
    link_skills(
        bot,
        paths,
        _emit,
        skills=resolve_effective_skills(
            bot, fleet, paths, is_manager=bot.bot_id in fleet.manager_bots()
        ),
    )
    link_mounts(bot, bot_dir, _emit)
    _write_tool_outputs(bot_dir, {
        name.removeprefix("tools/"): rendered
        for name, rendered in files.items()
        if name.startswith("tools/") and rendered is not None
    })

    # Telegram access.json — write to channel state dir so the plugin
    # picks up correct requireMention/dmPolicy on first boot.
    access = compose_access_json(bot, fleet)
    if access is not None:
        handle = bot.telegram.handle
        # compose_bot_conf already enforced this rule and raised; defensive re-check.
        if not _TELEGRAM_HANDLE_RE.match(handle):
            _log.warning(
                "bot %s has invalid telegram handle %r, skipping access.json",
                bot.bot_id,
                handle,
            )
            if log is not None:
                log(
                    f"  WARNING: bot {bot.bot_id} has invalid telegram handle {handle!r}, skipping access.json"
                )
        else:
            channel_dir = Path.home() / telegram_channel_rel(handle)
            access_path = channel_dir / "access.json"
            # This write lands in the host-global ~/.claude, outside the tree
            # being composed. Like the invalid-handle branch above, a failure is
            # a named warning, not a traceback that stops the fleet's generate.
            try:
                channel_dir.mkdir(parents=True, exist_ok=True)
                if access_path.exists():
                    _reconcile_access_json(access_path, access, bot, fleet, log)
                else:
                    _write_atomic(access_path, json.dumps(access, indent=2) + "\n")
            except OSError as exc:
                msg = (
                    f"bot {bot.bot_id}: could not write {access_path} "
                    f"({exc.strerror or exc.__class__.__name__}), skipping access.json, so the bot's "
                    "Telegram group settings may be missing or stale; fix the path and re-run generate"
                )
                _log.warning("%s", msg)
                if log is not None:
                    log(f"  WARNING: {msg}")

    # Path-ownership guarantee: fail loud if any composed wiring file carries a
    # flat/dangling/improper absolute fleet path (a hand-typed path that would not
    # survive a fleet move), rather than letting it dangle silently. See path_audit.
    from .path_audit import assert_bot_paths

    assert_bot_paths(bot, fleet, paths)

    return bot_dir


@dataclass
class EnvVar:
    """A single env var requirement from a library contract."""

    name: str
    description: str
    #: Placement DEFAULT, not the resolution location — see ContractVar.
    #: One of known_values.ENV_TIERS.
    default_tier: str
    source: str  # e.g. "mcp/github", "integration/neon", "telegram"
    #: Bots that attach this var's declaring equipment THEMSELVES rather than
    #: inheriting it from fleet defaults. Empty = fleet-wide equipment.
    bot_attached: frozenset[str] = frozenset()

    def scaffold_tier(self) -> str:
        """Which ``.env`` this var's STUB belongs in. Not where it resolves from.

        Two inputs, most-specific-wins — the same rule the runtime cascade uses,
        so a reader who understands one understands the other:

        * the equipment is attached to a BOT → that bot's ``.env`` (#1214 F3a).
          A GitHub App given to one bot is that bot's equipment, and its stub
          belongs where the equipment is, not in a file every bot sources.
        * otherwise the declared ``default_tier``. A var declared ``bot`` stays
          per-bot even on fleet-wide equipment — a Telegram token is one
          BotFather bot per bot no matter who declared the MCP.

        ``host`` and ``root`` come back unchanged and are NOT written: the
        composer owns the fleet and bot tiers only. That refusal is load-bearing
        rather than a limitation. Writing a stub for a host-tier var would
        emit ``export VAR=`` at the fleet tier, and under shell assignment
        semantics that BLANKS the value in ``~/.env`` the declaration was
        pointing at — manufacturing the exact #1213 failure out of an attempt
        to be helpful.
        """
        if self.bot_attached:
            return "bot"
        return self.default_tier


def _attaching_bots(fleet: FleetConfig, equipment: str) -> frozenset[str]:
    """Bots that declare *equipment* themselves rather than inheriting it.

    Returns the attaching bots only when they are a STRICT SUBSET of the fleet;
    equipment every bot carries comes back empty, meaning fleet-wide.

    The spec's line is "a bot-level MCP declaration puts its var stub in that
    bot's .env". Read literally that keys on the SPELLING, and the spelling is
    not what it is trying to distinguish — most fleets list `connectors: [github]`
    under every bot rather than in `fleet.defaults`, which has identical scope
    and identical meaning. Taken literally the rule moves one fleet-tier stub
    into N per-bot stubs, each landing at the MOST specific tier there is,
    where a bare `export VAR=` outranks every other assignment of that key on
    the machine. That multiplies exposure to the very shadowing this phase
    exists to contain.

    So the test is SCOPE, which is the fact the spec is reaching for: equipment
    held by some bots and not others is that bot's equipment — a GitHub App you
    gave to one bot — and its credential belongs with it. Equipment every bot
    holds is fleet infrastructure however it was spelled. A one-bot fleet is
    therefore fleet-tier, not bot-tier, which is also the right answer.

    Deliberately the WHOLE fleet rather than the bot being walked: this answer
    must not depend on which bot happened to reach the var first, or a var
    shared by a fleet-attached bot and a self-attached one would scaffold
    differently depending on dict order.
    """
    attaching = frozenset(
        name
        for name, bot in fleet.bots.items()
        if equipment in bot.bot_attached_equipment
    )
    if not fleet.bots or attaching == set(fleet.bots):
        return frozenset()
    return attaching


def collect_env_contracts(fleet: FleetConfig, paths: Paths) -> list[EnvVar]:
    """Walk fleet config, collect all env var contracts. Instance-aware."""
    vars: dict[str, EnvVar] = {}

    seen_mcp: set[str] = set()
    for bot in fleet.bots.values():
        for entry, server in connectors.wired(paths, bot.connectors):
            if entry.name in seen_mcp:
                continue
            seen_mcp.add(entry.name)
            # Operator-facing vars only: the shared kernel skips
            # provided_by:composer (a composer-emitted var like CLAUDRON_VAULT_PATH
            # would otherwise scaffold a misleading empty .env stub and false-alarm
            # doctor) and applies instance naming — one home so validate + this
            # collection can never drift again (#568, finishes #233). Dedup by
            # canonical name and the .env description label are this consumer's job.
            for cv in iter_operator_contract_vars(server.keys, entry):
                if cv.canonical_name in vars:
                    # FIRST-write-wins, keyed on canonical name, silently. Safe
                    # today because EnvVar carries no `secret`: what a skipped
                    # duplicate loses is a description and a source label.
                    #
                    # It stops being safe the moment `secret` is added to
                    # EnvVar (#1214 Phase 3). 11 vars are declared on BOTH
                    # surfaces, and which record lands here depends on bot walk
                    # order — the MCP loop runs before the integration loop
                    # within a bot, but a bot equipping only the integration is
                    # walked before one equipping the fragment. Take the value
                    # from mcp_resolve._reconcile_secret rather than from
                    # whichever surface happened to arrive first.
                    continue
                inst_label = (
                    f" ({cv.instance})" if cv.instance not in (None, "default") else ""
                )
                vars[cv.canonical_name] = EnvVar(
                    name=cv.canonical_name,
                    description=f"{cv.description}{inst_label}",
                    default_tier=cv.default_tier,
                    source=f"mcp/{entry.name}",
                    bot_attached=_attaching_bots(fleet, entry.name),
                )

        # Integration doc contracts
        integration_names = resolve_effective_integrations(bot, paths)
        for int_name in integration_names:
            guide = connectors.find_guide(paths, int_name)
            if guide is None:
                continue
            for var_name, meta in guide.keys.items():
                default_tier = meta.get("default_tier", "fleet")
                if var_name not in vars:
                    vars[var_name] = EnvVar(
                        name=var_name,
                        description=meta.get("description", ""),
                        default_tier=default_tier,
                        source=f"integration/{int_name}",
                        bot_attached=_attaching_bots(fleet, int_name),
                    )

        # Telegram token_env — but never the plugin's OWN read var. A
        # self-referential token_env (== TELEGRAM_BOT_TOKEN) would scaffold a
        # defined-but-empty export the poller treats as authoritative, skipping its
        # channel-dir .env fallback and dying before bot.pid (#749/#750). Skip it
        # here (its home is that fallback); a real value an operator adds to the bot
        # .env is still preserved by _scaffold_env_merge's existing-key merge.
        if (
            bot.telegram
            and bot.telegram.token_env
            and not bot.telegram.token_env_is_self_referential
        ):
            var_name = bot.telegram.token_env
            if var_name not in vars:
                vars[var_name] = EnvVar(
                    name=var_name,
                    description="Telegram bot token",
                    default_tier="bot",
                    source="telegram",
                )

        # Per-org git tokens. Registered here — not just consumed by the composer —
        # because this list is the SSOT three other subsystems read: scaffold_env_files
        # writes the stub, `doctor` reports it missing, and freshbox flags a per-bot
        # secret leaked into a host-shared .env tier. A declaration surface that skips
        # this registry gets none of that.
        for org, var_name in sorted(bot.git_credentials.items()):
            if var_name not in vars:
                vars[var_name] = EnvVar(
                    name=var_name,
                    description=f"GitHub token for the {org} org (git push)",
                    # fleet tier: an org token is shared by every bot pushing to
                    # that org, and freshbox FAILs a *bot*-tier var found in a
                    # host-shared .env — mislabelling it would false-alarm on the
                    # normal placement.
                    default_tier="fleet",
                    source="git_credentials",
                )

        for owner, var_name in (line.keys if (line := github_login.named(bot)) else {}).items():
            if var_name not in vars:
                vars[var_name] = EnvVar(name=var_name, description=github_login.key_for(owner), default_tier="fleet",
                                        source="github_login")

        # GitHub App routing (App-auth P3). Registered so an App-only bot —
        # one that declares github_app: without equipping the github-app MCP
        # fragment — still gets the .env stub, the doctor line, and freshbox
        # coverage for vars its composed git routing hard-requires. Deduped
        # by name against the fragment contract (`if var_name not in vars`).
        if github_login.uses_app(bot):
            for var_name, desc in GITHUB_APP_ENV_VARS.items():
                if var_name not in vars:
                    vars[var_name] = EnvVar(
                        name=var_name,
                        description=desc,
                        default_tier="fleet",
                        source="github_app",
                    )

    return list(vars.values())


def _scaffold_env_merge(
    env_path: Path,
    header: str,
    required: list[EnvVar],
    log=None,
    provided_upstream: frozenset[str] = frozenset(),
) -> None:
    """Idempotent .env scaffold: preserve existing values, append new stubs.

    Reads the file (if it exists), keeps every existing line verbatim, then
    appends stub entries for any contract vars not already present.
    Re-running is safe: no values are lost and new vars always surface.

    ``provided_upstream`` names vars that already resolve to a NON-EMPTY value at
    a higher .env tier. Their stubs are emitted commented-out, because
    start-bot.sh sources the bot tier *last* — so a live ``export FOO=''`` here
    silently blanks a value the operator already set at the fleet tier. That is
    not hypothetical: following the /setup skill exactly (which writes the
    Telegram token to the fleet-tier .env) produced a bot whose token was wiped
    by its own scaffold, leaving a dead inbound bridge with nothing in the logs
    to explain it. A commented stub still documents the per-bot override point,
    which is the real reason bot-tier stubs exist (one BotFather bot per bot).
    """
    new_vars: list[EnvVar] = []

    def merge(before: bytes) -> bytes:
        # surrogateescape keeps a byte that is not UTF-8 as it is, and one never stops a render.
        text, added = _scaffolded_env(before.decode("utf-8", "surrogateescape"), header, required, provided_upstream)
        new_vars.extend(added)
        return text.encode("utf-8", "surrogateescape")

    if not dotenv.edit(env_path, merge):
        _log.debug("%s: up to date", env_path.name)
        if log is not None:
            log(f"  {env_path.name}: up to date")
    elif new_vars:
        new_names = ", ".join(ev.name for ev in new_vars)
        msg = f"  {env_path.name}: added {len(new_vars)} new vars ({new_names})"
        _log.info("%s: added %d new vars (%s)", env_path.name, len(new_vars), new_names)
        if log is not None:
            log(msg)


def _scaffolded_env(
    existing_content: str,
    header: str,
    required: list[EnvVar],
    provided_upstream: frozenset[str],
) -> tuple[str, list[EnvVar]]:
    """``existing_content`` with the stubs it lacks, and the vars those stubs are for."""
    existing_keys: set[str] = set()
    rewrote_stub = False
    if existing_content:
        existing_keys = set(dotenv.parse(existing_content))
        # dotenv.parse skips comment lines, so a stub this function previously
        # commented out is invisible to it and would be appended again on the
        # next composition — unbounded growth across staged config changes.
        # Count them as present.
        existing_keys |= set(_COMMENTED_STUB_RE.findall(existing_content))
        # Neutralise a stub that was written live BEFORE its var gained an
        # upstream value. `provided_upstream` is otherwise consulted only when a
        # key is first scaffolded, so the ordinary dev loop — generate while
        # iterating on fleet.yaml, obtain the token, fill it in, generate again —
        # leaves the original blanking stub in place forever and reproduces the
        # bug in full. Only an untouched stub is rewritten: an empty
        # value the operator typed themselves is indistinguishable from this on
        # disk, so anything carrying a value, a comment, or different spacing is
        # left exactly as found.
        if provided_upstream:
            # split("\n"), never splitlines(): the latter also breaks on \x0b,
            # \x0c, \x1c-\x1e, \x85, \u2028 and \u2029, none of which end a
            # line in sh. A secret containing any of them was rewritten as two
            # lines — destroyed in place, and the .env left unsourceable.
            rewritten = [
                (
                    f"# {ln}   # already set at a higher .env tier; "
                    "uncomment to override for this bot"
                    if (_m := _PRISTINE_STUB_RE.fullmatch(ln.strip()))
                    and _m.group(1) in provided_upstream
                    else ln
                )
                for ln in existing_content.split("\n")
            ]
            rewrote_stub = rewritten != existing_content.split("\n")
            existing_content = "\n".join(rewritten)

    new_vars = [
        ev
        for ev in sorted(required, key=lambda e: e.name)
        if ev.name not in existing_keys
    ]
    if not new_vars and existing_content and not rewrote_stub:
        return existing_content, []

    lines: list[str] = []
    if existing_content:
        lines.append(existing_content.rstrip("\n"))
    else:
        lines.append(header)
        lines.append("# Generated by claudlobby composition — fill in real values.")
        lines.append("")

    if new_vars:
        lines.append("")
        for ev in new_vars:
            source_note = f" (from {ev.source})" if ev.source else ""
            lines.append(f"# {ev.description}{source_note}")
            if ev.name in provided_upstream:
                # Commented, not live — see the docstring on provided_upstream.
                # The hint must not itself be a blanking stub: uncommenting
                # `# export FOO=''` yields an empty value and reproduces exactly
                # the bug this branch exists to prevent. Make it unusable until
                # a value is supplied.
                lines.append(
                    f"# Set at a higher .env tier. To override for this bot only,"
                    f" uncomment and supply a value:\n# export {ev.name}=<value>"
                )
            else:
                lines.append(dotenv.key_line(ev.name, ""))

    return "\n".join(lines) + "\n", new_vars


# Anchored so only an untouched scaffold stub matches, as `export FOO=''` or bare
# `export FOO=`. `rstrip("=")` also ate a real value of "==" (export TOK===),
# silently dropping a per-bot override.
_PRISTINE_STUB_RE = re.compile(r"export ([A-Za-z_]\w*)=(?:'')?")
_COMMENTED_STUB_RE = re.compile(r"^#\s*export ([A-Za-z_]\w*)=", re.MULTILINE)


def _upstream_env_names(paths: Paths, *, for_tier: str = "bot") -> frozenset[str]:
    """Vars carrying a NON-EMPTY value in any tier sourced ABOVE ``for_tier``.

    start-bot.sh sources $HOME/.env, then the (deprecated) repo-root .env, then
    the fleet .env, then the bot .env — so all three of the first are upstream of
    a bot-tier stub and any of them can be blanked by one. Reading only the fleet
    tier missed a secret placed in ~/.env, which is where lib-common.sh's own
    deprecation notice tells operators to put it, and missed the repo-root tier
    entirely in overlay mode (paths.env_file resolves to the fleet file once one
    exists). Names only; values are never retained.

    ``for_tier`` names the tier being SCAFFOLDED, and the fleet case is not
    cosmetic (#1206). ``paths.env_file`` resolves to the FLEET file in overlay
    mode, so including it while scaffolding that same file makes a stub count as
    its own upstream: every name is "already set", the guard finds nothing to
    protect, and it no-ops silently — the fix would land, the test would pass
    against a bot-tier fixture, and the destructive behaviour would remain. The
    fleet tier therefore reads only the two tiers strictly above it.

    An unknown tier raises rather than defaulting: the wrong tier set here is
    invisible at runtime (it produces a guard that merely does less), so a typo
    must fail loudly at the call site instead of degrading to no protection.
    """
    # WHICH tiers are upstream is sliced out of ENV_TIERS, which is pinned by
    # test against what the runtime resolver emits — so adding a tier to the
    # cascade cannot leave this guard silently reading a short list.
    #
    # The tier -> PATH mapping below is the one place in the compositor that
    # still restates something the resolver knows, and it is deliberate rather
    # than overlooked: reading it from claudlobby/_runtime_scripts/env-tiers.sh means a bash subprocess
    # inside `generate`, and no test fixture root carries a lib/. The order —
    # the part that actually drifted and caused #1226 — now comes from the
    # pinned registry; only the leaf names are local. Tracked as the residual.
    if for_tier not in ENV_TIERS:
        raise ValueError(
            f"_upstream_env_names: unknown tier {for_tier!r} "
            f"(expected one of {', '.join(ENV_TIERS)})"
        )
    tier_path = {
        "host": Path.home() / ".env",
        "root": paths.root / ".env",
        "fleet": paths.env_file,
    }
    above = ENV_TIERS[: ENV_TIERS.index(for_tier)]
    tiers: tuple[Path, ...] = tuple(
        tier_path[t] for t in above if t in tier_path
    )

    names: set[str] = set()
    for tier in tiers:
        try:
            if tier.is_file():
                names |= {n for n, v in dotenv.read(tier).items() if v}
        except (OSError, UnicodeDecodeError):
            # UnicodeDecodeError is a ValueError, not an OSError: one latin-1
            # byte in a password in ~/.env would otherwise abort the whole
            # generate, which is exactly what this guard exists to prevent.
            continue
    return frozenset(names)


def scaffold_env_files(fleet: FleetConfig, paths: Paths, log=None) -> None:
    """Idempotent .env scaffolding at fleet and bot tiers.

    Preserves existing key=value pairs, appends stubs for any new
    contract vars discovered from MCP fragments and integrations.
    """
    env_vars = collect_env_contracts(fleet, paths)
    fleet_vars = [ev for ev in env_vars if ev.scaffold_tier() == "fleet"]
    bot_vars = [ev for ev in env_vars if ev.scaffold_tier() == "bot"]

    # host/root-tier vars are NOT scaffolded, and saying so is the point. The
    # composer owns the fleet and bot .env files; emitting `export VAR=` at the
    # fleet tier for a var whose home is ~/.env would BLANK the value that
    # declaration points at, because the more specific empty assignment wins.
    # That is #1213 manufactured out of helpfulness, so the stub is withheld and
    # the operator is told where the value goes instead.
    unscaffolded = [ev for ev in env_vars if ev.scaffold_tier() in ("host", "root")]
    if unscaffolded and log is not None:
        for ev in sorted(unscaffolded, key=lambda e: e.name):
            log(
                f"  {ev.name}: declared {ev.default_tier}-tier — no stub written "
                f"(a stub here would blank it); set it in the {ev.default_tier} .env"
            )

    # The bots whose own .env gets stubs. A var whose equipment a bot attaches
    # ITSELF goes only to that bot. One with no attaching bot is fleet-wide
    # equipment carrying a per-bot value (a Telegram token: one BotFather bot
    # per bot) and still goes to every bot, as before.
    bot_targets = []
    if bot_vars:
        for bot_name in fleet.bots:
            mine = [
                ev
                for ev in bot_vars
                if not ev.bot_attached or bot_name in ev.bot_attached
            ]
            if mine:
                bot_targets.append((bot_name, mine))

    # Refuse an unsafe destination before any .env is written, as env migrate does.
    if paths.fleet_dir:
        dotenv.refuse_unsafe_destination(paths.fleet_dir / ".env")
    for bot_name, _ in bot_targets:
        dotenv.refuse_unsafe_destination(paths.bot_runtime(bot_name) / ".env")

    if paths.fleet_dir:
        # Guarded exactly as the bot tier is (#1206). start-bot.sh sources the
        # fleet tier AFTER $HOME/.env and the repo-root .env, so an empty fleet
        # stub is not a neutral placeholder — it is an assignment that blanks a
        # working credential. Measured live on one fleet: three real tokens
        # present in both upstream tiers, destroyed by their own fleet stubs.
        # for_tier="fleet" is load-bearing; see _upstream_env_names.
        _scaffold_env_merge(
            paths.fleet_dir / ".env",
            f"# Fleet environment for: {fleet.name}",
            fleet_vars,
            log=log,
            provided_upstream=_upstream_env_names(paths, for_tier="fleet"),
        )

    if bot_targets:
        # Vars already carrying a real value upstream must not be re-stubbed live
        # at the bot tier — start-bot.sh sources the bot tier last, so an empty
        # export would win over the operator's actual value. Unchanged, and it
        # matters MORE now: routing a var to one bot's .env moves its stub to
        # the most specific tier there is, where a bare stub outranks every
        # other assignment of that key on the machine.
        upstream = _upstream_env_names(paths)
        for bot_name, mine in bot_targets:
            _scaffold_env_merge(
                paths.bot_runtime(bot_name) / ".env",
                f"# Bot environment for: {bot_name}",
                mine,
                log=log,
                provided_upstream=upstream,
            )


_BOOT_STAGGER_SECONDS = 3  # delay between each bot's startup on fleet boot


def _fleet_manager_worker_counts(fleet_yaml: Path) -> tuple[int, int]:
    """(managers, workers) from a fleet.yaml, sized for another fleet's rungs.

    Manager detection is DELEGATED to ``FleetConfig.manager_bots`` and never
    restated here. A private copy of that rule is exactly how the ladder came
    to disagree with the rest of the composer: this helper read only ``teams:``
    while ``manager_bots`` reads ``teams:`` AND ``bots.<id>.manages:``, so a
    fleet whose manager is declared solely by ``manages:`` counted ZERO
    managers and shifted every later fleet off its rung. Its own docstring
    asserted the two were "the same declaration", which was true when written
    and stopped being true forty minutes later.

    That is the same shape as #892/#1143 — a predicate fixed centrally while a
    consumer kept its own copy — which is the second occurrence in this repo
    and the argument for fixing the seam rather than patching the symptom.

    A sibling fleet's manifest is read here only to size its rung blocks, so a
    manifest that is missing, unparseable, or mid-edit contributes (0, 0)
    rather than raising: one fleet's broken config must never block another
    fleet's generate. The cost of the soft failure is a stale offset — the
    un-offset behaviour, not a new failure mode.

    The caught set is NAMED, never a bare ``Exception``, and that is load
    bearing rather than tidiness. The version of this helper being replaced
    warned that a blanket catch "would also swallow a NameError in this
    function and report every fleet as empty" — and while writing the
    replacement I did exactly that: the import of ``load_fleet`` was dropped as
    unused between two edits, every call raised NameError, the blanket catch
    turned it into (0, 0), and every fleet on the host silently lost its
    stagger. The suite caught it; a narrower catch would have raised on the
    first call instead. NameError is absent from this tuple deliberately.
    """
    try:
        fleet, _ = load_fleet(fleet_yaml)
    except (OSError, yaml.YAMLError, ValueError, TypeError, KeyError):
        # missing, unparseable, or shaped in a way coercion rejects
        return 0, 0
    # Only bots the manifest actually lists: a team naming an absent bot would
    # otherwise inflate the manager tier and shift every later fleet.
    bots = set(fleet.bots)
    managers = fleet.manager_bots() & bots
    return len(managers), len(bots) - len(managers)


@functools.cache
def _host_boot_rung_bases(paths: Paths, own_managers: int) -> tuple[int, int]:
    """This fleet's first manager rung and first worker rung on the host ladder.

    Each fleet ladders ``ExecStartPre=/bin/sleep`` from zero. On a host running
    several fleets that puts one bot from *every* fleet on every early rung, so
    a host reboot fires N simultaneous cold starts. Laddering the fleets into a
    single host-global sequence fixes that: one bot per rung, ordered.

    Within that sequence the host boots in two tiers — **every manager on the
    host first, then every worker**. The reason is recovery latency, not boot
    success: a stranded worker is recoverable because its manager notices, while
    a stranded manager means nothing is watching that fleet at all. Front-loading
    the managers puts the whole observation layer up in the first few rungs, so a
    strand anywhere is noticed sooner. It does **not** make any bot less likely
    to strand — rung is not predictive of strand (#1002) — and it costs nothing:
    same one-bot-per-rung property, same total spread.

    The order within each tier is the sorted overlay enumeration shared with the
    collision scan and move-bot autodetect (``_iter_fleet_dirs``), so the
    assignment is deterministic and identical no matter which fleet is being
    generated. Worker rungs start past *every* manager on the host, which is why
    the walk continues after this fleet is found rather than returning early.

    Bases are computed from the manifests present at generate time, so ADDING,
    REMOVING or RENAMING a fleet — or promoting a bot to manager — reshuffles the
    rungs of other fleets, and those fleets keep their old ladder until *they*
    regenerate. Until then some rungs can collide again, degrading to today's
    behaviour, never worse. A staged host plan followed by activation is the
    supported way to re-converge the ladder across fleets.

    A fleet with no place in the host ladder — root mode, or an explicitly-
    pointed overlay outside ``local/`` — ladders standalone off ``own_managers``,
    still manager-tier first. That keeps "managers occupy the first block" true
    in one place rather than leaving the caller to restate it.

    Cached for the process: every bot in a fleet asks the same question, and the
    walk parses every sibling manifest to answer it. No shipped path mutates a
    manifest and re-composes without re-exec — ``generate`` is one-shot,
    staged planning uses a fresh process, and ``move-bot`` requires the target stanza
    to exist before it runs.
    """
    standalone = (0, own_managers)
    if paths.fleet_dir is None:  # root mode: one fleet, nothing to ladder past
        return standalone
    here = paths.fleet_dir.resolve()
    managers_before = workers_before = None
    managers_total = workers_total = 0
    for fleet_dir in _iter_fleet_dirs(paths.root / "local"):
        if fleet_dir.resolve() == here:
            managers_before, workers_before = managers_total, workers_total
        # A container or non-fleet dir has no manifest and contributes (0, 0) —
        # the same answer _fleet_manager_worker_counts already gives for an
        # unreadable file, so what a non-fleet dir is worth is decided in
        # exactly one place.
        managers, workers = _fleet_manager_worker_counts(fleet_dir / "fleet.yaml")
        managers_total += managers
        workers_total += workers
    if managers_before is None:
        return standalone  # not under local/: no placement in the host ladder
    return managers_before, managers_total + workers_before


def bot_boot_delay_s(bot: BotConfig, fleet: FleetConfig, paths: Paths,
                     *, bases: tuple[int, int] | None = None) -> int:
    """This bot's rung on the host-global boot ladder, in seconds.

    Derived from (manager or worker, fleet position on the host, position among
    that fleet's same-tier bots), so every compose path lands on the same rung
    without threading an index through its callers.

    Manager-ness comes from ``FleetConfig.manager_bots`` — the same declaration
    that decides what ``MANAGER_TMUX`` is composed to. It is deliberately not
    re-derived from the composed value.
    """
    # Intersected with the bot list so this fleet's tier is sized by the same
    # rule _fleet_manager_worker_counts applies to every sibling: a team naming
    # an absent bot must not inflate one side of the ladder and not the other.
    managers = fleet.manager_bots() & set(fleet.bots)
    is_manager = bot.bot_id in managers
    tier = [b for b in fleet.bots if (b in managers) == is_manager]
    try:
        index = tier.index(bot.bot_id)
    except ValueError:  # composing a bot the fleet does not list (scaffolding)
        index = 0
    manager_base, worker_base = (bases if bases is not None else
                                 _host_boot_rung_bases(paths, len(managers)))
    base = manager_base if is_manager else worker_base
    return (base + index) * _BOOT_STAGGER_SECONDS


# ---------------------------------------------------------------------------
# Fleet-level timer generation
# ---------------------------------------------------------------------------

# An interval job whose interval divides an hour or a day is anchored to the
# clock (OnCalendar=, in UTC) at its own second of the minute. Every run is due
# at its own clock point, so a late start delays only that run. A timer
# counting from its last start (OnUnitActiveSec=) cannot keep copies apart:
# every start pulled early by a wake of the user manager, or delayed by load,
# moves all its later ticks, and copies that meet share a wake from then on.
# AccuracySec=1 lets a start come up to a second after its point; a stalled
# user manager can start it later still.
_ANCHORED_ACCURACY_S = 1
# Any other interval keeps OnUnitActiveSec=, and only its first run after a
# start gets a slot: copies spread over at most this long, or the interval when
# that is shorter, so no copy's first run moves by 150 s or more.
_INTERVAL_SPREAD_S = 150


def _host_timer_slot(paths: Paths, *, host: bool = False) -> tuple[int, int]:
    """This fleet's slot among the host's copies of an interval job, and how many slots there are.

    Every fleet composes the same interval timers, and identical timers fire in
    the same second. Each slot owns its own band of seconds of every minute
    (``_calendar_seconds``), so no anchored unit is due in the same second as
    any other unit on the host; a job longer than a minute also runs one
    minute after the previous slot's copy. An unanchored interval gets only a
    first-run offset (``_interval_phase_s``), which later ticks lose.

    Fleets are numbered in the sorted overlay enumeration the boot ladder uses
    (``_iter_fleet_dirs``), so every compose path assigns the same slots, and
    host jobs take the slot after the last fleet's. A fleet with no place under
    ``local/`` (root mode, or an overlay pointed at explicitly) takes slot 0,
    as it ladders standalone. Slots come from the manifests present at compose
    time: adding, removing or renaming a fleet moves the fleets after it, and a
    staged host plan composes every fleet at once, so one activation moves them
    all together.
    """
    fleets = [directory.resolve() for directory in _iter_fleet_dirs(paths.root / "local")
              if (directory / "fleet.yaml").is_file()]
    slots = max(len(fleets), 1) + 1
    if host:
        return slots - 1, slots
    here = paths.fleet_dir.resolve() if paths.fleet_dir is not None else None
    return (fleets.index(here) if here in fleets else 0), slots


def _anchored(interval_s: int) -> bool:
    """Whether every *interval_s* seconds is a fixed set of clock points each hour or day."""
    return ((interval_s % 60 == 0 and 3600 % interval_s == 0)
            or (interval_s % 3600 == 0 and 86400 % interval_s == 0))


def _interval_calendar(interval_s: int, position_s: int) -> str:
    """OnCalendar= for every *interval_s* seconds, *position_s* into each cycle from 00:00 UTC."""
    hours, rest = divmod(position_s, 3600)
    minutes, seconds = divmod(rest, 60)
    if interval_s == 60:
        return f"*-*-* *:*:{seconds:02d} UTC"
    if interval_s < 3600:
        return f"*-*-* *:{minutes:02d}/{interval_s // 60}:{seconds:02d} UTC"
    if interval_s == 3600:
        return f"*-*-* *:{minutes:02d}:{seconds:02d} UTC"
    if interval_s < 86400:
        return f"*-*-* {hours:02d}/{interval_s // 3600}:{minutes:02d}:{seconds:02d} UTC"
    return f"*-*-* {hours:02d}:{minutes:02d}:{seconds:02d} UTC"


def _calendar_seconds(schedules: dict, slot: tuple[int, int]) -> dict[str, int]:
    """The second of the minute each of one owner's anchored interval jobs runs at.

    The minute is split into one band per slot (12 s each with four fleets and
    the host). Each anchored job the owner declares takes its own second in the
    owner's band, the shortest interval first, so no two units on the host
    are due in the same second while a band holds all its owner's jobs. A fleet
    ranks the jobs it declares, composed or not, so whether a gated job
    composes never moves another job's second.
    """
    index, slots = slot
    band = max(60 // slots, 1)
    names = sorted((name for name, sched in schedules.items()
                    if sched["type"] == "interval" and _anchored(sched["seconds"])),
                   key=lambda name: (schedules[name]["seconds"], schedules[name]["startup"], name))
    step = max(band // len(names), 1) if names else 1
    return {name: index * band + (rank * step) % band for rank, name in enumerate(names)}


def _interval_phase_s(interval_s: int, slot: tuple[int, int]) -> int:
    """How much later than slot 0's copy this slot's copy of an interval job first runs.

    The copies sit in equal steps across the shorter of the interval and
    ``_INTERVAL_SPREAD_S``, so the offset is always less than the interval.
    """
    index, slots = slot
    return index * (min(interval_s, _INTERVAL_SPREAD_S) // slots)


# A plain time of day in an OnCalendar= expression: HH:MM or HH:MM:SS.
_CALENDAR_TIME = re.compile(r"(\d{1,2}):([0-5]\d)(:\d{2})?")


def _calendar_in_slot(expression: str, index: int) -> str:
    """*expression* one minute later for each slot before *index*.

    A calendar job that declares ``slot: true`` takes its owner's slot
    (``_host_timer_slot``) as an anchored interval job does, so the copies
    every fleet composes are each due in their own minute. Slot 0 keeps the
    declared expression. Only one plain time of day moves, and only within its
    day: any other expression, or a copy that would pass midnight, keeps its
    declared form.
    """
    tokens = expression.split()
    found = [(at, match) for at, token in enumerate(tokens)
             if (match := _CALENDAR_TIME.fullmatch(token))]
    if not index or len(found) != 1:
        return expression
    ((at, match),) = found
    moved = int(match[1]) * 60 + int(match[2]) + index
    if moved >= 24 * 60:
        return expression
    tokens[at] = f"{moved // 60:02d}:{moved % 60:02d}{match[3] or ''}"
    return " ".join(tokens)


def _resolve_timer_schedule(timer_cfg: dict, merged_defaults: dict,
                            slot: tuple[int, int] | None = None, second: int | None = None) -> dict:
    """Resolve timer scheduling from config.

    Returns a dict describing the schedule type:
      {"type": "interval", "seconds": 300, "startup": 330, "phase": 0,
       "calendar": "*-*-* *:01/5:14 UTC"}
      {"type": "interval", "seconds": 420, "startup": 450, "phase": 30, "calendar": None}
      {"type": "calendar", "expression": "*-*-* 06:00:00"}

    An interval job stays type "interval" (launchd keeps StartInterval). With
    its host ``slot`` and its ``second`` of the minute (``_calendar_seconds``)
    an anchored interval gets ``calendar``: its ``startup_delay`` into each
    cycle, rounded down to the minute, one minute later per slot before it, at
    that second. Its first run after any start is its next point. Any other
    interval keeps ``startup``, the first run's delay from the timer's own start
    (OnActiveSec=): ``startup_delay``, else the interval up to 900 s, plus
    ``phase`` for its slot (``_interval_phase_s``). A past OnBootSec= or
    OnStartupSec= point fires a timer at once (systemd.timer(5)). An activation
    counts every OnActiveSec= from its last daemon-reload, and every
    daemon-reload re-arms OnActiveSec= for a waiting timer. A calendar job that
    declares ``slot`` moves one minute later for each slot before its own
    (``_calendar_in_slot``).
    """
    if "schedule" in timer_cfg:
        expression = timer_cfg["schedule"]
        if slot is not None and timer_cfg.get("slot"):
            expression = _calendar_in_slot(expression, slot[0])
        return {"type": "calendar", "expression": expression}
    seconds = int(timer_cfg.get("interval", 300))
    if "interval_from" in timer_cfg:
        ref = timer_cfg["interval_from"]
        section, _, field = ref.partition(".")
        if section == "observability":
            obs = merged_defaults.get("observability", {})
            val = obs.get(field)
            if val is not None:
                seconds = int(val)
    startup = timer_cfg.get("startup_delay")
    startup = min(seconds, 900) if startup is None else int(startup)
    if slot is not None and second is not None and _anchored(seconds):
        minutes = ((startup % seconds) // 60 + slot[0]) % (seconds // 60)
        return {"type": "interval", "seconds": seconds, "startup": startup, "phase": 0,
                "calendar": _interval_calendar(seconds, minutes * 60 + second)}
    phase = _interval_phase_s(seconds, slot) if slot is not None else 0
    return {"type": "interval", "seconds": seconds, "startup": startup + phase, "phase": phase,
            "calendar": None}


# The system.yaml fleet job whose script reads the FLEET_PULSE_* knobs (#1120).
_FLEET_PULSE_JOB = "fleet-pulse"

#: The fleet's failure template (#2522). Every service the composer generates
#: for a fleet job names it in OnFailure=, so a job that fails on every run is
#: heard: systemd starts one instance per failed unit, named for it, and the
#: instance runs the selected release's `fleet notify`. Bot services stay out
#: (fleet-pulse watches them), and so do host jobs and launchd, which has no
#: OnFailure=: fleet-pulse reports a failed one of those once an episode (#2532).
JOB_FAILED_TEMPLATE = "job-failed"
#: The `--event` the template's alert carries. `fleet notify` records a
#: `fleet_alert` whose data names it, so `event list --type fleet_alert` finds it.
JOB_FAILED_EVENT = "job_failed"
# A bound for one alert. The CLI refuses at once while an activation holds the
# host lock, and each of its two channels has its own 8 s limit.
_JOB_FAILED_TIMEOUT_S = 120


def job_failed_template(prefix: str) -> str:
    """The unit name of a fleet's failure template: ``<prefix>.job-failed@.service``."""
    return f"{prefix}.{JOB_FAILED_TEMPLATE}@.service"


def _write_job_failed_template(timers_dir: Path, prefix: str, fleet_name: str, paths: Paths,
                               plane_env: dict[str, str] | None = None) -> str:
    """Write the fleet's failure template beside its job units; return its stem.

    The instance calls the selected CLI directly, not through the unit-start
    wrapper, whose argv names exactly one unit: `fleet notify` takes its own
    admission, bound to the committed Git runtime. ``%i`` is the
    failed unit's name. The template has no OnFailure= of its own: an instance
    whose alert fails stays failed, and fleet-pulse reports it (#2532). It has
    no [Install] section: only OnFailure= starts it.
    """
    environment = native_environment(paths)
    environment.pop("PATH", None)
    argv = [environment["CLAUDLOBBY_CLI"], "--root", environment["CLAUDLOBBY_ROOT"],
            "--fleet", fleet_name, "fleet", "notify", "--level", "alert",
            "--event", JOB_FAILED_EVENT]
    # Quoted by hand so that its %i specifiers reach systemd, which puts the
    # failed unit's name there; unit_systemd_command would escape them.
    message = '"%i failed: journalctl --user -u %i"'
    lines = [
        "# Generated by claudlobby — do not hand-edit.",
        "[Unit]",
        f"Description=claudlobby job-failed alert for %i ({fleet_name})",
        "",
        "[Service]",
        "Type=oneshot",
        f"WorkingDirectory={paths.root}",
        *(unit_systemd_environment(key, value) for key, value in environment.items()),
        unit_systemd_environment("PATH", _scheduler_tool_path(paths)),
        unit_systemd_environment("CLAUDLOBBY_FLEET", fleet_name),
        # The plane switch lines every fleet job unit carries (job_baseline_env).
        *(unit_systemd_environment(key, value) for key, value in (plane_env or {}).items()),
        f"TimeoutStartSec={_JOB_FAILED_TIMEOUT_S}",
        f"ExecStart={unit_systemd_command(argv)} \"--message\" {message}",
    ]
    name = job_failed_template(prefix)
    (timers_dir / name).write_text("\n".join(lines) + "\n")
    return name.removesuffix(".service")


def _native_script_argv(script: str, environment: dict[str, str]) -> list[str]:
    """Tokenize declared syntax before inserting literal selected paths."""
    argv = shlex.split(script)
    for index, part in enumerate(argv):
        for key, value in environment.items():
            part = part.replace("${" + key + "}", value)
            part = re.sub(r"\$" + key + r"(?![A-Za-z0-9_])", lambda _: value, part)
        argv[index] = part
    return argv


def _write_service_units(
    timers_dir: Path,
    service_name: str,
    name: str,
    script: str,
    paths: Paths,
    *, create_runtime_dirs: bool = True,
    host_override: str | None = None,
    phase: str | None = None,
    owner_config: dict | None = None,
) -> None:
    """Write the .service/.plist for a RESIDENT host service — no .timer
    (nothing schedules it; supervision restarts it). systemd Restart=always /
    launchd KeepAlive are the v1 supervision shape (socket activation is a
    deferred systemd-only enhancement — launchd's needs launch_activate_socket
    via ctypes, and a platform-asymmetric v1 buys complexity first).

    RELAUNCH-ON-NONZERO-EXIT IS LOAD-BEARING, NOT INCIDENTAL (#1485). The
    ingest daemon now EXITS 4 when the db is newer than its loaded code, so
    that a pull carrying a migration is repaired by the supervisor instead of
    by an operator noticing. Both forms below already cover it and are pinned
    by test: systemd `Restart=always` restarts on any exit (`RestartSec=5`
    keeps a permanent-condition loop under systemd's default start limit of
    5 starts / 10s, so a genuinely un-updated install throttles rather than
    latching `failed`); launchd `KeepAlive` <true/> likewise relaunches on any
    exit, throttled to ~10s — which is strictly stronger than the
    `SuccessfulExit false` dictionary form, and the reason we do not swap to
    it. Anything that narrows either one re-arms the incident. A relaunch
    LOOP also has to be readable by whoever comes looking, which is what the
    stdio capture below is for.

    Emitted ONLY for armed jobs — see the compose_host_timers branch for why
    dormancy must be compose-time for services."""
    from .path_audit import SourceFinding, denied_source_paths, source_findings_error

    _svc_id = f"host service {name}"
    _svc_findings = [
        SourceFinding(
            bot_id=_svc_id,
            source=f"jobs.{name}.script",
            value=script,
            path=denied,
            reason="host service script path",
        )
        for denied in denied_source_paths(script, [])
    ]
    if _svc_findings:
        raise source_findings_error(_svc_id, _svc_findings)

    environment = native_environment(paths)
    environment.pop("PATH", None)
    command = None
    resident_cli = {
        "plane-daemon": ("plane-daemon.sh", "serve", (("PLANE_SOCKET", "--socket"),
                                                     ("PLANE_DRAIN_INTERVAL", "--drain-interval"))),
        "plane-view": ("plane-view.sh", "view", (("PLANE_VIEW_HOST", "--host"),
                                               ("PLANE_VIEW_PORT", "--port"))),
    }
    if name in resident_cli:
        launcher, verb, options = resident_cli[name]
        if _native_script_argv(script, environment) == [str(paths.package.runtime_native / launcher)]:
            # A shell wrapper would re-enter the ordinary CLI and hold its
            # reader lock for the daemon lifetime. Direct admitted CLI exec
            # releases startup exclusion before the resident process runs.
            command = [environment["CLAUDLOBBY_CLI"], "--root", environment["CLAUDLOBBY_ROOT"], "plane", verb]
            for key, flag in options:
                if environment.get(key):
                    command.extend([flag, environment[key]])
    if owner_config is not None:
        from .plane.owner_service import service_command
        command = service_command(paths.root, environment["CLAUDLOBBY_CLI"], owner_config)
        # This is a host-only operator server, not a generated fleet caller.
        # Keep the CLI's refusal of all bot/fleet selectors unchanged.
        environment.pop("FLEET_ROOT", None)
    if host_override is not None:
        environment[HOST_OVERRIDE_ENV] = host_override
    script_expanded = script
    for key, value in environment.items():
        script_expanded = script_expanded.replace("${" + key + "}", value)
        script_expanded = re.sub(r"\$" + key + r"(?![A-Za-z0-9_])", lambda _: value, script_expanded)
    argv = wrap_unit_argv(environment, unit=service_name,
                          phase=phase or RESIDENT_UNIT_PHASES.get(name, "producers"), mode="exec",
                          argv=command if command is not None else _native_script_argv(script, environment))
    guarded = "CLAUDLOBBY_INSTALLATION" in environment
    exec_start = unit_systemd_command(argv) if command is not None or guarded else script_expanded
    tool_path = _scheduler_tool_path(paths)

    # #1485 fold — WHERE THE RELAUNCH LOOP IS VISIBLE. The ingest daemon's
    # one exit line is the only record of a stale-daemon exit (a process that
    # refuses the db cannot write to it), and launchd sends an unredirected
    # service's stdio to /dev/null, so on macOS that line went nowhere and a
    # loop was invisible. launchd opens both paths O_APPEND, so the file
    # accumulates the loop rather than truncating per relaunch. ONE file for
    # both streams on purpose: the daemon narrates on stderr only, and the
    # exit line has to name a single path (plane.daemon.DAEMON_LOG_NAME —
    # pinned against this one by test). systemd needs no equivalent: an
    # unredirected unit's stderr already lands in the journal
    # (`journalctl --user -u claudlobby-<name>`), which is why the .service
    # below carries no StandardOutput=/StandardError= of its own.
    log_path = paths.assert_writable(paths.root / "state" / f"{name}.log")
    if create_runtime_dirs:
        log_path.parent.mkdir(parents=True, exist_ok=True)

    service_lines = [
        "# Generated by claudlobby — do not hand-edit.",
        "[Unit]",
        f"Description=claudlobby {name} (host service)",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={paths.root}",
        *(unit_systemd_environment(key, value) for key, value in environment.items()),
        unit_systemd_environment("PATH", tool_path),
        f"ExecStart={exec_start}",
        "Restart=always",
        "RestartSec=5",
        "",
        "[Install]",
        "WantedBy=default.target",
    ]
    (timers_dir / f"{service_name}.service").write_text(
        "\n".join(service_lines) + "\n"
    )

    plist_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"'
        ' "http://www.apple.com/DTDs/PropertyList-1.0.dtd">',
        '<plist version="1.0">',
        "<dict>",
        "  <key>Label</key>",
        f"  <string>{service_name}</string>",
        "  <key>ProgramArguments</key>",
        "  <array>",
    ]
    plist_lines.extend(
        f"    <string>{escape(part)}</string>" for part in argv
    )
    plist_lines.extend(
        [
            "  </array>",
            "  <key>EnvironmentVariables</key>",
            "  <dict>",
            *(line for key, value in environment.items()
              for line in (f"    <key>{escape(key)}</key>", f"    <string>{escape(value)}</string>")),
            "    <key>PATH</key>",
            f"    <string>{tool_path}</string>",
            "  </dict>",
            "  <key>WorkingDirectory</key>",
            f"  <string>{escape(str(paths.root))}</string>",
            "  <key>StandardOutPath</key>",
            f"  <string>{escape(str(log_path))}</string>",
            "  <key>StandardErrorPath</key>",
            f"  <string>{escape(str(log_path))}</string>",
            "  <key>RunAtLoad</key>",
            "  <true/>",
            "  <key>KeepAlive</key>",
            "  <true/>",
            "</dict>",
            "</plist>",
        ]
    )
    (timers_dir / f"{service_name}.plist").write_text(
        "\n".join(plist_lines) + "\n"
    )


def _write_timer_units(
    timers_dir: Path,
    service_name: str,
    name: str,
    sched: dict,
    script: str,
    svc_type: str,
    fleet_name: str | None,
    paths: Paths,
    *,
    persistent: bool = False,
    randomized_delay: int = 0,
    exec_args: list[str] | None = None,
    telegram_group_chat_id: str | None = None,
    fleet_pulse_env: dict[str, str] | None = None,
    time_limit: tuple[int, int] | None = None,
    extra_env: dict[str, str] | None = None,
    abandon_children: bool = False,
    on_failure: str | None = None,
) -> None:
    """Write the .service/.timer/.plist units for a single timer.

    One emitter shared by the system_defaults timer loop, the opt-in
    fleet.sweep branch, and the host-global jobs (consolidate, don't fork).

    ``service_name`` is the full unit basename, computed by the caller:
    ``<service_prefix>.<name>`` for fleet timers, ``claudlobby-<name>`` for
    host singletons. ``fleet_name=None`` emits a host-scoped unit: no
    CLAUDLOBBY_FLEET env and no fleet argument on ExecStart. ``persistent`` /
    ``randomized_delay`` map to the systemd ``Persistent=`` /
    ``RandomizedDelaySec=`` timer knobs; launchd has no equivalent, so the
    plist ignores them. ``exec_args`` appends extra positional arguments after
    the fleet name on both the systemd ``ExecStart`` and the launchd
    ``ProgramArguments`` (the per-(bot,slot) briefing timers pass ``<bot> <slot>``).
    ``on_failure`` names the unit systemd starts when the service fails (the
    fleet's failure template, #2522); the plist has no equivalent.
    """
    # L1 source guard (#702) — a timer's script is a compose source. A
    # $CLAUDLOBBY_ROOT-anchored script (the shape system.yaml / fleet jobs use)
    # passes; a raw absolute hand-typed into a fleet timer's script is denied.
    from .path_audit import SourceFinding, denied_source_paths, source_findings_error

    _timer_id = f"{fleet_name or 'host'} timer {name}"
    _timer_findings = [
        SourceFinding(
            bot_id=_timer_id,
            source=f"jobs.{name}.script",
            value=script,
            path=denied,
            reason="timer script path",
        )
        for denied in denied_source_paths(script, [])
    ]
    if _timer_findings:
        raise source_findings_error(_timer_id, _timer_findings)

    scope = fleet_name if fleet_name is not None else "host"
    environment = native_environment(paths)
    environment.pop("PATH", None)
    script_expanded = script
    for key, value in environment.items():
        script_expanded = script_expanded.replace("${" + key + "}", value)
        script_expanded = re.sub(r"\$" + key + r"(?![A-Za-z0-9_])", lambda _: value, script_expanded)
    exec_start = f"{script_expanded} {fleet_name}" if fleet_name else script_expanded
    if exec_args:
        exec_start = f"{exec_start} {' '.join(exec_args)}"
    if fleet_name and name == _FLEET_PULSE_JOB:
        # The scheduler enters the same selected command as a manager/operator;
        # the command alone releases the private native sweep.
        argv = [environment["CLAUDLOBBY_CLI"], "--root", environment["CLAUDLOBBY_ROOT"],
                "--fleet", fleet_name, "fleet", "pulse"]
    else:
        argv = _native_script_argv(script, environment)
        if fleet_name:
            argv.append(fleet_name)
        argv.extend(exec_args or [])
    argv = wrap_unit_argv(environment, unit=service_name, phase="producers", mode="oneshot", argv=argv)
    if ("CLAUDLOBBY_INSTALLATION" in environment
            or (fleet_name and name == _FLEET_PULSE_JOB)):
        exec_start = unit_systemd_command(argv)

    # Compute the tool PATH once so systemd and launchd emit an identical value
    # (see _scheduler_tool_path, #798); the parity test asserts they match.
    tool_path = _scheduler_tool_path(paths)

    # --- systemd service unit ---
    service_lines = [
        "# Generated by claudlobby — do not hand-edit.",
        "[Unit]",
        f"Description=claudlobby {name} ({scope})",
        *([f"OnFailure={on_failure}"] if on_failure else []),
        "",
        "[Service]",
        f"Type={svc_type}",
        # Pin cwd to the install root so jobs never depend on the
        # supervisor's spawn cwd.
        f"WorkingDirectory={paths.root}",
        *(unit_systemd_environment(key, value) for key, value in environment.items()),
        # Carry the fleet tool PATH into the timer env (#798).
        unit_systemd_environment("PATH", tool_path),
    ]
    if fleet_name:
        service_lines.append(unit_systemd_environment("CLAUDLOBBY_FLEET", fleet_name))
    # Fleet timers run in a minimal scheduler env (systemd/launchd start with
    # almost nothing). Carry the fleet Telegram group: it is where a scheduled
    # job's alert goes, rather than the first bot's own chat. The sender is picked
    # at run time from a bot in that chat, or the alert is refused
    # (resolve_alert_target, #1771).
    if fleet_name and telegram_group_chat_id:
        service_lines.append(
            unit_systemd_environment("TELEGRAM_GROUP_CHAT_ID", telegram_group_chat_id)
        )
    # #1120: the fleet-pulse escalation knobs. Same reasoning as the line above
    # and the same door — a scheduler starts with almost no environment, and
    # this unit sources no .env, so an Environment= line is the only thing the
    # script can actually read. Scoped to the one job whose script reads them
    # rather than every fleet timer: the vars are FLEET_PULSE_-prefixed and no
    # other job consumes them, so a wider grant would buy nothing.
    if fleet_name and name == _FLEET_PULSE_JOB and fleet_pulse_env:
        for var, value in fleet_pulse_env.items():
            service_lines.append(unit_systemd_environment(var, value))
    # Caller-scoped extra env (gauntlet round; first tenant: PLANE_EMIT_ENABLED
    # on briefing timers). Same mechanism as the two blocks above — a scheduler
    # env is closed, so an Environment= line is the only thing the script can
    # read — generalized so the next timer-reachable var is a call-site dict,
    # not a fourth hand-rolled block.
    for var, value in (extra_env or {}).items():
        service_lines.append(unit_systemd_environment(var, value))
    if time_limit:
        # The job's own bound: systemd ends a run its command cannot stop, then
        # waits TimeoutStopSec= in each kill phase.
        service_lines.append(f"TimeoutStartSec={time_limit[0]}")
        service_lines.append(f"TimeoutStopSec={time_limit[1]}")
    if abandon_children:
        # The script backgrounds work that must outlive the job (keepalive's
        # per-bot plane emit, reaped on its own clock). With the default
        # control-group kill, the LAST bot's emit dies at sweep exit every
        # tick — measured live: the alphabetically-last bot landed 1
        # heartbeat in 7 days while every sibling landed ~1300, and a manual
        # tick outside the supervisor landed at once. Same rationale as the
        # bot service unit's KillMode=process.
        service_lines.append("KillMode=process")
    service_lines.append(f"ExecStart={exec_start}")
    (timers_dir / f"{service_name}.service").write_text("\n".join(service_lines) + "\n")

    # --- systemd timer unit ---
    timer_lines = [
        "# Generated by claudlobby — do not hand-edit.",
        "[Unit]",
    ]
    if sched["type"] == "interval":
        secs = sched["seconds"]
        timer_lines.append(
            f"Description=claudlobby {name} timer ({scope}) -- tick every {secs}s"
        )
        timer_lines.extend(["", "[Timer]"])
        if sched.get("calendar"):
            timer_lines.extend(
                [
                    "# Anchored to the clock at this unit's own second on the host.",
                    f"OnCalendar={sched['calendar']}",
                    f"AccuracySec={_ANCHORED_ACCURACY_S}",
                ]
            )
        else:
            if sched.get("phase"):
                timer_lines.append(
                    f"# First run: a {sched['startup'] - sched['phase']} s startup delay,"
                    f" plus {sched['phase']} s for this unit's slot on the host."
                )
            timer_lines.extend(
                [
                    f"OnActiveSec={sched['startup']}",
                    f"OnUnitActiveSec={secs}",
                    "AccuracySec=10",
                ]
            )
    else:
        expr = sched["expression"]
        timer_lines.append(f"Description=claudlobby {name} timer ({scope}) -- {expr}")
        timer_lines.extend(
            [
                "",
                "[Timer]",
                f"OnCalendar={expr}",
                "AccuracySec=60",
            ]
        )
    # An anchored interval job never catches up a missed run: at an activation
    # that would fire every one of them at once (#2059).
    if persistent and not sched.get("calendar"):
        timer_lines.append("Persistent=true")
    if randomized_delay:
        timer_lines.append(f"RandomizedDelaySec={randomized_delay}")
    timer_lines.extend(
        [
            "",
            "[Install]",
            "WantedBy=timers.target",
        ]
    )
    (timers_dir / f"{service_name}.timer").write_text("\n".join(timer_lines) + "\n")

    # --- launchd plist ---
    plist_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"'
        ' "http://www.apple.com/DTDs/PropertyList-1.0.dtd">',
        '<plist version="1.0">',
        "<dict>",
        "  <key>Label</key>",
        f"  <string>{service_name}</string>",
        "  <key>ProgramArguments</key>",
        "  <array>",
    ]
    # launchd's ProgramArguments[0] is the executable PATH; systemd's ExecStart=
    # is a command LINE that it splits on whitespace. A job whose `script`
    # carries flags (data-sweep's `--purge`) is therefore valid on Linux and, if
    # passed through whole, becomes a file that does not exist on macOS — the
    # job then silently never execs. Split here so both platforms receive the
    # same argv, flags before the fleet name exactly as systemd would pass them
    # (#969).
    plist_lines.extend(
        f"    <string>{escape(part)}</string>" for part in argv
    )
    plist_lines.extend(
        [
            "  </array>",
            "  <key>EnvironmentVariables</key>",
            "  <dict>",
            *(line for key, value in environment.items()
              for line in (f"    <key>{escape(key)}</key>", f"    <string>{escape(value)}</string>")),
            # Carry the fleet tool PATH into the timer env (#798).
            "    <key>PATH</key>",
            f"    <string>{tool_path}</string>",
        ]
    )
    if fleet_name:
        plist_lines.extend(
            [
                "    <key>CLAUDLOBBY_FLEET</key>",
                f"    <string>{fleet_name}</string>",
            ]
        )
    if fleet_name and telegram_group_chat_id:
        plist_lines.extend(
            [
                "    <key>TELEGRAM_GROUP_CHAT_ID</key>",
                f"    <string>{telegram_group_chat_id}</string>",
            ]
        )
    # #1120 — parity with the systemd half above; the env-parity test compares
    # the two, so emitting on one platform only would fail there rather than in
    # production eight weeks later.
    if fleet_name and name == _FLEET_PULSE_JOB and fleet_pulse_env:
        for var, value in fleet_pulse_env.items():
            plist_lines.extend(
                [f"    <key>{var}</key>", f"    <string>{value}</string>"]
            )
    # Parity with the systemd extra_env block — the env-parity test compares
    # the two platforms, so emitting on one only fails there, not in production.
    for var, value in (extra_env or {}).items():
        plist_lines.extend(
            [f"    <key>{var}</key>", f"    <string>{value}</string>"]
        )
    plist_lines.append("  </dict>")
    plist_lines.extend(
        [
            "  <key>WorkingDirectory</key>",
            f"  <string>{escape(str(paths.root))}</string>",
        ]
    )
    if sched["type"] == "interval":
        plist_lines.extend(
            [
                "  <key>StartInterval</key>",
                f"  <integer>{sched['seconds']}</integer>",
            ]
        )
    else:
        # Parse HH:MM from OnCalendar expression (e.g. "*-*-* 06:00:00").
        cal_match = re.search(r"(\d{1,2}):(\d{2})", sched["expression"])
        hour = int(cal_match.group(1)) if cal_match else 6
        minute = int(cal_match.group(2)) if cal_match else 0
        cal_interval = ["  <key>StartCalendarInterval</key>", "  <dict>"]
        # A leading systemd weekday (e.g. "Sun *-*-* 05:00:00") maps to a launchd
        # Weekday so a weekly schedule stays weekly on macOS — without it launchd
        # fires daily at the same HH:MM. Only a single weekday is mapped; systemd
        # ranges/lists (e.g. Mon..Fri) have no single-dict launchd equivalent and
        # fall back to firing daily.
        weekdays = {
            "Sun": 0,
            "Mon": 1,
            "Tue": 2,
            "Wed": 3,
            "Thu": 4,
            "Fri": 5,
            "Sat": 6,
        }
        wd_match = re.match(r"\s*(Sun|Mon|Tue|Wed|Thu|Fri|Sat)\b", sched["expression"])
        if wd_match:
            cal_interval += [
                "    <key>Weekday</key>",
                f"    <integer>{weekdays[wd_match.group(1)]}</integer>",
            ]
        cal_interval += [
            "    <key>Hour</key>",
            f"    <integer>{hour}</integer>",
            "    <key>Minute</key>",
            f"    <integer>{minute}</integer>",
            "  </dict>",
        ]
        plist_lines.extend(cal_interval)
    if abandon_children:
        # launchd kills the job's process group at exit unless told to abandon
        # it — see the KillMode=process note above (same live measurement)
        plist_lines.extend(["  <key>AbandonProcessGroup</key>", "  <true/>"])
    plist_lines.extend(
        [
            "</dict>",
            "</plist>",
        ]
    )
    (timers_dir / f"{service_name}.plist").write_text("\n".join(plist_lines) + "\n")


#: The three files one composed unit basename owns. One tuple, because a prune
#: that deletes two of the three leaves a unit the next reader still finds.
_UNIT_EXTS: tuple[str, ...] = ("service", "timer", "plist")


class FleetTimerCompositionError(ValueError):
    """A timer compose cannot safely replace its previously generated tree."""


def _prune_stale_units(
    timers_dir: Path,
    stale: set[str],
    composed: set[str],
    n_expected: int,
    family: str,
    *,
    declaration_torn: bool = False,
    require_complete: bool = False,
) -> list[str]:
    """Delete each basename in *stale* — unless the compose looks TORN, in which
    case delete nothing and say so.

    The shared tail of both reconcilers in this file. What differs between the
    briefing family and the named-job family is only how each derives its own
    ``stale`` set (a glob it cannot enumerate in advance, versus a directory
    scan minus that family); the guard and the unlink are one rule, and the two
    hand-typed copies this replaces had already drifted in their warning text.

    The guard (modeled on ``migrate_legacy_keepalive``'s verify-before-disable):
    if fewer units composed than the config declares, a bug or an interrupted
    generate dropped part of the set — SKIP the prune entirely and warn, so a
    compose shortfall can never wholesale-delete live timers. A legitimate full
    removal passes ``n_expected == 0`` and prunes everything; the fully-empty
    composed set is its limit case, not its trigger.

    *declaration_torn* is the SECOND reason to refuse, and it lives here rather
    than in the caller for the reason this function exists at all: a refusal is
    a guard, a warning and a ``return []``, and a hand-typed second copy of that
    shape one frame up is exactly the drift the extraction retired. The guard
    below cannot see this case — ``len(composed)`` and ``n_expected`` both derive
    from the declared set, so emptying that set makes them agree at zero, which
    is the signature of a legitimate full removal. Only the caller can know its
    declaration is torn, so it passes the fact and this function owns the
    response. The briefing family never sets it (its declared set is the bots'
    own stanzas, which cannot be torn by an upstream read).

    *family* names the caller in the warning, so an operator reading a skipped
    prune knows which half of the directory refused.
    """
    if require_complete and declaration_torn:
        raise FleetTimerCompositionError(
            f"{family} reconcile: torn declaration; refusing a replacement timer tree")
    if require_complete and len(composed) < n_expected:
        raise FleetTimerCompositionError(
            f"{family} reconcile: partial composed set ({len(composed)} of {n_expected}); "
            "refusing a replacement timer tree")
    if not stale:
        return []
    if declaration_torn:
        _log.warning(
            "%s reconcile: the declared set is EMPTY while the fleet still asks "
            "for these units — a torn declaration, not a teardown. SKIPPING "
            "prune of %d existing unit(s); a fleet that means to compose none "
            "says so at the source (system_defaults.timers: false). Check that "
            "the install's system.yaml is intact.",
            family,
            len(stale),
        )
        return []
    if len(composed) < n_expected:
        _log.warning(
            "%s reconcile: PARTIAL composed set (%d of %d declared unit(s)) "
            "— SKIPPING prune of %d existing unit(s) to avoid a compose-shortfall "
            "wholesale delete; units left untouched (re-run once composition is "
            "fixed)",
            family,
            len(composed),
            n_expected,
            len(stale),
        )
        return []
    pruned: list[str] = []
    for base in sorted(stale):
        for ext in _UNIT_EXTS:
            f = timers_dir / f"{base}.{ext}"
            if f.exists():
                f.unlink()
        pruned.append(base)
    return pruned


def _reconcile_briefing_units(
    timers_dir: Path, prefix: str, composed: set[str], n_expected: int,
    *, require_complete: bool = False,
) -> list[str]:
    """Prune stale ``<prefix>.briefing-*`` unit files — glob-bounded, with a
    verify-before-disable partial/degenerate guard (F3).

    The briefing family is the first dynamic per-(bot,slot) timer set, so a
    renamed/removed slot leaves an enrolled orphan that fires forever unless
    pruned. This is the generate-side half: after the current units are written,
    delete any existing ``<prefix>.briefing-*`` {service,timer,plist} absent from
    ``composed``.

    ``composed`` is the set of unit basenames just written this generate.
    ``n_expected`` is how many (bot,slot) briefing units the fleet config
    declares — the config truth a composition bug can't fake.

    Abort-on-partial (modeled on ``migrate_legacy_keepalive``'s
    verify-before-disable): if fewer units composed than config declares
    (``len(composed) < n_expected``, of which a fully-empty set is the limit
    case), a bug or an interrupted generate dropped part of the set — SKIP the
    prune, leave every unit untouched, and warn loudly, so a compose shortfall
    can never wholesale-delete live briefing timers. A legitimate full removal
    passes ``n_expected == 0`` and prunes everything. The glob bound means it can
    never touch a non-briefing unit. Returns the pruned unit basenames.
    """
    existing = ({p.stem for p in timers_dir.glob(f"{prefix}.briefing-*")}
                if timers_dir.is_dir() else set())
    return _prune_stale_units(
        timers_dir, existing - composed, composed, n_expected, "briefing",
        require_complete=require_complete,
    )


def _reconcile_fleet_job_units(
    timers_dir: Path,
    prefix: str,
    composed: set[str],
    n_expected: int,
    *,
    declaration_torn: bool = False,
    require_complete: bool = False,
) -> list[str]:
    """Prune stale ``<prefix>.<job>`` unit files for a job this fleet no longer
    composes — the named-job half of what :func:`_reconcile_briefing_units`
    does for the per-(bot,slot) family.

    Until this existed, ``compose_fleet_timers`` only ever WROTE: a job removed
    from ``system.yaml`` (or a fleet that turned ``system_defaults.timers``
    off, or dropped ``fleet.sweep``) left its units on disk forever, and the
    setup backbone enrolls what it finds in this directory. Measured, #1764:
    ``plane-shadow`` was deleted from ``system.yaml`` at the F18 R2a closure
    together with the ``lib/plane-shadow.sh`` it execs, and eighteen days later
    the nightly ``reload-fleet`` was still re-creating its LaunchAgent from the
    stale composed plist — a unit whose script does not exist, exiting 78
    (``EX_CONFIG``) every night, sitting beside the ``.retired-*`` copy of
    itself an operator had already walked back by hand.

    ``composed`` is the set of unit basenames just written this generate;
    ``n_expected`` is how many the fleet config declares — the config truth a
    composition bug cannot fake. Guard and limit case are
    :func:`_reconcile_briefing_units`'s, deliberately, so the two halves of
    this directory answer "is this a teardown or a torn generate?" the same
    way: fewer composed than declared means an interrupted or buggy run, so
    SKIP the prune entirely and warn; ``n_expected == 0`` is a legitimate full
    removal and prunes everything.

    **The briefing family is carved out explicitly**, and that carve-out is
    the whole reason this is not a two-line sweep. A naive "delete every
    ``<prefix>.*`` not written this run" would eat the per-(bot,slot) briefing
    units, whose basenames the composer cannot enumerate in advance and whose
    prune is guarded by its OWN independent count (``BRIEFING_EXPECTED``).
    Letting this function touch them would route those files past that guard
    using a count that knows nothing about them — the exact wholesale-delete
    the briefing guard exists to refuse. They are owned by
    :func:`_reconcile_briefing_units` and skipped here by name.

    **A torn DECLARATION refuses, and the shared guard cannot see that case**
    (#1765 review). ``len(composed) < n_expected`` compares two numbers that
    BOTH derive from the merged job set, so it discriminates a torn write loop
    and is structurally blind to a torn declared COUNT: empty it, and
    ``n_expected`` is 0, which is the documented signature of a legitimate full
    removal. Reproduced end to end — a fleet still declaring
    ``system_defaults.timers`` had every composed job unit deleted, no
    exception raised anywhere, on BOTH call sites (the reviewer found the
    early-return one; the write path reaches it too whenever briefing or sweep
    keeps the function past that branch). So the caller passes
    ``declaration_torn``, computed from the one fact that does NOT come from
    the merged set: the fleet's own manifest still asking for these timers. A
    real teardown says so at the source (``system_defaults: false``, or
    ``timers: false``), where that flag is False and this is False with it.

    **It overlaps :func:`_prune_leaf_manager_gated_units` and that one still
    stays**, which is a narrower guarantee rather than a forked one. A fleet
    with no leaf manager has `manager-checkin` filtered out of `timers` before
    `composed` is built, so on an ORDINARY generate this function removes its
    units too and the older helper finds nothing left to unlink. The two part
    on exactly one case: this one refuses to prune anything on a torn compose,
    while that one runs unconditionally — correctly, because its removal reason
    (`FleetConfig.leaf_manager_bots()` is empty) is derived from config alone
    and is unaffected by some OTHER job failing to write. Collapsing them would
    put a job whose eligibility cannot be torn behind a torn-compose guard.

    Returns the pruned unit basenames.
    """
    # Exactly `<prefix>.<job>`, the job ONE dotless segment: a longer dotted
    # name (`com.review.child.keepalive` under `com.review`) is a unit of a
    # fleet whose prefix EXTENDS this one, not a job of this fleet (#1765
    # review). A dotted job name of this fleet's own is never pruned, which
    # fails safe.
    existing = {
        f.stem
        for f in (timers_dir.iterdir() if timers_dir.is_dir() else ())
        if f.is_file()
        and f.suffix.lstrip(".") in _UNIT_EXTS
        and f.name.startswith(f"{prefix}.")
        and "." not in f.stem[len(prefix) + 1:]
    }
    briefing = {b for b in existing if b.startswith(f"{prefix}.briefing-")}
    return _prune_stale_units(
        timers_dir, existing - composed - briefing, composed, n_expected,
        "fleet job", declaration_torn=declaration_torn,
        require_complete=require_complete,
    )


#: Fleet jobs whose composition depends on the fleet having at least one
#: LEAF MANAGER (PR4 task 3, #1569) — a manager with at least one in-fleet
#: report that is not itself a manager (`FleetConfig.leaf_manager_bots()`).
#: `manager-checkin` injects `/checkin` into exactly that role; a fleet with
#: none can never satisfy the job's own precondition, so it gets no unit for
#: it at all, not even a dormant one. Keyed by JOB NAME, not by a bool on the
#: job config, for the same reason `AVAILABILITY_GATES` in defaults.py is
#: keyed by entry name: a per-fleet flag would exempt every future job added
#: beside this one, silently.
LEAF_MANAGER_GATED_JOBS: frozenset[str] = frozenset({"manager-checkin"})


def _prune_leaf_manager_gated_units(timers_dir: Path, prefix: str) -> list[str]:
    """Remove any previously-composed unit for a job in
    :data:`LEAF_MANAGER_GATED_JOBS` — EXACT-PATH bounded, not glob-bounded:
    three exact filenames per gated job (``<prefix>.<job>.{service,timer,
    plist}``), built by name, inside THIS fleet's own timers dir. Stricter
    than :func:`_reconcile_briefing_units`'s prune half, which globs
    ``<prefix>.briefing-*`` because a per-(bot,slot) family's basenames
    cannot be enumerated in advance; a single named job's three extensions
    always can.

    Called whenever the CURRENT fleet has no leaf manager, unconditionally on
    whether anything is composed this run: a fleet that HAD a leaf manager at
    an earlier generate and lost it (the manager was removed, or its last
    non-manager report was) must not leave `manager-checkin`'s units on disk
    — that is exactly the shape a later ``enroll: true`` activation reading
    a stale-but-present unit could enroll for real, with nobody
    having armed anything. A no-op when the timers dir does not exist yet
    (nothing composed, so nothing to prune) or the files are already absent.
    """
    if not timers_dir.is_dir():
        return []
    pruned: list[str] = []
    for job in LEAF_MANAGER_GATED_JOBS:
        base = f"{prefix}.{job}"
        for ext in ("service", "timer", "plist"):
            f = timers_dir / f"{base}.{ext}"
            if f.exists():
                f.unlink()
                pruned.append(f.name)
    return pruned


def _timers_manifest_text(name: str, units: set[str] | list[str]) -> str:
    """Format the membership record identically for composition and verification."""
    if name == "DORMANT":
        header = [
            "# Composed-but-dormant units — the setup backbone does not enroll",
            "# these. Opt in via fleet.yaml defaults.jobs.<name>.enroll: true.",
        ]
    elif name == "BRIEFING_EXPECTED":
        header = ["# Config-declared briefing (bot,slot) units for composition diagnostics."]
    else:
        raise ValueError("unknown timer manifest")
    return "\n".join([*header, *sorted(units)]) + "\n"


def _write_timers_manifest(
    timers_dir: Path, name: str, units: set[str] | list[str]
) -> None:
    """Atomically write a timers-dir sidecar manifest (``DORMANT``,
    ``BRIEFING_EXPECTED``): comment lines followed by one unit
    basename per line, sorted.

    The private composer and drift audit read these sidecars, so the write is
    atomic (temp + ``replace``); a torn file would under-list declared units.
    A no-op when the timers dir does not exist
    (nothing composed, so nothing to annotate).
    """
    if not timers_dir.is_dir():
        return
    body = _timers_manifest_text(name, units)
    tmp = timers_dir / f"{name}.tmp"
    tmp.write_text(body)
    tmp.replace(timers_dir / name)


def _write_briefing_manifest(timers_dir: Path, expected: set[str]) -> None:
    """Write the config-truth ``BRIEFING_EXPECTED`` manifest — the declared
    ``<prefix>.briefing-<bot>-<slot>`` basenames for composition diagnostics.
    Sealed activation derives retirement from its selected source and plan.
    Thin
    briefing-header wrapper over the shared atomic manifest writer.
    """
    _write_timers_manifest(timers_dir, "BRIEFING_EXPECTED", expected)


# Jobs whose SCRIPT reads a switch flag (the closed-scheduler-env class
# #1383): the composer resolves each through the runtime tier cascade and
# stamps it on exactly that unit. Without the Environment= line the flag is
# UNREACHABLE however loudly a tier sets it — measured three times now
# (briefing, keepalive, the host sweeps).
#
# DERIVED from claudlobby/switches.py, never re-listed: a knob's spelling
# living in two files is how the estate ended up with a `.env` full of flags
# nothing read. `keepalive: PLANE_EMIT_ENABLED` used to sit here and is gone
# without any change to composed output — the baseline stamp below already
# puts that flag on EVERY fleet job unit, so the row was a duplicate of a
# duplicate.
FLEET_JOB_ARMING: dict[str, tuple[str, ...]] = _switches.jobs_with_env(
    _switches.FLEET_JOB)
HOST_JOB_ARMING: dict[str, tuple[str, ...]] = _switches.jobs_with_env(
    _switches.HOST_JOB, _switches.HOST_SERVICE, _switches.DOOR)

#: The recording switches a fleet's units carry whichever job they run; every
#: bot.conf carries the second.
_FLEET_BASELINE = ("PLANE_EMIT_ENABLED", "PLANE_EMIT_DISABLED")

#: Every `.env` switch a render reads, by the scope it is resolved for. A
#: managed update hands the renderers these names alone, and records what they
#: resolved to (config_staging, #3401), so a switch read here and missing from
#: this table reaches no unit.
ENV_SWITCHES: dict[str, tuple[str, ...]] = {
    "host": tuple(dict.fromkeys(flag for flags in HOST_JOB_ARMING.values() for flag in flags)),
    "fleet": tuple(dict.fromkeys(
        (*_FLEET_BASELINE, *(flag for flags in FLEET_JOB_ARMING.values() for flag in flags)))),
}


def _switch_env(cascade, flags) -> dict[str, str]:
    """The Environment= values a unit must carry for *flags*.

    Stamps the RESOLVED value, not a hardcoded "1" — which is the whole
    difference an opt-OUT default makes. Under the old dormancy rule only an
    arming "1" was worth carrying, because absence already meant off; now
    absence means ON, so it is the OFF switch that has to reach the closed
    scheduler env. Without this a fleet writing TASK_RECHECK_ENABLED=0 in its
    .env would watch the timer keep firing and have no way to tell why.

    Only an exact "0"/"1" is carried, and the compare is
    ``env_tiers.resolves_to`` rather than a fourth hand-rolled ``== "0"``:
    an empty assignment wins at its tier (#1213) but is neither value, and the
    shell gates, the switch table and this function must agree about that or
    the table stops describing the units.
    """
    from . import env_tiers as _et

    out: dict[str, str] = {}
    for flag in flags:
        for value in ("0", "1"):
            if _et.resolves_to(cascade, flag, value):
                out[flag] = value
                break
    return out


def compose_fleet_timers(
    fleet: FleetConfig,
    paths: Paths,
    merged_defaults: dict,
    *,
    output_dir: Path | None = None,
    require_complete: bool = False,
    cascade: dict | None = None,
) -> Path:
    """Generate fleet-level systemd/launchd timer units into runtime/fleet/timers/.

    Emits the merged ``defaults.jobs`` (when system_defaults timers are enabled)
    and, independently, the opt-in ``code-audit-sweep`` timer (when fleet.sweep
    is enabled).  Returns the timers dir.

    Jobs flagged ``enroll: false`` are composed-but-dormant: their units are
    emitted like any other, but their basenames land in the ``DORMANT``
    manifest beside the units; sealed activation and reconcile's job-drift
    audit skip them. A fleet opts in per job via
    ``defaults.jobs.<name>.enroll: true`` in fleet.yaml.

    A job in :data:`LEAF_MANAGER_GATED_JOBS` (today: ``manager-checkin``) is
    the one exception to "composed but dormant": a fleet with no LEAF
    MANAGER (:meth:`FleetConfig.leaf_manager_bots`) gets NO unit for it at
    all, dormant or otherwise, because such a fleet can never satisfy the
    job's own precondition. This does not change what any OTHER job
    composes, and a fleet that had one and lost it (PR4 task 3, #1569) has
    its stale units pruned on the next generate — see
    :func:`_prune_leaf_manager_gated_units`.

    ``output_dir`` overrides the destination directory (the ``timers/`` subdir is
    written beneath it); it defaults to ``paths.runtime_fleet``. ``diff`` passes a
    temp dir here so it can hand this function the real ``Paths`` — keeping the
    diff and generate code paths on an identical ``Paths`` surface — while writing
    the expected units somewhere other than ``runtime/``.

    ``require_complete`` is for a staged whole-tree replacement: a guard that
    would merely skip pruning in ordinary generate must refuse the plan even
    when the scratch directory contains no stale units.

    ``cascade`` is the fleet's resolved .env cascade, for a caller that already
    read it; it is resolved here otherwise.
    """
    timers = merged_defaults.get("jobs", {})
    has_leaf_manager = bool(fleet.leaf_manager_bots())
    if not has_leaf_manager:
        timers = {
            name: cfg
            for name, cfg in timers.items()
            if name not in LEAF_MANAGER_GATED_JOBS
        }
    sd = fleet.system_defaults
    emit_defaults = bool(sd.enabled and sd.timers and timers)
    sweep_on = fleet.sweep_enabled()
    briefing_bots = [
        (bot_id, bot)
        for bot_id, bot in fleet.bots.items()
        if bot.briefing and bot.briefing.slots
    ]
    briefing_on = bool(briefing_bots)

    # The one fact about the job set that does NOT come from the job set
    # (#1765 review): this fleet's own manifest still asks for system-default
    # job timers while the merged set is empty. That is a torn read upstream —
    # a missing/empty package system.yaml is the measured route — never an
    # intended teardown, which is spelled `system_defaults: false` (or
    # `timers: false`) and lands here with `sd.timers` already False.
    # NB `merged_defaults`, not the local `timers`: that name has already had
    # LEAF_MANAGER_GATED_JOBS stripped from it above, so on a fleet with no leaf
    # manager a shrinking job roster could empty it legitimately and make this
    # misfire — refusing a prune that was owed. The raw merged set is the thing
    # a torn read empties, and it is immune to that filter.
    jobs_declaration_torn = (
        bool(sd.enabled and sd.timers) and not merged_defaults.get("jobs")
    )

    base_dir = output_dir if output_dir is not None else paths.runtime_fleet
    timers_dir = paths.assert_writable(base_dir / "timers", output_root=output_dir)
    if not has_leaf_manager:
        # Unconditional on emit_defaults/sweep_on/briefing_on below: a fleet
        # that lost its last leaf manager must have manager-checkin's units
        # removed even when every OTHER reason to touch this dir is absent
        # this run (e.g. system_defaults.timers: false).
        #
        # Logged HERE, at the call site, rather than inside the prune helper
        # itself: the helper only knows WHICH files it removed, never WHY —
        # that reason belongs to the caller, the one place that already knows
        # this fleet has no leaf manager. Wording parallel to
        # `_prune_host_units`'s "pruned dormant host unit %s (armed→unarmed)".
        for removed in _prune_leaf_manager_gated_units(timers_dir, fleet.service_prefix):
            _log.info(
                "pruned leaf-manager-gated unit %s (%s has no leaf manager — "
                "nothing in it can receive the injection)",
                removed, fleet.name,
            )
    if not emit_defaults and not sweep_on and not briefing_on:
        # Nothing to emit — but a prior generate may have left units a
        # now-removed stanza should prune, in EITHER family. Reconcile only if
        # the dir exists, and record zero declared units for diagnostics.
        # The job half runs here too, not only on the write path
        # below: a fleet that turns `system_defaults.timers` off never reaches
        # that path again, so its job units would otherwise be stranded on
        # disk forever for a later plan to rediscover.
        for removed in _reconcile_fleet_job_units(
            timers_dir, fleet.service_prefix, set(), 0,
            declaration_torn=jobs_declaration_torn,
            require_complete=require_complete,
        ):
            _log.info(
                "pruned stale fleet job unit %s (%s composes no fleet timers)",
                removed, fleet.name,
            )
        _reconcile_briefing_units(timers_dir, fleet.service_prefix, set(), 0,
                                  require_complete=require_complete)
        _write_briefing_manifest(timers_dir, set())
        return timers_dir

    timers_dir.mkdir(parents=True, exist_ok=True)
    prefix = fleet.service_prefix

    # Scheduler-run scripts live in a CLOSED env — the fleet-tier .env a bot
    # session sources never reaches them, so PLANE_EMIT_ENABLED composed
    # nowhere and a timer-run door was UNREACHABLE in production (#1383,
    # first found on briefing; the keepalive presence door is the second
    # consumer — its per-minute tick runs from the keepalive job unit).
    # Resolve the fleet arming ONCE through the runtime tier cascade and
    # stamp it as an Environment= line on exactly the jobs whose scripts
    # read it; a resolver failure stamps NOTHING and says so, which since
    # the defaults flip leaves each door at its own default rather than
    # silencing it (the old wording said UNARMED, from the era when absence
    # meant off).
    from . import env_tiers as _env_tiers

    # Which fleet job reads which arming flag — a TABLE, so the next dormant
    # door adds a row rather than a branch; each flag resolves through the
    # one cascade read below.
    job_extra_env: dict[str, dict[str, str]] = {}
    job_baseline_env: dict[str, str] = {}
    try:
        _cascade = cascade if cascade is not None else _env_tiers.cascade(
            _env_tiers.read_tiers(paths, fleet_name=fleet.name)
        )
        for _job, _flags in FLEET_JOB_ARMING.items():
            _stamp = _switch_env(_cascade, _flags)
            if _stamp:
                job_extra_env[_job] = _stamp
        # EVERY fleet job unit carries the emission flag when the tier arms it:
        # any script that sources lib-common can land a fleet event (the ERR
        # trap alone), and a timer unit sources no .env — measured on the live
        # estate: fleet-pulse, the fleet's main emitter, composed with the
        # read flags but not this one, so a whole sweep's events
        # reached only the JSONL (Phase B1's first deploy).
        # Stays an ARMED-only stamp, deliberately, while the per-job flags
        # above carry the resolved value: PLANE_EMIT_ENABLED is read at
        # GENERATE time (the registry scan), by the compositor, not by any
        # timer script. A stamp exists so a script can read its own flag, so
        # spelling a "0" onto units that never look at it would be noise.
        _recording, _silencer = _FLEET_BASELINE
        if _env_tiers.armed(_cascade, _recording):
            job_baseline_env = {_recording: "1"}
        # THE SILENCER, on every fleet job unit — the fold's F2. The switch
        # table told an operator to put PLANE_EMIT_DISABLED in the fleet .env,
        # and that reached generate and nothing else: a timer sources no .env,
        # so a fleet that silenced the plane kept its own timers recording.
        # An off switch that reaches only some of its doors is not an off
        # switch. Stamped as the RESOLVED value (0 or 1), like every other
        # opt-out, and by the same one-comparison helper.
        job_baseline_env.update(_switch_env(_cascade, (_silencer,)))
    except _env_tiers.ResolverUnavailable as exc:
        _log.warning(
            "plane switch carriers unresolved (%s) — timer units carry no"
            " Environment= line, so each door keeps its own default (since"
            " the defaults flip that is ON, not off)",
            exc,
        )

    # Config truth for the job half of the reconcile below: what this fleet
    # DECLARES, independent of what the write loop managed to produce. Counted
    # as unit BASENAMES, not declarations: a defaults job named
    # `code-audit-sweep` and an enabled `fleet.sweep` both write
    # `<prefix>.code-audit-sweep`, and counting both read every complete
    # compose as PARTIAL, so the prune never ran (#1765 review).
    expected_jobs = {f"{prefix}.{name}" for name in timers} if emit_defaults else set()
    if sweep_on:
        expected_jobs.add(f"{prefix}.code-audit-sweep")
    # Every fleet that reaches this point composes at least one job unit, and
    # each names the fleet's failure template (#2522). The template is pruned
    # with the job units: its stem is one dotless segment after the prefix.
    expected_jobs.add(job_failed_template(prefix).removesuffix(".service"))
    n_expected_jobs = len(expected_jobs)
    composed_jobs: set[str] = {
        _write_job_failed_template(timers_dir, prefix, fleet.name, paths, job_baseline_env)}
    on_failure = f"{prefix}.{JOB_FAILED_TEMPLATE}@%n.service"

    if emit_defaults:
        slot = _host_timer_slot(paths)
        # Ranked over every job the fleet declares, the leaf-manager-gated ones
        # included, so the gate never moves another job's second.
        seconds = _calendar_seconds(
            {name: _resolve_timer_schedule(cfg, merged_defaults)
             for name, cfg in merged_defaults.get("jobs", {}).items()}, slot)
        # Imported here: at module level it would add the CLI's runtime modules to
        # composer's. The pulse bounds its own runs (claudlobby/fleet_pulse.py).
        from .fleet_pulse import UNIT_STOP_S, unit_time_limit

        pulse_limit = (unit_time_limit(fleet.fleet_pulse.timeout_s if fleet.fleet_pulse else None),
                       UNIT_STOP_S)
        for name, cfg in timers.items():
            sched = _resolve_timer_schedule(cfg, merged_defaults, slot, seconds.get(name))
            script = cfg.get("script", "")
            svc_type = cfg.get("type", "oneshot")
            _write_timer_units(
                timers_dir,
                f"{prefix}.{name}",
                name,
                sched,
                script,
                svc_type,
                fleet.name,
                paths,
                persistent=bool(cfg.get("persistent", False)),
                abandon_children=bool(cfg.get("abandon_children", False)),
                randomized_delay=int(cfg.get("randomized_delay") or 0),
                telegram_group_chat_id=fleet.telegram_group_chat_id,
                fleet_pulse_env=(
                    fleet.fleet_pulse.env() if fleet.fleet_pulse else None
                ),
                time_limit=pulse_limit if name == _FLEET_PULSE_JOB else None,
                extra_env=({**job_baseline_env, **job_extra_env.get(name, {})} or None),
                on_failure=on_failure,
            )
            composed_jobs.add(f"{prefix}.{name}")
        dormant = [
            f"{prefix}.{n}" for n, c in timers.items() if not c.get("enroll", True)
        ]
        _write_timers_manifest(timers_dir, "DORMANT", dormant)

    if sweep_on:
        # Opt-in sweep timer: synthesized from fleet.sweep, not system_defaults.
        _write_timer_units(
            timers_dir,
            f"{prefix}.code-audit-sweep",
            "code-audit-sweep",
            {"type": "calendar", "expression": fleet.sweep.schedule},
            "$CLAUDLOBBY_NATIVE_DIR/code-audit-sweep.sh",
            "oneshot",
            fleet.name,
            paths,
            telegram_group_chat_id=fleet.telegram_group_chat_id,
            on_failure=on_failure,
        )
        composed_jobs.add(f"{prefix}.code-audit-sweep")

    # Every named job this fleet still composes is now on disk, so anything
    # else carrying this prefix — bar the briefing family, which owns its own
    # guarded prune — is a job the config no longer declares (#1764).
    for removed in _reconcile_fleet_job_units(
        timers_dir, prefix, composed_jobs, n_expected_jobs,
        declaration_torn=jobs_declaration_torn,
        require_complete=require_complete,
    ):
        _log.info(
            "pruned stale fleet job unit %s (%s no longer declares it)",
            removed, fleet.name,
        )

    # Equippable briefing (bots.<bot>.briefing) — the first dynamic
    # per-(bot,slot) timer family. Each equipped (bot,slot) becomes a
    # <prefix>.briefing-<bot>-<slot> OnCalendar unit whose ExecStart hands the
    # slash-aware trigger `<fleet> <bot> <slot>`. Reconcile runs unconditionally
    # (even with zero briefing bots) so a removed stanza's stale units are pruned;
    # the count-check guard blocks a wholesale delete when fewer units compose
    # than config declares (a torn/partial generate), of which "none composed" is
    # only the limit case. The BRIEFING_EXPECTED manifest — the config truth a
    # partial compose can't fake — is emitted BEFORE the per-unit write loop so an
    # interrupted generate still leaves the full declared count for diagnostics.
    expected_briefing = {
        f"{prefix}.briefing-{bot_id}-{slot}"
        for bot_id, bot in briefing_bots
        for slot in bot.briefing.slots
    }
    _write_briefing_manifest(timers_dir, expected_briefing)
    # Briefing timers run in the scheduler's CLOSED env — the fleet-tier .env a
    # bot session sources never reaches them, so PLANE_EMIT_ENABLED composed
    # nowhere and the briefing door's plane emission was UNREACHABLE in
    # production (gauntlet round; the arming-mechanics half is #1383). Resolve
    # the fleet's arming through the runtime's OWN tier cascade (env_tiers —
    # Paths.env_file is the write tier, and reading it as the answer was the
    # #1226 defect) and carry it as an Environment= line. Arming lands on
    # briefing timers at the NEXT generate; a resolver failure stamps nothing
    # and says so, which leaves each door at its own default.
    # The per-(bot, slot) briefing units are composed on their own path: they
    # carry the same baseline (emission + retirement flags) as every other
    # fleet job unit — briefing-trigger lands fleet events too.
    briefing_extra_env = (dict(job_baseline_env) or None)
    composed_briefing: set[str] = set()
    for bot_id, bot in briefing_bots:
        for slot, expr in bot.briefing.slots.items():
            unit = f"{prefix}.briefing-{bot_id}-{slot}"
            _write_timer_units(
                timers_dir,
                unit,
                f"briefing-{bot_id}-{slot}",
                {"type": "calendar", "expression": expr},
                "$CLAUDLOBBY_NATIVE_DIR/briefing-trigger.sh",
                "oneshot",
                fleet.name,
                paths,
                exec_args=[bot_id, slot],
                telegram_group_chat_id=fleet.telegram_group_chat_id,
                extra_env=briefing_extra_env,
                on_failure=on_failure,
            )
            composed_briefing.add(unit)
    _reconcile_briefing_units(
        timers_dir, prefix, composed_briefing, len(expected_briefing),
        require_complete=require_complete,
    )

    return timers_dir


_HANDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


@dataclass(frozen=True)
class HostGuardInputs:
    """Detach guard values from any YAML aliases a template can mutate."""
    bots: tuple[str, ...]
    allowlist: tuple[str, ...]

    @classmethod
    def capture(cls, document: dict):
        return cls(tuple(_guard_bots(document)), tuple(_guard_allowlist(document)))


def _guard_bots(document):
    if isinstance(document, HostGuardInputs):
        return document.bots
    return (document.get("fleet") or {}).get("bots") or {}


def _guard_allowlist(document):
    if isinstance(document, HostGuardInputs):
        return document.allowlist
    github = (document.get("fleet") or {}).get("github")
    return (github.get("mention_allowlist") or []) if isinstance(github, dict) else []


def _host_guard_manifests(paths: Paths, manifests: Iterable[Path | HostGuardInputs] | None):
    """Use staged documents as supplied, including an explicitly empty host."""
    explicit = manifests is not None
    if manifests is None:
        manifests = (directory / "fleet.yaml"
                     for directory in _iter_fleet_dirs(paths.root / "local"))
    for manifest in manifests:
        if isinstance(manifest, HostGuardInputs):
            yield manifest
            continue
        try:
            data = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            if explicit:
                raise  # an explicit selection must cover every selected fleet
            continue
        if isinstance(data, dict):
            yield data


def compose_host_mention_allowlist(
    paths: Paths, *, output_dir: Path | None = None,
    manifests: Iterable[Path | HostGuardInputs] | None = None,
) -> Path:
    """Handles a bot MAY @-mention on GitHub. Everything else is rewritten.

    The inversion (#1019 follow-up). The merged guard matched a denylist of
    composed bot names, which is correct as far as it goes and provably does not
    go far enough: of the eleven real accounts we notified, `Botfather`,
    `latest` and `216` are on no bot-name list and never could be. The harm
    class is "any @word that happens to be a real handle" — unbounded, and it
    grows without us doing anything, so it cannot be enumerated.

    So the guard defaults to rewriting and this file is the exception list. It
    is bounded where a denylist is not: the set of people we intend to notify
    from a bot is tiny and changes rarely, while the set of strings that happen
    to be real handles is neither.

    Declared per fleet under ``fleet.github.mention_allowlist`` and unioned
    across the host, because a handle worth notifying from one fleet is worth
    notifying from all of them. Empty by default: no mention notifies anyone
    until someone says so, in writing, in a manifest.

    A composed BOT name always wins over this list — see the deny-override in
    claudlobby/_runtime_scripts/mention-rewrite.py. Without that, someone eventually allowlists a bot's
    name meaning our bot and silently re-arms the original bug.
    """
    names: set[str] = set()
    for guard in _host_guard_manifests(paths, manifests):
        names.update(_guard_allowlist(guard))

    base = paths.assert_writable(
        output_dir if output_dir is not None else paths.root / "runtime" / "_host",
        output_root=output_dir)
    base.mkdir(parents=True, exist_ok=True)
    target = paths.assert_writable(base / "mention-allowlist", output_root=output_dir)
    safe = sorted(n for n in names if _HANDLE_RE.match(n or ""))
    target.write_text("".join(f"{n}\n" for n in safe), encoding="utf-8")
    return target


def compose_host_bot_handles(
    paths: Paths, *, output_dir: Path | None = None,
    manifests: Iterable[Path | HostGuardInputs] | None = None,
) -> Path:
    """Write every bot name on the HOST, one per line, for the mention guard.

    Consumed by ``claudlobby/_runtime_scripts/gh-mention-guard.sh`` (#1019) and every bot's
    ``tools/gh`` (``claudlobby/github_signature.py``), which rewrite ``@<name>`` out of
    the GitHub server's tool calls and out of what a bot sends with ``gh``. Every one of this estate's bot names is also
    a real GitHub account — all 21 resolve, 19 of them to real people and 2 to
    organizations — so an unguarded teammate reference emails a stranger. One of
    them asked us to stop. There is no safe name.

    COMPOSED, never hardcoded: a literal list re-breaks the moment a bot is
    added, which is #1009's defect class exactly.

    HOST-WIDE, not fleet-scoped, and that is load-bearing rather than tidy.
    Cross-fleet references are routine — this fleet's issues name bots from
    three other fleets constantly — so a fleet-scoped list would miss precisely
    the mentions written by someone with no relationship to that bot. Built by
    enumerating every fleet under ``local/`` via the same ``_iter_fleet_dirs``
    the collision scan and move-bot autodetect use.

    A sibling fleet whose manifest is missing or unparseable contributes
    nothing rather than raising: one fleet's broken config must not stop another
    fleet's generate. The cost is a narrower guard, which the hook reports.
    """
    names: set[str] = set()
    for guard in _host_guard_manifests(paths, manifests):
        names.update(_guard_bots(guard))
    base = paths.assert_writable(
        output_dir if output_dir is not None else paths.root / "runtime" / "_host",
        output_root=output_dir)
    base.mkdir(parents=True, exist_ok=True)
    target = paths.assert_writable(base / "bot-handles", output_root=output_dir)
    # Only names safe to drop into the hook's regex alternation. Deliberately
    # NOT SHELL_IDENT_RE, which forbids hyphens — `worker-1` is a real bot name
    # shape (fleet.yaml.example uses it), and excluding it would leave exactly
    # those bots unguarded while looking covered. This charset carries no regex
    # metacharacters, and matches the hook's own `grep -Ex` filter so the two
    # cannot disagree about which names are admissible.
    safe = sorted(n for n in names if _HANDLE_RE.match(n or ""))
    target.write_text("".join(f"{n}\n" for n in safe), encoding="utf-8")
    return target


def _prune_host_units(timers_dir: Path, base: str) -> None:
    """Remove every composed unit file for *base* — the armed→unarmed leg of
    compose-time dormancy. Pruning stops future (re)enrollment; an already
    INSTALLED unit is walked back by ``lib/setup-system`` on its next run,
    which is the half a composer can never reach."""
    for ext in ("timer", "service", "plist"):
        leftover = timers_dir / f"{base}.{ext}"
        if leftover.exists():
            leftover.unlink()
            _log.info("pruned dormant host unit %s (armed→unarmed)",
                      leftover.name)


def _host_job_armed(name: str, cfg: dict) -> bool:
    """Whether a host job composes a unit: declared armed, and its install extra imports.

    The two shapes default OPPOSITE ways, and the asymmetry is the safety
    property rather than an oversight: a TIMER with no `enroll` key is armed
    (that is how every shipped host job reads), while a SERVICE must say
    `enroll: true` in as many words — the macOS leg bootstraps every
    claudlobby-*.plist it finds, so a resident process must never arrive by
    omission.
    """
    if cfg.get("unit") == "service":
        declared = cfg.get("enroll") is True
    else:
        declared = cfg.get("enroll", True) is not False
    return declared and not _switches.missing_extra(name)


def compose_host_timers(paths: Paths, *, output_dir: Path | None = None,
                        cascade: dict | None = None, host_settings: tuple[dict, str] | None = None) -> Path:
    """Emit host-global singleton units from system.yaml ``host.jobs``.

    Host jobs are platform equipment with a default ``claudlobby-<name>``
    identity (or this host's validated prefix): one instance per host,
    package-owned and outside the fleet defaults merge. ``generate`` and
    ``host-timers`` compose them; sealed CLI activation enrolls custom labels.

    Returns the host timers dir (``runtime/_host/timers/`` under the repo
    root), only created when host jobs are declared. ``cascade`` is the host's
    resolved .env cascade, for a caller that already read it.
    """
    if host_settings is None:
        host_jobs, prefix = load_host_jobs(), load_host_unit_prefix()
    else:
        jobs, prefix = host_settings
        host_jobs = composed_host_jobs(jobs)
    host_override = (str(host_override_path().resolve())
                     if HOST_OVERRIDE_ENV in os.environ else None)
    base_dir = (
        output_dir if output_dir is not None else (paths.root / "runtime" / "_host")
    )
    timers_dir = paths.assert_writable(base_dir / "timers", output_root=output_dir)
    if not host_jobs:
        return timers_dir

    timers_dir.mkdir(parents=True, exist_ok=True)
    # Filled by the first job that asks, unless the caller already read it.
    _host_cascade: dict = {} if cascade is None else {"cascade": cascade}
    host_slot = _host_timer_slot(paths, host=True)
    host_seconds = _calendar_seconds(
        {name: _resolve_timer_schedule(cfg, {}) for name, cfg in host_jobs.items()
         if cfg.get("unit") != "service" and _host_job_armed(name, cfg)}, host_slot)
    for name, cfg in host_jobs.items():
        unit = host_unit_name(name, prefix=prefix)
        # COMPOSE-TIME DORMANCY, now for every host job shape (F7). A host
        # timer that is not armed composes NO unit, exactly as a service does
        # — so there is no manifest to keep, nothing for setup-system to skip,
        # and an armed->unarmed flip PRUNES rather than leaving files a later
        # setup run could still enroll. The composed-but-dormant manifest this
        # replaces was written for a world where `enroll: false` had no code
        # effect at all (#1385); a manifest for what is not composed is a
        # second mechanism that can only disagree with the first.
        #
        # It also collapses the walk-back problem: what "should not be
        # enrolled" is now exactly "what is installed and no longer composed",
        # which setup-system can see without reading any manifest.
        #
        # A door whose install EXTRA is missing is dormant on the same rung
        # (F1): `plane-view` without fastapi/uvicorn composes a Restart=always
        # unit whose process exits 1, i.e. a crash loop every 5s forever. Not
        # composing it keeps the honest failure honest, and the switch table
        # prints the pip line as its arm.
        _extra = _switches.missing_extra(name)
        _armed = _host_job_armed(name, cfg)
        if not _armed:
            if _extra:
                _log.warning(
                    "%s: the [%s] extra does not import here — composing NO"
                    " unit (a supervised unit that cannot start is a crash"
                    " loop). %s", name, _extra,
                    _switches.extra_install_line(_extra))
            _prune_host_units(timers_dir, unit)
            continue
        if cfg.get("unit") == "service":
            if name == "plane-owner" and cfg.get("script") != "$CLAUDLOBBY_CLI":
                raise ValueError("plane-owner runs the installed claudlobby command; configure its origin and paths, not script")
            # Resident host services (first tenant: the plane ingest daemon).
            # Dormancy is COMPOSE-time, not enroll-time, and that is a safety
            # property rather than a style choice: setup-system's macOS leg
            # enrolls every claudlobby-*.plist it finds, so a composed-but-
            # dormant service plist would be started by the next setup run —
            # a root pull silently activating a new resident process, the
            # exact no-silent-switches violation. Unarmed = no files at all,
            # INCLUDING leftovers: an armed→unarmed transition must PRUNE the
            # previously composed units, or the next setup run re-enrolls the
            # supposedly dormant service from the stale files (measured).
            # Pruning stops future (re)enrollment only — an already-INSTALLED
            # unit keeps running until disabled; the disarm recipe is printed
            # beside the knob in system.yaml.
            _write_service_units(
                timers_dir, unit, name,
                cfg.get("script", ""), paths,
                create_runtime_dirs=output_dir is None,
                host_override=host_override,
                phase=RESIDENT_UNIT_PHASES.get(name, "producers"),
                owner_config=cfg if name == "plane-owner" else None,
            )
            continue
        sched = _resolve_timer_schedule(cfg, {}, host_slot, host_seconds.get(name))
        # Switch carrier for a self-gated host door (chunk 3a.1): a host timer
        # starts with a CLOSED env, so a door that consults a flag needs it
        # stamped as an Environment= line — the same problem the keepalive
        # door solved for fleet timers (#1383). Which job reads which flag is
        # DERIVED from the switch registry (HOST_JOB_ARMING), so a new
        # self-gated door adds a row there and nothing here; plane-host-probe
        # has no flag of its own, being read-only emission gated by the estate
        # silencer. The cascade is read once per generate, on the first job
        # that needs it (a resolver subprocess costs ~240ms on a Pi and every
        # host job would otherwise pay it).
        extra_env = _host_job_switch_env(
            paths, HOST_JOB_ARMING.get(name, ()), _host_cascade) or {}
        if host_override is not None:
            extra_env[HOST_OVERRIDE_ENV] = host_override
        _write_timer_units(
            timers_dir,
            unit,
            name,
            sched,
            cfg.get("script", ""),
            cfg.get("type", "oneshot"),
            None,
            paths,
            persistent=bool(cfg.get("persistent", False)),
            abandon_children=bool(cfg.get("abandon_children", False)),
            randomized_delay=int(cfg.get("randomized_delay") or 0),
            extra_env=extra_env,
        )
    # No host DORMANT manifest (F7). It existed for ONE job and for a single
    # release, as the enforcement half of a flag that until then had no code
    # effect (#1385) — but a manifest describes units that were COMPOSED, and
    # an unarmed host job now composes none. A leftover from an older generate
    # is removed so nothing reads a list of units that are not there.
    stale_manifest = timers_dir / "DORMANT"
    if stale_manifest.exists():
        stale_manifest.unlink()
    return timers_dir


def _host_job_switch_env(paths: Paths, flags, cache: dict) -> dict[str, str] | None:
    """Resolve a self-gated host door's flags from the HOST tier cascade
    (no fleet name → host + root tiers) for its Environment= lines.

    None = stamp nothing, which since the defaults flip means "the door's own
    default applies" rather than "unarmed". A resolver failure therefore no
    longer silences a door — it leaves it at the shipped default and says so.
    That reversal is the point of the ruling: the old direction failed toward
    a host where retention and expiry silently never ran.

    *cache* is the caller's per-generate dict: the cascade is read once and
    reused, since the resolver is a subprocess and nothing about it changes
    between two jobs of the same run."""
    if not flags:
        return None
    if "cascade" not in cache:
        from . import env_tiers as _env_tiers
        try:
            cache["cascade"] = _env_tiers.cascade(_env_tiers.read_tiers(paths))
        except _env_tiers.ResolverUnavailable as exc:
            _log.warning("host-job switch env unresolved (%s) — composing"
                         " with the shipped defaults", exc)
            cache["cascade"] = None
    cascade = cache["cascade"]
    if cascade is None:
        return None
    return _switch_env(cascade, flags) or None


#: Schema of ``composed.json`` (#1722). Bump when a field's MEANING changes —
#: a reader that finds a newer schema than it knows must say so rather than
#: interpret fields by name, because "manifest unchanged" read off a
#: misunderstood file is the exact false clear this whole record exists to end.
MANIFEST_PROVENANCE_SCHEMA = 1

#: The default branches a checkout may be on without the compose being flagged.
#: Asked of the remote first (``origin/HEAD``); this is the fallback for a
#: checkout with no remote, and it is a LIST because both names are in the wild.
_DEFAULT_BRANCH_FALLBACKS = ("main", "master")

#: Inputs whose ABSENCE at compose time is itself a fault. `mission_file`
#: qualifies because it enters the input set only when configured, so an
#: absent one was declared and is gone. The optional inputs are covered
#: after the fact by change detection instead.
_REQUIRED_INPUTS = ("fleet.yaml", "mission_file")


def _sha256_file(path: Path) -> str | None:
    """Hex sha256 of a file's bytes, or None when it is not readable.

    None is a THIRD state and is preserved as one: a missing mission file and a
    mission file whose content changed must not read alike, since the outage
    this records began with compose inputs VANISHING from disk rather than
    being edited.
    """
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def manifest_inputs(fleet: FleetConfig, paths: Paths) -> dict[str, Path]:
    """The compose inputs whose CONTENT decides what a bot receives.

    Deliberately not "every file generate opens": ``library/`` is versioned with
    the compositor and is #1251's question, not this one. These four are the
    fleet's own declaration, and they live in a tree other tools rewrite.
    """
    out: dict[str, Path] = {
        "fleet.yaml": paths.fleet_yaml,
        "projects.yaml": paths.projects_yaml,
    }
    if fleet.mission_file:
        out["mission_file"] = paths.fleet_config_dir / fleet.mission_file
    out["system.yaml"] = paths.package.system_yaml
    return out


def _git(args: list[str], cwd: Path) -> str | None:
    """One git read. None on ANY failure — not a git checkout, no git binary,
    a timeout. Every caller treats None as "cannot say", never as a value."""
    try:
        r = subprocess.run(["git", "-C", str(cwd), *args],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def _git_state(config_dir: Path, inputs: list[Path]) -> dict:
    """The checkout state of the directory the manifest lives in.

    Only the FLEET config dir's checkout: ``system.yaml`` is package-owned and
    belongs to a different repository, so its content is hashed above and its
    git state is deliberately not claimed here.
    """
    if _git(["rev-parse", "--is-inside-work-tree"], config_dir) != "true":
        return {"in_git": False}
    state: dict = {"in_git": True}
    branch = _git(["symbolic-ref", "--short", "HEAD"], config_dir)
    state["branch"] = branch or "detached"
    state["commit"] = _git(["rev-parse", "--short", "HEAD"], config_dir)

    # The remote's own answer first; the name list is only a fallback, because
    # a repo whose default branch is neither is not a defect to flag.
    head_ref = _git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
                    config_dir)
    default = head_ref.split("/", 1)[1] if head_ref and "/" in head_ref else None
    state["default_branch"] = default
    if branch is None:
        state["on_default_branch"] = False          # detached is never default
    elif default is not None:
        state["on_default_branch"] = branch == default
    else:
        state["on_default_branch"] = branch in _DEFAULT_BRANCH_FALLBACKS

    # Scoped to the compose inputs: an unrelated dirty file in a big vault tree
    # is not this fleet's problem, and flagging it would make the rung noise.
    rel = [str(p) for p in inputs]
    porcelain = _git(["status", "--porcelain", "--", *rel], config_dir) if rel else ""
    state["dirty"] = bool(porcelain)

    # A stopped rebase is the condition that started the outage: the tree holds
    # the OTHER branch's files and every ordinary read looks healthy.
    git_dir = _git(["rev-parse", "--git-dir"], config_dir)
    if git_dir:
        g = Path(git_dir)
        if not g.is_absolute():
            g = config_dir / g
        state["interrupted"] = any(
            (g / n).exists() for n in ("rebase-merge", "rebase-apply", "MERGE_HEAD"))
    else:
        state["interrupted"] = None                 # cannot say
    return state


def manifest_provenance(fleet: FleetConfig, paths: Paths, *,
                        declaration_digests: dict[str, str | None] | None = None,
                        include_git: bool = True) -> dict:
    """Where this fleet's manifest came from, at the moment it was composed.

    Computed ONCE per generate (``compose_fleet`` threads nothing from it into
    bot.conf but the one stable hash): the git reads are subprocesses, and a
    per-bot call would pay them once per bot for an answer that cannot change
    mid-run.

    Managed rendering supplies the captured fleet and projects digests.
    A None digest means the declaration was absent at capture. A render from
    published declarations cannot attribute them to the current Git checkout.

    **BOUND — this is a compose-time SNAPSHOT, not an audit trail, and the
    difference decides what it can attribute.** The git half says what the
    checkout looked like *at the instant generate ran*, and the file is
    overwritten unconditionally by the next generate: no history, no append.

    So a manifest reverted by a git state change is attributable **only while
    that state is still present when generate runs**. That covers the case this
    exists for — the outage it comes from held its stopped rebase continuously
    for twelve days, so every generate in that window is flagged. It does NOT
    cover the repair-then-generate order: abort the rebase first, and the next
    clean generate records a clean compose, overwrites the evidence, and leaves
    a still-wrong manifest indistinguishable from a legitimate edit.

    What survives that window is ``manifest_change_attribution``, which asks the
    tree as it is now and can still separate an uncommitted local edit from
    content that arrived through git. It cannot separate a commit from a
    checkout; nothing readable afterwards can.

    A durable per-generate trail is a different deliverable and is deliberately
    not built here (the plane's registry lane already keeps a per-change history
    of the fleet's composed SHAPE, which is the natural carrier for it) — #1732.
    """
    inputs = manifest_inputs(fleet, paths)
    files = {}
    for name, path in inputs.items():
        if declaration_digests is not None and name in ("fleet.yaml", "projects.yaml"):
            digest = declaration_digests[name]
            present = digest is not None
        else:
            digest = _sha256_file(path)
            present = path.is_file()
        files[name] = {"path": str(path), "sha256": digest, "present": present}
    config_dir = paths.fleet_config_dir
    in_tree = [p for n, p in inputs.items() if n != "system.yaml"]
    return {
        "schema": MANIFEST_PROVENANCE_SCHEMA,
        "fleet": fleet.name,
        "composed_at": datetime.datetime.now(datetime.timezone.utc)
                               .replace(microsecond=0).isoformat(),
        "files": files,
        "git": _git_state(config_dir, in_tree) if include_git else None,
    }


def manifest_warnings(prov: dict) -> list[str]:
    """The lines ``generate`` prints and ``doctor`` re-uses. ONE definition, so
    the two surfaces cannot describe the same condition differently."""
    git = prov.get("git") or {}
    out: list[str] = []
    if git.get("interrupted"):
        out.append(
            "composing from a manifest in a checkout that git is mid-operation on "
            "(rebase or merge in progress) — the files being read may not be the "
            "ones that were committed")
    if git.get("in_git") and not git.get("on_default_branch"):
        out.append(
            f"composing from a manifest on branch '{git.get('branch')}', which is "
            f"not the checkout's default branch — the files being read may not be "
            f"the ones that were committed")
    # Absence is only a COMPOSE-TIME fault for an input that had to be there:
    # fleet.yaml always, and mission_file whenever it is configured (it is in
    # the input set only then). projects.yaml and system.yaml are optional, and
    # warning on their absence would fire on every fleet that simply has none —
    # a rung that cries on the common case is one operators learn to skip.
    #
    # An optional file that VANISHED after being composed from is a different
    # question and is caught by `changed_manifest_inputs`: it was recorded
    # present, so its disappearance reads as a change. That is the outage's own
    # shape and it stays covered.
    missing = [n for n, f in (prov.get("files") or {}).items()
               if not f.get("present") and n in _REQUIRED_INPUTS]
    if missing:
        out.append(
            "required compose input(s) absent from disk: " + ", ".join(sorted(missing)) +
            " — a manifest file that VANISHED reads to the compositor exactly "
            "like one that was never configured")
    return out


def write_manifest_provenance(fleet: FleetConfig, paths: Paths) -> dict:
    """Compute and persist ``<fleet runtime>/composed.json``. Returns the dict.

    Deliberately NOT in ``bot.conf``: ``diff`` compares that file as exact text,
    so a timestamp or a commit id there would read as permanent drift on every
    bot on every run. Only the manifest hash — which changes exactly when the
    manifest does — goes into bot.conf.
    """
    prov = manifest_provenance(fleet, paths)
    paths.assert_writable(paths.runtime).mkdir(parents=True, exist_ok=True)
    paths.assert_writable(paths.runtime / "composed.json").write_text(
        json.dumps(prov, indent=2, sort_keys=True) + "\n")
    return prov


def read_manifest_provenance(paths: Paths) -> dict | None:
    """The recorded provenance, or None when absent/unreadable. Callers render
    the absence rather than assuming a fleet composed by an older claudlobby is
    unchanged."""
    try:
        return json.loads((paths.runtime / "composed.json").read_text())
    except (OSError, ValueError):
        return None


def manifest_change_attribution(fleet: FleetConfig, paths: Paths) -> str | None:
    """How a CHANGED input arrived, asked NOW rather than at compose time.

    ``composed.json`` is a snapshot: its git state describes the instant the
    fleet was composed, and a subsequent clean ``generate`` overwrites it. So on
    its own the record can only attribute a revert while the git anomaly is
    still present at compose time (see ``manifest_provenance``'s BOUND note).
    This asks the ONE question that is still answerable afterwards, of the tree
    as it is when somebody reads it:

    * **uncommitted** — the input differs from its committed state right now, so
      the change is a local edit somebody has not committed.
    * **committed** — the input matches its committed state, so the content
      arrived through git: a commit, a checkout, a branch switch or a revert.

    It DOES NOT separate a committed edit from a checkout; both are "committed"
    here, and nothing readable afterwards distinguishes them. Saying which of
    the two it cannot tell apart is the point — a reader who knows the bound can
    go and look; one who is handed a confident word cannot.

    ``None`` when the fleet directory is not a git checkout, which is not a
    fault and must not be rendered as one.
    """
    inputs = manifest_inputs(fleet, paths)
    in_tree = [p for n, p in inputs.items() if n != "system.yaml"]
    state = _git_state(paths.fleet_config_dir, in_tree)
    if not state.get("in_git"):
        return None
    if state.get("dirty"):
        return ("the input is modified in the working tree — an uncommitted "
                "local edit")
    return ("the input matches its committed state — the change arrived through "
            "git (a commit, a checkout or a branch switch), not an uncommitted "
            "edit")


def changed_manifest_inputs(fleet: FleetConfig, paths: Paths,
                            prov: dict | None = None) -> list[str]:
    """Input names whose content differs NOW from what the fleet was composed
    from. Empty when nothing moved; empty ALSO when there is no record, so
    every caller checks for the record separately — an unknown answer and a
    clean one must not share a return value."""
    prov = prov if prov is not None else read_manifest_provenance(paths)
    if not prov:
        return []
    recorded = prov.get("files") or {}
    now = manifest_inputs(fleet, paths)
    changed = []
    for name, path in now.items():
        was = recorded.get(name)
        if was is None:
            changed.append(name)                    # not recorded = new input
        elif was.get("sha256") != _sha256_file(path):
            changed.append(name)
    for name in recorded:
        if name not in now:
            changed.append(name)                    # input disappeared entirely
    return sorted(set(changed))


def compose_fleet(fleet: FleetConfig, paths: Paths, log=None) -> dict[str, Path]:
    """Compose every bot in the fleet; returns a dict of bot_id -> bot_dir."""
    paths.assert_writable(paths.runtime_bots).mkdir(parents=True, exist_ok=True)

    # Scaffold shared documentation directories
    if paths.shared_docs:
        for subdir in [
            "planning/active",
            "planning/completed",
            "decisions",
            "knowledge",
            "runbooks",
        ]:
            paths.assert_writable(paths.shared_docs / subdir).mkdir(parents=True, exist_ok=True)

    # ONE resolver read per generate, threaded into every bot.conf: the switch
    # carriers the composer bridges (today the estate silencer) come from the
    # runtime's own tier cascade, and reading it per bot would pay a subprocess
    # 21 times on a Pi for an answer that cannot change mid-run.
    _fleet_cascade = _bot_conf_cascade(paths, fleet, None)

    out: dict[str, Path] = {}
    # Collect every bot's compose failure rather than aborting on the first (G1):
    # one generate should surface all offenders, so an operator fixes the fleet in
    # a single pass instead of whack-a-mole.
    failures: list[tuple[str, str]] = []
    for bot_name, bot in fleet.bots.items():
        _log.info("composing %s...", bot_name)
        if log is not None:
            log(f"composing {bot_name}...")
        try:
            # boot_delay_s is deliberately NOT passed: compose_bot derives every
            # bot's rung the same way for every entry point, so `generate --bot`
            # and move-bot cannot compose a unit that disagrees with this one.
            # The sibling-manifest walk behind that derivation is cached for the
            # process (see _host_boot_rung_bases), so the re-derivation costs one
            # walk per fleet rather than one per bot.
            out[bot_name] = compose_bot(bot, fleet, paths, log=log,
                                        cascade=_fleet_cascade)
        except ValueError as e:
            failures.append((bot_name, str(e)))
    if failures:
        detail = "\n\n".join(f"[{name}] {err}" for name, err in failures)
        raise ValueError(f"{len(failures)} bot(s) failed to compose:\n\n{detail}")

    scaffold_env_files(fleet, paths, log=log)

    # #1722: record WHERE this compose's inputs came from, once per generate.
    # Written after the bots so a fleet that failed to compose leaves no record
    # claiming it was composed from anything.
    prov = write_manifest_provenance(fleet, paths)
    for warning in manifest_warnings(prov):
        _log.warning("%s", warning)
        print(f"claudlobby: WARNING — {warning}", file=sys.stderr)
        if log is not None:
            log(f"WARNING — {warning}")

    return out
