"""Exact native continuation receipts; no Claude process, model, or service is launched.

The SessionStart payload shape is from Claude Code 2.1.318 captures retained in
native-resume-proof/hooks (startup and resume, tools-disabled print probe).
IDs/paths below are synthetic. This is shape evidence, not interactive acceptance.
Provider PID records are grounded in native-session-adoption-20261104's
sanitized-darwin-shape.json (Claude 2.1.318) and sanitized-linux-shape.json
(Claude 2.1.316). The Linux capture matched kernel start ticks, machine ID and
process PID namespace; it was read-only evidence, not update acceptance.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from claudlobby.standalone.pane_process import SessionPane
from claudlobby import bot_operations, native_session as native
from claudlobby.isolation import transcript_slug
from tests.plane_setup import initialize_plane


SID = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
LINUX_DOMAIN = "linux:00000000000000000000000000000000:pid:[4026531836]"
LINUX_START = "12345678"


def session_start(bot, account, sid, *, source="startup"):
    # Exact native startup keys; capture_pid/capture_ppid were probe additions.
    return {"hook_event_name": "SessionStart", "session_id": sid, "cwd": str(bot),
            "transcript_path": str(account / "projects" / transcript_slug(bot) / (sid + ".jsonl")),
            "source": source}


def retain_native_session(bot, label, tmpdir, account, adapter):
    """Create an owned launch and genuine matching hook through production owners."""
    account.mkdir(parents=True, exist_ok=True)
    mode, sid = native.launch(bot, label, tmpdir, account)
    transcript = Path(native.read(bot)["transcript"])
    transcript.parent.mkdir(parents=True, exist_ok=True)
    if not transcript.exists():
        # Opaque file bytes: transcript content parsing is not this owner's contract.
        transcript.write_bytes(b"retained native context\n")
    native.capture(bot, label, tmpdir, account, adapter,
                   session_start(bot, account, sid, source="resume" if mode == "resume" else "startup"),
                   caller=os.getpid())
    return native.read(bot)


class Observation:
    def __init__(self, root):
        self.package = SimpleNamespace(installation=SimpleNamespace(data_root=root))
        self.pid, self.generation, self.idle = 4242, 1700000000, True
        self.kernel_start = "Darwin:Wed Nov  4 12:20:00 2026"
        self.calls, self.reject_caller = [], False

    def native_session(self, bot_dir, label, tmpdir, *, caller=None, process_start=False):
        self.calls.append(("native_session", (bot_dir, label, tmpdir, caller, process_start)))
        if self.reject_caller and caller is not None:
            return None
        return SessionPane(self.pid, self.generation, self.idle, self.kernel_start if process_start else None)


@pytest.fixture
def bound(tmp_path, monkeypatch):
    bot, account, tmpdir = tmp_path / "bot", tmp_path / "account", tmp_path / "tmux"
    (bot / "data").mkdir(parents=True)
    adapter = Observation(tmp_path)
    context = SimpleNamespace(paths=object())
    monkeypatch.setattr(native, "_context", lambda *_: (context, account))
    monkeypatch.setattr(native, "require_provider", lambda _: None)
    receipt = retain_native_session(bot, "example.worker", tmpdir, account, adapter)
    return SimpleNamespace(bot=bot, account=account, tmpdir=tmpdir, adapter=adapter, receipt=receipt,
                           label="example.worker")


def provider_record(bot, account, adapter, sid):
    """Author the captured provider shape at its exact PID filename."""
    path = account / "sessions" / (str(adapter.pid) + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    value = {"pid": adapter.pid, "sessionId": sid, "cwd": str(bot),
        "startedAt": 1793790000000, "procStart": "Wed Nov  4 12:20:00 2026",
        "version": "2.1.318", "kind": "interactive", "entrypoint": "cli", "pidDomain": "darwin"}
    if adapter.kernel_start.startswith("Linux:"):
        _, ticks, domain = adapter.kernel_start.split(":", 2)
        value.update(procStart=ticks, pidDomain=domain, version="2.1.316")
    path.write_text(json.dumps(value))
    return path


@pytest.fixture
def older(bound):
    b = bound
    (b.bot / "data" / native.NAME).unlink()
    (b.bot / "data/.spawn").touch()
    b.provider = provider_record(b.bot, b.account, b.adapter, b.receipt["session_id"])
    b.adapter.calls.clear()
    return b


@pytest.fixture
def older_linux(older):
    b = older
    b.adapter.kernel_start = "Linux:" + LINUX_START + ":" + LINUX_DOMAIN
    b.provider = provider_record(b.bot, b.account, b.adapter, b.receipt["session_id"])
    return b


def test_exact_session_continues_despite_newer_decoy_and_requires_matching_capture(bound):
    b = bound
    decoy = Path(b.receipt["transcript"]).with_name(OTHER + ".jsonl")
    decoy.write_bytes(b"newer unrelated headless session\n")
    proof = native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="update-one")
    assert proof["session"]["session_id"] == b.receipt["session_id"]
    assert json.loads(json.dumps(proof)) == proof
    assert native.launch(b.bot, b.label, b.tmpdir, b.account) == ("resume", b.receipt["session_id"])
    with pytest.raises(native.NativeSessionError, match="not confirmed"):
        native.confirm(b.bot, expected=proof["session"])
    pending = (b.bot / "data" / native.NAME).read_bytes()
    with pytest.raises(native.NativeSessionError, match="retained launch identity"):
        native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter,
                       session_start(b.bot, b.account, OTHER, source="resume"), caller=123)
    assert (b.bot / "data" / native.NAME).read_bytes() == pending
    b.adapter.pid += 1
    payload = session_start(b.bot, b.account, b.receipt["session_id"], source="resume")
    # Native resume includes optional metrics and still has no permission_mode.
    payload.update(context_tokens=3, estimated_cache_write_usd=0.0,
                   prompt_cache_likely_expired=False, seconds_since_last_response=1)
    native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter, payload, caller=os.getpid())
    confirmed = native.confirm(b.bot, expected=proof["session"])
    assert confirmed["process"] != proof["session"]["process"]
    assert confirmed["session_id"] == b.receipt["session_id"]
    assert all(name == "native_session" for name, _ in b.adapter.calls)
    assert all(not args[4] for _, args in b.adapter.calls)


@pytest.mark.parametrize("source", ["clear", "resume", "fork"])
def test_clear_resume_or_fork_rotates_identity_only_inside_the_recorded_process(bound, source):
    # An in-pane /clear, /resume or fork changes the conversation on screen. The
    # receipt follows it, so the next plain restart continues that one (#2697).
    b = bound
    payload = session_start(b.bot, b.account, OTHER, source=source)
    Path(payload["transcript_path"]).write_bytes(b"the conversation now on screen\n")
    native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter, payload, caller=123)
    assert native.read(b.bot)["session_id"] == OTHER
    assert b.adapter.calls[-1][1][3] == 123
    before = (b.bot / "data" / native.NAME).read_bytes()
    b.adapter.pid += 1
    with pytest.raises(native.NativeSessionError, match="recorded native process"):
        native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter,
                       session_start(b.bot, b.account, SID, source=source), caller=123)
    assert (b.bot / "data" / native.NAME).read_bytes() == before
    assert native.launch(b.bot, b.label, b.tmpdir, b.account) == ("resume", OTHER)


@pytest.mark.parametrize("source", ["compact", "startup"])
def test_a_compaction_or_startup_never_changes_the_recorded_identity(bound, source):
    b = bound
    payload = session_start(b.bot, b.account, OTHER, source=source)
    Path(payload["transcript_path"]).write_bytes(b"another conversation\n")
    before = (b.bot / "data" / native.NAME).read_bytes()
    with pytest.raises(native.NativeSessionError, match="recorded native process"):
        native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter, payload, caller=123)
    assert (b.bot / "data" / native.NAME).read_bytes() == before
    assert native.launch(b.bot, b.label, b.tmpdir, b.account) == ("resume", b.receipt["session_id"])


def test_headless_or_foreign_hook_cannot_replace_retained_identity(bound):
    b = bound
    before = (b.bot / "data" / native.NAME).read_bytes()
    b.adapter.reject_caller = True
    with pytest.raises(native.NativeSessionError, match="observation"):
        native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter,
                       session_start(b.bot, b.account, b.receipt["session_id"]), caller=999)
    assert (b.bot / "data" / native.NAME).read_bytes() == before
    b.adapter.reject_caller = False
    with pytest.raises(native.NativeSessionError):
        native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter,
                       session_start(b.bot, b.account, OTHER), caller=123)
    assert (b.bot / "data" / native.NAME).read_bytes() == before


@pytest.mark.parametrize("source", ["compact", "clear"])
@pytest.mark.parametrize("where", ["projects/example-checkout", "memory"])
def test_session_working_below_the_bot_directory_is_captured_and_resumed(bound, monkeypatch, capsys, where, source):
    # SessionStart names the session's current directory, which follows its shell
    # into a checkout. The composed hook command drives this entry with the payload.
    import io
    import sys
    from claudlobby import supervision_inventory
    from claudlobby.standalone import resources
    b = bound
    monkeypatch.setattr(resources, "get_resources", lambda: b.adapter.package)
    monkeypatch.setattr(supervision_inventory, "Adapter", lambda _package: b.adapter)
    sid = OTHER if source == "clear" else b.receipt["session_id"]
    (b.bot / where).mkdir(parents=True)
    payload = {**session_start(b.bot, b.account, sid, source=source), "cwd": str(b.bot / where)}
    Path(payload["transcript_path"]).write_bytes(b"context after the session moved into a subdirectory\n")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    args = SimpleNamespace(root=b.bot.parent, directory=b.bot, label=b.label, tmpdir=b.tmpdir, action="capture")
    assert native.entry(args) == 0, capsys.readouterr().err
    receipt = native.read(b.bot)
    assert receipt["session_id"] == sid and receipt["cwd"] == str(b.bot)
    assert native.launch(b.bot, b.label, b.tmpdir, b.account) == ("resume", sid)


@pytest.mark.parametrize("where", ["parent", "another bot", "name-prefix sibling", "unrelated",
                                   "dot-dot escape", "symlink out", "relative", "missing", "nul byte",
                                   "dot-dot inside", "symlink inside"])
def test_session_outside_or_redirected_in_the_bot_directory_is_refused_before_observation(bound, tmp_path, where):
    # The bot directory or one below it, named without redirection: a `..` or a
    # symlink is refused even where it stays inside (#2697).
    b = bound
    elsewhere, another = tmp_path / "elsewhere", b.bot.parent / "another-bot"
    for directory in (elsewhere, another, b.bot / "projects", Path(str(b.bot) + "-two"), b.bot / "memory"):
        directory.mkdir(exist_ok=True)
    (b.bot / "projects" / "link").symlink_to(elsewhere, target_is_directory=True)
    (b.bot / "projects" / "inner").symlink_to(b.bot / "memory", target_is_directory=True)
    cwd = {"parent": str(b.bot.parent), "another bot": str(another),
           "name-prefix sibling": str(b.bot) + "-two", "unrelated": str(elsewhere),
           "dot-dot escape": str(b.bot / "projects" / ".." / ".." / "another-bot"),
           "symlink out": str(b.bot / "projects" / "link"), "relative": "projects",
           "missing": None, "nul byte": str(b.bot / "projects") + "\0",
           "dot-dot inside": str(b.bot / "projects" / ".." / "memory"),
           "symlink inside": str(b.bot / "projects" / "inner")}[where]
    payload = {**session_start(b.bot, b.account, b.receipt["session_id"], source="compact"), "cwd": cwd}
    if cwd is None:
        del payload["cwd"]
    before, calls = (b.bot / "data" / native.NAME).read_bytes(), len(b.adapter.calls)
    with pytest.raises(native.NativeSessionError, match="unsupported native SessionStart identity"):
        native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter, payload, caller=123)
    assert (b.bot / "data" / native.NAME).read_bytes() == before
    assert len(b.adapter.calls) == calls


def _named_context():
    return SimpleNamespace(paths=object(), fleet=SimpleNamespace(name="example"), bot_id="worker")


def _capture_entry(b, monkeypatch, payload, *, context):
    """The composed SessionStart hook's `_native-session capture`, through the private CLI entry."""
    import io
    import sys
    from claudlobby import supervision_inventory
    from claudlobby.standalone import resources
    monkeypatch.setattr(resources, "get_resources", lambda: b.adapter.package)
    monkeypatch.setattr(supervision_inventory, "Adapter", lambda _package: b.adapter)
    monkeypatch.setattr(native, "_context", context)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    args = SimpleNamespace(root=b.bot.parent, directory=b.bot, label=b.label, tmpdir=b.tmpdir, action="capture")
    return native.entry(args)


