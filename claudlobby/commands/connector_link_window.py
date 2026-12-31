"""`connector link github`: make a GitHub App for a team, in a browser on this computer's own screen (#3403).

The page is that of the app's window (`github_window`): it goes to GitHub, comes back with a code for one use, and its process
fetches the App's key. How it is served, and how this command waits for it, is what `connector keys set --window` does
(`connector_keys_window`). GitHub can have made an App that nothing here can use. So what is said at the end says so whenever
it can be.
"""

from __future__ import annotations

from pathlib import Path

from ..command_result import CommandFailure, CommandOutput
from .connector_keys import _names, _s
from .connector_keys_window import _UNDER_WAY, WindowHere, on_this_screen

_GUIDE = "documentation/runbooks/github-app-setup.md"
#: While one of these lasts, an App can be there that is not saved.
_FETCHES = _UNDER_WAY - {"started"}
#: For a process that has told nothing. The first one is asked at once, so its page came back from GitHub, and took no step.
_CAME_BACK = {"state": "started", "step": "made"}


def link_in_a_window(args) -> CommandOutput:
    return on_this_screen(args, AppWindowHere, again="run the command again to see how the App stands", without=(
        f"make the App by {_GUIDE}, then run this again with --existing"))


class AppWindowHere(WindowHere):
    link = "github"
    #: Also for a team that has an App, so that a link that broke off goes on and one that didn't can be looked at.
    opens = frozenset({"ready", "waits"})

    def __init__(self, *, root: Path, fleet: str | None, bot: None = None):
        from ..github_link import begin_link

        self.fleet, self.root = begin_link(root=root, fleet=fleet).context.fleet.name, root
        self.begin()

    @property
    def is_done(self) -> bool:
        """Whether an App is saved here, or can have been made at GitHub: from ``go`` on, which sends the person there."""
        from ..plane.key_process import SAVES

        state = self.last
        return bool(state.get("is_saved") or state.get("may_be_saved") or state.get("step") in SAVES
                    or state.get("state") in {*_FETCHES, "go", "unsaved", "not_made", "of_another"})

    @property
    def last(self) -> dict:
        """The state, or the one before it when it only says that nothing came of a step."""
        state = self.state
        return state.get("before", state) or _CAME_BACK

    @property
    def command(self) -> str:
        return f"claudlobby --fleet {self.fleet} connector link github"

    def end(self) -> CommandOutput:
        return _end(self)


def _end(window: AppWindowHere) -> CommandOutput:
    state, existing = window.last, f"{window.command} --existing"
    at_github = (f"look at GitHub for an App that was made for {window.fleet} just now. Without its key it is of no use here: "
                 f"delete it there, or have GitHub make a key for it and run `{existing}`")
    if state["state"] == "unsaved":
        raise CommandFailure("unavailable", f"the key of the new App could not be saved: {state['why']}; it went with the window, "
                             "and GitHub gives it to nobody again", hint=(
                                 f"have GitHub make another key on the App's page, then run `{existing}`"))
    if state["state"] == "not_made":
        raise CommandFailure("unavailable", f"the key of the new App did not come: {state['why']}; nothing was changed",
                             hint=(f"`{window.command}` shows the App that is saved, which stays as it is. For another one, "
                                   if state.get("is_saved") else "") + at_github)
    if state.get("may_be_saved") or state["state"] in _UNDER_WAY:
        raise CommandFailure("unavailable", "the window stopped before its end, so an App may be saved here or not", hint=(
            f"`{window.command}` shows the one that is saved. If that is none, or an earlier one, {at_github}"))
    if state["state"] == "failed" and state["is_saved"]:
        raise CommandFailure("unavailable", f"the App is saved, but then something went wrong: {state['why']}",
                             hint=f"how it stands: `{window.command}`")
    app = state.get("app")
    linked = state if state["state"] == "linked" else {}
    data = {"fleet": window.fleet, "is_saved": bool(state.get("is_saved")), "app": app and {
        "id": int(app["number"]), "name": app["name"], "owner": app["owner"], "account": linked.get("account"),
        "repositories": linked.get("repositories", []), "lacks": linked.get("lacks", [])}}
    if linked:
        return CommandOutput(data, lines=(*_linked(window, linked), "", *linked["next"]))
    left = [f"The page did not come back from GitHub. If you made an App there, {at_github}."] if state["state"] == "go" else []
    if not state.get("is_saved"):
        return CommandOutput(data, lines=(*left, "Nothing was changed."))
    name = f"the App {app['name']}" if app else "a GitHub App"
    return CommandOutput(data, lines=(*left, f"{window.fleet} has {name}, and its key is on this computer.", *(
        [f"It reaches nothing yet. Choose its repositories at {app['install_page']}, then run `{window.command}` again."] if app
        else [f"How it stands: `{window.command}`"])))


def _linked(window: AppWindowHere, state: dict) -> list[str]:
    name, repositories, missing = state["app"]["name"], state["repositories"], state["not_reached"]
    lines = [f"{window.fleet} has its own name on GitHub: {name}. It reaches {len(repositories)} "
             f"{_s(repositories, 'repository', 'repositories')} of {state['account']}."]
    if missing:
        lines.append(f"{_names(missing)}, which {window.fleet} works on, {_s(missing, 'is', 'are')} not among them. Add "
                     f"{_s(missing, 'it', 'them')} to the App at GitHub if its bots are to push there.")
    lines += [f"It lacks {what}." for what in state["lacks"]]
    lines += [f"{bot} was not restarted: {problem}" for bot, problem in state["restarted"].items() if problem]
    if late := [*state["restarts"]["now"], *state["restarts"]["left_alone"]]:
        lines.append(f"{_names(late)} {_s(late, 'gets', 'get')} it at the next restart.")
    return [*lines, *state["gaps"]]
