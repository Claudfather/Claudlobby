"""`connector link github --existing`: give a team the GitHub App that somebody made for it (#3403). Without ``--existing`` a
window makes one (``connector_link_window``).

It asks for the App's number and its key file. GitHub says the rest (``github_app``), one yes saves it (``github_link``), and
the terminal, the save and the restarts are those of `connector keys set`. Enter keeps what is saved already, so the same
command goes on with a link that broke off, takes a new key, and says how the App stands now.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import replace
import json
from pathlib import Path
import shlex

import yaml

from ..command_result import CommandFailure, CommandOutput
from ..config import _connectors_of, _merge_connectors
from .connector_keys import _also, _data, _names, _s, at_a_terminal
from .connector_keys_set import _read, save_on_a_yes

_SHOWN = 10


def link(args) -> CommandOutput:
    from ..github_link import begin_link

    if not args.existing:
        from .connector_link_window import link_in_a_window

        return link_in_a_window(args)
    return at_a_terminal(args, begin_link, _link, again="run the command again to see how the App stands")


def _link(terminal, changes) -> CommandOutput:
    from ..github_app import NotTold, look_up, reach
    from ..github_link import saved, users

    number, installation, key = changes.keys
    fleet, session, before = changes.context.fleet, number.provider, saved(changes)
    terminal.say(f"The GitHub App of {fleet.name}")
    app_id = _number(terminal, before.number)
    file, content = _key(terminal, before.key) if app_id else (None, b"")
    if not content:
        return CommandOutput(_data(changes, "saved") | {"app": None}, lines=("Nothing was typed, so nothing was changed.",))
    text = content.decode(errors="replace")
    terminal.say("  Asking GitHub...")
    try:
        app = look_up(session, app_id, text)
        _refuse_a_second_one(app, users(changes))
        there = _installation(terminal, app, before.installation)
        reached = reach(session, app, there, text) if there else None
    except NotTold as exc:
        raise CommandFailure("conflict", f"{exc}; nothing was changed", hint=exc.hint) from exc
    number.take(app_id)
    if file is None:
        key.take(before.key)
    else:
        key.take_copy(file, content)
    if there:
        installation.take(there.number)
    else:
        changes.drop(installation, f"the App is {_nowhere(app)}")
    changes.test()
    terminal.say(*_app(fleet, app, there, reached), *dict.fromkeys(line for one in changes.keys for line in _also(one)))
    more = {"app": {
        "id": int(app.number), "name": app.name, "owner": app.owner, "account": there and there.account,
        "bot_user_id": reached and reached.user, "repositories": [*reached.repositories] if reached else [],
        "lacks": there.lacks if there else []}}
    done = save_on_a_yes(terminal, changes, lambda *given: _data(changes, "saved", *given) | more,
                         _saves(changes, app) if all(one.ahead for one in changes.keys) else None)
    if not (changes.is_done or changes.kept):
        return done
    left = () if file is None else ("The file that you gave still has the key in it.",)
    return replace(done, lines=(*done.lines, *left, "", *next_steps(changes, app, reached, users(changes))))


def _number(terminal, saved: str | None) -> str | None:
    saved = saved if saved and _is_a_number(saved) else None
    prompt = f"  App ID{f' (Enter for {saved}, which is saved here)' if saved else ''}: "
    terminal.say("  The App ID is the number at the top of the App's page at GitHub, not the Client ID below it.")
    while typed := terminal.ask(prompt, ends=True):
        if _is_a_number(typed):
            return str(int(typed))
        terminal.say("  That is no App ID: one has only digits.")
    return saved


def _is_a_number(text: str) -> bool:
    return text.isascii() and text.isdecimal()


def _key(terminal, saved: str | None) -> tuple[Path | None, bytes]:
    """The key file that a person names, and what is in it. No file stands for the one that is ``saved``."""
    terminal.say("  Its key is the .pem file that GitHub downloads when you press \"Generate a private key\" on that page.")
    prompt = f"  Path of that file{' (Enter for the one that is saved here)' if saved else ''}: "
    while typed := terminal.ask(prompt, ends=True):
        terminal.silence()  # the rest of a key that was pasted here goes nowhere
        if typed.startswith("-----"):
            terminal.say("  That is what is in the file. Type where the file is.")
            continue
        try:
            file, content = _read(_as_dropped(typed))
        except CommandFailure as exc:
            terminal.say(f"  {str(exc).partition(';')[0].capitalize()}.")
            continue
        if content.strip():
            return file, content
        terminal.say("  The file has nothing in it.")
    return None, _read(saved)[1] if saved else b""


def _as_dropped(typed: str) -> str:
    """The path as it is, when a terminal wrote a dropped file's with quotes or backslashes."""
    with suppress(ValueError):
        if len(words := shlex.split(typed)) == 1:
            return words[0]
    return typed


