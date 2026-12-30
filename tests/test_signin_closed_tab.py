"""A Claude sign-in whose tab closed: whoever comes back goes on with it or starts over, under the same
approval, and it never starts twice. The computer's own parts read says which; a browser keeps nothing."""
from uuid import uuid4

import pytest

from claudlobby.plane.owner_access import AccessDenied, OwnerAccess
from claudlobby.plane.owner_setup import SetupEngine
from tests.test_plane_owner_setup import (  # noqa: F401  (fixtures, and the helpers they come with)
    _attempts, _signin_until, link_signin, setup_authority, team_setup)

CODE = "accepted#" + "b" * 32


@pytest.fixture
def tabs(link_signin):  # noqa: F811
    """Two tabs, each with its own process on the computer, as over SSH."""
    first = link_signin.engine
    second = SetupEngine(OwnerAccess(link_signin.access.root, clock=link_signin.access._clock))
    try:
        yield link_signin, first, second
    finally:
        second.signin.shutdown()


def _part(engine, link):
    return engine.state(link.reader)["provider"]["signin"]


def test_a_tab_closed_before_the_sign_in_was_sent_can_be_started_from_another(tabs):
    link, _closed, engine = tabs
    generation = link.approval.generation
    assert _part(engine, link)["phase"] == "approved", "the approval is there and nothing has started"
    attempt = str(uuid4())
    engine.signin_begin(link.reader, generation, attempt)
    _signin_until(engine, link.approval, link.reader, attempt, "waiting")
    late = str(uuid4())  # the closed tab's own request arrives after all
    with pytest.raises(AccessDenied, match="signin_original_attempt_required"):
        engine.signin_begin(link.reader, generation, late)
    assert [row["attempt_id"] for row in _attempts(link.access)] == [attempt]


@pytest.mark.parametrize("code_sent", [False, True])
def test_when_the_tab_that_began_it_closes_the_other_can_start_over_unless_a_code_was_sent(tabs, code_sent):
    link, first, second = tabs
    generation, attempt = link.approval.generation, str(uuid4())
    first.signin_begin(link.reader, generation, attempt)
    _signin_until(first, link.approval, link.reader, attempt, "waiting")
    with pytest.raises(AccessDenied):
        second.signin_begin(link.reader, generation, str(uuid4()))  # both pressed: one sign-in
    assert _part(second, link)["attempt_id"] == attempt and _part(second, link)["phase"] == "waiting"
    if code_sent:
        with link.access._connection(write=True) as conn:
            conn.execute("UPDATE setup_provider SET code_delivered=1")
    first.signin.shutdown()
    part = _part(second, link)
    assert (part["phase"], part["reason"], part["retryable"]) == ("ended", "service_stopped", not code_sent)
    again = str(uuid4())
    if code_sent:  # a token may exist: never a second sign-in under one approval
        with pytest.raises(AccessDenied, match="signin_original_attempt_required"):
            second.signin_begin(link.reader, generation, again)
        return
    second.signin_begin(link.reader, generation, again)
    _signin_until(second, link.approval, link.reader, again, "waiting")
    second.signin_code(link.reader, generation, again, CODE)
    _signin_until(second, link.approval, link.reader, again, "connected")
    assert link.env.read_text().count("CLAUDE_CODE_OAUTH_TOKEN=") == 1
