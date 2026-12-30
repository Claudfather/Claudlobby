"""Bring the team's result back: a new folder beside the person's own, which is never written to.

The folder is made under a hidden name and renamed when it is complete, so that a stop leaves nothing to see. Its name is
remembered first, and it holds a file named like itself: the next run removes what it can recognise by both.
"""

from __future__ import annotations

from datetime import date
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import sys
import tempfile

from . import git_projects, project_folder, project_latest, project_result_scan

_HIDDEN = re.compile(r"\.claudfather-[0-9a-f]{32}")

#: Why the card doesn't offer the line for git, one sentence each.
NO_PULL = {
    "not_git": "Your folder isn't where it was, or isn't a git project any more, so there is no line for git.",
    "busy": "Git is in the middle of something in your folder. Finish it, then look again for the line for git.",
    "no_branch": "No branch is checked out in your folder. Switch to one, then look again for the line for git.",
    "other_branch": "Another branch is checked out in your folder. Switch to {names}, then look again for the line for "
                    "git.",
    "rewritten": "Your project's history was rewritten since. Pulling would bring back what you removed, so there is no "
                 "line for git.",
    "in_the_way": "You have these outside git, and the team's version has them too: {names}. Pulling could replace yours, "
                  "so there is no line for git.",
    "left_out": "Your project tells git to leave these out, and the team's version has them: {names}. Pulling could "
                "replace yours, so there is no line for git.",
    "uncovers": "With the team's version git would no longer leave these out: {names}. You could save them in git by "
                "mistake, so there is no line for git.",
    "hooks": "Your project runs its own scripts when you pull: {names}. They could run the team's code before you looked at "
             "it, so there is no line for git.",
    "runs": "The team changed files that can run something by themselves: {names}. Look at them first; there is no line "
            "for git.",
    "not_checked": "Claudlobby couldn't check whether pulling is safe for your folder, so there is no line for git.",
}


def _clear(record, facts: dict) -> dict:
    """Remove what a stopped run left, when it is surely ours."""
    if facts["making"] is None:
        return facts
    left = Path(facts["making"])
    try:
        info = left.lstat()
        if _HIDDEN.fullmatch(left.name) and stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid():
            if (left / left.name).is_file():
                shutil.rmtree(left / "project", ignore_errors=True)
                if set(os.listdir(left)) <= {left.name, ".DS_Store"}:  # the Finder leaves one wherever somebody looks
                    (left / ".DS_Store").unlink(missing_ok=True)
                    (left / left.name).unlink()
            left.rmdir()  # only an empty one goes
    except FileNotFoundError:
        pass
    except OSError:
        return facts
    facts = {**facts, "making": None}
    record.write(facts)
    return facts


def _name(beside: Path, name: str, today: date) -> str:
    called = f"{name} from the team, {today.day} {today:%B}"
    number, free = 1, called
    while os.path.lexists(beside / free):
        number += 1
        free = f"{called} {number}"
    return free


def bring_back(root: Path, name: str, *, expect: str | None = None, today: date | None = None, private=(), helper=None,
               open_seconds: float = project_folder.OPEN_SECONDS, seconds: float = project_folder.COPY_SECONDS) -> dict:
    """What a result folder would hold; with the *expect* of that answer, make it.

    ``state`` is ``nothing_new``, ``ready`` or ``made``. ``result`` is the new folder's name, ``beside`` the name of the
    person's own. ``pull`` is the line for people who use git, or None, and then ``no_pull`` says why when they had one to
    expect.
    """
    with project_latest.alone(root, name) as record:
        facts = _clear(record, record.read())
        asked = project_folder.settle(facts["folder"], private)
        mine = Path(os.path.realpath(asked["path"]))
        result = _name(mine.parent, name, today or date.today())
        asked |= {"name": result, "seconds": int(open_seconds + seconds) + 5,
                  "again": f"claudlobby project bring-back {name}",
                  "team": {key: facts[key] for key in ("shared", "branch", "history", "taken", "behind")}
                  | {"approved": project_latest.approved(root, name, facts)}}
        if expect is not None:
            making = str(mine.parent / f".claudfather-{secrets.token_hex(16)}")
            asked |= {"expect": expect, "making": making}
            facts = {**facts, "making": making}
            record.write(facts)
        try:
            with tempfile.TemporaryDirectory(prefix="claudlobby-result-", ignore_cleanup_errors=True) as scratch:
                found = project_folder._ask(helper or [sys.executable, "-I", project_result_scan.__file__],
                                            {**asked, "scratch": scratch}, open_seconds, seconds, hold=(record.held,))
        except project_folder.FolderRefused as refused:
            left = Path(facts["making"] or "/none")
            if refused.reason in ("no_answer", "git_unreadable"):  # it was cut off
                if ((left / left.name).is_file() and not os.path.lexists(left / "project")
                        and os.path.lexists(mine.parent / result)):
                    raise project_folder.FolderRefused("made_already", names=[result]) from None
                raise project_folder.FolderRefused("result_failed") from None
            raise
        finally:
            facts = _clear(record, facts)
        new = any(found[key]["count"] for key in ("added", "changed", "removed"))
        why, pull = found.pop("pull"), None
        if facts["history"] and why is None:
            pull = f'git pull --no-rebase "../{result}" main'
        found |= {"result": result, "beside": project_folder.scan.shown(mine.name), "pull": pull, "no_pull": None}
        if why:
            found["no_pull"] = NO_PULL[why["why"]].format(names=project_folder.scan.named(why["names"], why["count"]))
        commit = found.pop("commit")
        if expect is not None:
            record.write({**facts, "brought": {"commit": commit, "result": result}})
        return {"state": "made" if expect is not None else "ready" if new else "nothing_new", **found}
