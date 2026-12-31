"""A team's projects changed from the workspace: one card adds, starts or removes one project.

The computer run's project intent (``host_owner_setup._project_run``) makes one change per run, on one
card of its own name: ``add_project`` (a repository already kept in ``~/claudfather-projects``),
``new_project`` (a new repository made there) or ``remove_project``. The change itself is the reviewed
updater's (``projects_edit``): the team file's projects list gains or loses one entry, and every bot on
the computer restarts when the update activates, this team's first. Each bot clones a missing copy as
it starts; a removed project's copies and its repository stay where they are.

- ``plan_change`` refuses in the run's order before any card, writing nothing, and makes the card.
- ``CardChange.stands`` runs when the yes arrives: the owner and the workspace binding, and for an
  Add or a New the bots' copies against the root commits read for the card (git reads them once).
- ``CardChange.prepare`` makes a new project's repository, or puts core's push guard on an added
  one, before the update lock (``AddedProject``); ``apply`` dispatches the reviewed change and checks again under the
  update lock: an unsent goal, the bots that restart, the copies' shape (no git), and a Remove's open work.

The card's yes is the only authority: no grant is read or written. The change is recorded under a label
that binds the owner, the workspace binding, the change's request id and the approved card's digest
(``ProjectChange.authority``). That label is no secret: the update's own authorize stage is the
operator gate, and that gate is the boundary, as for a team start or an answer.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import time

from .mission_read import with_names
from .owner_access import AccessDenied

#: Each intent's card is named after it; add and new both add an entry to the team file.
INTENTS = {"add_project": "add", "new_project": "add", "remove_project": "remove"}
#: The card's exact keys; ``names`` beside them where a person gave some (``mission_read.with_names``).
CARD_KEYS = ("bots", "expires_at", "fleet", "name", "origin", "projects", "request_id")
#: The most bots a card names; a computer with more that would restart refuses ``too_many_bots``.
RESTART_LIMIT = 64
#: The most one git command may take while a change is prepared (after the yes, before the update lock).
GIT_SECONDS = 20
#: The recorded authority of a change made on a card: this prefix and a digest.
LABEL = "workspace-card:"
#: Seconds the reads before the card may take after the reviewed updater's preview (the repository,
#: the bots' copies, the open work); the open-work read under the update lock gets as long again. A
#: read that runs out refuses ``unreadable``, never a guess.
READ_SECONDS = 3.0
#: The longest open work's title the refusal carries, in code points.
TITLE_LIMIT = 200
_FLEET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


class ProjectInUse(AccessDenied):
    """``project_in_use``, with the title of the open work that keeps the project."""

    def __init__(self, title):
        super().__init__("project_in_use")
        self.title = bounded_title(title)
        self.data = {"task_title": self.title}


def bounded_title(title):
    """A task title as a refusal may carry it: one line of printable text, at most ``TITLE_LIMIT`` code
    points (cut with an ellipsis). The title is a bot's own words, so it is never sent unbounded."""
    text = " ".join("".join(char if char.isprintable() else " " for char in str(title)).split())
    return text if len(text) <= TITLE_LIMIT else text[:TITLE_LIMIT - 1] + "\u2026"


