"""Every note in library/lessons/ is listed in its README, and every listed note exists.

The README's "Where each note went" record replaced the converter whose own tests
were the only check that no note went unrecorded."""

from __future__ import annotations

import re
from pathlib import Path

LESSONS = Path(__file__).resolve().parents[1] / "library" / "lessons"


def test_the_lessons_readme_lists_exactly_the_notes_in_the_folder():
    notes = {p.relative_to(LESSONS).as_posix() for p in LESSONS.rglob("*.md") if p.name != "README.md"}
    record = (LESSONS / "README.md").read_text().split("## Where each note went", 1)[1]
    record = record.split("## What belongs here", 1)[0]
    listed = set(re.findall(r"`([A-Za-z0-9_./-]+\.md)`\s*(?:\(|,|$|→)", record, re.M))
    listed -= {"README.md"}
    assert listed == notes, (sorted(notes - listed), sorted(listed - notes))
