"""The deploy-status skill's Vercel and Neon calls (library/skills/deploy-status)."""

from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "library" / "skills" / "deploy-status" / "SKILL.md"


def test_the_vercel_tool_reads_its_token_from_the_environment():
    calls = [line for line in SKILL.read_text(encoding="utf-8").splitlines() if line.startswith("vercel ")]
    assert calls and not [line for line in calls if "--token" in line]


def test_the_neon_call_takes_the_organization_from_the_environment():
    calls = [line for line in SKILL.read_text(encoding="utf-8").splitlines() if line.startswith("neon ")]
    # one word, so a shell that does not split an expansion passes it whole
    assert calls and all('${NEON_ORG_ID:+--org-id="$NEON_ORG_ID"}' in line for line in calls)
    # the tool prints its own table: nothing parses what it answers, which has two shapes and no project state
    assert not [line for line in calls if "--output" in line or line.rstrip().endswith("\\")]
