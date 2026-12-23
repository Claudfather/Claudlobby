"""`connector keys list` and `connector keys test`: what a person reads of the keys that are saved (#3401).

The end of a key is for a person's own terminal, as in `connector keys set`. A pipe, `--json` and a bot's shell get
"set" in its place. What is known is `key_listing`'s, and a test is the key check's own run (`host_credentials`).
"""

from __future__ import annotations

import sys

from ..command_result import CommandOutput
from .connector_keys import _names, _s, _tested, reading


def _line(label: str, text: str) -> str:
    return f"  {label:<9}  {text}"


def _place(level: str, owner: str = "", file: object = "fleet.yaml") -> str:
    """Where a value comes from, in words: the level of a listing or of the key check."""
    from ..env_tiers import IN_FLEET_YAML, place

    if level in IN_FLEET_YAML:
        return f"the {place(level, owner, file)}"
    return {"host": "this computer", "root": "this installation", "fleet": "the team", "bot": f"{owner} itself",
            "channel": f"the Telegram channel of {owner}", "settings": "a Claude settings file"}[level]


def _from(source) -> str:
    from ..env_tiers import IN_FLEET_YAML

    words = _place(source.level, source.owner, source.file)
    return words if source.level in IN_FLEET_YAML else f"{words}: {source.file}"


def _answered(test) -> str:
    """The last answer and when. One that works needs no more words than that."""
    from ..key_listing import ELSEWHERE
    from ..key_problems import _when

    if test.state == "never_tested":
        return f"not tested yet: {test.detail}" if test.detail == ELSEWHERE else "never tested"
    if test.state == "not_checked":
        return f"not checked: {_unchecked(test.detail)}"
    if test.state == "not_known":
        return "not known"
    about = f"{test.tested_with}, which is tested with it, " if test.tested_with else ""
    return f"{about}{_said(test)} ({_when(test.at)})"


def _said(test) -> str:
    """An answer in the words of `connector keys set`, without the detail of one that works."""
    return "works" if test.state == "works" else _tested(test)


def _unchecked(why: str) -> str:
    return "nothing tests this value" if why in ("", "no check is written for this key") else why.rstrip(".")


def _value(row, shown: bool) -> str:
    from ..credentials import shown_ending

    if row.source.level == "secret_files" or row.key.endswith("_PATH"):
        return "the path of a file"  # which its last characters would pass off as a key's
    if row.source.set is None:
        return f"not known: {row.source.unclear}"
    return shown_ending(row.source.value) if shown and not row.source.unclear else "set"


def _not_set(listing, row) -> str:
    """Why there is no value, and what gives one."""
    from ..env_tiers import IN_FLEET_YAML

    source, command = row.source, f"claudlobby --fleet {listing.fleet} connector keys set {row.key}"
    if row.instead:
        return f"not needed: {_names([user.bot for user in row.users])} {_s(row.users, 'has', 'have')} {row.instead} in its place"
    bots, reads = _names([user.bot for user in row.users]), _s(row.users, "reads", "read")
    starts = _s(row.users, "it next starts", "they next start")
    if source.level == "channel":
        return f"to set it: put it in {source.file} as {row.key}. {bots} {reads} it when {starts}"
    if source.level in ("bot", "settings", *IN_FLEET_YAML):
        applied = source.level in IN_FLEET_YAML
        line = f"an empty line in {_from(source) if applied else source.file}"
        delete = "Delete that line" + (" and apply that with `claudlobby host update apply`" if applied else "")
        return (f"{line} hides the value of {_place(source.hides, source.owner)}. {delete}. {bots} {reads} that value when "
                f"{starts}" if source.hides else f"{line} gives it no value. {delete}, then set it for the team: {command}")
    return f"an empty line in {source.file} gives it no value. To set it: {command}" if source.level else f"to set it: {command}"


