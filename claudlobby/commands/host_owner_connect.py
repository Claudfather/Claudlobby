"""``host owner connect`` and ``disconnect``: one person at this computer's terminal connects it to a website account.

``connect`` looks at everything first and lists what it will change. After a yes and the computer's password it opens the
private address (``owner_address``), takes the eight digits that the person's own page shows, and after a second yes makes
that account this computer's only connection, in one write (``owner_replacement``). Every step looks before it acts, so
the command can be run again after any end. No bot is stopped or restarted, and the settings file is never written.

The computer's password is asked for before every new connection, also when nothing needs root: a person has it, a program
doesn't. Which teams the connected person may also write to and answer is asked after that, without the password.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import io
import ipaddress
import os
from pathlib import Path
import pwd
import select
import sys
import textwrap
import time
from urllib.parse import urlsplit

from .. import owner_address
from ..command_result import CommandFailure, CommandOutput
from ..owner_address import AddressRefused, Relay, plain
from ..plane.owner_access import AccessDenied, AccessUnavailable, OwnerAccess, PrincipalRef
from ..plane.owner_replacement import Connection
from ..reference_hints import APPLY_SETTINGS
from . import host_owner_writes as writes
from .owner_terminal_consent import drop_typed_ahead

ANSWER_SECONDS = 300  # an update waits for every command that still runs, so no question stays open for long
TRIES = 3
_CERTIFICATES = "https://login.tailscale.com/admin/dns"
_TAILSCALE_REFUSED = {
    "owner_identity_control_refused": "This computer's Tailscale isn't run by Tailscale itself. That can't be connected yet.",
    "owner_identity_not_human": "In Tailscale this computer belongs to a tag, not to a person, so it can't know its owner.",
}


class _Declined(Exception):
    """No, or no answer. ``str()`` is empty, or says why there was none."""


@dataclass(frozen=True)
class _Seen:
    """What the look found. Nothing was changed for it."""

    name: str
    addresses: tuple[str, ...]
    person: PrincipalRef
    login: str
    relay: Relay
    issuer: str
    page: str
    teams: tuple[str, ...]
    connection: Connection
    relay_runs: bool
    shared_as: frozenset[str]
    service_answers: bool
    lingers: bool
    history_bound: bool
    no_password: bool

    @property
    def address(self) -> str:
        return "https://" + self.name

    @property
    def site(self) -> str:
        return urlsplit(self.issuer).netloc

    @property
    def shared(self) -> bool:
        return self.name in self.shared_as

    @property
    def in_order(self) -> bool:
        return self.relay_runs and self.shared and self.service_answers

    @property
    def others(self) -> bool:
        """Whether this computer is still another person's."""
        owner = self.connection.owner
        return owner is not None and owner.active and owner.principal != self.person

    @property
    def linked(self) -> bool:
        """Whether this person's connection is there, for the website and page that the service runs for."""
        link = self.connection.binding
        return (self.connection.works and not self.others
                and (link.issuer, link.operational_origin) == (self.issuer, self.page))


# --- The look -----------------------------------------------------------------------------------------------------------

def _on_linux():
    if sys.platform != "linux":
        raise AddressRefused("This works on Linux for now.")


def _service(root):
    """The owner service's settings as the committed configuration starts it, its socket, and the teams."""
    from ..activation_state import ActivationError
    from ..config_plan import PlanError
    from ..plane.owner_service import enrolled
    from ..runtime_admission import RuntimeIdentity, mutation_admission
    try:
        with mutation_admission(root, identity=RuntimeIdentity.current()) as current:
            return enrolled(current.snapshot, "Linux"), tuple(sorted(current.snapshot["fleets"]))
    except (ActivationError, PlanError) as exc:
        raise AddressRefused("This computer's setup is being changed, or an update didn't finish. "
                             "`claudlobby host update status` shows it.") from exc


def _needs_setting(line, why):
    return AddressRefused(f"{why} In this computer's settings (system.yaml), under host.jobs.plane-owner:\n{line}\n"
                          f"Then apply it with `{APPLY_SETTINGS}` and run this again.")


