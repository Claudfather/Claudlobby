"""Claude's sign-in over the link run's own line.

The person's yes begins one sign-in, and the run stays open for it: it sends Claude's link, takes the code and
answers ``claude_linked``. No session takes part. Whoever may sign in as this computer's account can do this; the
run doesn't check which person is on the line. The yes is for the owner and the workspace link its card named: they
are read again before the sign-in begins, before a code is handed over and before the sign-in is saved
(``LinkStore.stands``).

The states the run sends: ``signin_starting``; ``signin_waiting`` with Claude's ``url`` and ``expires_at``, the last
moment for a code; ``signin_checking`` once a code was sent; ``signin_code_refused`` with a ``reason`` (the run goes
on); and ``signin_ended`` with a ``reason``, when ``new_code`` may begin another try under the same yes. The page
sends ``submit_code``, ``new_code`` and ``cancel``. A code is never sent back, in no state and no refusal.

Only ``cancel`` is the person's Stop. A line that breaks, a signal or an output nobody reads ends a sign-in that has
no code yet. After a code the run stops listening and stays until the sign-in is saved or refused
(``provider_signin.FINISH_SECONDS``).
"""
from __future__ import annotations

import threading
import time
from uuid import uuid4

from .owner_stdio import IDLE_SECONDS, StdioRefused, _deferred_stops

#: How long the sign-in of another run, which this run's yes ended, has to stop: its worker sees it within a
#: moment and stops its Claude within 4 seconds.
OTHER_RUN_SECONDS = 15
#: The same state is sent again after this long, so the line is never silent for as long as a page waits.
AGAIN_SECONDS = IDLE_SECONDS / 2
#: How often the run looks at its sign-in between two lines of the page.
LOOK_SECONDS = 0.25


class _Said:
    """The states sent to the page: each when it changes, and again before the line looks dead."""

    def __init__(self, consent):
        self._consent, self._last, self._at = consent, None, 0.0

    def __call__(self, state, **data):
        if (state, data) != self._last or time.monotonic() - self._at >= AGAIN_SECONDS:
            self._consent.state(state, **data)
            self._last, self._at = (state, data), time.monotonic()


def _refused(exc):
    """The word for an admission that refused: ``busy`` for an update, else the refusal's own."""
    from ..installation import InstallationError
    from ..plane.owner_access import AccessDenied
    if isinstance(exc, InstallationError):
        return StdioRefused("busy")
    code = exc.code if isinstance(exc, AccessDenied) else "unavailable"
    # Another run's yes ended this sign-in, and its own is the current one already.
    return StdioRefused("continued_elsewhere" if code == "signin_original_attempt_required" else code)


def _begin(consent, links, signin, approval, say, stopped):
    """Begin the first try, once the sign-in that the yes ended has stopped; its attempt ID."""
    from ..plane.provider_signin import signin_running
    ends = time.monotonic() + OTHER_RUN_SECONDS
    say("signin_starting")
    while signin_running(links.access.root):
        if stopped.is_set():
            raise StdioRefused("disconnected")
        if time.monotonic() >= ends:
            raise StdioRefused("signin_unconfirmed")
        consent.signin_line(LOOK_SECONDS)  # nothing to take yet; a cancel or a broken line ends the run
    attempt = str(uuid4())
    signin.begin(None, approval, attempt)
    return attempt


def _stop_was_sent(consent):
    """Did the page send a Stop before its line broke?"""
    try:
        while consent.signin_line(0) is not None:
            pass
    except StdioRefused as exc:
        return exc.code == "cancelled"
    return False


def _stop(signin, approval, attempt):
    """The person's Stop: the run's result when the sign-in was saved before it, else the refusal."""
    signin.stop()
    now = signin.outcome(approval, attempt)
    if now["state"] == "connected":
        return {"state": "claude_linked", "generation": approval.generation}
    raise StdioRefused("cancelled", data={"code_sent": now["code_sent"]}) from None


def sign_in(consent, links, approval):
    """Run the sign-in ``approval`` (``LinkApproval.over_run``) stands for; the run's result, or a refusal."""
    from ..installation import InstallationError
    from ..plane.owner_access import AccessDenied, AccessUnavailable
    from ..plane.provider_signin import _TERMINAL, ProviderSignin
    refusals = (AccessDenied, AccessUnavailable, InstallationError, OSError)
    signin, say, stopped = ProviderSignin(links), _Said(consent), threading.Event()
    sent = False  # a code was taken in this try: from here a broken line stops nothing
    alone = False  # and the line is gone, so the run only waits for the end
    with _deferred_stops(stopped):
        try:
            attempt = _begin(consent, links, signin, approval, say, stopped)
            while True:
                if stopped.is_set() and not alone:
                    if not sent:
                        raise StdioRefused("disconnected")
                    alone = True
                    if _stop_was_sent(consent):
                        return _stop(signin, approval, attempt)
                # Before a code this run asks again whether it may go on; after one the sign-in's own worker does.
                now = signin.outcome(approval, attempt) if sent else signin.status(None, approval, attempt)
                if now["state"] == "connected":
                    return {"state": "claude_linked", "generation": approval.generation}
                if now["state"] in _TERMINAL and (alone or now.get("retryable") is not True):
                    if sent and not now["code_sent"]:
                        signin._admit(None, approval)  # stopped before the code was handed over: this says why
                    raise StdioRefused(now["reason"], data={"code_sent": sent and now["code_sent"]})
                if alone:
                    time.sleep(LOOK_SECONDS)
                    continue
                try:
                    if now["state"] in _TERMINAL:
                        say("signin_ended", reason=now["reason"])
                    elif sent:
                        say("signin_checking")
                    elif "url" in now:
                        say("signin_waiting", url=now["url"], expires_at=now["expires_at"])
                    else:
                        say("signin_starting")
                    line = consent.signin_line(LOOK_SECONDS)
                    if line is None:
                        continue
                    if line["type"] == "submit_code":
                        try:
                            if sent:
                                raise AccessDenied("signin_code_unavailable")
                            signin.code(None, approval, attempt, line["code"])
                            sent = True
                        except AccessDenied as exc:
                            if exc.code not in ("signin_code_unavailable", "signin_code_invalid"):
                                raise
                            say("signin_code_refused", reason=exc.code)
                    elif now["state"] in _TERMINAL:  # new_code; pressed at another moment it changes nothing
                        attempt, sent = str(uuid4()), False
                        signin.begin(None, approval, attempt)
                except StdioRefused as exc:
                    if exc.code != "cancelled" and not sent:
                        raise
                    alone = True
                    if exc.code == "cancelled" or _stop_was_sent(consent):
                        return _stop(signin, approval, attempt)
        except refusals as exc:
            raise _refused(exc) from None
        finally:
            signin.shutdown()  # before a code this ends the sign-in; after its end it changes nothing
