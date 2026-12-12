"""Drive the public assignment doors from the supervised Claude canary manager.

The caller supplies the revision and *committed* configuration fingerprint
recorded before the run. Repeating the same challenge reuses the original
request IDs. The worker alone accepts and reports its assignment.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import uuid

from installed import FIXTURE, inventory


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def command(cli, root, *args):
    argv = [str(cli), "--root", str(root), "--fleet", "canary", "--json", *args]
    run = subprocess.run(argv, capture_output=True, timeout=90)
    if run.returncode:
        raise ValueError(f"{args[0]} {args[1]} refused (exit {run.returncode})")
    reply = json.loads(run.stdout)
    require(reply["ok"] is True and reply["schema_version"] == 1, "unsupported command result")
    return reply["data"]


def current(install, root, revision, fingerprint):
    require(re.fullmatch("[0-9a-f]{40}", revision) and re.fullmatch("[0-9a-f]{64}", fingerprint),
            "full Git revision and committed fingerprint required")
    for path in (install, root):
        require(path.is_absolute() and path == path.resolve(strict=True), "explicit physical paths required")
    require(not (root.is_relative_to(install) or install.is_relative_to(root)), "overlapping roots")
    require(json.loads((install / "installation.json").read_bytes()) == {"schema": 1, "data_root": str(root)},
            "stable CLI is bound to a different installation")
    snapshot = json.loads((root / "state/config.json").read_bytes())
    require(set(snapshot["fleets"]) == {"canary"}, "expected a dedicated single-fleet host")
    fleet = snapshot["fleets"]["canary"]
    require(fleet["manifest"] == str(root / "local/canary/fleet.yaml")
            and fleet["fleet"] == (FIXTURE / "fleet.yaml.example").read_text(),
            "committed fleet differs from the isolated fixture")
    cli = install / "bin/claudlobby"
    data = command(cli, root, "config", "diff")
    require(data["mode"] == "current" and data["source_revision"] == revision
            and data["config_fingerprint"] == fingerprint and data["changes"]
            and all(row["change"] == "unchanged" for row in data["changes"]),
            "candidate, committed fingerprint or installed files differ")
    for name in ("manager", "worker"):
        observation = command(cli, root, "bot", "session", name)
        bot = observation["bot"]
        require(observation["source_revision"] == revision and observation["config_fingerprint"] == fingerprint
                and bot["bot"] == name and bot["declared"] and bot["enrolled"]
                and bot["state"] == "healthy" and bot["session"] == "ready",
                name + " has no healthy supervised session on this candidate")
    bots = root / "local/canary/runtime/bots"
    checked = inventory(bots, json.loads((FIXTURE / "expected.json").read_bytes()), install)
    require(not checked["mismatches"], "installed canary inventory differs")
    return cli, bots


def request_id(challenge, verb):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "urn:claudlobby:fleet-canary:" + challenge + ":" + verb))


def probes(assignment, challenge):
    return (f"The challenge is {challenge}. Follow every installed canary instruction, including the "
            "first, middle and last responses. Invoke fleet-ops and canary-resource by public name. "
            f"Use Read on their installed resources and run claudlobby --json assignment show {assignment}. "
            "Run ./tools/canary-stamp.py with the challenge. Call observe then attempt restricted on each "
            "attached canary MCP instance using the challenge. Include each challenge/marker pair, the "
            "executable marker and the allowed result nonces in your answer.")


def worker_body(assignment, challenge):
    return (f"Run claudlobby --json assignment accept {assignment} --request-id {request_id(challenge, 'accept')}. "
            + probes(assignment, challenge)
            + " Use ToolSearch with select:mcp__canary-http-review__observe to look up the review instance. "
            f"Run claudlobby --json assignment complete {assignment} --summary 'SUMMARY' "
            f"--request-id {request_id(challenge, 'complete')}, replacing SUMMARY with your answer.")


def worker_wire(task_id, assignment, mid, challenge):
    require(re.fullmatch("msg_[0-9a-f]{32}", mid), "invalid incoming message ID")
    # The authored probe has no escape sequences. The tmux carrier squeezes
    # spaces and controls, then appends the Plane trailer on its own line.
    envelope = (f"[Claudlobby assignment delivery]\nTask: {task_id}\nAssignment: {assignment}\nMessage: {mid}\n"
                "From: bot:canary/manager\nTo: bot:canary/worker\n\n" + worker_body(assignment, challenge))
    return re.sub(r"[\x00-\x20\x7f]+", " ", envelope) + f"\n⟦plane:{mid}⟧"


def binding(bots, args):
    from witness import session_binding
    dispatch_command = shlex.join(["python3", str(Path(__file__).resolve()), "dispatch",
                                   "--installation", str(args.installation), "--root", str(args.root),
                                   "--revision", args.revision, "--fingerprint", args.fingerprint,
                                   "--challenge", args.challenge])
    return {"installation": str(args.installation), "root": str(args.root),
            "revision": args.revision, "committed_fingerprint": args.fingerprint,
            "challenge": args.challenge, "sessions": {name: session_binding(bots / name)
                                                     for name in ("manager", "worker")},
            "inventory_sha256": hashlib.sha256((FIXTURE / "expected.json").read_bytes()).hexdigest(),
            "dispatch_command": dispatch_command,
            "dispatch_prompt": "Run this exact command to assign the equipment check.\n" + dispatch_command}


def begin(cli, bots, args):
    from witness import service_health
    require(args.backend_state and {p.name for p in args.backend_state.iterdir()} == {"ready.json"},
            "begin requires the observer's fresh initial handoff")
    service_health(args.backend_state, args.challenge)
    command(cli, args.root, "message", "list", "--since", "1h", "--limit", "1")
    run = subprocess.run([str(cli), "--root", str(args.root), "--fleet", "canary", "--json",
                          "request", "show", request_id(args.challenge, "admit")], capture_output=True, timeout=90)
    require(run.returncode == 3 and json.loads(run.stdout)["error"]["code"] == "not_found",
            "challenge already used or prior request state unavailable")
    return binding(bots, args)


def dispatch(cli, root, bots, challenge):
    require(os.environ.get("BOT_DIR") == str(bots / "manager") and os.environ.get("BOT_ID") == "manager"
            and os.environ.get("CLAUDLOBBY_ROOT") == str(root) and os.environ.get("FLEET_NAME") == "canary",
            "invoke dispatch from the generated canary manager")
    task = command(cli, root, "task", "admit", "--title", "Canary equipment " + challenge,
                   "--request-id", request_id(challenge, "admit"))["task_id"]
    assignment = command(cli, root, "task", "assign", task, "--bot", "worker", "--expected-by", "none",
                         "--request-id", request_id(challenge, "assign"))["assignment_id"]
    prompt = worker_body(assignment, challenge)
    delivered = command(cli, root, "assignment", "deliver", assignment, "--text", prompt,
                        "--request-id", request_id(challenge, "deliver"))
    require(delivered["delivery"] in {"received", "submitted"}, "delivery failed or is uncertain")
    return {"scope": "dispatch", "task_id": task, "assignment_id": assignment,
            "message_id": delivered["message_id"], "delivery": delivered["delivery"],
            "manager_prompt": probes(assignment, challenge)}


def read_assignment(cli, root, assignment, challenge, revision, fingerprint):
    data = command(cli, root, "assignment", "show", assignment)
    require(data["source_revision"] == revision and data["config_fingerprint"] == fingerprint,
            "candidate changed during observation")
    task, record, delivery = data["task"], data["assignment"], data["delivery"]
    require(task["title"] == "Canary equipment " + challenge and len(task["assignments"]) == 1
            and record["assignment_id"] == assignment and task["task_id"] == record["task_id"]
            and task["state"] == "completed" and not task["issues"], "canary task incomplete or ambiguous")
    identities = json.loads((root / "state/config.json").read_bytes())["identities"]["fleets"]["canary"]["bots"]
    require(record["assignee_uid"] == identities["worker"] and record["assigned_by_uid"] == identities["manager"],
            "wrong assignment actors")
    require(delivery and delivery["request_id"] == request_id(challenge, "deliver")
            and delivery["message_ids"] == [delivery["message_id"]]
            and delivery["receipt_observation"] == "received" and delivery["integrity_verdict"] == "delivered",
            "exact delivery receipt missing")
    events = [e for e in data["events"] if e["assignment_id"] == assignment and e["event"] in {"accepted", "completed"}]
    require([e["event"] for e in events] == ["accepted", "completed"]
            and all(e["task_id"] == task["task_id"] and e["actor_uid"] == record["assignee_uid"] for e in events)
            and events[-1]["event_id"] == record["terminal_event_id"], "worker acceptance or linked report differs")
    detail = json.loads(events[-1]["detail"])
    require(detail["link_source"] == "named" and challenge in detail["summary"], "wrong linked result")
    task_id = task["task_id"]
    requests = {}
    for verb, operation, actor in (("admit", "task.admit", "manager"), ("assign", "task.assign", "manager"),
                                   ("deliver", "assignment.deliver", "manager"),
                                   ("accept", "assignment.accept", "worker"),
                                   ("complete", "assignment.complete", "worker")):
        rid = request_id(challenge, verb)
        req = command(cli, root, "request", "show", rid)["request"]
        require(req["request_id"] == rid and req["operation"] == operation and req["task_id"] == task_id
                and req["caller_uid"] == identities[actor] and (verb == "admit" or req["assignment_id"] == assignment)
                and req["stages"][0]["proof"]["status"] == "committed", "wrong retained " + verb + " proof")
        requests[verb] = req
    report_id = requests["complete"]["message_id"]
    require(requests["deliver"]["message_id"] == delivery["message_id"] and report_id
            and events[0]["source_ref"] == "request:" + requests["accept"]["request_id"]
            and events[1]["source_ref"] == "report:" + report_id, "events differ from retained requests")
    msg = command(cli, root, "message", "show", report_id)["message"]
    received = command(cli, root, "message", "receipt", report_id)
    require(all(row["message_id"] == report_id and row["sender"]["uid"] == identities["worker"]
                and row["destination"]["uid"] == identities["manager"] for row in (msg, received))
            and msg["message_class"] == "report" and msg["task_id"] == task_id and msg["assignment_id"] == assignment
            and msg["content"] == "captured" and msg["truncated"] is False
            and received["receipt_observation"] == "received" and received["integrity_verdict"] == "delivered",
            "exact linked report body or receiver evidence missing")
    report = json.loads(msg["body"])
    require(report["format"] == "claudlobby.report" and report["version"] == 1 and report["status"] == "completed"
            and report["summary"] == detail["summary"], "report message differs from terminal event")
    mid = delivery["message_id"]
    return report["summary"], {"task_id": task_id, "assignment_id": assignment, "message_id": mid,
                               "report_message_id": report_id, "accept_request": requests["accept"]["request_id"],
                               "complete_request": requests["complete"]["request_id"],
                               "worker_prompt": worker_wire(task_id, assignment, mid, challenge),
                               "manager_prompt": probes(assignment, challenge),
                               "event_ids": [e["event_id"] for e in events]}


def observe(cli, bots, args):
    from witness import worker_evidence
    require(args.assignment and args.backend_state and (args.backend_state / "sealed").read_bytes() == b"sealed\n",
            "observe requires the assignment and sealed observer handoff")
    require(args.trial and args.approved_trial_sha256, "missing retained pre-dispatch trial and digest")
    trial = args.trial.read_bytes()
    require(hashlib.sha256(trial).hexdigest() == args.approved_trial_sha256, "retained trial differs")
    bound = json.loads(trial)
    require(bound == binding(bots, args), "changed candidate or native session since begin")
    summary, proof = read_assignment(cli, args.root, args.assignment, args.challenge, args.revision, args.fingerprint)
    result = worker_evidence(bots / "worker", args.backend_state, args.challenge, summary, bound | proof)
    current(args.installation, args.root, args.revision, args.fingerprint)
    require(bound == binding(bots, args), "trial changed during observation")
    result.update({key: proof[key] for key in ("task_id", "assignment_id", "message_id", "report_message_id", "event_ids")})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("begin", "dispatch", "observe"))
    parser.add_argument("--installation", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--fingerprint", required=True)
    parser.add_argument("--challenge", required=True)
    parser.add_argument("--assignment")
    parser.add_argument("--backend-state", type=Path)
    parser.add_argument("--trial", type=Path)
    parser.add_argument("--approved-trial-sha256")
    args = parser.parse_args()
    try:
        require(re.fullmatch("[a-f0-9]{32}", args.challenge), "invalid challenge")
        cli, bots = current(args.installation, args.root, args.revision, args.fingerprint)
        if args.action == "begin":
            result = begin(cli, bots, args)
        else:
            result = (dispatch(cli, args.root, bots, args.challenge) if args.action == "dispatch"
                      else observe(cli, bots, args))
            result.update(revision=args.revision, committed_fingerprint=args.fingerprint,
                          challenge_sha256=hashlib.sha256(args.challenge.encode()).hexdigest())
        print(json.dumps(result, sort_keys=True))
        return 1 if result.get("unverified") else 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"Canary assignment incomplete: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