def _running(listing, row) -> list[str]:
    """The bots that are not known to run with this value, each with what is, and the restart that gives it to them."""
    from ..connector_changes import ANOTHER, NONE, STOPPED, UNSEEN

    lines, set_ = [], row.source.set is not False
    for user in row.users:
        what = {ANOTHER: "runs with another value", NONE: "runs without it"}.get(user.runs_with)
        if what is None or not set_ and user.runs_with == NONE:
            continue
        if not set_:
            lines.append(_line("Still has", f"{user.bot} runs with a value that nothing gives it any more"))
        elif user.stopping:
            lines.append(_line("Stopping", f"{user.bot} {what} and is stopping: it gets this value when it next starts"))
        elif restart := listing.restart(row, user):
            lines.append(_line("Restart", f"{user.bot} {what}: {restart}"))
    if stopped := [user.bot for user in row.users if user.runs_with == STOPPED]:
        lines.append(_line("Stopped", f"{_names(stopped)} {_s(stopped, 'is', 'are')} not running" + (
            f", and {_s(stopped, 'gets', 'get')} it when started" if set_ else "")))
    if hidden := [user.bot for user in row.users if user.runs_with == UNSEEN and not user.seen]:
        lines.append(_line("Not known", f"what {_names(hidden)} {_s(hidden, 'runs', 'run')} with could not be seen"))
    if set_ and (unclear := [user.bot for user in row.users if user.runs_with == UNSEEN and user.seen]):
        why = {"settings": "Claude reads that file itself, which a look at the bot does not show",
               "channel": "its Telegram channel read that file when it started, which a look at the bot does not show"}.get(
                   row.source.level, row.source.unclear)
        lines.append(_line("Not known", f"whether {_names(unclear)} {_s(unclear, 'runs', 'run')} with it: {why}"))
    return lines


def _key(listing, row, shown: bool) -> list[str]:
    lines = ["", f"{row.key}, for {_names(sorted(row.used_for))}"]
    if row.source.set is False:
        lines.append(_line("Not set", _not_set(listing, row)))
    else:
        if row.source.level:
            lines.append(_line("From", _from(row.source)))
        lines += [_line("Value", _value(row, shown)), _line("Last test", _answered(row.test))]
    return [*lines, _line("Used by", _names([user.bot for user in row.users])), *_running(listing, row)]


def _sign_in(signed) -> list[str]:
    if signed.service == "github":
        lines = ["", "This computer's GitHub sign-in", _line("Last test", _answered(signed.test))]
    else:
        where = f"the account in {signed.source.file}" if not signed.name else (
            f"{signed.name}, from {_from(signed.source)}" if signed.source.file else f"not known: {signed.source.unclear}")
        lines = ["", "Claude's sign-in", _line("From", where), _line("State", _refused(signed.refused))]
    lines.append(_line("Used by", _names(signed.bots)))
    if signed.how:
        lines.append(_line("Sign in", signed.how))
    if signed.note:
        lines.append(_line("", signed.note))
    return lines


def _refused(refused: dict) -> str:
    if not refused:
        return "no refusal by Claude is on record"
    since = min(filter(None, refused.values()), default=None)
    return f"Claude refuses it for {_names(refused)}" + (f", since {since[:16].replace('T', ' ')} UTC" if since else "")


def _json(listing) -> dict:
    def answer(test) -> dict | None:
        return test and {"state": test.state, "result": test.result or None, "detail": test.detail or None,
                         "at": test.at.isoformat() if test.at else None, "tested_with": test.tested_with}

    def file(source) -> str | None:
        return str(source.file) if source.file else None

    return {
        "fleet": listing.fleet,
        "keys": [{"key": row.key, "used_for": sorted(row.used_for), "level": row.source.level, "file": file(row.source),
                  "set": row.source.set, "instead": row.instead, "test": answer(row.test),
                  "bots": [{"bot": user.bot, "runs_with": user.runs_with, "stopping": user.stopping,
                            "restart": listing.restart(row, user)} for user in row.users]} for row in listing.rows],
        "sign_ins": [{"service": one.service, "level": one.source.level, "file": file(one.source), "key": one.name or None,
                      "test": answer(one.test), "refused": [{"bot": bot, "since": since} for bot, since in one.refused.items()],
                      "bots": one.bots, "to_sign_in": one.how or None} for one in listing.sign_ins],
        "unread": [{"bot": bot, "tool": tool, "problem": why} for (bot, tool), why in listing.unread.items()],
        "record_unusable": listing.unrecorded,
    }