def _refusals(root):
    from tests.plane_fixtures import ro
    with ro(root) as conn:
        return [{**dict(row), "detail": json.loads(row["detail"])} for row in conn.execute(
            "SELECT severity, emitter, subject_kind, subject_alias, detail FROM events"
            " WHERE kind = 'system' AND event = 'native_capture_refused'")]


def test_a_refused_capture_is_recorded_for_its_bot_not_only_shown_on_the_pane(bound, monkeypatch, capsys):
    b = bound
    initialize_plane(b.bot.parent)
    context = _named_context()
    before = (b.bot / "data" / native.NAME).read_bytes()
    b.adapter.pid += 1  # a SessionStart from another process than the recorded one
    payload = session_start(b.bot, b.account, OTHER, source="clear")
    assert _capture_entry(b, monkeypatch, payload, context=lambda *_: (context, b.account)) == 6
    assert "does not belong to the recorded native process" in capsys.readouterr().err
    assert (b.bot / "data" / native.NAME).read_bytes() == before
    (row,) = _refusals(b.bot.parent)
    assert (row["severity"], row["emitter"]) == ("notice", "native-session")
    assert (row["subject_kind"], row["subject_alias"]) == ("actor", "bot:example/worker")
    assert row["detail"]["data"] == {"label": b.label,
                                     "reason": "SessionStart does not belong to the recorded native process"}
    # A capture that binds records nothing.
    b.adapter.pid -= 1
    Path(payload["transcript_path"]).write_bytes(b"the conversation now on screen\n")
    assert _capture_entry(b, monkeypatch, payload, context=lambda *_: (context, b.account)) == 0
    assert len(_refusals(b.bot.parent)) == 1


def test_a_capture_refused_before_its_bot_is_known_is_recorded_for_the_host(bound, monkeypatch, capsys):
    b = bound
    initialize_plane(b.bot.parent)

    def unknown(*_):
        raise native.NativeSessionError("native session target is not in committed configuration")
    payload = session_start(b.bot, b.account, b.receipt["session_id"], source="compact")
    assert _capture_entry(b, monkeypatch, payload, context=unknown) == 6
    assert "not in committed configuration" in capsys.readouterr().err
    (row,) = _refusals(b.bot.parent)
    assert (row["severity"], row["subject_kind"]) == ("notice", "host")
    assert row["detail"]["data"] == {"label": b.label,
                                     "reason": "native session target is not in committed configuration"}


def test_a_refusal_the_plane_cannot_take_says_so_on_the_pane(bound, monkeypatch, capsys):
    b = bound  # no plane is initialized under this root
    context = _named_context()
    b.adapter.reject_caller = True
    payload = session_start(b.bot, b.account, b.receipt["session_id"])
    assert _capture_entry(b, monkeypatch, payload, context=lambda *_: (context, b.account)) == 6
    err = capsys.readouterr().err
    assert "native continuation unavailable: native process/session observation is unavailable" in err
    assert "native_capture_refused not recorded: " in err


