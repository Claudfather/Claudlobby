"""Answering a running team's questions, allowed from the workspace: the run, its card and its one write."""
from types import SimpleNamespace

import pytest

from claudlobby.command_result import CommandFailure
from claudlobby.commands import host_owner_setup as guide, operator_context
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.plane import answers_allow, team_running
from claudlobby.plane.owner_access import AccessDenied
from tests import test_plane_owner_connected_actions_http as door
from tests import test_team_run as team_run
from tests.connected_session import ISSUER, ORIGIN, OWNER
from tests.test_plane_owner_connected_actions_http import active, cold, connected_actions, gateway, tmp_path  # noqa: F401

NAME = "human:paired-owner"
ALLOWED = {"state": "answers_allowed", "fleet": "example"}


class Pressed:
    """The page's press on one team: the run, with what the person says to its card."""

    def __init__(self, fixture, monkeypatch):
        self.fixture, self.access, self.package = fixture, fixture.access, fixture.adapter.package
        self.gate = []  # this test process has no unit of its own to prove
        monkeypatch.setattr(operator_context, "require_operator_context", lambda *given, **_: self.gate.append(given))
        team_run._linux(monkeypatch)

    def __call__(self, *, fleet="example", state="started", ssh=None, answer=NAME, **channel):
        self.channel = team_run.Channel(answer=answer, **channel)
        return self.over({"fleet": fleet}, self.channel, state=state, ssh=ssh)

    def over(self, asked, consent, *, state="started", ssh=None):
        return guide._answers_run(SimpleNamespace(root=self.access.root), self.access, self.package, state, asked,
                                  consent=consent, ssh=ssh).data

    def refuses(self, code, *, cards=0, **how):
        with pytest.raises(StdioRefused) as refused:
            self(**how)
        assert (refused.value.code, refused.value.data, len(self.channel.cards)) == (code, {}, cards)

    def held(self, kind):
        """The team's permission of this kind as the store has it, or None."""
        fixture = self.fixture
        read = {"message": self.access.current_message_grant, "answer": self.access.current_answer_grant}[kind]
        try:
            return read(expected_owner=fixture.owner, fleet_uid=fixture.ctx.fleet_uid)
        except AccessDenied:
            return None

    def takes_messages_back(self):
        self.access.revoke_messages(expected_owner=self.fixture.owner, fleet_uid=self.fixture.ctx.fleet_uid)


@pytest.fixture
def press(connected_actions, monkeypatch):  # noqa: F811
    return Pressed(connected_actions, monkeypatch)


def _may_answer(press):
    """What the page's own question says: whether this person may answer the team's questions now."""
    return door.post(press.fixture, "context", {"room": "example", "kind": "answer"}).status_code == 200


def test_one_card_and_its_yes_let_the_person_answer(press):
    messages = door.allow(press.fixture, "message")
    assert not _may_answer(press)
    assert press() == ALLOWED
    (card,) = press.channel.scopes
    assert press.channel.cards == ["allow_answers"] and tuple(sorted(card)) == answers_allow.CARD_KEYS
    assert press.channel.expiries == [card["expires_at"]] and not press.channel.long
    assert (card["fleet"], card["alias"]) == ("example", NAME)
    # Whose permission it is, by the link that is stored here, and what the yes does in one line.
    assert (card["principal"], card["issuer"], card["operational_origin"]) == (
        {"namespace": OWNER.namespace, "subject": OWNER.subject}, ISSUER, ORIGIN)
    assert card["host_uid"] == press.fixture.owner.host_uid and card["workspace_id"] and card["app_user_id"]
    line, taken, lasts = card["effects"]
    assert line.startswith("answer the questions of this team's bots from the website, as paired-owner, for owner ")
    assert line.endswith("; " + answers_allow.LIMITS)
    assert taken == "A bot takes an answer as your own words, and as a yes to what it asked."
    # The whole line a person can type: the command alone asks for a team, so the card gives this team's name.
    assert lasts == ("It lasts until it is taken back in this computer's terminal, with "
                     "`claudlobby host owner revoke-answers --target-fleet example`.")
    # Written for the person, the name and the team of the permission for messages, which stays as it was.
    answers = press.held("answer")
    assert (answers.owner, answers.fleet_uid, answers.actor_uid, answers.actor_alias) == (
        messages.owner, messages.fleet_uid, messages.actor_uid, messages.actor_alias)
    assert press.held("message") == messages and _may_answer(press)
    assert len(press.gate) == 1


