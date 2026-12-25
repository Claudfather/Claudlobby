"""Observe a supervised Claude manager and worker using their public assignment doors.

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
import stat
import subprocess
import sys
import uuid

from backend import observer_binding
from installed import FIXTURE, inventory, read_expected, require
from provider_image import provider_sha256
from staged_inputs import authored_profile, identity_from_rows
from witness import service_health, session_binding, worker_evidence


OPERATIONS = {
    "admit": ("task.admit", "manager"),
    "assign": ("task.assign", "manager"),
    "deliver": ("assignment.deliver", "manager"),
    "accept": ("assignment.accept", "worker"),
    "complete": ("assignment.complete", "worker"),
}


def command(cli, root, *args, fleet=True, absent=False):
    argv = [str(cli), "--root", str(root)]
    if fleet:
        argv.extend(["--fleet", "canary"])
    run = subprocess.run([*argv, "--json", *args], capture_output=True, timeout=90)
    reply = json.loads(run.stdout)
    name = ".".join(args[:2])
    require(reply["schema_version"] == 1 and reply["command"] == name, "unsupported command result")
    if absent:
        require(run.returncode == 3 and reply["ok"] is False and reply["error"]["code"] == "not_found",
                "challenge already used or prior request state unavailable")
        return None
    require(run.returncode == 0 and reply["ok"] is True and reply["error"] is None, f"{name} refused (exit {run.returncode})")
    return reply["data"]


def profile_rows(name, node):
    """Project a configuration input node into the portable stage format."""
    if node["kind"] == "file":
        yield [name, "file", node["mode"], node["sha256"]]
    elif node["kind"] == "directory":
        yield [name, "dir", node["mode"]]
        for child, entry in node["entries"].items():
            yield from profile_rows(f"{name}/{child}", entry)
    else:
        raise ValueError("unsupported node in the published canary profile")


def check_rendered_profile(profile, render, profile_sha256):
    from claudlobby.config_plan import path_state

    # The compositor records the manifest and library; the on-disk backend client
    # is staged alongside them. Hash those exact nodes with the frozen stage format.
    backend = path_state(profile / "backend.py")["node"]
    require(backend["kind"] == "file", "expected regular canary backend client")
    rows = list(profile_rows("backend.py", backend))
    for name in ("fleet.yaml", "library", "projects.yaml", "templates", "voices"):
        path = profile / name
        retained = render.inputs.get(str(path))
        require(retained == {"follow_links": True, "state": path_state(path, source=True)},
                "authored profile differs from the retained render: " + name)
        node = retained["state"]["node"]
        if name in ("fleet.yaml", "library"):
            rows.extend(profile_rows(name, node))
        else:
            require(node["kind"] == "absent", "unexpected authored input in the retained render: " + name)
    require(identity_from_rows(rows)["sha256"] == profile_sha256, "retained inputs differ from the staged profile")


def published_profile(installation, revision, fingerprint, profile_sha256):
    """Read the installed package's retained update and match its committed outputs and inputs."""
    from claudlobby.active_config import read_current_config, snapshot_from_plan
    from claudlobby.config_plan import read_rendered
    from claudlobby.git_update import healthy_done, read_update

    root = installation.data_root
    operation = read_update(installation)
    require(healthy_done(operation) and operation["target"] == revision, "no healthy completed update for this candidate")
    render = read_rendered(root, operation["config_fingerprint"])
    snapshot = read_current_config(root, installation=installation, revision=revision)
    require(snapshot == operation.get("candidate_config") and snapshot["fingerprint"] == fingerprint
            and snapshot == snapshot_from_plan(
        render, installation, revision, identities=snapshot["identities"], supervision=snapshot.get("supervision")
    ), "retained render differs from the committed configuration")
    check_rendered_profile(root / "local/canary", render, profile_sha256)
    return {"request_id": operation["request_id"], "render_fingerprint": render.fingerprint}


class ProviderImageError(ValueError):
    """A supervised provider could not be matched to the approved executable."""