def test_only_the_capture_records_a_refusal(bound, monkeypatch):
    from claudlobby import supervision_inventory
    from claudlobby.standalone import resources
    from claudlobby.plane import emit_api
    b = bound
    monkeypatch.setattr(resources, "get_resources", lambda: b.adapter.package)
    monkeypatch.setattr(supervision_inventory, "Adapter", lambda _package: b.adapter)
    monkeypatch.setattr(emit_api, "emit_batch", lambda *a, **k: pytest.fail("recorded a refusal"))
    (b.bot / "data" / native.NAME).write_bytes(b"invalid receipt")
    for action in ("confirm", "launch"):
        args = SimpleNamespace(root=b.bot.parent, directory=b.bot, label=b.label, tmpdir=b.tmpdir, action=action)
        assert native.entry(args) == 6


@pytest.mark.parametrize("drift", ["account", "label", "tmpdir", "transcript"])
def test_continuation_refuses_binding_drift_without_overwriting_receipt(bound, drift):
    b = bound
    before = (b.bot / "data" / native.NAME).read_bytes()
    if drift == "transcript":
        changed = deepcopy(native.read(b.bot)); changed["transcript"] = str(b.account / "foreign.jsonl")
        native._write(b.bot, changed, expected=native.read(b.bot))
        before = (b.bot / "data" / native.NAME).read_bytes()
    with pytest.raises(native.NativeSessionError):
        native.launch(b.bot, "foreign" if drift == "label" else b.label,
                      b.tmpdir / "other" if drift == "tmpdir" else b.tmpdir,
                      b.account / "other" if drift == "account" else b.account)
    assert (b.bot / "data" / native.NAME).read_bytes() == before


def _saved_with(b, field, other):
    """A proof of the session, on disk too, in which one value of the transcript is another than the one it has now."""
    proof = native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="original")
    image = {**proof["transcript"], field: other}
    session = {**proof["session"], "checkpoint": image}
    native._write(b.bot, session, expected=proof["session"])
    return {**proof, "session": session, "transcript": image}


# macOS gives a volume its device number when it mounts it: after a restart the same file can have another one (#3988).
SAVED_WITH = pytest.mark.parametrize("field, other", [("device", 0), ("inode", 0), ("tail_sha256", "0" * 64)])


@SAVED_WITH
def test_a_stopped_session_is_the_same_one_although_its_device_number_changed(bound, field, other):
    proof = _saved_with(bound, field, other)
    if field == "device":
        bot_operations.verify_checkpoint_after_stop(bound.bot, proof)
    else:
        with pytest.raises(native.NativeSessionError, match="differs from the original proof"):
            bot_operations.verify_checkpoint_after_stop(bound.bot, proof)


@SAVED_WITH
def test_a_stopped_session_starts_again_although_its_device_number_changed(bound, field, other):
    b = bound
    proof = _saved_with(b, field, other)
    if field == "device":
        assert native.launch(b.bot, b.label, b.tmpdir, b.account) == ("resume", b.receipt["session_id"])
    else:
        with pytest.raises(native.NativeSessionError, match="changed before continuation launch"):
            native.launch(b.bot, b.label, b.tmpdir, b.account)
        assert native.read(b.bot) == proof["session"]


@pytest.mark.parametrize("mutation", ["prefix", "truncate", "replacement"])
def test_stopped_proof_allows_appended_session_end_but_refuses_lost_prefix(bound, mutation):
    b = bound
    proof = native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="original")
    transcript = Path(b.receipt["transcript"])
    transcript.write_bytes(transcript.read_bytes() + b"appended SessionEnd bytes\n")
    bot_operations.verify_checkpoint_after_stop(b.bot, proof)
    if mutation == "prefix":
        data = transcript.read_bytes(); transcript.write_bytes(b"X" + data[1:])
    elif mutation == "truncate":
        transcript.write_bytes(b"short\n")
    else:
        replacement = transcript.with_suffix(".replacement")
        replacement.write_bytes(transcript.read_bytes()); replacement.replace(transcript)
    with pytest.raises(native.NativeSessionError):
        bot_operations.verify_checkpoint_after_stop(b.bot, proof)


def test_prior_spawn_without_receipt_requires_explicit_adoption(tmp_path):
    bot = tmp_path / "bot"; (bot / "data").mkdir(parents=True)
    (bot / "data/.spawn").touch()
    with pytest.raises(native.NativeSessionError, match="adoption"):
        native.launch(bot, "example.worker", tmp_path / "tmux", tmp_path / "account")
    assert not (bot / "data" / native.NAME).exists()


def test_absent_receipt_adopts_exact_pane_pid_despite_newer_decoy_and_optional_handoff(older):
    b = older
    provider_bytes = b.provider.read_bytes()
    decoy = b.provider.with_name(str(b.adapter.pid + 1) + ".json")
    decoy.write_text(json.dumps({**json.loads(provider_bytes), "pid": b.adapter.pid + 1, "sessionId": OTHER}))
    os.utime(decoy, ns=(decoy.stat().st_atime_ns, b.provider.stat().st_mtime_ns + 1_000_000_000))
    transcript_decoy = Path(b.receipt["transcript"]).with_name(OTHER + ".jsonl")
    transcript_decoy.write_bytes(b"newer unrelated session\n")
    os.utime(transcript_decoy, ns=(transcript_decoy.stat().st_atime_ns,
                                 Path(b.receipt["transcript"]).stat().st_mtime_ns + 1_000_000_000))
    optional = b.bot / "data/.handoff-request"
    optional.write_bytes(b'{"request_id":"original-unknown","state":"pending"}\n')
    original_optional = optional.read_bytes(), optional.stat().st_ino

    proof = bot_operations.save_planned_checkpoint(b.bot, b.label, str(b.tmpdir), b.adapter,
                                                  operation_id="original-update")
    assert proof["kind"] == "native-session-v1" and proof["operation_id"] == "original-update"
    assert proof["session"]["session_id"] == b.receipt["session_id"]
    assert proof["session"]["process"] == f"{b.adapter.generation}:{b.adapter.pid}"
    assert proof["session"]["provider_start"] == b.adapter.kernel_start
    assert native.read(b.bot) == proof["session"] and not proof["session"]["pending"]
    assert all(args[3:] == (None, True) for _, args in b.adapter.calls)
    bot_operations.verify_checkpoint_after_stop(b.bot, proof)
    assert native.launch(b.bot, b.label, b.tmpdir, b.account) == ("resume", b.receipt["session_id"])
    assert native.read(b.bot)["provider_start"] == b.adapter.kernel_start
    b.adapter.pid += 2
    native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter,
                   session_start(b.bot, b.account, b.receipt["session_id"], source="resume"), caller=123)
    assert native.confirm(b.bot, expected=proof["session"])["session_id"] == b.receipt["session_id"]
    assert "provider_start" not in native.read(b.bot)
    assert (optional.read_bytes(), optional.stat().st_ino) == original_optional
    assert b.provider.read_bytes() == provider_bytes
    assert all(name == "native_session" for name, _ in b.adapter.calls)


def test_linux_adoption_matches_exact_pid_start_machine_and_namespace_then_resumes(older_linux):
    b = older_linux
    decoy = b.provider.with_name(str(b.adapter.pid + 1) + ".json")
    decoy.write_text(json.dumps({**json.loads(b.provider.read_bytes()), "pid": b.adapter.pid + 1, "sessionId": OTHER}))
    proof = native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="original-linux")
    assert proof["session"]["session_id"] == b.receipt["session_id"]
    assert proof["session"]["provider_start"] == b.adapter.kernel_start
    assert native.read(b.bot) == proof["session"]
    native.verify_live(b.bot, proof, b.adapter)
    native.verify(b.bot, proof)
    assert native.launch(b.bot, b.label, b.tmpdir, b.account) == ("resume", b.receipt["session_id"])
    assert native.read(b.bot)["provider_start"] == b.adapter.kernel_start
    b.adapter.pid += 2
    native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter,
                   session_start(b.bot, b.account, b.receipt["session_id"], source="resume"), caller=123)
    assert "provider_start" not in native.confirm(b.bot, expected=proof["session"])
    assert all(name == "native_session" for name, _ in b.adapter.calls)


