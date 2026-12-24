"""Which teams the connected person may write to from the website, and under which name: what ``host owner connect`` reads
and stores for its last question. ``host owner allow-messages`` stores the same for one team.

A permission belongs to one owner grant, one team and one name, and is for ordinary messages only. ``connect`` and
``disconnect`` end it with the connection; ``host owner revoke-messages`` ends it alone.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from types import SimpleNamespace

from ..owner_address import AddressRefused
from ..plane.owner_access import AccessDenied


_PLAINLY = {"release_mismatch": "This computer was updated meanwhile.",
            "unavailable": "This computer's records can't be read or written now."}


@contextmanager
def _in_words():
    """What refuses here says why itself. A connection that something else changed is told by ``connect``."""
    from ..command_result import CommandFailure
    from .host_owner import _grant_errors
    try:
        with _grant_errors("message"):
            yield
    except CommandFailure as exc:
        said = exc.error.message
        raise AddressRefused(_PLAINLY.get(exc.error.code, f"{said[:1].upper()}{said[1:]}.")) from exc
    except AccessDenied:
        raise
    except ValueError as exc:  # a configuration or an installation that can't be read
        raise AddressRefused("This computer's setup can't be read now.") from exc


def stands(store, connection) -> None:
    """Refuses unless ``connection``, its pairing and its website account, is still the one that is stored."""
    if store.replacement().connection() != connection:
        raise AccessDenied("connection_changed")


def names(store, connection, teams) -> dict[str, str | None]:
    """Each team with the name under which the person of ``connection`` may write to it, or None."""
    from ..activation_identity import read_current_identity_bindings
    held = {grant.fleet_uid: grant.actor_alias.removeprefix("human:") for grant in store.local_status()[1]}
    stands(store, connection)
    with _in_words():
        return {team: held.get(read_current_identity_bindings(store.root, team)["fleet_uid"]) for team in teams}


def refused(name: str) -> bool:
    """Whether this can't be a person's name in a team: its form, or a role's name."""
    from ..operation_context import sender_alias_refusal
    return sender_alias_refusal("human:" + name) is not None


def known(store, name: str) -> str | None:
    """Who has this name in the records here: ``person``, ``other`` (a bot), or nobody."""
    from ..plane.db import connect_ro, db_file
    from ..plane.identity import aliases_of_kind
    from ..plane.inventory import short_alias
    from ..plane.schema_state import require_current_schema
    with _in_words(), closing(connect_ro(db_file(store.root))) as conn:
        conn.execute("BEGIN")
        require_current_schema(conn)
        has = {alias for alias in aliases_of_kind(conn, "actor") if short_alias(alias) == name}
    return None if not has else "person" if has == {"human:" + name} else "other"


def allow(store, connection, team: str, name: str) -> None:
    """After the person's yes: let the person of ``connection`` write to ``team`` as ``name``, which is recorded if it
    is new."""
    from ..context import resolve_paths
    from ..runtime_admission import RuntimeIdentity, mutation_admission
    from .host_owner import _approved_action_context, _grant_preview, _register_actor
    alias = "human:" + name
    with _in_words():
        paths = resolve_paths(root=store.root)
        with mutation_admission(paths.root, identity=RuntimeIdentity.current()) as release:
            preview = _grant_preview(paths, store, team, alias, release)
        stands(store, connection)
        if preview["actor_uid"] is None:
            preview = _register_actor(paths, store, team, alias, preview)
        with mutation_admission(paths.root, identity=RuntimeIdentity.current(),
                                expected_release=preview.get("release")) as release:
            ctx = _approved_action_context(SimpleNamespace(target_fleet=team, actor=alias), paths, store, preview, release)
            stands(store, connection)
            store.allow_messages(expected_owner=connection.owner, fleet_uid=ctx.fleet_uid, actor_uid=ctx.caller.uid,
                                 actor_alias=ctx.caller.alias)
