"""What a folder on this computer is, whether a team can have a copy of it, and the copy itself.

Looking and copying only read the folder. A page may ask for this, so an answer says no more than it needs:

- a place no folder is ever given from (outside the home folder, hidden folders, settings, Claudlobby's own) is
  refused from its path, without looking whether anything is there;
- a refusal holds a reason, a sentence and at most three names from inside the folder that was asked for. Never a
  file's contents, a full path, a link's target, or git's or the system's own words;
- only a folder that can be given is described: its branch, its size and the names that stay behind.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata

from . import project_folder_scan as scan

#: Seconds for the computer to let us into the folder, and for the whole look. A guarded folder may never answer.
OPEN_SECONDS, LOOK_SECONDS, COPY_SECONDS = 5, 60, 600
_ANSWER_LIMIT = 1_000_000

#: One sentence for each reason: what it is, and what to do next. ``{names}`` are inside the folder that was asked for.
SENTENCES = {
    "not_found": "There is no folder at that place.",
    "home": "That's your whole home folder. Choose the one folder this team should work on.",
    "outside_home": "Choose a folder inside your home folder.",
    "settings": "This folder holds settings or keys for this computer. Choose another one.",
    "leads_away": "This is a link to a place no folder can be given from. Choose another one.",
    "blocked": "This computer didn't let Claudlobby read that folder.",
    "silent": "This computer didn't answer when Claudlobby asked to read that folder.",
    "unreadable": "Your account can't read everything in this folder.",
    "no_answer": "Looking at this folder took too long. Choose a smaller one, or try again.",
    "moving": "Files in this folder changed while we looked. Try again.",
    "not_the_same": "This folder changed. Look again.",
    "moved_on": "Something changed since that review. Look again.",
    "full": "This computer's disk is full. Free some space, then try again.",
    "old_git": "This needs git 2.38 or newer. Update git on this computer, then try again.",
    "other_branch": "The team got this project's branch {names}. Switch to it first.",
    "rewritten": "Your project's history was rewritten. Bring the result back first, then start the team's copy again "
                 "from your folder.",
    "team_unreadable": "Claudlobby couldn't read the team's version of this project.",
    "team_moved": "The team's version holds something that didn't come from a merge you approved, or a merge was cut "
                  "off. Ask the team's lead to look at it first.",
    "team_names": "The team's version has file names this computer can't store: {names}. Ask the team's lead to rename "
                  "them.",
    "team_same_name": "Two names in the team's version differ only in capital letters or accents: {names}. Ask the "
                      "team's lead to rename one.",
    "team_inner_git": "There is another git project inside the team's version: {names}. Ask the team's lead to take it "
                      "out.",
    "team_link_outside": "These links in the team's version lead outside the project: {names}. Ask the team's lead to "
                         "take them out.",
    "team_filter": "The team's version uses large-file storage or another git filter. That isn't supported yet.",
    "beside_blocked": "This computer didn't let Claudlobby make a folder beside yours.",
    "beside_silent": "This computer didn't answer when Claudlobby asked to make a folder beside yours.",
    "beside_closed": "Claudlobby can't make a folder beside yours, because your account can't write there. Change that, "
                     "then try again.",
    "no_room_beside": "There isn't enough room on this computer for the result. Free some space, then try again.",
    "beside_unsupported": "Results can't be made on this kind of disk yet.",
    "made_already": "The result is there, but Claudlobby was cut off before it could say so. Look in the folder beside "
                    "yours: {names}.",
    "gone": "Your folder isn't where it was. Put it back, then try again.",
    "result_failed": "The result couldn't be made. Your folder is as it was. Try again.",
    "no_git": "Git isn't installed on this computer. Install it first.",
    "git_unreadable": "Git couldn't read this folder.",
    "git_unsupported": "This folder's git settings aren't supported yet.",
    "partial": "This folder has only part of its git project. That isn't supported yet.",
    "filter": "This project uses large-file storage or another git filter. That isn't supported yet.",
    "inner_git": "There is another git project inside: {names}. That isn't supported yet.",
    "inside_git": "This folder is part of a larger git project{of}. Choose the whole project.",
    "busy": "Git is in the middle of something here. Finish it first.",
    "no_branch": "No branch is checked out here. Switch to one first.",
    "nothing_saved": "Nothing is saved in git here yet. Commit your files first.",
    "changed": "These files have changes that aren't saved in git yet: {names}. Commit them first, or put them aside.",
    "key_in_git": "This project's git history holds key files: {names}. "
                  "You can give the team today's files without the history. The key files stay behind.",
    "same_name": "Two names here differ only in capital letters or accents: {names}. A Mac treats them as one file, "
                 "so rename one.",
    "link_outside": "These links lead outside this folder, so the team wouldn't have them: {names}.",
    "not_here": "These files are in a cloud folder and not on this computer yet: {names}. Download them first.",
    "large_file": f"These files are larger than {scan.MAX_FILE_BYTES // 1_000_000} MB: {{names}}. "
                  "That isn't supported yet.",
    "too_many": f"This folder has more than {scan.MAX_FILES:,} files. Choose the part the team should work on.",
    "too_large": f"This folder is larger than {scan.MAX_BYTES // 1_000_000} MB. "
                 "Choose the part the team should work on.",
    "empty": "There are no files here to work on.",
    "taken": "{team} already works on this folder, or on one inside or around it.",
    "no_room": "There isn't enough room on this computer for every bot's copy.",
}


#: The same reasons, once a team has its copy: nobody is choosing a folder any more.
_LATER = {
    "settings": "This folder can't be used any more: it holds settings or keys for this computer.",
    "no_answer": "Looking at your folder took too long. Try again.",
    "key_in_git": "Your newer commits hold key files: {names}. So nothing was given to the team. Take them out of those "
                  "commits themselves; a new commit that deletes them isn't enough.",
    "too_many": f"Your folder has more than {scan.MAX_FILES:,} files now, and the team's copy can't have more. Take some "
                "out, then try again.",
    "too_large": f"Your folder is larger than {scan.MAX_BYTES // 1_000_000} MB now, and the team's copy can't be larger. "
                 "Take something out, then try again.",
}


class FolderRefused(Exception):
    """A folder that can't be given. ``answer`` is all that may leave the computer."""

    def __init__(self, reason: str, *, names=(), count: int = 0, team: str | None = None, command: str | None = None,
                 silent: str | None = None, later: bool = False):
        if reason not in SENTENCES:  # a reason this version doesn't know says nothing more
            reason, names, count = "git_unreadable", (), 0
        listed = scan.named(names, count)
        # The reason stays the same: what to do about it is.
        sentence = _LATER.get(reason) if later else None
        self.reason, self.sentence = reason, (sentence or SENTENCES[silent or reason]).format(
            names=listed, team=team, of=f": {listed}" if listed else "")
        message = self.sentence
        self.answer = {"state": "refused", "reason": reason, "names": list(names)}
        if reason == "key_in_git" and not later:
            self.answer["choice"] = "without_history"
        if command is not None:
            self.answer["command"] = command
            message += f" At the computer, open a terminal and run: {command}"
        super().__init__(message)
        self.answer["message"] = message