@pytest.mark.parametrize("drift", ["machine-id", "pid-namespace", "start-ticks"])
def test_linux_adoption_refuses_mismatched_provider_kernel_binding_without_receipt(older_linux, drift):
    b = older_linux
    value = json.loads(b.provider.read_bytes())
    if drift == "machine-id":
        value["pidDomain"] = "linux:" + "1" * 32 + ":pid:[4026531836]"
    elif drift == "pid-namespace":
        value["pidDomain"] = "linux:" + "0" * 32 + ":pid:[4026531837]"
    else:
        value["procStart"] = str(int(LINUX_START) + 1)
    b.provider.write_text(json.dumps(value))
    before = b.provider.read_bytes()
    with pytest.raises(native.NativeSessionError):
        native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="original-linux")
    assert not (b.bot / "data" / native.NAME).exists()
    assert b.provider.read_bytes() == before and (b.bot / "data/.spawn").exists()
    assert all(name == "native_session" for name, _ in b.adapter.calls)


@pytest.mark.parametrize("drift", ["stale-start", "cwd", "account", "pid"])
def test_absent_receipt_refuses_provider_drift_without_publishing_or_waiting(older, monkeypatch, drift):
    b = older
    value = json.loads(b.provider.read_bytes())
    if drift == "stale-start":
        value["procStart"] = "Tue Nov  3 12:20:00 2026"
    elif drift == "cwd":
        value["cwd"] = str(b.bot.parent / "other-bot")
    elif drift == "account":
        other = b.account.parent / "other-account/sessions"; other.mkdir(parents=True)
        b.provider.rename(other / b.provider.name)
    elif drift == "pid":
        value["pid"] += 1
    if drift != "account":
        b.provider.write_text(json.dumps(value))
    monkeypatch.setattr(bot_operations.time, "sleep", lambda _: pytest.fail("permanent identity errors must not wait"))
    with pytest.raises(bot_operations.BotLifecycleError):
        bot_operations.save_planned_checkpoint(b.bot, b.label, str(b.tmpdir), b.adapter, operation_id="original")
    assert not (b.bot / "data" / native.NAME).exists()
    assert (b.bot / "data/.spawn").exists()
    assert all(name == "native_session" for name, _ in b.adapter.calls)


@pytest.mark.parametrize("invalid", ["malformed-receipt", "wrong-account-receipt", "symlink-provider", "oversize-provider"])
def test_adoption_never_replaces_invalid_existing_evidence(older, invalid):
    b = older
    receipt = b.bot / "data" / native.NAME
    if invalid == "malformed-receipt":
        receipt.write_bytes(b"{malformed original receipt\n")
    elif invalid == "wrong-account-receipt":
        receipt.write_text(json.dumps({**b.receipt, "account": str(b.account.parent / "foreign")}))
    elif invalid == "symlink-provider":
        target = b.provider.with_suffix(".original")
        b.provider.rename(target); b.provider.symlink_to(target)
    else:
        b.provider.write_bytes(b" " * (native.TAIL_BYTES + 1))
    before = receipt.read_bytes() if receipt.exists() else None
    with pytest.raises((native.NativeSessionError, OSError)):
        native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="original")
    assert (receipt.read_bytes() if receipt.exists() else None) == before
    if before is not None:
        assert b.adapter.calls == []


def test_adoption_rereads_provider_clear_identity_before_publication(older, monkeypatch):
    b = older
    original_observe, observations = native.observe, []
    def clear_during_second_observation(*args, **kwargs):
        observed = original_observe(*args, **kwargs)
        observations.append(observed)
        if len(observations) == 2:
            provider_record(b.bot, b.account, b.adapter, OTHER)
            Path(b.receipt["transcript"]).with_name(OTHER + ".jsonl").write_bytes(b"new clear context\n")
        return observed
    monkeypatch.setattr(native, "observe", clear_during_second_observation)
    with pytest.raises(native.NativeSessionError, match="session changed"):
        native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="original")
    assert not (b.bot / "data" / native.NAME).exists()
    assert json.loads(b.provider.read_bytes())["sessionId"] == OTHER


def test_adopted_legacy_process_tracks_clear_until_new_hook_confirms_resume(older):
    b = older
    old = native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="original")
    provider_record(b.bot, b.account, b.adapter, OTHER)
    Path(b.receipt["transcript"]).with_name(OTHER + ".jsonl").write_bytes(b"context after legacy clear\n")
    refreshed = native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="original")
    assert refreshed["session"]["session_id"] == OTHER
    assert refreshed["session"]["provider_start"] == old["session"]["provider_start"]
    with pytest.raises(native.NativeSessionError):
        native.verify(b.bot, old)
    assert native.launch(b.bot, b.label, b.tmpdir, b.account) == ("resume", OTHER)
    assert native.read(b.bot)["provider_start"] == b.adapter.kernel_start
    b.adapter.pid += 1
    native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter,
                   session_start(b.bot, b.account, OTHER, source="resume"), caller=123)
    assert "provider_start" not in native.confirm(b.bot, expected=refreshed["session"])
    b.provider.unlink()
    b.adapter.calls.clear()
    hooked = native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="later")
    assert hooked["session"]["session_id"] == OTHER
    assert all(args[3:] == (None, False) for _, args in b.adapter.calls)


@pytest.mark.parametrize("drift", ["process", "account"])
def test_adopted_legacy_receipt_refuses_changed_process_or_account(older, monkeypatch, drift):
    b = older
    native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="original")
    before = (b.bot / "data" / native.NAME).read_bytes()
    if drift == "process":
        b.adapter.pid += 1
        provider_record(b.bot, b.account, b.adapter, OTHER)
    else:
        account = b.account.parent / "foreign-account"
        provider_record(b.bot, account, b.adapter, OTHER)
        monkeypatch.setattr(native, "_context", lambda *_: (object(), account))
    with pytest.raises(native.NativeSessionError):
        native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="original")
    assert (b.bot / "data" / native.NAME).read_bytes() == before


def test_absent_receipt_waits_for_idle_then_adopts_in_same_operation(older, monkeypatch):
    b = older
    b.adapter.idle = False
    waits = []
    def become_idle(seconds):
        assert native.read(b.bot) is None
        waits.append(seconds); b.adapter.idle = True
    monkeypatch.setattr(bot_operations.time, "sleep", become_idle)
    proof = bot_operations.save_planned_checkpoint(b.bot, b.label, str(b.tmpdir), b.adapter,
                                                  operation_id="original")
    assert len(waits) == 1 and proof["operation_id"] == "original"
    assert proof["session"]["session_id"] == b.receipt["session_id"]
    assert all(name == "native_session" for name, _ in b.adapter.calls)


def test_native_observation_refuses_a_second_window_on_the_private_session():
    from claudlobby.supervision_inventory import Adapter
    from tests.test_message_transport import _private_recipient

    with _private_recipient("native-window") as (tmux, _, _, peer, _):
        bot = peer.root / peer.session
        bot.mkdir()
        (bot / "bot.conf").write_text(f"BOT_SERVICE={peer.socket}\nTMUX_TMPDIR={peer.tmux_tmpdir}\n")
        args = (Adapter(), bot, peer.socket, peer.tmux_tmpdir)
        original = native.observe(*args, process_start=True)
        tmux("new-window", "-d", "-t", "=worker:", "-n", "other", "cat")
        with pytest.raises(native.NativeSessionError, match="observation is unavailable"):
            native.observe(*args, process_start=True)
        tmux("kill-window", "-t", "=worker:other")
        assert native.observe(*args, process_start=True) == original