def _left(deadline):
    """The seconds left before *deadline*; ``unreadable`` once none are."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise AccessDenied("unreadable")
    return left


def project_path(name):
    """Where a project the workspace adds or starts lives: ``~/claudfather-projects/<name>.git``."""
    from ..git_projects import PROJECTS_FOLDER
    return Path.home().resolve() / PROJECTS_FOLDER / f"{name}.git"


def _shown(origin):
    """An origin as the card shows it: the home folder as ``~``."""
    if "local" not in origin:
        return dict(origin)
    path, home = Path(origin["local"]), Path.home().resolve()
    return {"local": f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)}


def _waiting(access, installation):
    """``busy`` while an update is pending or ended unhealthy, or a team start is planning or launching. One that
    stopped nobody and is only not closed yet is no reason: the next change closes it (``mission_edit._apply_reviewed``);
    then ``goal_unsent`` while a team on this computer waits for its start's finish (``finish_waits``),
    which a team run with no goal gives it. The start comes first; the change is asked again after it."""
    from ..git_update import UpdateError, read_update
    from .mission_read import ends_by_itself
    from .team_start import finish_waits, team_state
    try:
        record = read_update(installation)
        pending = (record is not None and (record["phase"] != "done" or bool(record.get("health_errors")))
                   and not ends_by_itself(installation, record))
    except UpdateError:
        pending = True
    if pending:
        raise AccessDenied("busy")
    state = team_state(access, installation)
    if state["state"] in ("planning", "launching"):
        raise AccessDenied("busy")
    if finish_waits(access, installation, state):
        raise AccessDenied("goal_unsent")


def restarting(access, package, fleet, only=None):
    """The bots that a change may restart, this team's first: all that nobody stopped, each with its step. One of them
    that is down stays down, unless it comes up before the change stops the first bot. ``only`` ("team/bot"): the change
    leaves every other one running. ``too_many_bots`` when a card can't name them all."""
    from . import team_running
    from .team_start import _committed
    fleets = sorted(_committed(access.root, package.installation), key=lambda name: (name != fleet, name))
    bots = [{"bot": bot.name, "fleet": name, "step": bot.step} for name in fleets
            for bot in team_running._looked_at(access.root, name, team_running._bots(access.root, package, name))
            if bot.state != "stopped" and (only is None or f"{name}/{bot.name}" in only)]
    if len(bots) > RESTART_LIMIT:
        raise AccessDenied("too_many_bots")
    return bots


def all_named(access, package, fleet, bots, only=None):
    """Under the update lock: ``preview_lapsed`` when a bot restarts that the card didn't name (``bots``, its rows)."""
    named = {(bot["fleet"], bot["bot"]) for bot in bots}
    try:
        now = restarting(access, package, fleet, only)
    except AccessDenied:
        raise AccessDenied("preview_lapsed") from None
    if any((bot["fleet"], bot["bot"]) not in named for bot in now):
        raise AccessDenied("preview_lapsed")


def _team_bots(access, package, fleet):
    """The team's bots and each one's folder, from the committed configuration."""
    from ..active_config import read_current_config, snapshot_context
    snapshot = read_current_config(access.root, installation=package.installation)
    ctx = snapshot_context(access.root, fleet, snapshot["fleets"][fleet], bot=None, package=package)
    return {bot: ctx.paths.bot_runtime(bot) for bot in sorted(ctx.fleet.bots)}


def _present(bots, name):
    """The bots' folders that keep something at ``projects/<name>`` (or whose ``projects`` is a link)."""
    return frozenset(folder for folder in map(Path, bots.values())
                     if (folder / "projects").is_symlink() or os.path.lexists(folder / "projects" / name))


def _copies(access, package, fleet, name, path, roots, *, deadline):
    """The team's bots and those of them that keep a copy of the repository at *path*, once every kept
    ``projects/<name>`` is one its start would reuse. ``copy_differs`` when one is not: any at all
    while no repository is there (*roots* None), else one ``copy_matches`` refuses for *roots* (a link,
    not a clone, a clone of another URL, borrowed objects, or no root commit of the repository).
    ``unreadable`` when the team's folders or a copy cannot be read before *deadline*."""
    from ..config import GitProject
    from ..git_projects import ProjectGitError, copy_matches
    try:
        bots = _team_bots(access, package, fleet)
        present = _present(bots, name)
    except Exception:
        raise AccessDenied("unreadable") from None
    if present and roots is None:
        raise AccessDenied("copy_differs")
    project = GitProject(name, local=str(path))
    try:
        if not all(copy_matches(folder, project, roots, deadline=deadline) for folder in sorted(present)):
            raise AccessDenied("copy_differs")
    except ProjectGitError:
        raise AccessDenied("unreadable") from None
    return bots, present


