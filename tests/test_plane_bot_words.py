"""The Bots tab's role and model words, against the fixture the view shares (tests/fixtures/bot-words.json).

The view (claudlobby/plane/ui/team-bots.js) shows a running team's bots in the same words the starter team uses
before launch (claudlobby/plane/team_words.py). It keeps its own copy, tested against the same fixture
(tests/plane_team_bots.test.mjs), so a word changed on one side only fails here.
"""

from __future__ import annotations

import json
from pathlib import Path

from claudlobby.known_values import KNOWN_MODELS, MODEL_TIER_TRANSLATIONS, NATIVE_1M_MODELS
from claudlobby.plane import team_words

FIXTURE = json.loads((Path(__file__).resolve().parent / "fixtures/bot-words.json").read_text())


def test_each_role_s_title_and_its_line_that_rests_on_no_rule():
    # A running team's view has no rule reads, so it shows each role's line that always holds: the last.
    assert {bot: [title, lines[-1][0]] for bot, (title, lines) in team_words.ROLES.items()} == FIXTURE["roles"]
    assert all(rules == () for _, (_, lines) in team_words.ROLES.items() for _, rules in lines[-1:])
    assert team_words.role("scout-2") == ("Scout 2", FIXTURE["unknown_line"])


def test_the_model_words():
    assert [list(pair) for pair in team_words.MODELS] == FIXTURE["models"]
    assert team_words.model_words("gpt") == FIXTURE["model_default"]


def test_every_known_model_family_has_words():
    # A bot on a family with no words reads just "Claude" (Fable did). `default` and `best` name no family: Claude
    # Code picks the model. test_the_model_words above carries a new pair on to the fixture, and so to the view.
    names = {*KNOWN_MODELS, *NATIVE_1M_MODELS, *MODEL_TIER_TRANSLATIONS["claude"]["families"]}
    assert {name for name in names if team_words.model_words(name) == FIXTURE["model_default"]} == {"default", "best"}
