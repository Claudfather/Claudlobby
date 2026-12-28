"""Measure the parts of a composed CLAUDE.md against the composer's own render."""

import json

import pytest
import yaml

from claudlobby import composer, config_staging, context, prompt_parts
from claudlobby.commands import releases
from tests.test_config_staging import staging_case, _tree, _write  # noqa: F401  (fixture)


# Long shipped names, so the size bound below is measured on long entries.
PROTOCOLS = ["report-back", "messaging-channel-discipline", "continuous-autonomous-mode",
             "sprint-candidate-validation", "telegram-mobile-presentation", "context-management"]
OVERRIDE = "Tell the manager what you did."


def _equipped(case):
    _write(case.root / "library/protocols/report-back.md", f"# Report back\n{OVERRIDE}\n")
    doc = yaml.safe_load(case.paths.fleet_yaml.read_text())
    doc["fleet"]["bots"]["primary-worker"].update(
        protocols=PROTOCOLS, guardrails=["no-push-main"], voice="voices/alex.md")
    case.paths.fleet_yaml.write_text(yaml.safe_dump(doc))
    fleet = context.load_context(case.paths).fleet
    return fleet.bots["primary-worker"], fleet


def _named(report, key="parts"):
    return [dict(zip(report["columns"], row, strict=True)) for row in report[key]]


def _adds_up(report):
    return (sum(part["chars"] for part in _named(report)) + report["rest"]
            + report["unattributed"]) == report["chars"]


def test_parts_rest_and_unattributed_add_up_to_the_render(staging_case):
    bot, fleet = _equipped(staging_case)
    report = prompt_parts.size_report(bot, fleet, staging_case.paths, full=True)
    rendered = composer.compose_claude_md(bot, fleet, staging_case.paths)

    assert report["state"] == "measured"
    assert report["chars"] == len(rendered) and report["warn_chars"] == 150_000
    assert _adds_up(report) and report["rest"] > 0
    assert report["unattributed"] == 0 and report["not_found"] == []
    assert report["columns"] == ["chars", "kind", "name", "tier", "path"]
    parts = {(part["kind"], part["name"]): part for part in _named(report)}
    assert parts["protocols", "report-back"] == {
        "kind": "protocols", "name": "report-back", "tier": "fleet",
        "path": "library/protocols/report-back.md", "chars": len(OVERRIDE)}
    assert parts["expertise", "stage-role"]["tier"] == "fleet"
    assert parts["guardrails", "no-push-main"]["tier"] == "shipped"
    assert parts["voice", "alex"]["path"] == "library/voices/alex.md"
    assert parts["skills", "fleet-ops"]["path"] == "library/skills/fleet-ops/SKILL.md"
    assert {("protocols", name) for name in PROTOCOLS} <= set(parts)


def test_a_source_the_render_does_not_hold_as_written_is_unattributed(staging_case, monkeypatch):
    bot, fleet = _equipped(staging_case)
    render = composer.compose_claude_md
    monkeypatch.setattr(prompt_parts, "compose_claude_md",
                        lambda *args: render(*args).replace("Tell the manager", "Tell a manager"))

    report = prompt_parts.size_report(bot, fleet, staging_case.paths, full=True)

    assert [part["name"] for part in _named(report, "not_found")] == ["report-back"]
    assert report["unattributed"] == len(OVERRIDE)
    assert _adds_up(report)


def test_each_block_takes_its_own_span_the_longest_placed_first():
    assert prompt_parts._found("AAA short BBB", ["short", "AAA short BBB"]) == [False, True]
    assert prompt_parts._found("x y x", ["x", "x"]) == [True, True]
    assert prompt_parts._found("x y", ["x", "x"]) == [True, False]


def test_largest_is_five_sorted_and_the_whole_list_needs_the_flag(staging_case):
    bot, fleet = _equipped(staging_case)
    short = prompt_parts.size_report(bot, fleet, staging_case.paths)
    full = prompt_parts.size_report(bot, fleet, staging_case.paths, full=True)

    assert "parts" not in short and "not_found" not in short
    assert short["unattributed"] == 0
    assert short["columns"] == full["columns"]
    sizes = [part["chars"] for part in _named(full)]
    assert len(sizes) > 5 and sizes == sorted(sizes, reverse=True)
    assert short["largest"] == full["parts"][:5]
    assert len(json.dumps({"claude_md_size": short}, sort_keys=True, separators=(",", ":"))) <= 700