def _refuse_a_second_one(app, used: dict) -> None:
    """Bots that commit as one App and sign in as another would write under the wrong name."""
    others: dict[str, list[str]] = {}
    for bot, its in used.items():
        if its.name and its.name != app.name and its.number != app.number:  # with the number, it got another name at GitHub
            others.setdefault(its.name, []).append(bot)
    if others:
        said = "; ".join(f"{_names(bots)} {_s(bots, 'uses', 'use')} the App {name}" for name, bots in others.items())
        raise CommandFailure("conflict", f"this is the App {app.name}, and by fleet.yaml {said}; nothing was changed", hint=(
            "a team has one App. To change to this one, first take the other out of fleet.yaml, `github_app:` and each login "
            "that is `app`, and apply that. Then run the command again"))


def _installation(terminal, app, before: str | None):
    """The account to use the App on: the one that was used before, else the only one, else the one that a person picks."""
    can = [one for one in app.installations if not one.suspended]
    if len(can) < 2 or (here := next((one for one in can if one.number == before), None)):
        return can[0] if len(can) == 1 else here if can else None
    terminal.say(f"  {app.name} is on several accounts:", *(f"  {at:>3}  {one.account}" for at, one in enumerate(can, 1)))
    while answer := terminal.ask("  Type the number of the one that this team works on, or press Enter to stop: ", ends=True):
        if _is_a_number(answer) and 0 < int(answer) <= len(can):
            return can[int(answer) - 1]
        terminal.say(f"  That is no number from 1 to {len(can)}.")
    raise CommandFailure("conflict", "no account was chosen; nothing was changed")


def _nowhere(app) -> str:
    return f"suspended on {_names(one.account for one in app.installations)}" if app.installations else "on no account yet"


def _app(fleet, app, there, reached) -> list[str]:
    from ..github_link import not_reached

    lines = ["", f"  App        {app.name}, number {app.number}, of {app.owner}"]
    if not there:
        return [*lines, f"  Reaches    nothing: it is {_nowhere(app)}"]
    names, more = reached.repositories, len(reached.repositories) - _SHOWN
    lines.append(f"  Reaches    {len(names)} {_s(names, 'repository', 'repositories')} of {there.account}" + (
        f": {', '.join(names[:_SHOWN])}{f' and {more} more' if more > 0 else ''}" if names else ""))
    if missing := not_reached(fleet, names):
        lines.append(f"  Not in it  {_names(missing)}, which {fleet.name} works on. Add {_s(missing, 'it', 'them')} to the App at "
                     "GitHub if its bots are to push there")
    lines += [f"  {'' if at else 'Lacks':<9}  {what}" for at, what in enumerate(there.lacks)]
    if there.lacks:
        lines.append(f"             Add {_s(there.lacks, 'it', 'them')} on the App's page, then approve that for {there.account}")
    return lines


def _saves(changes, app) -> list[str]:
    """What there is to say yes to while no bot uses the App: the three values are one thing then."""
    from ..github_link import INSTALLATION, KEY, NUMBER
    from ..key_listing import in_words

    new = {one.name: one for one in changes.keys if not one.kept}
    if not new:
        return [""]
    words = {NUMBER: "its number", INSTALLATION: "its place there", KEY: "where a copy of its key is"}
    old = [one for one in new.values() if one.replaces]
    lines = [f"  Saves      {_names(words[name] for name in words if name in new)}, in {changes.path}"
             + (f", in place of the {_s(old, 'value', 'values')} there" if old else "")]
    if KEY in new and (folder := new[KEY].copies_to):
        lines.append(f"  Copies     the key to {folder}, for your user only")
    if hides := {tier: None for one in new.values() for tier in one.hides}:
        lines.append(f"  Hides      the App of {_names(map(in_words, hides))}, for this team alone")
    return [*lines, ""]


