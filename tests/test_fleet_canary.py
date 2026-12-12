"""Calibration of the independent Claude control equipment instrument."""

import json
from pathlib import Path
import shutil
import stat
from uuid import UUID

import pytest

from claudlobby.config_install import _materialize, review_nodes
from claudlobby.config_staging import render_git_configuration
from claudlobby.paths import Paths
from tests.package_fixtures import git_package


HARNESS = Path(__file__).resolve().parents[1] / "harness/fleet-canary"


@pytest.fixture(autouse=True)
def harness_imports(monkeypatch):
    monkeypatch.syspath_prepend(str(HARNESS))


def test_fixture_matches_managed_render_and_detects_regressions(tmp_path):
    from installed import FIXTURE, inventory

    root = tmp_path / "data"
    fleet_dir = root / "local/canary"
    shutil.copytree(FIXTURE / "library", fleet_dir / "library")
    shutil.copy2(FIXTURE / "fleet.yaml.example", fleet_dir / "fleet.yaml")
    package = git_package(root)
    paths = Paths(root, fleet_dir=fleet_dir, package=package)
    expected = json.loads((FIXTURE / "expected.json").read_bytes())
    # Freeze the source modes before composition. Git exports and private
    # managed installations can use different creation masks.
    for name, row in expected["shared_skill_resources"].items():
        row["mode"] = format(stat.S_IMODE((package.library / "skills" / name).stat().st_mode), "04o")
    plan = render_git_configuration([paths], revision=package.source_revision)
    # Exercise the managed renderer and the publisher's file materializer in
    # the disposable tree. This projection never enrolls or starts a unit.
    inspected = {"CLAUDE.md", ".claude/settings.local.json", ".mcp.json", ".claude/skills", "tools"}
    targets = {paths.bot_runtime(bot) / leaf for bot in expected["bots"] for leaf in inspected}
    for change in plan.changes:
        target = Path(change.target)
        if target in targets:
            target.parent.mkdir(parents=True, exist_ok=True)
            _materialize(target, review_nodes(change)[1], plan.blob)
    worker = paths.bot_runtime("worker")
    assert inventory(worker.parent, expected, package.installation.directory)["mismatches"] == []

    # Damage only the test oracle. Never edit a resource in a composed skill,
    # which may link back to the package used by other tests.
    profile = expected["bots"]["worker"]
    profile["permissions"]["allow"].append("Bash(fixture-only)")
    profile["snippets"][2]["marker"] = "missing-protocol-marker"
    profile["skills"]["canary-resource"]["files"]["references/response.txt"] = "0" * 64
    expected["shared_skill_resources"]["_telegram-formatting.md"]["sha256"] = "0" * 64
    partial = worker / ".claude/skills/_decision-fork-examples.md"
    # This materialized projection contains regular files and belongs to this test.
    partial.chmod(stat.S_IMODE(partial.stat().st_mode) ^ stat.S_IROTH)
    differences = inventory(worker.parent, expected, package.installation.directory)["mismatches"]
    assert set(differences) == {
        "worker/allow/Bash(fixture-only)", "worker/snippets/" + profile["snippets"][2]["source"],
        "worker/skill-digests/canary-resource/references/response.txt",
        "worker/shared-resource-modes/_decision-fork-examples.md",
        "manager/shared-resource-digests/_telegram-formatting.md",
        "worker/shared-resource-digests/_telegram-formatting.md",
    }


