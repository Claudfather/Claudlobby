"""Take a key away from one level, a fleet's or one bot's, and say what its bots have then (#3401).

The other change on ``connector_changes.KeyChange``, in the same order:

    change = begin_remove(root=, fleet=, name=, bot=)
                                 which lines go, what needs the key, and what each bot has without them
    change.there                 whether there is anything to take away
    change.test()                the provider's answer about what the bots get instead
    change.remove()              gone, or raises with nothing changed
    change.record(), look() and restart(bot)
                                 as for a key that is saved

What a bot has without the lines is what `connector keys list` would say of the other levels (``key_listing``), so the
two cannot disagree. Nothing here prints or asks, and no result, error or record has any part of a value.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import dotenv, env_tiers, key_problems
from .command_result import CommandFailure
from .config import TELEGRAM_PLUGIN_TOKEN_VAR
from .connector_changes import (_FINDABLE, ANOTHER, NONE, OLD, UNSEEN, KeyChange, _bare, _names_a_key, _own_line,
                                _stops_at, bots_using, own_lines, read_for, stopped_shell)
from .key_checks import _ALIKE, plan_fleet
from .key_listing import _CLAUDES, CHANNEL, Source, _source, _used_for, in_words


@dataclass
class KeyRemoval(KeyChange):
    """One key that is taken away from a fleet's level, or from one bot's."""

    #: The lines that go, as the file has them. A yes is for these and no others.
    lines: list[str] = field(default_factory=list, repr=False)
    #: What each of ``bots`` has once they are gone.
    then: dict[str, Source] = field(default_factory=dict)
    #: What each of ``users`` needs the key for, by what it declares.
    needed_for: dict[str, set[str]] = field(default_factory=dict)
    #: The other key that a bot has in the place of this one, which is enough for it.
    enough: dict[str, str] = field(default_factory=dict)
    #: The bots whose service can do without a value of this name.
    spared: frozenset[str] = frozenset()
    #: What the less specific levels give the name, an `env_tiers.Resolution` or None, and why that is not known, or None.
    rest: tuple[Any, str | None] = field(default=(None, None), repr=False)
    _plan: Any = field(default=None, repr=False)

    action = "removed"
    this = "the one that applies instead"
    told_when_it_works = " If your session began before another one was removed, it gets this one when it next starts."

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
    def unproven(self) -> list[str]:
        return super().unproven if self.gets_another else []

    @property
    def works(self) -> bool:
        return super().works and all(source.sure or source.set is False for source in self.then.values())

    def _answered(self) -> list:
        """A bot that has nothing instead says nothing of what another one has."""
        return [one for one in self.check.results if one.bot in self.enough or one.bot not in self.then
                or self.then[one.bot].set is not False]

    @property
    def given(self) -> set[str]:
        return {source.value for source in self.then.values()} - {""}

    def due(self, bot: str | None) -> str:
        return self.then[bot].value if bot in self.then else ""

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
        reads = bot in self.then and self.then[bot].level == CHANNEL and self.then[bot].set
        return super().without(bot) + (f", so its Telegram channel reads the {self.what} in its own folder" if reads else
                                       f", and has {self.enough[bot]} in its place" if bot in self.enough else "")

    def late(self, bot: str) -> bool:
        if bot not in self.then:
            return super().late(bot)
        has, then = self.saw(bot).has, self.then[bot]
        return has in (OLD, UNSEEN) or has == ANOTHER and (then.sure or then.set is False) or (
            has == NONE and then.set is not False and then.level != CHANNEL)

    def test(self) -> list[key_problems.Group]:
        """Ask the provider about what the bots get instead, before anything is removed."""
        return self._ask(lambda: self._plan)

    def remove(self) -> None:
        """Take the lines away. A failure raises ``CommandFailure``, with the file as it was."""
        def the_same() -> None:
            if dotenv.lines_for(self.path, self.name) != self.lines:
                raise CommandFailure("conflict", f"conflict: what {self.path} has for {self.name} changed after you were "
                                                 "asked; nothing was removed", hint="run the command again")

        self._write(lambda: dotenv.remove_key(self.path, self.name, last_check=the_same),
                    lambda: not dotenv.lines_for(self.path, self.name), "removed")


def begin_remove(*, root: Path, fleet: str | None, name: str, bot: str | None = None) -> KeyRemoval:
    """What taking ``name`` away from the fleet's level, or from ``bot``'s, would touch. Changes nothing.

    Refuses what Claude signs in with, a file whose lines for the name cannot be taken out whole, and, without repeating
    it, a name that neither a bot uses nor the file has. One that only the file has can go: whatever used it may be gone
    already."""
    context, declared, plan, level, wider, reads, also = read_for(root=root, fleet=fleet, name=name, bot=bot)
    config = context.fleet
    if name in _CLAUDES:
        raise CommandFailure(
            "conflict", f"{name} is what Claude signs in with, so it is not removed here; nothing was changed",
            hint=f"`claudlobby --fleet {config.name} connector keys list` says which bots use it. Without it, a bot signs in "
                 f"with its account. To take it away, delete its line in {level.path} yourself")
    dotenv.remove_key(level.path, name, check_only=True)
    lines, uses = dotenv.lines_for(level.path, name), plan.reads
    for target in plan.targets:  # a Telegram bot with no name of its own for its token declares none
        uses[target.bot].add(target.key)
    users = [one for one in sorted(uses) if name in uses[one] and bot in (None, one)]
    used = bool(users)
    if not (users or lines):
        bots_using(plan, name, "removed", bot=bot)  # which refuses it
    if bot and not users:  # it has the value, whatever reads that
        users = [bot]
        reads[bot].add(name)

    there = [found for tier in (*wider, level) if (found := env_tiers.cascade([tier]).get(name))]
    left = [one for one in there if one.path != level.path]
    at_bot, unread, proposed, unclear = {}, {}, {}, {}
    for one in users:
        found = declared[one][1].get(name)
        line = _own_line(context, one, name, found, level.tier)
        if line and line[0] == "bot" and _applies([*there, found], name)[1]:  # so it may have this level's value now
            unread[one] = found._replace(assignments=found.assignments[-1:])  # as its file alone gives it
        elif line:
            at_bot[one] = line
    bots = tuple(one for one in users if one not in at_bot)
    for one, (needs, values) in declared.items():
        if one in bots:
            values = copy.copy(values)
            values.pop(name, None)
            found, unclear[one] = _applies([*left, *([unread[one]] if one in unread else [])], name)
            if found is not None:
                values[name] = found
        proposed[one] = needs, values
    planned = plan_fleet(context.paths, config, declared=proposed)
    planned.targets = [target for target in planned.targets if not unclear.get(target.bot)]  # it is not known what to test
    token = name == TELEGRAM_PLUGIN_TOKEN_VAR
    for target in planned.targets if token else ():
        if target.service == "telegram" and target.key != name:  # its channel's own token, by the name the bot declares
            target.reads = (*target.reads, name)
    needed_for, then = {}, {}
    for one in users:
        needed_for[one] = _used_for(name, declared[one][0], [target for target in plan.targets if target.bot == one])
        if one in bots:
            if unclear[one]:
                then[one] = Source("", unclear=unclear[one])
                continue
            test = next((target for target in planned.targets if target.bot == one and (
                target.key == name or token and target.service == "telegram")), None)
            then[one] = _source(context, planned, one, name, proposed[one][1], _stops_at, test)

    change = KeyRemoval(
        context, name, level.path, bots, **own_lines(at_bot), reads=reads, level=level.tier, bot=bot, hides=(), also=also,
        shared=tuple(tier.path for tier in wider if bot), replaces=False, what="key", old=set(), lines=lines, then=then,
        needed_for=needed_for, rest=_applies(left, name), _plan=planned,
        spared=frozenset(target.bot for target in planned.targets if target.bot in bots and name in target.optional),
        enough={one: other for (one, key), other in planned.instead.items() if key == name and one in bots})
    needs = [need for needs, _values in declared.values() for need in needs if need.name == name]
    if not (_names_a_key(name, needs) if used else _looks_like_a_key(name, change.values)):
        change.what = "value"
    for line, value in zip(lines, change.values):
        if value and _ALIKE.fullmatch(line.partition("=")[2]):
            change.old.add(value)
        elif value:
            change.unclear = level.path, _bare(value)
    return change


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


def _looks_like_a_key(name: str, values: list[str]) -> bool:
    """Whether what no bot declares may be a key. A short value is in other places by chance."""
    return all(len(value) >= _FINDABLE for value in values if value) and not name.endswith(("_PATH", "_ID", "_USER"))