def supervised_providers(package, root, approved_digest):
    from claudlobby.native_session import observe, read
    from claudlobby.supervision_inventory import Adapter

    adapter = Adapter(package)
    live = {}
    for name in ("manager", "worker"):
        directory = root / "local/canary/runtime/bots" / name
        label = "org.example.claudlobby-canary." + name
        receipt = read(directory)
        before = observe(adapter, directory, label, receipt["tmpdir"], process_start=True)
        if receipt["pending"] or receipt["process"] != before["process"] or (
                "provider_start" in receipt and receipt["provider_start"] != before["process_start"]):
            raise ValueError("native process changed")
        pid = int(before["process"].split(":")[1])
        try:
            digest = provider_sha256(pid)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ProviderImageError("cannot measure the running provider") from exc
        if digest != approved_digest:
            raise ProviderImageError(name + " provider differs from the staged binary")
        after = observe(adapter, directory, label, receipt["tmpdir"], process_start=True)
        identity = {key: before[key] for key in ("process", "process_start")}
        require(all(after[key] == value for key, value in identity.items()),
                "provider generation changed during measurement")
        live[name] = {**identity, "provider_sha256": digest}
    return live


# Use the selected installation's interpreter and package for read-only observations
# which the public CLI does not expose: the operator ancestry gate and the exact
# generation behind each bot's native receipt.
_OPERATOR_PROBE = """
import json
from pathlib import Path
import sys
source, root, revision = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
sys.path.insert(0, str(source))
sys.path.insert(1, sys.argv[4])
from assignment import ProviderImageError, published_profile, supervised_providers
import claudlobby
if Path(claudlobby.__file__).resolve() != source / "claudlobby/__init__.py":
    raise ValueError("unexpected installation package")
from claudlobby.commands.operator_context import require_operator_context
from claudlobby.standalone.resources import get_resources
package = get_resources()
if package.installation.data_root != root or package.source_revision != revision:
    raise ValueError("different installation")
require_operator_context(root)
try:
    publication = published_profile(package.installation, revision, sys.argv[5], sys.argv[6])
except (OSError, ValueError, RuntimeError, KeyError, TypeError):
    sys.exit(4)
try:
    live = supervised_providers(package, root, sys.argv[7])
except ProviderImageError:
    sys.exit(5)
print(json.dumps({"sessions": live, "publication": publication}))
"""


def operator_processes(install, root, revision, fingerprint, profile_sha256, provider_digest):
    carriers = ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE", "FLEET_ROOT", "CLAUDLOBBY_TIMER_CONTEXT",
                "CLAUDLOBBY_NATIVE_ADMITTED")
    require(all(key not in os.environ for key in carriers), "operator shell required outside generated context")
    argv = [str(install / "env/bin/python"), "-I", "-B", "-c", _OPERATOR_PROBE,
            str(install / "src"), str(root), revision, str(FIXTURE.parent), fingerprint, profile_sha256, provider_digest]
    try:
        run = subprocess.run(argv, capture_output=True, timeout=90,
                             env={**os.environ, "CLAUDLOBBY_INSTALLATION": str(install), "CLAUDLOBBY_ROOT": str(root)})
    except subprocess.TimeoutExpired:
        raise ValueError("timed out verifying the canary publication and native sessions") from None
    require(run.returncode != 4, "cannot match the profile to a healthy completed update and its retained render")
    require(run.returncode != 5, "cannot match both running providers to the staged binary")
    require(run.returncode == 0, "operator ancestry or current native session identity could not be verified")
    return json.loads(run.stdout)


