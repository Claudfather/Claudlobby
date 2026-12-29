"""What the key window does when a person gives a team a GitHub App of its own (#3403), as the steps of a page.

    window = GithubWindow(root, "crew")
    window.open()                         what the page says before GitHub, or that the team has an App already
    window.go("acme")                     the page at GitHub for a new App of acme, and what its form is sent
    window.made("a1b2...", "acme")        the person confirmed there: fetch the App's number and key, and save both
    window.keep()                         save them again, when that failed
    window.look()                         ask GitHub which repositories were chosen. Once there are some, save where the App is

GitHub gives a new App's key once, so it is saved before anything else is asked. From then on the key file and GitHub itself
say how far a link is, so one that broke off goes on with ``open`` and ``look``, whoever closed what. ``github_app`` asks
GitHub, and saving is what ``connector link github --existing`` does too (``github_link``). No state has a key, the code from
GitHub, or either of the two secrets that come with the key.
"""

from __future__ import annotations

from pathlib import Path
import shutil
from typing import Callable

from .command_result import CommandFailure
from .connector_changes import KeyChanges, read_file
from .github_app import NEEDS, App, Installation, NotTold, Reach, look_up, reach, take, to_make, whose
from .github_link import begin_link, not_reached, of_others, owners, saved, users
from .key_checks import _SEARCH_PATH
from .key_listing import in_words
from .key_window import Window, _to_restart
from .tool_resolve import installed_program

_COMMAND = "connector link github --existing"


