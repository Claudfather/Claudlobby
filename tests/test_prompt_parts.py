"""Measure the parts of a composed CLAUDE.md against the composer's own render."""

import json

import yaml

from claudlobby import composer, context, prompt_parts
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