def look(folder: str, *, history: bool = True, bots: int = 1, taken=(), private=(), helper=None,
         open_seconds: float = OPEN_SECONDS, look_seconds: float = LOOK_SECONDS, more: dict | None = None,
         hold=()) -> dict:
    """What *folder* is; ``FolderRefused`` when it can't be given.

    *taken* are ``(team, folder)`` pairs of folders teams already work in, *private* the folders of Claudlobby itself.
    *helper* is the command that scans, for tests, and *more* is what a copy asks for as well.
    """
    if not 1 <= bots <= 100:
        raise ValueError("bots")
    asked = settle(folder, private)
    with tempfile.TemporaryDirectory(prefix="claudlobby-look-", ignore_cleanup_errors=True) as scratch:
        found = _ask(helper or [sys.executable, "-I", scan.__file__],
                     {**asked, "taken": list(taken), "history": history, "scratch": scratch,
                      "seconds": int(open_seconds + look_seconds) + 5, **(more or {})}, open_seconds, look_seconds, hold=hold)
    # One copy for each bot, and the shared one they all send their work to.
    found = {"state": "ready", **found, "bots": bots, "bytes_for_all": found["bytes"] * (bots + 1)}
    if found["bytes_for_all"] > shutil.disk_usage(asked["home"]).free:
        raise FolderRefused("no_room")
    return found


