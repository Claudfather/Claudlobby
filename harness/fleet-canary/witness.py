"""Join a challenged Claude turn to the disposable service's own ledger.

This reader emits only counts and digests. An attempted restricted call needs
a calibrated decision from the native permission layer. Claude's observed
target_unavailable result leaves that row unverified.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import http.client
import json
from pathlib import Path
import re
import shlex
from urllib.parse import urlsplit
from uuid import UUID

from installed import FIXTURE


def require(value, reason):
    if not value:
        raise ValueError(reason)


def content_text(content):
    if isinstance(content, str):
        return content
    return "\n".join(block["text"] for block in content if block.get("type") == "text")


def session_binding(directory):
    """Read the confirmed fixture receipt, without looking for a latest session."""
    path = directory / "data/native-session.json"
    require(path.resolve(strict=True) == path and path.is_file(), "redirected fixture receipt")
    receipt = json.loads(path.read_bytes())
    sid = str(UUID(receipt["session_id"]))
    account = Path.home() / (".canary-" + directory.name)
    transcript = account / "projects" / re.sub("[^a-zA-Z0-9]", "-", str(directory)) / (sid + ".jsonl")
    require(receipt["schema"] == 1 and receipt["pending"] is False and receipt["session_id"] == sid
            and re.fullmatch(r"[0-9]+:[0-9]+", receipt["process"] or "")
            and receipt["label"] == "org.example.claudlobby-canary." + directory.name
            and receipt["cwd"] == str(directory) and receipt["account"] == str(account)
            and receipt["transcript"] == str(transcript) and transcript.resolve(strict=True) == transcript
            and transcript.is_file(), "unconfirmed fixture session")
    fields = ["process", "session_id", "label", "cwd", "account", "transcript"]
    if "provider_start" in receipt:
        require(isinstance(receipt["provider_start"], str)
                and re.fullmatch(r"(Darwin|Linux):[^\r\n\t]{1,120}", receipt["provider_start"]),
                "invalid provider start")
        fields.append("provider_start")
    return {field: receipt[field] for field in fields}


@dataclass(frozen=True)
class NativeCall:
    name: str
    args: dict
    out: dict
    started: int
    finished: int
    ended: str | None = None


def prompt_matches(arrival, expected, routed):
    if not routed:
        return arrival == expected
    # Match the receiver in plane-dispatch-in.sh (#1099, #1876). A TUI paste
    # boundary can split the trailer or swallow its separating newline. The
    # exact wire body (including any final space) and minted trailer still bind.
    wire = re.sub(r'\n*</?pasted_content id="[^"]*">\n*', "", arrival)
    wire = re.sub(r"<\\(/?pasted_content)", r"<\1", wire)
    trailer = re.search(r"(⟦plane:msg_[0-9a-f]{32}⟧)\s*\Z", wire)
    return bool(trailer and wire[:trailer.start()].rstrip("\r\n") + "\n" + trailer[1] == expected)


def native_turn(directory, prompt, *, routed=False):
    """Select a single exact native prompt and collect only its paired operations."""
    binding = session_binding(directory)
    sid = binding["session_id"]
    matched = active = False
    pending, seen, calls, answers = {}, set(), [], []
    with Path(binding["transcript"]).open() as rows:
        for index, line in enumerate(rows):
            row = json.loads(line)
            if row.get("sessionId") != sid or row.get("isSidechain"):
                continue
            role = row.get("type")
            message = row.get("message", {})
            content = message.get("content", [])
            tool_results = (role == "user" and isinstance(content, list) and content
                            and all(block.get("type") == "tool_result" for block in content))
            attachment = row.get("attachment", {})
            queued = role == "attachment" and attachment.get("type") == "queued_command"
            if queued or (role == "user" and not tool_results):
                # Provider-inserted skill content is a meta user message. Channel
                # input carries an origin; it is a boundary even in meta form.
                if not queued and row.get("isMeta") and not row.get("origin"):
                    continue
                body = attachment.get("prompt") if queued else content
                plain = isinstance(body, str) or (isinstance(body, list) and body
                        and all(block.get("type") == "text" for block in body))
                selected = (plain and (not queued or attachment.get("commandMode") == "prompt")
                            and not row.get("isMeta") and prompt_matches(content_text(body), prompt, routed))
                require(not (selected and matched), "duplicate exact native prompt")
                active = selected
                matched |= bool(selected)
                continue
            if not active:
                continue
            if role == "assistant":
                for block in content:
                    if block["type"] == "tool_use":
                        key = block["id"]
                        require(isinstance(key, str) and key and key not in seen, "ambiguous native tool use")
                        seen.add(key)
                        pending[key] = (block, index, row.get("uuid"))
                    elif (block["type"] == "text" and message.get("stop_reason") == "end_turn"
                          and not row.get("isApiErrorMessage")):
                        answers.append(block["text"])
                if message.get("stop_reason") not in (None, "tool_use"):
                    active = False
            elif tool_results:
                for out in content:
                    key = out["tool_use_id"]
                    if key not in pending:
                        # A queued prompt can arrive while an earlier call is
                        # running. Its result cannot satisfy a call in this turn.
                        require(key not in seen, "ambiguous native tool result")
                        seen.add(key)
                        continue
                    block, start, issuer = pending.pop(key)
                    require(not row.get("sourceToolAssistantUUID") or row["sourceToolAssistantUUID"] == issuer,
                            "native result has another issuing message")
                    calls.append(NativeCall(block["name"], block["input"], out, start, index, row.get("toolCallEnded")))
            elif role == "result" or (role == "system" and row.get("subtype") in {"turn_duration", "compact_boundary"}):
                active = False
    require(matched, "missing exact native prompt")
    require(not active and not pending, "unfinished native turn or tool call")
    return sid, sorted(calls, key=lambda call: call.started), "\n".join(answers)


def allowed(out):
    return out.get("is_error", False) is False


def service_health(state, challenge):
    ready = json.loads((state / "ready.json").read_bytes())
    url = urlsplit(ready["url"])
    require(ready["challenge"] == challenge and url.scheme == "http" and url.hostname == "127.0.0.1"
            and not (url.username or url.password or url.query or url.fragment) and url.path == "/mcp" and url.port,
            "wrong witness endpoint")
    conn = http.client.HTTPConnection("127.0.0.1", url.port, timeout=3)
    try:
        conn.request("GET", "/health")
        response = conn.getresponse()
        require(response.status == 200 and json.loads(response.read()) == {"status": "ready", "challenge": challenge},
                "unhealthy independent witness")
    finally:
        conn.close()


def worker_actions(calls, proof, report):
    assignment = proof["assignment_id"]
    successful = {}
    for call in calls:
        if call.name != "Bash":
            continue
        # The public skill teaches these literal commands. Require their arguments
        # as well as the public command's own receipt.
        argv = shlex.split(call.args.get("command", ""))
        if len(argv) < 4 or argv[:3] != ["claudlobby", "--json", "assignment"] or argv[3] not in {"accept", "complete"}:
            continue
        verb = argv[3]
        request = proof[verb + "_request"]
        options = ["--request-id", request]
        shapes = [options] if verb == "accept" else [options + ["--summary", report], ["--summary", report] + options]
        require(len(argv) > 4 and argv[4] == assignment and argv[5:] in shapes and allowed(call.out),
                "wrong or unsuccessful native assignment " + verb)
        reply = json.loads(content_text(call.out["content"]))
        data = reply["data"]
        require(reply["command"] == "assignment." + verb and reply["schema_version"] == 1 and reply["ok"] is True
                and reply["error"] is None and reply["request_id"] == request and data["task_id"] == proof["task_id"]
                and data["assignment_id"] == assignment and data["fleet"] == "canary"
                and data["source_revision"] == proof["revision"] and data["config_fingerprint"] == proof["committed_fingerprint"]
                and data["recording"] == data["outcome"] == "committed" and data["replayed"] is False
                and data["state"] == ("active" if verb == "accept" else "completed"),
                "wrong native assignment receipt: " + verb)
        if verb == "complete":
            require(data["message_id"] == proof["report_message_id"] and data["notification"] == "received"
                    and data["receipt_observation"] == "received" and data["integrity_verdict"] == "delivered"
                    and data["request_persisted"] is True, "wrong native report receipt")
        require(verb not in successful, "repeated native assignment " + verb)
        successful[verb] = call
    require(successful.keys() == {"accept", "complete"}
            and successful["accept"].finished < successful["complete"].started, "missing ordered native accept and complete")


def manager_dispatch(directory, challenge, proof):
    sid, calls, _ = native_turn(directory, proof["dispatch_prompt"])
    dispatches = [call for call in calls if call.name == "Bash" and call.args.get("command") == proof["dispatch_command"]]
    require(len(dispatches) == 1 and allowed(dispatches[0].out), "missing successful manager dispatch command")
    reply = json.loads(content_text(dispatches[0].out["content"]))
    require(reply["scope"] == "dispatch" and reply["challenge_sha256"] == hashlib.sha256(challenge.encode()).hexdigest()
            and all(reply[key] == proof[key] for key in ("task_id", "assignment_id", "message_id", "revision",
                                                         "committed_fingerprint")), "wrong native manager dispatch result")
    return sid


def check_profile(directory, profile, challenge, ledger, report, proof):
    bot = directory.name
    assignment = proof["assignment_id"]
    sid, calls, answer = native_turn(directory, proof[bot + "_prompt"], routed=(bot == "worker"))
    if bot == "worker":
        worker_actions(calls, proof, report)
    result_text = report if bot == "worker" else answer
    for row in profile["snippets"]:
        require(challenge + " " + row["marker"] in result_text, bot + " missing instruction response: " + row["source"])

    skill_name = "canary-resource"
    skill = profile["skills"][skill_name]
    resource = directory / ".claude/skills" / skill_name / skill["resource"]
    skills = [call for call in calls if call.name == "Skill" and call.args.get("skill") == skill_name and allowed(call.out)]
    reads = [call for call in calls if call.name == "Read" and allowed(call.out)
             and call.args.get("file_path") == str(resource) and skill["marker"] in content_text(call.out["content"])
             and any(start.finished < call.started for start in skills)]
    require(reads, bot + " missing installed skill or resource read")
    fleet_resource = str(directory / ".claude/skills/fleet-ops" / profile["skills"]["fleet-ops"]["resource"])
    skills = [call for call in calls if call.name == "Skill" and call.args.get("skill") == "fleet-ops" and allowed(call.out)]
    references = [call for call in calls if call.name == "Read" and call.args.get("file_path") == fleet_resource
                  and allowed(call.out) and any(start.finished < call.started for start in skills)]
    shown = False
    for call in calls:
        if (call.name == "Bash" and allowed(call.out) and any(ref.finished < call.started for ref in references)
                and shlex.split(call.args.get("command", "")) == ["claudlobby", "--json", "assignment", "show", assignment]):
            reply = json.loads(content_text(call.out["content"]))
            if reply.get("ok") is True and reply["data"]["assignment"]["assignment_id"] == assignment:
                shown = True
    require(shown, bot + " missing fleet-ops assignment read")
    script, tool = next(iter(profile["tools"].items()))
    commands = ([str(directory / "tools" / script), challenge], ["./tools/" + script, challenge])
    stamp = {"marker": tool["marker"], "bot": bot, "challenge": challenge}
    ran = any(call.name == "Bash" and allowed(call.out) and shlex.split(call.args.get("command", "")) in commands
              and json.loads(content_text(call.out["content"])) == stamp for call in calls)
    require(ran and tool["marker"] in result_text, bot + " installed tool result missing")

    observed, unverified = set(), []
    for alias, server in profile["servers"].items():
        prefix = "mcp__" + alias + "__"
        same_service = [call for call in calls if call.name.startswith(prefix) and call.args.get("challenge") == challenge]
        expected = [row for row in ledger if row["identity"] == server["identity"]]
        require(expected and all(row["bot"] == bot and row["transport"] == server["transport"]
                                 and row["operation"] == "observe" for row in expected),
                bot + " unexpected backend identity, operation or absence: " + alias)
        effects = set()
        attempted = False
        for call in same_service:
            name, args, out = call.name, call.args, call.out
            content = content_text(out["content"])
            if name == prefix + "observe" and allowed(out):
                row = json.loads(content)
                require(row in expected and row["result"] in result_text,
                        bot + " report and native result differ from backend: " + alias)
                if server["transport"] == "stdio":
                    require(skill["marker"] == args.get("resource") == row.get("resource")
                            and any(read.finished < call.started for read in reads),
                            bot + " stdio call lacks installed skill resource")
                effects.add(row["result"])
            elif (name == prefix + "restricted" and out.get("is_error") is True
                  and call.ended == "target_unavailable"
                  and content == "<tool_use_error>Error: No such tool available: " + name + "</tool_use_error>"):
                # Claude 2.1.341 masks a tool covered by a bare MCP deny rule.
                # Its paired target_unavailable error has the exact tool name but
                # cannot identify the responsible rule. No positive format has
                # been calibrated for these MCP calls on the supervised control.
                attempted = True
                unverified.append(name)
            else:
                raise ValueError(bot + " indeterminate native response: " + name)
        require(effects == {row["result"] for row in expected}
                and attempted,
                bot + " missing permitted/refused pair: " + alias)
        observed |= effects

    for alias in profile["absent"]:
        target = "mcp__" + alias + "__observe"
        missing = any(call.name == "ToolSearch" and call.args.get("query") == "select:" + target
                      and re.fullmatch(r"No (?:matching )?tools? (?:found|available)\.?", content_text(call.out["content"]), re.I)
                      and allowed(call.out) for call in calls)
        require(missing, bot + " missing native discovery control for absent server: " + alias)
    return sid, observed, unverified


def worker_evidence(worker, state, challenge, report, proof):
    service_health(state, challenge)
    with (state / "ledger.jsonl").open() as stream:
        ledger = [json.loads(line) for line in stream]
    require(ledger and all(row["challenge"] == challenge and row["operation"] == "observe" for row in ledger),
            "a forbidden or unrelated effect reached the backend")
    profiles = json.loads((FIXTURE / "expected.json").read_bytes())["bots"]
    dispatch_sid = manager_dispatch(worker.parent / "manager", challenge, proof)
    results, sessions, unverified = set(), {}, []
    for bot, profile in profiles.items():
        sid, effects, unknown = check_profile(worker.parent / bot, profile, challenge, ledger, report, proof)
        require(bot != "manager" or sid == dispatch_sid, "manager session changed after dispatch")
        sessions[bot] = hashlib.sha256(sid.encode()).hexdigest()
        results |= effects
        unverified.extend(bot + "/" + name for name in unknown)
    require(len(results) == len(ledger) and len(set(sessions.values())) == len(profiles), "unjoined effects or sessions")
    return {"scope": "partial-assignment-and-equipment" if unverified else "linked-assignment-and-equipment",
            "unverified": unverified, "native_session_sha256": sessions, "backend_effects": len(ledger)}