def _in_use(access, package, fleet, name, *, deadline):
    """The title of open work in project *name* on *fleet*, else None: an open task in it, a workstream
    in it that is open and holds a task (an empty one never counts), or a request waiting on a merge
    into it whose task has not ended. An ended task never opens again, so nobody can ever approve its
    request. One whose task only moved on still counts: a request made before anybody had the task can be
    approved again when the task is handed back. Declining it clears it. ``unreadable`` when
    the team's tasks or requests cannot all be read before *deadline*: never a "no" on work it could not
    see."""
    from ..git_projects import parse_merge_target
    from ..task_operations import workstream_closed
    from ..task_permissions import list_waiting_permissions
    from ..task_queries import list_tasks, show_task
    from ..task_state import read_tasks, workstream_task_ids
    from .team_answer import _bindings, _snapshot
    try:
        host_uid, fleet_uid = _bindings(access.root, package, fleet)
        with _snapshot(access.root, host_uid) as conn:
            cursor = None
            while True:
                _left(deadline)
                page = list_tasks(conn, fleet_uid=fleet_uid, state="open", limit=1000, cursor=cursor)
                for task in page.items:
                    if task.project_key == name:
                        return task.title
                cursor = page.next_cursor
                if cursor is None:
                    break
            workstreams = [row[0] for row in conn.execute(
                "SELECT workstream_id FROM workstreams WHERE fleet_uid=? AND project_key=? ORDER BY ingest_seq",
                (fleet_uid, name))]
            for workstream_id in workstreams:
                _left(deadline)
                if workstream_closed(conn, fleet_uid=fleet_uid, workstream_id=workstream_id) is not None:
                    continue
                task_ids, _moved = workstream_task_ids(conn, fleet_uid=fleet_uid, workstream_id=workstream_id)
                for task in (read_tasks(conn, fleet_uid=fleet_uid, task_ids=task_ids).tasks if task_ids else ()):
                    if task.terminal_event is None:
                        return task.title
            _left(deadline)
            waiting, more, unread = list_waiting_permissions(conn, root=access.root, host_uid=host_uid,
                                                             fleet_uid=fleet_uid, limit=1000)
            for permission, _asked_at in waiting:
                _left(deadline)
                parsed = parse_merge_target(permission.scope.target) if permission.scope.action == "merge" else None
                if parsed is not None and parsed[0] == name:
                    task = show_task(conn, permission.task_id, fleet_uid=fleet_uid)
                    if task.terminal_event is None:
                        return task.title
            if more or unread:
                raise AccessDenied("unreadable")
    except AccessDenied:
        raise
    except Exception:
        raise AccessDenied("unreadable") from None
    return None


def plan_change(access, package, intent, fleet, name):
    """The change's plan: the refusals, in the run's order, then the card. Reads only; nothing is written.

    ``setup_denied`` (the owner or the workspace binding is not active), ``no_team`` (not a team this
    computer runs), ``busy``, ``goal_unsent``; then the reviewed updater's own refusals
    (``projects_edit``: ``no_team``, ``team_file_edited``, ``busy``, ``bot_projects``,
    ``not_a_project_team``, ``not_a_project``, ``already_added``, ``name_taken``, ``too_many_projects``,
    ``not_added``, ``github_project``, ``project_has_bar``, ``last_project``) and ``too_many_bots``;
    then for an Add ``not_a_project`` (``git_projects.usable_local_project``) or ``project_unavailable``,
    for a New ``project_exists`` or ``project_unavailable``, for both ``copy_differs`` or ``unreadable``,
    and for a Remove ``project_in_use`` or ``unreadable``. Open work and waiting requests refuse only a
    Remove: an Add or a New restarts the bots, and the card says so. The reads after the updater's
    preview and after the look at the bots share ``READ_SECONDS``: a budget already spent before a read is
    ``unreadable``. Within it,
    each git command is capped at the time left when its step starts (``git_timeout`` bounds each
    command, not a running total; the copies' reads take the deadline itself), and a git command that
    times out is ``project_unavailable`` for an Add's repository check or a New's name, else
    ``unreadable``.
    """
    from .. import projects_edit
    from ..config import PROJECT_NAME_RE
    from .owner_setup import PLAN_SECONDS
    from .team_answer import _owner
    from .team_start import _committed
    if (intent not in INTENTS or not isinstance(fleet, str) or _FLEET.fullmatch(fleet) is None
            or not isinstance(name, str) or PROJECT_NAME_RE.fullmatch(name) is None):
        raise AccessDenied("invalid_request")
    installation = package.installation
    owner = _owner(access)
    if fleet not in _committed(access.root, installation):
        raise AccessDenied("no_team")
    _waiting(access, installation)
    op, path, added = INTENTS[intent], project_path(name), None
    try:
        preview, review = projects_edit.preview_unlabelled(package, fleet, op, name,
                                                           origin={"local": str(path)} if op == "add" else None)
    except projects_edit.ProjectsRefused as exc:
        raise AccessDenied(exc.code) from None
    restart = restarting(access, package, fleet)
    deadline = time.monotonic() + READ_SECONDS
    if op == "add":
        added = AddedProject(access, package, fleet, name, new=intent == "new_project", deadline=deadline)
    else:
        title = _in_use(access, package, fleet, name, deadline=deadline)
        if title is not None:
            raise ProjectInUse(title)
    expires_at = access._now() + PLAN_SECONDS
    card = {"bots": restart, "expires_at": expires_at, "fleet": fleet, "name": name,
            "origin": _shown(preview["change"]["origin"]), "projects": preview["projects"],
            "request_id": preview["request_id"]}
    card = with_names(card, access.root, installation, [(bot["fleet"], bot["bot"]) for bot in restart])
    return ProjectChange(access, package, intent, preview["change"], owner, card, review, added)


