"""`task reviews`, which reads the verdicts on pull requests, and `task review`, with which a bot delivers one."""

from __future__ import annotations

from argparse import Namespace
from contextlib import closing, contextmanager
from pathlib import Path
import re
import sqlite3
import subprocess
from types import SimpleNamespace

from ..activation_state import ActivationError
from ..command_result import CommandFailure, CommandOutput
from ..plane.ids import ID_PATTERNS
from ..request_ids import canonical_request_id

_AGAIN = "Run the same command again: it finds what is already done and does only the rest."
_NOT_FILED = ("Run the command again: the review is not posted a second time. Give a new --request-id if this one was used "
              "for something else, and leave --assignment out if the assignment isn't yours or has ended.")
_MAY_NOT_SET = ('No "{context}" status: this GitHub login may not set one on {repo}. The review and the report stand. '
                'A GitHub App needs the permission "Commit statuses: read and write", which its owner approves on GitHub.')
_MOST = 65000  # characters of a review's own words: GitHub takes 65,536 with the first lines and the signature


def _repository(args) -> None:
    if args.seed:
        raise CommandFailure("conflict", "seed configuration has no review evidence")
    if (not isinstance(args.repo, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo)):
        raise CommandFailure("invalid_argument", "repository must be OWNER/REPO")
    if args.pr is not None and (type(args.pr) is not int or args.pr <= 0):
        raise CommandFailure("invalid_argument", "--pr requires a positive PR number")


@contextmanager
def _scope(args):
    """The selected configuration both commands work under. An error inside is named as one of theirs."""
    from ..active_config import runtime_read_stamp
    from ..activation_identity import read_current_identity_bindings
    from ..config_plan import PlanError
    from ..context import BotNotFoundError
    from ..operation_context import (
        OperationContextError, OperationContextUnavailableError, resolve_operation_scope,
    )
    from ..paths import InvalidPathSelector
    from ..plane.migrations import DowngradeError
    from ..plane.schema_state import PendingMigrationError

    release_id = None
    try:
        destination, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
        if destination.paths.seed:
            raise CommandFailure("conflict", "seed configuration has no review evidence")
        selected = runtime_read_stamp(destination.paths.root, package=destination.paths.package)
        if selected is None:
            raise CommandFailure("conflict", "active review selection is unavailable")
        release_id = selected.release_id
        bindings = read_current_identity_bindings(destination.paths.root, destination.fleet.name,
                                                   package=destination.paths.package)
        if (bindings["manager"] != destination.fleet.manager
                or set(bindings["bots"]) != set(destination.fleet.bots)):
            raise CommandFailure("conflict", "active caller fleet bindings differ from frozen scope",
                                 release_id=release_id)
        yield SimpleNamespace(root=destination.paths.root, package=destination.paths.package, fleet=destination.fleet,
                              origin=origin, selected=selected, bindings=bindings, release_id=release_id)
    except CommandFailure:
        raise
    except OperationContextUnavailableError as exc:
        raise CommandFailure("unavailable", "review identity registry is unavailable",
                             retryable=True, release_id=release_id) from exc
    except OperationContextError as exc:
        raise CommandFailure("conflict", "generated review caller conflicts with active scope",
                             release_id=release_id) from exc
    except BotNotFoundError as exc:
        raise CommandFailure("conflict", "generated review caller is not in the active fleet",
                             release_id=release_id) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid review root or fleet selector",
                             release_id=release_id) from exc
    except ActivationError as exc:
        message = str(exc)
        if "executing package differ" in message or "selected release differ" in message:
            raise CommandFailure("release_mismatch", "selected release differs from this CLI") from exc
        if "unavailable" in message:
            raise CommandFailure("unavailable", "active review scope is unavailable",
                                 retryable=True, release_id=release_id) from exc
        raise CommandFailure("conflict", "active review scope is incomplete",
                             hint="inspect claudlobby host update status", release_id=release_id) from exc
    except PlanError as exc:
        raise CommandFailure("conflict", "active review configuration is incomplete") from exc
    except (PendingMigrationError, DowngradeError) as exc:
        raise CommandFailure("unavailable", "Plane schema is not current for this CLI",
                             release_id=release_id) from exc
    except (OSError, sqlite3.Error) as exc:
        raise CommandFailure("unavailable", "Plane review evidence is unavailable",
                             retryable=True, release_id=release_id) from exc


