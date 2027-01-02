"""Frozen routes for generated bots and already-bound local human callers.

The public operation holds runtime admission. This resolver reads committed
configuration and identities, never Plane, bot.conf or mutable authoring. It authorizes no send and makes no receiver-readiness claim.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
import re

from .active_config import resolve_active_context, runtime_read_stamp
from .activation_identity import read_current_identity_bindings
from .activation_state import ActivationError
from .context import Context
from .message_transport import TransportDestination
from .operation_context import bind_task_context, caller_session_uid, resolve_operation_scope
from .request_receipts import MessageRouteBinding, NativeDestination, RecordedReplyBinding, same_native_route
from .standalone.resources import PackageResources
from .supervision import build_supervision_spec
from .task_operations import TaskActor, TaskOperationContext


class MessageContextError(ValueError):
    """The generated origin or exact active destination cannot be bound."""


@dataclass(frozen=True)
class MessageRoute:
    origin: Context | None
    selected: Context
    peer_context: Context
    activation_id: str | None
    plan_id: str | None
    release_id: str | None
    host_uid: str
    caller_fleet_uid: str | None
    selected_fleet_uid: str
    peer_fleet_uid: str
    caller: TaskActor
    peer: TaskActor
    manager: TaskActor
    peer_destination: TransportDestination
    manager_destination: TransportDestination
    revision: str | None = None
    config_fingerprint: str | None = None
    session_uid: str | None = None

    def receipt_binding(self) -> MessageRouteBinding:
        """Retain the route's historical targets before recording or transport."""
        return MessageRouteBinding(
            activation_id=self.activation_id, plan_id=self.plan_id,
            release_id=self.release_id, revision=self.revision, config_fingerprint=self.config_fingerprint,
            caller_fleet_uid=self.caller_fleet_uid,
            peer_fleet_uid=self.peer_fleet_uid, caller_alias=self.caller.alias,
            recipient_alias=self.peer.alias, manager_uid=self.manager.uid,
            manager_alias=self.manager.alias,
            peer_destination=_native_destination(self.peer_destination),
            manager_destination=_native_destination(self.manager_destination),
        )


def _native_destination(destination: TransportDestination) -> NativeDestination:
    """Serialize a validated native target without checking its later existence."""
    return NativeDestination(str(destination.root), destination.fleet,
                             destination.socket, destination.session,
                             str(destination.tmux_tmpdir), destination.agent_cli)


def _parts(target: str, selected_fleet: str) -> tuple[str, str]:
    if not isinstance(target, str):
        raise MessageContextError("message target must name a declared bot")
    parts = target.split("/")
    if len(parts) == 1:
        fleet, bot = selected_fleet, parts[0]
    elif len(parts) == 2:
        fleet, bot = parts
    else:
        raise MessageContextError("message target must be BOT or FLEET/BOT")
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in (fleet, bot)):
        raise MessageContextError("message target must be a literal fleet and bot")
    return fleet, bot


def _transport(context: Context, bot_id: str) -> TransportDestination:
    spec = build_supervision_spec(context.fleet.bots[bot_id], context.fleet, context.paths)
    if spec.bot_dir.name != bot_id or "TMUX_TMPDIR" not in spec.environment:
        raise MessageContextError("frozen supervision target is incomplete")
    return TransportDestination(context.paths.root, context.fleet.name, spec.label,
                                spec.bot_dir.name, Path(spec.environment["TMUX_TMPDIR"]),
                                context.fleet.bots[bot_id].agent_cli)