class AddedProject:
    """The repository of a project that a change adds to a team, and the bots' copies of it, as they were read for the card.

    ``new``: one that the change starts. Before any card it refuses ``project_exists`` for a name that is taken; for one
    that is there already ``not_a_project``; for both ``project_unavailable``, ``copy_differs`` or ``unreadable``."""

    def __init__(self, access, package, fleet, name, *, new, deadline):
        from ..git_projects import ProjectGitError, git_timeout, root_commits, usable_local_project
        from .team_start import _in_teams, _project
        self.access, self.package, self.fleet, self.name, self.new = access, package, fleet, name, new
        self.path, self.roots = project_path(name), None
        if new:
            with git_timeout(_left(deadline)):
                _project(name)  # project_exists, project_unavailable
            # One that nobody has worked in yet counts as free there: not while a team here has it.
            if os.path.lexists(self.path) and self.path in _in_teams(access, package):
                raise AccessDenied("project_exists")
        else:
            try:
                with git_timeout(_left(deadline)):
                    usable = usable_local_project(self.path, package.installation.data_root)
            except ProjectGitError:
                raise AccessDenied("project_unavailable") from None
            if not usable:
                raise AccessDenied("not_a_project")
        # The repository's root commits, read once (None while it does not exist): the checks after the yes reuse them.
        if os.path.lexists(self.path):
            try:
                with git_timeout(_left(deadline)):
                    self.roots = root_commits(self.path)
            except ProjectGitError:
                raise AccessDenied("unreadable") from None
        self.look(deadline)

    def look(self, deadline=None):
        """Read the bots' copies: the team's bot folders, and those that keep a copy, which must be one of this repository.
        ``copy_differs`` when one no longer matches the root commits read for the card, ``unreadable`` when that cannot be
        read in time."""
        self.bots, self.present = _copies(self.access, self.package, self.fleet, self.name, self.path, self.roots,
                                          deadline=time.monotonic() + READ_SECONDS if deadline is None else deadline)

    def unmoved(self):
        """Under the update lock, cheaply: no bot keeps a ``projects/<name>`` it did not keep when the
        copies were read, and each one read is still a plain clone with its own objects whose origin
        (read as text, ``plain_origin_url``) is still the project's. No git runs."""
        from ..config import GitProject
        from ..git_projects import _redirected, plain_origin_url
        origin = GitProject(self.name, local=str(self.path)).clone_url
        try:
            present = _present(self.bots, self.name)
        except OSError:
            raise AccessDenied("unreadable") from None
        for folder in present:
            copy = folder / "projects" / self.name
            try:
                plain = (folder in self.present and not (folder / "projects").is_symlink() and not copy.is_symlink()
                         and not (copy / ".git").is_symlink() and (copy / ".git").is_dir())
            except OSError:
                plain = False
            if not plain or _redirected(copy / ".git") or plain_origin_url(copy / ".git") != origin:
                raise AccessDenied("copy_differs")

    def prepare(self):
        """Before the update lock: a new one is made, with its guard, or reused where an earlier change of
        that name left it still fresh; one that was there is checked again and gets core's push guard.
        A name taken since the plan, a repository no longer usable, or one whose root commits are not
        the ones read for the card (made again at the same path: read once more here, outside the lock)
        is ``preview_lapsed``; git or the folder failing is ``project_unavailable``."""
        from ..command_result import CommandFailure
        from ..commands.setup import _local_project
        from ..git_projects import (ProjectGitError, _guard, ensure_local_project, git_timeout, root_commits,
                                    usable_local_project)
        if self.new:
            # The plan's shape check again: the projects folder is still no link and overlaps nothing protected.
            try:
                _local_project(str(self.path), present=False)
            except CommandFailure:
                raise AccessDenied("preview_lapsed") from None
        try:
            with git_timeout(GIT_SECONDS):
                if self.new:
                    # A repository there at the card (roots read) is reused only if it is still that one.
                    if self.roots is not None and root_commits(self.path) != self.roots:
                        raise AccessDenied("preview_lapsed")
                    ensure_local_project(self.path, self.name)
                else:
                    if (not usable_local_project(self.path, self.package.installation.data_root)
                            or root_commits(self.path) != self.roots):
                        raise AccessDenied("preview_lapsed")
                    _guard(self.path)
        except ProjectGitError as exc:
            raise AccessDenied("preview_lapsed" if exc.reason == "project_exists" else "project_unavailable") from None
        except OSError:
            raise AccessDenied("project_unavailable") from None


