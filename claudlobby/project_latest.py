"""Give a team the latest of the folder its project was copied from.

Which folder that was, and the commit that was taken last, is remembered in Claudlobby's own state: a bot can write in
the shared repository. The folder is only read. The team's `main` moves only when both sides fit together; otherwise it
stays, and the latest waits as a branch for the lead to combine.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3

from . import git_projects, project_folder

_NAME = re.compile(r"[a-z][a-z0-9-]{0,39}")
# `mains`: where `main` was when we last moved it, and before that while we do. `behind`: what stayed in the folder.
# `merges_after`: the last thing recorded when the folder was copied in; merges of an earlier project of that name don't
# count. `making` and `brought` belong to `project_result`.
_FACTS = {"folder": str, "shared": str, "branch": (str, type(None)), "history": bool, "taken": str, "mains": list, "merges_after": int,
          "behind": list, "making": (str, type(None)), "brought": (dict, type(None))}


class Record:
    """What Claudlobby remembers about one project that came from a folder."""

    def __init__(self, path: Path, held: int):
        self.path, self.held = path, held

    def read(self) -> dict:
        try:
            facts = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise git_projects.ProjectGitError("not_from_folder", "this project wasn't copied from a folder here") from None
        except (OSError, ValueError):
            facts = None
        if (not isinstance(facts, dict) or not all(isinstance(facts.get(key), kind) for key, kind in _FACTS.items())
                or not git_projects.COMMIT_RE.fullmatch(facts["taken"])):
            raise git_projects.ProjectGitError("unavailable", "what Claudlobby remembers about this project's folder "
                                               "can't be read")
        return facts

    def write(self, facts: dict) -> None:
        from .composer import _write_atomic

        _write_atomic(self.path, json.dumps({key: facts.get(key) for key in _FACTS}, indent=1) + "\n")


@contextmanager
def alone(root: Path, name: str):
    """The record of the project *name*, with nobody else copying it meanwhile."""
    if not _NAME.fullmatch(name):
        raise ValueError("name")
    folder = Path(root) / "state" / "project-folders"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    held = os.open(folder / f"{name}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise git_projects.ProjectGitError("busy", "this project is being copied right now; try again") from None
        yield Record(folder / f"{name}.json", held)
    finally:
        os.close(held)


def left_behind(found: dict) -> list[str]:
    """The names a person may miss in a result: not the caches, which every project makes again."""
    return [row["name"] for row in found["stays_behind"] if row["why"] not in ("cache", "empty")
            and row["name"].rstrip("/").split("/")[-1] not in project_folder.scan.CACHES]


def last_recorded(root: Path) -> int:
    """The number of the newest thing Claudlobby has recorded, or 0."""
    from .plane.db import connect_ro, db_file

    try:
        with closing(connect_ro(db_file(root))) as conn:
            return conn.execute("SELECT max(ingest_seq) FROM events").fetchone()[0] or 0
    except FileNotFoundError:
        return 0
    except (OSError, sqlite3.Error):
        raise git_projects.ProjectGitError("unavailable", "Claudlobby's record of merges can't be read") from None


def merge_proven(conn, root: Path, row, data: dict) -> bool | None:
    """Whether `claudlobby project merge` wrote this `project_merged` row, whose detail is ``data``: only one with its own
    receipt counts. None when that can't be told."""
    from .task_permissions import proven_intent
    from .task_queries import TaskQueryError

    try:
        proof = proven_intent(root, conn, row, data["operation_request_id"], "project.merge", caller_uid=row["subject_uid"])
    except TaskQueryError:
        return None
    return None if proof is None else bool(proof)