def matches_retained_operator_route(destination, stamp, view):
    """Check a historical target from one publication without granting action authority."""
    route = view.route
    if not isinstance(route, MessageRouteBinding) or route.caller_fleet_uid is not None:
        return False
    from .directory import published_directory

    # Load the selected and peer contexts from one snapshot, including local
    # cross-fleet sends. The remote reader separately requires the same fleet.
    name = destination.fleet.name
    peer_name, bot = _parts(route.recipient_alias.removeprefix("bot:"), name)
    published = published_directory(destination.paths.root)
    if published.stamp != stamp:
        return False
    contexts = {ctx.fleet.name: ctx for ctx in published.contexts}
    selected = contexts.get(name)
    peer = contexts.get(peer_name)
    if not selected or not peer or bot not in peer.fleet.bots:
        return False
    ids = published.snapshot["identities"]
    if not ids or ids["host_uid"] != view.host_uid:
        return False
    source = ids["fleets"][name]
    target = ids["fleets"][peer_name]
    manager = selected.fleet.manager
    now = replace(route, manager_uid=source["manager_uid"], manager_alias=f"bot:{name}/{manager}",
                  manager_destination=_native_destination(_transport(selected, manager)),
                  peer_fleet_uid=target["fleet_uid"], recipient_alias=f"bot:{peer_name}/{bot}",
                  peer_destination=_native_destination(_transport(peer, bot)))
    matches = (source["fleet_uid"] == view.fleet_uid and target["bots"][bot] == view.recipient_uid
               and same_native_route(route, now, view.operation))
    published.check()
    return matches


def _current_selection(paths):
    stamp = runtime_read_stamp(paths.root, package=paths.package)
    if stamp is None:
        raise ActivationError("host has no active configuration")
    if stamp.kind == "git":
        return {"activation_id": None, "plan_id": None, "release_id": None,
                "revision": stamp.source_revision,
                "config_fingerprint": stamp.config_fingerprint}
    return {**stamp.selection, "revision": None, "config_fingerprint": None}


def resolve_message_route(target: str, *, root: Path | None = None, fleet: str | None = None,
                          package: PackageResources | None = None,
                          caller_context: TaskOperationContext | None = None) -> MessageRoute:
    """Resolve one exact bot and the selected fleet manager without Plane.

    A human caller must already be bound by the operation identity owner under
    runtime admission. Explicit destination selectors never replace a generated
    origin. Returned IDs and native targets are observations to freeze before
    any recording or transport.
    """
    selected, origin = resolve_operation_scope(root=root, fleet=fleet, package=package)
    return _route(target, selected, origin, caller_context,
                  session_uid=caller_session_uid(origin=origin) if origin is not None else None)


def resolve_held_route(frozen: MessageRouteBinding, *, root: Path, package: PackageResources,
                       selected_fleet: str, sender_fleet: str | None, sender_bot: str | None,
                       human_alias: str | None, operation: str | None = None) -> MessageRoute:
    """Resolve again the route of a message held while its recipient restarted for an update.

    The sender is the one the held request recorded, not this process's environment, so
    the result must name every party and native target the request froze; anything else
    refuses, but for another lead where the request's ``operation`` allows it
    (same_native_route). It authorizes nothing the original send had not.
    """
    selected = resolve_active_context(root=root, fleet=selected_fleet, package=package)
    if sender_bot is not None:
        origin = resolve_active_context(root=root, fleet=sender_fleet, bot=sender_bot, package=package)
        caller_context = None
    else:
        origin, caller_context = None, bind_task_context(selected, operator_alias=human_alias)
    target = frozen.recipient_alias.removeprefix("bot:")
    # The updater has no session of its own to attribute to the recorded sender.
    route = _route(target, selected, origin, caller_context, session_uid=None)
    if not same_native_route(frozen, route.receipt_binding(), operation):
        raise MessageContextError("held message route differs from its frozen request")
    return route


