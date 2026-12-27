"""`connector keys remove`: take one key away from a team, or from one bot, at a person's terminal (#3401).

The operation is `key_removal`, and the terminal, the restarts and how each bot stands afterwards are those of
`connector_keys`. Only the terminal is shown the end of a key.
"""

from __future__ import annotations

from functools import partial

from ..command_result import CommandOutput
from .connector_keys import (_addresses, _also, _answers, _data, _names, _s, _several, _to_restart, _whose, at_a_terminal,
                             finish, refuse_words)


def remove(args) -> CommandOutput:
    from ..connector_changes import KEY_TYPED
    from ..key_removal import begin_remove

    if args.extra or "=" in args.name:
        refuse_words(args, args.extra, "one key's name, and only --bot and --json after it", f"it takes no value. {KEY_TYPED}")
    return at_a_terminal(args, partial(begin_remove, name=args.name), _ask_and_remove,
                         again="`connector keys list` says what each bot has now")


def _by(bots, what: dict) -> list[tuple[object, list[str]]]:
    """``bots`` by what each has in ``what``."""
    return [(one, [bot for bot in bots if what[bot] == one]) for one in dict.fromkeys(what[bot] for bot in bots)]


def _needed_by(change) -> list[str]:
    """What needs the key here, before anything else."""
    if not any(change.needed_for.values()):
        who = f"{change.bot} does not declare it" if change.bot else f"no bot of {change.fleet} declares it"
        return [f"not known: {who}, but something else may read it"]
    if not change.bots:
        return ["no bot from here: each one that uses it has a line of its own for it"]
    return [f"{_names(bots)}, for {_names(sorted(uses))}"
            for uses, bots in _by(change.bots, {bot: frozenset(change.needed_for[bot]) for bot in change.bots})]


def _instead(change) -> list[str]:
    """What the bots have without it, and what stops working where that is nothing, or does not work already."""
    from ..credentials import shown_address
    from ..key_listing import CHANNEL

    def works(uses) -> str:
        return _s(uses, "stops working", "stop working") if change.there else _s(uses, "does not work", "do not work")

    said, left = [], change.left
    for (source, other, needs, still), bots in _by(change.bots, {
            bot: (change.then[bot], left.enough.get(bot), frozenset(change.needed_for[bot]), left.still.get(bot, frozenset()))
            for bot in change.bots}):
        gets, goes_on, stops = _s(bots, "gets", "get"), sorted(needs & still), sorted(needs - still)
        if not source.level and source.unclear:
            said.append(f"what {_names(bots)} {gets} is not known: {source.unclear}")
        elif source.set is not False:
            there = f", {shown_address(source.value)}" if change.is_address and source.value else ""
            said.append(f"{_names(bots)} {gets} {change.gives(bots[0])}{there}: {source.file}"
                        + (f". Whether that is a value is not known: {source.unclear}" if source.unclear else ""))
        else:
            empty = f" (the line for it in {source.file} is empty)" if source.file and source.level != CHANNEL else ""
            said.append(f"{_names(bots)} {gets} nothing{empty}" + (
                f", and {_s(bots, 'has', 'have')} {other} in its place" + (f" for {_names(goes_on)}" if stops else "") if other
                else f", which {_names(goes_on)} can do without" if goes_on else "") + (
                f", so {_names(stops)} {works(stops)} for {_s(bots, 'it', 'them')}" if stops else ""))
    return said


def _own(change) -> list[str]:
    return [*(f"  Unchanged  {bot} gets its own token by this name too, from {key}" for bot, key in change.own_token.items()),
            *(f"  Unchanged  {bot} keeps a value of its own, in {path}" for bot, path in change.own.items()),
            *(f"  No key     {bot}: an empty line in {path} gives it none, whatever is removed here"
              for bot, path in change.blank.items())]