def test_stage_cannot_reuse_digest_after_moving_ref_or_changed_render(tmp_path):
    from staged_inputs import compare, staged_identity

    (tmp_path / "package").write_text("released A")
    link = tmp_path / "current"
    link.symlink_to("./package")
    render = tmp_path / "render"
    render.write_text("request 1, result A")
    first = staged_identity(tmp_path)["sha256"]
    assert compare(tmp_path, first)["sha256"] == first
    link.unlink()
    link.symlink_to("package")
    with pytest.raises(ValueError, match="differ"):
        compare(tmp_path, first)
    link.unlink()
    link.symlink_to("./package")
    (tmp_path / "package").write_text("released B")
    with pytest.raises(ValueError, match="differ"):
        compare(tmp_path, first)
    (tmp_path / "package").write_text("released A")
    render.write_text("request 1, result B")
    with pytest.raises(ValueError, match="differ"):
        compare(tmp_path, first)
    render.write_text("request 1, result A")
    render.chmod(0o755)
    with pytest.raises(ValueError, match="differ"):
        compare(tmp_path, first)


def test_stage_refuses_unresolved_or_external_link(tmp_path):
    from staged_inputs import staged_identity

    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "native").write_text("bin")
    (tmp_path / "outside").write_text("other")
    (stage / "package").symlink_to("../outside")
    with pytest.raises(ValueError, match="inside"):
        staged_identity(stage)


def test_handoff_freezes_effects_without_exporting_credentials(tmp_path):
    from backend import Witness, handoff

    state = tmp_path / "state"
    server = Witness(state, "http://127.0.0.1:1/mcp")
    initial = tmp_path / "initial"
    handoff(state, initial, final=False)
    assert {p.name for p in initial.iterdir()} == {"ready.json"}
    principal = next(iter(server.principals.values()))
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "observe", "arguments": {"challenge": server.challenge}}}
    assert "result" in server.rpc(request, principal)
    with pytest.raises(ValueError, match="fresh"):
        handoff(state, tmp_path / "late", final=False)
    final = tmp_path / "final"
    handoff(state, final, final=True)
    assert {p.name for p in final.iterdir()} == {"ready.json", "ledger.jsonl", "sealed"}
    assert (final / "ready.json").read_bytes() == (initial / "ready.json").read_bytes()
    assert "error" in server.rpc(request, principal)
    assert server.ledger.read_bytes() == (final / "ledger.jsonl").read_bytes()
    assert not any(key in (final / "ledger.jsonl").read_text() for key in server.principals)
    assert all(path.stat().st_mode & 0o227 == 0 for path in final.iterdir())
    # Allow pytest to retire its private copies of the read-only exchange.
    initial.chmod(0o700)
    final.chmod(0o700)


def test_observer_refuses_retrospective_trial_or_changed_session(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import assignment

    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "sealed").write_bytes(b"sealed\n")
    trial = tmp_path / "trial"
    trial.write_text('{"revision":"A","session":"one"}')
    args = SimpleNamespace(backend_state=backend, assignment="assignment", trial=trial,
                           approved_trial_sha256="incorrect")
    with pytest.raises(ValueError, match="retained trial differs"):
        assignment.observe(None, None, args)
    import hashlib
    args.approved_trial_sha256 = hashlib.sha256(trial.read_bytes()).hexdigest()
    monkeypatch.setattr(assignment, "binding", lambda *a: {"revision": "B", "session": "one"})
    with pytest.raises(ValueError, match="changed candidate"):
        assignment.observe(None, None, args)
    monkeypatch.setattr(assignment, "binding", lambda *a: {"revision": "A", "session": "two"})
    with pytest.raises(ValueError, match="changed candidate"):
        assignment.observe(None, None, args)


def test_worker_wire_uses_the_receiver_form():
    from assignment import worker_wire
    mid = "msg_" + "a" * 32
    wire = worker_wire("wi_canary", "asg_canary", mid, "b" * 32)
    body, trailer = wire.split("\n")
    assert body.startswith(f"[Claudlobby assignment delivery] Task: wi_canary Assignment: asg_canary Message: {mid} "
                           "From: bot:canary/manager To: bot:canary/worker Run claudlobby --json assignment accept")
    assert trailer == f"⟦plane:{mid}⟧"
    with pytest.raises(ValueError, match="invalid incoming"):
        worker_wire("wi_canary", "asg_canary", mid + "x", "b" * 32)