def _tailscale():
    """This computer's own name, its addresses, and the person and account it is signed in as."""
    from ..plane import native_versions
    from ..plane.owner_ingress import NativePrincipalResolver, own_origin
    owner_address.trusted(owner_address.TAILSCALE)
    asks = NativePrincipalResolver(tailscale_binary=Path(owner_address.TAILSCALE))

    async def ask():
        status = await asks.server_status()
        origin = own_origin(status)
        if origin is None:
            raise AddressRefused("This computer isn't signed in to Tailscale, or it is offline.")
        if not native_versions.qualified(status.get("Version")):
            raise AddressRefused("This computer's Tailscale is too old: it needs {minimum} or newer.".format(
                **native_versions.refusal(status.get("Version"))))
        name = urlsplit(origin).netloc
        if name not in (status.get("CertDomains") or ()):
            raise AddressRefused("Your Tailscale network doesn't give out web certificates yet. Its owner or an admin turns "
                                 f"them on under HTTPS Certificates at {_CERTIFICATES}")
        addresses = tuple(str(ipaddress.ip_address(one)) for one in status["Self"]["TailscaleIPs"])
        return name, addresses, *await asks.account(ipaddress.ip_address(addresses[0]))

    try:
        return asyncio.run(ask())
    except AccessDenied as exc:
        raise AddressRefused(_TAILSCALE_REFUSED.get(exc.code, "Tailscale doesn't say whose computer this is.")) from exc
    except (AccessUnavailable, KeyError, IndexError, TypeError, ValueError) as exc:
        raise AddressRefused("Tailscale doesn't answer on this computer.") from exc


def _stored(store) -> Connection:
    return store.replacement().connection() if os.path.lexists(store.path) else Connection(None, None)


def _now(store) -> Connection | None:
    """The connection that is stored, or None when it can't be read."""
    try:
        return _stored(store)
    except (AccessDenied, AccessUnavailable):
        return None


def _there(relay) -> list[str]:
    """What there is of the private address on this computer now, by name."""
    found = [str(owner_address.UNITS / unit) for unit in relay.there()]
    try:
        return found + [f"https://{name}" for name in sorted(owner_address.shared_as(relay))]
    except AddressRefused:
        return found + ["perhaps an address (`tailscale serve status` shows it)"]


def _storage(store):
    """The connection that is stored, and whether the records here are marked as this computer's own."""
    from ..plane.owner_source import SourceNeedsBinding, inspect_source
    connection = _stored(store)
    try:
        inspect_source(store.root)
    except SourceNeedsBinding:
        return connection, False
    return connection, True


def _account():
    return pwd.getpwuid(os.getuid()).pw_name


def _look(store) -> _Seen:
    _on_linux()
    found, teams = _service(store.root)
    if found is None or not found[0].get("workspace_issuer"):
        raise _needs_setting("  enroll: true\n  tailscale: /usr/bin/tailscale\n  workspace_issuer: https://claudfather.ai\n"
                             "  workspace_origin: https://plane.claudfather.ai",
                             "The service that answers the website is off here." if found is None else
                             "The service here doesn't know which website it answers.")
    settings, target = found
    if settings.get("tailscale_socket") not in (None, "/var/run/tailscale/tailscaled.sock", "/run/tailscale/tailscaled.sock"):
        raise AddressRefused("This computer's service uses a second Tailscale. That can't be connected with this command.")
    relay = Relay(os.getuid(), _account(), target)
    name, addresses, person, login = _tailscale()
    if settings.get("origin") not in (None, "https://" + name):
        raise _needs_setting("  origin: null", f"The settings name another address than https://{name}.")
    names = owner_address.shared_as(relay)
    if not names and owner_address.web_server_here(addresses):
        raise AddressRefused("A web server on this computer already uses port 443. Connecting would hide it from your other "
                             "devices.")
    if not os.path.exists(owner_address.PROXY):
        raise AddressRefused(f"This computer has no {owner_address.PROXY}, which passes requests on to the service.")
    connection, bound = _storage(store)
    return _Seen(name, addresses, person, login, relay, settings["workspace_issuer"], settings["workspace_origin"], teams,
                 connection, relay_runs=relay.running(), shared_as=names,
                 service_answers=_answers(relay, name), lingers=owner_address.lingers(relay.account),
                 history_bound=bound, no_password=owner_address.asks_no_password())


