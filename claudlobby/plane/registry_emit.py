"""The registry emitter (Phase 2b — spec §9b/§18), run by activation.

One SCAN per fleet per activated configuration: assemble the §9b entity
payloads from the composed fleet state, emit them as `registry_snapshot`
events (cause=generate, one
scan_id), diff the db's prior entity set against what this scan enumerated
to emit TOMBSTONES (deletion is the one underivable operation), then close
with the `scan_completed` declaration that makes those tombstones valid
(round-3 F11: the join is by scan_id, never by time).

Assembly is DETERMINISTIC by construction — sorted lists, content hashes,
no timestamps inside payloads — because the ingest hash gate depends on it:
an unchanged estate re-scanned must suppress every row, or every generate
would write a full keyframe set.

Scope honesty: a scan enumerates ONE fleet plus the host-global surfaces
(host, vault, shared library). Tombstone eligibility is limited to that
scope — another fleet's bots are NOT missing just because this fleet's scan
did not name them. Scope membership is derivable from alias conventions
(``bot:<fleet>/…``, ``<fleet>/<key>``, ``shared/…``) and the scan_completed
declaration names its scope string.

Default ON since the defaults flip (chunk N): a keyframe of what the fleet IS
is what every metric sample joins to, and a plane whose registry lane never
ran renders an estate of unnamed uids. First-fleet setup, and adding a team or
a bot, REQUIRE the scan and refuse the values that would turn it off
(activation_scan_refusal says which and why). Only the retired generate hook,
which the harness still drives, reads them as an opt-out; it is NON-BLOCKING
(a scan failure logs and never breaks generate). NOTE the carrier split: ``fleet.yaml env:`` reaches composed
``bot.conf`` (runtime doors and hooks read it) but does NOT reach the scan —
only the .env tier does, through the runtime's own tier cascade.

F11 boundary: this emitter enforces the PREVENTION half — incomplete
enumerations never tombstone, empty-but-complete tombstones its scope.
The VALIDATION half lives in ``queries.py`` (the shared effective-rows
CTE — see ``_F11_COMPLETION_JOIN``), and the write side consults the
same definition for suppression (``REG_CURRENT_KEYS_SQL`` below;
chunk B closed the IOU this paragraph used to carry).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from .. import connectors
from ..claude_version import measure as measure_claude_version
from ..claudron_compat import COMPAT_FLOOR
from ..paths import INSTRUCTION_FILE_NAMES, _iter_fleet_dirs
from .canonical import CanonicalizationError, canonical_hash

log = logging.getLogger("claudlobby.plane.registry")

# Library categories are DISCOVERED, never hand-listed: the shipped list
# missed `integrations` (never keyframed, never tombstonable) and scanned a
# nonexistent `voices` dir — the #1009 hand-list class, made worse here by
# the hash gate freezing the omission forever (gauntlet round 1).
def _library_kinds(paths) -> list[str]:
    kinds: set[str] = set()
    for base in (paths.base_library,
                 getattr(paths, "overlay_library", None)):
        if base and base.is_dir():
            kinds.update(
                d.name for d in base.iterdir()
                if d.is_dir() and not d.name.startswith(".")
                and d.name not in ("__pycache__", "connectors"))  # see library_items
    return sorted(kinds)

_SCHEMA = "1"


def _file_hash(p: Path) -> str:
    # sha256:-prefixed like canonical_hash — ONE hash rendering estate-wide
    # (CANON_V1); a probe-facet emitter re-hashing the same item must
    # reproduce the exact string or every item flickers between emitters.
    return "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest()


def _tree_hash(d: Path) -> str:
    pairs = []
    for f in sorted(d.rglob("*")):
        if f.is_file():
            pairs.append([str(f.relative_to(d)), _file_hash(f)])
    return canonical_hash(pairs)


def _hash_or_none(p: Path) -> str | None:
    try:
        return _file_hash(p)
    except OSError:
        return None


def _fallback_normalize(obj):
    """Total, deterministic normalization for the fallback hash: dict keys
    sorted by repr (mixed int/bool/str keys — YAML 1.1's `on:`/`2026:` — must
    never raise: the r1 fallback's own sorted() re-created the vaporize one
    level down, probed r2); sets sorted by repr (a raw set repr is
    PYTHONHASHSEED-nondeterministic across processes — keyframe churn)."""
    if isinstance(obj, dict):
        return [[repr(k), _fallback_normalize(v)]
                for k, v in sorted(obj.items(), key=lambda kv: repr(kv[0]))]
    if isinstance(obj, (list, tuple)):
        return [_fallback_normalize(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return sorted(repr(v) for v in obj)
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return repr(obj)


def _safe_hash(obj) -> str:
    """canonical_hash that DEGRADES instead of raising: CANON_V1 refuses
    floats and non-string keys, and one such value in a project's raw YAML
    must not vaporize the whole scan (gauntlet r1 measured; r2 hardened the
    fallback itself). The fallback is json-over-a-total-normalizer —
    deterministic across processes, which is all the hash gate needs."""
    try:
        return canonical_hash(obj)
    except (CanonicalizationError, TypeError, ValueError):
        blob = json.dumps(_fallback_normalize(obj), sort_keys=False,
                          ensure_ascii=False, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(blob.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Payload assembly (§9b — deterministic, volatile facts excluded per F12)
# ---------------------------------------------------------------------------

def host_payload(paths) -> dict:
    disk = shutil.disk_usage("/")
    try:
        page = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        ram_mb = int(page / (1024 * 1024))
    except (ValueError, OSError, AttributeError):
        ram_mb = 0
    # The version the fleet launches, from the runtime's own reader (#1772).
    claude = measure_claude_version(paths)
    # The mutable data directory's Git revision says nothing about the package
    # performing composition. This is artifact provenance, not a host release ID.
    clv = paths.package.artifact_id
    system_yaml = paths.package.system_yaml
    # paths._iter_fleet_dirs — the ONE nested-aware fleet walk. The shipped
    # depth-1 glob measured [] on the live nested-vault host (gauntlet r1);
    # spec: "fleet aliases from manifests — NEVER process inference".
    declared_fleets = sorted(
        d.name for d in _iter_fleet_dirs(paths.root / "local")
        if (d / "fleet.yaml").is_file())
    system = {
        "claudlobby_version": clv or "unknown",
        "claude_version": claude.version,
        "python_version": platform.python_version(),
        # host_jobs/plugins/emitters: the daily PROBE facet owns the
        # enrolled-state walk (cause=probe); generate records the
        # install identity only — an empty list here is "not scanned
        # by this cause", disclosed by the cause column itself.
        "host_jobs": [],
        "plugins": [],
        "emitters": [],
        "defaults_tier_hash": _hash_or_none(system_yaml) or "absent",
    }
    # Only when unmeasured. generate writes with its own contract, but a
    # keyframe spooled on a busy db is drained by the daemon, and a daemon older
    # than this field quarantines the key (#1724). A measured keyframe keeps the
    # shape every daemon accepts.
    if not claude.measured:
        system["claude_version_unmeasured"] = claude.why
    return {
        "aliases": {"hostname": platform.node()},
        "os": "darwin" if platform.system() == "Darwin" else "linux",
        "arch": platform.machine(),
        "kernel": platform.release(),
        "ram_total_mb": ram_mb,
        "disk_total_gb": int(disk.total / (1024 ** 3)),
        "system": system,
        "declared_fleets": declared_fleets,
        "schema_version": _SCHEMA,
    }


def _fleet_vault_path(fleet) -> str | None:
    # the fleet-tier value lives in defaults (config.py merges it there);
    # FleetConfig has no claudron_vault_path attr — the shipped getattr
    # returned None forever (gauntlet r1)
    return (fleet.defaults or {}).get("claudron_vault_path") or None


def vault_payload(paths, fleet) -> dict | None:
    vp = _fleet_vault_path(fleet) or next(
        (b.claudron_vault_path for b in fleet.bots.values()
         if b.claudron_vault_path), None)
    if not vp:
        return None
    vpath = Path(vp).expanduser()
    if not vpath.is_dir():
        return None
    try:
        remote = subprocess.run(
            ["git", "-C", str(vpath), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        remote = ""
    gitignore = vpath / ".gitignore"
    safe = False
    try:
        gi = gitignore.read_text()
        safe = ("runtime" in gi) and (".env" in gi)
    except OSError:
        pass
    # the floor summary = the highest slated release across the capability
    # tuple (deterministic; "pinned SHA" entries sort in but never win a
    # semver max). ok is None, NEVER a hardcoded True: no compat probe runs
    # here, and a fabricated verdict frozen by the hash gate is the §16 sin
    # this whole lane exists to kill (gauntlet r1 — the shipped True lied,
    # and the shipped getattr FLOOR fallback made floor permanently
    # "unset": under a hash gate, defaulted getattr is strictly worse than
    # the bare attribute).
    # semver-SHAPED entries only, compared as int tuples: the lexical max
    # returned 'unbuilt — demand-gated' on the live floor (it sorts after
    # every digit) and '0.10.0' < '0.9.0' lexically — both probed, and the
    # hash gate would have frozen the wrong floor forever (gauntlet r2).
    _semver = [tuple(int(x) for x in c.default_order_release.split("."))
               for c in COMPAT_FLOOR
               if re.fullmatch(r"\d+\.\d+\.\d+", c.default_order_release)]
    floor = ".".join(str(x) for x in max(_semver)) if _semver else "none"
    return {
        "alias": vpath.name,
        "role": "primary",
        "mount_path": str(vpath),
        "remote": remote,                      # sensitive (§11) at render
        "compat": {"floor": floor, "ok": None},
        "carries_fleets": (vpath / "local").is_dir()
                          or "local" in vpath.parts,
        "gitignore_safe": safe,
        "schema_version": _SCHEMA,
    }


def _mission_file(paths, rel: str | None) -> dict | None:
    if not rel:
        return None
    # fleet_config_dir / rel — the composer's own resolution (composer.py
    # resolves this exact field the same way), and Path(dir) / "/abs"
    # yields the absolute path anyway, so ONE expression covers both; the
    # stored path is absolute (CANON_V1 producer's duty). The shipped
    # CWD-dependent fallback flickered the hash per invocation dir
    # (gauntlet r1, measured).
    base = getattr(paths, "fleet_config_dir", None) or paths.root
    p = base / rel
    h = _hash_or_none(p)
    return {"path": str(p), "content_hash": h} if h else None


def fleet_payload(paths, fleet, vault_rev: str | None) -> dict:
    defaults = fleet.defaults or {}
    tier_lists = {}
    for k in ("skills", "mcp", "guardrails", "protocols", "expertise",
              "permissions", "hooks"):
        tier_lists[k] = canonical_hash(defaults.get(k) or [])
    return {
        "alias": fleet.name,
        "service_prefix": fleet.service_prefix,
        # Written only when set: a daemon from before the field quarantines a key it doesn't know (#1724).
        **({"display_name": fleet.display_name} if fleet.display_name else {}),
        "mission": fleet.mission,
        "mission_file": _mission_file(paths, fleet.mission_file),
        "manager": fleet.manager,
        "groups": [
            {"name": t.name, "manager": t.manager,
             "members": sorted(t.workers), "mission": None}
            for t in sorted(fleet.teams.values(), key=lambda t: t.name)
        ],
        "org_edges": [
            {"bot": b, "reports_to": fleet.bots[b].reports_to}
            for b in sorted(fleet.bots)
        ],
        "roster": sorted(fleet.bots),
        "defaults_summary": {
            "model": str(defaults.get("model") or ""),
            "effort": defaults.get("effort"),
            "account": str(defaults.get("account") or "default"),
            "list_tier_hashes": tier_lists,
        },
        "env_keys": sorted((defaults.get("env") or {}).keys()),
        "jobs": [],                           # probe facet (see host note)
        "plugins_additional": sorted(
            getattr(fleet.plugins, "additional", []) or []),
        "vault_binding": {
            "vault_uid": None,
            "path": str(_fleet_vault_path(fleet) or ""),
        },
        "telegram": ({"group_alias": "fleet-group"}
                     if fleet.telegram_group_chat_id else None),
        "declared_hash": _hash_or_none(paths.fleet_yaml) or "unknown",
        "vault_rev": vault_rev,
        "schema_version": _SCHEMA,
    }


def project_payload(paths, fleet, proj, vault_rev: str | None) -> dict:
    validation = getattr(proj, "validation", None)
    tier = getattr(validation, "tier", None) or "review"
    return {
        "key": proj.key,
        "title": proj.title,
        "repos": sorted(proj.repos),
        "tier": tier,
        "validation_hash": _safe_hash(
            getattr(proj, "raw", {}).get("validation") or {}),
        "mission_file": _mission_file(paths, proj.mission_file),
        "declared_hash": _safe_hash(getattr(proj, "raw", {}) or {}),
        "vault_rev": vault_rev,
        "schema_version": _SCHEMA,
    }


def _composer():
    from .. import composer as _c   # lazy: composer imports this package
    return _c


def bot_payload(paths, fleet, bot, vault_rev: str | None) -> dict:
    tp = bot.tool_permissions
    posture = {
        "permissions_mode": bot.permission_mode or (
            "dangerously_skip" if bot.dangerously_skip_permissions
            else "acceptEdits"),
        "tool_allow": sorted(getattr(tp, "allow", []) or []),
        "tool_deny": sorted(getattr(tp, "deny", []) or []),
        "sandbox": {
            "enabled": getattr(bot.sandbox, "enabled", None),
            "auto_allow_bash": getattr(bot.sandbox, "auto_allow_bash", None),
            "config_hash": _safe_hash(
                {k: v for k, v in vars(bot.sandbox).items()
                 if not k.startswith("_")}),
        },
        "permissions_grants": {
            "count": len(bot.permissions),
            "hash": canonical_hash(sorted(bot.permissions)),
        },
        "hooks": [
            {"event": event, "matcher": h.get("matcher"),
             "cmd_hash": canonical_hash(h)}
            for event in sorted(bot.hooks)
            for h in bot.hooks[event]
        ],
        "env_keys": sorted(bot.env.keys()),
        "rc_enabled": bot.remote_control,
        "telegram": {
            "chat_alias": None,
            "require_mention": bot.telegram.require_mention,
        },
        "git_credentials_profile": (
            sorted(bot.git_credentials)[0] if bot.git_credentials else None),
    }
    group = next(
        (t.name for t in fleet.teams.values()
         if bot.bot_id in t.workers or t.manager == bot.bot_id), None)
    equipment = {
        "expertise": sorted(bot.expertise),
        "voice": bot.voice,
        "skills": sorted(_composer().resolve_effective_skills(
            bot, fleet, paths,
            is_manager=bot.bot_id in fleet.manager_bots())),
        "mcp": sorted(getattr(m, "name", str(m)) for m in bot.mcp),
        # EFFECTIVE sets, through the composer's own resolvers (one
        # definition): the composer auto-pairs an integration for every MCP
        # with a matching integrations/<name>.md and adds the available
        # default protocols at compose time, and a protocol's or an
        # integration's requires: brings skills (and, for an integration,
        # protocols) along with it (spec §10) — none of which the
        # DECLARED lists carry, so a keyframe of bot.integrations/bot.protocols/
        # bot.skills read every auto-paired integration, default protocol and
        # required skill as "unused" in the inventory while composed into the
        # bot's CLAUDE.md (#1405 gauntlet SEV-1). Lazy import: composer
        # imports the plane package.
        "integrations": sorted(_composer().resolve_effective_integrations(
            bot, paths)),
        "guardrails": sorted(bot.guardrails),
        "protocols": sorted(_composer().resolve_effective_protocols(
            bot, fleet, paths,
            is_manager=bot.bot_id in fleet.manager_bots())),
        "resources": sorted(bot.resources),
        "lessons": sorted(bot.lessons),
        "principles": sorted(bot.principles),
        "post_actions": sorted(bot.post_actions),
        "tools": sorted(getattr(t, "name", str(t)) for t in bot.tools),
        "plugins": [],
    }
    bot_dir = paths.runtime_bots / bot.bot_id
    composed = {}
    for key, rel in (("claude_md", "CLAUDE.md"), ("bot_conf", "bot.conf"),
                     ("mcp_json", ".mcp.json"),
                     ("settings_local", ".claude/settings.local.json")):
        composed[key] = _hash_or_none(bot_dir / rel) or "absent"
    org = {
        "mission": bot.mission,
        "reports_to": bot.reports_to,
        "manages": sorted(bot.manages or []),
        "group": group,
        "scope_hash": _safe_hash(vars(bot.scope)) if bot.scope else None,
    }
    briefing = bot.briefing
    schedule = {
        "briefings": sorted(getattr(briefing, "slots", []) or [])
                     if briefing else [],
        "sprint": None,
    }
    payload = {
        "alias": f"bot:{fleet.name}/{bot.bot_id}",
        "display_name": bot.display_name or (bot.name if bot.name != bot.bot_id else None),
        "account": bot.account,
        "service": f"{fleet.service_prefix}.{bot.bot_id}",
        "model": bot.model or str((fleet.defaults or {}).get("model") or ""),
        "effort": bot.effort,
        "org": org,
        "equipment": equipment,
        "posture": posture,
        "schedule": schedule,
        "vault_binding": ({"vault_uid": None,
                           "path": bot.claudron_vault_path}
                          if bot.claudron_vault_path else None),
        "composed_hashes": composed,
        "vault_rev": vault_rev,
        "schema_version": _SCHEMA,
    }
    # #2145: the agent CLI rides only when it carries information — a non-claude
    # bot. generate writes with its own contract, but a keyframe spooled on a
    # busy db is drained by the daemon, and a daemon older than this field
    # quarantines the key (#1724); a claude keyframe keeps the shape every
    # daemon accepts, and absence reads as claude.
    agent_cli = {"agent_cli": bot.agent_cli} if bot.agent_cli != "claude" else {}
    payload.update(agent_cli)
    if bot.made_from:  # only when set, for the same reason
        payload["made_from"] = bot.made_from
    # declared = the declaration's stable projection (equipment + org +
    # posture + model), independent of composed artifacts. The agent CLI is a
    # declaration fact, hashed only when present, so a claude bot's hash is
    # byte-identical to the one before #2145.
    payload["declared_hash"] = canonical_hash(
        {"org": org, "equipment": equipment, "posture": posture,
         "model": payload["model"], "effort": bot.effort, **agent_cli})
    return payload


def library_items(paths, fleet_name: str, vault_rev: str | None):
    """Return ([(alias, payload)…], skipped). Raises nothing — unreadable
    items are SKIPPED and counted, and a nonzero count marks the scan
    incomplete (F11: a partial enumeration must never validate
    tombstones)."""
    items: list[tuple[str, dict]] = []
    skipped = 0
    shared_root = paths.base_library

    def add(kind: str, name: str, tier: str, chash: str) -> None:
        prefix = "shared" if tier == "shared" else fleet_name
        items.append((f"{prefix}/{kind}/{name}", {
            "category": kind,
            "name": name,
            "source_tier": tier,
            "content_hash": chash,
            "title": None,
            "description": None,
            "declared_hash": chash,
            "vault_rev": vault_rev if tier == "fleet-overlay" else None,
            "schema_version": _SCHEMA,
        }))

    # The install has one folder for a service. It is recorded as the server and the guide in it, the two
    # names a bot's equipment uses, so a service in use never reads as unused (#3402).
    for kind, found in (("mcp", connectors.servers(paths)), ("integrations", connectors.all_guides(paths))):
        for service in found:
            if service.shipped:
                try:
                    add(kind, service.name, "shared", _tree_hash(service.path.parent))
                except OSError:
                    skipped += 1
    for kind in _library_kinds(paths):
        for base in paths.library_search_dirs(kind):
            if not base.is_dir():
                continue
            tier = "shared" if base.is_relative_to(shared_root) else "fleet-overlay"
            for entry in sorted(base.iterdir()):
                # A folder's CLAUDE.md/AGENTS.md describes the folder and is
                # never an item in it (library/voices/ carries one, #2150).
                if (entry.name.startswith(".") or entry.name == "README.md"
                        or entry.name in INSTRUCTION_FILE_NAMES):
                    continue
                try:
                    if entry.is_dir():
                        chash = _tree_hash(entry)
                        name = entry.name
                    elif entry.suffix in (".md", ".json", ".yaml", ".sh"):
                        chash = _file_hash(entry)
                        name = entry.stem
                    else:
                        continue
                except OSError:
                    skipped += 1
                    continue
                add(kind, name, tier, chash)
    return items, skipped


# ---------------------------------------------------------------------------
# The scan
# ---------------------------------------------------------------------------

def _vault_rev(paths) -> str | None:
    """The vault repo's revision, or None when no vault repo ANSWERS WITH
    AUTHORITY. git -C <fleet_dir> deliberately walks up (the laptop layout:
    fleet_dir is a subdir of the vault repo) — but on a host whose local/
    has no .git the walk-up reaches the enclosing FRAMEWORK checkout and
    answers with claudlobby's own HEAD: wrong provenance wearing a
    plausible sha, and revision_seen firing on every root pull instead of
    every vault commit (found live on the estate). The authority test:
    the answering toplevel must not be the framework root itself — an
    honest None beats a plausible-wrong rev."""
    fleet_dir = getattr(paths, "fleet_dir", None)
    if not fleet_dir:
        return None
    try:
        # one spawn for both facts (Pi spawn cost); ambient GIT_DIR /
        # GIT_WORK_TREE scrubbed — they would redirect the answer to a
        # foreign repo that passes the authority test (retro round)
        env = {k: v for k, v in os.environ.items()
               if k not in ("GIT_DIR", "GIT_WORK_TREE")}
        out = subprocess.run(
            ["git", "-C", str(fleet_dir), "rev-parse",
             "--show-toplevel", "--short", "HEAD"],
            capture_output=True, text=True, timeout=10, env=env)
        lines = out.stdout.strip().splitlines()
        if len(lines) < 2:
            return None
        top, rev = lines[0].strip(), lines[1].strip()
        if not top or Path(top).resolve() == Path(paths.root).resolve():
            return None
        return rev or None
    except (OSError, subprocess.SubprocessError):
        return None


def _in_scope(entity_type: str, alias: str, fleet_name: str,
              scanned: set) -> bool:
    """Tombstone scope: what THIS scan is authoritative for. Host and shared
    library are host-global (every scan enumerates them). The VAULT is in
    scope only for the EXACT alias this scan enumerated: vault enumeration
    is fleet-binding-dependent, so neither a vaultless fleet (r1, probed)
    nor a fleet bound to a DIFFERENT vault (r2, probed — the ping-pong one
    fleet over) may tombstone a sibling's vault. Disclosed trade-off: a
    fleet that re-binds to a new vault leaves its OLD vault keyframe
    standing — no generate scan owns that alias any more; an operator-cause
    emission (equip/migration) retires it. Bots/projects/overlay items
    belong to their fleet by alias convention (every prefix includes a
    separator, so prefix-name siblings cannot collide)."""
    if entity_type == "host":
        return True
    if entity_type == "vault":
        return ("vault", alias) in scanned
    if entity_type == "fleet":
        return alias == fleet_name
    if entity_type == "bot":
        return alias.startswith(f"bot:{fleet_name}/")
    if entity_type == "project":
        return alias.startswith(f"{fleet_name}/")
    if entity_type == "library_item":
        return alias.startswith(("shared/", f"{fleet_name}/"))
    return False


def assemble_entities(paths, fleet, vault_rev):
    """The scan's enumeration, PURE: ([(entity_type, alias, payload)…],
    complete). Extracted (chunk B) so hash-verification can re-derive the
    estate through the SAME assembly the emitter records — a second
    assembly would drift exactly like a second env cascade (#1226)."""
    entities: list[tuple[str, str, dict]] = []
    entities.append(("host", platform.node(), host_payload(paths)))
    vp = vault_payload(paths, fleet)
    if vp:
        entities.append(("vault", vp["alias"], vp))
    entities.append(("fleet", fleet.name,
                     fleet_payload(paths, fleet, vault_rev)))
    for key in sorted(fleet.projects):
        entities.append((
            "project", f"{fleet.name}/{key}",
            project_payload(paths, fleet, fleet.projects[key], vault_rev)))
    for bot_id in sorted(fleet.bots):
        p = bot_payload(paths, fleet, fleet.bots[bot_id], vault_rev)
        entities.append(("bot", p["alias"], p))
    lib_items, skipped = library_items(paths, fleet.name, vault_rev)
    for alias, payload in lib_items:
        entities.append(("library_item", alias, payload))
    # F11: a partial enumeration invalidates tombstones
    return entities, not skipped


def _has_ingest_history(conn) -> bool:
    """An empty family is not a new database: retention keeps the ledger.

    Its AUTOINCREMENT watermark and identities also forbid treating removed
    ledger rows as a fresh host. This probe never creates a host identity.
    """
    return bool(conn.execute(
        "SELECT EXISTS(SELECT 1 FROM ingest_ledger)"
        " OR EXISTS(SELECT 1 FROM sqlite_sequence"
        " WHERE name = 'ingest_ledger' AND seq > 0)"
        " OR EXISTS(SELECT 1 FROM identity_registry)"
    ).fetchone()[0])


class RegistryScanError(RuntimeError):
    """Activation cannot admit writers; acknowledged partial chunks remain."""

    def __init__(self, reason: str, summary: dict):
        self.summary = summary
        super().__init__(reason)


_SCAN_NEEDED = "the registry scan that a new team or bot needs before it starts"


def _way_on(adding: str | None) -> str:
    """What to do once the cause is gone. A refused addition is cleared, so there is nothing to continue."""
    return f"add the {adding} again" if adding else "run host update continue"


def process_scan_refusal(adding: str | None = None) -> str | None:
    """The half of `activation_scan_refusal` that reads only this process's environment, or None.

    The scan itself asks this half alone: the update is approved by then, so
    its own switches decide, and a .env line changed since is the next
    update's (#3401).
    """
    if os.environ.get("PLANE_EMIT_DISABLED") == "1":
        return (f"PLANE_EMIT_DISABLED=1 in this command's environment silences {_SCAN_NEEDED};"
                f" unset it, then {_way_on(adding)}")
    if os.environ.get("PLANE_EMIT_ENABLED") == "0":
        return (f"PLANE_EMIT_ENABLED=0 in this command's environment opts out of {_SCAN_NEEDED};"
                f" unset it, then {_way_on(adding)}")
    return None


def activation_scan_refusal(paths, fleet, *, adding: str | None = None) -> str | None:
    """Why the scan of *fleet* that a new team or bot needs would refuse before its first emission, or None.

    The new identity bindings join to the keyframes the scan commits, so
    there a silenced or opted-out scan is a refusal, never a skip. Each check
    reads only this process's environment or the fleet's .env tier cascade, so
    the update's prepare stage asks before it stops or starts anything, with
    the update record already written. The text is written for the operator and
    says what clears the refusal: unsetting an exported value, or removing the
    line from the named .env file. Then host update continue goes on with a
    first-fleet setup, which stays retained. *adding* is "team" or "bot" where
    a running computer gains one: that update is cleared, so it is added again.
    """
    from .. import env_tiers as _env_tiers
    needs, way_on = _SCAN_NEEDED, _way_on(adding)
    refusal = process_scan_refusal(adding)
    if refusal is not None:
        return refusal
    try:
        cascade = _env_tiers.resolve(paths, fleet_name=fleet.name)
    except _env_tiers.ResolverUnavailable:
        return (f"the check for {needs} cannot resolve fleet {fleet.name}'s .env tiers to read"
                f" PLANE_EMIT_ENABLED; {way_on} once they resolve")
    if _env_tiers.resolves_to(cascade, "PLANE_EMIT_ENABLED", "0"):
        return (f"PLANE_EMIT_ENABLED=0 in {cascade['PLANE_EMIT_ENABLED'].path} opts fleet"
                f" {fleet.name} out of {needs}; remove that line, then {way_on}")
    return None


def _generate_scan_on(paths, fleet) -> bool:
    """Whether the generate hook's scan (require_commit=False) runs for *fleet*."""
    # The flag resolves through the runtime's OWN .env tier cascade —
    # env_tiers, exactly as the composer resolves the SAME variable for timer
    # stamps. (The shipped check once read fleet.defaults["env"], a tier the
    # estate does not use: measured armed-the-documented-way -> None — dead in
    # production while every test passed, gauntlet r1.)
    #
    # Since the defaults flip this is an opt-OUT: only an exact "0" suppresses
    # the scan. A RESOLVER FAILURE now runs the scan rather than skipping it,
    # and the direction is deliberate — under the old dormancy rule failing
    # closed meant "record nothing", which is the answer nobody audits; under
    # an on-by-default rule the same instinct would silently drop the keyframes
    # every later reader joins against. A scan that should not have run costs
    # one keyframe batch; a scan that silently did not run costs an estate of
    # unnamed uids. The failure is disclosed either way.
    # PLANE_EMIT_DISABLED=1 is the ruled harness exemption, honored here like
    # every other door.
    if os.environ.get("PLANE_EMIT_DISABLED") == "1":
        return False
    from .. import env_tiers as _env_tiers
    try:
        _res = _env_tiers.resolve(
            paths, fleet_name=fleet.name).get("PLANE_EMIT_ENABLED")
    except _env_tiers.ResolverUnavailable as exc:
        # ...but an EXPLICIT opt-out beats a fail-open scan (F3). The CLI
        # already loaded the fleet's .env into os.environ (_load_env), so an
        # operator who wrote PLANE_EMIT_ENABLED=0 is visible here even when
        # the tier resolver — a subprocess, and the thing that just failed —
        # cannot say which tier it came from. Scanning over a `0` we can read
        # is not failing open, it is ignoring an instruction we have in hand.
        # ONLY an exact 0 does this: an unset value still scans, which is the
        # direction the on-by-default rule wants a failure to fall in.
        _explicit = os.environ.get("PLANE_EMIT_ENABLED")
        if _explicit == "0":
            log.info("registry scan: env resolver unreachable (%s), but"
                     " PLANE_EMIT_ENABLED=0 is set in this process's"
                     " environment — NOT scanning (an explicit opt-out is"
                     " honored without the resolver)", exc)
            return False
        log.warning("registry scan: env resolver unreachable (%s) — scanning"
                    " anyway (on by default; PLANE_EMIT_ENABLED=0 opts out)",
                    exc)
        _res = None
    if _res is not None and _res.value == "0":
        log.info("registry scan: OFF for this fleet (PLANE_EMIT_ENABLED=0 at"
                 " the %s tier) — no keyframes recorded for this generate",
                 _res.tier)
        return False
    return True


def run_generate_scan(paths, fleet, *, require_commit: bool = False) -> dict | None:
    """Emit one generate-cause registry scan for *fleet*. Returns the summary
    dict, or None when a tier has turned the scan OFF. Raises only upward
    through the non-blocking hook in cmd_generate.

    First-fleet setup passes require_commit=True after exact ingest/config
    readiness, before starting any bot or producer. That mode refuses
    recording this process's environment turns off (process_scan_refusal; the
    setup asks that and the .env tiers before it stops or starts anything) and
    incomplete enumeration before the first
    emission; success is complete=True, recording='committed', with every
    <=50-event chunk confirmed.
    RegistryScanError.summary discloses acknowledged partial chunks; an exception
    during a chunk leaves its commit unknown, never definitely absent. Keep the
    coordinator pending on any failure. A later scan reuses canonical hash
    suppression for existing keyframes; this is not an all-fleet transaction or
    a second activation journal. The caller owns selected release/source paths.
    """
    summary = {"scan_id": None, "entities": None, "tombstoned": 0, "complete": False,
               "foreign_host_rows": 0, "outcomes": {}, "recording": "not_attempted",
               "attempted_chunks": 0, "committed_chunks": 0, "event_count": None}
    def refuse(reason, recording="not_attempted"):
        raise RegistryScanError(reason, {**summary, "recording": recording})
    if require_commit:
        reason = process_scan_refusal()
        if reason is not None:
            refuse(reason)
    elif not _generate_scan_on(paths, fleet):
        return None

    from .emit_api import emit_batch

    root = paths.root
    scan_id = f"scan-{uuid.uuid4().hex[:12]}"
    vault_rev = _vault_rev(paths)
    entities, complete = assemble_entities(paths, fleet, vault_rev)
    summary.update(scan_id=scan_id, entities=len(entities), complete=complete)
    if require_commit:
        required = {("host", platform.node()), ("fleet", fleet.name)} | {
            ("bot", f"bot:{fleet.name}/{bot}") for bot in fleet.bots}
        if not complete or not required <= {(kind, alias) for kind, alias, _ in entities}:
            summary["complete"] = False
            refuse("activation registry enumeration is incomplete")

    def snap(etype, alias, payload, tombstone=False):
        body = {"entity_type": etype, "entity_alias": alias,
                "cause": "generate", "scan_id": scan_id,
                "vault_rev": vault_rev}
        if tombstone:
            body["tombstone"] = True
        else:
            body["payload"] = payload
        return {"event_type": "registry_snapshot", "emitter": "generate",
                "fleet": fleet.name, "payload": body}

    events = [snap(t, a, p) for t, a, p in entities]

    # Tombstones: prior in-scope entities this COMPLETE enumeration did not
    # name. Read-only db peek; a missing db = first scan = nothing to
    # tombstone. Never against an incomplete enumeration (F11).
    tombstoned = 0
    foreign_rows = 0
    if complete:
        import sqlite3
        db = Path(root) / "state" / "plane" / "plane.db"  # pure join (no
        # db_path(): its mkdir is a write this read path must not carry)
        seen = {(t, a) for t, a, _ in entities}
        if db.is_file():
            conn = None
            try:
                from .db import connect_ro
                conn = connect_ro(db)
                # THIS host's envelope uid — the SAME value ingest stamps
                # rows with, READ from the uid file, never ensure_host_uid:
                # ensure_ MINTS on absence (mkdir+write — a write this read
                # path must not carry, r2 probed), and a fresh uid would
                # filter every row into a FALSE CLEAN. Absent/invalid file
                # -> the diff is skipped LOUDLY, never silently empty, unless
                # explicit SQL initialization left a genuinely new database.
                uid_file = Path(root) / "state" / "host-uid"
                try:
                    this_host = uid_file.read_text().strip()
                except OSError:
                    this_host = ""
                if not this_host and _has_ingest_history(conn):
                    log.warning(
                        "registry scan: host-uid unreadable at %s —"
                        " tombstone diff SKIPPED (cannot scope rows to this"
                        " host)", uid_file)
                    raise sqlite3.Error("host-uid unreadable")
                # With no durable history there is nothing to scope or
                # tombstone. The normal emit below creates the first uid via
                # ensure_host_uid; this read-side probe never mints one.
                rows = conn.execute(
                    "SELECT entity_type, entity_uid, entity_alias, tombstone,"
                    " MAX(ingest_seq) FROM registry_snapshots"
                    " WHERE origin = 'live' AND host_uid = ?"
                    " GROUP BY entity_type, entity_uid",
                    (this_host,)).fetchall()
                # rows recorded under OTHER hosts (legacy imports): counted
                # and DISCLOSED, never silently excluded (r2)
                foreign_rows = conn.execute(
                    "SELECT COUNT(*) FROM registry_snapshots"
                    " WHERE host_uid != ?", (this_host,)).fetchone()[0]
                # Tombstone eligibility asks the READER'S question — is the
                # entity still current? (chunk-B gauntlet SEV-1; the full
                # story lives at queries.REG_CURRENT_POINT_SQL.) One bulk
                # read of the reader's own SQL. Known residual, disclosed:
                # candidates are origin='live' while current is
                # origin-blind, so a legacy-origin row that is current can
                # never be tombstoned by a scan — operator-cause emission
                # is its only retirement (r3, probed).
                from .queries import REG_CURRENT_KEYS_SQL
                current_keys = {
                    (cr["entity_type"], cr["entity_uid"])
                    for cr in conn.execute(REG_CURRENT_KEYS_SQL,
                                           (this_host,))}
                for r in rows:
                    if (r["entity_type"], r["entity_uid"]) not in current_keys:
                        continue   # effectively deleted — nothing to re-claim
                    key = (r["entity_type"], r["entity_alias"])
                    if key in seen:
                        continue
                    if _in_scope(r["entity_type"], r["entity_alias"],
                                 fleet.name, seen):
                        events.append(snap(r["entity_type"],
                                           r["entity_alias"], None,
                                           tombstone=True))
                        tombstoned += 1
            except sqlite3.Error as exc:
                log.warning("registry scan: tombstone diff skipped (%s)", exc)
                complete = False
            finally:
                if conn is not None:
                    conn.close()
    summary.update(complete=complete, tombstoned=tombstoned, foreign_host_rows=foreign_rows)
    if require_commit and not complete:
        refuse("activation registry prior-state inventory is incomplete")

    # the vault alias comes FROM THE ASSEMBLY (the chunk-B extraction left
    # `vp` dangling — NameError on every vault-armed scan; found live) and
    # the block is GATED on a vault entity actually existing: a truthy rev
    # with no vault entity is reachable (fleet_dir inside the vault repo,
    # no declared vault binding) and the old "vault" fallback minted a
    # PHANTOM provisional identity no snapshot could ever confirm, with
    # the rev's provenance attached to a nonexistent entity forever
    # (retro round, probed). Honest silence, the _vault_rev principle.
    _vault_subject = next((a for t, a, _ in entities if t == "vault"), None)
    if vault_rev and _vault_subject:
        events.append({
            "event_type": "declaration", "emitter": "generate",
            "fleet": fleet.name,
            "payload": {"event": "revision_seen", "subject_kind": "vault",
                        "subject": _vault_subject,
                        "vault_rev": vault_rev}})

    counts: dict[str, int] = {}
    for t, _a, _p in entities:
        counts[t] = counts.get(t, 0) + 1
    events.append({
        "event_type": "declaration", "emitter": "generate",
        "fleet": fleet.name,
        "payload": {"event": "scan_completed", "subject_kind": "host",
                    "subject": platform.node(), "scan_id": scan_id,
                    "scope": f"host+shared+fleet:{fleet.name}",
                    "counts": {**counts, "tombstoned": tombstoned},
                    "complete": complete, "source_rev": vault_rev}})

    outcomes = []
    # One cold-path CLI spawn + transaction per chunk; 50 keeps a ~190-event
    # fleet scan to ~4 spawns while staying far under any payload cap.
    _CHUNK = 50
    summary["event_count"] = len(events)
    for i in range(0, len(events), _CHUNK):
        chunk = events[i:i + _CHUNK]
        if not require_commit:
            outcomes.extend(emit_batch(root, chunk))
            continue
        summary["attempted_chunks"] += 1
        try:
            batch = emit_batch(root, chunk, require_commit=True)
        except Exception as exc:
            raise RegistryScanError("activation registry chunk did not prove committed recording",
                                    {**summary, "recording": "unknown"}) from exc
        if not isinstance(batch, list):
            refuse("activation registry chunk has no complete outcome list", "unknown")
        statuses = []
        for outcome in batch:
            status = getattr(outcome, "status", "unknown")
            status = status if isinstance(status, str) else "unknown"
            statuses.append(status)
            counts = summary["outcomes"]
            counts[status] = counts.get(status, 0) + 1
        if len(batch) != len(chunk):
            refuse("activation registry chunk has incomplete outcomes", "unknown")
        if any(s not in ("committed", "duplicate") for s in statuses):
            refuse("activation registry chunk has uncommitted or incomplete outcomes", "uncommitted")
        summary["committed_chunks"] += 1
    if require_commit:
        return {**summary, "recording": "committed"}
    by_status: dict[str, int] = {}
    for o in outcomes:
        by_status[o.status] = by_status.get(o.status, 0) + 1
    return {"scan_id": scan_id, "entities": len(entities),
            "tombstoned": tombstoned, "complete": complete,
            "foreign_host_rows": foreign_rows,
            "outcomes": by_status}
