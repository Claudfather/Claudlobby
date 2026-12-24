"""Reconcile declared credentials against stored values against equipped bots (#1104).

Nothing on this estate validated that a declared credential has a value, that a
stored value has a consumer, or that a declaration and its consumer name the
same key. The measured consequence: a VALID Railway token sat in a fleet-tier
`.env` that nothing read, a DEAD one was ambient and `creds-check` read that,
and the real consumer read a third source entirely. A good credential nobody
used, while the checker false-FAILed against a stale one.

THIS MODULE ANSWERS TWO OF THE THREE SHAPES, AND SAYS SO IN ITS OUTPUT.

    shape 1  declared, no value          -> OK / FAIL   (soundly decidable here)
    shape 2  value, no equipped consumer -> OK / FAIL   (soundly decidable here)
    shape 3  declaration and consumer
             name DIFFERENT keys         -> UNKNOWN, unless a consumer contract
                                            is published

Shape 3 is deliberately NOT attempted, and the reason is a rule this repo
already holds: *consume siblings by contract, never by assertion*. Discovering
that the `railway-ops` plugin agent reads `~/.railway/config.json` requires
grepping the plugin tree — inferring a sibling's behaviour from a snapshot of
its source. That is right today and silently wrong the next time the plugin
changes its read path, with no signal at the moment it turns wrong. It would
reproduce this issue's own defect one level up.

So shape 3 resolves only where the CONSUMER declares what it reads. Until that
contract exists, every integration reports:

    UNKNOWN - no consumer contract published for <integration>

**UNKNOWN is printed and counted, never silence and never OK.** This is the
load-bearing property of the whole module. A validator that quietly omits shape
3 is indistinguishable from one that checked and found nothing — which is
exactly the bug it was built to remove, recreated inside its own remedy. The
summary line therefore always carries an `unknown=` count, and a run where
every integration is UNKNOWN says so loudly rather than printing a clean bill.

THE VISIBILITY TRAP, which this module used to have and now reports on. It read
`Paths.env_file` — the FLEET `.env` when one exists, else the ROOT one, never
both — and called that "the tier this fleet reads". The runtime reads FOUR, so
a credential in `~/.env` was reported "absent from every tier" while the bot
resolved it fine at boot. The old shell credential probe, since replaced by `key_checks.py`
(#3400), had the mirror bug (it read root while being invoked per-fleet).

Resolution now goes through `Paths.env_resolved`, the same door the runtime
answers from, and every finding names the tier the value actually came from.
"Shadowed, not missing" is gone as a reported state — read correctly, the value
simply resolves. What replaces it is strictly worse and previously unreportable:
BLANKING, an empty assignment at a more specific tier beating a real value
upstream.

NO VALUE IS EVER EMITTED here. Presence, emptiness and tier are facts about a
credential; the credential itself is not, and this output goes into PR bodies
and chat. One door shows more: ``connector keys`` prints a key's last four
characters (``shown_ending``), to a person's own terminal only, so they can tell
one key from another. A pipe, a file, ``--json`` and a bot get "set".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .dotenv import read as read_env_file

# Frontmatter key a consumer would use to declare what it actually READS —
# the seam shape 3 closes through. Nothing publishes it yet, which is precisely
# what UNKNOWN reports. Named here so the reconciler consumes a contract rather
# than inventing one, and so the other half of #1104 has a target to fill.
CONSUMER_CONTRACT_KEY = "consumer_contract"


@dataclass
class Declaration:
    """A credential some equipped thing says it needs."""

    var: str
    source: str  # "railway", "github" ...
    kind: str  # "integration" | "mcp" | "git_credentials" | "telegram" | "project" | "tool"
    equipped_by: list[str] = field(default_factory=list)


@dataclass
class Finding:
    shape: int
    verdict: str  # OK | FAIL | UNKNOWN
    subject: str  # var name, or integration name for shape 3
    detail: str

    @property
    def is_failure(self) -> bool:
        return self.verdict == "FAIL"


# ----------------------------------------------------------------------
# Declaration side
# ----------------------------------------------------------------------


def parse_frontmatter_block(text: str, key: str) -> dict:
    """Pull one nested mapping out of a library file's YAML frontmatter.

    Hand-rolled rather than pulling yaml in, matching `dotenv.py`'s reasoning:
    the shape is fixed and shallow (`key:` then indented `VAR:` then indented
    attributes). A malformed block yields {} rather than raising — one bad
    integration file must not take out the whole inventory, and the file is
    reported as contributing nothing rather than silently as contributing
    correctly.
    """
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    front = text[3:end]

    out: dict[str, dict] = {}
    in_block = False
    current: str | None = None
    for raw in front.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        stripped = raw.strip()

        if indent == 0:
            in_block = stripped.rstrip(":") == key and stripped.endswith(":")
            current = None
            continue
        if not in_block:
            continue
        if indent == 2 and stripped.endswith(":"):
            current = stripped[:-1].strip()
            out[current] = {}
        elif indent >= 4 and current and ":" in stripped:
            attr, _, value = stripped.partition(":")
            out[current][attr.strip()] = value.strip()
    return out


class DeclarationsUnreadable(RuntimeError):
    """What a bot declares could not be read, so its credentials are unknown (#2968)."""

    def __init__(self, bot: str, exc: BaseException):
        self.bot = bot
        super().__init__(f"the credentials bot {bot} declares cannot be read: {exc}")


class Declared(list):
    """What a bot declares (`declared_by_bot`). ``unread`` has each of its tools that could not be read, with why: which
    keys such a tool reads is not known, and the rest of the bot's are."""

    def __init__(self, needs=()):
        super().__init__(needs)
        self.unread: dict[str, str] = {}


def declared_by_bot(name: str, bot, paths, *, projects) -> Declared:
    """The credentials one bot declares, each labelled with the surface declaring it.

    The one walk for this question (#2968). The hourly key check
    (`key_checks.check_fleet`) and doctor's `env-vars` rung read it through
    `declared_and_resolved`, and the reconcile through `declared_for_fleet`, so
    they cannot count two different sets for the same bot again. Its records
    are `mcp_resolve.RequiredVar`s. It reads the four surfaces the composer
    registers (`collect_env_contracts`), the fleet's `projects`, and the bot's
    tools:

    - `mcp_resolve.required_vars`: the bot's MCP fragments and integration
      docs, instance names applied, labelled `mcp/<fragment>` and
      `integration/<doc>`.
    - `github_app:`: the bot routes its git through the GitHub App, and the
      composer registers the App's three variables for it whether or not it is
      equipped with the App's MCP fragment (`collect_env_contracts`). They are
      labelled `mcp/github-app`, the fragment that holds their contract.
    - `git_credentials`: the variable holding each org's push token, labelled
      `git_credentials/<org>` (#2969). The composer registers these as well,
      and the bot's composed git config reads them at push time.
    - `telegram.token_env`: the variable holding the bot's Telegram token,
      labelled `telegram/<bot>`, unless it names the channel plugin's own
      `TELEGRAM_BOT_TOKEN`, whose home is the channel's own `.env`; the
      composer skips that one too. The key check has a Telegram check of its
      own for each channel bot, which reads no declaration, so this one adds
      no second Telegram row there.
    - a project's `validation.preview.bypass_env` in projects.yaml: the
      variable holding the secret its preview tier uses to pass the provider's
      deployment protection, labelled `project/<key>` (#2489). The bot needs it
      when its `scope.repos` reach the project (`config.shares_repo`) or it
      keeps the project's git copy. A value that is not a variable name
      declares nothing. The key check has no check for it, so it reads "not
      checked" there when it is set.
    - `env:` of each of the bot's `tools:` (`tool.yaml`): the variables that
      tool reads when it runs, labelled `tool/<name>` (#3401). It is a list of
      names, or one name, which says nothing about which one is a key, so each
      counts as one unless another surface of the bot says it is not. A name no
      key can have (`dotenv.name_refusal`) and the channel plugin's
      `TELEGRAM_BOT_TOKEN` do not count: the bot gets those from its
      `bot.conf`, its launch or its channel. The key check has a check only for
      one that another surface declares too.

    A walk that raises refuses, with `DeclarationsUnreadable` naming the bot:
    read as declaring nothing, that bot's credentials would go unchecked with
    no word said. A tool that cannot be read is in ``unread`` instead, for each
    reader to say so and go on with every other key.
    """
    from .config import GITHUB_APP_ENV_VARS, TELEGRAM_PLUGIN_TOKEN_VAR, shares_repo
    from .dotenv import name_refusal
    from .known_values import SHELL_IDENT_RE
    from .mcp_resolve import RequiredVar, required_vars
    from .tool_resolve import load_tool_manifest

    try:
        needed = list(required_vars(bot, paths))
    except Exception as exc:  # noqa: BLE001 - any failure leaves them unknown
        raise DeclarationsUnreadable(name, exc) from exc
    if getattr(bot, "github_app", None):
        needed += [RequiredVar(var, "fleet", None, description, True, None, "mcp/github-app")
                   for var, description in GITHUB_APP_ENV_VARS.items()]
    for org, var in sorted((getattr(bot, "git_credentials", None) or {}).items()):
        needed.append(RequiredVar(var, "fleet", None, f"GitHub token for the {org} org (git push)",
                                  True, None, f"git_credentials/{org}"))
    telegram = getattr(bot, "telegram", None)
    if telegram and telegram.token_env and not telegram.token_env_is_self_referential:
        needed.append(RequiredVar(telegram.token_env, "bot", None, "Telegram bot token",
                                  True, None, f"telegram/{name}"))
    kept = {project.name for project in getattr(bot, "projects", ()) or ()}
    for key, project in sorted((projects or {}).items()):
        var = (project.validation.preview or {}).get("bypass_env")
        if (isinstance(var, str) and SHELL_IDENT_RE.fullmatch(var)
                and (key in kept or shares_repo(bot, project))):
            needed.append(RequiredVar(var, "fleet", None, f"preview bypass secret of project {key}",
                                      True, None, f"project/{key}"))
    is_key, declared = {need.name: need.secret for need in needed}, Declared()
    for tool in getattr(bot, "tools", None) or ():
        try:
            folder = paths.find_library_dir("tools", tool.name)
            if folder is None:
                raise ValueError(f"tool '{tool.name}' not in any library/tools/")
            read = load_tool_manifest(folder).get("env")
            read = [] if read is None else [read] if isinstance(read, str) else read
            if not isinstance(read, list):
                raise ValueError(f"tool '{tool.name}': env: is not a list of names")
        except Exception as exc:  # noqa: BLE001 - as above
            declared.unread[tool.name] = str(exc)
            continue
        needed += [RequiredVar(var, "fleet", None, f"read by the tool {tool.name}", is_key.get(var, True), None,
                               f"tool/{tool.name}")
                   for var in read
                   if isinstance(var, str) and name_refusal(var) is None and var != TELEGRAM_PLUGIN_TOKEN_VAR]
    seen: set[tuple[str, str]] = set()
    for req in needed:
        if (req.name, req.origin) not in seen:
            seen.add((req.name, req.origin))
            declared.append(req)
    return declared


def declared_and_resolved(fleet, paths, *, resolve=None) -> dict[str, tuple[list, dict]]:
    """Each bot's declarations (`declared_by_bot`) and the values it gets, by bot
    id: what its four `.env` levels resolve to (`env_tiers.resolve`, the levels
    its session starts with), and over those what fleet.yaml gives the bot itself
    (`env_tiers.with_fleet_yaml`).

    The hourly key check, doctor's `env-vars` rung, `connector keys` and the
    reconcile all read this, so they see the same keys with the same values and
    the same origins; one doctor run reads it once. One
    resolver run per bot, as many at a time as the key check sends requests.
    Raises `DeclarationsUnreadable` or `env_tiers.ResolverUnavailable`.
    """
    from concurrent.futures import ThreadPoolExecutor

    from . import env_tiers
    from .key_checks import _WORKERS

    resolve = resolve or env_tiers.resolve
    names = sorted(fleet.bots)
    projects = getattr(fleet, "projects", None) or {}

    def read(bot_id):
        bot = fleet.bots[bot_id]
        return (declared_by_bot(bot_id, bot, paths, projects=projects),
                env_tiers.with_fleet_yaml(resolve(paths, bot_name=bot_id, fleet_name=fleet.name), bot_id, bot, paths))

    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        return dict(zip(names, pool.map(read, names)))


def shown_ending(value: str) -> str:
    """What a person's own terminal shows of a key, and nothing else may: its last
    four characters, or "set" for a value under 12, of which four say too much, and for
    a private key, which ends as every other one does."""
    return f"ending in {value[-4:]}" if len(value) >= 12 and not value.endswith("----") else "set"


def unset(res) -> str | None:
    """Why a value a bot needs cannot work, from its resolution (an
    `env_tiers.Resolution`, or None): "missing" when no level sets it, "empty"
    when the level that wins sets it empty, None when it has a value.

    An empty assignment wins (`env_tiers`), so either way the bot runs without
    the key. Doctor's `env-vars` rung and the key check read this one rule,
    and both count either answer as a failure.
    """
    if res is None:
        return "missing"
    return None if res.value else "empty"


def declared_for_fleet(fleet, paths) -> tuple[Declared, set[str]]:
    """(declarations, equipped integration names), via the SHIPPED resolver.

    Declarations come from `declared_by_bot`, the walk the key check reads
    too (#2968), which reaches the library through `mcp_resolve.required_vars`,
    never through a private scan of it. That is not a stylistic preference —
    the first version of this module regex-scraped `${VAR}` out of MCP
    fragments and reported `TOKEN` as an unsatisfied credential on the live
    estate. The fragment really does say `${TOKEN}`, but the contract scopes it
    per instance, so the name that must actually exist is `NOTION_TOKEN` —
    which was present the whole time. A hand-rolled reader disagreed with the
    framework's own resolver and manufactured a FAIL, in a tool built because a
    checker reading the wrong key produced a false FAIL.

    `required_vars` also walks integration docs, so both declaration surfaces
    arrive already canonicalised and instance-prefixed.

    A bot whose declarations cannot be read refuses the whole read
    (`DeclarationsUnreadable`, naming the bot). This door used to skip such a
    bot, so the reconcile and the doctor read it as declaring nothing while the
    daily check refused (#2968). A tool that cannot be read is in the list's
    ``unread``.
    """
    found = Declared()
    by_var: dict[tuple[str, str], Declaration] = {}
    integrations: set[str] = set()

    bots = getattr(fleet, "bots", {})
    projects = getattr(fleet, "projects", None) or {}
    for bot_name in sorted(bots):
        bot = bots[bot_name]
        for name in getattr(bot, "integrations", []) or []:
            integrations.add(name)
        needs = declared_by_bot(bot_name, bot, paths, projects=projects)
        found.unread |= getattr(needs, "unread", {})
        for req in needs:
            # The walk labels its ORIGIN "integration/<name>", "mcp/<name>",
            # "git_credentials/<org>", "telegram/<bot>", "project/<key>" and "tool/<name>". Split on that
            # rather than testing membership in the equipped-integration set,
            # which silently mislabelled every integration var as mcp because
            # the prefixed string never matched a bare name. Read `.origin`,
            # never `.source` — since #1214 the latter is the resolver
            # descriptor and would partition to garbage.
            kind, _, short = req.origin.partition("/")
            if kind not in ("integration", "mcp", "git_credentials", "telegram", "project", "tool"):
                kind, short = "mcp", req.origin
            # A tool can have the name of a connector, and is still another thing that needs it.
            key = (req.name, req.origin if kind == "tool" else short)
            decl = by_var.get(key)
            if decl is None:
                decl = Declaration(var=req.name, source=short, kind=kind)
                by_var[key] = decl
            if bot_name not in decl.equipped_by:
                decl.equipped_by.append(bot_name)

    for decl in by_var.values():
        decl.equipped_by.sort()
    found += sorted(by_var.values(), key=lambda d: (d.var, d.source))
    return found, integrations


# ----------------------------------------------------------------------
# Value side
# ----------------------------------------------------------------------


def env_tiers(paths) -> list[tuple[str, Path, dict]]:
    """[(tier label, path, vars)] for every tier that EXISTS, least specific first.

    All FOUR tiers the runtime sources — host, root, fleet, bot — enumerated
    through the runtime's own resolver rather than a local rule. It used to
    enumerate root and fleet only, which is why a credential placed in ``~/.env``
    was reported "absent from every tier" while the bot resolved it fine at boot
    (#1226). Enumerating fewer tiers than the runtime is not a smaller answer;
    it is a wrong one.
    """
    tiers: list[tuple[str, Path, dict]] = []
    for tier in paths.env_tiers():
        if not tier.exists or tier.path is None:
            continue
        label = tier.tier
        if label == "fleet" and getattr(paths, "fleet_dir", None):
            label = f"fleet:{Path(paths.fleet_dir).name}"
        tiers.append((label, tier.path, read_env_file(tier.path)))
    return tiers


def resolved_view(paths) -> tuple[str, dict, dict]:
    """(label, {var: value}, {var: Resolution}) — what a BOOT would actually see.

    This replaces ``visible_tier``, whose name and docstring had become a
    description of the defect: it called ``Paths.env_file`` "the ONE tier this
    fleet actually reads" when the runtime reads FOUR. That reasoning was sound
    before the cascade existed — a second private resolution rule is how the
    root-versus-fleet split became invisible — but ``Paths.env_file`` is the
    WRITE target, and after #1226 defending it as the read path defends the bug.

    Values come from ``Paths.env_resolved`` so this module and the runtime
    cannot disagree, which is the property the whole workstream exists to
    establish. NOTE the bot tier is not included: reconciliation is fleet-scoped
    and there is no single bot to name, so a var overridden only inside one bot
    is deliberately out of view here and ``claudlobby config explain --bot`` is
    the door that answers per-bot. A declared key that is not in this view is
    called absent only after each bot that declares it was asked (`_own_way`).
    """
    resolutions = paths.env_resolved()
    return (
        "cascade(host->root->fleet)",
        {name: r.value for name, r in resolutions.items()},
        resolutions,
    )


# ----------------------------------------------------------------------
# Reconciliation
# ----------------------------------------------------------------------


def _own_way(var: str, bot_name: str, bot, needs, values) -> str | None:
    """Where the bot gets ``var``, in words, when the fleet's own levels do not
    give it: its own `.env`, fleet.yaml, or, for its Telegram token, its
    channel's `.env`. None when it gets it nowhere."""
    from .env_tiers import place
    from .key_checks import channel_token

    found = values.get(var)
    if not unset(found):
        return place(found.tier, bot_name)
    if any(need.name == var and need.origin == f"telegram/{bot_name}" for need in needs) and channel_token(bot):
        return f"the channel of {bot_name}"
    return None


def reconcile(
    paths, fleet, library_dir: Path | None = None
) -> tuple[list[Finding], dict]:
    """(findings, scope). Shapes 1 and 2 decided; shape 3 reported UNKNOWN."""
    library_dir = Path(library_dir or paths.base_library)
    declarations, integrations = declared_for_fleet(fleet, paths)

    label, visible, resolutions = resolved_view(paths)
    tiers = env_tiers(paths)
    all_tier_vars: dict[str, list[str]] = {}
    for tier_label, _path, values in tiers:
        for var, value in values.items():
            if str(value).strip():
                all_tier_vars.setdefault(var, []).append(tier_label)

    findings: list[Finding] = []
    unread = getattr(declarations, "unread", {})
    findings += [Finding(1, "UNKNOWN", f"tool {tool}", f"which keys it reads is not known: {why}")
                 for tool, why in sorted(unread.items())]

    # ---- shape 1: declared, no value ---------------------------------
    seen: set[str] = set()
    each: dict = {}  # what each bot gets, read once and only when some key is not in the fleet's own levels
    for decl in sorted(declarations, key=lambda d: (d.var, d.source)):
        if decl.var in seen:
            continue
        seen.add(decl.var)
        value = str(visible.get(decl.var, "")).strip()
        sources = ", ".join(
            sorted({f"{d.kind}:{d.source}" for d in declarations if d.var == decl.var})
        )
        res = resolutions.get(decl.var)
        if value:
            findings.append(
                Finding(
                    1,
                    "OK",
                    decl.var,
                    f"declared by {sources}; resolves from the "
                    f"{res.tier if res else '?'} tier",
                )
            )
            continue
        each = each or declared_and_resolved(fleet, paths)
        users = sorted({bot for d in declarations if d.var == decl.var for bot in d.equipped_by})
        ways = {bot: _own_way(decl.var, bot, fleet.bots[bot], *each[bot]) for bot in users}
        without = [bot for bot, way in ways.items() if way is None]
        if not without:
            findings.append(Finding(1, "OK", decl.var, f"declared by {sources}; each bot that declares it has a value "
                                                       f"of its own: {', '.join(ways.values())}"))
            continue
        if res is not None and res.blanked_upstream:
            # "Shadowed, not missing" used to be reported here as a special
            # case. With the cascade read correctly it stops being a state at
            # all — the value simply resolves. What remains, and is strictly
            # worse, is BLANKING: an EMPTY assignment at a more specific tier
            # beating a real value upstream. Sourcing is assignment, so the
            # empty one wins and the integration gets "". This is the live
            # #1213 shape and it has no other reporter.
            findings.append(
                Finding(
                    1,
                    "FAIL",
                    decl.var,
                    f"declared by {sources}; assigned EMPTY at the {res.tier} tier, "
                    f"which BLANKS the real value at: "
                    f"{', '.join(res.blanked_upstream)}. Delete the empty "
                    f"assignment — adding the value again at the same tier "
                    f"changes nothing",
                )
            )
        elif decl.var in visible:
            # Present as a KEY but empty. Distinct from absent, and the remedy
            # differs: someone already provisioned the slot and left it blank,
            # rather than nobody knowing the credential was needed. Collapsing
            # the two sends a reader looking for a declaration that is already
            # there.
            findings.append(
                Finding(
                    1,
                    "FAIL",
                    decl.var,
                    f"declared by {sources}; key present but EMPTY at the "
                    f"{res.tier if res else '?'} tier (nothing upstream to fall "
                    f"back to)",
                )
            )
        else:
            findings.append(
                Finding(
                    1,
                    "FAIL",
                    decl.var,
                    f"declared by {sources}; absent from every tier "
                    f"({label}), and none of its own was found for {', '.join(without)}",
                )
            )

    # ---- shape 2: value, no equipped consumer ------------------------
    declared_vars = {d.var for d in declarations}
    for var in sorted(all_tier_vars):
        if var in declared_vars:
            continue
        findings.append(
            Finding(
                2,
                "UNKNOWN" if unread else "FAIL",
                var,
                f"value stored in {', '.join(all_tier_vars[var])}; no equipped bot declares it"
                + (", but a tool that could not be read may" if unread else ""),
            )
        )

    # ---- shape 3: UNKNOWN unless a consumer contract exists -----------
    for name in sorted(integrations):
        path = library_dir / "integrations" / f"{name}.md"
        contract = {}
        if path.is_file():
            contract = parse_frontmatter_block(
                path.read_text(encoding="utf-8", errors="replace"),
                CONSUMER_CONTRACT_KEY,
            )
        if contract:
            findings.append(
                Finding(
                    3,
                    "OK",
                    name,
                    f"consumer contract published: {', '.join(sorted(contract))}",
                )
            )
        else:
            findings.append(
                Finding(
                    3, "UNKNOWN", name, f"no consumer contract published for {name}"
                )
            )

    scope = {
        "fleet_visible_tier": label,
        "tiers_present": [t[0] for t in tiers],
        "integrations_equipped": sorted(integrations),
        # A fragment counts only where a bot is equipped with it: a bot routed
        # through `github_app:` declares the App's variables under the App
        # fragment's name without being equipped with it (#2968).
        "mcp_equipped": sorted({d.source for d in declarations if d.kind == "mcp"}
                               & {entry.name for bot in getattr(fleet, "bots", {}).values()
                                  for entry in getattr(bot, "mcp", []) or []}),
        "declarations": len(declarations),
    }
    return findings, scope


def format_report(findings: list[Finding], scope: dict) -> str:
    lines = [
        "credential reconcile (#1104) — shapes 1 and 2 decided, shape 3 NOT attempted",
        f"  tiers present: {', '.join(scope['tiers_present']) or '(none)'}",
        f"  tier this fleet reads: {scope['fleet_visible_tier']}",
        f"  equipped: {len(scope['integrations_equipped'])} integrations, "
        f"{len(scope['mcp_equipped'])} mcp servers, {scope['declarations']} declarations",
        "",
    ]
    for shape, title in (
        (1, "shape 1 — declared, no value"),
        (2, "shape 2 — value, no equipped consumer"),
        (
            3,
            "shape 3 — declaration vs consumer key (NOT ATTEMPTED — contract required)",
        ),
    ):
        rows = [f for f in findings if f.shape == shape]
        lines.append(f"{title}  [{len(rows)}]")
        if not rows:
            lines.append("    (nothing equipped contributes to this shape)")
        for row in rows:
            lines.append(f"    {row.verdict:<7} {row.subject:<34} {row.detail}")
        lines.append("")

    fails = sum(1 for f in findings if f.verdict == "FAIL")
    unknown = sum(1 for f in findings if f.verdict == "UNKNOWN")
    ok = sum(1 for f in findings if f.verdict == "OK")
    lines.append(f"summary: ok={ok} fail={fails} unknown={unknown}")
    if gaps := sum(1 for f in findings if f.shape == 3 and f.verdict == "UNKNOWN"):
        lines.append(
            f"  {gaps} UNKNOWN means shape 3 was NOT checked for those integrations — "
            "no consumer contract exists to check against. This is a gap, not a pass."
        )
    return "\n".join(lines)


def exits_nonzero(findings: list[Finding]) -> bool:
    """UNKNOWN alone never fails the run — it is a disclosed gap, not a defect."""
    return any(f.is_failure for f in findings)
