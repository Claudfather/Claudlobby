"""Read-only host-wide Plane attribution for task reviews.

Review evidence is scoped to the selected host, not the caller's fleet: the
GitHub identity is shared across fleets. No missing role is inferred as reviewed.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import datetime, timezone
import json
import re
import subprocess
import sqlite3
import sys
import time
from urllib.parse import urlsplit

from . import review_rules
from .plain_words import visible
from .plane.time import first_ledger_row
from .report_payload import decode_report_body
from .task_state import TASK_EMITTER, Task, TaskEvent

# A review report normally follows the GitHub event; bound both clock directions.
DEFAULT_TOLERANCE_S = 120

# Clocks are not perfectly aligned and this host has an RTC-less stale-clock
# window at boot (see selfstart-snapshot.sh). A small backward allowance keeps a
# genuine pair from being missed because the report was stamped a second early.
DEFAULT_BACKWARD_S = 10

# Structured pr_url is an explicit repository claim. A full URL to a different
# repository must not be demoted to an unqualified pull/N prose hit.


# ----------------------------------------------------------------------
# Time
# ----------------------------------------------------------------------


def parse_ts(value: str) -> int | None:
    """Parse mixed-offset GitHub/Plane instants to epoch seconds."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        instant = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        return int(instant.timestamp())
    except (ValueError, OverflowError):
        return None


# ----------------------------------------------------------------------
# PR reference matching
# ----------------------------------------------------------------------


def pr_patterns(repo: str, number: int) -> tuple[re.Pattern, re.Pattern]:
    """(qualified, bare) matchers for a PR reference.

    `qualified` requires the owner/repo path, so a row about another repo's
    #1046 cannot match. `bare` accepts any `pull/<N>` — still never a bare
    number, still bounded against `pull/10461`.

    The trailing guard is a negative lookahead. `\\b` would ALSO be correct here,
    and an earlier version of this comment claimed otherwise — it is worth
    stating plainly because the claim was backwards and survived into a PR body
    and two docs before review caught it. Measured, not reasoned:

        pattern             pull/10461   pull/1046a
        pull/1046\\b          False        False
        pull/1046(?!\\d)      False        True

    `\\b` between the `6` and the `1` of `10461` is indeed not a boundary — and
    that is exactly why it REJECTS. A missing boundary makes `\\b` fail to match,
    which is the outcome we want; it does not silently match the wrong PR.

    The two forms differ on exactly one shape, a trailing non-digit word
    character (`pull/1046a`), where the lookahead is the MORE permissive of the
    two. That shape does not occur in a GitHub PR URL, so the choice is a wash;
    the lookahead stays because it states the actual intent — the thing that
    must not follow is another DIGIT.

    The qualified lookbehind excludes word characters ONLY, deliberately not `/`.
    Excluding `/` looks tighter and is wrong: the owner in a real URL is always
    preceded by one (`https://github.com/Claudfather/...`), so the stricter form
    never matched a single genuine `pr_url` — every real row scored as merely
    `pull/N`, which both understates the basis shown to a reader and erases the
    distinction between this repo and another repo's PR of the same number.
    `(?<!\\w)` still blocks the case that matters, a longer owner ending in the
    target name (`NotClaudfather/Claudlobby/pull/1046`).
    """
    n = re.escape(str(number))
    r = re.escape(repo)
    return (
        re.compile(rf"(?<!\w)(?ai:{r})/pull/{n}(?!\d)"),
        re.compile(rf"(?<!\d)pull/{n}(?!\d)"),
    )


def row_pr_match(row: dict, qualified: re.Pattern, bare: re.Pattern):
    """(field, qualified?) for the strongest PR reference in a row, else None.

    Structured PR metadata must name this repo. Bare pull/N matching is only a
    fallback for historical prose without any structured PR URL.
    """
    structured = row.get("pr_url")
    if isinstance(structured, str) and structured:
        return ("pr_url", True) if qualified.search(structured) else None
    prose = row.get("summary")
    if not isinstance(prose, str) or not prose:
        return None
    if qualified.search(prose):
        return "summary", True
    return ("summary", False) if bare.search(prose) else None


# ----------------------------------------------------------------------
# Verdict URLs (#1537)
# ----------------------------------------------------------------------

#: How an event was attributed, on every event. `url` is exact: a reviewed
#: report named the verdict's URL in --artifact. `window` is timed: no report
#: named it, so the -backward/+tolerance window decided. `window-after-failure`
#: is timed because the verdict's own URL could not be read (the REST review
#: listing failed), and the event's `fallback_reason` says why.
METHOD_URL, METHOD_WINDOW, METHOD_AFTER_FAILURE = "url", "window", "window-after-failure"

_VERDICT_PATH = re.compile(r"/([^/]+)/([^/]+)/(pull|issues)/([0-9]+)")
_VERDICT_FRAGMENT = re.compile(r"(issuecomment|pullrequestreview)-([0-9]+)")


def verdict_url_key(url, repo: str, number: int) -> tuple[str, str] | None:
    """``(kind, id)`` for a URL naming a comment or a review on this PR, else None.

    Comment and review ids are global on GitHub, so the id is what identifies
    the verdict. The repository and PR number must still be this PR's, so a URL
    can never carry a verdict between PRs. A comment is also reachable through
    its issue route (`/issues/N#issuecomment-…`); a review is not. Anything else
    names no verdict, and its report keeps the window fallback.
    """
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    path = _VERDICT_PATH.fullmatch(parts.path)
    fragment = _VERDICT_FRAGMENT.fullmatch(parts.fragment)
    if (parts.scheme != "https" or parts.netloc.lower() != "github.com"
            or path is None or fragment is None):
        return None
    owner, name, route, pr = path.groups()
    if f"{owner}/{name}".casefold() != repo.casefold() or int(pr) != number:
        return None
    kind, ident = fragment.groups()
    if kind == "pullrequestreview" and route != "pull":
        return None
    return kind, ident