def _summary(changes, change) -> list[str]:
    """What there is to say yes to, what it takes away first."""
    from ..credentials import shown_address, shown_ending
    from ..key_listing import in_words

    value, show = change.values[-1], shown_address if change.is_address else shown_ending
    what = "an empty line" if not value else show(value) if value in change.old else "set"
    more = f", and {len(change.lines) - 1} more for it above that" if len(change.lines) > 1 else ""
    lines = ["", *_several("Needed by", _needed_by(change)), *_others(change),
             f"  Removes    {change.name}, {what}{more}",
             f"  From       {in_words(change.level, change.bot or '')}: {change.path}", *_several("Instead", _instead(change))]
    if change.left.still or any(source.level and source.set is not False for source in change.then.values()):
        # With nothing instead, or what is not known, there is nothing to test.
        lines += _answers(change)
    lines += _addresses(changes)
    if told := {bot for group in change.answers if group.state == "failing" for bot in group.affected}:
        told = sorted(told - {change.context.fleet.manager})
        lines.append(f"  Message    {_names(['the manager', 'the alert chat', *told])} are told of this key problem, unless "
                     "they were before")
    running, alone, stopping, stopped = _to_restart(changes)
    keeps = [bot for bot in running if change.saw(bot).old_in]
    if keeps:
        lines.append(f"  Restart    {_names(keeps)} {_s(keeps, 'keeps', 'keep')} the old {change.what} until "
                     f"{_s(keeps, 'it restarts', 'they restart')}, which is offered next")
    if others := [bot for bot in running if bot not in keeps]:
        lines.append(f"  Restart    {_names(others)} {_s(others, 'reads', 'read')} the change only at a restart, which is "
                     "offered next")
    if alone:
        lines.append(f"  Left alone {_names(alone)} {_s(alone, 'is', 'are')} left alone for now and "
                     f"{_s(alone, 'reads', 'read')} the change at {_s(alone, 'its', 'their')} next restart after that")
    if stopping:
        lines.append(f"  Stopping   {_names(stopping)} {_s(stopping, 'reads', 'read')} the change at the next start after the "
                     "stop")
    if stopped:
        lines.append(f"  Stopped    {_names(stopped)} {_s(stopped, 'reads', 'read')} the change when started")
    return [*lines, *_own(change), ""]


def _others(change) -> list[str]:
    """Who loses the key in the other teams that read this file too."""
    lines = _also(change, "they lose it there too, " + "their keys for it are used at another address then, " * change.is_address
                  + "and no restart is offered for them here")
    return [*lines, *(f"             What each has then: claudlobby --fleet {team} connector keys list"
                      for team in dict.fromkeys(reader.at[0] for reader in change.also if reader.at))]


def _instead_data(change) -> list[dict]:
    return [{"bot": bot, "level": source.level or None, "set": source.set, "problem": source.unclear,
             "in_its_place": change.left.enough.get(bot)} for bot, source in change.then.items()]


def _nothing_there(change) -> tuple[str, ...]:
    """Why there is nothing to remove, and where its bots have a value from."""
    from ..key_listing import in_words

    where = f"{in_words(change.level, change.bot or '')}: {change.path}"
    now = _several("Now", _instead(change)) if change.bots else []
    said = (f"The line for {change.name} at the level of {where} is empty already" if change.lines else
            f"{change.name} is not set at the level of {where}")
    return f"{said}, so there is nothing to remove. Nothing was changed.", *now, *_own(change)


def _ask_and_remove(terminal, changes) -> CommandOutput:
    change, data = changes.keys[0], partial(_data, changes, "removed", more=lambda change: {"instead": _instead_data(change)})
    if not change.there:
        return CommandOutput(data(), lines=_nothing_there(change))
    terminal.say(f"{change.name}, for {_whose(change) if change.bot else f'the whole of {change.fleet}'}")
    changes.test(change.instead, lambda: terminal.say("  Asking the provider about what applies instead..."))
    terminal.say(*_summary(changes, change))
    if terminal.ask("Remove it? Type yes, or press Enter to change nothing: ").lower() not in ("yes", "y"):
        return CommandOutput(data(), lines=("Nothing was changed.",))
    return finish(terminal, changes, "removed", lambda: changes.write(change.remove, change.is_gone, "removed"), data)