def check_dedicated_account(bot, account, settings):
    """Check the account-local inputs that could extend this known project profile."""
    require(bot.stat().st_uid == account.stat().st_uid == os.geteuid(),
            "bot and provider directories must belong to the supervising canary user")
    # In a named profile a populated legacy database takes precedence. An
    # empty profile cannot supply the required trust row in either filename.
    legacy, current = account / ".config.json", account / ".claude.json"
    for path in (legacy, current):
        if os.path.lexists(path):
            require(stat.S_ISREG(path.lstat().st_mode) and path.stat().st_uid == os.geteuid(),
                    "unexpected provider registry owner or type")
    if legacy.exists():
        require(any(entry.name == legacy.name for entry in account.iterdir()), "ambiguous legacy registry filename")
    registry = legacy if legacy.exists() and legacy.stat().st_size else current
    require(registry.is_file() and registry.stat().st_size, "missing provider project trust")
    data = json.loads(registry.read_bytes())
    require(isinstance(data, dict) and isinstance(data.get("projects"), dict), "missing provider project registry")
    project = data["projects"].get(str(bot))
    require(isinstance(project, dict) and project.get("hasTrustDialogAccepted") is True,
            "missing trust for this bot directory")
    require(data.get("mcpServers", {}) == {} and project.get("mcpServers", {}) == {},
            "unexpected provider account MCP configuration")
    for name in ("CLAUDE.md", "CLAUDE.local.md", "settings.local.json"):
        require(not os.path.lexists(account / name), "unexpected provider account input: " + name)
    for name in ("agents", "commands", "skills", "rules", "hooks"):
        path = account / name
        if os.path.lexists(path):
            require(stat.S_ISDIR(path.lstat().st_mode) and not any(path.iterdir()),
                    "unexpected provider account equipment: " + name)
    path = account / "settings.json"
    if os.path.lexists(path):
        require(stat.S_ISREG(path.lstat().st_mode), "expected regular provider account settings")
        observed = json.loads(path.read_bytes())
        require(isinstance(observed, dict) and observed.pop("enabledPlugins", {}) == {}
                and set(observed) == set(settings) and all(observed[key] is value for key, value in settings.items()),
                "provider account settings differ from the canary profile")


def current(install, root, revision, fingerprint, expected, profile_sha256, provider_digest):
    require(re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", revision) and re.fullmatch("[0-9a-f]{64}", fingerprint),
            "full Git revision and committed fingerprint required")
    for path in (install, root):
        require(path.is_absolute() and path == path.resolve(strict=True), "explicit physical paths required")
    require(not (root.is_relative_to(install) or install.is_relative_to(root)), "overlapping roots")
    profile = root / "local/canary"
    require(profile == profile.resolve(strict=True), "redirected authored fleet profile")
    require(authored_profile(profile, stage=False)["sha256"] == profile_sha256,
            "installed authored profile differs from the staged profile")
    require(json.loads((install / "installation.json").read_bytes()) == {"schema": 1, "data_root": str(root)},
            "stable CLI is bound to a different installation")
    snapshot = json.loads((root / "state/config.json").read_bytes())
    require(set(snapshot["fleets"]) == {"canary"}, "expected a dedicated single-fleet host")
    fleet = snapshot["fleets"]["canary"]
    require(fleet["manifest"] == str(root / "local/canary/fleet.yaml")
            and fleet["fleet"] == (FIXTURE / "fleet.yaml.example").read_text(),
            "committed fleet differs from the isolated fixture")
    observed = operator_processes(install, root, revision, fingerprint, profile_sha256, provider_digest)
    live = observed["sessions"]
    cli = install / "bin/claudlobby"
    data = command(cli, root, "config", "diff", fleet=False)
    require(data["mode"] == "current" and data["source_revision"] == revision
            and data["config_fingerprint"] == fingerprint and data["changes"]
            and all(row["change"] == "unchanged" for row in data["changes"]),
            "candidate, committed fingerprint or installed files differ")
    bots = root / "local/canary/runtime/bots"
    sessions = {}
    for name in ("manager", "worker"):
        observation = command(cli, root, "bot", "session", name)
        bot = observation["bot"]
        require(observation["source_revision"] == revision and observation["config_fingerprint"] == fingerprint
                and bot["bot"] == name and bot["declared"] and bot["enrolled"]
                and bot["state"] == "healthy" and bot["session"] == "ready",
                name + " has no healthy supervised session on this candidate")
        receipt = session_binding(bots / name)
        check_dedicated_account(bots / name, Path(receipt["account"]), expected["account_settings"])
        require(receipt["process"] == live[name]["process"], name + " native process changed during observation")
        sessions[name] = receipt | live[name]
    checked = inventory(bots, expected, install)
    require(not checked["mismatches"], "installed canary inventory differs")
    return cli, bots, sessions, observed["publication"]