def test_native_observer_reports_actual_kernel_start_without_starting_processes(tmp_path, monkeypatch):
    from claudlobby.standalone.supervision_inventory import Adapter

    bot, tmpdir = tmp_path / "worker", tmp_path / "tmux"
    bot.mkdir(); tmpdir.mkdir()
    (bot / "bot.conf").write_text(f'BOT_SERVICE="example.worker"\nTMUX_TMPDIR="{tmpdir}"\n')
    # Only tmux queries are substituted. Read this pytest process's real kernel start.
    tmux = tmp_path / "tmux-bin"
    tmux.write_text(f"""#!/bin/sh
case "$3" in
    list-panes) echo '0:{os.getpid()}:1700000000:%7' ;;
    capture-pane) [ "$5" = %7 ] || exit 3; echo 'working' ;;
    *) exit 3 ;;
esac
""")
    tmux.chmod(0o700)
    monkeypatch.setenv("TMUX_BIN", str(tmux))
    monkeypatch.setenv("TZ", "Pacific/Honolulu")
    result = native.observe(Adapter(), bot, "example.worker", tmpdir, process_start=True)
    if os.uname().sysname == "Linux":
        process = Path("/proc") / str(os.getpid())
        ticks = (process / "stat").read_text().rsplit(")", 1)[1].split()[19]
        expected = ticks + ":linux:" + Path("/etc/machine-id").read_text().strip() + ":" + os.readlink(process / "ns/pid")
    else:
        expected = subprocess.check_output(["ps", "-p", str(os.getpid()), "-o", "lstart="],
                                          env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}, text=True).strip()
    assert result == {"process": f"1700000000:{os.getpid()}", "idle": False,
                      "process_start": os.uname().sysname + ":" + expected}


def test_busy_then_idle_completes_one_checkpoint_without_model_send(bound, monkeypatch):
    b = bound
    b.adapter.idle = False
    sleeps = []
    def idle_after_wait(seconds):
        sleeps.append(seconds); b.adapter.idle = True
    monkeypatch.setattr(bot_operations.time, "sleep", idle_after_wait)
    proof = bot_operations.save_planned_checkpoint(b.bot, b.label, b.tmpdir, b.adapter,
                                                 operation_id="original")
    assert sleeps and proof["operation_id"] == "original"
    assert proof["session"]["session_id"] == b.receipt["session_id"]
    assert all(name == "native_session" for name, _ in b.adapter.calls)


def test_permanent_identity_error_does_not_wait_or_replace_receipt(bound, monkeypatch):
    b = bound
    before = (b.bot / "data" / native.NAME).read_bytes()
    b.adapter.pid += 1
    monkeypatch.setattr(bot_operations.time, "sleep", lambda _: pytest.fail("identity drift must not wait"))
    with pytest.raises(bot_operations.BotLifecycleError, match="recorded process"):
        bot_operations.save_planned_checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="original")
    assert (b.bot / "data" / native.NAME).read_bytes() == before


def test_checkpoint_does_not_overwrite_clear_captured_during_final_observation(bound, monkeypatch):
    b = bound
    original_observe = native.observe
    observations = []
    newer = []
    def clear_after_observation(*args, **kwargs):
        current = original_observe(*args, **kwargs)
        observations.append(current)
        if len(observations) == 2:
            payload = session_start(b.bot, b.account, OTHER, source="clear")
            Path(payload["transcript_path"]).write_bytes(b"new clear session context\n")
            native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter, payload, caller=123)
            newer.append((b.bot / "data" / native.NAME).read_bytes())
        return current
    monkeypatch.setattr(native, "observe", clear_after_observation)
    with pytest.raises(native.NativeSessionError):
        native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="original")
    assert newer and (b.bot / "data" / native.NAME).read_bytes() == newer[0]
    assert native.read(b.bot)["session_id"] == OTHER


@pytest.mark.parametrize("version,accepted", [("2.1.318", True), ("2.1.256", False), (None, False)])
def test_native_resume_measures_authored_provider_on_composed_path(tmp_path, monkeypatch, version, accepted):
    import shlex
    from claudlobby import composer
    from tests.conftest import _write_exec
    from tests.test_claude_version import _paths, _version_tool_path
    canonical = _version_tool_path(tmp_path)
    provider, decoy = tmp_path / "configured-provider", tmp_path / "ambient-provider"
    executed, wrong = tmp_path / "configured-executed", tmp_path / "ambient-executed"
    _write_exec(provider, "#!/bin/bash\nprintf '%s' \"$*\" > " + shlex.quote(str(executed)) +
                "\nprintf '%s\\n' '" + (version + " (Claude Code)" if version else "broken provider") + "'\n")
    _write_exec(decoy, "#!/bin/bash\ntouch " + shlex.quote(str(wrong)) + "\necho '9.9.9 (Claude Code)'\n")
    context = SimpleNamespace(paths=_paths(tmp_path), bot_id="worker",
        fleet=SimpleNamespace(bots={"worker": SimpleNamespace(env={"CLAUDE_BIN": str(provider)})}))
    monkeypatch.setattr(composer, "_scheduler_tool_path", lambda paths: canonical)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_BIN", str(decoy))
    if accepted:
        native.require_provider(context)
    else:
        with pytest.raises(native.NativeSessionError, match="2.1.256" if version else "broken provider"):
            native.require_provider(context)
    assert executed.read_text() == "--version"
    assert not wrong.exists()
    assert os.environ["PATH"] == "/usr/bin:/bin" and os.environ["CLAUDE_BIN"] == str(decoy)


def test_clear_capture_keeps_new_identity_when_checkpoint_is_published_first(bound, monkeypatch):
    b = bound
    original_write = native._write
    interleaved = []
    def checkpoint_before_capture_write(bot, value, **kwargs):
        if value["session_id"] == OTHER and not interleaved:
            interleaved.append(native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter,
                                                operation_id="original"))
        return original_write(bot, value, **kwargs)
    monkeypatch.setattr(native, "_write", checkpoint_before_capture_write)
    payload = session_start(b.bot, b.account, OTHER, source="clear")
    Path(payload["transcript_path"]).write_bytes(b"new clear context\n")
    native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter, payload, caller=123)
    current = native.read(b.bot)
    assert interleaved and current["session_id"] == OTHER and current["checkpoint"] is None
    with pytest.raises(native.NativeSessionError):
        native.verify(b.bot, interleaved[0])


@pytest.mark.parametrize(("state", "expected_rc"), [
    ("pending", 75), ("confirmed", 0), ("missing", 6), ("malformed", 6),
    ("wrong-account", 6), ("wrong-process", 6),
])
def test_confirm_entry_distinguishes_pending_hook_from_fatal_identity_errors(bound, monkeypatch, state, expected_rc):
    from claudlobby import supervision_inventory
    from claudlobby.standalone import resources
    b = bound
    monkeypatch.setattr(resources, "get_resources", lambda: b.adapter.package)
    monkeypatch.setattr(supervision_inventory, "Adapter", lambda _package: b.adapter)
    path = b.bot / "data" / native.NAME
    if state == "missing":
        path.unlink()
    elif state == "malformed":
        path.write_bytes(b"invalid original receipt")
    elif state != "confirmed":
        receipt = native.read(b.bot)
        changed = {**receipt, "pending": state in {"pending", "wrong-account"}}
        if state == "wrong-account": changed["account"] = str(b.bot / "another-account")
        if state == "wrong-process": changed["process"] = "1:2"
        native._write(b.bot, changed, expected=receipt)
    before = path.read_bytes() if path.exists() else None
    args = SimpleNamespace(root=b.bot.parent, directory=b.bot, label=b.label, tmpdir=b.tmpdir, action="confirm")
    assert native.entry(args) == expected_rc
    assert (path.read_bytes() if path.exists() else None) == before


def test_pending_confirmation_checks_expected_uuid_before_waiting(bound):
    b = bound
    native.launch(b.bot, b.label, b.tmpdir, b.account)
    with pytest.raises(native.NativeSessionError, match="differs from the original checkpoint") as error:
        native.confirm(b.bot, expected={**b.receipt, "session_id": OTHER})
    assert not isinstance(error.value, native.NativeSessionPending)


