"""Operator-terminal presenter for local workspace consent.

The terminal passed in was opened by ``host_owner._terminal`` after its
operator-context check; this module performs no admission of its own and
must not be constructed around anything else.
"""

from dataclasses import asdict
from datetime import datetime, timezone
import io
import json

from ..command_result import CommandFailure
from ..plane.owner_consent import TrustedWorkspacePresenter

# Said for every approval at the terminal, whether it is about the owner, a team or a task.
CANCELLED = "that word was not typed, so this was cancelled"


def drop_typed_ahead(terminal):
    """An answer typed or pasted before its question was on screen answers nothing."""
    import termios

    try:
        fd = terminal.fileno()
    except io.UnsupportedOperation:  # a synthetic terminal, which has nothing waiting
        return
    try:
        termios.tcflush(fd, termios.TCIFLUSH)
    except termios.error as exc:
        raise OSError(*exc.args) from exc


def approve(terminal, word):
    try:
        drop_typed_ahead(terminal)
        terminal.write(f"Type {word} to continue: ")
        terminal.flush()
        # The whole line, so that the end of a long one is never the next answer.
        answer = terminal.readline(-1).strip()
    except OSError as exc:
        # Preserve the confirmation failure before the grant storage handler
        # sees it; a hung-up terminal is not an authority persistence outage.
        raise CommandFailure(
            "conflict", "owner confirmation did not complete; inspect owner status"
        ) from exc
    if answer != word:
        raise CommandFailure("conflict", CANCELLED)


class TerminalWorkspacePresenter(TrustedWorkspacePresenter):
    def __init__(self, terminal):
        self._terminal = terminal

    def approve_workspace(self, proposal):
        terminal = self._terminal
        a = proposal.attestation
        # JSON escapes terminal control characters, bidi controls and non-ASCII.
        terminal.write(
            "Previous workspace binding: "
            + json.dumps(
                {
                    "state": proposal.previous_state,
                    "binding": asdict(proposal.previous_binding)
                    if proposal.previous_binding
                    else None,
                },
                ensure_ascii=True,
            )
            + "\n"
        )
        terminal.write(
            "Verified proposal metadata (compare with your intended workspace):\n"
        )
        terminal.write(
            json.dumps(
                {
                    "issuer": a.issuer,
                    "app_user_id": a.subject,
                    "workspace_id": a.workspace_id,
                    "operational_origin": a.operational_origin,
                },
                ensure_ascii=True,
            )
            + "\n"
        )
        terminal.write(
            "Expires: "
            + datetime.fromtimestamp(proposal.expires_at, timezone.utc).isoformat()
            + "\n"
        )
        terminal.write(
            "This binds one workspace locally; it issues no session or fleet action grant.\n"
        )
        approve(terminal, "BIND-WORKSPACE")
        return proposal
