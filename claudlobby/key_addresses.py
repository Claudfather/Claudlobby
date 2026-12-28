"""Which saved keys go to another address once some values change (#3401).

A bot sends a key where its service's other values say: Home Assistant's token goes to `HA_URL`. So a changed address, or
one that a removal uncovers, takes along each key that its bots have already. ``elsewhere`` names those keys by what each
bot gets, whichever value it was that changed. Which values are an address is told by the service's own files
(``connectors.addresses``). Nothing here sends, prints or asks.
"""

from __future__ import annotations

import re
from typing import Callable, NamedTuple

from . import connectors
from .config import ConnectorEntry


class Elsewhere(NamedTuple):
    """A saved key that a bot uses at another address than before."""

    bot: str
    key: str
    #: The values that make it another one, by name, "" for one that is unset then: that is the provider's usual address.
    to: tuple[tuple[str, str], ...]
    #: Whether one of them is known to be an address. Otherwise nothing says that it is none.
    sure: bool
    #: No bot of the team uses this key there yet.
    new: bool
    #: The key only signs, on this computer, and is not sent itself.
    signs: bool


class _Use(NamedTuple):
    key: str
    #: The values that say where, by name.
    to: dict[str, tuple[connectors.Address, str]]
    signs: bool

    @property
    def place(self) -> frozenset[tuple[str, str]]:
        return frozenset((name, value) for name, (_address, value) in self.to.items())


def elsewhere(paths, before: dict, after: dict, given: Callable[[str, str], bool]) -> list[Elsewhere]:
    """The keys that go to another address with ``after`` than with ``before``, each `credentials.declared_and_resolved`,
    but for those that a person has just ``given`` a bot."""
    addresses = _Addresses(paths)
    now, then = addresses.uses(before), addresses.uses(after)
    had = {(service, use.key, use.place) for (_bot, service, _name), use in now.items()}
    found = []
    for (bot, service, name), (key, to, signs) in sorted(then.items(), key=lambda one: one[0]):
        was = now.get((bot, service, name), _Use("", {}, signs))
        moved = [one for one, (_address, value) in to.items() if value != was.to.get(one, (None, ""))[1]]
        new = (service, key, then[bot, service, name].place) not in had
        if given(bot, name) or not (moved or new and key != was.key):
            continue
        # An address that a key cannot do without, and that has no value then, takes it nowhere.
        about = [one for one in moved or to if to[one][1] or moved and to[one][0].usual]
        if about:
            found.append(Elsewhere(bot, name, tuple((one, to[one][1]) for one in about),
                                   any(to[one][0].sure for one in about), new, signs))
    return found


def names(paths, declared: dict) -> set[str]:
    """The names of the values that say, or may say, where a key of these bots goes."""
    addresses = _Addresses(paths)
    return {name for needs, _values in declared.values() for need in needs for name, _address in addresses.of(need, needs)}


def forms(paths, needs) -> dict[str, str]:
    """The patterns that the value of ``needs``, all of one name, has to match for its service to be asked, each with what
    the value is, by the first sentence of its description."""
    return {pattern: re.split(r"\.(?:\s+(?=[A-Z])|\s*$)", " ".join(need.description.split()))[0] for need in needs
            for service in [_service(need)] if service
            for short, pattern in connectors.shapes(paths, service).items() if need.name in _called(need, service, short)}


class _Addresses:
    """``connectors.addresses`` of each service, read once."""

    def __init__(self, paths):
        self._paths, self._known = paths, {}

    def of(self, need, needs) -> list[tuple[str, connectors.Address]]:
        """The values that say where the key ``need`` goes, by the names that its bot has them under."""
        service, declared = _service(need), {one.name for one in needs}
        if service and service not in self._known:
            self._known[service] = connectors.addresses(self._paths, service)
        return [(next((name for name in _called(need, service, short) if name in declared), short), address)
                for short, address in self._known.get(service, {}).items()]

    def uses(self, declared: dict) -> dict[tuple[str, str, str], _Use]:
        """Each key that a bot has, by the bot, the service and the key's name."""
        return {(bot, _service(need), need.name): _Use(
                    key, {name: (address, _value(values, name)) for name, address in self.of(need, needs)},
                    any(need.name in _called(need, _service(need), one) for one in connectors.signing(self._paths, _service(need))))
                for bot, (needs, values) in declared.items() for need in needs
                if _service(need) and need.secret and not need.name.endswith(("_ID", "_USER"))
                and (key := _value(values, need.name))}


def _service(need) -> str:
    """The service that ``need`` is declared for, or "" for one with an address of its own, such as Telegram."""
    kind, _, service = need.origin.partition("/")
    return service if kind in ("mcp", "integration") else ""


def _called(need, service: str, short: str) -> tuple[str, str]:
    """How a value of the service can be named: for this instance of it, or for all."""
    return ConnectorEntry(name=service).instance_prefix(need.instance or "default") + short, short


def _value(values: dict, name: str) -> str:
    return getattr(values.get(name), "value", "") or ""
