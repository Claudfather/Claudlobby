"""The deploy-status skill's Vercel calls (library/skills/deploy-status)."""

from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "library" / "skills" / "deploy-status" / "SKILL.md"


def test_the_vercel_tool_reads_its_token_from_the_environment():
    calls = [line for line in SKILL.read_text(encoding="utf-8").splitlines() if line.startswith("vercel ")]
    assert calls and not [line for line in calls if "--token" in line]