def test_renew_retains_a_new_identity_that_the_next_launch_starts_fresh(bound):
    """#2696: a fresh restart renews the receipt; the launch after it starts that identity."""
    b = bound
    renewed = native.renew(b.bot, b.label, b.tmpdir, b.account)
    assert renewed == native.read(b.bot) and renewed["session_id"] != b.receipt["session_id"]
    assert renewed["pending"] is True and renewed["process"] is None and renewed["checkpoint"] is None
    assert Path(renewed["transcript"]).name == renewed["session_id"] + ".jsonl"
    assert Path(b.receipt["transcript"]).read_bytes() == b"retained native context\n"
    # A launch that never reaches SessionStart retries the same new identity.
    for _ in range(2):
        assert native.launch(b.bot, b.label, b.tmpdir, b.account) == ("fresh", renewed["session_id"])
    # The retired process, still running until the unit restarts, cannot claim it.
    with pytest.raises(native.NativeSessionError, match="retained launch identity"):
        native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter,
                       session_start(b.bot, b.account, b.receipt["session_id"], source="compact"),
                       caller=os.getpid())
    b.adapter.pid += 1
    native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter,
                   session_start(b.bot, b.account, renewed["session_id"]), caller=os.getpid())
    assert native.confirm(b.bot, expected=renewed)["session_id"] == renewed["session_id"]


def test_renew_lets_an_older_bot_without_a_receipt_start_fresh(older):
    b = older
    with pytest.raises(native.NativeSessionError, match="older bot needs explicit native session adoption"):
        native.launch(b.bot, b.label, b.tmpdir, b.account)
    renewed = native.renew(b.bot, b.label, b.tmpdir, b.account)
    assert native.launch(b.bot, b.label, b.tmpdir, b.account) == ("fresh", renewed["session_id"])


def _start_cut_off(b, *, mark="4242\n"):
    """A fresh start whose Claude came up and that ended before its first input: Claude Code
    writes the transcript with that input, so there is none. The start's own mark is left."""
    starting = b.bot.parent / "state/pane-send" / f"{b.label}--{b.bot.name}.starting"
    starting.parent.mkdir(parents=True)
    starting.write_text(mark)
    native.renew(b.bot, b.label, b.tmpdir, b.account)
    mode, sid = native.launch(b.bot, b.label, b.tmpdir, b.account)
    assert mode == "fresh"
    b.adapter.pid += 1
    native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter, session_start(b.bot, b.account, sid),
                   caller=os.getpid())
    receipt = native.read(b.bot)
    assert receipt["process"] is not None and not Path(receipt["transcript"]).exists()
    return receipt, starting


@pytest.mark.parametrize("earlier_input", [False, True])
@pytest.mark.parametrize("mark", ["4242\n", ""])
def test_a_start_cut_off_before_its_first_input_begins_a_new_session(bound, mark, earlier_input):
    """The mark counts by being there: a power cut can leave it empty."""
    b = bound
    cut, starting = _start_cut_off(b, mark=mark)
    if earlier_input:  # what the session before was given
        (b.bot / "data/.turn-input").touch()
        os.utime(b.bot / "data/.turn-input", ns=(0, starting.stat().st_mtime_ns - 1))
    mode, sid = native.launch(b.bot, b.label, b.tmpdir, b.account, starting=starting)
    begun = native.read(b.bot)
    assert mode == "fresh" and sid == begun["session_id"] != cut["session_id"]
    assert begun["pending"] is True and begun["process"] is None and begun["checkpoint"] is None
    assert native.predecessor(b.bot, sid) == b.receipt["session_id"]
    # Cut off once more before Claude is up, the next start begins that same session.
    assert native.launch(b.bot, b.label, b.tmpdir, b.account, starting=starting) == ("fresh", sid)
    b.adapter.pid += 1
    native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter, session_start(b.bot, b.account, sid),
                   caller=os.getpid())
    assert native.confirm(b.bot, expected=begun)["session_id"] == sid
    assert starting.read_text() == mark


@pytest.mark.parametrize("missing", ["mark", "no input since", "no checkpoint"])
def test_a_session_without_a_transcript_is_refused_unless_its_start_was_cut_off(bound, missing):
    b = bound
    cut, starting = _start_cut_off(b)
    if missing == "mark":  # every start that ends removes it
        starting.unlink()
    elif missing == "no input since":
        (b.bot / "data/.turn-input").touch()
        os.utime(b.bot / "data/.turn-input", ns=(0, starting.stat().st_mtime_ns + 1))
    else:
        image = {"device": 1, "inode": 1, "size": 1, "tail_sha256": "0" * 64}
        native._write(b.bot, {**cut, "checkpoint": image}, expected=cut)
    before = native._path(b.bot).read_bytes()
    with pytest.raises(FileNotFoundError):
        native.launch(b.bot, b.label, b.tmpdir, b.account, starting=starting)
    assert native._path(b.bot).read_bytes() == before


@pytest.mark.parametrize("captured", [True, False])
def test_a_start_cut_off_after_something_went_in_continues_its_session(bound, captured):
    b = bound
    cut, starting = _start_cut_off(b)
    if not captured:  # the hook that names the process never landed
        native._write(b.bot, {**cut, "process": None, "pending": True}, expected=cut)
    Path(cut["transcript"]).write_bytes(b"the first input\n")
    assert native.launch(b.bot, b.label, b.tmpdir, b.account, starting=starting) == ("resume", cut["session_id"])


def test_the_launch_door_looks_at_the_mark_of_its_own_bot(bound, monkeypatch, capsys):
    b = bound
    monkeypatch.setattr("claudlobby.standalone.resources.get_resources", lambda: None)
    cut, starting = _start_cut_off(b)
    other = starting.rename(starting.with_name(f"{b.label}--other.starting"))
    args = SimpleNamespace(action="launch", root=str(b.bot.parent), directory=str(b.bot), label=b.label,
                           tmpdir=str(b.tmpdir))
    assert native.entry(args) == 6
    assert "No such file or directory" in capsys.readouterr().err
    assert native.read(b.bot) == cut
    other.rename(starting)
    assert native.entry(args) == 0
    assert capsys.readouterr().out == f"fresh\t{native.read(b.bot)['session_id']}\n"
    assert native.read(b.bot)["session_id"] != cut["session_id"]


def _missed_capture(b, *, mode, relaunched=True):
    """A launch whose SessionStart capture never lands, so its receipt stays pending (#2748).

    "fresh" renews the receipt as a fresh restart does, "resume" takes a plain restart's
    planned checkpoint, and "first" is a bot's first start, before any receipt.
    """
    if mode == "fresh":
        native.renew(b.bot, b.label, b.tmpdir, b.account)
    elif mode == "resume":
        native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="planned")
    else:
        native._path(b.bot).unlink()
    launched = native.launch(b.bot, b.label, b.tmpdir, b.account)
    pending = native.read(b.bot)
    assert launched == ("resume" if mode == "resume" else "fresh", pending["session_id"])
    assert pending["pending"] is True
    transcript = Path(pending["transcript"])
    if not transcript.exists():
        transcript.write_bytes(b"context of the launched session\n")
    if relaunched:
        b.adapter.pid += 1  # the launched process, whose SessionStart hook wrote nothing
    b.adapter.kernel_start = "Linux:" + LINUX_START + ":" + LINUX_DOMAIN
    return pending


@pytest.mark.parametrize("mode", ["fresh", "resume"])
def test_a_pending_launch_whose_capture_never_landed_is_adopted_for_its_own_session(bound, mode):
    """#2748: the planned checkpoint adopts it from the provider's PID record, then it resumes."""
    b = bound
    pending = _missed_capture(b, mode=mode)
    provider_record(b.bot, b.account, b.adapter, pending["session_id"])
    proof = native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="restart")
    session = proof["session"]
    assert session["session_id"] == pending["session_id"] and session["pending"] is False
    assert session["process"] == f"{b.adapter.generation}:{b.adapter.pid}"
    assert session["provider_start"] == b.adapter.kernel_start
    assert native.read(b.bot) == session
    native.verify_live(b.bot, proof, b.adapter)
    assert native.launch(b.bot, b.label, b.tmpdir, b.account) == ("resume", pending["session_id"])
    b.adapter.pid += 1
    native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter,
                   session_start(b.bot, b.account, pending["session_id"], source="resume"), caller=os.getpid())
    assert "provider_start" not in native.confirm(b.bot, expected=session)


