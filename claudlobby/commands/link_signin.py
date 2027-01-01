"""Claude's sign-in over the link run's own line.

The person's yes begins one sign-in, and the run stays open for it: it sends Claude's link, takes the code and
answers ``claude_linked``. The lines and what each means are in documentation/architecture/website-boundary.md,
"A sign-in over the run itself". No session takes part, and the run doesn't check which person is on the line.

What holds here:

- The owner and the link are read again before the sign-in begins, before a code is handed over and before the
  sign-in is saved (``LinkStore.stands``).
- A code is never sent back, in no state and no refusal.
- Only ``cancel`` is the person's Stop. A line that breaks, a signal or an output nobody reads ends a sign-in that
  has no code yet. After a code they end nothing: the run says no more states, still listens for a Stop as long as
  the line can be read, and stays until the sign-in is saved or refused (``provider_signin.FINISH_SECONDS``).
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
#: How many codes a run refuses; the next one ends it. So the line's own limit never swallows the run's result.
REFUSED_CODES = 20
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
    from ..standalone.installation import InstallationError
    from ..plane.owner_access import AccessDenied
    if isinstance(exc, InstallationError):
        return StdioRefused("busy")
    code = exc.code if isinstance(exc, AccessDenied) else "unavailable"
    # Another run's yes ended this sign-in, and its own is the current one already.
    return StdioRefused("continued_elsewhere" if code == "signin_original_attempt_required" else code)


class _SignIn:
    """One run's sign-in: its tries under one yes, one after the other."""

    def __init__(self, consent, links, approval):
        from ..plane.provider_signin import ProviderSignin
        self.consent, self.links, self.approval = consent, links, approval
        self.signin, self.say, self.stopped = ProviderSignin(links), _Said(consent), threading.Event()
        self.attempt = None
        self.sent = False  # a code was taken in this try: from here a broken line stops nothing
        self.alone = False  # and nobody hears the run any more, so it only waits for the end
        self.deaf = False  # nor can it hear a Stop
        self.refusals = 0

    def code_sent(self):
        """Was Claude given a code? None when that can't be read."""
        from ..plane.owner_access import AccessDenied, AccessUnavailable
        if not self.sent:
            return False
        try:
            return self.signin.outcome(self.approval, self.attempt)["code_sent"]
        except (AccessDenied, AccessUnavailable, OSError):
            return None

    def linked(self):
        return {"state": "claude_linked", "generation": self.approval.generation}

    def begin(self):
        self.attempt, self.sent = str(uuid4()), False
        self.signin.begin(None, self.approval, self.attempt)

    def first(self):
        """Begin the first try, once the sign-in that the yes ended has stopped."""
        from ..plane.provider_signin import signin_running
        ends = time.monotonic() + OTHER_RUN_SECONDS
        self.say("signin_starting")
        while signin_running(self.links.access.root):
            if self.stopped.is_set():
                raise StdioRefused("disconnected")
            if time.monotonic() >= ends:
                raise StdioRefused("signin_unconfirmed")
            self.consent.signin_line(LOOK_SECONDS)  # nothing to take yet; a cancel or a broken line ends the run
        self.begin()

    def stop(self):
        """The person's Stop: the run's result when the sign-in was saved before it, else the refusal."""
        self.signin.stop()
        if self.signin.outcome(self.approval, self.attempt)["state"] == "connected":
            return self.linked()
        raise StdioRefused("cancelled")

    def tell(self, now, ended):
        if ended:
            self.say("signin_ended", reason=now["reason"])
        elif self.sent:
            self.say("signin_checking")
        elif "url" in now:
            self.say("signin_waiting", url=now["url"], expires_at=now["expires_at"])
        else:
            self.say("signin_starting")

    def take(self, code):
        """Hand a code to the sign-in, or say why not."""
        from ..plane.owner_access import AccessDenied
        reason = "signin_code_unavailable"
        if not self.sent:
            try:
                self.signin.code(None, self.approval, self.attempt, code)
                self.sent = True
                return
            except AccessDenied as exc:
                if exc.code not in ("signin_code_unavailable", "signin_code_invalid"):
                    raise
                reason = exc.code
        self.refusals += 1
        if self.refusals <= REFUSED_CODES:
            self.say("signin_code_refused", reason=reason)
        elif not self.sent:
            raise StdioRefused("too_many_codes")

    def run(self):
        from ..plane.provider_signin import _TERMINAL
        self.first()
        while True:
            if self.stopped.is_set():
                if not self.sent:
                    raise StdioRefused("disconnected")
                self.alone = True
            # Before a code this run asks again whether it may go on; after one the sign-in's own worker does.
            now = (self.signin.outcome(self.approval, self.attempt) if self.sent
                   else self.signin.status(None, self.approval, self.attempt))
            ended = now["state"] in _TERMINAL
            if now["state"] == "connected":
                return self.linked()
            if ended and (self.alone or now.get("retryable") is not True):
                if self.sent and not now["code_sent"]:
                    self.signin._admit(None, self.approval)  # stopped before the code was handed over: this says why
                raise StdioRefused(now["reason"])
            if self.deaf:
                time.sleep(LOOK_SECONDS)
                continue
            try:
                if not self.alone:
                    self.tell(now, ended)
                line = self.consent.signin_line(LOOK_SECONDS)
                if line is None or self.alone:
                    continue
                if line["type"] == "submit_code":
                    self.take(line["code"])
                elif ended:  # new_code; pressed at another moment it changes nothing
                    self.begin()
            except StdioRefused as exc:
                if exc.code == "cancelled":
                    return self.stop()
                if not self.sent:
                    raise
                # The output is gone first, then the line itself: what was sent before it broke is still read.
                self.alone, self.deaf = True, exc.code not in ("output_unavailable", "output_limit")


def sign_in(consent, links, approval):
    """Run the sign-in ``approval`` (``LinkApproval.over_run``) stands for; the run's result, or a refusal that says
    in ``code_sent`` whether Claude was given a code."""
    from ..standalone.installation import InstallationError
    from ..plane.owner_access import AccessDenied, AccessUnavailable
    signs = _SignIn(consent, links, approval)
    with _deferred_stops(signs.stopped):
        try:
            try:
                return signs.run()
            except (AccessDenied, AccessUnavailable, InstallationError, OSError) as exc:
                raise _refused(exc) from None
            finally:
                signs.signin.shutdown()  # before a code this ends the sign-in; after its end it changes nothing
        except StdioRefused as exc:
            raise StdioRefused(exc.code, data={"code_sent": signs.code_sent()}) from None
