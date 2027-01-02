"""Finite, non-PTY owner guide protocol for an admitted local operator.

Framing correlates explicit consent; it authenticates nobody. The local SSH
account, installed source and operator-context checks remain the authority.
Only core-authored proposals enter this channel; no commands or paths do.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import select
import time
import threading
import signal
from contextlib import contextmanager
from uuid import uuid4

from ..stdio_json import unique_object, wire

FRAME_BYTES = 16384
OUTPUT_BYTES = 32768
#: The computer run's start alone may be as long as an output line: its team intent carries a goal of up to
#: 2000 code points, and an astral one escapes to 12 bytes.
START_BYTES = OUTPUT_BYTES
#: The start that carries a team's choices, and the card that shows them back: the largest team (16 bots, each
#: with a name and a job in letters of 12 bytes) is about 74 KB, and its card a little more.
CHOICES_BYTES = 131072
MAX_FRAMES = 128
TOTAL_BYTES = 262144
#: What stands beside an open card (``approve``'s ``beside``) has a total of its own, and leaves the run's own frames
#: at least half of ``MAX_FRAMES``: it can use up nothing that an answer needs.
BESIDE_BYTES = 655360
IDLE_SECONDS = 300
ADMISSION_SECONDS = 1800
#: How long a guide run's admission reads a started computer's operator gate again while the unit catalog
#: still moves under it. Connecting and the guide's prelude (up to 15 s each) come first, and a person waits
#: for the first card, so the gate's refusal comes within two minutes of the start. A check that
#: the run makes later reads for the full time.
ADMISSION_GATE_SETTLE_S = 60
_ACTIONS = frozenset(("prepare_directories", "initialize_owner", "pair_owner",
    "initialize_workspace", "initialize_connected", "bind_workspace", "provider_signin",
    "allow_setup", "actor_alias", "register_actor", "allow_messages", "install_provider",
    "start_workspace", "initialize_link_storage", "link_provider", "start_team", "finish_team", "answer_request",
    "add_project", "new_project", "remove_project", "stop_team", "start_again", "change_settings", "add_bot",
    "set_lead", "take_off", "allow_answers"))
#: What the computer run can be asked for beside its own steps, at most one per start.
_INTENTS = {"link_claude", "start_team", "answer", "project", "run_team", "settings", "add_bot", "set_lead", "take_off",
            "allow_answers"}
_BASE = {"version", "type", "seq", "session_id"}
_FIELDS = {
    "start": {"profile", "expected_uid", "source_revision", "binding_sha256", "finish_setup"},
    "submit_pairing": {"challenge"}, "submit_workspace": {"nonce"},
    "decide": {"proposal_id", "digest", "approve"}, "cancel": set(),
    "submit_code": {"code"}, "new_code": set(),
}
#: What a start's ``link_claude`` asks beside a link: a new sign-in in place of the saved one, and the sign-in over this run.
_LINK_WORDS = {True: (False, False), "replace": (True, False), "signin": (False, True), "signin_replace": (True, True)}


class StdioRefused(Exception):
    """Finite redacted refusal, never raw input, configuration or child output.

    ``data`` is the computer run's ``start_failed`` (core's line and the record's
    request id), its project run's ``project_in_use`` (the open work's task
    title), its new-bot run's ``team_file_differs`` (the bot and the place), a run's own Claude sign-in (whether a code was sent) and a refused team's
    (which field, which bot's mark, which team and where its start is) only, sent in the error frame beside the code."""
    def __init__(self, code="invalid_request", *, data=None):
        self.code = code
        self.data = dict(data or {})
        super().__init__(code)


class Declined(StdioRefused):
    """A no to an ``answer_request`` card that names the person as a yes does (``alias``). The answer run records it;
    to anybody else it is a declined card like any other, and nothing is recorded."""

    def __init__(self, alias):
        self.alias = alias
        super().__init__("declined")


@contextmanager
def _deferred_stops(stopped):
    """Record stop signals across owned startup/drain without throwing through it."""
    previous = {}
    try:
        if threading.current_thread() is threading.main_thread():
            def stop(_signal, _frame):
                stopped.set()
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                previous[sig] = signal.getsignal(sig)
                signal.signal(sig, stop)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


class OwnerStdio:
    """One process-local session, one outstanding immutable proposal at a time."""
    def __init__(self, incoming, outgoing):
        self.incoming, self.outgoing = incoming, outgoing
        self.session_id = uuid4().hex
        self._input_seq, self._output_seq = 0, 0
        self._input_bytes, self._output_bytes = 0, 0
        self._buffer = bytearray()
        self._line_bytes = 0  # the length of the last line read
        self._began = time.monotonic()
        self._closed = False
        self._pending = None
        self._named = False
        self._partial_since = None
        self._computer = False
        #: What stands beside the open card, how much of it went out, and what is left of its line that has begun.
        self._beside, self._beside_bytes, self._line = None, 0, b""
        #: The digest and expiry of the last proposal approved, for a caller that binds its yes to that exact card.
        self.approved = self.approved_expires_at = None

    def emit(self, kind, *, limit=OUTPUT_BYTES, **body):
        if kind not in {"hello", "proposal", "state", "result", "error"}:
            raise ValueError("unknown owner frame")
        self._output_seq += 1
        raw = wire({**body, "version": 1, "type": kind, "seq": self._output_seq,
                     "session_id": self.session_id})
        self._output_bytes += len(raw)
        if (len(raw) > limit or self._output_bytes > TOTAL_BYTES
                or self._output_seq > MAX_FRAMES):
            raise StdioRefused("output_limit")
        end = time.monotonic() + (15 if self._line else 5)
        raw, self._line = self._line + raw, b""  # a line that has begun ends first
        try:
            while raw:
                remaining = end - time.monotonic()
                if remaining <= 0 or not select.select([], [self.outgoing], [], remaining)[1]:
                    raise StdioRefused("output_unavailable")
                count = os.write(self.outgoing, raw[:512])
                if not count:
                    raise StdioRefused("output_unavailable")
                raw = raw[count:]
        except OSError:
            raise StdioRefused("output_unavailable") from None

    def _wait(self, remaining):
        """Whether something arrived within ``remaining`` seconds. Meanwhile what stands beside the open card goes out, a
        little at a time and only as fast as the other end takes it, so an answer never waits for it."""
        end = None if remaining is None else time.monotonic() + remaining
        while True:
            left = None if end is None else max(0, end - time.monotonic())
            beside = self._beside if not self._line else None
            readable, writable, _ = select.select([self.incoming, *([beside] if beside else ())],
                                                  [self.outgoing] if self._line else (), (), left)
            if self.incoming in readable:
                return True
            if writable:
                try:
                    self._line = self._line[os.write(self.outgoing, self._line[:512]):]
                except OSError:
                    raise StdioRefused("output_unavailable") from None
            elif readable:
                self._line = self._next_beside()
            else:
                return False

    def _next_beside(self):
        """The next line of what stands beside the card, or nothing more of it: at its end, and once it is too much."""
        body = self._beside.next()
        if body is not None:
            raw = wire({**body, "version": 1, "type": "picture", "seq": self._output_seq + 1, "session_id": self.session_id})
            if (len(raw) <= OUTPUT_BYTES and self._beside_bytes + len(raw) <= BESIDE_BYTES
                    and self._output_seq < MAX_FRAMES // 2):
                self._output_seq += 1
                self._beside_bytes += len(raw)
                return raw
        self._beside = None
        return b""

    def hello(self):
        self.emit("hello", profile="owner-setup-v1")

    def _read(self, allowed, *, expires_at=None, admission=True, limit=FRAME_BYTES, idle=IDLE_SECONDS):
        if self._closed:
            raise StdioRefused("session_closed")
        end = min(time.monotonic() + idle, self._began + ADMISSION_SECONDS) if admission else None
        try:
            while b"\n" not in self._buffer:
                if len(self._buffer) >= limit:
                    raise StdioRefused()
                remaining = None if end is None else end - time.monotonic()
                if expires_at is not None:
                    expiry = expires_at - time.time()
                    remaining = expiry if remaining is None else min(remaining, expiry)
                if remaining is not None and remaining <= 0:
                    raise StdioRefused("expired")
                if not self._wait(remaining):
                    raise StdioRefused("expired")
                part = os.read(self.incoming, min(4096, limit - len(self._buffer)))
                if not part:
                    raise StdioRefused("disconnected")
                self._buffer.extend(part)
            raw, _, rest = self._buffer.partition(b"\n")
            self._buffer = bytearray(rest)
            self._partial_since = time.monotonic() if rest and b"\n" not in rest else None
            self._line_bytes = len(raw) + 1
            self._input_bytes += self._line_bytes
            if (self._line_bytes > limit or self._input_bytes > TOTAL_BYTES
                    or any(c < 32 or c > 126 for c in raw)):
                raise StdioRefused()
            value = json.loads(raw, object_pairs_hook=unique_object,
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            kind = value.get("type") if isinstance(value, dict) else None
            fields = _BASE | _FIELDS.get(kind, set())
            if kind == "decide" and (self._pending == "actor_alias" or self._named):
                fields |= {"actor_alias"}
            if kind == "decide" and self._pending == "stop_team":
                fields |= {"now"}
            if kind == "start" and self._computer:
                # The computer run's intents, each sent only when asked.
                fields |= {"update_record"} | _INTENTS & value.keys()
            if (kind not in _FIELDS or set(value) != fields or wire(value) != raw + b"\n"
                    or type(value["version"]) is not int or value["version"] != 1
                    or type(value["seq"]) is not int or value["seq"] != self._input_seq + 1
                    or value["seq"] > MAX_FRAMES or value["session_id"] != self.session_id):
                raise StdioRefused()
            self._input_seq = value["seq"]
            if kind == "cancel":
                raise StdioRefused("cancelled")
            if kind not in allowed:
                raise StdioRefused()
            if expires_at is not None and time.time() >= expires_at:
                raise StdioRefused("expired")
            if end is not None and time.monotonic() >= end:
                raise StdioRefused("expired")
            return value
        except (ValueError, TypeError, RecursionError, OSError):
            self._closed = True
            raise StdioRefused() from None
        except StdioRefused:
            self._closed = True
            raise

    def start(self, *, computer=False):
        """``computer``: the computer run's start, which also carries ``update_record``:
        null, or the request id and target of the update record the client read; and at
        most one intent: the link intent, ``link_claude``, which is ``true``, or ``"replace"``
        when the person asked for a new sign-in in place of the saved one, or ``"signin"`` and
        ``"signin_replace"`` for the same two with the sign-in over this run (``link_signin.py``), or
        the answer intent, ``answer``: ``{"permission_id", "decision"}``, one request's answer, with
        ``pictures`` from a page that can show them;
        or the team intent, ``start_team``: ``{"goal": ...}`` (1 to 2000 code points, well
        formed, no NUL) to start a team, ``{"choices", "team_id"}`` to start the team a person put together,
        or ``{}``, which starts a team with no goal or
        finishes a start that runs, as the computer's state decides; or the
        project intent, ``project``: ``{"intent", "fleet", "name"}``, one change to one team's
        projects; or the running-team intent, ``run_team``: ``{"fleet", "do"}``, a team's stop or its taking back;
        or the settings intent, ``settings``: ``{"fleet", "target", "set"}``, a name, a mission, a voice or a model;
        or the new-bot intent, ``add_bot``: ``{"fleet", "bot"}``, one more bot for a team, and ``project`` for its first one;
        or the lead intent, ``set_lead``: ``{"fleet", "lead"}``, the bot that runs a team from now on;
        or the off intent, ``take_off``: ``{"fleet", "bot"}``, a bot that leaves its team;
        or the answers intent, ``allow_answers``: ``{"fleet"}``, a team whose questions the person may answer from now on.
        That start alone may be ``START_BYTES`` long, and ``CHOICES_BYTES`` with choices. With any intent but
        the link's and a null ``update_record`` its ``binding_sha256`` may be null: the intent-first
        run, which the computer admits by its own reads (``host_owner_setup._intent_first``)."""
        self._computer = computer
        value = self._read({"start"}, limit=CHOICES_BYTES if computer else FRAME_BYTES)
        # Intent-first: the computer run's start with no binding; its conditions are checked below.
        first = computer and value["binding_sha256"] is None
        if (value["profile"] != "owner-setup-v1" or type(value["expected_uid"]) is not int
                or not 0 < value["expected_uid"] < 2**32 - 1
                or not isinstance(value["source_revision"], str)
                or re.fullmatch(r"[0-9a-f]{40}", value["source_revision"]) is None
                or not first and (not isinstance(value["binding_sha256"], str)
                                  or re.fullmatch(r"[0-9a-f]{64}", value["binding_sha256"]) is None)):
            raise StdioRefused()
        if value["finish_setup"] is not None:
            from ..standalone.installation import _setup_binding, InstallationError
            try:
                if type(value["finish_setup"]) is not list:
                    raise InstallationError("invalid completion")
                _setup_binding(value["finish_setup"])
            except (InstallationError, TypeError):
                raise StdioRefused() from None
        if computer:
            known = value["update_record"]
            intents = _INTENTS & value.keys()
            word = value.get("link_claude", True)
            if (value["finish_setup"] is not None or not (word is True or isinstance(word, str) and word in _LINK_WORDS)
                    or len(intents) > 1
                    or "start_team" in value and not _team_intent(value["start_team"])
                    or self._line_bytes > START_BYTES and "choices" not in value.get("start_team", ())
                    or "answer" in value and not _answer_intent(value["answer"])
                    or "project" in value and not _project_intent(value["project"])
                    or "run_team" in value and not _running_intent(value["run_team"])
                    or "settings" in value and not _settings_intent(value["settings"])
                    or "add_bot" in value and not _bot_intent(value["add_bot"])
                    or "set_lead" in value and not _names(value["set_lead"], "lead")
                    or "take_off" in value and not _names(value["take_off"], "bot")
                    or "allow_answers" in value and not _names(value["allow_answers"])
                    # Intent-first carries an intent, never the link's, and names no record: the page read nothing.
                    or first and (known is not None or not intents - {"link_claude"})
                    or known is not None and (
                    type(known) is not list or len(known) != 2 or not all(isinstance(v, str) for v in known)
                    or re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                                    known[0]) is None
                    or re.fullmatch(r"[0-9a-f]{40}", known[1]) is None)):
                raise StdioRefused()
        return value

    def approve(self, action, scope, *, original=True, expires_at=None, long=False, beside=None):
        """``long``: a card that takes a while to read. It may be ``CHOICES_BYTES`` and stays open as long as the run may.

        ``beside``: what the page may show beside this card while it is open, as ``picture`` frames. It is no part of the
        proposal and its digest, and ends with the answer. It has a ``fileno()`` that is readable when ``next()`` has the
        body of a frame, or None once there is no more (``page_picture.Beside``)."""
        if action not in _ACTIONS or self._pending is not None:
            raise ValueError("unknown or overlapping guide proposal")
        idle = self._began + ADMISSION_SECONDS - time.monotonic() if long else IDLE_SECONDS
        expiry = min(time.time() + idle, expires_at) if expires_at is not None else time.time() + idle
        if expiry <= time.time():
            raise StdioRefused("expired")
        proposal = {"action": action, "scope": scope, "expires_at": expiry}
        digest = hashlib.sha256(wire(proposal).rstrip(b"\n")).hexdigest()
        identifier = uuid4().hex
        self.approved = self.approved_expires_at = None
        self._pending = action
        # The team card with the messages mark, the team run's two cards and the card that allows answers: the
        # answer carries the name the team will see.
        self._named = action in ("start_team", "finish_team", "answer_request", "allow_answers") or (
            action == "allow_setup" and isinstance(scope, dict) and isinstance(scope.get("grant"), dict)
            and scope["grant"].get("messages") == {"sender": "card"})
        try:
            self.emit("proposal", proposal_id=identifier, digest=digest, proposal=proposal,
                      limit=CHOICES_BYTES if long else OUTPUT_BYTES)
            self._beside = beside
            value = self._read({"decide"}, expires_at=expiry, idle=idle)
            if (value["proposal_id"] != identifier or value["digest"] != digest
                    or type(value["approve"]) is not bool):
                raise StdioRefused()
            if not value["approve"]:
                if action != "answer_request" or value["actor_alias"] is None:  # the card is closed, no more
                    raise StdioRefused("declined")
                raise Declined(self._start_name(value))
            # A yes to a stop says whether to cut the bots off, and always yes where the card offers only that.
            if action == "stop_team" and (type(value["now"]) is not bool or scope["now"] and not value["now"]):
                raise StdioRefused()
            self.approved, self.approved_expires_at = digest, expiry
            if action in ("actor_alias", "finish_team", "answer_request", "allow_answers"):  # these callers compare the name
                return self._start_name(value)
            if self._named:
                from ..operation_context import sender_alias_refusal
                if sender_alias_refusal(value["actor_alias"]) is not None:
                    raise StdioRefused("sender_name_refused")
                return value["actor_alias"]
            return value["now"] if action == "stop_team" else original
        finally:
            self._beside = self._pending = None
            self._named = False

    @staticmethod
    def _start_name(value):
        """The name in an answer whose caller compares it with the start's own."""
        from ..operation_context import _valid_human_alias
        if not isinstance(value["actor_alias"], str) or not _valid_human_alias(value["actor_alias"]):
            raise StdioRefused()
        return value["actor_alias"]

    def token(self, kind):
        if kind not in {"pairing", "workspace"}:
            raise ValueError("unknown guide input")
        self.emit("state", state="awaiting_" + kind)
        value = self._read({"submit_" + kind})
        token = value["challenge" if kind == "pairing" else "nonce"]
        if not isinstance(token, str) or re.fullmatch(r"[A-Za-z0-9_-]{16,256}", token) is None:
            raise StdioRefused()
        return token

    def check_cancel(self):
        """Serving has no admission timer; only EOF/cancel may arrive here."""
        self._arrived(set(), 0)

    def signin_line(self, wait):
        """What the page sent a run's own sign-in within ``wait`` seconds, a ``submit_code`` or ``new_code`` frame,
        or None. A cancel, a broken line and any other frame end the session, as everywhere."""
        if b"\n" in self._buffer:  # what was sent before a line broke still counts
            return self._read({"submit_code", "new_code"}, admission=False)
        try:
            return self._arrived({"submit_code", "new_code"}, wait)
        except OSError:  # a line can break with an error too, not only with its end
            raise StdioRefused("disconnected") from None

    def _arrived(self, allowed, wait):
        if self._buffer and self._partial_since is None:
            self._partial_since = time.monotonic()
        if select.select([self.incoming], [], [], wait)[0]:
            part = os.read(self.incoming, min(4096, FRAME_BYTES - len(self._buffer)))
            if not part:
                raise StdioRefused("disconnected")
            self._buffer.extend(part)
            if self._partial_since is None:
                self._partial_since = time.monotonic()
        if b"\n" in self._buffer:
            return self._read(allowed, admission=False)
        if len(self._buffer) >= FRAME_BYTES or self._partial_since is not None and time.monotonic() - self._partial_since > 5:
            raise StdioRefused()

    def install_provider(self, operation):
        """One approved public-artifact helper; EOF/cancel drains its own child."""
        self.check_cancel()
        cancel = threading.Event()
        result, errors = [], []
        def work():
            try:
                result.append(operation(cancel))
            except BaseException:
                errors.append(True)
        thread = threading.Thread(target=work, name="owner-provider-install")
        interrupted = None
        try:
            # Signal handlers record cancellation immediately. In particular,
            # no Python signal exception can escape Thread.start after its
            # native thread exists but before Python finishes its bookkeeping.
            with _deferred_stops(cancel):
                try:
                    thread.start()
                    while thread.is_alive() and not cancel.is_set():
                        self.check_cancel()
                        thread.join(.05)
                except BaseException as exc:
                    interrupted = exc
                    cancel.set()
                finally:
                    # The helper owns its finite download child and cleanup.
                    # Never abandon it or invent a force-kill deadline.
                    while thread.ident is not None and thread.is_alive():
                        try:
                            thread.join(.05)
                        except KeyboardInterrupt as exc:
                            interrupted = exc
                            cancel.set()
        except BaseException as exc:
            interrupted = exc
            cancel.set()
        if (cancel.is_set() or interrupted is not None or errors or not result
                or getattr(result[0], "state", None) == "unknown"):
            raise StdioRefused("provider_install_unknown") from interrupted
        return result[0]


def _team_intent(value):
    """The start's team intent: ``{}``, or ``{"goal": text}`` with 1 to 2000 code points, well formed (no
    lone surrogate) and no NUL. The team file's own rule, which is stricter, is the run's to check. Or
    ``{"choices": object, "team_id": id}``: what is in the choices is ``team_choices.py``'s to check, and the
    id is the website's own for that team. Each may carry ``"again": true`` (``host_owner_setup._team_run``)."""
    if type(value) is not dict or value.get("again", True) is not True:
        return False
    if set(value) - {"again"} == {"choices", "team_id"}:
        return (type(value["choices"]) is dict and isinstance(value["team_id"], str)
                and re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", value["team_id"]) is not None)
    if not set(value) <= {"goal", "again"}:
        return False
    if "goal" not in value:
        return True
    goal = value["goal"]
    return (isinstance(goal, str) and 1 <= len(goal) <= 2000 and "\0" not in goal
            and not any(0xD800 <= ord(char) <= 0xDFFF for char in goal))


def _answer_intent(value):
    """The start's answer intent: exactly ``{"permission_id", "decision"}``, a permission id and
    ``approve`` or ``decline``. One request per run. ``pictures``, only ``true`` and only with ``approve``: the page
    takes ``picture`` frames. One that says nothing of them ends the run at the first, so it gets none."""
    return (type(value) is dict and set(value) - {"pictures"} == {"permission_id", "decision"}
            and value.get("pictures", True) is True and ("pictures" not in value or value["decision"] == "approve")
            and isinstance(value["permission_id"], str)
            and re.fullmatch(r"perm_[0-9a-f]{32}", value["permission_id"]) is not None
            and value["decision"] in ("approve", "decline"))


#: The project intent's three changes: each is one card of its own name.
PROJECT_INTENTS = ("add_project", "new_project", "remove_project")
#: A team's name on the project intent: setup's rule, capped.
_FLEET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def _project_intent(value):
    """The start's project intent: exactly ``{"intent", "fleet", "name"}``: ``add_project``, ``new_project``
    or ``remove_project``, a team's name and a project's name. One change per run."""
    from ..config import PROJECT_NAME_RE
    return (type(value) is dict and set(value) == {"intent", "fleet", "name"}
            and value["intent"] in PROJECT_INTENTS
            and isinstance(value["fleet"], str) and _FLEET.fullmatch(value["fleet"]) is not None
            and isinstance(value["name"], str) and PROJECT_NAME_RE.fullmatch(value["name"]) is not None)


def _running_intent(value):
    """The start's running-team intent: exactly ``{"fleet", "do"}``, a team's name and ``stop``, ``stop_now``,
    ``keep`` or ``start`` (``plane/team_running.py``). One whole team per run."""
    from ..plane.team_running import DO
    return (type(value) is dict and set(value) == {"fleet", "do"} and value["do"] in DO
            and isinstance(value["fleet"], str) and _FLEET.fullmatch(value["fleet"]) is not None)


def _settings_intent(value):
    """The start's settings intent: exactly ``{"fleet", "target", "set"}``, a team's name, ``team`` or ``bot:`` and one
    of its bots, and one to four new values: ``mission``, ``name``, and for a bot ``voice`` (None: no set voice) and
    ``model`` (``settings_edit`` says which it takes). One team or bot per run."""
    from ..git_update import valid_mission_target
    from ..settings_edit import valid
    return (type(value) is dict and set(value) == {"fleet", "target", "set"}
            and isinstance(value["fleet"], str) and _FLEET.fullmatch(value["fleet"]) is not None
            and valid_mission_target(value["target"]) and valid(value["target"], value["set"])
            and all(text is None or text and _sendable(text) for text in value["set"].values()))


def _sendable(text):
    """Whether a typed text can go on at all; what it may say is checked where it is used."""
    return len(text) <= 2000 and "\0" not in text and not any(0xD800 <= ord(char) <= 0xDFFF for char in text)


def _bot_intent(value):
    """The start's new-bot intent: ``{"fleet", "bot"}``, a team's name and one bot as the screen for a new team
    chooses it: ``{"from", "name", "voice", "model", "job"}`` (``bot_edit.valid``); and ``project``, the name of the team's
    first one, where the person gave it. One bot per run."""
    from ..bot_edit import valid
    from ..config import PROJECT_NAME_RE
    return (type(value) is dict and set(value) - {"project"} == {"fleet", "bot"}
            and ("project" not in value
                 or isinstance(value["project"], str) and PROJECT_NAME_RE.fullmatch(value["project"]) is not None)
            and isinstance(value["fleet"], str) and _FLEET.fullmatch(value["fleet"]) is not None
            and valid(value["bot"]) and value["bot"]["name"] != ""
            and _sendable(value["bot"]["name"]) and _sendable(value["bot"]["job"]))


def _names(value, who=None):
    """The start's lead or off intent: ``{"fleet", who}``, a team's name and that of the bot which runs it from now on, or
    which leaves it. Its answers intent is the team's name alone."""
    return (type(value) is dict and set(value) == {"fleet", who} - {None}
            and all(isinstance(name, str) and _FLEET.fullmatch(name) is not None for name in value.values()))


def _selectors(args):
    """Reject inherited selectors before input, environment scrubbing or reads."""
    from .host_owner import _GENERATED
    if any(name in os.environ for name in _GENERATED):
        raise StdioRefused("operator_required")
    if (args.root is None or args.fleet or args.seed or args.json
            or os.isatty(0) or os.isatty(1)
            or any(getattr(args, key, None) is not None for key in (
                "origin", "tailscale", "tailscale_socket", "socket", "workspace_issuer", "workspace_origin",
                "target_fleet", "repository", "project_directory", "account_directory", "install_directory",
                "provider_signin", "finish_setup")) or getattr(args, "managed_owner", False)
            or args.template != "revenue-web-app"):
        raise StdioRefused()


def _admit(args, request):
    """Ground the account/root, then check native ancestry before scrubbing."""
    import pwd
    import sys
    from pathlib import Path
    from .operator_check import OperatorCheck
    from .operator_context import require_operator_context
    from ..context import resolve_paths
    from ..plane.owner_source import fresh_owner_setup
    _selectors(args)
    uid = os.getuid()
    if uid == 0 or uid != os.geteuid() or uid != request["expected_uid"] or not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        raise StdioRefused("account_changed")
    root = Path(pwd.getpwuid(uid).pw_dir) / ".local/share/claudlobby-browser/data"
    if not root.is_absolute() or root.resolve() != root or Path(args.root) != root:
        raise StdioRefused("installation_changed")
    paths = resolve_paths(root=args.root)
    if paths.package.installation is not None and not os.path.lexists(paths.root / "state/config.json"):
        fresh_owner_setup(paths.root, allow_absent=True)
        require_operator_context()
    else:
        args.operator_check = OperatorCheck(paths.root, settle_s=ADMISSION_GATE_SETTLE_S)
    return paths


def _status(paths, store, *, profile=None):
    from dataclasses import asdict
    from ..git_update import read_update
    from ..plane.owner_setup import OwnerSetup, retained_fields
    retained = OwnerSetup(store).retained_state() if os.path.lexists(store.path) else None
    record = read_update(paths.package.installation)
    owner = store.current_grant() if os.path.lexists(store.path) else None
    operation = None if record is None else {key: record.get(key) for key in (
        "phase", "request_id", "config_fingerprint", "target", "maintenance", "config_committed")}
    value = {"state": "status", "owner": asdict(owner) if owner else None,
            "setup": retained_fields(retained) if retained else {"state": "absent"}, "operation": operation}
    from .host_owner_setup import card_status
    card = card_status(store, retained) if retained else None
    if card is not None:
        # A marked approval: its finish answer (None before the finish) and the launched goal.
        value["setup"].update(card)
    if profile is not None:
        from ..provider_install import status
        value["provider"] = asdict(status(profile.account_name, profile.uid))
    return value


def _updater_at_work(root):
    """Whether an update of this computer is being worked on right now: the update lock is held and the record is not
    over. The updater holds the lock for its whole run, so an update that stopped part way is not at work. A command
    that takes the same lock for a moment counts too. False when either can't be read."""
    from pathlib import Path
    from ..git_update import _pending, read_update
    from ..plane.owner_setup import lease_held
    from ..standalone.resources import _installation
    try:
        # Not by resolve_paths: that asks Git, and the updater may be moving the checkout just now.
        return lease_held(Path(root) / "state/update.lock") is True and _pending(read_update(_installation(None)))
    except Exception:  # It only chooses the word of a refusal that stands.
        return False


def dispatch(args):
    """Own stdout completely; the terminal result wrapper must not run here."""
    from types import SimpleNamespace
    from ..command_result import CommandFailure
    from ..plane.owner_access import OwnerAccess, AccessDenied, AccessUnavailable
    from .owner_setup_consent import FixedOwnerProfile, StdioGuideConsent
    from .host_owner_setup import run, run_computer, interrupted
    channel = OwnerStdio(0, 1)
    computer = getattr(args, "stdio_computer", False) is True
    data = {}
    try:
        channel.hello()
        _selectors(args)
        request = channel.start(computer=computer)
        paths = _admit(args, request)
        profile = FixedOwnerProfile(paths, request, computer=computer)
        # The managed Mac runtime has no admitted HTTPS ingress: its guide is
        # the explicit SSH-controlled lifecycle. Capture the server tuple here,
        # before the fixed profile replaces the environment; a missing or
        # ambiguous one refuses rather than falling back to another transport.
        ssh = None
        if profile.runtime is not None and not args.stdio_status:
            from ..plane.owner_ssh import SSHSessionSource
            try:
                ssh = SSHSessionSource.capture()
            except AccessDenied:
                raise StdioRefused("owner_ssh_source_refused") from None
        with profile.environment(), interrupted():
            store = OwnerAccess(paths.root)
            if args.stdio_status:
                channel.emit("result", **_status(paths, store, profile=profile))
                return 0
            configured = SimpleNamespace(**vars(args))
            configured.finish_setup = request["finish_setup"]
            consent = StdioGuideConsent(channel)
            if computer:
                configured.update_record = request["update_record"]
                configured.intent_first = request["binding_sha256"] is None
                configured.link_claude = "link_claude" in request
                configured.replace_claude, configured.link_signin = _LINK_WORDS.get(request.get("link_claude"), (False, False))
                configured.start_team = request.get("start_team")
                configured.answer = request.get("answer")
                configured.project = request.get("project")
                configured.run_team = request.get("run_team")
                configured.settings = request.get("settings")
                configured.add_bot = request.get("add_bot")
                configured.set_lead = request.get("set_lead")
                configured.take_off = request.get("take_off")
                configured.allow_answers = request.get("allow_answers")
                result = run_computer(configured, paths, store, consent=consent, profile=profile,
                                      **({"ssh": ssh} if ssh is not None else {}))
            else:
                result = run(configured, paths, store, None, consent=consent, profile=profile,
                             **({"ssh": ssh} if ssh is not None else {}))
            # After a marked Launch, the computer starts its own finish and records who will finish.
            # It never changes the result, never raises and never waits: the page finishes otherwise.
            from .host_owner_setup import start_computer_finish
            start_computer_finish(paths, store, result.data)
            channel.emit("result", **result.data)
        return 0
    except StdioRefused as exc:
        code, data = exc.code, exc.data
    except CommandFailure as exc:
        code = exc.error.code
        # The operator gate can't verify services that the updater is just stopping or starting.
        if computer and code == "unavailable" and _updater_at_work(args.root):
            code = "busy"
    except (AccessDenied, AccessUnavailable, OSError, ValueError, ImportError, TimeoutError):
        code = "unavailable"
    except (EOFError, KeyboardInterrupt):
        code = "cancelled"
    except Exception:
        code = "internal_error"
    try:
        channel.emit("error", code=code, state="stopped", retry=False, **data,
            **({"next": "inspect_status"} if code.startswith("provider_install_") or code == "interrupted_unknown" else {}))
    except (StdioRefused, OSError):
        pass
    return 4