@pytest.mark.parametrize("drift", ["retired process", "another session", "stale start", "cwd", "no record"])
def test_a_pending_launch_is_adopted_only_when_the_provider_proves_it(bound, drift):
    """#2748: the record must name the pending session at the pane's own process start."""
    b = bound
    retired = b.receipt["session_id"]
    # The retired process is still the pane until its unit restarts; its record names its own session.
    pending = _missed_capture(b, mode="fresh", relaunched=drift != "retired process")
    record = provider_record(b.bot, b.account, b.adapter,
                             retired if drift == "retired process" else pending["session_id"])
    value = json.loads(record.read_bytes())
    if drift == "another session":
        value["sessionId"] = OTHER  # a /clear in the launched session
    elif drift == "stale start":
        value["procStart"] = str(int(LINUX_START) + 1)
    elif drift == "cwd":
        value["cwd"] = str(b.bot.parent / "other-bot")
    if drift == "no record":
        record.unlink()
    else:
        record.write_text(json.dumps(value))
    before = (b.bot / "data" / native.NAME).read_bytes()
    if drift == "no record":
        with pytest.raises(FileNotFoundError):
            native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="restart")
    else:
        reason = {"retired process": "not the pending launch", "another session": "not the pending launch",
                  "stale start": "another process start", "cwd": "does not bind"}[drift]
        with pytest.raises(native.NativeSessionError, match=reason):
            native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="restart")
    assert (b.bot / "data" / native.NAME).read_bytes() == before


def test_a_busy_pending_launch_waits_for_idle_then_is_adopted(bound, monkeypatch):
    """#2748: as for any planned checkpoint, a busy pane is waited for, and nothing is published meanwhile."""
    b = bound
    pending = _missed_capture(b, mode="fresh")
    provider_record(b.bot, b.account, b.adapter, pending["session_id"])
    b.adapter.idle = False
    waits = []
    def become_idle(seconds):
        assert native.read(b.bot) == pending
        waits.append(seconds); b.adapter.idle = True
    monkeypatch.setattr(bot_operations.time, "sleep", become_idle)
    proof = bot_operations.save_planned_checkpoint(b.bot, b.label, str(b.tmpdir), b.adapter,
                                                  operation_id="restart")
    assert len(waits) == 1 and proof["session"]["session_id"] == pending["session_id"]
    assert native.read(b.bot)["pending"] is False


def _confirm_entry(b, monkeypatch):
    """The readiness wait's `_native-session confirm`, through the private CLI entry."""
    from claudlobby import supervision_inventory
    from claudlobby.standalone import resources
    monkeypatch.setattr(resources, "get_resources", lambda: b.adapter.package)
    monkeypatch.setattr(supervision_inventory, "Adapter", lambda _package: b.adapter)
    args = SimpleNamespace(root=b.bot.parent, directory=b.bot, label=b.label, tmpdir=b.tmpdir, action="confirm")
    return lambda: native.entry(args)


@pytest.mark.parametrize("launch", ["fresh restart", "first start", "resumed launch"])
def test_the_readiness_confirm_adopts_a_launch_whose_capture_never_landed(bound, monkeypatch, launch):
    """#2748: the wait's confirm adopts the launch from the provider's PID record at its first
    poll, instead of polling it to the readiness ceiling. A resumed launch is a plain restart's,
    a stopped bot's start, or a host update's restart of a running bot."""
    b = bound
    confirm = _confirm_entry(b, monkeypatch)
    pending = _missed_capture(b, mode={"fresh restart": "fresh", "first start": "first",
                                       "resumed launch": "resume"}[launch])
    provider_record(b.bot, b.account, b.adapter, pending["session_id"])
    assert confirm() == 0
    adopted = native.read(b.bot)
    assert adopted == {**pending, "process": f"{b.adapter.generation}:{b.adapter.pid}", "pending": False,
                       "checkpoint": None, "provider_start": b.adapter.kernel_start}
    assert native.confirm(b.bot, expected=pending) == adopted  # the fresh restart's last proof
    assert confirm() == 0
    # The plain restart after it rereads the same record, and its launch continues the session.
    proof = native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="restart")
    native.verify_live(b.bot, proof, b.adapter)
    assert native.launch(b.bot, b.label, b.tmpdir, b.account) == ("resume", pending["session_id"])


@pytest.mark.parametrize("unproven", [
    "retired process", "another session", "stale start", "cwd", "no record", "another pid's record",
    "no transcript", "empty transcript", "unsupported domain", "pane unobservable", "pane restarted",
    "record rewritten"])
def test_the_readiness_confirm_waits_until_the_provider_proves_the_launch(bound, monkeypatch, unproven):
    """#2748: short of proof, the confirm leaves the receipt untouched and returns 75, so the wait
    polls on as before, even when the record contradicts the launch: a stale record a reused pid
    left must not end it. The poll after the record proves the launch adopts it."""
    b = bound
    confirm = _confirm_entry(b, monkeypatch)
    retired = b.receipt["session_id"]
    pending = _missed_capture(b, mode="fresh", relaunched=unproven != "retired process")
    transcript = Path(pending["transcript"])
    context = transcript.read_bytes()
    record = provider_record(b.bot, b.account, b.adapter, pending["session_id"])
    proof = record.read_bytes()
    observe = native.observe

    def changed(change):
        """Run `change` during the adoption's second observation of the pane."""
        seen = []
        def observed(*args, **kwargs):
            current = observe(*args, **kwargs)
            if kwargs.get("process_start"):
                seen.append(current)
                if len(seen) == 2:
                    return change(current)
            return current
        monkeypatch.setattr(native, "observe", observed)

    def undo():
        record.write_bytes(proof)
        transcript.write_bytes(context)
    if unproven in {"retired process", "another session", "stale start", "cwd"}:
        drift = {"retired process": {"sessionId": retired},  # the pane, until its unit restarts
                 "another session": {"sessionId": OTHER},  # a /clear in the launched session
                 "stale start": {"procStart": str(int(LINUX_START) + 1)},  # an earlier process, same pid
                 "cwd": {"cwd": str(b.bot.parent / "other-bot")}}[unproven]
        record.write_text(json.dumps({**json.loads(proof), **drift}))
        if unproven == "retired process":
            def undo():
                b.adapter.pid += 1  # the launched process, which writes its own record
                provider_record(b.bot, b.account, b.adapter, pending["session_id"])
    elif unproven == "no record":
        record.unlink()
    elif unproven == "another pid's record":
        record.with_name(f"{b.adapter.pid + 7}.json").write_text(
            json.dumps({**json.loads(proof), "pid": b.adapter.pid + 7}))
        (transcript.parent / (OTHER + ".jsonl")).write_bytes(b"a newer session\n")
        record.unlink()
    elif unproven == "no transcript":
        transcript.unlink()
    elif unproven == "empty transcript":
        transcript.write_bytes(b"")
    elif unproven == "unsupported domain":
        b.adapter.kernel_start = "Other:" + LINUX_START
        def undo():
            b.adapter.kernel_start = "Linux:" + LINUX_START + ":" + LINUX_DOMAIN
    elif unproven == "pane unobservable":
        call = b.adapter.native_session
        b.adapter.native_session = lambda *args, **kwargs: None
        def undo():
            b.adapter.native_session = call
    elif unproven == "pane restarted":
        changed(lambda current: {**current, "process": f"{b.adapter.generation + 1}:{b.adapter.pid}"})
        def undo():
            monkeypatch.setattr(native, "observe", observe)
    else:
        def clear(current):
            record.write_text(json.dumps({**json.loads(proof), "sessionId": OTHER}))  # between the reads
            return current
        changed(clear)
        def undo():
            monkeypatch.setattr(native, "observe", observe)
            record.write_bytes(proof)
    receipt = native._path(b.bot).read_bytes()
    assert confirm() == 75
    assert native._path(b.bot).read_bytes() == receipt
    undo()
    assert confirm() == 0
    adopted = native.read(b.bot)
    assert adopted["session_id"] == pending["session_id"] and adopted["pending"] is False


