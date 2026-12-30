"""R7 — guard-the-guard tripwire (#702).

The L1 source guard only protects the source values it actually sees: the
BotConfig dataclass walk, the MCP fragments passed to ``audit_bot_sources``, the
finalized grants, resolved tool params, and timer scripts. A NEW raw parse/read
of a fleet-controlled file (an ``open()`` + ``.read()``, a ``json.load(s)`` /
``yaml.safe_load``, a ``.read_text()``) is a new source surface that could
smuggle an unguarded absolute path past the guard.

This test AST-scans every file-read call in composer.py + config.py + connectors.py and fails
when the set changes — forcing a conscious decision: route the new source
through ``path_audit.audit_bot_sources`` (or the grant/fragment choke), or record
it here as a documented exempt (a tool ``.j2`` body, a prose charter, or
pre-existing runtime state — none of which is a fleet.yaml-shaped source).
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

import claudlobby
from claudlobby.path_audit import denied_source_paths

_PKG = Path(claudlobby.__file__).parent

# What counts as a file read: bare ``open()``; a file-like ``.read`` /
# ``.read_text`` / ``.read_bytes`` / ``.readlines``; or a ``json`` / ``yaml`` /
# ``tomllib`` / ``pickle`` ``.load`` / ``.loads`` / ``.safe_load`` parse. The scan
# is AST-based, not a text regex, so a new read cannot slip past on spelling — a
# plain ``open() + .read()`` or ``json.load(fh)`` (no trailing ``s``) registers
# just like ``json.loads`` / ``.read_text()`` did (#731; the old regex missed both).
# ``yaml.SafeLoader(...)`` counts as a parse too, and so does each call of
# config.py's own ``_read_document``, which parses with it: by its bare name and
# as ``config._read_document(...)``.
_READ_CALLS = {"open", "_read_document"}
_READ_METHODS = {"read", "read_text", "read_bytes", "readlines", "_read_document"}
_PARSE_METHODS = {"load", "loads", "safe_load", "SafeLoader"}
_PARSE_BASES = {"json", "yaml", "tomllib", "pickle"}


def _is_read_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in _READ_CALLS
    if isinstance(func, ast.Attribute):
        if func.attr in _READ_METHODS:
            return True
        if func.attr in _PARSE_METHODS and isinstance(func.value, ast.Name):
            return func.value.id in _PARSE_BASES
    return False


def _scan(module: str) -> set[tuple[str, str]]:
    """Every file-read call in *module*, keyed by its whitespace-normalized source
    expression (so formatting churn doesn't trip the guard)."""
    tree = ast.parse((_PKG / module).read_text())
    return {
        (module, "".join(ast.unparse(node).split()))
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _is_read_call(node)
    }


# Every file-read site is either WIRED to the L1 guard or a documented EXEMPT.
# When this set changes, wire the new site or justify the exemption.
_BLESSED_RAW_READS = {
    # config.py — fleet.yaml / system.yaml parse. The parsed BotConfig feeds
    # audit_bot_sources (the dataclass walk); system.yaml is asserted L1-clean below.
    ("config.py", "yaml.safe_load(f)"),
    # _read_document gives what yaml.safe_load gives and names the keys that stand
    # twice. This is its parser; each call of it is listed with the file it reads.
    ("config.py", "yaml.SafeLoader(source)"),
    # load_projects: the parsed document takes the _project_document validation.
    ("config.py", "_read_document(f,projects_yaml.name,[]ifdoubledisNoneelsedoubled)"),
    # load_fleet reads fleet.yaml's bytes once (#2267): the raw bytes are inspected
    # only for emptiness and length, and the parsed document takes the same
    # _fleet_document -> BotConfig audit path as the yaml.safe_load(f) it replaced.
    ("config.py", "fleet_yaml.read_bytes()"),
    ("config.py", "_read_document(text,fleet_yaml.name,doubled)"),
    # config explain rereads the already selected, validated fleet manifest
    # solely to distinguish authored scalar declarations from defaults. The
    # parsed values never become grants or paths; effective values still come
    # from load_context's validated FleetConfig. This is read-only metadata, not
    # a second operational configuration decision.
    ("config.py", "yaml.safe_load(source)"),
    # The active parser sees only content-addressed inputs retained by staging.
    # Staging now validates and renders the SAME captured bytes before sealing;
    # fleet values pass the existing BotConfig source audit, while projects use
    # the same _project_document validation as the authoring loader.
    ("config.py", "_read_document(fleet_content,fleet_yaml.name,doubled)"),
    ("config.py", "_read_document(projects_content,projects.name,doubled)"),
    # connectors.py — the one read of a service's files (#3402). Its fragments
    # feed audit_bot_sources(fragments=...), its guides' frontmatter the grant choke.
    ("connectors.py", "path.read_text()"),
    # The parse of that same text, when it is a connector.yaml.
    ("connectors.py", "yaml.load(text,Loader=_PackLoader)"),
    # composer.py — template / prose / runtime-state reads are exempt-as-code
    # (tool .j2 → #703) or non-source.
    ("composer.py", "template_path.read_text()"),
    ("composer.py", "charter.read_text()"),
    ("composer.py", "access_path.read_text()"),
    ("composer.py", "json.loads(access_path.read_text())"),
    # The selected account's settings.json supplies only enabledPlugins keys.
    # Compose validates it as a string-to-bool map, then sets each key's value
    # from this bot's selected equipment; the account's bools are not grants,
    # paths, or commands and cannot enable an unselected plugin.
    ("composer.py", "source.read_text(encoding='utf-8')"),
    ("composer.py", "json.loads(source.read_text(encoding='utf-8'))"),
    # composer.py — manifest provenance (#1722). EXEMPT, and narrowly, on the
    # same grounds as the $HOME/.env walk below: `_sha256_file` consumes ONLY a
    # hex digest of the bytes. No value read here crosses into a path, a grant,
    # or composed output — the digest lands in composed.json and as one
    # bot.conf stamp, neither of which is a source the audit governs. Routing a
    # hash through audit_bot_sources would assert provenance about a value that
    # never becomes a path.
    ("composer.py", "open(path,'rb')"),
    ("composer.py", "fh.read(65536)"),
    # composed.json is the compositor's OWN runtime state, written by this same
    # module — a non-source read, the category the template/prose exemption
    # above already names. It is read back to answer "did the inputs move",
    # never to derive a path or a grant.
    ("composer.py", "(paths.runtime/'composed.json').read_text()"),
    ("composer.py", "json.loads((paths.runtime/'composed.json').read_text())"),
    # _upstream_env_names walks $HOME/.env, the repo-root .env and the fleet
    # .env, because start-bot.sh sources all three above the bot tier. EXEMPT,
    # narrowly: only the KEYS and the emptiness of each value are consumed, to
    # decide whether a bot-tier stub must be commented rather than emitted live.
    # No value crosses into a path, a grant, or composed output, so this adds no
    # fleet.yaml-shaped source surface for L1 to miss.
    ("composer.py", "dotenv.read(tier)"),
    # translated_skill_md reads a selected skill's SKILL.md, a source that
    # resolve_skill_sources already resolved, to rewrite only its neutral
    # model_tier/context lines (#3312). EXEMPT, narrowly: both values must be in
    # a closed vocabulary, the only text written is a model from known_values'
    # table or the bot's own audited `model`, and the skill's grants still come
    # through the grant choke (iter_skill_grants). No value becomes a path or a
    # grant.
    ("composer.py", "(src/'SKILL.md').read_text()"),
    # _fleet_manager_worker_counts reads a SIBLING fleet's manifest to size its
    # manager and worker blocks of the host-global boot ladder (#1002). EXEMPT,
    # narrowly, on the dotenv.read(tier) precedent: the only things consumed are
    # two integers — how many of fleet.bots a fleet.teams entry names as manager,
    # and how many it does not. The manager names are read, but only to intersect
    # with the bot keys and be counted; no value from the parsed document crosses
    # into a path, a grant, or composed output, so this adds no fleet.yaml-shaped
    # source surface for L1 to miss.
    # NO LONGER RAW (#1046 review). It read the manifest itself and detected
    # managers from `teams:` alone, so a fleet declaring its manager only via
    # `bots.<id>.manages:` counted zero and shifted every later fleet off its
    # rung. The rule now comes from FleetConfig.manager_bots via load_fleet,
    # because a private copy of a shared predicate is what produced the defect
    # (and #892/#1143 before it).
    #
    # The fail-soft property this entry was blessed for is PRESERVED, by a
    # different mechanism rather than by staying raw: the load is wrapped in a
    # named catch that yields (0, 0), so a sibling with a broken manifest still
    # cannot fail this fleet's generate. Both tests that pin that behaviour —
    # unparseable sibling, and a manifest that is not a mapping — still pass.
    # Two blessed raw-read sites therefore disappear rather than move.
    # compose_host_bot_handles reads every fleet's manifest to build the GitHub
    # mention guard's name list (#1019). EXEMPT on the dotenv.read(tier)
    # precedent: the only thing consumed is the KEYS of fleet.bots, filtered to
    # ^[A-Za-z0-9][A-Za-z0-9_-]*$ before anything downstream sees them. No value
    # from the parsed document reaches a path, a grant, or composed bot output —
    # it reaches a regex alternation, and the charset filter is what makes that
    # safe. Deliberately raw and fail-soft rather than routed through the
    # validating loader: a sibling fleet with a broken manifest must not be able
    # to fail this fleet's generate, nor silently empty the guard.
    ("composer.py", "manifest.read_text(encoding='utf-8')"),
    ("composer.py", "yaml.safe_load(manifest.read_text(encoding='utf-8'))"),
}


@pytest.mark.pin("the file reads in config.py, composer.py and connectors.py", steps="_BLESSED_RAW_READS in tests/test_source_guard_tripwire.py")
def test_no_unguarded_raw_source_reads():
    found = _scan("config.py") | _scan("composer.py") | _scan("connectors.py")
    new = found - _BLESSED_RAW_READS
    gone = _BLESSED_RAW_READS - found
    assert not new, (
        "New raw parse/read site(s) — a new fleet-source surface. Route each "
        "through path_audit.audit_bot_sources (or the grant/fragment choke), or "
        f"add to _BLESSED_RAW_READS with justification:\n{sorted(new)}"
    )
    assert not gone, (
        f"Blessed raw-read site(s) removed — update _BLESSED_RAW_READS:\n{sorted(gone)}"
    )


@pytest.mark.parametrize("name", ["_read_document", "config._read_document"])
def test_a_later_read_through_read_document_turns_the_list_red(tmp_path, monkeypatch, name):
    for module in ("config.py", "composer.py", "connectors.py"):
        (tmp_path / module).write_text((_PKG / module).read_text())
    monkeypatch.setattr(sys.modules[__name__], "_PKG", tmp_path)
    test_no_unguarded_raw_source_reads()  # an unchanged copy holds
    with (tmp_path / "composer.py").open("a") as source:
        source.write(f"\n\ndef later(text):\n    return {name}(text, 'later.yaml', [])\n")
    with pytest.raises(AssertionError, match="New raw parse/read site") as red:
        test_no_unguarded_raw_source_reads()
    assert f"{name}(text,'later.yaml',[])" in str(red.value)


def _find_system_yaml() -> Path | None:
    for cand in (_PKG / "system.yaml", _PKG.parent / "system.yaml"):
        if cand.exists():
            return cand
    return None


def test_system_yaml_scripts_are_l1_clean():
    """O4 — every system.yaml job script is anchor-expressed ($CLAUDLOBBY_ROOT/…),
    so the host/fleet timer surface is L1-clean by construction."""
    import yaml

    sy = _find_system_yaml()
    assert sy is not None, "system.yaml not found"
    data = yaml.safe_load(sy.read_text()) or {}
    scripts = [
        (section, name, (cfg or {}).get("script", ""))
        for section in ("host", "defaults")
        for name, cfg in ((data.get(section) or {}).get("jobs") or {}).items()
    ]
    assert scripts, "expected system.yaml to declare jobs"
    for section, name, script in scripts:
        assert denied_source_paths(script, []) == [], (
            f"system.yaml {section}.jobs.{name} script is not anchor-clean: {script!r}"
        )