def cited_reports(rows: list[dict], repo: str, number: int,
                  qualified: re.Pattern, bare: re.Pattern) -> list[tuple]:
    """This PR's reports as ``(row, hit, names)``: ``names`` maps each verdict
    URL the report's --artifact names on this PR to that URL."""
    cited = []
    for row in rows:
        hit = row_pr_match(row, qualified, bare)
        if hit is None:
            continue
        names = {}
        for url in row.get("artifacts") or ():
            key = verdict_url_key(url, repo, number)
            if key is not None:
                names.setdefault(key, url)
        cited.append((row, hit, names))
    return cited


def _candidate(row: dict, hit: tuple, event_ts: int | None, **extra) -> dict:
    row_ts = parse_ts(row.get("ts") or "")
    field, is_qualified = hit
    return {
        "actor": row.get("actor") or f"bot:{row.get('_fleet')}/{row.get('bot')}",
        "bot": row.get("bot") or "(unnamed)",
        "fleet": row.get("_fleet"),
        "report_ts": row.get("ts"),
        "delta_s": None if row_ts is None or event_ts is None else row_ts - event_ts,
        "field": field,
        "repo_qualified": is_qualified,
        "status": row.get("status") or "",
        "task_id": row.get("task_id") or "",
        "content": row.get("content"),
        **extra,
    }


def _decide(out: dict, candidates: list[dict], ambiguous: str) -> dict:
    """MATCH when every candidate is one bot, else AMBIGUOUS — never a guess."""
    distinct = {c["actor"] for c in candidates}
    if len(distinct) > 1:
        return {**out, "verdict": "AMBIGUOUS", "reason": f"{len(distinct)} {ambiguous}",
                "candidates": candidates}
    best = min(candidates, key=lambda c: abs(c["delta_s"]) if c["delta_s"] is not None
               else float("inf"))
    return {**out, "verdict": "MATCH", "reason": "", "candidates": candidates,
            "actor": best["actor"], "bot": best["bot"], "fleet": best["fleet"], "basis": best}


def attribute_event(
    event: dict,
    cited: list[tuple],
    tolerance: int,
    backward: int,
    link: dict | None = None,
    resolved: frozenset = frozenset(),
) -> dict:
    """Attribute one review/comment to a bot, or refuse to.

    The URL decides first (#1537): a reviewed report that names this verdict's
    URL in --artifact is its report, at any distance in time, so a careful
    write-up, a corrected verdict and a paired review all attribute exactly.
    The time window is only the fallback, and only over reports that name no
    verdict URL: a report that names one verdict is never another's by timing.
    When this verdict's URL could not be read, a report naming a review URL
    nothing resolved stays a candidate too, which is the window as it was.

    ``link`` is this event's ``{"key", "url", "failure"}`` and ``resolved``
    the keys of every verdict URL on this PR that was read.

    Verdict is one of MATCH / AMBIGUOUS / UNKNOWN. AMBIGUOUS lists every
    candidate rather than choosing among them; there is deliberately no
    nearest-wins tiebreak, because a tiebreak is a guess wearing arithmetic.
    """
    link = link or {}
    key, failure = link.get("key"), link.get("failure")
    event_ts = parse_ts(event.get("ts") or "")
    out = {**event, "url": link.get("url"), "fallback_reason": failure}

    if key is not None:
        named = [_candidate(row, hit, event_ts, url=names[key])
                 for row, hit, names in cited if key in names]
        if named:
            for candidate in named:
                candidate["field"] = "artifact"
            return _decide({**out, "method": METHOD_URL}, named,
                           "distinct bots name this verdict's URL")

    out["method"] = METHOD_AFTER_FAILURE if failure else METHOD_WINDOW
    if event_ts is None:
        return {**out, "verdict": "UNKNOWN", "reason": "event timestamp unparseable",
                "candidates": []}

    candidates = []
    for row, hit, names in cited:
        if names and not (failure and any(
                kind == "pullrequestreview" and (kind, ident) not in resolved
                for kind, ident in names)):
            continue
        row_ts = parse_ts(row.get("ts") or "")
        if row_ts is None:
            continue
        if -backward <= row_ts - event_ts <= tolerance:
            candidates.append(_candidate(row, hit, event_ts))

    if not candidates:
        window = f"cites pull/{event.get('_number')} within -{backward}s/+{tolerance}s"
        reason = (f"{failure}; in the fallback window no report {window}" if failure
                  else f"no report names this verdict's URL, and no report without one {window}"
                  if key is not None else f"no report without a verdict URL {window}")
        return {**out, "verdict": "UNKNOWN", "reason": reason, "candidates": []}
    return _decide(out, candidates, "distinct bots match the same window")


def attribute(
    events: list[dict],
    rows: list[dict],
    repo: str,
    number: int,
    tolerance: int = DEFAULT_TOLERANCE_S,
    backward: int = DEFAULT_BACKWARD_S,
    links: dict | None = None,
) -> list[dict]:
    """Attribute every event. Pure — no I/O, which is what makes it testable.

    ``links`` maps an event's ``_event_id`` to its verdict URL's key, or to why
    that URL could not be read (``verdict_links``). Without it every event is
    attributed by the window, as before #1537.
    """
    qualified, bare = pr_patterns(repo, number)
    cited = cited_reports(rows, repo, number, qualified, bare)
    links = links or {}
    resolved = frozenset(link["key"] for link in links.values() if link.get("key"))
    out = []
    for event in events:
        event = {**event, "_number": number}
        out.append(attribute_event(event, cited, tolerance, backward,
                                   links.get(event.get("_event_id")), resolved))
    return out


class ReviewUrlsUnavailable(RuntimeError):
    """The REST review listing could not be read. Its message is the reason
    every affected verdict carries; it names gh's exit code and HTTP status,
    never gh's message text."""