def _alive_line() -> bytes:
    from ..plane.owner_browser import ALIVE_LINE
    return ALIVE_LINE


def _answers(relay, name, seconds=0):
    return owner_address.service_answers(relay.target, name, _alive_line(), seconds=seconds)


# --- What a person reads and answers ------------------------------------------------------------------------------------

def _date(at: float) -> str:
    return f"{datetime.fromtimestamp(at):%-d %B %Y}"


def _line(terminal, question: str, seconds: float) -> str:
    """One whole line, typed after its question was on screen."""
    drop_typed_ahead(terminal)
    terminal.write(question)
    terminal.flush()
    try:
        if not select.select([terminal.fileno()], [], [], max(0, seconds))[0]:
            terminal.write("\n")
            raise _Declined("Nobody answered.")
    except io.UnsupportedOperation:  # a synthetic terminal, which has its answers ready
        pass
    try:
        answer = terminal.readline(-1)
    except UnicodeDecodeError:
        return "\N{REPLACEMENT CHARACTER}"  # a wrong answer, not an empty one
    if not answer:
        raise EOFError
    return answer.strip()


def _yes(terminal, question: str, seconds: float = ANSWER_SECONDS) -> bool:
    return _line(terminal, question + " [y/N] ", seconds).lower() in ("y", "yes")


def _bullets(seen):
    """What a yes changes, only what applies."""
    if not seen.relay_runs or not seen.shared:
        yield ("open that private address. Only you can read anything there. Others on your Tailscale can at most see that it "
               "exists. It is never on the open internet. This address, but nothing behind it, goes into the public list that "
               "every web certificate is in.")
    if seen.relay.missing():
        yield "add two system files: " + " and ".join(str(owner_address.UNITS / unit) for unit in seen.relay.units)
    if not seen.lingers:
        yield "keep your bots running after you sign out of this computer."
    if not seen.history_bound:
        yield "mark the records here, imported ones too, as this computer's own."
    if seen.others:
        link = seen.connection.binding
        yield ("end the old connection" + (f", made on {_date(link.changed_at)}" if link is not None else "")
               + " for another Tailscale account. That happens first.")
    elif not seen.linked and seen.connection.works:
        yield "end the connection there is now, to another website, once the new one is ready."
    if not seen.linked:
        yield f"connect it to the {seen.site} account whose eight digits you type."


def _listed(points) -> str:
    return "".join(textwrap.fill(one, 78, initial_indent="  - ", subsequent_indent="    ", break_long_words=False,
                                 break_on_hyphens=False) + "\n" for one in points)


def _teams(seen) -> str:
    return plain(", ".join(seen.teams)) or "none yet"


def _show(terminal, seen):
    terminal.write(f"\n  This computer      {seen.address}\n"
                   f"  Tailscale account  {plain(seen.login)}, which this computer is signed in to\n"
                   f"  Teams              {_teams(seen)}\n\n")
    if seen.linked:
        terminal.write(f"It is connected to {seen.site}, since {_date(seen.connection.binding.changed_at)}"
                       + (".\n" if seen.in_order else ", but the website can't reach it now.\n"))
    bullets = list(_bullets(seen))
    if not bullets and not seen.in_order:
        bullets = ["wait for the service here that answers the website, and then check the address."]
    if bullets:
        terminal.write("This will\n" + _listed(bullets) + "Your bots keep working. None of them restarts.\n")
    if seen.no_password:
        terminal.write("This computer gives administrator rights without a password, so a bot here could do this\ntoo.\n")


# --- connect ------------------------------------------------------------------------------------------------------------

_UNREADABLE = "The stored connection can't be read now, so it isn't known whether a website can still read this computer."