def test_installed_matches_says_whether_the_file_is_the_fresh_render(staging_case):
    bot, fleet = _equipped(staging_case)
    target = staging_case.paths.bot_runtime(bot.bot_id) / "CLAUDE.md"

    def matches():
        return prompt_parts.size_report(bot, fleet, staging_case.paths)["installed_matches"]

    assert matches() is None
    _write(target, composer.compose_claude_md(bot, fleet, staging_case.paths))
    assert matches() is True
    target.write_text(target.read_text() + "edited by hand\n")
    assert matches() is False


def test_a_render_that_fails_reads_unknown_with_the_reason(staging_case):
    bot, fleet = _equipped(staging_case)
    _write(staging_case.root / "templates/claude.md.j2", "{% if %}\n")

    report = prompt_parts.size_report(bot, fleet, staging_case.paths)

    assert set(report) == {"state", "reason"} and report["state"] == "unknown"
    assert report["reason"].startswith("TemplateSyntaxError: ")
    assert prompt_parts.size_lines(report) == [f"CLAUDE.md size: unknown ({report['reason']})."]


def test_measuring_writes_nothing_and_leaves_the_composed_text_as_it_was(staging_case):
    bot, fleet = _equipped(staging_case)
    staged = _tree(staging_case.root)
    before = composer.compose_claude_md(bot, fleet, staging_case.paths)

    prompt_parts.size_report(bot, fleet, staging_case.paths, full=True)

    assert composer.compose_claude_md(bot, fleet, staging_case.paths) == before
    assert _tree(staging_case.root) == staged


def _doc(*parts):
    return "".join(f"{heading}\n{text}\n" for heading, text in parts)


def test_growth_names_the_parts_that_grew_by_their_headings():
    before = "Generated.\n" + _doc(("# ada", "Engineer."), ("## Protocols", ""), ("### Dispatch", "One."),
                                   ("### Reports", "A long text that goes."), ("## Lessons", "Same."))
    after = "Generated.\n" + _doc(("# ada", "Engineer."), ("## Protocols", ""), ("### Dispatch", "One and two."),
                                  ("### Reports", "Short."), ("## Guardrails", ""),
                                  ("### Never push to main", "Use a branch, always."), ("## Lessons", "Same."))
    push, dispatch, parent = (len("### Never push to main\nUse a branch, always.\n"), len("### Dispatch\n"),
                              len("## Guardrails\n\n"))
    assert prompt_parts.growth(before, after) == [
        {"part": "Guardrails: Never push to main", "before": None, "after": push},
        {"part": "Guardrails", "before": None, "after": parent},
        {"part": "Protocols: Dispatch", "before": dispatch + 5, "after": dispatch + 13}]
    assert prompt_parts.growth(after, after) == []


def test_growth_counts_what_stands_above_the_first_heading():
    assert prompt_parts.growth("One.\n# ada\n", "One, two.\n# ada\n") == [
        {"part": "above the first heading", "before": 5, "after": 10}]


def test_a_part_that_only_moved_has_not_grown():
    one, two = ("### Dispatch", "One."), ("### Reports", "Two.")
    assert prompt_parts.growth(_doc(("## Protocols", ""), one, two), _doc(("## Protocols", ""), two, one)) == []


@pytest.mark.parametrize("opens, closes", [
    ("```bash", "```"), ("~~~", "~~~"), ("   ```bash", "   ```"), ("````md\n```\n## Not this\n```", "````"),
    ("```\n~~~", "```"), ("```\n```bash", "`````")])
def test_a_heading_inside_a_code_block_is_part_of_the_text(opens, closes):
    def doc(text):
        return _doc(("## Setup", f"{opens}\n# a comment\n## another{text}\n{closes}"), ("## Next", "End."))
    assert [row["part"] for row in prompt_parts.growth(doc(""), doc(" one"))] == ["Setup"]
    after = doc("") + "More.\n"
    assert [row["part"] for row in prompt_parts.growth(doc(""), after)] == ["Next"]


def test_backticks_in_a_line_open_no_code_block():
    before, after = (_doc(("## Setup", "```one``` is a word."), ("## Next", text)) for text in ("End.", "The end."))
    assert [row["part"] for row in prompt_parts.growth(before, after)] == ["Next"]