def test_asked_again_it_says_so_without_a_card(press):
    door.allow(press.fixture, "message")
    press()
    was = press.held("answer")
    assert press() == ALLOWED and press.channel.cards == [] and press.held("answer") == was


def test_answers_allowed_alone_need_no_card_either(press):
    """The terminal can allow answers without messages. That person can answer, so there is nothing to ask."""
    was = door.allow(press.fixture, "answer")
    assert press() == ALLOWED and press.channel.cards == [] and press.held("answer") == was


def test_a_no_writes_nothing(press):
    door.allow(press.fixture, "message")
    press.refuses("declined", cards=1, decline=True)
    assert press.held("answer") is None and not _may_answer(press)


@pytest.mark.parametrize("answer", ["human:somebody-else", "paired-owner", None, True])
def test_a_yes_that_names_anybody_but_the_card_s_person_is_refused(press, answer):
    door.allow(press.fixture, "message")
    press.refuses("invalid_request", cards=1, answer=answer)
    assert press.held("answer") is None


def test_it_is_refused_before_any_card(press, monkeypatch):
    press.refuses("not_here", ssh=object())
    press.refuses("not_started", state="fresh")
    assert press.gate == []  # neither looked at anything
    press.refuses("no_team", fleet="another")
    press.refuses("messages_not_allowed")
    door.allow(press.fixture, "message")
    with monkeypatch.context() as updating:
        updating.setattr(team_running, "_busy", lambda installation: True)
        press.refuses("busy")
    with monkeypatch.context() as other:
        other.setattr("claudlobby.plane.owner_setup._linux", lambda: False)
        press.refuses("not_here")
    assert press.held("answer") is None


def test_without_an_active_owner_and_link_it_is_refused(press):
    door.allow(press.fixture, "message")
    press.access.workspace().revoke(expected_binding=press.fixture.binding, expected_owner=press.fixture.owner)
    press.refuses("setup_denied")
    assert press.held("answer") is None


def test_a_person_the_records_no_longer_know_is_refused(press, monkeypatch):
    from claudlobby.plane import team_answer
    door.allow(press.fixture, "message")
    real = team_answer._context

    def another(root, package, fleet, alias):
        found = real(root, package, fleet, alias)
        return SimpleNamespace(host_uid=found.host_uid, fleet_uid=found.fleet_uid,
                               caller=SimpleNamespace(uid="act_" + "0" * 32))
    monkeypatch.setattr(team_answer, "_context", another)
    press.refuses("no_alias")

    def elsewhere(root, package, fleet, alias):
        found = real(root, package, fleet, alias)
        return SimpleNamespace(host_uid="host_" + "0" * 32, fleet_uid=found.fleet_uid, caller=found.caller)
    monkeypatch.setattr(team_answer, "_context", elsewhere)
    press.refuses("no_alias")

    def another_team(root, package, fleet, alias):
        found = real(root, package, fleet, alias)
        other = found.fleet_uid[:-1] + ("1" if found.fleet_uid.endswith("0") else "0")
        return SimpleNamespace(host_uid=found.host_uid, fleet_uid=other, caller=found.caller)
    monkeypatch.setattr(team_answer, "_context", another_team)
    press.refuses("no_alias")
    assert press.held("answer") is None


def test_a_team_whose_recorded_names_cannot_be_read_is_told_to_try_again(press, monkeypatch):
    """Nobody can say whose such a team is. That is no refusal of the person, and no fault of the page."""
    from claudlobby import activation_identity
    from claudlobby.activation_state import ActivationError
    from claudlobby.plane.owner_access import AccessUnavailable
    door.allow(press.fixture, "message")

    def unreadable(*given, **how):
        raise ActivationError("no recorded names")
    monkeypatch.setattr(activation_identity, "read_current_identity_bindings", unreadable)
    with pytest.raises(AccessUnavailable):
        press()
    assert press.channel.cards == [] and press.held("answer") is None


