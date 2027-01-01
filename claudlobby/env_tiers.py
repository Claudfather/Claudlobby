"""The ``.env`` tier cascade, as the compositor sees it.

**This module owns no order.** It asks ``claudlobby/_runtime_scripts/env-tiers.sh`` — which is
``env_tier_rows`` in ``lib-common.sh``, the same function ``start-bot.sh``
sources at boot — and reports what the runtime says. That is the whole point
of #1226: ``Paths.env_file`` used to pick ONE tier (fleet if present, else
root) while the runtime cascaded FOUR, so a credential placed at the bot or
host tier resolved correctly at boot and read as missing to every tool.

A Python reimplementation of the order would have been cheaper and is exactly
the failure this repo keeps having — a predicate fixed centrally while a
consumer keeps its own copy (#892, #1143). The subprocess costs ~240ms, and a
render starts it once per question (`places_kept`). A silent disagreement about
where a secret comes from costs more.

Precedence, which is shell assignment semantics and nothing cleverer:

    The MOST SPECIFIC tier that ASSIGNS a key decides its value.

Assigns, not "supplies a value". ``export FOO=`` at the bot tier beats a real
secret at the fleet tier and resolves to the empty string, because ``.`` is
assignment. Measured, both bash and zsh. So an empty value is a WIN, not a
miss, and :attr:`Resolution.empty` exists to make that visible rather than to
paper over it — on this estate ``GITHUB_PAT`` is present-but-empty at the fleet
tier of two of four fleets, which is why the GitHub MCP has been wired to ``""``
there without anyone noticing (#1213).
"""

from __future__ import annotations

import logging
import os
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from . import dotenv

if TYPE_CHECKING:
    from .paths import Paths

_log = logging.getLogger(__name__)

#: Seconds to wait for the resolver. Generous: it sources lib-common.sh, which
#: is ~3300 lines, and the measured cost on a Raspberry Pi 5 is ~240ms.
_RESOLVER_TIMEOUT_S = 30


class ResolverUnavailable(RuntimeError):
    """The runtime's resolver could not be reached.

    Raised, never swallowed into a default. A fallback ordering here would BE
    the second copy this module exists to avoid, and it would be consulted
    exactly when the two are most likely to disagree.
    """


class EnvTier(NamedTuple):
    """One tier row as the runtime reports it."""

    tier: str  # "host" | "root" | "fleet" | "bot"
    path: Path | None  # None only when state == "unresolved"
    state: str  # "present" | "absent" | "unresolved"

    @property
    def exists(self) -> bool:
        return self.state == "present"

    @property
    def applies(self) -> bool:
        """False when the tier does not apply at all (no fleet, no bot).

        Distinct from :attr:`exists`: a fleet tier that applies and holds no
        file is a fleet nobody has given a ``.env`` yet, which is a different
        fact from a query that named no fleet.
        """
        return self.state != "unresolved"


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


def resolver_path(paths: Paths) -> Path:
    """Where ``env-tiers.sh`` lives in the selected package."""
    return paths.lib / "env-tiers.sh"


#: What the runtime answered to each question since `places_kept` began; None outside of it.
_PLACES: ContextVar[dict | None] = ContextVar("env_tier_places", default=None)


@contextmanager
def places_kept():
    """Start the runtime's script once for each question while one render runs, whose parts ask the same for every bot.

    Kept is only where the levels are. Whether a file is there is asked of the file system each time, since a render can
    write a bot's `.env` itself, and what is in it is read anew. The answers end with the ``with``: the next render, one
    inside this one and one on another thread each ask for themselves.
    """
    before = _PLACES.set({})
    try:
        yield
    finally:
        _PLACES.reset(before)


def read_tiers(
    paths: Paths, bot_name: str | None = None, fleet_name: str | None = None, timeout: float | None = None
) -> list[EnvTier]:
    """The four tiers in runtime sourcing order, least specific first.

    The child's environment is built explicitly rather than inherited. Every
    var the resolver reads — ``HOME``, ``CLAUDLOBBY_ROOT``, ``FLEET_ROOT``,
    ``FLEET_NAME``, ``BOT_DIR`` — is also a var an ambient bot session exports,
    so an inherited environment would let the caller's own session silently
    redirect the answer.
    That has already happened here once, to a ledger assertion, and it read as
    a clean pass on every arm at once.

    Every way the resolver can fail raises :class:`ResolverUnavailable` and
    nothing else: it cannot be examined or started, it times out or exits
    non-zero, its output is not valid text, or its rows do not parse. Callers
    catch that type to treat the failure as unknown; a failure raised as
    another type passes their catch.
    """
    script = resolver_path(paths)
    try:
        present = script.is_file()
    except OSError as exc:
        # is_file() answers False for an absent path and raises for other OS
        # errors, such as a directory that cannot be searched.
        raise ResolverUnavailable(f"could not look for {script}: {exc}") from exc
    if not present:
        raise ResolverUnavailable(
            f"env tier resolver not found at {script} — the compositor reads the "
            f"tier order from the runtime and will not substitute a copy of it"
        )

    fleet = fleet_name if fleet_name is not None else _fleet_name_for(paths)
    bot_dir = str(paths.bot_runtime(bot_name)) if bot_name else ""

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(Path.home())),
        "CLAUDLOBBY_ROOT": str(paths.root),
        "FLEET_ROOT": str(paths.fleet_config_dir),
        "FLEET_NAME": fleet,
        "BOT_DIR": bot_dir,
    }
    places, question = _PLACES.get(), (str(script), *env.items())
    if places is not None and question in places:
        return [tier if tier.path is None else tier._replace(state="present" if os.path.isfile(tier.path) else "absent")
                for tier in places[question]]
    try:
        proc = subprocess.run(  # noqa: S603 — fixed argv, no shell
            ["bash", str(script), bot_dir, fleet],
            capture_output=True,
            text=True,
            env=env,
            timeout=_RESOLVER_TIMEOUT_S if timeout is None else timeout,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        # text=True decodes the output strictly, so output that is not valid
        # text raises UnicodeDecodeError, a ValueError, from inside this call.
        raise ResolverUnavailable(f"could not run {script}: {exc}") from exc
    if proc.returncode != 0:
        raise ResolverUnavailable(
            f"{script} exited {proc.returncode}: {proc.stderr.strip()[:400]}"
        )

    rows: list[EnvTier] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            raise ResolverUnavailable(f"malformed row from {script}: {line!r}")
        tier, raw_path, state = parts
        rows.append(EnvTier(tier, Path(raw_path) if raw_path else None, state))
    if not rows:
        raise ResolverUnavailable(f"{script} returned no tiers")
    if places is not None:
        places[question] = tuple(rows)
    return rows


def _fleet_name_for(paths: Paths) -> str:
    """The fleet name the runtime would use, or "" in root mode.

    The resolved directory is supplied separately as ``FLEET_ROOT`` so the
    native query does not have to rediscover a flat, nested or vault layout.
    """
    return paths.fleet_name or ""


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


def resolve(
    paths: Paths, bot_name: str | None = None, fleet_name: str | None = None, timeout: float | None = None
) -> dict[str, Resolution]:
    """Every var the runtime would see for *bot_name*, and where it came from. *timeout* is the resolver's limit
    in seconds, for a reader that cannot wait the usual one."""
    limit = {} if timeout is None else {"timeout": timeout}
    return cascade(read_tiers(paths, bot_name=bot_name, fleet_name=fleet_name, **limit))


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