def _why(ended: BaseException) -> str:
    """One plain sentence for anything that ends the command early."""
    from ..plane.owner_source import SourceDenied
    if isinstance(ended, (AddressRefused, _Declined)):
        return str(ended)
    if isinstance(ended, SourceDenied):
        return "The records on this computer came from another one, so they can't be shown as its own."
    if isinstance(ended, AccessDenied):
        return "This computer's connection was changed by something else meanwhile."
    if isinstance(ended, AccessUnavailable):
        return "This computer's records can't be read or written now. `claudlobby host owner status` shows more."
    return "Stopped."


_ENDS = (AddressRefused, _Declined, AccessDenied, AccessUnavailable, KeyboardInterrupt, EOFError, OSError)


@contextmanager
def _plainly(true_now):
    """Every end without the last yes says why, and then what is true: ``true_now`` reads it from the computer again."""
    from .host_owner_setup import interrupted
    try:
        with interrupted():
            yield
    except _ENDS as exc:
        raise CommandFailure("conflict", " ".join(part for part in (_why(exc), true_now()) if part)) from exc


def _connected(seen, *lines) -> CommandOutput:
    return CommandOutput({"state": "connected", "address": seen.address}, lines=lines)


def connect(store: OwnerAccess, terminal) -> CommandOutput:
    seen, begun = None, False

    def true_now():
        if not begun:
            return "Nothing was changed."
        now = _now(store)
        if now is None:
            said = _UNREADABLE
        elif not now.works:
            said = "No website can read this computer now."
        elif now == seen.connection:
            said = "The connection that was there is unchanged."
        else:
            return "It was connected just before that. `claudlobby host owner disconnect` ends it."
        there = [] if seen.relay_runs and seen.shared else _there(seen.relay)
        if there:
            said += (f" Set up so far: {', '.join(there)}. Run this again to go on, or `claudlobby host owner disconnect` "
                     "takes that away.")
        if not seen.lingers and owner_address.lingers(seen.relay.account):
            said += " Your bots now keep running after you sign out of this computer."
        return said

    with _plainly(true_now):
        terminal.write("Looking at this computer...\n")
        seen = _look(store)
        _show(terminal, seen)
        if seen.linked and seen.in_order:
            begun = True  # a yes to a team is stored at once
            said = _may_write(store, seen, seen.connection, terminal)
            if not said and not _yes(terminal, "Connect it to another website account or workspace instead? "
                                               "It ends this connection."):
                said = ("Nothing was changed.",)
            if said:
                writes.stands(store, seen.connection)
                return _connected(seen, *said)
        elif not _yes(terminal, "Go ahead?"):
            raise _Declined
        with owner_address.administrator(terminal.write) as as_root:
            begun = True
            connection = _open_address(seen, store, as_root)
        if not seen.shared:
            terminal.write("The private address is set. Getting its certificate; the first time can take a minute.\n")
        owner_address.answers(seen.name, seen.addresses[0], _alive_line())
        if seen.linked and not seen.in_order:
            moved = ["The website still knows the address from before: remove this computer there and add it again."]
            return _connected(seen, f"This computer is connected again. Its address is {seen.address}",
                              *(moved if seen.shared_as and not seen.shared else ()))
        connection = _take_digits(seen, store, connection, terminal)
    lines = [*_writing(store, seen, connection, terminal),
             "Go back to the website: your teams are there." if seen.teams else "Go back to the website."]
    with _plainly(true_now):
        writes.stands(store, connection)
    if seen.others:
        lines.append("What the other person could do on this computer itself stays: a login of their own here, and the Claude "
                     "account that your bots use.")
    return _connected(seen, *lines)