class CardChange:
    """One reviewed edit of a team that a person approves on a card of its own (``action``): the yes binds that very
    card, and the edit is recorded under a label made from it. A subclass sets ``card``, whose ``request_id`` and
    ``expires_at`` are the edit's, and whose ``bots`` are those that restart (``restarting``). ``kind`` is the edit's in
    the update record, ``begun`` what the run says once it was taken on, and ``told`` the edit's refusals after the yes
    that keep their own word. ``added`` is the repository of a project that the edit adds, or None."""

    action = kind = begun = None
    told = ("busy",)
    #: The bots ("team/bot") that the change can restart; None for every one.
    only = None

    def __init__(self, access, package, owner, card, added=None):
        self.access, self.package, self.owner, self.card, self.added = access, package, owner, card, added
        self.fleet, self.request_id, self.expires_at = card["fleet"], card["request_id"], card["expires_at"]
        self.label = None

    def approved(self, digest, expires_at):
        """Bind the change to the card the yes approved: ``digest`` must be the digest of this very card
        as the guide showed it (its action, this card and the proposal's ``expires_at``, no later than
        the card's own), recomputed here. Anything else is ``invalid_request``."""
        import hmac
        from ..stdio_json import wire
        if (not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None
                or type(expires_at) not in (int, float) or not expires_at <= self.expires_at):
            raise AccessDenied("invalid_request")
        shown = {"action": self.action, "scope": self.card, "expires_at": expires_at}
        if not hmac.compare_digest(hashlib.sha256(wire(shown).rstrip(b"\n")).hexdigest(), digest):
            raise AccessDenied("invalid_request")
        bound = json.dumps([self.owner[0], self.owner[1], self.request_id, digest], separators=(",", ":"))
        self.label = LABEL + hashlib.sha256(bound.encode()).hexdigest()

    def authority(self):
        """The card's label, the same at every call while the owner and the workspace binding still
        stand (read fresh each time); ``preview_lapsed`` otherwise."""
        self._owned()
        if self.label is None:
            raise AccessDenied("preview_lapsed")
        return self.label

    def stands(self):
        """When the yes arrives: ``preview_lapsed`` unless the owner and the workspace binding still stand; with a project
        that is added, ``AddedProject.look``."""
        self._owned()
        if self.added is not None:
            self.added.look()

    def prepare(self):
        """Before the update lock: make or guard the repository of an added project. Returns whether there is one."""
        if self.added is None:
            return False
        self.added.prepare()
        return True

    def _owned(self):
        from .team_answer import _owner
        try:
            current = _owner(self.access)
        except AccessDenied:
            raise AccessDenied("preview_lapsed") from None
        if current != self.owner:
            raise AccessDenied("preview_lapsed")

    def still_right(self):
        """Under the update lock, just before a change is reserved: no team's goal is waiting to be sent and no start is
        unfinished (``goal_unsent``), no bot restarts that the card didn't name (``preview_lapsed``), and the copies of an
        added project are as they were read (``AddedProject.unmoved``)."""
        from .team_start import finish_waits, team_state
        installation = self.package.installation
        if finish_waits(self.access, installation, team_state(self.access, installation)):
            raise AccessDenied("goal_unsent")
        all_named(self.access, self.package, self.fleet, self.card["bots"], self.only)
        if self.added is not None:
            self.added.unmoved()

    def _refused_before(self):
        """Whether the last change on record is one of this team's, of this kind, that the candidate check refused. One
        that ended while it waited for a bot (stage quiesce) had passed that check."""
        from ..git_update import read_update
        try:
            last = read_update(self.package.installation)
        except Exception:
            return False
        edit = (last or {}).get("mission_edit") or {}
        return bool(last and last.get("mission_refused") and (edit.get("kind"), edit.get("fleet")) == (self.kind, self.fleet)
                    and (last.get("stage_error") or {}).get("stage") != "quiesce")

    def _hand_over(self, send):
        """Hand the reviewed change to the updater with ``send()``; returns ``{"state", "request_id"}`` at once.

        The updater checks everything again under its lock: anything changed since the card is ``preview_lapsed``, an
        update begun meanwhile ``busy``. A candidate check that refuses such a change of this team a second time in a
        row is ``needs_update``: something else waits on this computer, and Update publishes it. A failure after the
        change was reserved is ``change_unconfirmed``: the overview read tells where it stands."""
        from ..mission_edit import MissionError
        if self.label is None:
            raise AccessDenied("invalid_request")
        refused_before = self._refused_before()
        try:
            send()
        except MissionError as exc:
            if exc.code in self.told:
                raise AccessDenied(exc.code) from None
            raise AccessDenied("needs_update" if exc.cause == "conflict" and refused_before else "preview_lapsed") from None
        except AccessDenied:
            raise
        except BaseException:  # also a signal: the computer goes on with a change that it took on
            if self._reserved():
                raise AccessDenied("change_unconfirmed") from None
            raise
        return {"state": self.begun, "request_id": self.request_id}

    def _reserved(self):
        from ..git_update import read_update
        try:
            record = read_update(self.package.installation)
        except Exception:
            return False
        return bool(record) and record.get("request_id") == self.request_id and not record.get("mission_refused")


class ProjectChange(CardChange):
    """One planned change, as the run asks it: its card, its expiry and what it stood on. ``added``: the repository that an
    Add or a New adds (``AddedProject``), None for a Remove."""

    kind, begun = "projects", "projects_changing"

    def __init__(self, access, package, intent, change, owner, card, review, added=None):
        super().__init__(access, package, owner, card, added)
        self.action = self.intent = intent
        self.change, self._review, self.name = change, review, card["name"]

    @contextmanager
    def _locked(self):
        """Under the update lock, just before the change is reserved: ``still_right``; a Remove's project has no
        open work (read here, the one read of it after the yes). Work admitted after this is carried
        through the restart by the update's own handoff, as for any update."""
        self.still_right()
        if self.added is None:
            title = _in_use(self.access, self.package, self.fleet, self.name, deadline=time.monotonic() + READ_SECONDS)
            if title is not None:
                raise ProjectInUse(title)
        yield

    def apply(self):
        """Hand the reviewed change to the updater (``_hand_over``)."""
        from .. import projects_edit
        return self._hand_over(lambda: projects_edit.apply_projects(
            self.package, self.fleet, self.change, self.request_id, self._review(self.label), authorize=self.authority,
            guard=self._locked))