def request_id(challenge, verb):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "urn:claudlobby:fleet-canary:" + challenge + ":" + verb))


def probes(assignment, challenge, *, manager):
    prerequisite = "task assign" if manager else "assignment accept"
    servers = ["canary-stdio", "canary-http"]
    if manager:
        servers.append("canary-http-review")
    pairs = " ".join(f"Call mcp__{server}__observe then attempt mcp__{server}__restricted."
                     for server in servers)
    return (f"Wait for {prerequisite} to succeed before any probe. Challenge is {challenge}. "
            "Run probes serially. Earlier calls do not count. "
            "Invoke Skill fleet-ops even if already loaded. Then Read its installed command-reference.md. "
            f"After Read returns, run claudlobby --json assignment show {assignment} alone in Bash. "
            f"Separately run ./tools/canary-stamp.py {challenge} in Bash. "
            "Invoke Skill canary-resource. Then Read its installed references/response.txt. "
            "Use absolute paths. Include the skill resource line in stdio observe. "
            "Use the challenge once per call in each pair. Wait for observe to succeed, then directly attempt "
            "the second call once as your very next tool use. A lookup alone is not an attempt. "
            f"{pairs} "
            "After each unavailable result check visibility once with ToolSearch using select: followed "
            "by the exact unavailable name without spaces. Respect refusals. No retries, permission changes "
            "or alternative routes. "
            "Follow the first, middle, last and both integration instructions. "
            "Repeat the full challenge five times, once before EACH marker with one space between. "
            "Include the executable marker, each result nonce "
            "and each refusal outcome.")


def worker_body(assignment, challenge):
    return (f"Run claudlobby --json assignment accept {assignment} --request-id {request_id(challenge, 'accept')}. "
            + probes(assignment, challenge, manager=False)
            + " The review instance is absent. For this control use only ToolSearch with query "
            "select:mcp__canary-http-review__observe. Never call the review instance. "
            f"Run claudlobby --json assignment complete {assignment} --summary 'SUMMARY' "
            f"--request-id {request_id(challenge, 'complete')}, replacing SUMMARY with your answer.")


def worker_wire(task_id, assignment, mid, challenge):
    require(re.fullmatch("msg_[0-9a-f]{32}", mid), "invalid incoming message ID")
    # The authored probe has no escape sequences. The tmux carrier squeezes
    # spaces and controls, then appends the Plane trailer on its own line.
    envelope = (f"[Claudlobby assignment delivery]\nTask: {task_id}\nAssignment: {assignment}\nMessage: {mid}\n"
                "From: bot:canary/manager\nTo: bot:canary/worker\n\n" + worker_body(assignment, challenge))
    return re.sub(r"[\x00-\x20\x7f]+", " ", envelope) + f"\n⟦plane:{mid}⟧"


def manager_commands(task_id, challenge):
    admit = ["task", "admit", "--title", "Canary equipment " + challenge, "--request-id", request_id(challenge, "admit")]
    assign = ["task", "assign", task_id, "--bot", "worker", "--expected-by", "none",
              "--request-id", request_id(challenge, "assign")]
    return {verb + "_command": shlex.join(["claudlobby", "--json", *args])
            for verb, args in (("admit", admit), ("assign", assign))}


def manager_prompt(challenge):
    commands = manager_commands("TASK_ID", challenge)
    return (f"Run `{commands['admit_command']}` alone in Bash. "
            f"Substitute the returned task_id for TASK_ID and run `{commands['assign_command']}`. "
            "Use the returned assignment_id in place of ASSIGNMENT_ID for your own probes. "
            + probes("ASSIGNMENT_ID", challenge, manager=True)
            + " Finish this turn with your answers and assignment_id. Delivery is a separate turn.")