def _payloads(scope, repo, *, pr, limit=1) -> list[dict]:
    from .. import review_queries
    try:
        return review_queries.fetch_payloads(repo, pr=pr, limit=limit)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        raise CommandFailure("unavailable", "GitHub review data is unavailable or incomplete",
                             retryable=True, release_id=scope.release_id) from exc


@contextmanager
def _plane(scope):
    """A single read-only snapshot gives all-host report rows and the Plane epoch one consistent meaning. An
    unavailable Plane is not an empty set of reviewers or a clean review state."""
    from ..plane.db import connect_ro, db_file
    from ..plane.registry_read import current_entities
    from ..plane.schema_state import require_current_schema

    with closing(connect_ro(db_file(scope.root))) as conn:
        conn.execute("BEGIN")
        require_current_schema(conn)
        fleets = [row for row in current_entities(conn, entity_type="fleet")
                  if row["entity_alias"] == scope.fleet.name]
        if (len(fleets) != 1 or fleets[0]["host_uid"] != scope.bindings["host_uid"]
                or fleets[0]["entity_uid"] != scope.bindings["fleet_uid"]):
            raise CommandFailure("conflict", "Plane host differs from active review scope",
                                 release_id=scope.release_id)
        yield conn


def _read(args) -> CommandOutput:
    from .. import review_queries, review_rules

    _repository(args)
    if type(args.limit) is not int or not 1 <= args.limit <= 1000:
        raise CommandFailure("invalid_argument", "--limit must be from 1 to 1000")
    with _scope(args) as scope:
        payloads = _payloads(scope, args.repo, pr=args.pr, limit=args.limit)
        with _plane(scope) as conn:
            data = review_queries.assess_payloads(conn, payloads, args.repo)
        scope.selected.check(scope.root, package=scope.package,
                             message="current review configuration changed during read")
        data.update({"caller_fleet": scope.fleet.name,
                     "host_uid": scope.bindings["host_uid"],
                     "merge_authorization": False, **scope.selected.provenance})
        lines = [f"Review attribution scans every fleet in this host's Plane; caller fleet: "
                 f"{scope.fleet.name}.",
                 "This read does not authorize a merge.",
                 review_rules.render(data["prs"], canonical=True)]
        lines += [f"  #{pr['number']} opened by: " + (pr["opened_by"] or "not on record here") for pr in data["prs"]]
        for pr in data["attribution_events"]:
            for event in pr["events"]:
                actor = event["actor"] or ", ".join(
                    candidate["actor"] for candidate in event["candidates"])
                # The method tells an exact URL join from a timed window, and a
                # window used because the verdict's URL could not be read says why (#1537).
                method = event["method"] + (f": {event['fallback_reason']}"
                                            if event["fallback_reason"] else "")
                lines.append(f"  #{pr['number']} {event['event_id'][0]} "
                             f"{event['ts']}: {event['verdict']} {actor or event['reason']}"
                             f" [{method}]")
        return CommandOutput(data, release_id=scope.release_id, lines=tuple(lines))


def _body(path) -> str:
    """The review's own words. The verdict line is the command's, so a file that brings one is refused."""
    from .. import review_rules
    try:
        body = Path(path).expanduser().read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise CommandFailure("invalid_argument", "--body-file must be a readable UTF-8 text file") from exc
    if not body.strip():
        raise CommandFailure("invalid_argument", "the review is empty: --body-file needs what you found, or what you checked")
    if len(body) > _MOST:
        raise CommandFailure("invalid_argument", f"the review is over {_MOST:,} characters: shorten it or link to the rest")
    if review_rules.parse_verdict(body) or review_rules.verdict_lines_outside_header(body):
        raise CommandFailure("invalid_argument", "--body-file has a verdict line of its own. The command writes that line from "
                             "--approve or --request-changes and --commit, so that the two can't differ: take yours out")
    return body


