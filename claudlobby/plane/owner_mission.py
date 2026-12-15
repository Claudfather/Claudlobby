"""Fleet-qualified owner access to the core mission operations."""
from dataclasses import asdict, dataclass

from .. import mission_edit
from ..activation_identity import read_current_identity_bindings
from ..active_config import resolve_active_context
from ..operation_context import bind_task_context
from .mission_request import FIELDS, valid_request
from .owner_access import AccessDenied
from .owner_action_authorization import ConnectedActionAuthorization, scope_binding
from .owner_action_binding import check_owner_binding
from .owner_actions import _opaque, _text
from .owner_service import (admitted_action, check_action_process, enrolled_action_process,
                            ssh_mission_recompose_process)
from .owner_source import inspect_source


@dataclass(frozen=True)
class _Scope:
    authority: str
    receipt_scope: str
    all_missions: bool

    def require_target(self, target):
        if not self.all_missions and target != mission_edit.ENGINEER:
            raise AccessDenied("mission_not_allowed")

    def fields(self):
        return {"authority": self.authority, "receipt_scope": self.receipt_scope}


class OwnerMission:
    actions = frozenset(FIELDS)

    def __init__(self, actions):
        self.root, self.package, self.access = actions.root, actions.package, actions.authorization

    def _scope(self, reader, room):
        check_action_process(self.root, self.package)
        host = inspect_source(self.root)
        self.access.authorize_read(reader.token, reader.principal, host_uid=host)
        bindings = read_current_identity_bindings(self.root, room, package=self.package)
        grant = self.access.authorize_mission(reader.token, reader.principal,
                                              host_uid=host, fleet_uid=bindings["fleet_uid"])
        selected = resolve_active_context(root=self.root, fleet=room, package=self.package)
        ctx = bind_task_context(selected, operator_alias=grant.actor_alias)
        if ctx.context.fleet.name != room:
            raise AccessDenied("mission_grant_changed")
        check_owner_binding(ctx, host=host, bindings=bindings, grant=grant, refusal="mission_grant_changed")
        binding = scope_binding(self.access, reader, host)
        receipt_identity = [asdict(grant.owner), grant.fleet_uid, grant.actor_uid]
        if binding is not None:
            workspace = binding["binding"]
            receipt_identity.append([workspace["issuer"], workspace["subject"], workspace["workspace_id"]])
        return _Scope(_opaque([asdict(grant), binding]), _opaque(receipt_identity), grant.all_missions)

    @admitted_action
    def perform(self, action, reader, payload):
        if not valid_request(action, payload):
            raise AccessDenied("invalid_action_body")
        room = payload["room"]
        _text(room)
        scope = self._scope(reader, room)
        target = mission_edit.mission_target(payload)
        scope.require_target(target)
        if action == "mission-read":
            value = mission_edit.read_mission(self.package, room, target=target)
            # Older clients always label an unqualified read as the engineer.
            if "target" not in payload or not scope.all_missions:
                value = {"mission": value["mission"]}
        elif action == "mission-preview":
            value = mission_edit.preview_mission(self.package, room, payload["mission"],
                                                 authority=scope.authority, target=target)
            # A team grant can name only that team's bots.
            bots = value["restart_bots"]
            value["restart_bots"] = [bot for bot in bots if bot.startswith(room + "/")]
            value["other_teams_affected"] = len(value["restart_bots"]) != len(bots)
        elif action == "mission-recompose":
            ssh_request = (isinstance(self.access, ConnectedActionAuthorization)
                           and ssh_mission_recompose_process(self.root, self.package))
            if not ssh_request and not enrolled_action_process(self.root, self.package):
                raise mission_edit.MissionError(
                    "Recompose requires the enrolled Plane owner service or a connected SSH session. "
                    "To use the CLI, stop this foreground server, then preview and recompose from the host.")
            value = mission_edit.recompose_mission(self.package, room, payload["mission"], payload["request_id"],
                payload["review"], authorize=lambda: self._scope(reader, room).authority,
                guard=self.access.mission_reservation, target=target)
        else:
            value = mission_edit.mission_status(self.package, room, payload["request_id"])
            scope.require_target(mission_edit.mission_target(value))
        return {"room": room, **scope.fields(), **value}

    @admitted_action
    def admit_response(self, reader, result):
        scope = self._scope(reader, result["room"])
        if any(result[key] != value for key, value in scope.fields().items()):
            raise AccessDenied("mission_grant_changed")
