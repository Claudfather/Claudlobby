"""#644 P4 — fresh-box self-containment audit (static half of the F4(c) gate).

Proves each composed bot ships self-contained in its own config dir: every grant
in its ``settings.local.json`` allow-list traces to an equipped source's contract
(no orphan / over-grant), every grant its sources declare survives into the
allow-list (no under-grant / silent reliance on the retired global ``~/.claude``),
and the Tier-A settings surface (``enabledPlugins`` / skip-flags / ``sandbox``) is
composed per-bot rather than inherited from the hand-accumulated global. The
real-boot half of the gate lives in ``harness/freshbox-boot-gate.sh``.

#703 folds the deny-by-default path guard into the same audit: a source re-check
(the L1 guard, ``_value_findings``), an externals visibility report
(``_externals_report``), the fleet-tier ``.env`` rung generate cannot see
(``_env_file_findings``, F5), and rendered ``tools/`` scripts in the L2 emitted-path
scan (F6, in :mod:`path_audit`). All ride the existing severity/report machinery.

#792 adds a per-bot secret-leak rung (``_env_secret_leak_findings``): a per-bot
identity secret — a var whose env contract is bot-tier, or any bot's Telegram
``token_env`` — sitting in a host-shared ``.env`` tier (the global ``~/.env`` or the
deprecated ``$CLAUDLOBBY_ROOT/.env``) is a FAIL, since ``source_env_tiered`` exports
it to every bot on the host.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .composer import (
    BASE_TOOLS,
    _resolve_channel_permissions,
    _resolve_expertise_permissions,
    _resolve_fleet_ops_grants,
    _resolve_guardrail_permissions,
    _resolve_integration_grants,
    _resolve_integration_rules,
    _resolve_mcp_permissions,
    _resolve_resume_permission,
    _resolve_skill_grants,
    _resolve_skill_permissions,
    compose_settings_local,
    resolve_effective_skills,
)
from . import github_login
from .config import BotConfig, FleetConfig
from .paths import Paths
from .reference_hints import APPLY_SETTINGS

# Severities mirror doctor.Check: fail blocks the gate, warn is an advisory
# report line (drift signal, not a fresh-box breakage). info is visibility only
# (the externals report) — it never blocks, even under --strict.
FAIL = "fail"
WARN = "warn"
INFO = "info"


@dataclass
class Finding:
    bot_id: str
    kind: str
    severity: str
    detail: str


def _sourced_grants(bot: BotConfig, fleet: FleetConfig, paths: Paths) -> set[str]:
    """Every allow pattern that traces to an equipped source's contract.

    The union of the same per-source resolvers :func:`compose_settings_local`
    feeds into the allow list, recomputed here independently so a divergence
    between the composed output and the declared contracts surfaces. Excludes
    the always-injected ``BASE_TOOLS`` floor and the ad-hoc fleet
    ``tool_permissions.allow`` override, which are classified separately.

    Skill grants are resolved from the EFFECTIVE skill set
    (:func:`resolve_effective_skills`, spec §10), never ``bot.skills`` alone —
    a required-but-undeclared skill's grants must trace here too, or this
    audit misreads them as ``orphan_grant`` the moment the compositor starts
    granting what it links.
    """
    expertise_allow, _ = _resolve_expertise_permissions(bot, paths)
    guardrail_allow, _ = _resolve_guardrail_permissions(bot, paths)
    sourced: set[str] = set(expertise_allow) | set(guardrail_allow)
    sourced |= set(_resolve_mcp_permissions(bot, paths))
    sourced |= set(_resolve_integration_grants(bot, paths))
    sourced |= set(_resolve_channel_permissions(bot))
    effective_skills = resolve_effective_skills(
        bot, fleet, paths, is_manager=bot.bot_id in fleet.manager_bots()
    )
    sourced |= set(_resolve_skill_permissions(effective_skills))
    sourced |= set(_resolve_resume_permission(bot, fleet, paths, effective_skills))
    sourced |= set(_resolve_skill_grants(effective_skills, paths))
    sourced |= set(_resolve_fleet_ops_grants(bot, fleet))
    return sourced


def _sourced_ask_rules(bot: BotConfig, fleet: FleetConfig, paths: Paths) -> set[str]:
    """Every ask rule the bot's equipped skills and integrations declare (#2476).

    Taken before the fleet's ``tool_permissions.allow`` drops the ones it grants,
    so :func:`classify_grants` can tell a fleet grant of an asked rule, the
    designed way to grant one, from an override no source declares.
    """
    effective_skills = resolve_effective_skills(
        bot, fleet, paths, is_manager=bot.bot_id in fleet.manager_bots()
    )
    asked = set(_resolve_skill_grants(effective_skills, paths, key="ask_grants"))
    return asked | set(_resolve_integration_rules(bot, paths, "ask_grants"))


# Grant finding vocabulary — kind → (severity, allow-list detail suffix). One
# home for both, so severity and detail can't drift apart. (missing_tier_a has a
# dynamic per-key detail and lives in _tier_a_findings.)
_GRANT_KINDS: dict[str, tuple[str, str]] = {
    "orphan_grant": (
        FAIL,
        "in composed allow but traces to no source, base floor, or fleet override",
    ),
    "unsourced_grant": (
        WARN,
        "granted via fleet tool_permissions.allow but no equipped source declares it",
    ),
    "under_grant": (
        FAIL,
        "declared by an equipped source but missing from the composed allow "
        "(not denied) — the bot would fall back to the global",
    ),
}


def classify_grants(
    allow: list[str],
    deny: list[str],
    sourced: set[str],
    base: set[str],
    override: set[str],
    asked: frozenset[str] | set[str] = frozenset(),
) -> list[tuple[str, str, str]]:
    """Classify each grant against its provenance — the pure, testable core.

    Returns ``(kind, severity, grant)`` triples:
      - ``orphan_grant`` (fail): an allow entry tracing to no source, base floor,
        or fleet override — composition emitted a grant nothing produced.
      - ``unsourced_grant`` (warn): an allow entry present only via the ad-hoc
        fleet ``tool_permissions.allow`` override (drift signal — no source contract).
      - ``under_grant`` (fail): a source-declared grant that is not denied yet
        never reached the allow list (the bot would rely on the retired global).

    An allow entry the fleet override grants that an equipped source declares as
    an ask rule (``asked``, #2476) gets no finding: that override is how a fleet
    grants an asked rule.
    """
    results: list[tuple[str, str, str]] = []
    allow_set = set(allow)
    deny_set = set(deny)

    for grant in allow:
        if grant in sourced or grant in base:
            continue
        if grant in override and grant in asked:
            continue
        kind = "unsourced_grant" if grant in override else "orphan_grant"
        results.append((kind, _GRANT_KINDS[kind][0], grant))

    for grant in sorted(sourced):
        if grant not in allow_set and grant not in deny_set:
            results.append(("under_grant", _GRANT_KINDS["under_grant"][0], grant))

    return results


# Tier-A settings that must travel with the bot in its own config dir, never
# inherited from the hand-accumulated global ~/.claude (#644 P2b / Fork F5).
_TIER_A_KEYS = (
    "skipAutoPermissionPrompt",
    "skipDangerousModePermissionPrompt",
    "sandbox",
    "enabledPlugins",
)


def _tier_a_findings(bot_id: str, settings: dict) -> list[Finding]:
    """Flag any Tier-A settings key not composed per-bot (would be global-inherited)."""
    findings: list[Finding] = []
    for key in _TIER_A_KEYS:
        value = settings.get(key)
        # enabledPlugins present-but-empty is as inert as absent on a fresh box.
        if value is None or (key == "enabledPlugins" and not value):
            findings.append(
                Finding(
                    bot_id,
                    "missing_tier_a",
                    FAIL,
                    f"{key} not composed into settings.local.json — a fresh box "
                    "would inherit it from the retired global ~/.claude",
                )
            )
    return findings


def _isolation_findings(
    bot: BotConfig, fleet: FleetConfig, paths: Paths, *, home: Path | None = None
) -> list[Finding]:
    """Shared-config isolation (#1665 Layer 0b) for a bot that has it on.

    Reads the deny list the bot is RUNNING with (its on-disk
    ``settings.local.json``), never a re-derivation, and compares it class by
    class with what this install and today's host roster would compose. A
    missing rule means the file was composed by an older install, or a bot joined
    the host after it was; either way the fix is staged host activation, and the finding says
    which fleet. WARN, never FAIL: a present rule reduces accidental reads through
    Claude's own tools and is not confidentiality (see isolation.py), so a FAIL
    would overclaim what fixing it buys. Also names each composed file that tells
    the bot to read ``~/.env`` itself, the read row E denies."""
    import json

    from .composer import composed_text_sources
    from .isolation import CLASSES, EXEMPTIONS, env_reads, layer0b

    if not bot.isolation.shared_config:
        return []
    findings: list[Finding] = []
    expected = layer0b(bot, fleet, paths, home=home or Path.home())
    target = paths.bot_runtime(bot.bot_id) / ".claude" / "settings.local.json"
    try:
        composed = set(json.loads(target.read_text())["permissions"]["deny"])
    except (OSError, ValueError, KeyError, TypeError):
        composed = None
    remedy = f"run `{APPLY_SETTINGS}`"
    if composed is None:
        findings.append(Finding(
            bot.bot_id, "isolation_not_composed", WARN,
            f"shared-config isolation is on, but {target} holds no deny list to"
            f" check — the bot runs without its rules until you {remedy}"))
    else:
        for cls, what in CLASSES.items():
            rules = [r for r in expected.rules if r.cls == cls]
            missing = [r for r in rules if r.text not in composed]
            if not missing:
                continue
            subjects = sorted({r.subject for r in missing if r.subject})
            why = (f"no rule yet for {', '.join(subjects)} (on the host roster"
                   " since this bot was composed)"
                   if subjects and all(r.subject for r in missing)
                   else f"{len(missing)} of {len(rules)} rule(s) absent, e.g."
                        f" {missing[0].text} (composed by an older install?)")
            findings.append(Finding(
                bot.bot_id, "isolation_missing", WARN,
                f"{cls} — {what}: {why}; {remedy}"))
    for name in sorted(bot.isolation.exempt):
        findings.append(Finding(
            bot.bot_id, "isolation_exempt", INFO,
            f"exempt by manifest: {name} — {EXEMPTIONS[name]}"))
    for note in expected.notes:
        findings.append(Finding(bot.bot_id, "isolation_gap", WARN, note))
    for source, text in composed_text_sources(bot, fleet, paths):
        for number, line in env_reads(text, home=home or Path.home()):
            findings.append(Finding(
                bot.bot_id, "isolation_env_read", WARN,
                f"{source}:{number} tells the bot to read ~/.env itself"
                f" ({line[:80]}); its isolation rules deny that read, and the"
                " variables are already in the session env — drop the line"))
    return findings


def _path_findings(bot: BotConfig, fleet: FleetConfig, paths: Paths) -> list[Finding]:
    """Improper-path findings — the generate-time guard folded into the audit so
    the same 'no flat/dangling absolute fleet path' contract holds on the emitted
    wiring. Reading the emitted files (not a re-compose) also catches post-generate
    drift a re-compose would miss."""
    from .path_audit import audit_bot_paths

    return [
        Finding(
            bot.bot_id, "improper_path", FAIL, f"{pf.file}: {pf.path} — {pf.reason}"
        )
        for pf in audit_bot_paths(bot, fleet, paths)
    ]


def _value_findings(bot: BotConfig, fleet: FleetConfig, paths: Paths) -> list[Finding]:
    """Denied-source-value findings — the L1 deny-by-default guard (#702) folded
    into the audit so a fresh box reports an unanchored, undeclared absolute in a
    bot source (config leaves + loaded MCP fragments), the source-side complement
    to the emitted-path check above."""
    from .composer import _load_bot_fragments
    from .path_audit import audit_bot_sources

    return [
        Finding(
            bot.bot_id, "denied_value", FAIL, f"{sf.source}: {sf.shown} — {sf.reason}"
        )
        for sf in audit_bot_sources(bot, fleet, paths, _load_bot_fragments(bot, paths))
    ]


def _mask(value: str) -> str:
    """Mask a source value so a finding never echoes a secret (R4). A base64 secret
    can legitimately lead with ``/`` and trip the path grammar, so the finding shows
    only the head character and the length — never the body."""
    if not value:
        return "(empty)"
    return f"{value[:1]}…({len(value)} chars)"


def _host_env_paths(paths: Paths, *, home: Path | None = None) -> list[Path]:
    """The host-shared ``.env`` tiers ``source_env_tiered`` inherits into EVERY bot:
    the deprecated/install-shared ``$CLAUDLOBBY_ROOT/.env`` (always) and the
    operator's global ``~/.env`` (only when a caller injects ``home`` — the library
    never reaches into a personal home by default, so a unit audit never touches it).
    The single definition of "host tier", shared by the F5 rung and the #792 rung."""
    tiers = [paths.root / ".env"]
    if home is not None:
        tiers.append(home / ".env")
    return tiers


def _env_tier_files(
    bot: BotConfig, fleet: FleetConfig, paths: Paths, *, home: Path | None = None
) -> list[tuple[Path, str]]:
    """The ``.env`` files freshbox audits, each with its severity, in start-bot's
    tier order. Fleet-owned tiers — a bot's own ``.env`` and the fleet overlay
    ``.env`` — FAIL: the fleet controls them, and the founding #602 dangle lived
    exactly there. The install-shared ``root/.env`` and the operator's personal
    ``~/.env`` are host-tier WARN — fleet policy's writ ends at fleet-owned files
    (F5). ``~/.env`` is scanned only when the caller injects ``home`` (the CLI opts
    in; the library never reaches into a personal home by default, so a unit audit
    never reads it). Deduped by path with FAIL winning, so a root-mode fleet
    (``fleet_config_dir == root``) reports its one ``.env`` once, as fleet-tier."""
    tiers: list[tuple[Path, str]] = [
        (paths.bot_runtime(bot.bot_id) / ".env", FAIL),
        (paths.fleet_config_dir / ".env", FAIL),
    ]
    tiers.extend((p, WARN) for p in _host_env_paths(paths, home=home))
    seen: set[str] = set()
    out: list[tuple[Path, str]] = []
    for path, severity in tiers:  # FAIL-first order → first-wins keeps the strictest
        if str(path) not in seen:
            seen.add(str(path))
            out.append((path, severity))
    return out


def _env_file_findings(
    bot: BotConfig, fleet: FleetConfig, paths: Paths, *, home: Path | None = None
) -> list[Finding]:
    """The F5 rung: a path-classified value in a ``.env`` file — the runtime-sourced
    surface generate physically cannot see — is denied unless anchored or declared.
    Fleet-owned tiers FAIL, host tiers WARN. The value is masked (R4): the finding
    names the key and file but never prints the value, which may be a secret.
    A path under this fleet's own key files (``dotenv.set_key_file``) is known."""
    from . import dotenv
    from .path_audit import ExternalDecl, denied_source_paths

    decls = [*bot.external_paths,
             ExternalDecl(path=f"{paths.root / dotenv.KEY_FILES / fleet.name}/**", purpose="this fleet's key files")]
    findings: list[Finding] = []
    for path, severity in _env_tier_files(bot, fleet, paths, home=home):
        for key, value in dotenv.read(path).items():
            if denied_source_paths(value, decls):
                findings.append(
                    Finding(
                        bot.bot_id,
                        "env_denied_value",
                        severity,
                        f"{path}: {key}={_mask(value)} — undeclared, unanchored "
                        "absolute path in a runtime-sourced .env (invisible at "
                        "generate); anchor it on ${FLEET_ROOT} or declare it via "
                        "external_paths / secret_files",
                    )
                )
    return findings


def _env_secret_leak_findings(
    fleet: FleetConfig, paths: Paths, *, home: Path | None = None
) -> list[Finding]:
    """#792: a per-bot identity secret sitting in a host-shared env tier.

    ``source_env_tiered`` (claudlobby/_runtime_scripts/lib-common.sh) sources the global ``~/.env`` and the
    deprecated/install-shared ``$CLAUDLOBBY_ROOT/.env`` into EVERY bot's process
    env, so a per-bot secret placed in either leaks host-wide — the A1
    config-review incident, where one bot's token became readable by another. A
    var is per-bot when its own env contract is bot-tier (``collect_env_contracts``
    tier == "bot": Telegram ``token_env``, Slack ``SLACK_TOKEN``, instance-scoped
    MCP vars). The contract tier is the SSOT — more robust than a key-name pattern,
    since Slack's ``SLACK_TOKEN`` carries no per-bot affix. Fleet/host-scoped: the
    host tiers are shared, so this runs once over the fleet (via ``audit_fleet``),
    not per bot. FAIL — not the F5 rung's host-tier WARN for the same files —
    because it is a higher-precision signal: the var's own contract says bot-tier,
    so host-tier placement contradicts it, where F5 flags only a heuristic path
    grammar. Scoped to the host-shared tiers the issue names; the correct home (the
    owning bot's ``.env``) is not flagged, and a per-bot secret in the fleet-overlay
    ``.env`` (a narrower within-fleet leak) is a tracked follow-up. Value masked (R4)."""
    from . import dotenv
    from .composer import collect_env_contracts

    bot_tier_vars = {
        ev.name for ev in collect_env_contracts(fleet, paths) if ev.default_tier == "bot"
    }
    # collect_env_contracts drops a Telegram token_env that is self-referential
    # (== the plugin's own read var TELEGRAM_BOT_TOKEN) so generate never scaffolds
    # an authoritative-looking empty stub — but that var is still a per-bot identity
    # secret (each bot resolves its own), and TELEGRAM_BOT_TOKEN in a shared tier is
    # the canonical A1 leak. Union every bot's token_env in so it is not missed.
    for bot in fleet.bots.values():
        if bot.telegram.token_env:
            bot_tier_vars.add(bot.telegram.token_env)
    if not bot_tier_vars:
        return []
    findings: list[Finding] = []
    for path in _host_env_paths(paths, home=home):
        for key, value in dotenv.read(path).items():
            if key in bot_tier_vars:
                findings.append(
                    Finding(
                        "(host)",
                        "env_bot_secret_leaked",
                        FAIL,
                        f"{path}: {key}={_mask(value)} — a bot-tier secret in a "
                        "host-shared .env tier; source_env_tiered exports it to "
                        "every bot on the host. Move it to the owning bot's .env.",
                    )
                )
    return findings


def _app_key_findings(bot: BotConfig, paths: Paths) -> list[Finding]:
    """Host audit of the App private key — the one file composed App routing
    hard-requires at mint time (missing = every git auth quit=1s; readable by
    group/other = key material at rest on a shared host).

    The VALUE resolves through ``paths.env_resolved()`` — the runtime cascade,
    host tier included — never ``paths.env_file``: reading that as a value
    source was the #1226 defect, and a key path set at the host tier would
    read as absent here while minting fine at runtime (a false FAIL). An
    unreachable resolver door is DISCLOSED as a WARN, never read as absence
    (the source_state rule: cannot-look and nothing-there need opposite
    remedies). An absent VALUE is the validator's warn, not this audit's.
    """
    from .env_tiers import ResolverUnavailable

    try:
        resolutions = paths.env_resolved(bot_name=bot.bot_id)
    except ResolverUnavailable as e:
        return [
            Finding(
                bot.bot_id,
                "missing_external",
                WARN,
                f"App private-key audit SKIPPED — env cascade door unreachable "
                f"({e}); this is a gap, not a pass",
            )
        ]
    res = resolutions.get("GITHUB_APP_PRIVATE_KEY_PATH")
    key_path = res.value if res else ""
    if not key_path:
        return []
    kp = Path(key_path).expanduser()
    if not kp.is_file():
        return [
            Finding(
                bot.bot_id,
                "missing_external",
                FAIL,
                f"GITHUB_APP_PRIVATE_KEY_PATH → {kp}, which does not exist — "
                "every git auth on this bot will fail loudly (helper quit=1) "
                "at first use",
            )
        ]
    mode = kp.stat().st_mode & 0o777
    if mode & 0o077:
        return [
            Finding(
                bot.bot_id,
                "denied_value",
                FAIL,
                f"App private key {kp} is mode {mode:o} — group/other-readable "
                "key material on a shared host; chmod 600 it",
            )
        ]
    return [Finding(bot.bot_id, "external_ref", INFO, f"App private key → {kp} (0{mode:o})")]


def _externals_report(
    bot: BotConfig, fleet: FleetConfig, paths: Paths
) -> list[Finding]:
    """Make the fleet's external coupling visible in one place (INFO), flag a
    declaration that blesses nothing (WARN — declaration rot), and fail on a
    by-construction external that is not there (FAIL). Surfaces every
    ``external_paths`` entry with the source values it actually blesses (so an
    over-broad ``/**`` silently covering a second use site is readable), plus the
    declared-by-construction externals: mount targets, the claudron vault path, a
    non-default account dir, and the two host files per-org git credential routing
    leans on. The default ``~/.claude`` account is the norm, not coupling, so it is
    not surfaced — a clean bot stays silent here."""
    from . import dotenv
    from .composer import _load_bot_fragments
    from .path_audit import (
        classified_source_paths,
        classify_grant_paths,
        classify_source_value,
        match_external,
    )

    findings: list[Finding] = []

    # Which declaration blesses which live source value. Source paths come from the
    # config walk + MCP fragments, plus the fleet-owned .env values a declaration may
    # exist solely to bless (host-tier ~/.env is out of scope, so home is not
    # injected here).
    classified = classified_source_paths(bot, _load_bot_fragments(bot, paths))
    for env_path, _severity in _env_tier_files(bot, fleet, paths):
        for key, value in dotenv.read(env_path).items():
            for path in classify_source_value(value):
                classified.append((f"{env_path.name}:{key}", path))

    denied_rules = set(bot.tool_permissions.deny)
    # Use the composer's grant audit to tell which paths require a declaration.
    grant_paths = {
        grant: set(classify_grant_paths(grant, []))
        for grant in bot.tool_permissions.allow
        if grant not in denied_rules
    }

    for decl in bot.external_paths:
        users = {prov for prov, path in classified if match_external(path, [decl])}
        users.update(
            f"tool_permissions.allow {grant}"
            for grant, unmatched in grant_paths.items()
            if unmatched and unmatched.difference(classify_grant_paths(grant, [decl]))
        )
        if users:
            findings.append(
                Finding(
                    bot.bot_id,
                    "external_ref",
                    INFO,
                    f"external_paths[{decl.path}] — {decl.purpose}; blesses "
                    f"{len(users)} source value(s): {', '.join(sorted(users))}",
                )
            )
        else:
            findings.append(
                Finding(
                    bot.bot_id,
                    "unused_declaration",
                    WARN,
                    f"external_paths[{decl.path}] — {decl.purpose}; matches no source "
                    "value (declaration rot — the dependency it guarded is gone, or "
                    "the reference was anchored/removed; drop it)",
                )
            )

    for name, target in sorted(bot.mounts.items()):
        findings.append(
            Finding(bot.bot_id, "external_ref", INFO, f"mount {name} → {target}")
        )
    if bot.claudron_vault_path:
        findings.append(
            Finding(
                bot.bot_id,
                "external_ref",
                INFO,
                f"claudron_vault_path → {bot.claudron_vault_path}",
            )
        )
    account_dir = fleet.accounts.get(bot.account)
    if account_dir and account_dir != "~/.claude":
        findings.append(
            Finding(
                bot.bot_id,
                "external_ref",
                INFO,
                f"account {bot.account} → {account_dir} (non-default config dir)",
            )
        )

    # Per-org git credential routing leans on two host files: the operator's own
    # ~/.gitconfig (included for identity — the git-identity-no-overrides guardrail
    # forbids composing a per-bot one) and gh's credential helper for undeclared
    # orgs. The include is the one that breaks quietly: git ignores a missing
    # include path without a word, so the bot goes on routing credentials
    # correctly while user.name/user.email vanish, surfacing only as
    # 'Author identity unknown' at the first commit with nothing pointing back at
    # the composed file. An absent host prerequisite belongs in the fresh-box gate.
    git = github_login.of_git(bot)
    if not git.plain:
        from .composer import _operator_gitconfig, _resolve_gh_executable

        # An App bot with a COMPOSED identity ([user] after the include) does
        # not depend on the include for user.email, so 'Author identity
        # unknown' cannot occur for it — a FAIL promising that symptom would
        # outlive its truth (D7 split). It still WARNs: the include also
        # carries aliases and the operator's non-identity config.
        app = bot.github_app
        # The missing-include FAIL softens to WARN only when the App identity
        # covers EVERY repo — i.e. a host-generic (global) identity. A per-org
        # identity (#1300) covers only the App's org repos; non-App repos still
        # rely on the operator include for user.email, so a missing include
        # there is a real 'Author identity unknown' FAIL, not a WARN.
        app_identity = bool(app and app.composes_identity and git.usual == github_login.APP)
        operator = _operator_gitconfig()
        if operator.is_file():
            findings.append(
                Finding(
                    bot.bot_id,
                    "external_ref",
                    INFO,
                    f"git identity include → {operator}",
                )
            )
        elif app_identity:
            findings.append(
                Finding(
                    bot.bot_id,
                    "missing_external",
                    WARN,
                    f"composed .gitconfig includes {operator}, which does not "
                    "exist — commit identity is safe (the composed App "
                    "identity supplies user.name/user.email), but any operator "
                    "aliases/config the include would carry are silently absent",
                )
            )
        else:
            findings.append(
                Finding(
                    bot.bot_id,
                    "missing_external",
                    FAIL,
                    f"composed .gitconfig includes {operator}, which does not "
                    "exist — git ignores a missing include silently, so "
                    "credential routing will work while user.name/user.email are "
                    "unset and every commit fails 'Author identity unknown'. Create "
                    "it (git config --global user.email …) or drop the declaration",
                )
            )
        if github_login.uses_app(bot):
            findings.extend(_app_key_findings(bot, paths))
        # gh fallback: emitted for git_credentials bots and org-scoped App
        # bots; a host-generic App suppresses it in the composed file, so
        # reporting it as an external would claim a dependency that is not
        # wired (coverage honesty).
        if (gh_bin := _resolve_gh_executable()) and git.usual == github_login.COMPUTER:
            findings.append(
                Finding(
                    bot.bot_id,
                    "external_ref",
                    INFO,
                    f"git credential fallback for undeclared orgs → {gh_bin}",
                )
            )
    return findings


def _orphan_unit_files(bot: BotConfig, fleet: FleetConfig, paths: Paths) -> list[Path]:
    """Stale supervision units in the bot dir — any ``*.service`` / ``*.plist``
    that is not the composed long-form ``<service_prefix>.<bot>`` name (e.g. a
    pre-naming short-form ``<bot>.plist`` orphan). The composer emits only the
    long-form, so anything else is dead cruft an older layout left behind."""
    bot_dir = paths.bot_runtime(bot.bot_id)
    valid = {
        f"{fleet.service_prefix}.{bot.bot_id}.service",
        f"{fleet.service_prefix}.{bot.bot_id}.plist",
    }
    orphans: list[Path] = []
    for pattern in ("*.service", "*.plist"):
        orphans.extend(f for f in sorted(bot_dir.glob(pattern)) if f.name not in valid)
    return orphans


def _orphan_unit_findings(
    bot: BotConfig, fleet: FleetConfig, paths: Paths
) -> list[Finding]:
    return [
        Finding(
            bot.bot_id,
            "orphan_unit",
            WARN,
            f"{f.name} — stale supervision unit, not the composed "
            f"{fleet.service_prefix}.{bot.bot_id} long-form; reap with "
            "`claudlobby host supervision reap-orphans --dry-run` (then --apply)",
        )
        for f in _orphan_unit_files(bot, fleet, paths)
    ]


def reap_orphan_units(
    fleet: FleetConfig, paths: Paths, bots: list[BotConfig] | None = None
) -> list[Path]:
    """Remove stale short-form supervision units; return the files removed.

    Freshbox owns recurrence: the composer emits only the long-form unit, so any
    short-form ``<bot>.plist`` left by an older layout is dead cruft, safe to reap.
    """
    removed: list[Path] = []
    for bot in bots if bots is not None else fleet.bots.values():
        for f in _orphan_unit_files(bot, fleet, paths):
            try:
                f.unlink()
                removed.append(f)
            except OSError:
                pass
    return removed


def _settings_findings(bot: BotConfig, fleet: FleetConfig, paths: Paths) -> list[Finding]:
    settings = compose_settings_local(bot, fleet, paths)
    perms = settings.get("permissions", {})
    triples = classify_grants(
        allow=perms.get("allow", []),
        deny=perms.get("deny", []),
        sourced=_sourced_grants(bot, fleet, paths),
        base=set(BASE_TOOLS),
        override=set(bot.tool_permissions.allow),
        asked=_sourced_ask_rules(bot, fleet, paths),
    )
    findings = [
        Finding(bot.bot_id, kind, sev, f"{grant} {_GRANT_KINDS[kind][1]}")
        for kind, sev, grant in triples
    ]
    findings.extend(_tier_a_findings(bot.bot_id, settings))
    return findings


def _native_findings(bot, fleet, paths, layout):
    from .config_install import change_effect
    from .config_plan import ConfigPlanBuilder
    from .config_staging import _stage_equipment
    from .context import Context

    findings = []
    directory = paths.bot_runtime(bot.bot_id)
    hook = layout.private_hook_file(paths, bot.bot_id)
    kinds = {directory / layout.instructions: "native_instructions",
             **{directory / relative: "native_settings" for relative in layout.project_policy},
             directory / layout.skills: "native_skills",
             directory / "tools": "native_tools"}
    if hook is not None:
        kinds[hook] = "native_hooks"
    try:
        # Inspect only the declared outputs. Never scan a private home or a
        # directory substituted for one of the selected regular files.
        for path, kind in kinds.items():
            if path.parent.resolve() != path.parent or path.is_symlink() or (
                    kind not in {"native_skills", "native_tools"} and path.is_dir()):
                raise ValueError("unexpected native output type")
        skills = resolve_effective_skills(bot, fleet, paths, is_manager=bot.bot_id in fleet.manager_bots())
        files, holds = layout.preview_runtime(Context(paths, fleet, {}, bot.bot_id), delay=0,
                                             skills=skills, cascade=None)
        if holds:
            findings.append(Finding(bot.bot_id, "native_runtime_unqualified", FAIL,
                                    "native execution and isolation still require qualification"))
        if "native_guidance_conflict" in holds:
            findings.append(Finding(bot.bot_id, "native_guidance_conflict", FAIL,
                                    "other guidance can override the bot instructions"))
        builder = ConfigPlanBuilder(paths.root, effects={})
        _stage_equipment(builder, bot, fleet, paths, None, {}, skills=skills)
        for target in layout.policy_files(paths, bot.bot_id)["settings"]:
            content, mode = files[target]
            builder.file(target, content.encode(), mode=mode)
        for path, kind in kinds.items():
            effect = change_effect(builder.changes[str(path)])
            if effect != "unchanged":
                findings.append(Finding(bot.bot_id, kind, FAIL, f"declared native {effect} differs"))
    except (OSError, ValueError, RuntimeError, KeyError):
        findings.append(Finding(bot.bot_id, "native_render_unavailable", FAIL,
                                "cannot compare selected native files"))
    return findings


def audit_bot(
    bot: BotConfig, fleet: FleetConfig, paths: Paths, *, home: Path | None = None
) -> list[Finding]:
    """Fresh-box self-containment findings for one composed bot. ``home`` (the CLI
    injects ``Path.home()``) opts the host-tier ``~/.env`` into the F5 rung; the
    default leaves a personal home untouched."""
    from .agent_cli import for_bot

    layout = for_bot(bot)
    if layout.claude_compat:
        findings = _settings_findings(bot, fleet, paths)
        findings.extend(_isolation_findings(bot, fleet, paths, home=home))
    else:
        findings = _native_findings(bot, fleet, paths, layout)
    findings.extend(_path_findings(bot, fleet, paths))
    findings.extend(_value_findings(bot, fleet, paths))
    findings.extend(_env_file_findings(bot, fleet, paths, home=home))
    findings.extend(_externals_report(bot, fleet, paths))
    findings.extend(_orphan_unit_findings(bot, fleet, paths))
    return findings


def _fleet_pulse_env_findings(
    fleet: FleetConfig, paths: Paths, *, home: Path | None = None
) -> list[Finding]:
    """#1120: a fleet-pulse escalation knob sitting in ANY ``.env`` tier.

    ``claudlobby/_runtime_scripts/fleet-pulse.sh`` runs from a composed timer unit that sources no
    ``.env`` at all — not the bot tier, not the fleet tier, not a host tier — and
    ``fleet notify`` and a message write's alert read the same keys from the
    active fleet.yaml block (#2234), so a ``FLEET_PULSE_*`` key in any tier
    reaches nothing and the script keeps its own default. The operator sees no
    change and cannot tell "ignored" from "applied, and the condition is
    genuinely still firing". That is the shape this rung exists to make
    audible: without it the only feedback is an audit weeks later.

    FAIL at every tier, deliberately, and not the F5 rung's tier-derived
    severity — for the same reason ``_env_secret_leak_findings`` departs from
    it: this is a high-precision signal rather than a heuristic. The key name is
    unambiguous and the placement is inert *wherever* it sits, so grading it by
    which file it is in would imply some tier works. None does.

    Keys come from :data:`FLEET_PULSE_ENV_KEYS`, the same mapping the composer
    emits from, so the guard cannot come to disagree with the emitter about
    which knobs exist. Values are masked (R4) — a chat id is an identifier.
    """
    from . import dotenv
    from .config import FLEET_PULSE_ENV_KEYS

    watched = set(FLEET_PULSE_ENV_KEYS.values())
    findings: list[Finding] = []
    seen: set[tuple[str, str]] = set()
    for bot in fleet.bots.values():
        for path, _severity in _env_tier_files(bot, fleet, paths, home=home):
            for key in dotenv.read(path):
                if key in watched and (str(path), key) not in seen:
                    seen.add((str(path), key))
                    findings.append(
                        Finding(
                            bot.bot_id,
                            "fleet_pulse_env_inert",
                            FAIL,
                            f"{path}: {key} is set but reaches nothing — the "
                            "composed fleet-pulse timer unit sources no .env, and "
                            "`fleet notify` and a message write's alert read the "
                            "fleet.yaml block, so this is silently ignored and the "
                            "script keeps its default. Move it to the fleet.yaml "
                            "`fleet_pulse:` block, which composes into the unit's "
                            "Environment=.",
                        )
                    )
    return findings


def audit_fleet(
    fleet: FleetConfig, paths: Paths, *, home: Path | None = None
) -> list[Finding]:
    """Fresh-box self-containment findings across every bot in the fleet."""
    findings: list[Finding] = []
    for bot in fleet.bots.values():
        findings.extend(audit_bot(bot, fleet, paths, home=home))
    # Fleet/host-scoped rung — the host-shared .env tiers are the same for every
    # bot, so scan them once (#792), not once per bot.
    findings.extend(_env_secret_leak_findings(fleet, paths, home=home))
    findings.extend(_fleet_pulse_env_findings(fleet, paths, home=home))
    findings.extend(_isolation_off_finding(fleet))
    return findings


def _isolation_off_finding(fleet: FleetConfig) -> list[Finding]:
    """ONE line for the bots with shared-config isolation off, the shipped
    default: what their deny lists do not name. INFO, since off is a supported
    state and a warning on every fleet would be scrolled past; but said, because
    137 correctly-shaped sibling rules otherwise read as "the bots are isolated"
    while transcripts, the credential and every .env tier are named by none."""
    from .isolation import CLASSES
    from .switches import by_key

    off = sorted(b.bot_id for b in fleet.bots.values()
                 if not b.isolation.shared_config)
    if not off:
        return []
    shown = ", ".join(off[:4]) + (f" (+{len(off) - 4} more)" if len(off) > 4 else "")
    return [Finding(
        "(fleet)", "isolation_off", INFO,
        f"shared-config isolation is off for {len(off)} of {len(fleet.bots)}"
        f" bot(s) ({shown}): no deny rule names {', '.join(CLASSES)}. Arm:"
        f" {by_key('shared-config-isolation').arm}")]


def has_failures(findings: list[Finding]) -> bool:
    """True if any finding is fail-severity — the gate blocks. Warns are advisory."""
    return any(f.severity == FAIL for f in findings)


def exits_nonzero(findings: list[Finding], *, strict: bool) -> bool:
    """Freshbox's exit contract: a FAIL always blocks; under ``--strict`` a WARN
    blocks too; INFO (the externals visibility report) never blocks — so
    ``freshbox --strict`` stays green on a clean fleet that merely lists its
    external surface, instead of exiting non-zero on every INFO line."""
    if has_failures(findings):
        return True
    return strict and any(f.severity == WARN for f in findings)
