"""Internal owner-to-message adapter, with no HTTP or runtime entry point.

The caller must verify the principal/session carrier before constructing a
VerifiedReader. This module does not trust browser claims, supply a verifier,
or establish CSRF/origin protection. Only locally granted ordinary messages
to bots in one exact fleet are supported; no reply, task mutation or retry API.
"""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

from ..active_config import resolve_active_context
from ..command_result import CommandFailure
from ..application_result import ApplicationOutcome
from ..phase_timing import phase
from ..application_messages import deliver_bound_message
from ..message_context import resolve_message_route
from ..message_payload import MessageBody
from ..message_observation import (MessageObservation as OwnerMessageObservation,
                                   MessageScopeMismatch, observe_message)
from ..operation_context import bind_task_context
from ..request_queries import read_request
from ..standalone.resources import PackageResources
from ..runtime_admission import mutation_admission
from .owner_service import admitted_action, check_action_process, action_runtime_identity, action_runtime_matches
from .ids import read_host_uid
from .owner_action_authorization import action_authorization
from .owner_access import AccessDenied, OwnerMessageGrant, VerifiedReader


class OwnerMessages:
    """Pin one installation; reauthorize every operation against host state.

    Requires an already registered human actor and an explicit local message
    grant. Never registers a browser-provided alias or falls back to the OS
    account. Revocation stops subsequent admission, not an in-flight effect.
    Instances and their results must not outlive a principal/workspace change
    in a future browser adapter. No constructor or method enables a service.
    """

    def __init__(self, root: Path, *, package: PackageResources, authorization):
        self.root = Path(root)
        if not self.root.is_absolute() or self.root.resolve(strict=True) != self.root:
            raise ValueError("owner messages require an explicit unredirected root")
        self.host_uid = read_host_uid(self.root / "state")
        self.package = package
        self.access = action_authorization(self.root, authorization)

    def _authorize(self, reader: VerifiedReader, fleet_uid: str,
                   expected_grant: OwnerMessageGrant) -> OwnerMessageGrant:
        if type(reader) is not VerifiedReader:
            raise AccessDenied("verified_reader_required")
        check_action_process(self.root, self.package)
        if read_host_uid(self.root / "state") != self.host_uid:
            raise AccessDenied("wrong_deployment")
        if type(expected_grant) is not OwnerMessageGrant:
            raise AccessDenied("expected_message_grant_required")
        grant = self.access.authorize_message(reader.token, reader.principal,
                                              host_uid=self.host_uid, fleet_uid=fleet_uid)
        if grant != expected_grant:
            raise AccessDenied("message_binding_changed")
        return grant

    def _bind(self, reader: VerifiedReader, fleet: str, fleet_uid: str,
              expected_grant: OwnerMessageGrant):
        grant = self._authorize(reader, fleet_uid, expected_grant)
        # Explicit fleet names only: None must not select an ambient/default fleet.
        if not isinstance(fleet, str) or not fleet:
            raise AccessDenied("fleet_required")
        selected = resolve_active_context(root=self.root, fleet=fleet, package=self.package)
        ctx = bind_task_context(selected, operator_alias=grant.actor_alias)
        if (ctx.host_uid != self.host_uid or ctx.fleet_uid != grant.fleet_uid
                or ctx.caller.uid != grant.actor_uid or ctx.caller.alias != grant.actor_alias
                or ctx.caller_fleet_uid is not None):
            raise AccessDenied("message_binding_changed")
        return grant, ctx

    @staticmethod
    def _target(ctx, recipient_uid: str) -> str:
        matches = [name for name, actor in ctx.bots.items() if actor.uid == recipient_uid]
        if len(matches) != 1:
            raise AccessDenied("recipient_not_in_fleet")
        return matches[0]

    @admitted_action
    def send(self, reader: VerifiedReader, **asked) -> ApplicationOutcome:
        """One ordinary send in an admission of its own (``_send``)."""
        return self._send(reader, **asked)

    @admitted_action
    def inspect(self, reader: VerifiedReader, **asked) -> OwnerMessageObservation:
        """Read an earlier send's proof in an admission of its own (``_inspect``)."""
        return self._inspect(reader, **asked)

    @admitted_action
    def send_and_inspect(self, reader: VerifiedReader, *, fleet: str, fleet_uid: str,
                         recipient_uid: str, request_id: str, text: str,
                         expected_grant: OwnerMessageGrant,
                         provenance: dict | None = None) -> OwnerMessageObservation:
        """Send, then read that send's proof, both inside this one admission.

        Each of the two still authorizes for itself, selectors included. What
        changes about the service between them is the next request's to see. A
        failure of either ends the admission with it: whoever then inspects the
        original request does so with ``inspect``, in an admission of its own.
        """
        original = dict(fleet=fleet, fleet_uid=fleet_uid, recipient_uid=recipient_uid,
                        request_id=request_id, expected_grant=expected_grant)
        self._send(reader, **original, text=text, provenance=provenance)
        with phase("inspect"):
            return self._inspect(reader, **original)

    def _send(self, reader: VerifiedReader, *, fleet: str, fleet_uid: str,
              recipient_uid: str, request_id: str, text: str,
              expected_grant: OwnerMessageGrant, provenance: dict | None = None) -> ApplicationOutcome:
        """Authorize one ordinary send; reuse canonical idempotency and proof.

        Exceptions may follow a committed/native effect. Keep the original
        request UUID and inspect it; never retry automatically with a new UUID.
        The shared workflow only returns success after receiver integrity proof.
        The caller supplies the grant bound to its action context. A later grant
        must not silently replace that expected principal/revision/actor binding.
        ``provenance`` is set only by the connected action path, from its checked
        session binding; a computer send leaves it None.
        """
        self._authorize(reader, fleet_uid, expected_grant)
        if not isinstance(request_id, str) or str(UUID(request_id)) != request_id:
            raise ValueError("canonical request UUID required")
        if not isinstance(text, str) or len(text) > 2000:
            raise ValueError("message requires at most 2000 characters")
        body = MessageBody.from_input(text)
        identity = action_runtime_identity(self.package)
        with mutation_admission(self.root, identity=identity) as release:
            with phase("route"):
                grant, ctx = self._bind(reader, fleet, fleet_uid, expected_grant)
                target = self._target(ctx, recipient_uid)
                route = resolve_message_route(target, root=self.root, fleet=ctx.context.fleet.name,
                                              package=self.package, caller_context=ctx)
            if (not action_runtime_matches(release, route) or route.host_uid != self.host_uid
                    or route.selected_fleet_uid != fleet_uid or route.peer_fleet_uid != fleet_uid
                    or route.caller != ctx.caller or route.peer.uid != recipient_uid):
                raise AccessDenied("message_route_changed")
            # Route lookup can take time. Admit again at the dispatch boundary;
            # the action thereafter may complete even if access is revoked.
            self._authorize(reader, fleet_uid, grant)
            try:
                result = deliver_bound_message(route, body=body, request_id=request_id,
                                                caller_context=ctx, require_durable_request=True,
                                                provenance=provenance)
            except CommandFailure:
                # An error can carry recorded outcome data after a native effect.
                # Withhold it too when the session or exact grant changed.
                self._authorize(reader, fleet_uid, grant)
                raise
            self._authorize(reader, fleet_uid, grant)
            return result

    def _inspect(self, reader: VerifiedReader, *, fleet: str, fleet_uid: str,
                 recipient_uid: str, request_id: str,
                 expected_grant: OwnerMessageGrant) -> OwnerMessageObservation:
        """Read the original request and receiver proof, with no native effect."""
        grant, ctx = self._bind(reader, fleet, fleet_uid, expected_grant)
        recipient = ctx.bots[self._target(ctx, recipient_uid)]
        retained = read_request(self.root, fleet_uid, request_id)
        try:
            observed = observe_message(ctx, retained, recipient, fleet_uid)
        except MessageScopeMismatch as exc:
            raise AccessDenied("request_scope_mismatch") from exc
        self._authorize(reader, fleet_uid, grant)
        return observed
