"""`connector keys set`: keys for a team, or for one bot, at a person's terminal (#3401), or with `--window` in a page of
this computer's own browser (`connector_keys_window`).

The operation is `connector_changes`, and the terminal, the restarts and how each bot stands afterwards are those of
`connector_keys`. Each value is typed there without being shown. That of one key can come from standard input or from a
file instead. It is never an argument: a shell keeps those in its history, and the computer shows them in its process list.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import replace
from functools import partial
import os
from pathlib import Path
import sys

from ..command_result import CommandFailure, CommandOutput
from .connector_keys import (_addresses, _also, _answers, _data, _left, _names, _s, _several, _whose, at_a_terminal, finish,
                             refuse_words)


def ask_and_save(args) -> CommandOutput:
    from ..connector_changes import KEY_TYPED, begin_set

    names, read = [*args.names, *args.extra], _reader(args)
    why = ("it asks for each value, which then stays out of this shell's history and the computer's process list. "
           f"{KEY_TYPED}")
    if any(one.startswith("-") or "=" in one for one in names):
        refuse_words(args, names, "names of keys, and only --bot, --stdin, --file and --json besides", why)
    if args.window:
        if read or len(names) > 1:
            refuse_words(args, (), "one key's name or none with --window, and only --bot and --json besides",
                         "with a name the page asks for that key, and without one it takes a list of them")
        from .connector_keys_window import ask_in_a_window

        return ask_in_a_window(args, names)
    if not names:
        refuse_words(args, (), "the name of each key, or --window to paste several in your browser", KEY_TYPED)
    if read and (len(names) > 1 or args.stdin and args.file is not None):
        refuse_words(args, (), "one key's name with --stdin or --file, and one of those two", KEY_TYPED)
    return at_a_terminal(args, partial(begin_set, names=names), partial(_save, read=read, file=args.file), piped=args.stdin,
                         again="run the command again with the same value to see it")


def _reader(args):
    """What reads the value that ``args`` say is somewhere, or None when it is typed."""
    return _from_stdin if args.stdin else partial(_from_file, args.file) if args.file is not None else None


def _from_stdin(terminal, change) -> str:
    from ..connector_changes import _LONGEST

    if sys.stdin is None or sys.stdin.isatty():
        raise CommandFailure("invalid_argument", "standard input is this terminal, which would show the value; nothing was changed",
                             hint="leave --stdin out to type it without showing it, or pipe it in from a command")
    terminal.say("  Reading the value from standard input...")
    with suppress(OSError):  # the program behind a pipe can have set it to give what is there so far, and no more
        os.set_blocking(sys.stdin.fileno(), True)
    try:
        text = sys.stdin.buffer.read(_LONGEST).decode(errors="replace")
    except OSError as exc:
        raise _unreadable("standard input", exc) from exc
    return _one_value(change, text, "standard input", "the text on standard input")


def _from_file(path: str, _terminal, change) -> str:
    """The path is not repeated: it can be a key, typed where the path goes."""
    from ..connector_changes import _LONGEST

    if change.name.endswith("_PATH"):
        raise CommandFailure(
            "invalid_argument", f"{change.name} is the path of something that is no key, and --file gives what a file has in it; "
                                "nothing was changed", hint="leave --file out, and type the whole path that the bots are to use")
    return _one_value(change, _read(path, _LONGEST)[1].decode(errors="replace"), "the file", "the text in the file")


def _read(path: str, *longest: int) -> tuple[Path, bytes]:
    from ..connector_changes import read_file

    try:
        file = Path(os.path.abspath(Path(path).expanduser()))
        return file, read_file(file, *longest)
    except (OSError, ValueError) as exc:
        raise _unreadable("the file", exc) from exc
    except RuntimeError as exc:  # a home folder that is nobody's
        raise CommandFailure("invalid_argument", "the file has no such folder to be in; nothing was changed") from exc


def _take_the_file(change, path: str) -> None:
    """Take the file at ``path`` itself for a key that is one."""
    file, content = _read(path)
    if not content.strip():
        raise CommandFailure("invalid_argument", "the file has nothing in it; nothing was changed")
    change.take_copy(file, content)


def _unreadable(what: str, exc: OSError | ValueError) -> CommandFailure:
    return CommandFailure("unavailable", f"{what} could not be read ({getattr(exc, 'strerror', None) or type(exc).__name__}); "
                                         "nothing was changed")


def _one_value(change, text: str, where: str, what: str) -> str:
    """``text`` without the line break that ends it, which most commands and editors put there. Nothing else is taken away."""
    value = text[:-2] if text.endswith("\r\n") else text.removesuffix("\n")
    if not value:
        raise CommandFailure("invalid_argument", f"{where} has no value in it; nothing was changed")
    if why := change.why_again(value):
        raise CommandFailure("invalid_argument", f"{what} {why}; nothing was changed",
                             hint="one line break at the end is left out, and nothing else is changed")
    return value


def _typed(terminal, change, or_enter: str) -> str:
    """What a person types for ``change``, asked again until it can be saved, or "" for none."""
    prompt = "  New value, not shown as you type: "
    value = terminal.hidden(prompt)
    while why := change.why_again(value):
        terminal.say(f"  What you typed {why}. It was not tested.", f"  Type or paste it again, or press Enter to {or_enter}.")
        value = terminal.hidden(prompt)
    return value


def _before(change) -> list[str]:
    """What is known before the value is typed."""
    lines = [f"{change.name}, for {_whose(change) if change.bot else f'the whole of {change.fleet}'}"]
    if change.bots:
        lines.append(f"  Used by    {_names(change.bots)}")
    else:
        lines.append("  Used by    no bot from here: each one that reads it has a line of its own for it")
    return [*lines, *_also(change)]


def _save(terminal, changes, read, file: str | None) -> CommandOutput:
    from ..connector_changes import KeyFileChange

    data = partial(_data, changes, "saved", more=lambda change: {"already_saved": change.kept})
    asked = list(changes.keys)
    for change in asked:
        terminal.say(*_before(change))
        if file is not None and isinstance(change, KeyFileChange):
            _take_the_file(change, file)
            continue
        value = read(terminal, change) if read else _typed(
            terminal, change, "change nothing" if len(asked) == 1 else "leave it as it is")
        if value:
            change.take(value)
        else:
            changes.drop(change)
    if not changes.keys:
        return CommandOutput(data(), lines=("Nothing was typed, so nothing was changed.",))
    while lacks := changes.lacks():
        for change, key in lacks:
            terminal.say(*_before(change), f"  Needed     {key} cannot be tested without it, and it has no value here")
            if value := _typed(terminal, change, "go on without it"):
                changes.add(change, value)
            else:
                changes.drop(change)
    changes.test(asking=lambda: terminal.say(f"  Asking {_s(changes.keys, 'its provider', 'the providers')}..."))
    if _choose(terminal, changes):
        changes.test()
    done = save_on_a_yes(terminal, changes, data)
    if file is not None and (changes.is_done or changes.kept) and not asked[0].is_read:
        done = replace(done, lines=(*done.lines, f"The file that you gave still has the {asked[0].what} in it."))
    return done


def save_on_a_yes(terminal, changes, data, summary: list[str] | None = None) -> CommandOutput:
    """Show what is to be saved, ask once for all of it, and go on to the restarts. ``data`` gives what `--json` says."""
    terminal.say(*(_summary(changes) if summary is None else summary))
    new = [one for one in changes.keys if not one.kept]
    if not new:
        terminal.say(_s(changes.keys, "That is the value already saved there, so there is nothing to save.",
                        "Those are the values already saved there, so there is nothing to save."))
    elif terminal.ask(f"Save {_s(new, 'it', 'them')}? Type yes, or press Enter to change nothing: ").lower() not in ("yes", "y"):
        return CommandOutput(data(), lines=("Nothing was changed.",))
    return finish(terminal, changes, "saved", changes.save, data)


def _choose(terminal, changes) -> bool:
    """Settle the values that the bots have nowhere and that a key was found to reach. One is taken without a question, since
    the summary shows it before the yes, and of several a person says which. Whether there is any to save so."""
    added = False
    while found := changes.choices():
        key, theirs, options = found[0]  # one at a time, since what it settles is no choice for another key
        names = [name for name in theirs if any(name in values for _words, values in options)]
        words, values = options[0] if len(options) == 1 else _chosen(terminal, key, names, options)
        for name in names:
            if name in values:
                changes.add(theirs[name], values[name], words)
                added = True
            else:
                changes.drop(theirs[name])
    return added


def _chosen(terminal, key: str, names: list[str], options) -> tuple[str, dict[str, str]]:
    terminal.say(f"{key} reaches each of these, and {_names(names)} {_s(names, 'says', 'say')} which one the bots use:",
                 *(f"  {at:>3}  {words}" for at, (words, _values) in enumerate(options, 1)))
    while answer := terminal.ask(f"Type its number, or press Enter to leave {_names(names)} without a value: ", ends=True):
        if answer in map(str, range(1, len(options) + 1)):
            return options[int(answer) - 1]
        terminal.say(f"That is no number from 1 to {len(options)}.")
    return "", {}


def _summary(changes) -> list[str]:
    """What there is to say yes to: what is saved for each key, or, when the file has it all already, only the restarts."""
    what = "key" if any(one.is_key for one in changes.keys) else "value"
    lines = [line for one in changes.keys for line in ("", *_one_key(one))]
    lines += ["", *_several("Left", _left(changes, now=True))] * bool(changes.left)
    running, alone, stopping, stopped = changes.to_restart()
    if (len(changes.keys) > 1 or changes.left) and (changes.elsewhere or running or alone or stopping or stopped):
        lines.append("")
    lines += _addresses(changes)
    if running and changes.kept:
        lines.append(f"  Restart    {_names(running)} {_s(running, 'was', 'were')} not seen to run with "
                     f"{_s(changes.keys, 'it', 'them')}: a restart is offered next")
    elif running:
        lines.append(f"  Restart    {_names(running)} {_s(running, 'reads', 'read')} a changed {what} only at a "
                     "restart, offered after the save")
    if alone:
        lines.append(f"  Left alone {_names(alone)} {_s(alone, 'is', 'are')} left alone for now and "
                     f"{_s(alone, 'reads', 'read')} a changed {what} at {_s(alone, 'its', 'their')} next restart after that")
    if stopping:
        lines.append(f"  Stopping   {_names(stopping)} {_s(stopping, 'reads', 'read')} a changed {what} at the next "
                     "start after the stop")
    if stopped:
        lines.append(f"  Stopped    {_names(stopped)} {_s(stopped, 'reads', 'read')} {_s(changes.keys, 'it', 'them')} when started")
    return [*lines, ""]


def _one_key(change) -> list[str]:
    from ..connector_changes import OLD
    from ..key_listing import in_words

    lines = [f"  Key        {change.name}, {change.shown}",
             f"  Saved in   {change.path}" + (", which has this value already" if change.kept else
                                              ", in place of the value there" if change.replaces else "")]
    if change.copies_to:
        lines.append(f"  Copied to  {change.copies_to}, for your user only. The bots read that copy, not the file you gave")
    if change.shut_out:
        lines.append(f"  Not for    the shell of {_names(change.shut_out)}: with isolation and the sandbox on, what it starts, "
                     "such as git, cannot open that copy. If it has to, leave --file out and type the path of a file elsewhere")
    if change.chosen:  # so nobody was told yet who gets it
        lines += _before(change)[1:]
        if other := [bot for bot in change.bots if change.saw(bot).has == OLD]:
            lines.append(f"  Now        {_names(other)} {_s(other, 'runs', 'run')} with another value")
    lines += _answers(change)
    if change.hides and (change.bots or not change.bot):
        lines.append(f"  Hides      the {_s(change.hides, 'value', 'values')} of {_names(map(in_words, change.hides))}, for "
                     f"{change.bot or 'this team'} alone")
    for bot, path in change.own.items():
        lines.append(f"  Unchanged  {bot} keeps a value of its own, in {path}")
    for bot, path in change.blank.items():
        lines.append(f"  {'No ' + change.what:<9}  {bot}: an empty line in {path} hides the one saved here")
    return lines