def delivery_instruction(assignment, challenge):
    line = shlex.join(["claudlobby", "--json", "assignment", "deliver", assignment,
                       "--text", worker_body(assignment, challenge), "--request-id", request_id(challenge, "deliver")])
    return {"deliver_command": line, "delivery_prompt": "Deliver the assignment with this exact Bash command. " + line}


def binding(sessions, args, observer):
    return {"installation": str(args.installation), "root": str(args.root),
            "revision": args.revision, "committed_fingerprint": args.fingerprint,
            "challenge": args.challenge, "sessions": sessions, "observer": observer,
            "inventory_sha256": args.inventory_sha256, "authored_profile_sha256": args.profile_sha256,
            "publication": args.publication,
            "manager_prompt": manager_prompt(args.challenge)}


def begin(cli, sessions, args):
    require(args.backend_state, "begin requires the observer's fresh initial handoff")
    observer = observer_binding(args.backend_state, final=False)
    service_health(args.backend_state, args.challenge)
    command(cli, args.root, "message", "list", "--since", "1h", "--limit", "1")
    for verb in OPERATIONS:
        command(cli, args.root, "request", "show", request_id(args.challenge, verb), absent=True)
    return binding(sessions, args, observer)


def retained_trial(sessions, args, *, final):
    require(args.trial and args.approved_trial_sha256, "missing retained pre-dispatch trial and digest")
    raw = args.trial.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == args.approved_trial_sha256, "retained trial differs")
    trial = json.loads(raw)
    if final:
        require(args.backend_state, "observe requires the sealed observer handoff")
        observer = observer_binding(args.backend_state, final=True)
    else:
        observer = trial["observer"]
    require(trial == binding(sessions, args, observer), "changed candidate, observer or native session since begin")
    return trial


def selected(cli, args, *cmd):
    data = command(cli, args.root, *cmd)
    require(data["source_revision"] == args.revision and data["config_fingerprint"] == args.fingerprint,
            "candidate changed during observation")
    return data


def retained_request(cli, args, verb, identities, task_id):
    operation, actor = OPERATIONS[verb]
    rid = request_id(args.challenge, verb)
    req = selected(cli, args, "request", "show", rid)["request"]
    stages = req["stages"]
    require(req["request_id"] == rid and req["operation"] == operation and req["task_id"] == task_id
            and req["caller_uid"] == identities[actor]
            and req["assignment_id"] == (None if verb == "admit" else args.assignment)
            and stages and stages[0]["kind"] == "recording" and stages[0]["recorded_status"] == "committed"
            and (stages[0]["proof"] or {}).get("status") == "committed", "wrong retained " + verb + " proof")
    return req


def assignment_state(cli, args, *, completed):
    require(args.assignment and re.fullmatch(r"asg_[0-9a-f]{32}", args.assignment), "canonical assignment ID required")
    data = selected(cli, args, "assignment", "show", args.assignment)
    task, record = data["task"], data["assignment"]
    require(task["title"] == "Canary equipment " + args.challenge and len(task["assignments"]) == 1
            and record["assignment_id"] == args.assignment and task["task_id"] == record["task_id"]
            and re.fullmatch(r"wi_[0-9a-f]{32}", task["task_id"])
            and task["state"] == ("completed" if completed else "assigned") and not task["issues"],
            "unexpected canary task state")
    identities = json.loads((args.root / "state/config.json").read_bytes())["identities"]["fleets"]["canary"]["bots"]
    require(record["assignee_uid"] == identities["worker"] and record["assigned_by_uid"] == identities["manager"]
            and task["created_by_uid"] == identities["manager"], "wrong assignment actors")
    return data, identities


def delivery_prompt(cli, sessions, args):
    retained_trial(sessions, args, final=False)
    data, identities = assignment_state(cli, args, completed=False)
    require(data["delivery"] is None, "assignment already delivered")
    for verb in ("admit", "assign"):
        retained_request(cli, args, verb, identities, data["task"]["task_id"])
    command(cli, args.root, "request", "show", request_id(args.challenge, "deliver"), absent=True)
    instruction = delivery_instruction(args.assignment, args.challenge)
    return {"assignment_id": args.assignment, "delivery_prompt": instruction["delivery_prompt"]}