def test_a_resumed_launch_is_not_adopted_while_the_pane_is_still_the_process_it_replaces(bound, monkeypatch):
    """#2748: a resumed launch keeps the process it replaces, and that process's record names
    the same session. While it is still the pane (between launch() and the kill-session after
    it in start-bot.sh), neither door adopts it: adopting it would refuse the replacement's
    capture. Once the replacement is the pane, the confirm adopts it and its capture lands."""
    b = bound
    confirm = _confirm_entry(b, monkeypatch)
    pending = _missed_capture(b, mode="resume", relaunched=False)
    assert pending["process"] == f"{b.adapter.generation}:{b.adapter.pid}"  # the pane, retained
    provider_record(b.bot, b.account, b.adapter, pending["session_id"])  # its own record
    receipt = native._path(b.bot).read_bytes()
    assert confirm() == 75
    with pytest.raises(native.NativeSessionError, match="still the process the pending launch replaces"):
        native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="restart")
    assert native._path(b.bot).read_bytes() == receipt
    b.adapter.pid += 1  # the replacement, whose capture has not landed yet
    provider_record(b.bot, b.account, b.adapter, pending["session_id"])
    assert confirm() == 0
    native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter,
                   session_start(b.bot, b.account, pending["session_id"], source="resume"), caller=os.getpid())
    hooked = native.read(b.bot)
    assert hooked["process"] == f"{b.adapter.generation}:{b.adapter.pid}" and "provider_start" not in hooked

@pytest.mark.parametrize("lands", ["during adoption", "after adoption"])
def test_a_capture_that_lands_late_still_confirms_the_launch(bound, monkeypatch, lands):
    """#2748: a capture landing between the adoption's observations and its publication keeps
    the receipt, and the confirm reads it as confirmed; one landing after the adoption confirms
    the same session and drops the adoption's mark."""
    b = bound
    confirm = _confirm_entry(b, monkeypatch)
    pending = _missed_capture(b, mode="fresh")
    provider_record(b.bot, b.account, b.adapter, pending["session_id"])
    hook = session_start(b.bot, b.account, pending["session_id"])
    if lands == "during adoption":
        observe, seen = native.observe, []
        def observed(*args, **kwargs):
            current = observe(*args, **kwargs)
            if kwargs.get("process_start"):
                seen.append(current)
                if len(seen) == 2:
                    native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter, hook, caller=os.getpid())
            return current
        monkeypatch.setattr(native, "observe", observed)
        assert confirm() == 0 and len(seen) == 2
    else:
        assert confirm() == 0 and "provider_start" in native.read(b.bot)
        native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter, hook, caller=os.getpid())
    hooked = native.read(b.bot)
    assert hooked["session_id"] == pending["session_id"] and hooked["pending"] is False
    assert "provider_start" not in hooked
    assert confirm() == 0


def test_both_readers_of_a_pending_receipt_prove_it_by_one_rule(bound, monkeypatch):
    """#2748: checkpoint() and the readiness confirm prove a pending launch through the same
    function, once for each observation of the pane, so the two cannot drift apart."""
    b = bound
    confirm = _confirm_entry(b, monkeypatch)
    proved, rule = [], native._launch_identity
    def spy(bot_dir, account, launch, current):
        proved.append(launch["session_id"])
        return rule(bot_dir, account, launch, current)
    monkeypatch.setattr(native, "_launch_identity", spy)
    for door in ("readiness confirm", "checkpoint"):
        pending = _missed_capture(b, mode="fresh")
        provider_record(b.bot, b.account, b.adapter, pending["session_id"])
        proved.clear()
        if door == "readiness confirm":
            assert confirm() == 0
        else:
            native.checkpoint(b.bot, b.label, b.tmpdir, b.adapter, operation_id="restart")
        assert proved == [pending["session_id"]] * 2 and native.read(b.bot)["pending"] is False


@pytest.mark.parametrize("mode", ["fresh", "first"])
def test_the_launch_after_a_missed_capture_continues_the_id_its_session_used(bound, mode):
    """#2748: a launch whose session wrote its transcript before its capture missed is continued,
    since --session-id refuses an id already in use; one that wrote nothing is retried fresh."""
    b = bound
    pending = _missed_capture(b, mode=mode)  # and no confirm adopted it: say the session died first
    transcript = Path(pending["transcript"])
    context = transcript.read_bytes()
    transcript.write_bytes(b"")
    assert native.launch(b.bot, b.label, b.tmpdir, b.account) == ("fresh", pending["session_id"])
    transcript.write_bytes(context)
    assert native.launch(b.bot, b.label, b.tmpdir, b.account) == ("resume", pending["session_id"])
    relaunched = native.read(b.bot)
    assert relaunched["pending"] is True and relaunched["process"] is None
    b.adapter.pid += 1
    native.capture(b.bot, b.label, b.tmpdir, b.account, b.adapter,
                   session_start(b.bot, b.account, pending["session_id"], source="resume"), caller=os.getpid())
    assert native.confirm(b.bot, expected=pending)["session_id"] == pending["session_id"]


@pytest.mark.parametrize("busy", [False, True])
def test_busy_update_progress_does_not_repeat_the_native_checkpoint(older, monkeypatch, busy):
    from claudlobby import git_update as updater, update_operation
    from tests.test_git_update import _frame, _progress_record
    from tests.test_update_operation import Store
    b = older
    current = _progress_record()
    key = "lead.service"
    current["consumers"][key]["intent"]["bot_binding"] = [str(b.bot), b.label, str(b.tmpdir)]
    current["scope"] = update_operation.consumer_scope([row["intent"] for row in current["consumers"].values()])
    # Re-enter the same dispatch. Only the new checkpoint can justify a public wait.
    clock = 10
    monkeypatch.setattr(updater, "_point", lambda: {"at": 90 + clock, "monotonic": clock})
    updater._begin_progress(current, entering=True)
    store = Store(current)
    b.adapter.idle = not busy
    waits = []
    setup = native.checkpoint_account
    def slow_setup(*args, **kwargs):
        nonlocal clock
        assert "wait" not in store.record["runner_progress"]
        assert "checkpoint_state" not in store.record["consumers"][key]
        clock += 200
        return setup(*args, **kwargs)
    def finish(seconds):
        nonlocal clock
        clock += seconds
        waits.append(seconds)
        frame = _frame(store.load(), second=90 + clock)
        assert (frame["state"], frame["automatic"], frame["entry_seq"]) == ("waiting", True, 2)
        assert frame["wait"] == {"reason": "native_idle", "seconds": sum(waits), "limit_s": 7,
                                 "fleet": "studio", "bot": "lead"}
        assert native.read(b.bot) is None
        b.adapter.idle = len(waits) == 2
    monkeypatch.setattr(native, "checkpoint_account", slow_setup)
    monkeypatch.setattr(bot_operations, "_HANDOFF_CAPTURE_WAIT_S", 7)
    monkeypatch.setattr(bot_operations, "time", SimpleNamespace(
        time=lambda: 90 + clock, monotonic=lambda: clock, sleep=finish))
    update_operation._checkpoint(store, key, b.adapter)
    assert len(waits) == (2 if busy else 0) and "wait" not in store.record["runner_progress"]
    assert sum("wait" in row["runner_progress"] for row in store.history) == int(busy)
    assert _frame(store.load(), second=90 + clock)["state"] == "running"
    assert store.record["consumers"][key]["checkpoint"]["operation_id"] == SID
    assert all(name == "native_session" for name, _args in b.adapter.calls)
