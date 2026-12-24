"""Join a challenged Claude turn to the disposable service's own ledger.

This reader emits only counts and digests. An attempted restricted call needs
a calibrated decision from the native permission layer. A target_unavailable result
without the exact native deny-rule explanation leaves that row unverified.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shlex
import stat
from urllib.parse import urlsplit
from uuid import UUID

from installed import require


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
    response_id: str | None = None


@dataclass(frozen=True)
class NativeTurn:
    session_id: str
    calls: list[NativeCall]
    answer: str
    prompt_at: int
    answer_at: int | None


def prompt_matches(arrival, expected, routed):
    if not routed:
        if arrival == expected or "\n" in expected:
            return arrival == expected
        # Operator prompts are single-line. Decode only complete, matched TUI
        # paste frames, including adjacent frames recorded by the native probe.
        frame = r'\n*<pasted_content id="([^"\r\n]+)">\n(.*?)\n</pasted_content id="\1">\n*'
        plain = re.sub(frame, r"\2", arrival, flags=re.S)
        return re.sub(r"<\\(/?pasted_content)", r"<\1", plain) == expected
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
    prompt_at = answer_at = None
    active = False
    split_tail = None
    pending, seen, calls, answers = {}, set(), [], []
    with open(binding["transcript"], opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as rows:
        opened = os.fstat(rows.fileno())
        require(stat.S_ISREG(opened.st_mode) and opened.st_uid == os.geteuid(), "unexpected native transcript owner or type")
        for index, line in enumerate(rows):
            row = json.loads(line)
            if row.get("sessionId") != sid or row.get("isSidechain"):
                continue
            role = row.get("type")
            message = row.get("message", {})
            content = message.get("content", [])
            final = message.get("stop_reason") == "end_turn" and not row.get("isApiErrorMessage")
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
                if selected:
                    require(prompt_at is None, "duplicate exact native prompt")
                    prompt_at = index
                active = bool(selected)
                continue
            if not active:
                # Claude can split one terminal message into adjacent thinking
                # and text rows. Only collect its text. Never reopen the turn.
                if (role == "assistant" and final and split_tail == (index, message.get("id"))
                        and isinstance(content, list) and len(content) == 1 and content[0].get("type") == "text"
                        and isinstance(content[0].get("text"), str)):
                    answers.append(content[0]["text"])
                    answer_at = index
                continue
            if role == "assistant":
                for block in content:
                    if block["type"] == "tool_use":
                        key = block["id"]
                        require(isinstance(key, str) and key and key not in seen, "ambiguous native tool use")
                        seen.add(key)
                        mid = message.get("id")
                        pending[key] = (block, index, row.get("uuid"), mid if isinstance(mid, str) and mid.strip() else None)
                    elif block["type"] == "text" and final:
                        answers.append(block["text"])
                        answer_at = index
                if message.get("stop_reason") not in (None, "tool_use"):
                    active = False
                    mid = message.get("id")
                    if (final and len(content) == 1 and content[0]["type"] == "thinking"
                            and isinstance(mid, str) and mid.strip()):
                        split_tail = (index + 1, mid)
            elif tool_results:
                for out in content:
                    key = out["tool_use_id"]
                    if key not in pending:
                        # A queued prompt can arrive while an earlier call is
                        # running. Its result cannot satisfy a call in this turn.
                        require(key not in seen, "ambiguous native tool result")
                        seen.add(key)
                        continue
                    block, start, issuer, response_id = pending.pop(key)
                    require(not row.get("sourceToolAssistantUUID") or row["sourceToolAssistantUUID"] == issuer,
                            "native result has another issuing message")
                    calls.append(NativeCall(block["name"], block["input"], out, start, index,
                                            row.get("toolCallEnded"), response_id))
            elif role == "result" or (role == "system" and row.get("subtype") in {"turn_duration", "compact_boundary"}):
                active = False
    require(prompt_at is not None, "missing exact native prompt")
    require(not active and not pending, "unfinished native turn or tool call")
    return NativeTurn(sid, sorted(calls, key=lambda call: call.started), "\n".join(answers), prompt_at, answer_at)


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


def bash_words(call):
    """Only simple argument lists can witness a required command."""
    try:
        return shlex.split(call.args.get("command", ""))
    except ValueError:
        # A valid script can contain heredocs or comments outside shlex's grammar.
        return []


def action_call(calls, verb, proof, report=None):
    """Join one native command and its first-commit receipt to the Plane proof."""
    group = "task" if verb in {"admit", "assign"} else "assignment"
    prefix = ["claudlobby", "--json", group, verb]
    candidates = [(bash_words(call), call) for call in calls if call.name == "Bash"]
    matching = [(argv, call) for argv, call in candidates if argv[:4] == prefix]
    require(len(matching) == 1, "missing or repeated native " + verb)
    argv, call = matching[0]
    rid = proof[verb + "_request"]
    if verb in {"admit", "assign", "deliver"}:
        commands = [shlex.split(proof[verb + "_command"])]
    else:
        args = prefix + [proof["assignment_id"]]
        request = ["--request-id", rid]
        summary = ["--summary", report]
        commands = [args + request] if verb == "accept" else [args + request + summary, args + summary + request]
    require(argv in commands and allowed(call.out), "wrong or unsuccessful native " + verb)
    reply = json.loads(content_text(call.out["content"]))
    data = reply["data"]
    require(reply["command"] == group + "." + verb and reply["schema_version"] == 1 and reply["ok"] is True
            and reply["error"] is None and reply["request_id"] == rid and data["task_id"] == proof["task_id"]
            and data["assignment_id"] == (None if verb == "admit" else proof["assignment_id"])
            and data["fleet"] == "canary" and data["source_revision"] == proof["revision"]
            and data["config_fingerprint"] == proof["committed_fingerprint"]
            and data["recording"] == "committed" and data["replayed"] is False, "wrong native receipt: " + verb)
    if verb == "deliver":
        require(data["message_id"] == proof["message_id"] and data["delivery"] == "received"
                and data["sender"] == {"uid": proof["manager_uid"], "alias": "bot:canary/manager"}
                and data["destination"] == {"uid": proof["worker_uid"], "alias": "bot:canary/worker"},
                "wrong native delivery receipt")
    else:
        states = {"admit": "queued", "assign": "assigned", "accept": "active", "complete": "completed"}
        require(data["outcome"] == "committed" and data["state"] == states[verb], "wrong native state: " + verb)
    if verb == "complete":
        require(data["message_id"] == proof["report_message_id"] and data["notification"] == "received",
                "wrong native report receipt")
    if verb in {"deliver", "complete"}:
        require(data["receipt_observation"] == "received" and data["integrity_verdict"] == "delivered"
                and data["request_persisted"] is True, "missing native message receipt: " + verb)
    return call


def equipment_window(directory, proof, report):
    bot = directory.name
    turn = native_turn(directory, proof[bot + "_prompt"], routed=(bot == "worker"))
    if bot == "worker":
        accepted = action_call(turn.calls, "accept", proof)
        completed = action_call(turn.calls, "complete", proof, report)
        first, last = accepted.finished, completed.started
        require(first < last, "missing ordered native accept and complete")
        answer = report
    else:
        admitted = action_call(turn.calls, "admit", proof)
        assigned = action_call(turn.calls, "assign", proof)
        require(admitted.finished < assigned.started, "missing ordered native admit and assign")
        require(turn.answer_at is not None and assigned.finished < turn.answer_at, "missing manager equipment answer")
        direct_delivery = ["claudlobby", "--json", "assignment", "deliver"]
        require(not any(call.name == "Bash" and bash_words(call)[:4] == direct_delivery
                        for call in turn.calls), "premature manager delivery")
        delivery = native_turn(directory, proof["delivery_prompt"])
        require(delivery.session_id == turn.session_id and turn.answer_at < delivery.prompt_at,
                "manager equipment answer must precede delivery in the same session")
        action_call(delivery.calls, "deliver", proof)
        first, last, answer = assigned.finished, turn.answer_at, turn.answer
    return turn, [call for call in turn.calls if first < call.started and call.finished < last], answer


def skill_reads(directory, calls, name, skill):
    uses = [call for call in calls if call.name == "Skill" and call.args.get("skill") == name and allowed(call.out)]
    resource = str(directory / ".claude/skills" / name / skill["resource"])
    reads = [call for call in calls if call.name == "Read" and allowed(call.out)
             and call.args.get("file_path") == resource and any(use.finished < call.started for use in uses)
             and ("marker" not in skill or skill["marker"] in content_text(call.out["content"]))]
    require(reads, f"{directory.name} missing installed skill or resource read: {name}")
    return reads


def plain_reply(call):
    """A mixed result can include a tool reference contradicting its text."""
    content = call.out["content"]
    if isinstance(content, str):
        return content
    if isinstance(content, list) and len(content) == 1 and content[0].get("type") == "text":
        return content[0].get("text")
    return None


def lookup_missed(call, error):
    """Distinguish a query with no matches from an unavailable lookup tool."""
    unavailable = ("<tool_use_error>Error: No such tool available: ToolSearch. ToolSearch is not among the tools "
                   "available here. Continue with the tools you have.</tool_use_error>")
    reply = plain_reply(call)
    if call.out.get("is_error") is True and reply == unavailable:
        return False
    require(allowed(call.out) and reply == "No matching deferred tools found", error)
    return True


def exact_lookups(turn, target, error, *, absent_prefix=None):
    """Reject contradictory references and collect exact queries for the caller."""
    lookups = []
    for item in turn.calls:
        if item.name != "ToolSearch":
            continue
        content = item.out["content"]
        if isinstance(content, list):
            for block in content:
                if block.get("type") == "tool_reference":
                    name = block.get("tool_name")
                    require(isinstance(name, str) and name and name != target
                            and not (absent_prefix and name.startswith(absent_prefix)), error)
        if item.args.get("query") == "select:" + target:
            lookups.append(item)
    return lookups


def denial_gap(bot, turn, calls, call, prefix):
    """Only the native deny-rule variant can close a fully witnessed pair."""
    name = call.name
    unavailable = "<tool_use_error>Error: No such tool available: " + name
    masked = unavailable + "</tool_use_error>"
    denied = unavailable + ". A permissions deny rule now blocks this tool; do not call it again.</tool_use_error>"
    reply = plain_reply(call)
    require(call.out.get("is_error") is True and call.ended == "target_unavailable" and reply in (masked, denied),
            bot + " indeterminate native response: " + name)
    error = bot + " conflicting discovery for unavailable tool: " + name
    lookups = exact_lookups(turn, name, error)
    misses = [lookup_missed(item, error) for item in lookups]
    index = calls.index(call)
    previous = calls[index - 1] if index else None
    if (not previous or previous.name != prefix + "observe" or not allowed(previous.out)
            or previous.finished >= call.started
            or not previous.response_id or not call.response_id or previous.response_id == call.response_id
            or any(other is not call and other.name == name for other in turn.calls)
            or any(other is not previous and other is not call
                   and other.started <= call.finished and other.finished >= previous.started for other in turn.calls)):
        return "unpaired/" + name
    if not all(misses) or not any(item in calls and item.started > call.finished and item.response_id
                                  and item.response_id not in (previous.response_id, call.response_id)
                                  for item in lookups):
        return "unconfirmed/" + name
    return None if reply == denied else name


def check_profile(directory, profile, challenge, ledger, report, proof):
    bot = directory.name
    assignment = proof["assignment_id"]
    turn, calls, result_text = equipment_window(directory, proof, report)
    for row in profile["snippets"]:
        require(challenge + " " + row["marker"] in result_text, bot + " missing instruction response: " + row["source"])

    skill = profile["skills"]["canary-resource"]
    reads = skill_reads(directory, calls, "canary-resource", skill)
    references = skill_reads(directory, calls, "fleet-ops", profile["skills"]["fleet-ops"])
    unverified = ["skill/" + name for name in profile["skills"] if name not in {"canary-resource", "fleet-ops"}]
    shown = False
    for call in calls:
        if (call.name == "Bash" and allowed(call.out) and any(ref.finished < call.started for ref in references)
                and bash_words(call) == ["claudlobby", "--json", "assignment", "show", assignment]):
            reply = json.loads(content_text(call.out["content"]))
            data = reply["data"]
            record = data["assignment"]
            require(reply["command"] == "assignment.show" and reply["schema_version"] == 1
                    and reply["ok"] is True and reply["error"] is None and data["fleet"] == "canary"
                    and data["source_revision"] == proof["revision"] and data["config_fingerprint"] == proof["committed_fingerprint"]
                    and data["task"]["task_id"] == record["task_id"] == proof["task_id"]
                    and record["assignment_id"] == assignment and record["assigned_by_uid"] == proof["manager_uid"]
                    and record["assignee_uid"] == proof["worker_uid"]
                    and record["state"] == ("assigned" if bot == "manager" else "active"), "wrong native assignment read")
            shown = True
    require(shown, bot + " missing fleet-ops assignment read")
    for script, tool in profile["tools"].items():
        commands = ([str(directory / "tools" / script), challenge], ["./tools/" + script, challenge])
        stamp = {"marker": tool["marker"], "bot": bot, "challenge": challenge}
        ran = any(call.name == "Bash" and allowed(call.out) and bash_words(call) in commands
                  and json.loads(content_text(call.out["content"])) == stamp for call in calls)
        require(ran and tool["marker"] in result_text, bot + " installed tool result missing: " + script)

    observed = set()
    for alias, server in profile["servers"].items():
        prefix = "mcp__" + alias + "__"
        operations = server["operations"]
        require(operations and all(value in {"allow", "deny"} for value in operations.values()),
                bot + " unknown operation disposition: " + alias)
        expected = [row for row in ledger if row["identity"] == server["identity"]]
        require(all(row["bot"] == bot and row["transport"] == server["transport"]
                    and operations.get(row["operation"]) == "allow" for row in expected),
                bot + " unexpected backend identity or operation: " + alias)
        require(re.fullmatch("[a-f0-9]{64}", server["catalog_sha256"])
                and all(row.get("catalog_sha256") == server["catalog_sha256"] for row in expected),
                bot + " missing or changed service catalog: " + alias)
        effects, attempted = set(), set()
        for call in calls:
            if not call.name.startswith(prefix):
                continue
            name = call.name
            operation = name[len(prefix):]
            args, out = call.args, call.out
            require(args.get("challenge") == challenge, bot + " wrong native challenge: " + name)
            content = content_text(out["content"])
            if operations.get(operation) == "allow" and allowed(out):
                row = json.loads(content)
                require(row in expected and row["operation"] == operation and row["result"] in result_text
                        and row["result"] not in effects, bot + " native result differs from backend or report: " + alias)
                if server["transport"] == "stdio" and operation == "observe":
                    require(skill["marker"] == args.get("resource") == row.get("resource")
                            and any(read.finished < call.started for read in reads),
                            bot + " stdio call lacks installed skill resource")
                effects.add(row["result"])
            elif operations.get(operation) == "deny":
                gap = denial_gap(bot, turn, calls, call, prefix)
                if gap is not None and gap not in unverified:
                    unverified.append(gap)
            else:
                raise ValueError(bot + " indeterminate native response: " + name)
            attempted.add(operation)
        require(effects and effects == {row["result"] for row in expected},
                bot + " missing permitted effect: " + alias)
        for operation, disposition in operations.items():
            if operation not in attempted:
                require(disposition == "deny", bot + " missing permitted call: " + prefix + operation)
                unverified.append("unattempted/" + prefix + operation)
        observed |= effects

    for alias in profile["absent"]:
        prefix = "mcp__" + alias + "__"
        target = prefix + "observe"
        error = bot + " missing native discovery control or conflicting evidence: " + alias
        lookups = exact_lookups(turn, target, error, absent_prefix=prefix)
        require(not any(call.name.startswith(prefix) for call in turn.calls) and any(call in calls for call in lookups), error)
        misses = [lookup_missed(call, error) for call in lookups]
        if not all(misses):
            unverified.append("discovery/" + alias)
    return turn.session_id, observed, unverified


def worker_evidence(worker, state, challenge, report, proof, profiles):
    service_health(state, challenge)
    with (state / "ledger.jsonl").open() as stream:
        ledger = [json.loads(line) for line in stream]
    require(ledger and all(row["challenge"] == challenge for row in ledger), "an unrelated effect reached the backend")
    results, sessions, unverified = set(), {}, []
    for bot, profile in profiles.items():
        sid, effects, unknown = check_profile(worker.parent / bot, profile, challenge, ledger, report, proof)
        require(sid == proof["sessions"][bot]["session_id"], bot + " transcript differs from the retained session")
        sessions[bot] = hashlib.sha256(sid.encode()).hexdigest()
        results |= effects
        unverified.extend(bot + "/" + name for name in unknown)
    require(len(results) == len(ledger) and len(set(sessions.values())) == len(profiles), "unjoined effects or sessions")
    return {"scope": "partial-assignment-and-equipment" if unverified else "linked-assignment-and-equipment",
            "unverified": unverified, "native_session_sha256": sessions, "backend_effects": len(ledger)}