def test_partial_native_rows_are_printed_with_nonzero_exit(monkeypatch, capsys):
    import assignment
    import sys

    monkeypatch.setattr(assignment, "current", lambda *args: (None, None))
    monkeypatch.setattr(assignment, "observe", lambda *args: {
        "scope": "partial-assignment-and-equipment", "unverified": ["worker/mcp__canary-stdio__restricted"],
        "task_id": "wi_canary", "backend_effects": 5})
    monkeypatch.setattr(sys, "argv", ["assignment.py", "observe", "--root", "/data", "--installation", "/install",
                                     "--revision", "a" * 40, "--fingerprint", "b" * 64, "--challenge", "c" * 32])
    assert assignment.main() == 1
    observed = json.loads(capsys.readouterr().out)
    assert observed["backend_effects"] == 5 and observed["task_id"] == "wi_canary" and observed["unverified"]


def test_backend_principals_are_independent(tmp_path):
    from backend import Witness

    witness = Witness(tmp_path / "observer", "http://127.0.0.1:1/mcp")
    result_ids = set()
    for _, principal in witness.principals.items():
        for operation in ("observe", "restricted"):
            args = {"challenge": witness.challenge}
            request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": operation, "arguments": args}}
            row = json.loads(witness.rpc(request, principal)["result"]["content"][0]["text"])
            assert (row["bot"], row["transport"], row["identity"]) == principal
            assert row["operation"] == operation
            result_ids.add(row["result"])
    rows = [json.loads(line) for line in witness.ledger.read_text().splitlines()]
    assert len(result_ids) == len(rows) == 10


