"""Check the selected fleet's keys once, then record and report what it found (#3400).

``key_checks`` asks each provider whether each key a bot needs works;
``key_problems`` keeps the answers in the Plane and sends the messages they
call for. This module is the admitted entry both run under: the hourly
``creds-check`` job (``_creds-check-tick``), ``host credentials check`` and
``connector keys test``, which can ask about one key alone.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
import os
from pathlib import Path
import stat

from .context import native_environment
from .operation_context import resolve_operation_scope
from .runtime_admission import mutation_admission, runtime_release_id, runtime_provenance, bound_runtime_release


class CredentialCheckError(RuntimeError):
    """The check could not run: nothing was asked and nothing was sent."""


@dataclass(frozen=True)
class CredentialCheckResult:
    fleet: str
    release_id: str | None
    #: ``key_checks.FleetCheck``: one ``KeyResult`` per bot and key (names and
    #: answers, never values), the alert route, and the run's requests and time.
    found: object
    #: ``key_problems.Report``: the problems, the messages sent, and whether
    #: the Plane's record could be used.
    report: object
    fleet_source_changed: bool = False
    source_revision: str | None = None
    config_fingerprint: str | None = None


def _source_changed(release, destination) -> bool:
    """Whether fleet.yaml differs from the bytes the release committed. The
    check runs on the committed roster either way, and says so (#2515)."""
    frozen = release.snapshot["fleets"][destination.fleet.name]
    manifest = Path(frozen["manifest"])
    if manifest != destination.paths.fleet_yaml:
        raise CredentialCheckError("fleet source differs from its committed configuration")
    try:
        if manifest.is_symlink() or manifest.resolve() != manifest:
            return True
        expected = frozen["fleet"].encode()
        fd = os.open(manifest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            return (not stat.S_ISREG(os.fstat(source.fileno()).st_mode)
                    or source.read(len(expected) + 1) != expected)
    except OSError:
        return True


def _forget_old_state(root: Path, fleet: str) -> None:
    """The shell probe's per-fleet state file. Its problems are not carried
    over: the first run's answers open what is still wrong."""
    try:
        (root / "state/creds-check" / f"{fleet}.json").unlink(missing_ok=True)
        (root / "state/creds-check").rmdir()
    except OSError:
        pass  # another fleet's file is still there, or nothing was


def _check_one(name: str, paths, fleet):
    """``check_fleet`` for the value ``name`` alone: its own test, and that of each key whose check reads it. A
    Telegram bot's own token is one of them, though no bot declares it."""
    from .connector_changes import bots_using
    from .key_checks import plan_fleet

    plan = plan_fleet(paths, fleet)
    if name not in {target.key for target in plan.targets}:  # then a bot has to use it, or it is refused
        bots_using(plan, name, "tested", {target.key for target in plan.targets if target.service == "telegram"})
    return plan.only(name, fleet.bots).run()


def check_credentials(*, root: Path, fleet: str | None, name: str | None = None,
                      check=None, record=None) -> CredentialCheckResult:
    """Check every key the selected fleet's bots need, or what tests the one
    called ``name``, record the answers and send what they call for. A
    provider, the Plane or a carrier that fails is reported in the result and
    never raises here. A name that no bot uses is refused."""
    from .credentials import DeclarationsUnreadable
    from .env_tiers import ResolverUnavailable
    from .key_checks import check_fleet
    from .key_problems import report

    check = check or (check_fleet if name is None else partial(_check_one, name))
    record = record or report
    with mutation_admission(root, expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")) as release:
        destination, origin = resolve_operation_scope(root=root, fleet=fleet)
        if origin is not None and origin.bot_id != destination.fleet.manager:
            raise CredentialCheckError("only the selected fleet manager may check its credentials")
        bound_runtime_release(destination.paths.package, generated=origin is not None)
        native_environment(destination.paths, current=release)
        # Pending authored edits do not replace the committed roster or alert scope.
        source_changed = _source_changed(release, destination)
        if destination.paths.runtime_bots.resolve() != destination.paths.runtime_bots:
            raise CredentialCheckError("fleet bot runtime is redirected")
        try:
            found = check(destination.paths, destination.fleet)
        except DeclarationsUnreadable as exc:
            # A bot whose declarations cannot be read is not one that needs nothing (#2968).
            raise CredentialCheckError(str(exc)) from exc
        except ResolverUnavailable as exc:
            # Nor is an unreadable level an empty one.
            raise CredentialCheckError(f"credential levels cannot be read: {exc}") from exc
        recorded = record(destination, found)
        _forget_old_state(root, destination.fleet.name)
        return CredentialCheckResult(destination.fleet.name, runtime_release_id(release), found, recorded,
                                     fleet_source_changed=source_changed, **runtime_provenance(release))