def settle(folder: str, private=()) -> dict:
    """The full path of *folder*, the home folder and Claudlobby's own; refused when no folder there is ever given."""
    given_home = os.path.normpath(Path.home())
    home = os.path.realpath(given_home)  # it may be a link itself
    path = scan.tilde(folder, home)
    # Characters that can't be seen could disguise the command a refusal shows. Joined emoji need two of them.
    hidden = any(unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp") and char not in "\u200c\u200d" for char in path)
    if not path.startswith("/") or hidden or len(path) > 4096:
        raise FolderRefused("not_found")
    path = os.path.normpath(path)
    if scan.within(path, given_home):
        path = home + path[len(given_home):]
    private = [os.path.realpath(entry) for entry in private]
    if reason := scan.place(path, home, private):
        raise FolderRefused(reason)
    return {"path": path, "home": home, "private": private}


def copy_in(folder: str, name: str, shared: Path, *, root: Path, expect: str, **looked) -> dict:
    """Make the shared repository *shared* from *folder*, exactly as the look with fingerprint *expect* showed it.

    *looked* are that look's own arguments. The repository appears whole or not at all: it is made beside its place
    and renamed. Its `main` is the only branch, and moves as in every project here (``git_projects``). The answer's
    ``copied`` is the commit `main` holds, and *root* remembers which folder it came from (``project_latest``).
    """
    from . import project_latest

    with project_latest.alone(root, name) as record:
        return _copy_in(folder, name, shared, record, expect, looked, project_latest.last_recorded(root))


def _copy_in(folder: str, name: str, shared: Path, record, expect: str, looked: dict, merges_after: int) -> dict:
    from . import git_projects, project_latest

    if os.path.lexists(shared):
        raise git_projects.ProjectGitError("project_exists", "a project with that name already exists on this computer")
    shared.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # What a run that was killed left. We hold the lock, and its helper would still hold it if it lived.
    for left in shared.parent.glob(f".{name}-????????"):
        if not left.is_symlink() and left.is_dir() and {entry.name for entry in left.iterdir()} <= {"new.git"}:
            shutil.rmtree(left, ignore_errors=True)
    making = Path(tempfile.mkdtemp(prefix=f".{name}-", dir=shared.parent))
    try:
        into = making / "new.git"
        found = look(folder, look_seconds=COPY_SECONDS, hold=(record.held,),
                     more={"into": str(into), "expect": expect, "title": f"Start {name}"}, **looked)
        git_projects.adopt_copy(into, found["copied"], f"Copied in {name}")
        # Before the repository appears: one without its record could never take the folder's latest.
        record.write({"folder": settle(folder)["path"], "shared": str(shared), "branch": found.get("branch"),
                      "history": found.get("history", False), "taken": found["copied"], "mains": [found["copied"]],
                      "merges_after": merges_after,
                      "behind": project_latest.left_behind(found)})
        try:
            os.rename(into, shared)  # a folder with something in it is never replaced
        except OSError:
            raise git_projects.ProjectGitError("project_exists", "a project with that name already exists on this "
                                               "computer") from None
        return found
    finally:
        shutil.rmtree(making, ignore_errors=True)


def _ask(command: list[str], asked: dict, open_seconds: float, look_seconds: float, *, hold=()) -> dict:
    """Run the helper, and stop it when the computer doesn't answer. It keeps the locks in *hold* while it lives."""
    began, opened, text = time.monotonic(), False, b""
    # Its own group, so that stopping it stops its git too; from "/", so that nothing here holds a folder open.
    child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             cwd="/", start_new_session=True, pass_fds=hold)
    try:
        try:
            child.stdin.write(json.dumps(asked).encode())
            child.stdin.close()
        except BrokenPipeError:
            pass
        with selectors.DefaultSelector() as waiting:
            waiting.register(child.stdout, selectors.EVENT_READ)
            while len(text) <= _ANSWER_LIMIT:
                left = began + (look_seconds if opened else open_seconds) - time.monotonic()
                if left <= 0 or not waiting.select(left):
                    raise _refusal("no_answer", asked) if opened else _silent(asked)
                if not (block := os.read(child.stdout.fileno(), 65536)):
                    break
                text += block
                opened = opened or b"\n" in text
        try:
            answer = json.loads(text.splitlines()[-1])
            if "found" in answer:
                return answer["found"]
            said = answer["refused"]
            raise _refusal(said["reason"], asked, names=said["names"], count=said["count"], team=said.get("team"))
        except (IndexError, KeyError, TypeError, ValueError):
            raise FolderRefused("git_unreadable") from None
    finally:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        child.stdout.close()
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass  # stuck in the system on the folder: it ends when that call does, and nobody waits for it


def _silent(asked: dict) -> FolderRefused:
    if asked.get("making"):
        return _refusal("beside_blocked", asked, silent="beside_silent")
    return _refusal("blocked", asked, silent="silent")


def _refusal(reason: str, asked: dict, **facts) -> FolderRefused:
    command = None
    if reason in ("not_found", "leads_away") and "again" in asked:
        reason = "gone"  # nobody is choosing a folder now
    if reason in ("blocked", "beside_blocked") and "again" in asked:
        command = asked["again"]
    elif reason == "blocked":
        command = "claudlobby project look ~/" + shlex.quote(asked["path"][len(asked["home"].rstrip("/")) + 1:])
        command += "" if asked["history"] else " --without-history"
    return FolderRefused(reason, command=command, later="again" in asked, **facts)