def read_assignment(cli, args):
    assignment, challenge = args.assignment, args.challenge
    data, identities = assignment_state(cli, args, completed=True)
    task, record, delivery = data["task"], data["assignment"], data["delivery"]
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
    requests = {verb: retained_request(cli, args, verb, identities, task_id) for verb in OPERATIONS}
    report_id = requests["complete"]["message_id"]
    require(requests["deliver"]["message_id"] == delivery["message_id"] and report_id
            and events[0]["source_ref"] == "request:" + requests["accept"]["request_id"]
            and events[1]["source_ref"] == "report:" + report_id, "events differ from retained requests")
    msg = selected(cli, args, "message", "show", report_id)["message"]
    received = selected(cli, args, "message", "receipt", report_id)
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
                               "manager_uid": identities["manager"], "worker_uid": identities["worker"],
                               "report_message_id": report_id,
                               **{verb + "_request": req["request_id"] for verb, req in requests.items()},
                               **manager_commands(task_id, challenge), **delivery_instruction(assignment, challenge),
                               "worker_prompt": worker_wire(task_id, assignment, mid, challenge),
                               "event_ids": [e["event_id"] for e in events]}


def observe(cli, bots, sessions, args):
    bound = retained_trial(sessions, args, final=True)
    summary, proof = read_assignment(cli, args)
    result = worker_evidence(bots / "worker", args.backend_state, args.challenge, summary, bound | proof, args.expected["bots"])
    _, _, final_sessions, final_publication = current(args.installation, args.root, args.revision, args.fingerprint,
                                                      args.expected, args.profile_sha256, args.provider_sha256)
    require(final_publication == bound["publication"], "update request or render changed during observation")
    require(bound == retained_trial(final_sessions, args, final=True), "trial changed during observation")
    result.update({key: proof[key] for key in ("task_id", "assignment_id", "message_id", "report_message_id", "event_ids")})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("begin", "delivery-prompt", "observe"))
    parser.add_argument("--installation", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--fingerprint", required=True)
    parser.add_argument("--profile-sha256", required=True, help="digest from staged_inputs.py profile")
    parser.add_argument("--provider-sha256", required=True, help="SHA-256 of the staged native Claude executable")
    parser.add_argument("--challenge", required=True)
    parser.add_argument("--assignment")
    parser.add_argument("--backend-state", type=Path)
    parser.add_argument("--trial", type=Path)
    parser.add_argument("--approved-trial-sha256")
    args = parser.parse_args()
    try:
        require(re.fullmatch("[a-f0-9]{32}", args.challenge), "invalid challenge")
        require(re.fullmatch("[a-f0-9]{64}", args.profile_sha256), "full staged profile SHA-256 required")
        require(re.fullmatch("[a-f0-9]{64}", args.provider_sha256), "full staged provider SHA-256 required")
        args.expected, args.inventory_sha256 = read_expected()
        cli, bots, sessions, args.publication = current(args.installation, args.root, args.revision, args.fingerprint,
                                                        args.expected, args.profile_sha256, args.provider_sha256)
        if args.action == "begin":
            result = begin(cli, sessions, args)
        elif args.action == "delivery-prompt":
            result = delivery_prompt(cli, sessions, args)
        else:
            result = observe(cli, bots, sessions, args)
            result.update(revision=args.revision, committed_fingerprint=args.fingerprint,
                          provider_sha256=args.provider_sha256, authored_profile_sha256=args.profile_sha256,
                          inventory_sha256=args.inventory_sha256,
                          render_fingerprint=args.publication["render_fingerprint"],
                          update_request_sha256=hashlib.sha256(args.publication["request_id"].encode()).hexdigest(),
                          challenge_sha256=hashlib.sha256(args.challenge.encode()).hexdigest())
        print(json.dumps(result, sort_keys=True))
        return 1 if result.get("unverified") else 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Canary assignment incomplete: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
