"""Temporary: how often a killed runner's keeper records nothing, and what it found."""
import pytest

from tests import test_heavy_slot_render as t
from tests.test_heavy_slot_render import rs, stub_chromium, user_scope  # noqa: F401


def _told(rs, run):
    try:
        run()
    except AssertionError as e:
        f = rs.state / "slot-0.lock"
        raise AssertionError(f"MEASURED {e} slot file={f.read_bytes()[:300]!r}" if f.exists() else f"MEASURED {e} no slot file")


@pytest.mark.parametrize("n", range(400))
def test_scope(rs, user_scope, n):
    _told(rs, lambda: t.test_the_scope_dies_with_its_runner(rs, user_scope))


@pytest.mark.parametrize("n", range(100))
def test_keeper(rs, user_scope, n):
    _told(rs, lambda: t.test_the_keepers_events_reach_the_door_before_its_scope_dies(rs, user_scope))