def _open_address(seen, store, as_root) -> Connection:
    """Everything that the private address needs. Gives the connection that is stored then."""
    from ..plane.owner_source import bind_source
    connection = seen.connection
    if seen.others:  # first of all: each step below can bring an address from before back within reach
        connection = store.replacement().end(expected=connection)
    if not os.path.lexists(store.path):
        OwnerAccess.initialize(store.root)
    if not seen.history_bound:
        bind_source(store.root)
    store.replacement().prepare(expected=connection)
    # Without that storage the service ends at once, and its manager starts it again every few seconds.
    if not _answers(seen.relay, seen.name, seconds=45):
        raise AddressRefused("The service that answers the website doesn't run here. "
                             "`claudlobby host supervision failed` shows it.")
    if not seen.relay_runs:
        owner_address.put_up(seen.relay, as_root)
    if not seen.shared:
        owner_address.share(seen.relay, seen.name, as_root)
    if not seen.lingers:
        owner_address.linger(seen.relay.account, as_root)
    return connection


_REFUSED = {
    "invalid_credential": "That isn't eight digits.",
    "workspace_request_expired": "No waiting request has those digits, or its time ran out.",
    "workspace_code_shared": "Two waiting requests have those digits, so neither was used.",
}


def _take_digits(seen, store, connection, terminal) -> Connection:
    """Let this person ask for a link, and make the request that they pick and approve the only connection."""
    replacement = store.replacement()
    opened = replacement.open(seen.person, issuer=seen.issuer, operational_origin=seen.page, expected=connection)
    try:
        terminal.write(f"\nReady. Go back to the website. If it asks for this computer's address, it is\n\n  {seen.address}\n\n"
                       "Never type digits that somebody or a bot sends you.\n")
        while True:
            proposal = _find_request(seen, store, opened, terminal)
            _show_request(terminal, seen, proposal)
            if not _yes(terminal, "Connect?", min(_left(opened), ANSWER_SECONDS)):
                raise _Declined
            try:
                return replacement.replace(opened, expected_proposal=proposal)
            except AccessDenied as exc:
                if exc.code != "workspace_request_expired":
                    raise
                terminal.write("Its time ran out. Type the digits that the page shows now.\n")
    except BaseException:
        replacement.close(opened)  # before any word to a terminal that may be gone
        raise


def _left(opened) -> float:
    return opened.expires_at - time.time()


def _find_request(seen, store, opened, terminal):
    """The waiting request of this person with the digits they type."""
    said = ""
    for _ in range(TRIES):
        digits = _line(terminal, f"{said}Type the eight digits that your own {seen.site} page shows: ", _left(opened))
        try:
            proposal = store.workspace().inspect_code("".join(digits.split()))
        except AccessDenied as exc:
            if exc.code not in _REFUSED:
                raise
            why = _REFUSED[exc.code]
            said = f"{why} Look at the digits that the page shows now.\n"
            continue
        if proposal.owner != opened.owner:
            raise AccessDenied("workspace_proposal_changed")
        return proposal
    raise AddressRefused(f"{why} That was {TRIES} times.")


def _show_request(terminal, seen, proposal):
    ago = max(0, round(time.time() - proposal.created_at))
    terminal.write(f"\n  Website  {plain(proposal.attestation.issuer)}\n"
                   f"  Asked    {ago} seconds ago\n\n"
                   f"If you don't see these digits on your own {seen.site} page right now, answer no.\n"
                   "With a yes, that account can read everything in your teams: conversations, tasks,\n"
                   f"instructions ({_teams(seen)}). This yes doesn't let it write to them.\n"
                   + ("The connection there is now ends.\n" if seen.connection.works and not seen.others else ""))


# --- Writing to the teams -----------------------------------------------------------------------------------------------

def _writing(store, seen, connection, terminal) -> tuple[str, ...]:
    """The question right after a new connection, which stands whatever is answered here."""
    from .host_owner_setup import interrupted
    why = "" if seen.teams else "This computer has no teams yet. "
    try:
        terminal.write("\nConnected.\n")
        with interrupted():
            wrote = _may_write(store, seen, connection, terminal)
        if wrote:
            return wrote
    except _ENDS as exc:
        why = _why(exc) + " "
    return (f"{why}The website can only read for now. Run `claudlobby host owner connect` again if you want to write to "
            "your teams from there.",)


