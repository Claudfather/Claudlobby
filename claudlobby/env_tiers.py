"""Where each .env assignment comes from.

The runtime and the compositor share standalone.env_files. The most specific
assignment wins, including an empty one that masks an earlier value (#1226).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from . import dotenv
from .standalone.env_files import EnvTier, tier_rows

if TYPE_CHECKING:
    from .paths import Paths

_log = logging.getLogger(__name__)


class ResolverUnavailable(RuntimeError):
    """A selected level could not be examined. Its settings are unknown."""


class Resolution(NamedTuple):
    """Where one env var actually comes from, and what it lost on the way."""

    name: str
    value: str
    tier: str  #: winning tier — the most specific one that ASSIGNED the key
    path: Path | None  #: the `.env` file that won; None for what fleet.yaml gives a bot itself
    #: EVERY assignment, in cascade order, as (tier, has_a_value). The boolean
    #: rather than the value: this record is printed by the register and passed
    #: around, and a secret that never enters the structure cannot leak out of
    #: it. Presence is the whole question anyway.
    assignments: tuple[tuple[str, bool], ...] = ()

    @property
    def empty(self) -> bool:
        """The winning assignment is the empty string.

        Deliberately not folded into "missing". An empty win means a tier
        actively blanked the key; a missing key means no tier mentioned it.
        Same observable to a naive check, opposite remedies: one is "delete the
        stub", the other is "add the secret".
        """
        return self.value == ""

    @property
    def assigned_by(self) -> tuple[str, ...]:
        """Every tier that assigned this key, cascade order."""
        return tuple(t for t, _ in self.assignments)

    @property
    def shadowed(self) -> tuple[str, ...]:
        """Tiers whose assignment the winner overrode."""
        return self.assigned_by[:-1]

    @property
    def blanked_upstream(self) -> tuple[str, ...]:
        """Tiers that held a REAL value and were overridden by an empty win.

        The one state worth interrupting someone over, and the one a
        presence-only check cannot see: the key is set, so nothing reports it
        missing, and a value existed, so nothing reports it unconfigured — yet
        what the runtime hands the integration is "".

        On this estate that is one host-tier PAT away from being live. The
        fleet ``.env`` files carry a PRISTINE composer stub (``export
        GITHUB_PAT=``), and the scaffolder's ``provided_upstream`` guard
        neutralises such a stub only when it runs — so between an upstream
        value appearing and the next ``generate``, this property is the only
        thing that can say so. Empty when nothing was lost.
        """
        if not self.empty:
            return ()
        return tuple(t for t, has_value in self.assignments[:-1] if has_value)


def read_tiers(paths: Paths, bot_name: str | None = None, fleet_name: str | None = None) -> list[EnvTier]:
    """Use the selected paths, so an ambient bot session cannot redirect a query.

    With an explicit fleet in root mode the root and fleet levels can name
    the same file. An explicitly empty fleet selects no fleet level.
    """
    fleet = paths.fleet_name if fleet_name is None else fleet_name
    try:
        return tier_rows(
            Path.home() if os.environ.get("HOME") != "" else None,
            paths.root,
            paths.fleet_config_dir if fleet else None,
            paths.bot_runtime(bot_name) if bot_name else None,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise ResolverUnavailable("could not examine the selected .env levels") from exc


class Cascade(dict):
    """What `cascade` returns: each name's `Resolution`, and ``files``, every
    level file there is, one that sets no name or cannot be read included.
    ``levels`` is what the four levels alone give, where fleet.yaml's own
    values are on top of them (`with_fleet_yaml`)."""

    files: tuple[Path, ...] = ()
    levels: dict | None = None


def cascade(tiers: list[EnvTier]) -> dict[str, Resolution]:
    """Merge the tiers the way the shell does: later assignment wins.

    Empty values are assignments and they win. See the module docstring.
    """
    winner = Cascade()
    for tier in tiers:
        if not tier.exists or tier.path is None:
            continue
        winner.files += (tier.path,)
        try:
            parsed = dotenv.read(tier.path)
        except (OSError, UnicodeDecodeError):
            # One undecodable byte in one tier must not abort a whole generate;
            # skipping is the same direction _upstream_env_names already takes.
            _log.warning("could not read env tier %s, skipping", tier.path)
            continue
        for name, value in parsed.items():
            prior = winner.get(name)
            winner[name] = Resolution(
                name=name,
                value=value,
                tier=tier.tier,
                path=tier.path,
                assignments=(prior.assignments if prior else ())
                + ((tier.tier, bool(value)),),
            )
    return winner


def resolve(paths: Paths, bot_name: str | None = None, fleet_name: str | None = None) -> dict[str, Resolution]:
    """The winning settings and where they came from."""
    return cascade(read_tiers(paths, bot_name=bot_name, fleet_name=fleet_name))


#: The two parts of a bot in fleet.yaml that give it a value. They stand where
#: a level's name does in a `Resolution`, and are no level.
YAML_ENV, YAML_FILE = "env", "secret_files"
IN_FLEET_YAML = (YAML_ENV, YAML_FILE)


def with_fleet_yaml(levels: dict, bot_name: str, bot, paths: Paths) -> Cascade:
    """``levels`` with what fleet.yaml gives the bot itself on top.

    The composer writes `env:` and then `secret_files:` into `bot.conf`, which
    the session reads after every level, so they win in that order, an empty
    value too. `secret_files:` gives the path of a file in the fleet's folder,
    and one in `env:` can begin with a folder of this installation.
    """
    from .path_audit import _anchor_values, _resolve_anchor_tokens, is_safe_anchored_path

    found = Cascade(levels)
    found.files, found.levels = getattr(levels, "files", ()), levels

    def given(value: object) -> str:
        # As written, but for the one form bot.conf leaves for the shell to read. Nothing written is no text.
        text = "" if value is None else str(value)
        return _resolve_anchor_tokens(text, _anchor_values(bot, paths)) if is_safe_anchored_path(text) else text

    own = [(name, YAML_ENV, given(value)) for name, value in (getattr(bot, "env", None) or {}).items()]
    own += [(name, YAML_FILE, str(paths.fleet_config_dir / value) if value else "")  # no path is no file
            for name, value in (getattr(bot, "secret_files", None) or {}).items()]
    for name, part, value in own:
        before = getattr(found.get(name), "assignments", ())
        found[name] = Resolution(name, value, part, None, (*before, (part, bool(value))))
    return found


def place(tier: str, bot_name: str, manifest: object = "fleet.yaml") -> str:
    """Where a value of the bot's comes from, in words, by its `Resolution.tier`. ``manifest`` is how to call the
    fleet's file, whose `defaults:` can give a bot its `secret_files:` and never its `env:`."""
    if tier in IN_FLEET_YAML:
        return f"{tier}: of {bot_name}{', or of defaults:,' if tier == YAML_FILE else ''} in {manifest}"
    return f"bot {bot_name}" if tier == "bot" else tier


def resolves_to(cascade: dict[str, "Resolution"], flag: str, value: str) -> bool:
    """Does *flag* resolve to exactly *value* in *cascade*? The one comparison
    every compose-time flag decision uses; `armed` is its "1" form, the
    retired legacy writes (chunk 6b) its "0" form."""
    res = cascade.get(flag)
    return res is not None and res.value == value


def armed(cascade: dict[str, "Resolution"], flag: str) -> bool:
    """Does *flag* resolve to exactly "1" in *cascade*? ONE definition of
    "armed" for every compose-time arming decision (timer stamps, bot.conf
    carriers, the doctor's flag rungs) — the same test hand-rolled three
    times is the #892/#1143 drift shape this module's docstring names."""
    return resolves_to(cascade, flag, "1")