def list_keys(args) -> CommandOutput:
    from ..context import resolve_paths
    from ..key_listing import read_listing
    from ..operation_context import is_generated_caller

    with reading("which keys the bots use cannot be told"):
        listing = read_listing(root=resolve_paths(root=args.root).root, fleet=args.fleet, bot=args.bot)
    shown = sys.stdout.isatty() and not is_generated_caller()  # and nothing in `data` has any part of a value
    whose = f"{args.bot}, a bot of {listing.fleet}" if args.bot else listing.fleet
    lines = [f"The keys of {whose}" if listing.rows else f"{args.bot} uses no key." if args.bot else
             f"No bot of {listing.fleet} uses a key."]
    if listing.unrecorded:
        lines.append(f"The last tests cannot be read: {listing.unrecorded}.")
    for row in listing.rows:
        lines += _key(listing, row, shown)
    for (bot, tool), why in listing.unread.items():
        lines += ["", f"The keys that {bot}'s tool {tool} reads are not listed, because it cannot be read: {why}"]
    for signed in listing.sign_ins:
        lines += _sign_in(signed)
    return CommandOutput(_json(listing), lines=tuple(lines))


def check_keys(args) -> CommandOutput:
    from ..connector_changes import quiet_notify
    from ..key_problems import report
    from .host_credentials import run_check

    def record(context, check):
        return report(context, check, notify=quiet_notify)

    return run_check(args, name=args.name, say=lambda result: _tested_now(result, args.name), record=record)


def _tested_now(result, name: str | None) -> list[str]:
    from ..connector_changes import unreached
    from ..key_checks import TOOL_FILE
    from ..key_problems import OPENED, RECOVERED, _fix

    done, fleet = result.report, result.fleet
    lines = [f"The keys of {fleet}, tested now"] if name is None else []
    if not done.groups:
        lines = [f"{name}: not checked, because nothing tests this value." if name else
                 f"No bot of {fleet} uses a key that can be tested."]
    for group in done.groups:
        lines += ["", group.label] if lines else [group.label]
        if group.level not in ("", "computer", TOOL_FILE):
            lines.append(_line("From", _place(group.level, _names(group.bots))))
        lines.append(_line("Test", group.detail if group.level == TOOL_FILE else _said(group) if group.state != "unchecked"
                           else f"not checked: {_unchecked(group.detail.removeprefix('Not checked: '))}"))
        if group.state == "failing":
            lines.append(_line("To fix", _fix(group, fleet)))
        lines.append(_line("Used by", _names(group.bots)))
    after = []
    for notice in done.notices:
        after.append({
            OPENED: "This is a new problem: {}. Its bots and the manager get a message.",
            RECOVERED: "The problem with {} has ended. Its bots and the manager get a message.",
        }.get(notice.event, "The manager gets a reminder about {}.").format(notice.group.named))
    if done.unrecorded:
        after.append(f"The answers were not recorded: {done.unrecorded}.")
    if done.record_unusable:
        after.append(f"The record of earlier answers could not be used: {done.record_unusable}. So no problem was opened or ended.")
    if missed := unreached(done.sent, "the manager"):
        after.append(f"A message about a key did not reach {', '.join(dict.fromkeys(missed))}.")
    return [*lines, *([""] if after else []), *after]