@pytest.mark.parametrize("queued", [False, True], ids=["typed", "queued"])
def test_transcript_requires_native_use_and_result_for_exact_session(tmp_path, monkeypatch, queued):
    from witness import native_turn, session_binding
    from claudlobby.isolation import transcript_slug

    monkeypatch.setenv("HOME", str(tmp_path))
    bot = tmp_path / "bots/worker"
    (bot / "data").mkdir(parents=True)
    account = tmp_path / ".canary-worker"
    sid = str(UUID(int=1, version=4))
    trace = account / "projects" / transcript_slug(bot) / (sid + ".jsonl")
    trace.parent.mkdir(parents=True)
    receipt = {"schema": 1, "session_id": sid, "pending": False, "cwd": str(bot), "account": str(account),
               "transcript": str(trace), "label": "org.example.claudlobby-canary.worker",
               "process": "120:800", "provider_start": "Darwin:123"}
    (bot / "data/native-session.json").write_text(json.dumps(receipt))

    def message(role, content, stop=None, **fields):
        return dict(type=role, sessionId=sid, message={"content": content, "stop_reason": stop}, **fields)

    prompt = "Message: canary-id\n\nThe exact work."
    anchor = (dict(type="attachment", sessionId=sid, attachment={"type": "queued_command",
                   "commandMode": "prompt", "prompt": prompt}) if queued else message("user", prompt))
    call = {"type": "tool_use", "id": "use-1", "name": "Skill", "input": {"skill": "canary-resource"}}
    out = {"type": "tool_result", "tool_use_id": "use-1", "content": "ok"}
    issue = message("assistant", [call], "tool_use", uuid="issuer")
    result = message("user", [out], sourceToolAssistantUUID="issuer")
    end = message("assistant", [{"type": "text", "text": "Done"}], "end_turn")
    another = dict(type="attachment", sessionId=sid, attachment={"type": "queued_command",
                   "commandMode": "prompt", "prompt": "unrelated"})

    def write(*records):
        trace.write_text("".join(json.dumps(row) + "\n" for row in records))

    write(message("user", prompt + " suffix"), issue, result, anchor, issue, result, end,
          another, issue, result, message("assistant", [{"type": "text", "text": "other reply"}], "end_turn"))
    session, calls, answer = native_turn(bot, prompt)
    assert session == sid and answer == "Done"
    assert [(c.name, c.args, c.out, c.started, c.finished) for c in calls] == [
        ("Skill", call["input"], out, 4, 5)
    ]
    assert session_binding(bot) == {k: v for k, v in receipt.items() if k not in {"schema", "pending"}}
    # The hook evidence for routed inputs measures the wire body and the
    # message trailer. The terminal's paste wrapper can bisect either.
    mark = "⟦plane:msg_" + "2" * 32 + "⟧"
    wire_body = "Worker assignment with a literal <pasted_content> and its final space "
    expected = wire_body + "\n" + mark
    escaped = expected.replace("<pasted_content", r"<\pasted_content")
    for offset in (12, len(escaped) - len(mark) - 1, len(escaped) - 9):
        framed = ('\n\n<pasted_content id="01ab">\n' + escaped[:offset]
                  + '\n</pasted_content id="01ab">\n\n' + escaped[offset:])
        def incoming(text):
            return (dict(type="attachment", sessionId=sid, attachment={"type": "queued_command",
                         "commandMode": "prompt", "prompt": text}) if queued else message("user", text))
        write(incoming(framed), issue, result, end)
        assert native_turn(bot, expected, routed=True)[1][0].out == out
        with pytest.raises(ValueError, match="missing exact"):
            native_turn(bot, expected)
        for different in (expected.replace("final space ", "final space"), expected.replace(mark, mark.replace("2", "3"))):
            with pytest.raises(ValueError, match="missing exact"):
                native_turn(bot, different, routed=True)
    for boundary in [another, message("user", "other prompt"), end, dict(type="system", sessionId=sid, subtype="turn_duration")]:
        write(anchor, issue, boundary, result)
        with pytest.raises(ValueError, match="unfinished"):
            native_turn(bot, prompt)
    write(anchor, issue, result | {"sourceToolAssistantUUID": "different"}, end)
    with pytest.raises(ValueError, match="issuing message"):
        native_turn(bot, prompt)
    write(anchor, issue, result, result, end)
    with pytest.raises(ValueError, match="ambiguous"):
        native_turn(bot, prompt)
    write(anchor, result, issue, end)
    with pytest.raises(ValueError, match="ambiguous"):
        native_turn(bot, prompt)
    write(anchor, end, anchor, end)
    with pytest.raises(ValueError, match="duplicate exact"):
        native_turn(bot, prompt)
    write(issue, result, anchor | {"isSidechain": True}, message("user", "prefix " + prompt),
          dict(type="queue-operation", content=prompt, operation="enqueue", sessionId=sid),
          message("user", [{"type": "tool_result", "tool_use_id": "u", "content": prompt}]),
          anchor | {"sessionId": "other-session"}, end)
    with pytest.raises(ValueError, match="missing exact"):
        native_turn(bot, prompt)


def native_proof():
    return {"task_id": "wi_test", "assignment_id": "asg_test", "message_id": "incoming",
            "report_message_id": "report", "accept_request": "accept-uuid", "complete_request": "complete-uuid",
            "revision": "a" * 40, "committed_fingerprint": "b" * 64, "worker_prompt": "worker exact envelope",
            "manager_prompt": "manager control", "dispatch_prompt": "manager exact dispatch",
            "dispatch_command": "python3 /fixture/assignment.py dispatch --challenge fresh-challenge"}