def recorded_merges(conn, root: Path, *, after: int, wanted) -> list[dict]:
    """What `claudlobby project merge` put on record of each merge into the `main` of a project that is kept here:
    those that were recorded later than *after* and are ``wanted``, oldest first."""
    from .task_state import TASK_EMITTER

    merges = []
    rows = conn.execute("SELECT * FROM events WHERE kind='system' AND emitter=? AND event='project_merged' "
                        "AND detail_truncated=0 AND ingest_seq>? ORDER BY ingest_seq", (TASK_EMITTER, after)).fetchall()
    for row in rows:
        try:
            data = json.loads(row["detail"])
            if wanted(data) and merge_proven(conn, root, row, data):
                merges.append(data)
        except (KeyError, TypeError, ValueError):
            continue
    return merges


def _merges(root: Path, name: str, after: int) -> list[tuple[str, str]]:
    """Every (before, after) of the project's `main` that `claudlobby project merge` made, and recorded later than *after*."""
    from .plane.db import connect_ro, db_file

    try:
        with closing(connect_ro(db_file(root))) as conn:
            return [(merge["before"], merge["after"])
                    for merge in recorded_merges(conn, root, after=after, wanted=lambda merge: (
                        merge["project"] == name and {"before", "after"} <= merge.keys()))]
    except FileNotFoundError:
        return []  # no team has ever merged anything here
    except (OSError, sqlite3.Error):
        raise git_projects.ProjectGitError("unavailable", "Claudlobby's record of merges can't be read") from None


def approved(root: Path, name: str, facts: dict) -> list[str]:
    """Where the team's `main` may be: where we left it, and every merge by `claudlobby project merge` since."""
    then: dict[str, set[str]] = {}
    for before, after in _merges(root, name, facts["merges_after"]):
        then.setdefault(before, set()).add(after)
    ends = []
    for commit in facts["mains"]:
        seen = set()
        while commit in then and commit not in seen:
            seen.add(commit)
            if len(then[commit]) > 1:  # `main` was put back in between, so one approved merge is missing from it
                break
            (commit,) = then[commit]
        else:
            ends.append(commit)
    return ends


def take_latest(root: Path, name: str, *, expect: str | None = None, **looked) -> dict:
    """What the team's version becomes with the folder's latest; with the *expect* of that answer, make it so.

    The answer is the folder's look (``project_folder.look``) with ``state`` and ``team``: which files are added, changed
    and removed in the team's version. ``state`` is ``nothing_new``, ``fits`` or ``conflict`` before, ``given`` or
    ``waits`` after, and then ``waits_as`` names the branch that waits.
    """
    with alone(root, name) as record:
        facts = record.read()
        shared = Path(facts["shared"])
        asked = {"team": {key: facts[key] for key in ("shared", "branch", "history", "taken")}
                 | {"title": f"Take the latest of {name}", "approved": approved(root, name, facts)},
                 "again": f"claudlobby project take-latest {name}"}
        if expect is not None:
            asked["expect"] = expect
            looked = {"look_seconds": project_folder.COPY_SECONDS, **looked}
        found = project_folder.look(facts["folder"], history=facts["history"], more=asked, hold=(record.held,), **looked)
        team = found["team"]
        before, after, latest = (team.pop(key) for key in ("before", "after", "latest"))
        waits = bool(team["conflicts"]["count"])
        if not waits and after == before:
            return {**found, "state": "nothing_new"}
        if expect is None:
            return {**found, "state": "conflict" if waits else "fits"}
        # Remembered first. If we are cut off here, the team's version doesn't have this commit yet, git still sees
        # that, and the next latest brings everything since the one before.
        old = facts
        facts = {**facts, "branch": found.get("branch"), "taken": latest, "mains": [before] if waits else [before, after],
                 "behind": left_behind(found)}
        record.write(facts)
        message = f"The latest of {name}"
        if waits:
            found["waits_as"] = git_projects.keep_branch(shared, f"latest-from-folder-{latest[:12]}", latest, message)
        else:
            try:
                git_projects.move_main(shared, before, after, message)
            except git_projects.ProjectGitError as refused:
                if refused.reason == "main_moved":
                    record.write(old)  # this one surely didn't arrive
                raise
            record.write({**facts, "mains": [after]})
        return {**found, "state": "waits" if waits else "given"}
