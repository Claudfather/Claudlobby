"""Tests for the #1168 Phase 3 naked-bot observation gate.

Two layers, and the split is deliberate:

  * The harness's PURE logic (section parsing, artifact matching, drift
    diffing) is tested offline. A gate whose reader is wrong reports a clean
    baseline for the wrong reason, and that failure is a PASS.
  * The three properties the plan mandates are tested at the layer that can
    actually decide them for all twelve types. Only ONE type has a populated
    default today, so a compose-level assertion could only ever demonstrate the
    property for `guardrails`; the merge layer demonstrates the MECHANISM for
    every type, which is what Phase 2 needs before it populates the other
    eleven.

The real compose sweep is `harness/naked-bot-observe.py` itself, run against a
history-free export. It is not invoked here: it shells out to `git archive` and
runs twelve-plus full `generate` passes, which is a minutes-long job and belongs
in the gate, not in every suite run.
"""

from __future__ import annotations

import importlib.util
import os
import shlex
import sys
from pathlib import Path

import pytest

from tests.fixtures.worktree_export import export_working_tree

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_harness():
    """Import the hyphenated standalone module (`dispatch-overdue.py` precedent)."""
    path = REPO_ROOT / "harness" / "naked-bot-observe.py"
    spec = importlib.util.spec_from_file_location("naked_bot_observe", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["naked_bot_observe"] = mod
    spec.loader.exec_module(mod)
    return mod


nbo = _load_harness()


# ----------------------------------------------------------------- pure parsing


def test_parse_sections_maps_h2_to_its_h3_titles():
    md = "# Title\n\n## Protocols\n\n### One\n\ntext\n\n### Two\n\n## Guardrails\n\n### Three\n"
    assert nbo.parse_sections(md) == {
        "Protocols": ["One", "Two"],
        "Guardrails": ["Three"],
    }


def test_parse_sections_ignores_headings_inside_fenced_code():
    """A `#` comment in composed shell is not a section.

    Library content is full of fenced bash. Counting `# rebuild` as an H2 would
    invent sections no entity type produced and put them in a baseline that
    later diffs against reality.
    """
    md = "## Protocols\n\n### Real\n\n```bash\n## Not A Section\n### Also Not\n```\n\n### AlsoReal\n"
    assert nbo.parse_sections(md) == {"Protocols": ["Real", "AlsoReal"]}


def test_parse_sections_handles_tilde_fences():
    md = "## S\n\n~~~\n## Hidden\n~~~\n\n### Shown\n"
    assert nbo.parse_sections(md) == {"S": ["Shown"]}


def test_parse_sections_records_an_empty_section_as_present_but_empty():
    """`[]` and "absent" are different states and the gate turns on the difference.

    A section rendered with no entries means the type HAS an instruction surface
    and put nothing in it. A missing key means no surface at all. Phase 2 moves
    types from the first state to a populated one.
    """
    assert nbo.parse_sections("## Protocols\n\ntext only\n") == {"Protocols": []}


def test_inventory_dir_distinguishes_empty_dir_from_absent(tmp_path):
    """An empty `.claude/skills/` is what a naked bot gets; it must be visible."""
    (tmp_path / ".claude" / "skills").mkdir(parents=True)
    (tmp_path / "CLAUDE.md").write_text("x")
    entries = nbo.inventory_dir(tmp_path)
    assert ".claude/skills/" in entries
    assert "CLAUDE.md" in entries


def test_inventory_dir_records_symlink_targets(tmp_path):
    """A skill arrives as a symlink; the link is the fact worth diffing."""
    (tmp_path / "target").write_text("x")
    (tmp_path / "link").symlink_to("target")
    assert "link -> target" in nbo.inventory_dir(tmp_path)


def test_match_artifacts_matches_the_path_not_the_symlink_suffix():
    entries = [".claude/skills/restart -> /lib/restart", ".mcp.json"]
    assert nbo.match_artifacts(entries, (".claude/skills/*",)) == [
        ".claude/skills/restart -> /lib/restart"
    ]


def test_match_artifacts_matches_a_trailing_slash_directory():
    assert nbo.match_artifacts(["tools/", "tools/x.sh"], ("tools/*",)) == ["tools/x.sh"]


# ------------------------------------------------------------------- the surfaces


def test_every_registry_type_has_a_declared_surface():
    """A thirteenth entity type must not be silently unobserved.

    P1's completeness test makes an unregistered type a failure. This is the
    same guard one layer out: a type in the registry with no `SURFACES` entry
    would compose freely and the gate would never look at it.
    """
    sys.path.insert(0, str(REPO_ROOT))
    import claudlobby.defaults as registry

    assert set(nbo.SURFACES) == set(registry.REGISTRY)


def test_surface_sections_match_the_template():
    """Pin the section labels against `render_section` in the real template.

    If the template renames a section and this map does not follow, the gate
    reads an absent key as "this type composed nothing" — a false clean, in the
    tier the gate exists for. The template is the source; this asserts the copy.
    """
    tmpl = (REPO_ROOT / "templates" / "claude.md.j2").read_text()
    declared = {s.section for s in nbo.SURFACES.values() if s.section}
    for label in declared:
        assert f"render_section('{label}'" in tmpl, (
            f"SURFACES claims a '{label}' section that the template never renders"
        )


def test_types_with_no_instruction_surface_are_recorded_as_none():
    """`skills`/`mcp`/`tools`/`expertise` add files, not sections.

    Recording them as `[]` would make "composed no instruction" and "cannot
    compose an instruction" read identically.
    """
    for t in ("skills", "mcp", "tools", "expertise"):
        assert nbo.SURFACES[t].section is None


# -------------------------------------------------- the three mandated properties


def test_all_twelve_types_have_an_explicit_disposition():
    """F4's junk-drawer guard, asserted from the gate's side as well.

    Duplicated deliberately: P1's copy lives beside the registry and this one
    beside the observer. If the registry module is ever refactored out from
    under the harness, the gate must fail rather than observe eleven types and
    report a clean twelve.
    """
    sys.path.insert(0, str(REPO_ROOT))
    import claudlobby.defaults as registry

    # A service's folder holds its server and its guide, which a fleet lists apart (#3402).
    held = {"connectors": ("mcp", "integrations")}
    library_types = {
        etype
        for p in (REPO_ROOT / "library").iterdir()
        if p.is_dir() and p.name != "__pycache__"
        for etype in held.get(p.name, (p.name,))
    } - set(registry.NON_ENTITY_FOLDERS)
    assert set(registry.REGISTRY) == library_types
    assert len(registry.REGISTRY) == 12


@pytest.mark.parametrize("etype", sorted(nbo.SURFACES))
def test_declaring_a_list_does_not_act_as_an_opt_out(etype, monkeypatch):
    """The `guardrails` property, generalised to every type (the plan's rule).

    A fleet that lists two skills has not said "and none of the defaults". This
    is asserted at the merge layer because only one type has a populated default
    today — the compose arm in the harness demonstrates it live for `guardrails`
    and cannot for the other eleven until Phase 2 populates them.

    Driven through the REAL `_coerce_bot`, per type, not through `_merge_lists`
    directly: `mcp` and `tools` resolve via `_merge_mcp_lists` /
    `_merge_tool_lists` and would be exempted by construction from a test that
    only exercised the shared merger. A parametrised test that asserted the same
    generic thing twelve times would name twelve types and check one.
    """
    sys.path.insert(0, str(REPO_ROOT))
    import claudlobby.config as config

    bot = config._coerce_bot(
        "probe",
        {"expertise": ["role"], etype: ["fleet-declared"]},
        {etype: ["compositor-default"]},
    )
    got = getattr(bot, etype)
    # `mcp`/`tools` merge into entry objects rather than bare strings; compare on
    # the name so the assertion is about membership, not representation.
    names = [g if isinstance(g, str) else g.name for g in got]
    assert "compositor-default" in names, (
        f"{etype}: declaring a list suppressed the compositor default — "
        "a fleet listing its own entries has not opted out of the defaults"
    )
    assert "fleet-declared" in names


#: Entity types that have a `system_defaults.<type>` opt-out key today.
#: Inverted one at a time as Phase 2 builds them — `guardrails` at Phase 1,
#: `protocols` when `shared-documentation` was admitted to the registry,
#: `skills` with the manager role's `status` default (#2010), `resources` with
#: the `timezone` default (#1168).
TYPES_WITH_AN_OPT_OUT = {"guardrails", "protocols", "skills", "resources"}


def test_the_opt_out_surface_does_not_exist_for_eight_of_twelve_types():
    """MEASURED, and this test records a GAP rather than blessing it.

    `SystemDefaultsConfig` reads a FIXED set of keys, not one per entity type.
    Eight of the twelve still have no opt-out, so the plan's checklist item — "for
    each of the 12 types, `system_defaults.<type>: false` demonstrably removes
    the default" — remains unsatisfiable for those eight.

    Worse, and UNCHANGED by Phase 2 so far: an unrecognised key is accepted
    silently. `_coerce_system_defaults` drops it and `generate` exits 0, so a
    fleet still cannot tell a working opt-out from a typo. Both confirmed on
    real composes by `harness/naked-bot-observe.py` (`optout:*` and
    `control:unknown-key` arms).

    This test FAILS every time Phase 2 adds a key. That is the intent: it is the
    todo, and going red is it telling you to move the type into
    `TYPES_WITH_AN_OPT_OUT` and re-record the baseline.
    """
    sys.path.insert(0, str(REPO_ROOT))
    import claudlobby.config as config

    cfg = config._coerce_system_defaults(
        {t: False for t in nbo.SURFACES if t not in TYPES_WITH_AN_OPT_OUT}
    )
    still_on = [
        t
        for t in nbo.SURFACES
        if t not in TYPES_WITH_AN_OPT_OUT
        and getattr(cfg, t, "NO SUCH FIELD") == "NO SUCH FIELD"
    ]
    assert len(still_on) == len(nbo.SURFACES) - len(TYPES_WITH_AN_OPT_OUT), (
        "the per-entity-type opt-out surface changed — re-run "
        "harness/naked-bot-observe.py and update the baseline record"
    )
    assert still_on and len(still_on) == 8, (
        f"expected eight types without an opt-out, got {len(still_on)}: {sorted(still_on)}"
    )


def test_every_declared_opt_out_key_actually_exists_on_the_config():
    """The other direction, and the one that fails quiet.

    A name in `TYPES_WITH_AN_OPT_OUT` that `SystemDefaultsConfig` does not carry
    would make the test above assert a smaller gap than really exists — the
    surface would look built while the key silently no-ops, which is the exact
    typo-indistinguishable-from-working failure this pair exists to expose.
    """
    sys.path.insert(0, str(REPO_ROOT))
    import claudlobby.config as config

    cfg = config._coerce_system_defaults({t: False for t in TYPES_WITH_AN_OPT_OUT})
    for t in sorted(TYPES_WITH_AN_OPT_OUT):
        assert getattr(cfg, t, "NO SUCH FIELD") is False, (
            f"{t} is declared to have an opt-out but SystemDefaultsConfig has no "
            "such field — the key is silently dropped"
        )


def test_the_guardrails_opt_out_does_exist_and_is_the_positive_control():
    """Without this, eleven no-ops read as eleven findings instead of one plus
    a broken instrument."""
    sys.path.insert(0, str(REPO_ROOT))
    import claudlobby.config as config

    assert config._coerce_system_defaults({"guardrails": False}).guardrails is False
    assert config._coerce_system_defaults({}).guardrails is True


# ------------------------------------------------------------------------- drift


def _report(**arms) -> dict:
    return {
        "schema": nbo.SCHEMA,
        "ref": "deadbeef",
        "arms": [{"label": k, "generate_rc": 0, "types": v} for k, v in arms.items()],
    }


def _t(instructions=None, entries=None, artifacts=None) -> dict:
    return {
        "tier": "instruct",
        "registry_entries": entries or [],
        "composed_instructions": instructions,
        "composed_artifacts": artifacts or [],
    }


def test_diff_reports_is_empty_for_an_identical_observation():
    r = _report(baseline={"protocols": _t(["A"])})
    assert nbo.diff_reports(r, r) == []


def test_diff_reports_names_a_newly_composed_instruction():
    """The Phase 2 case: a default lands and the gate must say which type."""
    old = _report(baseline={"skills": _t([])})
    new = _report(baseline={"skills": _t(["Restart"])})
    drift = nbo.diff_reports(old, new)
    assert len(drift) == 1
    assert "skills.composed_instructions" in drift[0]


def test_diff_reports_catches_an_artifact_only_change():
    """A skill symlink that adds no section still changed what the bot got."""
    old = _report(baseline={"skills": _t(None)})
    new = _report(baseline={"skills": _t(None, artifacts=[".claude/skills/x -> y"])})
    assert any("composed_artifacts" in d for d in nbo.diff_reports(old, new))


def test_diff_reports_refuses_to_compare_across_schema_versions():
    old = _report(baseline={})
    new = dict(_report(baseline={}), schema=nbo.SCHEMA + 1)
    drift = nbo.diff_reports(old, new)
    assert len(drift) == 1
    assert "not comparable" in drift[0]


def test_diff_reports_flags_a_generate_that_stopped_succeeding():
    old = _report(baseline={})
    new = _report(baseline={})
    new["arms"][0]["generate_rc"] = 1
    assert any("generate rc 0 -> 1" in d for d in nbo.diff_reports(old, new))


# ------------------------------------------- content probes and unwired defaults


def test_read_content_keys_returns_none_when_the_type_has_no_such_file(tmp_path):
    assert nbo.read_content_keys(tmp_path, None) is None


def test_read_content_keys_reads_a_nested_key(tmp_path):
    (tmp_path / ".mcp.json").write_text('{"mcpServers": {"github": {}, "notion": {}}}')
    assert nbo.read_content_keys(tmp_path, (".mcp.json", "mcpServers")) == [
        "github",
        "notion",
    ]


def test_read_content_keys_distinguishes_empty_from_unreadable(tmp_path):
    """An empty config and a broken one must never record identically.

    `[]` is a real observation — the file said nothing is configured. A parse
    failure recording `[]` would let a corrupt compose read as a clean baseline.
    """
    (tmp_path / "a.json").write_text('{"k": {}}')
    (tmp_path / "b.json").write_text("{not json")
    assert nbo.read_content_keys(tmp_path, ("a.json", "k")) == []
    assert nbo.read_content_keys(tmp_path, ("b.json", "k")) == [
        "<UNREADABLE: JSONDecodeError>"
    ]
    assert nbo.read_content_keys(tmp_path, ("gone.json", "k")) == ["<ABSENT>"]


def test_the_two_always_present_files_have_a_content_probe():
    """`mcp` and `permissions` write into a file a naked bot already has.

    Without a content probe the gate would report "no change" for a default that
    landed inside one of them — blind for two of twelve, in the direction that
    reads clean.
    """
    for etype in ("mcp", "permissions"):
        assert nbo.SURFACES[etype].content_keys is not None


def test_inert_flags_a_registry_entry_that_composed_nothing():
    """The Phase 2 trap: the constant moves and no bot changes.

    `config.py` consumes only `DEFAULT_GUARDRAILS` and `DEFAULT_RESOURCES`; nothing
    feeds `resolve(<type>)` into that merge for the other ten. Measured with a REAL
    skill (`doctor`): in the registry it composed no symlink, declared in
    fleet.yaml it composed one.
    """
    assert nbo.TypeObservation("instruct", ["doctor"], None, []).inert is True


def test_inert_is_false_when_the_entry_actually_composed():
    assert (
        nbo.TypeObservation("restrict", ["g"], ["Some Guardrail"], []).inert is False
    )
    assert nbo.TypeObservation("wire", ["t"], None, ["tools/t.sh"]).inert is False


def test_inert_is_false_for_an_empty_registry():
    """An unpopulated type is not "unwired" — there is nothing to wire yet."""
    assert nbo.TypeObservation("instruct", [], [], []).inert is False


def test_diff_survives_a_record_written_before_a_field_existed():
    """A missing field degrades to a reported difference, never a traceback.

    The schema guard is the first defence; this is the second, because
    forgetting to bump the schema is the likely slip — and it is the one that
    actually happened while building this harness.
    """
    old = _report(baseline={"mcp": {"tier": "wire", "registry_entries": []}})
    new = _report(baseline={"mcp": _t(None)})
    drift = nbo.diff_reports(old, new)
    assert drift and all(isinstance(d, str) for d in drift)


def test_scrub_removes_the_run_specific_export_path(tmp_path):
    """Two observations of the SAME commit must be byte-identical."""
    assert nbo.scrub(f"composed -> {tmp_path}/local/x", tmp_path) == (
        "composed -> $EXPORT/local/x"
    )
    package = tmp_path / ".probe-release/lib/python3.12/site-packages/claudlobby"
    assert nbo.scrub(f"composed -> {package}/_resources/library/skills/checkin",
                     tmp_path, package) == (
        "composed -> $PACKAGE/_resources/library/skills/checkin"
    )


def test_scrub_replaces_the_resolved_root_too_so_no_remnant_survives(tmp_path):
    """`root` reached through a symlink, so `root.resolve() != root` —
    reproduces the macOS shape (`tempfile.mkdtemp()` under `/var`, resolved by
    `Path.resolve()` to `/private/var`) PORTABLY, so it bites on Linux CI too.
    `composer.py`'s `src.resolve()` writes a symlink target using the
    RESOLVED form, so a captured entry can carry it. Replacing only the
    literal (unresolved) form leaves the resolved form's extra prefix
    stranded — `str.replace` matches the literal substring wherever it
    occurs, including embedded inside the longer resolved path — which is
    exactly the `/private$EXPORT/...` remnant this fix closes (task 4 fix
    round 1). A baseline recorded on a host where this bites reports
    spurious DRIFT on any host where it doesn't, with nothing changed."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert link.resolve() != link  # the shape under test

    entry_resolved_form = f"composed -> {link.resolve()}/library/skills/checkin"
    entry_literal_form = f"composed -> {link}/library/skills/checkin"

    assert nbo.scrub(entry_resolved_form, link) == "composed -> $EXPORT/library/skills/checkin"
    assert nbo.scrub(entry_literal_form, link) == "composed -> $EXPORT/library/skills/checkin"


class _StubRoot:
    """A Path-like stub whose literal/resolved forms reproduce the macOS
    /var -> /private/var shape PORTABLY -- independent of the host's real
    tempdir symlink behavior, so this test's outcome does not depend on
    which platform runs it (`scrub`'s own docstring names the real shape as
    `/tmp` under `/var`, itself a symlink to `/private/var`)."""

    def __str__(self) -> str:
        return "/var/x/export"

    parent = Path("/var/x")
    name = "export"

    def resolve(self) -> Path:
        return Path("/private/var/x/export")


def test_scrub_replaces_the_longer_resolved_form_first_even_as_a_suffix_shape():
    """Kills the scrub-shortest-first mutant. With candidates tried shortest
    first, the literal form `/var/x/export` matches and is replaced INSIDE
    the longer resolved form first (`str.replace` does not care that the
    match sits inside a longer one), stranding the `/private` prefix
    (`/private$EXPORT/...`) instead of consuming the whole path. Longest-
    first — the current, correct order — replaces the resolved form whole in
    one pass, so nothing survives to half-match afterward."""
    root = _StubRoot()
    text = "composed -> /private/var/x/export/library/skills/checkin"
    out = nbo.scrub(text, root)
    assert "/private" not in out
    assert out == "composed -> $EXPORT/library/skills/checkin"


# ------------------------------------ the record-wide scrub (fix wave A group 3)
#
# scrub() was applied field by field (dir_entries, the generate stderr tail,
# the freshbox output) and this file was bitten twice in one cycle by a field
# nobody thought to scrub. `arm.sections` -- and, through it,
# `composed_instructions` -- was NEVER run through scrub() at all: it happens
# to hold no root-shaped path in practice (composed CLAUDE.md prose does not
# print the bot_dir), which is what let the gap stand unnoticed. `build_report`
# now scrubs the WHOLE assembled tree once, generically, then asserts
# record-wide that nothing survives -- so the next field that happens to carry
# an export path is caught by construction, not by someone noticing.


def test_scrub_record_walks_the_whole_tree_including_sections_and_content():
    """The generic backstop: a root-shaped path buried in `sections`,
    `composed_instructions`, or `composed_content` -- not just the fields
    `scrub()` is already hand-applied to -- comes back scrubbed."""
    root = Path("/tmp/naked-bot-observe-XYZ/export")
    report = {
        "arms": [
            {
                "label": "baseline",
                "sections": {"Protocols": [f"{root}/library/protocols/x.md"]},
                "types": {
                    "protocols": {
                        "composed_instructions": [f"see {root}/library/protocols/x.md"],
                        "composed_content": [f"{root}/library/connectors/github/connector.yaml"],
                    }
                },
            }
        ]
    }
    scrubbed = nbo.scrub_record(report, root)
    arm = scrubbed["arms"][0]
    assert arm["sections"]["Protocols"] == ["$EXPORT/library/protocols/x.md"]
    assert arm["types"]["protocols"]["composed_instructions"] == [
        "see $EXPORT/library/protocols/x.md"
    ]
    assert arm["types"]["protocols"]["composed_content"] == [
        "$EXPORT/library/connectors/github/connector.yaml"
    ]
    # Fields with nothing to scrub pass through unchanged.
    assert scrubbed["arms"][0]["label"] == "baseline"


def test_find_unscrubbed_path_names_a_planted_remnant():
    """The checker names WHERE a remnant survives, dotted/bracketed -- the
    record-wide assertion's whole point is to say what to go fix, not just
    that something is wrong."""
    root = Path("/tmp/naked-bot-observe-XYZ/export")
    report = {
        "arms": [
            {"label": "baseline", "sections": {"Protocols": ["clean"]}},
            {"label": "optout:mcp", "sections": {"MCP": [f"{root}/library/connectors/x/connector.yaml"]}},
        ]
    }
    assert (
        nbo.find_unscrubbed_path(report, root)
        == "report.arms[1].sections.MCP[0]"
    )


def test_find_unscrubbed_path_is_none_on_a_clean_tree():
    root = Path("/tmp/naked-bot-observe-XYZ/export")
    report = {"arms": [{"label": "baseline", "sections": {"Protocols": ["clean"]}}]}
    assert nbo.find_unscrubbed_path(report, root) is None


def test_build_report_scrubs_a_real_remnant_and_does_not_raise():
    """End to end at unit level (no export, no generate): a real Arm carrying
    a root-shaped remnant in `sections` is cleaned by the real scrub_record
    before the assertion runs, so build_report returns normally with the
    field scrubbed."""
    root = Path("/tmp/naked-bot-observe-XYZ/export")
    arm = nbo.Arm(label="baseline", system_defaults=None)
    arm.sections = {"Protocols": [f"{root}/library/protocols/x.md"]}
    report = nbo.build_report("deadbeef", [arm], (0, ""), root)
    assert report["arms"][0]["sections"]["Protocols"] == [
        "$EXPORT/library/protocols/x.md"
    ]


def test_build_report_refuses_when_a_remnant_survives(monkeypatch):
    """build_report's own record-wide assertion is real, not decorative: even
    with scrub_record wired in, if a remnant ever survived it, build_report
    must refuse rather than emit. Proven by neutering scrub_record so the
    remnant reaches the assertion unscrubbed, simulating a scrub that missed
    something -- the exact failure mode this mechanism exists to catch."""
    root = Path("/tmp/naked-bot-observe-XYZ/export")
    arm = nbo.Arm(label="baseline", system_defaults=None)
    arm.sections = {"Protocols": [f"{root}/library/protocols/x.md"]}
    monkeypatch.setattr(nbo, "scrub_record", lambda obj, r: obj)
    with pytest.raises(RuntimeError, match="REFUSING"):
        nbo.build_report("deadbeef", [arm], (0, ""), root)


# ------------------------------------------- the leaf-manager arm (PR4 chunk 4)
#
# A role overlay (`Disposition.roles`) is invisible to every arm above — none
# of them composes a manager with workers (`naked-bot-observation-gate.md`, "One bot,
# one expertise"). Task 3 landed `REGISTRY["protocols"].roles = {"leaf-manager":
# ("checkin",)}`; this section gives the gate a fleet shape that can see it.


def test_schema_bumped_so_an_old_baseline_refuses_to_compare():
    """SCHEMA 3 adds `Arm.teams`/`Arm.observed_bot`. A record written under the
    old schema must refuse rather than half-compare against fields it never
    had — the same guard `test_diff_reports_refuses_to_compare_across_schema_
    versions` pins generically, restated here against the REAL old value so a
    future schema bump that forgets to update this test is itself caught."""
    assert nbo.SCHEMA == 3
    old = dict(_report(baseline={"protocols": _t(["A"])}), schema=2)
    new = _report(baseline={"protocols": _t(["A"])})
    drift = nbo.diff_reports(old, new)
    assert len(drift) == 1
    assert "not comparable" in drift[0]


def test_the_other_arms_are_unchanged():
    """Every pre-existing arm still observes `nakedbot` and composes no
    `teams:` block. `observed_bot` and `teams` are new fields with defaults
    precisely so the seventeen arms that existed before this one keep
    resolving the same bot dir and the same one-bot fleet shape."""
    arms = nbo.build_arms(sorted(nbo.SURFACES))
    leaf_arms = [a for a in arms if a.label == "shape:leaf-manager"]
    assert len(leaf_arms) == 1
    for arm in arms:
        if arm.label == "shape:leaf-manager":
            continue
        assert arm.observed_bot == "nakedbot"
        assert arm.teams is False


def test_the_leaf_manager_arm_composes_a_manager():
    """`build_arms` appends a `teams`-shaped arm observing the manager, not
    the worker — the bot the role overlay actually reaches."""
    arm = next(
        a for a in nbo.build_arms(sorted(nbo.SURFACES)) if a.label == "shape:leaf-manager"
    )
    assert arm.teams is True
    assert arm.observed_bot == "nakedmgr"


def test_write_probe_adds_a_teams_block_and_a_second_bot_only_when_teams_is_set(tmp_path):
    """The `{teams}` template slot must be inert for `arm.teams == False` — a
    slot that always rendered would make every pre-existing arm compose a
    fleet shape it does not compose today (controller ruling: existing arms
    stay byte-stable)."""
    plain_root = tmp_path / "plain"
    teams_root = tmp_path / "teams"
    nbo.write_probe(plain_root, nbo.Arm(label="baseline", system_defaults=None))
    nbo.write_probe(
        teams_root,
        nbo.Arm(
            label="shape:leaf-manager",
            system_defaults=None,
            teams=True,
            observed_bot="nakedmgr",
        ),
    )
    plain_yaml = (plain_root / "local" / "naked-probe" / "fleet.yaml").read_text()
    teams_yaml = (teams_root / "local" / "naked-probe" / "fleet.yaml").read_text()

    assert "teams:" not in plain_yaml
    assert "nakedmgr" not in plain_yaml

    assert "teams:" in teams_yaml
    assert "manager: nakedmgr" in teams_yaml
    assert "workers: [nakedbot]" in teams_yaml
    assert "nakedmgr:" in teams_yaml
    assert "nakedbot:" in teams_yaml  # the in-fleet report is still declared

    from claudlobby.config import load_fleet

    plain, _ = load_fleet(plain_root / "local" / "naked-probe" / "fleet.yaml")
    teams, _ = load_fleet(teams_root / "local" / "naked-probe" / "fleet.yaml")
    assert plain.manager == "nakedbot"
    assert plain.manager in plain.bots
    assert plain.leaf_manager_bots() == set()
    assert teams.manager == "nakedmgr"
    assert teams.manager in teams.bots
    assert teams.leaf_manager_bots() == {"nakedmgr"}


@pytest.fixture(scope="module")
def leaf_manager_compose(tmp_path_factory):
    """One real `generate` of the new arm, plus a fresh `baseline` compose to
    diff it against — the only real composes in this file (everything else
    above is offline, per the module docstring).

    Composed against an export of the WORKING TREE, which is neither this
    checkout nor a `git archive` of HEAD. Not the checkout: under a bot's
    `projects/` it sits inside `…/runtime/bots/…`, `path_audit` reads that as
    fleet-owned by shape, and `generate` refuses (#1794) — the reason the
    harness itself exports. Not HEAD: these tests exercise in-progress code,
    and a HEAD export would compose whatever was last committed. The export
    copies tracked and untracked-but-not-ignored files from disk
    (`tests/fixtures/worktree_export.py`), so uncommitted edits are what
    composes. The harness builds that export and installs it offline into an
    owned venv, including its dependency closure. `_assert_compositor` checks
    the installed code, resource identity and selected CLI. Both arms invoke
    production `generate` through that CLI after source assets are removed;
    ambient PATH/PYTHONPATH and a stale CLI must not supply another candidate.
    The probe fleet lands in the export, not in the checkout.
    """
    root = export_working_tree(REPO_ROOT, tmp_path_factory.mktemp("naked-bot") / "export")
    candidate = nbo.prepare_candidate(root)
    assert not (root / ".git").exists()
    assert candidate.cli.is_relative_to(root.resolve() / ".probe-release")
    assert candidate.package.is_relative_to(root.resolve() / ".probe-release")
    unavailable = root / "source-unavailable"
    unavailable.mkdir()
    for name in ("claudlobby", "library", "templates"):
        (root / name).rename(unavailable / name)
    # Poison any accidental source/module or ambient CLI selection. The real
    # candidate has already been installed, so neither is part of this run.
    (root / "claudlobby").mkdir()
    (root / "claudlobby" / "__init__.py").write_text(
        "raise RuntimeError('probe imported the source checkout')\n")
    stale_bin = root / "stale-bin"
    stale_bin.mkdir()
    stale = stale_bin / "claudlobby"
    sentinel = root / "stale-cli-ran"
    stale.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(sentinel))}\nexit 91\n")
    stale.chmod(0o755)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", f"{stale_bin}{os.pathsep}{os.environ['PATH']}")
        patch.setenv("PYTHONPATH", str(root))
        patch.setenv("CLAUDLOBBY_CLI", str(stale))
        baseline = nbo.observe_arm(
            root, candidate, nbo.Arm(label="baseline", system_defaults=None)
        )
        leaf = nbo.observe_arm(
            root, candidate,
            nbo.Arm(label="shape:leaf-manager", system_defaults=None,
                    teams=True, observed_bot="nakedmgr"),
        )
    assert not sentinel.exists(), "the probe executed an ambient CLI"
    assert not (root / ".git").exists()
    for arm in (baseline, leaf):
        if arm.generate_rc == 0:
            bot_conf = root / "local/naked-probe/runtime/bots" / arm.observed_bot / "bot.conf"
            selected, = [shlex.split(line.removeprefix("export "))[0].partition("=")[2]
                         for line in bot_conf.read_text().splitlines()
                         if line.removeprefix("export ").startswith("CLAUDLOBBY_CLI=")]
            # The verified wheel supplies composition inputs; native output
            # binds the helper's private Git installation through its one CLI.
            expected = root.resolve().parent / (".harness-installation-" + root.name) / "bin/claudlobby"
            assert selected == str(expected)
    return baseline, leaf


def test_the_leaf_manager_arm_sees_the_role_overlay(leaf_manager_compose):
    """The role-scoped default (`REGISTRY["protocols"].roles`) reaches a
    composed leaf manager's `## Protocols` section and reaches nothing on the
    baseline arm, whose lone manager has no workers."""
    baseline, leaf = leaf_manager_compose
    assert baseline.generate_rc == 0, baseline.generate_stderr_tail
    assert leaf.generate_rc == 0, leaf.generate_stderr_tail
    assert "Check-in" in leaf.types["protocols"].composed_instructions
    assert "Check-in" not in (baseline.types["protocols"].composed_instructions or [])


def test_the_arm_records_the_skill_symlink_and_the_grant(leaf_manager_compose):
    """`checkin`'s `requires: {skills: [checkin]}` reaches both existing
    surfaces — no new `Surface` needed: `SURFACES["skills"].artifacts` records
    the symlink and `SURFACES["permissions"].content_keys` records its
    `tool_grants` landing in `permissions.allow`."""
    baseline, leaf = leaf_manager_compose
    # A copy since #3312 (its SKILL.md is translated for the agent CLI), which
    # the artifact list records as a directory, not a symlink.
    leaf_skills = leaf.types["skills"].composed_artifacts
    assert ".claude/skills/checkin/" in leaf_skills, leaf_skills
    baseline_skills = baseline.types["skills"].composed_artifacts
    assert not any(s.split(" -> ", 1)[0].rstrip("/") == ".claude/skills/checkin" for s in baseline_skills)

    leaf_grants = leaf.types["permissions"].composed_content or []
    assert any("checkin record" in g for g in leaf_grants)
    baseline_grants = baseline.types["permissions"].composed_content or []
    assert not any("checkin record" in g for g in baseline_grants)


def test_the_recorded_skill_symlink_target_is_scrubbed(leaf_manager_compose):
    """A skill symlink target is an ABSOLUTE path (`composer.py`'s
    `src.resolve()`) — no prior arm ever composed one, since nothing defaults
    or declares a skill, so `dir_entries` was never run through `scrub()`.
    Two observations of the SAME commit must still be byte-identical (that is
    the entire point of `scrub`), which fails today: a fresh `--ref` export
    would record a DIFFERENT `mktemp` path in the symlink target on every run.
    Composed here against the fixture's fresh export, so the run-specific
    path is that export's temp dir, the same shape a `--ref` run records,
    and scrubbing it is exactly what `scrub(entry, root)` is for."""
    _, leaf = leaf_manager_compose
    leaf_skills = leaf.types["skills"].composed_artifacts
    # checkin is a translated copy since #3312; every skill still linked
    # records its scrubbed target.
    linked = [s for s in leaf_skills if " -> " in s]
    assert linked, leaf_skills
    for entry in linked:
        name, target = entry.split(" -> ", 1)
        assert (target.startswith("$INSTALLATION/src/library/skills/")
                and target.endswith("/" + name.rsplit("/", 1)[-1])), (
            f"symlink target was not scrubbed: {entry!r}"
        )