def _route(target: str, selected: Context, origin: Context | None,
           caller_context: TaskOperationContext | None, *, session_uid: str | None) -> MessageRoute:
    if origin is None:
        if (not isinstance(caller_context, TaskOperationContext)
                or not caller_context.caller.alias.startswith("human:")
                or caller_context.caller_fleet_uid is not None
                or caller_context.context.fleet.name != selected.fleet.name
                or caller_context.root != selected.paths.root
                or caller_context.context.paths.package != selected.paths.package):
            raise MessageContextError("local human messaging requires a bound selected caller")
    elif (origin.bot_id is None or caller_context is not None):
        raise MessageContextError("generated messaging requires its own caller origin")
    if origin is not None and (origin.paths.root != selected.paths.root
                               or origin.paths.package != selected.paths.package):
        raise MessageContextError("generated caller and selected fleet belong to different hosts")
    fleet_name, bot_id = _parts(target, selected.fleet.name)
    peer = (selected if fleet_name == selected.fleet.name else
            resolve_active_context(root=selected.paths.root, fleet=fleet_name,
                                   package=selected.paths.package))
    if peer.paths.root != selected.paths.root or peer.paths.package != selected.paths.package:
        raise MessageContextError("message target belongs to another host or package")
    if bot_id not in peer.fleet.bots:
        raise MessageContextError(f"bot {bot_id!r} is not in active fleet {fleet_name!r}")
    selection = _current_selection(selected.paths)

    contexts = {context.fleet.name: context for context in (origin, selected, peer) if context is not None}
    bindings = {}
    for name, context in contexts.items():
        item = read_current_identity_bindings(context.paths.root, name,
                                               package=context.paths.package)
        if item["manager"] != context.fleet.manager or set(item["bots"]) != set(context.fleet.bots):
            raise MessageContextError(f"active identity bindings differ from frozen fleet {name}")
        bindings[name] = item
    if (len({item["host_uid"] for item in bindings.values()}) != 1
            or _current_selection(selected.paths) != selection):
        raise MessageContextError("active host selection changed during message resolution")

    source_ids = bindings[origin.fleet.name] if origin is not None else bindings[selected.fleet.name]
    selected_ids = bindings[selected.fleet.name]
    peer_ids = bindings[peer.fleet.name]
    if origin is None:
        if (caller_context.host_uid != source_ids["host_uid"]
                or caller_context.fleet_uid != selected_ids["fleet_uid"]):
            raise MessageContextError("bound local human differs from selected host or fleet")
        caller = caller_context.caller
        caller_fleet_uid = None
    else:
        caller = TaskActor(source_ids["bots"][origin.bot_id],
                           f"bot:{origin.fleet.name}/{origin.bot_id}")
        caller_fleet_uid = source_ids["fleet_uid"]
    recipient = TaskActor(peer_ids["bots"][bot_id], f"bot:{fleet_name}/{bot_id}")
    manager_id = selected.fleet.manager
    manager = TaskActor(selected_ids["manager_uid"],
                        f"bot:{selected.fleet.name}/{manager_id}")
    return MessageRoute(origin, selected, peer, selection["activation_id"],
                        selection["plan_id"], selection["release_id"],
                        source_ids["host_uid"], caller_fleet_uid,
                        selected_ids["fleet_uid"], peer_ids["fleet_uid"], caller,
                        recipient, manager, _transport(peer, bot_id),
                        _transport(selected, manager_id), selection["revision"], selection["config_fingerprint"],
                        session_uid=session_uid)


@dataclass(frozen=True)
class HumanReplyRoute:
    """A generated bot answering its recorded human sender (#2068). There is no
    native destination, so nothing on this route is sent, only recorded."""

    origin: Context
    selected: Context
    activation_id: str | None
    plan_id: str | None
    release_id: str | None
    host_uid: str
    caller_fleet_uid: str
    selected_fleet_uid: str
    caller: TaskActor
    peer: TaskActor
    revision: str | None = None
    config_fingerprint: str | None = None
    session_uid: str | None = None

    def receipt_binding(self, parent_message_id: str) -> RecordedReplyBinding:
        return RecordedReplyBinding(
            activation_id=self.activation_id, plan_id=self.plan_id,
            release_id=self.release_id, revision=self.revision, config_fingerprint=self.config_fingerprint,
            caller_fleet_uid=self.caller_fleet_uid,
            caller_alias=self.caller.alias, recipient_alias=self.peer.alias,
            parent_message_id=parent_message_id)