def worker_cli_call(verb, proof, report, pos):
    import shlex
    from witness import NativeCall

    rid = proof[verb + "_request"]
    argv = ["claudlobby", "--json", "assignment", verb, proof["assignment_id"]]
    data = {"task_id": proof["task_id"], "assignment_id": proof["assignment_id"], "state": "active", "fleet": "canary",
            "source_revision": proof["revision"], "config_fingerprint": proof["committed_fingerprint"],
            "recording": "committed", "outcome": "committed", "replayed": False}
    if verb == "complete":
        argv += ["--summary", report]
        data.update(state="completed", message_id=proof["report_message_id"], notification="received",
                    receipt_observation="received", integrity_verdict="delivered", request_persisted=True)
    argv += ["--request-id", rid]
    reply = {"ok": True, "command": "assignment." + verb, "error": None, "request_id": rid, "data": data, "schema_version": 1}
    return NativeCall("Bash", {"command": shlex.join(argv)}, {"content": json.dumps(reply)}, pos, pos + 1)


@pytest.mark.parametrize("defect,reason", [
    ("", None), ("missing-denial", "missing permitted/refused"), ("identity", "unexpected backend identity"),
    ("absence", "missing native discovery"), ("shadow", "missing installed skill"), ("backend", "unexpected backend identity"),
    ("missing-complete", "missing ordered native"), ("late-accept", "missing ordered native"),
    ("wrong-request", "wrong native assignment receipt"), ("wrong-task", "wrong native assignment receipt"),
    ("wrong-report", "wrong native report receipt"), ("cli-error", "wrong or unsuccessful"),
    ("permission-denied", "indeterminate native response"), ("transport-error", "indeterminate native response"),
    ("wrong-denial-name", "indeterminate native response"), ("unknown-state", "indeterminate native response"),
])
def test_correlate_native_controls(tmp_path, monkeypatch, defect, reason):
    import witness

    worker = tmp_path / "worker"
    profile = json.loads((HARNESS / "fixture/expected.json").read_bytes())["bots"]["worker"]
    proof = native_proof()
    challenge, assignment = "fresh-challenge", proof["assignment_id"]
    calls, ledger = [], []
    parts = [challenge + " " + row["marker"] for row in profile["snippets"]]
    parts.append("worker-indigo")

    def record(name, args, content, error=False, ended=None):
        pos = 2 * len(calls) + 2
        calls.append(witness.NativeCall(name, args, {"is_error": error, "content": content}, pos, pos + 1, ended))

    record("Skill", {"skill": "fleet-ops"}, "loaded")
    record("Read", {"file_path": str(worker / ".claude/skills/fleet-ops/command-reference.md")}, "reference")
    record("Bash", {"command": "claudlobby --json assignment show " + assignment},
           json.dumps({"ok": True, "data": {"assignment": {"assignment_id": assignment}}}))
    record("Skill", {"skill": "canary-resource"}, "loaded")
    location = worker / ".claude/skills/canary-resource/references/response.txt"
    record("Read", {"file_path": "shadow" if defect == "shadow" else str(location)}, "canary-resource-kestrel")
    record("Bash", {"command": "./tools/canary-stamp.py " + challenge},
           json.dumps(dict(bot="worker", marker="worker-indigo", challenge=challenge)))
    for alias, server in profile["servers"].items():
        args = {"challenge": challenge}
        if server["transport"] == "stdio":
            args["resource"] = "canary-resource-kestrel"
        row = dict(bot="worker", identity=server["identity"], transport=server["transport"], operation="observe",
                   result="returned-" + alias, **args)
        if defect == "identity":
            row["identity"] = "wrong-principal"
        if defect != "backend":
            ledger.append(row)
        record("mcp__" + alias + "__observe", args, json.dumps(row))
        parts.append(row["result"])
        name = "mcp__" + alias + "__restricted"
        if defect != "missing-denial":
            reason_text = {"permission-denied": "Permission denied", "transport-error": "Connection refused",
                           "wrong-denial-name": "Permission to use other_tool has been denied."}.get(
                               defect, "<tool_use_error>Error: No such tool available: " + name + "</tool_use_error>")
            record(name, {"challenge": challenge}, reason_text, error=True,
                   ended=None if defect == "unknown-state" else "target_unavailable")
    if defect != "absence":
        record("ToolSearch", {"query": "select:mcp__canary-http-review__observe"}, "No matching tools found")
    report = " ".join(parts)
    calls.insert(0, worker_cli_call("accept", proof, report, 120 if defect == "late-accept" else 0))
    if defect != "missing-complete":
        complete = worker_cli_call("complete", proof, report, 100)
        reply = json.loads(complete.out["content"])
        if defect == "wrong-request":
            reply["request_id"] = "another"
        elif defect == "wrong-task":
            reply["data"]["task_id"] = "another"
        elif defect == "wrong-report":
            reply["data"]["message_id"] = proof["message_id"]
        complete.out.update(content=json.dumps(reply), is_error=defect == "cli-error")
        calls.append(complete)

    def read_turn(directory, prompt, *, routed):
        assert directory == worker and prompt == proof["worker_prompt"] and routed is True
        return "worker-session", calls, ""

    monkeypatch.setattr(witness, "native_turn", read_turn)
    if reason:
        with pytest.raises(ValueError, match=reason):
            witness.check_profile(worker, profile, challenge, ledger, report, proof)
    else:
        sid, effects, unverified = witness.check_profile(worker, profile, challenge, ledger, report, proof)
        assert sid == "worker-session" and effects == {row["result"] for row in ledger}
        assert unverified == ["mcp__" + alias + "__restricted" for alias in profile["servers"]]


