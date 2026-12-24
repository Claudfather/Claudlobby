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
from functools import cache
from pathlib import Path
from typing import Any

from . import dotenv, env_tiers, key_problems
from .command_result import CommandFailure
from .connector_changes import (_FINDABLE, ANOTHER, NONE, OLD, UNSEEN, KeyChange, _bare, _names_a_key, _own_line,
                                bots_using, own_lines, read_for)
from .key_checks import _ALIKE, plan_fleet
from .key_listing import _CLAUDES, CHANNEL, Source, _source, _stops_at, _used_for, in_words


@dataclass
class KeyRemoval(KeyChange):
    """One key that is taken away from a fleet's level, or from one bot's."""

    #: The lines that go, as the file has them. A yes is for these and no others.
    lines: list[str] = field(default_factory=list, repr=False)
    #: What each of ``bots`` has once they are gone.
    then: dict[str, Source] = field(default_factory=dict)
    #: What each of ``users`` needs the key for.
    needed_for: dict[str, set[str]] = field(default_factory=dict)
    #: The other key that a bot has in the place of this one, which is enough for it.
    enough: dict[str, str] = field(default_factory=dict)
    #: What the less specific levels give the name, an `env_tiers.Resolution`, or None.
    rest: Any = field(default=None, repr=False)
    _plan: Any = field(default=None, repr=False)

    action = "removed"
    this = "the one that applies instead"
    told_when_it_works = " If your session began before another one was removed, it gets this one when it next starts."

    @property
    def values(self) -> list[str]:
        """What the lines give the name, the one that a bot gets last."""
        return [dotenv.parse(f"{self.name}={line.partition('=')[2]}").get(self.name, "") for line in self.lines]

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
    def new_one(self) -> str:
        return next((self.gives(bot) for bot, source in self.then.items() if self.value and source.value == self.value),
                    f"no {self.what}")

    def gives(self, bot: str) -> str:
        source = self.then[bot]
        if source.set is False:
            return f"no {self.what}"
        return (f"the {self.what} of {in_words(source.level, source.owner, source.file)}" if source.level else
                f"whatever else sets {self.name}")

    def reads_from(self, bot: str) -> str:
        return "no_key" if self.then[bot].set is False else self.then[bot].level or UNSEEN

    def without(self, bot: str) -> str:
        """That it runs with no value, in words. What its Telegram channel reads in its own folder is in no session."""
        reads = bot in self.then and self.then[bot].level == CHANNEL and self.then[bot].set
        return super().without(bot) + (f", so its Telegram channel reads the {self.what} in its own folder" if reads else "")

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
    context, declared, plan, level, wider, reads = read_for(root=root, fleet=fleet, name=name, bot=bot)
    config = context.fleet
    if name in _CLAUDES:
        raise CommandFailure(
            "conflict", f"{name} is what Claude signs in with, so it is not removed here; nothing was changed",
            hint=f"`claudlobby --fleet {config.name} connector keys list` says which bots use it. Without it, a bot signs in "
                 f"with its account. To take it away, delete its line in {level.path} yourself")
    dotenv.remove_key(level.path, name, check_only=True)
    lines, uses = dotenv.lines_for(level.path, name), plan.reads
    users = [one for one in sorted(uses) if name in uses[one] and bot in (None, one)]
    if not (users or lines):
        bots_using(plan, name, "removed", bot=bot)  # which refuses it
    at_bot = {one: line for one in users
              if (line := _own_line(context, one, name, declared[one][1].get(name), level.tier))}
    bots = tuple(one for one in users if one not in at_bot)

    rest, proposed = env_tiers.cascade(wider).get(name), {}
    for one, (needs, values) in declared.items():
        if one in bots:
            values = copy.copy(values)
            values.pop(name, None)
            if rest is not None:
                values[name] = rest
        proposed[one] = needs, values
    planned = plan_fleet(context.paths, config, declared=proposed)
    stops_at, needed_for, then = cache(_stops_at), {}, {}
    for one in users:
        theirs = [target for target in planned.targets if target.bot == one]
        needed_for[one] = _used_for(name, declared[one][0], theirs)
        if one in bots:
            then[one] = _source(context, planned, one, name, proposed[one][1], stops_at,
                                next((target for target in theirs if target.key == name), None))

    change = KeyRemoval(
        context, name, level.path, bots, **own_lines(at_bot), reads=reads, level=level.tier, bot=bot, hides=(),
        replaces=False, what="key", old=set(), lines=lines, then=then, needed_for=needed_for, rest=rest, _plan=planned,
        enough={one: other for (one, key), other in planned.instead.items() if key == name and one in bots})
    needs = [need for needs, _values in declared.values() for need in needs if need.name == name]
    if not (_names_a_key(name, needs) if users else _looks_like_a_key(name, change.values)):
        change.what = "value"
    for line, value in zip(lines, change.values):
        alike = _ALIKE.fullmatch(line.partition("=")[2])
        if alike:
            change.old |= {one for one in alike.groups() if one}
        elif value:
            change.unclear = level.path, _bare(value)
    change.value = next((one.value for one in then.values() if one.value), "")
    return change


def _looks_like_a_key(name: str, values: list[str]) -> bool:
    """Whether what no bot declares may be a key. A short value is in other places by chance."""
    return all(len(value) >= _FINDABLE for value in values if value) and not name.endswith(("_PATH", "_ID", "_USER"))
