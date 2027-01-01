"""`claudlobby host github`: GitHub for this computer itself, not for a team (#3403, ``github_computer``). `link --existing` takes
a GitHub App that a person made for it, and `list` says which of their projects it reaches now.

For the operator alone, as the other commands about this computer's GitHub: a bot is refused before anything is read. Neither
needs a team, so a person can link GitHub first and then pick the project that their first team works on.
"""

from __future__ import annotations

from ..command_result import CommandFailure, CommandOutput
from .connector_keys import _names, _s

_LIST = "claudlobby host github list"
_SHOWN = 10


def _list(args) -> CommandOutput:
    from .. import github_computer
    from .host_github_app import operators_paths

    saved = github_computer.saved(operators_paths(args).root)
    session = github_computer.session()
    stands = [github_computer.look(session, account_id, link) for account_id, link in saved.items()]
    data = github_computer.told(stands, args.word)
    if not stands:
        return CommandOutput(data, lines=(
            "GitHub is not linked to this computer. `claudlobby host github link --existing` links it with an App that you made.",))
    lines = [line for one in stands for line in _stands(one)]
    shown, total = data["projects"], data["total"]
    if shown:
        wide = max(len(one["name"]) for one in shown)
        lines += ["", *(f"  {one['name']:<{wide}}  {'private' if one['private'] else 'public'}{', archived' * one['archived']}"
                        for one in shown)]
    elif args.word and any(one.projects for one in stands):
        lines += ["", "None of these projects has that in its name."]
    if total > len(shown):
        lines += ["", f"{total - len(shown)} more. `{_LIST} WORD` shows only those that have WORD in their name."]
    return CommandOutput(data, lines=tuple(lines))


def _stands(one) -> list[str]:
    """How one account's link stands, and what the person can do about it."""
    if one.state == "not_told":
        whom = one.account or f"the account number {one.account_id}"
        return [f"What this computer reaches of {whom} is not known now: {one.why}.", *([f"  {one.hint}."] * bool(one.hint))]
    if one.suspended:
        return [f"GitHub waits for you: the App is suspended for {one.account}. Lift that at GitHub."]
    if one.state == "waits":
        return [f"GitHub waits for you to choose projects of {one.account}: {one.page}"]
    count = len(one.projects)
    what = "all its projects, later ones too" if one.all_projects else f"{count} {'project' if count == 1 else 'projects'}"
    lines = [f"GitHub is linked for {one.account}: {what}. Choose others at {one.page}"]
    if one.lacks:
        lines += [f"  The App may not do all that this computer needs. It lacks {'; '.join(one.lacks)}.",
                  f"  Add that on the App's page, then approve it for {one.account}."]
    return lines


def _link(args) -> CommandOutput:
    from .connector_keys import NoTerminal, open_terminal
    from .host_github_app import operators_paths

    try:
        with open_terminal() as terminal:
            terminal.say("Checking this computer's services first. This can take some seconds.")
            return _ask(terminal, operators_paths(args).root)
    except KeyboardInterrupt:
        raise CommandFailure("conflict", f"interrupted; `{_LIST}` says how it stands") from None
    except NoTerminal:
        operators_paths(args)  # a bot is refused for what it is, with or without a terminal
        raise


def _ask(terminal, root) -> CommandOutput:
    from .. import github_computer
    from ..github_app import NotTold, look_up
    from .connector_link import _key, _number, which

    terminal.say("GitHub for this computer, not for a team")
    number = _number(terminal, None)
    _file, content = _key(terminal, None) if number else (None, b"")
    if not content:
        return CommandOutput({"saved": False} | github_computer.told([]), lines=("Nothing was typed, so nothing was changed.",))
    key, session = content.decode(errors="replace"), github_computer.session()
    terminal.say("  Asking GitHub...")
    try:
        app = look_up(session, number, key)
        there = app.installations[0] if len(app.installations) == 1 else (
            which(terminal, app, [*app.installations], "has your projects") if app.installations else None)
        account_id, account = (there.account_id, there.account) if there else (app.owner_id, app.owner)
        if account_id is None:
            raise CommandFailure("conflict", f"{app.name} is on no account yet; nothing was changed",
                                 hint=f"choose its projects at {app.install_page}, then run the command again")
        link = github_computer.Link(account_id, account, number, key)
        stand = github_computer.stand(session, app, link)
    except NotTold as exc:
        raise CommandFailure("conflict", f"{exc}; nothing was changed", hint=exc.hint) from exc
    terminal.say("", f"  App        {app.name}, number {app.number}, of {app.owner}", f"  Reaches    {_reaches(stand)}")
    terminal.say(*(f"  Lacks      {what}" for what in stand.lacks))
    links = github_computer.saved(root)
    before = links.get(account_id)
    data = github_computer.told([stand])
    if before and (before.number, before.key) == (number, key):
        return CommandOutput({"saved": False} | data, lines=("That is saved already.", *_stands(stand)))
    instead = "" if account_id not in links else ", in place of what can't be read there" if before is None else (
        ", in place of its older key" if before.number == number else f", in place of the App {before.number}")
    terminal.say(f"  Saves      its number and its key, in {github_computer.place(root, account_id)}{instead}", "")
    if terminal.ask("Save it? Type yes, or press Enter to change nothing: ").lower() not in ("yes", "y"):
        return CommandOutput({"saved": False} | data, lines=("Nothing was changed.",))
    github_computer.save(root, link)
    return CommandOutput({"saved": True} | data, lines=(
        "Saved. The file that you gave still has the key in it.", *_stands(stand),
        *([f"`{_LIST}` shows them."] if stand.projects else [])))


def _reaches(stand) -> str:
    if stand.state == "waits":
        return f"nothing yet: it is suspended for {stand.account}" if stand.suspended else "nothing yet: no projects are chosen"
    names, more = [one.name for one in stand.projects], len(stand.projects) - _SHOWN
    first = f"{', '.join(names[:_SHOWN])} and {more} more" if more > 0 else _names(names) if names else "none so far"
    if stand.all_projects:
        return f"all projects of {stand.account}, later ones too: {first}"
    return f"{len(names)} {_s(names, 'project', 'projects')} of {stand.account}{f': {first}' * bool(names)}"


def dispatch(args) -> CommandOutput:
    if args.public_command == "host.github.link":
        return _link(args)
    if args.public_command == "host.github.list":
        return _list(args)
    raise CommandFailure("invalid_argument", "unsupported GitHub command")