def test_a_heading_that_stands_twice_does_not_mix_its_parts():
    def doc(first, second):
        return _doc(("## Principles", first), ("## Mission", "Build."), ("## Principles", second))

    def sizes(*texts):
        return [len(f"## Principles\n{text}\n") for text in texts]

    # The first loses as many characters as the second gains: their sum would hide both.
    before, after = sizes("Two.", "Two, three.")
    assert prompt_parts.growth(doc("One, two.", "Two."), doc("Go", "Two, three.")) == [
        {"part": "Principles (2 of 2)", "before": before, "after": after}]
    # The one that stayed as it was is found by its text, so the added one is the new one, wherever it stands.
    added, = sizes("A new first one.")
    assert prompt_parts.growth(_doc(("## Principles", "Two.")), doc("A new first one.", "Two."))[0] == {
        "part": "Principles (1 of 2)", "before": None, "after": added}
    # Which one belongs to which cannot be told: they are counted together, and the name says so.
    before, *after = sizes("One.", "One, two.", "Three.")
    assert prompt_parts.growth(_doc(("## Principles", "One.")), doc("One, two.", "Three."))[0] == {
        "part": "Principles (all parts with this heading: 1 before, 2 after)", "before": before, "after": sum(after)}


@pytest.mark.parametrize("hidden", ["\x1b", "\b", "\N{RIGHT-TO-LEFT OVERRIDE}", "\N{ZERO WIDTH SPACE}"])
def test_a_part_is_named_without_hidden_characters(hidden):
    after = _doc((f"## Pro{hidden}tocols", ""), (f"### {hidden}Dispatch{hidden}", "One."))
    assert [row["part"] for row in prompt_parts.growth("", after)] == ["Protocols: Dispatch", "Protocols"]


def test_two_headings_that_look_the_same_are_one_heading():
    before, after = _doc(("## Rules", "One.")), _doc(("## Ru\N{ZERO WIDTH SPACE}les", "One, two."))
    assert prompt_parts.growth(before, after) == [{"part": "Rules", "before": len(before), "after": len(after)}]


@pytest.mark.parametrize("heading, name", [
    ("Two\twords", "Two words"), ("Two \N{ZERO WIDTH SPACE} words", "Two words"),
    ("\N{ZERO WIDTH SPACE}", "a heading with nothing to see"),
    # A non-joiner is spelling between two letters only, and a filler is no letter to the eye.
    ("a\N{ZERO WIDTH NON-JOINER}\N{HANGUL FILLER}", "a"),
    *[(shown, shown) for shown in ("\N{ARABIC LETTER HEH}\N{ZERO WIDTH NON-JOINER}\N{ARABIC LETTER ALEF}",
                                   "\N{WOMAN}\N{ZERO WIDTH JOINER}\N{PERSONAL COMPUTER}")]])
def test_a_name_keeps_what_belongs_to_its_words(heading, name):
    assert [row["part"] for row in prompt_parts.growth("", _doc((f"## {heading}", "One.")))] == [name]


def test_growth_accounts_for_every_character_of_a_real_render(staging_case):
    bot, fleet = _equipped(staging_case)
    rendered = composer.compose_claude_md(bot, fleet, staging_case.paths)
    parts = prompt_parts.growth("", rendered)
    assert sum(part["after"] for part in parts) == len(rendered)
    assert {"Protocols: Context Management", "Guardrails: Never push to main/master"} <= {
        part["part"] for part in parts}


def test_every_bots_claude_md_is_found_in_a_real_render(staging_case):
    case = staging_case
    installed = _write(case.paths.bot_runtime("primary-worker") / "CLAUDE.md", "# An older file\n")
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    manager, worker = releases._render_data(plan)["claude_md"]
    assert (manager["bot"], manager["before"], manager["reason"]) == ("primary/primary-manager", None, None)
    assert (worker["bot"], worker["before"], worker["reason"]) == (
        "primary/primary-worker", len(installed.read_text()), None)
    assert manager["after"] > 0 and manager["grew"] == []
    assert sum(row["after"] for row in worker["grew"]) == worker["after"]  # none of its parts was in the older file


CHARTER = "# Charter\nServe the made-up shop.\n"
HELD = "### Charter\nServe the made-up shop."  # as a manager's CLAUDE.md holds CHARTER: two levels down