def resolve_human_reply_route(sender: TaskActor, *, root: Path | None = None,
                              fleet: str | None = None,
                              package: PackageResources | None = None) -> HumanReplyRoute:
    """Freeze a generated bot's answer to the recorded human `sender`, without Plane.

    Only a generated bot answers, inside its own fleet. The human is the
    parent's recorded sender, never a target the caller names, so `message
    send` to a human stays refused.
    """
    selected, origin = resolve_operation_scope(root=root, fleet=fleet, package=package)
    if origin is None or origin.bot_id is None:
        raise MessageContextError("only a generated bot answers a human sender")
    if (origin.paths.root != selected.paths.root or origin.paths.package != selected.paths.package
            or origin.fleet.name != selected.fleet.name):
        raise MessageContextError("a reply to a human stays in the caller's own fleet")
    if (not isinstance(sender, TaskActor) or not isinstance(sender.alias, str)
            or not re.fullmatch(r"human:[^\s:/]+", sender.alias)):
        raise MessageContextError("reply recipient is not a recorded human sender")
    selection = _current_selection(selected.paths)
    ids = read_current_identity_bindings(selected.paths.root, selected.fleet.name,
                                          package=selected.paths.package)
    if (ids["manager"] != selected.fleet.manager or set(ids["bots"]) != set(selected.fleet.bots)
            or origin.bot_id not in ids["bots"]):
        raise MessageContextError(f"active identity bindings differ from frozen fleet {selected.fleet.name}")
    if _current_selection(selected.paths) != selection:
        raise MessageContextError("active host selection changed during message resolution")
    caller = TaskActor(ids["bots"][origin.bot_id], f"bot:{origin.fleet.name}/{origin.bot_id}")
    return HumanReplyRoute(origin, selected, selection["activation_id"], selection["plan_id"],
                           selection["release_id"], ids["host_uid"], ids["fleet_uid"],
                           ids["fleet_uid"], caller, sender, selection["revision"], selection["config_fingerprint"],
                           session_uid=caller_session_uid(origin=origin))


class OwnerNotReady(MessageContextError):
    """No person may message this team yet: its start's finish has not let them (or cannot be read yet)."""


class NotGoallessStart(MessageContextError):
    """This team was not started from the workspace with no goal, so its lead has no opening."""


class AlreadyOpened(MessageContextError):
    """This team's lead already opened with its person (recorded beside the team's start)."""


@dataclass(frozen=True)
class TeamOpening:
    """What a lead's opening rests on, read from the owner's records: the team start it greets for
    (``start_request_id``), the team and lead the start's finish recorded, and the person it let in."""

    start_request_id: str
    fleet_uid: str
    lead_uid: str | None
    person: TaskActor


def team_person(root: Path, fleet_uid: str) -> TaskActor | None:
    """The person who holds ``fleet_uid``'s message grant under the active paired owner (the name a
    team start's finish recorded), or None. Reads the owner's access database only."""
    from .plane.owner_access import AccessDenied, AccessUnavailable, OwnerAccess
    try:
        owner, grants = OwnerAccess(root).local_status()
    except (AccessDenied, AccessUnavailable, OSError, ValueError):
        return None
    if owner is None or not owner.active:
        return None
    held = next((grant for grant in grants if grant.fleet_uid == fleet_uid), None)
    if held is None or not re.fullmatch(r"human:[^\s:/]+", held.actor_alias):
        return None
    return TaskActor(held.actor_uid, held.actor_alias)