def _changes(press, monkeypatch, what):
    """What can change while the card is open."""
    fixture, access = press.fixture, press.access
    if what == "messages taken back":
        return press.takes_messages_back
    if what == "messages taken back and given again":
        def again():
            press.takes_messages_back()
            door.allow(fixture, "message")
        return again
    if what == "the link ended":
        return lambda: access.workspace().revoke(expected_binding=fixture.binding, expected_owner=fixture.owner)
    if what == "the configuration moved":
        def moved():
            def differs(*_args, **_kwargs):
                raise CommandFailure("conflict", "current runtime changed during read")
            monkeypatch.setattr("claudlobby.active_config.RuntimeReadStamp.check", differs)
        return moved
    raise AssertionError(what)


@pytest.mark.parametrize("what", ["messages taken back", "messages taken back and given again", "the link ended",
                                  "the configuration moved"])
def test_a_yes_to_a_card_that_no_longer_holds_writes_nothing(press, monkeypatch, what):
    door.allow(press.fixture, "message")
    press.refuses("preview_lapsed", cards=1, during=_changes(press, monkeypatch, what))
    assert press.held("answer") is None


def test_answers_allowed_meanwhile_under_another_name_stay_theirs_and_the_yes_writes_nothing(press):
    """The terminal can allow answers for somebody else while the card is open. The card named one person."""
    fixture, access = press.fixture, press.access
    door.allow(fixture, "message")

    def other():
        with access._connection(write=True) as conn:
            access._allow_action_in(conn, "answer", fixture.owner, fixture.ctx.fleet_uid, fixture.ctx.bots["manager"].uid,
                                    "human:somebody-else")
    press.refuses("preview_lapsed", cards=1, during=other)
    assert press.held("answer").actor_alias == "human:somebody-else"
    assert press() == ALLOWED and press.channel.cards == []  # asked again: somebody may answer, so nothing is left to ask


def test_answers_allowed_meanwhile_under_the_same_name_stay_as_they_are(press):
    door.allow(press.fixture, "message")
    given = []
    assert press(during=lambda: given.append(door.allow(press.fixture, "answer"))) == ALLOWED
    assert press.held("answer") == given[0]


def test_an_update_that_keeps_the_computer_at_the_yes_is_busy_and_writes_nothing(press, monkeypatch):
    from claudlobby import runtime_admission
    from claudlobby.activation_state import ActivationError
    from contextlib import contextmanager
    door.allow(press.fixture, "message")

    @contextmanager
    def kept(*_args, **_kwargs):
        raise ActivationError("Git mutation admission refused: maintenance")
        yield

    def keep():
        monkeypatch.setattr(runtime_admission, "mutation_admission", kept)
    press.refuses("busy", cards=1, during=keep)
    assert press.held("answer") is None


def test_the_run_is_reached_by_its_own_intent_and_no_other(press, monkeypatch):
    seen = []
    monkeypatch.setattr(guide, "_answers_run", lambda *args, **kwargs: seen.append(args[4]) or SimpleNamespace(data=ALLOWED))
    monkeypatch.setattr(guide, "_off_run", lambda *a, **k: pytest.fail("routed to the off run"))
    monkeypatch.setattr("claudlobby.plane.owner_setup.managed_setup", lambda root: SimpleNamespace(
        installation=object(), source_revision="0" * 40))
    monkeypatch.setattr("claudlobby.plane.owner_source.start_state", lambda *_: "started")
    profile = SimpleNamespace(runtime=None, receipt_revision="0" * 40)
    access = SimpleNamespace(path=press.access.root / "no-owner.db")

    def run(**intents):
        return guide.run_computer(SimpleNamespace(update_record=None, **intents), SimpleNamespace(root=press.access.root),
                                  access, consent=object(), profile=profile).data
    assert run(allow_answers={"fleet": "example"}) == ALLOWED and seen == [{"fleet": "example"}]
    for other in ({"take_off": {"fleet": "example", "bot": "worker"}}, {"start_team": {}}, {"link_claude": True},
                  {"answer": {"permission_id": "perm_" + "0" * 32, "decision": "approve"}}):
        with pytest.raises(StdioRefused, match="^invalid_request$"):
            run(allow_answers={"fleet": "example"}, **other)
    assert len(seen) == 1