def _chartered(case, text=CHARTER, *, name="charter.md", mission="Keep the made-up shop open."):
    """The fleet with a mission and a charter file; ``None`` leaves that one out."""
    _equipped(case)
    if text is not None:
        _write(case.paths.fleet_config_dir / name, text)
    doc = yaml.safe_load(case.paths.fleet_yaml.read_text())
    doc["fleet"]["mission_file"] = name
    if mission is not None:
        doc["fleet"]["mission"] = mission
    case.paths.fleet_yaml.write_text(yaml.safe_dump(doc))


def _rendered(case, bot_id="primary-manager"):
    """The size report of one bot and the CLAUDE.md that it measured."""
    fleet = context.load_context(case.paths).fleet
    bot = fleet.bots[bot_id]
    report = prompt_parts.size_report(bot, fleet, case.paths, full=True)
    assert report["state"] == "measured", report
    return report, composer.compose_claude_md(bot, fleet, case.paths)


def _charters(report):
    return [part for part in _named(report) + _named(report, "not_found") if part["kind"] == "charter"]


def _whole(report):
    return _adds_up(report) and report["unattributed"] == 0 and report["not_found"] == []


def test_a_rendered_manager_counts_its_charter_once_and_a_rendered_worker_has_none(staging_case):
    _chartered(staging_case)
    manager, rendered = _rendered(staging_case)
    assert rendered.count(HELD) == 1
    assert _charters(manager) == [
        {"kind": "charter", "name": "charter", "tier": "fleet", "path": "charter.md", "chars": len(HELD)}]
    assert _whole(manager)
    worker, rendered = _rendered(staging_case, "primary-worker")
    assert "## Fleet Mission" in rendered and HELD not in rendered
    assert _charters(worker) == [] and _whole(worker)


def test_a_large_charter_leads_the_largest_parts(staging_case):
    _chartered(staging_case, "A made-up line of the charter.\n" * 2000)
    report, _ = _rendered(staging_case)
    first = _named(report, "largest")[0]
    assert (first["kind"], first["path"]) == ("charter", "charter.md")
    assert first["chars"] == len("A made-up line of the charter.\n" * 2000) - 1
    assert _whole(report)


def test_a_charter_is_found_with_headings_at_several_levels(staging_case):
    text = ("# One\n\n## Two\n\n### Three\n\n###### Six\n\n\n\n\nbody\n\n```\n# not a heading\n```\n")
    _chartered(staging_case, text)
    report, rendered = _rendered(staging_case)
    held = ("### One\n\n#### Two\n\n##### Three\n\n###### Six\n\n\nbody\n\n```\n# not a heading\n```")
    assert held in rendered
    assert [part["chars"] for part in _charters(report)] == [len(held)]
    assert _whole(report)


def test_a_missing_charter_leaves_the_pointer_and_no_part(staging_case):
    _chartered(staging_case, None)
    report, rendered = _rendered(staging_case)
    assert "Full charter: read $FLEET_MISSION_FILE" in rendered
    assert _charters(report) == [] and _whole(report)


def test_a_charter_without_a_mission_gives_no_part(staging_case):
    _chartered(staging_case, mission=None)
    report, rendered = _rendered(staging_case)
    assert HELD not in rendered
    assert _charters(report) == [] and _whole(report)


def test_a_charter_outside_the_fleet_folder_is_shown_like_any_outside_source(staging_case):
    _chartered(staging_case, name="../shared-charter.md")
    report, _ = _rendered(staging_case)
    outside = staging_case.paths.fleet_config_dir.parent / "shared-charter.md"
    assert _charters(report) == [{"kind": "charter", "name": "shared-charter", "tier": "other",
                                  "path": str(outside), "chars": len(HELD)}]
    assert _whole(report)


def test_a_template_that_leaves_the_charter_out_shows_it_as_not_found(staging_case):
    _chartered(staging_case)
    template = (staging_case.paths.base_templates / "claude.md.j2").read_text()
    assert "{{ fleet_mission_extra | trim }}" in template
    _write(staging_case.paths.overlay_templates / "claude.md.j2",
           template.replace("{{ fleet_mission_extra | trim }}", ""))
    report, rendered = _rendered(staging_case)
    assert HELD not in rendered
    assert [(part["kind"], part["chars"]) for part in _named(report, "not_found")] == [("charter", len(HELD))]
    assert report["unattributed"] == len(HELD) and _adds_up(report)