def _may_write(store, seen, connection, terminal) -> tuple[str, ...]:
    """Ask which teams this person may also write to and whose questions they may answer, and under which name. Gives what
    is stored after a yes, and nothing after a no or without a question. Every answer is in before anything is stored."""
    held = writes.names(store, connection, seen.teams)
    used = set(filter(None, sum(held.values(), ())))
    if used:
        terminal.write(_written(held) + "\n")
    name = used.pop() if len(used) == 1 else None
    if name is not None and not _usable(store, name):
        name = None
    missing = [team for team in seen.teams if held[team][0] is None]
    chosen = _which_teams(terminal, missing, _WRITE, f"Allow it for all of these{f', as {name}' if name else ''}?") if missing else []
    if chosen:
        name = name or _which_name(store, terminal)
    unanswered = [team for team in seen.teams if held[team][0] and not held[team][1]]
    try:
        more = _which_teams(terminal, unanswered, _ANSWER, "Allow answering their questions too?") if unanswered else []
    except _ENDS as exc:
        if chosen:
            raise AddressRefused(f"{_why(exc)} Nothing new was allowed.") from exc
        raise
    why = ()
    for team in (*chosen, *more):
        try:
            if team in more:
                writes.allow(store, connection, team, held[team][0], actions=("answer",))
            else:  # a name that may answer already stays as it is
                writes.allow(store, connection, team, name, actions=("message",) if held[team][1] else ("message", "answer"))
        except _ENDS as exc:
            why = (f"{plain(team)}: {_why(exc)} Run `claudlobby host owner connect` again to go on.",)
            break
    if not chosen and not more:
        return ()
    try:
        return (_written(writes.names(store, connection, seen.teams)), *why)
    except _ENDS as exc:
        return (f"{_why(exc)} `claudlobby host owner status` shows what this person may write to.", *why)


def _written(held) -> str:
    """``held`` as ``writes.names`` gives it, in sentences that name every team with what it may be told."""
    said = []
    for what, teams in (
            ("write to {}, and answer {} questions", {team: write for team, (write, answer) in held.items() if write and write == answer}),
            ("write to {}, but not answer {} questions", {team: write for team, (write, answer) in held.items() if write and not answer}),
            ("write to {}", {team: write for team, (write, answer) in held.items() if write and answer and write != answer}),
            ("answer what the bots ask in {}", {team: answer for team, (write, answer) in held.items() if answer and write != answer})):
        under = {}
        for team, name in teams.items():
            under.setdefault(name, []).append(team)
        if under:
            named = "; ".join(f"{', '.join(of)} as {name}" for name, of in under.items())
            said.append(f"{'You can' if said else 'From the website you can'} "
                        + what.format(named, "its" if len(teams) == 1 else "their") + ".")
    return plain(" ".join(said)) or "The website can only read."


_WRITE = """
You can also write to your teams from the website, and answer what your bots
ask you. Your bots take what is written there as your own words, and as your
yes when they ask you something, for example whether to send a mail. None of
it answers a request that waits for your approval, such as a merge.
"""
_ANSWER = """
Your bots also ask questions. With a yes here you can answer those from the
website, too. They take an answer as your own words, and as your yes to what
they asked. It answers no request that waits for your approval, such as a merge.
"""


def _which_teams(terminal, teams, what, question) -> list[str]:
    terminal.write(f"{what}\n  Teams  {plain(', '.join(teams))}\n\n")
    question += " [y/N, or the names of some] "
    said = ""
    for _ in range(TRIES):
        words = _line(terminal, said + question, ANSWER_SECONDS).replace(",", " ").split()
        if not words or [word.lower() for word in words] in (["n"], ["no"]):
            return []
        if [word.lower() for word in words] in (["y"], ["yes"]):
            return teams
        if set(words) <= set(teams):
            return [team for team in teams if team in words]
        said = "Type y, n, or names from that list.\n"
    raise AddressRefused(f"That was {TRIES} times.")


def _usable(store, name) -> bool:
    return not writes.refused(name) and writes.known(store, name) != "other"


