"""Exact native continuation metadata; no model requests or transcript discovery.

The native SessionStart hook supplies identity. Lifecycle owners separately prove
an idle private pane, stop it, and recheck the retained bounded transcript prefix.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import subprocess
import tempfile
from uuid import UUID, uuid4

TAIL_BYTES = 65536
NAME = "native-session.json"
# The identity a renewal replaced, beside the receipt (#2924).
PREDECESSOR = "native-session-predecessor.json"


class NativeSessionError(ValueError):
    pass


class NativeSessionPending(NativeSessionError):
    """The retained launch is valid but its SessionStart hook has not finished."""


class NativeSessionBusy(NativeSessionError):
    """The bound process is present but has not reached an empty idle prompt."""


def _uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def _plain(path, *, directory=False):
    path = Path(path)
    if not path.is_absolute() or path.resolve() != path:
        raise NativeSessionError("native session path is redirected")
    info = path.lstat()
    if info.st_uid != os.getuid() or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise NativeSessionError("native session path is not owned")
    return path


# SessionStart sources: the recorded process may change its own conversation
# (/clear, an in-pane /resume, a fork) and the receipt follows it (#2697); a
# startup or compaction never does.
_FOLLOWED_SOURCES = frozenset({"clear", "resume", "fork"})
_HELD_SOURCES = frozenset({"startup", "compact"})


def _inside(value, bot_dir):
    """The bot directory or a directory below it, named without redirection."""
    if not isinstance(value, str):
        return False
    path = Path(value)
    try:
        return path.is_relative_to(bot_dir) and path.resolve() == path
    except (OSError, RuntimeError, ValueError):
        return False


def _path(bot_dir):
    return _plain(_plain(bot_dir, directory=True) / "data", directory=True) / NAME


def read(bot_dir):
    path = _path(bot_dir)
    try:
        raw = _plain(path).read_bytes()
    except FileNotFoundError:
        return None
    try:
        value = json.loads(raw)
        fields = {"schema", "session_id", "transcript", "account", "cwd", "label", "tmpdir", "process", "pending", "checkpoint"}
        if isinstance(value, dict) and value.get("agent_cli") == "codex":
            fields.update(("agent_cli", "provider_start"))
        if (set(value) not in (fields, fields | {"provider_start"})
                or "provider_start" in value and (not isinstance(value["provider_start"], str)
                    or not value["provider_start"].startswith(("Darwin:", "Linux:"))
                    or len(value["provider_start"]) > 128
                    or any(c in value["provider_start"] for c in "\r\n\t"))
                or value["schema"] != 1 or not _uuid(value["session_id"])
                or value["cwd"] != str(bot_dir) or type(value["pending"]) is not bool
                or not all(isinstance(value[k], str) for k in ("transcript", "account", "label", "tmpdir"))
                or value["process"] is not None and not isinstance(value["process"], str)):
            raise ValueError()
    except (ValueError, TypeError) as exc:
        raise NativeSessionError("native session receipt is invalid") from exc
    return value


def _write(bot_dir, value, *, expected=None, allow_checkpoint_change=False):
    # Native observations happen outside this short lock. Every writer must
    # compare the receipt it observed before replacing it, including /clear.
    path = _path(bot_dir)
    lock = path.with_name(".native-session.lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "rb") as guard:
        info = os.fstat(guard.fileno())
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
            raise NativeSessionError("native session lock is not owned")
        fcntl.flock(guard.fileno(), fcntl.LOCK_EX)
        actual = read(bot_dir)
        if actual != expected:
            # A SessionStart (notably /clear) supersedes a checkpoint of the
            # same identity. Never let checkpoint-only publication discard it.
            same_identity = (allow_checkpoint_change and actual is not None and expected is not None
                             and {k: v for k, v in actual.items() if k != "checkpoint"}
                             == {k: v for k, v in expected.items() if k != "checkpoint"})
            if not same_identity:
                raise NativeSessionError("native session identity changed before receipt publication")
        if os.path.lexists(path):
            _plain(path)
        _replace(path, value, ".native-session-")


def _replace(path, value, prefix):
    """Write value as JSON to path by an atomic rename, durably."""
    fd, name = tempfile.mkstemp(prefix=prefix, dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(json.dumps(value, sort_keys=True).encode())
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


def predecessor(bot_dir, session_id):
    """The session a renewal replaced with session_id, or None (#2924).

    A fresh session resumes from the handoff the session it replaced saved, and
    the receipt names only the new one. Only `renew` writes the record, and it
    names both, so a launch no renewal began (a new bot, a host update's
    continuation) or one a later renewal replaced reads None.
    """
    path = _path(bot_dir).with_name(PREDECESSOR)
    try:
        raw = _plain(path).read_bytes()
    except FileNotFoundError:
        return None
    try:
        value = json.loads(raw)
        if (set(value) != {"schema", "session_id", "predecessor"} or value["schema"] != 1
                or not _uuid(value["session_id"]) or not _uuid(value["predecessor"])):
            raise ValueError()
    except (ValueError, TypeError) as exc:
        raise NativeSessionError("native session predecessor record is invalid") from exc
    return value["predecessor"] if value["session_id"] == session_id else None


def _binding(value, bot_dir, label, tmpdir, account=None):
    if (value is None or value["cwd"] != str(bot_dir) or value["label"] != label
            or value["tmpdir"] != str(tmpdir) or account is not None and value["account"] != str(account)):
        raise NativeSessionError("exact native session is unavailable; existing bots require explicit session adoption before restart")
    from .isolation import transcript_slug
    expected = Path(value["account"]) / "projects" / transcript_slug(bot_dir) / (value["session_id"] + ".jsonl")
    if Path(value["transcript"]) != expected:
        raise NativeSessionError("native transcript differs from its exact account/cwd/session")
    return value


def _written(value):
    """Whether the retained session has written its transcript."""
    try:
        return os.lstat(value["transcript"]).st_size > 0
    except FileNotFoundError:
        return False


def _image(value, *, prefix=None):
    path = _plain(value["transcript"])
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        size = before.st_size if prefix is None else prefix
        if size <= 0 or before.st_size < size:
            raise NativeSessionError("native transcript is missing or truncated")
        offset = max(0, size - TAIL_BYTES)
        stream.seek(offset)
        tail = stream.read(size - offset)
        after = os.fstat(stream.fileno())
    if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) !=
            (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            or not tail.endswith(b"\n")):
        raise NativeSessionBusy("native transcript is still being written")
    return {"device": before.st_dev, "inode": before.st_ino, "size": size,
            "tail_sha256": hashlib.sha256(tail).hexdigest()}


def _is_still(value, saved):
    """Whether the transcript is still the one of this saved image. Its device number does not count: macOS gives a
    volume one when it mounts it, so after a restart the same file can have another. The inode, the size and the hash
    of its end still have to be the same, and the path is part of the session."""
    return {**_image(value, prefix=saved["size"]), "device": saved.get("device")} == saved


def observe(adapter, bot_dir, label, tmpdir, *, caller=None, process_start=False):
    pane = adapter.native_session(bot_dir, label, tmpdir, caller=caller, process_start=process_start)
    if pane is None or (process_start and not pane.start):
        raise NativeSessionError("native process/session observation is unavailable")
    value = {"process": f"{pane.created}:{pane.pid}", "idle": pane.idle}
    if process_start:
        value["process_start"] = pane.start
    elif caller is None and (Path(bot_dir) / "data" / NAME).is_file():
        # A shared idle poll gets the process from the supervisor. Its
        # Claude box verdict cannot classify another provider's terminal.
        prior = read(bot_dir)
        if prior and prior.get("agent_cli") == "codex":
            from .codex_lifecycle import at_rest
            context, account = _context(adapter.package, adapter.package.installation.data_root, bot_dir, label)
            if account is not None:
                raise NativeSessionError("Codex receipt does not match the published provider")
            value["idle"] = at_rest(context, bot_dir, label, tmpdir, prior, value["process"])
    return value


def _provider_session(bot_dir, account, current):
    """Read only the exact native PID record; never enumerate provider state."""
    pid = int(current["process"].split(":")[1])
    path = _plain(Path(account) / "sessions" / (str(pid) + ".json"))
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if before.st_uid != os.getuid() or not stat.S_ISREG(before.st_mode):
            raise NativeSessionError("native provider PID record is not owned")
        content = stream.read(TAIL_BYTES + 1)
        after = os.fstat(stream.fileno())
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
    if (len(content) > TAIL_BYTES or any(getattr(before, k) != getattr(after, k) for k in fields)
            or any(getattr(after, k) != getattr(path.lstat(), k) for k in fields)):
        raise NativeSessionError("native provider PID record changed during adoption")
    try:
        raw = json.loads(content)
        keys = ("pid", "sessionId", "cwd", "procStart", "kind", "entrypoint", "pidDomain")
        identity = {key: raw[key] for key in keys}
        if (type(identity["pid"]) is not int or identity["pid"] != pid
                or not _uuid(identity["sessionId"]) or identity["cwd"] != str(bot_dir)
                or identity["kind"] != "interactive" or identity["entrypoint"] != "cli"
                or not isinstance(identity["procStart"], str)
                or not isinstance(identity["pidDomain"], str)):
            raise ValueError()
    except (ValueError, TypeError, KeyError) as exc:
        raise NativeSessionError("native provider PID record does not bind this interactive bot") from exc
    if current["process_start"].startswith("Darwin:") and identity["pidDomain"] == "darwin":
        expected = "Darwin:" + identity["procStart"]
    elif (current["process_start"].startswith("Linux:") and identity["procStart"].isdigit()
            and re.fullmatch(r"linux:[0-9a-f]{32}:pid:\[[0-9]+\]", identity["pidDomain"])):
        expected = "Linux:" + identity["procStart"] + ":" + identity["pidDomain"]
    else:
        raise NativeSessionError("native provider PID domain or process-start shape is unavailable")
    if current["process_start"] != expected:
        raise NativeSessionError("native provider PID record belongs to another process start or domain")
    return identity


def running_version(bot_dir):
    """The Claude Code version the bot's running session started with.

    ``(True, "X.Y.Z")`` when Claude Code's own record for the recorded process
    names this session, ``(False, None)`` when that process is gone, and
    ``(None, None)`` when it cannot be told. A report for a person (`host
    doctor`), so nothing here raises or decides anything: it reads the bot's
    receipt and that one process's record, and never enumerates either.
    """
    try:
        current = read(Path(bot_dir))
        pid = int(current["process"].split(":")[1])
        if pid <= 0:
            return None, None
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False, None
        path = _plain(Path(current["account"]) / "sessions" / f"{pid}.json")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            content = stream.read(TAIL_BYTES + 1)
        record = json.loads(content) if len(content) <= TAIL_BYTES else {}
        if (record.get("pid") != pid or record.get("sessionId") != current["session_id"]
                or record.get("cwd") != current["cwd"]
                or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", record["version"])):
            return None, None
        # A process id is reused. Where the record's start is this kernel's tick
        # count, a process that started at another time is not the session.
        started, table = str(record.get("procStart", "")), Path(f"/proc/{pid}/stat")
        if started.isdigit() and table.exists() and table.read_text().rpartition(")")[2].split()[19] != started:
            return False, None
        return True, record["version"]
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return None, None


def _launch_identity(bot_dir, account, launch, current):
    """The provider's proof that the observed pane runs this pending launch (#2748).

    A launch stays pending when its SessionStart capture never lands. Both readers of such
    a receipt adopt it by this one rule, checkpoint() and the readiness confirm
    (_adopt_launch): the pane is not the process a resumed launch replaces, the exact PID
    record of the pane process, at its own process start, names the session the receipt
    retains, and that session has written its transcript.
    """
    if current["process"] == launch["process"]:
        # A resumed launch keeps the process it replaces, whose record names the same session,
        # until its own capture lands. Adopting that process would refuse the replacement's.
        raise NativeSessionError("native pane is still the process the pending launch replaces")
    identity = _provider_session(bot_dir, account, current)
    if identity["sessionId"] != launch["session_id"]:
        raise NativeSessionError("native provider session is not the pending launch")
    if _plain(launch["transcript"]).lstat().st_size <= 0:
        raise NativeSessionError("native transcript of the pending launch is empty")
    return identity


def _adopted_value(bot_dir, label, tmpdir, account, current, identity):
    from .isolation import transcript_slug
    sid = identity["sessionId"]
    return {"schema": 1, "session_id": sid,
            "transcript": str(Path(account) / "projects" / transcript_slug(bot_dir) / (sid + ".jsonl")),
            "account": str(account), "cwd": str(bot_dir), "label": label, "tmpdir": str(tmpdir),
            "process": current["process"], "pending": False, "checkpoint": None,
            "provider_start": current["process_start"]}


def checkpoint_account(bot_dir, label, adapter, *, context=None):
    """Resolve a Claude account or the committed Codex context before a bounded idle wait."""
    if context is None:
        context, account = _context(adapter.package, adapter.package.installation.data_root, bot_dir, label)
        if account is None:
            # Codex has no Claude account or PID record. Only the managed Git
            # publication above can select it, never a receipt or environment.
            return context
    else:
        from .composer import account_dir
        from .isolation import expand_home
        bot = context.fleet.bots[context.bot_id]
        if (context.paths.bot_runtime(context.bot_id) != Path(bot_dir) or bot.agent_cli != "claude"
                or label != f"{context.fleet.service_prefix}.{context.bot_id}"):
            raise NativeSessionError("frozen native continuation context names another bot")
        account = expand_home(account_dir(bot, context.fleet), Path.home())
        if account is None:
            raise NativeSessionError("frozen native account path is unavailable")
    require_provider(context)
    return account


def checkpoint(bot_dir, label, tmpdir, adapter, *, operation_id, account=None):
    from .context import Context

    if account is None:
        account = checkpoint_account(bot_dir, label, adapter)
    original = read(bot_dir)
    if isinstance(account, Context):
        from .codex_lifecycle import checkpoint_session

        value = checkpoint_session(account, bot_dir, label, tmpdir, adapter, original)
        image = value["checkpoint"]
        _write(bot_dir, value, expected=original)
        return {"kind": "native-session-v1", "operation_id": operation_id, "session": value, "transcript": image}
    value = None if original is None else _binding(original, bot_dir, label, tmpdir, account)
    # A launch stays pending when its SessionStart capture never lands (#2748). Adopt
    # it from the provider's PID record, by the rule the readiness confirm uses.
    pending = value is not None and value["pending"]
    adopting = original is None or pending or "provider_start" in original
    current = observe(adapter, bot_dir, label, tmpdir, process_start=adopting)
    if adopting and not current["process_start"].startswith(("Darwin:", "Linux:")):
        raise NativeSessionError("native provider process domain is unsupported")
    if original is not None and not pending and (value["process"] != current["process"]
            or "provider_start" in original and value["provider_start"] != current["process_start"]):
        raise NativeSessionError("native session is not the recorded process")
    if not current["idle"]:
        raise NativeSessionBusy("native session is busy or has queued input")

    def provider(observed):
        if pending:
            return _launch_identity(bot_dir, account, original, observed)
        return _provider_session(bot_dir, account, observed)
    identity = provider(current) if adopting else None
    if adopting:
        value = _adopted_value(bot_dir, label, tmpdir, account, current, identity)
    image = _image(value)
    if read(bot_dir) != original:
        raise NativeSessionError("native session identity changed during checkpoint observation")
    after = observe(adapter, bot_dir, label, tmpdir, process_start=adopting)
    if after["process"] != current["process"] or adopting and after["process_start"] != current["process_start"]:
        raise NativeSessionError("native process changed during checkpoint observation")
    if not after["idle"]:
        raise NativeSessionBusy("native session became busy during checkpoint observation")
    if adopting and provider(after) != identity:
        raise NativeSessionError("native provider session changed during adoption")
    value = {**value, "checkpoint": image}
    _write(bot_dir, value, expected=original)
    return {"kind": "native-session-v1", "operation_id": operation_id, "session": value, "transcript": image}


def verify(bot_dir, proof):
    if not isinstance(proof, dict) or set(proof) != {"kind", "operation_id", "session", "transcript"} or proof["kind"] != "native-session-v1":
        raise NativeSessionError("native checkpoint proof is invalid")
    value = proof["session"]
    if value.get("agent_cli") == "codex":
        from .codex_lifecycle import verify_checkpoint

        if read(bot_dir) != value or value["checkpoint"] != proof["transcript"]:
            raise NativeSessionError("Codex checkpoint differs from the retained session")
        verify_checkpoint(bot_dir, value)
        return
    _binding(value, bot_dir, value["label"], value["tmpdir"])
    if read(bot_dir) != value or not _is_still(value, proof["transcript"]):
        raise NativeSessionError("native checkpoint session/transcript differs from the original proof")


def verify_live(bot_dir, proof, adapter):
    """Recheck a process-bound session immediately before its native stop."""
    value = proof["session"]
    if value.get("agent_cli") == "codex":
        from .codex_lifecycle import checkpoint_session

        verify(bot_dir, proof)
        context, account = _context(adapter.package, adapter.package.installation.data_root, bot_dir, value["label"])
        if account is not None or checkpoint_session(
                context, bot_dir, value["label"], value["tmpdir"], adapter, value) != value:
            raise NativeSessionError("Codex session changed before stop")
        return
    if "provider_start" not in value:
        return
    verify(bot_dir, proof)
    current = observe(adapter, bot_dir, value["label"], value["tmpdir"], process_start=True)
    if (current["process"] != value["process"] or current["process_start"] != value["provider_start"]
            or not current["idle"]):
        raise NativeSessionError("adopted native process changed before stop")
    identity = _provider_session(bot_dir, Path(value["account"]), current)
    if identity["sessionId"] != value["session_id"] or read(bot_dir) != value:
        raise NativeSessionError("adopted provider session changed before stop; continue the same operation")


def _new_session(bot_dir, label, tmpdir, account):
    from .isolation import transcript_slug
    sid = str(uuid4())
    return {"schema": 1, "session_id": sid, "transcript": str(account / "projects" / transcript_slug(bot_dir) / (sid + ".jsonl")),
            "account": str(account), "cwd": str(bot_dir), "label": label, "tmpdir": str(tmpdir), "process": None, "pending": True, "checkpoint": None}


def renew(bot_dir, label, tmpdir, account):
    """Retain a new identity in place of the current one (`bot restart --fresh`).

    The next launch starts it as a fresh session, as it starts any launch that
    never reached SessionStart; the retired transcript stays on disk. The
    receipt is replaced only if it is still the one read here. The identity it
    replaces is recorded first (`predecessor`), so the fresh session's resume
    reads the handoff that session saved; a record whose new identity never
    became current names no launch (#2924). A session without a transcript took
    no input and saved no handoff, so the one it replaced is named again.
    """
    from .context import Context

    if isinstance(account, Context):
        raise NativeSessionError("Codex requires continuation of its original session")
    current = read(bot_dir)
    value = _new_session(bot_dir, label, tmpdir, account)
    if current is not None:
        replaced = current["session_id"]
        try:
            if not _written(current):
                replaced = predecessor(bot_dir, replaced) or replaced
        except (NativeSessionError, OSError):
            pass  # A record that cannot be read names nobody, and is replaced here.
        _replace(_path(bot_dir).with_name(PREDECESSOR),
                 {"schema": 1, "session_id": value["session_id"], "predecessor": replaced},
                 ".native-session-predecessor-")
    _write(bot_dir, value, expected=current)
    return value


def _cut_off(value, bot_dir, starting):
    """Whether the start of this session ended before any input went in.

    Claude Code writes the transcript with the first input, so a session that came up and was
    given nothing has a recorded process and no transcript. start-bot.sh leaves *starting* from
    before a new session exists until its own first input is in. The file counts by being
    there: a power cut can leave it empty.
    """
    if value["process"] is None or value["checkpoint"] is not None or _written(value):
        return False
    try:
        began = os.lstat(starting).st_mtime_ns
    except FileNotFoundError:
        return False
    try:
        return os.lstat(Path(bot_dir) / "data/.turn-input").st_mtime_ns <= began
    except FileNotFoundError:
        return True


def launch(bot_dir, label, tmpdir, account, *, starting=None):
    """Choose what a start begins with: ("fresh" or "resume", session ID).

    *starting* is the file by which a fresh start says that its own first input is not in yet.
    A session whose start was cut off there has nothing to continue, and Claude Code may
    refuse its ID, so a new one takes its place, as with `--fresh`.
    """
    value = read(bot_dir)
    if value is not None:
        _binding(value, bot_dir, label, tmpdir, account)
        if starting is not None and _cut_off(value, bot_dir, starting):
            value = renew(bot_dir, label, tmpdir, account)
    original = value
    if value is None:
        if (Path(bot_dir) / "data/.spawn").exists():
            raise NativeSessionError("older bot needs explicit native session adoption; no latest-session guess or handoff fallback")
        value = _new_session(bot_dir, label, tmpdir, account)
        mode = "fresh"
    else:
        if value["process"] is None and not _written(value):
            mode = "fresh"  # Retry a launch that never reached SessionStart: it wrote no transcript.
        else:
            # A recorded process, or a launch whose session wrote its transcript though its
            # capture never landed (#2748): --session-id refuses an id already in use.
            if value["checkpoint"] is not None and not _is_still(value, value["checkpoint"]):
                raise NativeSessionError("native transcript changed before continuation launch")
            _image(value)
            mode = "resume"
        value = {**value, "pending": True}
    _write(bot_dir, value, expected=original)
    return mode, value["session_id"]


def capture(bot_dir, label, tmpdir, account, adapter, payload, *, caller):
    # The payload names the session's current directory, which follows its shell
    # into a checkout. The receipt keeps the bot directory a resume starts in.
    if (not isinstance(payload, dict) or payload.get("hook_event_name") != "SessionStart"
            or payload.get("source") not in _FOLLOWED_SOURCES | _HELD_SOURCES
            or not _uuid(payload.get("session_id")) or not _inside(payload.get("cwd"), bot_dir)):
        raise NativeSessionError("unsupported native SessionStart identity")
    current = observe(adapter, bot_dir, label, tmpdir, caller=caller)
    prior = _binding(read(bot_dir), bot_dir, label, tmpdir, account)
    if prior["pending"]:
        if payload["session_id"] != prior["session_id"]:
            raise NativeSessionError("SessionStart does not match the retained launch identity")
    elif (prior["process"] != current["process"]
          or (payload["source"] in _HELD_SOURCES and payload["session_id"] != prior["session_id"])):
        raise NativeSessionError("SessionStart does not belong to the recorded native process")
    from .isolation import transcript_slug
    transcript = account / "projects" / transcript_slug(bot_dir) / (payload["session_id"] + ".jsonl")
    if payload.get("transcript_path") != str(transcript):
        raise NativeSessionError("SessionStart transcript differs from the configured account")
    hooked = {key: value for key, value in prior.items() if key != "provider_start"}
    _write(bot_dir, {**hooked, "session_id": payload["session_id"], "transcript": str(transcript),
                     "process": current["process"], "pending": False, "checkpoint": None}, expected=prior, allow_checkpoint_change=True)


def confirm(bot_dir, *, expected=None):
    value = read(bot_dir)
    if value is None:
        raise NativeSessionError("native SessionStart has not confirmed the retained launch")
    if expected is not None and any(value[key] != expected[key] for key in ("session_id", "account", "cwd", "label", "tmpdir", "transcript")):
        raise NativeSessionError("resumed native session differs from the original checkpoint")
    if value["pending"]:
        raise NativeSessionPending("native SessionStart has not confirmed the retained launch")
    if value["process"] is None:
        raise NativeSessionError("native SessionStart has not confirmed the retained launch")
    if expected is not None and expected.get("agent_cli") == "codex":
        from .codex_lifecycle import verify_checkpoint

        if (value.get("agent_cli") != "codex" or
                (value["process"], value["provider_start"]) == (expected["process"], expected["provider_start"])):
            raise NativeSessionError("Codex restart has not confirmed a replacement process")
        verify_checkpoint(bot_dir, expected)
    return value


def _adopt_launch(bot_dir, label, tmpdir, account, adapter, launch):
    """Adopt a pending launch for the readiness confirm when its capture never lands (#2748).

    A start waits for its launch's SessionStart capture by polling the confirm until the
    readiness ceiling. When the capture never lands, the provider's PID record proves the
    launch instead, by checkpoint()'s rule (_launch_identity), across two observations of
    one pane process. Whatever it cannot prove leaves the receipt untouched and the launch
    pending, as before: a refusal would end the wait at once, and a stale record that a
    reused pid left must never end a wait the capture could still confirm. So a record
    that contradicts the launch also waits out the ceiling.
    """
    try:
        current = observe(adapter, bot_dir, label, tmpdir, process_start=True)
        identity = _launch_identity(bot_dir, account, launch, current)
        after = observe(adapter, bot_dir, label, tmpdir, process_start=True)
        if (after["process"] != current["process"] or after["process_start"] != current["process_start"]
                or _launch_identity(bot_dir, account, launch, after) != identity):
            raise NativeSessionError("native provider session changed during adoption")
    except (ValueError, OSError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
        raise NativeSessionPending("native SessionStart has not confirmed the retained launch, "
                                   "and its provider does not prove it yet: " + str(exc)) from exc
    try:
        _write(bot_dir, _adopted_value(bot_dir, label, tmpdir, account, current, identity), expected=launch)
    except (ValueError, OSError):
        pass  # The capture landed first, or the receipt moved on: confirm() reads what is there.


def _context(package, root, bot_dir, label):
    from .active_config import read_current_config, snapshot_context
    from .composer import account_dir
    from .isolation import expand_home
    if package.installation is None or package.source_revision is None:
        raise NativeSessionError("native session requires a managed Git revision")
    snapshot = read_current_config(root, installation=package.installation, revision=package.source_revision)
    rows = [row for row in snapshot["units"] if row["scope"] == "bot" and row["working_directory"] == str(bot_dir)
            and row["admission"].get("unit") == label]
    if not rows:
        raise NativeSessionError("native session target is not in committed configuration")
    row = rows[0]
    # Keep the unit, manifest and managed file fingerprints on one publication.
    context = snapshot_context(root, row["fleet"], snapshot["fleets"][row["fleet"]], bot=row["bot"], package=package)
    bot = context.fleet.bots[row["bot"]]
    if bot.agent_cli == "codex":
        from . import agent_cli, codex_permissions
        codex_permissions.require_published_policy(snapshot, bot_dir, agent_cli.for_bot(bot))
        return context, None  # Codex owns a private home, never a Claude account.
    if bot.agent_cli != "claude":
        raise NativeSessionError("unsupported native continuation provider")
    account = expand_home(account_dir(bot, context.fleet), Path.home())
    if account is None or not account.is_absolute():
        raise NativeSessionError("native account path is unavailable")
    return context, account


def require_provider(context):
    from .claude_version import measure
    from .composer import _scheduler_tool_path
    bot = context.fleet.bots[context.bot_id]
    version = measure(context.paths, binary=bot.env.get("CLAUDE_BIN") or None,
                      launch_path=_scheduler_tool_path(context.paths))
    if version.version is None:
        raise NativeSessionError("native continuation cannot measure the configured Claude provider: " + (version.why or "unavailable"))
    if tuple(map(int, version.version.split("."))) < (2, 1, 257):
        raise NativeSessionError("native continuation requires Claude Code >= 2.1.257 (--system-prompt-snapshot off); configured provider is " + version.version)


def _record_refused(root, context, label, reason):
    """Record a refused capture on the plane as `native_capture_refused` (#2697).

    The hook's error shows only on the bot's pane, and a refused /clear or /resume
    leaves the receipt naming the conversation the next restart reopens. The row
    names the bot once its committed configuration was read, else the host. A
    locked plane stages it for replay. Returns why it was not recorded, or None.
    """
    try:
        import platform
        from .plane.emit_api import emit_batch
        from .plane.fleet_events import fleet_event_request
        if context is not None:
            fleet, kind, subject = context.fleet.name, "actor", f"bot:{context.fleet.name}/{context.bot_id}"
        else:
            fleet, kind, subject = "_host", "host", platform.node()
        emit_batch(root, [fleet_event_request("native_capture_refused", fleet=fleet, subject_kind=kind,
                                              subject=subject, source="native-session",
                                              data={"label": label, "reason": reason})])
    except Exception as exc:  # noqa: BLE001 - recording a refusal must not raise past it
        return str(exc) or type(exc).__name__
    return None


def entry(args):
    """Private short-lived CLI entry; no update lock or model/tool invocation."""
    import sys
    from .standalone.resources import get_resources
    from .supervision_inventory import Adapter
    context = None
    try:
        package = get_resources()
        root, bot_dir = Path(args.root), Path(args.directory)
        context, account = _context(package, root, bot_dir, args.label)
        if account is None:
            from .codex_config import profile_holds
            from .codex_lifecycle import entry as codex_entry

            if profile_holds(context.fleet.bots[context.bot_id], context.fleet, context.paths):
                raise NativeSessionError("unsupported managed Codex worker profile")
            return codex_entry(context, args, Adapter(package))
        if args.action == "capture":
            capture(bot_dir, args.label, Path(args.tmpdir), account, Adapter(package), json.load(sys.stdin), caller=os.getpid())
        elif args.action == "confirm":
            adapter = Adapter(package)
            expected = _binding(read(bot_dir), bot_dir, args.label, Path(args.tmpdir), account)
            if expected["pending"]:
                _adopt_launch(bot_dir, args.label, Path(args.tmpdir), account, adapter, expected)
            value = confirm(bot_dir, expected=expected)
            current = observe(adapter, bot_dir, args.label, Path(args.tmpdir))
            if value["process"] != current["process"]:
                raise NativeSessionError("native SessionStart process changed before readiness")
        else:
            require_provider(context)
            # The name start-bot.sh gives the file: the bot's socket and its terminal session.
            starting = root / "state/pane-send" / f"{args.label}--{bot_dir.name}.starting"
            mode, sid = launch(bot_dir, args.label, Path(args.tmpdir), account, starting=starting)
            print(mode + "\t" + sid)
        return 0
    except NativeSessionPending as exc:
        print("native continuation pending: " + str(exc), file=sys.stderr)
        return 75
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
        print("native continuation unavailable: " + str(exc), file=sys.stderr)
        if args.action == "capture":
            unrecorded = _record_refused(Path(args.root), context, args.label, str(exc))
            if unrecorded is not None:
                print("native_capture_refused not recorded: " + unrecorded, file=sys.stderr)
        return 6