def _report(args, url) -> None:
    """File the reviewed report through the command a bot files it with by hand.

    On the bot's assignment it is progress, so the task stays open for the manager; ``--ends-task`` completes it."""
    from . import message_write, task_write
    from ..review_queries import verdict_on

    given = {"seed": args.seed, "root": args.root, "fleet": args.fleet, "json": args.json, "request_id": args.request_id,
             "summary": f"{verdict_on(args.approve, args.commit)}, the review of {args.repo}#{args.pr}",
             "pr": [f"https://github.com/{args.repo}/pull/{args.pr}"], "pr_role": "reviewed", "artifact": [url],
             "issue": [], "skill": None, "percent": None, "retry_uncertain": False}
    if args.assignment:
        task_write.dispatch(Namespace(**given, public_command="assignment.complete" if args.ends_task else
                                      "assignment.progress", assignment_id=args.assignment))
    else:
        message_write.dispatch(Namespace(**given, public_command="fleet.reports.submit", status="completed"))


def _post(args, scope, commit, text) -> dict:
    """Post the review, under the admission its report needs next: what would refuse the report refuses this first."""
    from .. import review_queries
    from ..runtime_admission import RuntimeIdentity, mutation_admission
    from .message_write import _bound_release

    with mutation_admission(scope.root, identity=RuntimeIdentity.current(),
                            expected_release=_bound_release(scope.package, generated=True)):
        return review_queries.post_review(args.repo, args.pr, commit, text)


def _deliver(args, scope, data, lines) -> None:
    """Post the review, file its report and set the status. What an earlier run did is found, not done again."""
    from .. import review_queries
    from ..git_projects import commit_title

    origin, repo, commit = scope.origin, args.repo, data["commit"]
    if origin is None or origin.bot_id is None or origin.fleet.name != scope.fleet.name:
        raise CommandFailure("conflict", "only a bot of this fleet delivers a review with this command. A person approves the "
                             "pull request on GitHub")
    caller = data["caller"] = f"bot:{scope.fleet.name}/{origin.bot_id}"
    text = review_queries.review_text(origin.bot_id, args.approve, commit, _body(args.body_file))
    [payload] = _payloads(scope, repo, pr=args.pr)
    with _plane(scope) as conn:
        opened = review_queries.opened_by(conn, [payload], repo).get(args.pr)
        review = review_queries.posted_review(conn, payload, caller, text)
    newest = payload["headRefOid"].lower()
    if opened == caller:
        raise CommandFailure("conflict", "you opened this pull request, so nothing was posted: another bot reviews it")
    if review is None and payload.get("state") != "OPEN":
        raise CommandFailure("conflict", "the pull request isn't open, so nothing was posted")
    if review is None and commit != newest:
        raise CommandFailure("conflict", "--commit isn't the pull request's newest commit, so nothing was posted. "
                             f"Review the newest: {newest}")
    try:
        if review is None:
            review = _post(args, scope, commit, text)
            data["posted_now"] = True
        else:
            review = {**review, "url": review_queries.fetch_review_urls(repo, args.pr)[review["id"]]}
    except review_queries.NotAccepted as exc:
        said = "GitHub refused the review" if exc.final else "GitHub did not confirm the review"
        raise CommandFailure("unavailable", f"{said}: {exc}. No report was filed and no status set",
                             hint=None if exc.final else _AGAIN, retryable=not exc.final) from exc
    except (review_queries.ReviewUrlsUnavailable, KeyError) as exc:
        why = "GitHub's list doesn't have it yet" if isinstance(exc, KeyError) else str(exc)
        raise CommandFailure("unavailable", f"the review is posted, but its address can't be read: {why}. No report was "
                             "filed and no status set", hint=_AGAIN, retryable=True) from exc
    url = data["review_url"] = review["url"]
    lines.append(f"{'Posted' if data['posted_now'] else 'Already posted'}: {url}")

    def report_on_record(conn):
        return review_queries.filed_report(conn, payload, caller, repo, url, assignment=args.assignment, ended=args.ends_task)
    failure = None
    with _plane(scope) as conn:
        filed = report_on_record(conn)
    if filed is None:
        data["reported_now"] = True
        try:
            _report(args, url)
        except CommandFailure as exc:
            failure = exc.error  # the report can stand all the same: only its notice to the manager failed
    [payload] = _payloads(scope, repo, pr=args.pr)
    if all(seen.get("id") != review["id"] for seen in payload["reviews"]):
        payload["reviews"].append(review)  # GitHub's own list can be a moment behind
    with _plane(scope) as conn:
        filed = report_on_record(conn)
        if filed is None:
            data["reported_now"] = False
            raise CommandFailure(failure.code if failure else "unavailable", "the review stands, but its report was not filed "
                                 f"and no status set: {failure.message if failure else 'it is not on record yet'}",
                                 hint=_NOT_FILED, retryable=True)
        assessed = review_queries.assess_payloads(conn, [payload], repo)["prs"][0]
    data["report_id"] = filed["msg_id"]
    lines.append(f"{'Reported' if data['reported_now'] else 'Already reported'}: {filed['msg_id']}")

    def name(alias):
        fleet, leaf = alias.removeprefix("bot:").split("/", 1)
        bot = scope.fleet.bots.get(leaf) if fleet == scope.fleet.name else None
        return commit_title(leaf, bot.name if bot else leaf)

    known = review_queries.author_known(assessed, payload, review)
    status = review_queries.team_status(assessed, caller, commit, known, name)
    if status is None:
        raise CommandFailure("unavailable", "no status was set: `claudlobby task reviews` doesn't count this approval yet",
                             hint=_AGAIN, retryable=True)
    try:
        review_queries.set_status(repo, commit, *status, url)
        data["status"] = {"context": review_queries.STATUS_CONTEXT, "state": status[0], "description": status[1]}
        lines.append(f'{review_queries.STATUS_CONTEXT} on {commit}: {status[0]}, "{status[1]}"')
    except review_queries.NotAccepted as exc:
        if exc.status not in (403, 404):
            raise CommandFailure("unavailable", f"the review and the report stand, but no status was set: {exc}",
                                 hint=None if exc.final else _AGAIN, retryable=not exc.final) from exc
        data["no_status"] = _MAY_NOT_SET.format(context=review_queries.STATUS_CONTEXT, repo=repo)
        lines.append(data["no_status"])
    if failure:
        raise CommandFailure(failure.code, f"the review, its report and its status stand, but: {failure.message}",
                             hint="The manager reads the report with claudlobby fleet reports list.")