def _which_name(store, terminal) -> str:
    """The name that the bots see. It isn't a bot's, and another person's only after a yes."""
    usual = _account() if _usable(store, _account()) else ""
    said = ""
    for _ in range(TRIES):
        name = _line(terminal, f"{said}Your name, as your bots see it{f' [{usual}]' if usual else ''}: ",
                     ANSWER_SECONDS).lower() or usual
        if writes.refused(name):
            said = "2 to 40 letters, digits and single hyphens, and not a role such as lead. "
            continue
        whose = writes.known(store, name)
        if whose == "other":
            said = f"A bot here has the name {name}. "
        elif whose is None or _yes(terminal, f"Your bots already know a person called {name}. Is that you?"):
            return name
        else:
            said = ""
    raise AddressRefused(f"That was {TRIES} times.")


# --- disconnect ---------------------------------------------------------------------------------------------------------

def _standing():
    """What stands here of the private address: the relay, its files, the names it is shared under, the computer's
    name now, and why Tailscale doesn't tell those."""
    try:
        relay = Relay.standing(os.getuid(), _account())
    except AddressRefused:  # no service file can name this account, so nothing was ever put up for it
        return None, [], frozenset(), None, ""
    try:
        return relay, relay.there(), owner_address.shared_as(relay), owner_address.own_name(), ""
    except AddressRefused as exc:
        return relay, relay.there(), frozenset(), None, str(exc)


def disconnect(store: OwnerAccess, terminal) -> CommandOutput:
    """The settings and the committed configuration aren't asked: neither may keep a website's access open."""
    begun, relay = False, None

    def true_now():
        if not begun:
            return "Nothing was changed."
        now, there = _now(store), _there(relay) if relay is not None else []
        said = (_UNREADABLE if now is None else "This computer's connection still stands." if now.works
                else "No website can read this computer any more.")
        if there:
            said += f" Still there: {', '.join(there)}."
        return said + (" Run this again to finish." if there or now is None or now.works else "")

    with _plainly(true_now):
        _on_linux()
        terminal.write("Looking at this computer...\n")
        relay, files, names, current, untold = _standing()
        connection = _now(store)
        ends = connection is not None and any(part is not None and part.active
                                              for part in (connection.owner, connection.binding))
        closes = names & {current}  # Tailscale takes only the present name off its list
        stays = [f"Tailscale still lists https://{name}" + (", a name this computer had before. It leads nowhere." if current else
                 ". It leads nowhere now. Run this again when Tailscale is on, to take it off the list.")
                 for name in sorted(names - closes)]
        if untold:
            stays.append(f"{untold} If an entry of the private address is still on Tailscale's list, it leads nowhere now. "
                         "Run this again when that is settled, to take it off.")
        if not files and not closes:
            if connection is None:
                raise AddressRefused(_UNREADABLE)
            if not ends:
                return CommandOutput({"state": "disconnected"}, lines=("This computer isn't connected to a website.", *stays))
        if connection is None:
            terminal.write("The stored connection can't be read, so this can only close the address.\n")
        terminal.write("\nThis will\n" + _listed([
            *(["end the connection. No website reads this computer from then on."] if ends else []),
            *(f"close https://{name}" for name in closes),
            *(f"take away {owner_address.UNITS / unit}" for unit in files)])
            + "Your teams, their history and your bots stay as they are.\n")
        if not _yes(terminal, "Disconnect?"):
            raise _Declined
        if connection is not None and os.path.lexists(store.path):
            begun = True
            store.replacement().end(expected=connection)  # also a ``connect`` that waits for its yes in another terminal
        if files or closes:
            with owner_address.administrator(terminal.write) as as_root:
                begun = True
                owner_address.take_down(relay, current if closes else None, as_root)
        now = _now(store)
        if now is None or now.works:
            raise AddressRefused("The address is closed.")
    lines = ["Disconnected. No website can read this computer any more.", *stays]
    if owner_address.lingers(_account()):
        lines.append(f"Your bots keep running after you sign out. `sudo loginctl disable-linger {_account()}` turns that off, "
                     "and then they stop when you sign out.")
    lines.append("The website still lists this computer until you remove it there.")
    return CommandOutput({"state": "disconnected"}, lines=tuple(lines))
