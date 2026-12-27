"""Take a key away from one level, a fleet's or one bot's, and say what its bots have then (#3401).

The other change on ``connector_changes.KeyChange``, in the same order:

    changes = begin_remove(root=, fleet=, name=, bot=)
                                 which lines go, what needs the key, and what each bot has without them, in the one
                                 ``KeyRemoval`` of its ``keys``
    change.there                 whether there is anything to take away
    changes.test(change.instead) the provider's answer about what the bots get instead
    changes.write(change.remove, change.is_gone, "removed")
                                 gone, or raises with nothing changed
    changes.record(), look() and restart(bot)
                                 as for a key that is saved. Each look also reads again what the bots get instead

What a bot has without the lines is what `connector keys list` would say of the other levels (``key_listing``), so the
two cannot disagree. Nothing here prints or asks, and no result, error or record has any part of a value.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any, NamedTuple

from . import dotenv, env_tiers, key_addresses
from .command_result import CommandFailure
from .config import TELEGRAM_PLUGIN_TOKEN_VAR
from .connector_changes import (_TELEGRAMS, ANOTHER, NONE, OLD, UNSEEN, KeyChange, KeyChanges, Reading, _bare, _names_a_key,
                                _own_line, _stops_at, bots_using, channels, gets_the_plugins, lines_giving, own_lines, read_for,
                                stopped_shell)
from .credentials import unset
from .key_checks import _ALIKE, plan_fleet
from .key_listing import _CLAUDES, CHANNEL, Source, _source, _used_for, in_words


class Left(NamedTuple):
    """What each user of a key has once the lines that go are gone."""

    #: The line of its own that a bot keeps, by ``_own_line``. No other bot is in here.
    keeps: dict[str, tuple[str, str, str | None]]
    gets: dict[str, Source]
    #: The other key that a bot has in the place of this one.
    enough: dict[str, str]
    #: What goes on for a bot without a value of this name: with that other key, or since it can do without.
    still: dict[str, frozenset[str]]
    #: What a test of all that asks, by bot and key (``key_checks._Target.signature``).
    asks: dict[tuple[str, str], tuple]
    plan: Any
    #: What each bot declares and gets then, as `credentials.declared_and_resolved`, but for those of which it is not known.
    after: dict[str, tuple]


@dataclass
class KeyRemoval(KeyChange):
    """One key that is taken away from a fleet's level, or from one bot's."""

    #: What each user needs the key for, by what it declares.
    needed_for: dict[str, set[str]] = field(default_factory=dict)
    left: Left = field(default=None, repr=False)
    #: What that was when it was tested, and shown before the yes.
    tested: Left = field(default=None, repr=False)
    #: The Telegram bots that get a token of their own by the plugin's name, which this is, each with its own name for it.
    own_token: dict[str, str] = field(default_factory=dict)
    #: Why what the bots get instead is not what was tested any more, or None.
    moved: str | None = None

    action = "removed"
    this = "the one that applies instead"
    told_when_it_works = " If your session began before another one was removed, it gets this one when it next starts."

    @property
    def then(self) -> dict[str, Source]:
        """What each of ``bots`` has once the lines are gone."""
        return {bot: self.left.gets[bot] for bot in self.bots}

    @property
    def values(self) -> list[str]:
        """What the lines give the name, the one that a bot gets last."""
        return [_given(line) for line in self.lines]

    @property
    def there(self) -> bool:
        """Whether there is a value to take away, or an empty line that hides the value of another level."""
        return any(self.values) or bool(self.lines) and self.gets_another

    @property
    def gets_another(self) -> bool:
        """Whether a bot has, or may have, another value once this one is gone."""
        return any(source.set is not False for source in self.then.values())

    @property
    def others(self) -> set[str]:
        """What went is an old one also when a bot gets the same from another level."""
        gone = {form for value in self.values for form in (value, _bare(value))}
        return self.old & gone | super().others

    @property
    def unproven(self) -> list[str]:
        return [self.moved] * bool(self.moved) + (super().unproven if self.gets_another or self.left.enough else [])

    @property
    def works(self) -> bool:
        return not self.moved and super().works and all(source.sure or source.set is False for source in self.then.values())

    def _answered(self) -> list:
        """A bot that has nothing instead says nothing of what another one has."""
        then = self.then
        return [one for one in self.check.results if one.bot in self.left.enough or one.bot not in then
                or then[one.bot].set is not False]

    @property
    def given(self) -> set[str]:
        return {source.value for source in self.then.values()} - {""}

    def due(self, bot: str | None) -> str:
        return self.left.gets[bot].value if bot in self.bots else ""

    def gives(self, bot: str) -> str:
        source = self.then.get(bot)
        if source is None or source.set is False:
            return f"no {self.what}"
        return (f"the {self.what} of {in_words(source.level, source.owner, source.file)}" if source.level else
                f"whatever else sets {self.name}")

    def reads_from(self, bot: str) -> str:
        return "no_key" if self.then[bot].set is False else self.then[bot].level or UNSEEN

    def without(self, bot: str) -> str:
        """That it runs with no value, in words. What its Telegram channel reads in its own folder is in no session."""
        source, other = self.then.get(bot), self.left.enough.get(bot)
        reads = source is not None and source.level == CHANNEL and source.set
        return super().without(bot) + (f", so its Telegram channel reads the {self.what} in its own folder" if reads else
                                       f", and has {other} in its place" if other else "")

    def late(self, bot: str) -> bool:
        if bot not in self.bots:
            return super().late(bot)
        has, then = self.saw(bot).has, self.then[bot]
        return has in (OLD, UNSEEN) or has == ANOTHER and (then.sure or then.set is False) or (
            has == NONE and then.set is not False and then.level != CHANNEL)

    @property
    def in_its_place(self):
        return self.left.enough.values()

    def changed(self, declared: dict) -> dict:
        return self.left.after

    def instead(self):
        """The test of what the bots get instead."""
        return self.left.plan

    def read_again(self) -> None:
        """See whether what the bots get instead is still what was tested: a file can change until the last of them has
        started, and only what is known of what they get then says anything about the key that went."""
        if self.changed_at is not None:
            try:
                now = _left(read_for(root=self.context.paths.root, fleet=self.fleet, names=[self.name], bot=self.bot), self.name,
                            self.users, self.bots)
            except Exception as exc:  # noqa: BLE001 - what cannot be read again never hides the change
                self.moved = f"what the bots get instead could not be read again ({type(exc).__name__})"
            else:
                self.moved = (None if (now.gets, now.asks) == (self.tested.gets, self.tested.asks) else
                              "what the bots get instead has changed since it was tested")
                self.left = now

    def is_gone(self) -> bool:
        return not dotenv.lines_for(self.path, self.name)

    def remove(self) -> None:
        """Take the lines away, for ``KeyChanges.write``."""
        dotenv.remove_key(self.path, self.name, last_check=lambda: self.same_lines("removed"))


def begin_remove(*, root: Path, fleet: str | None, name: str, bot: str | None = None) -> KeyChanges:
    """What taking ``name`` away from the fleet's level, or from ``bot``'s, would touch. Changes nothing.

    Refuses what Claude signs in with, a file whose lines for the name cannot be taken out whole, and, without repeating
    it, a name that neither a bot uses nor the file has. One that only the file has can go: whatever used it may be gone
    already."""
    reading = read_for(root=root, fleet=fleet, names=[name], bot=bot)
    context, declared, plan, level, reads = reading.context, reading.declared, reading.plan, reading.level, reading.reads
    if name in _CLAUDES:
        raise CommandFailure(
            "conflict", f"{name} is what Claude signs in with, so it is not removed here; nothing was changed",
            hint=f"`claudlobby --fleet {context.fleet.name} connector keys list` says which bots use it. Without it, a bot signs "
                 f"in with its account. To take it away, delete its line in {level.path} yourself")
    dotenv.remove_key(level.path, name, check_only=True)
    lines, channel = dotenv.lines_for(level.path, name), channels(plan.targets, name)
    given = gets_the_plugins(declared, plan.targets, name)
    users = [one for one in sorted(declared) if bot in (None, one) and (name in reading.uses[one] or one in given)]
    used, own_token, a_token = bool(users), {}, any(map(_TELEGRAMS.fullmatch, map(_given, lines)))
    if not used:
        if not lines:
            bots_using(plan, name, "removed", bot=bot)  # which refuses it
        telegram = [target for target in plan.targets if target.service == "telegram"]
        if a_token:  # which a channel may run with
            channel = frozenset(target.bot for target in telegram)
        # Each has the value, whatever reads that. But start-bot.sh gives a channel its own token by the plugin's name.
        own_token = {target.bot: target.key for target in telegram if name == TELEGRAM_PLUGIN_TOKEN_VAR
                     and bot in (None, target.bot)}
        users = [one for one in ([bot] if bot else sorted(declared)) if one not in own_token]
        for one in users:
            reads[one].add(name)
    left = _left(reading, name, users)
    needed_for = {one: _used_for(name, declared[one][0], [target for target in plan.targets if target.bot == one])
                  | ({"Telegram"} if used and one in channel else set()) for one in users}
    change = KeyRemoval(
        context, name, level.path, tuple(one for one in users if one not in left.keeps), **own_lines(left.keeps), reads=reads,
        level=level.tier, bot=bot, hides=(), also=reading.also(name), provider=plan.session, channel=channel,
        shared=tuple(tier.path for tier in reading.wider if bot), replaces=False, what="key", old=set(), lines=lines,
        needed_for=needed_for, left=left, tested=left, own_token=own_token,
        is_address=name in key_addresses.names(context.paths, declared))
    needs = [need for needs, _values in declared.values() for need in needs if need.name == name]
    if not (_names_a_key(name, needs) if used else a_token or _A_KEYS_NAME.search(name)):
        change.what = "value"
    for line, value in zip(lines, change.values):
        if value and _ALIKE.fullmatch(line.partition("=")[2]):
            change.old.add(value)
        elif value:
            change.unclear = level.path, None if change.unclear else _bare(value)  # with two of them, no bot settles both
    return KeyChanges([change], reading)


def _left(reading: Reading, name: str, users, bots=None) -> Left:
    """What each of ``users`` has without the lines of the level that ``reading`` is of. Once these are gone, ``bots`` are
    the ones that they were for."""
    context, declared, _plan, level = reading[:4]
    there = [found for tier in (*reading.wider, level) if (found := env_tiers.cascade([tier]).get(name))]
    stay = [one for one in there if bots is not None or one.path != level.path]
    keeps, after, unclear = {}, dict(declared), {}
    for one in users:
        needs, values = declared[one]
        found, line = values.get(name), _own_line(context, one, name, values.get(name), level.tier)
        own = line and found and found._replace(assignments=found.assignments[-1:])  # as that place alone gives it
        if line and (line[0] != "bot" or (_applies([*there, found], name)[1] is None if bots is None else one not in bots)):
            keeps[one], given = line, own
        else:  # its own line, if any, is one that its shell may not reach, so it may have this level's value now
            given, unclear[one] = _applies([*stay, *([own] if own else [])], name)
        values = copy.copy(values)
        values.pop(name, None)
        if given is not None:
            values[name] = given
        after[one] = needs, values
    for target in reading.plan.targets:
        # As in ``begin_remove``, a channel can have its plugin's variable.
        if target.service == "telegram" and target.bot in unclear and name in (target.key, TELEGRAM_PLUGIN_TOKEN_VAR):
            values = after[target.bot][1]
            other = lines_giving(context, target.bot, TELEGRAM_PLUGIN_TOKEN_VAR, values.get(TELEGRAM_PLUGIN_TOKEN_VAR))
            if unset(values.get(target.key)) and other and not other[0].empty:
                unclear[target.bot] = (f"{TELEGRAM_PLUGIN_TOKEN_VAR} in {other[0].file} takes its place, and whose token that "
                                       "is was not looked at")
    plan = plan_fleet(context.paths, context.fleet, declared=after)
    plan.targets = [target for target in plan.targets if not unclear.get(target.bot)]  # it is not known what to test
    gets, enough, still = {}, {}, {}
    for one in users:
        if unclear.get(one):
            gets[one] = Source("", unclear=unclear[one])
            continue
        needs, targets = after[one][0], [target for target in plan.targets if target.bot == one]
        channel = next((target for target in targets if target.service == "telegram"), None)
        if channel and name == TELEGRAM_PLUGIN_TOKEN_VAR != channel.key:  # its own token, by the name the bot declares
            channel.reads = (*channel.reads, name)
        gets[one] = _source(context, plan, one, name, after[one][1], _stops_at, next(
            (target for target in targets if target.key == name), channel if name == TELEGRAM_PLUGIN_TOKEN_VAR else None))
        for target in targets if one not in keeps else ():
            if target.key == plan.instead.get((one, name)):
                enough[one], target.reads = target.key, (*target.reads, name)
            if target.key == enough.get(one) or name in target.optional:
                still[one] = still.get(one, frozenset()) | _used_for(target.key, needs, targets)
    asks = {(target.bot, target.key): target.signature for target in plan.only(name, users).targets}
    return Left(keeps, gets, enough, still, asks, plan, {one: what for one, what in after.items() if not unclear.get(one)})


def _applies(lines: list, name: str) -> tuple[Any, str | None]:
    """The one of ``lines`` that gives a bot its value, the least specific first and each an `env_tiers.Resolution`, and
    why that is not known, or None. The shell of its session reads those files in turn, so it is the last one. But bash
    ends at some lines that zsh reads past, and then it is the last one that bash gets to. Where it gets to none, what
    start-bot.sh has read stands, which is the last one again."""
    if not lines:
        return None, None
    last = lines[-1]
    bash = next((one for one in reversed(lines) if _stops_at(one.path, name) is None), last)
    if bash.value == last.value:
        return last, None

    def gives(one) -> str:
        return f"what {one.path} has" if one.value else "nothing"

    return last, (f"{stopped_shell(last.path, name, _stops_at(last.path, name))[0]}, if that is bash. It gets {gives(bash)} "
                  f"then, and {gives(last)} otherwise")


def _given(line: str) -> str:
    """What ``line`` gives its name: what a shell and this program both read, or else what this program does."""
    alike = _ALIKE.fullmatch(line.partition("=")[2])
    return next((one for one in alike.groups() if one), "") if alike else next(iter(dotenv.parse(line).values()), "")


#: A name that says that it holds a key. Without a bot that declares it, nothing else does.
_A_KEYS_NAME = re.compile(r"(?:KEY|TOKEN|SECRET|PASSWORD|(?:^|_)(?:PASS|PAT))S?(?:_?\d+)?$")
