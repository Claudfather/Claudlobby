"""What the key window does when a person links GitHub to this computer itself (#3403, ``github_computer``), as the steps of a
page: those of ``GithubWindow``, with nothing of a team.

    window = ComputerWindow(root)
    window.open()                         what the page says before GitHub, or the first link that waits for the person
    window.open(again=True)               the first of these in any case, for another account or a link that is to be replaced
    window.go("acme")                     the page at GitHub for a new App of acme, and what its form is sent
    window.made("a1b2...", "acme")        the person confirmed there: fetch the App's key and save it, for acme and nobody else
    window.keep()                         save it again, when that failed
    window.look()                         ask GitHub how the link stands. Once it reaches a project and may do there what this
                                          computer needs, that is the end

The first and the last page say how a link stands with the fields of `host github list` (``github_computer.told``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from . import github_computer
from .command_result import CommandFailure
from .github_app import App, New, NotKnown, NotTold, look_up
from .github_computer import Link
from .github_window import AppWindow


class ComputerWindow(AppWindow):
    """One window for this computer's links. ``say`` and ``leave`` are as for ``KeyWindow``."""

    says_more = "host github list"

    def __init__(self, root: Path, *, say: Callable[[dict], None] = lambda state: None,
                 leave: Callable[[], bool] = lambda: False):
        #: The account whose link the page shows, by its number at GitHub, and the App that this one took the place of.
        self._of: str | None = None
        self._replaced: dict | None = None
        #: What GitHub said in this window of the App of a link, as ``_its`` has it, or None when it knows it no more.
        self._apps: dict[Link, dict | None] = {}
        #: The link that was saved here last. GitHub can need a moment until it knows such an App.
        self._made: Link | None = None
        super().__init__(root, None, say, leave)

    @property
    def is_saved(self) -> bool:
        """Whether this window saved a link. One that was there before, which it only shows, is nothing that it did."""
        return self._made is not None and self._new is None

    def open(self, again: bool = False) -> dict:
        def step() -> dict:
            if self._new:
                return self._save()
            links = [] if again else [one for one, link in github_computer.saved(self.root).items() if link]
            for self._of in links:
                if (state := self._stand())["state"] != "linked":
                    return state
            self._of = None
            self._refuse_without_openssl()
            return self._ready()
        return self._step(step, "closed")

    # --- how they go -----------------------------------------------------------------

    def _step(self, step: Callable[[], dict], failed: str = "refused") -> dict:
        state = super()._step(step, failed)
        self.is_done = state["state"] == "linked"
        return state

    def _ask_with(self):
        self._refuse_while_one_waits()
        return github_computer.session()

    def _ready(self) -> dict:
        links = [(link.account, self._apps.get(link, {})) for link in github_computer.saved(self.root).values() if link]
        return {"state": "ready", "linked": [{"account": account, "app": its.get("name")} for account, its in links
                                             if its is not None]}

    def _what_for(self) -> dict[str, Any]:
        return {"name": "claudlobby", "needs": github_computer.NEEDS,
                "what_for": "Links a computer that runs Claudlobby to GitHub."}

    def _not_made(self, words: dict) -> dict:
        """With the Apps that are linked here, so that the person deletes none of these at GitHub."""
        try:
            links = github_computer.saved(self.root).values()
        except OSError:
            links = ()
        apps = {link.number: its for link in links if link and (its := self._app_of(link))}  # one can be on several accounts
        return super()._not_made(words) | {"stays": [*apps.values()]}

    def _take_in(self, new: New) -> dict:
        app = new.app
        if app is None or app.owner_id is None:
            return self._not_made({"why": "GitHub didn't say whose App that is", "hint": None})
        if app.owner.lower() != self._chosen.lower():  # and a link that its owner has here is not touched
            return {"state": "of_another", "account": self._chosen} | _about(app)
        return super()._take_in(new)

    def _save(self) -> dict:
        self._tell("saving")
        app = self._new.app
        link = Link(app.owner_id, app.owner, app.number, self._new.key)
        try:
            links = github_computer.saved(self.root)
            github_computer.save(self.root, link)
        except Exception as exc:  # noqa: BLE001 - the page has to hear it, and can ask for it again
            words = self._in_words(exc) | ({} if isinstance(exc, CommandFailure) else {"hint": None})
            return {"state": "unsaved"} | words | _about(app)
        self._of, self._new, self._made, self._replaced = app.owner_id, None, link, None  # it is saved, whatever comes of the rest
        if app.owner_id in links:
            before = links.pop(app.owner_id)
            if not before or before.number not in [one.number for one in links.values() if one]:  # else another link needs it
                self._replaced = self._app_of(before)
        return self._stand()

    def _app_of(self, link: Link | None) -> dict | None:
        """The App of a link, for the person to know it by at GitHub: its number alone when GitHub doesn't say more, not even
        that when the link can't be read, and None once GitHub knows it no more."""
        its = {"number": link and link.number, "name": None, "page": None}
        if link and link not in self._apps:
            try:
                self._apps[link] = _its(look_up(github_computer.session(), link.number, link.key))
            except NotKnown:
                if link == self._made:  # perhaps not yet, which ``_stand`` says
                    return its
                self._apps[link] = None
            except Exception:  # noqa: BLE001 - what it is called is all that is missing then
                return its
        return self._apps[link] if link else its

    def _stand(self) -> dict:
        """How the link stands at GitHub, from the file as it is now."""
        link, session = github_computer.saved(self.root).get(self._of), github_computer.session()
        if link is None:
            self._of = None
            raise CommandFailure("conflict", "the link is gone from this computer, or can't be read any more",
                                 hint=self._claudlobby("host github link"))
        app, state = None, "waits"
        try:
            app = look_up(session, link.number, link.key)
            self._apps[link] = _its(app)
            its = github_computer.stand(session, app, link)
            if its.state == "linked" and (its.projects or its.all_projects) and not its.lacks:
                state = "linked"
        except NotTold as exc:
            if isinstance(exc, NotKnown) and link == self._made and link not in self._apps:
                exc = NotTold("it doesn't know the new App yet")
            elif isinstance(exc, NotKnown):
                state = "gone"
                self._apps[link] = None
            its = github_computer.not_told(link, exc)
        return {"state": state, "account": its.account, "why": its.why, "hint": its.hint, "can_begin_again": True,
                "replaced": self._replaced} | (_about(app) if app else {"app": None}) | github_computer.told([its])


def _about(app: App) -> dict:
    return {"app": {"name": app.name, "owner": app.owner, "page": app.page, "install_page": app.install_page}}


def _its(app: App) -> dict:
    return {"number": app.number, "name": app.name, "page": app.page}