def next_steps(changes, app, reached, used: dict) -> list[str]:
    """What a person does next, after everything here is saved."""
    from ..reference_hints import APPLY_SETTINGS

    fleet, path = changes.context.fleet, changes.context.paths.fleet_yaml
    if not reached:
        return [f"{app.name} can reach nothing yet. Choose its repositories at {app.install_page}, then run this command again."
                if not app.installations else
                f"{app.name} is suspended. Lift that at GitHub, then run this command again."]
    lack = [bot for bot, its in used.items() if (its.name, its.account) != (app.name, reached.user)]
    if used and not lack:
        return [f"{_names(used)} {_s(used, 'uses', 'use')} {app.name}."]
    what = (f"{_names(lack)} {_s(lack, 'signs', 'sign')} in as {app.name}. For {_s(lack, 'its', 'their')} commits the settings "
            "don't have the name and the number that GitHub has." if used else f"{app.name} is linked. No bot uses it yet.")
    facts = {"slug": app.name, "bot_user_id": str(reached.user)}
    try:
        by_hand = _by_hand(path, facts, lack, all_use_it=len(used) == len(fleet.bots))
    except (OSError, ValueError, TypeError, AttributeError, LookupError, yaml.YAMLError):
        return [what, f"{path} can't be read as it is now. Put it right and run this command again: it then says what to change "
                "there."]
    if not by_hand:
        return [what, f"What that takes is in {path} already. Run `{APPLY_SETTINGS}` to bring it to the bots."]
    return [what, f"Change {path} as follows, then run `{APPLY_SETTINGS}`. The line numbers are those of the file as it is now.",
            *by_hand, "",
            *([] if used else [f"The bots of {fleet.name} then use it, but for one whose own line you leave as it is. To give it "
                               "to some of them alone, put both `connectors:` and `github_app:` under those bots, and neither "
                               "under `defaults:`.",
                               "If `gh` is signed in on this computer too, that stays. The bots' own `gh` and `git` then don't "
                               "use it, but a program that a bot runs in another way can. `gh auth logout` ends it for everyone "
                               "who uses this account."])]


def _by_hand(path: Path, facts: dict[str, str], lack: list[str], *, all_use_it: bool) -> list[str]:
    """What to change in the team's settings file, each part with its place. Nothing when all of it is there.

    Of a name that stands twice in one place the loader takes the last one and says nothing. So what is there already is named
    with its line, to be changed there, and never shown as something to add. The bots that ``lack`` the ``facts`` have the
    App's login. Without one no bot has it, and the team gets both. A bot's own line that names a login counts before the
    team's, and an update writes one for most bots, so those are to be changed too.
    """
    text = path.read_text(encoding="utf-8")
    top, now = yaml.compose(text, Loader=yaml.SafeLoader), yaml.safe_load(text)["fleet"]
    shared, bots = (now.get("defaults") or {}).get("github_app") or {}, now.get("bots") or {}
    # `github_app:` alone gives a bot the App too, by the older settings. So the team gets it when no bot is without the App.
    team = not lack or all_use_it or shared.get("enabled", bool(shared))
    places = dict.fromkeys(("defaults",) if team and not (bots[bot] or {}).get("github_app") else ("bots", bot)
                           for bot in lack if bot in bots) if lack else [("defaults",)]
    own = [] if lack else [bot for bot, its in bots.items() if any(one.login for one in _connectors_of(its or {}, where="a bot"))]
    steps = [line for place in places for line in _in_place(top, now, place, facts, login=not lack and len(own) < len(bots))]
    steps += [line for bot in own for line in _in_place(top, now, ("bots", bot), {}, login=True)]
    if steps and not lack and any(one.name == "github" and one.server for its in (now.get("defaults"), *bots.values())
                                  for one in _connectors_of(its or {}, where="a bot")):
        steps += ["", "The GitHub server that bots have now goes with this: they use `gh` and `git` instead."]
    return steps