def _review(args) -> CommandOutput:
    canonical_request_id(args.request_id)
    _repository(args)
    if not re.fullmatch(r"[0-9a-fA-F]{40}", args.commit):
        raise CommandFailure("invalid_argument", "--commit needs the full commit ID, 40 characters")
    if args.assignment is not None and not re.fullmatch(ID_PATTERNS["assignment"], args.assignment):
        raise CommandFailure("invalid_argument", "--assignment needs the full assignment ID: asg_ and 32 characters")
    if args.ends_task and not args.assignment:
        raise CommandFailure("invalid_argument", "--ends-task needs --assignment, the assignment whose task this review ends")
    data = {"repo": args.repo, "pr": args.pr, "commit": args.commit.lower(),
            "verdict": "approve" if args.approve else "request-changes", "caller": None, "review_url": None,
            "posted_now": False, "report_id": None, "reported_now": False, "status": None, "no_status": None}
    lines = []
    try:
        with _scope(args) as scope:
            data.update(scope.selected.provenance)
            _deliver(args, scope, data, lines)
            return CommandOutput(data, release_id=scope.release_id, lines=tuple(lines))
    except CommandFailure as exc:
        if data["review_url"] is None:
            raise
        raise CommandFailure(exc.error.code, exc.error.message, retryable=exc.error.retryable,
                             hint=exc.error.hint or (_AGAIN if exc.error.retryable else None), data=data,
                             release_id=exc.release_id, partial_lines=tuple(lines)) from exc


def dispatch(args) -> CommandOutput:
    return _review(args) if args.public_command == "task.review" else _read(args)