#: Seconds one REST review listing may take, every page included.
REVIEW_LISTING_TIMEOUT_S = 60


def fetch_review_urls(repo: str, number: int) -> dict[str, str]:
    """Every review's node id mapped to its ``html_url``, from the REST listing.

    ``gh pr view`` gives a review an opaque node id and no URL. The REST
    listing carries both (`node_id` equals that id), so it is the one read that
    can join a `#pullrequestreview-…` URL to its review. It is REST, while
    ``gh pr view`` is GraphQL, and the two throttle separately, so this read
    can fail on its own. It is paged 100 at a time with --paginate, so a PR with
    more reviews than one page loses none. The exit status is read directly,
    never through a pipe, and the whole body is read, because gh writes an
    error body to stdout too (#1066). Any doubt raises ReviewUrlsUnavailable;
    it never returns part of a listing.
    """
    command = ["gh", "api", "--paginate", f"repos/{repo}/pulls/{number}/reviews?per_page=100"]
    try:
        proc = subprocess.run(command, capture_output=True, text=True,
                              timeout=REVIEW_LISTING_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise ReviewUrlsUnavailable("the REST review listing timed out after "
                                    f"{REVIEW_LISTING_TIMEOUT_S} s") from exc
    except OSError as exc:
        raise ReviewUrlsUnavailable(
            f"the REST review listing could not run ({type(exc).__name__})") from exc
    if proc.returncode:
        status = re.search(r"\(HTTP ([0-9]{3})\)", proc.stderr or "")
        raise ReviewUrlsUnavailable(
            f"the REST review listing failed (gh exit {proc.returncode}"
            + (f", HTTP {status.group(1)}" if status else "") + ")")
    urls = {}
    for review in _listing_pages(proc.stdout):
        if (not isinstance(review, dict) or not isinstance(review.get("node_id"), str)
                or not review["node_id"] or type(review.get("id")) is not int
                or verdict_url_key(review.get("html_url"), repo, number)
                != ("pullrequestreview", str(review["id"]))):
            raise ReviewUrlsUnavailable("the REST review listing has an unexpected shape")
        urls[review["node_id"]] = review["html_url"]
    return urls


def _listing_pages(text: str) -> list:
    """Every item on every page gh printed. gh 2.92 merges REST array pages into
    one array; older gh prints one array per page, back to back."""
    decoder, items, at, pages = json.JSONDecoder(), [], 0, 0
    try:
        while True:
            while at < len(text) and text[at].isspace():
                at += 1
            if at == len(text):
                break
            page, at = decoder.raw_decode(text, at)
            if not isinstance(page, list):
                raise ValueError("a page is not a JSON array")
            items.extend(page)
            pages += 1
    except (ValueError, TypeError) as exc:
        raise ReviewUrlsUnavailable(
            "the REST review listing returned an unreadable body") from exc
    if not pages:
        raise ReviewUrlsUnavailable("the REST review listing returned an empty body")
    return items


def verdict_links(payload: dict, rows: list[dict], repo: str) -> tuple[dict, dict]:
    """Each event's verdict URL key, plus the state of the REST review listing.

    A comment's URL comes with ``gh pr view``. A review's does not, so the REST
    listing is read, and only when a reviewed report on this PR names a review
    URL: with none named, no review could join by URL anyway. Returns
    ``(links, listing)``. ``links`` maps each ``_event_id`` to ``{"key", "url",
    "failure"}``, and ``listing`` is ``{"state", "reviews", "error"}`` with state
    `not-needed`, `read` or `unavailable`.
    """
    number = payload["number"]
    qualified, bare = pr_patterns(repo, number)
    links = {}
    for index, comment in enumerate(payload.get("comments") or []):
        url = comment.get("url")
        key = verdict_url_key(url, repo, number)
        links[("comments", index)] = {"key": key, "url": url if key else None, "failure": None}
    named_review = any(kind == "pullrequestreview"
                       for _row, _hit, names in cited_reports(rows, repo, number, qualified, bare)
                       for kind, _ident in names)
    urls, failure = {}, None
    if not named_review:
        listing = {"state": "not-needed", "reviews": None, "error": None}
    else:
        try:
            urls = fetch_review_urls(repo, number)
        except ReviewUrlsUnavailable as exc:
            failure = str(exc)
            listing = {"state": "unavailable", "reviews": None, "error": failure}
        else:
            listing = {"state": "read", "reviews": len(urls), "error": None}
    for index, review in enumerate(payload.get("reviews") or []):
        url = urls.get(review.get("id")) if named_review and not failure else None
        missing = (failure or ("this review is not in the REST review listing"
                               if named_review and url is None else None))
        links[("reviews", index)] = {"key": verdict_url_key(url, repo, number) if url else None,
                                     "url": url, "failure": missing}
    return links, listing


# The report producer places non-content PR metadata on exactly one companion
# event: a linked task event or an unlinked report_status marker. Those rows
# select the reviewed reports; a role absent from older rows is unknown, never
# reviewed. A report's --artifact URLs are content, so they live only in its own
# communication body, joined here by the companion's ref and sender (#1537).
# Only rows from `:since` on are read (first_answering_row). INDEXED BY keeps the
# reports on a task there: with the statistics that a newer SQLite collects, the
# planner may start from the names, and walk through every task event of each
# bot. No index holds an event's name or ref, so a marker is found through its
# message: every report door writes the two in one batch, the message first, and
# the marker is among the next hundred rows.
_REPORT_BODY = (
    " LEFT JOIN communications c ON c.msg_id = substr(e.source_ref, instr(e.source_ref, ':') + 1)"
    " AND c.source_ref = e.source_ref AND c.sender_uid = i.uid AND c.message_class = 'report'"
)
REVIEW_ROWS_SQL = (
    "SELECT e.occurred_at, i.alias, e.event, e.detail, e.work_item_id, e.assignment_id,"
    " c.msg_id, c.body, c.privacy, c.truncated"
    " FROM events e INDEXED BY idx_events_kind_seq JOIN identity_registry i ON i.uid = e.actor_uid" + _REPORT_BODY +
    " WHERE e.kind = 'task' AND e.ingest_seq >= :since AND e.detail_truncated = 0"
    " AND (e.source_ref LIKE 'report:%' OR e.source_ref LIKE 'report-back:%')"
    " AND json_extract(e.detail, '$.pr_role') = 'reviewed'"
    " AND json_extract(e.detail, '$.pr_url') IS NOT NULL"
    " UNION ALL"
    " SELECT e.occurred_at, i.alias, json_extract(e.detail, '$.status'),"
    " e.detail, NULL, NULL, c.msg_id, c.body, c.privacy, c.truncated"
    " FROM communications c CROSS JOIN events e ON e.kind = 'system' AND e.subject_uid = c.sender_uid"
    " AND e.ingest_seq > c.ingest_seq AND e.ingest_seq <= c.ingest_seq + 100"
    " AND e.source_ref = c.source_ref AND e.event = 'report_status'"
    " JOIN identity_registry i ON i.uid = e.subject_uid"
    " WHERE c.message_class = 'report' AND c.ingest_seq >= :since"
    " AND e.detail_truncated = 0"
    " AND (e.source_ref LIKE 'report:%' OR e.source_ref LIKE 'report-back:%')"
    " AND json_extract(e.detail, '$.pr_role') = 'reviewed'"
    " AND json_extract(e.detail, '$.pr_url') IS NOT NULL"
)


def report_artifacts(msg_id, body, privacy, truncated, pr_url) -> tuple[tuple[str, ...], str]:
    """A reviewed report's --artifact URLs, and the state of the body they came from.

    The shipped decoder reads the body. Metadata capture withholds it with the
    artifacts in it (`withheld`), and a missing, legacy, truncated or
    unreadable body proves no URL either. So does a body whose PR is not the
    companion's (`inconsistent`). In each of those cases the report names no
    verdict and stays a window candidate.
    """
    if msg_id is None:
        return (), "missing"
    decoded = decode_report_body(body, privacy=privacy, truncated=bool(truncated))
    payload = decoded.payload
    if payload is None:
        return (), decoded.state
    if payload.pr_url != pr_url or payload.pr_role != "reviewed":
        return (), "inconsistent"
    return payload.artifacts, decoded.state


#: What a clock may have run behind when it stamped a row: a day.
_CLOCK_SPARE_S = 86400


def first_answering_row(conn: sqlite3.Connection, payloads: list[dict]) -> int:
    """The first ingest_seq that can hold a report on these payloads' reviews and comments.

    A report names, or follows, something that stands on GitHub already, so none
    was written before the oldest of them. When one of them has no readable time,
    the whole record is read.
    """
    first = min((parse_ts(event["ts"]) or 0 for payload in payloads
                 for event in review_rules.events_from_payload(payload)), default=float("inf"))
    return first_ledger_row(conn, lambda written: (parse_ts(written) or 0) >= first - _CLOCK_SPARE_S)


def load_review_rows(conn: sqlite3.Connection, since: int) -> list[dict]:
    """Return host-wide, explicitly reviewed report metadata from one snapshot, from row *since* on."""
    rows = []
    for (ts, actor, status, detail, work_id, assignment_id,
         msg_id, body, privacy, truncated) in conn.execute(REVIEW_ROWS_SQL, {"since": since}):
        if not isinstance(actor, str) or not actor.startswith("bot:") or "/" not in actor:
            continue
        fleet, bot = actor[4:].split("/", 1)
        if not fleet or not bot:
            continue
        try:
            data = json.loads(detail)
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        artifacts, content = report_artifacts(msg_id, body, privacy, truncated,
                                              data.get("pr_url"))
        rows.append({"ts": ts, "actor": actor, "_fleet": fleet, "bot": bot,
                     "status": status, "pr_url": data.get("pr_url") or "",
                     "summary": data.get("summary") or "",
                     "task_id": work_id or "", "assignment_id": assignment_id, "msg_id": msg_id,
                     "artifacts": artifacts, "content": content})
    return rows


def _reviewer_reports(task: Task, reviewer_uid: str) -> list[tuple[TaskEvent, str]]:
    """The reviewer's own reports on work it was given in this task, oldest first, as (event, words).

    ``task review --ends-task`` ends the reviewer's assignment with its verdict. A report that ends it in other
    words, such as "done", says nothing about the commit and leaves the verdict before it standing.
    """
    owned = {a.assignment_id for a in task.assignments if a.assignee_uid == reviewer_uid}
    events = {event.event_id: event for event in task.history}
    for assignment in task.assignments:
        events.update({event.event_id: event for event in assignment.history})
    reports = []
    for event in sorted(events.values(), key=lambda event: event.ingest_seq):
        if event.event not in ("progress", "completed") or event.assignment_id not in owned:
            continue
        # Only the task owner's own report counts, and it always names its sender. An event with no actor
        # comes from generic ingest, which a bot may call with any fields, so it is never a review.
        if event.emitter != TASK_EMITTER or event.actor_uid != reviewer_uid:
            continue
        try:
            summary = json.loads(event.detail or "")["summary"]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(summary, str) and (event.event == "progress" or _JUDGED.match(summary)):
            reports.append((event, summary))
    return reports


#: How a reviewer's report opens when it judges a commit, which it names in full.
_JUDGED = re.compile(r"\s*(APPROVE|CHANGES) ([0-9a-f]{40,64})(?![0-9a-f])")


def verdict_on(approve: bool, commit: str) -> str:
    """The opening of a report that judges ``commit``, for ``_JUDGED`` to read."""
    return f"{'APPROVE' if approve else 'CHANGES'} {commit.lower()}"


def _naming(reports: list[tuple[TaskEvent, str]], commit: str) -> tuple[TaskEvent, str, str] | None:
    named = [report for report in reports if commit in report[1]]
    if not named:
        return None
    event, summary = named[-1]
    judged = _JUDGED.match(summary)
    return event, summary, judged[1].lower() if judged and judged[2] == commit else "unclear"


def checkers(roles: Mapping[str, str | None]) -> frozenset[str]:
    """The bots of a team that check its work, by id: those with the role ``reviewer``, whatever they are called.

    ``roles`` has each bot's role in the team's committed settings. A bot called ``reviewer`` counts too when it
    was given no role of its own, which reads as None in the file and as ``worker`` once that is loaded.
    """
    return frozenset(bot for bot, role in roles.items()
                     if role == "reviewer" or (bot == "reviewer" and role in (None, "worker")))


def review_of(task: Task, uids: Mapping[str, str], commit: str) -> tuple[str, TaskEvent, str, str] | None:
    """What the team's checkers (``uids``, by id) say about ``commit``, as (bot, event, words, verdict), else None.

    A report counts only when its text holds the full commit id. The verdict is the first line's
    ``APPROVE <commit>`` or ``CHANGES <commit>``, else ``unclear``. Each checker's newest report on the commit
    stands. Of several the newest is told, but one that asks for changes always goes before the others.
    """
    found = [(bot, *report) for bot, uid in uids.items() if (report := _naming(_reviewer_reports(task, uid), commit))]
    return max([it for it in found if it[3] == "changes"] or found, key=lambda it: it[1].ingest_seq, default=None)


def newest_review(task: Task, uids: Mapping[str, str]) -> dict | None:
    """The review recorded on a task, by the rule an approval card uses (``review_of``), or None when there is none.

    The commit is the one a checker judged last. Nothing records which commit a task ended with, so the
    answer names it and never says that the finished work is what was reviewed.
    """
    judged = [(event.ingest_seq, found[2]) for uid in uids.values()
              for event, summary in _reviewer_reports(task, uid) if (found := _JUDGED.match(summary))]
    if not judged:
        return None
    commit = max(judged)[1]
    bot, event, _, verdict = review_of(task, uids, commit)
    return {"by": bot, "verdict": verdict, "at": event.occurred_at, "commit": commit}


#: Every way a bot can report on work it was given.
_REPORTS = ("progress", "blocked_waiting", "returned_blocked", "failed", "completed")


def checked_by(task: Task, uids: Mapping[str, str], commit: str, *, lead: str,
               team: Collection[str]) -> tuple[tuple[str, ...], str | None]:
    """The checkers (``uids``, by id) that found ``commit`` good, for a merge without the owner, or why it can't be one.

    Stricter than ``review_of``, and for that merge alone. Every checker but the ``lead`` (a uid) that was given this
    task counts, at least one of them, and for each the newest report of any kind on the last assignment it had here
    has to open with ``APPROVE`` and this full commit. A bot that isn't asked any more, whatever its role is or was,
    still stands in the way while its newest verdict asks for changes. The reason is ``not_checked``, ``not_approved``, or
    ``checker_left`` when only bots that aren't on the ``team`` (uids) any more stand in the way: none of them can look again.
    """
    events = {event.event_id: event for holder in (task, *task.assignments) for event in holder.history}
    given: dict[str, list[str]] = {}
    for assignment in sorted(task.assignments, key=lambda it: it.ingest_seq):
        if assignment.assignee_uid != lead:
            given.setdefault(assignment.assignee_uid, []).append(assignment.assignment_id)

    def reports(uid: str, assignments: list[str]) -> list[re.Match | None]:
        """What each of its own reports opens with, oldest first: a verdict, or None."""
        found = []
        for event in sorted(events.values(), key=lambda it: it.ingest_seq):
            if (event.event not in _REPORTS or event.assignment_id not in assignments
                    or event.emitter != TASK_EMITTER or event.actor_uid != uid):
                continue
            try:
                detail = json.loads(event.detail or "")
                words = detail["summary"] if "summary" in detail else detail["reason"]
            except (ValueError, KeyError, TypeError):
                words = None
            found.append(_JUDGED.match(words) if isinstance(words, str) else None)
        return found

    against = set()
    for uid, assignments in given.items():
        verdicts = [verdict for verdict in reports(uid, assignments) if verdict is not None]
        if verdicts and verdicts[-1][1] == "CHANGES":
            against.add(uid)
    left = bool(against) and against.isdisjoint(team)
    counted = {bot: uid for bot, uid in uids.items() if uid in given}
    if not counted:
        return (), "checker_left" if left else "not_checked"
    for uid in counted.values():
        newest = (reports(uid, given[uid][-1:]) or [None])[-1]
        if newest is None or newest.groups() != ("APPROVE", commit):
            return (), "not_approved"
    if against:
        return (), "checker_left" if left else "not_approved"
    return tuple(sorted(counted)), None


def plane_epoch(conn: sqlite3.Connection) -> str | None:
    """When the Plane took in its first row, whatever that was.

    From the ledger, which keeps the line of every row: the event itself may be
    one of those that go after 30 days (`plane/retention.py`).
    """
    row = conn.execute("SELECT ingested_at FROM ingest_ledger ORDER BY ingest_seq LIMIT 1").fetchone()
    return row[0] if row else None


def _gh(args: list[str], *, timeout: float = 60, partial: bool = False) -> dict | list:
    """What gh prints, read as JSON. *partial* also takes what it prints when it fails: a GraphQL answer that lacks
    something ends with 1 and still holds the rest."""
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)
    if proc.returncode and not (partial and proc.stdout):
        raise RuntimeError(f"gh failed (rc={proc.returncode}): {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def task_report_links(conn: sqlite3.Connection, task_id: str, fleet_uid: str) -> tuple[list[str], int]:
    """The pull request links of the task's reports, legacy report-back companions included, and how many of its
    reports can't be read, so that a link may be missing."""
    readable = "detail_truncated=0 AND json_valid(detail)"
    rows = conn.execute(
        f"SELECT CASE WHEN {readable} THEN json_extract(detail, '$.pr_url') END,"
        f" detail IS NOT NULL AND NOT ({readable}) FROM events INDEXED BY idx_events_item"
        " WHERE kind='task' AND work_item_id=? AND fleet_uid=?"
        " AND (source_ref LIKE 'report:%' OR source_ref LIKE 'report-back:%')"
        " ORDER BY ingest_seq", (task_id, fleet_uid)).fetchall()
    return [url for url, _ in rows if isinstance(url, str) and url], sum(damaged for _, damaged in rows)


def task_report_pr_urls(conn: sqlite3.Connection, task_id: str, fleet_uid: str) -> list[str]:
    """The task's explicit report links."""
    return task_report_links(conn, task_id, fleet_uid)[0]


# Accept the PR and its tabs. A path like pull/1/../2 names a different PR.
_PR_LINK = re.compile(
    r"(https://github\.com/[\w-]+/(?!\.{1,2}/)[\w.-]+/pull/[1-9][0-9]*)"
    r"(?:/(?:files|changes|commits|checks)(?:/[0-9a-f]{40})?)?/?(?:[?#].*)?",
    re.ASCII | re.IGNORECASE)
PR_OUTCOME_BUDGET_S = 10
_PRS_A_QUESTION = 250


def pr_key(url: str) -> str:
    """One spelling for each PR. A link that names no GitHub PR stays as it is."""
    match = _PR_LINK.fullmatch(url)
    return match[1].lower() if match else url


def _pr_outcome(found: object) -> str:
    """The state of a PR as GitHub gives it: "unknown" for one that it can't find or that contradicts itself."""
    if not isinstance(found, dict) or "mergedAt" not in found:
        return "unknown"
    state, merged_at = found.get("state"), found["mergedAt"]
    if state == "MERGED" and parse_ts(merged_at) is not None:
        return "merged"
    if merged_at is None:
        if state == "CLOSED":
            return "closed_unmerged"
        if state == "OPEN":
            return "open"
    return "unknown"


def _ask_about_prs(links: list[str], timeout: float) -> list[str]:
    """The state of each PR of *links*, `pr_key` spellings with one owner, from one question to GitHub."""
    parts = []
    for i, link in enumerate(links):
        owner, name, _, number = link.split("/")[3:]
        parts.append(f'p{i}:repository(owner:"{owner}",name:"{name}")'
                     f"{{pullRequest(number:{number}){{state mergedAt}}}}")
    try:
        answer = _gh(["api", "graphql", "--hostname", "github.com", "-f", "query=query{" + " ".join(parts) + "}"],
                     timeout=timeout, partial=True)
    except (OSError, subprocess.TimeoutExpired, ValueError, RuntimeError):
        answer = None

    def held(value: object, name: str) -> object:
        return value.get(name) if isinstance(value, dict) else None

    return [_pr_outcome(held(held(held(answer, "data"), f"p{i}"), "pullRequest")) for i in range(len(links))]


def fetch_pr_outcomes(urls: list[str]) -> list[dict]:
    """The state of each distinct PR, asked of GitHub within one time budget for all of them.

    There is a question for each owner, since a bot can have another login for each and its `gh` refuses a call
    that names several.
    """
    deadline = time.monotonic() + PR_OUTCOME_BUDGET_S
    outcomes, owners = {}, {}
    for url in urls:
        key = pr_key(url)
        if key not in outcomes:
            outcomes[key] = {"url": url, "state": "unknown"}
            if _PR_LINK.fullmatch(key):
                owners.setdefault(key.split("/")[3], []).append(key)
    for keys in owners.values():
        for start in range(0, len(keys), _PRS_A_QUESTION):
            asked, remaining = keys[start:start + _PRS_A_QUESTION], deadline - time.monotonic()
            if remaining > 0:
                for key, state in zip(asked, _ask_about_prs(asked, remaining)):
                    outcomes[key]["state"] = state
    return list(outcomes.values())


def pr_outcomes_by_task(links: list[list[str]]) -> list[list[dict]]:
    """For the links of each task its pull requests and their states, every one once. GitHub is asked about them all
    together."""
    outcomes = {pr_key(pull["url"]): pull for pull in fetch_pr_outcomes([url for urls in links for url in urls])}
    return [[outcomes[key] for key in dict.fromkeys(map(pr_key, urls))] for urls in links]


def pr_state_words(pull: dict) -> str:
    return "closed without merging" if pull["state"] == "closed_unmerged" else pull["state"]


def pr_words(pulls: list[dict]) -> str:
    """The pull requests of a task on one line, each address as it was recorded and with its state."""
    return ", ".join(f"{visible(pull['url'])} {pr_state_words(pull)}" for pull in pulls)


#: What is read of each pull request: what its verdicts need, and who opened it, when, and
#: whether it is still open.
PR_READ_FIELDS = review_rules.PR_FIELDS + ",createdAt,state,author"


def fetch_payloads(repo: str, *, pr: int | None, limit: int) -> list[dict]:
    """Fetch each PR payload once; attribution uses those same event objects."""
    if pr is None:
        numbers = _gh(["pr", "list", "--repo", repo, "--state", "open",
                       "--limit", str(limit), "--json", "number"])
        if not isinstance(numbers, list) or any(
                not isinstance(row, dict) or type(row.get("number")) is not int
                or row["number"] <= 0 for row in numbers):
            raise ValueError("GitHub PR listing has an invalid shape")
        prs = [row["number"] for row in numbers]
    else:
        prs = [pr]
    payloads = []
    for number in prs:
        payload = _gh(["pr", "view", str(number), "--repo", repo,
                       "--json", PR_READ_FIELDS])
        if not isinstance(payload, dict) or review_rules.missing_payload_fields(payload):
            raise ValueError("GitHub PR payload is incomplete")
        if (type(payload["number"]) is not int or payload["number"] != number
                or not isinstance(payload["headRefOid"], str)
                or not re.fullmatch(r"[0-9a-fA-F]{40}", payload["headRefOid"])):
            raise ValueError("GitHub PR payload identity or head is unavailable")
        if any(not isinstance(payload[field], list)
               or any(not isinstance(event, dict) for event in payload[field])
               for field in ("reviews", "comments")):
            raise ValueError("GitHub review events have an invalid shape")
        payloads.append(payload)
    return payloads


# A bot's `gh pr create` leaves two rows (github_signature.py): what it was about to send, and the link
# GitHub answered with. The first has the same digits as the ID the second names.
OPENED_SQL = (
    "SELECT lower(json_extract(sent.detail, '$.data.link')), made.subject_alias"
    " FROM events sent INDEXED BY idx_events_kind_seq"
    " JOIN events made ON made.event_id = 'ev_' || substr(json_extract(sent.detail, '$.data.id'), 4)"
    " WHERE sent.kind = 'system' AND sent.ingest_seq >= ? AND sent.event = 'github_post_sent'"
    " AND sent.detail_truncated = 0 AND made.event = 'github_post' AND made.detail_truncated = 0"
    " AND json_extract(made.detail, '$.data.kind') = 'pr create'"
)


def opened_by(conn: sqlite3.Connection, payloads: list[dict], repo: str) -> dict[int, str]:
    """The bots of this computer that opened these pull requests, by number (``bot:FLEET/NAME``), from the
    record of their `gh pr create`. A number is missing when no record names it: a person opened it, or
    another computer or tool did."""
    created = min((parse_ts(payload.get("createdAt")) or 0 for payload in payloads), default=0)
    since = first_ledger_row(conn, lambda written: (parse_ts(written) or 0) >= created - _CLOCK_SPARE_S)
    numbers = {f"https://github.com/{repo}/pull/{payload['number']}".lower(): payload["number"] for payload in payloads}
    return {numbers[link]: bot for link, bot in conn.execute(OPENED_SQL, (since,)) if link in numbers}


def assess_payloads(conn: sqlite3.Connection, payloads: list[dict], repo: str) -> dict:
    """Join one GitHub read to one host-wide Plane snapshot and assess verdicts."""
    rows = load_review_rows(conn, first_answering_row(conn, payloads))
    epoch = plane_epoch(conn)
    openers = opened_by(conn, payloads, repo)
    results = []
    attribution = []
    incomplete_attribution = False
    for payload in payloads:
        events = review_rules.events_from_payload(payload)
        links, listing = verdict_links(payload, rows, repo)
        matches = attribute(events, rows, repo, payload["number"], links=links)
        observed = {event["_event_id"]: event["actor"] for event in matches
                    if event["verdict"] == "MATCH"}
        verdict_ids = {event["_event_id"] for event in events
                       if review_rules.parse_verdict(event["body"]) is not None}
        state = {"state": review_rules.ATTR_ATTEMPTED, "epoch": epoch,
                 "error": None if epoch else "the Plane holds no events",
                 "ambiguous": sum(event["_event_id"] in verdict_ids
                                  and event["verdict"] == "AMBIGUOUS" for event in matches)}
        assessed = review_rules.assess_pr(payload, observed, canonical=True,
                                          attribution=state, require_observed=True)
        unresolved = [event for event in matches
                      if event["_event_id"] in verdict_ids and event["verdict"] != "MATCH"]
        incomplete_attribution |= bool(unresolved)
        methods = {}
        for event in matches:
            if event["_event_id"] in verdict_ids:
                methods[event["method"]] = methods.get(event["method"], 0) + 1
        assessed["opened_by"] = openers.get(payload["number"])
        assessed["observed_attribution"] = {
            "complete": not unresolved,
            "unresolved_events": [list(event["_event_id"]) for event in unresolved],
            # How the verdicts were attributed: an exact `url` join, or a timed
            # `window` (`window-after-failure` when the URL could not be read).
            "methods": methods,
        }
        results.append(assessed)
        attribution.append({"number": payload["number"], "review_urls": listing, "events": [
            {"event_id": list(event["_event_id"]), "ts": event["ts"],
             "verdict": event["verdict"], "actor": event.get("actor"),
             "method": event["method"], "url": event["url"],
             "fallback_reason": event["fallback_reason"],
             "reason": event["reason"], "candidates": event["candidates"]}
            for event in matches]})
    outcome = review_rules.exit_code_for(results)
    return {"repo": repo, "host_scope": "all fleets in the selected root",
            "source": "plane", "rows": len(rows),
            "fleets": sorted({row["_fleet"] for row in rows}),
            "prs": results, "attribution_events": attribution,
            "summary": review_rules.summary_line(results),
            "review_state": "actionable" if outcome == 1 else
                            "incomplete" if outcome == 3 or incomplete_attribution else "assessed"}


# ----------------------------------------------------------------------
# `task review`: one bot's verdict, posted, and the status that follows (#2188)
# ----------------------------------------------------------------------

#: The commit status `task review` sets. Any login with the right may set it, the reviewed bot's
#: included, so only a person's own approval on GitHub is independent.
STATUS_CONTEXT = "Team review"


class NotAccepted(RuntimeError):
    """GitHub, or the `gh` on PATH, did not take what was sent. ``status`` is the HTTP status gh named, and
    ``final`` says that GitHub refused it, so the same again gets the same answer. An expired login (401) is not
    that: the next run gets a fresh one."""

    def __init__(self, why: str, status: int | None = None):
        super().__init__(why)
        self.status = status
        self.final = status is not None and 400 <= status < 500 and status not in (401, 408, 429)


def _post(endpoint: str, document: dict) -> dict:
    """POST one JSON document with the `gh` on PATH: a bot's is the wrapper that signs and records a post.
    What it says on standard error goes on to this command's. It has no time limit: a post that is given up on can
    still arrive."""
    try:
        proc = subprocess.run(["gh", "api", "--method", "POST", endpoint, "--input", "-"],
                              input=json.dumps(document), capture_output=True, text=True)
    except OSError as exc:
        raise NotAccepted(f"gh could not run ({type(exc).__name__})") from exc
    if proc.stderr:
        print(proc.stderr.rstrip(), file=sys.stderr)
    if proc.returncode:
        named = re.search(r"\(HTTP ([0-9]{3})\)", proc.stderr)
        limited = "rate limit" in proc.stderr.lower()
        raise NotAccepted(f"gh exit {proc.returncode}" + (f", HTTP {named[1]}" if named else ""),
                          int(named[1]) if named and not limited else None)
    try:
        answer = json.loads(proc.stdout)
    except ValueError:
        answer = None
    return answer if isinstance(answer, dict) else {}


def review_text(bot: str, approve: bool, commit: str, body: str) -> str:
    """A verdict as `task review` posts it. ``review_rules`` reads the first line."""
    return (f"**[{bot}] [VERDICT] {'approve' if approve else 'request changes'}** — reviewed at {commit}\n\n"
            f"A bot wrote this review. It is not a person's approval.\n\n{body.strip()}")


def post_review(repo: str, number: int, commit: str, text: str) -> dict:
    """Post a review as a comment, never as an approval: under a login of its own a bot's formal approval
    could count as the one a repository asks a person for. Returns it as `gh pr view` gives a review, with its URL."""
    answer = _post(f"repos/{repo}/pulls/{number}/reviews", {"event": "COMMENT", "commit_id": commit, "body": text})
    url = answer.get("html_url")
    if (verdict_url_key(url, repo, number) or ("",))[0] != "pullrequestreview":
        raise NotAccepted("the answer names no review on this pull request")
    user = answer.get("user")
    return {"id": answer.get("node_id"), "url": url, "body": text, "submittedAt": answer.get("submitted_at"),
            "author": user if isinstance(user, dict) else None}


def set_status(repo: str, commit: str, state: str, description: str, url: str) -> None:
    _post(f"repos/{repo}/statuses/{commit}",
          {"state": state, "context": STATUS_CONTEXT, "description": description, "target_url": url})


def posted_review(conn: sqlite3.Connection, payload: dict, caller: str, text: str) -> dict | None:
    """The caller's newest verdict on the pull request, when it says what ``text`` says, else None.

    The signer may have changed handles, closed a code block and added its signature, so both are read as it
    leaves them. An older verdict that says the same no longer stands, so it is posted anew."""
    from .github_signature import Mentions, signatures, with_signature
    mentions = Mentions()

    def words(body):
        return with_signature(mentions(body), "").split()

    def anothers(body):  # two teams may each have a bot of this name: the signature's record tells them apart
        signers = [row[0] for mark in signatures(body) for row in conn.execute(
            "SELECT subject_alias FROM events WHERE event_id = ? AND event = 'github_post'", ("ev_" + mark[1][3:],))]
        return bool(signers) and caller not in signers

    opens = f"**[{caller.rsplit('/', 1)[1]}] [VERDICT] ".lower()
    mine = [review for review in payload["reviews"]
            if (review.get("body") or "").lower().startswith(opens) and not anothers(review["body"])]
    newest = max(mine, key=lambda review: review.get("submittedAt") or "", default=None)
    return newest if newest and words(newest["body"]) == words(text) else None


def filed_report(conn: sqlite3.Connection, payload: dict, caller: str, repo: str, url: str, *,
                 assignment: str | None = None, ended: bool = False) -> dict | None:
    """The caller's reviewed report that names this review, or None. With ``assignment`` only one on that assignment
    counts, since an approval card doesn't see another, and with ``ended`` only one that completed it."""
    key = verdict_url_key(url, repo, payload["number"])
    return next((row for row in load_review_rows(conn, first_answering_row(conn, [payload])) if row["actor"] == caller
                 and assignment in (None, row["assignment_id"]) and (not ended or row["status"] == "completed")
                 and any(verdict_url_key(named, repo, payload["number"]) == key for named in row["artifacts"])), None)


def _login(author) -> str:
    """A GitHub login as every read spells it: an App is `app/NAME`, `NAME` or `NAME[bot]`."""
    login = author.get("login") if isinstance(author, dict) else None
    return re.sub(r"^app/|\[bot\]$", "", login or "").casefold()


def author_known(assessed: dict, payload: dict, review: dict) -> bool:
    """Whether somebody else than the reviewer is known to have opened the pull request: another bot by its
    record, or another login than the one the review went out under."""
    opened, posted = _login(payload.get("author")), _login(review.get("author"))
    return assessed["opened_by"] is not None or bool(opened and posted and opened != posted)


def team_status(assessed: dict, caller: str, commit: str, known: bool, name) -> tuple[str, str] | None:
    """The state and the words of the status, from what `task reviews` resolves for this pull request.
    ``name`` gives a bot's name. None when the caller's own approval is not resolved yet."""
    blocking, own = assessed["blocking"], assessed["resolved"].get(caller)
    if blocking:
        who = caller if caller in blocking else blocking[0]
        said = (f"{name(who)} (a bot) asked for changes" if who.startswith("bot:")
                else "A review with no report on record asks for changes")
        return "failure", said[:140]
    if own is None or own["verdict"] != review_rules.APPROVE or own["anchor"] != commit:
        return None
    if known:
        return "success", f"{name(caller)} (a bot) approved this commit"[:140]
    return "pending", f"{name(caller)} (a bot) approved; who opened this isn't recorded"[:140]