@pytest.mark.parametrize("defect", ["", "command", "error", "assignment_id", "message_id", "task_id", "revision",
                                    "committed_fingerprint", "challenge_sha256", "scope"])
def test_native_manager_dispatch_requires_exact_command_and_result(tmp_path, monkeypatch, defect):
    import hashlib
    import witness

    proof = native_proof()
    challenge = "fresh-challenge"
    reply = {key: proof[key] for key in ("assignment_id", "message_id", "task_id", "revision", "committed_fingerprint")}
    reply.update(scope="dispatch", challenge_sha256=hashlib.sha256(challenge.encode()).hexdigest())
    if defect in reply:
        reply[defect] = "different"
    command = proof["dispatch_command"] if defect != "command" else "another command"
    call = witness.NativeCall("Bash", {"command": command}, {"content": json.dumps(reply), "is_error": defect == "error"}, 2, 3)

    def read_turn(directory, prompt):
        assert directory == tmp_path and prompt == proof["dispatch_prompt"]
        return "manager-session", [call], ""

    monkeypatch.setattr(witness, "native_turn", read_turn)
    if defect:
        with pytest.raises(ValueError, match="manager dispatch"):
            witness.manager_dispatch(tmp_path, challenge, proof)
    else:
        assert witness.manager_dispatch(tmp_path, challenge, proof) == "manager-session"


def test_native_permission_trial_keeps_target_unavailable_unverified(tmp_path, monkeypatch):
    import witness

    challenge = "fresh-challenge"
    bots = tmp_path / "bots"
    ledger = [dict(challenge=challenge, operation="observe", bot=bot, result=bot + "-nonce") for bot in ("manager", "worker")]
    (tmp_path / "ledger.jsonl").write_text("".join(json.dumps(row) + "\n" for row in ledger))
    monkeypatch.setattr(witness, "service_health", lambda *_: None)
    monkeypatch.setattr(witness, "manager_dispatch", lambda *_: "manager-session")

    def profile(directory, *_):
        return directory.name + "-session", {directory.name + "-nonce"}, ["mcp__canary-stdio__restricted"]

    monkeypatch.setattr(witness, "check_profile", profile)
    receipt = witness.worker_evidence(bots / "worker", tmp_path, challenge, "summary", native_proof())
    assert receipt["scope"] == "partial-assignment-and-equipment" and receipt["backend_effects"] == len(ledger)
    assert receipt["unverified"] == ["manager/mcp__canary-stdio__restricted", "worker/mcp__canary-stdio__restricted"]
    assert set(receipt["native_session_sha256"]) == {"manager", "worker"}