def team_opening(root: Path, fleet: str) -> TeamOpening:
    """The opening team ``fleet``'s lead may send, from the owner's records only.

    ``NotGoallessStart`` unless the team's newest start here carried no goal; ``AlreadyOpened`` once
    its opening is recorded beside that start; ``OwnerNotReady`` until the start's finish let a person
    message the team and that person still holds the team's message grant."""
    import sqlite3
    from .plane import team_start
    from .plane.owner_access import AccessDenied, AccessUnavailable, OwnerAccess
    try:
        start = team_start.goalless_start(OwnerAccess(root), fleet)
    except (AccessDenied, AccessUnavailable, OSError, ValueError, sqlite3.Error) as exc:
        raise OwnerNotReady("the team's start cannot be read yet") from exc
    if start is None:
        raise NotGoallessStart("only the lead of a team started with no goal opens with its person")
    if start["opening"] is not None:
        raise AlreadyOpened("this team's lead already opened with its person")
    messages = start["messages"] if isinstance(start["messages"], dict) else {}
    if messages.get("state") != "allowed" or not isinstance(messages.get("fleet_uid"), str):
        raise OwnerNotReady("no person can message this team yet")
    person = team_person(root, messages["fleet_uid"])
    if person is None or (person.uid, person.alias) != (messages.get("actor_uid"), messages.get("alias")):
        raise OwnerNotReady("no person can message this team yet")
    return TeamOpening(start["request_id"], messages["fleet_uid"], messages.get("lead_uid"), person)


def resolve_owner_opening_route(*, root: Path | None = None, fleet: str | None = None,
                                package: PackageResources | None = None) -> tuple[HumanReplyRoute, TeamOpening]:
    """Freeze a team lead's one opening message to its person, without Plane (``message open``).

    Only the generated manager of its own fleet, run from its own runtime (``BOT_DIR`` and
    ``FLEET_ROOT`` both present and the lead's own: a provenance check, not authentication), and only
    for a team whose start here carried no goal and let a person message it (``team_opening``). The
    recipient is that person, whom core reads: never a target the caller names, so `message send` to a
    human stays refused.
    """
    import os
    selected, origin = resolve_operation_scope(root=root, fleet=fleet, package=package)
    if origin is None or origin.bot_id is None:
        raise MessageContextError("only a generated bot opens with its team's person")
    if (origin.paths.root != selected.paths.root or origin.paths.package != selected.paths.package
            or origin.fleet.name != selected.fleet.name):
        raise MessageContextError("an opening stays in the caller's own fleet")
    if origin.bot_id != selected.fleet.manager:
        raise MessageContextError("only the team's lead opens with its person")
    # resolve_operation_scope checks BOT_DIR and FLEET_ROOT only when they are set: here both must be.
    for key, expected in (("BOT_DIR", origin.paths.bot_runtime(origin.bot_id)),
                          ("FLEET_ROOT", origin.paths.fleet_config_dir)):
        declared = os.environ.get(key, "").strip()
        if not declared or Path(declared).expanduser().resolve() != expected.resolve() or not expected.is_dir():
            raise MessageContextError("an opening runs only from its lead's own runtime")
    selection = _current_selection(selected.paths)
    ids = read_current_identity_bindings(selected.paths.root, selected.fleet.name,
                                          package=selected.paths.package)
    if (ids["manager"] != selected.fleet.manager or set(ids["bots"]) != set(selected.fleet.bots)
            or origin.bot_id not in ids["bots"]):
        raise MessageContextError(f"active identity bindings differ from frozen fleet {selected.fleet.name}")
    opening = team_opening(selected.paths.root, selected.fleet.name)
    caller = TaskActor(ids["bots"][origin.bot_id], f"bot:{origin.fleet.name}/{origin.bot_id}")
    if opening.fleet_uid != ids["fleet_uid"]:
        raise MessageContextError("the team's start names another team")
    if opening.lead_uid != caller.uid:  # one that leads since then: its first prompt knows this answer
        raise NotGoallessStart("only the bot that led the team at its start opens with its person")
    if _current_selection(selected.paths) != selection:
        raise MessageContextError("active host selection changed during message resolution")
    route = HumanReplyRoute(origin, selected, selection["activation_id"], selection["plan_id"],
                            selection["release_id"], ids["host_uid"], ids["fleet_uid"],
                            ids["fleet_uid"], caller, opening.person, selection["revision"],
                            selection["config_fingerprint"], session_uid=caller_session_uid(origin=origin))
    return route, opening
