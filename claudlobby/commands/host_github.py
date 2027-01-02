"""`claudlobby host github`: GitHub for this computer itself, not for a team (#3403, ``github_computer``). `link` opens the app's
window for it on this computer's own screen (``github_computer_window``), `link --existing` takes a GitHub App that a person made
by hand, and `list` says which of their projects it reaches now.

For the operator alone, as the other commands about this computer's GitHub: a bot is refused before anything is read. Neither
needs a team, so a person can link GitHub first and then pick the project that their first team works on.
"""

from __future__ import annotations

from ..command_result import CommandFailure, CommandOutput
from .connector_keys import _names, _s
from .connector_keys_window import _UNDER_WAY, on_this_screen
from .connector_link_window import AppWindowHere

_LINK, _LIST = "claudlobby host github link", "claudlobby host github list"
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
            f"GitHub is not linked to this computer. `{_LINK}` links it in a window on this computer's own screen.",))
    lines = [line for one in data["accounts"] for line in _stands(one)]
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


def _stands(one: dict) -> list[str]:
    """How one account's link stands, by what `--json` says of it, and what the person can do about it."""
    if one["state"] == "not_told":
        whom = one["name"] or f"the account number {one['id']}"
        return [f"What this computer reaches of {whom} is not known now: {one['why']}.",
                *([f"  {one['hint']}."] * bool(one["hint"]))]
    if one["suspended"]:
        return [f"GitHub waits for you: the App is suspended for {one['name']}. Lift that at GitHub."]
    if one["state"] == "waits" or not (one["projects"] or one["all_projects"]):
        return [f"GitHub waits for you to choose projects of {one['name']}: {one['page']}"]
    count = one["projects"]
    what = "all its projects, later ones too" if one["all_projects"] else f"{count} {'project' if count == 1 else 'projects'}"
    lines = [f"GitHub is linked for {one['name']}: {what}. Choose others at {one['page']}"]
    if one["lacks"]:
        lines += [f"  The App may not do all that this computer needs. It lacks {'; '.join(one['lacks'])}.",
                  f"  Add that on the App's page, then approve it for {one['name']}."]
    return lines


def _link(args) -> CommandOutput:
    from .host_github_app import _operator_shell, operators_paths

    if not args.existing:
        _operator_shell()  # so that a bot is refused for what it is, with or without a screen
        return on_this_screen(args, _Window, admit=lambda args: operators_paths(args).root, again=f"`{_LIST}` says how it stands",
                              without=f"with an App that you make at GitHub it goes without a window: `{_LINK} --existing`")
    return _link_an_existing_one(args)


class _Window(AppWindowHere):
    """The window for this computer, as the command has it."""

    link = "computer"
    opens = frozenset({"ready", "waits", "gone"})

    def __init__(self, *, root, fleet: None, bot: None):
        self.root = root
        self.begin()

    def end(self) -> CommandOutput:
        state = self.last
        name, is_saved = state["state"], bool(state.get("is_saved"))
        if name == "unsaved":
            raise CommandFailure("unavailable", f"the key could not be saved: {state['why']}; it went with the window, and GitHub "
                                 "gives it to nobody again", hint=f"the App is of no use without it: delete it at GitHub "
                                 f"({state['app']['page']}), then run `{_LINK}`")
        if name == "not_made":
            its = [one["name"] or f"the App with the ID {one['number']}" for one in state["stays"]]
            raise CommandFailure("unavailable", f"no key came from GitHub: {state['why']}; nothing was linked", hint=_DELETE + (
                f". Don't delete {_names(its)}: this computer uses {_s(its, 'it', 'them')}" if its else ""))
        if name == "of_another":
            raise CommandFailure("conflict", f"GitHub made the App for {state['app']['owner']}, not for {state['account']}; "
                                 "nothing was linked", hint=f"sign in to GitHub as {state['account']}, then run `{_LINK}` "
                                 f"again. You can delete that App: {state['app']['page']}")
        if state.get("may_be_saved") or name in _UNDER_WAY:
            raise CommandFailure("unavailable", "the window stopped before its end, so the link may be saved or not",
                                 hint=f"`{_LIST}` shows what is linked, with the App's name in each address. If the App that "
                                 "was made just now is not among them, it is of no use without its key: delete that one at GitHub, "
                                 f"then run `{_LINK}`")
        if name == "failed" and is_saved:
            raise CommandFailure("unavailable", f"the link is saved, but then something went wrong: {state['why']}",
                                 hint=f"how it stands: `{_LIST}`")
        data = {"is_saved": is_saved, "accounts": state.get("accounts", []), "projects": state.get("projects", []),
                "total": state.get("total", 0)}
        if data["accounts"]:
            instead = state.get("replaced")
            return CommandOutput(data, lines=(*_stands(data["accounts"][0]), *([_still_there(instead)] if instead else [])))
        left = [f"The page did not come back from GitHub. If you made an App there, {_DELETE}."] if name == "go" else []
        now = f"The key is saved. How it stands: `{_LIST}`" if is_saved else "Nothing was changed."
        return CommandOutput(data, lines=(*left, now))


_DELETE = ("look at GitHub for an App that was made just now, which is of no use without its key: delete it there, then run "
           f"`{_LINK}`")


def _still_there(app: dict) -> str:
    can = "If nothing else uses it, you can delete it there."
    if not app["number"]:
        return f"An App from before may still be at GitHub. {can} Its name can't be read here any more."
    which = f"{app['name']}, {app['page']}" if app["name"] else f"its App ID is {app['number']}"
    return f"The App from before may still be at GitHub ({which}). {can}"


def _link_an_existing_one(args) -> CommandOutput:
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
        return CommandOutput({"saved": False} | data, lines=("That is saved already.", *_stands(data["accounts"][0])))
    instead = "" if account_id not in links else ", in place of what can't be read there" if before is None else (
        ", in place of its older key" if before.number == number else f", in place of the App {before.number}")
    terminal.say(f"  Saves      its number and its key, in {github_computer.place(root, account_id)}{instead}", "")
    if terminal.ask("Save it? Type yes, or press Enter to change nothing: ").lower() not in ("yes", "y"):
        return CommandOutput({"saved": False} | data, lines=("Nothing was changed.",))
    github_computer.save(root, link)
    return CommandOutput({"saved": True} | data, lines=(
        "Saved. The file that you gave still has the key in it.", *_stands(data["accounts"][0]),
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