def _in_place(top, now: dict, place: tuple[str, ...], facts: dict[str, str], *, login: bool) -> list[str]:
    """What to change of one bot or, in ``defaults:``, of the team."""
    for name in place:
        now = now.get(name) or {}
    here, node = _at(top, "fleet", *place)
    of, outer = f"`{place[-1]}:`", _pad(_at(top, "fleet", *place[:-1])[1], 2 * len(place))
    pad = _pad(node, len(outer) + 2)
    add, change = _login(node, now, of, pad) if login else ([], [])
    has = now.get("github_app") or {}
    facts = facts | ({"enabled": "true"} if has.get("enabled") is False else {})
    lines = [f"{name}: {value}" for name, value in facts.items()]
    key, block = _at(node, "github_app")
    if facts and key is None:  # what it has of one from elsewhere, by `<<:`, would go with a new one
        lines += [f"{name}: {json.dumps(value)}" for name, value in has.items() if name not in facts]
        add += [f"{pad}github_app:", *(f"{pad}  {line}" for line in lines)]
    elif any(str(has.get(name)) != value for name, value in facts.items()):
        inner = _pad(block, len(pad) + 2)
        change += ["", f"In `github_app:` of {of}, line {_line(key)}, make these read:", *(inner + line for line in lines)]
    if not add:
        return change
    if here is None:
        return ["", f"Add this under `fleet:`, line {_line(_at(top, 'fleet')[0])}:", f"{outer}{place[-1]}:", *add, *change]
    return ["", f"Add this under {of}, line {_line(here)}:", *add, *change]


def _login(node, now: dict, of: str, pad: str) -> tuple[list[str], list[str]]:
    """The line that gives a team or a bot the App's login: what to add to ``of``, and what to change there."""
    was = _connectors_of(now, where=of)
    if any(one.login and one.login.kind == "app" for one in was):
        return [], []
    of_github = [one for one in was if one.name == "github"]
    owners = ", ".join(f"{owner}: " + (f"{{key: {login.key}}}" if login.key else login.kind)  # who has another login keeps it
                       for one in of_github for owner, login in one.owners.items())
    line = "github: {login: app" + (f", owners: {{{owners}}}" if owners else "") + (
        "}" if all(one.guide for one in of_github) else ", guide: false}")
    key, names = _at(node, "connectors")
    if key is None:  # it has none, or has it from elsewhere by `<<:`, or has the two older lists, which can't stand beside it
        moved = [_entry(one) for one in _merge_connectors(was) if one.name != "github"]
        old = [one for name in ("mcp", "integrations") if now.get(name) and (one := _at(node, name)[0])]
        but = ", but for `github`" if of_github else ""
        return [f"{pad}connectors:", *(f"{pad}  - {one}" for one in (line, *moved))], [part for one in old for part in (
            "", f"Remove `{one.value}:` of {of}, line {_line(one)}. What it lists is in the new list{but}.")]
    items = names.value if isinstance(names, yaml.SequenceNode) else []
    there = [one for one in items if one.value == "github" or _at(one, "github")[0]]
    where, brackets = f"the list `connectors:` of {of}, line {_line(key)}", getattr(names, "flow_style", False)
    line = f"{pad}  {line}" if brackets else f"{' ' * names.start_mark.column if items else pad + '  '}- {line}"
    if there:
        return [], ["", f"Put this in place of `github` in {where}:", line]
    if brackets:
        where += f", between its brackets{' after a comma' if items else ''}"
    return [], ["", f"Add this to {where}:", line]


def _entry(one) -> str:
    """An entry of the older lists as the list ``connectors:`` has it."""
    if not one.server:
        return f"{one.name}: {{server: false}}"
    return one.name if one.instances == ["default"] else f"{one.name}: {{instances: [{', '.join(one.instances)}]}}"


def _at(node, *names: str):
    """The name and the value at ``names`` in a settings file, as yaml has them, or None twice."""
    key = None
    for name in names:
        if not isinstance(node, yaml.MappingNode):
            return None, None
        key, node = {one.value: (one, value) for one, value in node.value if isinstance(one, yaml.ScalarNode)}.get(
            name, (None, None))
    return key, node


def _line(node) -> int:
    return node.start_mark.line + 1


def _pad(node, usual: int) -> str:
    """The spaces before a name in ``node``."""
    in_lines = isinstance(node, yaml.MappingNode) and node.value and not node.flow_style
    return " " * (node.value[-1][0].start_mark.column if in_lines else usual)


def dispatch(args) -> CommandOutput:
    return link(args)