class GithubWindow(Window):
    """One window for the GitHub App of the team ``fleet``. ``say`` and ``leave`` are as for ``KeyWindow``."""

    says_more = _COMMAND

    def __init__(self, root: Path, fleet: str, *, say: Callable[[dict], None] = lambda state: None,
                 leave: Callable[[], bool] = lambda: False):
        #: The number and the key of an App: of a new one that is not saved yet, and of the one that is.
        self._new: tuple[str, str] | None = None
        self._app: tuple[str, str] | None = None
        #: The files as they were last read, and whether the team can take a new App by them.
        self._changes: KeyChanges | None = None
        self._can_be_new = False
        #: What GitHub last said of the one that is saved.
        self._known: App | None = None
        #: The account that the person wanted the App for.
        self._chosen = ""
        #: What was not recorded or told after a save, each as one sentence.
        self._gaps: list[str] = []
        super().__init__(root, fleet, say, leave)

    @property
    def is_saved(self) -> bool:
        """Whether the App that this is about is saved: with a new one that is not, no earlier one counts."""
        return self._app is not None and self._new is None

    # --- the steps ------------------------------------------------------------------

    def open(self, again: bool = False) -> dict:
        """What the page says and asks for before GitHub. A team that has an App gets no second one: ``look`` says how that one
        stands. The person can begin ``again`` while it is on no account, as when it was made for the wrong one. A key that
        waits to be saved comes before all of that."""
        def step() -> dict:
            if self._new:
                return self._save()
            changes = self._begin()
            if self._app and not (again and self._can_be_new):
                return {"state": "waits", "app": None}
            if shutil.which("openssl", path=_SEARCH_PATH) is None:
                raise CommandFailure("unavailable", "openssl is not on this computer, and nothing signs in as a GitHub App without "
                                                    "it", hint="Install it, then open this again")
            return self._ready(changes)
        return self._step(step, "closed")

    def go(self, account: str, workflows: bool = False, kind: str | None = None) -> dict:
        """Where a new App of ``account`` is made, and what the form there is sent. Its ``kind``, a "person" or an
        "organization", decides the page, and the person is asked for it when GitHub doesn't say it. With ``workflows`` bots
        can change the files that GitHub Actions runs."""
        def step() -> dict:
            changes = self._begin()
            self._refuse_a_second_one()
            try:
                name, its_kind = whose(changes.keys[0].provider, account)
            except NotTold as exc:
                return self._ready(changes) | self._in_words(exc)
            if (its_kind or kind) not in ("person", "organization"):
                return {"state": "which", "account": name}
            address, form = to_make(self.fleet, name, of_an_organization=(its_kind or kind) == "organization",
                                    workflows=workflows)
            has = self._known if self._app and self._known and self._known.number == self._app[0] else None
            return {"state": "go", "account": name, "address": address, "form": form} | (self._about(has) if has else {})
        return self._step(step, "closed")

    def made(self, code: str, account: str) -> dict:
        """Take the App that the person just confirmed at GitHub, which sent them back with ``code``. It was to be one of
        ``account``, and it takes the place of an App that is on no account yet. Whatever keeps its key from coming, there may
        be such an App at GitHub now, of no use here."""
        def step() -> dict:
            self._chosen = account
            try:
                changes = self._begin()
                self._refuse_a_second_one()
                self._tell("fetching")
                self._new = take(changes.keys[0].provider, code)
            except Exception as exc:  # noqa: BLE001 - the page has to hear it, with what to do at GitHub
                return {"state": "not_made", "account": account, "command": self._command} | self._in_words(exc)
            return self._save()
        return self._step(step, "closed")

    def keep(self) -> dict:
        """Try once more to save the App's key, which GitHub gives nobody again."""
        return self._step(self._save, "closed") if self._new else self.state

    def look(self) -> dict:
        """Ask GitHub how the App stands. Once it is on an account, save which, and restart the bots that use the App."""
        return self._step(self._stand, "closed") if self.state.get("state") == "waits" else self.state

    # --- how they go -----------------------------------------------------------------

    def _step(self, step: Callable[[], dict], failed: str = "refused") -> dict:
        self.state = super()._step(step, failed) | {"team": self.fleet}  # for a page that has only this one
        return self.state

    @property
    def _command(self) -> str:
        return f"claudlobby --fleet {self.fleet} {_COMMAND}"

    def _begin(self) -> KeyChanges:
        """What linking an App would touch, worked out from the files as they are now, and which App is saved in them."""
        changes = begin_link(root=self.root, fleet=self.fleet)
        self._refuse_a_file_of_all_teams(changes._reading, self._command)
        has, used, app = saved(changes), users(changes), None
        if has.number and has.key and has.number.isascii() and has.number.isdecimal():
            app = has.number, read_file(Path(has.key)).decode(errors="replace")
        elif any(one.replaces for one in changes.keys):
            raise CommandFailure("conflict", f"only a part of a GitHub App is saved for {self.fleet}, or in a form that can't be "
                                             "read here", hint=self._command)
        elif others := [bot for bot, its in used.items() if its.name or its.number]:
            raise CommandFailure("conflict", f"by the settings a GitHub App is in use already ({', '.join(others)}), and its key "
                                             f"is not saved for {self.fleet} itself", hint=self._command)
        self._can_be_new = not changes.keys[1].replaces and not any(its.name for its in used.values())  # on no account yet
        self._changes, self._app = changes, app
        return changes

    def _refuse_a_second_one(self, new: tuple[str, str] | None = None) -> None:
        """Refuse a new App, other than ``new``, which waits to be saved."""
        if self._new is not new:
            raise CommandFailure("conflict", "the key of the App before this one is not saved yet, and GitHub gives it to nobody "
                                             "again", hint="Have that one saved first")
        if not self._can_be_new:
            raise CommandFailure("conflict", f"{self.fleet} has a GitHub App already", hint=self._command)

    def _in_words(self, exc: Exception) -> dict:
        return {"why": str(exc), "hint": exc.hint} if isinstance(exc, NotTold) else super()._in_words(exc)

    def _ready(self, changes: KeyChanges) -> dict:
        return {"state": "ready", "accounts": owners(changes.context.fleet), "bots": [*users(changes)],
                "asks": [{"name": title, "level": least, "why": why} for title, least, why in NEEDS.values()],
                "hides": [in_words(tier) for tier in dict.fromkeys(tier for one in changes.keys for tier in one.hides)],
                "missing": [] if installed_program("gh") else ["gh"]}

    def _save(self) -> dict:
        """Save the new App's number and key. Whatever stands against that, the key stays here to be saved. It is gone
        with this window: then the person has GitHub make another key for that App, and links it with the command."""
        self._tell("saving")
        try:
            changes = self._begin()
            self._refuse_a_second_one(self._new)
            number, installation, key = changes.keys
            number.take(self._new[0])
            key.take_copy(None, self._new[1].encode())
            changes.drop(installation, "GitHub has it once the repositories are chosen")
            changes.save()
        except Exception as exc:  # noqa: BLE001 - the page has to hear it, and can ask for it again
            return {"state": "unsaved", "command": self._command} | self._in_words(exc)
        self._app, self._new = self._new, None
        self._record(changes)
        self._begin()
        return self._stand()

    def _record(self, changes: KeyChanges) -> None:
        changes.record(by="window")
        self._gaps += [gap for one in changes.keys for gap in one.gaps]

    def _stand(self) -> dict:
        """How the App stands at GitHub. Once it is on an account, that is saved too."""
        session, (number, key) = self._changes.keys[0].provider, self._app
        try:
            app = look_up(session, number, key)
            there = self._place(app)
            reached = reach(session, app, there, key) if there else None
        except NotTold as exc:
            return self._waits() | self._in_words(exc)
        return self._link(app, there, reached) if there else self._waits(app)

    def _place(self, app: App) -> Installation | None:
        """The one account that the App is on. Once one is saved it is that one, and any other is asked for by the command."""
        had = saved(self._changes).installation
        its = [one for one in app.installations if one.number == had] or app.installations
        can = [one for one in its if not one.suspended]
        if len(can) > 1:
            raise CommandFailure("conflict", f"{app.name} is on several accounts, and which of them {self.fleet} works on is for "
                                             "the command", hint=self._command)
        if can and had not in (None, can[0].number):
            raise CommandFailure("conflict", f"{app.name} was taken off the account where {self.fleet} had it, and whether it is "
                                             f"to work on {can[0].account} now is for the command", hint=self._command)
        return can[0] if can else None

    def _waits(self, app: App | None = None) -> dict:
        """The App is saved, and GitHub has no repositories for it yet, or didn't say. ``app`` is what it said."""
        state = {"state": "waits", "app": None, "can_begin_again": self._can_be_new}
        if app is None:
            return state
        self._known = app
        is_another = self._chosen and self._chosen.lower() != app.owner.lower()
        return state | self._about(app) | {
            "wanted_for": self._chosen if is_another else None,
            "suspended": [one.account for one in app.installations if one.suspended],
            "of_others": of_others(self._changes.context.fleet, app.owner)}

    def _about(self, app: App) -> dict:
        return {"app": {"number": app.number, "name": app.name, "owner": app.owner, "page": app.page,
                        "install_page": app.install_page}, "gaps": self._gaps}

    def _link(self, app: App, there: Installation, reached: Reach) -> dict:
        """Save where the App is, unless that is saved, and say all that there is to say of the link."""
        from .commands.connector_link import next_steps

        had = self._app
        changes = self._begin()
        if self._app != had:
            raise CommandFailure("conflict", f"another GitHub App was saved for {self.fleet} meanwhile", hint=self._command)
        used = users(changes)
        number, installation, key = changes.keys
        if saved(changes).installation == there.number:
            changes.look()
        else:
            changes.drop(number, "it is saved")
            changes.drop(key, "it is saved")
            installation.take(there.number)
            changes.test()
            self._tell("saving")
            changes.save()
            self._record(changes)
            self._restart_the_bots(changes)
            self._gaps += [gap for gap in installation.gaps if gap not in self._gaps]
        self.is_done = True
        return {"state": "linked", "account": there.account, "repositories": [*reached.repositories],
                "not_reached": not_reached(changes.context.fleet, reached.repositories), "lacks": there.lacks, "bots": [*used],
                "restarts": _to_restart(changes), "restarted": changes.restarted,
                "next": next_steps(changes, app, reached, used)} | self._about(app)
